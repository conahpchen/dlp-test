"""Private HTTPS listener for registered external honeypot devices."""
from contextlib import asynccontextmanager
import os
from pathlib import Path
import re
import secrets
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError

from research.external_decoys import (
    Behavior, CapacityExceeded, DEVICE, EventConflict, JOB_ID, Receipt, Store,
)

DeviceId = Annotated[str, StringConstraints(pattern=f"^{DEVICE}$")]


class Device(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    token: str = Field(pattern=r"^[A-Za-z0-9_-]{32,128}$")
    http: bool = False


@asynccontextmanager
async def lifespan(app):
    devices = TypeAdapter(dict[DeviceId, Device]).validate_json(
        Path(os.environ["HONEYNET_EXTERNAL_DEVICE_FILE"]).read_bytes())
    if not 1 <= len(devices) <= 32 or len({device.token for device in devices.values()}) != len(devices):
        raise ValueError("Configure between 1 and 32 devices with independent tokens")
    app.state.devices = devices
    app.state.store = Store.configured()
    app.state.store.initialize()
    yield


app = FastAPI(lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None)


def authenticated(request: Request, x_device_id: str = Header(""), authorization: str = Header("")):
    device = request.app.state.devices.get(x_device_id)
    bearer, _, token = authorization.partition(" ")
    if not device or bearer.lower() != "bearer" or not secrets.compare_digest(
        token.encode(), device.token.encode()
    ):
        raise HTTPException(401, "Device authentication required")
    return x_device_id, device


async def bounded_json(request, schema):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 2048:
            raise HTTPException(413, "Device message exceeds byte limit")
        data.extend(chunk)
    try:
        return schema.model_validate_json(data)
    except ValidationError:
        raise HTTPException(422, "Invalid device message") from None


async def behavior_message(request: Request):
    return await bounded_json(request, Behavior)


async def receipt_message(request: Request):
    return await bounded_json(request, Receipt)


@app.post("/v1/external/events", status_code=202)
def event(request: Request, identity=Depends(authenticated), behavior=Depends(behavior_message)):
    device_id, device = identity
    try:
        job, duplicate = request.app.state.store.submit(device_id, behavior, allow_http=device.http)
    except EventConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except CapacityExceeded as exc:
        raise HTTPException(429, str(exc), headers={"Retry-After": "15"}) from None
    return {"job_id": job, "duplicate": duplicate}


@app.get("/v1/external/jobs")
def jobs(request: Request, response: Response, identity=Depends(authenticated)):
    response.headers["Cache-Control"] = "no-store"
    return {"jobs": request.app.state.store.assignments(identity[0])}


@app.post("/v1/external/jobs/{job_id}/receipt")
def receipt(job_id: str, request: Request, identity=Depends(authenticated), result=Depends(receipt_message)):
    if not re.fullmatch(JOB_ID, job_id):
        raise HTTPException(404)
    try:
        request.app.state.store.acknowledge(identity[0], job_id, result.status)
    except KeyError:
        raise HTTPException(404) from None
    except EventConflict as exc:
        raise HTTPException(409, str(exc)) from None
    return {"accepted": True}
