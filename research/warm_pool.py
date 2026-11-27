"""Local HTTP instance leases, scoped to the Web session owning a preset."""

import base64
import json
import os
import re
from pathlib import Path
from time import time

from generation.preset_catalog import TITLES
from research.presets import ID, SESSION_MS, _key


SLOTS = ("slot-a", "slot-b")
READY_WINDOW = 10_000
LEASE_MS = 120_000
QUARANTINE_MS = 8_000
COUNTER_WINDOW = 24 * 60 * 60 * 1000
MAX_COUNTERS = 4096
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS warm_http_leases (
        slot TEXT PRIMARY KEY, identifier TEXT NOT NULL UNIQUE, expires_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS warm_http_quarantine (
        slot TEXT PRIMARY KEY, until_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS warm_http_events (
        at_ms INTEGER NOT NULL, action TEXT NOT NULL
    )""",
)


def enabled():
    return os.environ.get("HONEYNET_WARM_HTTP") == "1"


def _now():
    return int(time() * 1000)


def _ready_slots(now):
    path = Path(os.environ.get("HONEYNET_WARM_HTTP_STATE", "/state/warm"))
    ready = set()
    for slot in SLOTS:
        try:
            stamp = path / slot / "ready"
            if 0 <= now - int(stamp.read_text(encoding="ascii")) <= READY_WINDOW:
                ready.add(slot)
        except (OSError, ValueError):
            continue
    return ready


def _owner(db, identifier, session, now):
    if not ID.fullmatch(identifier) or not ID.fullmatch(session):
        return None
    return db.execute("SELECT topic,content,world_version,written_ms FROM preset_sessions "
                      "WHERE identifier=? AND entry='web' AND session_key=? AND opened_ms IS NOT NULL "
                      "AND written_ms>?", (identifier, _key(session), now - SESSION_MS)).fetchone()


def _count(db, action, now):
    db.execute("INSERT INTO warm_http_events VALUES (?,?)", (now, action))
    db.execute("DELETE FROM warm_http_events WHERE rowid<=(SELECT MAX(rowid)-? FROM warm_http_events) "
               "OR at_ms<=?", (MAX_COUNTERS, now - COUNTER_WINDOW))


def _body(row):
    topic, content, version, _ = row
    return {"title": TITLES[topic], "content": content, "data": {"world_version": version, "status": "待复核"}}


def grant(lab, identifier, session):
    """Return an authorization grant, or a session-owned fallback when no slot is ready."""
    now = _now()
    ready = _ready_slots(now)
    with lab.connect() as db:
        row = _owner(db, identifier, session, now)
        if row is None:
            return None
        projection = base64.urlsafe_b64encode(json.dumps(_body(row), ensure_ascii=False,
                                                         separators=(",", ":")).encode()).decode("ascii")
        if len(projection) > 4096:
            return {}
        quarantine = db.execute("SELECT slot FROM warm_http_quarantine WHERE until_ms>?", (now,))
        ready.difference_update(slot for slot, in quarantine)
        db.execute("DELETE FROM warm_http_leases WHERE expires_ms<=?", (now,))
        existing = db.execute("SELECT slot FROM warm_http_leases WHERE identifier=?", (identifier,)).fetchone()
        if existing:
            if existing[0] in ready:
                return {"slot": existing[0], "projection": projection}
            db.execute("DELETE FROM warm_http_leases WHERE identifier=?", (identifier,))
        occupied = {slot for slot, in db.execute("SELECT slot FROM warm_http_leases")}
        slot = next((candidate for candidate in SLOTS if candidate in ready - occupied), None)
        if slot is None:
            return {}
        db.execute("INSERT INTO warm_http_leases VALUES (?,?,?)",
                   (slot, identifier, min(now + LEASE_MS, row[3] + SESSION_MS)))
        _count(db, "assigned", now)
    return {"slot": slot, "projection": projection}


def fallback(lab, identifier, session, failed_slot):
    now = _now()
    with lab.connect() as db:
        row = _owner(db, identifier, session, now)
        if row is None:
            return None
        if failed_slot in SLOTS and db.execute(
            "DELETE FROM warm_http_leases WHERE slot=? AND identifier=?", (failed_slot, identifier)
        ).rowcount:
            db.execute("INSERT OR REPLACE INTO warm_http_quarantine VALUES (?,?)",
                       (failed_slot, now + QUARANTINE_MS))
            _count(db, "backend_failure", now)
        _count(db, "fallback", now)
    return {"title": TITLES[row[0]], "content": row[1]}


def metrics(lab):
    if not enabled():
        return {"enabled": False}
    now = _now()
    ready = _ready_slots(now)
    with lab.connect(write=False) as db:
        quarantine = db.execute("SELECT slot FROM warm_http_quarantine WHERE until_ms>?", (now,))
        ready.difference_update(slot for slot, in quarantine)
        held = {slot for slot, in db.execute("SELECT slot FROM warm_http_leases WHERE expires_ms>?", (now,))}
        counts = dict(db.execute("SELECT action,count(*) FROM warm_http_events WHERE at_ms>? GROUP BY action",
                                 (now - COUNTER_WINDOW,)))
    return {"enabled": True, "capacity": len(SLOTS), "ready": len(ready), "leased": len(held),
            "available": len(ready - held), "assignments": counts.get("assigned", 0),
            "fallbacks": counts.get("fallback", 0), "backend_failures": counts.get("backend_failure", 0)}


def original_request(uri):
    match = re.fullmatch(r"/decoy/([a-f0-9]{32})/preset-service(?:\?.*)?", uri)
    return match[1] if match else None
