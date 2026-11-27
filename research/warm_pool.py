"""Local instance leases and bounded counters for prewarmed projections."""

import base64
import json
import os
import re
import stat
from pathlib import Path
from time import time

from generation.preset_catalog import TITLES
from research.presets import ID, SESSION_MS, _key


SLOTS = ("slot-a", "slot-b")
POOLS = {"http", "mysql"}
READY_WINDOW = 10_000
LEASE_MS = 120_000
QUARANTINE_MS = 8_000
COUNTER_WINDOW = 24 * 60 * 60 * 1000
MAX_COUNTERS = 4096
SCHEMA = tuple(statement.format(pool=pool) for pool in sorted(POOLS) for statement in (
    """CREATE TABLE IF NOT EXISTS warm_{pool}_leases (
        slot TEXT PRIMARY KEY, identifier TEXT NOT NULL UNIQUE, expires_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS warm_{pool}_quarantine (
        slot TEXT PRIMARY KEY, until_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS warm_{pool}_events (
        at_ms INTEGER NOT NULL, action TEXT NOT NULL
    )""",
))


def enabled(pool="http"):
    return os.environ.get(f"HONEYNET_WARM_{pool.upper()}") == "1"


def _now():
    return int(time() * 1000)


def directory(pool):
    default = "/state/warm" if pool == "http" else "/state/warm-mysql"
    return Path(os.environ.get(f"HONEYNET_WARM_{pool.upper()}_STATE", default))


def read_file(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Not a regular worker file")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Worker file exceeds its limit")
    return data


def _ready_slots(db, pool, now):
    path = directory(pool)
    ready = set()
    for slot in SLOTS:
        try:
            value = int(read_file(path / slot / "ready", 24))
            if 0 <= now - value <= READY_WINDOW:
                ready.add(slot)
        except (OSError, ValueError):
            continue
    quarantine = db.execute(f"SELECT slot FROM warm_{pool}_quarantine WHERE until_ms>?", (now,))
    ready.difference_update(slot for slot, in quarantine)
    return ready


def _owner(db, identifier, session, now):
    if not ID.fullmatch(identifier) or not ID.fullmatch(session):
        return None
    return db.execute("SELECT topic,content,world_version,written_ms FROM preset_sessions "
                      "WHERE identifier=? AND entry='web' AND session_key=? AND opened_ms IS NOT NULL "
                      "AND written_ms>?", (identifier, _key(session), now - SESSION_MS)).fetchone()


def count(db, pool, action, now):
    db.execute(f"INSERT INTO warm_{pool}_events VALUES (?,?)", (now, action))
    db.execute(f"DELETE FROM warm_{pool}_events WHERE rowid<=(SELECT MAX(rowid)-? FROM warm_{pool}_events) "
               "OR at_ms<=?", (MAX_COUNTERS, now - COUNTER_WINDOW))


def reserve(db, pool, identifier, now, expires_ms):
    ready = _ready_slots(db, pool, now)
    db.execute(f"DELETE FROM warm_{pool}_leases WHERE expires_ms<=?", (now,))
    existing = db.execute(f"SELECT slot FROM warm_{pool}_leases WHERE identifier=?", (identifier,)).fetchone()
    if existing:
        if existing[0] in ready:
            return existing[0]
        release(db, pool, identifier)
    occupied = {slot for slot, in db.execute(f"SELECT slot FROM warm_{pool}_leases")}
    slot = next((candidate for candidate in SLOTS if candidate in ready - occupied), None)
    if slot is not None:
        db.execute(f"INSERT INTO warm_{pool}_leases VALUES (?,?,?)", (slot, identifier, expires_ms))
        count(db, pool, "assigned", now)
    return slot


def release(db, pool, identifier):
    db.execute(f"DELETE FROM warm_{pool}_leases WHERE identifier=?", (identifier,))


def record_fallback(db, pool, identifier, failed_slot, now):
    if failed_slot in SLOTS and db.execute(
        f"DELETE FROM warm_{pool}_leases WHERE slot=? AND identifier=?", (failed_slot, identifier)
    ).rowcount:
        db.execute(f"INSERT OR REPLACE INTO warm_{pool}_quarantine VALUES (?,?)",
                   (failed_slot, now + QUARANTINE_MS))
        count(db, pool, "backend_failure", now)
    count(db, pool, "fallback", now)


def _body(row):
    topic, content, version, _ = row
    return {"title": TITLES[topic], "content": content, "data": {"world_version": version, "status": "待复核"}}


def grant(lab, identifier, session):
    """Return an authorization grant, or a session-owned fallback when no slot is ready."""
    now = _now()
    with lab.connect() as db:
        row = _owner(db, identifier, session, now)
        if row is None:
            return None
        projection = base64.urlsafe_b64encode(json.dumps(_body(row), ensure_ascii=False,
                                                         separators=(",", ":")).encode()).decode("ascii")
        if len(projection) > 4096:
            return {}
        slot = reserve(db, "http", identifier, now, min(now + LEASE_MS, row[3] + SESSION_MS))
    return {"slot": slot, "projection": projection} if slot else {}


def fallback(lab, identifier, session, failed_slot):
    now = _now()
    with lab.connect() as db:
        row = _owner(db, identifier, session, now)
        if row is None:
            return None
        record_fallback(db, "http", identifier, failed_slot, now)
    return {"title": TITLES[row[0]], "content": row[1]}


def metrics(lab, pool="http"):
    if not enabled(pool):
        return {"enabled": False}
    now = _now()
    with lab.connect(write=False) as db:
        ready = _ready_slots(db, pool, now)
        held = {slot for slot, in db.execute(f"SELECT slot FROM warm_{pool}_leases WHERE expires_ms>?", (now,))}
        counts = dict(db.execute(f"SELECT action,count(*) FROM warm_{pool}_events WHERE at_ms>? GROUP BY action",
                                 (now - COUNTER_WINDOW,)))
    values = {"enabled": True, "capacity": len(SLOTS), "ready": len(ready), "leased": len(held),
              "available": len(ready - held), "assignments": counts.get("assigned", 0),
              "fallbacks": counts.get("fallback", 0), "backend_failures": counts.get("backend_failure", 0)}
    if pool == "mysql":
        values["served"] = counts.get("served", 0)
    return values


def original_request(uri):
    match = re.fullmatch(r"/decoy/([a-f0-9]{32})/preset-service(?:\?.*)?", uri)
    return match[1] if match else None
