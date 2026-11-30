"""Operate approved L3 fixtures on the designated decoy's private host runtime."""

import os
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException

from research.isolated_mysql import RuntimeUnavailable


app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)


def _local(action, plan):
    from research.grounding import materialize_scene
    from research.service_planner import isolated_runtime, prepare_release

    manifest = prepare_release(plan, probe=lambda: True, approve_isolated=True, provision=False)
    if not manifest["new_processes"]:
        raise RuntimeUnavailable("An approved isolated capability is required")
    runtime = isolated_runtime(plan)
    run = plan["run_id"]
    if action == "start":
        if not runtime.ready(run):
            runtime.stop(run)
        runtime.start(dict(plan, scene=materialize_scene(plan["scene"])))
    elif action == "retire":
        runtime.stop(run)
    return runtime.ready(run) if action != "retire" else True


@app.post("/{action}")
def local_request(action: Literal["start", "ready", "retire"], plan: dict):
    try:
        return {"ok": _local(action, plan)}
    except (KeyError, TypeError, ValueError, RuntimeUnavailable):
        raise HTTPException(409, "Isolated runtime rejected the approved scene") from None


def operate(action, plan):
    if os.environ.get("HONEYNET_SPLIT_L3_LOCAL") == "1":
        return _local(action, plan)
    socket = os.environ.get("HONEYNET_SPLIT_L3_SOCKET")
    if not socket:
        raise RuntimeUnavailable("Decoy L3 host runtime is not configured")
    transport = httpx.HTTPTransport(uds=socket)
    try:
        with httpx.Client(transport=transport, timeout=150 if action == "start" else 10, trust_env=False) as client:
            response = client.post("http://runtime/" + action, json=plan)
            response.raise_for_status()
            result = response.json()
    except (ValueError, OSError, httpx.HTTPError) as exc:
        raise RuntimeUnavailable("Decoy L3 host runtime is unavailable") from exc
    return result == {"ok": True}
