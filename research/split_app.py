"""Private decoy-side sync listener. Deploy with verified client certificates."""

import json
import os
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from research import split_sync
from research.api import current_lab
from research.service_planner import prepare_release, preview, unavailable


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    previous: str | None
    run: str | None
    action: Literal["activate", "rollback", "deactivate", "compensate"]
    revision_before: int = Field(ge=0)
    projection: dict | None


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def _validate(command):
    from re import fullmatch

    for name in ("previous", "run"):
        if command[name] is not None and not fullmatch("[a-f0-9]{32}", command[name]):
            raise ValueError("Invalid run identifier")
    projection = command["projection"]
    if not projection:
        if command["action"] == "activate" or (command["action"] == "deactivate" and command["run"]):
            raise ValueError("Invalid activation projection")
        return
    if command["action"] != "activate" or set(projection) != {"plan", "manifest", "graph"}:
        raise ValueError("Unexpected release projection")
    plan, manifest, graph = (projection[key] for key in ("plan", "manifest", "graph"))
    if (not isinstance(plan, dict) or set(plan) - set(split_sync.PLAN_FIELDS)
            or not isinstance(manifest, dict) or not isinstance(graph, dict)
            or plan.get("run_id") != command["run"] or plan.get("origin") != "ai"
            or not plan.get("publication_required") or manifest.get("new_processes", 0)
            or type(manifest.get("graph_world_version")) is not int
            or manifest["graph_world_version"] != graph.get("version")):
        raise ValueError("Invalid scene projection")
    local = prepare_release(plan)
    if any(manifest.get(key) != value for key, value in local.items()):
        raise ValueError("Decoy capabilities do not match the prepared manifest")
    if preview(plan, manifest, "index", "GET") is None:
        raise ValueError("Missing published entry page")


def prepare(command):
    _validate(command)
    lab = current_lab()
    split_sync.initialize(lab)
    op = split_sync.operation(command)
    if not command["projection"] and command["run"]:
        with lab.connect(write=False) as db:
            row = db.execute("SELECT payload FROM release_manifests WHERE run=?", (command["run"],)).fetchone()
            if row is None:
                raise ValueError("Previous release is not available on the decoy")
            plan = lab._plan(db, command["run"])
        if unavailable(plan, json.loads(row[0])):
            raise ValueError("Previous release dependencies are not ready")
    with lab.connect() as db:
        existing = db.execute("SELECT committed FROM split_preparations WHERE op=?", (op,)).fetchone()
        if existing and existing[0]:
            return {"op": op, "prepared": True}
        if (split_sync.active(db), split_sync.revision(db)) != (command["previous"], command["revision_before"]):
            raise ValueError("Decoy release state differs")
        # Competing preparations are only staged; a committed transition
        # invalidates all candidates based on the previous revision.
        db.execute("INSERT OR IGNORE INTO split_preparations VALUES (?,?,0)",
                   (op, json.dumps(command)))
    return {"op": op, "prepared": True}


@app.post("/v1/prepare")
async def prepare_route(request: Request):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > split_sync.MAX_MESSAGE:
            raise HTTPException(413, "Projection too large")
        data.extend(chunk)
    try:
        command = Command.model_validate_json(data).model_dump()
        return await run_in_threadpool(prepare, command)
    except (ValidationError, ValueError, TypeError, KeyError):
        raise HTTPException(409, "Release preparation rejected") from None


@app.post("/v1/commit/{op}")
def commit(op: str):
    lab = current_lab()
    split_sync.initialize(lab)
    with lab.connect() as db:
        row = db.execute("SELECT command,committed FROM split_preparations WHERE op=?", (op,)).fetchone()
        if row is None:
            raise HTTPException(404, "Preparation missing")
        command, committed = json.loads(row[0]), row[1]
        run, previous = command["run"], command["previous"]
        if committed:
            if split_sync.active(db) != run or split_sync.revision(db) != command["revision_before"] + 1:
                raise HTTPException(409, "Release is no longer current")
            return {"op": op, "active_run": run}
        if (split_sync.active(db), split_sync.revision(db)) != (previous, command["revision_before"]):
            raise HTTPException(409, "Release changed after preparation")
        if command["projection"]:
            projection = command["projection"]
            db.execute("INSERT OR REPLACE INTO runs VALUES (?,?)", (run, json.dumps(projection["plan"])))
            db.execute("INSERT OR REPLACE INTO release_manifests VALUES (?,?)",
                       (run, json.dumps(projection["manifest"])))
            db.execute("INSERT OR REPLACE INTO split_graphs VALUES (?,?)", (run, json.dumps(projection["graph"])))
        split_sync.become_active(db, run)
        db.execute("INSERT INTO release_history(previous_run,next_run,action) VALUES (?,?,?)",
                   (previous, run, command["action"]))
        db.execute("UPDATE split_preparations SET committed=1 WHERE op=?", (op,))
        db.execute("DELETE FROM split_preparations WHERE op<>?", (op,))
    return {"op": op, "active_run": run}


@app.get("/v1/events")
def read_events(after: int = Query(ge=0, le=2**63 - 1)):
    from audit.export_queue import split_connect

    with split_connect(Path(os.environ["HONEYNET_SPLIT_OUTBOX"])) as db:
        stream = db.execute("SELECT identifier FROM split_outbox_stream WHERE slot=1").fetchone()[0]
        rows = db.execute("SELECT seq,payload FROM split_outbox WHERE seq>? ORDER BY seq LIMIT ?",
                          (after, split_sync.PAGE_SIZE)).fetchall()
    return {"stream": stream, "events": [{"seq": seq, "payload": json.loads(payload)} for seq, payload in rows]}


@app.get("/v1/release-health/{run}")
def release_health(run: str):
    lab = current_lab()
    with lab.connect(write=False) as db:
        row = db.execute("SELECT payload FROM release_manifests WHERE run=?", (run,)).fetchone()
        if row is None:
            raise HTTPException(404, "Release missing")
        plan = lab._plan(db, run)
        current = split_sync.active(db)
    return {"active_run": current, "failed": unavailable(plan, json.loads(row[0]))}
