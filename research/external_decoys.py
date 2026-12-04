"""Durable, device-scoped jobs for behavior reported outside the honeynet."""
import asyncio
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
from time import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from research import grounding
from research.model import MODEL_FAILURES, failure_code
from research.model_budget import InferenceUnavailable

WINDOW = 300
LEASE = 960  # Greater than the maximum total timeout enforced by Model.
TTL = 900
DEVICE = r"[a-z][a-z0-9-]{1,47}"
IDENTIFIER = r"[A-Za-z0-9_-]{8,64}"
JOB_ID = r"[a-f0-9]{32}"
CANARY = r"[A-Za-z0-9_-]{32}"
Kind = Literal["file", "http"]
Activity = Literal["config_read", "log_read", "document_read", "service_probe"]

PRESETS = {
    "config_read": ("配置复核记录", "维护窗口前请使用隔离样本检查配置交接是否完整。"),
    "log_read": ("日志归档复核", "本轮归档复核关注采集遗漏和历史记录交接。"),
    "document_read": ("运维资料索引", "本次复核范围包括近期运行记录和轮值交接材料。"),
    "service_probe": ("服务巡检记录", "此处提供当前维护批次的巡检摘要。"),
}


class Behavior(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    event_id: str = Field(pattern=f"^{IDENTIFIER}$")
    session: str = Field(pattern=f"^{IDENTIFIER}$")
    activity: Activity


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    job_id: str = Field(pattern=f"^{JOB_ID}$")
    canary: str = Field(pattern=f"^{CANARY}$")
    kind: Kind
    expires: int = Field(gt=0)
    world_version: int = Field(gt=0)
    title: str = Field(min_length=2, max_length=64)
    body: str = Field(min_length=3, max_length=550)


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    intent: Literal["configuration", "log_review", "documentation", "service_recon", "uncertain"]
    kind: Kind
    entity_id: str | None = None
    related_entity_id: str | None = None
    note: str = Field(max_length=200)


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal["deployed", "failed", "hit"]


class CapacityExceeded(ValueError):
    pass


class EventConflict(ValueError):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS behavior (
  device TEXT NOT NULL, event_id TEXT NOT NULL, session TEXT NOT NULL,
  activity TEXT NOT NULL, received INTEGER NOT NULL, job TEXT,
  PRIMARY KEY (device, event_id)
);
CREATE INDEX IF NOT EXISTS behavior_sessions ON behavior(device, session, received);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, device TEXT NOT NULL, session TEXT NOT NULL, event_id TEXT NOT NULL,
  activities TEXT NOT NULL, kind TEXT NOT NULL, source TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued', created INTEGER NOT NULL,
  expires INTEGER NOT NULL, lease INTEGER NOT NULL DEFAULT 0,
  reason TEXT, manifest TEXT, hit INTEGER
);
CREATE INDEX IF NOT EXISTS job_sessions ON jobs(device, session, created);
"""


class Store:
    def __init__(self, path):
        self.path = Path(path)

    @classmethod
    def configured(cls):
        return cls(os.environ["HONEYNET_EXTERNAL_STATE_FILE"])

    def initialize(self):
        with self.connect(write=True) as db:
            db.executescript(SCHEMA)

    @contextmanager
    def connect(self, *, write=False):
        uri = self.path.resolve().as_uri()
        db = sqlite3.connect(uri + ("?mode=rwc" if write else "?mode=ro"), uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def submit(self, device, event, *, allow_http=False):
        now = int(time())
        with self.connect(write=True) as db:
            previous = db.execute(
                "SELECT session,activity,job FROM behavior WHERE device=? AND event_id=?",
                (device, event.event_id),
            ).fetchone()
            if previous:
                if (previous["session"], previous["activity"]) != (event.session, event.activity):
                    raise EventConflict("Event ID was already used")
                return previous["job"], True
            if db.execute("SELECT COUNT(*) FROM behavior WHERE device=? AND received>?",
                          (device, now - WINDOW)).fetchone()[0] >= 200:
                raise CapacityExceeded("Device observation limit reached")
            recent = db.execute(
                "SELECT activity FROM behavior WHERE device=? AND session=? AND received>? "
                "ORDER BY received DESC,rowid DESC LIMIT 7", (device, event.session, now - WINDOW),
            ).fetchall()
            prior = db.execute(
                "SELECT status,expires FROM jobs WHERE device=? AND session=? AND created>? ORDER BY rowid DESC",
                (device, event.session, now - 2 * TTL),
            ).fetchall()
            activities = [row["activity"] for row in reversed(recent)] + [event.activity]
            job = None
            related = activities.count(event.activity) >= 2 or (
                event.activity == "service_probe" and len(activities) > 1)
            busy = prior and prior[0]["expires"] > now and prior[0]["status"] in ("queued", "generating", "ready")
            if related and len(prior) < 2 and not busy:
                active = db.execute("SELECT COUNT(*) FROM jobs WHERE device=? AND expires>? "
                                    "AND status IN ('queued','generating','ready','deployed')",
                                    (device, now)).fetchone()[0]
                if active >= 16:
                    raise CapacityExceeded("Device deployment limit reached")
                job = secrets.token_hex(16)
                has_http = db.execute(
                    "SELECT 1 FROM jobs WHERE device=? AND kind='http' AND expires>? "
                    "AND status IN ('queued','generating','ready','deployed')", (device, now),
                ).fetchone()
                kind = "http" if allow_http and event.activity == "service_probe" and not has_http else "file"
                source = "preset" if not prior and event.activity in ("config_read", "log_read") else "model"
                db.execute("INSERT INTO jobs(id,device,session,event_id,activities,kind,source,created,expires) "
                           "VALUES (?,?,?,?,?,?,?,?,?)", (job, device, event.session, event.event_id,
                                                          json.dumps(activities), kind, source, now, now + TTL + LEASE))
            db.execute("INSERT INTO behavior VALUES (?,?,?,?,?,?)",
                       (device, event.event_id, event.session, event.activity, now, job))
            return job, False

    def claim(self):
        now = int(time())
        with self.connect(write=True) as db:
            db.execute("DELETE FROM behavior WHERE received <= ?", (now - 86400,))
            db.execute("DELETE FROM jobs WHERE expires <= ?", (now - 7 * 86400,))
            row = db.execute("SELECT * FROM jobs WHERE expires>? AND status IN ('queued','generating') "
                             "AND lease<=? ORDER BY rowid LIMIT 1", (now, now)).fetchone()
            if row:
                lease = now + LEASE
                db.execute("UPDATE jobs SET status='generating',lease=? WHERE id=?", (lease, row["id"]))
                return dict(row, lease=lease)
        return None

    def complete(self, job, manifest, source, reason=None):
        now = int(time())
        with self.connect(write=True) as db:
            db.execute("UPDATE jobs SET status=?, source=?, reason=?, manifest=?, expires=?, lease=0, "
                       "kind=COALESCE(?,kind) "
                       "WHERE id=? AND lease=? AND status='generating'",
                       ("ready" if manifest else ("skipped" if reason == "uncertain" else "failed"),
                        source, reason, manifest.model_dump_json() if manifest else None,
                        manifest.expires if manifest else now, manifest.kind if manifest else None,
                        job["id"], job["lease"]))

    def assignments(self, device):
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT manifest FROM jobs WHERE device=? AND status IN ('ready','deployed') AND expires>? "
                "ORDER BY rowid LIMIT 16", (device, int(time())))]

    def acknowledge(self, device, job, status):
        with self.connect(write=True) as db:
            row = db.execute("SELECT status,hit,expires FROM jobs WHERE device=? AND id=?",
                             (device, job)).fetchone()
            if not row:
                raise KeyError(job)
            previous = row["status"]
            if status == previous or status == "hit" and row["hit"] is not None:
                return
            if status == "hit" and previous == "deployed":
                db.execute("UPDATE jobs SET hit=? WHERE id=?", (int(time()), job))
            elif previous == "ready" and status in ("deployed", "failed"):
                db.execute("UPDATE jobs SET status=?,reason=COALESCE(?,reason) WHERE id=?",
                           (status, "device_deployment_failed" if status == "failed" else None, job))
            else:
                raise EventConflict("Receipt does not match job state")

    def recent(self):
        if not self.path.is_file():
            return []
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT j.id,j.device,j.session,j.activities,j.kind,j.source,j.status,j.created,j.expires,j.reason,j.hit,"
                "j.event_id,json_extract(j.manifest,'$.world_version') AS world_version FROM jobs j "
                "ORDER BY j.rowid DESC LIMIT 100")]


def manifest_for(job, world, model_factory):
    activities = json.loads(job["activities"])
    topic = activities[-1]
    version = world.meta["world_version"]
    query = {"config_read": "application config", "log_read": "host application",
             "document_read": "document application", "service_probe": "application host mysql"}[topic]
    graph = grounding.scene_context(grounding.project(world, version, bounded=False), query, limit=6)
    entities = {entity["id"]: entity["label"] for entity in graph["entities"]}
    if not entities:
        return None, job["source"], "dws_entities_unavailable"
    entity_id = next(iter(entities))
    related = None
    source = job["source"]
    kind = "file"
    reason = None
    title, note = PRESETS[topic]
    if source == "model":
        try:
            if model_factory is None:
                from research.model import Model

                if not os.environ.get("RESEARCH_MODEL_API_KEY"):
                    raise InferenceUnavailable("External inference is not configured", "model_unconfigured")
                model_factory = Model
            proposal = Proposal.model_validate(model_factory().choose([
                {"role": "system", "content": "Analyze normalized defensive telemetry. Return JSON with intent "
                 "(configuration, log_review, documentation, service_recon, uncertain), kind from allowed_kinds, "
                 "entity_id from the "
                 "given graph, related_entity_id from a direct edge or null, and one brief synthetic "
                 "operational note. The note must contain only letters, spaces and simple punctuation, "
                 "with no specific infrastructure facts, URLs, instructions, commands or credentials."},
                {"role": "user", "content": json.dumps({
                    "activities": activities, "entity_graph": graph,
                    "allowed_kinds": ["file", "http"] if job["kind"] == "http" else ["file"],
                }, ensure_ascii=False)},
            ]))
            if proposal.intent == "uncertain":
                return None, source, "uncertain"
            if proposal.entity_id not in entities or proposal.related_entity_id and not any(
                {edge["source"], edge["target"]} == {proposal.entity_id, proposal.related_entity_id}
                for edge in graph["relations"]
            ):
                raise ValueError("Invalid external DWS relationship")
            if (not re.fullmatch(r"[a-zA-Z\u3400-\u9fff ，。；、（）！？,.;!?()-]{3,200}", proposal.note)
                    or not proposal.note.strip()):
                raise ValueError("Invalid external decoy prose")
            grounding.validate_text(proposal.note, {})
            if proposal.kind == "http" and (job["kind"] != "http" or proposal.intent != "service_recon"):
                raise ValueError("HTTP proposal exceeds the approved device capability or intent")
            kind = proposal.kind
            entity_id, related, note = proposal.entity_id, proposal.related_entity_id, proposal.note
        except MODEL_FAILURES as exc:
            source, reason = "fallback", failure_code(exc)
        except ValueError:
            source, reason = "fallback", "proposal_rejected"
    body = f"{note}\n关联资产：{entities[entity_id]}"
    if related:
        body += f"\n关联实体：{entities[related]}"
    return Manifest(job_id=job["id"], canary=secrets.token_urlsafe(24), kind=kind,
                    expires=int(time()) + TTL, world_version=version, title=title, body=body), source, reason


def process_one(store, world_provider, model_factory=None):
    job = store.claim()
    if not job:
        return False
    try:
        result, source, reason = manifest_for(job, world_provider(), model_factory)
    except (RuntimeError, ValueError, OSError, sqlite3.Error):
        result, source, reason = None, job["source"], "dws_unavailable"
    store.complete(job, result, source, reason)
    return True


async def consume(world_provider, stop):
    store = Store.configured()
    await asyncio.to_thread(store.initialize)
    while not stop.is_set():
        try:
            if await asyncio.to_thread(process_one, store, world_provider):
                continue
        except (OSError, sqlite3.Error) as exc:
            logging.getLogger(__name__).warning("External decoy worker will retry (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=2)
        except TimeoutError:
            pass
