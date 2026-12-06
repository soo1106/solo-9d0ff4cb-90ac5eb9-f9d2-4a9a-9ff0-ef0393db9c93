"""SQLite 连接管理与建表。

并发模型：FastAPI 线程池中每个请求一个连接；所有写事务均以
``BEGIN IMMEDIATE`` 开始，立即获取 RESERVED 锁，把写操作在 SQLite
层面串行化。配合 WAL，读不阻塞写、写不阻塞读，但两个写事务不可能
同时通过容量核对，从而保证核对与生效基于同一个实际用量快照。
"""
from __future__ import annotations

import sqlite3
import threading

from . import config

_init_lock = threading.Lock()
_initialized = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS volume (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    guarantee   INTEGER NOT NULL CHECK (guarantee >= 0),
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS block (
    volume_id   INTEGER NOT NULL REFERENCES volume(id) ON DELETE CASCADE,
    block_index INTEGER NOT NULL CHECK (block_index >= 0),
    data        BLOB NOT NULL,
    PRIMARY KEY (volume_id, block_index)
);
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(
        config.DB_PATH,
        timeout=30.0,
        isolation_level=None,  # 手工管理事务
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db() -> None:
    """幂等建库建表。"""
    global _initialized
    with _init_lock:
        if _initialized:
            return
        conn = _connect()
        try:
            # executescript 自身会先提交当前事务再逐条执行 DDL，
            # DDL 在 SQLite 中即事务化，无需再包一层显式事务
            conn.executescript(SCHEMA)
        finally:
            conn.close()
        _initialized = True


def get_conn() -> sqlite3.Connection:
    """请求级连接，请求结束时关闭。"""
    conn = _connect()
    try:
        yield conn
    finally:
        conn.close()
