"""Automationen: Aktion Push-Nachricht und Auslöser «Logeintrag»."""
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models import ActivityLog, AutomationRule, LogType, Machine, NtfyTopic, RuleCondition, SystemSettings
from app.services import rule_watcher as rw


@pytest.fixture
def sent(monkeypatch):
    out = []

    async def fake(server, token, topic, title, message, **kw):
        out.append(message)
        return True
    monkeypatch.setattr(rw, "send_notification", fake)
    rw._last_event_push.clear()
    rw._state.clear()
    return out


async def _setup(db, message=None, cooldown=300, extra=(), **cond):
    s = SystemSettings(id=1, room_open=False)
    m1 = Machine(name="Laser {meldung}", category="X", qr_token="q1")
    m2 = Machine(name="Fräse", category="X", qr_token="q2")
    t = NtfyTopic(key="k", topic="t", title="T")
    db.add_all([s, m1, m2, t])
    await db.flush()
    r = AutomationRule(name="R", action_type="notify", notify_topic_id=t.id, notify_message=message, cooldown_sec=cooldown)
    db.add(r)
    await db.flush()
    c = RuleCondition(rule_id=r.id, type="log_event", **{"log_types": "plug_external_on", "any_machine": True, **cond})
    db.add_all([c, *(RuleCondition(rule_id=r.id, type=x) for x in extra)])
    await db.commit()
    await rw._process_events([(r, c)], s, db)   # erster Lauf setzt nur den Lesezeiger
    return s, m1, m2, r, c


async def _event(db, type_, machine_id=None, age=5, msg="M"):
    db.add(ActivityLog(type=LogType(type_), message=msg, machine_id=machine_id,
                       created_at=datetime.utcnow() - timedelta(seconds=age)))
    await db.commit()


async def test_state_rule_sends_push_once(db, sent):
    s = SystemSettings(id=1, room_open=True)
    t = NtfyTopic(key="k", topic="t", title="T")
    db.add_all([s, t])
    await db.flush()
    r = AutomationRule(name="R", action_type="notify", notify_topic_id=t.id, notify_message="Hallo")
    db.add(r)
    await db.flush()
    db.add(RuleCondition(rule_id=r.id, type="room_open"))
    await db.commit()
    await rw._process(r, s, db)
    await rw._process(r, s, db)
    assert sent == ["Hallo"]


async def test_event_push_and_cooldown(db, sent):
    s, m1, m2, r, c = await _setup(db)
    await _event(db, "plug_external_on", m1.id)
    await _event(db, "plug_external_on", m1.id)   # Sperrzeit
    await _event(db, "plug_external_on", m2.id)   # andere Maschine
    await _event(db, "plug_external_off", m2.id)  # nicht gewählt
    await rw._process_events([(r, c)], s, db)
    await rw._process_events([(r, c)], s, db)
    assert len(sent) == 2
    assert sent[0].startswith("Extern eingeschaltet: Laser {meldung} (")   # Platzhalter im Namen bleibt Text
    assert sent[1].startswith("Extern eingeschaltet: Fräse (")


async def test_outage_does_not_hide_button_press(db, sent):
    s, m1, _, r, c = await _setup(db, log_types="plug_unreachable,plug_external_on")
    await _event(db, "plug_unreachable", m1.id)
    await _event(db, "plug_external_on", m1.id)
    await rw._process_events([(r, c)], s, db)
    assert len(sent) == 2


async def test_event_machine_filter(db, sent):
    s, m1, m2, r, c = await _setup(db, message="{maschine}: {meldung}", any_machine=False)
    c.source_machine_id = m2.id
    await db.commit()
    await _event(db, "plug_external_on", m1.id)
    await _event(db, "plug_external_on", m2.id)
    await rw._process_events([(r, c)], s, db)
    assert sent == ["Fräse: M"]
    c.source_machine_id = None                    # Maschine gelöscht: Regel darf nicht auf alle anspringen
    await db.commit()
    await _event(db, "plug_external_on", m1.id)
    await rw._process_events([(r, c)], s, db)
    assert len(sent) == 1


async def test_event_with_room_closed(db, sent):
    s, m1, _, r, c = await _setup(db, extra=("room_closed",), cooldown=0)
    s.room_open = True
    await _event(db, "plug_external_on", m1.id)
    await rw._process_events([(r, c)], s, db)
    assert sent == []
    s.room_open = False
    await _event(db, "plug_external_on", m1.id)
    await rw._process_events([(r, c)], s, db)
    assert len(sent) == 1


