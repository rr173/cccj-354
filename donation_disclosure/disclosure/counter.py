"""站点单场发放后台：入库批号、预约承诺、隔离/解除隔离、分次交付与凭据。

边界：
    本模块服务单个站点的一场发放（一个共享库存池）。预约、实物库存与
    交付凭据仅供后台操作，不进入现有公示（/public 行为不变）；预约只
    登记业务单号 + 地块 + 物资 + 件数，不登记住户姓名或门牌。

承诺模型：
    每次库存变化（入库 / 隔离 / 解除隔离 / 预约 / 取消 / 交付）后，在
    同一事务内按预约成功顺序（reservations.id 升序）重算字典序最大可行
    承诺并落库：先最大化最早一笔的可领件数，再在保持它的前提下最大化
    下一笔，依此类推。批号归属不落库、允许重新安排；对外只有承诺件数。

交付保护：
    交付按指定批号试扣实存后重算承诺，若任一活跃预约的新承诺低于其
    剩余承诺（交付单自身 = 原承诺 − 本次交付，其余预约 = 原承诺），
    整次拒绝并回滚，柜台可换其他批号重试。

并发：
    所有写操作在单个 BEGIN IMMEDIATE 事务内完成检查 + 落库，SQLite 写锁
    使并发操作按某个串行次序生效；失败整体回滚，不留部分扣减或承诺。
"""
from __future__ import annotations

from collections import deque

from .db import connect
from .service import ServiceError, _get, _now
from . import trace

_INF = 1 << 60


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


# ---------------------------------------------------------------- 最大流

class _Dinic:
    """小图整数最大流。图为 源 -> 批号 -> 预约 -> 汇，路径最长 3 条边。"""

    def __init__(self, n: int) -> None:
        self._g: list[list[list[int]]] = [[] for _ in range(n)]

    def add(self, u: int, v: int, cap: int) -> None:
        self._g[u].append([v, cap, len(self._g[v])])
        self._g[v].append([u, 0, len(self._g[u]) - 1])

    def max_flow(self, s: int, t: int) -> int:
        flow = 0
        n = len(self._g)
        while True:
            level = [-1] * n
            level[s] = 0
            queue = deque([s])
            while queue:
                u = queue.popleft()
                for v, cap, _ in self._g[u]:
                    if cap and level[v] < 0:
                        level[v] = level[u] + 1
                        queue.append(v)
            if level[t] < 0:
                return flow
            nxt = [0] * n

            def dfs(u: int, f: int) -> int:
                if u == t:
                    return f
                while nxt[u] < len(self._g[u]):
                    edge = self._g[u][nxt[u]]
                    v, cap, rev = edge
                    if cap and level[v] == level[u] + 1:
                        pushed = dfs(v, min(f, cap))
                        if pushed:
                            edge[1] -= pushed
                            self._g[v][rev][1] += pushed
                            return pushed
                    nxt[u] += 1
                return 0

            while True:
                pushed = dfs(s, _INF)
                if not pushed:
                    break
                flow += pushed


# ---------------------------------------------------------------- 承诺重算

def _active_batches(conn) -> list[tuple[int, int, int, set[int]]]:
    """(batch_id, material_id, 当前可发放件数, 允许地块集合)。

    仅未隔离且有可发放位置/实存的批号。追溯批按“现存位置 − 召回停发位置”
    的区间总量计算，普通批仍用 qty_on_hand。
    """
    recalls = trace.active_recall_map(conn)
    out = []
    for r in conn.execute(
        "SELECT * FROM stock_batches WHERE status='active' AND qty_on_hand > 0 "
        "ORDER BY id"
    ).fetchall():
        plots = {
            p["plot_id"]
            for p in conn.execute(
                "SELECT plot_id FROM stock_batch_plots WHERE batch_id=?", (r["id"],)
            )
        }
        if r["traceable"]:
            qty = trace.distributable_qty(conn, r["id"], recalls)
        else:
            qty = r["qty_on_hand"]
        if qty > 0:
            out.append((r["id"], r["material_id"], qty, plots))
    return out


def _active_needs(conn) -> list[tuple[int, int, int, int]]:
    """(reservation_id, material_id, plot_id, 剩余需求)，按预约成功顺序。"""
    return [
        (r["id"], r["material_id"], r["plot_id"],
         r["qty_requested"] - r["qty_delivered"])
        for r in conn.execute(
            "SELECT * FROM reservations WHERE status='active' "
            "AND qty_requested > qty_delivered ORDER BY id"
        )
    ]


