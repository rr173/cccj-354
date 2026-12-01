"""SQLite 存储层。

只保存地块代码、物资类、统计期与按版本登记的整数数量；
不存放任何住户姓名或门牌号。
"""
from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS plots (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    code           TEXT NOT NULL UNIQUE,        -- 地块代码（非门牌、非住户信息）
    has_households INTEGER NOT NULL DEFAULT 1,  -- 是否有住户
    allowed        INTEGER NOT NULL DEFAULT 0   -- 已审核允许直接发布到任意精度
);

CREATE TABLE IF NOT EXISTS materials (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS periods (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    label      TEXT NOT NULL UNIQUE,
    start_date TEXT NOT NULL,   -- 固定统计期起止日期，创建后不改
    end_date   TEXT NOT NULL
);

-- 后台登记的底层数量：每个 地块×物资×时期×数据版本 一个整数
CREATE TABLE IF NOT EXISTS registrations (
    plot_id     INTEGER NOT NULL REFERENCES plots(id),
    material_id INTEGER NOT NULL REFERENCES materials(id),
    period_id   INTEGER NOT NULL REFERENCES periods(id),
    version     INTEGER NOT NULL,
    qty         INTEGER NOT NULL CHECK (qty >= 0),
    PRIMARY KEY (plot_id, material_id, period_id, version)
);

CREATE TABLE IF NOT EXISTS batches (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    period_id          INTEGER NOT NULL REFERENCES periods(id),
    material_id        INTEGER NOT NULL REFERENCES materials(id),
    data_version       INTEGER NOT NULL,
    kind               TEXT NOT NULL CHECK (kind IN ('normal', 'correction')),
    corrects_batch_id  INTEGER REFERENCES batches(id),   -- 更正批指向被更正批
    declared_unchanged TEXT NOT NULL DEFAULT '[]',       -- 更正批声明未改动的地块 id 列表
    effective_unchanged TEXT,                            -- 发布时核验后真正等同未知量的地块
    status             TEXT NOT NULL DEFAULT 'draft'
                       CHECK (status IN ('draft', 'published', 'rejected')),
    rejection          TEXT,                             -- 拒绝报告（JSON）
    created_by         TEXT NOT NULL DEFAULT 'admin',
    created_at         TEXT NOT NULL,
    published_at       TEXT
);

CREATE TABLE IF NOT EXISTS batch_rows (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id   INTEGER NOT NULL REFERENCES batches(id),
    seq        INTEGER NOT NULL,
    plots      TEXT NOT NULL,                -- JSON：排序去重后的地块 id 集合（冻结）
    value      INTEGER NOT NULL,             -- 后台按该版底层数据汇总出的整数（冻结）
    public_no  TEXT UNIQUE,                  -- 公开号，发布时分配，之后不可改写
    credential TEXT,                         -- 对冻结内容（集合/日期/值）的 SHA-256 凭证
    replaces   TEXT NOT NULL DEFAULT '[]'    -- 更正行可追溯的旧行公开号列表
);

-- 相邻版本间“同一未知量”链接：仅登记 声明未改动且登记值不变 的地块
CREATE TABLE IF NOT EXISTS version_links (
    period_id   INTEGER NOT NULL,
    material_id INTEGER NOT NULL,
    plot_id     INTEGER NOT NULL,
    version_a   INTEGER NOT NULL,
    version_b   INTEGER NOT NULL,
    PRIMARY KEY (period_id, material_id, plot_id, version_a, version_b)
);

-- ---------------- 站点单场发放后台（仅供后台操作，不进入公示） ----------------

-- 入库批号：一种物资 + 整数数量 + 捐赠方允许发放的地块集合
CREATE TABLE IF NOT EXISTS stock_batches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    material_id INTEGER NOT NULL REFERENCES materials(id),
    qty_total   INTEGER NOT NULL CHECK (qty_total > 0),
    qty_on_hand INTEGER NOT NULL CHECK (qty_on_hand >= 0),  -- 实物余量（交付才扣减）
    status      TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'quarantined')),
    -- 追溯批：位置号 1..qty_total；配箱产生的新箱也总是追溯批
    traceable   INTEGER NOT NULL DEFAULT 0,
    batch_no    TEXT,             -- 新箱的批号（= 配箱单号）；普通入库为空
    pack_id     INTEGER,          -- 若本批是某次配箱产生的新箱
    created_at  TEXT NOT NULL
);

-- 追溯批的“现存位置”区间（移库/交付只从区间中扣除，位置号保持原值）
CREATE TABLE IF NOT EXISTS stock_batch_positions (
    batch_id  INTEGER NOT NULL REFERENCES stock_batches(id),
    pos_start INTEGER NOT NULL CHECK (pos_start >= 1),
    pos_end   INTEGER NOT NULL CHECK (pos_end >= pos_start),
    PRIMARY KEY (batch_id, pos_start)
);

