"""配箱后的定向召回演示：追溯入库 -> 跨批配箱 -> 继续拆分 -> 交付 -> 召回。

运行：python3 examples/recall_demo.py  （在项目根目录，使用临时数据库）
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
    db = Path(tempfile.mkdtemp()) / "recall_demo.db"
    app = create_app(str(db))
    c = TestClient(app)

    # 1. 沿用地块与物资编号
    p1 = c.post("/plots", json={"code": "P-1"}).json()["id"]
    p2 = c.post("/plots", json={"code": "P-2"}).json()["id"]
    m = c.post("/materials", json={"name": "大米"}).json()["id"]

    # 2. 追溯入库：两批同类物资，各 10 件，位置号 1..10
    a = c.post("/counter/stock-batches", json={
        "material_id": m, "qty": 10, "plot_ids": [p1, p2],
        "traceable": True}).json()["id"]
    b = c.post("/counter/stock-batches", json={
        "material_id": m, "qty": 10, "plot_ids": [p1],
        "traceable": True}).json()["id"]
    show("追溯入库两批", [c.get(f"/counter/stock-batches/{x}").json() for x in (a, b)])

    # 3. 跨批配箱：从 A 取 1..4、从 B 取 6..8 装入新箱；新箱地块取交集 {P-1}
    r = c.post("/counter/packs", json={"pack_no": "PK-1", "lines": [
        {"batch_id": a, "pos_start": 1, "pos_end": 4},
        {"batch_id": b, "pos_start": 6, "pos_end": 8}]})
    show(f"配箱 PK-1（HTTP {r.status_code}）", r.json())
    box = r.json()["new_batch_id"]

    # 4. 新箱可继续拆分配箱
    r = c.post("/counter/packs", json={"pack_no": "PK-2", "lines": [
        {"batch_id": box, "pos_start": 2, "pos_end": 4}]})
    show(f"再从新箱拆出 PK-2（HTTP {r.status_code}）", r.json())
    show("A / B / 新箱的现存位置", {
        "A": c.get(f"/counter/stock-batches/{a}").json()["present_positions"],
        "B": c.get(f"/counter/stock-batches/{b}").json()["present_positions"],
        "BOX": c.get(f"/counter/stock-batches/{box}").json()["present_positions"]})

    # 5. 同一位置再取 -> 409；同一配箱单号原样重送 -> 200 幂等
    r = c.post("/counter/packs", json={"pack_no": "PK-3", "lines": [
        {"batch_id": a, "pos_start": 3, "pos_end": 5}]})
    show(f"重复取 A 的位置 3（HTTP {r.status_code}）", r.json())
    r = c.post("/counter/packs", json={"pack_no": "PK-1", "lines": [
        {"batch_id": a, "pos_start": 1, "pos_end": 4},
        {"batch_id": b, "pos_start": 6, "pos_end": 8}]})
    show(f"PK-1 原样重送（HTTP {r.status_code}，幂等）", r.json())

    # 6. 预约与按位置号升序交付
    show("预约 A-单（P-1 要 15）", c.post("/counter/reservations", json={
        "order_no": "A-单", "plot_id": p1, "material_id": m, "qty": 15}).json())
    r = c.post("/counter/deliveries", json={
        "delivery_no": "D1", "order_no": "A-单",
        "lines": [{"batch_id": a, "qty": 3}]})
    show(f"交付 3 件（HTTP {r.status_code}）：从最小现存位置 5 起按升序取", r.json())

    # 7. 召回：捐赠方只召回原批 A 的位置 2..8
    r = c.post("/counter/recalls", json={
        "notice_no": "RC-1", "origin_batch_id": a,
        "pos_start": 2, "pos_end": 8})
    body = r.json()
    show(f"召回通知 RC-1（HTTP {r.status_code}）", body)
    show("受影响现存批号与位置", body["affected_batches"])
    show("受影响交付号与件数", body["affected_deliveries"])
    show("A 的停发/可发放位置", {
        "recall_suspended": c.get(f"/counter/stock-batches/{a}").json()[
            "recall_suspended_positions"],
        "distributable": c.get(f"/counter/stock-batches/{a}").json()[
            "distributable_positions"]})

    # 8. 停发位置不能再交付或配箱
    r = c.post("/counter/deliveries", json={
        "delivery_no": "D2", "order_no": "A-单",
        "lines": [{"batch_id": a, "qty": 8}]})
    show(f"想从 A 再交付 8 件（HTTP {r.status_code}）", r.json())

    # 9. 重叠通知 + 解除：解除 RC-1 后，仍被 RC-2 覆盖的位置继续停发
    #    （此时 A 现存的只有 8..10；RC-1=2..8 命中 8，RC-2=6..9 命中 8..9）
    c.post("/counter/recalls", json={
        "notice_no": "RC-2", "origin_batch_id": a, "pos_start": 6, "pos_end": 9})
    show("再开重叠通知 RC-2（A 现存中停发 8..9）", c.get(
        f"/counter/stock-batches/{a}").json()["recall_suspended_positions"])
    show("解除 RC-1 后（8..9 仍受 RC-2 约束，继续停发）", c.post(
        "/counter/recalls/RC-1/lift").json()["affected_batches"])

    # 10. 后台幂等：同号改内容 -> 409
    r = c.post("/counter/recalls", json={
        "notice_no": "RC-2", "origin_batch_id": a, "pos_start": 1, "pos_end": 2})
    show(f"RC-2 改内容（HTTP {r.status_code}，冲突）", r.json())

    # 11. 未启用追溯的批号照常入库、预约、交付，凭据无位置字段
    plain = c.post("/counter/stock-batches", json={
        "material_id": m, "qty": 5, "plot_ids": [p1]}).json()["id"]
    show(f"普通批号 {plain}（traceable=False）",
         c.get(f"/counter/stock-batches/{plain}").json())

    # 12. 公示端仍不含发放/召回数据
    show("公示端（仍为空）", c.get("/public/rows").json())


if __name__ == "__main__":
    main()
