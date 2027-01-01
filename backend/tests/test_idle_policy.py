"""Ohne «Bei Raumschluss ausschalten» ist eine Leerlauf-Automatik Pflicht, und sie schaltet zuverlässig aus."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import ActivityLog, LogType, Machine, Plug, SystemSettings
from app.services import session as ss


async def _machine(s, **kw):
    m = Machine(**{"name": "Drucker", "category": "x", "qr_token": "q", "plug_type": "shelly", "plug_ip": "10.0.0.1", **kw})
    s.add(m)
    await s.commit()
    return m


async def test_api_requires_policy(client, power, db):
    m = await _machine(db, force_off_on_close=True)
    url = f"/api/machines/{m.id}"

    async def patch(**kw):
        return (await client.patch(url, json=kw, headers=power)).status_code
    assert await patch(force_off_on_close=False) == 400
    assert await patch(force_off_on_close=False, idle_power_w=0, idle_timeout_min=10) == 400
    assert await patch(force_off_on_close=False, idle_power_w=8, idle_timeout_min=10) == 200
    assert await patch(idle_timeout_min=None) == 400                       # Automatik nicht nachträglich entfernen
    assert await patch(force_off_on_close=True, idle_timeout_min=None) == 200


async def test_existing_machine_stays_editable_and_plugless_is_free(client, power, db):
    m = await _machine(db)                                                 # Altbestand ohne Absicherung
    assert (await client.patch(f"/api/machines/{m.id}", json={"comment": "x"}, headers=power)).status_code == 200
    r = await client.post("/api/machines", json={"name": "Ohne Stecker", "category": "x"}, headers=power)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("idle,expected", [({}, True), ({"idle_power_w": 8, "idle_timeout_min": 10}, False)])
async def test_assigning_plug_sets_safe_default(client, power, db, idle, expected):
    m = await _machine(db, plug_type="none", plug_ip=None, **idle)
    p = Plug(name="P", plug_type="shelly", plug_ip="10.0.0.2")
    db.add(p)
    await db.commit()
    r = await client.post(f"/api/plugs/{p.id}/assign?machine_id={m.id}", headers=power)
    assert r.json() == {"ok": True, "force_off_set": expected}
    await db.refresh(m)
    assert m.force_off_on_close is expected


@pytest.fixture
def plug(monkeypatch):
    class P:
        power, ok, calls = 5, True, 0

    async def status(_):
        return {"power_w": P.power}

    async def switch(m, action, db):
        P.calls += 1
        return P.ok, "nicht erreichbar"
    monkeypatch.setattr(ss, "get_plug_status", status)
    monkeypatch.setattr(ss, "switch_all_machine_plugs", switch)
    ss.idle_since_global.clear()
    ss._idle_off_failed.clear()
    yield P
    ss.idle_since_global.clear()


async def _running(db, room_open, status="online"):
    db.add(SystemSettings(id=1, room_open=room_open))
    m = await _machine(db, idle_power_w=10, idle_timeout_min=15, status=status)
    await ss.start_manager_session(db, m, user_id=None)
    await ss.check_idle(db)
    return m


async def test_failed_switch_off_is_retried(db, plug):
    m = await _running(db, room_open=False)
    assert plug.calls == 0
    ss.idle_since_global[m.id] -= timedelta(minutes=16)
    plug.ok = False
    await ss.check_idle(db)
    await ss.check_idle(db)
    assert m.session_started_at and plug.calls == 2
    errors = (await db.execute(select(ActivityLog).where(ActivityLog.type == LogType.error))).scalars().all()
    assert len(errors) == 1                                                # nicht jede Minute
    plug.ok = True
    await ss.check_idle(db)
    assert m.session_started_at is None


async def test_printing_is_not_interrupted(db, plug):
    m = await _running(db, room_open=False)
    plug.power = 90
    ss.idle_since_global[m.id] -= timedelta(minutes=16)
    await ss.check_idle(db)
    assert plug.calls == 0 and m.id not in ss.idle_since_global


@pytest.mark.parametrize("room_open,calls", [(True, 0), (False, 1)])
async def test_maintenance_machine_only_after_closing(db, plug, room_open, calls):
    m = await _running(db, room_open, status="maintenance")
    from datetime import datetime
    ss.idle_since_global[m.id] = datetime.utcnow() - timedelta(minutes=16)
    await ss.check_idle(db)
    assert plug.calls == calls
