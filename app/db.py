"""SQLite 连接、schema 与事务辅助（起航裁定通知 / 异议 / 交班清单）。

表结构：
- race             单场单行（id=1），登记发令时刻等上下文；
- ocs_boats        抢线名单（软移除留痕，更正后可重新登记）；
- observations     退回 / 再次过线观察（软删除；通知只冻结签发时的有效观察）；
- notices          起航裁定通知（不可变：重启判定与所据观察快照同事务入账）；
- applications     异议申请（每通知号一单 UNIQUE，open/closed）；
- handover_sheets  交班清单头（开单时刻）；
- handover_sheet_items  清单行（开单瞬间的待办快照，按受理顺序 seq 编号）。

并发策略：
- WAL + busy_timeout；所有写操作 BEGIN IMMEDIATE 提前拿写锁；
- 通知签发的「读观察 -> 判定 -> 快照入账」在同一立即事务内完成，
  并发更正不会插到判定与快照之间；
- 异议申请靠 notice_id UNIQUE 约束 + 事务内查重双保险，每号至多一单；
- 清单行只在开单事务内插入，之后申请办结不修改清单行。
"""
from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from .timeutil import now_utc, to_iso

DB_PATH = os.environ.get("RULING_DB", "data/ruling.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS race (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    name        TEXT NOT NULL DEFAULT '帆船赛起航裁定（单场）',
    start_time  TEXT,                              -- 发令时刻（UTC ISO，上下文用）
    start_note  TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- 抢线（OCS）名单。软移除保留更正痕迹；boat_id 为主键，可重新登记。
CREATE TABLE IF NOT EXISTS ocs_boats (
    boat_id     TEXT PRIMARY KEY,                  -- 帆号 / 船名标识
    note        TEXT,
    added_at    TEXT NOT NULL,
    removed_at  TEXT                               -- NULL 表示仍在名单内
);

-- 观察记录：return=船身完全退回起航侧；outward=再次向赛道过线。
CREATE TABLE IF NOT EXISTS observations (
    id           TEXT PRIMARY KEY,                 -- obs_xxxxxxxx
    boat_id      TEXT NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('return', 'outward')),
    observed_at  TEXT NOT NULL,                    -- 事件时刻（允许倒序补记）
    source       TEXT NOT NULL DEFAULT 'field'
                 CHECK (source IN ('field', 'video', 'manual')),
    note         TEXT,
    created_at   TEXT NOT NULL,                   -- 服务端登记时刻
    updated_at   TEXT NOT NULL,
    deleted_at   TEXT                              -- 软删除；判定与通知快照均排除
);
CREATE INDEX IF NOT EXISTS idx_obs_boat_time ON observations(boat_id, observed_at);
CREATE INDEX IF NOT EXISTS idx_obs_active    ON observations(deleted_at);

-- 起航裁定通知：一旦签发不可变。重启判定字段与 snapshot_json 中的观察
-- 来自同一事务内读到的同一份有效数据；之后更正名单/观察不影响本行。
CREATE TABLE IF NOT EXISTS notices (
    id                       TEXT PRIMARY KEY,     -- ntc_xxxxxxxx（通知号）
    boat_id                  TEXT NOT NULL,
    issued_at                TEXT NOT NULL,        -- 签发入账的服务端时刻（申请期限锚点）
    application_deadline     TEXT NOT NULL,        -- issued_at + 受理窗口（冗余展示）
    restarted                INTEGER NOT NULL,     -- 0/1：当时是否构成重新起航
    restart_at               TEXT,                 -- 重新起航时刻（outward 事件时刻）
    return_at                TEXT,                 -- 所据退回时刻
    outward_observation_id   TEXT,                 -- 所据过线观察 id
    return_observation_id    TEXT,                 -- 所据退回观察 id
    basis_observation_ids    TEXT NOT NULL,        -- JSON：判定引用的观察 id 列表
    dataset_fingerprint      TEXT NOT NULL,        -- 签发时该船有效数据集指纹
    snapshot_json            TEXT NOT NULL,        -- 完整冻结快照（船、观察、判定）
    created_at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notices_boat ON notices(boat_id, issued_at, id);

-- 异议申请：船队凭通知号提交；每个通知号至多受理一单。
CREATE TABLE IF NOT EXISTS applications (
    id              TEXT PRIMARY KEY,              -- apn_xxxxxxxx（申请号）
    notice_id       TEXT NOT NULL UNIQUE,          -- 每号只收一单
    boat_id         TEXT NOT NULL,                 -- 冗余自通知，便于清单展示
    statement       TEXT NOT NULL,                 -- 异议说明
    submitted_by    TEXT,                          -- 提交方（队名/代表）
    submitted_at    TEXT NOT NULL,                 -- 服务端入账时刻（窗口判定基准）
    status          TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'closed')),
    closed_at       TEXT,
    resolution      TEXT,                          -- upheld/rejected/other
    resolution_note TEXT,
    handled_by      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_app_status_time ON applications(status, submitted_at, id);

-- 交班清单头。
CREATE TABLE IF NOT EXISTS handover_sheets (
    id           TEXT PRIMARY KEY,                 -- sht_xxxxxxxx（清单号）
    note         TEXT,
    item_count   INTEGER NOT NULL,                 -- 开单时待办总数
    created_at   TEXT NOT NULL                     -- 开单时刻
);

-- 交班清单行：开单瞬间待办申请的不可变快照，按受理顺序 seq 从 1 编号。
-- 申请中途办结不修改本行；实时状态通过 application_id 另查。
CREATE TABLE IF NOT EXISTS handover_sheet_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_id         TEXT NOT NULL,
    seq              INTEGER NOT NULL,
    application_id   TEXT NOT NULL,
    notice_id        TEXT NOT NULL,
    boat_id          TEXT NOT NULL,
    submitted_at     TEXT NOT NULL,
    status_snapshot  TEXT NOT NULL,                -- 开单时状态（正常恒为 open）
    UNIQUE(sheet_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_sheet_items_seq ON handover_sheet_items(sheet_id, seq);
"""


def connect() -> sqlite3.Connection:
    """新建一个 SQLite 连接（autocommit，事务由调用方显式控制）。

    check_same_thread=False：FastAPI 同步 yield 依赖可能在线程池的不同
    线程中创建/关闭连接；每请求独占连接、请求内串行使用，写串行化仍由
    BEGIN IMMEDIATE + busy_timeout + WAL 保证。
    """
    path = os.path.abspath(DB_PATH)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE 写事务；异常回滚，正常提交。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def init_db() -> None:
    """建表并确保单行 race 存在。"""
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        now = to_iso(now_utc())
        conn.execute(
            "INSERT OR IGNORE INTO race (id, created_at, updated_at) VALUES (1, ?, ?)",
            (now, now),
        )
    finally:
        conn.close()
