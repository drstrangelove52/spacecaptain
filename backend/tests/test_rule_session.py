"""Automationen: Betriebs-Bedingungen, Neustart, Mindestdauer, Ausschalten, Zeitplan über Mitternacht."""
import json
from datetime import datetime, time, timedelta

import pytest
from sqlalchemy import select

from app.models import (ActivityLog, AutomationRule, Machine, NtfyTopic, RuleCondition, RuleEventCursor, RuleState,
                        SystemSettings)
from app.services import rule_watcher as rw
from app.services.session import end_session, start_manager_session


@pytest.fixture
def switched(monkeypatch):
    out = []

    async def switch(machine, action, db):
        out.append((machine.name, action))
        return True, "ok"

    async def push(server, token, topic, title, message, **kw):
        out.append(("push", message))
        return True
    monkeypatch.setattr(rw, "switch_all_machine_plugs", switch)
    monkeypatch.setattr(rw, "send_notification", push)
    _restart()
    yield out
    _restart()


async def _setup(db):
    s = SystemSettings(id=1, room_open=True)
    ms = [Machine(name=n, category="X", qr_token=n) for n in ("Säge", "Absaugung", "Licht")]
    topic = NtfyTopic(key="k", topic="t", title="T")
    db.add_all([s, topic, *ms])
    await db.flush()
    rules = [AutomationRule(name=m.name, action_type="machine", target_machine_id=m.id, off_delay_sec=0) for m in ms[1:]]
    rules.append(AutomationRule(name="P", action_type="notify", notify_topic_id=topic.id, notify_message="läuft"))
    db.add_all(rules)
    await db.flush()
    db.add_all([RuleCondition(rule_id=r.id, type="session_active") for r in rules])
    await db.commit()
    return s, ms, rules


async def test_devices_go_off_after_last_real_session(db, switched):
    s, (saw, *_), (r1, r2, _) = await _setup(db)

    async def tick():
        for r in (r1, r2):
            await rw._process(r, s, db)
    await tick()
    assert switched == []
    await start_manager_session(db, saw, user_id=None)
    await tick()
    await tick()
    assert switched == [("Absaugung", "on"), ("Licht", "on")]
    await end_session(db, saw)
    await tick()          # zwei Regelgeräte halten sich weder selbst noch gegenseitig am Laufen
    await tick()
    assert switched[2:] == [("Absaugung", "off"), ("Licht", "off")]


async def test_target_switched_on_by_hand_does_not_count(db, switched):
    s, (_, extractor, _l), (r1, *_) = await _setup(db)
    await start_manager_session(db, extractor, user_id=None)
    await rw._process(r1, s, db)
    assert switched == []


async def test_push_rule_counts_automation_sessions(db, switched):
    s, (_, extractor, _l), (*_, push) = await _setup(db)
    await start_manager_session(db, extractor, user_id=None, source="automation")
    await rw._process(push, s, db)
    assert switched == [("push", "läuft")]


# ── Neustart ──────────────────────────────────────────────────────────────────

def _restart():
    for d in (rw._state, rw._countdown_start, rw._met_since, rw._saved):
        d.clear()


async def _cursor(db, minutes_ago):
    c = await db.get(RuleEventCursor, 1) or RuleEventCursor(id=1)
    c.last_run_at = datetime.utcnow() - timedelta(minutes=minutes_ago)
    db.add(c)
    await db.commit()


@pytest.mark.parametrize("minutes", [1, 600])
async def test_restart_does_not_leave_device_on(db, switched, minutes):
    """Kurzer Neustart und langer Stillstand: Das Gerät geht danach aus."""
    s, (saw, *_), (r1, *_) = await _setup(db)
    await start_manager_session(db, saw, user_id=None)
    await rw._process(r1, s, db)
    await rw._save_states(db)
    await end_session(db, saw)
    await _cursor(db, minutes)
    _restart()
    await rw._load_states(db)
    await rw._process(r1, s, db)
    assert switched == [("Absaugung", "on"), ("Absaugung", "off")]
    await rw._save_states(db)
    assert (await db.execute(select(RuleState))).scalars().all() == []


@pytest.mark.parametrize("minutes,pushes", [(1, 1), (600, 2)])
async def test_restart_one_shot_rules(db, switched, minutes, pushes):
    """Kurzer Neustart sendet nicht doppelt; nach langem Stillstand gilt es als neuer Anlass."""
    s, (saw, *_), (*_, push) = await _setup(db)
    await start_manager_session(db, saw, user_id=None)
    await rw._process(push, s, db)
    await rw._save_states(db)
    await _cursor(db, minutes)
    _restart()
    await rw._load_states(db)
    await rw._process(push, s, db)
    assert len(switched) == pushes


async def test_disabled_rule_is_forgotten(db, switched):
    s, (saw, *_), (r1, *_) = await _setup(db)
    await start_manager_session(db, saw, user_id=None)
    await rw._process(r1, s, db)
    await rw._save_states(db)
    rw._forget_rules(set())
    await rw._save_states(db)
    assert rw._state == {} and (await db.execute(select(RuleState))).scalars().all() == []


# ── Erweiterungen ─────────────────────────────────────────────────────────────

async def _rule(db, conds, **kw):
    r = AutomationRule(name="N", **kw)
    db.add(r)
    await db.flush()
    db.add_all([RuleCondition(rule_id=r.id, **c) for c in conds])
    await db.commit()
    return r


