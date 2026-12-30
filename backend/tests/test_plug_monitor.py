"""Stecker-Überwachung: externe Schaltungen, Ausfälle, keine Fehlalarme bei eigenen Schaltvorgängen."""
import asyncio

import pytest
from sqlalchemy import select

from app.models import (ActivityLog, Guest, Machine, MachinePlug, MachineQueue, MachineSession, Plug, PlugState,
                        QueueStatus, SystemSettings, User, UserRole)
from app.services import plug as plug_svc
from app.services import plug_monitor as pm

IP, IP2 = "10.0.0.1", "10.0.0.2"


class Net:
    """Simulierte Stecker: on = True/False, None = nicht erreichbar."""
    def __init__(self):
        self.on = {IP: False, IP2: False}
        self.fail = False
        self.during_poll = None

    async def status(self, dev):
        on = self.on[dev.plug_ip]
        if self.during_poll:
            hook, self.during_poll = self.during_poll, None
            await hook()
        return {"supported": True, "on": on, "power_w": 0}

    async def send(self, dev, action):
        if self.fail or self.on[dev.plug_ip] is None:
            return False, "Timeout"
        self.on[dev.plug_ip] = action == "on"
        return True, "ok"


@pytest.fixture
def net(monkeypatch):
    n = Net()
    plug_svc.commands.clear()
    monkeypatch.setattr(plug_svc, "get_plug_status", n.status)
    monkeypatch.setattr(plug_svc, "_send_switch", n.send)
    monkeypatch.setattr(pm, "COMMAND_GRACE_SEC", 0.0)
    yield n
    plug_svc.commands.clear()


async def _machine(db, status="online", **kw):
    db.add(User(name="Erster", email="e@test.local", password_hash="x", role=UserRole.admin))
    p = Plug(name="P1", plug_type="mystrom", plug_ip=IP)
    db.add(p)
    await db.flush()
    m = Machine(name="Laser", category="X", qr_token="q1", status=status, plug_type="mystrom", plug_ip=IP,
                plug_id=p.id, **kw)
    db.add(m)
    await db.flush()
    db.add(MachinePlug(machine_id=m.id, plug_id=p.id, sort_order=0))
    await db.commit()
    return m


async def _tick(mon, db, n=1):
    for _ in range(n):
        for st in mon.states.values():
            st.last_poll = None
        await mon.tick(db)


async def _logs(db):
    return [(l.type.value, l.user_id) for l in
            (await db.execute(select(ActivityLog).order_by(ActivityLog.id))).scalars().all()]


async def test_external_on_off(db, net):
    m = await _machine(db)
    mon = pm.PlugMonitor()
    await _tick(mon, db)
    assert await _logs(db) == []                 # erster Zustand wird nur übernommen
    net.on[IP] = True
    await _tick(mon, db, 2)
    assert await _logs(db) == [("plug_external_on", None), ("session_started", None)]
    s = (await db.execute(select(MachineSession))).scalar_one()
    assert (s.guest_id, s.manager_id, s.session_source) == (None, None, "external")
    net.on[IP] = False
    await _tick(mon, db, 2)
    assert [t for t, _ in await _logs(db)][2:] == ["plug_external_off"]
    await db.refresh(m)
    await db.refresh(s)
    assert m.session_started_at is None and s.ended_at is not None
    assert net.on[IP] is False                   # nie selbst geschaltet
    assert not plug_svc.commands


@pytest.mark.parametrize("status", ["offline", "maintenance"])
async def test_locked_machine_only_logged(db, net, status):
    m = await _machine(db, status=status)
    mon = pm.PlugMonitor()
    await _tick(mon, db)
    net.on[IP] = True
    await _tick(mon, db)
    assert await _logs(db) == [("plug_external_on", None)]
    await db.refresh(m)
    assert m.session_started_at is None
    assert net.on[IP] is True


async def test_own_switch_is_not_external(db, net):
    m = await _machine(db)
    mon = pm.PlugMonitor()
    await _tick(mon, db)
    for action in ("on", "off"):
        assert (await plug_svc.switch_plug(m, action))[0]
        await _tick(mon, db)
    assert not [t for t, _ in await _logs(db) if "external" in t]


async def test_switch_during_poll(db, net, monkeypatch):
    monkeypatch.setattr(pm, "COMMAND_GRACE_SEC", 0.05)
    m = await _machine(db)
    mon = pm.PlugMonitor()
    await _tick(mon, db)

    async def switch():
        await plug_svc.switch_plug(m, "on")
    net.during_poll = switch                     # Abfrage liefert noch «aus», danach ist ein
    await _tick(mon, db)
    await asyncio.sleep(0.1)
    await _tick(mon, db)
    assert mon.states[IP].observed is True
    assert not [t for t, _ in await _logs(db) if "external" in t]


