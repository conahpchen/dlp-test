"""Issue expiring protocol bindings against synchronized public or reviewed private DWS data."""

import json
import re
import secrets
from time import monotonic, sleep, time

from business.graph_publications import load_branch
from business.storage import restore
from dws.world import CommitRejected
from research import bindings, split_sync, split_world

ID = re.compile("[a-f0-9]{64}")


def issue(lab, run, publication=None, *, target=None):
    token = secrets.token_hex(12)
    with lab.connect(write=False) as db:
        plan = lab._plan(db, run)
        if lab._graph_version(db, run) is None:
            raise ValueError("A binding requires a published scene")
    base = plan["world_version"]
    split_world.await_version(lab, base)
    branch = None
    if publication is not None:
        version = load_branch(publication, plan)
        state = split_world._checkpoint()
        if version not in state["private_versions"]:
            raise ValueError("Private DWS branch is unavailable")
        facts = [[kind, item["payload"]] for kind in ("data", "object")
                 for rows in state["facts"][kind].values() for item in rows
                 if item["world_version"] == version and split_world._allowed(kind, item["payload"])]
        if not facts:
            raise ValueError("Private DWS branch has no approved projections")
        branch = {"version": version, "facts": facts}
    result = split_sync.request("POST", "/v1/bindings", {
        "id": bindings._key(token), "run": run, "target": target, "base": base, "branch": branch,
        "expires": int(time()) + bindings.TTL,
    })
    if not isinstance(result, dict) or type(result.get("ssh")) is not bool:
        raise ValueError("Decoy binding was not confirmed")
    response = dict(binding=token, mysql_user=bindings.MYSQL_PREFIX + token if target in (None, "mysql") else None,
                    run=run, world_version=base, ssh_environment="HONEYNET_BINDING" if result["ssh"] else None)
    if target:
        response["target"] = target
    if branch:
        response["branch_version"] = branch["version"]
    return response


def accept(lab, command):
    if not split_world.enabled() or not isinstance(command, dict):
        raise ValueError("DWS synchronization is unavailable")
    identifier, run, target, base, branch, expiry = (
        command[name] for name in ("id", "run", "target", "base", "branch", "expires")
    )
    if (not isinstance(identifier, str) or not ID.fullmatch(identifier)
            or target is not None and target not in bindings.ENTRIES
            or type(base) is not int or not 1 <= base <= 2**31
            or type(expiry) is not int or not int(time()) < expiry <= int(time()) + bindings.TTL + 30):
        raise ValueError("Invalid split binding")
    if branch is not None and (not isinstance(branch, dict) or type(branch.get("version")) is not int
                   or not base < branch["version"] <= 2**31 or not isinstance(branch.get("facts"), list)
                   or not 1 <= len(branch["facts"]) <= split_world.MAX_FACTS
                   or not all(isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)
                              and split_world._allowed(*pair) for pair in branch["facts"])):
        raise ValueError("Invalid split binding branch")
    with lab.connect() as db:
        plan = lab._plan(db, run)
        if lab._graph_version(db, run) is None or plan["world_version"] != base:
            raise ValueError("Decoy binding baseline differs")
        db.execute("CREATE TABLE IF NOT EXISTS split_binding_queue (id TEXT PRIMARY KEY, expires INTEGER,"
                   " command TEXT NOT NULL, state TEXT NOT NULL)")
        db.execute("DELETE FROM split_binding_queue WHERE expires<=?", (int(time()),))
        if db.execute("SELECT COUNT(*) FROM split_binding_queue").fetchone()[0] >= 500:
            raise ValueError("Decoy binding capacity reached")
        db.execute("INSERT OR IGNORE INTO split_binding_queue VALUES (?,?,?,'queued')",
                   (identifier, expiry, split_sync._encode(command)))
    until = monotonic() + 5
    while monotonic() < until:
        with lab.connect(write=False) as db:
            state = db.execute("SELECT state FROM split_binding_queue WHERE id=?", (identifier,)).fetchone()[0]
        if state == "failed":
            break
        if state in ("ready", "ready-ssh"):
            return {"ssh": state == "ready-ssh"}
        sleep(.1)
    raise ValueError("Decoy binding is not ready")


def apply_next(lab, engine, checkpoint):
    with lab.connect(write=False) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='split_binding_queue'").fetchone():
            return
        row = db.execute("SELECT id,command FROM split_binding_queue WHERE state='queued' AND expires>?"
                         " ORDER BY rowid LIMIT 1", (int(time()),)).fetchone()
    if row is None:
        return

    identifier, raw = row
    data = json.loads(raw)
    run, target, expiry = (data[name] for name in ("run", "target", "expires"))
    state = "failed"
    try:
        meta = engine.world.meta
        base = split_world.local_version(meta, data["base"])
        overlay = _publish_overlay(engine, checkpoint, base, data["branch"])
        plan = dict(lab.plan(run), world_version=base)
        ssh = target in (None, "ssh") and bindings.export_ssh_binding(plan, identifier, expiry, overlay)
        if target == "ssh" and not ssh:
            raise ValueError("SSH projection is unavailable")
        with lab.connect() as db:
            db.execute("DELETE FROM version_bindings WHERE expires_at<=?", (int(time()),))
            db.execute("DELETE FROM binding_targets WHERE id NOT IN (SELECT id FROM version_bindings)")
            db.execute("DELETE FROM binding_overlays WHERE id NOT IN (SELECT id FROM version_bindings)")
            db.execute("INSERT OR REPLACE INTO version_bindings VALUES (?,?,?,?,?)",
                       (identifier, run, plan["world_id"], base, expiry))
            if overlay is not None:
                db.execute("INSERT OR REPLACE INTO binding_overlays VALUES (?,?)", (identifier, overlay))
            if target is not None:
                db.execute("INSERT OR REPLACE INTO binding_targets VALUES (?,?)", (identifier, target))
        state = "ready-ssh" if ssh else "ready"
    except (ValueError, KeyError, CommitRejected, OSError):
        pass
    with lab.connect() as db:
        db.execute("UPDATE split_binding_queue SET state=? WHERE id=?", (state, identifier))


def _publish_overlay(engine, checkpoint, base, branch):
    if branch is None:
        return None
    world = engine.world
    key = str(branch["version"])
    known = world.meta.setdefault("split_branches", {})
    if key not in known:
        actor = "ops-branch:" + key
        try:
            world.open_session(actor, actor, None, None, pinned_version=base)
            engine.commit_external(actor, branch["facts"], actor_id=actor, kind="graph_publication", private=True)
            known[key] = world.meta["world_version"]
            checkpoint(engine)
        except Exception:
            restore(engine, recover=True)
            raise
    return known[key]
