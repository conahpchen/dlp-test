import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
import pytest

from dws.world import World
from management.app import app as dashboard
from research.external_agent import Agent, FILE
from research.external_api import app
from research.external_decoys import Behavior, Manifest, Store, process_one
from tests.test_split_sync import certificates, runtime_env, service as run_service, wait_for


@pytest.fixture
def service(tmp_path, monkeypatch):
    registry = tmp_path / "devices.json"
    registry.write_text(json.dumps({
        "device-b": {"token": "b" * 32, "http": True},
        "device-c": {"token": "c" * 32},
    }))
    monkeypatch.setenv("HONEYNET_EXTERNAL_DEVICE_FILE", str(registry))
    monkeypatch.setenv("HONEYNET_EXTERNAL_STATE_FILE", str(tmp_path / "jobs.sqlite"))
    monkeypatch.setenv("HONEYNET_DASHBOARD_PASSWORD", "dashboard-test")
    with TestClient(app) as client:
        yield client


def headers(device):
    return {"X-Device-ID": f"device-{device}", "Authorization": "Bearer " + device * 32}


def report(client, event_id, activity="config_read", device="b", session="session-0001"):
    return client.post("/v1/external/events", headers=headers(device),
                       json={"event_id": f"event-{event_id:04}", "session": session, "activity": activity})


class DecoyModel:
    def __init__(self, *, kind="file", note="Revisar la documentacion interna"):
        self.kind = kind
        self.note = note

    def choose(self, messages):
        context = json.loads(messages[-1]["content"])
        assert set(context) == {"activities", "entity_graph", "allowed_kinds"}
        assert "session-0001" not in messages[-1]["content"]
        return {"intent": "service_recon" if self.kind == "http" else "configuration", "kind": self.kind,
                "entity_id": context["entity_graph"]["entities"][0]["id"], "note": self.note}


def test_file_deployment_and_hit_are_device_scoped(service, demo_seed, tmp_path):
    client = service
    assert client.get("/v1/external/jobs").status_code == 401
    assert client.get("/v1/external/jobs", headers=dict(headers("b"), **{"X-Device-ID": "device-c"})).status_code == 401
    assert report(client, 1).json() == {"job_id": None, "duplicate": False}
    assert report(client, 1, "log_read").status_code == 409
    assert report(client, 1, device="c").json()["job_id"] is None
    job = report(client, 2).json()["job_id"]
    assert report(client, 2).json() == {"job_id": job, "duplicate": True}
    assert client.post("/v1/external/events", headers=headers("b"), content=b"x" * 2049).status_code == 413
    assert process_one(Store.configured(), lambda: World(demo_seed))
    assert client.get("/v1/external/jobs", headers=headers("c")).json() == {"jobs": []}
    assert client.post(f"/v1/external/jobs/{job}/receipt", headers=headers("c"),
                       json={"status": "deployed"}).status_code == 404
    client.headers.update(headers("b"))
    device = Agent(tmp_path / "device-b", client)
    manifest = client.get("/v1/external/jobs").json()["jobs"][0]
    device.sync()
    file = tmp_path / "device-b" / job / FILE
    assert "配置复核记录" in file.read_text()
    assert file.stat().st_mode & 0o777 == 0o600
    with pytest.raises(HTTPException) as invalid:
        device.fetch(job, "x" * 32)
    assert invalid.value.status_code == 404
    assert "配置复核记录" in device.fetch(job, manifest["canary"]).body.decode()
    assert Store.configured().recent()[0]["hit"] is None
    # Restarting the agent retains the not-yet-uploaded hit.
    Agent(tmp_path / "device-b", client).sync()
    evidence = Store.configured().recent()[0]
    assert evidence["status"] == "deployed"
    assert evidence["event_id"] == "event-0002"
    assert evidence["hit"] > 0
    with TestClient(dashboard) as mgmt:
        assert mgmt.get("/external-decoys").status_code == 401
        page = mgmt.get("/external-decoys", auth=("operator", "dashboard-test"))
        assert page.status_code == 200
        assert "设备已确认部署" in page.text and "event-0002" in page.text
        assert manifest["canary"] not in page.text