def _max_flow(batches, needs, demands: dict[int, int]) -> int:
    """在 批号供给 × 地块/物资相容 × 各预约需求上限 下的最大可分配件数。"""
    n_b, n_r = len(batches), len(needs)
    src, sink = 0, n_b + n_r + 1
    din = _Dinic(sink + 1)
    for bi, (_, _, on_hand, _) in enumerate(batches):
        din.add(src, 1 + bi, on_hand)
    for bi, (_, b_mat, _, b_plots) in enumerate(batches):
        for ri, (_, r_mat, r_plot, _) in enumerate(needs):
            if b_mat == r_mat and r_plot in b_plots:
                din.add(1 + bi, 1 + n_b + ri, _INF)
    for ri, (rid, *_) in enumerate(needs):
        cap = demands.get(rid, 0)
        if cap:
            din.add(1 + n_b + ri, sink, cap)
    return din.max_flow(src, sink)


def _lex_max(batches, needs) -> dict[int, int]:
    """字典序最大可行承诺：按 needs 顺序（= 预约成功顺序）逐笔最大化。

    第 k 笔在保持前 k-1 笔承诺不变的前提下取最大可供给件数；
    批号归属由最大流自由安排，不落库。
    """
    committed: dict[int, int] = {}
    demands: dict[int, int] = {}
    prefix = 0
    for rid, _, _, need in needs:
        demands[rid] = need
        total = _max_flow(batches, needs, demands)
        committed[rid] = total - prefix
        demands[rid] = committed[rid]
        prefix = total
    return committed


def _recommit(conn) -> dict[int, int]:
    """事务内重算全部活跃预约的承诺并落库。返回 {reservation_id: committed}。"""
    committed = _lex_max(_active_batches(conn), _active_needs(conn))
    for r in conn.execute("SELECT id FROM reservations WHERE status='active'").fetchall():
        conn.execute("UPDATE reservations SET qty_committed=? WHERE id=?",
                     (committed.get(r["id"], 0), r["id"]))
    return committed


# ---------------------------------------------------------------- 视图

def _reservation_view(row) -> dict:
    active = row["status"] == "active"
    return {
        "order_no": row["order_no"],
        "plot_id": row["plot_id"],
        "material_id": row["material_id"],
        "qty_requested": row["qty_requested"],      # 原约数量
        "qty_delivered": row["qty_delivered"],      # 已交付（隔离/取消后仍保留）
        "qty_claimable": row["qty_committed"] if active else 0,   # 当前可领
        "qty_backordered": (                        # 仍待补货
            row["qty_requested"] - row["qty_delivered"] - row["qty_committed"]
            if active else 0
        ),
        "status": row["status"],
        "created_at": row["created_at"],
        "cancelled_at": row["cancelled_at"],
    }


def _batch_view(conn, row) -> dict:
    plots = [
        p["plot_id"]
        for p in conn.execute(
            "SELECT plot_id FROM stock_batch_plots WHERE batch_id=? ORDER BY plot_id",
            (row["id"],),
        )
    ]
    view = {
        "id": row["id"],
        "material_id": row["material_id"],
        "qty_total": row["qty_total"],
        "qty_on_hand": row["qty_on_hand"],
        "plot_ids": plots,
        "status": row["status"],
        "traceable": bool(row["traceable"]),
        "batch_no": row["batch_no"],
        "pack_id": row["pack_id"],
        "created_at": row["created_at"],
    }
    if row["traceable"]:
        present = trace.present_intervals(conn, row["id"])
        blocked = trace.blocked_present(conn, row["id"])
        available = trace.subtract(present, blocked)
        view["present_positions"] = [list(x) for x in present]
        view["recall_suspended_positions"] = [list(x) for x in blocked]
        view["distributable_positions"] = [list(x) for x in available]
        view["qty_distributable"] = trace.total(available)
    return view


def _receipt(conn, d) -> dict:
    lines = []
    for l in conn.execute(
        "SELECT id, batch_id, qty FROM delivery_lines WHERE delivery_id=? ORDER BY id",
        (d["id"],),
    ):
        line = {"batch_id": l["batch_id"], "qty": l["qty"]}
        pos = [
            [p["pos_start"], p["pos_end"]]
            for p in conn.execute(
                "SELECT pos_start, pos_end FROM delivery_line_positions "
                "WHERE delivery_id=? AND batch_id=? ORDER BY pos_start",
                (d["id"], l["batch_id"]),
            )
        ]
        if pos:
            line["positions"] = pos          # 追溯批：实际交付的位置区间
        lines.append(line)
    return {
        "delivery_no": d["delivery_no"],
        "order_no": d["order_no"],
        "total_qty": d["total_qty"],
        "lines": lines,
        "created_at": d["created_at"],
    }


