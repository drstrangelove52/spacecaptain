"""
Rule-Watcher
============
Prüft alle 10 Sekunden alle aktiven Regeln und schaltet Ziel-Maschinen
basierend auf kombinierten Bedingungen (AND-Logik).

Zustandsautomat pro Regel:
  idle      → alle Bedingungen falsch, Maschine AUS
  on        → alle Bedingungen wahr, Maschine EIN
  countdown → Bedingungen nicht mehr alle wahr, Nachlaufzeit läuft

Bedingungstypen:
  power          – Quell-Maschine zieht >= power_on_w (hysterese: power_off_w)
  schedule       – aktuelle Zeit im Fenster + richtiger Wochentag
  room_open      – system_settings.room_open == True
  room_closed    – system_settings.room_open == False
  power_low      – Quell-Maschine verbraucht weniger als power_off_w
  session_active / session_none     – irgendeine / keine Maschine in Betrieb. Ausser bei Push zählen das Zielgerät
                   und durch Regeln gestartete Sessions nicht mit, sonst hielten sich die Geräte selbst am Laufen.
                   Beim Schliessen zählen nur Maschinen mit force_off_on_close
  machine_active / machine_inactive – bestimmte Maschine in Betrieb / nicht in Betrieb

on_delay_sec: Die Bedingungen müssen so lange ununterbrochen erfüllt sein, bevor die Regel auslöst.

Der Zustand steht zusätzlich in rule_states, damit ein Neustart ihn nicht vergisst (siehe _load_states).

Auslöser log_event (nur Aktion notify): die Regel reagiert auf neue Einträge im Aktivitätslog statt auf
einen Zustand. Übrige Bedingungen der Regel müssen im Moment des Ereignisses wahr sein. Siehe _process_events().
"""
import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, func

from app.models import ActivityLog, RuleEventCursor, RuleState, AutomationRule, RuleCondition, Machine, MachineSession, LogType, SessionEndedBy, NtfyTopic
from app.services.plug import get_plug_status, switch_all_machine_plugs
from app.services.session import start_manager_session, end_session
from app.services import logger as log_svc
from app.services.system_settings import get_system_settings
from app.services.room import open_room, close_room
from app.services.ntfy import send_notification
from app.config import APP_TIMEZONE

log = logging.getLogger(__name__)

# {rule_id: "idle" | "on" | "countdown"}
_state:           dict[int, str]      = {}
# {rule_id: datetime}  — wann Countdown begann
_countdown_start: dict[int, datetime] = {}
# {rule_id: datetime}  — seit wann alle Bedingungen erfüllt sind (Mindestdauer on_delay_sec)
_met_since:       dict[int, datetime] = {}
# {rule_id: (state, countdown_since, met_since)} — so zuletzt in rule_states gespeichert
_saved:           dict[int, tuple]    = {}
# Stand der Watcher länger still, zählt das nicht als blosser Neustart
RESTART_GAP = timedelta(minutes=10)
# {(rule_id, machine_id, log_type)}: datetime — letzte Push-Nachricht einer Ereignis-Regel (Sperrzeit)
_last_event_push: dict[tuple, datetime] = {}

# Einträge erst nach kurzer Wartezeit lesen, damit parallel geschriebene mit kleinerer ID nicht übersprungen werden
EVENT_SETTLE = timedelta(seconds=2)
# Ältere Einträge lösen nichts aus (z.B. aus einem Backup wiederhergestelltes Log)
EVENT_MAX_AGE = timedelta(minutes=15)
EVENT_BATCH = 500
# rule_notify wird beim Senden selbst geschrieben → würde sich endlos auslösen
EVENT_EXCLUDED_TYPES = {LogType.rule_notify.value}

EVENT_LABELS = {
    "plug_external_on":  "Extern eingeschaltet",
    "plug_external_off": "Extern ausgeschaltet",
    "plug_unreachable":  "Stecker nicht erreichbar",
    "plug_reachable":    "Stecker wieder erreichbar",
}
DEFAULT_EVENT_MESSAGE = "{ereignis}: {maschine} ({zeit})"   # ohne {meldung}: die kann Personennamen enthalten


