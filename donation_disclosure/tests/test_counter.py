"""站点单场发放后台的端到端业务验证。

覆盖：全量承诺准入、多批号合供、隔离/解除后的按序恢复、取消释放、
分次交付与凭据、交付保护（换批号重试）、幂等交付、并发串行化、
以及发放数据不进入公示。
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


def mk_stock(client, mid, qty, plots):
    r = client.post("/counter/stock-batches",
                    json={"material_id": mid, "qty": qty, "plot_ids": plots})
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


# ---------------------------------------------------------------- 预约准入

def test_reservation_full_commit_or_reject(client):
    p1, p2 = mk_plot(client, "P-1"), mk_plot(client, "P-2")
    m = mk_material(client)
    mk_stock(client, m, 10, [p1, p2])

    r = reserve(client, "A", p1, m, 6)
    assert r.status_code == 201, r.text
    a = r.json()
    assert (a["qty_requested"], a["qty_delivered"],
            a["qty_claimable"], a["qty_backordered"]) == (6, 0, 6, 0)

    # 只剩 4 件可承诺：要 5 件被拒，并告知当前可承诺量
    r = reserve(client, "B", p2, m, 5)
    assert r.status_code == 409
    assert r.json()["detail"]["qty_committable"] == 4
    # 拒绝不留痕迹
    assert client.get("/counter/reservations/B").status_code == 404

    assert reserve(client, "B", p2, m, 4).status_code == 201
    assert view(client, "B")["qty_claimable"] == 4
    # 库存被两单承诺占满
    assert reserve(client, "C", p1, m, 1).status_code == 409


def test_multiple_batches_combine_for_one_order(client):
    """不同批号可以合供一单，预约时无需指定批号。"""
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    mk_stock(client, m, 3, [p1])
    mk_stock(client, m, 4, [p1])
    r = reserve(client, "A", p1, m, 7)
    assert r.status_code == 201
    assert r.json()["qty_claimable"] == 7


def test_reservation_respects_donor_plot_scope(client):
    """批号只能供捐赠方允许的地块；新预约不得挤占旧预约的可领量。"""
    p1, p2 = mk_plot(client, "P-1"), mk_plot(client, "P-2")
    m = mk_material(client)
    b1 = mk_stock(client, m, 5, [p1])        # 只能供 P-1
    mk_stock(client, m, 5, [p1, p2])         # 两块地都可供
    assert reserve(client, "A", p2, m, 5).status_code == 201   # 占第二个批号
    # P-1 再要 6 件：b1 剩 5 + 另一批已被 A 的承诺占住 -> 只能承诺 5
    r = reserve(client, "B", p1, m, 6)
    assert r.status_code == 409
    assert r.json()["detail"]["qty_committable"] == 5
    assert reserve(client, "B", p1, m, 5).status_code == 201
    assert view(client, "A")["qty_claimable"] == 5   # 旧预约不受影响
    assert stock(client, b1)["qty_on_hand"] == 5     # 承诺不扣实存


def test_reservation_validation(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    mk_stock(client, m, 5, [p1])
    assert reserve(client, "A", 9999, m, 1).status_code == 404      # 地块不存在
    assert reserve(client, "A", p1, 9999, 1).status_code == 404     # 物资不存在
    assert reserve(client, "A", p1, m, 0).status_code == 422        # 件数非正
    assert reserve(client, "A", p1, m, 2).status_code == 201
    assert reserve(client, "A", p1, m, 1).status_code == 409        # 单号重复
    # 只登记业务单号：住户字段被 extra='forbid' 拒绝
    r = client.post("/counter/reservations", json={
        "order_no": "B", "plot_id": p1, "material_id": m, "qty": 1,
        "resident_name": "张三"})
    assert r.status_code == 422


# ---------------------------------------------------------------- 隔离 / 解除隔离

def test_quarantine_and_restore_in_reservation_order(client):
    p1, p2 = mk_plot(client, "P-1"), mk_plot(client, "P-2")
    m = mk_material(client)
    b1 = mk_stock(client, m, 8, [p1, p2])
    b2 = mk_stock(client, m, 4, [p1, p2])
    assert reserve(client, "A", p1, m, 6).status_code == 201
    assert reserve(client, "B", p2, m, 6).status_code == 201

    # 隔离 b2：只剩 8 件，按预约成功顺序 A 先拿满，B 落到 2、待补货 4
    r = client.post(f"/counter/stock-batches/{b2}/quarantine")
    assert r.status_code == 200, r.text
    assert r.json()["backordered_orders"] == [
        {"order_no": "B", "qty_backordered": 4}]
    assert view(client, "A")["qty_claimable"] == 6
    assert (view(client, "B")["qty_claimable"],
            view(client, "B")["qty_backordered"]) == (2, 4)
    # 重复隔离 -> 409；隔离不动实存
    assert client.post(f"/counter/stock-batches/{b2}/quarantine").status_code == 409
    assert stock(client, b2)["qty_on_hand"] == 4

    # 新入库一个只允许 P-2 的批号：先补 B 的缺口
    mk_stock(client, m, 4, [p2])
    assert view(client, "B")["qty_claimable"] == 6
    assert view(client, "A")["qty_claimable"] == 6

    # 隔离 b1：A 无源可领，B 仍有自己的 4 件
    r = client.post(f"/counter/stock-batches/{b1}/quarantine")
    assert {o["order_no"]: o["qty_backordered"]
            for o in r.json()["backordered_orders"]} == {"A": 6, "B": 2}
    assert view(client, "A")["qty_claimable"] == 0
    assert view(client, "B")["qty_claimable"] == 4

    # 解除隔离：按顺序恢复承诺
    r = client.post(f"/counter/stock-batches/{b1}/unquarantine")
    assert r.status_code == 200
    assert r.json()["backordered_orders"] == []
    assert view(client, "A")["qty_claimable"] == 6
    assert view(client, "B")["qty_claimable"] == 6
    assert client.post(
        f"/counter/stock-batches/{b1}/unquarantine").status_code == 409


def test_quarantine_unknown_batch(client):
    assert client.post("/counter/stock-batches/999/quarantine").status_code == 404
    assert client.post("/counter/stock-batches/999/unquarantine").status_code == 404


# ---------------------------------------------------------------- 取消

def test_cancel_releases_stock_and_zeroes_claim(client):
    p1, p2 = mk_plot(client, "P-1"), mk_plot(client, "P-2")
    m = mk_material(client)
    mk_stock(client, m, 10, [p1, p2])
    assert reserve(client, "A", p1, m, 10).status_code == 201
    assert reserve(client, "B", p2, m, 5).status_code == 409

    r = client.post("/counter/reservations/A/cancel")
    assert r.status_code == 200, r.text
    a = r.json()
    assert a["status"] == "cancelled"
    assert (a["qty_claimable"], a["qty_backordered"]) == (0, 0)

    # 释放出来的库存可补给其他预约
    assert reserve(client, "B", p2, m, 5).status_code == 201
    assert view(client, "B")["qty_claimable"] == 5

    assert client.post("/counter/reservations/B/cancel").status_code == 200
    assert client.post("/counter/reservations/B/cancel").status_code == 409
    assert client.post("/counter/reservations/NOPE/cancel").status_code == 404


def test_cancel_keeps_delivered_part(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    b1 = mk_stock(client, m, 10, [p1])
    assert reserve(client, "A", p1, m, 10).status_code == 201
    assert deliver(client, "D1", "A", [(b1, 4)]).status_code == 201

    a = client.post("/counter/reservations/A/cancel").json()
    assert a["qty_delivered"] == 4          # 已交付部分保留
    assert (a["qty_claimable"], a["qty_backordered"]) == (0, 0)
    assert stock(client, b1)["qty_on_hand"] == 6   # 取消不回充实存


# ---------------------------------------------------------------- 交付

def test_partial_deliveries_and_receipt(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    b1 = mk_stock(client, m, 5, [p1])
    b2 = mk_stock(client, m, 5, [p1])
    assert reserve(client, "A", p1, m, 8).status_code == 201

    r = deliver(client, "D1", "A", [(b1, 3), (b2, 2)])
    assert r.status_code == 201, r.text
    receipt = r.json()
    assert receipt["total_qty"] == 5
    assert {l["batch_id"]: l["qty"] for l in receipt["lines"]} == {b1: 3, b2: 2}
    a = view(client, "A")
    assert (a["qty_delivered"], a["qty_claimable"], a["qty_backordered"]) == (5, 3, 0)
    assert stock(client, b1)["qty_on_hand"] == 2
    assert stock(client, b2)["qty_on_hand"] == 3

    # 凭据可查询
    got = client.get("/counter/deliveries/D1")
    assert got.status_code == 200 and got.json() == receipt
    lst = client.get("/counter/deliveries", params={"order_no": "A"}).json()
    assert [d["delivery_no"] for d in lst] == ["D1"]

    # 超出当前可领 -> 409；换成可领量内 -> 201
    assert deliver(client, "D2", "A", [(b2, 4)]).status_code == 409
    r = deliver(client, "D2", "A", [(b2, 3)])
    assert r.status_code == 201
    a = view(client, "A")
    assert (a["qty_delivered"], a["qty_claimable"]) == (8, 0)


def test_delivery_rejects_unqualified_batches(client):
    p1, p2 = mk_plot(client, "P-1"), mk_plot(client, "P-2")
    m, m2 = mk_material(client, "大米"), mk_material(client, "口罩")
    b1 = mk_stock(client, m, 5, [p1])
    b_other_material = mk_stock(client, m2, 5, [p1])
    b_other_plot = mk_stock(client, m, 5, [p2])
    b_quarantined = mk_stock(client, m, 5, [p1])
    client.post(f"/counter/stock-batches/{b_quarantined}/quarantine")
    assert reserve(client, "A", p1, m, 5).status_code == 201

    assert deliver(client, "D1", "NOPE", [(b1, 1)]).status_code == 404
    assert deliver(client, "D1", "A", [(9999, 1)]).status_code == 404
    assert deliver(client, "D1", "A", [(b_other_material, 1)]).status_code == 400
    assert deliver(client, "D1", "A", [(b_other_plot, 1)]).status_code == 400
    assert deliver(client, "D1", "A", [(b_quarantined, 1)]).status_code == 409
    assert deliver(client, "D1", "A", [(b1, 6)]).status_code == 409   # 实存不足
    assert deliver(client, "D1", "A", [(b1, 1), (b1, 1)]).status_code == 400  # 重复批号
    # 失败的交付不占用交付号、不扣实存
    assert client.get("/counter/deliveries/D1").status_code == 404
    assert stock(client, b1)["qty_on_hand"] == 5

    # 已取消的预约不能交付
    assert client.post("/counter/reservations/A/cancel").status_code == 200
    assert deliver(client, "D1", "A", [(b1, 1)]).status_code == 409


def test_delivery_guard_and_retry_with_other_batches(client):
    """取货不得让其他预约的剩余承诺无法兑现；柜台可换批号重试。"""
    p1, p2 = mk_plot(client, "P-1"), mk_plot(client, "P-2")
    m = mk_material(client)
    b1 = mk_stock(client, m, 5, [p1])        # 只能供 P-1
    b2 = mk_stock(client, m, 5, [p1, p2])    # 两块地都可供
    assert reserve(client, "A", p1, m, 5).status_code == 201
    assert reserve(client, "B", p2, m, 5).status_code == 201   # 只能靠 b2

    # A 若从 b2 取 5 件，B 的承诺将无法兑现 -> 整次拒绝
    r = deliver(client, "D1", "A", [(b2, 5)])
    assert r.status_code == 409
    assert r.json()["detail"]["orders_broken"] == ["B"]
    # 整次回滚：实存、承诺、交付记录都不变
    assert stock(client, b2)["qty_on_hand"] == 5
    assert view(client, "A")["qty_delivered"] == 0
    assert view(client, "A")["qty_claimable"] == 5
    assert client.get("/counter/deliveries/D1").status_code == 404

    # 换 b1 重试（交付号可复用，因为上次未成交）-> 成功，B 的承诺保持
    r = deliver(client, "D1", "A", [(b1, 5)])
    assert r.status_code == 201, r.text
    assert [l["batch_id"] for l in r.json()["lines"]] == [b1]
    assert view(client, "A")["qty_claimable"] == 0
    assert view(client, "B")["qty_claimable"] == 5


def test_delivery_idempotent_replay_and_conflict(client):
    p1 = mk_plot(client, "P-1")
    p2 = mk_plot(client, "P-2")
    m = mk_material(client)
    b1 = mk_stock(client, m, 10, [p1, p2])
    assert reserve(client, "A", p1, m, 6).status_code == 201
    assert reserve(client, "B", p2, m, 4).status_code == 201

    r = deliver(client, "D1", "A", [(b1, 4)])
    assert r.status_code == 201
    first = r.json()

    # 同一交付号 + 同一预约 + 相同批号数量 -> 返回原凭据，不重复扣减
    r = deliver(client, "D1", "A", [(b1, 4)])
    assert r.status_code == 200
    again = r.json()
    assert again["idempotent_replay"] is True
    assert {k: again[k] for k in ("delivery_no", "order_no", "total_qty",
                                  "lines", "created_at")} == first
    assert stock(client, b1)["qty_on_hand"] == 6
    assert view(client, "A")["qty_delivered"] == 4

    # 同一交付号提交其他内容 -> 409 冲突
    assert deliver(client, "D1", "A", [(b1, 3)]).status_code == 409
    assert deliver(client, "D1", "B", [(b1, 4)]).status_code == 409
    assert stock(client, b1)["qty_on_hand"] == 6


def test_quarantine_after_delivery_keeps_delivered(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    b1 = mk_stock(client, m, 10, [p1])
    assert reserve(client, "A", p1, m, 10).status_code == 201
    assert deliver(client, "D1", "A", [(b1, 4)]).status_code == 201

    client.post(f"/counter/stock-batches/{b1}/quarantine")
    a = view(client, "A")
    assert a["qty_delivered"] == 4          # 已交付不受隔离影响
    assert (a["qty_claimable"], a["qty_backordered"]) == (0, 6)
    # 隔离中的批号不能再交付
    assert deliver(client, "D2", "A", [(b1, 1)]).status_code == 409

    client.post(f"/counter/stock-batches/{b1}/unquarantine")
    a = view(client, "A")
    assert (a["qty_delivered"], a["qty_claimable"]) == (4, 6)


# ---------------------------------------------------------------- 并发

def test_concurrent_reservations_serialize(tmp_path):
    """并发预约按某个串行次序生效：不超卖，成功者全量承诺。"""
    app = create_app(str(tmp_path / "race.db"))
    with TestClient(app) as c:
        p1 = mk_plot(c, "P-1")
        m = mk_material(c)
        mk_stock(c, m, 10, [p1])

    results = {}

    def attempt(order_no):
        with TestClient(app) as c:
            results[order_no] = reserve(c, order_no, p1, m, 4).status_code

    threads = [threading.Thread(target=attempt, args=(o,))
               for o in ("A", "B", "C", "D")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results.values()) == [201, 201, 409, 409]  # 10 件只够两单
    with TestClient(app) as c:
        res = c.get("/counter/reservations").json()
        assert len(res) == 2                       # 失败的不留痕迹
        assert all(r["qty_claimable"] == 4 for r in res)
        assert sum(r["qty_claimable"] for r in res) <= 10


def test_concurrent_deliveries_no_partial_deduction(tmp_path):
    """并发交付整单成败：失败者不留部分扣减。"""
    app = create_app(str(tmp_path / "race.db"))
    with TestClient(app) as c:
        p1 = mk_plot(c, "P-1")
        m = mk_material(c)
        b1 = mk_stock(c, m, 10, [p1])
        assert reserve(c, "A", p1, m, 10).status_code == 201

    results = {}

    def attempt(dno):
        with TestClient(app) as c:
            results[dno] = deliver(c, dno, "A", [(b1, 7)]).status_code

    t1 = threading.Thread(target=attempt, args=("D1",))
    t2 = threading.Thread(target=attempt, args=("D2",))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert sorted(results.values()) == [201, 409]  # 第二单超出剩余可领
    with TestClient(app) as c:
        a = c.get("/counter/reservations/A").json()
        assert (a["qty_delivered"], a["qty_claimable"]) == (7, 3)
        assert c.get(f"/counter/stock-batches/{b1}").json()["qty_on_hand"] == 3
        assert len(c.get("/counter/deliveries").json()) == 1


def test_concurrent_same_delivery_no_replays(tmp_path):
    """同一交付号并发重送同一内容：只成交一次，另一路拿到原凭据。"""
    app = create_app(str(tmp_path / "race.db"))
    with TestClient(app) as c:
        p1 = mk_plot(c, "P-1")
        m = mk_material(c)
        b1 = mk_stock(c, m, 10, [p1])
        assert reserve(c, "A", p1, m, 6).status_code == 201

    results = {}

    def attempt(name):
        with TestClient(app) as c:
            r = deliver(c, "D1", "A", [(b1, 4)])
            results[name] = (r.status_code, r.json())

    t1 = threading.Thread(target=attempt, args=("t1",))
    t2 = threading.Thread(target=attempt, args=("t2",))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert sorted(s for s, _ in results.values()) == [200, 201]
    bodies = [b for _, b in results.values()]
    assert bodies[0]["lines"] == bodies[1]["lines"]
    with TestClient(app) as c:
        assert c.get(f"/counter/stock-batches/{b1}").json()["qty_on_hand"] == 6
        assert c.get("/counter/reservations/A").json()["qty_delivered"] == 4


def test_concurrent_quarantine_and_delivery(tmp_path):
    """隔离与交付并发：按某个串行次序生效，终态必为二者之一的干净状态。"""
    app = create_app(str(tmp_path / "race.db"))
    with TestClient(app) as c:
        p1 = mk_plot(c, "P-1")
        m = mk_material(c)
        b1 = mk_stock(c, m, 10, [p1])
        assert reserve(c, "A", p1, m, 10).status_code == 201

    results = {}

    def do_quarantine():
        with TestClient(app) as c:
            results["quarantine"] = c.post(
                f"/counter/stock-batches/{b1}/quarantine").status_code

    def do_deliver():
        with TestClient(app) as c:
            results["deliver"] = deliver(c, "D1", "A", [(b1, 5)]).status_code

    t1 = threading.Thread(target=do_quarantine)
    t2 = threading.Thread(target=do_deliver)
    t1.start(); t2.start(); t1.join(); t2.join()

    assert results["quarantine"] == 200
    assert results["deliver"] in (201, 409)
    with TestClient(app) as c:
        a = c.get("/counter/reservations/A").json()
        batch = c.get(f"/counter/stock-batches/{b1}").json()
        assert batch["status"] == "quarantined"
        assert a["qty_claimable"] == 0             # 隔离后无可领
        if results["deliver"] == 201:              # 交付先于隔离生效
            assert (a["qty_delivered"], batch["qty_on_hand"]) == (5, 5)
        else:                                      # 隔离先生效，交付被拒
            assert (a["qty_delivered"], batch["qty_on_hand"]) == (0, 10)


# ---------------------------------------------------------------- 与公示隔离

def test_counter_data_stays_out_of_public_feed(client):
    p1 = mk_plot(client, "P-1")
    m = mk_material(client)
    b1 = mk_stock(client, m, 10, [p1])
    assert reserve(client, "A", p1, m, 6).status_code == 201
    assert deliver(client, "D1", "A", [(b1, 2)]).status_code == 201

    # 公示端不出现任何预约 / 库存 / 凭据数据
    assert client.get("/public/rows").json() == []
    for endpoint in ("/counter/reservations", "/counter/stock-batches",
                     "/counter/deliveries"):
        body = client.get(endpoint).text
        for forbidden in ("resident", "household", "门牌", "姓名"):
            assert forbidden not in body
