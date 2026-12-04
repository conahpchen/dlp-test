"""Deploy an approved manifest and serve its capability URL on device B."""
import asyncio
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import ssl
from time import time
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
import httpx
from pydantic import TypeAdapter

from research import isolated_http
from research.external_decoys import CANARY, DEVICE, JOB_ID, Manifest, Store
from research.isolated_mysql import RuntimeUnavailable

SCHEMA = """
CREATE TABLE IF NOT EXISTS local_jobs (
  id TEXT PRIMARY KEY, manifest TEXT NOT NULL, expires INTEGER NOT NULL, status TEXT NOT NULL,
  failures INTEGER NOT NULL DEFAULT 0,
  reported INTEGER NOT NULL DEFAULT 0, hit INTEGER NOT NULL DEFAULT 0, reported_hit INTEGER NOT NULL DEFAULT 0
);
"""
FILE = "maintenance-reference.txt"
LOG = logging.getLogger(__name__)


class Agent:
    def __init__(self, root, client, *, http_enabled=False):
        self.root = Path(root)
        self.db = Store(self.root / "agent.sqlite")
        self.client = client
        self.http_enabled = http_enabled
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = self.root.stat()
        if self.root.is_symlink() or mode.st_uid != os.geteuid() or mode.st_mode & 0o077:
            raise ValueError("The external agent state directory must be private to its service account")
        with self.db.connect(write=True) as db:
            db.executescript(SCHEMA)

    def deploy(self, manifest):
        job_id = manifest.job_id
        with self.db.connect(write=True) as db:
            previous = db.execute("SELECT manifest,status FROM local_jobs WHERE id=?", (job_id,)).fetchone()
            if previous and Manifest.model_validate_json(previous["manifest"]) != manifest:
                raise ValueError("Published manifest changed")
            if previous and previous["status"] in ("failed", "expired"):
                return
            db.execute("INSERT OR IGNORE INTO local_jobs(id,manifest,expires,status) VALUES (?,?,?,'preparing')",
                       (job_id, manifest.model_dump_json(), manifest.expires))
        if manifest.kind == "file":
            target = self.root / job_id
            target.mkdir(mode=0o700, exist_ok=True)
            artifact = target / FILE
            content = f"{manifest.title}\n\n{manifest.body}\n"
            if not artifact.is_file() or artifact.read_text(encoding="utf-8") != content:
                temporary = target / (FILE + ".tmp")
                temporary.write_text(content, encoding="utf-8")
                temporary.chmod(0o600)
                temporary.replace(artifact)
        else:
            if not self.http_enabled:
                raise RuntimeUnavailable("HTTP deployments are disabled on this device")
            if not isolated_http.ready(job_id):
                isolated_http.stop(job_id)
                isolated_http.start({
                    "run_id": job_id, "documents": [{"path": manifest.title, "content": manifest.body}],
                })
                if not isolated_http.ready(job_id):
                    raise RuntimeUnavailable("HTTP deployment failed readiness")
        with self.db.connect(write=True) as db:
            db.execute("UPDATE local_jobs SET status='deployed' WHERE id=?", (job_id,))

    def forget(self, manifest):
        if manifest.kind == "http" and self.http_enabled:
            isolated_http.stop(manifest.job_id)
        elif manifest.kind == "file":
            directory = self.root / manifest.job_id
            if directory.is_dir():
                (directory / FILE).unlink(missing_ok=True)
                (directory / (FILE + ".tmp")).unlink(missing_ok=True)
                directory.rmdir()

    def prune(self):
        with self.db.connect() as db:
            expired = list(db.execute("SELECT manifest FROM local_jobs WHERE expires<=?", (int(time()),)))
        for row in expired:
            manifest = Manifest.model_validate_json(row["manifest"])
            try:
                self.forget(manifest)
            except (OSError, RuntimeUnavailable) as exc:
                LOG.warning("External deployment cleanup will retry (%s)", type(exc).__name__)
                continue
            with self.db.connect(write=True) as db:
                # Retain unreported receipts through brief control-plane outages.
                db.execute("UPDATE local_jobs SET status='expired',reported=1 WHERE id=? AND status='preparing'",
                           (manifest.job_id,))
                db.execute("DELETE FROM local_jobs WHERE id=? AND "
                           "((reported=1 AND hit=reported_hit) OR expires<=?)",
                           (manifest.job_id, int(time()) - 86400))

    def send_receipts(self):
        with self.db.connect() as db:
            receipts = list(db.execute("SELECT id,status,reported,hit,reported_hit FROM local_jobs "
                                       "WHERE (reported=0 OR hit>reported_hit) AND status<>'preparing'"))
        for row in receipts:
            sent = (row["status"], "hit") if not row["reported"] and row["hit"] else (
                row["status"] if not row["reported"] else "hit",
            )
            for status in sent:
                response = self.client.post(f"/v1/external/jobs/{row['id']}/receipt", json={"status": status})
                if response.status_code in (404, 409):
                    LOG.warning("External receipt is no longer accepted (%s)", response.status_code)
                else:
                    response.raise_for_status()
                field = "reported_hit" if status == "hit" else "reported"
                with self.db.connect(write=True) as db:
                    db.execute(f"UPDATE local_jobs SET {field}=1 WHERE id=?", (row["id"],))

    def sync(self):
        self.prune()
        self.send_receipts()
        response = self.client.get("/v1/external/jobs")
        response.raise_for_status()
        for manifest in TypeAdapter(list[Manifest]).validate_python(response.json()["jobs"]):
            if manifest.expires <= int(time()):
                continue
            try:
                self.deploy(manifest)
            except (OSError, RuntimeUnavailable, ValueError) as exc:
                LOG.warning("External deployment failed (%s)", type(exc).__name__)
                with self.db.connect(write=True) as db:
                    db.execute("UPDATE local_jobs SET failures=failures+1,"
                               "status=CASE WHEN failures>=2 THEN 'failed' ELSE status END "
                               "WHERE id=? AND status='preparing'", (manifest.job_id,))
        self.send_receipts()

    def fetch(self, job_id, canary):
        if not re.fullmatch(JOB_ID, job_id) or not re.fullmatch(CANARY, canary):
            raise HTTPException(404)
        with self.db.connect() as db:
            row = db.execute("SELECT manifest FROM local_jobs WHERE id=? AND status='deployed' AND expires>?",
                             (job_id, int(time()))).fetchone()
        if not row:
            raise HTTPException(404)
        manifest = Manifest.model_validate_json(row["manifest"])
        if not secrets.compare_digest(manifest.canary, canary):
            raise HTTPException(404)
        if manifest.kind == "http" and not self.http_enabled:
            raise HTTPException(404)
        try:
            if manifest.kind == "file":
                content, media = (self.root / job_id / FILE).read_bytes(), "text/plain"
            else:
                socket = Path(os.environ["HONEYNET_L3_STATE_DIR"]) / job_id / "socket" / "http.sock"
                with httpx.Client(transport=httpx.HTTPTransport(uds=str(socket)), timeout=2, trust_env=False) as client:
                    reply = client.get("http://local/index.html")
                    reply.raise_for_status()
                content, media = reply.content, "text/html"
        except (OSError, httpx.HTTPError, KeyError):
            raise HTTPException(503, "Decoy temporarily unavailable") from None
        with self.db.connect(write=True) as db:
            db.execute("UPDATE local_jobs SET hit=1 WHERE id=?", (job_id,))
        return Response(content, media_type=media, headers={
            "Cache-Control": "no-store", "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
            "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
        })


