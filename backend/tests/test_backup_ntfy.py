"""Backup/Restore: ntfy-Topics und ihre Verweise (Automationsregeln, Notfall-Alarm)."""
import pytest_asyncio
from sqlalchemy import delete, select

from app.models import AutomationRule, NtfyTopic, SystemSettings


@pytest_asyncio.fixture
async def data(client, power, admin, db):
    """Zwei Topics wie aus der UI (ohne `key`), je eine Regel, Notfall-Alarm auf dem zweiten."""
    ids = []
    for topic, title in (("lab-werkstatt", "Werkstatt"), ("lab-alarm", "Alarm")):
        r = await client.post("/api/ntfy-topics", headers=power, json={"topic": topic, "title": title})
        ids.append(r.json()["id"])
    db.add(SystemSettings(id=1, emergency_ntfy_topic_id=ids[1]))
    db.add_all([AutomationRule(name=f"Regel {i}", action_type="notify", notify_topic_id=tid, notify_message="Hallo")
                for i, tid in enumerate(ids, 1)])
    await db.commit()
    return ids


async def _export(client, admin):
    return (await client.get("/api/backup/export", headers=admin)).json()


async def _import(client, admin, backup, overwrite=False):
    r = await client.post(f"/api/backup/import?overwrite={str(overwrite).lower()}", headers=admin, json=backup)
    assert r.status_code == 200, r.text
    return r.json()["imported"]


async def _wipe(db, *, shift_ids=False):
    """Leere Instanz; mit shift_ids belegt ein fremdes Topic die ersten IDs."""
    for model in (AutomationRule, NtfyTopic, SystemSettings):
        await db.execute(delete(model))
    if shift_ids:
        db.add_all([NtfyTopic(id=i, topic=f"fremd-{i}", title="Fremd") for i in (1, 2)])
    await db.commit()


async def _state(db):
    """(Topics, Topic je Regel, Topic des Notfall-Alarms), aufgelöst auf den Topic-Namen."""
    db.expire_all()
    topics = {t.id: t.topic for t in (await db.execute(select(NtfyTopic))).scalars()}
    rules = {r.name: topics.get(r.notify_topic_id) for r in (await db.execute(select(AutomationRule))).scalars()}
    cfg = await db.get(SystemSettings, 1)
    return sorted(topics.values()), rules, topics.get(cfg.emergency_ntfy_topic_id)


RULES = {"Regel 1": "lab-werkstatt", "Regel 2": "lab-alarm"}


async def test_roundtrip_on_empty_db(client, data, admin, db):
    backup = await _export(client, admin)
    await _wipe(db)
    assert (await _import(client, admin, backup))["ntfy_topics"] == 2
    assert await _state(db) == (["lab-alarm", "lab-werkstatt"], RULES, "lab-alarm")


async def test_roundtrip_on_instance_with_other_ids(client, data, admin, db):
    backup = await _export(client, admin)
    await _wipe(db, shift_ids=True)
    await _import(client, admin, backup)
    topics, rules, emergency = await _state(db)
    assert topics == ["fremd-1", "fremd-2", "lab-alarm", "lab-werkstatt"]
    assert (rules, emergency) == (RULES, "lab-alarm")


async def test_roundtrip_on_existing_db(client, data, admin, db):
    backup = await _export(client, admin)
    # Eine Regel fehlt inzwischen, ein Titel wurde geändert
    await db.execute(delete(AutomationRule).where(AutomationRule.name == "Regel 1"))
    (await db.get(NtfyTopic, data[0])).title = "Umbenannt"
    await db.commit()

    assert (await _import(client, admin, backup))["ntfy_topics"] == 0
    assert await _state(db) == (["lab-alarm", "lab-werkstatt"], RULES, "lab-alarm")
    assert (await db.get(NtfyTopic, data[0])).title == "Umbenannt"

    assert (await _import(client, admin, backup, overwrite=True))["ntfy_topics"] == 0
    assert await _state(db) == (["lab-alarm", "lab-werkstatt"], RULES, "lab-alarm")
    assert (await db.get(NtfyTopic, data[0])).title == "Werkstatt"


async def test_same_topic_with_two_titles_is_kept_and_not_doubled(client, data, admin, db):
    db.add(NtfyTopic(topic="lab-alarm", title="Alarm Leitung"))
    await db.commit()
    backup = await _export(client, admin)
    await _wipe(db)
    for overwrite in (False, False, True):
        await _import(client, admin, backup, overwrite)
        assert sorted(t.title for t in (await db.execute(select(NtfyTopic))).scalars()) == [
            "Alarm", "Alarm Leitung", "Werkstatt"]


async def test_key_match_wins_over_topic(client, data, admin, db):
    """Topic mit altem `key`: wird darüber gefunden, auch wenn ein anderes gleich heisst."""
    (await db.get(NtfyTopic, data[1])).key = "alarm"
    await db.commit()
    backup = await _export(client, admin)
    await _wipe(db)
    db.add(NtfyTopic(id=7, key="alarm", topic="lab-werkstatt", title="Alt"))
    await db.commit()
    await _import(client, admin, backup, overwrite=True)
    assert await _state(db) == (["lab-alarm", "lab-werkstatt"], RULES, "lab-alarm")
    assert (await db.get(NtfyTopic, 7)).topic == "lab-alarm"


def _as_old_format(backup, emergency_id):
    for r in backup["automation_rules"]:
        r.pop("notify_topic", None)
    backup["settings"].pop("emergency_ntfy_topic_ref", None)
    backup["settings"]["emergency_ntfy_topic_id"] = emergency_id
    return backup


async def test_old_backup_resolves_rules_by_key(client, data, admin, db):
    for tid, key in zip(data, ("werkstatt", "alarm")):
        (await db.get(NtfyTopic, tid)).key = key
    await db.commit()
    backup = _as_old_format(await _export(client, admin), data[1])
    await _wipe(db)
    await _import(client, admin, backup)
    assert (await _state(db))[:2] == (["lab-alarm", "lab-werkstatt"], RULES)


async def test_old_backup_without_keys(client, data, admin, db):
    """Ohne `key` ist das Topic der Regel nicht bekannt; der Import läuft trotzdem durch."""
    backup = _as_old_format(await _export(client, admin), data[1])
    # Gleiche Instanz: die ID des Notfall-Topics stimmt noch
    await _import(client, admin, backup)
    assert (await _state(db))[2] == "lab-alarm"
    # Leere Instanz: eine ID ohne Topic wird nicht übernommen
    backup["settings"]["emergency_ntfy_topic_id"] = 99
    await _wipe(db)
    await _import(client, admin, backup)
    topics, rules, _ = await _state(db)
    assert (topics, rules) == (["lab-alarm", "lab-werkstatt"], {"Regel 1": None, "Regel 2": None})
    assert (await db.get(SystemSettings, 1)).emergency_ntfy_topic_id is None


async def test_backup_without_settings_or_topics_leaves_emergency_topic(client, data, admin, db):
    await _import(client, admin, {"version": "3.0"}, overwrite=True)
    assert await _state(db) == (["lab-alarm", "lab-werkstatt"], RULES, "lab-alarm")
