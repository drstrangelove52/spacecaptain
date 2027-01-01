"""
Automationen — kombiniertes Regelwerk mit Trigger-Bedingungen.

Jede Regel hat eine Aktion und beliebig viele Bedingungen (AND-verknüpft). Bedingungstypen:
  power          – Quell-Maschine überschreitet Watt-Schwelle
  power_low      – Quell-Maschine verbraucht weniger als power_off_w
  schedule       – Wochentag + Zeitfenster (auch über Mitternacht, der Wochentag gilt für den Beginn)
  room_open      – Raum ist geöffnet
  room_closed    – Raum ist geschlossen
  session_active / session_none     – irgendeine / keine Maschine in Betrieb
  machine_active / machine_inactive – bestimmte Maschine in Betrieb / nicht in Betrieb
  log_event      – Auslöser: neuer Eintrag im Aktivitätslog (nur Aktion notify, höchstens einer pro Regel)
"""
from datetime import time as TimeType
from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import User, AutomationRule, RuleCondition, Machine, LogType
from app.services.auth import require_power_manager
from app.services import logger as log_svc
from app.services.rule_watcher import EVENT_EXCLUDED_TYPES

router = APIRouter(prefix="/automations", tags=["automations"])


ACTION_TYPES = ("machine", "machine_off", "room_open", "room_close", "notify")
TARGET_ACTIONS = ("machine", "machine_off")
SOURCE_TYPES = ("power", "power_low", "machine_active", "machine_inactive")   # brauchen source_machine_id


# ── Pydantic ──────────────────────────────────────────────────────────────────

class ConditionIn(BaseModel):
    type: str
    source_machine_id: Optional[int]   = None
    power_on_w:        Optional[float] = None
    power_off_w:       Optional[float] = None
    days:              Optional[str]   = None
    time_on:           Optional[str]   = None
    time_off:          Optional[str]   = None
    log_types:         Optional[str]   = None   # kommagetrennt
    any_machine:       bool            = False


class RuleIn(BaseModel):
    name:              str
    action_type:       str           = "machine"  # siehe ACTION_TYPES
    target_machine_id: Optional[int] = None
    off_delay_sec:     int           = 0
    on_delay_sec:      int           = 0
    enabled:           bool          = True
    conditions:        List[ConditionIn] = []
    notify_topic_id:   Optional[int] = None
    notify_message:    Optional[str] = None
    cooldown_sec:      int           = 300


class RulePatch(BaseModel):
    name:              Optional[str]             = None
    action_type:       Optional[str]             = None
    off_delay_sec:     Optional[int]             = None
    on_delay_sec:      Optional[int]             = None
    enabled:           Optional[bool]            = None
    conditions:        Optional[List[ConditionIn]] = None
    notify_topic_id:   Optional[int]             = None
    notify_message:    Optional[str]             = None
    cooldown_sec:      Optional[int]             = None


# ── Helpers ───────────────────────────────────────────────────────────────────

def _parse_time(s: str) -> TimeType:
    try:
        parts = s.split(":")
        return TimeType(int(parts[0]), int(parts[1]))
    except Exception:
        raise HTTPException(400, f"Ungültiges Zeitformat: {s!r}")


def _time_str(t) -> Optional[str]:
    return t.strftime("%H:%M") if t else None


def _log_types(c: ConditionIn) -> list[str]:
    return list(dict.fromkeys(t.strip() for t in (c.log_types or "").split(",") if t.strip()))


def _validate_use(action_type: str, target_id: Optional[int], conditions: List[ConditionIn]) -> None:
    events = sum(c.type == "log_event" for c in conditions)
    if events and action_type != "notify":
        raise HTTPException(400, "Der Auslöser «Logeintrag» ist nur mit der Aktion Push-Nachricht möglich")
    if events > 1:
        raise HTTPException(400, "Nur ein Auslöser «Logeintrag» pro Regel — mehrere Ereignisse darin zusammenfassen")
    if action_type == "machine" and any(
            c.type in ("machine_active", "machine_inactive") and c.source_machine_id == target_id for c in conditions):
        raise HTTPException(400, "Die Bedingung darf sich nicht auf die Ziel-Maschine selbst beziehen: "
                                 "Das Schalten würde die Bedingung ändern")


