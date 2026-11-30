"""Copy bounded operations records from the private decoy listener to OPS."""

import json
import os
import re
from time import time

from audit.alerts import read_alerts
from audit.employee_activity import recent_activity
from audit.http_latency import samples
from research import split_sync


def export():
    from research.api import current_lab
    from research.presets import metrics
    from research.warm_pool import metrics as pool_metrics

    lab = current_lab()
    return {
        "alerts": read_alerts(),
        "employees": recent_activity(os.environ.get("HONEYNET_EMPLOYEE_ACTIVITY_FILE")),
        "presets": metrics(lab),
        "latency": samples(),
        "warm_http": pool_metrics(lab, "http"),
        "warm_mysql": pool_metrics(lab, "mysql"),
    }


def refresh(lab):
    payload = split_sync.request("GET", "/v1/monitoring")
    if (not isinstance(payload, dict)
            or set(payload) != {"alerts", "employees", "presets", "latency", "warm_http", "warm_mysql"}
            or not isinstance(payload["alerts"], dict) or not isinstance(payload["alerts"].get("alerts"), list)
            or not isinstance(payload["employees"], list) or not isinstance(payload["presets"], list)
            or len(payload["alerts"]["alerts"]) > 100 or len(payload["employees"]) > 100
            or len(payload["presets"]) > 4):
        raise ValueError("Invalid decoy monitoring snapshot")
    latency = payload["latency"]
    if (not isinstance(latency, list) or len(latency) > 2048
            or any(not isinstance(row, list) or len(row) != 2 or type(row[0]) is not int
                   or not 100 <= row[0] <= 599 or type(row[1]) is not int or not 0 <= row[1] <= 10**14
                   for row in latency)):
        raise ValueError("Invalid decoy HTTP latency sample")
    for name in ("warm_http", "warm_mysql"):
        pool = payload[name]
        if (not isinstance(pool, dict) or type(pool.get("enabled")) is not bool
                or (pool["enabled"] and any(type(pool.get(field)) is not int or pool[field] < 0 for field in
                    ("capacity", "ready", "leased", "available", "assignments", "fallbacks", "backend_failures")))):
            raise ValueError("Invalid decoy pool metrics")
    for group, keys in ((payload["alerts"]["alerts"], ("source", "kind", "recorded_at")),
                        (payload["employees"], ("recorded_at", "username", "service", "task", "status"))):
        if any(not isinstance(item, dict) or any(not isinstance(item.get(key), str) or len(item[key]) > 160
                                                 for key in keys) for item in group):
            raise ValueError("Invalid decoy monitoring row")
    fields = ("entry", "offered", "opened", "continued", "queued", "average_ms")
    if any(not isinstance(row, dict) or not set(fields) <= row.keys()
           or row["entry"] not in ("web", "ssh", "mysql", "llm")
           or any(type(row[field]) is not int or row[field] < 0 for field in fields[1:-1])
           or row["average_ms"] is not None and type(row["average_ms"]) not in (int, float)
           for row in payload["presets"]):
        raise ValueError("Invalid decoy preset metrics")
    with lab.connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS split_monitoring (slot INTEGER PRIMARY KEY CHECK(slot=1),"
                   " checked INTEGER NOT NULL, payload TEXT NOT NULL)")
        db.execute("INSERT OR REPLACE INTO split_monitoring VALUES (1,?,?)",
                   (int(time()), json.dumps(payload)))


def snapshot():
    from research.api import current_lab

    if not split_sync.enabled():
        return None
    with current_lab().connect(write=False) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='split_monitoring'").fetchone():
            return None
        row = db.execute("SELECT checked,payload FROM split_monitoring WHERE slot=1").fetchone()
    if not row:
        return None
    return dict(json.loads(row[1]), checked=row[0])


def alerts(source=None):
    data = snapshot()
    if data is None:
        return read_alerts(source)
    value = data["alerts"]
    return {"has_data_source": bool(value.get("has_data_source")), "alerts": [
        row for row in value["alerts"] if source is None or row["source"] == source
    ]}


def publish_situation():
    from audit.situation_model import ENTRIES, SIGNALS
    from audit.situations import WINDOW, _stamp, publish_reports

    data = split_sync.request("GET", "/v1/situation")
    source, triggers = data["snapshot"], data["triggers"]
    alerts, matches = source["alerts"], source["canary_matches"]
    if alerts is not None and (not isinstance(alerts, list) or len(alerts) > 64):
        raise ValueError("Invalid remote situation alerts")
    if matches is not None and (not isinstance(matches, dict) or len(matches) > 4):
        raise ValueError("Invalid remote situation matches")
    if not isinstance(triggers, list) or len(triggers) > 100:
        raise ValueError("Invalid remote situation chains")

    def count(value):
        return type(value) is int and 0 <= value <= 10**7

    observed_alerts = [dict(entry=row["entry"], kind=row["kind"], count=row["count"]) for row in alerts or ()
                       if isinstance(row, dict) and row.get("entry") in ENTRIES and row.get("kind") in SIGNALS
                       and count(row.get("count"))]
    observed_matches = {entry: value for entry, value in (matches or {}).items()
                        if entry in ENTRIES and count(value)}
    verified = [(run, marker, targets) for run, marker, targets in triggers
                if re.fullmatch("[a-f0-9]{32}", run) and re.fullmatch("[a-f0-9]{64}", marker)
                and type(targets) is int and 2 <= targets <= len(ENTRIES)]
    now = int(time())
    observation = dict(snapshot={"generated_at": _stamp(now), "window_start": _stamp(now - WINDOW),
                                 "alerts": observed_alerts if alerts is not None else None,
                                 "canary_matches": observed_matches if matches is not None else None},
                       triggers=verified)
    return publish_reports(now, observation=observation)
