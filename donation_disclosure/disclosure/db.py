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
    created_at  TEXT NOT NULL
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
    finally:
        conn.close()
