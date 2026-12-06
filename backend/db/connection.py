from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Iterator

from backend.config import DB_PATH as _CONFIG_DB_PATH, SEED_PATH
from backend.db.schema import SCHEMA_SQL

UTC_FMT = "%Y-%m-%dT%H:%M:%SZ"

# 模块级默认路径；测试可 monkeypatch 本属性或设置 GLASSDRAW_DB 环境变量。
DB_PATH = _CONFIG_DB_PATH


def _resolve_db_path() -> str:
    # 每次建连动态解析：避免测试模块在 backend 导入之后才设置 GLASSDRAW_DB
    # （收集顺序不同）导致路径被导入期常量钉死。
    return os.environ.get("GLASSDRAW_DB") or DB_PATH


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def _hash_password(raw: str) -> str:
    return hashlib.sha256(f"glassdraw::{raw}".encode("utf-8")).hexdigest()


def get_connection() -> sqlite3.Connection:
    db_path = _resolve_db_path()
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # 并发处置争用时让写锁等待而不是立刻 "database is locked"
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def db_session() -> Generator[sqlite3.Connection, None, None]:
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_database(force_seed: bool = False) -> None:
    with db_session() as conn:
        conn.executescript(SCHEMA_SQL)
        _run_migrations(conn)
        cur = conn.execute("SELECT COUNT(*) AS c FROM users")
        count = int(cur.fetchone()["c"])
        if count == 0 or force_seed:
            _load_seed(conn)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _run_migrations(conn: sqlite3.Connection) -> None:
    """对旧库做幂等加列（CREATE TABLE IF NOT EXISTS 不会更新已存在的表）。"""
    shadow_cols = _table_columns(conn, "shadow_holds")
    if shadow_cols and "stage" not in shadow_cols:
        conn.execute("ALTER TABLE shadow_holds ADD COLUMN stage TEXT NOT NULL DEFAULT 'shadow'")
    if shadow_cols and "confirmed_by" not in shadow_cols:
        conn.execute("ALTER TABLE shadow_holds ADD COLUMN confirmed_by INTEGER")
    if shadow_cols and "confirmed_at" not in shadow_cols:
        conn.execute("ALTER TABLE shadow_holds ADD COLUMN confirmed_at TEXT")


def _load_seed(conn: sqlite3.Connection) -> None:
    if not SEED_PATH.exists():
        _minimal_seed(conn)
        return
    payload = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    for table in (
        "users",
        "maint_plates",
        "kiln_slots",
        "furnace_runs",
        "anneal_curves",
        "wall_gauges",
        "ship_lots",
        "stress_stamps",
        "shadow_holds",
        "mutex_events",
        "disposition_entries",
        "audit_chronicle",
    ):
        rows = payload.get(table, [])
        if not rows:
            continue
        cols = list(rows[0].keys())
        if table == "users" and "password" in cols:
            cols = [c for c in cols if c != "password"] + ["password_hash"]
        placeholders = ",".join("?" for _ in cols)
        sql = f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({placeholders})"
        for row in rows:
            item = dict(row)
            if table == "users" and "password" in row:
                item["password_hash"] = _hash_password(item.pop("password", ""))
            conn.execute(sql, [item[c] for c in cols])


def _minimal_seed(conn: sqlite3.Connection) -> None:
    now = _utc_now()
    conn.execute(
        "INSERT INTO users (username, password_hash, display_name, role, active, created_at)"
        " VALUES (?,?,?,?,?,?)",
        ("op01", _hash_password("op01"), "一线操作员", "operator", 1, now),
    )
    conn.execute(
        "INSERT INTO kiln_slots (slot_code, zone, capacity_tubes, occupied_count, cooling_lane)"
        " VALUES (?,?,?,?,?)",
        ("K-A01", "退火段", 120, 0, 0),
    )


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


def fetch_all(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cur = conn.execute(sql, params)
    return [row_to_dict(r) for r in cur.fetchall()]  # type: ignore[misc]


def fetch_one(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    cur = conn.execute(sql, params)
    return row_to_dict(cur.fetchone())