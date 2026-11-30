"""专项资金报销结算：资助账户、报销单受理、付款指令与银行回执对账。

边界：
    仅服务后台财务操作；复用 /counter 已落库的交付凭据作为报销依据，
    不修改任何交付、库存、预约数据，也不进入公示。

占用模型（每个资助账户各自独立）：
    受理报销单时同时占用 ①涉及交付明细的件数 ②该账户的足额预算，
    任一不足则整单拒绝。同一交付明细可分次向不同账户报销，但各账户
    占用 + 已报销的件数合计不得超过实际交付量。撤单或净额为零的结案
    会删除台账行，释放件数；完整有效结案后件数转为已报销，只有净额
    为正时整单交付件数才算已报销（银行回执无法指定哪几件对应差额）。

付款与对账：
    付款号在开指令时一次性分配并保持稳定；重取同一报销单的指令返回
    原指令，不会再次占用或产生第二次付款。银行对一个付款号可能送达
    多条扣款/冲正回执（冲正可先于扣款、可分次）以及一条结案回执；
    结案可先到、事实可乱序，缺失回执时继续等待，不释放任何额度或件数。
    全部事实齐备且金额/引用全部合法才按净额入账并释放未支出预算；
    任何对账异常都保留原占用。

并发：
    所有写操作在单个 BEGIN IMMEDIATE 事务内完成检查 + 落库，SQLite
    写锁使并发申报、开指令、撤单与回执接收按某个串行次序生效；
    失败整体回滚，绝不多付、多占或提前释放。
"""
from __future__ import annotations

import json
import sqlite3

from .db import connect
from .service import ServiceError, _get, _now


class _tx:
    """BEGIN IMMEDIATE 事务：正常结束 COMMIT，异常 ROLLBACK。"""

    def __init__(self, conn) -> None:
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, *_):
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        return False


def _canonical(obj) -> str:
    """回执语义内容的规范序列化：同号内容逐字段一致才算原样重送。"""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------- 资助账户

def create_funding_account(db_path, code: str, budget_cents: int,
                           per_item_cents: int, material_ids: list[int],
                           plot_ids: list[int]) -> dict:
    """登记资助账户：预算（整数分）、每件报销金额与可报销物资/地块范围。"""
    if budget_cents < 1 or per_item_cents < 1:
        raise ServiceError(400, "预算与每件报销金额必须为正整数（分）")
    materials = sorted(set(material_ids))
    plots = sorted(set(plot_ids))
    if not materials or not plots:
        raise ServiceError(400, "资助账户必须给出可报销的物资与地块")
    conn = connect(db_path)
    try:
        for mid in materials:
            _get(conn, "materials", mid)
        for pid in plots:
            _get(conn, "plots", pid)
        with _tx(conn):
            try:
                cur = conn.execute(
                    "INSERT INTO funding_accounts"
                    "(code, budget_cents, per_item_cents, created_at) VALUES (?,?,?,?)",
                    (code, budget_cents, per_item_cents, _now()),
                )
            except sqlite3.IntegrityError:
                raise ServiceError(409, f"资助账户代码 {code!r} 已存在")
            account_id = cur.lastrowid
            conn.executemany(
                "INSERT INTO funding_account_materials(account_id, material_id) VALUES (?,?)",
                [(account_id, m) for m in materials],
            )
            conn.executemany(
                "INSERT INTO funding_account_plots(account_id, plot_id) VALUES (?,?)",
                [(account_id, p) for p in plots],
            )
        return get_funding_account(db_path, account_id)
    finally:
        conn.close()


def _account_materials(conn, account_id: int) -> set[int]:
    return {r["material_id"] for r in conn.execute(
        "SELECT material_id FROM funding_account_materials WHERE account_id=?",
        (account_id,))}


def _account_plots(conn, account_id: int) -> set[int]:
    return {r["plot_id"] for r in conn.execute(
        "SELECT plot_id FROM funding_account_plots WHERE account_id=?",
        (account_id,))}


