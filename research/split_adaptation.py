"""Transfer bounded observations and validated session artifacts between the two roles."""

import json
import re
from time import time

from audit.export_queue import ULID
from research import model_input, protocol_decoys, split_sync, split_world, worker
from research.artifacts import live_policy
from research.generation import validate_scene

BATCH = 12
WEB_ID = re.compile("[a-f0-9]{32}")
PROTOCOL_ID = re.compile("[a-f0-9]{64}")
ACTIVITIES = set(model_input.INTENTS.values()) | set(model_input.BUSINESS_READS.values()) | {
    "component_lookup", "service_access", "unknown", "truncated",
}


def initialize(db):
    db.execute("CREATE TABLE IF NOT EXISTS split_web_jobs (run TEXT, session TEXT, job TEXT NOT NULL,"
               " PRIMARY KEY(run,session))")
    db.execute("CREATE TABLE IF NOT EXISTS split_imported_jobs (job TEXT PRIMARY KEY,"
               " revision INTEGER NOT NULL, prior_decision INTEGER NOT NULL)")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS split_adaptation_event ON events(run,"
               " json_extract(payload,'$.event_id')) WHERE json_extract(payload,'$.split_observation') IS NOT NULL")


def offer(lab):
    """Read durable pending queues. The OPS acknowledgement owns deletion."""
    now = int(time())
    with lab.connect() as db:
        initialize(db)
        web = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='adaptation_jobs'").fetchone():
            for run, session, revision, job in db.execute(
                "SELECT a.run,a.session,a.revision,s.job FROM adaptation_jobs a JOIN split_web_jobs s "
                "ON s.run=a.run AND s.session=a.session ORDER BY a.rowid LIMIT ?", (BATCH,),
            ).fetchall():
                plan = lab._plan(db, run)
                rows = db.execute("SELECT payload FROM events WHERE run=? AND json_extract(payload,'$.session')=? "
                                  "ORDER BY id DESC LIMIT 30", (run, session)).fetchall()
                events = [model_input.model_event(json.loads(row[0]), plan) for row in reversed(rows)]
                web.append(dict(job=job, run=run, session=session, revision=revision, events=events))
        protocols = [
            dict(key=key, entry=entry, history=json.loads(history), expires=expires,
                 revision=revision, world_version=split_world.authority_version(version) if version else None,
                 local_version=version)
            for key, entry, history, expires, revision, version in db.execute(
                "SELECT key,entry,history,expires,revision,world_version FROM protocol_decoys"
                " WHERE expires>? AND processed<revision ORDER BY rowid LIMIT ?", (now, BATCH),
            ).fetchall()
        ]
    return {"web": web, "protocols": protocols}


def projected_event(event, plan, policy):
    """Allow only vocabulary and references already present in an OPS-approved scene."""
    if not isinstance(event, dict):
        raise ValueError("Invalid split observation")
    event_id, what = event.get("event_id"), event.get("what")
    if (not isinstance(event_id, str) or not ULID.fullmatch(event_id)
            or not isinstance(what, dict)):
        raise ValueError("Invalid split observation")
    scene = policy.get("scene") or plan["scene"]
    member = model_input.scene_reference({k: v for k, v in what.items() if isinstance(v, str)}, scene)
    resources = model_input.ROUTES | {"documents/" + doc["id"] for doc in plan["documents"]}
    kind = model_input._enum(what.get("kind"), model_input.KINDS)
    activity = model_input._enum(what.get("activity"), ACTIVITIES)
    value = {"kind": kind, "resource": member.get("resource") or model_input._enum(what.get("resource"), resources),
             "method": model_input._enum(what.get("method"), {"GET", "POST"}), "activity": activity}
    if "node_id" in member:
        value["node_id"] = member["node_id"]
    component = model_input._enum(what.get("component"), model_input.COMPONENTS, None)
    if activity == "component_lookup" and component:
        value["component"] = component
    return value


def _web_result(lab, db, job):
    identifier, run, session, revision, events = (job[name] for name in ("job", "run", "session", "revision", "events"))
    if (not all(isinstance(key, str) and WEB_ID.fullmatch(key) for key in (identifier, run, session))
            or type(revision) is not int or not 1 <= revision <= 2**31
            or not isinstance(events, list) or len(events) > 30):
        raise ValueError("Invalid split Web job")
    plan = lab._plan(db, run)
    if not lab._graph_version(db, run):
        return None
    policy = live_policy(db, db.execute("SELECT payload FROM policies WHERE run=? AND session=?",
                                        (run, session)).fetchone())
    imported = db.execute("SELECT revision,prior_decision FROM split_imported_jobs WHERE job=?",
                          (identifier,)).fetchone()
    last = db.execute("SELECT id,payload FROM decisions WHERE run=? AND session=? ORDER BY id DESC LIMIT 1",
                      (run, session)).fetchone()
    if imported is None or imported[0] < revision:
        normalized = [(event, projected_event(event, plan, policy)) for event in events]
        if not worker.enqueue_locked(db, run, session):
            return None
        for event, what in normalized:
            payload = dict(event_id=event["event_id"], session=session, entry="web", what=what,
                           split_observation=what, dws_version=plan["world_version"],
                           ts_hlc=f"{plan['base_seconds']}.0000/split", correlation_id=run,
                           node="split", who={}, src={}, world_id=plan["world_id"])
            db.execute("INSERT OR IGNORE INTO events(run,payload) VALUES (?,?)", (run, json.dumps(payload)))
        db.execute("INSERT OR REPLACE INTO split_imported_jobs VALUES (?,?,?)",
                   (identifier, revision, last[0] if last else 0))
        return None
    if imported[0] != revision or db.execute("SELECT 1 FROM adaptation_jobs WHERE run=? AND session=?",
                                              (run, session)).fetchone():
        return None
    audit = json.loads(last[1]) if last and last[0] > imported[1] else {}
    status = audit.get("status", "not_due")
    policy_result = None
    if status == "applied" and policy.get("dws_version") == audit.get("dws_version"):
        expiry = db.execute("SELECT expires FROM generated_releases WHERE world_version=? AND kind='adaptation'"
                            " AND status='active'", (policy["dws_version"],)).fetchone()
        if expiry:
            policy_result = dict(policy, split_expires=expiry[0])
    return dict(job=identifier, run=run, session=session, revision=revision,
                status=status if policy_result or status != "applied" else "not_due", policy=policy_result)


