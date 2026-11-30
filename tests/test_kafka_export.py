import json
import sqlite3

import pytest

from audit import export_queue
from audit.kafka_export import produce_batch, producer_configuration
from entries.cowrie.bridge import convert


def test_cowrie_reread_and_queue_keep_event_identity(tmp_path, monkeypatch):
    source = {"eventid": "cowrie.login.failed", "timestamp": "2026-11-30T10:00:00.123456Z",
              "session": "dc0a11a57012", "username": "root", "password": "reject-this-test",
              "src_ip": "192.0.2.31", "src_port": 41000, "dst_port": 2222}
    first = convert(source, 0, "ssh-test", "web01")
    reread = convert(dict(reversed(list(source.items()))), 500, "ssh-test", "web01")
    assert first["event_id"] == reread["event_id"]
    assert convert(source, 0, "other-sensor", "web01")["event_id"] != first["event_id"]
    later = dict(source, timestamp="2026-11-30T10:00:00.123457Z")
    assert convert(later, 0, "ssh-test", "web01")["event_id"] != first["event_id"]

    path = tmp_path / "queue.sqlite"
    monkeypatch.setenv("HONEYNET_KAFKA_OUTBOX", str(path))
    export_queue.enqueue(first)
    export_queue.enqueue(reread)
    with sqlite3.connect(path) as db:
        payload, = db.execute("SELECT payload FROM kafka_events").fetchone()
        assert db.execute("SELECT count(*) FROM kafka_events").fetchone() == (1,)
    assert "reject-this-test" not in payload and "cred_hash" not in payload
    assert json.loads(payload)["src"]["ip"] == "192.0.2.0/24"


def test_batch_keeps_unacknowledged_rows_after_a_producer_restart(tmp_path, monkeypatch):
    class Producer:
        def __init__(self, failure):
            self.failure = failure
            self.items = []

        def produce(self, topic, *, key, value, on_delivery):
            assert topic == "honeynet.events.v1" and key == "abcd1234abcd1234abcd1234abcd1234"
            self.items.append((value, on_delivery))

        def flush(self):
            for payload, delivered in self.items:
                class Message:
                    def value(self):
                        return payload.encode()
                delivered(self.failure, Message())

    path = tmp_path / "queue.sqlite"
    monkeypatch.setenv("HONEYNET_KAFKA_OUTBOX", str(path))
    export_queue.observation("mysql", "mysql.query", "abcd1234abcd1234abcd1234abcd1234",
                             activity="list_catalog", outcome="accepted", sql="omit-this-raw-query")
    failed, healthy = Producer("timeout"), Producer(None)
    assert produce_batch(path, "honeynet.events.v1", failed) == (1, 0)
    assert produce_batch(path, "honeynet.events.v1", healthy) == (1, 1)
    assert produce_batch(path, "honeynet.events.v1", healthy) == (0, 0)
    assert json.loads(healthy.items[0][0]) == json.loads(failed.items[0][0])
    assert "omit-this-raw-query" not in healthy.items[0][0]


def test_tls_verification_cannot_be_disabled_in_client_configuration():
    with pytest.raises(ValueError, match="requires TLS"):
        producer_configuration({"bootstrap.servers": "broker:9092", "security.protocol": "PLAINTEXT"})
    settings = producer_configuration({"bootstrap.servers": "broker:9093", "security.protocol": "SASL_SSL",
                                       "enable.ssl.certificate.verification": False,
                                       "ssl.endpoint.identification.algorithm": "none"})
    assert settings["enable.ssl.certificate.verification"] is True
    assert settings["ssl.endpoint.identification.algorithm"] == "https"
    assert settings["enable.idempotence"] and settings["acks"] == "all"


def test_plaintext_requires_opt_in_and_uses_swarm_defaults(monkeypatch):
    monkeypatch.setattr("audit.kafka_export.gethostname", lambda: "lab-exporter")
    settings = {"bootstrap.servers": "kafka.lab.example:94", "security.protocol": "plaintext",
                "acks": "1", "enable.idempotence": False}
    config = producer_configuration(settings, allow_plaintext=True)
    assert config["security.protocol"] == "PLAINTEXT"
    assert config["acks"] == "all" and config["enable.idempotence"] is True
    assert config["linger.ms"] == 50 and config["compression.type"] == "lz4"
    assert config["client.id"] == "swarm-lab-exporter"
    assert "enable.ssl.certificate.verification" not in config
    explicit = producer_configuration(dict(settings, **{"client.id": "swarm-honeynet"}),
                                      allow_plaintext=True)
    assert explicit["client.id"] == "swarm-honeynet"
    with pytest.raises(ValueError, match="requires TLS"):
        producer_configuration(dict(settings, **{"security.protocol": "SASL_PLAINTEXT"}),
                               allow_plaintext=True)
