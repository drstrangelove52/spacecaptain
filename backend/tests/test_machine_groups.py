"""Maschinengruppen (gleiche Einweisung) und Zugang für mehrere Maschinen auf einmal."""
import pytest_asyncio
from sqlalchemy import delete, select

from app.models import ActivityLog, Guest, LogType, Machine, MachineGroup, Permission


@pytest_asyncio.fixture
async def data(session_factory):
    async with session_factory() as s:
        s.add_all([Guest(id=i, name=n, username=n.lower(), password_hash="x") for i, n in enumerate(["Anna", "Beat"], 1)])
        s.add_all([Machine(id=i, name=n, category="3D", qr_token=f"q{i}", training_required=i != 3)
                   for i, n in enumerate(["Mini A", "Mini B", "Offen"], 1)])
        await s.commit()


async def _groups_of_machines(client, headers):
    return {m["id"]: m["group_id"] for m in (await client.get("/api/machines", headers=headers)).json()}


async def test_group_crud_and_membership(client, data, power, manager):
    a = (await client.post("/api/machine-groups", headers=power, json={"name": " Mini ", "machine_ids": [1, 2]})).json()
    assert a["name"] == "Mini"
    assert await _groups_of_machines(client, power) == {1: a["id"], 2: a["id"], 3: None}
    assert (await client.post("/api/machine-groups", headers=power, json={"name": "Mini"})).status_code == 409
    assert (await client.post("/api/machine-groups", headers=power, json={"name": " "})).status_code == 400
    # eine Maschine gehört zu höchstens einer Gruppe und wechselt
    b = (await client.post("/api/machine-groups", headers=power, json={"name": "Andere", "machine_ids": [2]})).json()
    assert await _groups_of_machines(client, power) == {1: a["id"], 2: b["id"], 3: None}
    # nur umbenennen lässt die Mitglieder stehen, leere Liste entfernt sie
    await client.patch(f"/api/machine-groups/{a['id']}", headers=power, json={"name": "Prusa Mini"})
    assert (await _groups_of_machines(client, power))[1] == a["id"]
    await client.patch(f"/api/machine-groups/{a['id']}", headers=power, json={"machine_ids": []})
    assert (await _groups_of_machines(client, power))[1] is None
    # löschen: Maschine bleibt, Zuordnung weg
    assert (await client.delete(f"/api/machine-groups/{b['id']}", headers=power)).status_code == 200
    assert await _groups_of_machines(client, power) == {1: None, 2: None, 3: None}
    assert [g["name"] for g in (await client.get("/api/machine-groups", headers=manager)).json()] == ["Prusa Mini"]


async def test_unknown_machine_leaves_no_group(client, data, power):
    r = await client.post("/api/machine-groups", headers=power, json={"name": "X", "machine_ids": [1, 99]})
    assert r.status_code == 404
    assert (await client.get("/api/machine-groups", headers=power)).json() == []


async def test_roles(client, data, manager):
    assert (await client.post("/api/machine-groups", headers=manager, json={"name": "X"})).status_code == 403
    assert (await client.get("/api/machine-groups")).status_code == 401
    assert (await client.post("/api/permissions/access", json={})).status_code == 401


async def test_machine_form_sets_group(client, data, power):
    g = (await client.post("/api/machine-groups", headers=power, json={"name": "Mini"})).json()["id"]
    assert (await client.patch("/api/machines/1", headers=power, json={"group_id": g})).json()["group_id"] == g
    assert (await client.patch("/api/machines/1", headers=power, json={"comment": "x"})).json()["group_id"] == g
    assert (await client.patch("/api/machines/1", headers=power, json={"group_id": None})).json()["group_id"] is None
    assert (await client.patch("/api/machines/1", headers=power, json={"group_id": 99})).status_code == 400
    r = await client.post("/api/machines", headers=power, json={"name": "Mini C", "category": "3D", "group_id": g})
    assert r.json()["group_id"] == g


async def test_set_access(client, data, manager, session_factory):
    async def rows():
        async with session_factory() as s:
            return {(p.guest_id, p.machine_id): p.is_blocked for p in (await s.execute(select(Permission))).scalars()}

    async def send(access, guests=(1,)):
        r = await client.post("/api/permissions/access", headers=manager,
                              json={"guest_ids": list(guests), "machine_ids": [1, 2, 3], "access": access, "comment": "Kurs"})
        assert r.status_code == 200, r.text
        return r.json()["changed"]

    assert await send(True) == 2                                     # offene Maschine braucht keinen Eintrag
    assert await rows() == {(1, 1): False, (1, 2): False}
    assert await send(True) == 0                                     # nichts doppelt
    assert await send(True, (1, 2)) == 2                             # nur Beat fehlt noch
    assert await send(False) == 3
    assert await rows() == {(1, 3): True, (2, 1): False, (2, 2): False}   # offene Maschine: gesperrt
    assert await send(True) == 3
    assert (1, 3) not in await rows()                                # Sperre aufgehoben
    async with session_factory() as s:
        logs = (await s.execute(select(ActivityLog).where(ActivityLog.type == LogType.permission_revoked))).scalars().all()
    assert sorted(e.message for e in logs) == ["Berechtigung entzogen: Anna → Mini A — Kurs",
                                               "Berechtigung entzogen: Anna → Mini B — Kurs",
                                               "Zugang gesperrt: Anna → Offen — Kurs"]
    assert all(e.user_id and e.guest_id == 1 and e.machine_id and e.meta["comment"] == "Kurs" for e in logs)
    r = await client.post("/api/permissions/access", headers=manager, json={"guest_ids": [99], "machine_ids": [1], "access": True})
    assert r.status_code == 404


async def test_backup_roundtrip(client, data, power, admin, session_factory):
    await client.post("/api/machine-groups", headers=power, json={"name": "Mini", "machine_ids": [1, 2]})
    exp = (await client.get("/api/backup/export", headers=admin)).json()
    async with session_factory() as s:
        await s.execute(delete(Machine)); await s.execute(delete(MachineGroup)); await s.commit()
    assert (await client.post("/api/backup/import", headers=admin, json=exp)).status_code == 200
    gid = (await client.get("/api/machine-groups", headers=power)).json()[0]["id"]
    by_name = {m["name"]: m["group_id"] for m in (await client.get("/api/machines", headers=power)).json()}
    assert by_name == {"Mini A": gid, "Mini B": gid, "Offen": None}
    # Backup ohne Gruppen (ältere Version) überschreibt die Zuordnung nicht
    exp.pop("machine_groups")
    for m in exp["machines"]:
        m.pop("group_name")
    assert (await client.post("/api/backup/import?overwrite=true", headers=admin, json=exp)).status_code == 200
    by_name = {m["name"]: m["group_id"] for m in (await client.get("/api/machines", headers=power)).json()}
    assert by_name == {"Mini A": gid, "Mini B": gid, "Offen": None}