async def rule_watcher(app):
    from app.database import AsyncSessionLocal
    loaded = False
    while True:
        await asyncio.sleep(10)
        try:
            async with AsyncSessionLocal() as db:
                if not loaded:
                    await _load_states(db)
                    loaded = True
                settings  = await get_system_settings(db)
                rules_res = await db.execute(
                    select(AutomationRule).where(AutomationRule.enabled == True)
                )
                rules = rules_res.scalars().all()
                _forget_rules({r.id for r in rules})
                event_conds = {c.rule_id: c for c in (await db.execute(
                    select(RuleCondition).where(RuleCondition.type == "log_event"))).scalars().all()}
                try:
                    await _process_events([(r, event_conds[r.id]) for r in rules if r.id in event_conds], settings, db)
                except Exception as e:
                    log.error(f"Ereignis-Regeln Fehler: {e}")
                    await db.rollback()
                for rule in rules:
                    if rule.id in event_conds:
                        continue
                    try:
                        await _process(rule, settings, db)
                    except Exception as e:
                        log.error(f"Regel {rule.id} Fehler: {e}")
                await _save_states(db)
        except Exception as e:
            log.error(f"Rule-Watcher Fehler: {e}")


async def _load_states(db) -> None:
    """Zustand nach einem Neustart übernehmen. Nach längerem Stillstand beginnen einmalige Aktionen neu (sonst fiele
    z.B. das tägliche Öffnen aus); eingeschaltete Geräte kommen in den Nachlauf: je nach Bedingungen wieder ein oder aus."""
    now    = datetime.utcnow()
    cursor = await db.get(RuleEventCursor, 1)
    short  = bool(cursor and cursor.last_run_at and now - cursor.last_run_at <= RESTART_GAP)
    actions = {r.id: r.action_type for r in (await db.execute(select(AutomationRule))).scalars()}
    for row in (await db.execute(select(RuleState))).scalars():
        _saved[row.rule_id] = (row.state, row.countdown_since, row.met_since)
        if short:
            _state[row.rule_id] = row.state
            if row.countdown_since:
                _countdown_start[row.rule_id] = row.countdown_since
            if row.met_since:
                _met_since[row.rule_id] = row.met_since
        elif actions.get(row.rule_id) == "machine" and row.state in ("on", "countdown"):
            _state[row.rule_id] = "countdown"


def _forget_rules(enabled_ids: set[int]) -> None:
    """Deaktivierte und gelöschte Regeln beginnen beim Aktivieren wieder von vorne."""
    for d in (_state, _countdown_start, _met_since):
        for rule_id in [k for k in d if k not in enabled_ids]:
            del d[rule_id]


async def _save_states(db) -> None:
    now     = datetime.utcnow()
    current = {i: (_state.get(i, "idle"), _countdown_start.get(i), _met_since.get(i)) for i in {*_state, *_met_since}}
    current = {i: v for i, v in current.items() if v != ("idle", None, None)}
    for i in {*current, *_saved}:
        if current.get(i) == _saved.get(i):
            continue
        row = await db.get(RuleState, i)
        if i not in current:
            if row:
                await db.delete(row)
            continue
        if row is None:
            row = RuleState(rule_id=i)
            db.add(row)
        row.state, row.countdown_since, row.met_since = current[i]
    cursor = await db.get(RuleEventCursor, 1)
    if cursor and (cursor.last_run_at is None or now - cursor.last_run_at >= timedelta(minutes=1)):
        cursor.last_run_at = now
    await db.commit()
    _saved.clear()
    _saved.update(current)


def _in_schedule(c: RuleCondition, weekday: int, now_time) -> bool:
    allowed = {int(d) for d in (c.days or "").split(",") if d.strip().isdigit()}
    if c.time_on < c.time_off:
        return weekday in allowed and c.time_on <= now_time < c.time_off
    # Über Mitternacht: der Wochentag gilt für den Beginn des Fensters
    yesterday = 7 if weekday == 1 else weekday - 1
    return (weekday in allowed and now_time >= c.time_on) or (yesterday in allowed and now_time < c.time_off)


