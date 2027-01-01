"""Statuswechsel einer Maschine: Begründung ist Pflicht und steht im Aktivitätslog."""
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import LogType, Machine, MachineStatus
from app.services import logger as log_svc

STATUS_LABELS = {
    MachineStatus.online: "Freigegeben",
    MachineStatus.offline: "Gesperrt",
    MachineStatus.maintenance: "In Wartung",
}
REASON_MAX = 300


def require_reason(reason) -> str:
    """Bereinigte Begründung; 400, wenn sie fehlt oder zu lang ist."""
    text = " ".join(reason.split()) if isinstance(reason, str) else ""
    if not text:
        raise HTTPException(400, "Bitte begründen, warum der Status geändert wird")
    if len(text) > REASON_MAX:
        raise HTTPException(400, f"Die Begründung darf höchstens {REASON_MAX} Zeichen lang sein")
    return text


async def log_status_change(db: AsyncSession, machine: Machine, old, reason: str, user_id: int | None) -> None:
    old, new = MachineStatus(old), MachineStatus(machine.status)
    await log_svc.log(
        db, LogType.machine_updated,
        f"{machine.name}: {STATUS_LABELS[old]} → {STATUS_LABELS[new]}. Begründung: {reason}",
        machine_id=machine.id, user_id=user_id,
        meta={"changed": ["status"], "old_status": old.value, "status": new.value, "comment": reason},
    )
