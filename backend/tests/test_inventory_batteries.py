"""Akkus im Inventar: optionaler Platz, Löschschutz, Suche, Gäste-Ansicht, Backup."""
from sqlalchemy import delete, select

from app.models import Battery, Guest, MachineLocation
from app.models_inventory import InvFurniture, InvItem
from app.routers.guest_auth import create_guest_token


async def _setup(client, power):
    """Bereich WER mit einem Regal (2 Ebenen); gibt (Möbel, Position-ID von WER-M01-E02) zurück."""
    a = (await client.post("/api/inventory/areas", headers=power, json={"name": "Werkstatt", "code": "WER"})).json()
    f = (await client.post("/api/inventory/furniture", headers=power,
                           json={"area_id": a["id"], "kind": "regal", "name": "Ladestation", "levels": 2})).json()
    return a, f, await _pos(client, power, "WER-M01-E02")


async def _pos(client, power, level_code):
    for a in (await client.get("/api/inventory/tree", headers=power)).json():
        for f in a["furniture"]:
            for lv in f["levels"]:
                if lv["code"] == level_code:
                    return lv["positions"][0]["id"]
    raise AssertionError(level_code)


async def test_place_is_optional_and_can_be_set_moved_and_removed(client, enabled, power, manager):
    _, _, pid = await _setup(client, power)
    b = (await client.post("/api/batteries", headers=power, json={"name": "A-1"})).json()
    assert b["position_id"] is None and b["position"] is None
    r = await client.patch(f"/api/batteries/{b['id']}", headers=power, json={"position_id": pid})
    assert r.json()["position"]["code"] == "WER-M01-E02"
    # andere Felder ändern lässt den Platz stehen
    r = await client.patch(f"/api/batteries/{b['id']}", headers=power, json={"status": "defekt"})
    assert r.json()["position_id"] == pid
    assert (await client.get("/api/batteries", headers=manager)).json()[0]["position"]["path"].startswith("Werkstatt")
    r = await client.patch(f"/api/batteries/{b['id']}", headers=power, json={"position_id": None})
    assert r.json()["position"] is None
    assert (await client.patch(f"/api/batteries/{b['id']}", headers=power, json={"position_id": 9999})).status_code == 404
    assert (await client.post("/api/batteries", headers=power, json={"position_id": 9999})).status_code == 404
    assert (await client.patch(f"/api/batteries/{b['id']}", headers=manager, json={"position_id": pid})).status_code == 403


async def test_batteries_work_without_inventory_module(client, power):
    b = (await client.post("/api/batteries", headers=power, json={"manufacturer": "Hilti", "model": "B 22"})).json()
    assert b["position"] is None
    assert len((await client.get("/api/batteries", headers=power)).json()) == 1


async def test_log_label_without_name(client, enabled, power, admin):
    await client.post("/api/batteries", headers=power, json={"model": "B 22-55"})
    data = (await client.get("/api/backup/export", headers=admin)).json()
    msgs = [l["message"] for l in data["activity_log"]]
    assert "Akku B 22-55 hinzugefügt" in msgs                    # früher «None B 22-55»


async def test_tree_counts_and_delete_protection(client, enabled, power):
    area, f, pid = await _setup(client, power)
    b = (await client.post("/api/batteries", headers=power, json={"name": "A-1", "position_id": pid})).json()
    t = [x for x in (await client.get("/api/inventory/tree", headers=power)).json() if x["code"] == "WER"][0]
    furn = [x for x in t["furniture"] if x["number"] == 1][0]
    lvl = [x for x in furn["levels"] if x["number"] == 2][0]
    assert (t["battery_count"], furn["battery_count"], lvl["battery_count"]) == (1, 1, 1)
    assert lvl["positions"][0]["battery_count"] == 1 and t["item_count"] == 0

    r = await client.delete(f"/api/inventory/levels/{lvl['id']}", headers=power)
    assert r.status_code == 409 and "1 Akkus" in r.json()["detail"]
    await client.post("/api/inventory/items", headers=power, json={"name": "Zange", "code": "WER-M01"})
    r = await client.delete(f"/api/inventory/furniture/{f['id']}", headers=power)
    assert r.status_code == 409 and "1 Werkzeuge und 1 Akkus" in r.json()["detail"]
    await client.patch(f"/api/batteries/{b['id']}", headers=power, json={"position_id": None})
    assert (await client.delete(f"/api/inventory/levels/{lvl['id']}", headers=power)).status_code == 200