def _backordered_orders(conn) -> list[dict]:
    """当前仍待补货的预约（隔离/交付决策看板）。"""
    out = []
    for r in conn.execute(
        "SELECT * FROM reservations WHERE status='active' ORDER BY id"
    ).fetchall():
        bo = r["qty_requested"] - r["qty_delivered"] - r["qty_committed"]
        if bo > 0:
            out.append({"order_no": r["order_no"], "qty_backordered": bo})
    return out


# ---------------------------------------------------------------- 入库批号

def create_stock_batch(db_path, material_id: int, qty: int, plot_ids: list[int],
                       traceable: bool = False) -> dict:
    """登记入库批号：一种物资、整数数量、捐赠方允许发放的地块集合。

    traceable=True 时启用追溯：每件物资获得 1..qty 的批内位置号，
    来源为自身（最初入库批）。
    """
    if qty < 1:
        raise ServiceError(400, "入库数量必须为正整数")
    plots = sorted(set(plot_ids))
    if not plots:
        raise ServiceError(400, "入库批号必须给出捐赠方允许发放的地块")
    conn = connect(db_path)
    try:
        _get(conn, "materials", material_id)
        for p in plots:
            _get(conn, "plots", p)
        with _tx(conn):
            cur = conn.execute(
                "INSERT INTO stock_batches"
                "(material_id, qty_total, qty_on_hand, traceable, created_at) "
                "VALUES (?,?,?,?,?)",
                (material_id, qty, qty, int(traceable), _now()),
            )
            batch_id = cur.lastrowid
            for p in plots:
                conn.execute(
                    "INSERT INTO stock_batch_plots(batch_id, plot_id) VALUES (?,?)",
                    (batch_id, p),
                )
            if traceable:
                trace.init_trace(conn, batch_id, qty)
            _recommit(conn)  # 新库存可能补上旧预约的待补货
        return get_stock_batch(db_path, batch_id)
    finally:
        conn.close()


def get_stock_batch(db_path, batch_id: int) -> dict:
    conn = connect(db_path)
    try:
        return _batch_view(conn, _get(conn, "stock_batches", batch_id))
    finally:
        conn.close()


def list_stock_batches(db_path) -> list[dict]:
    conn = connect(db_path)
    try:
        return [
            _batch_view(conn, r)
            for r in conn.execute("SELECT * FROM stock_batches ORDER BY id")
        ]
    finally:
        conn.close()


def set_batch_status(db_path, batch_id: int, to: str) -> dict:
    """隔离 / 解除隔离。只影响后续承诺，不动实存与已交付记录。

    返回批号详情并附上当前仍待补货的预约清单。
    """
    assert to in ("active", "quarantined")
    conn = connect(db_path)
    try:
        with _tx(conn):
            b = conn.execute(
                "SELECT * FROM stock_batches WHERE id=?", (batch_id,)
            ).fetchone()
            if b is None:
                raise ServiceError(404, f"入库批号 {batch_id} 不存在")
            if b["status"] == to:
                raise ServiceError(
                    409, "批号已处于隔离状态" if to == "quarantined" else "批号未在隔离中")
            conn.execute("UPDATE stock_batches SET status=? WHERE id=?", (to, batch_id))
            _recommit(conn)
            view = _batch_view(conn, conn.execute(
                "SELECT * FROM stock_batches WHERE id=?", (batch_id,)).fetchone())
            view["backordered_orders"] = _backordered_orders(conn)
        return view
    finally:
        conn.close()


# ---------------------------------------------------------------- 预约

def create_reservation(db_path, order_no: str, plot_id: int,
                       material_id: int, qty: int) -> dict:
    """新预约必须能一次承诺全量，且保持所有旧预约当前可领量，否则拒绝。"""
    if qty < 1:
        raise ServiceError(400, "预约件数必须为正整数")
    conn = connect(db_path)
    try:
        _get(conn, "plots", plot_id)
        _get(conn, "materials", material_id)
        with _tx(conn):
            if conn.execute(
                "SELECT 1 FROM reservations WHERE order_no=?", (order_no,)
            ).fetchone():
                raise ServiceError(409, f"业务单号 {order_no!r} 已存在")
            cur = conn.execute(
                "INSERT INTO reservations"
                "(order_no, plot_id, material_id, qty_requested, created_at) "
                "VALUES (?,?,?,?,?)",
                (order_no, plot_id, material_id, qty, _now()),
            )
            new_id = cur.lastrowid
            # 新单 id 最大 = 排在承诺顺序末尾，旧预约的可领量天然保持不变；
            # 只要新单能被全量承诺即接受，否则整体回滚。
            got = _recommit(conn).get(new_id, 0)
            if got < qty:
                raise ServiceError(409, {
                    "detail": "库存不足：无法在全量承诺新预约的同时保持所有旧预约的可领量",
                    "order_no": order_no,
                    "qty_requested": qty,
                    "qty_committable": got,
                })
        return get_reservation(db_path, order_no)
    finally:
        conn.close()


