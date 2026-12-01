"""FastAPI 接口层。

注意：所有请求模型 extra='forbid'，调用者传入 value 等字段会直接 422，
拟公开值只能由后台按该版底层登记数据汇总。
"""
from __future__ import annotations

import os
from typing import Annotated, Literal, Optional, Union

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import counter, recall, reimbursement, service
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


# ---------------- 站点发放后台（单场；不进入公示） ----------------

class StockBatchIn(Strict):
    material_id: int
    qty: int = Field(ge=1, description="入库整数件数")
    plot_ids: list[int] = Field(min_length=1,
                                description="捐赠方允许发放的地块 id 集合")
    traceable: bool = Field(default=False,
                            description="启用追溯：每件获得 1..qty 的批内位置号")


class PackLineIn(Strict):
    batch_id: int = Field(description="来源追溯批号")
    pos_start: int = Field(ge=1, description="取货位置闭区间起点（含）")
    pos_end: int = Field(ge=1, description="取货位置闭区间止点（含）")


class PackIn(Strict):
    pack_no: str = Field(min_length=1, description="配箱单号（幂等键）")
    lines: list[PackLineIn] = Field(min_length=1,
                                    description="按装入顺序登记的来源批号及位置区间")
    batch_no: Optional[str] = Field(default=None,
                                    description="新箱批号；缺省用配箱单号")


class RecallIn(Strict):
    notice_no: str = Field(min_length=1, description="召回通知号（幂等键）")
    origin_batch_id: int = Field(description="最初入库批号")
    pos_start: int = Field(ge=1, description="该入库批位置闭区间起点（含）")
    pos_end: int = Field(ge=1, description="该入库批位置闭区间止点（含）")


class ReservationIn(Strict):
    order_no: str = Field(min_length=1,
                          description="业务单号；不登记住户姓名或门牌")
    plot_id: int
    material_id: int
    qty: int = Field(ge=1, description="所需件数，须能一次承诺全量")


class DeliveryLineIn(Strict):
    batch_id: int
    qty: int = Field(ge=1)


class DeliveryIn(Strict):
    delivery_no: str = Field(min_length=1, description="交付号（幂等键）")
    order_no: str = Field(min_length=1)
    lines: list[DeliveryLineIn] = Field(min_length=1,
                                        description="实际使用的批号及各自件数")


# ---------------- 专项资金报销结算（仅供后台；不进入公示） ----------------

class FundingAccountIn(Strict):
    code: str = Field(min_length=1)
    budget_cents: int = Field(ge=1, description="预算，整数分")
    per_item_cents: int = Field(ge=1, description="每件报销金额，整数分")
    material_ids: list[int] = Field(min_length=1, description="可报销物资 id")
    plot_ids: list[int] = Field(min_length=1, description="可报销地块 id")


class ClaimLineIn(Strict):
    delivery_no: str = Field(min_length=1, description="交付号（报销依据）")
    batch_id: int = Field(description="交付凭据上的实际批号")
    qty: int = Field(ge=1, description="本次报销件数")


class ClaimIn(Strict):
    claim_no: str = Field(min_length=1)
    account_id: int
    lines: list[ClaimLineIn] = Field(min_length=1)
    # 费用字段故意不接受：每张单的费用由后台按 总件数×每件金额 计算


class DebitReceiptIn(Strict):
    kind: Literal["debit"]
    receipt_no: str = Field(min_length=1, description="银行回执唯一编号")
    payment_no: str = Field(min_length=1)
    amount_cents: int = Field(ge=1)


class ReversalReceiptIn(Strict):
    kind: Literal["reversal"]
    receipt_no: str = Field(min_length=1)
    payment_no: str = Field(min_length=1)
    amount_cents: int = Field(ge=1)
    related_receipt_no: str = Field(min_length=1,
                                    description="冲正所指原扣款的回执编号（可先于扣款送达）")


class ClosureReceiptIn(Strict):
    kind: Literal["closure"]
    receipt_no: str = Field(min_length=1)
    payment_no: str = Field(min_length=1)
    fact_ids: list[str] = Field(description="该付款号下完整的扣款、冲正回执编号；零笔给空清单")


