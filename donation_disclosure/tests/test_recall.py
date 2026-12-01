"""配箱后的定向召回后台：端到端业务验证。

覆盖：追溯批的批内位置号、跨批配箱与交集地块、只取可发放位置、
同一位置只能取一次、幂等配箱与同号冲突、配箱使预约下降时整单拒绝、
召回命中现存批号/位置与已交付交付号、重叠通知与解除、柜台隔离独立生效、
按位置号升序交付并记录实际位置、位置号在移库/交付后保持原值、
未启用追溯批照常使用、并发一致且失败不留部分状态。
"""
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

def mk_plot(client, code):
    r = client.post("/plots", json={"code": code})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def mk_material(client, name="大米"):
    r = client.post("/materials", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def mk_stock(client, mid, qty, plots, traceable=False):
    r = client.post("/counter/stock-batches", json={
        "material_id": mid, "qty": qty, "plot_ids": plots,
        "traceable": traceable})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def reserve(client, order_no, plot_id, mid, qty):
    return client.post("/counter/reservations", json={
        "order_no": order_no, "plot_id": plot_id,
        "material_id": mid, "qty": qty})


def view(client, order_no):
    r = client.get(f"/counter/reservations/{order_no}")
    assert r.status_code == 200, r.text
    return r.json()


def stock(client, batch_id):
    r = client.get(f"/counter/stock-batches/{batch_id}")
    assert r.status_code == 200, r.text
    return r.json()


def deliver(client, delivery_no, order_no, lines):
    return client.post("/counter/deliveries", json={
        "delivery_no": delivery_no, "order_no": order_no,
        "lines": [{"batch_id": b, "qty": q} for b, q in lines]})


def pack(client, pack_no, lines, batch_no=None):
    body = {"pack_no": pack_no,
            "lines": [{"batch_id": b, "pos_start": a, "pos_end": c}
                      for b, a, c in lines]}
    if batch_no is not None:
        body["batch_no"] = batch_no
    return client.post("/counter/packs", json=body)


def recall(client, notice_no, origin, a, b):
    return client.post("/counter/recalls", json={
        "notice_no": notice_no, "origin_batch_id": origin,
        "pos_start": a, "pos_end": b})


# ---------------------------------------------------------------- 追溯入库与视图

def test_traceable_intake_positions(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    b = mk_stock(client, m, 100, [p1], traceable=True)
    s = stock(client, b)
    assert s["traceable"] is True
    assert s["qty_total"] == s["qty_on_hand"] == s["qty_distributable"] == 100
    assert s["present_positions"] == [[1, 100]]
    assert s["distributable_positions"] == [[1, 100]]
    assert s["recall_suspended_positions"] == []


def test_plain_batches_still_work(client):
    """未启用追溯的批号照常入库、预约、交付，凭据不含位置字段。"""
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    b = mk_stock(client, m, 5, [p1])
    assert stock(client, b)["traceable"] is False
    assert reserve(client, "A", p1, m, 5).status_code == 201
    r = deliver(client, "D1", "A", [(b, 3)])
    assert r.status_code == 201, r.text
    assert r.json()["lines"] == [{"batch_id": b, "qty": 3}]
    assert stock(client, b)["qty_on_hand"] == 2


# ---------------------------------------------------------------- 配箱

def test_pack_moves_positions_and_continues_tracing(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    b1 = mk_stock(client, m, 10, [p1], traceable=True)
    b2 = mk_stock(client, m, 10, [p1], traceable=True)

    r = pack(client, "PK-1", [(b1, 1, 3), (b2, 5, 6)])
    assert r.status_code == 201, r.text
    body = r.json()
    nb = body["new_batch_id"]
    assert body["qty_total"] == 5
    assert body["lines"][0] == {
        "seq": 1, "source_batch_id": b1, "pos_start": 1, "pos_end": 3,
        "new_pos_start": 1, "new_pos_end": 3}
    assert body["lines"][1]["new_pos_start"] == 4
    assert body["lines"][1]["new_pos_end"] == 5

    # 货从来源批移到新箱；位置号保持原值
    assert stock(client, b1)["present_positions"] == [[4, 10]]
    assert stock(client, b1)["qty_on_hand"] == 7
    assert stock(client, b2)["present_positions"] == [[1, 4], [7, 10]]
    assert stock(client, b2)["qty_on_hand"] == 8
    nbv = stock(client, nb)
    assert nbv["present_positions"] == [[1, 5]]
    assert nbv["traceable"] is True and nbv["qty_on_hand"] == 5

    # 新箱可以继续拆分配箱
    r = pack(client, "PK-2", [(nb, 2, 4)])
    assert r.status_code == 201, r.text
    assert r.json()["qty_total"] == 3
    assert stock(client, nb)["present_positions"] == [[1, 1], [5, 5]]


def test_pack_position_taken_once(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    b1 = mk_stock(client, m, 10, [p1], traceable=True)
    assert pack(client, "PK-1", [(b1, 1, 4)]).status_code == 201
    # 同一位置再取 -> 409
    r = pack(client, "PK-2", [(b1, 3, 5)])
    assert r.status_code == 409
    # 同一次配箱里重复取同一位置 -> 400
    assert pack(client, "PK-3", [(b1, 6, 8), (b1, 7, 9)]).status_code == 400
    # 越界 -> 400
    assert pack(client, "PK-4", [(b1, 9, 11)]).status_code == 400
    # 失败不残留任何新箱或移库
    assert stock(client, b1)["qty_on_hand"] == 6
    assert len(client.get("/counter/packs").json()) == 1


def test_pack_requires_traceable_and_same_material(client):
    p1 = mk_plot(client, "P-1")
    m, m2 = mk_material(client, "大米"), mk_material(client, "口罩")
    plain = mk_stock(client, m, 5, [p1])
    tr = mk_stock(client, m, 5, [p1], traceable=True)
    other = mk_stock(client, m2, 5, [p1], traceable=True)
    assert pack(client, "PK-1", [(plain, 1, 1)]).status_code == 400
    assert pack(client, "PK-1", [(tr, 1, 1), (other, 1, 1)]).status_code == 400
    assert pack(client, "PK-1", [(9999, 1, 1)]).status_code == 404


def test_pack_plot_intersection(client):
    p1, p2 = mk_plot(client, "P-1"), mk_plot(client, "P-2")
    m = mk_material(client)
    b1 = mk_stock(client, m, 5, [p1, p2], traceable=True)
    b2 = mk_stock(client, m, 5, [p1], traceable=True)
    b3 = mk_stock(client, m, 5, [p2], traceable=True)
    # 交集 {p1}
    r = pack(client, "PK-1", [(b1, 1, 2), (b2, 1, 2)])
    assert r.status_code == 201
    assert r.json()["plot_ids"] == [p1]
    # 交集为空 -> 整单拒绝（临时入库一个只允许 P-3 的同物资追溯批）
    p3 = mk_plot(client, "P-3")
    b4 = mk_stock(client, m, 5, [p3], traceable=True)
    r = pack(client, "PK-2", [(b1, 3, 4), (b4, 1, 2)])
    assert r.status_code == 409
    assert "交集为空" in r.json()["detail"]
    # 单一来源的箱沿用该来源地块
    r = pack(client, "PK-3", [(b3, 1, 2)])
    assert r.status_code == 201
    assert r.json()["plot_ids"] == [p2]


def test_pack_guard_breaks_reservation(client):
    """配箱收窄地块范围会让已有预约无法兑现时整单拒绝。"""
    p1, p2 = mk_plot(client, "P-1"), mk_plot(client, "P-2")
    m = mk_material(client)
    b1 = mk_stock(client, m, 5, [p1, p2], traceable=True)
    assert reserve(client, "A", p2, m, 3).status_code == 201   # 只能靠 b1 的 p2
    # 把 b1 中唯一可用于 p2 的货挪进只允许 p1 的新箱
    b2 = mk_stock(client, m, 5, [p1], traceable=True)
    r = pack(client, "PK-1", [(b1, 1, 3), (b2, 1, 1)])
    assert r.status_code == 409
    assert r.json()["detail"]["orders_broken"] == ["A"]
    # 整单回滚
    assert stock(client, b1)["qty_on_hand"] == 5
    assert len(client.get("/counter/packs").json()) == 0
    assert view(client, "A")["qty_claimable"] == 3


def test_pack_idempotent_and_conflict(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    b1 = mk_stock(client, m, 10, [p1], traceable=True)
    r = pack(client, "PK-1", [(b1, 1, 3)], batch_no="BOX-1")
    assert r.status_code == 201
    first = r.json()
    assert first["new_batch_no"] == "BOX-1"

    r = pack(client, "PK-1", [(b1, 1, 3)], batch_no="BOX-1")
    assert r.status_code == 200
    again = r.json()
    assert again["idempotent_replay"] is True
    assert again["new_batch_id"] == first["new_batch_id"]
    assert stock(client, b1)["qty_on_hand"] == 7   # 不重复移库

    assert pack(client, "PK-1", [(b1, 1, 4)], batch_no="BOX-1").status_code == 409
    assert pack(client, "PK-1", [(b1, 1, 3)]).status_code == 409    # 新箱批号不同
    assert pack(client, "PK-2", [(b1, 4, 6)], batch_no="BOX-1").status_code == 409


def test_pack_rejects_quarantined_source(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    b1 = mk_stock(client, m, 10, [p1], traceable=True)
    client.post(f"/counter/stock-batches/{b1}/quarantine")
    assert pack(client, "PK-1", [(b1, 1, 2)]).status_code == 409


def test_pack_rejects_range_overlapping_recalled_positions(client):
    """取货区间只要含召回停发位置就整单拒绝，不能只取区间内可发放的部分。"""
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    b1 = mk_stock(client, m, 10, [p1], traceable=True)
    assert recall(client, "RC-1", b1, 4, 6).status_code == 201
    r = pack(client, "PK-1", [(b1, 3, 7)])          # 跨 4..6
    assert r.status_code == 409
    assert r.json()["detail"]["distributable_positions"] == [[1, 3], [7, 10]]
    # 整单回滚：来源批位置不变，没有新箱
    assert stock(client, b1)["present_positions"] == [[1, 10]]
    assert client.get("/counter/packs").json() == []
    # 全在可发放区内则成功
    assert pack(client, "PK-2", [(b1, 1, 3)]).status_code == 201


# ---------------------------------------------------------------- 召回

def test_recall_blocks_positions_across_packs(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    root = mk_stock(client, m, 20, [p1], traceable=True)
    # 把 root 的 1..10 配成一箱
    r = pack(client, "PK-1", [(root, 1, 10)])
    box = r.json()["new_batch_id"]
    # 再从箱里拆出 3..6 到第二箱
    r = pack(client, "PK-2", [(box, 3, 6)])
    box2 = r.json()["new_batch_id"]

    assert reserve(client, "A", p1, m, 20).status_code == 201
    before = view(client, "A")["qty_claimable"]

    # 召回 root 的 2..5
    r = recall(client, "RC-1", root, 2, 5)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "active"

    affected = {b["batch_id"]: b for b in body["affected_batches"]}
    # root 1..10 已被移走，只剩 11..20；召回 2..5 不命中 root 本身
    assert root not in affected
    # box（原 root 1..10；3..6 已再拆出，现存 1,2,7..10）：命中 root 2..5 -> box 位置 2
    assert affected[box]["positions"] == [[2, 2]]
    # box2（原 root 3..6）：命中 3..5 -> box2 位置 1..3
    assert affected[box2]["positions"] == [[1, 3]]

    # 可发放量与库存视图同步减少
    assert stock(client, root)["qty_distributable"] == 10
    assert stock(client, box)["recall_suspended_positions"] == [[2, 2]]
    assert stock(client, box2)["recall_suspended_positions"] == [[1, 3]]
    # 预约可领量按柜台规则重算：共停发 1 + 3 = 4 件
    assert view(client, "A")["qty_claimable"] == before - 4


def test_recall_overlap_and_lift(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    root = mk_stock(client, m, 10, [p1], traceable=True)
    assert reserve(client, "A", p1, m, 10).status_code == 201
    assert recall(client, "RC-1", root, 1, 5).status_code == 201
    assert recall(client, "RC-2", root, 3, 8).status_code == 201
    assert view(client, "A")["qty_claimable"] == 2        # 停发 1..8
    assert stock(client, root)["recall_suspended_positions"] == [[1, 8]]

    # 解除 RC-1：3..5 仍受 RC-2 约束，继续停发
    r = client.post("/counter/recalls/RC-1/lift")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "lifted"
    assert stock(client, root)["recall_suspended_positions"] == [[3, 8]]
    # 停发 3..8 后仍可发 1,2,9,10，共 4 件
    assert view(client, "A")["qty_claimable"] == 4

    assert client.post("/counter/recalls/RC-1/lift").status_code == 409
    assert client.post("/counter/recalls/RX/lift").status_code == 404

    # 再解除 RC-2：全部恢复
    client.post("/counter/recalls/RC-2/lift")
    assert stock(client, root)["recall_suspended_positions"] == []
    assert view(client, "A")["qty_claimable"] == 10


def test_recall_does_not_touch_quarantine(client):
    """柜台整批隔离与召回各自独立生效。"""
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    root = mk_stock(client, m, 10, [p1], traceable=True)
    assert reserve(client, "A", p1, m, 10).status_code == 201
    assert recall(client, "RC-1", root, 1, 3).status_code == 201
    assert view(client, "A")["qty_claimable"] == 7
    client.post(f"/counter/stock-batches/{root}/quarantine")
    assert view(client, "A")["qty_claimable"] == 0
    assert stock(client, root)["recall_suspended_positions"] == [[1, 3]]
    client.post(f"/counter/stock-batches/{root}/unquarantine")
    assert view(client, "A")["qty_claimable"] == 7
    # 解隔离后召回仍然有效：可发集中在 4..10
    assert stock(client, root)["distributable_positions"] == [[4, 10]]


def test_recall_validation_and_idempotency(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    plain = mk_stock(client, m, 5, [p1])
    root = mk_stock(client, m, 10, [p1], traceable=True)
    box = pack(client, "PK-1", [(root, 1, 2)]).json()["new_batch_id"]

    assert recall(client, "RC-1", plain, 1, 2).status_code == 400   # 非追溯批
    assert recall(client, "RC-1", box, 1, 1).status_code == 400     # 必须指最初入库批
    # 配箱新箱不是最初入库批
    assert stock(client, box)["pack_id"] is not None
    assert recall(client, "RC-1", 9999, 1, 1).status_code == 404
    assert recall(client, "RC-1", root, 2, 1).status_code == 400   # 起 > 止
    assert recall(client, "RC-1", root, 1, 11).status_code == 400  # 超出批范围
    assert client.get("/counter/recalls").json() == []

    r = recall(client, "RC-1", root, 1, 2)
    assert r.status_code == 201
    first = r.json()
    r = recall(client, "RC-1", root, 1, 2)
    assert r.status_code == 200 and r.json()["idempotent_replay"] is True
    assert r.json()["created_at"] == first["created_at"]
    # 同号改内容 -> 409
    assert recall(client, "RC-1", root, 1, 3).status_code == 409


def test_recall_reports_affected_deliveries(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    root = mk_stock(client, m, 10, [p1], traceable=True)
    box = pack(client, "PK-1", [(root, 1, 4)]).json()["new_batch_id"]
    assert reserve(client, "A", p1, m, 10).status_code == 201

    # 从 box 交付 3 件（位置 1..3），再从 root 交付 2 件（位置 5..6）
    r = deliver(client, "D1", "A", [(box, 3)])
    assert r.status_code == 201, r.text
    assert r.json()["lines"][0]["positions"] == [[1, 3]]
    r = deliver(client, "D2", "A", [(root, 2)])
    assert r.status_code == 201, r.text
    assert r.json()["lines"][0]["positions"] == [[5, 6]]

    # 召回 root 的 2..5：D1 交付了 root 2..3（box 位置 2..3）命中 2 件；
    # D2 交付 root 位置 5..6 命中 5 一件
    body = recall(client, "RC-1", root, 2, 5).json()
    by_no = {d["delivery_no"]: d for d in body["affected_deliveries"]}
    assert by_no["D1"]["qty"] == 2
    assert by_no["D2"]["qty"] == 1
    assert by_no["D1"]["order_no"] == "A"
    line = by_no["D1"]["lines"][0]
    assert line["batch_id"] == box and line["qty"] == 2
    assert line["positions"] == [[2, 3]]

    # 已交付位置不受召回影响；后续不能再交付停发位置
    assert stock(client, root)["present_positions"] == [[7, 10]]
    assert stock(client, box)["present_positions"] == [[4, 4]]
    # 剩余可领 = 各现存可发放位置之和：root 7..10 共 4 件；box 位置 4
    # 对应最初入库位置 4，已被召回停发，不能领。
    assert view(client, "A")["qty_claimable"] == 4


def test_recall_can_lift_back_delivered_positions(client):
    """解除通知后可发放位置只恢复现存位置，已交付位置不复现。"""
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    root = mk_stock(client, m, 6, [p1], traceable=True)
    assert reserve(client, "A", p1, m, 6).status_code == 201
    assert deliver(client, "D1", "A", [(root, 2)]).status_code == 201  # 位置 1..2
    recall(client, "RC-1", root, 1, 4)
    assert stock(client, root)["distributable_positions"] == [[5, 6]]
    client.post("/counter/recalls/RC-1/lift")
    assert stock(client, root)["distributable_positions"] == [[3, 6]]


# ---------------------------------------------------------------- 交付位置与升序取货

def test_traceable_delivery_ascending_positions(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    root = mk_stock(client, m, 10, [p1], traceable=True)
    # 取走 1..2 到箱，并在 root 上停发 3..4
    pack(client, "PK-1", [(root, 1, 2)])
    recall(client, "RC-1", root, 3, 4)
    assert reserve(client, "A", p1, m, 8).status_code == 201
    # 从 root 交付 4 件：可发位置 5..10，按升序取 5..8
    r = deliver(client, "D1", "A", [(root, 4)])
    assert r.status_code == 201, r.text
    assert r.json()["lines"][0]["positions"] == [[5, 8]]
    # 位置号保持原值；停发位置仍现存但不可发
    assert stock(client, root)["present_positions"] == [[3, 4], [9, 10]]
    assert stock(client, root)["distributable_positions"] == [[9, 10]]
    # 凭据可查
    got = client.get("/counter/deliveries/D1").json()
    assert got["lines"][0]["positions"] == [[5, 8]]


def test_delivery_skips_recall_and_cannot_exceed(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    root = mk_stock(client, m, 10, [p1], traceable=True)
    recall(client, "RC-1", root, 8, 10)
    assert reserve(client, "A", p1, m, 7).status_code == 201
    # 单次只能取 7 件
    assert deliver(client, "D1", "A", [(root, 8)]).status_code == 409
    r = deliver(client, "D1", "A", [(root, 7)])
    assert r.status_code == 201
    assert r.json()["lines"][0]["positions"] == [[1, 7]]
    assert stock(client, root)["present_positions"] == [[8, 10]]   # 停发位置仍在站内
    assert stock(client, root)["distributable_positions"] == []


# ---------------------------------------------------------------- 并发

def test_concurrent_packs_same_positions(tmp_path):
    """并发配箱争同一位置：最多一个成功，失败不留部分移库。"""
    app = create_app(str(tmp_path / "race.db"))
    with TestClient(app) as c:
        p1 = mk_plot(c, "P-1")
        m = mk_material(c)
        root = mk_stock(c, m, 10, [p1], traceable=True)

    results = {}

    def attempt(name):
        with TestClient(app) as c:
            results[name] = pack(c, name, [(root, 1, 6)]).status_code

    threads = [threading.Thread(target=attempt, args=(f"PK-{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results.values()) == [201, 409]
    with TestClient(app) as c:
        assert stock(c, root)["qty_on_hand"] == 4
        assert len(c.get("/counter/packs").json()) == 1
        # 成功的新箱恰好有 6 件
        assert sum(p["qty_total"] for p in c.get("/counter/packs").json()) == 6


def test_concurrent_recall_and_delivery(tmp_path):
    """召回与交付并发：按串行次序生效，失败不留部分交付。"""
    app = create_app(str(tmp_path / "race.db"))
    with TestClient(app) as c:
        p1 = mk_plot(c, "P-1")
        m = mk_material(c)
        root = mk_stock(c, m, 10, [p1], traceable=True)
        assert reserve(c, "A", p1, m, 10).status_code == 201

    results = {}

    def do_recall():
        with TestClient(app) as c:
            results["recall"] = recall(c, "RC-1", root, 1, 5).status_code

    def do_deliver():
        with TestClient(app) as c:
            results["deliver"] = deliver(c, "D1", "A", [(root, 6)]).status_code

    t1 = threading.Thread(target=do_recall)
    t2 = threading.Thread(target=do_deliver)
    t1.start(); t2.start(); t1.join(); t2.join()

    assert results["recall"] == 201
    assert results["deliver"] in (201, 409)
    with TestClient(app) as c:
        s = stock(c, root)
        if results["deliver"] == 201:   # 交付先取 1..6，召回只能停发仍现存的 7..10 中 1..5 -> 部分
            assert s["present_positions"] == [[7, 10]]
            assert s["recall_suspended_positions"] == []
        else:                            # 召回先停发 1..5，剩余可发 6..10 不足 6 件
            assert s["present_positions"] == [[1, 10]]
            assert s["recall_suspended_positions"] == [[1, 5]]
        d = c.get("/counter/deliveries/D1")
        assert (d.status_code == 200) == (results["deliver"] == 201)


def test_concurrent_delivery_and_lift(client):
    """顺序可确定：交付后解除召回只恢复仍现存的位置。"""
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    root = mk_stock(client, m, 8, [p1], traceable=True)
    assert reserve(client, "A", p1, m, 8).status_code == 201
    recall(client, "RC-1", root, 1, 4)
    assert deliver(client, "D1", "A", [(root, 2)]).status_code == 201  # 取 5..6
    client.post("/counter/recalls/RC-1/lift")
    assert stock(client, root)["present_positions"] == [[1, 4], [7, 8]]
    assert stock(client, root)["recall_suspended_positions"] == []
    assert view(client, "A")["qty_claimable"] == 6


# ---------------------------------------------------------------- 既有报销不受影响

def test_reimbursement_still_works_with_traceable(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    root = mk_stock(client, m, 10, [p1], traceable=True)
    assert reserve(client, "A", p1, m, 5).status_code == 201
    assert deliver(client, "D1", "A", [(root, 3)]).status_code == 201
    acc = client.post("/reimbursement/accounts", json={
        "code": "F1", "budget_cents": 10000, "per_item_cents": 100,
        "material_ids": [m], "plot_ids": [p1]}).json()
    r = client.post("/reimbursement/claims", json={
        "claim_no": "C1", "account_id": acc["id"],
        "lines": [{"delivery_no": "D1", "batch_id": root, "qty": 3}]})
    assert r.status_code == 201, r.text
    assert r.json()["total_qty"] == 3


# ---------------------------------------------------------------- 规模：不逐件增长

def test_large_contiguous_ranges_are_interval_based(client):
    """百万件连续编号：入库/配箱/召回/交付都以区间为单位完成。"""
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    n = 1_000_000
    root = mk_stock(client, m, n, [p1], traceable=True)
    r = pack(client, "PK-1", [(root, 250_001, 750_000)])
    assert r.status_code == 201, r.text
    box = r.json()["new_batch_id"]
    assert r.json()["qty_total"] == 500_000
    # 区间条数保持常数级，而不是 50 万行
    s = stock(client, box)
    assert len(s["present_positions"]) == 1
    body = recall(client, "RC-1", root, 100_000, 300_000).json()
    assert len(body["affected_batches"]) == 2
    for b in body["affected_batches"]:
        assert len(b["positions"]) <= 2
    assert stock(client, box)["qty_distributable"] == 500_000 - 50_000
