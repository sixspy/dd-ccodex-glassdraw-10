"""编年审计服务：错发处置的全程留痕。

关键约束：``append_event`` 接收处置事务已经打开的连接，把审计行写进**同一个
数据库事务**——处置成功则留痕一起提交；处置中途失败回滚则不留任何
「已处理」审计。争用败路的 denied 留痕由 ``record_denied`` 用独立短事务写入，
只记录「谁的哪一路被拒」，不产生任何处置状态变更。
"""
from __future__ import annotations

import json
from typing import Any

from backend.db.connection import UTC_FMT, fetch_all, get_connection

CUT = "错发管须整车退回或影子扣留择一"

EVENT_RETURN = "mis_ship.return"
EVENT_SHADOW_INTAKE = "mis_ship.shadow_intake"
EVENT_HOLD_CONFIRM = "mis_ship.hold_confirm"
EVENT_DENIED = "mis_ship.disposition_denied"


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime(UTC_FMT)


def append_event(
    conn: Any,
    *,
    event_code: str,
    outcome: str = "committed",
    terminal: int = 1,
    lot_id: int | None = None,
    lot_code: str | None = None,
    actor_id: int | None = None,
    actor_name: str | None = None,
    mode: str | None = None,
    qty_tubes: int = 0,
    before_status: str | None = None,
    after_status: str | None = None,
    detail: dict[str, Any] | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """在调用方事务连接上插入一条编年事件，返回 {id, seq}。"""
    now = created_at or _utc_now()
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM audit_chronicle").fetchone()
    seq = int(row[0] if not hasattr(row, "keys") else row["next_seq"])
    cur = conn.execute(
        "INSERT INTO audit_chronicle "
        "(seq, event_code, lot_id, lot_code, actor_id, actor_name, mode, qty_tubes, "
        " before_status, after_status, outcome, terminal, detail_json, created_at) "
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            seq,
            event_code,
            lot_id,
            lot_code,
            actor_id,
            actor_name,
            mode,
            int(qty_tubes),
            before_status,
            after_status,
            outcome,
            int(terminal),
            json.dumps(detail or {}, ensure_ascii=False),
            now,
        ),
    )
    return {"id": int(cur.lastrowid), "seq": seq, "created_at": now}


def record_denied(
    *,
    lot_id: int,
    lot_code: str | None,
    actor_id: int | None,
    actor_name: str | None,
    mode: str,
    qty_tubes: int,
    before_status: str | None,
    reason: str,
) -> dict[str, Any]:
    """争用败路留痕（独立短事务，绝不改动 ship_lots/shadow_holds/分录）。"""
    conn = get_connection()
    try:
        info = append_event(
            conn,
            event_code=EVENT_DENIED,
            outcome="denied",
            terminal=0,
            lot_id=lot_id,
            lot_code=lot_code,
            actor_id=actor_id,
            actor_name=actor_name,
            mode=mode,
            qty_tubes=qty_tubes,
            before_status=before_status,
            after_status=before_status,
            detail={"reason": reason, "cut": CUT},
        )
        conn.commit()
        return info
    finally:
        conn.close()


def list_chronicle(
    lot_code: str | None = None,
    lot_id: int | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        sql = "SELECT * FROM audit_chronicle WHERE 1=1"
        params: list[Any] = []
        if lot_code:
            sql += " AND lot_code = ?"
            params.append(lot_code)
        if lot_id is not None:
            sql += " AND lot_id = ?"
            params.append(lot_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        rows = fetch_all(conn, sql, tuple(params))
        for row in rows:
            raw = row.get("detail_json")
            try:
                row["detail"] = json.loads(raw) if raw else {}
            except (TypeError, json.JSONDecodeError):
                row["detail"] = {}
        return rows
    finally:
        conn.close()
