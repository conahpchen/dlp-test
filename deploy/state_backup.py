"""Back up or restore a stopped reference deployment into a fresh directory."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from business.atomic_state import read


STATE_FILES = frozenset({
    "world.sqlite", "research.sqlite", "proposals.sqlite", "flow-evidence.sqlite",
    "alerts.sqlite", "http.sqlite", "employees.sqlite", "situations.sqlite", "model-budget.sqlite",
    "cowrie-bridge.cursor",
})
REQUIRED = frozenset({"state/world.sqlite", "state/research.sqlite"})
COWRIE_DIRS = ("bindings", "handoffs", "session-decoys")
SPOOLS = ("split", "kafka")


def _safe_files(state, projection=None, spools=None):
    sources = {}
    for name in sorted(STATE_FILES):
        candidate = state / name
        if candidate.is_file():
            sources["state/" + name] = candidate
    if projection is not None:
        sources["cowrie/world.sqlite"] = projection
        for directory in COWRIE_DIRS:
            folder = projection.parent / directory
            if folder.is_symlink():
                raise ValueError("Cowrie projection contains a symlink")
            for file in sorted(folder.glob("*.json")):
                if file.is_file():
                    sources[f"cowrie/{directory}/{file.name}"] = file
    for directory, path in (spools or {}).items():
        if directory not in SPOOLS or path.is_symlink() or not path.is_file():
            raise ValueError("Invalid event spool")
        sources[f"{directory}/events.sqlite"] = path
    if not REQUIRED <= sources.keys() or any(file.is_symlink() for file in sources.values()):
        raise ValueError("State files are missing or are not regular files")
    return sources


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _manifest(bundle):
    manifest = json.loads((bundle / "manifest.json").read_bytes())
    if manifest.get("schema") != 1 or not isinstance(manifest.get("files"), dict):
        raise ValueError("Invalid backup manifest")
    projection = bundle / "cowrie" / "world.sqlite"
    spools = {name: bundle / name / "events.sqlite" for name in SPOOLS
              if (bundle / name / "events.sqlite").exists()}
    actual = _safe_files(bundle / "state", projection if projection.exists() else None, spools)
    if not REQUIRED <= actual.keys() or actual.keys() != manifest["files"].keys():
        raise ValueError("Backup manifest does not match its files")
    if any(file.resolve().parent != file.parent.absolute() or _digest(file) != manifest["files"][name]
           for name, file in actual.items()):
        raise ValueError("Backup integrity validation failed")
    if _version(bundle) != manifest.get("world_version"):
        raise ValueError("Backup world version does not match its manifest")
    return manifest


def _version(bundle):
    private = read(bundle / "state" / "world.sqlite")["meta"]["world_version"]
    projection = bundle / "cowrie" / "world.sqlite"
    if projection.exists() and read(projection)["world_version"] != private:
        raise ValueError("DWS and Cowrie snapshots are from different versions")
    return private


def _copy_db(source, destination):
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as existing, closing(
        sqlite3.connect(destination)
    ) as copied:
        existing.backup(copied)
        if copied.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite backup integrity validation failed")


def snapshot(state, projection, destination, *, split_spool=None, kafka_spool=None):
    """Capture the DWS, research ledger and configured sensors after write processes stop."""
    state, destination = Path(state).resolve(), Path(destination).absolute()
    projection = Path(projection).absolute() if projection else None
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    spools = {name: Path(path).absolute() for name, path in zip(SPOOLS, (split_spool, kafka_spool)) if path}
    sources = _safe_files(state, projection, spools)
    with TemporaryDirectory(dir=destination.parent, prefix=".dlp-backup-") as temporary:
        staged = Path(temporary) / "bundle"
        staged.mkdir(mode=0o700)
        files = {}
        for name, source in sources.items():
            output = staged / name
            output.parent.mkdir(parents=True, exist_ok=True)
            if source.suffix == ".sqlite":
                _copy_db(source, output)
            else:
                shutil.copyfile(source, output)
            output.chmod(0o600)
            files[name] = _digest(output)
        manifest = {"schema": 1, "world_version": _version(staged), "files": files}
        (staged / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        staged.rename(destination)
        return manifest


def restore(bundle, destination):
    """Recover to a fresh state directory and stand-alone Cowrie projection."""
    bundle, destination = Path(bundle).resolve(), Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    manifest = _manifest(bundle)
    with TemporaryDirectory(dir=destination.parent, prefix=".dlp-restore-") as temporary:
        staged = Path(temporary) / "restored"
        staged.mkdir(mode=0o700)
        for name in manifest["files"]:
            output = staged / name
            cowrie = name.startswith("cowrie/")
            output.parent.mkdir(parents=True, exist_ok=True)
            output.parent.chmod(0o755 if cowrie else 0o700)
            shutil.copyfile(bundle / name, output)
            output.chmod(0o644 if cowrie else 0o600)
        if (staged / "cowrie").is_dir():
            (staged / "cowrie").chmod(0o755)
        for name, expected in manifest["files"].items():
            if _digest(staged / name) != expected:
                raise ValueError("Restored data differs from the verified backup")
        staged.rename(destination)
    return manifest


def verify_pair(ops, decoy):
    """Check that a stopped pair can resume the same release and event cursor."""
    from research import split_sync

    ops, decoy = Path(ops).resolve(), Path(decoy).resolve()
    _manifest(ops)
    _manifest(decoy)
    try:
        with closing(sqlite3.connect(ops / "state" / "research.sqlite")) as authority, closing(
            sqlite3.connect(decoy / "state" / "research.sqlite")
        ) as edge:
            first = (split_sync.active(authority), split_sync.revision(authority))
            second = (split_sync.active(edge), split_sync.revision(edge))
            pending = authority.execute("SELECT command FROM split_pending WHERE slot=1").fetchone()
            cursor = authority.execute("SELECT seq,stream FROM split_cursor WHERE slot=1").fetchone()
        if first != second:
            command = json.loads(pending[0]) if pending else {}
            if (command.get("previous"), command.get("revision_before"), command.get("run"), first[1] + 1) != (
                    first[0], first[1], second[0], second[1]):
                raise ValueError("Backup releases cannot reconcile")
        if cursor:
            spool = decoy / "split" / "events.sqlite"
            if not spool.is_file():
                raise ValueError("Missing paired decoy event spool")
            with closing(sqlite3.connect(spool)) as db:
                stream = db.execute("SELECT identifier FROM split_outbox_stream WHERE slot=1").fetchone()
                maximum = db.execute("SELECT COALESCE(MAX(seq),0) FROM split_outbox").fetchone()[0]
            if stream != (cursor[1],) or maximum < cursor[0]:
                raise ValueError("Backup decoy event spool cannot resume the OPS cursor")
        ops_world = read(ops / "state" / "world.sqlite")["meta"]
        edge_world = read(decoy / "state" / "world.sqlite")["meta"]
        if (edge_world["world_id"] != ops_world["world_id"]
                or edge_world.get("split_world_cursor", 0) > ops_world["world_version"]):
            raise ValueError("Backup DWS checkpoint cannot reconcile")
    except sqlite3.Error as exc:
        raise ValueError("Backup is missing paired synchronization state") from exc
    return {"active_run": first[0], "release_revision": first[1], "event_cursor": cursor[0] if cursor else 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("snapshot", help="Stop write processes before capturing")
    capture.add_argument("--state", type=Path, required=True)
    capture.add_argument("--cowrie", type=Path)
    capture.add_argument("--split-spool", type=Path)
    capture.add_argument("--kafka-spool", type=Path)
    capture.add_argument("--destination", type=Path, required=True)
    recovery = commands.add_parser("restore", help="Restore into a fresh directory")
    recovery.add_argument("--bundle", type=Path, required=True)
    recovery.add_argument("--destination", type=Path, required=True)
    pairing = commands.add_parser("verify-pair", help="Verify matching stopped OPS and decoy backups")
    pairing.add_argument("--ops", type=Path, required=True)
    pairing.add_argument("--decoy", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "snapshot":
        result = snapshot(args.state, args.cowrie, args.destination, split_spool=args.split_spool,
                          kafka_spool=args.kafka_spool)
    elif args.command == "restore":
        result = restore(args.bundle, args.destination)
    else:
        print(json.dumps(verify_pair(args.ops, args.decoy)))
        return
    print(json.dumps({"world_version": result["world_version"], "files_verified": len(result["files"])}))


if __name__ == "__main__":
    main()
