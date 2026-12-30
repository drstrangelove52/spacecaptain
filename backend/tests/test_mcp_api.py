"""MCP: jeder lesende Endpunkt mit echten Daten, dazu Gast sperren und Berechtigung entziehen."""
from datetime import datetime, time

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.main import app
from app.models import (ActivityLog, Announcement, AutomationRule, Battery, Guest, LogType, Machine, MachineCategory,
                        MachineLocation, MachineOwner, MachineQueue, MachineSession, MaintenanceInterval,
                        MaintenanceRecord, NtfyTopic, Permission, Plug, RuleCondition, SystemSettings, User, UserRole)

KEY = {"X-MCP-Key": "test-key"}
NOW = datetime(2026, 1, 5, 10, 0)


@pytest_asyncio.fixture
async def data(session_factory):
    """Alle Datensätze haben die ID 1, damit sich die Pfadparameter einheitlich füllen lassen."""
    async with session_factory() as s:
        s.add_all([
            SystemSettings(id=1, mcp_enabled=True, mcp_api_token="test-key"),
            User(id=1, name="Chefin", email="chefin@test.local", password_hash="x", role=UserRole.admin),
            Guest(id=1, name="Anna", username="anna", password_hash="x", is_active=True, pending_approval=False),
            Guest(id=2, name="Beat", username="beat", password_hash="x", is_active=False, pending_approval=False),
            Guest(id=3, name="Cleo", username="cleo", password_hash="x", is_active=False, pending_approval=True),
            MachineOwner(id=1, name="Verein"), MachineCategory(id=1, name="3D"), MachineLocation(id=1, name="EG"),
            Plug(id=1, name="Plug", plug_type="shelly", plug_ip="10.0.0.5"),
            NtfyTopic(id=1, key="k", topic="t", title="Team"),
        ])
        await s.flush()
        s.add_all([
            Machine(id=1, name="Drucker", category="3D", qr_token="q1", plug_id=1, owner_id=1, total_hours=50,
                    current_guest_id=1, session_started_at=NOW, training_required=True),
            Machine(id=2, name="Lötstation", category="3D", qr_token="q2", training_required=False),
        ])
        await s.flush()
        s.add_all([
            Permission(guest_id=1, machine_id=1), Permission(guest_id=1, machine_id=2),
            MachineSession(machine_id=1, guest_id=1, started_at=NOW, ended_at=NOW, duration_min=30),
            MachineQueue(machine_id=1, guest_id=2),
            MaintenanceInterval(id=1, machine_id=1, name="Reinigen", interval_hours=10),
            MaintenanceRecord(machine_id=1, name="Ölen", performed_by=1),
            Announcement(id=1, text="Hallo", start_at=NOW, end_at=NOW),
            AutomationRule(id=1, name="Regel", target_machine_id=1, notify_topic_id=1),
            RuleCondition(rule_id=1, type="schedule", source_machine_id=1, time_on=time(8), time_off=time(9)),
            Battery(id=1, name="Akku"),
            ActivityLog(type=LogType.login, message="x", guest_id=1, machine_id=1, user_id=1),
        ])
        await s.commit()


GET_PATHS = sorted(
    r.path.replace("{guest_id}", "1").replace("{machine_id}", "1")
    for r in app.routes if r.path.startswith("/api/mcp/") and "GET" in getattr(r, "methods", ()))


def test_get_paths_found():
    assert len(GET_PATHS) > 20


@pytest.mark.parametrize("path", GET_PATHS)
async def test_every_get_endpoint(client, data, path):
    r = await client.get(path, headers=KEY, params={"machine_id": 1})
    assert r.status_code == 200, r.text
    assert r.json()


async def test_guest_and_user_fields(client, data):
    guests = (await client.get("/api/mcp/guests", headers=KEY)).json()
    assert [(g["name"], g["is_active"], g["is_blocked"], g["pending_approval"]) for g in guests] == [
        ("Anna", True, False, False), ("Beat", False, True, False), ("Cleo", False, False, True)]
    stats = (await client.get("/api/mcp/stats", headers=KEY)).json()
    assert stats["guests"] == {"total": 3, "active": 1, "blocked": 1, "pending": 1}
    users = (await client.get("/api/mcp/users", headers=KEY)).json()
    assert [(u["name"], u["email"], u["is_active"]) for u in users] == [("Chefin", "chefin@test.local", True)]


async def test_block_and_unblock_guest(client, data, session_factory):
    for blocked in (True, False):
        r = await client.patch("/api/mcp/guests/1/block", headers=KEY, json={"blocked": blocked})
        assert r.json() == {"ok": True, "guest": "Anna", "is_blocked": blocked}
        async with session_factory() as s:
            assert (await s.get(Guest, 1)).is_active is not blocked
    async with session_factory() as s:
        logs = (await s.execute(select(ActivityLog.message).where(ActivityLog.type == LogType.guest_updated))).scalars().all()
    assert logs == ["Gast Anna gesperrt (MCP)", "Gast Anna entsperrt (MCP)"]


async def test_unblock_does_not_bypass_approval(client, data, session_factory):
    r = await client.patch("/api/mcp/guests/3/block", headers=KEY, json={"blocked": False})
    assert r.status_code == 409
    async with session_factory() as s:
        assert (await s.get(Guest, 3)).is_active is False


@pytest.mark.parametrize("guest_id,machine_id,expected", [
    (1, 1, []),       # Schulung nötig: Eintrag weg = kein Zugang
    (1, 2, [True]),   # offene Maschine: gesperrter Eintrag nötig
    (2, 2, [True]),   # ebenso, wenn es noch keinen Eintrag gab
])
async def test_revoke_permission_removes_access(client, data, session_factory, guest_id, machine_id, expected):
    url = f"/api/mcp/guests/{guest_id}/permissions/{machine_id}"
    q = select(Permission.is_blocked).where(Permission.guest_id == guest_id, Permission.machine_id == machine_id)
    assert (await client.post(url, headers=KEY, json={"grant": False})).status_code == 200
    async with session_factory() as s:
        assert (await s.execute(q)).scalars().all() == expected
    assert (await client.post(url, headers=KEY, json={"grant": True})).status_code == 200
    async with session_factory() as s:
        assert (await s.execute(q)).scalars().all() == [False]


async def test_log_shows_mcp_user(client, data, session_factory):
    """«Ausgeführt von»: der in den Einstellungen gewählte Lab Manager."""
    async with session_factory() as s:
        (await s.get(SystemSettings, 1)).mcp_user_id = 1
        await s.commit()
    calls = [("POST", "/api/mcp/guests/2/permissions/1", {"grant": True}), ("POST", "/api/mcp/guests/2/permissions/1", {"grant": False}),
             ("PATCH", "/api/mcp/guests/1/block", {"blocked": True}), ("POST", "/api/mcp/room", {"open": True}),
             ("POST", "/api/mcp/room", {"open": False}), ("POST", "/api/mcp/maintenance/record", {"interval_id": 1})]
    for method, url, body in calls:
        r = await client.request(method, url, headers=KEY, json=body)
        assert r.status_code == 200, r.text
    async with session_factory() as s:
        logs = (await s.execute(select(ActivityLog).where(ActivityLog.type != LogType.login))).scalars().all()
    assert len(logs) == len(calls) and all(e.user_id == 1 and e.meta["user_name"] == "Chefin" for e in logs)