async def _evaluate_conditions(rule_id: int, state: str, room_open: bool, db,
                               action: str = "notify", target_id: int | None = None) -> bool:
    """Gibt True zurück wenn ALLE Bedingungen der Regel erfüllt sind (log_event wird separat geprüft).
    action/target_id bestimmen, welche Sessions mitzählen (siehe session_active)."""
    conds_res = await db.execute(
        select(RuleCondition).where(RuleCondition.rule_id == rule_id)
    )
    conds = conds_res.scalars().all()
    if not conds:
        return False

    now_local = datetime.now(APP_TIMEZONE)
    weekday   = now_local.isoweekday()
    now_time  = now_local.time().replace(second=0, microsecond=0)

    for c in conds:
        if c.type in ("power", "power_low"):
            if not c.source_machine_id:
                return False
            src_res = await db.execute(select(Machine).where(Machine.id == c.source_machine_id))
            src = src_res.scalar_one_or_none()
            if not src or src.plug_type == "none" or not src.plug_ip:
                return False
            status = await get_plug_status(src)
            power  = status.get("power_w")
            if power is None:
                return False
            if c.type == "power_low":
                if power >= c.power_off_w:
                    return False
                continue
            # Hysterese: höhere Schwelle zum Einschalten, niedrigere zum Halten
            threshold = c.power_on_w if state == "idle" else c.power_off_w
            if power < threshold:
                return False

        elif c.type == "schedule":
            if not _in_schedule(c, weekday, now_time):
                return False

        elif c.type == "room_open":
            if not room_open:
                return False

        elif c.type == "room_closed":
            if room_open:
                return False

        elif c.type in ("session_active", "session_none"):
            active = select(func.count()).select_from(Machine).where(Machine.session_started_at.is_not(None))
            if action != "notify":
                by_rule = select(MachineSession.machine_id).where(
                    MachineSession.ended_at.is_(None), MachineSession.session_source == "automation")
                active = active.where(Machine.id.not_in(by_rule))
                if action == "room_close":
                    # Was nach dem Schliessen weiterlaufen darf (langer 3D-Druck), hindert das Schliessen nicht
                    active = active.where(Machine.force_off_on_close.is_(True))
                if target_id is not None:
                    active = active.where(Machine.id != target_id)
            if bool((await db.execute(active)).scalar()) != (c.type == "session_active"):
                return False

        elif c.type in ("machine_active", "machine_inactive"):
            src = (await db.execute(select(Machine).where(Machine.id == c.source_machine_id))).scalar_one_or_none()
            if not src or bool(src.session_started_at) != (c.type == "machine_active"):
                return False

    return True


async def _process_events(rules: list, settings, db) -> None:
    """Liest neue Logeinträge und schickt für passende Regeln [(rule, log_event-Bedingung)] eine Push-Nachricht."""
    max_id = (await db.execute(select(func.max(ActivityLog.id)))).scalar() or 0
    cursor = await db.get(RuleEventCursor, 1)
    if cursor is None or cursor.last_log_id > max_id:
        # Allererster Lauf bzw. Log geleert: Bestehendes gilt als gelesen
        if cursor is None:
            cursor = RuleEventCursor(id=1)
            db.add(cursor)
        cursor.last_log_id = max_id
        await db.commit()
        return

    now = datetime.utcnow()
    rows = (await db.execute(
        select(ActivityLog).where(ActivityLog.id > cursor.last_log_id).order_by(ActivityLog.id).limit(EVENT_BATCH)
    )).scalars().all()
    events = []
    for e in rows:
        age = now - e.created_at
        if timedelta(0) <= age < EVENT_SETTLE:
            break
        cursor.last_log_id = e.id
        if timedelta(0) <= age <= EVENT_MAX_AGE:
            events.append(e)
    # Vor dem Senden speichern: lieber eine verlorene Nachricht als dieselbe endlos wiederholt
    await db.commit()

    met: dict[int, bool] = {}
    for e in events:
        etype = getattr(e.type, "value", e.type)
        if etype in EVENT_EXCLUDED_TYPES:
            continue
        for rule, cond in rules:
            if etype not in (cond.log_types or "").split(","):
                continue
            if not cond.any_machine and (cond.source_machine_id is None or cond.source_machine_id != e.machine_id):
                continue
            key  = (rule.id, e.machine_id, etype)   # je Ereignis, sonst verdeckt ein Ausfall den folgenden Tastendruck
            last = _last_event_push.get(key)
            if last and (now - last).total_seconds() < (rule.cooldown_sec or 0):
                continue
            try:
                if rule.id not in met:
                    met[rule.id] = await _evaluate_conditions(rule.id, "idle", settings.room_open, db)
                if not met[rule.id]:
                    continue
                _last_event_push[key] = now
                await _send_rule_notification(rule, settings, db, event=e)
            except Exception as ex:
                log.error(f"Regel {rule.id} Fehler: {ex}")


