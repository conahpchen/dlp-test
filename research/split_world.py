"""Mirror approved DWS facts while keeping the decoy's visitor history local."""

import hashlib
import json
import os
from time import monotonic

from business.atomic_state import read
from business.storage import location, restore
from dws.facts import PAYLOAD_COLUMNS
from research import split_sync

MAX_BATCH = 12
MAX_FACTS = 32


def enabled():
    return os.environ.get("HONEYNET_SPLIT_WORLD_MIRROR") == "1"


def _seed(meta):
    return hashlib.sha256(str(meta["seed"]).encode()).hexdigest()


def _checkpoint():
    path = location()
    return read(path, recover=False) if path and path.is_file() else None


def status():
    state = _checkpoint()
    if state is None:
        return {"through": 0, "world_id": None, "seed": None}
    meta = state["meta"]
    return {"through": meta.get("split_world_cursor", 0), "world_id": meta["world_id"], "seed": _seed(meta)}


def _allowed(kind, payload):
    if not isinstance(payload, dict) or set(payload) != set(PAYLOAD_COLUMNS.get(kind, ())):
        return False
    if kind == "data":
        path = payload.get("path")
        return (isinstance(path, str) and path.startswith("/kb/") and len(path) <= 160
                and ".." not in path.split("/") and payload.get("kind") == "file"
                and payload.get("canary") is False and type(payload.get("deleted")) is bool
                and isinstance(payload.get("content"), str) and len(payload["content"].encode()) <= 20_000)
    return (kind == "object" and payload.get("type") in ("database", "publication_graph")
            and isinstance(payload.get("object_key"), str) and isinstance(payload.get("data"), dict))


def _published_versions(meta):
    versions = {version for receipt in meta.get("document_publications", {}).values()
                for name in ("approve", "rollback") if (version := receipt.get(name)) is not None}
    versions.update(version for receipt in meta.get("graph_publications", {}).values()
                    if receipt.get("scope") != "branch" for name in ("publish", "withdraw")
                    if (version := receipt.get(name)) is not None)
    return versions


def push(_lab):
    if not enabled():
        return
    state = _checkpoint()
    if state is None:
        return
    meta = state["meta"]
    remote = split_sync.request("GET", "/v1/world")
    if (not isinstance(remote, dict) or remote.get("world_id") != meta["world_id"] or remote.get("seed") != _seed(meta)
            or type(remote.get("through")) is not int or not 0 <= remote["through"] <= meta["world_version"]):
        raise ValueError("Decoy DWS baseline differs")
    previous = remote["through"]
    if previous == meta["world_version"]:
        return
    versions = sorted(version for version in _published_versions(meta)
                      if previous < version <= meta["world_version"])
    selected = set(versions[:MAX_BATCH])
    by_version = {version: [] for version in selected}
    for kind in ("data", "object"):
        for rows in state["facts"][kind].values():
            for row in rows:
                version, payload = row["world_version"], row["payload"]
                if version in selected and _allowed(kind, payload):
                    by_version[version].append((kind, payload))
    command = {"world_id": meta["world_id"], "seed": _seed(meta), "previous": previous,
               "through": max(selected) if len(versions) > MAX_BATCH else meta["world_version"],
               "updates": [{"version": version, "facts": by_version[version]} for version in sorted(selected)]}
    while len(split_sync._encode(command).encode()) > split_sync.MAX_MESSAGE:
        if len(command["updates"]) <= 1:
            raise ValueError("DWS publication exceeds mirror budget")
        command["updates"].pop()
        command["through"] = command["updates"][-1]["version"]
    split_sync.request("POST", "/v1/world", command)


def stage(lab, command):
    current = status()
    if (not enabled() or not isinstance(command, dict)
            or set(command) != {"world_id", "seed", "previous", "through", "updates"}
            or command["world_id"] != current["world_id"] or command["seed"] != current["seed"]
            or type(command["previous"]) is not int or type(command["through"]) is not int
            or not 0 <= command["previous"] < command["through"] <= 2**31
            or not isinstance(command["updates"], list) or len(command["updates"]) > MAX_BATCH):
        raise ValueError("Invalid world projection")
    last = command["previous"]
    for update in command["updates"]:
        version, facts = update["version"], update["facts"]
        if (type(version) is not int or not last < version <= command["through"]
                or not isinstance(facts, list) or not 1 <= len(facts) <= MAX_FACTS
                or not all(isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)
                           and _allowed(*pair) for pair in facts)):
            raise ValueError("Invalid world publication")
        last = version
    if current["through"] >= command["through"]:
        return
    if current["through"] != command["previous"]:
        raise ValueError("DWS cursor changed")
    with lab.connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS split_world_inbox (slot INTEGER PRIMARY KEY CHECK(slot=1),"
                   " payload TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO split_world_inbox VALUES (1,?)", (split_sync._encode(command),))


def apply_next(lab, engine, checkpoint):
    with lab.connect(write=False) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='split_world_inbox'").fetchone():
            return
        row = db.execute("SELECT payload FROM split_world_inbox WHERE slot=1").fetchone()
    if row is None:
        return
    command = json.loads(row[0])
    meta = engine.world.meta
    installed = meta.get("split_world_cursor", 0)
    if installed < command["through"]:
        if installed != command["previous"] or meta["world_id"] != command["world_id"] or _seed(meta) != command["seed"]:
            raise ValueError("Queued DWS revision differs from the current checkpoint")
        mapping = meta.get("split_world_mapping")
        if not mapping:
            first = min(f.world_version for rows in engine.world.facts["host"].values() for f in rows)
            mapping = [[first, first]]
        try:
            for update in command["updates"]:
                engine.commit_external(None, update["facts"], actor_id="ops-dws",
                                       kind="world_publication")
                mapping.append([update["version"], meta["world_version"]])
            meta.update(split_world_cursor=command["through"], split_world_mapping=mapping)
            checkpoint(engine)
        except Exception:
            restore(engine, recover=True)
            raise
    with lab.connect() as db:
        db.execute("DELETE FROM split_world_inbox WHERE slot=1 AND payload=?", row)


def local_version(meta, version):
    if "split_world_cursor" not in meta or version > meta["split_world_cursor"]:
        raise KeyError("OPS world version is not yet available")
    mapping = meta["split_world_mapping"]
    return next((local for origin, local in reversed(mapping) if origin <= version), mapping[0][1])


def authority_version(local):
    state = _checkpoint()
    if not state or "split_world_cursor" not in state["meta"]:
        return local
    return source_version(state["meta"], local)


def source_version(meta, local):
    branch = next((int(origin) for origin, version in meta.get("split_branches", {}).items()
                   if version == local), None)
    if branch is not None:
        return branch
    return next((origin or 1 for origin, version in reversed(meta["split_world_mapping"]) if version <= local), 1)


def await_version(lab, version, *, timeout=6):
    """Do not activate a run whose approved base is absent on the decoy."""
    if not enabled():
        return
    import time

    until = monotonic() + timeout
    while monotonic() < until:
        push(lab)
        if split_sync.request("GET", "/v1/world")["through"] >= version:
            return
        time.sleep(.25)
    raise ValueError("Decoy DWS projection is still catching up")
