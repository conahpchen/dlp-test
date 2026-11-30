"""Private decoy-side sync listener. Deploy with verified client certificates."""

import json
import os
from pathlib import Path
from threading import RLock
from time import time
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from research import split_adaptation, split_bindings, split_monitoring, split_runtime, split_sync, split_world
from research.api import current_lab
from research.isolated_mysql import RuntimeUnavailable
from research.split_operator import Action as OperatorAction, apply as apply_operator_action
from research.service_planner import prepare_release, preview, unavailable


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    previous: str | None
    run: str | None
    action: Literal["activate", "rollback", "deactivate", "compensate"]
    revision_before: int = Field(ge=0)
    projection: dict | None


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_release_lock = RLock()


def _not_ready(plan, manifest):
    def ready(candidate):
        try:
            return split_runtime.operate("ready", candidate)
        except RuntimeUnavailable:
            return False

    return unavailable(plan, manifest, runtime_ready=ready)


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
            or not plan.get("publication_required")
            or type(manifest.get("graph_world_version")) is not int
            or manifest["graph_world_version"] != graph.get("version")):
        raise ValueError("Invalid scene projection")
    local = prepare_release(plan, approve_isolated=True, provision=False)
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
        if _not_ready(plan, json.loads(row[0])):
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
        projection = command["projection"]
        if projection and projection["manifest"]["new_processes"]:
            plan = dict(projection["plan"], graph_world_version=projection["manifest"]["graph_world_version"])
            db.execute("INSERT OR REPLACE INTO split_runtime_cleanup VALUES (?,?,?)",
                       (command["run"], json.dumps(plan), int(time()) + 240))
        else:
            plan = None
    if plan and not split_runtime.operate("start", plan):
        raise ValueError("Isolated runtime did not become ready")
    return {"op": op, "prepared": True}


async def _read_payload(request):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > split_sync.MAX_MESSAGE:
            raise HTTPException(413, "Projection too large")
        data.extend(chunk)
    return data


@app.post("/v1/prepare")
async def prepare_route(request: Request):
    try:
        command = Command.model_validate_json(await _read_payload(request)).model_dump()
        def locked_prepare():
            with _release_lock:
                return prepare(command)
        return await run_in_threadpool(locked_prepare)
    except (ValidationError, ValueError, TypeError, KeyError, RuntimeUnavailable):
        raise HTTPException(409, "Release preparation rejected") from None


@app.post("/v1/commit/{op}")
def commit(op: str):
    with _release_lock:
        return _commit(op)


def _commit(op):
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
            if projection["manifest"]["new_processes"] and _not_ready(projection["plan"], projection["manifest"]):
                raise HTTPException(409, "Isolated release is not ready")
            db.execute("INSERT OR REPLACE INTO runs VALUES (?,?)", (run, json.dumps(projection["plan"])))
            db.execute("INSERT OR REPLACE INTO release_manifests VALUES (?,?)",
                       (run, json.dumps(projection["manifest"])))
            db.execute("INSERT OR REPLACE INTO split_graphs VALUES (?,?)", (run, json.dumps(projection["graph"])))
        db.execute("DELETE FROM split_runtime_cleanup WHERE run=?", (run,))
        if previous and command["action"] != "activate":
            old = db.execute("SELECT payload FROM release_manifests WHERE run=?", (previous,)).fetchone()
            if old and json.loads(old[0])["new_processes"]:
                db.execute("INSERT OR REPLACE INTO split_runtime_cleanup VALUES (?,?,?)",
                           (previous, json.dumps(lab._plan(db, previous)), int(time())))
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
    return {"active_run": current, "failed": _not_ready(plan, json.loads(row[0]))}


def _retire(lab, run, plan):
    with lab.connect(write=False) as db:
        if split_sync.active(db) == run:
            raise HTTPException(409, "Active runtime cannot be retired")
    if not split_runtime.operate("retire", plan):
        raise RuntimeUnavailable("Runtime retirement was not confirmed")
    with lab.connect() as db:
        db.execute("DELETE FROM split_runtime_cleanup WHERE run=?", (run,))


@app.post("/v1/runtime/{run}/retire")
def retire_runtime(run: str):
    lab = current_lab()
    split_sync.initialize(lab)
    try:
        with _release_lock:
            _retire(lab, run, lab.plan(run))
    except (ValueError, KeyError, RuntimeUnavailable):
        raise HTTPException(409, "Runtime retirement could not be confirmed") from None
    return {"retired": True}


@app.post("/v1/runtime-cleanup")
def runtime_cleanup():
    lab = current_lab()
    split_sync.initialize(lab)
    if not _release_lock.acquire(blocking=False):
        return {"ok": True}
    try:
        with lab.connect(write=False) as db:
            row = db.execute("SELECT run,plan FROM split_runtime_cleanup WHERE retire_after<=?"
                             " ORDER BY retire_after LIMIT 1", (int(time()),)).fetchone()
        if row:
            _retire(lab, row[0], json.loads(row[1]))
    except RuntimeUnavailable:
        raise HTTPException(409, "Runtime cleanup needs a retry") from None
    finally:
        _release_lock.release()
    return {"ok": True}


@app.get("/v1/adaptation")
def adaptation():
    return split_adaptation.offer(current_lab())


@app.get("/v1/monitoring")
def monitoring():
    return split_monitoring.export()


@app.get("/v1/situation")
def situation():
    from audit.situations import collect

    return collect()


@app.post("/v1/adaptation/{kind}")
async def adaptation_result(kind: Literal["web", "protocols"], request: Request):
    install = split_adaptation.install_web if kind == "web" else split_adaptation.install_protocol
    try:
        await run_in_threadpool(install, current_lab(), json.loads(await _read_payload(request)))
    except (ValueError, TypeError, KeyError, RecursionError):
        raise HTTPException(409, "Adaptation result rejected") from None
    return {"received": True}


@app.get("/v1/world")
def world_cursor():
    return split_world.status()


@app.post("/v1/world")
async def world_projection(request: Request):
    try:
        await run_in_threadpool(split_world.stage, current_lab(), json.loads(await _read_payload(request)))
    except (ValueError, TypeError, KeyError, RecursionError):
        raise HTTPException(409, "World projection rejected") from None
    return {"staged": True}


@app.post("/v1/bindings")
async def binding(request: Request):
    try:
        return await run_in_threadpool(split_bindings.accept, current_lab(), json.loads(await _read_payload(request)))
    except (ValueError, TypeError, KeyError, RecursionError):
        raise HTTPException(409, "Decoy version binding rejected") from None


@app.post("/v1/operator/{action}")
async def operator_action(action: OperatorAction, request: Request):
    try:
        return await run_in_threadpool(
            apply_operator_action, current_lab(), action, json.loads(await _read_payload(request))
        )
    except KeyError:
        raise HTTPException(404, "Unknown decoy evidence") from None
    except (ValueError, TypeError, RecursionError):
        raise HTTPException(409, "Decoy evidence action rejected") from None