def _account_view(conn, row) -> dict:
    reserved = row["amount_reserved_cents"]
    spent = row["amount_spent_cents"]
    return {
        "id": row["id"],
        "code": row["code"],
        "budget_cents": row["budget_cents"],
        "per_item_cents": row["per_item_cents"],
        "material_ids": sorted(_account_materials(conn, row["id"])),
        "plot_ids": sorted(_account_plots(conn, row["id"])),
        "qty_reserved": row["qty_reserved"],          # 占用中件数
        "qty_reimbursed": row["qty_reimbursed"],      # 已报销件数
        "amount_reserved_cents": reserved,            # 占用中预算
        "amount_spent_cents": spent,                  # 已支出（结案净额累计）
        "amount_available_cents": row["budget_cents"] - reserved - spent,
        "created_at": row["created_at"],
    }


def get_funding_account(db_path, account_id: int) -> dict:
    conn = connect(db_path)
    try:
        return _account_view(conn, _get(conn, "funding_accounts", account_id))
    finally:
        conn.close()


def list_funding_accounts(db_path) -> list[dict]:
    conn = connect(db_path)
    try:
        return [_account_view(conn, r)
                for r in conn.execute("SELECT * FROM funding_accounts ORDER BY id")]
    finally:
        conn.close()


# ---------------------------------------------------------------- 报销单

def _delivery_line_map(conn, delivery_no: str) -> dict[int, dict]:
    """交付号 -> {批号: 交付行(件数/物资/地块)}；交付凭据不存在则 404。"""
    d = conn.execute(
        "SELECT * FROM deliveries WHERE delivery_no=?", (delivery_no,)
    ).fetchone()
    if d is None:
        raise ServiceError(404, f"交付号 {delivery_no!r} 不存在，不能作为报销依据")
    out: dict[int, dict] = {}
    for l in conn.execute(
        "SELECT dl.batch_id, dl.qty AS line_qty, sb.material_id, r.plot_id "
        "FROM delivery_lines dl "
        "JOIN deliveries dv ON dv.id = dl.delivery_id "
        "JOIN reservations r ON r.order_no = dv.order_no "
        "JOIN stock_batches sb ON sb.id = dl.batch_id "
        "WHERE dv.delivery_no=?",
        (delivery_no,),
    ):
        out[l["batch_id"]] = dict(l)
    return out


def _used_qty(conn, delivery_no: str, batch_id: int) -> int:
    """该交付明细（交付号 × 实际批号）已被各账户占用与已报销的件数合计。"""
    row = conn.execute(
        "SELECT COALESCE(SUM(qty), 0) AS used FROM claim_lines "
        "WHERE delivery_no=? AND batch_id=?",
        (delivery_no, batch_id),
    ).fetchone()
    return row["used"]


def _claim_view(conn, row) -> dict:
    lines = [
        {"delivery_no": l["delivery_no"], "batch_id": l["batch_id"], "qty": l["qty"]}
        for l in conn.execute(
            "SELECT delivery_no, batch_id, qty FROM claim_lines "
            "WHERE claim_id=? ORDER BY id", (row["id"],))
    ]
    out = {
        "id": row["id"],
        "claim_no": row["claim_no"],
        "account_id": row["account_id"],
        "status": row["status"],
        "lines": lines,
        "total_qty": row["total_qty"],
        "amount_cents": row["amount_cents"],
        "payment_no": row["payment_no"],
        "net_amount_cents": row["net_amount_cents"],
        "created_at": row["created_at"],
        "payment_issued_at": row["payment_issued_at"],
        "cancelled_at": row["cancelled_at"],
        "closed_at": row["closed_at"],
    }
    return out