BankReceiptIn = Annotated[
    Union[DebitReceiptIn, ReversalReceiptIn, ClosureReceiptIn],
    Field(discriminator="kind"),
]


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

    # ---------------- 站点发放后台（单场；仅供后台，不进入公示） ----------------
    @app.post("/counter/stock-batches", status_code=201)
    def counter_add_stock(b: StockBatchIn):
        return counter.create_stock_batch(db, b.material_id, b.qty, b.plot_ids,
                                          b.traceable)

    @app.get("/counter/stock-batches")
    def counter_list_stock():
        return counter.list_stock_batches(db)

    @app.get("/counter/stock-batches/{batch_id}")
    def counter_get_stock(batch_id: int):
        return counter.get_stock_batch(db, batch_id)

    @app.post("/counter/stock-batches/{batch_id}/quarantine")
    def counter_quarantine(batch_id: int):
        return counter.set_batch_status(db, batch_id, "quarantined")

    @app.post("/counter/stock-batches/{batch_id}/unquarantine")
    def counter_unquarantine(batch_id: int):
        return counter.set_batch_status(db, batch_id, "active")

    @app.post("/counter/reservations", status_code=201)
    def counter_reserve(r: ReservationIn):
        return counter.create_reservation(db, r.order_no, r.plot_id,
                                          r.material_id, r.qty)

    @app.get("/counter/reservations")
    def counter_list_reservations():
        return counter.list_reservations(db)

    @app.get("/counter/reservations/{order_no}")
    def counter_get_reservation(order_no: str):
        return counter.get_reservation(db, order_no)

    @app.post("/counter/reservations/{order_no}/cancel")
    def counter_cancel(order_no: str):
        return counter.cancel_reservation(db, order_no)

    @app.post("/counter/deliveries", status_code=201)
    def counter_deliver(d: DeliveryIn, response: Response):
        receipt, replayed = counter.deliver(
            db, d.delivery_no, d.order_no, [l.model_dump() for l in d.lines])
        if replayed:
            response.status_code = 200
            receipt["idempotent_replay"] = True
        return receipt

    @app.get("/counter/deliveries")
    def counter_list_deliveries(order_no: Optional[str] = None):
        return counter.list_deliveries(db, order_no)

    @app.get("/counter/deliveries/{delivery_no}")
    def counter_get_delivery(delivery_no: str):
        return counter.get_delivery(db, delivery_no)

    # ---------------- 配箱与定向召回后台（仅供后台，不进入公示） ----------------
    @app.post("/counter/packs", status_code=201)
    def counter_create_pack(p: PackIn, response: Response):
        result, replayed = recall.create_pack(
            db, p.pack_no, [l.model_dump() for l in p.lines], p.batch_no)
        if replayed:
            response.status_code = 200
            result["idempotent_replay"] = True
        return result

    @app.get("/counter/packs")
    def counter_list_packs():
        return recall.list_packs(db)

    @app.get("/counter/packs/{pack_no}")
    def counter_get_pack(pack_no: str):
        return recall.get_pack(db, pack_no)

    @app.post("/counter/recalls", status_code=201)
    def counter_create_recall(r: RecallIn, response: Response):
        result, replayed = recall.create_recall(
            db, r.notice_no, r.origin_batch_id, r.pos_start, r.pos_end)
        if replayed:
            response.status_code = 200
            result["idempotent_replay"] = True
        return result

    @app.get("/counter/recalls")
    def counter_list_recalls():
        return recall.list_recalls(db)

    @app.get("/counter/recalls/{notice_no}")
    def counter_get_recall(notice_no: str):
        return recall.get_recall(db, notice_no)

    @app.post("/counter/recalls/{notice_no}/lift")
    def counter_lift_recall(notice_no: str):
        return recall.lift_recall(db, notice_no)

    # ---------------- 专项资金报销结算（仅供后台，不进入公示） ----------------
    @app.post("/reimbursement/accounts", status_code=201)
    def rb_create_account(a: FundingAccountIn):
        return reimbursement.create_funding_account(
            db, a.code, a.budget_cents, a.per_item_cents,
            a.material_ids, a.plot_ids)

    @app.get("/reimbursement/accounts")
    def rb_list_accounts():
        return reimbursement.list_funding_accounts(db)

    @app.get("/reimbursement/accounts/{account_id}")
    def rb_get_account(account_id: int):
        return reimbursement.get_funding_account(db, account_id)

    @app.post("/reimbursement/claims", status_code=201)
    def rb_create_claim(c: ClaimIn):
        return reimbursement.create_claim(
            db, c.claim_no, c.account_id, [l.model_dump() for l in c.lines])

    @app.get("/reimbursement/claims")
    def rb_list_claims(account_id: Optional[int] = None):
        return reimbursement.list_claims(db, account_id)

    @app.get("/reimbursement/claims/{claim_no}")
    def rb_get_claim(claim_no: str):
        return reimbursement.get_claim(db, claim_no)

    @app.post("/reimbursement/claims/{claim_no}/cancel")
    def rb_cancel_claim(claim_no: str):
        return reimbursement.cancel_claim(db, claim_no)

    @app.post("/reimbursement/claims/{claim_no}/payment", status_code=201)
    def rb_issue_payment(claim_no: str, response: Response):
        instruction, replayed = reimbursement.issue_payment(db, claim_no)
        if replayed:
            response.status_code = 200
            instruction["idempotent_replay"] = True
        return instruction

    @app.post("/reimbursement/bank-receipts", status_code=201)
    def rb_receive_receipt(r: BankReceiptIn, response: Response):
        result, replayed = reimbursement.receive_receipt(db, r.model_dump())
        if replayed:
            response.status_code = 200
            result["idempotent_replay"] = True
        return result

    @app.get("/reimbursement/payments")
    def rb_list_payments(status: Optional[str] = None):
        return reimbursement.list_payments(db, status)

    @app.get("/reimbursement/payments/exceptions")
    def rb_list_exceptions():
        return reimbursement.list_exceptions(db)

    @app.get("/reimbursement/payments/{payment_no}")
    def rb_get_payment(payment_no: str):
        return reimbursement.get_payment(db, payment_no)

    return app


app = create_app(os.environ.get("DD_DB_PATH", "disclosure.db"))