async def _render_event_message(template: str, event: ActivityLog, db) -> str:
    machine = await db.get(Machine, event.machine_id) if event.machine_id else None
    etype   = getattr(event.type, "value", event.type)
    local   = event.created_at.replace(tzinfo=timezone.utc).astimezone(APP_TIMEZONE)
    values  = {
        "ereignis": EVENT_LABELS.get(etype, event.message),
        "maschine": machine.name if machine else "—",
        "zeit":     local.strftime("%d.%m.%Y %H:%M"),
        "meldung":  event.message,
    }
    return re.sub(r"\{(ereignis|maschine|zeit|meldung)\}", lambda m: values[m.group(1)], template)


async def _send_rule_notification(rule: AutomationRule, settings, db, event: ActivityLog | None = None) -> None:
    if not rule.notify_topic_id:
        return
    topic_res = await db.execute(select(NtfyTopic).where(NtfyTopic.id == rule.notify_topic_id))
    topic = topic_res.scalar_one_or_none()
    if not topic:
        log.warning(f"Regel {rule.id}: ntfy-Topic {rule.notify_topic_id} nicht gefunden")
        return
    if event is not None:
        message = await _render_event_message(rule.notify_message or DEFAULT_EVENT_MESSAGE, event, db)
    else:
        message = rule.notify_message or f"Automation '{rule.name or rule.id}' ausgelöst"
    ok = await send_notification(
        server=settings.ntfy_server,
        token=settings.ntfy_token,
        topic=topic.topic,
        title=rule.name or "SpaceCaptain Automation",
        message=message,
        tags=["bell"],
    )
    if ok:
        log.info(f"Regel {rule.id} '{rule.name}': ntfy gesendet an {topic.topic}")
        await log_svc.log(db, LogType.rule_notify,
                          f"Regel '{rule.name}': Benachrichtigung gesendet",
                          machine_id=event.machine_id if event is not None else None)
    else:
        log.warning(f"Regel {rule.id}: ntfy fehlgeschlagen")


