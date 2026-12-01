"""配箱追溯：位置区间集合运算与“最初入库位置”来源映射。

追溯批的每一件物资在批内有稳定位置号（1..入库件数）。位置始终以闭区间
``[start, end]`` 表示，所有运算（存在集合、召回停发集合、按升序取货、
来源映射切片）都以区间为单位，开销只随区间数与实际操作次数增长，
**不随区间内的件数逐件增长**。

来源映射（``trace_segments``）是分批创建后不再改写的分段线性映射：
本批位置 ``p`` 对应最初入库批 ``root`` 的位置
``root_start + (p - pos_start)``。移库/交付只从“现存位置”区间里扣除，
位置号本身保持原值。
"""
from __future__ import annotations

Interval = tuple[int, int]


# ---------------------------------------------------------------- 区间代数

def norm(intervals) -> list[Interval]:
    """排序并合并重叠/相邻区间。"""
    items = sorted((int(a), int(b)) for a, b in intervals if int(a) <= int(b))
    out: list[Interval] = []
    for a, b in items:
        if out and a <= out[-1][1] + 1:
            if b > out[-1][1]:
                out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return out


def intersect(a, b) -> list[Interval]:
    a, b = norm(a), norm(b)
    out: list[Interval] = []
    i = j = 0
    while i < len(a) and j < len(b):
        lo = max(a[i][0], b[j][0])
        hi = min(a[i][1], b[j][1])
        if lo <= hi:
            out.append((lo, hi))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def subtract(base, cuts) -> list[Interval]:
    """base 减去 cuts。"""
    cuts = norm(cuts)
    out: list[Interval] = []
    for a, b in norm(base):
        cur = a
        for c, d in cuts:
            if d < cur:
                continue
            if c > b:
                break
            if c > cur:
                out.append((cur, min(c - 1, b)))
            cur = max(cur, d + 1)
            if cur > b:
                break
        if cur <= b:
            out.append((cur, b))
    return out


def total(intervals) -> int:
    return sum(b - a + 1 for a, b in intervals)


def covers(outer, inner) -> bool:
    """inner 是否完全落在 outer 内（均为区间集合）。"""
    return not subtract(inner, outer)


# ---------------------------------------------------------------- 数据库读取

def present_intervals(conn, batch_id: int) -> list[Interval]:
    """该批当前仍存放在站内的位置区间（已移库/交付的部分不在其中）。"""
    return [
        (r["pos_start"], r["pos_end"])
        for r in conn.execute(
            "SELECT pos_start, pos_end FROM stock_batch_positions "
            "WHERE batch_id=? ORDER BY pos_start",
            (batch_id,),
        )
    ]


def provenance(conn, batch_id: int) -> list[tuple[int, int, int, int, int]]:
    """(pos_start, pos_end, root_batch_id, root_start, root_end)，按位置升序。"""
    return [
        (r["pos_start"], r["pos_end"], r["root_batch_id"],
         r["root_start"], r["root_end"])
        for r in conn.execute(
            "SELECT pos_start, pos_end, root_batch_id, root_start, root_end "
            "FROM trace_segments WHERE batch_id=? ORDER BY pos_start",
            (batch_id,),
        )
    ]


def active_recall_map(conn) -> dict[int, list[Interval]]:
    """最初入库批 -> 所有生效通知停发的位置区间（重叠通知取并集）。"""
    out: dict[int, list[Interval]] = {}
    for r in conn.execute(
        "SELECT origin_batch_id, pos_start, pos_end FROM recall_notices "
        "WHERE status='active'"
    ):
        out.setdefault(r["origin_batch_id"], []).append(
            (r["pos_start"], r["pos_end"]))
    return {k: norm(v) for k, v in out.items()}


