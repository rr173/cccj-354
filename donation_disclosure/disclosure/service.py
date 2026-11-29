"""业务逻辑：登记、拟发布批、线性可解性检查、显式更正、并发安全发布。

安全规则（且只保证这一条）：
    同一统计期 + 同一物资下，已公开行是不可收回的方程。
    加入新批后，若任一受保护地块在任一数据版本上的数量
    能表示为公开行的有理线性组合，则整批拒绝。
不做非负、整数或其他外部信息推断。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from fractions import Fraction

from .db import connect
from .linear import RowBasis


class ServiceError(Exception):
    """携带 HTTP 状态码的业务错误。"""

    def __init__(self, status: int, detail):
        super().__init__(str(detail))
        self.status = status
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _get(conn, table: str, row_id: int):
    row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone()
    if row is None:
        raise ServiceError(404, f"{table}#{row_id} 不存在")
    return row


# ---------------------------------------------------------------- 基础登记

def add_plot(db_path, code: str, has_households: bool, allowed: bool) -> dict:
    conn = connect(db_path)
    try:
        try:
            cur = conn.execute(
                "INSERT INTO plots(code, has_households, allowed) VALUES (?,?,?)",
                (code, int(has_households), int(allowed)),
            )
        except sqlite3.IntegrityError:
            raise ServiceError(409, f"地块代码 {code!r} 已存在")
        return dict(conn.execute("SELECT * FROM plots WHERE id=?", (cur.lastrowid,)).fetchone())
    finally:
        conn.close()


def list_plots(db_path) -> list[dict]:
    conn = connect(db_path)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM plots ORDER BY id")]
    finally:
        conn.close()


def set_plot_flags(db_path, plot_id: int, has_households: bool | None, allowed: bool | None) -> dict:
    conn = connect(db_path)
    try:
        row = _get(conn, "plots", plot_id)
        hh = row["has_households"] if has_households is None else int(has_households)
        al = row["allowed"] if allowed is None else int(allowed)
        conn.execute("UPDATE plots SET has_households=?, allowed=? WHERE id=?", (hh, al, plot_id))
        return dict(conn.execute("SELECT * FROM plots WHERE id=?", (plot_id,)).fetchone())
    finally:
        conn.close()


def add_material(db_path, name: str) -> dict:
    conn = connect(db_path)
    try:
        try:
            cur = conn.execute("INSERT INTO materials(name) VALUES (?)", (name,))
        except sqlite3.IntegrityError:
            raise ServiceError(409, f"物资类 {name!r} 已存在")
        return dict(conn.execute("SELECT * FROM materials WHERE id=?", (cur.lastrowid,)).fetchone())
    finally:
        conn.close()


def list_materials(db_path) -> list[dict]:
    conn = connect(db_path)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM materials ORDER BY id")]
    finally:
        conn.close()


def add_period(db_path, label: str, start_date: str, end_date: str) -> dict:
    conn = connect(db_path)
    try:
        try:
            cur = conn.execute(
                "INSERT INTO periods(label, start_date, end_date) VALUES (?,?,?)",
                (label, start_date, end_date),
            )
        except sqlite3.IntegrityError:
            raise ServiceError(409, f"统计期 {label!r} 已存在")
        return dict(conn.execute("SELECT * FROM periods WHERE id=?", (cur.lastrowid,)).fetchone())
    finally:
        conn.close()


def list_periods(db_path) -> list[dict]:
    conn = connect(db_path)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM periods ORDER BY id")]
    finally:
        conn.close()


def _version_frozen(conn, period_id: int, material_id: int, version: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM batches WHERE period_id=? AND material_id=? AND data_version=? "
        "AND status='published' LIMIT 1",
        (period_id, material_id, version),
    ).fetchone()
    return row is not None


def upsert_registrations(db_path, regs: list[dict]) -> dict:
    """后台登记底层整数数量。已被公开批使用的版本冻结，须走更正批 + 新版本。"""
    conn = connect(db_path)
    try:
        for reg in regs:
            _get(conn, "plots", reg["plot_id"])
            _get(conn, "materials", reg["material_id"])
            _get(conn, "periods", reg["period_id"])
            if _version_frozen(conn, reg["period_id"], reg["material_id"], reg["version"]):
                raise ServiceError(
                    409,
                    f"数据版本 v{reg['version']} 已被同统计期同物资的公开批冻结，"
                    "数据更正须登记新版本并通过更正发布批公开",
                )
        conn.execute("BEGIN")
        try:
            for reg in regs:
                conn.execute(
                    "INSERT INTO registrations(plot_id, material_id, period_id, version, qty) "
                    "VALUES (?,?,?,?,?) "
                    "ON CONFLICT(plot_id, material_id, period_id, version) "
                    "DO UPDATE SET qty=excluded.qty",
                    (reg["plot_id"], reg["material_id"], reg["period_id"], reg["version"], reg["qty"]),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return {"registered": len(regs)}
    finally:
        conn.close()


def list_registrations(db_path, period_id: int, material_id: int, version: int | None) -> list[dict]:
    conn = connect(db_path)
    try:
        q = "SELECT * FROM registrations WHERE period_id=? AND material_id=?"
        args: list = [period_id, material_id]
        if version is not None:
            q += " AND version=?"
            args.append(version)
        q += " ORDER BY version, plot_id"
        return [dict(r) for r in conn.execute(q, args)]
    finally:
        conn.close()


def _qty(conn, plot_id: int, material_id: int, period_id: int, version: int) -> int:
    row = conn.execute(
        "SELECT qty FROM registrations "
        "WHERE plot_id=? AND material_id=? AND period_id=? AND version=?",
        (plot_id, material_id, period_id, version),
    ).fetchone()
    return row["qty"] if row else 0


def _row_value(conn, period_id: int, material_id: int, version: int, plot_ids: list[int]) -> int:
    """拟公开值只由后台按该版底层数据汇总，调用者无法伪造。"""
    return sum(_qty(conn, p, material_id, period_id, version) for p in plot_ids)


# ---------------------------------------------------------------- 线性可解性检查

class _UF:
    """并查集：把 (地块, 版本) 合并为同一未知量。"""

    def __init__(self) -> None:
        self.parent: dict = {}

    def find(self, x):
        root = self.parent.setdefault(x, x)
        while root != self.parent[root]:
            root = self.parent[root]
        # 路径压缩
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a, b) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def _protected_plots(conn) -> set[int]:
    """有住户且不在已审核允许清单上的地块 = 受保护地块。"""
    return {
        r["id"]
        for r in conn.execute("SELECT id FROM plots WHERE has_households=1 AND allowed=0")
    }


def _check(conn, period_id: int, material_id: int,
           candidate: list[tuple[str, int, list[int]]],
           extra_links: list[tuple[int, int, int]]) -> list[tuple[list, dict]]:
    """返回违规列表：[(未知量类成员[(plot,version)...], {行标签: 系数}), ...]。

    candidate: (待发编号, 数据版本, 地块id列表)
    extra_links: 本批（更正批）带来的 (地块, 旧版本, 新版本) 同一未知量链接
    """
    published = conn.execute(
        "SELECT br.public_no AS label, b.data_version AS version, br.plots AS plots "
        "FROM batch_rows br JOIN batches b ON b.id = br.batch_id "
        "WHERE b.status='published' AND b.period_id=? AND b.material_id=?",
        (period_id, material_id),
    ).fetchall()
    equations: list[tuple[str, int, list[int]]] = [
        (r["label"], r["version"], json.loads(r["plots"])) for r in published
    ] + list(candidate)

    protected = _protected_plots(conn)
    versions = {v for _, v, _ in equations}

    links = [
        (r["plot_id"], r["version_a"], r["version_b"])
        for r in conn.execute(
            "SELECT plot_id, version_a, version_b FROM version_links "
            "WHERE period_id=? AND material_id=?",
            (period_id, material_id),
        )
    ] + list(extra_links)

    uf = _UF()
    for p in protected:
        for v in versions:
            uf.find((p, v))
    for plot, va, vb in links:
        # 同一性沿连续版本传递由并查集的传递闭包天然保证
        if plot in protected and va in versions and vb in versions:
            uf.union((plot, va), (plot, vb))

    basis = RowBasis()
    vectors: list[tuple[str, dict]] = []
    for label, version, plots in equations:
        vec: dict[object, Fraction] = {}
        for p in dict.fromkeys(plots):
            if p in protected:
                key = uf.find((p, version))
                vec[key] = vec.get(key, Fraction(0)) + 1
        vectors.append((label, vec))
        basis.insert(label, vec)

    present: set = set()
    for _, vec in vectors:
        present.update(vec)

    violations = []
    for cls in sorted(present, key=repr):
        combo = basis.express({cls: Fraction(1)})
        if combo is None:
            continue
        members = sorted(
            {(p, v) for p in protected for v in versions if uf.find((p, v)) == cls}
        )
        violations.append((members, combo))
    return violations


def _frac_str(f: Fraction) -> str:
    return str(f.numerator) if f.denominator == 1 else f"{f.numerator}/{f.denominator}"


def _report(conn, violations) -> dict:
    """把违规翻译成 可推出地块 + 冲突行（公开号/待发编号）及有理系数。"""
    items = []
    for members, combo in violations:
        by_plot: dict[int, set] = {}
        for p, v in members:
            by_plot.setdefault(p, set()).add(v)
        for plot_id, vs in sorted(by_plot.items()):
            code = conn.execute("SELECT code FROM plots WHERE id=?", (plot_id,)).fetchone()["code"]
            items.append({
                "plot_id": plot_id,
                "plot_code": code,
                "versions": sorted(vs),
                "coefficients": [
                    {"row": label, "coef": _frac_str(c)}
                    for label, c in sorted(combo.items()) if c != 0
                ],
            })
    return {"derivable_plots": items}


# ---------------------------------------------------------------- 批次

def _credential(public_no: str, period, material_id: int, version: int,
                plots: list[int], value: int) -> str:
    """公开凭证：冻结底层集合、统计期日期与值。"""
    payload = {
        "public_no": public_no,
        "period_id": period["id"],
        "period_label": period["label"],
        "start_date": period["start_date"],
        "end_date": period["end_date"],
        "material_id": material_id,
        "data_version": version,
        "plots": plots,
        "value": value,
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def create_batch(db_path, *, period_id, material_id, kind, data_version,
                 corrects_batch_id, declared_unchanged, rows, created_by) -> dict:
    conn = connect(db_path)
    try:
        _get(conn, "periods", period_id)
        _get(conn, "materials", material_id)
        declared = sorted(set(declared_unchanged or []))
        base = None
        if kind == "normal":
            if corrects_batch_id is not None:
                raise ServiceError(400, "普通批不得携带 corrects_batch_id")
            if declared:
                raise ServiceError(400, "普通批不得声明未改动地块")
            if any(r["replaces"] for r in rows):
                raise ServiceError(400, "普通批行不得携带 replaces")
            if data_version is not None:
                version = data_version
            else:
                row = conn.execute(
                    "SELECT MAX(data_version) AS v FROM batches "
                    "WHERE period_id=? AND material_id=? AND status='published'",
                    (period_id, material_id),
                ).fetchone()
                version = row["v"] if row["v"] else 1
        else:  # correction
            if corrects_batch_id is None:
                raise ServiceError(400, "更正批必须给出 corrects_batch_id")
            base = conn.execute("SELECT * FROM batches WHERE id=?", (corrects_batch_id,)).fetchone()
            if base is None:
                raise ServiceError(404, "被更正批不存在")
            if base["status"] != "published":
                raise ServiceError(409, "只能更正已公开的批")
            if base["period_id"] != period_id or base["material_id"] != material_id:
                raise ServiceError(400, "更正批须与被更正批同统计期、同物资")
            if data_version is None:
                raise ServiceError(400, "更正批必须显式给出新的数据版本")
            if data_version <= base["data_version"]:
                raise ServiceError(400, "更正批数据版本必须大于被更正批的数据版本")
            if _version_frozen(conn, period_id, material_id, data_version):
                raise ServiceError(409, f"数据版本 v{data_version} 已被同统计期同物资的公开批使用")
            version = data_version
        for p in declared:
            _get(conn, "plots", p)
        if not rows:
            raise ServiceError(400, "一批至少需要一行")

        prepared = []
        for seq, r in enumerate(rows, start=1):
            plots = sorted(set(r["plots"]))
            if not plots:
                raise ServiceError(400, "行的地块集合不能为空")
            for p in plots:
                _get(conn, "plots", p)
            replaces_public = []
            for rid in r["replaces"]:
                old = conn.execute(
                    "SELECT public_no FROM batch_rows WHERE id=? AND batch_id=?",
                    (rid, base["id"] if base else -1),
                ).fetchone()
                if old is None:
                    raise ServiceError(400, f"replaces 引用的行 {rid} 不属于被更正批")
                replaces_public.append(old["public_no"])
            value = _row_value(conn, period_id, material_id, version, plots)
            prepared.append((seq, plots, value, replaces_public))

        conn.execute("BEGIN")
        try:
            cur = conn.execute(
                "INSERT INTO batches(period_id, material_id, data_version, kind, "
                "corrects_batch_id, declared_unchanged, status, created_by, created_at) "
                "VALUES (?,?,?,?,?,?,'draft',?,?)",
                (period_id, material_id, version, kind, corrects_batch_id,
                 json.dumps(declared), created_by, _now()),
            )
            batch_id = cur.lastrowid
            for seq, plots, value, replaces_public in prepared:
                conn.execute(
                    "INSERT INTO batch_rows(batch_id, seq, plots, value, replaces) "
                    "VALUES (?,?,?,?,?)",
                    (batch_id, seq, json.dumps(plots), value, json.dumps(replaces_public)),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return batch_detail(db_path, batch_id)
    finally:
        conn.close()


def _effective_links(conn, batch) -> tuple[list[int], list[int], list[tuple[int, int, int]]]:
    """核验更正批声明：声明未改动 且 登记值不变 的地块才是同一未知量。"""
    declared = json.loads(batch["declared_unchanged"])
    base = conn.execute(
        "SELECT * FROM batches WHERE id=?", (batch["corrects_batch_id"],)
    ).fetchone()
    effective, changed, links = [], [], []
    for p in declared:
        old_q = _qty(conn, p, batch["material_id"], batch["period_id"], base["data_version"])
        new_q = _qty(conn, p, batch["material_id"], batch["period_id"], batch["data_version"])
        if old_q == new_q:
            effective.append(p)
            links.append((p, base["data_version"], batch["data_version"]))
        else:
            changed.append(p)
    return effective, changed, links


def _undeclared_equal(conn, batch, declared: set[int]) -> list[int]:
    """建议性提示：登记值实际相等但未被声明未改动的地块。"""
    if batch["kind"] != "correction":
        return []
    base = conn.execute(
        "SELECT * FROM batches WHERE id=?", (batch["corrects_batch_id"],)
    ).fetchone()
    out = []
    for r in conn.execute("SELECT id FROM plots ORDER BY id"):
        p = r["id"]
        if p in declared:
            continue
        old_q = _qty(conn, p, batch["material_id"], batch["period_id"], base["data_version"])
        new_q = _qty(conn, p, batch["material_id"], batch["period_id"], batch["data_version"])
        if old_q == new_q:
            out.append(p)
    return out


def publish_batch(db_path, batch_id: int) -> dict:
    """发布 = 检查 + 落库，整体在单个 IMMEDIATE 事务内完成。

    SQLite 写锁使并发发布串行化：两个管理员各自检查通过、合起来违法时，
    后到者在锁内基于先到者已提交的行重新检查，因此最多一个提交成功。
    """
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            b = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
            if b is None:
                raise ServiceError(404, "发布批不存在")
            if b["status"] == "published":
                raise ServiceError(409, "该批已公开；公开凭证不可改写，数据更正请走更正批")
            rows = conn.execute(
                "SELECT * FROM batch_rows WHERE batch_id=? ORDER BY seq", (batch_id,)
            ).fetchall()
            if not rows:
                raise ServiceError(400, "空批不能公开")

            effective, declared_but_changed, extra_links = [], [], []
            if b["kind"] == "correction":
                effective, declared_but_changed, extra_links = _effective_links(conn, b)

            candidate = [
                (f"TMP-{batch_id}-{r['seq']}", b["data_version"], json.loads(r["plots"]))
                for r in rows
            ]
            violations = _check(conn, b["period_id"], b["material_id"], candidate, extra_links)
            if violations:
                report = _report(conn, violations)
                report["declared_but_changed"] = declared_but_changed
                report["hint"] = (
                    "存在可被公开行有理线性组合推出的受保护地块。可删除部分冲突行，"
                    "或将互不重叠的候选行合并为一行后，用 POST /batches/{id}/derive 重提；"
                    "本服务只保证上述线性规则，不自动挑选删除集。"
                )
                conn.execute(
                    "UPDATE batches SET status='rejected', rejection=?, effective_unchanged=? "
                    "WHERE id=?",
                    (json.dumps(report, ensure_ascii=False), json.dumps(effective), batch_id),
                )
                conn.execute("COMMIT")
                raise ServiceError(409, report)

            period = _get(conn, "periods", b["period_id"])
            now = _now()
            published_rows = []
            for r in rows:
                public_no = f"PUB-{r['id']:05d}"
                plots = json.loads(r["plots"])
                cred = _credential(public_no, period, b["material_id"],
                                   b["data_version"], plots, r["value"])
                conn.execute(
                    "UPDATE batch_rows SET public_no=?, credential=? WHERE id=?",
                    (public_no, cred, r["id"]),
                )
                published_rows.append({
                    "row_id": r["id"], "public_no": public_no, "plots": plots,
                    "value": r["value"], "credential": cred,
                })
            for plot, va, vb in extra_links:
                lo, hi = min(va, vb), max(va, vb)
                conn.execute(
                    "INSERT OR IGNORE INTO version_links"
                    "(period_id, material_id, plot_id, version_a, version_b) "
                    "VALUES (?,?,?,?,?)",
                    (b["period_id"], b["material_id"], plot, lo, hi),
                )
            conn.execute(
                "UPDATE batches SET status='published', published_at=?, rejection=NULL, "
                "effective_unchanged=? WHERE id=?",
                (now, json.dumps(effective), batch_id),
            )
            conn.execute("COMMIT")
            result = {"ok": True, "batch_id": batch_id, "published_at": now,
                      "rows": published_rows}
            if b["kind"] == "correction":
                result["effective_unchanged"] = effective
                result["declared_but_changed"] = declared_but_changed
                result["undeclared_equal"] = _undeclared_equal(
                    conn, b, set(json.loads(b["declared_unchanged"])))
            return result
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def validate_batch(db_path, batch_id: int) -> dict:
    """只读预检（建议性）；真正的判定以发布时事务内重检为准。"""
    conn = connect(db_path)
    try:
        b = _get(conn, "batches", batch_id)
        rows = conn.execute(
            "SELECT * FROM batch_rows WHERE batch_id=? ORDER BY seq", (batch_id,)
        ).fetchall()
        _, _, extra_links = _effective_links(conn, b) if b["kind"] == "correction" else ([], [], [])
        candidate = [
            (f"TMP-{batch_id}-{r['seq']}", b["data_version"], json.loads(r["plots"]))
            for r in rows
        ]
        violations = _check(conn, b["period_id"], b["material_id"], candidate, extra_links)
        return {"ok": not violations,
                "report": _report(conn, violations) if violations else None}
    finally:
        conn.close()


def derive_batch(db_path, batch_id: int, keep_row_ids: list[int],
                 merge_groups: list[list[int]], created_by: str) -> dict:
    """重提：只保留部分行，和/或把互不重叠的候选行合并成一行。"""
    conn = connect(db_path)
    try:
        b = _get(conn, "batches", batch_id)
        rows = {r["id"]: r for r in conn.execute(
            "SELECT * FROM batch_rows WHERE batch_id=?", (batch_id,))}
        keep = list(dict.fromkeys(keep_row_ids))
        groups = [list(dict.fromkeys(g)) for g in merge_groups]
        used: set[int] = set()
        for rid in keep:
            if rid not in rows:
                raise ServiceError(400, f"行 {rid} 不属于该批")
            used.add(rid)
        for g in groups:
            if len(g) < 2:
                raise ServiceError(400, "合并组至少需要两行")
            seen: set[int] = set()
            for rid in g:
                if rid not in rows:
                    raise ServiceError(400, f"行 {rid} 不属于该批")
                if rid in used:
                    raise ServiceError(400, f"行 {rid} 被重复使用")
                used.add(rid)
                ps = set(json.loads(rows[rid]["plots"]))
                if seen & ps:
                    raise ServiceError(400, "只能合并互不重叠的候选行")
                seen |= ps
        if not keep and not groups:
            raise ServiceError(400, "derive 需要 keep_row_ids 或 merge_groups")

        conn.execute("BEGIN")
        try:
            cur = conn.execute(
                "INSERT INTO batches(period_id, material_id, data_version, kind, "
                "corrects_batch_id, declared_unchanged, status, created_by, created_at) "
                "VALUES (?,?,?,?,?,?,'draft',?,?)",
                (b["period_id"], b["material_id"], b["data_version"], b["kind"],
                 b["corrects_batch_id"], b["declared_unchanged"], created_by, _now()),
            )
            new_id = cur.lastrowid
            seq = 0
            for rid in keep:
                seq += 1
                plots = json.loads(rows[rid]["plots"])
                value = _row_value(conn, b["period_id"], b["material_id"],
                                   b["data_version"], plots)
                conn.execute(
                    "INSERT INTO batch_rows(batch_id, seq, plots, value, replaces) "
                    "VALUES (?,?,?,?,'[]')",
                    (new_id, seq, json.dumps(plots), value),
                )
            for g in groups:
                seq += 1
                plots = sorted(set().union(*(
                    set(json.loads(rows[r]["plots"])) for r in g)))
                value = _row_value(conn, b["period_id"], b["material_id"],
                                   b["data_version"], plots)
                conn.execute(
                    "INSERT INTO batch_rows(batch_id, seq, plots, value, replaces) "
                    "VALUES (?,?,?,?,'[]')",
                    (new_id, seq, json.dumps(plots), value),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return batch_detail(db_path, new_id)
    finally:
        conn.close()


# ---------------------------------------------------------------- 查询

def batch_detail(db_path, batch_id: int) -> dict:
    conn = connect(db_path)
    try:
        b = _get(conn, "batches", batch_id)
        rows = conn.execute(
            "SELECT * FROM batch_rows WHERE batch_id=? ORDER BY seq", (batch_id,)
        ).fetchall()
        declared = json.loads(b["declared_unchanged"])
        effective = json.loads(b["effective_unchanged"]) if b["effective_unchanged"] else None
        return {
            "id": b["id"],
            "period_id": b["period_id"],
            "material_id": b["material_id"],
            "data_version": b["data_version"],
            "kind": b["kind"],
            "corrects_batch_id": b["corrects_batch_id"],
            "status": b["status"],
            "declared_unchanged": declared,
            "effective_unchanged": effective,
            "declared_but_changed": (
                sorted(set(declared) - set(effective)) if effective is not None else None
            ),
            "rejection": json.loads(b["rejection"]) if b["rejection"] else None,
            "created_by": b["created_by"],
            "created_at": b["created_at"],
            "published_at": b["published_at"],
            "rows": [{
                "row_id": r["id"],
                "pending_no": f"TMP-{batch_id}-{r['seq']}",
                "plots": json.loads(r["plots"]),
                "value": r["value"],
                "public_no": r["public_no"],
                "credential": r["credential"],
                "replaces": json.loads(r["replaces"]),
            } for r in rows],
        }
    finally:
        conn.close()


def list_batches(db_path) -> list[dict]:
    conn = connect(db_path)
    try:
        return [{
            "id": b["id"], "period_id": b["period_id"], "material_id": b["material_id"],
            "data_version": b["data_version"], "kind": b["kind"],
            "corrects_batch_id": b["corrects_batch_id"], "status": b["status"],
            "created_by": b["created_by"], "created_at": b["created_at"],
            "published_at": b["published_at"],
        } for b in conn.execute("SELECT * FROM batches ORDER BY id")]
    finally:
        conn.close()


def public_rows(db_path, period_id: int | None, material_id: int | None) -> list[dict]:
    conn = connect(db_path)
    try:
        q = (
            "SELECT br.id AS row_id, br.public_no, br.plots, br.value, br.credential, "
            "       br.replaces, b.id AS batch_id, b.kind, b.corrects_batch_id, "
            "       b.data_version, b.published_at, b.period_id, b.material_id, "
            "       p.label AS period_label, p.start_date, p.end_date, "
            "       m.name AS material_name "
            "FROM batch_rows br "
            "JOIN batches b ON b.id = br.batch_id "
            "JOIN periods p ON p.id = b.period_id "
            "JOIN materials m ON m.id = b.material_id "
            "WHERE b.status='published'"
        )
        args: list = []
        if period_id is not None:
            q += " AND b.period_id=?"
            args.append(period_id)
        if material_id is not None:
            q += " AND b.material_id=?"
            args.append(material_id)
        q += " ORDER BY br.public_no"
        out = []
        for r in conn.execute(q, args):
            d = dict(r)
            d["plots"] = json.loads(d["plots"])
            d["replaces"] = json.loads(d["replaces"])
            out.append(d)
        return out
    finally:
        conn.close()


def public_row_by_no(db_path, public_no: str) -> dict:
    rows = public_rows(db_path, None, None)
    for r in rows:
        if r["public_no"] == public_no:
            return r
    raise ServiceError(404, f"公开号 {public_no!r} 不存在")
