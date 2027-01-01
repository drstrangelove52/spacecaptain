"""
Raum-Öffnungs- und Schliesslogik.

close_room(): schliesst den Raum und schaltet alle Maschinen mit force_off_on_close=True aus.
open_room():  öffnet den Raum.
require_open(): Einschalten nur bei offenem Raum, auch für Lab Manager. Sonst würde das Schliessen die
                Maschine nicht mehr erfassen und sie bliebe unbemerkt an. Ausschalten ist immer erlaubt.
"""
import logging
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Machine, LogType, SessionEndedBy
from app.services.plug import switch_all_machine_plugs
from app.services.session import end_session
from app.services.system_settings import get_system_settings
from app.services import logger as log_svc


log = logging.getLogger(__name__)


async def require_open(db: AsyncSession) -> None:
    if not (await get_system_settings(db)).room_open:
        raise HTTPException(409, "Der Makerspace ist geschlossen. Zum Einschalten zuerst öffnen.")


async def open_room(db: AsyncSession, user_id: int | None = None, reason: str = "manuell") -> None:
    s = await get_system_settings(db)
    s.room_open = True
    s.room_open_since = datetime.utcnow()
    await db.commit()
    await log_svc.log(db, LogType.room_opened,
                      f"Raum geöffnet ({reason})", user_id=user_id)


async def close_room(db: AsyncSession, user_id: int | None = None, reason: str = "manuell") -> list[str]:
    """Gibt die Namen der Maschinen zurück, die sich nicht ausschalten liessen."""
    s = await get_system_settings(db)
    s.room_open = False
    s.room_open_since = None
    await db.commit()
    await log_svc.log(db, LogType.room_closed,
                      f"Raum geschlossen ({reason})", user_id=user_id)

    # Maschinen mit force_off_on_close ausschalten
    failed: list[str] = []
    res = await db.execute(
        select(Machine).where(Machine.force_off_on_close == True)
    )
    for machine in res.scalars().all():
        name, machine_id = machine.name, machine.id
        try:
            if machine.plug_type != "none" and machine.plug_ip:
                ok, msg = await switch_all_machine_plugs(machine, "off", db)
                if not ok:                             # noch an: Session weiterlaufen lassen und melden
                    failed.append(name)
                    await log_svc.log(db, LogType.error,
                                      f"Bei Raumschluss nicht ausgeschaltet: {name} — {msg}",
                                      machine_id=machine_id, user_id=user_id)
                    continue
            if machine.session_started_at:
                # machine nach commit neu laden (plug-switch hat commit ausgelöst)
                m2 = (await db.execute(
                    select(Machine).where(Machine.id == machine.id)
                )).scalar_one_or_none()
                if m2 and m2.session_started_at:
                    await end_session(db, m2, ended_by=SessionEndedBy.system)
        except Exception as e:
            log.error(f"force_off_on_close Fehler ({name}): {e}")
            failed.append(name)
    return failed