def _validate_condition(c: ConditionIn) -> None:
    if c.type == "power":
        if c.source_machine_id is None or c.power_on_w is None or c.power_off_w is None:
            raise HTTPException(400, "power: source_machine_id, power_on_w und power_off_w erforderlich")
        if c.power_on_w <= c.power_off_w:
            raise HTTPException(400, "Einschaltschwelle muss höher sein als Ausschaltschwelle")
    elif c.type == "schedule":
        if not c.days or not c.time_on or not c.time_off:
            raise HTTPException(400, "schedule: days, time_on und time_off erforderlich")
        if _parse_time(c.time_off) == _parse_time(c.time_on):
            raise HTTPException(400, "Beginn und Ende des Zeitplans dürfen nicht gleich sein")
    elif c.type == "power_low":
        if c.source_machine_id is None or not c.power_off_w or c.power_off_w <= 0:
            raise HTTPException(400, "power_low: source_machine_id und power_off_w (grösser als 0) erforderlich")
    elif c.type in ("machine_active", "machine_inactive"):
        if c.source_machine_id is None:
            raise HTTPException(400, f"{c.type}: source_machine_id erforderlich")
    elif c.type == "log_event":
        types = _log_types(c)
        if not types:
            raise HTTPException(400, "log_event: mindestens ein Ereignis erforderlich")
        for t in types:
            if t in EVENT_EXCLUDED_TYPES or t not in LogType.__members__:
                raise HTTPException(400, f"log_event: Ereignis {t!r} ist nicht erlaubt")
        if not c.any_machine and c.source_machine_id is None:
            raise HTTPException(400, "log_event: Maschine wählen oder «alle Maschinen»")
    elif c.type not in ("room_open", "room_closed", "session_active", "session_none"):
        raise HTTPException(400, f"Unbekannter Bedingungstyp: {c.type!r}")


def _build_condition_obj(c: ConditionIn, rule_id: int) -> RuleCondition:
    _validate_condition(c)
    cond = RuleCondition(rule_id=rule_id, type=c.type)
    if c.type in SOURCE_TYPES:
        cond.source_machine_id = c.source_machine_id
        cond.power_on_w  = c.power_on_w if c.type == "power" else None
        cond.power_off_w = c.power_off_w if c.type in ("power", "power_low") else None
    elif c.type == "schedule":
        cond.days    = c.days
        cond.time_on  = _parse_time(c.time_on)
        cond.time_off = _parse_time(c.time_off)
    elif c.type == "log_event":
        cond.log_types         = ",".join(_log_types(c))
        cond.any_machine       = c.any_machine
        cond.source_machine_id = None if c.any_machine else c.source_machine_id
    return cond


def _cond_out(c: RuleCondition, machines: dict) -> dict:
    d: dict = {"id": c.id, "type": c.type}
    if c.type in SOURCE_TYPES:
        d["source_machine_id"]   = c.source_machine_id
        d["source_machine_name"] = machines.get(c.source_machine_id, "?")
        d["power_on_w"]  = c.power_on_w
        d["power_off_w"] = c.power_off_w
    elif c.type == "schedule":
        d["days"]     = c.days
        d["time_on"]  = _time_str(c.time_on)
        d["time_off"] = _time_str(c.time_off)
    elif c.type == "log_event":
        d["log_types"]           = c.log_types or ""
        d["any_machine"]         = bool(c.any_machine)
        d["source_machine_id"]   = c.source_machine_id
        d["source_machine_name"] = None if c.any_machine else machines.get(c.source_machine_id, "?")
    return d


