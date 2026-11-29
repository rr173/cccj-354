"""端到端测试：线性可解性规则、更正链、冻结凭证、并发提交。"""
import threading

import pytest
from fastapi.testclient import TestClient

from disclosure.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------- 工具

def mk_plots(client, spec):
    """spec: {code: (has_households, allowed)} -> {code: id}"""
    ids = {}
    for code, (hh, al) in spec.items():
        r = client.post("/plots", json={"code": code, "has_households": hh, "allowed": al})
        assert r.status_code == 201, r.text
        ids[code] = r.json()["id"]
    return ids


def mk_scope(client, label="2026Q3", material="大米"):
    r = client.post("/materials", json={"name": material})
    assert r.status_code == 201, r.text
    mid = r.json()["id"]
    r = client.post("/periods", json={
        "label": label, "start_date": "2026-07-01", "end_date": "2026-09-30"})
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    return pid, mid


def register(client, pid, mid, version, qtys):
    regs = [{"plot_id": p, "material_id": mid, "period_id": pid,
             "version": version, "qty": q} for p, q in qtys.items()]
    r = client.post("/registrations", json=regs)
    assert r.status_code == 200, r.text


def new_batch(client, pid, mid, rows, **kw):
    body = {"period_id": pid, "material_id": mid,
            "rows": [{"plots": row} for row in rows]}
    body.update(kw)
    r = client.post("/batches", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def publish(client, batch_id):
    return client.post(f"/batches/{batch_id}/publish")


# ---------------------------------------------------------------- 基础流程

def test_basic_publish_values_and_frozen_feed(client):
    ids = mk_plots(client, {"A-01": (True, False), "A-02": (True, False),
                            "B-01": (True, True)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["A-01"]: 3, ids["A-02"]: 4, ids["B-01"]: 5})

    b = new_batch(client, pid, mid, [[ids["B-01"]], [ids["A-01"], ids["A-02"]]])
    # 值由后台汇总，不接受调用者给值
    assert [r["value"] for r in b["rows"]] == [5, 7]

    r = publish(client, b["id"])
    assert r.status_code == 200, r.text
    pubs = r.json()["rows"]
    assert all(p["public_no"].startswith("PUB-") for p in pubs)
    assert all(len(p["credential"]) == 64 for p in pubs)

    feed = client.get("/public/rows", params={"period_id": pid, "material_id": mid}).json()
    assert len(feed) == 2
    assert feed[0]["start_date"] == "2026-07-01" and feed[0]["end_date"] == "2026-09-30"
    one = client.get(f"/public/rows/{feed[0]['public_no']}").json()
    assert one["value"] == feed[0]["value"]


def test_caller_cannot_forge_values(client):
    ids = mk_plots(client, {"A-01": (True, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["A-01"]: 3})
    r = client.post("/batches", json={
        "period_id": pid, "material_id": mid,
        "rows": [{"plots": [ids["A-01"]], "value": 999}]})
    assert r.status_code == 422  # extra='forbid'：伪造公开值直接拒绝


def test_no_resident_fields_anywhere(client):
    ids = mk_plots(client, {"A-01": (True, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["A-01"]: 1})
    b = new_batch(client, pid, mid, [[ids["A-01"], ids["A-01"]]])  # 重复 id 去重
    assert b["rows"][0]["plots"] == [ids["A-01"]]
    for endpoint in ("/plots", "/batches", "/public/rows"):
        body = client.get(endpoint).text
        for forbidden in ("name_", "resident", "door", "household_name", "门牌", "姓名"):
            assert forbidden not in body


# ---------------------------------------------------------------- 线性规则

def test_overlap_attack_rejected_with_report(client):
    ids = mk_plots(client, {"P-1": (True, False), "P-2": (True, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["P-1"]: 3, ids["P-2"]: 4})

    b1 = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]]])
    assert publish(client, b1["id"]).status_code == 200

    b2 = new_batch(client, pid, mid, [[ids["P-1"]]])
    r = publish(client, b2["id"])
    assert r.status_code == 409
    report = r.json()["detail"]
    derivable = {d["plot_id"]: d for d in report["derivable_plots"]}
    # P-1 = TMP 行本身；P-2 = PUB 行 − TMP 行
    assert set(derivable) == {ids["P-1"], ids["P-2"]}
    coef_rows = {c["row"] for d in derivable.values() for c in d["coefficients"]}
    assert any(x.startswith("PUB-") for x in coef_rows)
    assert any(x.startswith("TMP-") for x in coef_rows)
    p2 = {c["row"]: c["coef"] for c in derivable[ids["P-2"]]["coefficients"]}
    assert sorted(p2.values()) == ["-1", "1"]
    assert "hint" in report
    # 拒绝报告可在批次详情中复查
    detail = client.get(f"/batches/{b2['id']}").json()
    assert detail["status"] == "rejected"
    assert detail["rejection"]["derivable_plots"]


