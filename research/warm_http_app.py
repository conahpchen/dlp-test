"""Stateless worker. Only the edge can pass a prepared projection on the private network."""

import base64
import json

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from research.render import html_response


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/healthz")
def health():
    return {"service": "warm-http"}


@app.get("/reference")
def reference(request: Request):
    payload = request.headers.get("x-honeynet-warm-projection", "")
    if not payload or len(payload) > 4096:
        raise HTTPException(404)
    try:
        body = json.loads(base64.b64decode(payload, altchars=b"-_", validate=True))
        if not isinstance(body, dict) or set(body) != {"title", "content", "data"}:
            raise ValueError("Malformed projection")
        if not isinstance(body["title"], str) or not isinstance(body["content"], str):
            raise ValueError("Malformed content")
        data = body["data"]
        if (not isinstance(data, dict) or data.keys() != {"world_version", "status"}
                or type(data["world_version"]) is not int or data["status"] != "待复核"):
            raise ValueError("Malformed reference data")
    except ValueError:
        raise HTTPException(404) from None
    response = html_response(body) if "text/html" in request.headers.get("accept", "") else JSONResponse(body)
    response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    return response
