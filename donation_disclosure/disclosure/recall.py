"""配箱后的定向召回后台。

边界：
    只处理“已启用追溯”的入库批及其配箱衍生新箱；未启用追溯的批号与既有
    交付凭据/报销关系完全不受影响。所有数量以位置区间为单位登记与运算，
    开销只随区间数和实际操作次数增长，不随区间内的件数逐件增长。

配箱（pack）：
    从多个同类追溯批按登记顺序取闭区间装入一个新箱。新箱自位置 1 起
    连续编号，继承各来源的最初入库位置来源映射，因而可以继续被拆分。
    只允许取当时可发放的位置（未隔离、未被移走、未被召回停发），同一
    位置只能取一次；新箱适用各来源批号允许地块的交集。若交集为空，或
    配箱会使任一现有预约的可领量下降，整单拒绝。

召回（recall）：
    通知指定唯一通知号、最初入库批和一个位置闭区间。命中该批（及其
    配箱衍生新箱）的现存位置停止发放与配箱；可查询受影响的现存批号及
    位置区间、受影响的交付号及每单件数。开启/解除通知都在同一事务内
    按柜台规则重算全部预约可领量。多张通知可重叠，解除一张后仍受其他
    通知约束的位置继续停发；柜台原有的整批隔离独立生效。

并发：
    所有写操作在单个 BEGIN IMMEDIATE 事务内完成检查 + 落库；失败整体
    回滚，不留部分移库、交付或停发。
"""
from __future__ import annotations

import json

from .db import connect
from .service import ServiceError, _now
from . import trace
from .counter import _backordered_orders, _recommit, _tx


def _canonical(obj) -> str:
    """配箱内容的规范序列化：同号内容逐字段一致才算原样重送。"""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------- 配箱

def _pack_view(conn, row) -> dict:
    lines = [
        {
            "seq": l["seq"],
            "source_batch_id": l["source_batch_id"],
            "pos_start": l["pos_start"],
            "pos_end": l["pos_end"],
            "new_pos_start": l["new_pos_start"],
            "new_pos_end": l["new_pos_end"],
        }
        for l in conn.execute(
            "SELECT * FROM pack_lines WHERE pack_id=? ORDER BY seq", (row["id"],))
    ]
    batch = conn.execute(
        "SELECT * FROM stock_batches WHERE id=?", (row["new_batch_id"],)
    ).fetchone()
    plots = [
        p["plot_id"]
        for p in conn.execute(
            "SELECT plot_id FROM stock_batch_plots WHERE batch_id=? ORDER BY plot_id",
            (row["new_batch_id"],))
    ]
    return {
        "pack_no": row["pack_no"],
        "material_id": row["material_id"],
        "qty_total": row["qty_total"],
        "new_batch_id": row["new_batch_id"],
        "new_batch_no": batch["batch_no"],
        "plot_ids": plots,
        "lines": lines,
        "created_at": row["created_at"],
    }