async def _rule_out(rule: AutomationRule, db: AsyncSession) -> dict:
    conds_res = await db.execute(
        select(RuleCondition).where(RuleCondition.rule_id == rule.id)
    )
    conds = conds_res.scalars().all()
    # Maschinen-Namen für power-conditions bulk-laden
    machine_ids = {c.source_machine_id for c in conds if c.source_machine_id}
    machines: dict = {}
    if machine_ids:
        mres = await db.execute(select(Machine.id, Machine.name).where(Machine.id.in_(machine_ids)))
        machines = {r[0]: r[1] for r in mres.all()}
    tm_name = rule.target_machine.name if hasattr(rule, "target_machine") and rule.target_machine else None
    return {
        "id":                  rule.id,
        "name":                rule.name,
        "action_type":         rule.action_type,
        "target_machine_id":   rule.target_machine_id,
        "target_machine_name": tm_name,
        "off_delay_sec":       rule.off_delay_sec,
        "on_delay_sec":        rule.on_delay_sec,
        "enabled":             rule.enabled,
        "conditions":          [_cond_out(c, machines) for c in conds],
        "notify_topic_id":     rule.notify_topic_id,
        "notify_message":      rule.notify_message,
        "cooldown_sec":        rule.cooldown_sec,
    }


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.get("")
async def list_rules(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_power_manager),
):
    res = await db.execute(select(AutomationRule).order_by(AutomationRule.id))
    rules = res.scalars().all()
    tm_ids = {r.target_machine_id for r in rules}
    tm_map: dict = {}
    if tm_ids:
        tmres = await db.execute(select(Machine).where(Machine.id.in_(tm_ids)))
        for m in tmres.scalars().all():
            tm_map[m.id] = m
    for r in rules:
        r.target_machine = tm_map.get(r.target_machine_id)
    return [await _rule_out(r, db) for r in rules]


@router.post("")
async def create_rule(
    payload: RuleIn,
    db: AsyncSession = Depends(get_db),
    current: User = Depends(require_power_manager),
):
    if payload.action_type not in ACTION_TYPES:
        raise HTTPException(400, "Ungültiger action_type")
    tm = None
    if payload.action_type in TARGET_ACTIONS:
        if not payload.target_machine_id:
            raise HTTPException(400, "Ziel-Maschine erforderlich")
        tm = (await db.execute(select(Machine).where(Machine.id == payload.target_machine_id))).scalar_one_or_none()
        if not tm:
            raise HTTPException(404, "Ziel-Maschine nicht gefunden")
    if payload.action_type == "notify" and not payload.notify_topic_id:
        raise HTTPException(400, "notify_topic_id erforderlich für action_type 'notify'")
    if not payload.conditions:
        raise HTTPException(400, "Mindestens eine Bedingung erforderlich")
    _validate_use(payload.action_type, payload.target_machine_id, payload.conditions)

    rule = AutomationRule(
        name=payload.name.strip(),
        action_type=payload.action_type,
        target_machine_id=payload.target_machine_id if payload.action_type in TARGET_ACTIONS else None,
        off_delay_sec=max(0, payload.off_delay_sec),
        on_delay_sec=max(0, payload.on_delay_sec),
        enabled=payload.enabled,
        notify_topic_id=payload.notify_topic_id if payload.action_type == "notify" else None,
        notify_message=payload.notify_message.strip() if payload.notify_message else None,
        cooldown_sec=max(0, payload.cooldown_sec),
    )
    db.add(rule)
    await db.flush()

    for ci in payload.conditions:
        db.add(_build_condition_obj(ci, rule.id))

    await db.commit()
    await db.refresh(rule)
    rule.target_machine = tm
    result = await _rule_out(rule, db)
    uid = current.id
    target = tm.name if tm else rule.action_type
    await log_svc.log(db, LogType.rule_created,
                      f"Regel '{rule.name or rule.id}' für {target} erstellt",
                      user_id=uid)
    return result