-- 来源映射：本批位置 [pos_start,pos_end] 对应最初入库批 root 的
-- [root_start,root_end]（分段线性，配箱后不再改写）
CREATE TABLE IF NOT EXISTS trace_segments (
    batch_id      INTEGER NOT NULL REFERENCES stock_batches(id),
    pos_start     INTEGER NOT NULL CHECK (pos_start >= 1),
    pos_end       INTEGER NOT NULL CHECK (pos_end >= pos_start),
    root_batch_id INTEGER NOT NULL REFERENCES stock_batches(id),
    root_start    INTEGER NOT NULL CHECK (root_start >= 1),
    root_end      INTEGER NOT NULL CHECK (root_end >= root_start),
    PRIMARY KEY (batch_id, pos_start)
);

-- 配箱单：pack_no 为幂等键；content 为规范化的取货明细（含顺序）
CREATE TABLE IF NOT EXISTS packs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    pack_no      TEXT NOT NULL UNIQUE,
    material_id  INTEGER NOT NULL REFERENCES materials(id),
    content      TEXT NOT NULL,
    qty_total    INTEGER NOT NULL CHECK (qty_total > 0),
    new_batch_id INTEGER NOT NULL REFERENCES stock_batches(id),
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pack_lines (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    pack_id         INTEGER NOT NULL REFERENCES packs(id),
    seq             INTEGER NOT NULL,
    source_batch_id INTEGER NOT NULL REFERENCES stock_batches(id),
    pos_start       INTEGER NOT NULL,
    pos_end         INTEGER NOT NULL,
    new_pos_start   INTEGER NOT NULL,
    new_pos_end     INTEGER NOT NULL
);

-- 召回通知：唯一通知号 + 最初入库批 + 该批位置区间；状态 active/lifted
CREATE TABLE IF NOT EXISTS recall_notices (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    notice_no       TEXT NOT NULL UNIQUE,
    origin_batch_id INTEGER NOT NULL REFERENCES stock_batches(id),
    pos_start       INTEGER NOT NULL CHECK (pos_start >= 1),
    pos_end         INTEGER NOT NULL CHECK (pos_end >= pos_start),
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'lifted')),
    created_at      TEXT NOT NULL,
    lifted_at       TEXT
);

CREATE TABLE IF NOT EXISTS stock_batch_plots (
    batch_id INTEGER NOT NULL REFERENCES stock_batches(id),
    plot_id  INTEGER NOT NULL REFERENCES plots(id),
    PRIMARY KEY (batch_id, plot_id)
);

-- 预约：只用业务单号，不登记住户姓名或门牌
CREATE TABLE IF NOT EXISTS reservations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,  -- id 升序 = 预约成功顺序
    order_no      TEXT NOT NULL UNIQUE,
    plot_id       INTEGER NOT NULL REFERENCES plots(id),
    material_id   INTEGER NOT NULL REFERENCES materials(id),
    qty_requested INTEGER NOT NULL CHECK (qty_requested > 0),
    qty_delivered INTEGER NOT NULL DEFAULT 0 CHECK (qty_delivered >= 0),
    qty_committed INTEGER NOT NULL DEFAULT 0 CHECK (qty_committed >= 0),
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'cancelled')),
    created_at    TEXT NOT NULL,
    cancelled_at  TEXT
);

-- 交付凭据：delivery_no 为幂等键
CREATE TABLE IF NOT EXISTS deliveries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_no TEXT NOT NULL UNIQUE,
    order_no    TEXT NOT NULL REFERENCES reservations(order_no),
    total_qty   INTEGER NOT NULL CHECK (total_qty > 0),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_lines (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
    batch_id    INTEGER NOT NULL REFERENCES stock_batches(id),
    qty         INTEGER NOT NULL CHECK (qty > 0)
);

-- 追溯批交付行实际取到的位置区间（普通批不登记）
CREATE TABLE IF NOT EXISTS delivery_line_positions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
    batch_id    INTEGER NOT NULL REFERENCES stock_batches(id),
    pos_start   INTEGER NOT NULL,
    pos_end     INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_delivery_line_positions_batch
    ON delivery_line_positions(batch_id, pos_start);

-- ---------------- 专项资金报销结算（仅供后台操作，不进入公示） ----------------