def create_claim(db_path, claim_no: str, account_id: int, lines: list[dict]) -> dict:
    """受理报销单：后台核验交付凭据、账户范围、件数上限与足额预算，全有或全无。"""
    if not lines:
        raise ServiceError(400, "报销明细不能为空")
    conn = connect(db_path)
    try:
        with _tx(conn):
            if conn.execute(
                "SELECT 1 FROM reimbursement_claims WHERE claim_no=?", (claim_no,)
            ).fetchone():
                raise ServiceError(409, f"报销单号 {claim_no!r} 已存在")
            account = conn.execute(
                "SELECT * FROM funding_accounts WHERE id=?", (account_id,)
            ).fetchone()
            if account is None:
                raise ServiceError(404, f"资助账户 {account_id} 不存在")
            allowed_materials = _account_materials(conn, account_id)
            allowed_plots = _account_plots(conn, account_id)

            prepared: list[tuple[str, int, int]] = []
            seen: set[tuple[str, int]] = set()
            for line in lines:
                dno, bid, qty = line["delivery_no"], line["batch_id"], line["qty"]
                if qty < 1:
                    raise ServiceError(400, "本次报销件数必须为正整数")
                key = (dno, bid)
                if key in seen:
                    raise ServiceError(
                        400, f"交付号 {dno!r} 批号 {bid} 在单内重复，请合并件数")
                seen.add(key)
                dlines = _delivery_line_map(conn, dno)
                if bid not in dlines:
                    raise ServiceError(
                        400, f"交付号 {dno!r} 的凭据中没有实际批号 {bid}")
                dl = dlines[bid]
                if qty > dl["line_qty"]:
                    raise ServiceError(409, {
                        "detail": "报销件数超过该交付明细的实际交付量",
                        "delivery_no": dno, "batch_id": bid,
                        "delivered_qty": dl["line_qty"], "requested_qty": qty,
                    })
                if dl["material_id"] not in allowed_materials:
                    raise ServiceError(
                        400, f"物资 {dl['material_id']} 不在账户 {account['code']!r} 的可报销范围")
                if dl["plot_id"] not in allowed_plots:
                    raise ServiceError(
                        400, f"地块 {dl['plot_id']} 不在账户 {account['code']!r} 的可报销范围")
                used = _used_qty(conn, dno, bid)
                if used + qty > dl["line_qty"]:
                    raise ServiceError(409, {
                        "detail": "各账户占用及已报销件数合计不能超过实际交付量",
                        "delivery_no": dno, "batch_id": bid,
                        "delivered_qty": dl["line_qty"],
                        "already_used_qty": used, "requested_qty": qty,
                    })
                prepared.append((dno, bid, qty))

            total_qty = sum(q for _, _, q in prepared)
            amount = total_qty * account["per_item_cents"]
            available = (account["budget_cents"]
                         - account["amount_reserved_cents"]
                         - account["amount_spent_cents"])
            if amount > available:
                raise ServiceError(409, {
                    "detail": "资助账户可用预算不足，整单拒绝（不占用任何件数）",
                    "account_id": account_id, "amount_cents": amount,
                    "amount_available_cents": available,
                })

            cur = conn.execute(
                "INSERT INTO reimbursement_claims"
                "(claim_no, account_id, status, total_qty, amount_cents, created_at) "
                "VALUES (?,?, 'accepted', ?, ?, ?)",
                (claim_no, account_id, total_qty, amount, _now()),
            )
            claim_id = cur.lastrowid
            conn.executemany(
                "INSERT INTO claim_lines(claim_id, delivery_no, batch_id, qty) "
                "VALUES (?,?,?,?)",
                [(claim_id, dno, bid, qty) for dno, bid, qty in prepared],
            )
            conn.execute(
                "UPDATE funding_accounts SET qty_reserved = qty_reserved + ?, "
                "amount_reserved_cents = amount_reserved_cents + ? WHERE id=?",
                (total_qty, amount, account_id),
            )
            row = conn.execute(
                "SELECT * FROM reimbursement_claims WHERE id=?", (claim_id,)).fetchone()
            view = _claim_view(conn, row)
        return view
    finally:
        conn.close()


