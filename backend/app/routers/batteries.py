from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import Battery, User, LogType
from app.models_inventory import InvPosition
from app.schemas import BatteryCreate, BatteryOut, BatteryUpdate
from app.services.auth import get_current_user, require_power_manager
from app.services import inventory as inv
from app.services import logger as log_svc

router = APIRouter(prefix="/batteries", tags=["batteries"])


async def _out(db: AsyncSession, batteries: list[Battery]) -> list[BatteryOut]:
    """Akkus mit Code und Pfad ihres Platzes im Inventar."""
    places = await inv.positions_info(db, [b.position_id for b in batteries])
    out = []
    for b in batteries:
        o = BatteryOut.model_validate(b)
        o.position = places.get(b.position_id)
        out.append(o)
    return out


async def _check_position(db: AsyncSession, position_id: Optional[int]) -> None:
    if position_id is not None and await db.get(InvPosition, position_id) is None:
        raise HTTPException(status_code=404, detail="Platz nicht gefunden")


@router.get("", response_model=list[BatteryOut])
async def list_batteries(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
):
    result = await db.execute(select(Battery).order_by(Battery.created_at.desc()))
    return await _out(db, result.scalars().all())


@router.post("", response_model=BatteryOut)
async def create_battery(
    payload: BatteryCreate,
    db: AsyncSession = Depends(get_db),
    current: User = Depends(require_power_manager),
):
    await _check_position(db, payload.position_id)
    battery = Battery(**payload.model_dump())
    db.add(battery)
    await db.commit()
    await db.refresh(battery)
    await log_svc.log(db, LogType.battery_created, f"Akku {battery.label} hinzugefügt", user_id=current.id)
    return (await _out(db, [battery]))[0]


@router.patch("/{battery_id}", response_model=BatteryOut)
async def update_battery(
    battery_id: int,
    payload: BatteryUpdate,
    db: AsyncSession = Depends(get_db),
    current: User = Depends(require_power_manager),
):
    battery = await db.get(Battery, battery_id)
    if not battery:
        raise HTTPException(status_code=404, detail="Nicht gefunden")
    changes = payload.model_dump(exclude_unset=True)
    await _check_position(db, changes.get("position_id"))
    for k, v in changes.items():
        setattr(battery, k, v)
    await db.commit()
    await db.refresh(battery)
    await log_svc.log(db, LogType.battery_updated, f"Akku {battery.label} bearbeitet",
                      user_id=current.id, meta={"changed": list(changes.keys())})
    return (await _out(db, [battery]))[0]


@router.delete("/{battery_id}")
async def delete_battery(
    battery_id: int,
    db: AsyncSession = Depends(get_db),
    current: User = Depends(require_power_manager),
):
    battery = await db.get(Battery, battery_id)
    if not battery:
        raise HTTPException(status_code=404, detail="Nicht gefunden")
    await log_svc.log(db, LogType.battery_deleted, f"Akku {battery.label} gelöscht", user_id=current.id)
    await db.delete(battery)
    await db.commit()
    return {"ok": True}