async def test_hold_time_must_be_uninterrupted(db, switched):
    s, (saw, ext, printer), _r = await _setup(db)
    saw.force_off_on_close = ext.force_off_on_close = True
    await start_manager_session(db, printer, user_id=None)       # langer Druck hindert das Schliessen nicht
    r = await _rule(db, [{"type": "session_none"}], action_type="room_close", on_delay_sec=600)
    await rw._process(r, s, db)
    rw._met_since[r.id] -= timedelta(seconds=500)
    await start_manager_session(db, saw, user_id=None)
    await rw._process(r, s, db)
    assert r.id not in rw._met_since                 # Unterbruch beginnt von vorne
    await end_session(db, saw)
    await start_manager_session(db, ext, user_id=None, source="automation")   # Regelgerät hindert das Schliessen nicht
    await rw._process(r, s, db)
    assert s.room_open
    rw._met_since[r.id] -= timedelta(seconds=601)
    await rw._process(r, s, db)
    assert not s.room_open


async def test_machine_off_fires_once(db, switched, monkeypatch):
    s, (saw, *_), _r = await _setup(db)
    on = {"on": True}

    async def status(m):
        return on
    monkeypatch.setattr(rw, "get_plug_status", status)
    r = await _rule(db, [{"type": "room_open"}], action_type="machine_off", target_machine_id=saw.id)
    await start_manager_session(db, saw, user_id=None)
    await rw._process(r, s, db)
    await rw._process(r, s, db)
    assert switched == [("Säge", "off")] and saw.session_started_at is None
    rw._state.clear()
    on["on"] = False                                 # schon aus: kein Befehl
    await rw._process(r, s, db)
    assert len(switched) == 1


async def test_specific_machine_and_low_power(db, switched, monkeypatch):
    s, (saw, ext, _), _r = await _setup(db)
    saw.plug_type, saw.plug_ip = "shelly", "10.0.0.1"
    power = {"power_w": 50}

    async def status(m):
        return power
    monkeypatch.setattr(rw, "get_plug_status", status)
    r = await _rule(db, [{"type": "machine_active", "source_machine_id": saw.id},
                         {"type": "power_low", "source_machine_id": saw.id, "power_off_w": 20}])

    async def met():
        return await rw._evaluate_conditions(r.id, "idle", True, db)
    power["power_w"] = 5
    await start_manager_session(db, ext, user_id=None)
    assert not await met()                           # andere Maschine zählt nicht
    await start_manager_session(db, saw, user_id=None)
    assert await met()
    power["power_w"] = 20
    assert not await met()
    power["power_w"] = None                          # Stecker nicht erreichbar
    assert not await met()


def test_schedule_over_midnight():
    c = RuleCondition(type="schedule", days="5", time_on=time(22), time_off=time(6))     # Freitag
    assert rw._in_schedule(c, 5, time(22)) and rw._in_schedule(c, 6, time(5, 59))
    assert not rw._in_schedule(c, 5, time(5)) and not rw._in_schedule(c, 6, time(6)) and not rw._in_schedule(c, 6, time(23))
    sunday = RuleCondition(type="schedule", days="7", time_on=time(22), time_off=time(0))
    assert rw._in_schedule(sunday, 7, time(23, 59)) and not rw._in_schedule(sunday, 1, time(0))


async def test_api_create_disable_and_validate(client, power, db):
    _s, (saw, ext, _), _r = await _setup(db)
    body = {"name": "Nachts aus", "action_type": "machine_off", "target_machine_id": saw.id, "on_delay_sec": 60,
            "conditions": [{"type": "schedule", "days": "1,2", "time_on": "22:00", "time_off": "06:00"},
                           {"type": "machine_active", "source_machine_id": saw.id}]}
    r = await client.post("/api/automations", json=body, headers=power)
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["on_delay_sec"] == 60 and got["conditions"][1]["source_machine_name"] == "Säge"
    r = await client.patch(f"/api/automations/{got['id']}", json={"enabled": False}, headers=power)
    assert r.json()["enabled"] is False and len(r.json()["conditions"]) == 2
    msgs = [x.message for x in (await db.execute(select(ActivityLog))).scalars()]
    assert "Regel 'Nachts aus' deaktiviert" in msgs

    async def status(**kw):
        return (await client.post("/api/automations", json={**body, **kw}, headers=power)).status_code
    assert await status(action_type="machine") == 400                                     # bezieht sich auf sich selbst
    assert await status(conditions=[{"type": "machine_active"}]) == 400
    assert await status(conditions=[{"type": "power_low", "source_machine_id": ext.id}]) == 400
    assert await status(conditions=[{"type": "schedule", "days": "1", "time_on": "08:00", "time_off": "08:00"}]) == 400


async def test_backup_keeps_new_fields(client, admin, db):
    _s, (saw, *_), _r = await _setup(db)
    await _rule(db, [{"type": "machine_inactive", "source_machine_id": saw.id},
                     {"type": "power_low", "source_machine_id": saw.id, "power_off_w": 7}],
                action_type="machine_off", target_machine_id=saw.id, on_delay_sec=90, enabled=False)
    data = (await client.get("/api/backup/export", headers=admin)).json()
    rule = next(r for r in data["automation_rules"] if r["name"] == "N")
    rule["name"] = "N2"
    r = await client.post("/api/backup/import", json=data, headers=admin)
    if r.status_code == 422:
        r = await client.post("/api/backup/import", files={"file": ("b.json", json.dumps(data))}, headers=admin)
    assert r.status_code == 200, r.text
    new = (await db.execute(select(AutomationRule).where(AutomationRule.name == "N2"))).scalar_one()
    conds = {c.type: c for c in (await db.execute(select(RuleCondition).where(RuleCondition.rule_id == new.id))).scalars()}
    assert (new.on_delay_sec, new.enabled, new.target_machine_id) == (90, False, saw.id)
    assert conds["machine_inactive"].source_machine_id == saw.id and conds["power_low"].power_off_w == 7
