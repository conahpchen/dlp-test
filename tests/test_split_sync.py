"""Two-process boundaries, release recovery and replay protection."""

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
from contextlib import ExitStack, closing, contextmanager

import httpx
import pytest

from audit import export_queue
from research import split_sync
from research.lab import ResearchLab


def wait_for(check):
    expires = time.monotonic() + 20
    while time.monotonic() < expires:
        try:
            if result := check():
                return result
        except (httpx.TransportError, sqlite3.OperationalError):
            pass
        time.sleep(.05)
    raise AssertionError("Service did not reach the required state")


@contextmanager
def service(root, name, app, env, tls=(), port=None):
    if port is None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
    with (root / (name + ".log")).open("w") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", app, "--host", "127.0.0.1", "--port", str(port), *tls],
            env=env, stdout=log, stderr=log,
        )
        try:
            yield port
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def certificates(tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("OpenSSL is needed for the mTLS process test")
    ops, decoy = tmp_path / "ops", tmp_path / "decoy"
    for path in (ops, decoy):
        path.mkdir()

    def openssl(*args):
        subprocess.run(["openssl", *map(str, args)], check=True, capture_output=True)

    for directory, role, use, ca_output in (
        (ops, "client", "clientAuth", decoy / "client-ca.pem"),
        (decoy, "server", "serverAuth", ops / "ca.pem"),
    ):
        key, chain, csr = [directory / f"{role}.{suffix}" for suffix in ("key", "pem", "csr")]
        ca_key = tmp_path / f"{role}-ca.key"
        extensions = directory / f"{role}.ext"
        extensions.write_text(f"extendedKeyUsage={use}\nsubjectAltName=IP:127.0.0.1\n")
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", f"/CN=lab-{role}-ca",
                "-keyout", ca_key, "-out", ca_output, "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN=lab-{role}",
                "-keyout", key, "-out", csr)
        openssl("x509", "-req", "-in", csr, "-CA", ca_output, "-CAkey", ca_key,
                "-CAcreateserial", "-out", chain, "-days", "1", "-extfile", extensions)
    return ops, decoy


def runtime_env(directory, role):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("HONEYNET_", "RESEARCH_", "BUSINESS_STATE_"))}
    return dict(env, BUSINESS_STATE_FILE=str(directory / "world.sqlite"), HONEYNET_COWRIE_EXPORT="",
                RESEARCH_STATE_FILE=str(directory / "research.sqlite"), RESEARCH_UNIFIED_PUBLICATION="1",
                HONEYNET_DWS_ATOMIC="1", RESEARCH_ADAPTIVE_ENABLED="0", HONEYNET_DWS_WRITER=role)