async def _process(rule: AutomationRule, settings, db) -> None:
    state   = _state.get(rule.id, "idle")
    now     = datetime.utcnow()
    action  = rule.action_type or "machine"
    all_met = await _evaluate_conditions(rule.id, state, settings.room_open, db,
                                         action=action, target_id=rule.target_machine_id)

    # Mindestdauer: erst auslösen, wenn die Bedingungen lange genug ununterbrochen erfüllt sind
    if all_met and state == "idle" and rule.on_delay_sec:
        since = _met_since.setdefault(rule.id, now)
        if (now - since).total_seconds() < rule.on_delay_sec:
            _state[rule.id] = "idle"
            return
    _met_since.pop(rule.id, None)

    # ── Raum-Aktionen (einmalig feuern, kein Countdown) ──────────────────────
    if action in ("room_open", "room_close"):
        if all_met and state == "idle":
            if action == "room_open":
                await open_room(db, reason="Automation")
                log.info(f"Regel {rule.id} '{rule.name}': Raum geöffnet")
            else:
                await close_room(db, reason="Automation")
                log.info(f"Regel {rule.id} '{rule.name}': Raum geschlossen")
            _state[rule.id] = "on"
        elif not all_met and state == "on":
            _state[rule.id] = "idle"
        return

    # ── Benachrichtigung (einmalig feuern, kein Countdown) ───────────────────
    if action == "notify":
        if all_met and state == "idle":
            await _send_rule_notification(rule, settings, db)
            _state[rule.id] = "on"
        elif not all_met and state == "on":
            _state[rule.id] = "idle"
        return

    # ── Maschine ausschalten (einmalig, schaltet nie wieder ein) ──────────────
    if action == "machine_off":
        if all_met and state == "idle":
            tgt = (await db.execute(select(Machine).where(Machine.id == rule.target_machine_id))).scalar_one_or_none()
            if not tgt:
                return
            if not tgt.session_started_at and (await get_plug_status(tgt)).get("on") is False:
                _state[rule.id] = "on"                     # schon aus: nichts zu tun, nichts zu loggen
                return
            ok, msg = await switch_all_machine_plugs(tgt, "off", db)
            if not ok:
                log.warning(f"Regel {rule.id}: Ausschalten fehlgeschlagen — {msg}")
                return                                     # bleibt idle → nächster Versuch in 10 s
            _state[rule.id] = "on"
            await log_svc.log(db, LogType.rule_off, f"Regel '{rule.name}': {tgt.name} AUS", machine_id=tgt.id)
            if tgt.session_started_at:
                await end_session(db, tgt, ended_by=SessionEndedBy.system)
        elif not all_met and state == "on":
            _state[rule.id] = "idle"
        return

    # ── Maschinen-Aktion (bestehende Logik) ───────────────────────────────────
    if all_met:
        _countdown_start.pop(rule.id, None)

        if state != "on":
            tgt_res = await db.execute(select(Machine).where(Machine.id == rule.target_machine_id))
            tgt = tgt_res.scalar_one_or_none()
            if not tgt:
                return
            ok, msg = await switch_all_machine_plugs(tgt, "on", db)
            if ok:
                _state[rule.id] = "on"
                log.info(f"Regel {rule.id} '{rule.name}': {tgt.name} EIN")
                tgt_id = tgt.id
                await log_svc.log(db, LogType.rule_on,
                                  f"Regel '{rule.name}': {tgt.name} EIN",
                                  machine_id=tgt_id)
                tgt = (await db.execute(select(Machine).where(Machine.id == tgt_id))).scalar_one_or_none()
                if tgt and not tgt.session_started_at:
                    await start_manager_session(db, tgt, user_id=None, source="automation")
            else:
                log.warning(f"Regel {rule.id}: Einschalten fehlgeschlagen — {msg}")

    else:
        if state in ("on", "countdown"):
            if rule.id not in _countdown_start:
                _countdown_start[rule.id] = now
            _state[rule.id] = "countdown"
            elapsed = (now - _countdown_start[rule.id]).total_seconds()
            if elapsed >= rule.off_delay_sec:
                tgt_res = await db.execute(select(Machine).where(Machine.id == rule.target_machine_id))
                tgt = tgt_res.scalar_one_or_none()
                if tgt:
                    ok, msg = await switch_all_machine_plugs(tgt, "off", db)
                    if ok:
                        _state[rule.id] = "idle"
                        _countdown_start.pop(rule.id, None)
                        log.info(f"Regel {rule.id} '{rule.name}': {tgt.name} AUS (nach {elapsed:.0f}s)")
                        tgt_id = tgt.id
                        await log_svc.log(db, LogType.rule_off,
                                          f"Regel '{rule.name}': {tgt.name} AUS",
                                          machine_id=tgt_id)
                        tgt = (await db.execute(select(Machine).where(Machine.id == tgt_id))).scalar_one_or_none()
                        if tgt and tgt.session_started_at:
                            await end_session(db, tgt, ended_by=SessionEndedBy.system)
                    else:
                        log.warning(f"Regel {rule.id}: Ausschalten fehlgeschlagen — {msg}")
        else:
            _state[rule.id] = "idle"


def get_rule_states() -> dict:
    result = {}
    now = datetime.utcnow()
    for rule_id, state in _state.items():
        countdown_sec = None
        if state == "countdown" and rule_id in _countdown_start:
            countdown_sec = round((now - _countdown_start[rule_id]).total_seconds())
        met = _met_since.get(rule_id)
        result[rule_id] = {"state": state, "countdown_sec": countdown_sec,
                           "met_sec": round((now - met).total_seconds()) if met else None}
    return result