def configured_agent():
    endpoint = urlsplit(os.environ["HONEYNET_EXTERNAL_ENDPOINT"])
    if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.password
            or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment):
        raise ValueError("External agent requires an HTTPS origin")
    device = os.environ["HONEYNET_EXTERNAL_DEVICE"]
    token = Path(os.environ["HONEYNET_EXTERNAL_TOKEN_FILE"]).read_text().strip()
    if not re.fullmatch(DEVICE, device) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        raise ValueError("Invalid device credentials")
    tls = ssl.create_default_context(cafile=os.environ["HONEYNET_EXTERNAL_CA"])
    tls.load_cert_chain(os.environ["HONEYNET_EXTERNAL_CERT"], os.environ["HONEYNET_EXTERNAL_KEY"])
    client = httpx.Client(base_url=endpoint.geturl(), verify=tls, timeout=5, trust_env=False, headers={
        "X-Device-ID": device, "Authorization": f"Bearer {token}",
    })
    return Agent(os.environ["HONEYNET_EXTERNAL_AGENT_STATE"], client,
                 http_enabled=os.environ.get("HONEYNET_EXTERNAL_AGENT_HTTP") == "1")


async def poll(agent, stop):
    while not stop.is_set():
        try:
            await asyncio.to_thread(agent.sync)
        except (httpx.HTTPError, OSError, sqlite3.Error, ValueError, KeyError) as exc:
            LOG.warning("External agent sync will retry (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=3)
        except TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app):
    agent = app.state.agent = configured_agent()
    stop = asyncio.Event()
    task = asyncio.create_task(poll(agent, stop))
    try:
        yield
    finally:
        stop.set()
        await task
        agent.client.close()


app = FastAPI(lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None)


@app.get("/decoys/{job_id}/{canary}")
def view(request: Request, job_id: str, canary: str):
    return request.app.state.agent.fetch(job_id, canary)