async def test_failed_switch_is_uncertain(db, net):
    m = await _machine(db)
    mon = pm.PlugMonitor()
    await _tick(mon, db)
    net.fail = True
    await plug_svc.switch_plug(m, "on")
    net.on[IP] = True                            # Befehl kam doch an, nur die Antwort ging verloren
    await _tick(mon, db)
    assert not [t for t, _ in await _logs(db) if "external" in t]


async def test_external_during_restart(db, net):
    await _machine(db)
    await _tick(pm.PlugMonitor(), db)
    net.on[IP] = True
    await _tick(pm.PlugMonitor(), db)            # neuer Prozess
    assert ("plug_external_on", None) in await _logs(db)


async def test_restart_right_after_own_switch(db, net):
    from app.services.session import start_manager_session
    m = await _machine(db)
    await _tick(pm.PlugMonitor(), db)
    net.on[IP] = True                            # eigener Befehl, Neustart bevor der Soll-Zustand gespeichert war
    await start_manager_session(db, m, user_id=1)
    await _tick(pm.PlugMonitor(), db)
    assert await _logs(db) == []


async def test_outage_logged_once(db, net):
    await _machine(db)
    mon = pm.PlugMonitor()
    await _tick(mon, db)
    net.on[IP] = None
    await _tick(mon, db, 2)
    assert await _logs(db) == []
    await _tick(mon, db, 3)
    assert await _logs(db) == [("plug_unreachable", None)]
    mon = pm.PlugMonitor()                       # Neustart während des Ausfalls: keine zweite Meldung
    await _tick(mon, db, 5)
    assert await _logs(db) == [("plug_unreachable", None)]
    net.on[IP] = False
    await _tick(mon, db, 2)
    assert await _logs(db) == [("plug_unreachable", None), ("plug_reachable", None)]


async def test_outage_keeps_session(db, net):
    m = await _machine(db)
    mon = pm.PlugMonitor()
    await _tick(mon, db)
    net.on[IP] = True
    await _tick(mon, db)
    net.on[IP] = None
    await _tick(mon, db, 4)
    await db.refresh(m)
    assert m.session_started_at is not None


async def test_secondary_plug(db, net):
    m = await _machine(db)
    p2 = Plug(name="Absaugung", plug_type="shelly", plug_ip=IP2)
    db.add(p2)
    await db.flush()
    db.add(MachinePlug(machine_id=m.id, plug_id=p2.id, sort_order=1))
    await db.commit()
    mon = pm.PlugMonitor()
    await _tick(mon, db)
    net.on[IP2] = True
    await _tick(mon, db)
    entry = (await db.execute(select(ActivityLog))).scalar_one()
    assert entry.type.value == "plug_external_on" and "Absaugung" in entry.message
    await db.refresh(m)
    assert m.session_started_at is None


async def test_unassigned_plug_is_forgotten(db, net):
    m = await _machine(db)
    mon = pm.PlugMonitor()
    await _tick(mon, db)
    assert await db.get(PlugState, IP)
    m.plug_type, m.plug_ip = "none", None
    await db.commit()
    await _tick(mon, db)
    assert (await db.execute(select(PlugState))).scalars().all() == []


async def test_owner_label(client, admin, db, net):
    await _machine(db)
    mon = pm.PlugMonitor()
    await _tick(mon, db)
    net.on[IP] = True
    await _tick(mon, db)
    r = await client.get("/api/machines/live", headers=admin)
    assert r.json()[0]["current_guest_name"] == "Extern eingeschaltet"
    r = await client.get("/api/guest/dashboard")
    assert "Extern eingeschaltet" in r.text


async def test_reserved_machine_is_not_switched(client, db, net, monkeypatch):
    """Warteliste: der Gast wird abgewiesen, BEVOR der Stecker eingeschaltet wird."""
    from app.routers import guest_auth
    m = await _machine(db, training_required=False)
    db.add(SystemSettings(id=1, room_open=True))
    a = Guest(name="A", username="a", password_hash="x")
    b = Guest(name="B", username="b", password_hash="x")
    db.add_all([a, b])
    await db.flush()
    db.add(MachineQueue(machine_id=m.id, guest_id=a.id, status=QueueStatus.notified))
    await db.commit()

    async def guest(token, _db):
        return {"a": a, "b": b}[token]
    monkeypatch.setattr(guest_auth, "get_current_guest", guest)
    body = {"machine_token": "q1", "action": "on"}
    r = await client.post("/api/guest/switch", json={**body, "access_token": "b"})
    assert r.status_code == 423, r.text
    assert net.on[IP] is False
    r = await client.post("/api/guest/switch", json={**body, "access_token": "a"})
    assert r.status_code == 200 and r.json()["ok"], r.text
    assert net.on[IP] is True