def seed_candidates(env):
    script = """
import json
from business.app import get_engine
from research.api import current_lab
from tests.test_generated_artifact_pipeline import GroundedModel
world = get_engine().world
print(json.dumps([current_lab().create(world, 'plain', GroundedModel())['run_id'] for _ in range(2)]))
"""
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def count_events(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT COUNT(*) FROM split_received").fetchone()[0]


def test_two_hosts_mtls_publish_offline_replay_and_rollback(tmp_path, monkeypatch):
    ops, decoy = certificates(tmp_path)
    edge_env = dict(runtime_env(decoy, "0"), HONEYNET_VISITOR_ONLY="1",
                    HONEYNET_SPLIT_OUTBOX=str(decoy / "outbox.sqlite"),
                    HONEYNET_ALERTS_FILE=str(decoy / "alerts.sqlite"),
                    HONEYNET_LATENCY_FILE=str(decoy / "http.sqlite"))
    ops_env = dict(runtime_env(ops, "1"), HONEYNET_SPLIT_TLS=str(ops), HONEYNET_CONTROL_TOKEN="test-control-token",
                   HONEYNET_RELEASE_MONITOR="1")
    first, second = seed_candidates(ops_env)
    tls = ("--ssl-keyfile", str(decoy / "server.key"), "--ssl-certfile", str(decoy / "server.pem"),
           "--ssl-ca-certs", str(decoy / "client-ca.pem"), "--ssl-cert-reqs", "2")

    with ExitStack() as stack:
        client = stack.enter_context(httpx.Client(timeout=15, trust_env=False))
        web_process = stack.enter_context(ExitStack())
        web_port = web_process.enter_context(service(tmp_path, "visitor", "business.app:app", edge_env))
        visitor = f"http://127.0.0.1:{web_port}"
        wait_for(lambda: client.get(visitor + "/healthz").status_code == 200)
        sync_env = dict(edge_env, HONEYNET_VISITOR_HEALTH_PORT=str(web_port))
        with service(tmp_path, "sync", "research.split_app:app", sync_env, tls) as sync_port:
            endpoint = f"https://127.0.0.1:{sync_port}"
            ops_env["HONEYNET_SPLIT_ENDPOINT"] = endpoint
            monkeypatch.setenv("HONEYNET_SPLIT_ENDPOINT", endpoint)
            monkeypatch.setenv("HONEYNET_SPLIT_TLS", str(ops))
            wait_for(_sync_ready)
            no_client = ssl.create_default_context(cafile=str(ops / "ca.pem"))
            with pytest.raises(httpx.TransportError):
                httpx.get(endpoint + "/v1/events?after=0", verify=no_client, trust_env=False)
            control_port = stack.enter_context(service(tmp_path, "control", "research.control_app:app", ops_env))
            api = f"http://127.0.0.1:{control_port}/api/research"
            auth = {"X-Control-Token": ops_env["HONEYNET_CONTROL_TOKEN"]}
            wait_for(lambda: client.get(api + "/status", headers=auth).status_code == 200)
            assert client.get(visitor + "/api/research/status", headers=auth).status_code == 404
            assert client.get(visitor + "/operations").status_code == 404
            assert client.get(f"{visitor}/decoy/{first}/index").status_code == 404
            response = client.post(f"{api}/runs/{first}/activate", headers=auth)
            assert response.status_code == 200, response.text
            first_page = visitor + response.json()["entry"]
            first_visit = client.get(first_page)
            assert first_visit.status_code == 200
            first_session = first_visit.cookies["research_session"]
            assert client.get(f"{visitor}/decoy/{first}/service/catalog/check").status_code == 200
            ops_db = ops / "research.sqlite"
            wait_for(lambda: count_events(ops_db) > 0)
            evidence_page = f"{visitor}/decoy/{first}/scene/evidence"
            token = client.get(evidence_page).json()["verification_link"].rsplit("/", 1)[-1]
            with httpx.Client(trust_env=False) as another_visitor:
                other = another_visitor.get(evidence_page).json()["verification_link"].rsplit("/", 1)[-1]
            assert token != other
            proof = client.post(visitor + "/v1/chat/completions", headers={"Authorization": f"Bearer {token}"},
                                json={"model": "corp-llm-7b", "messages": []})
            assert proof.status_code == 401
            wait_for(lambda: _entries_with_kind(ops_db, "canary.hit") == ["llm"])

        refusal = client.post(f"{api}/runs/{second}/activate", headers=auth)
        assert refusal.status_code == 409, refusal.text
        assert client.get(f"{visitor}/decoy/{second}/index").status_code == 404
        assert client.get(api + "/status", headers=auth).json()["active_run"] == first
        assert ResearchLab(decoy / "research.sqlite").active() == first

        observed = count_events(ops_db)
        repeat_visit = client.get(first_page)
        assert repeat_visit.status_code == 200
        assert repeat_visit.cookies["research_session"] == first_session
        assert client.get(evidence_page).status_code == 200
        assert count_events(ops_db) == observed

        with service(tmp_path, "sync-restarted", "research.split_app:app", sync_env, tls, port=sync_port):
            wait_for(lambda: count_events(ops_db) > observed)
            dashboard_port = stack.enter_context(service(
                tmp_path, "dashboard", "management.app:app",
                dict(ops_env, HONEYNET_DASHBOARD_PASSWORD="test-dashboard-password",
                     HONEYNET_DASHBOARD_APPROVER_PASSWORD="test-reviewer-password",
                     HONEYNET_SPLIT_HEALTH_READER="1", HONEYNET_SPLIT_TLS=str(tmp_path / "no-client-files"),
                     HONEYNET_SPLIT_CONTROL_URL=f"http://127.0.0.1:{control_port}"),
            ))
            dashboard = f"http://127.0.0.1:{dashboard_port}"
            wait_for(lambda: client.get(dashboard + "/operations").status_code == 401)
            credentials = ("operator", "test-dashboard-password")
            actions = f"{dashboard}/api/evidence/runs/{second}/release"
            response = client.post(actions + "/activate", json={}, auth=credentials)
            assert response.status_code == 200, response.text
            repeated = client.post(actions + "/activate", json={}, auth=credentials)
            assert repeated.json() == response.json()
            with httpx.Client(trust_env=False) as new_session:
                assert new_session.get(visitor + response.json()["entry"]).status_code == 200
            restored = client.post(actions + "/rollback", json={}, auth=credentials)
            assert restored.json() == {"active_run": first}
            assert ResearchLab(decoy / "research.sqlite").active() == first
            assert not (decoy / "world.sqlite").samefile(ops / "world.sqlite")
            evidence = client.get(dashboard + "/api/operations/split-events", auth=credentials)
            assert evidence.status_code == 200
            assert evidence.json()["total"] > observed
            hits = [row["what"] for row in evidence.json()["events"]
                    if row["entry"] == "llm" and row["what"]["kind"] == "canary.hit"]
            assert hits == [{"kind": "canary.hit", "canary_id": hashlib.sha256(token.encode()).hexdigest()[:32],
                             "source_session": first_session}]
            assert token not in evidence.text
            summary = client.get(dashboard + "/api/runtime", auth=credentials).json()
            assert summary["events_by_entry"]["web"] >= observed
            assert summary["canary"]["http_response_sent"] == 2
            assert summary["canary"]["fake_api_matches"] == 1
            assert summary["http_sample_count"] > 0
            paths = client.get(f"{dashboard}/api/evidence/runs/{first}/chains", auth=credentials)
            assert paths.json()[0]["source_session"] == first_session
            profile = client.get(dashboard + "/profiles", auth=credentials,
                                 params={"run": first, "session": first_session})
            assert profile.status_code == 200 and first_session in profile.text
            assert any(alert["source"] == "llm" for alert in
                       client.get(dashboard + "/api/alerts", auth=credentials).json()["alerts"])
            credential = hashlib.sha256(token.encode()).hexdigest()
            proposal = client.post(dashboard + "/api/responses", auth=credentials, json={
                "run": first, "kind": "revoke", "target": credential, "reason": "Test expiry review",
            }).raise_for_status().json()
            approval = client.post(f"{dashboard}/api/responses/{proposal['id']}/decision",
                                   auth=("reviewer", "test-reviewer-password"),
                                   json={"decision": "approve", "reason": "Synthetic test approved"})
            assert approval.json()["status"] == "applied"
            assert {row["credential_id"]: row["status"] for row in
                    ResearchLab(decoy / "research.sqlite").canaries(first)}[credential] == "revoked"
            wait_for(lambda: client.get(dashboard + "/api/operations", auth=credentials).json()
                     ["release_health"]["status"] == "healthy")
            assert "蜜罐主机事件" in client.get(dashboard + "/operations", auth=credentials).text
            web_process.close()
            wait_for(lambda: client.get(api + "/status", headers=auth).json()["active_run"] is None)
            assert ResearchLab(decoy / "research.sqlite").active() is None

    from deploy.state_backup import restore, snapshot, verify_pair

    ops_backup, decoy_backup = tmp_path / "ops-backup", tmp_path / "decoy-backup"
    cursor = "[42, 17, 2048]"
    (decoy / "cowrie-bridge.cursor").write_text(cursor)
    snapshot(ops, None, ops_backup)
    snapshot(decoy, None, decoy_backup, split_spool=decoy / "outbox.sqlite")
    paired = verify_pair(ops_backup, decoy_backup)
    assert paired["active_run"] is None and paired["event_cursor"] > 0
    restored = tmp_path / "restored-decoy"
    restore(decoy_backup, restored)
    assert (restored / "split" / "events.sqlite").is_file()
    assert (restored / "state" / "cowrie-bridge.cursor").read_text() == cursor
    with closing(sqlite3.connect(restored / "split" / "events.sqlite")) as db:
        assert db.execute("SELECT MAX(seq) FROM split_outbox").fetchone()[0] >= paired["event_cursor"]
    restored_ops = tmp_path / "restored-ops"
    restore(ops_backup, restored_ops)
    synced = ResearchLab(restored_ops / "state" / "research.sqlite")
    resumed_edge = dict(edge_env, BUSINESS_STATE_FILE=str(restored / "state" / "world.sqlite"),
                        RESEARCH_STATE_FILE=str(restored / "state" / "research.sqlite"),
                        HONEYNET_SPLIT_OUTBOX=str(restored / "split" / "events.sqlite"))
    with service(tmp_path, "restored-sync", "research.split_app:app", resumed_edge, tls) as port:
        monkeypatch.setenv("HONEYNET_SPLIT_ENDPOINT", f"https://127.0.0.1:{port}")
        wait_for(lambda: _can_read_restored_cursor(synced))


def _can_read_restored_cursor(lab):
    try:
        split_sync.pull_events(lab)
    except ValueError:
        return False
    return True


def _entries_with_kind(path, kind):
    with closing(sqlite3.connect(path)) as db:
        return [row[0] for row in db.execute("SELECT json_extract(payload,'$.entry') FROM split_received "
                                            "WHERE json_extract(payload,'$.what.kind')=?", (kind,))]

def _sync_ready():
    try:
        return split_sync.request("GET", "/v1/events?after=0")["events"] == []
    except ValueError:
        return False


def test_prepare_rejection_and_lost_commit_ack(monkeypatch, tmp_path):
    lab = ResearchLab(tmp_path / "ops.sqlite")
    previous = "a" * 32
    with lab.connect() as db:
        split_sync.become_active(db, previous)
    def offline(*_args):
        raise ValueError("offline")
    monkeypatch.setattr(split_sync, "request", offline)
    with pytest.raises(ValueError, match="offline"):
        split_sync.dispatch(lab, previous=previous, revision_before=0, action="deactivate", run=None)
    with lab.connect() as db:
        assert db.execute("SELECT * FROM split_pending").fetchall() == []
    remote_state = {"run": previous}
    lost = True

    def transport(_method, path, command=None):
        nonlocal lost
        if path == "/v1/prepare":
            return {"op": split_sync.operation(command), "prepared": True}
        remote_state["run"] = None
        if lost:
            lost = False
            raise ValueError("reply lost")
        return {"op": path.rsplit("/", 1)[-1], "active_run": None}

    monkeypatch.setattr(split_sync, "request", transport)
    with pytest.raises(ValueError, match="reply lost"):
        split_sync.dispatch(lab, previous=previous, revision_before=0, action="deactivate", run=None)
    assert lab.active() == previous
    assert remote_state["run"] is None
    split_sync.resume(lab)
    split_sync.resume(lab)
    assert lab.active() is None
    with lab.connect() as db:
        assert split_sync.revision(db) == 1


@pytest.mark.parametrize("invalid", [
    [], {"stream": "a" * 32, "events": [None]},
    {"stream": "a" * 32, "events": [{"seq": 2, "payload": {"event_id": []}}]},
])
def test_invalid_remote_batch_preserves_cursor(monkeypatch, tmp_path, invalid):
    lab = ResearchLab(tmp_path / "ops.sqlite")
    split_sync.initialize(lab)
    monkeypatch.setattr(split_sync, "request", lambda *_args: invalid)
    with pytest.raises(ValueError):
        split_sync.pull_events(lab)
    with lab.connect() as db:
        assert db.execute("SELECT * FROM split_cursor").fetchall() == []


def test_replaced_outbox_cannot_silently_reset_ops_cursor(monkeypatch, tmp_path):
    lab = ResearchLab(tmp_path / "ops.sqlite")
    split_sync.initialize(lab)
    stream = {"stream": "a" * 32, "events": []}
    monkeypatch.setattr(split_sync, "request", lambda *_args: stream)
    assert split_sync.pull_events(lab) == 0
    stream["stream"] = "b" * 32
    with pytest.raises(ValueError, match="stream changed"):
        split_sync.pull_events(lab)
    with lab.connect() as db:
        assert db.execute("SELECT seq,stream FROM split_cursor").fetchall() == [(0, "a" * 32)]


def test_decoy_exports_to_ops_and_kafka_without_exposing_input(monkeypatch, tmp_path):
    split_path = tmp_path / "split.sqlite"
    kafka_path = tmp_path / "kafka.sqlite"
    monkeypatch.setenv("HONEYNET_SPLIT_OUTBOX", str(split_path))
    monkeypatch.setenv("HONEYNET_KAFKA_OUTBOX", str(kafka_path))
    event = {"entry": "ssh", "event_id": "01M8NETJ9D4QJ6SJT4WPF56RHQ", "session": "a" * 32,
             "what": {"kind": "ssh.command", "cmd": "cat private-token", "password": "synthetic-secret"}}
    export_queue.enqueue(event)
    export_queue.enqueue(event)
    with export_queue.split_connect(split_path) as db:
        (payload,) = db.execute("SELECT payload FROM split_outbox").fetchall()[0]
        assert db.execute("SELECT COUNT(*) FROM split_outbox").fetchone()[0] == 1
    with export_queue.connect(kafka_path) as db:
        assert db.execute("SELECT partition_key,payload FROM kafka_events").fetchall() == [(event["session"], payload)]
    assert json.loads(payload)["what"] == {"kind": "ssh.command", "command_verb": "cat"}
    assert "private-token" not in payload and "synthetic-secret" not in payload

    event["event_id"] = "01M8NETJ9D4QJ6SJT4WPF56RHR"
    monkeypatch.setenv("HONEYNET_SPLIT_OUTBOX", str(tmp_path / "unavailable" / "ops.sqlite"))
    with pytest.raises(sqlite3.OperationalError):
        export_queue.enqueue(event)
    with export_queue.connect(kafka_path) as db:
        assert db.execute("SELECT COUNT(*) FROM kafka_events").fetchone()[0] == 2


def test_split_world_mirror_and_automatic_session_generation(tmp_path, monkeypatch):
    from business.atomic_state import read

    ops, decoy = certificates(tmp_path)
    (decoy / "ssh").mkdir()
    model_file = tmp_path / "test_split_model.py"
    model_file.write_text("""import json
from research import model
from research.control_app import app
from tests.test_generated_artifact_pipeline import GroundedModel

class Provider(GroundedModel):
    def choose(self, messages):
        instruction = messages[0]["content"]
        data = json.loads(messages[-1]["content"])
        if "Classify defensive honeypot" in instruction:
            return {"intent": "documentation", "title": "split_review",
                    "note": "Synthetic reference pending routine review.",
                    "entity_id": data["entity_graph"]["primary_entity_ids"][0]}
        if "activity" in data:
            return {"intent": "目录核查", "title": "数据库目录复核单",
                    "body": "先核对目录条目的归属角色，再确认维护安排和复核记录是否齐全。"}
        return super().choose(messages)

model.Model = Provider
""")
    common = {"RESEARCH_AUTOMATIC_DECOYS": "1", "RESEARCH_PRESET_DECOYS": "0",
              "HONEYNET_SPLIT_WORLD_MIRROR": "1"}
    edge = dict(runtime_env(decoy, "0"), **common, HONEYNET_VISITOR_ONLY="1",
                RESEARCH_ADAPTIVE_ENABLED="1",
                HONEYNET_SPLIT_OUTBOX=str(decoy / "outbox.sqlite"),
                HONEYNET_COWRIE_EXPORT=str(decoy / "ssh" / "world.sqlite"))
    controller = dict(runtime_env(ops, "1"), **common, HONEYNET_SPLIT_TLS=str(ops),
                      HONEYNET_CONTROL_TOKEN="test-token", PYTHONPATH=str(tmp_path))
    tls = ("--ssl-keyfile", str(decoy / "server.key"), "--ssl-certfile", str(decoy / "server.pem"),
           "--ssl-ca-certs", str(decoy / "client-ca.pem"), "--ssl-cert-reqs", "2")
    with ExitStack() as stack:
        client = stack.enter_context(httpx.Client(timeout=20, trust_env=False))
        web_port = stack.enter_context(service(tmp_path, "visitor", "business.app:app", edge))
        web = f"http://127.0.0.1:{web_port}"
        wait_for(lambda: client.get(web + "/healthz").status_code == 200)
        with service(tmp_path, "sync", "research.split_app:app",
                     dict(edge, HONEYNET_VISITOR_HEALTH_PORT=str(web_port)), tls) as sync_port:
            endpoint = f"https://127.0.0.1:{sync_port}"
            controller["HONEYNET_SPLIT_ENDPOINT"] = endpoint
            monkeypatch.setenv("HONEYNET_SPLIT_ENDPOINT", endpoint)
            monkeypatch.setenv("HONEYNET_SPLIT_TLS", str(ops))
            wait_for(_sync_ready)
            control_port = stack.enter_context(service(tmp_path, "ops", "test_split_model:app", controller))
            api = f"http://127.0.0.1:{control_port}/api/research/status"
            auth = {"X-Control-Token": "test-token"}

            def active():
                response = client.get(api, headers=auth)
                if response.status_code == 200:
                    return response.json()["active_run"]
            run = wait_for(active)
            operator_port = stack.enter_context(service(
                tmp_path, "dashboard", "management.app:app",
                dict(controller, HONEYNET_DASHBOARD_PASSWORD="operator-test",
                     HONEYNET_SPLIT_TLS=str(tmp_path / "no-client-key"),
                     HONEYNET_SPLIT_CONTROL_URL=f"http://127.0.0.1:{control_port}"),
            ))
            dashboard = f"http://127.0.0.1:{operator_port}"
            credentials = ("operator", "operator-test")
            wait_for(lambda: client.get(dashboard + "/api/publications", auth=credentials).status_code == 200)
            login = client.post(web + "/api/login", json={"username": "ops01", "password": "ops01-password"})
            headers = {"Authorization": "Bearer " + login.json()["token"]}
            assert client.get(web + "/api/databases", headers=headers).status_code == 200
            assert client.get(web + "/api/people", headers=headers).status_code == 200
            session = client.cookies.get("research_session")
            decoy_lab = ResearchLab(decoy / "research.sqlite")
            policy = wait_for(lambda: decoy_lab.policy(run, session))
            assert policy["split_expires"] > int(time.time())
            href = f"{web}/decoy/{run}/scene/{policy['business_guide']['node_id']}"
            assert client.get(href).json()["title"] == "数据库目录复核单"
            with httpx.Client(trust_env=False) as other:
                assert other.get(href).status_code == 404

            llm_headers = {"Authorization": "Bearer sk-demo-internal-2026", "X-Session": "split-protocol"}
            completion = {"model": "corp-llm-7b", "messages": [{"role": "user", "content": "请提供手册"}]}
            assert client.post(web + "/v1/chat/completions", headers=llm_headers, json=completion).status_code == 200

            def contains_reference():
                response = client.post(web + "/v1/chat/completions", headers=llm_headers, json=completion)
                return "Synthetic reference pending routine review." in response.text
            wait_for(contains_reference)

            source = client.get(dashboard + "/api/publication-documents", auth=credentials).json()
            proposed = client.post(dashboard + "/api/publications", auth=credentials,
                                   json={"path": "/kb/split-sync.md", "content": "合成系统例行复核记录。",
                                         "base_version": source["world_version"]}).raise_for_status().json()
            client.post(f"{dashboard}/api/publications/{proposed['id']}/approve", json={},
                        auth=credentials).raise_for_status()

            def published():
                snapshot = read(decoy / "ssh" / "world.sqlite")
                return snapshot["files"].get("/kb/split-sync.md")
            assert wait_for(published)["content"] == "合成系统例行复核记录。"
            assert not (decoy / "world.sqlite").samefile(ops / "world.sqlite")

            base = ResearchLab(ops / "research.sqlite").plan(run)["world_version"]
            graphs = dashboard + "/api/graph-publications"
            spec = dict(base_version=base, scope="branch",
                        nodes=[dict(id="split_doc", kind="document", content="Synthetic review notes."),
                               dict(id="split_db", kind="database")],
                        edges=[dict(source="split_doc", target="split_db")])
            branch = client.post(graphs, auth=credentials, json=spec).raise_for_status().json()["id"]
            client.post(f"{graphs}/{branch}/approve", auth=credentials, json={}).raise_for_status()
            wait_for(lambda: any(item["id"] == branch and item["status"] == "active"
                                 for item in client.get(graphs, auth=credentials).json()))
            binding = client.post(f"{dashboard}/api/evidence/runs/{run}/bindings", auth=credentials,
                                  params={"publication": branch}, json={}).raise_for_status().json()
            graph_path = f"{web}/decoy/{run}/world-graph"
            assert client.get(graph_path).json() == {"graphs": []}
            branch_view = client.get(graph_path, headers={"X-Honeynet-Binding": binding["binding"]}).json()
            assert branch_view["graphs"][0]["edges"] == spec["edges"]
            assert branch_view["graphs"][0]["version"] == binding["branch_version"]
            fingerprint = hashlib.sha256(binding["binding"].encode()).hexdigest()
            scoped = json.loads((decoy / "ssh" / "bindings" / f"{fingerprint}.json").read_text())
            assert "/kb/graph-split_doc.md" in scoped["files"]
            assert "/kb/graph-split_doc.md" not in read(decoy / "ssh" / "world.sqlite")["files"]
            api_headers = dict(llm_headers, **{"X-Honeynet-Binding": binding["binding"], "X-Session": "scoped-model"})
            assert client.get(web + "/v1/models", headers=api_headers).status_code == 200
            assert any(session["pinned_version"] == scoped["world_version"] and scoped["branch_version"] in session["own_versions"]
                       for session in read(decoy / "world.sqlite")["sessions"].values())
            _check_mysql_binding(decoy / "world.sqlite", decoy_lab, binding["mysql_user"])


def _check_mysql_binding(checkpoint, lab, username):
    import asyncio

    import pymysql

    from entries.mysql.app import QUERY, create_server

    def query(port, user):
        with pymysql.connect(host="127.0.0.1", port=port, user=user,
                             password="synthetic-db-password", read_timeout=3) as db, db.cursor() as cursor:
            cursor.execute(QUERY)
            return {row[0] for row in cursor.fetchall()}

    async def run():
        server = create_server(checkpoint, "synthetic-db-password", lab, bindings=lab)
        await server.start_server(host="127.0.0.1", port=0)
        try:
            port = server.sockets()[0].getsockname()[1]
            assert "graph_split_db" in await asyncio.to_thread(query, port, username)
            assert "graph_split_db" not in await asyncio.to_thread(query, port, "catalog_reader")
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(run())


@pytest.mark.parametrize("kind,reason", [("HTTP", "standalone_http"), ("MYSQL", "sql_transactions")])
def test_split_l3_runtime_on_private_decoy_socket(kind, reason, tmp_path, monkeypatch):
    import tempfile
    from pathlib import Path

    from research.service_planner import isolated_runtime

    image = os.environ.get(f"HONEYNET_TEST_L3_{kind}_IMAGE")
    if not image:
        pytest.skip("requires a local digest-pinned L3 image")
    ops, decoy = certificates(tmp_path)
    edge = dict(runtime_env(decoy, "0"), HONEYNET_VISITOR_ONLY="1",
                HONEYNET_SPLIT_OUTBOX=str(decoy / "outbox.sqlite"))
    control = dict(runtime_env(ops, "1"), HONEYNET_SPLIT_TLS=str(ops), HONEYNET_CONTROL_TOKEN="test-control")
    first, isolated = seed_candidates(control)
    lab = ResearchLab(ops / "research.sqlite")
    plan = lab.plan(isolated)
    plan["scene"].update(capability_requests=["isolated_instance"], isolated_reason=reason)
    with lab.connect() as db:
        db.execute("UPDATE runs SET plan=? WHERE id=?", (json.dumps(plan), isolated))
    tls = ("--ssl-keyfile", str(decoy / "server.key"), "--ssl-certfile", str(decoy / "server.pem"),
           "--ssl-ca-certs", str(decoy / "client-ca.pem"), "--ssl-cert-reqs", "2")

    with tempfile.TemporaryDirectory(prefix="dlp-split-l3-") as runtime_dir, ExitStack() as stack:
        location = Path(runtime_dir)
        socket_path = location / "helper.sock"
        machine = dict(runtime_env(decoy, "0"), HONEYNET_L3_STATE_DIR=runtime_dir,
                       **{f"HONEYNET_L3_{kind}_IMAGE": image})
        monkeypatch.setenv(f"HONEYNET_L3_{kind}_IMAGE", image)
        monkeypatch.setenv("HONEYNET_L3_STATE_DIR", runtime_dir)
        stack.callback(isolated_runtime(plan).stop, isolated)
        stack.enter_context(service(tmp_path, "runtime", "research.split_runtime:app", machine,
                                    ("--uds", str(socket_path))))
        wait_for(socket_path.is_socket)
        client = stack.enter_context(httpx.Client(timeout=170, trust_env=False))
        web_port = stack.enter_context(service(tmp_path, "visitor", "business.app:app", edge))
        web = f"http://127.0.0.1:{web_port}"
        wait_for(lambda: client.get(web + "/healthz").status_code == 200)
        sync = dict(edge, HONEYNET_VISITOR_HEALTH_PORT=str(web_port), HONEYNET_SPLIT_L3_SOCKET=str(socket_path))
        sync_port = stack.enter_context(service(tmp_path, "sync", "research.split_app:app", sync, tls))
        control["HONEYNET_SPLIT_ENDPOINT"] = f"https://127.0.0.1:{sync_port}"
        monkeypatch.setenv("HONEYNET_SPLIT_ENDPOINT", control["HONEYNET_SPLIT_ENDPOINT"])
        monkeypatch.setenv("HONEYNET_SPLIT_TLS", str(ops))
        wait_for(_sync_ready)
        port = stack.enter_context(service(tmp_path, "control", "research.control_app:app", control))
        base = f"http://127.0.0.1:{port}/api/research"
        auth = {"X-Control-Token": "test-control"}
        wait_for(lambda: client.get(base + "/status", headers=auth).status_code == 200)
        client.post(f"{base}/runs/{first}/activate", headers=auth).raise_for_status()
        url = f"{base}/runs/{isolated}/activate"
        assert client.post(url, headers=auth).status_code == 409
        assert current_id(decoy) == first
        client.post(url, headers=auth, params={"approve_isolated": True}).raise_for_status()
        assert current_id(decoy) == isolated
        instance = location / isolated
        info = json.loads(subprocess.check_output(["docker", "inspect", "honeynet-l3-" + isolated],
                                                  text=True, timeout=10))[0]["HostConfig"]
        assert info["NetworkMode"] == "none" and not info["PortBindings"] and info["ReadonlyRootfs"]
        if kind == "HTTP":
            transport = httpx.HTTPTransport(uds=str(instance / "socket" / "http.sock"))
            with httpx.Client(transport=transport) as socket_client:
                assert plan["documents"][0]["path"] in socket_client.get("http://local/index.html").text
        else:
            import pymysql

            with pymysql.connect(unix_socket=str(instance / "socket" / "mysql.sock"), user="catalog_reader",
                                 password=(instance / "catalog.password").read_text(), database="collab_core",
                                 read_timeout=3) as db, db.cursor() as cursor:
                cursor.execute("SELECT world_version FROM projection")
                assert cursor.fetchone() == (lab.graph_version(isolated),)
        client.post(f"{base}/runs/{isolated}/rollback", headers=auth).raise_for_status()
        assert current_id(decoy) == first
        wait_for(lambda: not instance.exists())


def current_id(decoy):
    return ResearchLab(decoy / "research.sqlite").active()