@router.patch("/{rule_id}")
async def update_rule(
    rule_id: int,
    payload: RulePatch,
    db: AsyncSession = Depends(get_db),
    current: User = Depends(require_power_manager),
):
    rule = (await db.execute(select(AutomationRule).where(AutomationRule.id == rule_id))).scalar_one_or_none()
    if not rule:
        raise HTTPException(404, "Regel nicht gefunden")

    if payload.action_type is not None and payload.action_type != rule.action_type:
        if payload.action_type not in ACTION_TYPES:
            raise HTTPException(400, "Ungültiger action_type")
        if payload.action_type in TARGET_ACTIONS and not rule.target_machine_id:
            raise HTTPException(400, "Die Regel hat keine Ziel-Maschine, bitte neu anlegen")
    was_enabled = rule.enabled
    if payload.conditions is not None:
        _validate_use(payload.action_type or rule.action_type, rule.target_machine_id, payload.conditions)
    elif payload.action_type and payload.action_type != "notify":
        existing = (await db.execute(select(RuleCondition).where(RuleCondition.rule_id == rule_id))).scalars().all()
        if any(c.type == "log_event" for c in existing):
            raise HTTPException(400, "Der Auslöser «Logeintrag» ist nur mit der Aktion Push-Nachricht möglich")

    if payload.name is not None:
        rule.name = payload.name.strip()
    if payload.action_type is not None:
        rule.action_type = payload.action_type
    if payload.off_delay_sec is not None:
        rule.off_delay_sec = max(0, payload.off_delay_sec)
    if payload.on_delay_sec is not None:
        rule.on_delay_sec = max(0, payload.on_delay_sec)
    if payload.enabled is not None:
        rule.enabled = payload.enabled
    if payload.notify_topic_id is not None:
        rule.notify_topic_id = payload.notify_topic_id
    if payload.notify_message is not None:
        rule.notify_message = payload.notify_message.strip() or None
    if payload.cooldown_sec is not None:
        rule.cooldown_sec = max(0, payload.cooldown_sec)

    if payload.conditions is not None:
        old = (await db.execute(select(RuleCondition).where(RuleCondition.rule_id == rule_id))).scalars().all()
        for c in old:
            await db.delete(c)
        await db.flush()
        for ci in payload.conditions:
            db.add(_build_condition_obj(ci, rule_id))

    await db.commit()
    await db.refresh(rule)
    tm = (await db.execute(select(Machine).where(Machine.id == rule.target_machine_id))).scalar_one_or_none()
    rule.target_machine = tm
    result = await _rule_out(rule, db)
    uid = current.id
    what = "aktualisiert" if rule.enabled == was_enabled else "aktiviert" if rule.enabled else "deaktiviert"
    await log_svc.log(db, LogType.rule_updated,
                      f"Regel '{rule.name or rule.id}' {what}",
                      user_id=uid)
    return result


@router.delete("/{rule_id}")
async def delete_rule(
    rule_id: int,
    db: AsyncSession = Depends(get_db),
    current: User = Depends(require_power_manager),
):
    rule = (await db.execute(select(AutomationRule).where(AutomationRule.id == rule_id))).scalar_one_or_none()
    if not rule:
        raise HTTPException(404, "Regel nicht gefunden")
    tm = (await db.execute(select(Machine).where(Machine.id == rule.target_machine_id))).scalar_one_or_none()
    label = rule.name or str(rule.id)
    uid = current.id
    await db.delete(rule)
    await db.commit()
    await log_svc.log(db, LogType.rule_deleted,
                      f"Regel '{label}' für {tm.name if tm else '?'} gelöscht",
                      user_id=uid)
    return {"ok": True}


@router.get("/states")
async def rule_states(_: User = Depends(require_power_manager)):
    from app.services.rule_watcher import get_rule_states
    return get_rule_states()