async def test_area_with_battery_cannot_be_deleted(client, enabled, power):
    a = (await client.post("/api/inventory/areas", headers=power, json={"name": "Lager", "code": "LAG"})).json()
    b = (await client.post("/api/batteries", headers=power,
                           json={"name": "A-1", "position_id": await _pos(client, power, "LAG-M00")})).json()
    r = await client.delete(f"/api/locations/{a['id']}", headers=power)
    assert r.status_code == 409 and "Akkus" in r.json()["detail"]
    await client.delete(f"/api/batteries/{b['id']}", headers=power)
    assert (await client.delete(f"/api/locations/{a['id']}", headers=power)).status_code == 200


async def test_search_for_lab_managers_but_not_for_guests(client, enabled, power, manager, session_factory):
    _, _, pid = await _setup(client, power)
    await client.post("/api/batteries", headers=power,
                      json={"name": "A-1", "manufacturer": "Hilti", "model": "B 22", "position_id": pid})
    await client.post("/api/batteries", headers=power, json={"name": "A-2", "manufacturer": "Hilti", "status": "ausgemustert"})
    hits = [h for h in (await client.get("/api/inventory/search?q=hilti", headers=manager)).json() if h["type"] == "battery"]
    assert [(h["name"], h["code"]) for h in hits] == [("A-1", "WER-M01-E02")]
    async with session_factory() as s:
        g = Guest(name="Gast", username="gast", password_hash="x", is_active=True)
        s.add(g)
        await s.commit()
        head = {"Authorization": f"Bearer {create_guest_token(g.id)}"}
    r = await client.get("/api/inventory-public/search?q=hilti", headers=head)
    assert r.status_code == 200 and r.json() == []


async def test_backup_keeps_place_on_fresh_instance(client, enabled, power, admin, db):
    _, _, pid = await _setup(client, power)
    await client.post("/api/batteries", headers=power, json={"name": "A-1", "position_id": pid})
    data = (await client.get("/api/backup/export", headers=admin)).json()
    assert data["batteries"][0]["place"] == {"area": "Werkstatt", "furniture": 1, "level": 2, "position": 0}
    for model in (Battery, InvItem):
        await db.execute(delete(model))
    for f in (await db.execute(select(InvFurniture))).scalars().all():
        await db.delete(f)
    await db.commit()
    r = await client.post("/api/backup/import", headers=admin, json=data)
    assert r.status_code == 200, r.text
    back = (await client.get("/api/batteries", headers=power)).json()
    assert [b["position"]["code"] for b in back] == ["WER-M01-E02"]


async def test_backup_identical_batteries_are_all_restored_and_not_doubled(client, enabled, power, admin, db):
    for _ in range(3):
        await client.post("/api/batteries", headers=power, json={"manufacturer": "Hilti", "model": "B 22"})
    data = (await client.get("/api/backup/export", headers=admin)).json()
    await client.post("/api/backup/import", headers=admin, json=data)
    assert len((await client.get("/api/batteries", headers=power)).json()) == 3
    await db.execute(delete(Battery))
    await db.commit()
    await client.post("/api/backup/import", headers=admin, json=data)
    assert len((await client.get("/api/batteries", headers=power)).json()) == 3


async def test_old_backup_without_place_leaves_current_place(client, enabled, power, admin):
    _, _, pid = await _setup(client, power)
    await client.post("/api/batteries", headers=power, json={"name": "A-1", "position_id": pid})
    data = (await client.get("/api/backup/export", headers=admin)).json()
    data["batteries"][0].pop("place")
    r = await client.post("/api/backup/import?overwrite=true", headers=admin, json=data)
    assert r.status_code == 200, r.text
    assert (await client.get("/api/batteries", headers=power)).json()[0]["position"]["code"] == "WER-M01-E02"


async def test_mcp_list_contains_place(client, enabled, power, session_factory):
    from app.models import SystemSettings
    _, _, pid = await _setup(client, power)
    await client.post("/api/batteries", headers=power, json={"name": "A-1", "position_id": pid})
    await client.post("/api/batteries", headers=power, json={"name": "A-2"})
    async with session_factory() as s:
        st = await s.get(SystemSettings, 1)
        st.mcp_enabled, st.mcp_api_token = True, "test-key"
        await s.commit()
    r = await client.get("/api/mcp/batteries", headers={"X-MCP-Key": "test-key"})
    assert r.status_code == 200, r.text
    assert {b["name"]: b["place_code"] for b in r.json()} == {"A-1": "WER-M01-E02", "A-2": None}
