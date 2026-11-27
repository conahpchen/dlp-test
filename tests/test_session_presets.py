import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from business import app as visitor
from generation.preset_catalog import observe_ssh as observe
from research import presets
from research.api import current_lab
from research.model import ModelResponseError
from research.worker import process_one
from tests.test_generative_research import SceneModel


def _test_client(monkeypatch, tmp_path):
    monkeypatch.setenv("BUSINESS_STATE_FILE", str(tmp_path / "world.sqlite"))
    monkeypatch.setenv("RESEARCH_STATE_FILE", str(tmp_path / "research.sqlite"))
    monkeypatch.setenv("RESEARCH_PRESET_DECOYS", "1")
    monkeypatch.setenv("RESEARCH_ASYNC_ADAPTATION", "1")
    monkeypatch.setattr(visitor, "_engine", None)
    monkeypatch.setattr(visitor, "_audit_rows", [])
    client = TestClient(visitor.app)
    response = client.post("/api/login", json={"username": "ops01", "password": "ops01-password"})
    assert response.status_code == 200
    client.headers["Authorization"] = "Bearer " + response.json()["token"]
    return client


def test_web_preset_available_when_no_model_or_active_run(monkeypatch, tmp_path):
    client = _test_client(monkeypatch, tmp_path)
    assert current_lab().active() is None
    assert "Link" not in client.get("/api/documents").headers
    response = client.get("/api/documents")
    link = response.headers["link"].split(">")[0][1:]
    assert TestClient(visitor.app).get(link).status_code == 404
    html = client.get(link, headers={"Accept": "text/html"})
    assert html.status_code == 200 and "01:12 WARN" in html.text
    assert client.get(link).json()["title"] == "任务运行记录"
    assert presets.metrics(current_lab())[0]["opened"] == 1


@pytest.mark.parametrize("model_available", (False, True))
def test_web_preset_waits_for_continuation_then_preserves_original(monkeypatch, tmp_path, model_available):
    client = _test_client(monkeypatch, tmp_path)
    lab = current_lab()
    run = lab.create(visitor.get_engine().world, "plain", model=SceneModel())["run_id"]
    lab.activate(run)
    client.get("/api/documents")
    link = client.get("/api/documents").headers["link"].split(">")[0][1:]
    with lab.connect(write=False) as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='adaptation_jobs'").fetchone() is None
    original = client.get(link).json()
    client.get("/api/documents")  # A repeat of covered material has no new objective.
    assert presets.metrics(lab)[0]["queued"] == 0
    client.get("/api/databases")
    client.get("/api/databases")
    with lab.connect(write=False) as db:
        assert db.execute("SELECT revision FROM adaptation_jobs").fetchall() == [(1,)]
    assert presets.metrics(lab)[0]["continued"] == 1

    class GuideModel:
        name = "deterministic-guide"

        def choose(self, messages):
            if not model_available:
                raise ModelResponseError("Failed to produce structured output")
            if "Independently review" in messages[0]["content"]:
                return {"accepted": True, "issues": []}
            context = json.loads(messages[-1]["content"])
            assert context["activity"] == "read_database_catalog"
            return {"intent": "目录核查", "title": "数据库目录复核单",
                    "body": "先核对目录条目的归属角色，再确认复核记录是否齐全。"}

    assert process_one(lab, GuideModel())
    current = client.get(link).json()
    if model_available:
        extra, = current.pop("links")
        assert client.get(extra["href"]).json()["title"] == "数据库目录复核单"
    assert current == original
    with lab.connect(write=False) as db:
        decision = db.execute("SELECT payload FROM decisions ORDER BY id DESC").fetchone()[0]
    assert json.loads(decision)["status"] == ("applied" if model_available else "rejected")



def test_ssh_events_queue_after_open_and_pin_the_protocol_world(monkeypatch, tmp_path):
    monkeypatch.setenv("RESEARCH_STATE_FILE", str(tmp_path / "research.sqlite"))
    lab = current_lab()
    emitted = []

    class TerminalFS:
        dws_hostname = "web01"
        dws_world_version = 17
        files = {}

        def exists(self, path):
            return path in self.files

        def isfile(self, path):
            return path in self.files

        def isdir(self, path):
            return path in {"/etc", "/var/log"}

        def realpath(self, path):
            return path

        def mkfile(self, path, *_args):
            self.files[path] = {}

        def getfile(self, path):
            return self.files[path]

    def dispatch(_name, _message, **fields):
        emitted.append(fields)
        presets.record_ssh(lab, dict(session="a1b2c3d4e5f6", **fields), generate=True)

    transport = SimpleNamespace(events=SimpleNamespace(dispatch=dispatch))
    terminal = SimpleNamespace(fs=TerminalFS(), cwd="/", getProtoTransport=lambda: transport)
    cat = type("command_cat", (), {})
    observe(terminal, cat, ("/etc/current.conf",), "content")
    assert not terminal.fs.files
    observe(terminal, cat, ("/var/log/current.log",), "content")
    path = "/var/log/maintenance-reference.log"
    original = terminal.fs.getfile(path)["content"]
    assert b"web01" in original
    observe(terminal, cat, ("/var/log/retry.log",), "content")
    assert presets.metrics(lab)[0]["queued"] == 0
    observe(terminal, cat, (path,), "content")
    observe(terminal, cat, ("/var/log/retry.log",), "content")
    observe(terminal, cat, ("/var/log/other.log",), "content")
    assert [event["stage"] for event in emitted] == ["offered", "opened", "continued"]
    assert terminal.fs.getfile(path)["content"] == original
    with lab.connect(write=False) as db:
        assert db.execute("SELECT world_version,history FROM protocol_decoys").fetchone() == (17, '["inspect_logs"]')
