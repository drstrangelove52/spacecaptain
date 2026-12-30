"""
Stecker-Überwachung
===================
Vergleicht den echten Schaltzustand jedes zugewiesenen Steckers mit dem Zustand, den SpaceCaptain
zuletzt selbst geschaltet hat (`plug.commands`). Abweichung = extern geschaltet (Taste am Gehäuse,
Hersteller-App, anderes System) → Logeintrag ohne Person. Es wird nur gemeldet, nie zurückgeschaltet.

Überwacht werden alle Maschinen mit Stecker (auch gesperrte und in Wartung) inkl. Sekundär-Stecker.
Soll-Zustand und Ausfall stehen in `plug_states`, damit ein Neustart nichts verschluckt.
"""
import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Optional

from sqlalchemy import select

from app.models import LogType, Machine, MachinePlug, Plug, PlugState, SessionEndedBy
from app.services import logger as log_svc
from app.services import plug as plug_svc
from app.services.session import EXTERNAL_SOURCE, end_session, start_manager_session

log = logging.getLogger(__name__)

UNREACHABLE_AFTER = 3     # so viele Abfragen in Folge ohne Antwort → «nicht erreichbar»
COMMAND_GRACE_SEC = 5.0   # kurz nach einem eigenen Schaltbefehl nicht auswerten (Session-Start läuft evtl. noch)


@dataclass
class _State:
    expected: Optional[bool] = None   # Soll-Zustand (None = unbekannt → nächste Abfrage übernehmen)
    offline:  bool = False            # Ausfall bereits gemeldet
    observed: Optional[bool] = None   # letzter gelesener Zustand (nur Arbeitsspeicher)
    misses:   int = 0
    last_poll: Optional[float] = None
    command_seq: int = 0
    saved: tuple = (None, False)


@dataclass
class _Target:
    device: SimpleNamespace
    interval: int
    uses: list = field(default_factory=list)   # [(machine_id, ist_primär, stecker_name)]


async def _load_targets(db) -> dict[str, _Target]:
    """Alle Stecker, die einer Maschine zugewiesen sind, nach IP."""
    targets: dict[str, _Target] = {}

    def add(m: Machine, ptype, ip: str, token, primary: bool, name: Optional[str]):
        interval = m.plug_poll_interval_sec or 60
        t = targets.get(ip)
        if t is None:
            device = SimpleNamespace(plug_type=getattr(ptype, "value", ptype), plug_ip=ip, plug_token=token)
            t = targets[ip] = _Target(device, interval)
        t.interval = min(t.interval, interval)
        if m.id not in {u[0] for u in t.uses}:
            t.uses.append((m.id, primary, name))

    machines = {m.id: m for m in (await db.execute(select(Machine))).scalars().all()}
    for m in machines.values():
        if m.plug_type != "none" and m.plug_ip:
            add(m, m.plug_type, m.plug_ip, m.plug_token, True, None)
    rows = await db.execute(
        select(MachinePlug.machine_id, Plug).join(Plug, MachinePlug.plug_id == Plug.id)
        .where(MachinePlug.sort_order > 0)
    )
    for machine_id, p in rows.all():
        if machine_id in machines and p.plug_type != "none" and p.plug_ip:
            add(machines[machine_id], p.plug_type, p.plug_ip, p.plug_token, False, p.name)
    return targets


