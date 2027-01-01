"""Einschalten nur bei offenem Raum (auch für Lab Manager) und Ausschalten beim Schliessen."""
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models import ActivityLog, LogType, Machine, MachinePlug, Plug, SystemSettings

KEY = {"X-MCP-Key": "test-key"}


@pytest.fixture
def plugs(monkeypatch):
    """Ersetzt die Stecker: merkt sich Befehle, `broken` = nicht erreichbare IPs."""
    class P:
        calls, broken = [], set()
    P.calls, P.broken = [], set()

    async def fake(target, action):
        P.calls.append((target.plug_ip, action))
        return (False, "nicht erreichbar") if target.plug_ip in P.broken else (True, action)

    async def status(_):
        return {"on": False, "power_w": 0, "supported": True}
    monkeypatch.setattr("app.services.plug.switch_plug", fake)
    monkeypatch.setattr("app.routers.machines.get_plug_status", status)
    return P


@pytest_asyncio.fixture
async def ids(session_factory):
    async with session_factory() as s:
        st = await s.get(SystemSettings, 1)
        if not st:
            st = SystemSettings(id=1)
            s.add(st)
        st.room_open, st.mcp_enabled, st.mcp_api_token = False, True, "test-key"
        out = {}
        for i, (name, force) in enumerate([("Lötstation", True), ("Bandsäge", True), ("Drucker", False)], 1):
            p = Plug(name=f"P{i}", plug_type="shelly", plug_ip=f"10.0.0.{i}")
            s.add(p)
            await s.flush()
            m = Machine(name=name, category="x", qr_token=f"q{i}", plug_id=p.id, plug_type="shelly",
                        plug_ip=p.plug_ip, force_off_on_close=force)
            s.add(m)
            await s.flush()
            s.add(MachinePlug(machine_id=m.id, plug_id=p.id, sort_order=0))
            out[name], out["plug_" + name] = m.id, p.id
        free = Plug(name="Frei", plug_type="shelly", plug_ip="10.0.0.9")
        s.add(free)
        await s.commit()
        out["plug_frei"] = free.id
        return out


async def _open(client):
    return (await client.get("/api/settings/room")).json()["room_open"]


async def _logs(session_factory, type_):
    async with session_factory() as s:
        return [x.message for x in (await s.execute(select(ActivityLog).where(ActivityLog.type == type_))).scalars()]


async def test_closed_room_blocks_on_but_not_off(client, admin, ids, plugs):
    url = f"/api/machines/{ids['Lötstation']}/switch"
    r = await client.post(url + "?action=on", headers=admin)
    assert r.status_code == 409 and "geschlossen" in r.json()["detail"]
    r = await client.post(f"/api/qr/plug/toggle?machine_id={ids['Lötstation']}&action=on", headers=admin)
    assert r.status_code == 409
    assert plugs.calls == []
    assert (await client.post(url + "?action=off", headers=admin)).json()["ok"]


async def test_open_and_switch_on(client, admin, ids, plugs, session_factory):
    r = await client.post(f"/api/machines/{ids['Lötstation']}/switch?action=on&open_space=true", headers=admin)
    assert r.status_code == 200 and r.json()["ok"], r.text
    assert await _open(client)
    # bereits offen: kein zweiter Eintrag «Raum geöffnet»
    await client.post(f"/api/machines/{ids['Drucker']}/switch?action=on&open_space=true", headers=admin)
    assert await _logs(session_factory, LogType.room_opened) == ["Raum geöffnet (beim Einschalten von Lötstation)"]


async def test_failed_switch_keeps_room_closed(client, admin, ids, plugs):
    plugs.broken.add("10.0.0.1")
    r = await client.post(f"/api/machines/{ids['Lötstation']}/switch?action=on&open_space=true", headers=admin)
    assert r.json()["ok"] is False
    assert not await _open(client)


async def test_close_switches_off_and_reports_failures(client, admin, ids, plugs, session_factory):
    await client.post("/api/settings/room", json={"open": True}, headers=admin)
    for n in ("Lötstation", "Bandsäge", "Drucker"):
        assert (await client.post(f"/api/machines/{ids[n]}/switch?action=on", headers=admin)).json()["ok"]
    plugs.calls.clear()
    plugs.broken.add("10.0.0.1")
    r = await client.post("/api/settings/room", json={"open": False}, headers=admin)
    assert r.json() == {"room_open": False, "failed": ["Lötstation"]}
    assert sorted(plugs.calls) == [("10.0.0.1", "off"), ("10.0.0.2", "off")]      # Drucker läuft weiter
    async with session_factory() as s:
        running = {m.name for m in (await s.execute(select(Machine))).scalars() if m.session_started_at}
    assert running == {"Lötstation", "Drucker"}
    assert any("Lötstation" in m for m in await _logs(session_factory, LogType.error))


async def test_mcp_plug_follows_the_same_rule(client, ids, plugs):
    async def sw(key, action):
        return (await client.post(f"/api/mcp/plugs/{ids[key]}/switch", json={"action": action}, headers=KEY)).status_code
    assert await sw("plug_Drucker", "on") == 409
    assert await sw("plug_Drucker", "off") == 200
    assert await sw("plug_frei", "on") == 200
    await client.post("/api/mcp/room", json={"open": True}, headers=KEY)
    assert await sw("plug_Drucker", "on") == 200