def create_pack(db_path, pack_no: str, lines: list[dict],
                batch_no: str | None = None) -> tuple[dict, bool]:
    """配箱：返回 (结果, 是否幂等重放)。

    同一 pack_no + 相同内容 -> 返回原结果；同号改内容 -> 409 冲突。
    """
    if not lines:
        raise ServiceError(400, "配箱取货明细不能为空")
    new_no = batch_no if batch_no is not None else pack_no
    canonical = _canonical({
        "batch_no": new_no,
        "lines": [[l["batch_id"], l["pos_start"], l["pos_end"]] for l in lines],
    })
    conn = connect(db_path)
    try:
        with _tx(conn):
            existing = conn.execute(
                "SELECT * FROM packs WHERE pack_no=?", (pack_no,)).fetchone()
            if existing is not None:
                same_no = conn.execute(
                    "SELECT batch_no FROM stock_batches WHERE id=?",
                    (existing["new_batch_id"],)).fetchone()["batch_no"]
                if existing["content"] == canonical and same_no == new_no:
                    return _pack_view(conn, existing), True
                raise ServiceError(409, f"配箱单号 {pack_no!r} 已使用且内容不一致")

            # 逐行校验：正整数闭区间、来源追溯批、同物资、未隔离
            material_id = None
            per_source: dict[int, list[tuple[int, int]]] = {}
            for l in lines:
                bid, a, b = l["batch_id"], l["pos_start"], l["pos_end"]
                if a < 1 or b < a:
                    raise ServiceError(400, f"批号 {bid} 的位置区间须为 1 <= 起 <= 止")
                src = conn.execute(
                    "SELECT * FROM stock_batches WHERE id=?", (bid,)).fetchone()
                if src is None:
                    raise ServiceError(404, f"入库批号 {bid} 不存在")
                if not src["traceable"]:
                    raise ServiceError(400, f"批号 {bid} 未启用追溯，不能配箱取货")
                if src["status"] != "active":
                    raise ServiceError(409, f"批号 {bid} 已隔离，不能配箱取货")
                if material_id is None:
                    material_id = src["material_id"]
                elif src["material_id"] != material_id:
                    raise ServiceError(400, "配箱只能取同类物资批号")
                if b > src["qty_total"]:
                    raise ServiceError(
                        400, f"批号 {bid} 的位置区间超出该批范围 1..{src['qty_total']}")
                per_source.setdefault(bid, []).append((a, b))

            recalls = trace.active_recall_map(conn)
            for bid, ranges in per_source.items():
                ordered = sorted(ranges)
                for i in range(1, len(ordered)):
                    if ordered[i][0] <= ordered[i - 1][1]:
                        raise ServiceError(400, f"批号 {bid} 在同一配箱中重复取了同一位置")
                available = trace.distributable_intervals(conn, bid, recalls)
                if not trace.covers(available, ordered):
                    raise ServiceError(409, {
                        "detail": f"批号 {bid} 的取货区间含不可发放位置"
                                  "（已被移走、召回停发或配箱前已取走）",
                        "batch_id": bid,
                        "distributable_positions": [list(x) for x in available],
                    })

            # 新箱适用各来源批号允许地块的交集
            plot_sets = []
            for bid in per_source:
                plot_sets.append({
                    p["plot_id"] for p in conn.execute(
                        "SELECT plot_id FROM stock_batch_plots WHERE batch_id=?", (bid,))
                })
            plots = sorted(set.intersection(*plot_sets)) if plot_sets else []
            if not plots:
                raise ServiceError(409, "各来源批号允许发放的地块交集为空，不能配箱")

            total = sum(b - a + 1 for a, b in
                        ((l["pos_start"], l["pos_end"]) for l in lines))

            # 配箱前各活跃预约的可领量：移库后不得下降（新箱地块范围更窄）
            before = {
                row["id"]: row["qty_committed"]
                for row in conn.execute(
                    "SELECT id, qty_committed FROM reservations WHERE status='active'")
            }

            new_no = batch_no if batch_no is not None else pack_no
            if not new_no:
                raise ServiceError(400, "新箱批号不能为空")
            clash = conn.execute(
                "SELECT 1 FROM stock_batches WHERE batch_no=?", (new_no,)).fetchone()
            if clash is not None:
                raise ServiceError(409, f"新箱批号 {new_no!r} 已存在")

            now = _now()
            cur = conn.execute(
                "INSERT INTO stock_batches"
                "(material_id, qty_total, qty_on_hand, status, traceable, "
                " batch_no, created_at) VALUES (?,?,?,'active',1,?,?)",
                (material_id, total, total, new_no, now),
            )
            new_batch_id = cur.lastrowid
            for p in plots:
                conn.execute(
                    "INSERT INTO stock_batch_plots(batch_id, plot_id) VALUES (?,?)",
                    (new_batch_id, p))
            trace.init_trace(conn, new_batch_id, total)
            # init_trace 已写入 1..total 的来源为自身；改写为各来源的最初入库来源。
            conn.execute("DELETE FROM trace_segments WHERE batch_id=?", (new_batch_id,))

            pack_id = conn.execute(
                "INSERT INTO packs(pack_no, material_id, content, qty_total, "
                "new_batch_id, created_at) VALUES (?,?,?,?,?,?)",
                (pack_no, material_id, canonical, total, new_batch_id, now),
            ).lastrowid
            conn.execute("UPDATE stock_batches SET pack_id=? WHERE id=?",
                         (pack_id, new_batch_id))

            new_pos = 1
            for seq, l in enumerate(lines, start=1):
                bid, a, b = l["batch_id"], l["pos_start"], l["pos_end"]
                qty = b - a + 1
                conn.execute(
                    "INSERT INTO pack_lines"
                    "(pack_id, seq, source_batch_id, pos_start, pos_end, "
                    " new_pos_start, new_pos_end) VALUES (?,?,?,?,?,?,?)",
                    (pack_id, seq, bid, a, b, new_pos, new_pos + qty - 1))
                for ps, pe, root, rs, re_ in trace.root_pieces(conn, bid, a, b):
                    trace.insert_segment(
                        conn, new_batch_id,
                        new_pos + (ps - a), new_pos + (pe - a),
                        root, rs, re_)
                new_pos += qty

            for bid, ranges in per_source.items():
                trace.remove_present(conn, bid, ranges)   # 货从来源批移到新箱

            committed = _recommit(conn)
            broken = [
                row["order_no"]
                for row in conn.execute(
                    "SELECT id, order_no FROM reservations WHERE status='active'")
                if committed.get(row["id"], 0) < before.get(row["id"], 0)
            ]
            if broken:
                raise ServiceError(409, {
                    "detail": "配箱会使以下预约的可领量下降，整单拒绝",
                    "orders_broken": broken,
                })
            row = conn.execute(
                "SELECT * FROM stock_batches WHERE id=?", (new_batch_id,)).fetchone()
            if row is None:  # pragma: no cover - 防御
                raise ServiceError(500, "新箱创建失败")
            view = _pack_view(conn, conn.execute(
                "SELECT * FROM packs WHERE id=?", (pack_id,)).fetchone())
        return view, False
    finally:
        conn.close()