def test_decisions_and_fallback_respect_the_device_profile(service, demo_seed):
    client = service
    report(client, 1, "document_read", device="c")
    report(client, 2, "service_probe", device="c")
    store = Store.configured()
    assert process_one(store, lambda: World(demo_seed), lambda: DecoyModel(kind="http"))
    assert store.recent()[0]["source"] == "fallback"
    assert store.assignments("device-c")[0]["kind"] == "file"
    report(client, 3, "document_read")
    report(client, 4, "document_read")
    assert process_one(store, lambda: World(demo_seed), lambda: DecoyModel())
    assert store.recent()[0]["source"] == "model"
    assert "Revisar la documentacion interna" in store.assignments("device-b")[0]["body"]
    assert store.recent()[0]["world_version"] is not None


def test_expired_file_is_reclaimed_without_control_connectivity(service, demo_seed, tmp_path, monkeypatch):
    import research.external_agent as agent_module

    client = service
    client.headers.update(headers("b"))
    report(client, 1)
    job = report(client, 2).json()["job_id"]
    assert process_one(Store.configured(), lambda: World(demo_seed))
    manifest = client.get("/v1/external/jobs").json()["jobs"][0]
    agent = Agent(tmp_path / "device-b", client)
    agent.sync()
    assert (agent.root / job / FILE).is_file()
    monkeypatch.setattr(agent_module, "time", lambda: manifest["expires"] + 1)
    with pytest.raises(HTTPException) as expired:
        agent.fetch(job, manifest["canary"])
    assert expired.value.status_code == 404
    agent.prune()
    assert not (agent.root / job).exists()


def test_concurrent_worker_recovery_respects_a_live_lease(tmp_path, monkeypatch):
    import research.external_decoys as external

    store = Store(tmp_path / "jobs.sqlite")
    store.initialize()
    store.submit("device-b", Behavior(event_id="event-0001", session="session-1", activity="config_read"))
    job_id, _ = store.submit("device-b", Behavior(event_id="event-0002", session="session-1", activity="config_read"))
    first = store.claim()
    assert first["id"] == job_id
    assert store.claim() is None
    monkeypatch.setattr(external, "time", lambda: first["lease"] + 1)
    second = store.claim()
    assert second["id"] == job_id and second["lease"] > first["lease"]
    store.complete(first, None, "preset", "dws_unavailable")
    assert store.recent()[0]["status"] == "generating"


@pytest.mark.skipif(not os.environ.get("HONEYNET_TEST_L3_HTTP_IMAGE"), reason="requires approved local Nginx image")
def test_external_http_uses_real_isolated_container(service, demo_seed, tmp_path, monkeypatch):
    client = service
    report(client, 1, "config_read")
    job = report(client, 2, "service_probe").json()["job_id"]
    assert process_one(Store.configured(), lambda: World(demo_seed), lambda: DecoyModel(kind="http"))
    client.headers.update(headers("b"))
    manifest = client.get("/v1/external/jobs").json()["jobs"][0]
    assert manifest["kind"] == "http"
    monkeypatch.setenv("HONEYNET_L3_HTTP_IMAGE", os.environ["HONEYNET_TEST_L3_HTTP_IMAGE"])
    with TemporaryDirectory(prefix="ext-l3-", dir="/tmp") as directory:
        monkeypatch.setenv("HONEYNET_L3_STATE_DIR", directory)
        agent = Agent(tmp_path / "device-b", client, http_enabled=True)
        try:
            agent.sync()
            info = json.loads(subprocess.check_output(["docker", "inspect", "honeynet-l3-" + job]))[0]
            assert info["HostConfig"]["NetworkMode"] == "none"
            assert not info["HostConfig"]["PortBindings"]
            assert "Revisar la documentacion interna" in agent.fetch(job, manifest["canary"]).body.decode()
            assert (Path(directory) / job / "socket" / "http.sock").exists()
            agent.sync()
            assert Store.configured().recent()[0]["hit"] is not None
        finally:
            agent.forget(Manifest.model_validate(manifest))