def _protocol_result(db, job):
    key, entry, history, expiry, revision, version = (job[name] for name in
                                                     ("key", "entry", "history", "expires", "revision", "world_version"))
    now = int(time())
    if (not isinstance(key, str) or not PROTOCOL_ID.fullmatch(key)
            or not isinstance(entry, str) or entry not in protocol_decoys.ACTIVITIES
            or type(expiry) is not int or not now < expiry <= now + protocol_decoys.TTL + 30
            or type(revision) is not int or not 1 <= revision <= 2**31
            or version is not None and (type(version) is not int or not 1 <= version <= 2**31)
            or not isinstance(history, list) or not 1 <= len(history) <= 8
            or not all(isinstance(item, str) and item in protocol_decoys.ACTIVITIES[entry] for item in history)):
        raise ValueError("Invalid split protocol job")
    row = db.execute("SELECT expires,revision,processed,payload FROM protocol_decoys WHERE key=?", (key,)).fetchone()
    if row is None or row[0] < expiry:
        db.execute("INSERT OR REPLACE INTO protocol_decoys(key,entry,history,expires,revision,world_version)"
                   " VALUES (?,?,?,?,?,?)", (key, entry, json.dumps(history), expiry, revision, version))
        return None
    if row[0] != expiry:
        return None
    if row[1] < revision:
        db.execute("UPDATE protocol_decoys SET revision=?,history=? WHERE key=?",
                   (revision, json.dumps(history), key))
        return None
    if row[1] != revision or row[2] < revision:
        return None
    release = db.execute("SELECT status,world_version FROM generated_releases WHERE kind='protocol'"
                         " AND subject=? AND revision=? AND expires=?", (key, revision, expiry)).fetchone()
    if release and release[0] == "pending":
        return None
    payload = json.loads(row[3]) if row[3] and release and release[0] == "active" else None
    if payload and payload.get("dws_version") != release[1]:
        payload = None
    if payload and job.get("local_version") is not None:
        payload["base_world_version"] = job["local_version"]
    return dict(key=key, revision=revision, expires=expiry, payload=payload)


def advance(lab):
    batch = split_sync.request("GET", "/v1/adaptation")
    if (not isinstance(batch, dict) or set(batch) != {"web", "protocols"}
            or any(not isinstance(items, list) or len(items) > BATCH for items in batch.values())):
        raise ValueError("Invalid split adaptation batch")
    for kind, handler in (("web", lambda db, job: _web_result(lab, db, job)), ("protocols", _protocol_result)):
        for job in batch[kind]:
            try:
                with lab.connect() as db:
                    initialize(db)
                    result = handler(db, job)
            except (ValueError, KeyError, TypeError):
                continue
            if result:
                split_sync.request("POST", "/v1/adaptation/" + kind, result)


def install_web(lab, result):
    run, session, revision, job = (result[name] for name in ("run", "session", "revision", "job"))
    policy, status = result["policy"], result["status"]
    with lab.connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='split_web_jobs'").fetchone():
            return
        expected = db.execute("SELECT a.revision,s.job FROM adaptation_jobs a JOIN split_web_jobs s "
                              "ON s.run=a.run AND s.session=a.session WHERE a.run=? AND a.session=?",
                              (run, session)).fetchone()
        if expected != (revision, job):
            return
        if policy:
            plan = lab._plan(db, run)
            validate_scene(policy["scene"], plan["documents"], plan.get("entity_graph"),
                           typed_facts=bool(plan.get("fact_schema")))
            if policy["session"] != session:
                raise ValueError("Invalid split policy session")
            db.execute("INSERT INTO policies VALUES (?,?,?,?,?) ON CONFLICT(run,session) DO UPDATE SET "
                       "revision=excluded.revision,observed=excluded.observed,payload=excluded.payload "
                       "WHERE excluded.revision>policies.revision",
                       (run, session, policy["revision"], policy["observed"], json.dumps(policy)))
        db.execute("INSERT INTO decisions(run,session,payload) VALUES (?,?,?)",
                   (run, session, json.dumps({"session": session, "status": status})))
        db.execute("DELETE FROM adaptation_jobs WHERE run=? AND session=?", (run, session))
        db.execute("DELETE FROM split_web_jobs WHERE run=? AND session=?", (run, session))


def install_protocol(lab, result):
    key, revision, expiry, payload = (result[name] for name in ("key", "revision", "expires", "payload"))
    with lab.connect() as db:
        row = db.execute("SELECT entry,processed FROM protocol_decoys WHERE key=? AND revision=? AND expires=?",
                         (key, revision, expiry)).fetchone()
        if not row or row[1] >= revision or expiry <= int(time()):
            return
        if payload and row[0] == "ssh":
            if not PROTOCOL_ID.fullmatch(key):
                raise ValueError("Invalid SSH projection identifier")
            protocol_decoys._publish_ssh(key, expiry, payload)
        db.execute("UPDATE protocol_decoys SET processed=?,payload=COALESCE(?,payload) WHERE key=?",
                   (revision, json.dumps(payload) if payload else None, key))