def get_claim(db_path, claim_no: str) -> dict:
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM reimbursement_claims WHERE claim_no=?", (claim_no,)
        ).fetchone()
        if row is None:
            raise ServiceError(404, f"报销单 {claim_no!r} 不存在")
        return _claim_view(conn, row)
    finally:
        conn.close()


def list_claims(db_path, account_id: int | None = None) -> list[dict]:
    conn = connect(db_path)
    try:
        q = "SELECT * FROM reimbursement_claims"
        args: list = []
        if account_id is not None:
            q += " WHERE account_id=?"
            args.append(account_id)
        q += " ORDER BY id"
        return [_claim_view(conn, r) for r in conn.execute(q, args)]
    finally:
        conn.close()


def cancel_claim(db_path, claim_no: str) -> dict:
    """开出付款指令前撤单：释放全部预算与件数占用。指令开出后不可撤。"""
    conn = connect(db_path)
    try:
        with _tx(conn):
            row = conn.execute(
                "SELECT * FROM reimbursement_claims WHERE claim_no=?", (claim_no,)
            ).fetchone()
            if row is None:
                raise ServiceError(404, f"报销单 {claim_no!r} 不存在")
            if row["status"] != "accepted":
                raise ServiceError(
                    409,
                    f"报销单 {claim_no!r} 状态为 {row['status']}，"
                    "只有受理后、付款指令开出前可以撤单")
            conn.execute("DELETE FROM claim_lines WHERE claim_id=?", (row["id"],))
            conn.execute(
                "UPDATE funding_accounts SET qty_reserved = qty_reserved - ?, "
                "amount_reserved_cents = amount_reserved_cents - ? WHERE id=?",
                (row["total_qty"], row["amount_cents"], row["account_id"]),
            )
            conn.execute(
                "UPDATE reimbursement_claims SET status='cancelled', cancelled_at=? "
                "WHERE id=?",
                (_now(), row["id"]),
            )
            view = _claim_view(conn, conn.execute(
                "SELECT * FROM reimbursement_claims WHERE id=?",
                (row["id"],)).fetchone())
        return view
    finally:
        conn.close()


# ---------------------------------------------------------------- 付款指令

def issue_payment(db_path, claim_no: str) -> tuple[dict, bool]:
    """开付款指令。返回 (指令, 是否重放)。

    付款号在首次开指令时一次性分配并保持稳定；重取同一报销单的指令
    返回原指令，不会再次占用预算或产生第二次付款。
    """
    conn = connect(db_path)
    try:
        with _tx(conn):
            row = conn.execute(
                "SELECT * FROM reimbursement_claims WHERE claim_no=?", (claim_no,)
            ).fetchone()
            if row is None:
                raise ServiceError(404, f"报销单 {claim_no!r} 不存在")
            if row["status"] == "cancelled":
                raise ServiceError(409, f"报销单 {claim_no!r} 已撤单，不能开付款指令")
            if row["payment_no"] is not None:
                rec = conn.execute(
                    "SELECT * FROM payment_reconciliations WHERE payment_no=?",
                    (row["payment_no"],)).fetchone()
                return _payment_view(conn, row, rec), True

            payment_no = f"PAY-{row['id']:06d}"
            now = _now()
            conn.execute(
                "INSERT INTO payment_reconciliations"
                "(payment_no, claim_id, instruction_amount_cents, status, issued_at) "
                "VALUES (?,?,?, 'open', ?)",
                (payment_no, row["id"], row["amount_cents"], now),
            )
            conn.execute(
                "UPDATE reimbursement_claims SET status='payment_issued', "
                "payment_no=?, payment_issued_at=? WHERE id=?",
                (payment_no, now, row["id"]),
            )
            row = conn.execute(
                "SELECT * FROM reimbursement_claims WHERE id=?", (row["id"],)).fetchone()
            rec = conn.execute(
                "SELECT * FROM payment_reconciliations WHERE payment_no=?",
                (payment_no,)).fetchone()
            view = _payment_view(conn, row, rec)
        return view, False
    finally:
        conn.close()


