"""Offer inert presets bound to one session, with observation-based follow-up."""

import hashlib
import os
import re
import secrets
from time import time

from generation.preset_catalog import CONTEXT_SECONDS, SSH_PATHS, TITLES, render


RETENTION_MS = 24 * 60 * 60 * 1000
SESSION_MS = 30 * 60 * 1000
MAX_SESSIONS = 4096
WEB_TOPICS = {"/api/documents": "logs", "/api/assets": "configuration", "/api/databases": "database"}
SSH_TOPICS = {"inspect_config": "configuration", "inspect_logs": "logs"}
ID = re.compile(r"[a-f0-9]{32}")
SCHEMA = """CREATE TABLE IF NOT EXISTS preset_sessions (
    entry TEXT NOT NULL, session_key TEXT NOT NULL, identifier TEXT UNIQUE,
    topic TEXT NOT NULL, run TEXT, world_id TEXT, world_version INTEGER NOT NULL,
    written_ms INTEGER NOT NULL, offered_ms INTEGER, latency_ms INTEGER,
    opened_ms INTEGER, continued_ms INTEGER, queued_ms INTEGER, queued_revision INTEGER, content TEXT,
    PRIMARY KEY(entry,session_key)
)"""


def enabled():
    return os.environ.get("RESEARCH_PRESET_DECOYS") == "1"


def _now():
    return int(time() * 1000)


def _key(session):
    return hashlib.sha256(session.encode()).hexdigest()


def _has_capacity(db, now):
    db.execute("DELETE FROM preset_sessions WHERE written_ms<=?", (now - RETENTION_MS,))
    return db.execute("SELECT count(*) FROM preset_sessions").fetchone()[0] < MAX_SESSIONS


def _web_subject(world, version, topic):
    view = world.view(version)
    kind = "database" if topic == "database" else "application"
    candidates = sorted((fact for fact in view.all_current_cls("object")
                         if fact.payload["type"] == kind and not fact.payload["data"].get("graph_retired")),
                        key=lambda fact: fact.payload["object_key"])
    for fact in candidates:
        name = fact.payload["data"].get("name") or fact.payload["object_key"]
        if isinstance(name, str) and name.isprintable() and len(name) <= 120:
            return name
    return None


def observe_web(lab, world, session, run, resource, started_ms, *, generate):
    topic = WEB_TOPICS[resource]
    now = _now()
    key = _key(session)
    with lab.connect() as db:
        row = db.execute("SELECT identifier,topic,run,world_id,world_version,written_ms,opened_ms,continued_ms,queued_ms "
                         "FROM preset_sessions WHERE entry='web' AND session_key=?", (key,)).fetchone()
        if row and row[0]:
            identifier, initial, bound_run, world_id, version, seen, opened, continued, queued = row
            if world_id != world.meta["world_id"] or seen <= now - SESSION_MS:
                return None
            if opened is not None and topic != initial:
                if continued is None:
                    db.execute("UPDATE preset_sessions SET continued_ms=? WHERE identifier=?", (now, identifier))
                if generate and not queued and bound_run and run == bound_run:
                    from research.worker import enqueue_locked

                    plan = lab._plan(db, run)
                    if (plan.get("origin") == "ai" and (lab._graph_version(db, run) or plan["world_version"]) == version
                            and enqueue_locked(db, run, session)):
                        policy_revision = db.execute("SELECT COALESCE(MAX(revision),0) FROM policies "
                                                     "WHERE run=? AND session=?", (run, session)).fetchone()[0]
                        db.execute("UPDATE preset_sessions SET queued_ms=?,queued_revision=? WHERE identifier=?",
                                   (now, policy_revision, identifier))
            return f"/decoy/{identifier}/preset"

        meta = world.meta
        if not row:
            if not _has_capacity(db, now):
                return None
            version = meta["world_version"]
            if run:
                plan = lab._plan(db, run)
                if plan["world_id"] != meta["world_id"]:
                    return None
                version = lab._graph_version(db, run) or plan["world_version"]
            db.execute("INSERT INTO preset_sessions(entry,session_key,topic,run,world_id,world_version,written_ms) "
                       "VALUES ('web',?,?,?,?,?,?)", (key, topic, run, meta["world_id"], version, now))
            return None
        identifier, initial, bound_run, world_id, version, seen, *_ = row
        if world_id != meta["world_id"] or bound_run != run or now - seen > CONTEXT_SECONDS * 1000:
            db.execute("DELETE FROM preset_sessions WHERE entry='web' AND session_key=?", (key,))
            return None
        if topic != initial and "database" not in {initial, topic}:
            topic = "configuration"
        subject = _web_subject(world, version, topic)
        if subject is None:
            return None
        identifier = secrets.token_hex(16)
        content = render(topic, subject)
        offered = _now()
        db.execute("UPDATE preset_sessions SET identifier=?,topic=?,content=?,offered_ms=?,latency_ms=? "
                   "WHERE entry='web' AND session_key=?",
                   (identifier, topic, content, offered, max(0, offered - started_ms), key))
    return f"/decoy/{identifier}/preset"