def get_pack(db_path, pack_no: str) -> dict:
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT * FROM packs WHERE pack_no=?", (pack_no,)).fetchone()
        if row is None:
            raise ServiceError(404, f"配箱单号 {pack_no!r} 不存在")
        return _pack_view(conn, row)
    finally:
        conn.close()


def list_packs(db_path) -> list[dict]:
    conn = connect(db_path)
    try:
        return [_pack_view(conn, r)
                for r in conn.execute("SELECT * FROM packs ORDER BY id")]
    finally:
        conn.close()


# ---------------------------------------------------------------- 召回

def _affected_batches(conn, origin: int, rs: int, re_: int) -> list[dict]:
    """仍现存、且命中通知区间的追溯批及其本批位置坐标。"""
    cuts = {origin: [(rs, re_)]}
    out = []
    for b in conn.execute(
        "SELECT * FROM stock_batches WHERE traceable=1 ORDER BY id"
    ).fetchall():
        pos = trace.blocked_present(conn, b["id"], cuts)
        if not pos:
            continue
        out.append({
            "batch_id": b["id"],
            "batch_no": b["batch_no"],
            "material_id": b["material_id"],
            "positions": [list(x) for x in pos],
            "qty": trace.total(pos),
        })
    return out


def _affected_deliveries(conn, origin: int, rs: int, re_: int) -> list[dict]:
    """已交付、且实际位置命中通知区间的交付号及每单对应件数。"""
    rows = conn.execute(
        "SELECT d.id AS delivery_id, d.delivery_no, d.order_no, "
        "       dlp.batch_id, dlp.pos_start AS a, dlp.pos_end AS b, "
        "       ts.pos_start AS ps, ts.pos_end AS pe, ts.root_start AS r0 "
        "FROM delivery_line_positions dlp "
        "JOIN deliveries d ON d.id = dlp.delivery_id "
        "JOIN trace_segments ts "
        "  ON ts.batch_id = dlp.batch_id AND ts.root_batch_id = ? "
        "ORDER BY d.id, dlp.batch_id, dlp.pos_start",
        (origin,),
    ).fetchall()
    acc: dict[int, dict] = {}
    for r in rows:
        lo, hi = max(r["a"], r["ps"]), min(r["b"], r["pe"])
        if lo > hi:
            continue
        rlo = r["r0"] + (lo - r["ps"])
        rhi = r["r0"] + (hi - r["ps"])
        olo, ohi = max(rlo, rs), min(rhi, re_)
        if olo > ohi:
            continue
        # 映射回本批位置坐标用于展示（预期与交付位置一致）
        b_lo = r["ps"] + (olo - r["r0"])
        b_hi = r["ps"] + (ohi - r["r0"])
        d = acc.setdefault(r["delivery_id"], {
            "delivery_no": r["delivery_no"], "order_no": r["order_no"],
            "qty": 0, "_lines": {}})
        d["qty"] += ohi - olo + 1
        line = d["_lines"].setdefault(r["batch_id"], {
            "batch_id": r["batch_id"], "qty": 0, "_pos": []})
        line["qty"] += ohi - olo + 1
        line["_pos"].append((b_lo, b_hi))
    out = []
    for d in acc.values():
        lines = []
        for line in d.pop("_lines").values():
            line["positions"] = [list(x) for x in trace.norm(line.pop("_pos"))]
            lines.append(line)
        d["lines"] = lines
        out.append(d)
    out.sort(key=lambda x: x["delivery_no"])
    return out