def _receipt_view(r) -> dict:
    out = {
        "receipt_no": r["receipt_no"],
        "payment_no": r["payment_no"],
        "kind": r["kind"],
        "received_at": r["received_at"],
    }
    if r["kind"] == "closure":
        out["fact_ids"] = json.loads(r["fact_ids"])
    else:
        out["amount_cents"] = r["amount_cents"]
        if r["kind"] == "reversal":
            out["related_receipt_no"] = r["related_receipt_no"]
    return out


def _payment_view(conn, claim_row, rec) -> dict:
    receipts = [
        _receipt_view(r)
        for r in conn.execute(
            "SELECT * FROM bank_receipts WHERE payment_no=? ORDER BY id",
            (rec["payment_no"],))
    ]
    return {
        "payment_no": rec["payment_no"],
        "claim_no": claim_row["claim_no"],
        "instruction_amount_cents": rec["instruction_amount_cents"],
        "reconciliation_status": rec["status"],
        "exception_reasons": json.loads(rec["exception_reasons"]),
        "closure_receipt_no": rec["closure_receipt_no"],
        "closure_fact_ids": (
            json.loads(rec["closure_fact_ids"]) if rec["closure_fact_ids"] is not None else None),
        "net_amount_cents": rec["net_amount_cents"],
        "issued_at": rec["issued_at"],
        "closed_at": rec["closed_at"],
        "receipts": receipts,
    }


def get_payment(db_path, payment_no: str) -> dict:
    conn = connect(db_path)
    try:
        rec = conn.execute(
            "SELECT * FROM payment_reconciliations WHERE payment_no=?", (payment_no,)
        ).fetchone()
        if rec is None:
            raise ServiceError(404, f"付款号 {payment_no!r} 不存在")
        claim = conn.execute(
            "SELECT * FROM reimbursement_claims WHERE id=?", (rec["claim_id"],)).fetchone()
        return _payment_view(conn, claim, rec)
    finally:
        conn.close()


def list_payments(db_path, status: str | None = None) -> list[dict]:
    conn = connect(db_path)
    try:
        q = ("SELECT pr.*, rc.claim_no AS claim_no "
             "FROM payment_reconciliations pr "
             "JOIN reimbursement_claims rc ON rc.id = pr.claim_id")
        args: list = []
        if status is not None:
            q += " WHERE pr.status=?"
            args.append(status)
        q += " ORDER BY pr.claim_id"
        out = []
        for r in conn.execute(q, args):
            claim = conn.execute(
                "SELECT * FROM reimbursement_claims WHERE id=?",
                (r["claim_id"],)).fetchone()
            rec = conn.execute(
                "SELECT * FROM payment_reconciliations WHERE payment_no=?",
                (r["payment_no"],)).fetchone()
            out.append(_payment_view(conn, claim, rec))
        return out
    finally:
        conn.close()


def list_exceptions(db_path) -> list[dict]:
    """财务对账异常看板：所有处于 exception 状态的付款指令。"""
    return [p for p in list_payments(db_path, "exception")]


# ---------------------------------------------------------------- 银行回执