def open_web(lab, identifier, session):
    if not ID.fullmatch(identifier) or not ID.fullmatch(session):
        return None
    now = _now()
    with lab.connect() as db:
        row = db.execute("SELECT topic,content,run,queued_revision FROM preset_sessions WHERE identifier=? "
                         "AND entry='web' AND session_key=? AND written_ms>?",
                         (identifier, _key(session), now - SESSION_MS)).fetchone()
        if row is None:
            return None
        topic, content, run, queued = row
        db.execute("UPDATE preset_sessions SET opened_ms=COALESCE(opened_ms,?) WHERE identifier=?", (now, identifier))
    body = {"title": TITLES[topic], "content": content}
    if queued is not None:
        policy = lab.policy(run, session)
        ids = {node["id"] for node in (policy.get("scene") or {}).get("nodes", [])}
        lead = next((node for node in policy.get("expected_next_nodes", []) if node in ids), None)
        if lead and policy.get("revision", 0) > queued:
            body["links"] = [{"title": "查看后续复核记录", "href": f"/decoy/{run}/scene/{lead}"}]
    return body


def record_ssh(lab, record, *, generate):
    session, stage, topic = (record.get(field) for field in ("session", "stage", "topic"))
    version = record.get("world_version")
    if (not isinstance(session, str) or not re.fullmatch(r"[a-f0-9]{12}", session)
            or not isinstance(stage, str) or not isinstance(topic, str) or topic not in SSH_PATHS
            or type(version) is not int or not 0 < version < 2**63):
        return
    key = _key(session)
    now = _now()
    columns = {"opened": "opened_ms", "continued": "continued_ms"}
    with lab.connect() as db:
        if stage == "offered":
            latency = record.get("latency_ms")
            if type(latency) is not int or not 0 <= latency <= 60_000 or not _has_capacity(db, now):
                return
            db.execute("INSERT OR IGNORE INTO preset_sessions(entry,session_key,topic,world_version,"
                       "written_ms,offered_ms,latency_ms) VALUES ('ssh',?,?,?,?,?,?)",
                       (key, topic, version, now, now, latency))
            return
        if stage not in columns:
            return
        row = db.execute("SELECT topic,world_version,opened_ms,queued_ms FROM preset_sessions "
                         "WHERE entry='ssh' AND session_key=?", (key,)).fetchone()
        if not row or row[:2] != (topic, version) or (stage == "continued" and not row[2]):
            return
        column = columns[stage]
        db.execute(f"UPDATE preset_sessions SET {column}=COALESCE({column},?) WHERE entry='ssh' AND session_key=?",
                   (now, key))
        activity = record.get("activity")
        if (stage == "continued" and generate and not row[3] and isinstance(activity, str)
                and activity in SSH_TOPICS):
            from research.protocol_decoys import observe_locked

            if observe_locked(db, "ssh", session, activity, world_version=version):
                db.execute("UPDATE preset_sessions SET queued_ms=? WHERE entry='ssh' AND session_key=?", (now, key))


def offer_mysql(lab, session, subject, version, started_ms):
    now = _now()
    with lab.connect() as db:
        if not _has_capacity(db, now):
            return False
        db.execute("INSERT OR IGNORE INTO preset_sessions(entry,session_key,topic,world_version,"
                   "written_ms,offered_ms,latency_ms,content) VALUES ('mysql',?,'database',?,?,?,?,?)",
                   (_key(session), version, now, now, max(0, now - started_ms), subject))
    return True


def open_mysql(lab, session):
    with lab.connect() as db:
        db.execute("UPDATE preset_sessions SET opened_ms=COALESCE(opened_ms,?) "
                   "WHERE entry='mysql' AND session_key=?", (_now(), _key(session)))


def continue_mysql(lab, session, activity, *, generate, base_version):
    now = _now()
    key = _key(session)
    with lab.connect() as db:
        row = db.execute("SELECT queued_ms FROM preset_sessions "
                         "WHERE entry='mysql' AND session_key=? AND opened_ms IS NOT NULL "
                         "AND written_ms>?", (key, now - SESSION_MS)).fetchone()
        if row is None:
            return
        (queued,) = row
        db.execute("UPDATE preset_sessions SET continued_ms=COALESCE(continued_ms,?) "
                   "WHERE entry='mysql' AND session_key=?", (now, key))
        if generate and queued is None:
            from research.protocol_decoys import observe_locked

            if observe_locked(db, "mysql", session, activity, world_version=base_version):
                db.execute("UPDATE preset_sessions SET queued_ms=? WHERE entry='mysql' AND session_key=?", (now, key))


def metrics(lab):
    now = _now()
    with lab.connect(write=False) as db:
        rows = db.execute("SELECT entry, count(*), count(opened_ms), count(continued_ms), count(queued_ms), "
                          "ROUND(avg(latency_ms),1) FROM preset_sessions WHERE offered_ms>? GROUP BY entry",
                          (now - RETENTION_MS,)).fetchall()
    return [dict(entry=entry, offered=offered, opened=opened, continued=continued, queued=queued, average_ms=average)
            for entry, offered, opened, continued, queued, average in rows]