-- 资助账户：整数分预算、每件报销金额，以及可报销的物资/地块范围
CREATE TABLE IF NOT EXISTS funding_accounts (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    code                 TEXT NOT NULL UNIQUE,
    budget_cents         INTEGER NOT NULL CHECK (budget_cents > 0),
    per_item_cents       INTEGER NOT NULL CHECK (per_item_cents > 0),
    -- 占用中（受理后到结案/撤单前）的件数与预算；已支出为结案净额累计
    qty_reserved         INTEGER NOT NULL DEFAULT 0 CHECK (qty_reserved >= 0),
    qty_reimbursed       INTEGER NOT NULL DEFAULT 0 CHECK (qty_reimbursed >= 0),
    amount_reserved_cents INTEGER NOT NULL DEFAULT 0 CHECK (amount_reserved_cents >= 0),
    amount_spent_cents   INTEGER NOT NULL DEFAULT 0 CHECK (amount_spent_cents >= 0),
    created_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS funding_account_materials (
    account_id  INTEGER NOT NULL REFERENCES funding_accounts(id),
    material_id INTEGER NOT NULL REFERENCES materials(id),
    PRIMARY KEY (account_id, material_id)
);

CREATE TABLE IF NOT EXISTS funding_account_plots (
    account_id INTEGER NOT NULL REFERENCES funding_accounts(id),
    plot_id    INTEGER NOT NULL REFERENCES plots(id),
    PRIMARY KEY (account_id, plot_id)
);

-- 报销单：费用（整数分）只由后台按 总件数 × 账户每件金额 计算
CREATE TABLE IF NOT EXISTS reimbursement_claims (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_no          TEXT NOT NULL UNIQUE,
    account_id        INTEGER NOT NULL REFERENCES funding_accounts(id),
    status            TEXT NOT NULL DEFAULT 'accepted'
                      CHECK (status IN ('accepted', 'payment_issued',
                                        'cancelled', 'closed')),
    total_qty         INTEGER NOT NULL CHECK (total_qty > 0),
    amount_cents      INTEGER NOT NULL CHECK (amount_cents > 0),
    payment_no        TEXT UNIQUE,           -- 开指令时分配，稳定不变
    net_amount_cents  INTEGER,                -- 结案净额（扣款减冲正）
    created_at        TEXT NOT NULL,
    payment_issued_at TEXT,
    cancelled_at      TEXT,
    closed_at         TEXT
);

-- 报销明细：以交付凭据为依据；行本身即件数台账
-- （受理/在途/异常期间=占用；净额为正结案后=已报销；撤单或净额为零结案时删除）
CREATE TABLE IF NOT EXISTS claim_lines (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id    INTEGER NOT NULL REFERENCES reimbursement_claims(id),
    delivery_no TEXT NOT NULL REFERENCES deliveries(delivery_no),
    batch_id    INTEGER NOT NULL REFERENCES stock_batches(id),  -- 实际批号
    qty         INTEGER NOT NULL CHECK (qty > 0)
);

CREATE INDEX IF NOT EXISTS idx_claim_lines_delivery
    ON claim_lines(delivery_no, batch_id);

-- 付款指令的对账状态：一个付款号一行，开指令时创建
CREATE TABLE IF NOT EXISTS payment_reconciliations (
    payment_no               TEXT PRIMARY KEY,
    claim_id                 INTEGER NOT NULL REFERENCES reimbursement_claims(id),
    instruction_amount_cents INTEGER NOT NULL CHECK (instruction_amount_cents > 0),
    -- open=事实收集中（含结案先到、等待缺失回执）；exception=对账异常，占用保留；
    -- closed_ok=完整有效结案，已按净额入账
    status                   TEXT NOT NULL DEFAULT 'open'
                             CHECK (status IN ('open', 'exception', 'closed_ok')),
    exception_reasons        TEXT NOT NULL DEFAULT '[]',
    closure_receipt_no       TEXT,
    closure_fact_ids         TEXT,           -- 结案清单（规范排序后的 JSON）
    net_amount_cents         INTEGER,
    issued_at                TEXT NOT NULL,
    closed_at                TEXT
);

-- 银行回执：编号唯一；content 为语义字段的规范 JSON，用于同号改内容冲突判定
CREATE TABLE IF NOT EXISTS bank_receipts (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_no          TEXT NOT NULL UNIQUE,
    payment_no          TEXT NOT NULL,
    kind                TEXT NOT NULL CHECK (kind IN ('debit', 'reversal', 'closure')),
    amount_cents        INTEGER CHECK (amount_cents IS NULL OR amount_cents > 0),
    related_receipt_no  TEXT,                -- 冲正指向的原扣款编号（可晚于冲正送达）
    fact_ids            TEXT NOT NULL DEFAULT '[]',  -- 结案清单 JSON
    content             TEXT NOT NULL,       -- 规范语义内容（同号改内容即冲突）
    received_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bank_receipts_payment
    ON bank_receipts(payment_no);
"""


def connect(db_path: str) -> sqlite3.Connection:
    """每个请求独立连接；autocommit 模式，事务由业务层显式控制。"""
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(db_path: str) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
    finally:
        conn.close()


# 旧库补齐：CREATE TABLE IF NOT EXISTS 不会给既有表新增列。
_MIGRATIONS = {
    "stock_batches": [
        ("traceable", "INTEGER NOT NULL DEFAULT 0"),
        ("batch_no", "TEXT"),
        ("pack_id", "INTEGER"),
    ],
    "delivery_lines": [
        ("positions", "TEXT"),
    ],
}


def _migrate(conn) -> None:
    for table, columns in _MIGRATIONS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