def _evaluate(conn, payment_no: str) -> tuple[str, list[str], int | None]:
    """基于当前已收事实重新评估一个付款号的对账状态。

    返回 (status, exception_reasons, net_amount_cents)。
    status:
      open      结案未到，或结案已到但所列事实尚未齐备 —— 继续等待；
      exception 事实齐备或引用关系本身非法，存在对账异常，原占用保留；
      closed_ok 完整有效结案，可按净额（扣款减冲正）入账。
    """
    rec = conn.execute(
        "SELECT * FROM payment_reconciliations WHERE payment_no=?", (payment_no,)
    ).fetchone()
    closure = conn.execute(
        "SELECT * FROM bank_receipts WHERE payment_no=? AND kind='closure'",
        (payment_no,)).fetchone()
    facts = conn.execute(
        "SELECT * FROM bank_receipts WHERE payment_no=? AND kind != 'closure' ORDER BY id",
        (payment_no,)).fetchall()
    by_no = {r["receipt_no"]: r for r in facts}
    reasons: list[str] = []

    if closure is None:
        return "open", [], None

    listed = json.loads(closure["fact_ids"])
    listed_set = set(listed)
    arrived_set = set(by_no)

    # 与结案清单冲突：出现清单之外的新事实（结案成功后再传入同属此类）
    extra = sorted(arrived_set - listed_set)
    if extra:
        reasons.append({"code": "receipt_not_in_closure", "receipt_nos": extra})
    missing = sorted(listed_set - arrived_set)
    if missing:
        # 结案先到或事实乱序：缺少所列回执就继续等待，不释放任何额度或件数
        return "open", [], None

    debits = [r for r in facts if r["kind"] == "debit"]
    reversals = [r for r in facts if r["kind"] == "reversal"]

    # 冲正必须指向同一付款号下的一条扣款
    for r in reversals:
        target = r["related_receipt_no"]
        if target not in by_no:
            foreign = conn.execute(
                "SELECT payment_no FROM bank_receipts WHERE receipt_no=? LIMIT 1",
                (target,)).fetchone()
            if foreign is not None and foreign["payment_no"] != payment_no:
                # 引用了同一付款号以外的回执
                reasons.append({
                    "code": "reversal_target_other_payment",
                    "receipt_no": r["receipt_no"], "related_receipt_no": target,
                    "other_payment_no": foreign["payment_no"]})
            else:
                reasons.append({
                    "code": "reversal_target_missing",
                    "receipt_no": r["receipt_no"], "related_receipt_no": target})
        elif by_no[target]["kind"] != "debit":
            reasons.append({
                "code": "reversal_target_not_debit",
                "receipt_no": r["receipt_no"], "related_receipt_no": target})

    # 每组累计冲正不能超过所指扣款（一条扣款可分次冲正）
    reversed_by_debit: dict[str, int] = {}
    for r in reversals:
        target = r["related_receipt_no"]
        if target in by_no and by_no[target]["kind"] == "debit":
            reversed_by_debit[target] = reversed_by_debit.get(target, 0) + r["amount_cents"]
    for debit_no, rev_total in reversed_by_debit.items():
        debit_amount = by_no[debit_no]["amount_cents"]
        if rev_total > debit_amount:
            reasons.append({
                "code": "reversal_exceeds_debit",
                "debit_receipt_no": debit_no,
                "debit_amount_cents": debit_amount,
                "reversed_amount_cents": rev_total})

    # 所有扣款合计不能超过指令金额
    debit_total = sum(r["amount_cents"] for r in debits)
    if debit_total > rec["instruction_amount_cents"]:
        reasons.append({
            "code": "debit_exceeds_instruction",
            "debit_total_cents": debit_total,
            "instruction_amount_cents": rec["instruction_amount_cents"]})

    if reasons:
        return "exception", reasons, None
    net = debit_total - sum(r["amount_cents"] for r in reversals)
    return "closed_ok", [], net


def _store_receipt(conn, payment_no: str, fields: dict, content: dict) -> dict:
    cur = conn.execute(
        "INSERT INTO bank_receipts"
        "(receipt_no, payment_no, kind, amount_cents, related_receipt_no, "
        " fact_ids, content, received_at) VALUES (?,?,?,?,?,?,?,?)",
        (fields["receipt_no"], payment_no, fields["kind"],
         fields.get("amount_cents"), fields.get("related_receipt_no"),
         json.dumps(fields.get("fact_ids", []), ensure_ascii=False),
         _canonical(content), _now()),
    )
    return dict(conn.execute(
        "SELECT * FROM bank_receipts WHERE id=?", (cur.lastrowid,)).fetchone())