class PlugMonitor:
    def __init__(self):
        self.states: dict[str, _State] = {}
        self._loaded = False

    async def _load(self, db) -> None:
        for r in (await db.execute(select(PlugState))).scalars().all():
            self.states[r.ip] = _State(expected=r.expected_on, offline=bool(r.offline),
                                       saved=(r.expected_on, bool(r.offline)))
        self._loaded = True

    async def _save(self, db, targets) -> None:
        """Schreibt geänderte Zustände; nicht mehr zugewiesene Stecker werden vergessen."""
        for ip in [ip for ip in self.states if ip not in targets]:
            del self.states[ip]
            row = await db.get(PlugState, ip)
            if row:
                await db.delete(row)
        for ip, st in self.states.items():
            if st.saved == (st.expected, st.offline):
                continue
            row = await db.get(PlugState, ip)
            if not row:
                row = PlugState(ip=ip)
                db.add(row)
            row.expected_on, row.offline = st.expected, st.offline
            st.saved = (st.expected, st.offline)
        await db.commit()

    def _apply_commands(self) -> None:
        for ip, st in self.states.items():
            cmd = plug_svc.commands.get(ip)
            if cmd and not cmd.in_flight and cmd.seq != st.command_seq:
                st.command_seq = cmd.seq
                st.expected = cmd.on

    async def tick(self, db) -> None:
        """Ein Durchlauf: fällige Stecker abfragen, Abweichungen und Ausfälle melden."""
        if not self._loaded:
            await self._load(db)
        targets = await _load_targets(db)
        await db.commit()   # Lese-Transaktion beenden, sonst sieht MariaDB nach dem Abfragen alte Session-Daten
        for ip in targets:
            if ip not in self.states:
                # Neu zugewiesen: Ist-Zustand übernehmen, alte Schaltbefehle an dieser IP nicht nachträglich werten
                cmd = plug_svc.commands.get(ip)
                self.states[ip] = _State(command_seq=cmd.seq if cmd else 0)
        self._apply_commands()

        now = time.monotonic()
        due = [ip for ip, t in targets.items()
               if self.states[ip].last_poll is None or now - self.states[ip].last_poll >= t.interval]
        results = await asyncio.gather(*(plug_svc.get_plug_status(targets[ip].device) for ip in due))
        self._apply_commands()

        for ip, status in zip(due, results):
            cmd = plug_svc.commands.get(ip)
            if cmd and (cmd.in_flight or cmd.at > now - COMMAND_GRACE_SEC):
                continue   # eben selbst geschaltet: Messung nicht aussagekräftig, nächster Durchlauf
            self.states[ip].last_poll = now
            try:
                await self._evaluate(db, targets[ip], self.states[ip], status)
            except Exception as e:
                await db.rollback()
                log.error(f"Stecker-Überwachung {ip}: {e}")
        await self._save(db, targets)

    async def _machine(self, db, machine_id: int) -> Optional[Machine]:
        await db.commit()
        return (await db.execute(
            select(Machine).where(Machine.id == machine_id).execution_options(populate_existing=True)
        )).scalar_one_or_none()

    async def _log(self, db, target: _Target, type_: LogType, text: str, **meta) -> None:
        """Ein Eintrag je Maschine, an der der Stecker hängt."""
        for machine_id, _, plug_name in target.uses:
            m = await self._machine(db, machine_id)
            if m:
                suffix = f" (Stecker {plug_name})" if plug_name else ""
                await log_svc.log(db, type_, f"{text}: {m.name}{suffix}", machine_id=m.id,
                                  meta={"plug_ip": target.device.plug_ip, **meta})

    async def _evaluate(self, db, target: _Target, st: _State, status: dict) -> None:
        on = status.get("on")
        if on is None:
            st.misses += 1
            if st.misses >= UNREACHABLE_AFTER and not st.offline:
                st.offline = True
                await self._log(db, target, LogType.plug_unreachable, "Stecker nicht erreichbar")
            return

        on = bool(on)
        after_outage = st.offline or st.misses > 0
        was_offline, st.offline, st.misses = st.offline, False, 0
        first = st.observed is None
        changed = not first and st.observed != on
        external = st.expected is not None and st.expected != on
        st.observed = st.expected = on

        if was_offline:
            await self._log(db, target, LogType.plug_reachable, "Stecker wieder erreichbar")

        if external and first:
            # Neustart kurz nach einem eigenen Schaltbefehl: der gespeicherte Soll-Zustand kann veraltet sein.
            # Passt die gespeicherte Session zum Stecker, war es kein externer Eingriff.
            for machine_id, primary, _ in target.uses:
                m = await self._machine(db, machine_id) if primary else None
                if m and (m.session_started_at is not None) == on:
                    external = False
        if external:
            word = "eingeschaltet" if on else "ausgeschaltet"
            text = f"Extern {word}" + (" (nach Verbindungsausfall)" if after_outage else "")
            await self._log(db, target, LogType.plug_external_on if on else LogType.plug_external_off,
                            text, after_outage=after_outage)
        if not (external or changed):
            return

        # Sessions nachführen — nur der Primär-Stecker steht für die Maschine
        for machine_id, primary, _ in target.uses:
            m = await self._machine(db, machine_id) if primary else None
            if not m:
                continue
            if on and not m.session_started_at and m.status == "online":
                await start_manager_session(db, m, user_id=None,
                                            source=EXTERNAL_SOURCE if external else "automation")
                await log_svc.log(db, LogType.session_started,
                                  f"Session gestartet ({'extern eingeschaltet' if external else 'Polling'}): {m.name}",
                                  machine_id=m.id)
            elif not on and m.session_started_at:
                await end_session(db, m, ended_by=SessionEndedBy.system)


async def plug_watcher(app):
    """Hintergrund-Task: prüft alle 10s, welche Stecker gemäss plug_poll_interval_sec fällig sind."""
    from app.database import AsyncSessionLocal
    monitor = PlugMonitor()
    while True:
        await asyncio.sleep(10)
        try:
            async with AsyncSessionLocal() as db:
                await monitor.tick(db)
        except Exception as e:
            log.error(f"Plug-Watcher Fehler: {e}")
