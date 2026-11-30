"""站点单场发放后台演示：入库 -> 预约 -> 隔离 -> 交付保护 -> 幂等重送 -> 取消。

运行：python3 examples/counter_demo.py  （在项目根目录，使用临时数据库）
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
    print(json.dumps(obj, ensure_ascii=False, indent=2)[:1000])


def main():
    db = Path(tempfile.mkdtemp()) / "counter_demo.db"
    app = create_app(str(db))
    c = TestClient(app)

    # 1. 沿用地块与物资编号
    p1 = c.post("/plots", json={"code": "P-1"}).json()["id"]
    p2 = c.post("/plots", json={"code": "P-2"}).json()["id"]
    m = c.post("/materials", json={"name": "大米"}).json()["id"]

    # 2. 入库批号：物资 + 整数数量 + 捐赠方允许发放的地块
    b1 = c.post("/counter/stock-batches", json={
        "material_id": m, "qty": 5, "plot_ids": [p1]}).json()["id"]
    b2 = c.post("/counter/stock-batches", json={
        "material_id": m, "qty": 5, "plot_ids": [p1, p2]}).json()["id"]
    show("入库两个批号", c.get("/counter/stock-batches").json())

    # 3. 预约（只用业务单号）：须能一次承诺全量且保持旧预约可领量
    show("预约 A（P-1 要 5）", c.post("/counter/reservations", json={
        "order_no": "A", "plot_id": p1, "material_id": m, "qty": 5}).json())
    show("预约 B（P-2 要 5）", c.post("/counter/reservations", json={
        "order_no": "B", "plot_id": p2, "material_id": m, "qty": 5}).json())
    r = c.post("/counter/reservations", json={
        "order_no": "C", "plot_id": p1, "material_id": m, "qty": 1})
    show(f"预约 C 被拒（HTTP {r.status_code}）：库存已被承诺占满", r.json())

    # 4. 交付保护：A 若从 b2 取货会让 B 的承诺无法兑现 -> 整次拒绝，换 b1 成功
    r = c.post("/counter/deliveries", json={
        "delivery_no": "D1", "order_no": "A", "lines": [{"batch_id": b2, "qty": 2}]})
    show(f"A 从批号 {b2} 取货被拒（HTTP {r.status_code}）", r.json())
    r = c.post("/counter/deliveries", json={
        "delivery_no": "D1", "order_no": "A", "lines": [{"batch_id": b1, "qty": 2}]})
    show(f"A 改从批号 {b1} 分次交付 2 件（HTTP {r.status_code}）", r.json())

    # 5. 幂等：同一交付号重送同一内容 -> 原凭据；提交其他内容 -> 409
    r = c.post("/counter/deliveries", json={
        "delivery_no": "D1", "order_no": "A", "lines": [{"batch_id": b1, "qty": 2}]})
    show(f"D1 重送（HTTP {r.status_code}，幂等重放）", r.json())
    r = c.post("/counter/deliveries", json={
        "delivery_no": "D1", "order_no": "A", "lines": [{"batch_id": b1, "qty": 3}]})
    show(f"D1 改内容（HTTP {r.status_code}，冲突）", r.json())

    # 6. 隔离批号 b2：B 的可领归零、待补货出现；解除隔离后按序恢复
    r = c.post(f"/counter/stock-batches/{b2}/quarantine")
    show(f"隔离批号 {b2} 后需补货的预约", r.json()["backordered_orders"])
    show("B 的当前状态", c.get("/counter/reservations/B").json())
    c.post(f"/counter/stock-batches/{b2}/unquarantine")
    show("解除隔离后 B 恢复", c.get("/counter/reservations/B").json())

    # 7. 取消：只结束未交付部分（已交付 2 保留），释放的承诺库存可补给其他预约
    show("取消 A（已交付 2 保留，释放未交付承诺）",
         c.post("/counter/reservations/A/cancel").json())
    r = c.post("/counter/reservations", json={
        "order_no": "C", "plot_id": p1, "material_id": m, "qty": 3})
    show(f"C 重新预约（HTTP {r.status_code}）", r.json())

    # 8. 公示端不受发放数据影响
    show("公示端（仍为空）", c.get("/public/rows").json())


if __name__ == "__main__":
    main()