def receive_receipt(db_path, receipt: dict) -> tuple[dict, bool]:
    """接收一条银行回执。返回 (回执视图加付款状态, 是否原样重放)。

    - 回执编号全局唯一：原样重送可重复接收（幂等，返回 stored 状态 200）；
      同号改内容报 409 冲突，不落任何新事实。
    - 引用同一付款号以外的回执、与结案清单冲突、金额不合等均记为对账异常，
      原占用继续保留；异常在付款状态与异常看板中对财务可见。
    """
    conn = connect(db_path)
    try:
        with _tx(conn):
            existing = conn.execute(
                "SELECT * FROM bank_receipts WHERE receipt_no=?",
                (receipt["receipt_no"],)).fetchone()
            content = _receipt_content(receipt)
            if existing is not None:
                if existing["content"] != _canonical(content):
                    raise ServiceError(409, {
                        "detail": "回执编号已存在但内容不一致",
                        "receipt_no": receipt["receipt_no"]})
                # 原样重送：幂等返回，不改变任何对账状态
                view = _intake_result(conn, existing)
                return view, True

            payment_no = receipt["payment_no"]
            rec = conn.execute(
                "SELECT * FROM payment_reconciliations WHERE payment_no=?",
                (payment_no,)).fetchone()
            if rec is None:
                # 没有对应付款号：无法归属的银行事实，直接拒绝（不是可对账事实）
                raise ServiceError(404, f"付款号 {payment_no!r} 不存在，回执无法归属")

            _validate_receipt_shape(conn, receipt)
            stored = _store_receipt(conn, payment_no, receipt, content)

            # 结案成功后再次传入清单之外的新事实：先入库记账，再由对账判冲突
            status, reasons, net = _evaluate(conn, payment_no)
            _persist_evaluation(conn, payment_no, status, reasons, net)
            view = _intake_result(conn, stored)
        return view, False
    finally:
        conn.close()


def _receipt_content(receipt: dict) -> dict:
    """参与同号冲突判定的语义字段（不含接收时间等服务端元数据）。"""
    base = {
        "payment_no": receipt["payment_no"],
        "kind": receipt["kind"],
        "receipt_no": receipt["receipt_no"],
    }
    if receipt["kind"] == "closure":
        base["fact_ids"] = sorted(receipt["fact_ids"])
    else:
        base["amount_cents"] = receipt["amount_cents"]
        if receipt["kind"] == "reversal":
            base["related_receipt_no"] = receipt["related_receipt_no"]
    return base


def _validate_receipt_shape(conn, receipt: dict) -> None:
    kind = receipt["kind"]
    if kind == "closure":
        ids = receipt["fact_ids"]
        if len(ids) != len(set(ids)):
            raise ServiceError(400, "结案清单中的回执编号不能重复")
        existing_closure = conn.execute(
            "SELECT 1 FROM bank_receipts WHERE payment_no=? AND kind='closure' LIMIT 1",
            (receipt["payment_no"],)).fetchone()
        if existing_closure:
            raise ServiceError(409, "该付款号已存在结案回执，一个付款号只允许一条结案回执")
        return
    if receipt["amount_cents"] < 1:
        raise ServiceError(400, "扣款/冲正金额必须为正整数（分）")
    if kind == "reversal" and not receipt.get("related_receipt_no"):
        raise ServiceError(400, "冲正回执必须给出所指原扣款的回执编号")


