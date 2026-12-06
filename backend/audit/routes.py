"""编年审计 API：处置留痕查询（需登录）。"""
from __future__ import annotations

from fastapi import APIRouter, Header

from backend.audit import service as audit_svc
from backend.identity.routes import _require_session

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("/chronicle")
def chronicle(
    lot_code: str | None = None,
    lot_id: int | None = None,
    authorization: str | None = Header(default=None),
) -> dict:
    _require_session(authorization)
    return {"items": audit_svc.list_chronicle(lot_code=lot_code, lot_id=lot_id)}
