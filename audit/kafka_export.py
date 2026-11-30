"""Optional Kafka producer. Broker acknowledgements advance the durable queue."""

import argparse
import fcntl
import json
import logging
import os
from pathlib import Path
from time import sleep, time

from audit.export_queue import BATCH_LIMIT, connect


RETRY_SECONDS = 2
QUEUE_TIMEOUT = 1
SEVEN_DAYS = 7 * 24 * 60 * 60


def produce_batch(path, topic, producer):
    with connect(path, QUEUE_TIMEOUT) as db:
        rows = db.execute("SELECT event_id,partition_key,payload FROM kafka_events WHERE sent_at IS NULL "
                          "ORDER BY rowid LIMIT ?", (BATCH_LIMIT,)).fetchall()
    acknowledged = []

    def delivered(error, message):
        if error is None:
            acknowledged.append(json.loads(message.value())["event_id"])

    for _, key, payload in rows:
        producer.produce(topic, key=key, value=payload, on_delivery=delivered)
    if rows:
        producer.flush()
    if acknowledged:
        with connect(path, QUEUE_TIMEOUT) as db:
            now = int(time())
            db.executemany("UPDATE kafka_events SET sent_at=? WHERE event_id=?",
                           ((now, identifier) for identifier in acknowledged))
            db.execute("DELETE FROM kafka_events WHERE sent_at<?", (now - SEVEN_DAYS,))
    return len(rows), len(acknowledged)


def producer_configuration(settings):
    protocol = settings.get("security.protocol", "SSL").upper()
    if protocol not in {"SSL", "SASL_SSL"}:
        raise ValueError("Kafka requires TLS")
    if not isinstance(settings.get("bootstrap.servers"), str) or not settings["bootstrap.servers"].strip():
        raise ValueError("Missing Kafka brokers")
    # Preserve TLS verification and bound a batch even if the cluster is unreachable.
    return {**settings, "security.protocol": protocol, "enable.ssl.certificate.verification": True,
            "ssl.endpoint.identification.algorithm": "https", "enable.idempotence": True,
            "message.timeout.ms": 5000, "acks": "all", "log_level": 0}


def main():
    from confluent_kafka import KafkaException, Producer
    from sqlite3 import Error as StateError

    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Send one batch and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    path = Path(os.environ["HONEYNET_KAFKA_OUTBOX"])
    config = Path(os.environ.get("HONEYNET_KAFKA_CLIENT_CONFIG", "/kafka/client.json"))
    topic = os.environ.get("HONEYNET_KAFKA_TOPIC", "honeynet.events.v1")
    producer = Producer(producer_configuration(json.loads(config.read_text())))
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        retrying = False
        while True:
            try:
                waiting, sent = produce_batch(path, topic, producer)
                failed = waiting > sent
            except (OSError, StateError, KafkaException, BufferError):
                failed, waiting = True, 0
            if failed != retrying:
                if failed:
                    logging.warning("Kafka did not acknowledge the batch; local events are retained")
                else:
                    logging.info("Kafka queue delivery recovered")
                retrying = failed
            if args.once:
                return int(failed)
            if failed or waiting < BATCH_LIMIT:
                sleep(RETRY_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