def test_external_api_control_and_agent_over_mtls(tmp_path):
    client_pki, server_pki = certificates(tmp_path)
    registry = server_pki / "devices.json"
    registry.write_text(json.dumps({"device-b": {"token": "b" * 32}}))
    token = client_pki / "device.token"
    token.write_text("b" * 32)
    common = dict(
        runtime_env(server_pki, "0"),
        HONEYNET_EXTERNAL_DEVICE_FILE=str(registry),
        HONEYNET_EXTERNAL_STATE_FILE=str(server_pki / "jobs.sqlite"),
        HONEYNET_CONTROL_TOKEN="isolated-test-only",
    )
    subprocess.run([sys.executable, "-c", "from business.app import get_engine; get_engine()"],
                   env=dict(common, HONEYNET_DWS_WRITER="1"), check=True, capture_output=True)
    server_tls = ("--ssl-keyfile", str(server_pki / "server.key"), "--ssl-certfile", str(server_pki / "server.pem"),
                  "--ssl-ca-certs", str(server_pki / "client-ca.pem"), "--ssl-cert-reqs", "2")
    tls = ssl.create_default_context(cafile=str(client_pki / "ca.pem"))
    without_cert = ssl.create_default_context(cafile=str(client_pki / "ca.pem"))
    tls.load_cert_chain(client_pki / "client.pem", client_pki / "client.key")
    with (
        run_service(tmp_path, "external", "research.external_api:app", common, server_tls) as port,
        run_service(tmp_path, "control", "research.control_app:app", common),
        httpx.Client(base_url=f"https://127.0.0.1:{port}", verify=tls, trust_env=False,
                     limits=httpx.Limits(max_keepalive_connections=0)) as client,
        httpx.Client(trust_env=False) as visitor,
    ):
        wait_for(lambda: client.get("/v1/external/jobs", headers=headers("b")).status_code == 200)
        assert client.get("/api/research/status", headers=headers("b")).status_code == 404
        report(client, 1)
        job = report(client, 2).json()["job_id"]
        assignments = wait_for(lambda: client.get("/v1/external/jobs", headers=headers("b")).json()["jobs"])
        url = f"/decoys/{job}/{assignments[0]['canary']}"
        agent_env = dict(runtime_env(client_pki, "0"), HONEYNET_EXTERNAL_ENDPOINT=str(client.base_url),
                         HONEYNET_EXTERNAL_DEVICE="device-b", HONEYNET_EXTERNAL_TOKEN_FILE=str(token),
                         HONEYNET_EXTERNAL_CA=str(client_pki / "ca.pem"),
                         HONEYNET_EXTERNAL_CERT=str(client_pki / "client.pem"),
                         HONEYNET_EXTERNAL_KEY=str(client_pki / "client.key"),
                         HONEYNET_EXTERNAL_AGENT_STATE=str(client_pki / "agent"))
        with run_service(tmp_path, "agent", "research.external_agent:app", agent_env,
                         ("--no-access-log",)) as agent_port:
            origin = f"http://127.0.0.1:{agent_port}"
            def read_deployed():
                result = visitor.get(origin + url)
                return result if result.status_code == 200 else None

            result = wait_for(read_deployed)
            assert "配置复核记录" in result.text
            assert visitor.get(origin + "/v1/external/jobs").status_code == 404
            store = Store(server_pki / "jobs.sqlite")
            wait_for(lambda: store.recent()[0]["hit"])
        with pytest.raises(httpx.TransportError):
            httpx.get(f"https://127.0.0.1:{port}/v1/external/jobs", headers=headers("b"),
                      verify=without_cert, trust_env=False, timeout=2)
