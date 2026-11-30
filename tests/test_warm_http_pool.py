from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from research import warm_pool
from research.lab import ResearchLab
from research.presets import _key
from research.warm_http_app import app


def _preset(db, index, now):
    identifier, session = f"{index:032x}", f"{index + 10:032x}"
    db.execute("INSERT INTO preset_sessions(entry,session_key,identifier,topic,world_version,written_ms,"
               "offered_ms,opened_ms,content) VALUES ('web',?,?,'logs',17,?,?,?,?)",
               (_key(session), identifier, now, now, now, f"合成的会话资料 {index}"))
    return identifier, session


def _heartbeat(tmp_path, now):
    for slot in warm_pool.SLOTS:
        directory = tmp_path / slot
        directory.mkdir(exist_ok=True)
        (directory / "ready").write_text(str(now), encoding="ascii")


def test_warm_lease_is_private_concurrent_and_reusable(monkeypatch, tmp_path):
    lab = ResearchLab(tmp_path / "research.sqlite")
    now = [1_000_000]
    monkeypatch.setattr(warm_pool, "_now", lambda: now[0])
    monkeypatch.setenv("HONEYNET_WARM_HTTP", "1")
    monkeypatch.setenv("HONEYNET_WARM_HTTP_STATE", str(tmp_path))
    _heartbeat(tmp_path, now[0])
    with lab.connect() as db:
        first, second, waiting = [_preset(db, index, now[0]) for index in (1, 2, 3)]
    assert warm_pool.metrics(lab)["available"] == 2
    assert warm_pool.grant(lab, first[0], second[1]) is None
    with ThreadPoolExecutor(2) as workers:
        grants = list(workers.map(lambda owner: warm_pool.grant(lab, *owner), (first, second)))
    assert {item["slot"] for item in grants} == set(warm_pool.SLOTS)
    assert warm_pool.grant(lab, *first) == grants[0]
    assert warm_pool.grant(lab, *waiting) == {}
    assert warm_pool.fallback(lab, *waiting, "")["content"] == "合成的会话资料 3"
    assert warm_pool.metrics(lab)["available"] == 0
    now[0] += warm_pool.LEASE_MS
    _heartbeat(tmp_path, now[0])
    replacement = warm_pool.grant(lab, *waiting)
    assert replacement and replacement["slot"] in warm_pool.SLOTS
    response = TestClient(app).get("/reference", headers={"X-Honeynet-Warm-Projection": replacement["projection"]})
    assert response.json()["content"] == "合成的会话资料 3"
    assert response.json()["data"]["world_version"] == 17


def test_warm_failure_returns_original_and_access_follows_eligible_owner(monkeypatch, tmp_path):
    lab = ResearchLab(tmp_path / "research.sqlite")
    now = [1_000_000]
    monkeypatch.setattr(warm_pool, "_now", lambda: now[0])
    monkeypatch.setenv("HONEYNET_WARM_HTTP", "1")
    monkeypatch.setenv("HONEYNET_WARM_HTTP_STATE", str(tmp_path))
    _heartbeat(tmp_path, now[0])
    with lab.connect() as db:
        owner = _preset(db, 1, now[0])
        unopened = _preset(db, 2, now[0])
        db.execute("UPDATE preset_sessions SET opened_ms=NULL WHERE identifier=?", (unopened[0],))
    assert warm_pool.grant(lab, *unopened) is None
    slot = warm_pool.grant(lab, *owner)["slot"]
    assert warm_pool.fallback(lab, owner[0], unopened[1], slot) is None
    original = warm_pool.fallback(lab, *owner, slot)
    assert original == {"title": "任务运行记录", "content": "合成的会话资料 1"}
    assert warm_pool.metrics(lab)["backend_failures"] == 1
    assert warm_pool.grant(lab, *owner)["slot"] != slot
    now[0] += warm_pool.READY_WINDOW + 1
    assert warm_pool.metrics(lab)["ready"] == 0
    assert warm_pool.grant(lab, *owner) == {}
    assert TestClient(app).get("/reference").status_code == 404
    assert TestClient(app).get("/reference", headers={"X-Honeynet-Warm-Projection": "invalid"}).status_code == 404
