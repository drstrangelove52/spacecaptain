"""
Gäste-Authentifizierung & Maschinenzugang
"""
import secrets
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException, Request, Header
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, text, delete
from jose import JWTError, jwt
import bcrypt
import logging
from pydantic import BaseModel
from typing import Optional

from app.database import get_db
from app.models import Guest, Machine, Permission, LogType, ActivityLog, User, MachineQueue, QueueStatus, SystemSettings
from app.config import get_settings
from app.services import logger as log_svc
from app.services import login_guard
from app.services.auth import get_current_user, get_client_ip, bearer_or_query
from app.config import APP_TIMEZONE
from app.services.system_settings import get_system_settings

def _local_iso(dt):
    if dt is None: return None
    from datetime import timezone
    return dt.replace(tzinfo=timezone.utc).astimezone(APP_TIMEZONE).isoformat()
from app.services.plug import switch_plug, get_plug_status, switch_all_machine_plugs
from app.services.session import start_session, end_session, external_session_machine_ids
from app.models import SessionEndedBy

router = APIRouter(prefix="/guest", tags=["guest"])
settings = get_settings()
log = logging.getLogger(__name__)


def create_guest_token(guest_id: int, ttl_hours: int = 8) -> str:
    expire = datetime.utcnow() + timedelta(hours=ttl_hours)
    return jwt.encode(
        {"sub": str(guest_id), "type": "guest", "exp": expire},
        settings.jwt_secret, algorithm=settings.jwt_algorithm
    )

async def get_current_guest(token: str, db: AsyncSession) -> Guest:
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        if payload.get("type") != "guest":
            raise ValueError("wrong token type")
        guest_id = int(payload["sub"])
    except (JWTError, TypeError, ValueError) as e:
        raise HTTPException(401, "Ungültiger oder abgelaufener Token")
    result = await db.execute(select(Guest).where(Guest.id == guest_id, Guest.is_active == True))
    guest = result.scalar_one_or_none()
    if not guest:
        raise HTTPException(401, "Gast nicht gefunden oder inaktiv")
    return guest


class GuestLoginRequest(BaseModel):
    username: str
    password: str

class SwitchRequest(BaseModel):
    access_token: str
    machine_token: str
    action: str

class CheckRequest(BaseModel):
    access_token: str
    machine_token: str


async def _machine_detail(machine: Machine) -> dict:
    from app.services.session import idle_since_global
    plug_state = await get_plug_status(machine)
    power_w = plug_state.get("power_w")

    # Leerlauf-Status berechnen
    idle_state = None
    idle_since_min = None
    if (machine.current_guest_id and machine.idle_power_w is not None
            and machine.idle_timeout_min is not None and power_w is not None):
        if power_w <= machine.idle_power_w:
            if machine.id in idle_since_global:
                idle_since_min = round(
                    (datetime.utcnow() - idle_since_global[machine.id]).total_seconds() / 60, 1
                )
                idle_state = 'idle_warning' if (machine.idle_timeout_min - idle_since_min) <= 2 else 'idle'
            else:
                idle_state = 'idle'
        else:
            idle_state = 'active'

    return {
        "id":              machine.id,
        "name":            machine.name,
        "category":        machine.category,
        "location":        machine.location or "—",
        "status":          machine.status,
        "comment":         machine.comment,
        "safety_notes":    machine.safety_notes,
        "doc_url":         machine.doc_url,
        "plug_type":       machine.plug_type,
        "plug_on":         plug_state.get("on"),
        "plug_supported":  plug_state.get("supported", False),
        "plug_error":      plug_state.get("error"),
        "power_w":         power_w,
        "current_guest_id":   machine.current_guest_id,
        "session_manager_id": machine.session_manager_id,
        "session_started_at": _local_iso(machine.session_started_at),
        "idle_state":         idle_state,
        "idle_since_min":     idle_since_min,
        "idle_timeout_min":   machine.idle_timeout_min,
    }


