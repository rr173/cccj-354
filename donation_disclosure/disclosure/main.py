"""FastAPI 接口层。

注意：所有请求模型 extra='forbid'，调用者传入 value 等字段会直接 422，
拟公开值只能由后台按该版底层登记数据汇总。
"""
from __future__ import annotations

import os
from typing import Literal, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import service
from .db import init_db


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlotIn(Strict):
    code: str = Field(min_length=1, description="地块代码，非门牌非住户信息")
    has_households: bool = True
    allowed: bool = Field(default=False, description="已审核允许直接发布到任意精度")


class PlotPatch(Strict):
    has_households: Optional[bool] = None
    allowed: Optional[bool] = None


class MaterialIn(Strict):
    name: str = Field(min_length=1)


class PeriodIn(Strict):
    label: str = Field(min_length=1)
    start_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    end_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


class RegistrationIn(Strict):
    plot_id: int
    material_id: int
    period_id: int
    version: int = Field(ge=1)
    qty: int = Field(ge=0)


class RowIn(Strict):
    plots: list[int] = Field(min_length=1, description="底层地块 id 集合")
    replaces: list[int] = Field(default_factory=list,
                                description="更正行可追溯的旧行 row_id 列表")


class BatchIn(Strict):
    period_id: int
    material_id: int
    kind: Literal["normal", "correction"] = "normal"
    data_version: Optional[int] = Field(default=None, ge=1)
    corrects_batch_id: Optional[int] = None
    declared_unchanged: list[int] = Field(default_factory=list)
    rows: list[RowIn] = Field(min_length=1)
    created_by: str = "admin"


class DeriveIn(Strict):
    keep_row_ids: list[int] = Field(default_factory=list)
    merge_groups: list[list[int]] = Field(default_factory=list)
    created_by: str = "admin"


def create_app(db_path: str) -> FastAPI:
    init_db(db_path)
    app = FastAPI(
        title="捐赠去向公开服务",
        version="1.0.0",
        description="固定统计期捐赠去向公开；只保证受保护地块数量"
                    "不可被公开行的有理线性组合解出。",
    )
    app.state.db_path = str(db_path)

    @app.exception_handler(service.ServiceError)
    async def _service_error(_: Request, exc: service.ServiceError):
        return JSONResponse(status_code=exc.status, content={"detail": exc.detail})

    db = app.state.db_path

    # ---------------- 后台登记 ----------------
    @app.post("/plots", status_code=201)
    def add_plot(p: PlotIn):
        return service.add_plot(db, p.code, p.has_households, p.allowed)

    @app.get("/plots")
    def list_plots():
        return service.list_plots(db)

    @app.patch("/plots/{plot_id}")
    def patch_plot(plot_id: int, p: PlotPatch):
        return service.set_plot_flags(db, plot_id, p.has_households, p.allowed)

    @app.post("/materials", status_code=201)
    def add_material(m: MaterialIn):
        return service.add_material(db, m.name)

    @app.get("/materials")
    def list_materials():
        return service.list_materials(db)

    @app.post("/periods", status_code=201)
    def add_period(p: PeriodIn):
        return service.add_period(db, p.label, p.start_date, p.end_date)

    @app.get("/periods")
    def list_periods():
        return service.list_periods(db)

    @app.post("/registrations")
    def register(regs: list[RegistrationIn]):
        return service.upsert_registrations(db, [r.model_dump() for r in regs])

    @app.get("/registrations")
    def list_regs(period_id: int, material_id: int, version: Optional[int] = None):
        return service.list_registrations(db, period_id, material_id, version)

    # ---------------- 发布批 ----------------
    @app.post("/batches", status_code=201)
    def create_batch(b: BatchIn):
        return service.create_batch(
            db,
            period_id=b.period_id, material_id=b.material_id, kind=b.kind,
            data_version=b.data_version, corrects_batch_id=b.corrects_batch_id,
            declared_unchanged=b.declared_unchanged,
            rows=[r.model_dump() for r in b.rows], created_by=b.created_by,
        )

    @app.get("/batches")
    def list_batches():
        return service.list_batches(db)

    @app.get("/batches/{batch_id}")
    def get_batch(batch_id: int):
        return service.batch_detail(db, batch_id)

    @app.post("/batches/{batch_id}/validate")
    def validate_batch(batch_id: int):
        return service.validate_batch(db, batch_id)

    @app.post("/batches/{batch_id}/publish")
    def publish_batch(batch_id: int):
        return service.publish_batch(db, batch_id)

    @app.post("/batches/{batch_id}/derive", status_code=201)
    def derive_batch(batch_id: int, d: DeriveIn):
        return service.derive_batch(db, batch_id, d.keep_row_ids, d.merge_groups,
                                    d.created_by)

    # ---------------- 公开端 ----------------
    @app.get("/public/rows")
    def get_public_rows(period_id: Optional[int] = None,
                        material_id: Optional[int] = None):
        return service.public_rows(db, period_id, material_id)

    @app.get("/public/rows/{public_no}")
    def get_public_row(public_no: str):
        return service.public_row_by_no(db, public_no)

    return app


app = create_app(os.environ.get("DD_DB_PATH", "disclosure.db"))