def test_batch_alone_can_violate(client):
    """同一批内部的行相互组合也可能推出受保护地块。"""
    ids = mk_plots(client, {"P-1": (True, False), "P-2": (True, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["P-1"]: 1, ids["P-2"]: 2})
    b = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]], [ids["P-1"]]])
    r = publish(client, b["id"])
    assert r.status_code == 409
    assert len(r.json()["detail"]["derivable_plots"]) == 2


def test_allowed_plot_counts_as_known(client):
    """已审核允许任意精度发布的地块视为已知量：{允许地块, 受保护地块} 单行即泄露。"""
    ids = mk_plots(client, {"W-1": (True, True), "P-1": (True, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["W-1"]: 5, ids["P-1"]: 3})
    b = new_batch(client, pid, mid, [[ids["W-1"], ids["P-1"]]])
    r = publish(client, b["id"])
    assert r.status_code == 409
    assert r.json()["detail"]["derivable_plots"][0]["plot_id"] == ids["P-1"]
    # 只含允许地块的行完全没问题
    b2 = new_batch(client, pid, mid, [[ids["W-1"]]])
    assert publish(client, b2["id"]).status_code == 200


def test_non_household_plot_not_protected(client):
    ids = mk_plots(client, {"X-1": (False, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["X-1"]: 9})
    b = new_batch(client, pid, mid, [[ids["X-1"]]])
    assert publish(client, b["id"]).status_code == 200


def test_validate_dry_run(client):
    ids = mk_plots(client, {"P-1": (True, False), "P-2": (True, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["P-1"]: 1, ids["P-2"]: 2})
    b1 = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]]])
    assert publish(client, b1["id"]).status_code == 200
    b2 = new_batch(client, pid, mid, [[ids["P-1"]]])
    r = client.post(f"/batches/{b2['id']}/validate")
    assert r.status_code == 200 and r.json()["ok"] is False
    assert client.get(f"/batches/{b2['id']}").json()["status"] == "draft"  # 预检不改状态


# ---------------------------------------------------------------- 重提：部分行 / 合并

def test_derive_subset_and_merge(client):
    ids = mk_plots(client, {"P-1": (True, False), "P-2": (True, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["P-1"]: 3, ids["P-2"]: 4})

    # 批内自相矛盾：{P1,P2} 与 {P1}
    b = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]], [ids["P-1"]]])
    assert publish(client, b["id"]).status_code == 409
    r1, r2 = [row["row_id"] for row in b["rows"]]

    # 只发布部分行
    d1 = client.post(f"/batches/{b['id']}/derive", json={"keep_row_ids": [r1]})
    assert d1.status_code == 201, d1.text
    assert publish(client, d1.json()["id"]).status_code == 200

    # 两个单行分别都能推出 -> 拒绝；合并成一行后通过
    b2 = new_batch(client, pid, mid, [[ids["P-1"]], [ids["P-2"]]])
    assert publish(client, b2["id"]).status_code == 409
    g1, g2 = [row["row_id"] for row in b2["rows"]]
    d2 = client.post(f"/batches/{b2['id']}/derive", json={"merge_groups": [[g1, g2]]})
    assert d2.status_code == 201, d2.text
    merged = d2.json()
    assert merged["rows"][0]["plots"] == sorted([ids["P-1"], ids["P-2"]])
    assert merged["rows"][0]["value"] == 7  # 后台重新汇总
    assert publish(client, merged["id"]).status_code == 200


def test_derive_rejects_overlapping_merge(client):
    ids = mk_plots(client, {"P-1": (True, False), "P-2": (True, False),
                            "P-3": (True, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["P-1"]: 1, ids["P-2"]: 2, ids["P-3"]: 3})
    b = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]], [ids["P-2"], ids["P-3"]]])
    r1, r2 = [row["row_id"] for row in b["rows"]]
    r = client.post(f"/batches/{b['id']}/derive", json={"merge_groups": [[r1, r2]]})
    assert r.status_code == 400
    assert "互不重叠" in r.json()["detail"]


# ---------------------------------------------------------------- 更正链

