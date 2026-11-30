"""Forward authenticated Dashboard actions to its private OPS control process."""

import os

import httpx
from fastapi import HTTPException


def command(path, *, params=None, payload=None):
    endpoint = os.environ.get("HONEYNET_SPLIT_CONTROL_URL")
    token = os.environ.get("HONEYNET_CONTROL_TOKEN")
    if not endpoint or not token:
        raise HTTPException(503, "OPS release control is unavailable")
    try:
        response = httpx.post(endpoint.rstrip("/") + "/api/research" + path, params=params, json=payload,
                              headers={"X-Control-Token": token}, timeout=httpx.Timeout(185, connect=5),
                              trust_env=False)
        reply = response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "OPS release control is unavailable") from None
    if not isinstance(reply, dict):
        raise HTTPException(503, "OPS release control is unavailable")
    if response.status_code in (404, 409, 422):
        raise HTTPException(response.status_code, reply.get("detail", "Action could not be applied"))
    if response.status_code != 200:
        raise HTTPException(503, "OPS release control is unavailable")
    return reply


def operator(action, payload=None):
    return command("/split-operator/" + action, payload=payload or {})