async def test_old_and_fresh_entries(db, sent):
    s, m1, _, r, c = await _setup(db)
    await _event(db, "plug_external_on", m1.id, age=86400)   # z.B. aus Backup
    await _event(db, "plug_external_on", m1.id, age=0)       # noch zu frisch → nächster Durchlauf
    await rw._process_events([(r, c)], s, db)
    assert sent == []
    e = (await db.execute(select(ActivityLog).order_by(ActivityLog.id.desc()).limit(1))).scalar_one()
    e.created_at -= timedelta(seconds=5)
    await db.commit()
    await rw._process_events([(r, c)], s, db)
    assert len(sent) == 1


async def test_own_push_log_does_not_loop(db, sent):
    s, m1, _, r, c = await _setup(db, log_types="plug_external_on,rule_notify", cooldown=0)
    await _event(db, "rule_notify", m1.id)
    await rw._process_events([(r, c)], s, db)
    assert sent == []


async def test_api_roundtrip_and_validation(client, power, manager, db):
    m = Machine(name="Laser", category="X", qr_token="q1")
    t = NtfyTopic(key="k", topic="t", title="T")
    db.add_all([m, t])
    await db.commit()
    cond = {"type": "log_event", "log_types": "plug_external_on,plug_unreachable", "source_machine_id": m.id}
    body = {"name": "R", "action_type": "notify", "notify_topic_id": t.id, "cooldown_sec": 60,
            "conditions": [cond, {"type": "room_closed"}]}
    r = await client.post("/api/automations", headers=power, json=body)
    assert r.status_code == 200, r.text
    rule = r.json()
    assert rule["cooldown_sec"] == 60 and rule["conditions"][0]["source_machine_name"] == "Laser"
    assert rule["conditions"][0]["log_types"] == cond["log_types"]
    url = f"/api/automations/{rule['id']}"
    assert (await client.patch(url, headers=power, json={"cooldown_sec": 0})).json()["cooldown_sec"] == 0
    assert (await client.patch(url, headers=power, json={"action_type": "room_open"})).status_code == 400

    async def bad(**kw):
        return (await client.post("/api/automations", headers=power, json={**body, **kw})).status_code
    assert await bad(action_type="room_open") == 400
    assert await bad(conditions=[cond, cond]) == 400
    for change in ({"log_types": ""}, {"log_types": "gibtsnicht"}, {"log_types": "rule_notify"}, {"source_machine_id": None}):
        assert await bad(conditions=[{**cond, **change}]) == 400
    assert (await client.post("/api/automations", headers=manager, json=body)).status_code == 403


async def test_backup_roundtrip(client, admin, db):
    m = Machine(name="Laser", category="X", qr_token="q1")
    t = NtfyTopic(key="k", topic="t", title="T")
    db.add_all([SystemSettings(id=1), m, t])
    await db.commit()
    await client.post("/api/automations", headers=admin, json={
        "name": "R", "action_type": "notify", "notify_topic_id": t.id, "cooldown_sec": 60,
        "conditions": [{"type": "log_event", "log_types": "plug_unreachable", "source_machine_id": m.id}]})
    from app.routers.backup import _build_export_data
    data = await _build_export_data(db)
    exported = data["automation_rules"][0]
    assert exported["cooldown_sec"] == 60
    assert exported["conditions"][0]["log_types"] == "plug_unreachable"
    for x in (await db.execute(select(RuleCondition))).scalars().all() + (await db.execute(select(AutomationRule))).scalars().all():
        await db.delete(x)
    await db.commit()
    from fastapi.encoders import jsonable_encoder
    r = await client.post("/api/backup/import", headers=admin, json=jsonable_encoder(data))
    assert r.status_code == 200, r.text
    rule = (await client.get("/api/automations", headers=admin)).json()[0]
    assert rule["cooldown_sec"] == 60
    assert rule["conditions"][0]["log_types"] == "plug_unreachable"
    assert rule["conditions"][0]["source_machine_id"] == m.id and not rule["conditions"][0]["any_machine"]


def test_ui_log_types_exist():
    """Die Ereignisauswahl im UI stammt aus logTypeLabels — jeder Schlüssel muss ein LogType sein."""
    html = (Path(__file__).parents[2] / "frontend" / "labmanager.html").read_text(encoding="utf8")
    block = html.split("const logTypeLabels={", 1)[1].split("};", 1)[0]
    keys = re.findall(r"^\s*(\w+):", block, re.M)
    assert "plug_external_on" in keys
    assert [k for k in keys if k not in LogType.__members__] == ["session_ended"]   # Altlast, in der Auswahl ausgeblendet