def blocked_present(conn, batch_id: int,
                    recalls: dict | None = None) -> list[Interval]:
    """因召回而停发的现存位置区间（按本批位置号表示）。"""
    recalls = active_recall_map(conn) if recalls is None else recalls
    if not recalls:
        return []
    present = present_intervals(conn, batch_id)
    if not present:
        return []
    out: list[Interval] = []
    for ps, pe, root, rs, re_ in provenance(conn, batch_id):
        root_cuts = recalls.get(root)
        if not root_cuts:
            continue
        for a, b in intersect(present, [(ps, pe)]):
            ra = rs + (a - ps)
            rb = rs + (b - ps)
            for lo, hi in intersect(root_cuts, [(ra, rb)]):
                out.append((ps + (lo - rs), ps + (hi - rs)))
    return norm(out)


def distributable_intervals(conn, batch_id: int,
                            recalls: dict | None = None) -> list[Interval]:
    """当前可发放的位置 = 现存位置 − 召回停发位置。"""
    recalls = active_recall_map(conn) if recalls is None else recalls
    return subtract(present_intervals(conn, batch_id),
                    blocked_present(conn, batch_id, recalls))


def distributable_qty(conn, batch_id: int, recalls: dict | None = None) -> int:
    return total(distributable_intervals(conn, batch_id, recalls))


def range_distributable(conn, batch_id: int, lo: int, hi: int,
                        recalls: dict | None = None) -> bool:
    return covers(distributable_intervals(conn, batch_id, recalls), [(lo, hi)])


def take_prefix(conn, batch_id: int, qty: int,
                recalls: dict | None = None) -> list[Interval] | None:
    """按位置号升序取 qty 件，返回实际取到的位置区间；不足返回 None。"""
    need = qty
    out: list[Interval] = []
    for a, b in distributable_intervals(conn, batch_id, recalls):
        if need <= 0:
            break
        take = min(need, b - a + 1)
        out.append((a, a + take - 1))
        need -= take
    return None if need > 0 else out


def root_pieces(conn, batch_id: int, lo: int, hi: int):
    """把本批位置区间 [lo,hi] 切成来源片段：

    逐个产出 ``(pos_start, pos_end, root_batch_id, root_start, root_end)``。
    """
    for ps, pe, root, rs, _re in provenance(conn, batch_id):
        a = max(lo, ps)
        b = min(hi, pe)
        if a > b:
            continue
        yield (a, b, root, rs + (a - ps), rs + (b - ps))


# ---------------------------------------------------------------- 数据库写入

def init_trace(conn, batch_id: int, qty: int) -> None:
    """把新入库批设为追溯批：位置 1..qty 全部现存，来源为自身。"""
    conn.execute(
        "INSERT INTO stock_batch_positions(batch_id, pos_start, pos_end) "
        "VALUES (?,?,?)", (batch_id, 1, qty))
    conn.execute(
        "INSERT INTO trace_segments"
        "(batch_id, pos_start, pos_end, root_batch_id, root_start, root_end) "
        "VALUES (?,?,?,?,?,?)", (batch_id, 1, qty, batch_id, 1, qty))


def remove_present(conn, batch_id: int, ranges) -> list[Interval]:
    """从现存位置中扣除 ranges（移库或交付），并同步 qty_on_hand。"""
    remaining = subtract(present_intervals(conn, batch_id), ranges)
    conn.execute("DELETE FROM stock_batch_positions WHERE batch_id=?", (batch_id,))
    conn.executemany(
        "INSERT INTO stock_batch_positions(batch_id, pos_start, pos_end) "
        "VALUES (?,?,?)", [(batch_id, a, b) for a, b in remaining])
    conn.execute(
        "UPDATE stock_batches SET qty_on_hand=? WHERE id=?",
        (total(remaining), batch_id))
    return remaining


def insert_segment(conn, batch_id: int, pos_start: int, pos_end: int,
                   root_batch_id: int, root_start: int, root_end: int) -> None:
    conn.execute(
        "INSERT INTO trace_segments"
        "(batch_id, pos_start, pos_end, root_batch_id, root_start, root_end) "
        "VALUES (?,?,?,?,?,?)",
        (batch_id, pos_start, pos_end, root_batch_id, root_start, root_end))