def test_correction_flow_and_version_links(client):
    ids = mk_plots(client, {"P-1": (True, False), "P-2": (True, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["P-1"]: 3, ids["P-2"]: 4})
    b1 = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]]])
    assert publish(client, b1["id"]).status_code == 200
    old_pub = client.get("/public/rows").json()[0]
    assert old_pub["value"] == 7

    # 数据更正：v2 中 P-1 未变、P-2 变了；登记值冻结后只能走新版本
    r = client.post("/registrations", json=[{
        "plot_id": ids["P-1"], "material_id": mid, "period_id": pid,
        "version": 1, "qty": 99}])
    assert r.status_code == 409  # v1 已被公开批冻结
    register(client, pid, mid, 2, {ids["P-1"]: 3, ids["P-2"]: 9})

    b2 = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]]],
                   kind="correction", corrects_batch_id=b1["id"], data_version=2,
                   declared_unchanged=[ids["P-1"], ids["P-2"]])
    r = publish(client, b2["id"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["effective_unchanged"] == [ids["P-1"]]       # 声明且登记值不变
    assert body["declared_but_changed"] == [ids["P-2"]]      # 声明了但值变了 -> 两个未知量

    # 曾公开的值被保留，公开号不被覆盖
    feed = client.get("/public/rows").json()
    assert len(feed) == 2
    assert {row["value"] for row in feed} == {7, 12}
    assert client.get(f"/public/rows/{old_pub['public_no']}").json()["value"] == 7


def test_correction_transitive_identity(client):
    """同一性沿连续版本传递：v1~v2、v2~v3 未改动 => v1~v3 同一未知量。"""
    ids = mk_plots(client, {"P-1": (True, False), "P-2": (True, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["P-1"]: 3, ids["P-2"]: 4})
    b1 = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]]])
    assert publish(client, b1["id"]).status_code == 200

    register(client, pid, mid, 2, {ids["P-1"]: 3, ids["P-2"]: 9})
    b2 = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]]],
                   kind="correction", corrects_batch_id=b1["id"], data_version=2,
                   declared_unchanged=[ids["P-1"]])
    assert publish(client, b2["id"]).status_code == 200

    register(client, pid, mid, 3, {ids["P-1"]: 3, ids["P-2"]: 9})
    # v3 单行 {P-2}：P-2 在 v2~v3 声明未改动 -> 同一未知量被直接解出
    b3 = new_batch(client, pid, mid, [[ids["P-2"]]],
                   kind="correction", corrects_batch_id=b2["id"], data_version=3,
                   declared_unchanged=[ids["P-1"], ids["P-2"]])
    r = publish(client, b3["id"])
    assert r.status_code == 409
    derivable = r.json()["detail"]["derivable_plots"]
    got = {(d["plot_id"], tuple(d["versions"])) for d in derivable}
    # 单行 {P-2} 直接解出 P-2 在 v2~v3 的同一未知量（同一性跨版本传递）
    assert (ids["P-2"], (2, 3)) in got
    # 进而整个连通分量被解出：P-1 的 v1~v3 同一未知量、P-2 的 v1 未知量
    assert (ids["P-1"], (1, 2, 3)) in got
    assert (ids["P-2"], (1,)) in got

    # 重提为整行 {P-1,P-2} 则通过
    b4 = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]]],
                   kind="correction", corrects_batch_id=b2["id"], data_version=3,
                   declared_unchanged=[ids["P-1"], ids["P-2"]])
    assert publish(client, b4["id"]).status_code == 200


def test_declared_unchanged_tightens_check(client):
    """声明未改动会把跨版本未知量合并，从而可能使原本可发的批变成不可发。"""
    ids = mk_plots(client, {"P-1": (True, False), "P-2": (True, False),
                            "P-3": (True, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["P-1"]: 1, ids["P-2"]: 2, ids["P-3"]: 3})
    b1 = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]], [ids["P-1"], ids["P-3"]]])
    assert publish(client, b1["id"]).status_code == 200

    register(client, pid, mid, 2, {ids["P-1"]: 8, ids["P-2"]: 2, ids["P-3"]: 3})
    # 声明 P-2、P-3 未改动：x2 = (R1 - R2 + R3)/2 被解出 -> 拒绝
    b2 = new_batch(client, pid, mid, [[ids["P-2"], ids["P-3"]]],
                   kind="correction", corrects_batch_id=b1["id"], data_version=2,
                   declared_unchanged=[ids["P-2"], ids["P-3"]])
    r = publish(client, b2["id"])
    assert r.status_code == 409
    coefs = {c["coef"] for d in r.json()["detail"]["derivable_plots"]
             for c in d["coefficients"]}
    assert "1/2" in coefs or "-1/2" in coefs  # 有理系数

    # 不声明（按两个未知量处理）则通过 —— 只保证该线性规则
    b3 = new_batch(client, pid, mid, [[ids["P-2"], ids["P-3"]]],
                   kind="correction", corrects_batch_id=b1["id"], data_version=2,
                   declared_unchanged=[])
    r = publish(client, b3["id"])
    assert r.status_code == 200, r.text
    assert sorted(r.json()["undeclared_equal"]) == sorted([ids["P-2"], ids["P-3"]])


