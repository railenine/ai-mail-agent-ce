"""Single-owner session management. Device handles cannot authenticate."""
import hmac
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from pydantic import BaseModel
from sqlalchemy import delete, select

from src.api import panel_login
from src.api.compose import require_owner_session
from src.db.panel_session import PanelSession

router = APIRouter(dependencies=[Depends(require_owner_session)])


class Device(BaseModel):
    id: str
    client: Literal["aima", "browser"]
    current: bool
    created_at: datetime
    expires_at: datetime


class Devices(BaseModel):
    items: list[Device]


def handle(key: str) -> str:
    return panel_login.digest("devices/v1\0" + key)[:32]


async def active(db, request: Request):
    now = panel_login.time.time()
    rows = (await db.execute(select(PanelSession.digest, PanelSession.expires_at)
                            .where(PanelSession.expires_at > now)
                            .order_by(PanelSession.expires_at.desc(), PanelSession.digest))).all()
    current = panel_login.stored_keys(request)
    if not any(row.digest in current for row in rows):
        raise HTTPException(401, detail="Войдите снова.")
    return rows, current


@router.get("/devices")
async def devices(request: Request) -> Devices:
    async with panel_login.AsyncSessionLocal() as db:
        rows, current = await active(db, request)
    return Devices(items=[Device(
        id=handle(key), client="aima" if key.startswith("aima:") else "browser",
        current=key in current,
        created_at=datetime.fromtimestamp(expires - panel_login.LIFETIME, timezone.utc),
        expires_at=datetime.fromtimestamp(expires, timezone.utc),
    ) for key, expires in rows])


@router.delete("/devices/{device_id}", status_code=204)
async def revoke(request: Request, device_id: str = Path(pattern=r"^[a-f0-9]{32}$")) -> Response:
    async with panel_login.AsyncSessionLocal.begin() as db:
        rows, current = await active(db, request)
        target = next((key for key, _ in rows if hmac.compare_digest(handle(key), device_id)), None)
        if target is None:
            raise HTTPException(404, detail="Сеанс уже завершён или не найден.")
        if target in current:
            raise HTTPException(409, detail="Для текущего сеанса используйте «Выйти».")
        result = await db.execute(delete(PanelSession).where(PanelSession.digest == target)
                                  .returning(PanelSession.digest))
        if not result.scalar_one_or_none():
            raise HTTPException(404, detail="Сеанс уже завершён.")
    return Response(status_code=204)
