"""MCP: Plug-Liste und Plug schalten (Feldnamen des Plug-Modells)."""
import pytest_asyncio

from app.models import Machine, Plug, SystemSettings

KEY = {"X-MCP-Key": "test-key"}


@pytest_asyncio.fixture
async def plug_id(session_factory):
    async with session_factory() as s:
        s.add(SystemSettings(id=1, mcp_enabled=True, mcp_api_token="test-key", room_open=True))
        plug = Plug(name="Plug 1", plug_type="shelly", plug_ip="10.0.0.5")
        s.add_all([plug, Plug(name="Plug 2", plug_type="mystrom", plug_ip="10.0.0.6")])
        await s.flush()
        s.add(Machine(name="Drucker", category="3D", qr_token="q1", plug_id=plug.id))
        await s.commit()
        return plug.id


async def test_list_plugs(client, plug_id):
    r = await client.get("/api/mcp/plugs", headers=KEY)
    assert r.status_code == 200, r.text
    assert [(p["label"], p["ip"], p["type"], p["machine"]) for p in r.json()] == [
        ("Plug 1", "10.0.0.5", "shelly", "Drucker"), ("Plug 2", "10.0.0.6", "mystrom", None)]


async def test_switch_plug(client, plug_id, monkeypatch):
    async def fake(proxy, action):
        return True, f"{proxy.plug_ip} {action}"
    monkeypatch.setattr("app.services.plug.switch_plug", fake)
    r = await client.post(f"/api/mcp/plugs/{plug_id}/switch", headers=KEY, json={"action": "on"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "plug": "Plug 1", "action": "on", "message": "10.0.0.5 on"}
