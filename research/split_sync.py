"""Versioned release transfer from OPS to one separately stored decoy node."""

import hashlib
import json
import os
import re
import ssl
from contextlib import contextmanager
from pathlib import Path
from time import time
from urllib.parse import urlsplit

import httpx

MAX_MESSAGE = 2 * 1024 * 1024
PAGE_SIZE = 64
PLAN_FIELDS = ("run_id", "version", "variant", "world_version", "world_id", "base_seconds", "documents",
               "allowed_actions", "max_events", "origin", "scene", "publication_required", "fact_schema",
               "entity_graph", "template_grounding")
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS split_pending (slot INTEGER PRIMARY KEY CHECK(slot=1), command TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS split_preparations (op TEXT PRIMARY KEY, command TEXT, committed INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS split_graphs (run TEXT PRIMARY KEY, payload TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS split_runtime_cleanup (run TEXT PRIMARY KEY, plan TEXT NOT NULL,"
    " retire_after INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS split_received (seq INTEGER PRIMARY KEY, event_id TEXT UNIQUE NOT NULL, payload TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS split_cursor (slot INTEGER PRIMARY KEY CHECK(slot=1), seq INTEGER NOT NULL,"
    " stream TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS split_health (slot INTEGER PRIMARY KEY CHECK(slot=1), run TEXT NOT NULL,"
    " checked INTEGER NOT NULL, payload TEXT NOT NULL)",
)


def enabled():
    return bool(os.environ.get("HONEYNET_SPLIT_ENDPOINT"))


def _encode(payload):
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def operation(command):
    return hashlib.sha256(_encode(command).encode()).hexdigest()


def initialize(lab):
    with lab.connect() as db:
        for statement in SCHEMA:
            db.execute(statement)


@contextmanager
def remote():
    endpoint = os.environ["HONEYNET_SPLIT_ENDPOINT"].rstrip("/")
    target = urlsplit(endpoint)
    if (target.scheme != "https" or not target.hostname or target.username or target.password
            or target.path or target.query or target.fragment):
        raise ValueError("Configure a private HTTPS split endpoint")
    tls = Path(os.environ.get("HONEYNET_SPLIT_TLS", "/split-tls"))
    context = ssl.create_default_context(cafile=str(tls / "ca.pem"))
    context.load_cert_chain(tls / "client.pem", tls / "client.key")
    with httpx.Client(base_url=endpoint, verify=context, timeout=5, trust_env=False) as client:
        yield client


def request(method, path, payload=None):
    try:
        timeout = httpx.Timeout(160 if path == "/v1/prepare" else 12, connect=5)
        with remote() as client, client.stream(method, path, json=payload, timeout=timeout) as response:
            response.raise_for_status()
            answer = bytearray()
            for data in response.iter_bytes():
                answer.extend(data)
                if len(answer) > MAX_MESSAGE:
                    raise ValueError("Split reply exceeds its limit")
            return json.loads(answer)
    except (httpx.HTTPError, OSError, ValueError, RecursionError) as exc:
        raise ValueError("Private decoy synchronization unavailable") from exc


def bundle(plan, manifest, graph):
    # All values originate from the already validated DWS plan. Management jobs,
    # review prompts, model config and operator records are outside this projection.
    return {"plan": {name: plan[name] for name in PLAN_FIELDS if name in plan},
            "manifest": manifest, "graph": graph}


def active(db):
    current = db.execute("SELECT value FROM settings WHERE key='active_run'").fetchone()
    return current[0] if current else None


def revision(db):
    return db.execute("SELECT COALESCE(MAX(id),0) FROM release_history").fetchone()[0]


def become_active(db, run):
    if run is None:
        db.execute("DELETE FROM settings WHERE key='active_run'")
    else:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('active_run',?)", (run,))


def dispatch(lab, *, previous, revision_before, action, run, projection=None):
    initialize(lab)
    command = {"previous": previous, "run": run, "action": action,
               "revision_before": revision_before, "projection": projection}
    op = operation(command)
    with lab.connect() as db:
        prior = db.execute("SELECT command FROM split_pending WHERE slot=1").fetchone()
        if prior and json.loads(prior[0]) != command:
            raise ValueError("Previous dual-host release is still awaiting reconciliation")
        if active(db) != previous or revision(db) != revision_before:
            raise ValueError("Release changed during preparation")
        if not prior and action == "activate" and previous == run:
            return
    if not prior:
        ready = request("POST", "/v1/prepare", command)
        if ready != {"op": op, "prepared": True}:
            raise ValueError("Decoy did not confirm release preparation")
        with lab.connect() as db:
            existing = db.execute("SELECT command FROM split_pending WHERE slot=1").fetchone()
            if existing and existing[0] != _encode(command):
                raise ValueError("Another dual-host release is pending")
            if active(db) != previous or revision(db) != revision_before:
                raise ValueError("Release changed during preparation")
            db.execute("INSERT OR IGNORE INTO split_pending VALUES (1,?)", (_encode(command),))
    resume(lab)


def resume(lab):
    with lab.connect(write=False) as db:
        row = db.execute("SELECT command FROM split_pending WHERE slot=1").fetchone()
    if not row:
        return
    command = json.loads(row[0])
    op = operation(command)
    try:
        reply = request("POST", "/v1/commit/" + op)
    except ValueError:
        projection = command["projection"]
        if projection and projection["manifest"]["new_processes"]:
            request("POST", "/v1/prepare", command)
        raise
    if reply != {"op": op, "active_run": command["run"]}:
        raise ValueError("Decoy release acknowledgement did not match")
    with lab.connect() as db:
        pending = db.execute("SELECT command FROM split_pending WHERE slot=1").fetchone()
        if not pending or pending[0] != row[0]:
            return
        previous, run = command["previous"], command["run"]
        if active(db) != previous or revision(db) != command["revision_before"]:
            raise ValueError("Operations release state changed while awaiting confirmation")
        if command["projection"]:
            manifest = command["projection"]["manifest"]
            db.execute("INSERT OR REPLACE INTO release_manifests VALUES (?,?)", (run, _encode(manifest)))
            db.execute("INSERT INTO release_preparations(run,status) VALUES (?,'prepared')", (run,))
        become_active(db, run)
        db.execute("INSERT INTO release_history(previous_run,next_run,action) VALUES (?,?,?)",
                   (previous, run, command["action"]))
        db.execute("DELETE FROM split_pending WHERE slot=1")


def health(run):
    reply = request("GET", "/v1/release-health/" + run)
    if (not isinstance(reply, dict) or not isinstance(reply.get("failed"), list)
            or not all(failure in ("knowledge_documents", "http_routes", "mysql_catalog",
                                   "isolated_instance", "isolated_http")
                       for failure in reply["failed"])):
        raise ValueError("Invalid decoy health response")
    return reply


def clean_runtimes(_lab):
    request("POST", "/v1/runtime-cleanup")


def remember_health(lab, run, result):
    initialize(lab)
    with lab.connect() as db:
        if active(db) == run:
            db.execute("INSERT OR REPLACE INTO split_health VALUES (1,?,?,?)",
                       (run, int(time()), _encode(result)))
    return result


def cached_health(lab, run):
    with lab.connect(write=False) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='split_health'").fetchone():
            row = db.execute("SELECT checked,payload FROM split_health WHERE run=?", (run,)).fetchone()
            if row and int(time()) - row[0] <= 15:
                return json.loads(row[1])
    return {"status": "awaiting_sync", "active_run": run}


def observation_totals(lab):
    with lab.connect(write=False) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='split_received'").fetchone():
            return {}, 0
        entries = dict(db.execute("SELECT json_extract(payload,'$.entry'), COUNT(*) "
                                  "FROM split_received GROUP BY 1"))
        sessions = db.execute("SELECT COUNT(*) FROM (SELECT 1 FROM split_received "
                              "GROUP BY json_extract(payload,'$.entry'),json_extract(payload,'$.session'))").fetchone()[0]
    return entries, sessions


def canary_totals(lab):
    reported = {"issued": None, "http_response_sent": None, "fake_api_matches": None,
                "mysql_matches": None, "ssh_matches": None}
    with lab.connect(write=False) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='split_received'").fetchone():
            return reported
        rows = db.execute("SELECT json_extract(payload,'$.entry'),json_extract(payload,'$.what.kind'),COUNT(*) "
                          "FROM split_received WHERE json_extract(payload,'$.what.kind') IN "
                          "('canary.delivered','canary.hit') GROUP BY 1,2").fetchall()
    counts = {(entry, kind): count for entry, kind, count in rows}
    return dict(reported, http_response_sent=counts.get(("web", "canary.delivered"), 0),
                fake_api_matches=counts.get(("llm", "canary.hit"), 0),
                mysql_matches=counts.get(("mysql", "canary.hit"), 0), ssh_matches=counts.get(("ssh", "canary.hit"), 0))


def pull_events(lab):
    with lab.connect(write=False) as db:
        row = db.execute("SELECT seq,stream FROM split_cursor WHERE slot=1").fetchone()
    after = row[0] if row else 0
    data = request("GET", f"/v1/events?after={after}")
    if not isinstance(data, dict):
        raise ValueError("Invalid decoy event batch")
    stream, events, last = data.get("stream"), data.get("events"), after
    if (not isinstance(stream, str) or not re.fullmatch("[a-f0-9]{32}", stream)
            or not isinstance(events, list) or len(events) > PAGE_SIZE):
        raise ValueError("Invalid decoy event batch")
    from audit.export_queue import ENTRIES, ULID

    with lab.connect() as db:
        bound = db.execute("SELECT stream FROM split_cursor WHERE slot=1").fetchone()
        if bound and bound[0] != stream:
            raise ValueError("Decoy event stream changed")
        for event in events:
            if not isinstance(event, dict):
                raise ValueError("Invalid decoy event")
            seq, payload = event.get("seq"), event.get("payload")
            event_id = payload.get("event_id") if isinstance(payload, dict) else None
            entry = payload.get("entry") if isinstance(payload, dict) else None
            if (type(seq) is not int or seq <= last or not isinstance(payload, dict)
                    or seq > 2**63 - 1 or not isinstance(event_id, str) or not ULID.fullmatch(event_id)
                    or not isinstance(entry, str) or entry not in ENTRIES or payload.get("schema_version") != 1
                    or not isinstance(payload.get("what"), dict) or len(_encode(payload).encode()) > 8192):
                raise ValueError("Invalid decoy event")
            existing = db.execute("SELECT event_id FROM split_received WHERE seq=?", (seq,)).fetchone()
            if existing and existing[0] != event_id:
                raise ValueError("Decoy event cursor collision")
            db.execute("INSERT OR IGNORE INTO split_received VALUES (?,?,?)",
                       (seq, event_id, _encode(payload)))
            last = seq
        db.execute("INSERT INTO split_cursor VALUES (1,?,?) ON CONFLICT(slot) DO UPDATE "
                   "SET seq=MAX(split_cursor.seq,excluded.seq)", (last, stream))
    return len(events)
