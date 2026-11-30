"""专项资金报销结算的端到端业务验证。

覆盖：账户登记与范围、受理时的件数/预算双重占用与整单拒绝、
分次向不同账户报销的件数上限、撤单释放、稳定付款指令与幂等重取、
乱序回执（结案先到、冲正先于扣款）、零笔/全额冲正/部分冲正结案、
对账异常（超扣、超冲、跨付款号引用、清单外事实、结案后新事实）、
同号重放与同号改内容冲突，以及并发串行化与原交付凭据保留。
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


def reserve_and_deliver(client, order_no, plot_id, mid, batch_id, qty,
                        delivery_no=None):
    r = client.post("/counter/reservations", json={
        "order_no": order_no, "plot_id": plot_id,
        "material_id": mid, "qty": qty})
    assert r.status_code == 201, r.text
    delivery_no = delivery_no or f"D-{order_no}"
    r = client.post("/counter/deliveries", json={
        "delivery_no": delivery_no, "order_no": order_no,
        "lines": [{"batch_id": batch_id, "qty": qty}]})
    assert r.status_code == 201, r.text
    return delivery_no


def mk_account(client, code, budget, per_item, materials, plots):
    r = client.post("/reimbursement/accounts", json={
        "code": code, "budget_cents": budget, "per_item_cents": per_item,
        "material_ids": materials, "plot_ids": plots})
    assert r.status_code == 201, r.text
    return r.json()


def mk_claim(client, claim_no, account_id, lines):
    return client.post("/reimbursement/claims", json={
        "claim_no": claim_no, "account_id": account_id,
        "lines": [{"delivery_no": d, "batch_id": b, "qty": q}
                  for d, b, q in lines]})


def pay(client, claim_no):
    return client.post(f"/reimbursement/claims/{claim_no}/payment")


def receipt(client, kind, no, payment_no, amount=None, rel=None, facts=None):
    body = {"kind": kind, "receipt_no": no, "payment_no": payment_no}
    if amount is not None:
        body["amount_cents"] = amount
    if rel is not None:
        body["related_receipt_no"] = rel
    if facts is not None:
        body["fact_ids"] = facts
    return client.post("/reimbursement/bank-receipts", json=body)


def account(client, account_id):
    return client.get(f"/reimbursement/accounts/{account_id}").json()


@pytest.fixture()
def world(client):
    """一块地、两种物资、一个批号、一笔 10 件交付凭据 D1。"""
    p1 = mk_plot(client, "P-1")
    p2 = mk_plot(client, "P-2")
    m1 = mk_material(client, "大米")
    m2 = mk_material(client, "口罩")
    b1 = mk_stock(client, m1, 10, [p1])
    b2 = mk_stock(client, m2, 6, [p1, p2])
    d1 = reserve_and_deliver(client, "A", p1, m1, b1, 10, delivery_no="D1")
    d2 = reserve_and_deliver(client, "B", p1, m2, b2, 6, delivery_no="D2")
    return {"p1": p1, "p2": p2, "m1": m1, "m2": m2,
            "b1": b1, "b2": b2, "d1": d1, "d2": d2}


# ---------------------------------------------------------------- 账户登记

def test_create_funding_account_and_amounts(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    assert a["budget_cents"] == 1000
    assert a["per_item_cents"] == 100
    assert a["material_ids"] == [world["m1"]]
    assert a["plot_ids"] == [world["p1"]]
    assert (a["qty_reserved"], a["qty_reimbursed"],
            a["amount_reserved_cents"], a["amount_spent_cents"]) == (0, 0, 0, 0)
    assert a["amount_available_cents"] == 1000
    # 重复 code
    r = client.post("/reimbursement/accounts", json={
        "code": "F1", "budget_cents": 10, "per_item_cents": 1,
        "material_ids": [world["m1"]], "plot_ids": [world["p1"]]})
    assert r.status_code == 409
    # 范围 / 金额非法
    r = client.post("/reimbursement/accounts", json={
        "code": "F2", "budget_cents": 0, "per_item_cents": 1,
        "material_ids": [world["m1"]], "plot_ids": [world["p1"]]})
    assert r.status_code == 422
    r = client.post("/reimbursement/accounts", json={
        "code": "F2", "budget_cents": 10, "per_item_cents": 1,
        "material_ids": [], "plot_ids": [world["p1"]]})
    assert r.status_code == 422
    r = client.post("/reimbursement/accounts", json={
        "code": "F3", "budget_cents": 10, "per_item_cents": 1,
        "material_ids": [9999], "plot_ids": [world["p1"]]})
    assert r.status_code == 404


# ---------------------------------------------------------------- 受理与占用

def test_claim_amount_computed_by_backend(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    r = mk_claim(client, "C1", a["id"], [("D1", world["b1"], 3)])
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["total_qty"] == 3
    assert body["amount_cents"] == 300          # 后台计算，调用者无法指定
    assert body["status"] == "accepted"
    acc = account(client, a["id"])
    assert (acc["qty_reserved"], acc["amount_reserved_cents"],
            acc["amount_available_cents"]) == (3, 300, 700)
    # 调用者传费用字段会被 strict 模型拒绝
    r = client.post("/reimbursement/claims", json={
        "claim_no": "C2", "account_id": a["id"],
        "amount_cents": 1, "lines": [
            {"delivery_no": "D1", "batch_id": world["b1"], "qty": 1}]})
    assert r.status_code == 422


def test_claim_validates_delivery_credential(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    # 交付号不存在
    assert mk_claim(client, "C1", a["id"], [("NOPE", world["b1"], 1)]).status_code == 404
    # 批号不属于该交付凭据
    assert mk_claim(client, "C1", a["id"], [("D1", world["b2"], 1)]).status_code == 400
    # 超过该明细实际交付量
    r = mk_claim(client, "C1", a["id"], [("D1", world["b1"], 11)])
    assert r.status_code == 409 and r.json()["detail"]["delivered_qty"] == 10
    # 物资不在账户范围
    a2 = mk_account(client, "F2", 1000, 100, [world["m2"]], [world["p1"]])
    assert mk_claim(client, "C1", a2["id"], [("D1", world["b1"], 1)]).status_code == 400
    # 地块不在账户范围
    a3 = mk_account(client, "F3", 1000, 100, [world["m1"]], [world["p2"]])
    assert mk_claim(client, "C1", a3["id"], [("D1", world["b1"], 1)]).status_code == 400
    # 单内重复明细
    r = client.post("/reimbursement/claims", json={
        "claim_no": "C1", "account_id": a["id"], "lines": [
            {"delivery_no": "D1", "batch_id": world["b1"], "qty": 1},
            {"delivery_no": "D1", "batch_id": world["b1"], "qty": 2}]})
    assert r.status_code == 400
    # 全部失败：没有产生任何占用
    assert account(client, a["id"])["amount_reserved_cents"] == 0
    assert client.get("/reimbursement/claims/C1").status_code == 404


def test_piece_ledger_shared_across_accounts(world, client):
    """同一交付明细可分次向不同账户报销，合计不得超过实际交付量。"""
    a1 = mk_account(client, "F1", 10000, 100, [world["m1"]], [world["p1"]])
    a2 = mk_account(client, "F2", 10000, 200, [world["m1"]], [world["p1"]])
    assert mk_claim(client, "C1", a1["id"], [("D1", world["b1"], 6)]).status_code == 201
    assert mk_claim(client, "C2", a2["id"], [("D1", world["b1"], 3)]).status_code == 201
    # 已占 9 件，再报 2 件 -> 409，附已占用量
    r = mk_claim(client, "C3", a2["id"], [("D1", world["b1"], 2)])
    assert r.status_code == 409
    assert r.json()["detail"]["already_used_qty"] == 9
    # 只剩 1 件额度：报 1 件成功
    assert mk_claim(client, "C3", a2["id"], [("D1", world["b1"], 1)]).status_code == 201
    assert account(client, a1["id"])["qty_reserved"] == 6
    assert account(client, a2["id"])["qty_reserved"] == 4


def test_insufficient_budget_rejects_whole_claim(world, client):
    """预算不足整单拒绝：不占任何件数、不留台账行。"""
    a = mk_account(client, "F1", 250, 100, [world["m1"]], [world["p1"]])
    r = mk_claim(client, "C1", a["id"], [("D1", world["b1"], 3)])  # 需 300，预算 250
    assert r.status_code == 409
    assert r.json()["detail"]["amount_available_cents"] == 250
    acc = account(client, a["id"])
    assert (acc["qty_reserved"], acc["amount_reserved_cents"]) == (0, 0)
    assert client.get("/reimbursement/claims/C1").status_code == 404
    # 预算内的更小单仍可受理
    assert mk_claim(client, "C1", a["id"], [("D1", world["b1"], 2)]).status_code == 201


def test_duplicate_claim_no_conflicts(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    assert mk_claim(client, "C1", a["id"], [("D1", world["b1"], 1)]).status_code == 201
    assert mk_claim(client, "C1", a["id"], [("D1", world["b1"], 1)]).status_code == 409


# ---------------------------------------------------------------- 撤单

def test_cancel_releases_all_occupancy(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 4)])
    r = client.post("/reimbursement/claims/C1/cancel")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    acc = account(client, a["id"])
    assert (acc["qty_reserved"], acc["amount_reserved_cents"],
            acc["amount_available_cents"]) == (0, 0, 1000)
    # 释放的件数可重新申报
    assert mk_claim(client, "C2", a["id"], [("D1", world["b1"], 10)]).status_code == 201
    # 重复撤单 / 撤不存在的单
    assert client.post("/reimbursement/claims/C1/cancel").status_code == 409
    assert client.post("/reimbursement/claims/NOPE/cancel").status_code == 404


def test_cancel_not_allowed_after_payment(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 2)])
    assert pay(client, "C1").status_code == 201
    assert client.post("/reimbursement/claims/C1/cancel").status_code == 409
    # 占用仍保留
    assert account(client, a["id"])["amount_reserved_cents"] == 200


# ---------------------------------------------------------------- 付款指令

def test_payment_instruction_is_stable_and_idempotent(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 3)])
    r1 = pay(client, "C1")
    assert r1.status_code == 201
    first = r1.json()
    assert first["payment_no"].startswith("PAY-")
    assert first["instruction_amount_cents"] == 300
    assert first["reconciliation_status"] == "open"
    # 重取同一报销单的指令：同一付款号、200 幂等重放、不产生第二次付款
    r2 = pay(client, "C1")
    assert r2.status_code == 200
    again = r2.json()
    assert again["idempotent_replay"] is True
    assert again["payment_no"] == first["payment_no"]
    assert again["instruction_amount_cents"] == first["instruction_amount_cents"]
    assert len(client.get("/reimbursement/payments").json()) == 1
    assert client.get(f"/reimbursement/payments/{first['payment_no']}").status_code == 200
    # 已撤单的报销单不能开指令
    mk_claim(client, "C2", a["id"], [("D1", world["b1"], 1)])
    client.post("/reimbursement/claims/C2/cancel")
    assert pay(client, "C2").status_code == 409
    assert pay(client, "NOPE").status_code == 404


# ---------------------------------------------------------------- 正常结案

def test_happy_path_settlement_releases_unspent_budget(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 3)])
    pn = pay(client, "C1").json()["payment_no"]
    # 两条扣款合计 300，与指令金额相等
    assert receipt(client, "debit", "R-D1", pn, amount=200).status_code == 201
    assert receipt(client, "debit", "R-D2", pn, amount=100).status_code == 201
    r = receipt(client, "closure", "R-C", pn, facts=["R-D1", "R-D2"])
    assert r.status_code == 201
    pay_view = r.json()["payment"]
    assert pay_view["reconciliation_status"] == "closed_ok"
    assert pay_view["net_amount_cents"] == 300
    claim = client.get("/reimbursement/claims/C1").json()
    assert claim["status"] == "closed" and claim["net_amount_cents"] == 300
    acc = account(client, a["id"])
    assert (acc["qty_reserved"], acc["qty_reimbursed"]) == (0, 3)
    assert acc["amount_reserved_cents"] == 0
    assert acc["amount_spent_cents"] == 300
    assert acc["amount_available_cents"] == 700


def test_out_of_order_closure_first_and_reversal_first(world, client):
    """乱序：结案先到、冲正先于扣款；齐备前一直等待且不释放任何占用。"""
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 3)])
    pn = pay(client, "C1").json()["payment_no"]

    # 1. 结案先到，所列事实一个都没到 -> open，继续等待
    r = receipt(client, "closure", "CL", pn, facts=["DB1", "DB2", "RV1"])
    assert r.json()["payment"]["reconciliation_status"] == "open"
    assert account(client, a["id"])["amount_reserved_cents"] == 300

    # 2. 冲正先于它指向的扣款 DB2 送达 -> 仍 open
    r = receipt(client, "reversal", "RV1", pn, amount=50, rel="DB2")
    assert r.json()["payment"]["reconciliation_status"] == "open"

    # 3. 第一条扣款
    r = receipt(client, "debit", "DB1", pn, amount=200)
    assert r.json()["payment"]["reconciliation_status"] == "open"

    # 4. 最后一条扣款送达，事实齐备：净额 = 200 + 100 - 50 = 250
    r = receipt(client, "debit", "DB2", pn, amount=100)
    pv = r.json()["payment"]
    assert pv["reconciliation_status"] == "closed_ok"
    assert pv["net_amount_cents"] == 250
    # 未实际支出的 50 分预算释放；净额为正，整单件数全部已报销
    acc = account(client, a["id"])
    assert acc["amount_spent_cents"] == 250
    assert acc["amount_available_cents"] == 750
    assert acc["qty_reimbursed"] == 3 and acc["qty_reserved"] == 0


def test_zero_fact_closure_frees_everything(world, client):
    """零笔结案（空清单）：净额为零，预算全释放、件数可重新申报。"""
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 4)])
    pn = pay(client, "C1").json()["payment_no"]
    r = receipt(client, "closure", "CL", pn, facts=[])
    pv = r.json()["payment"]
    assert pv["reconciliation_status"] == "closed_ok"
    assert pv["net_amount_cents"] == 0
    acc = account(client, a["id"])
    assert (acc["qty_reserved"], acc["qty_reimbursed"],
            acc["amount_reserved_cents"], acc["amount_spent_cents"]) == (0, 0, 0, 0)
    assert acc["amount_available_cents"] == 1000
    # 净额为零：这些件数允许再申报
    assert mk_claim(client, "C2", a["id"], [("D1", world["b1"], 10)]).status_code == 201


def test_full_reversal_net_zero_allows_reclaim(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 2)])
    pn = pay(client, "C1").json()["payment_no"]
    receipt(client, "debit", "DB1", pn, amount=200)
    # 一条扣款分两次冲正，累计全额
    receipt(client, "reversal", "RV1", pn, amount=120, rel="DB1")
    receipt(client, "reversal", "RV2", pn, amount=80, rel="DB1")
    r = receipt(client, "closure", "CL", pn, facts=["DB1", "RV1", "RV2"])
    pv = r.json()["payment"]
    assert pv["reconciliation_status"] == "closed_ok" and pv["net_amount_cents"] == 0
    acc = account(client, a["id"])
    assert acc["qty_reimbursed"] == 0 and acc["qty_reserved"] == 0
    # 件数重新可申报
    assert mk_claim(client, "C2", a["id"], [("D1", world["b1"], 2)]).status_code == 201


def test_positive_net_reimburses_all_pieces_even_if_partial(world, client):
    """净额为正即整单件数已报销，哪怕只支出了一部分。"""
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 3)])
    pn = pay(client, "C1").json()["payment_no"]
    receipt(client, "debit", "DB1", pn, amount=300)
    receipt(client, "reversal", "RV1", pn, amount=299, rel="DB1")  # 净额仅 1
    receipt(client, "closure", "CL", pn, facts=["DB1", "RV1"])
    acc = account(client, a["id"])
    assert acc["qty_reimbursed"] == 3          # 3 件全部算已报销
    assert acc["amount_spent_cents"] == 1
    assert acc["amount_available_cents"] == 999
    # 已报销件数仍占用交付额度：同明细再报会超交付量
    r = mk_claim(client, "C2", a["id"], [("D1", world["b1"], 8)])
    assert r.status_code == 409


# ---------------------------------------------------------------- 对账异常

def test_reversal_exceeding_debit_is_exception_and_kept(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 2)])
    pn = pay(client, "C1").json()["payment_no"]
    receipt(client, "debit", "DB1", pn, amount=200)
    receipt(client, "reversal", "RV1", pn, amount=150, rel="DB1")
    receipt(client, "reversal", "RV2", pn, amount=60, rel="DB1")  # 累计 210 > 200
    receipt(client, "closure", "CL", pn, facts=["DB1", "RV1", "RV2"])
    pv = client.get(f"/reimbursement/payments/{pn}").json()
    assert pv["reconciliation_status"] == "exception"
    codes = {x["code"] for x in pv["exception_reasons"]}
    assert "reversal_exceeds_debit" in codes
    # 原占用继续保留
    acc = account(client, a["id"])
    assert (acc["qty_reserved"], acc["amount_reserved_cents"]) == (2, 200)
    assert acc["amount_spent_cents"] == 0
    # 异常看板可见
    board = client.get("/reimbursement/payments/exceptions").json()
    assert [p["payment_no"] for p in board] == [pn]
    assert client.get("/reimbursement/claims/C1").json()["status"] == "payment_issued"


def test_debits_exceeding_instruction_is_exception(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 2)])
    pn = pay(client, "C1").json()["payment_no"]
    receipt(client, "debit", "DB1", pn, amount=200)
    receipt(client, "debit", "DB2", pn, amount=101)   # 合计 301 > 300
    receipt(client, "closure", "CL", pn, facts=["DB1", "DB2"])
    pv = client.get(f"/reimbursement/payments/{pn}").json()
    assert pv["reconciliation_status"] == "exception"
    assert any(x["code"] == "debit_exceeds_instruction" for x in pv["exception_reasons"])
    assert account(client, a["id"])["amount_spent_cents"] == 0


def test_receipt_not_in_closure_list_is_exception(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 2)])
    pn = pay(client, "C1").json()["payment_no"]
    receipt(client, "debit", "DB1", pn, amount=200)
    receipt(client, "debit", "DB2", pn, amount=100)   # 不在结案清单
    receipt(client, "closure", "CL", pn, facts=["DB1"])
    pv = client.get(f"/reimbursement/payments/{pn}").json()
    assert pv["reconciliation_status"] == "exception"
    reason = next(x for x in pv["exception_reasons"]
                  if x["code"] == "receipt_not_in_closure")
    assert reason["receipt_nos"] == ["DB2"]
    assert account(client, a["id"])["qty_reserved"] == 2


def test_new_fact_after_successful_closure_conflicts(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 2)])
    pn = pay(client, "C1").json()["payment_no"]
    receipt(client, "debit", "DB1", pn, amount=200)
    receipt(client, "closure", "CL", pn, facts=["DB1"])
    assert client.get(f"/reimbursement/payments/{pn}").json()[
        "reconciliation_status"] == "closed_ok"
    # 结案成功后再传入清单之外的新事实 -> 冲突（财务可见），已入账数据不回滚
    r = receipt(client, "debit", "DB9", pn, amount=10)
    assert r.status_code == 201
    pv = r.json()["payment"]
    assert pv["reconciliation_status"] == "exception"
    assert any(x["code"] == "receipt_not_in_closure" for x in pv["exception_reasons"])
    acc = account(client, a["id"])
    assert acc["amount_spent_cents"] == 200          # 原结案入账保持
    assert acc["qty_reimbursed"] == 2


def test_reversal_referencing_other_payment_is_exception(world, client):
    a = mk_account(client, "F1", 10000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 2)])
    mk_claim(client, "C2", a["id"], [("D1", world["b1"], 2)])
    pn1 = pay(client, "C1").json()["payment_no"]
    pn2 = pay(client, "C2").json()["payment_no"]
    receipt(client, "debit", "DB1", pn1, amount=200)
    # C2 的冲正指向 C2 付款号以外的回执 DB1
    receipt(client, "reversal", "RV1", pn2, amount=10, rel="DB1")
    receipt(client, "closure", "CL1", pn1, facts=["DB1"])
    r = receipt(client, "closure", "CL2", pn2, facts=["RV1"])
    pv = r.json()["payment"]
    assert pv["reconciliation_status"] == "exception"
    reason = next(x for x in pv["exception_reasons"]
                  if x["code"] == "reversal_target_other_payment")
    assert reason["other_payment_no"] == pn1
    # C1 已正常结案并释放占用；C2 处于异常，其 2 件占用继续保留
    assert account(client, a["id"])["qty_reserved"] == 2


def test_replay_same_receipt_and_same_no_content_conflict(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 2)])
    pn = pay(client, "C1").json()["payment_no"]
    r1 = receipt(client, "debit", "DB1", pn, amount=200)
    assert r1.status_code == 201
    # 原样重送：可重复接收，幂等，不重复落事实
    r2 = receipt(client, "debit", "DB1", pn, amount=200)
    assert r2.status_code == 200 and r2.json()["idempotent_replay"] is True
    pv = client.get(f"/reimbursement/payments/{pn}").json()
    assert len(pv["receipts"]) == 1
    # 同号改内容 -> 409 冲突
    r3 = receipt(client, "debit", "DB1", pn, amount=199)
    assert r3.status_code == 409
    # 冲正改指向也算改内容
    receipt(client, "reversal", "RV1", pn, amount=10, rel="DB1")
    r = client.post("/reimbursement/bank-receipts", json={
        "kind": "reversal", "receipt_no": "RV1", "payment_no": pn,
        "amount_cents": 10, "related_receipt_no": "DB2"})
    assert r.status_code == 409


def test_second_closure_and_unknown_payment_rejected(world, client):
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 1)])
    pn = pay(client, "C1").json()["payment_no"]
    receipt(client, "closure", "CL1", pn, facts=[])
    r = receipt(client, "closure", "CL2", pn, facts=[])
    assert r.status_code == 409
    # 无法归属到任何付款号的回执直接拒绝
    r = receipt(client, "debit", "DBX", "PAY-999999", amount=1)
    assert r.status_code == 404
    # 结案清单内编号重复
    r = client.post("/reimbursement/bank-receipts", json={
        "kind": "closure", "receipt_no": "CL3", "payment_no": pn,
        "fact_ids": ["X", "X"]})
    assert r.status_code == 400
    # 未知 kind 被判别式联合拒绝
    r = client.post("/reimbursement/bank-receipts", json={
        "kind": "wire", "receipt_no": "W1", "payment_no": pn})
    assert r.status_code == 422


def test_missing_listed_facts_keep_waiting_without_release(world, client):
    """结案清单缺少所列回执时继续等待，不释放额度或件数。"""
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 2)])
    pn = pay(client, "C1").json()["payment_no"]
    receipt(client, "debit", "DB1", pn, amount=120)
    receipt(client, "closure", "CL", pn, facts=["DB1", "DB2"])  # DB2 未到
    pv = client.get(f"/reimbursement/payments/{pn}").json()
    assert pv["reconciliation_status"] == "open"
    assert pv["closure_receipt_no"] == "CL"          # 结案指针已登记
    assert account(client, a["id"])["amount_reserved_cents"] == 200
    # 补齐后正常结案（扣款合计恰为指令金额 200）
    receipt(client, "debit", "DB2", pn, amount=80)
    assert client.get(f"/reimbursement/payments/{pn}").json()[
        "reconciliation_status"] == "closed_ok"


# ---------------------------------------------------------------- 查询

def test_queries_claims_payments_and_accounts(world, client):
    a1 = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    a2 = mk_account(client, "F2", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a1["id"], [("D1", world["b1"], 1)])
    mk_claim(client, "C2", a2["id"], [("D1", world["b1"], 1)])
    pn1 = pay(client, "C1").json()["payment_no"]
    pn2 = pay(client, "C2").json()["payment_no"]
    receipt(client, "closure", "CL1", pn1, facts=[])

    assert [c["claim_no"] for c in client.get(
        "/reimbursement/claims", params={"account_id": a1["id"]}).json()] == ["C1"]
    assert len(client.get("/reimbursement/claims").json()) == 2
    payments = client.get("/reimbursement/payments").json()
    assert {p["payment_no"] for p in payments} == {pn1, pn2}
    closed = client.get("/reimbursement/payments",
                        params={"status": "closed_ok"}).json()
    assert [p["payment_no"] for p in closed] == [pn1]
    assert len(client.get("/reimbursement/accounts").json()) == 2
    detail = client.get(f"/reimbursement/payments/{pn1}").json()
    assert detail["claim_no"] == "C1"
    assert [r["receipt_no"] for r in detail["receipts"]] == ["CL1"]


# ---------------------------------------------------------------- 并发

def test_concurrent_claims_serialize_on_piece_ledger(tmp_path):
    """并发申报同一交付明细：按串行次序生效，合计绝不超过交付量。"""
    app = create_app(str(tmp_path / "race.db"))
    with TestClient(app) as c:
        p = c.post("/plots", json={"code": "P-1"}).json()["id"]
        m = c.post("/materials", json={"name": "大米"}).json()["id"]
        b = mk_stock(c, m, 10, [p])
        reserve_and_deliver(c, "A", p, m, b, 10, delivery_no="D1")
        a = mk_account(c, "F1", 1_000_000, 100, [m], [p])["id"]

    results = {}

    def attempt(claim_no):
        with TestClient(app) as c:
            results[claim_no] = mk_claim(
                c, claim_no, a, [("D1", b, 4)]).status_code

    threads = [threading.Thread(target=attempt, args=(f"C{i}",))
               for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results.values()) == [201, 201, 409]   # 10 件只够两单
    with TestClient(app) as c:
        assert account(c, a)["qty_reserved"] == 8


def test_concurrent_payment_issue_single_instruction(tmp_path):
    """并发对同一报销单开指令：只产生一个稳定付款号。"""
    app = create_app(str(tmp_path / "race.db"))
    with TestClient(app) as c:
        p = c.post("/plots", json={"code": "P-1"}).json()["id"]
        m = c.post("/materials", json={"name": "大米"}).json()["id"]
        b = mk_stock(c, m, 10, [p])
        reserve_and_deliver(c, "A", p, m, b, 5, delivery_no="D1")
        a = mk_account(c, "F1", 10000, 100, [m], [p])["id"]
        mk_claim(c, "C1", a, [("D1", b, 3)])

    results = {}

    def attempt(name):
        with TestClient(app) as c:
            r = pay(c, "C1")
            results[name] = (r.status_code, r.json()["payment_no"])

    threads = [threading.Thread(target=attempt, args=(f"t{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    payment_nos = {pn for _, pn in results.values()}
    assert payment_nos == {"PAY-000001"}
    assert sorted(s for s, _ in results.values()).count(201) == 1
    with TestClient(app) as c:
        assert len(c.get("/reimbursement/payments").json()) == 1


def test_concurrent_same_receipt_no_replays(tmp_path):
    """同一回执编号并发重送：只落一条，另一路幂等重放。"""
    app = create_app(str(tmp_path / "race.db"))
    with TestClient(app) as c:
        p = c.post("/plots", json={"code": "P-1"}).json()["id"]
        m = c.post("/materials", json={"name": "大米"}).json()["id"]
        b = mk_stock(c, m, 10, [p])
        reserve_and_deliver(c, "A", p, m, b, 5, delivery_no="D1")
        a = mk_account(c, "F1", 10000, 100, [m], [p])["id"]
        mk_claim(c, "C1", a, [("D1", b, 2)])
        pn = pay(c, "C1").json()["payment_no"]

    results = {}

    def attempt(name):
        with TestClient(app) as c:
            r = receipt(c, "debit", "DB1", pn, amount=200)
            results[name] = r.status_code

    threads = [threading.Thread(target=attempt, args=(f"t{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results.values()) == [200, 201]
    with TestClient(app) as c:
        pv = c.get(f"/reimbursement/payments/{pn}").json()
        assert len(pv["receipts"]) == 1


def test_concurrent_cancel_and_payment_end_in_clean_state(tmp_path):
    """撤单与开指令并发：终态必为二者之一的干净状态。"""
    app = create_app(str(tmp_path / "race.db"))
    with TestClient(app) as c:
        p = c.post("/plots", json={"code": "P-1"}).json()["id"]
        m = c.post("/materials", json={"name": "大米"}).json()["id"]
        b = mk_stock(c, m, 10, [p])
        reserve_and_deliver(c, "A", p, m, b, 5, delivery_no="D1")
        a = mk_account(c, "F1", 10000, 100, [m], [p])["id"]
        mk_claim(c, "C1", a, [("D1", b, 2)])

    results = {}

    def do_cancel():
        with TestClient(app) as c:
            results["cancel"] = c.post("/reimbursement/claims/C1/cancel").status_code

    def do_pay():
        with TestClient(app) as c:
            results["pay"] = pay(c, "C1").status_code

    t1 = threading.Thread(target=do_cancel)
    t2 = threading.Thread(target=do_pay)
    t1.start(); t2.start(); t1.join(); t2.join()

    # 串行次序二选一：先开指令则撤单 409，先撤单则开指令 409，另一方 200/201
    assert set(results.values()) <= {200, 201, 409}
    assert 409 in results.values()
    with TestClient(app) as c:
        claim = c.get("/reimbursement/claims/C1").json()
        acc = account(c, a)
        if results["pay"] in (200, 201):          # 开指令先生效：撤单被拒，占用保留
            assert claim["status"] == "payment_issued"
            assert acc["amount_reserved_cents"] == 200
            assert results["cancel"] == 409
        else:                                     # 撤单先生效：占用全释放
            assert claim["status"] == "cancelled"
            assert acc["amount_reserved_cents"] == 0
            assert results["cancel"] == 200


# ---------------------------------------------------------------- 边界隔离

def test_delivery_credentials_unchanged_and_not_public(world, client):
    """结算只引用交付凭据，不修改原交付；结算数据不进入公示。"""
    before = client.get("/counter/deliveries/D1").json()
    a = mk_account(client, "F1", 1000, 100, [world["m1"]], [world["p1"]])
    mk_claim(client, "C1", a["id"], [("D1", world["b1"], 3)])
    pn = pay(client, "C1").json()["payment_no"]
    receipt(client, "debit", "DB1", pn, amount=300)
    receipt(client, "closure", "CL", pn, facts=["DB1"])
    after = client.get("/counter/deliveries/D1").json()
    assert after == before                        # 原交付凭据保持不变
    assert client.get("/public/rows").json() == []
