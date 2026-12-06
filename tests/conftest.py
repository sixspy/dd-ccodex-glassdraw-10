"""gd_f10（错发管须整车退回或影子扣留择一）测试共享夹具。

每个测试用例拿到独立临时库：种子来自 fixtures/seed.json，其中含
复现夹具 ``glassdraw-10``：整车 40 支错发，发运栏仍是 ``shipped``（已发出），
账上既无整车退回也无扣留（disposition IS NULL），本车占窑位 ``K-G10`` 40 支。

测试只通过 ``backend.db.connection.DB_PATH`` 模块全局切换数据库路径，
业务服务每次调用都经 ``get_connection()`` 读取，因此服务层多线程争用
与 TestClient/真实 HTTP 都落在同一个隔离库上。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.db import connection as db_conn
from backend.db.connection import init_database
from backend.main import app

LOT_CODE = "glassdraw-10"
SLOT_CODE = "K-G10"
WHOLE_QTY = 40

ROOT = Path(__file__).resolve().parent.parent


def login(client: TestClient, username: str = "op01", password: str = "op01") -> str:
    r = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, f"登录失败 {username}: {r.text}"
    return r.json()["token"]


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def query(db_path: str | Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def query_one(db_path: str | Path, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    rows = query(db_path, sql, params)
    return rows[0] if rows else None


class F10World:
    """一个隔离的 glassdraw-10 复现世界。"""

    def __init__(self, db_path: Path, client: TestClient) -> None:
        self.db_path = db_path
        self.client = client
        self.token_op01 = login(client, "op01", "op01")
        self.token_qc02 = login(client, "qc02", "qc02")
        r = client.get("/api/v1/shipping/lots", headers=bearer(self.token_op01))
        assert r.status_code == 200, r.text
        self.lot = next(item for item in r.json()["items"] if item["lot_code"] == LOT_CODE)
        self.lot_id = int(self.lot["id"])

    def h(self, token: str) -> dict[str, str]:
        return bearer(token)

    def lot_row(self) -> dict[str, Any]:
        row = query_one(
            self.db_path, "SELECT * FROM ship_lots WHERE id = ?", (self.lot_id,)
        )
        assert row is not None
        return row

    def slot_row(self, slot_code: str = SLOT_CODE) -> dict[str, Any]:
        row = query_one(self.db_path, "SELECT * FROM kiln_slots WHERE slot_code = ?", (slot_code,))
        assert row is not None
        return row

    def chronicle(self, lot_code: str = LOT_CODE) -> list[dict[str, Any]]:
        r = self.client.get(
            "/api/v1/audit/chronicle",
            params={"lot_code": lot_code},
            headers=self.h(self.token_op01),
        )
        assert r.status_code == 200, r.text
        return r.json()["items"]

    def stats(self) -> dict[str, Any]:
        r = self.client.get("/api/v1/shipping/stats", headers=self.h(self.token_op01))
        assert r.status_code == 200, r.text
        return r.json()


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> F10World:
    db_path = tmp_path / "gd_f10_world.db"
    # 动态解析优先读 GLASSDRAW_DB；同时补丁模块常量兜底
    monkeypatch.setenv("GLASSDRAW_DB", str(db_path))
    monkeypatch.setattr(db_conn, "DB_PATH", str(db_path))
    init_database(force_seed=True)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield F10World(db_path, client)


@pytest.fixture()
def fresh_round_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """供多轮服务层争用：每轮一个全新种子库并切换连接全局路径。"""

    def _make(name: str = "round.db") -> Path:
        path = tmp_path / name
        monkeypatch.setenv("GLASSDRAW_DB", str(path))
        monkeypatch.setattr(db_conn, "DB_PATH", str(path))
        init_database(force_seed=True)
        return path

    return _make
