"""
Machine Session Service
"""
from datetime import datetime
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
import asyncio
import logging

from app.models import Machine, MachineSession, SessionEndedBy, LogType
from app.services.plug import switch_plug, get_plug_status, switch_all_machine_plugs
from app.services import logger as log_svc

log = logging.getLogger(__name__)

# Globaler Leerlauf-Status: {machine_id: datetime seit wann im Leerlauf}
# Wird vom idle_watcher befüllt und von der API gelesen
idle_since_global: dict[int, datetime] = {}

# session_source einer Session, die durch externes Einschalten (Taste am Stecker) entstand
EXTERNAL_SOURCE = "external"


async def external_session_machine_ids(db: AsyncSession) -> set[int]:
    """Maschinen, deren laufende Session durch externes Einschalten entstand (keiner Person zugeordnet)."""
    res = await db.execute(select(MachineSession.machine_id).where(
        MachineSession.ended_at.is_(None), MachineSession.session_source == EXTERNAL_SOURCE))
    return set(res.scalars().all())


async def start_session(db: AsyncSession, machine: Machine, guest_id: int) -> MachineSession:
    """Startet eine neue Nutzungssession. Schreibt direkt per UPDATE in die DB."""
    # Offene Session abschließen
    if machine.current_guest_id:
        await end_session(db, machine, ended_by=SessionEndedBy.system)

    now = datetime.utcnow()

    # Session-Eintrag anlegen
    session = MachineSession(
        machine_id=machine.id,
        guest_id=guest_id,
        started_at=now,
    )
    db.add(session)

    # Machine direkt per UPDATE schreiben — umgeht SQLAlchemy-Cache-Probleme
    await db.execute(
        update(Machine)
        .where(Machine.id == machine.id)
        .values(current_guest_id=guest_id, session_manager_id=None, session_started_at=now)
    )

    # In-memory Objekt auch aktualisieren
    machine.current_guest_id = guest_id
    machine.session_manager_id = None
    machine.session_started_at = now

    await db.commit()
    await db.refresh(session)
    log.info(f"Session gestartet: machine_id={machine.id}, guest_id={guest_id}")
    return session


async def start_manager_session(
    db: AsyncSession,
    machine: Machine,
    user_id: int | None,
    source: str = "manager",
) -> MachineSession:
    """Startet eine Manager-Session (kein Gast, aber Idle-Policy gilt)."""
    # Offene Session abschliessen
    if machine.session_started_at:
        await end_session(db, machine, ended_by=SessionEndedBy.system)

    now = datetime.utcnow()
    session = MachineSession(
        machine_id=machine.id, guest_id=None, manager_id=user_id,
        started_at=now, session_source=source,
    )
    db.add(session)

    await db.execute(
        update(Machine)
        .where(Machine.id == machine.id)
        .values(current_guest_id=None, session_manager_id=user_id, session_started_at=now)
    )
    machine.current_guest_id = None
    machine.session_manager_id = user_id
    machine.session_started_at = now

    await db.commit()
    await db.refresh(session)
    log.info(f"Manager-Session gestartet: machine_id={machine.id}, user_id={user_id}")
    return session


async def end_session(
    db: AsyncSession,
    machine: Machine,
    ended_by: SessionEndedBy = SessionEndedBy.guest,
    energy_wh: float = None,
) -> MachineSession | None:
    """Beendet die aktive Session einer Maschine."""
    result = await db.execute(
        select(MachineSession).where(
            MachineSession.machine_id == machine.id,
            MachineSession.ended_at == None,
        ).order_by(MachineSession.started_at.desc())
    )
    session = result.scalars().first()

    now = datetime.utcnow()
    added_hours = 0.0
    if session:
        session.ended_at = now
        session.ended_by = ended_by
        if session.started_at:
            session.duration_min = round((now - session.started_at).total_seconds() / 60, 2)
            added_hours = round((now - session.started_at).total_seconds() / 3600, 4)
        if energy_wh is not None:
            session.energy_wh = round(energy_wh, 3)

    # Machine direkt per UPDATE zurücksetzen + total_hours inkrementieren
    await db.execute(
        update(Machine)
        .where(Machine.id == machine.id)
        .values(
            current_guest_id=None,
            session_manager_id=None,
            session_started_at=None,
            total_hours=Machine.total_hours + added_hours,
        )
    )
    machine.current_guest_id = None
    machine.session_manager_id = None
    machine.session_started_at = None
    machine.total_hours = (machine.total_hours or 0.0) + added_hours

    await db.commit()
    log.info(f"Session beendet: machine_id={machine.id}, by={ended_by}")

    # Nächsten in der Warteliste benachrichtigen
    try:
        from app.services.queue_service import notify_next_in_queue
        from app.services.system_settings import get_system_settings
        sys_settings = await get_system_settings(db)
        await notify_next_in_queue(db, machine.id, sys_settings.queue_reservation_minutes)
    except Exception as e:
        log.error(f"Queue-Benachrichtigung fehlgeschlagen: {e}")

    return session


