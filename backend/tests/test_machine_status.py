"""Ein Statuswechsel braucht auf jedem Weg eine Begründung und steht verständlich im Aktivitätslog."""
import pytest_asyncio
from sqlalchemy import select

from app.models import ActivityLog, Machine, MachineStatus, SystemSettings, User


@pytest_asyncio.fixture
async def machine(db):
    m = Machine(name="Lasercutter", category="x", qr_token="q", force_off_on_close=True)
    db.add(m)
    await db.commit()
    return m


async def _status(session_factory, m):
    async with session_factory() as s:
        return (await s.get(Machine, m.id)).status


async def _logs(session_factory):
    async with session_factory() as s:
        return (await s.execute(select(ActivityLog).order_by(ActivityLog.id))).scalars().all()


async def test_card_requires_reason(client, manager, machine, session_factory):
    url = f"/api/machines/{machine.id}/status"
    for body in ({}, {"reason": None}, {"reason": "  \n "}, {"reason": "x" * 301}):
        r = await client.post(url, json={"status": "offline", **body}, headers=manager)
        assert r.status_code == 400, body
    assert await _status(session_factory, machine) == MachineStatus.online
    assert await _logs(session_factory) == []

    r = await client.post(url, json={"status": "offline", "reason": " Linse\nverschmutzt "}, headers=manager)
    assert r.status_code == 200, r.text
    assert await _status(session_factory, machine) == MachineStatus.offline
    [entry] = await _logs(session_factory)
    assert entry.message == "Lasercutter: Freigegeben → Gesperrt. Begründung: Linse verschmutzt"
    assert entry.machine_id == machine.id and entry.user_id and entry.meta["comment"] == "Linse verschmutzt"

    assert (await client.post(url, json={"status": "offline"}, headers=manager)).status_code == 200   # kein Wechsel
    assert len(await _logs(session_factory)) == 1
    assert (await client.post(url, json={"status": "online"}, headers=manager)).status_code == 400     # auch beim Freigeben


async def test_edit_form(client, power, machine, session_factory):
    url = f"/api/machines/{machine.id}"
    r = await client.patch(url, json={"name": "Laser", "status": "maintenance"}, headers=power)
    assert r.status_code == 400
    async with session_factory() as s:
        assert (await s.get(Machine, machine.id)).name == "Lasercutter"        # nichts halb gespeichert

    assert (await client.patch(url, json={"comment": "x", "status": "online"}, headers=power)).status_code == 200
    r = await client.patch(url, json={"comment": "y", "status": "maintenance", "status_reason": "Spiegel bestellt"}, headers=power)
    assert r.status_code == 200 and r.json()["status"] == "maintenance"
    assert [e.message for e in await _logs(session_factory)] == [
        "Maschine Lasercutter bearbeitet", "Maschine Lasercutter bearbeitet",
        "Lasercutter: Freigegeben → In Wartung. Begründung: Spiegel bestellt"]
    r = await client.patch(url, json={"comment": "y", "location": "", "status": "online", "status_reason": "ok"}, headers=power)
    assert r.status_code == 200 and len(await _logs(session_factory)) == 4     # nur Status: ein Eintrag


async def test_mcp(client, machine, db, session_factory):
    user = User(name="Chefin", email="c@test.local", password_hash="x")
    db.add(user)
    await db.flush()
    db.add(SystemSettings(id=1, mcp_enabled=True, mcp_api_token="k", mcp_user_id=user.id))
    await db.commit()
    url, key = f"/api/mcp/machines/{machine.id}/status", {"X-MCP-Key": "k"}
    assert (await client.patch(url, json={"status": "maintenance"}, headers=key)).status_code == 400
    assert await _status(session_factory, machine) == MachineStatus.online
    r = await client.patch(url, json={"status": "maintenance", "reason": "Filter voll"}, headers=key)
    assert r.status_code == 200, r.text
    [entry] = await _logs(session_factory)
    assert entry.user_id == user.id and entry.message.endswith("In Wartung. Begründung: Filter voll")


async def test_csv_import_logs_each_change(client, power, machine, session_factory):
    row = {"action": "update", "id": machine.id, "name": "Lasercutter", "category": "x"}
    for status in ("offline", "offline"):                                      # zweiter Import ändert nichts
        r = await client.post("/api/machines/import/confirm", headers=power,
                              json={"rows": [{**row, "status": status}], "update_existing": True})
        assert r.status_code == 200 and r.json()["updated"] == 1
    changes = [e.message for e in await _logs(session_factory) if "→" in e.message]
    assert changes == ["Lasercutter: Freigegeben → Gesperrt. Begründung: CSV-Import"]
