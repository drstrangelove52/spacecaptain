"""Maschinengruppen: Maschinen, für die dieselbe Einweisung gilt.

Eine Gruppe ist nur eine Abkürzung beim Vergeben. Massgebend bleiben die einzelnen Einträge in `permissions`;
Gruppen werden bei der Zugangsprüfung nie ausgewertet.
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import LogType, Machine, MachineGroup, User
from app.schemas import MachineGroupCreate, MachineGroupOut, MachineGroupUpdate
from app.services import logger as log_svc
from app.services.auth import get_current_user, require_power_manager

router = APIRouter(prefix="/machine-groups", tags=["machine-groups"])


async def _check_name(db: AsyncSession, name: str | None, group_id: int | None = None) -> str:
    name = (name or "").strip()
    if not name:
        raise HTTPException(400, "Name fehlt")
    other = (await db.execute(select(MachineGroup).where(MachineGroup.name == name))).scalar_one_or_none()
    if other and other.id != group_id:
        raise HTTPException(409, "Gruppe existiert bereits")
    return name


async def _set_machines(db: AsyncSession, group_id: int, machine_ids: list[int]) -> None:
    """Setzt die Mitglieder. Eine Maschine gehört höchstens zu einer Gruppe und wechselt gegebenenfalls."""
    found = set((await db.execute(select(Machine.id).where(Machine.id.in_(machine_ids)))).scalars().all())
    if found != set(machine_ids):
        raise HTTPException(404, "Maschine nicht gefunden")
    await db.execute(update(Machine).where(Machine.group_id == group_id, Machine.id.not_in(machine_ids)).values(group_id=None))
    await db.execute(update(Machine).where(Machine.id.in_(machine_ids)).values(group_id=group_id))


async def _get(db: AsyncSession, group_id: int) -> MachineGroup:
    group = await db.get(MachineGroup, group_id)
    if not group:
        raise HTTPException(404, "Gruppe nicht gefunden")
    return group


@router.get("", response_model=list[MachineGroupOut])
async def list_groups(db: AsyncSession = Depends(get_db), _: User = Depends(get_current_user)):
    return (await db.execute(select(MachineGroup).order_by(MachineGroup.name))).scalars().all()


@router.post("", response_model=MachineGroupOut)
async def create_group(payload: MachineGroupCreate, db: AsyncSession = Depends(get_db),
                       current: User = Depends(require_power_manager)):
    group = MachineGroup(name=await _check_name(db, payload.name))
    db.add(group)
    await db.flush()
    await _set_machines(db, group.id, payload.machine_ids)
    await db.commit()
    await db.refresh(group)
    await log_svc.log(db, LogType.machine_group_created,
                      f"Maschinengruppe {group.name} angelegt ({len(set(payload.machine_ids))} Maschinen)", user_id=current.id)
    return group


@router.patch("/{group_id}", response_model=MachineGroupOut)
async def update_group(group_id: int, payload: MachineGroupUpdate, db: AsyncSession = Depends(get_db),
                       current: User = Depends(require_power_manager)):
    group = await _get(db, group_id)
    changes = payload.model_dump(exclude_unset=True)
    if "name" in changes:
        group.name = await _check_name(db, changes["name"], group_id)
    if changes.get("machine_ids") is not None:
        await _set_machines(db, group_id, changes["machine_ids"])
    await db.commit()
    await db.refresh(group)
    await log_svc.log(db, LogType.machine_group_updated, f"Maschinengruppe {group.name} bearbeitet",
                      user_id=current.id, meta={"changed": list(changes.keys())})
    return group


@router.delete("/{group_id}")
async def delete_group(group_id: int, db: AsyncSession = Depends(get_db),
                       current: User = Depends(require_power_manager)):
    """Löscht nur die Gruppe. Maschinen und vergebene Berechtigungen bleiben."""
    group = await _get(db, group_id)
    name = group.name
    await db.execute(update(Machine).where(Machine.group_id == group_id).values(group_id=None))
    await db.delete(group)
    await db.commit()
    await log_svc.log(db, LogType.machine_group_deleted, f"Maschinengruppe {name} gelöscht", user_id=current.id)
    return {"ok": True}