def has_idle_policy(machine) -> bool:
    return (machine.idle_power_w or 0) > 0 and (machine.idle_timeout_min or 0) > 0


def runs_unattended(machine) -> bool:
    """Hat einen Stecker, bleibt bei Raumschluss an und hat keine Leerlauf-Automatik: liefe unbegrenzt weiter."""
    return bool(machine.plug_type != "none" and machine.plug_ip) \
        and not machine.force_off_on_close and not has_idle_policy(machine)


# Maschinen, deren Leerlauf-Abschaltung fehlschlug (nur einmal pro Ausfall loggen)
_idle_off_failed: set[int] = set()


async def check_idle(db: AsyncSession) -> None:
    """Schaltet Maschinen nach Ablauf ihrer Leerlaufzeit ab."""
    from app.services.system_settings import get_system_settings
    idle_since = idle_since_global
    query = select(Machine).where(
        Machine.plug_type != "none",
        Machine.idle_power_w.is_not(None),
        Machine.idle_timeout_min.is_not(None),
        Machine.session_started_at.is_not(None),      # Gast- UND Manager-Sessions
    )
    # Gesperrt/in Wartung: bei offenem Raum arbeitet evtl. jemand daran, nach dem Schliessen nicht mehr
    if (await get_system_settings(db)).room_open:
        query = query.where(Machine.status == "online")

    for m in (await db.execute(query)).scalars().all():
        name, machine_id = m.name, m.id
        try:
            power = (await get_plug_status(m)).get("power_w")
            if power is None or power > m.idle_power_w:
                idle_since.pop(machine_id, None)
                continue
            since    = idle_since.setdefault(machine_id, datetime.utcnow())
            idle_min = (datetime.utcnow() - since).total_seconds() / 60
            if idle_min < m.idle_timeout_min:
                continue

            ok, msg = await switch_all_machine_plugs(m, "off", db)
            if not ok:                                 # noch an: Session läuft weiter, nächster Versuch in 60 s
                log.warning(f"Idle-Timeout: {name} liess sich nicht ausschalten — {msg}")
                if machine_id not in _idle_off_failed:
                    _idle_off_failed.add(machine_id)
                    await log_svc.log(db, LogType.error, f"Leerlauf-Abschaltung fehlgeschlagen: {name} — {msg}",
                                      machine_id=machine_id)
                continue
            _idle_off_failed.discard(machine_id)
            log.info(f"Idle-Timeout: {name} nach {idle_min:.1f} min")
            duration_h = (datetime.utcnow() - m.session_started_at).total_seconds() / 3600
            await end_session(db, m, ended_by=SessionEndedBy.idle_timeout, energy_wh=power * duration_h)
            await log_svc.log(db, LogType.idle_off,
                              f"Leerlauf-Abschaltung: {name} nach {idle_min:.0f} min — {msg}",
                              machine_id=machine_id, meta={"power_w": power, "idle_min": idle_min})
            idle_since.pop(machine_id, None)
        except Exception as e:
            log.error(f"Idle-Watcher Fehler ({name}): {e}")


async def idle_watcher(app):
    """Prüft alle 60s ob Maschinen im Leerlauf sind und schaltet sie ab."""
    from app.database import AsyncSessionLocal
    while True:
        await asyncio.sleep(60)
        try:
            async with AsyncSessionLocal() as db:
                await check_idle(db)
        except Exception as e:
            log.error(f"Idle-Watcher Fehler: {e}")


async def queue_watcher(app):
    """Prüft alle 60s auf abgelaufene Queue-Benachrichtigungen und rückt vor."""
    from app.database import AsyncSessionLocal
    from app.services.queue_service import expire_stale_notifications
    from app.services.system_settings import get_system_settings

    while True:
        await asyncio.sleep(60)
        try:
            async with AsyncSessionLocal() as db:
                sys_settings = await get_system_settings(db)
                await expire_stale_notifications(db, sys_settings.queue_reservation_minutes)
        except Exception as e:
            log.error(f"Queue-Watcher Fehler: {e}")
