"""Publish a fresh readiness stamp only after the local runtime responds."""

import json
from pathlib import Path
from time import time
from urllib.request import ProxyHandler, build_opener


def heartbeat():
    with build_opener(ProxyHandler({})).open("http://127.0.0.1:8084/healthz", timeout=1) as response:
        if json.load(response) != {"service": "warm-http"}:
            raise RuntimeError("Wrong readiness response")
    path = Path("/heartbeat/ready")
    temporary = path.with_suffix(".tmp")
    temporary.write_text(str(int(time() * 1000)), encoding="ascii")
    temporary.chmod(0o644)
    temporary.replace(path)


if __name__ == "__main__":
    heartbeat()