def test_correction_validation(client):
    ids = mk_plots(client, {"P-1": (True, False), "P-2": (True, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["P-1"]: 1, ids["P-2"]: 2})
    b1 = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]]])
    draft = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]]])

    # 不能更正未公开的批
    r = client.post("/batches", json={
        "period_id": pid, "material_id": mid, "kind": "correction",
        "corrects_batch_id": draft["id"], "data_version": 2,
        "rows": [{"plots": [ids["P-1"], ids["P-2"]]}]})
    assert r.status_code == 409

    assert publish(client, b1["id"]).status_code == 200
    register(client, pid, mid, 2, {ids["P-1"]: 1, ids["P-2"]: 2})

    # 数据版本必须大于被更正批
    r = client.post("/batches", json={
        "period_id": pid, "material_id": mid, "kind": "correction",
        "corrects_batch_id": b1["id"], "data_version": 1,
        "rows": [{"plots": [ids["P-1"], ids["P-2"]]}]})
    assert r.status_code == 400

    # 更正行可通过 replaces 追溯到旧批的公开号
    old_row_id = client.get("/public/rows").json()[0]["row_id"]
    r = client.post("/batches", json={
        "period_id": pid, "material_id": mid, "kind": "correction",
        "corrects_batch_id": b1["id"], "data_version": 2,
        "rows": [{"plots": [ids["P-1"], ids["P-2"]], "replaces": [old_row_id]}]})
    assert r.status_code == 201, r.text
    assert r.json()["rows"][0]["replaces"] == [
        client.get("/public/rows").json()[0]["public_no"]]

    # replaces 引用不属于被更正批的行 -> 400
    r = client.post("/batches", json={
        "period_id": pid, "material_id": mid, "kind": "correction",
        "corrects_batch_id": b1["id"], "data_version": 3,
        "rows": [{"plots": [ids["P-1"], ids["P-2"]], "replaces": [99999]}]})
    assert r.status_code == 400


def test_published_batch_cannot_be_republished_or_overwritten(client):
    ids = mk_plots(client, {"P-1": (True, False), "P-2": (True, False)})
    pid, mid = mk_scope(client)
    register(client, pid, mid, 1, {ids["P-1"]: 1, ids["P-2"]: 2})
    b1 = new_batch(client, pid, mid, [[ids["P-1"], ids["P-2"]]])
    assert publish(client, b1["id"]).status_code == 200
    r = publish(client, b1["id"])
    assert r.status_code == 409  # 已公开，不可改写


# ---------------------------------------------------------------- 并发

def test_concurrent_publish_at_most_one_commits(tmp_path):
    """两个管理员并发分别通过、合起来违法时，最多一个提交。"""
    app = create_app(str(tmp_path / "race.db"))
    with TestClient(app) as c:
        ids = mk_plots(c, {"P-1": (True, False), "P-2": (True, False),
                           "P-3": (True, False)})
        pid, mid = mk_scope(c)
        register(c, pid, mid, 1, {ids["P-1"]: 1, ids["P-2"]: 2, ids["P-3"]: 3})
        # A 单独合法，B 单独合法；A∪B 推出全部三个地块
        ba = new_batch(c, pid, mid, [[ids["P-1"], ids["P-2"], ids["P-3"]]])
        bb = new_batch(c, pid, mid, [[ids["P-1"], ids["P-2"]],
                                     [ids["P-2"], ids["P-3"]]])

    results = {}

    def attempt(name, batch_id):
        with TestClient(app) as c:
            results[name] = c.post(f"/batches/{batch_id}/publish").status_code

    t1 = threading.Thread(target=attempt, args=("A", ba["id"]))
    t2 = threading.Thread(target=attempt, args=("B", bb["id"]))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert sorted(results.values()) == [200, 409]
    with TestClient(app) as c:
        published = [b for b in c.get("/batches").json() if b["status"] == "published"]
        assert len(published) == 1  # 最多一个提交