def cancel_reservation(db_path, order_no: str) -> dict:
    """取消只结束未交付部分：已交付保留，可领与待补货归零，库存让给其他预约。"""
    conn = connect(db_path)
    try:
        with _tx(conn):
            r = conn.execute(
                "SELECT * FROM reservations WHERE order_no=?", (order_no,)
            ).fetchone()
            if r is None:
                raise ServiceError(404, f"预约 {order_no!r} 不存在")
            if r["status"] != "active":
                raise ServiceError(409, f"预约 {order_no!r} 已取消")
            conn.execute(
                "UPDATE reservations SET status='cancelled', qty_committed=0, "
                "cancelled_at=? WHERE id=?",
                (_now(), r["id"]),
            )
            _recommit(conn)  # 释放出来的库存按预约成功顺序补给其他预约
        return get_reservation(db_path, order_no)
    finally:
        conn.close()


def get_reservation(db_path, order_no: str) -> dict:
    conn = connect(db_path)
    try:
        r = conn.execute(
            "SELECT * FROM reservations WHERE order_no=?", (order_no,)
        ).fetchone()
        if r is None:
            raise ServiceError(404, f"预约 {order_no!r} 不存在")
        return _reservation_view(r)
    finally:
        conn.close()


def list_reservations(db_path) -> list[dict]:
    conn = connect(db_path)
    try:
        return [
            _reservation_view(r)
            for r in conn.execute("SELECT * FROM reservations ORDER BY id")
        ]
    finally:
        conn.close()


# ---------------------------------------------------------------- 交付