def _persist_evaluation(conn, payment_no: str, status: str,
                        reasons: list, net: int | None) -> None:
    rec = conn.execute(
        "SELECT * FROM payment_reconciliations WHERE payment_no=?", (payment_no,)
    ).fetchone()
    closure = conn.execute(
        "SELECT * FROM bank_receipts WHERE payment_no=? AND kind='closure'",
        (payment_no,)).fetchone()
    if status == "closed_ok":
        _settle(conn, rec, closure, net)
        return
    if status == "exception":
        # 异常单调累积：已记异常不因后续回执消失；原占用继续保留
        prior = json.loads(rec["exception_reasons"])
        merged = prior + [r for r in reasons if r not in prior]
        conn.execute(
            "UPDATE payment_reconciliations SET status='exception', "
            "exception_reasons=?, closure_receipt_no=COALESCE(closure_receipt_no, ?), "
            "closure_fact_ids=COALESCE(closure_fact_ids, ?) WHERE payment_no=?",
            (json.dumps(merged, ensure_ascii=False),
             closure["receipt_no"] if closure else None,
             json.dumps(sorted(json.loads(closure["fact_ids"])), ensure_ascii=False)
             if closure else None,
             payment_no))
        return
    # open：结案可能已到（等待缺失事实），登记结案指针但绝不动占用
    conn.execute(
        "UPDATE payment_reconciliations SET "
        "closure_receipt_no=COALESCE(closure_receipt_no, ?), "
        "closure_fact_ids=COALESCE(closure_fact_ids, ?) WHERE payment_no=?",
        (closure["receipt_no"] if closure else None,
         json.dumps(sorted(json.loads(closure["fact_ids"])), ensure_ascii=False)
         if closure else None,
         payment_no))


def _settle(conn, rec, closure, net: int) -> None:
    """完整有效结案：按净额入账，释放未实际支出的预算，结转件数台账。"""
    claim = conn.execute(
        "SELECT * FROM reimbursement_claims WHERE id=?", (rec["claim_id"],)).fetchone()
    now = _now()
    unused = claim["amount_cents"] - net  # 净额 <= 指令金额，恒非负
    if net > 0:
        # 只要净额为正，整单交付件数都视为已报销（回执无法指定哪几件对应差额）
        conn.execute(
            "UPDATE funding_accounts SET qty_reserved = qty_reserved - ?, "
            "qty_reimbursed = qty_reimbursed + ?, "
            "amount_reserved_cents = amount_reserved_cents - ?, "
            "amount_spent_cents = amount_spent_cents + ? WHERE id=?",
            (claim["total_qty"], claim["total_qty"],
             claim["amount_cents"], net, claim["account_id"]),
        )
    else:
        # 净额为零：预算全部释放，件数不再占用、允许这些件数重新申报
        conn.execute("DELETE FROM claim_lines WHERE claim_id=?", (claim["id"],))
        conn.execute(
            "UPDATE funding_accounts SET qty_reserved = qty_reserved - ?, "
            "amount_reserved_cents = amount_reserved_cents - ? WHERE id=?",
            (claim["total_qty"], claim["amount_cents"], claim["account_id"]),
        )
    conn.execute(
        "UPDATE reimbursement_claims SET status='closed', net_amount_cents=?, "
        "closed_at=? WHERE id=?",
        (net, now, claim["id"]),
    )
    conn.execute(
        "UPDATE payment_reconciliations SET status='closed_ok', "
        "exception_reasons='[]', closure_receipt_no=?, closure_fact_ids=?, "
        "net_amount_cents=?, closed_at=? WHERE payment_no=?",
        (closure["receipt_no"],
         json.dumps(sorted(json.loads(closure["fact_ids"])), ensure_ascii=False),
         net, now, rec["payment_no"]),
    )


def _intake_result(conn, stored_row) -> dict:
    rec = conn.execute(
        "SELECT * FROM payment_reconciliations WHERE payment_no=?",
        (stored_row["payment_no"],)).fetchone()
    claim = conn.execute(
        "SELECT * FROM reimbursement_claims WHERE id=?", (rec["claim_id"],)).fetchone()
    result = _receipt_view(stored_row)
    result["payment"] = _payment_view(conn, claim, rec)
    return result
