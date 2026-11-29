"""端到端演示：登记 -> 发布 -> 重叠攻击被拒 -> 合并重提 -> 显式更正链。

运行：python3 examples/demo.py  （在项目根目录，使用临时数据库）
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
    print(json.dumps(obj, ensure_ascii=False, indent=2)[:1200])


def main():
    db = Path(tempfile.mkdtemp()) / "demo.db"
    app = create_app(str(db))
    c = TestClient(app)

    # 1. 后台登记：地块（W-1 已审核允许任意精度；P-1/P-2 有住户 = 受保护）
    plots = {}
    for code, hh, al in [("P-1", True, False), ("P-2", True, False), ("W-1", True, True)]:
        plots[code] = c.post("/plots", json={
            "code": code, "has_households": hh, "allowed": al}).json()["id"]
    mid = c.post("/materials", json={"name": "大米"}).json()["id"]
    pid = c.post("/periods", json={
        "label": "2026Q3", "start_date": "2026-07-01", "end_date": "2026-09-30"}).json()["id"]
    c.post("/registrations", json=[
        {"plot_id": plots["P-1"], "material_id": mid, "period_id": pid, "version": 1, "qty": 3},
        {"plot_id": plots["P-2"], "material_id": mid, "period_id": pid, "version": 1, "qty": 4},
        {"plot_id": plots["W-1"], "material_id": mid, "period_id": pid, "version": 1, "qty": 5},
    ])

    # 2. 第一批：{W-1} 与 {P-1,P-2}，值由后台汇总
    b1 = c.post("/batches", json={"period_id": pid, "material_id": mid, "rows": [
        {"plots": [plots["W-1"]]}, {"plots": [plots["P-1"], plots["P-2"]]}]}).json()
    show("第一批草稿（值由后台按 v1 汇总）", b1["rows"])
    show("第一批发布", c.post(f"/batches/{b1['id']}/publish").json())

    # 3. 重叠攻击：再发 {P-1} -> P-2 = {P-1,P-2} - {P-1} 被推出 -> 整批拒绝
    b2 = c.post("/batches", json={"period_id": pid, "material_id": mid,
                                  "rows": [{"plots": [plots["P-1"]]}]}).json()
    r = c.post(f"/batches/{b2['id']}/publish")
    show(f"重叠攻击被拒（HTTP {r.status_code}）", r.json()["detail"])

    # 4. 数据更正：v2 中 P-2 由 4 改为 9；更正批声明 P-1 未改动
    c.post("/registrations", json=[
        {"plot_id": plots["P-1"], "material_id": mid, "period_id": pid, "version": 2, "qty": 3},
        {"plot_id": plots["P-2"], "material_id": mid, "period_id": pid, "version": 2, "qty": 9},
        {"plot_id": plots["W-1"], "material_id": mid, "period_id": pid, "version": 2, "qty": 5},
    ])
    b3 = c.post("/batches", json={
        "period_id": pid, "material_id": mid, "kind": "correction",
        "corrects_batch_id": b1["id"], "data_version": 2,
        "declared_unchanged": [plots["P-1"], plots["W-1"]],
        "rows": [{"plots": [plots["P-1"], plots["P-2"]],
                  "replaces": [b1["rows"][1]["row_id"]]}]}).json()
    show("更正批发布（保留旧公开号，新行可追溯到旧行）",
         c.post(f"/batches/{b3['id']}/publish").json())

    # 5. 公开端：旧值冻结保留，新值并存，凭证可校验
    show("公开端行（冻结集合/日期/值 + 凭证）", c.get("/public/rows").json())


if __name__ == "__main__":
    main()