def _notice_view(conn, row) -> dict:
    origin = row["origin_batch_id"]
    rs, re_ = row["pos_start"], row["pos_end"]
    origin_batch = conn.execute(
        "SELECT * FROM stock_batches WHERE id=?", (origin,)).fetchone()
    view = {
        "notice_no": row["notice_no"],
        "origin_batch_id": origin,
        "origin_batch_no": origin_batch["batch_no"] if origin_batch else None,
        "pos_start": rs,
        "pos_end": re_,
        "status": row["status"],
        "created_at": row["created_at"],
        "lifted_at": row["lifted_at"],
        # 通知命中范围（按当前数据实时计算）；只有 status=active 时这些位置才停发
        "affected_batches": _affected_batches(conn, origin, rs, re_),
        "affected_deliveries": _affected_deliveries(conn, origin, rs, re_),
    }
    return view


def _notice_backorders(conn) -> list[dict]:
    return _backordered_orders(conn)


def create_recall(db_path, notice_no: str, origin_batch_id: int,
                  pos_start: int, pos_end: int) -> tuple[dict, bool]:
    """登记召回通知并立即停发命中位置；返回 (详情, 是否幂等重放)。

    同一通知号 + 相同内容 -> 原结果；同号改内容 -> 409。
    """
    if pos_start < 1 or pos_end < pos_start:
        raise ServiceError(400, "召回位置区间须为 1 <= 起 <= 止")
    conn = connect(db_path)
    try:
        with _tx(conn):
            existing = conn.execute(
                "SELECT * FROM recall_notices WHERE notice_no=?", (notice_no,)
            ).fetchone()
            if existing is not None:
                if (existing["origin_batch_id"] == origin_batch_id
                        and existing["pos_start"] == pos_start
                        and existing["pos_end"] == pos_end):
                    return _notice_view(conn, existing), True
                raise ServiceError(409, f"召回通知号 {notice_no!r} 已使用且内容不一致")

            origin = conn.execute(
                "SELECT * FROM stock_batches WHERE id=?", (origin_batch_id,)
            ).fetchone()
            if origin is None:
                raise ServiceError(404, f"入库批号 {origin_batch_id} 不存在")
            if not origin["traceable"]:
                raise ServiceError(400, "召回通知的最初入库批未启用追溯")
            if origin["pack_id"] is not None:
                raise ServiceError(400, "召回通知必须指向最初入库批，而不是配箱新箱")
            if pos_end > origin["qty_total"]:
                raise ServiceError(
                    400, f"召回区间超出该批范围 1..{origin['qty_total']}")

            cur = conn.execute(
                "INSERT INTO recall_notices"
                "(notice_no, origin_batch_id, pos_start, pos_end, status, created_at) "
                "VALUES (?,?,?,?,'active',?)",
                (notice_no, origin_batch_id, pos_start, pos_end, _now()),
            )
            notice_id = cur.lastrowid
            _recommit(conn)   # 停发后沿用柜台规则重算可领量
            row = conn.execute(
                "SELECT * FROM recall_notices WHERE id=?", (notice_id,)).fetchone()
            view = _notice_view(conn, row)
            view["backordered_orders"] = _notice_backorders(conn)
        return view, False
    finally:
        conn.close()


def lift_recall(db_path, notice_no: str) -> dict:
    """解除一张通知：仍受其他重叠通知约束的位置继续停发。"""
    conn = connect(db_path)
    try:
        with _tx(conn):
            row = conn.execute(
                "SELECT * FROM recall_notices WHERE notice_no=?", (notice_no,)
            ).fetchone()
            if row is None:
                raise ServiceError(404, f"召回通知 {notice_no!r} 不存在")
            if row["status"] == "lifted":
                raise ServiceError(409, f"召回通知 {notice_no!r} 已解除")
            conn.execute(
                "UPDATE recall_notices SET status='lifted', lifted_at=? WHERE id=?",
                (_now(), row["id"]))
            _recommit(conn)   # 解除后按柜台规则恢复可领量
            row = conn.execute(
                "SELECT * FROM recall_notices WHERE id=?", (row["id"],)).fetchone()
            view = _notice_view(conn, row)
            view["backordered_orders"] = _notice_backorders(conn)
        return view
    finally:
        conn.close()


def get_recall(db_path, notice_no: str) -> dict:
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM recall_notices WHERE notice_no=?", (notice_no,)
        ).fetchone()
        if row is None:
            raise ServiceError(404, f"召回通知 {notice_no!r} 不存在")
        return _notice_view(conn, row)
    finally:
        conn.close()


def list_recalls(db_path) -> list[dict]:
    conn = connect(db_path)
    try:
        return [_notice_view(conn, r)
                for r in conn.execute("SELECT * FROM recall_notices ORDER BY id")]
    finally:
        conn.close()