# ── Login ─────────────────────────────────────────────
async def _auto_open_room(db: AsyncSession, guest_name: str) -> None:
    """Öffnet den Raum automatisch beim ersten Gast-Login des Tages (wenn room_open_auto aktiv)."""
    s = await get_system_settings(db)
    if not s.room_open_auto or s.room_open:
        return
    from datetime import date as _date
    today_start = datetime.combine(_date.today(), __import__("datetime").time.min)
    existing = await db.execute(
        select(ActivityLog)
        .where(ActivityLog.type == LogType.room_opened, ActivityLog.created_at >= today_start)
    )
    if existing.scalar_one_or_none() is not None:
        return
    s.room_open = True
    s.room_open_since = datetime.utcnow()
    await db.commit()
    await log_svc.log(db, LogType.room_opened,
                      f"Raum automatisch geöffnet (erster Gast-Login: {guest_name})")


@router.post("/login")
async def guest_login(payload: GuestLoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    ip = get_client_ip(request)
    login_guard.check(ip, "g:" + payload.username)
    result = await db.execute(
        select(Guest).where(Guest.username == payload.username, Guest.is_active == True)
    )
    guest = result.scalar_one_or_none()
    if not guest or not guest.password_hash or not bcrypt.checkpw(payload.password.encode(), guest.password_hash.encode()):
        await login_guard.note_failure(db, ip, "g:" + payload.username)
        await log_svc.log(db, LogType.guest_login_failed,
            f"Fehlgeschlagener Gast-Login-Versuch: @{payload.username} von {ip}",
            meta={"ip": ip, "username": payload.username})
        raise HTTPException(401, "Ungültiger Benutzername oder Passwort")

    login_guard.record_success("g:" + payload.username)
    sys_settings = await get_system_settings(db)
    token = create_guest_token(guest.id, ttl_hours=sys_settings.guest_token_ttl_hours)
    await log_svc.log(db, LogType.guest_login, f"Gast-Login: {guest.name} (@{guest.username}) von {ip}", guest_id=guest.id, meta={"ip": ip})
    return {
        "access_token": token, "token_type": "bearer",
        "guest_id": guest.id, "guest_name": guest.name, "username": guest.username,
        "ntfy_topic": guest.ntfy_topic,
        "has_login_token": guest.login_token is not None,
        "theme_preference": guest.theme_preference,
    }


# ── Token-Link Login ──────────────────────────────────
class LoginByTokenRequest(BaseModel):
    login_token: str

@router.post("/login-by-token")
async def guest_login_by_token(
    payload: LoginByTokenRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Gast-Login per persönlichem Token-Link — kein Passwort nötig."""
    ip = get_client_ip(request)
    login_guard.check(ip)
    result = await db.execute(
        select(Guest).where(Guest.login_token == payload.login_token, Guest.is_active == True)
    )
    guest = result.scalar_one_or_none()
    if not guest:
        await login_guard.note_failure(db, ip, None)
        await log_svc.log(db, LogType.guest_login_failed,
            f"Fehlgeschlagener Gast-Login-Versuch (Token-Link) von {ip}",
            meta={"ip": ip})
        raise HTTPException(401, "Ungültiger oder abgelaufener Token-Link")

    sys_settings = await get_system_settings(db)
    token = create_guest_token(guest.id, ttl_hours=sys_settings.guest_token_ttl_hours)
    await log_svc.log(db, LogType.guest_login,
        f"Gast-Login per Token-Link: {guest.name} (@{guest.username}) von {ip}", guest_id=guest.id, meta={"ip": ip})
    return {
        "access_token": token, "token_type": "bearer",
        "guest_id": guest.id, "guest_name": guest.name, "username": guest.username,
        "ntfy_topic": guest.ntfy_topic,
        "has_login_token": guest.login_token is not None,
        "theme_preference": guest.theme_preference,
    }


# ── Maschineninfo (öffentlich) ────────────────────────
@router.get("/machine/{machine_token}")
async def machine_info(machine_token: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Machine).where(Machine.qr_token == machine_token))
    machine = result.scalar_one_or_none()
    if not machine:
        raise HTTPException(404, "Maschine nicht gefunden")

    detail = await _machine_detail(machine)
    if machine.current_guest_id:
        g = await db.get(Guest, machine.current_guest_id)
        detail["current_guest_name"] = g.name if g else None
    else:
        detail["current_guest_name"] = None

    # Laufzeit berechnen
    if machine.session_started_at:
        detail["session_duration_min"] = round(
            (datetime.utcnow() - machine.session_started_at).total_seconds() / 60, 1
        )
    else:
        detail["session_duration_min"] = None
    return detail


# ── Berechtigung prüfen ───────────────────────────────
@router.post("/check")
async def check_access(payload: CheckRequest, db: AsyncSession = Depends(get_db)):
    guest = await get_current_guest(payload.access_token, db)
    result = await db.execute(select(Machine).where(Machine.qr_token == payload.machine_token))
    machine = result.scalar_one_or_none()
    if not machine:
        raise HTTPException(404, "Maschine nicht gefunden")

    s = await get_system_settings(db)
    if not s.room_open and not machine.session_started_at:
        await log_svc.log(db, LogType.room_access_denied,
                          f"Zugang verweigert (Raum geschlossen): {guest.name} → {machine.name}",
                          guest_id=guest.id, machine_id=machine.id)
        raise HTTPException(403, "Raum ist geschlossen")

    perm_res = await db.execute(
        select(Permission).where(Permission.guest_id == guest.id, Permission.machine_id == machine.id)
    )
    perm = perm_res.scalar_one_or_none()
    if machine.training_required:
        has_permission = perm is not None and not perm.is_blocked
    else:
        has_permission = perm is None or not perm.is_blocked

    detail = await _machine_detail(machine)

    if machine.current_guest_id:
        g = await db.get(Guest, machine.current_guest_id)
        detail["current_guest_name"] = g.name if g else None
    else:
        detail["current_guest_name"] = None

    if machine.session_started_at:
        detail["session_duration_min"] = round(
            (datetime.utcnow() - machine.session_started_at).total_seconds() / 60, 1
        )

    # is_my_session: diese Maschine gehört dem anfragenden Gast
    detail["is_my_session"] = (machine.current_guest_id == guest.id) if machine.current_guest_id else False

    # Begründung des letzten Entzugs anzeigen (wenn keine Berechtigung)
    denial_reason = None
    if not has_permission:
        log_res = await db.execute(
            select(ActivityLog)
            .where(
                ActivityLog.guest_id == guest.id,
                ActivityLog.machine_id == machine.id,
                ActivityLog.type == LogType.permission_revoked,
            )
            .order_by(ActivityLog.created_at.desc())
            .limit(1)
        )
        log_entry = log_res.scalar_one_or_none()
        if log_entry and log_entry.meta and log_entry.meta.get("comment"):
            denial_reason = log_entry.meta["comment"]

    # Prüfen ob der erste Eintrag in der Queue jemand anderem gehört
    first_res = await db.execute(
        select(MachineQueue).where(
            MachineQueue.machine_id == machine.id,
            MachineQueue.status.in_([QueueStatus.waiting, QueueStatus.notified]),
        ).order_by(MachineQueue.joined_at.asc()).limit(1)
    )
    first_in_queue = first_res.scalar_one_or_none()
    # Nicht blockieren wenn der anfragende Gast die laufende Session besitzt —
    # er soll seine eigene Maschine immer ausschalten können.
    reserved_for_other = (
        first_in_queue is not None
        and first_in_queue.guest_id != guest.id
        and machine.current_guest_id != guest.id
    )

    return {"guest_name": guest.name, "guest_id": guest.id, "has_permission": has_permission,
            "denial_reason": denial_reason, "reserved_for_other": reserved_for_other, "machine": detail}


# ── Schalten ──────────────────────────────────────────
@router.post("/switch")
async def guest_switch(payload: SwitchRequest, db: AsyncSession = Depends(get_db)):
    guest = await get_current_guest(payload.access_token, db)

    # Machine IMMER frisch aus DB lesen (kein Cache)
    row = await db.execute(
        text("SELECT * FROM machines WHERE qr_token = :t"), {"t": payload.machine_token}
    )
    raw = row.mappings().one_or_none()
    if not raw:
        raise HTTPException(404, "Maschine nicht gefunden")

    result = await db.execute(select(Machine).where(Machine.qr_token == payload.machine_token))
    machine = result.scalar_one_or_none()

    current_guest_id_db = raw["current_guest_id"]  # direkt aus SQL, kein ORM-Cache
    log.info(f"switch: guest={guest.id}, machine={machine.id}, current_guest_id_db={current_guest_id_db}, action={payload.action}")

    if machine.status != "online":
        raise HTTPException(503, f"Maschine '{machine.name}' nicht verfügbar")

    # Geraete ohne Smart Plug haben keine Gast-Fernsteuerung mehr (nur Infoansicht im
    # Frontend) - ein unerzwingbarer Schalter ohne echte Wirkung bringt keinen Mehrwert
    # und wuerde bei Kleingeraeten (Akkuschrauber etc.) nur irrefuehrende Sessions erzeugen.
    if machine.plug_type == "none":
        raise HTTPException(400, f"'{machine.name}' hat keine Fernsteuerung")

    # Raum-Sperre: nur beim Einschalten prüfen (Ausschalten immer erlauben)
    if payload.action == "on" and machine.current_guest_id != guest.id:
        s = await get_system_settings(db)
        if not s.room_open:
            raise HTTPException(403, "Raum ist geschlossen")

    perm_res = await db.execute(
        select(Permission).where(Permission.guest_id == guest.id, Permission.machine_id == machine.id)
    )
    perm_row = perm_res.scalar_one_or_none()
    if machine.training_required:
        has_access = perm_row is not None and not perm_row.is_blocked
    else:
        has_access = perm_row is None or not perm_row.is_blocked
    if not has_access:
        await log_svc.log(db, LogType.access_denied,
            f"Zugang verweigert: {guest.name} → {machine.name}",
            guest_id=guest.id, machine_id=machine.id)
        raise HTTPException(403, "Keine Berechtigung für diese Maschine")

    if payload.action not in ("on", "off"):
        raise HTTPException(400, "action muss 'on' oder 'off' sein")

    # AUS: Sperr-Logik
    if payload.action == "off":
        # Manager-Session (explizit gesetzt) → Gast darf nie ausschalten
        manager_id_db = raw.get("session_manager_id")
        if manager_id_db is not None:
            raise HTTPException(403, "Diese Maschine läuft in einer Manager-Session")
        # Maschine läuft, aber current_guest_id gehört nicht diesem Gast
        # (deckt auch gepollte Sessions ab, bei denen current_guest_id=NULL ist)
        if current_guest_id_db is None and raw.get("session_started_at") is not None:
            raise HTTPException(403, "Diese Maschine läuft in einer Manager-Session")
        # Fremde Gast-Session
        if current_guest_id_db is not None and int(current_guest_id_db) != int(guest.id):
            raise HTTPException(403, "Diese Maschine läuft in einer fremden Session")

    if payload.action == "on":
        # Warteliste: VOR dem Schalten blockieren, wenn der erste Eintrag in der Queue jemand anderem gehört
        first_res = await db.execute(
            select(MachineQueue).where(
                MachineQueue.machine_id == machine.id,
                MachineQueue.status.in_([QueueStatus.waiting, QueueStatus.notified]),
            ).order_by(MachineQueue.joined_at.asc()).limit(1)
        )
        first = first_res.scalar_one_or_none()
        if first and first.guest_id != guest.id:
            raise HTTPException(423, "Diese Maschine ist gerade für einen anderen Gast in der Warteliste reserviert")

    # Energie VOR dem Ausschalten messen (danach liefert der Plug 0W)
    energy_wh = None
    if payload.action == "off" and machine.session_started_at:
        plug_status = await get_plug_status(machine)
        if plug_status.get("power_w") is not None and plug_status["power_w"] > 0:
            duration_h = (datetime.utcnow() - machine.session_started_at).total_seconds() / 3600
            energy_wh = round(plug_status["power_w"] * duration_h, 3)

    ok, msg = await switch_all_machine_plugs(machine, payload.action, db)
    log_type = LogType.plug_on if payload.action == "on" else LogType.plug_off

    if ok:
        if payload.action == "on":
            await start_session(db, machine, guest.id)
            await db.execute(delete(MachineQueue).where(
                MachineQueue.machine_id == machine.id,
                MachineQueue.guest_id == guest.id,
            ))
            await log_svc.log(db, LogType.access_granted,
                f"Zugang: {guest.name} → {machine.name}", guest_id=guest.id, machine_id=machine.id)
        else:
            await end_session(db, machine, ended_by=SessionEndedBy.guest, energy_wh=energy_wh)

    await log_svc.log(db, log_type if ok else LogType.error,
        f"{'EIN' if payload.action == 'on' else 'AUS'}: {guest.name} → {machine.name} — {msg}",
        guest_id=guest.id, machine_id=machine.id)

    # Guests sehen nie die rohe Plug-Fehlermeldung (z.B. "Fehler: All connection attempts
    # failed") — die steht bereits fuers Lab-Manager-Team im Aktivitaetslog oben. Fuer den
    # Gast zaehlt nur "geht nicht, wende dich an den Lab Manager", egal welche Fehlerart.
    guest_message = msg if ok else (
        f"'{machine.name}' ist gerade nicht erreichbar. Bitte an den Lab Manager wenden."
    )
    return {"ok": ok, "action": payload.action, "machine": machine.name, "message": guest_message}


# ── Sicherheitshinweis-Bestätigung (Geräte ohne Plug) ──
@router.post("/safety-ack")
async def safety_ack(payload: CheckRequest, db: AsyncSession = Depends(get_db)):
    """Protokolliert, dass ein Gast die Sicherheitshinweise eines Geräts ohne Fernsteuerung
    bestätigt hat. Ersetzt bei plug-losen Geräten den frueheren Ein/Aus-Schalter als einzig
    moegliche "Steuerung": erzwingt nichts physisch, aber Erlaubnis/Schulung bleiben ueber
    has_permission durchgesetzt, und die Bestaetigung selbst wird protokolliert."""
    guest = await get_current_guest(payload.access_token, db)
    result = await db.execute(select(Machine).where(Machine.qr_token == payload.machine_token))
    machine = result.scalar_one_or_none()
    if not machine:
        raise HTTPException(404, "Maschine nicht gefunden")

    perm_res = await db.execute(
        select(Permission).where(Permission.guest_id == guest.id, Permission.machine_id == machine.id)
    )
    perm = perm_res.scalar_one_or_none()
    if machine.training_required:
        has_permission = perm is not None and not perm.is_blocked
    else:
        has_permission = perm is None or not perm.is_blocked
    if not has_permission:
        raise HTTPException(403, "Keine Berechtigung für diese Maschine")

    await log_svc.log(db, LogType.safety_acknowledged,
        f"Sicherheitshinweise bestätigt: {guest.name} → {machine.name}",
        guest_id=guest.id, machine_id=machine.id)
    return {"ok": True}


# ── Gäste-Dashboard (öffentlich) ──────────────────────
@router.get("/dashboard")
async def guest_dashboard(db: AsyncSession = Depends(get_db)):
    # Maschinen ohne Plug sind reine Inventar-Eintraege ohne Betriebsstatus -
    # fuer Gast-App/Display/Kiosk nicht relevant (keine Betriebsdaten zum Anzeigen).
    result = await db.execute(select(Machine).where(Machine.plug_id.is_not(None)).order_by(Machine.name))
    machines = result.scalars().all()

    external = await external_session_machine_ids(db)
    out = []
    for m in machines:
        plug_state = await get_plug_status(m)
        current_guest_name = None
        if m.current_guest_id:
            g = await db.get(Guest, m.current_guest_id)
            current_guest_name = g.name if g else None
        elif m.session_manager_id:
            u = await db.get(User, m.session_manager_id)
            current_guest_name = u.name if u else "Manager"
        elif m.session_started_at:
            current_guest_name = "Extern eingeschaltet" if m.id in external else "Automation"

        session_duration_min = None
        if m.session_started_at:
            session_duration_min = round(
                (datetime.utcnow() - m.session_started_at).total_seconds() / 60, 1
            )

        out.append({
            "id":                   m.id,
            "name":                 m.name,
            "category":             m.category,
            "location":             m.location or "—",
            "status":               m.status,
            "comment":              m.comment,
            "plug_on":              plug_state.get("on"),
            "plug_supported":       plug_state.get("supported", False),
            "plug_error":           plug_state.get("error"),
            "power_w":              plug_state.get("power_w"),
            "in_use":               m.session_started_at is not None,
            "current_guest_id":     m.current_guest_id,
            "current_guest_name":   current_guest_name,
            "session_duration_min": session_duration_min,
            "session_started_at":   _local_iso(m.session_started_at),
        })
    return out


# ── Passwort ändern ───────────────────────────────────
class ChangePasswordRequest(BaseModel):
    access_token: str
    current_password: str
    new_password: str

@router.post("/change-password")
async def change_password(payload: ChangePasswordRequest, db: AsyncSession = Depends(get_db)):
    guest = await get_current_guest(payload.access_token, db)

    # Altes Passwort prüfen
    if not bcrypt.checkpw(payload.current_password.encode(), guest.password_hash.encode()):
        raise HTTPException(400, "Aktuelles Passwort ist falsch")

    # Mindestlänge
    if len(payload.new_password) < 6:
        raise HTTPException(400, "Neues Passwort muss mindestens 6 Zeichen haben")

    guest.password_hash = bcrypt.hashpw(payload.new_password.encode(), bcrypt.gensalt(12)).decode()
    await db.commit()
    await log_svc.log(db, LogType.login, f"Passwort geändert: {guest.name}", guest_id=guest.id)
    return {"ok": True, "message": "Passwort erfolgreich geändert"}


# ── Self-Service: Login-Link & ntfy-Test ──────────────
class GuestTokenRequest(BaseModel):
    access_token: str

@router.get("/my")
async def guest_get_own_profile(access_token: Optional[str] = None, authorization: Optional[str] = Header(None),
                                db: AsyncSession = Depends(get_db)):
    """Gibt öffentliche Profildaten des eingeloggten Gastes zurück."""
    guest = await get_current_guest(bearer_or_query(authorization, access_token), db)
    return {
        "guest_id": guest.id,
        "guest_name": guest.name,
        "username": guest.username,
        "ntfy_topic": guest.ntfy_topic,
        "has_login_token": guest.login_token is not None,
        "theme_preference": guest.theme_preference,
    }

class GuestThemeRequest(BaseModel):
    access_token: str
    theme_preference: str

@router.patch("/my/theme")
async def guest_set_own_theme(payload: GuestThemeRequest, db: AsyncSession = Depends(get_db)):
    """Gast speichert seine eigene Hell-/Dunkelmodus-Praeferenz."""
    guest = await get_current_guest(payload.access_token, db)
    guest.theme_preference = "light" if payload.theme_preference == "light" else "dark"
    await db.commit()
    return {"ok": True, "theme_preference": guest.theme_preference}

@router.post("/my/login-token")
async def guest_generate_own_login_token(payload: GuestTokenRequest, db: AsyncSession = Depends(get_db)):
    """Gast generiert sich selbst einen neuen Login-Link."""
    guest = await get_current_guest(payload.access_token, db)
    guest.login_token = secrets.token_urlsafe(32)
    await db.commit()
    await db.refresh(guest)
    return {"login_token": guest.login_token, "has_login_token": True}

@router.delete("/my/login-token")
async def guest_revoke_own_login_token(payload: GuestTokenRequest, db: AsyncSession = Depends(get_db)):
    """Gast widerruft seinen eigenen Login-Link."""
    guest = await get_current_guest(payload.access_token, db)
    guest.login_token = None
    await db.commit()
    return {"ok": True}

@router.post("/my/ntfy-test")
async def guest_test_own_ntfy(payload: GuestTokenRequest, db: AsyncSession = Depends(get_db)):
    """Gast testet seine eigene ntfy-Benachrichtigung."""
    guest = await get_current_guest(payload.access_token, db)
    if not guest.ntfy_topic:
        raise HTTPException(400, "Kein ntfy-Topic hinterlegt")
    from app.services.ntfy import send_notification
    cfg = await db.get(SystemSettings, 1)
    ok = await send_notification(
        server=cfg.ntfy_server if cfg and cfg.ntfy_server else "https://ntfy.sh",
        token=cfg.ntfy_token if cfg else None,
        topic=guest.ntfy_topic,
        title="SpaceCaptain — Testbenachrichtigung",
        message=f"Hallo {guest.name}! Deine ntfy-Benachrichtigungen funktionieren.",
        priority="default",
    )
    if not ok:
        raise HTTPException(500, "ntfy-Benachrichtigung konnte nicht gesendet werden")
    return {"ok": True}


# ── Statistiken ────────────────────────────────────────
@router.get("/stats/sessions")
async def session_stats(
    machine_id: Optional[int] = None,
    guest_id:   Optional[int] = None,
    days:       int = 30,
    date_from:  Optional[str] = None,
    date_to:    Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
):
    from sqlalchemy import and_
    from app.models import MachineSession
    if date_from:
        since = datetime.fromisoformat(date_from)
    else:
        since = datetime.utcnow() - timedelta(days=days)
    if date_to:
        until = datetime.fromisoformat(date_to) + timedelta(days=1)
    else:
        until = None

    filters = [MachineSession.started_at >= since]
    if until:
        filters.append(MachineSession.started_at < until)
    if machine_id: filters.append(MachineSession.machine_id == machine_id)
    if guest_id:   filters.append(MachineSession.guest_id == guest_id)

    result = await db.execute(
        select(MachineSession).where(and_(*filters)).order_by(MachineSession.started_at.desc())
    )
    sessions = result.scalars().all()
    guests   = {g.id: g.name for g in (await db.execute(select(Guest))).scalars().all()}
    machines = {m.id: m.name for m in (await db.execute(select(Machine))).scalars().all()}
    users    = {u.id: u.name for u in (await db.execute(select(User))).scalars().all()}

    total_duration = sum(s.duration_min or 0 for s in sessions)
    total_energy   = sum(s.energy_wh or 0 for s in sessions)

    return {
        "summary": {
            "sessions":         len(sessions),
            "total_duration_h": round(total_duration / 60, 2),
            "total_energy_wh":  round(total_energy, 2),
            "total_energy_kwh": round(total_energy / 1000, 3),
        },
        "sessions": [{
            "id":           s.id,
            "machine_id":   s.machine_id,
            "machine_name": machines.get(s.machine_id, "?"),
            "guest_id":     s.guest_id,
            "guest_name":   guests.get(s.guest_id, "?") if s.guest_id else None,
            "manager_id":   s.manager_id,
            "user_name":    guests.get(s.guest_id) if s.guest_id else users.get(s.manager_id),
            "started_at":   _local_iso(s.started_at),
            "ended_at":     _local_iso(s.ended_at),
            "duration_min": s.duration_min,
            "energy_wh":    s.energy_wh,
            "ended_by":     s.ended_by,
        } for s in sessions]
    }
