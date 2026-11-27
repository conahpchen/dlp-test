"""Bounded local projection channel for the ingress-only MySQL listener."""

import json
import os
import re
import secrets
from pathlib import Path
from sqlite3 import Error as StateError
from tempfile import NamedTemporaryFile
from time import monotonic, sleep

from generation.preset_catalog import render
from research import presets, warm_pool


REFERENCE_TABLE = "reference_maintenance"
REFERENCE_COLUMNS = ["subject", "note", "world_version"]
REFERENCE_QUERY = "select subject, note, world_version from collab_core." + REFERENCE_TABLE
WAIT_SECONDS = 0.8
POLL_SECONDS = 0.04
MESSAGE_LIMIT = 2048
SLOT_MOUNT = Path("/worker")
REQUEST = re.compile(r"request-([a-f0-9]{32})\.json")


def reference_row(subject, version):
    if not isinstance(subject, str) or not 1 <= len(subject) <= 120 or not subject.isprintable():
        raise ValueError("Invalid projected catalog name")
    if type(version) is not int or not 0 < version < 2**63:
        raise ValueError("Invalid projected version")
    return subject, render("database", subject), version


def _write(path, payload):
    with NamedTemporaryFile(dir=path.parent, prefix=".warm-", delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(payload)
            stream.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def _send(path, message):
    _write(path, json.dumps(message, ensure_ascii=False).encode())


def _receive(path):
    return json.loads(warm_pool.read_file(path, MESSAGE_LIMIT))


def _query(directory, subject, version, expected):
    request_id = secrets.token_hex(16)
    request = directory / f"request-{request_id}.json"
    response = directory / f"response-{request_id}.json"
    try:
        _send(request, [subject, version, presets._now() + 1500])
        deadline = monotonic() + WAIT_SECONDS
        while monotonic() < deadline:
            try:
                row = _receive(response)
            except FileNotFoundError:
                sleep(POLL_SECONDS)
                continue
            if isinstance(row, list) and type(row[-1] if row else None) is int and row == list(expected):
                return tuple(row)
            break
    except (OSError, ValueError, RecursionError):
        pass
    finally:
        for path in (request, response):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    return None


def query(lab, session, subject, version):
    original = reference_row(subject, version)
    if not warm_pool.enabled("mysql"):
        return original
    identifier = presets._key(session)
    now = presets._now()
    try:
        with lab.connect(timeout=.25) as db:
            slot = warm_pool.reserve(db, "mysql", identifier, now, now + warm_pool.LEASE_MS)
        row = _query(warm_pool.directory("mysql") / slot, subject, version, original) if slot else None
        with lab.connect(timeout=.25) as db:
            now = presets._now()
            if row is not None:
                warm_pool.count(db, "mysql", "served", now)
                return row
            warm_pool.record_fallback(db, "mysql", identifier, slot, now)
    except StateError:
        pass
    return original


def release(lab, session):
    with lab.connect(timeout=.25) as db:
        warm_pool.release(db, "mysql", presets._key(session))


def run_worker(directory=SLOT_MOUNT):
    heartbeat_due = cleanup_due = 0
    seen = set()
    while True:
        now = presets._now()
        pending = set()
        for request in directory.glob("request-*.json"):
            match = REQUEST.fullmatch(request.name)
            if not match:
                continue
            pending.add(request)
            if request in seen:
                continue
            try:
                subject, version, expires = _receive(request)
                if type(expires) is not int or not 0 < expires - now <= 1500:
                    continue
                response = directory / f"response-{match[1]}.json"
                _send(response, reference_row(subject, version))
            except (OSError, TypeError, ValueError, RecursionError):
                continue
        seen = pending
        if now >= cleanup_due:
            for path in directory.glob("*.json"):
                try:
                    if now - path.lstat().st_mtime_ns // 1_000_000 > 10_000:
                        path.unlink(missing_ok=True)
                except OSError:
                    continue
            cleanup_due = now + 2000
        if now >= heartbeat_due:
            _write(directory / "ready", str(now).encode("ascii"))
            heartbeat_due = now + 1000
        sleep(POLL_SECONDS)


if __name__ == "__main__":
    run_worker()
