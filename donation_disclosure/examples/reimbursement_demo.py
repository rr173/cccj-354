"""专项资金报销结算演示：交付凭据 -> 报销受理 -> 付款指令 -> 乱序银行回执 -> 结案入账。

重点演示：结案回执先到、冲正先于其扣款送达，系统在事实齐备前一直
等待且不释放任何占用；事实齐备后按 扣款减冲正 的净额入账，释放未
实际支出的预算；并展示对账异常、幂等重送与结案后新事实冲突。

运行：python3 examples/reimbursement_demo.py  （在项目根目录，使用临时数据库）
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from disclosure.main import create_app


def show(title, obj):
    print(f"\n=== {title} ===")
    print(json.dumps(obj, ensure_ascii=False, indent=2)[:1400])


def main():
    db = Path(tempfile.mkdtemp()) / "reimbursement_demo.db"
    c = TestClient(create_app(str(db)))

    # 1. 基础数据与交付凭据（沿用站点发放后台；结算只读这些凭据）
    p1 = c.post("/plots", json={"code": "P-1"}).json()["id"]
    m1 = c.post("/materials", json={"name": "大米"}).json()["id"]
    b1 = c.post("/counter/stock-batches", json={
        "material_id": m1, "qty": 20, "plot_ids": [p1]}).json()["id"]
    c.post("/counter/reservations", json={
        "order_no": "A", "plot_id": p1, "material_id": m1, "qty": 10})
    c.post("/counter/deliveries", json={
        "delivery_no": "D-2026-0001", "order_no": "A",
        "lines": [{"batch_id": b1, "qty": 10}]})
    show("交付凭据 D-2026-0001（10 件，批号 %d）" % b1,
         c.get("/counter/deliveries/D-2026-0001").json())

    # 2. 资助账户：预算 10000 分、每件 100 分，限大米 / P-1
    f1 = c.post("/reimbursement/accounts", json={
        "code": "FUND-A", "budget_cents": 10000, "per_item_cents": 100,
        "material_ids": [m1], "plot_ids": [p1]}).json()
    show("登记资助账户 FUND-A", f1)

    # 3. 报销单：引用交付号 + 实际批号 + 本次件数，费用由后台计算
    r = c.post("/reimbursement/claims", json={
        "claim_no": "RB-001", "account_id": f1["id"],
        "lines": [{"delivery_no": "D-2026-0001", "batch_id": b1, "qty": 4}]})
    show("受理报销单 RB-001（后台算费 4×100=400 分，占用件数与预算）", r.json())
    show("账户当前占用", c.get(f"/reimbursement/accounts/{f1['id']}").json())

    # 4. 开付款指令：稳定付款号；重取返回同一指令，不产生第二次付款
    pay1 = c.post("/reimbursement/claims/RB-001/payment")
    payment_no = pay1.json()["payment_no"]
    show(f"首次开付款指令（HTTP {pay1.status_code}）", pay1.json())
    pay2 = c.post("/reimbursement/claims/RB-001/payment")
    show(f"重取同一指令（HTTP {pay2.status_code}，幂等重放，付款号不变）", pay2.json())

    def bank(kind, no, amount=None, rel=None, facts=None):
        body = {"kind": kind, "receipt_no": no, "payment_no": payment_no}
        if amount is not None:
            body["amount_cents"] = amount
        if rel is not None:
            body["related_receipt_no"] = rel
        if facts is not None:
            body["fact_ids"] = facts
        return c.post("/reimbursement/bank-receipts", json=body)

    # 5. 乱序回执之一：结案回执最先到，所列事实一个都没到 -> 继续等待
    r = bank("closure", "BK-CL", facts=["BK-D1", "BK-D2", "BK-R1"])
    show("① 结案先到、事实缺失：状态 open，占用不释放",
         r.json()["payment"]["reconciliation_status"])

    # 6. 乱序回执之二：冲正先于它指向的扣款 BK-D2 送达 -> 仍继续等待
    r = bank("reversal", "BK-R1", amount=50, rel="BK-D2")
    show("② 冲正先于扣款 BK-D2 送达：状态仍 open",
         r.json()["payment"]["reconciliation_status"])

    # 7. 第一条扣款
    r = bank("debit", "BK-D1", amount=300)
    show("③ 扣款 BK-D1（300 分）到达：还差 BK-D2",
         r.json()["payment"]["reconciliation_status"])

    # 8. 最后一条扣款到达，事实齐备：净额 = 300 + 100 - 50 = 350
    r = bank("debit", "BK-D2", amount=100)
    show("④ 扣款 BK-D2 到达，事实齐备，按净额结案", r.json()["payment"])

    # 9. 结案入账结果：净额为正 -> 4 件全部已报销；未支出的 50 分预算释放
    show("报销单结案状态", c.get("/reimbursement/claims/RB-001").json())
    show("账户：已支出 350、已报销 4 件、可用预算 9650",
         c.get(f"/reimbursement/accounts/{f1['id']}").json())

    # 10. 回执幂等与冲突：原样重送可重复接收；同号改内容报 409
    r1 = bank("debit", "BK-D1", amount=300)
    show(f"原样重送 BK-D1（HTTP {r1.status_code}，幂等）",
         r1.json()["idempotent_replay"])
    r2 = bank("debit", "BK-D1", amount=301)
    show(f"同号改内容（HTTP {r2.status_code} 冲突）", r2.json())

    # 11. 结案成功后再传清单外的新事实：财务对账异常看板可见，原入账不回滚
    r3 = bank("debit", "BK-D9", amount=10)
    show("⑤ 结案后新事实 BK-D9：付款转 exception，财务可在异常看板看到",
         r3.json()["payment"]["exception_reasons"])
    show("对账异常看板", c.get("/reimbursement/payments/exceptions").json())

    # 12. 原交付凭据保持不变，且结算数据不进入公示
    show("原交付凭据未被修改", c.get("/counter/deliveries/D-2026-0001").json())
    show("公示端（仍为空）", c.get("/public/rows").json())


if __name__ == "__main__":
    main()
