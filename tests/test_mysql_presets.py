import asyncio
import json

import pymysql
import pytest

from business.enterprise import enrich_seed
from business.storage import persist
from dws.world import World
from entries.mysql.app import QUERY, create_server
from replay.engine import Engine
from research import artifacts, presets, protocol_decoys
from research.lab import ResearchLab
from research.warm_mysql import REFERENCE_QUERY


def test_mysql_preset_is_session_bound_and_model_starts_after_read_and_followup(demo_seed, tmp_path, monkeypatch):
    monkeypatch.setenv("HONEYNET_ALERTS_FILE", str(tmp_path / "alerts.sqlite"))
    monkeypatch.setenv("RESEARCH_PRESET_DECOYS", "1")
    monkeypatch.setenv("RESEARCH_AUTOMATIC_DECOYS", "1")
    monkeypatch.setenv("RESEARCH_UNIFIED_PUBLICATION", "1")
    monkeypatch.setenv("HONEYNET_WARM_MYSQL", "0")
    checkpoint = tmp_path / "world.sqlite"
    monkeypatch.setenv("BUSINESS_STATE_FILE", str(checkpoint))
    world = World(enrich_seed(demo_seed))
    engine = Engine(world)
    base = world.meta["world_version"]
    persist(engine, [], [])
    lab = ResearchLab(tmp_path / "research.sqlite")

    class GroundedModel:
        def choose(self, messages):
            context = json.loads(messages[-1]["content"])
            assert context["activities"] == ["list_catalog"]
            return {"intent": "catalog", "title": "catalog_review", "note": "目录例行复核。",
                    "entity_id": context["entity_graph"]["primary_entity_ids"][0]}

    def check(port):
        def connect():
            return pymysql.connect(host="127.0.0.1", port=port, user="catalog_reader", password="test-only",
                                   connect_timeout=3, read_timeout=3, write_timeout=3)

        with connect() as first, first.cursor() as cursor, connect() as second, second.cursor() as other:
            cursor.execute(QUERY)
            cursor.execute(QUERY)
            with pytest.raises(pymysql.MySQLError):
                cursor.execute(REFERENCE_QUERY)
            cursor.execute("SHOW TABLES FROM collab_core")
            assert ("reference_maintenance",) in cursor.fetchall()
            with pytest.raises(pymysql.MySQLError):
                other.execute(REFERENCE_QUERY)
            cursor.execute(QUERY)
            assert not protocol_decoys.process_one(lab, GroundedModel())
            cursor.execute(REFERENCE_QUERY)
            original = cursor.fetchone()
            assert original[0] == "collab_core" and original[2] == base
            cursor.execute(REFERENCE_QUERY)
            assert cursor.fetchall() == (original,)
            assert not protocol_decoys.process_one(lab, GroundedModel())

            cursor.execute(QUERY)
            cursor.execute(QUERY)
            assert protocol_decoys.process_one(lab, GroundedModel())
            assert not protocol_decoys.process_one(lab, GroundedModel())
            cursor.execute(REFERENCE_QUERY)
            assert cursor.fetchall() == (original,)

            artifacts.apply_next(lab, engine, lambda runtime: persist(runtime, [], []))
            cursor.execute(REFERENCE_QUERY)
            assert cursor.fetchall() == (original, ("catalog_review", "目录例行复核。", base + 1))
            with pytest.raises(pymysql.MySQLError):
                other.execute(REFERENCE_QUERY)
            assert [(row["offered"], row["opened"], row["continued"], row["queued"])
                    for row in presets.metrics(lab)] == [(1, 1, 1, 1)]

    async def run():
        server = create_server(checkpoint, "test-only", bindings=lab)
        await server.start_server(host="127.0.0.1", port=0)
        try:
            await asyncio.to_thread(check, server.sockets()[0].getsockname()[1])
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(run())
