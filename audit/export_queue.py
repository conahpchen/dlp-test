"""Durable, credential-free projection of local honeynet audit events."""

import hashlib
import ipaddress
import json
import logging
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import time

from dws.ids import ulid_now


BATCH_LIMIT = 128
SCHEMA = """CREATE TABLE IF NOT EXISTS kafka_events (
    event_id TEXT PRIMARY KEY, partition_key TEXT NOT NULL, payload TEXT NOT NULL,
    sent_at INTEGER
)"""
PENDING_INDEX = "CREATE INDEX IF NOT EXISTS kafka_events_sent ON kafka_events(sent_at)"
ENTRIES = {"ssh", "web", "mysql", "llm"}
ULID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
IDENTIFIER = re.compile(r"[a-f0-9]{12}|[a-f0-9]{32}|[a-f0-9-]{36}|[0-9A-HJKMNP-TV-Z]{26}")
COMMANDS = {"ls", "cd", "pwd", "cat", "head", "tail", "grep", "find", "echo", "whoami",
            "id", "exit", "scp", "sftp", "curl", "wget"}
WEB_ROUTES = {"/", "/ui", "/api/login", "/api/assets", "/api/announcements", "/api/people",
              "/api/tickets", "/api/dashboard", "/api/applications", "/api/databases",
              "/api/documents", "/api/changes"}


def enabled():
    return bool(os.environ.get("HONEYNET_KAFKA_OUTBOX") or os.environ.get("HONEYNET_SPLIT_OUTBOX"))


def _id(value):
    return value if isinstance(value, str) and IDENTIFIER.fullmatch(value) else None


def _session(value):
    value = value or "unknown"
    if "/" in value and re.fullmatch(r"[a-f0-9]{12}", value.rsplit("/", 1)[1]):
        value = value.rsplit("/", 1)[1]
    return _id(value) or hashlib.sha256(value.encode()).hexdigest()[:32]


def _ip(value):
    try:
        address = ipaddress.ip_interface(value).ip
    except ValueError:
        return "unknown"
    return str(ipaddress.ip_network(f"{address}/{24 if address.version == 4 else 48}", strict=False))


def _label(value, limit=64):
    return value if isinstance(value, str) and len(value) <= limit and re.fullmatch(r"[A-Za-z0-9_.-]+", value) else None


def _project(event):
    entry, event_id = event["entry"], event["event_id"]
    kind = event["what"]["kind"]
    if entry not in ENTRIES or not ULID.fullmatch(event_id) or not _label(kind):
        raise ValueError("Invalid export event")
    source = event["what"]
    what = {"kind": kind}
    for field in ("status", "duration_ms", "n_messages", "policy_revision"):
        if type(value := source.get(field)) is int and 0 <= value <= 2**31:
            what[field] = value
    for field in ("node_id", "service_id", "activity", "outcome", "model"):
        if value := _label(source.get(field)):
            what[field] = value
    if source.get("method") in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
        what["method"] = source["method"]
    if source.get("resource") in WEB_ROUTES:
        what["resource"] = source["resource"]
    if kind == "ssh.command":
        argv = source.get("cmd", "").split(maxsplit=1)
        what["command_verb"] = argv[0] if argv and argv[0] in COMMANDS else "other"
    if kind == "canary.hit":
        if value := _id(source.get("canary_id")):
            what["canary_id"] = value
        if source.get("source_session"):
            what["source_session"] = _session(source["source_session"])
    token_hash = source.get("token_hash")
    if isinstance(token_hash, str) and re.fullmatch(r"[a-f0-9]{64}", token_hash):
        what["canary_id"] = token_hash[:32]
    if source.get("activity_source") == "employee":
        what["activity_source"] = "employee"
    session = (source.get("observation_id") if entry == "llm" else None) or event.get("session")
    dst = event.get("dst", {})
    return {
        "schema_version": 1, "event_id": event_id, "entry": entry,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "ts_hlc": event.get("ts_hlc"), "node": _label(event.get("node")) or entry,
        "dst": {"host": _label(dst.get("host")) or entry, "port": dst.get("port", 0)},
        "session": _session(session), "src": {"ip": _ip(event.get("src", {}).get("ip") or "unknown")},
        "what": what, "dws_version": event.get("dws_version"),
        "world_id": _id(event.get("world_id")), "correlation_id": _id(event.get("correlation_id")),
        "evidence_ref": f"audit://{entry}/{event_id}",
    }


@contextmanager
def connect(path, timeout=.25):
    with closing(sqlite3.connect(path, timeout=timeout)) as db, db:
        db.execute(SCHEMA)
        db.execute(PENDING_INDEX)
        yield db


@contextmanager
def split_connect(path):
    with closing(sqlite3.connect(path, timeout=.25)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS split_outbox "
                   "(seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL, payload TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS split_outbox_stream "
                   "(slot INTEGER PRIMARY KEY CHECK(slot=1), identifier TEXT NOT NULL)")
        if db.execute("SELECT 1 FROM split_outbox_stream WHERE slot=1").fetchone() is None:
            db.execute("INSERT OR IGNORE INTO split_outbox_stream VALUES (1,lower(hex(randomblob(16))))")
        yield db


def enqueue(event):
    payload = _project(event)
    serialized = json.dumps(payload, ensure_ascii=False)
    try:
        if path := os.environ.get("HONEYNET_SPLIT_OUTBOX"):
            with split_connect(Path(path)) as db:
                db.execute("INSERT OR IGNORE INTO split_outbox(event_id,payload) VALUES (?,?)",
                           (payload["event_id"], serialized))
    finally:
        if path := os.environ.get("HONEYNET_KAFKA_OUTBOX"):
            with connect(Path(path)) as db:
                db.execute("INSERT OR IGNORE INTO kafka_events(event_id,partition_key,payload) VALUES (?,?,?)",
                           (payload["event_id"], payload["session"], serialized))


def capture(event):
    if enabled():
        try:
            enqueue(event)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            logging.getLogger(__name__).warning("Local export queue could not store one audit event")


def observation(entry, kind, session, *, peer="unknown", dst=None, version=None,
                world_id=None, correlation_id=None, **details):
    if enabled():
        seconds = int(time())
        capture({"event_id": ulid_now(), "ts_hlc": f"{seconds}.0000/{entry}", "entry": entry,
                 "node": entry, "session": session, "src": {"ip": peer}, "dst": dst or {},
                 "dws_version": version, "world_id": world_id, "correlation_id": correlation_id,
                 "what": {"kind": kind, **details}})