def deliver(db_path, delivery_no: str, order_no: str,
            lines: list[dict]) -> tuple[dict, bool]:
    """分次交付。返回 (凭据, 是否幂等重放)。

    同一 delivery_no + 同一预约 + 相同批号数量 -> 返回原凭据；
    同一 delivery_no 提交其他内容 -> 409 冲突。
    """
    conn = connect(db_path)
    try:
        want = sorted((l["batch_id"], l["qty"]) for l in lines)
        with _tx(conn):
            existing = conn.execute(
                "SELECT * FROM deliveries WHERE delivery_no=?", (delivery_no,)
            ).fetchone()
            if existing is not None:
                stored = sorted(
                    (l["batch_id"], l["qty"])
                    for l in conn.execute(
                        "SELECT batch_id, qty FROM delivery_lines WHERE delivery_id=?",
                        (existing["id"],),
                    )
                )
                if existing["order_no"] == order_no and stored == want:
                    return _receipt(conn, existing), True
                raise ServiceError(409, f"交付号 {delivery_no!r} 已使用且内容不一致")

            r = conn.execute(
                "SELECT * FROM reservations WHERE order_no=?", (order_no,)
            ).fetchone()
            if r is None:
                raise ServiceError(404, f"预约 {order_no!r} 不存在")
            if r["status"] != "active":
                raise ServiceError(409, f"预约 {order_no!r} 已取消，不能交付")
            if not lines:
                raise ServiceError(400, "交付明细不能为空")

            seen: set[int] = set()
            recalls = trace.active_recall_map(conn)
            taken: list[list[tuple[int, int]]] = []   # 与 lines 对应的实际位置区间
            for l in lines:
                bid, q = l["batch_id"], l["qty"]
                if q < 1:
                    raise ServiceError(400, "交付件数必须为正整数")
                if bid in seen:
                    raise ServiceError(400, f"批号 {bid} 在交付明细中重复")
                seen.add(bid)
                b = conn.execute(
                    "SELECT * FROM stock_batches WHERE id=?", (bid,)
                ).fetchone()
                if b is None:
                    raise ServiceError(404, f"入库批号 {bid} 不存在")
                if b["status"] != "active":
                    raise ServiceError(409, f"批号 {bid} 已隔离，不能交付")
                if b["material_id"] != r["material_id"]:
                    raise ServiceError(400, f"批号 {bid} 的物资与预约不符")
                plots = {
                    p["plot_id"]
                    for p in conn.execute(
                        "SELECT plot_id FROM stock_batch_plots WHERE batch_id=?", (bid,)
                    )
                }
                if r["plot_id"] not in plots:
                    raise ServiceError(400, f"批号 {bid} 的捐赠方未允许发放到预约地块")
                if b["traceable"]:
                    # 只能从当前可发放位置按位置号升序取货
                    got = trace.take_prefix(conn, bid, q, recalls)
                    if got is None:
                        raise ServiceError(409, {
                            "detail": f"批号 {bid} 可发放位置不足（召回停发的位置不能交付）",
                            "batch_id": bid,
                            "qty_distributable": trace.distributable_qty(conn, bid, recalls),
                            "qty_wanted": q,
                        })
                    taken.append(got)
                else:
                    taken.append([])
                    if q > b["qty_on_hand"]:
                        raise ServiceError(
                            409, f"批号 {bid} 实存不足：现存 {b['qty_on_hand']}，欲取 {q}")

            total = sum(l["qty"] for l in lines)
            if total > r["qty_committed"]:
                raise ServiceError(409, {
                    "detail": "交付总量超过该单当前可领量",
                    "qty_claimable": r["qty_committed"],
                    "qty_wanted": total,
                })

            # 交付前各活跃预约的剩余承诺：本单 = 承诺 − 本次交付，其余 = 原承诺
            promise = {
                row["id"]: row["qty_committed"]
                for row in conn.execute(
                    "SELECT id, qty_committed FROM reservations WHERE status='active'")
            }
            promise[r["id"]] -= total

            # 试扣实存、记交付量，事务内重算承诺；违反任一剩余承诺则整体回滚
            for l, got in zip(lines, taken):
                bid = l["batch_id"]
                b = conn.execute(
                    "SELECT traceable FROM stock_batches WHERE id=?", (bid,)
                ).fetchone()
                if b["traceable"]:
                    trace.remove_present(conn, bid, got)   # 位置号保持原值
                else:
                    conn.execute(
                        "UPDATE stock_batches SET qty_on_hand = qty_on_hand - ? "
                        "WHERE id=?", (l["qty"], bid))
            conn.execute(
                "UPDATE reservations SET qty_delivered = qty_delivered + ? WHERE id=?",
                (total, r["id"]),
            )
            committed = _recommit(conn)
            broken = [
                row["order_no"]
                for row in conn.execute(
                    "SELECT id, order_no FROM reservations WHERE status='active'")
                if committed.get(row["id"], 0) < promise.get(row["id"], 0)
            ]
            if broken:
                raise ServiceError(409, {
                    "detail": "按这些批号取货会使以下预约的剩余承诺无法兑现，请换批号重试",
                    "orders_broken": broken,
                })

            cur = conn.execute(
                "INSERT INTO deliveries(delivery_no, order_no, total_qty, created_at) "
                "VALUES (?,?,?,?)",
                (delivery_no, order_no, total, _now()),
            )
            delivery_id = cur.lastrowid
            for l, got in zip(lines, taken):
                conn.execute(
                    "INSERT INTO delivery_lines(delivery_id, batch_id, qty) VALUES (?,?,?)",
                    (delivery_id, l["batch_id"], l["qty"]),
                )
                for a, b in got:
                    conn.execute(
                        "INSERT INTO delivery_line_positions"
                        "(delivery_id, batch_id, pos_start, pos_end) VALUES (?,?,?,?)",
                        (delivery_id, l["batch_id"], a, b),
                    )
            receipt = _receipt(conn, conn.execute(
                "SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone())
        return receipt, False
    finally:
        conn.close()


def get_delivery(db_path, delivery_no: str) -> dict:
    conn = connect(db_path)
    try:
        d = conn.execute(
            "SELECT * FROM deliveries WHERE delivery_no=?", (delivery_no,)
        ).fetchone()
        if d is None:
            raise ServiceError(404, f"交付号 {delivery_no!r} 不存在")
        return _receipt(conn, d)
    finally:
        conn.close()


def list_deliveries(db_path, order_no: str | None = None) -> list[dict]:
    conn = connect(db_path)
    try:
        q = "SELECT * FROM deliveries"
        args: list = []
        if order_no is not None:
            q += " WHERE order_no=?"
            args.append(order_no)
        q += " ORDER BY id"
        return [_receipt(conn, d) for d in conn.execute(q, args)]
    finally:
        conn.close()
