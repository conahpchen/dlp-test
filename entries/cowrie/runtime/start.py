"""Cowrie 3.1.7 adapter loaded in the sensor process only."""

import hashlib
import hmac
import json
import os
import re
import runpy
import sqlite3
import struct
from base64 import urlsafe_b64encode
from contextlib import closing
from contextvars import ContextVar
from time import monotonic, time
import sys
from pathlib import Path


def read_projection(projection):
    path = Path(projection)
    if path.suffix != ".sqlite":
        return json.loads(path.read_text(encoding="utf-8"))
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        row = db.execute("SELECT payload FROM active_snapshot WHERE id=1").fetchone()
        if row is None:
            raise ValueError("No committed DWS projection")
        return json.loads(row[0])


def install(projection):
    from cowrie.shell import fs
    from cowrie.shell.protocol import HoneyPotBaseProtocol
    from cowrie.ssh.session import HoneyPotSSHSession
    from twisted.conch.ssh.common import getNS

    if os.environ.get("HONEYNET_CANARY_HANDOFFS") == "1":
        from cowrie.ssh.userauth import HoneyPotSSHUserAuthServer
        from twisted.conch.ssh.common import NS
        from twisted.conch.ssh.userauth import MSG_USERAUTH_BANNER
        from twisted.cred.error import UnauthorizedLogin
        from twisted.internet.defer import fail

        normal_password = HoneyPotSSHUserAuthServer.auth_password

        def verification_password(auth, packet):
            if auth.user != b"canary-check":
                return normal_password(auth, packet)
            try:
                password = getNS(packet[1:])[0]
                if packet[:1] != b"\x00" or not re.fullmatch(rb"[A-Za-z0-9_-]{32}", password):
                    return fail(UnauthorizedLogin())
                parent = hashlib.sha256(password).hexdigest()
                with (Path(projection).parent / "handoffs" / (parent + ".json")).open("rb") as stream:
                    permit = json.loads(stream.read(512))
                if permit["expires"] <= time():
                    return fail(UnauthorizedLogin())
                sensor = auth.transport
                material = f"ssh:{parent}:{sensor.transportId}".encode()
                secret = urlsafe_b64encode(hmac.digest(bytes.fromhex(permit["nonce"]), material, "sha256")[:24])
                child = hashlib.sha256(secret).hexdigest()
                if permit.get("terminal"):
                    message = b"Verification recorded.\n"
                else:
                    account = {"entry": "mysql", "username": "canary_" + child[:24], "password": secret.decode()}
                    message = b"Verification handoff " + json.dumps(account).encode() + b"\n"
                sensor.sendPacket(MSG_USERAUTH_BANNER, NS(message) + NS(b"en"))
                if sensor.events is not None:
                    sensor.events.dispatch("cowrie.session.handoff", "Verification handoff sent",
                                           parent_id=parent, child_id=child)
            except (KeyError, OSError, ValueError, TypeError, struct.error):
                pass
            return fail(UnauthorizedLogin())

        HoneyPotSSHUserAuthServer.auth_password = verification_password

    selected = ContextVar("ssh_dws_binding", default=None)
    request_env = HoneyPotSSHSession.request_env

    def binding_env(channel, data):
        try:
            name, rest = getNS(data)
            if name != b"HONEYNET_BINDING":
                return request_env(channel, data)
            value, trailing = getNS(rest)
            if trailing or channel.client is not None or getattr(channel, "dws_binding", None) is not None:
                channel.dws_binding = False
                return 0
            if not re.fullmatch(rb"[a-f0-9]{24}", value):
                channel.dws_binding = False
                return 0
            identifier = hashlib.sha256(value).hexdigest()
            path = Path(projection).parent / "bindings" / (identifier + ".json")
            snapshot = read_projection(path)
            if (snapshot["expires_at"] <= time() or snapshot["schema"] != 1
                    or snapshot["hostname"] != os.environ["COWRIE_HONEYPOT_HOSTNAME"]):
                channel.dws_binding = False
                return 0
            channel.dws_binding = snapshot
            return 1
        except (TypeError, ValueError, KeyError, OSError, struct.error):
            channel.dws_binding = False
            return 0

    def with_binding(original):
        def request(channel, data):
            snapshot = getattr(channel, "dws_binding", None)
            if snapshot is False or (snapshot and snapshot["expires_at"] <= time()):
                return 0
            server = getattr(channel.avatar, "server", None)
            filesystem = getattr(server, "fs", None)
            rebind = snapshot and filesystem and (
                filesystem.dws_world_version != snapshot["world_version"] or
                filesystem.dws_branch_version != snapshot.get("branch_version")
            )
            if rebind and getattr(server, "_dws_started", False):
                return 0
            token = selected.set(snapshot)
            try:
                if rebind:
                    # Cowrie can initialize its filesystem during PTY setup
                    # before the client sends environment requests.
                    initialize_with_dws(filesystem, filesystem.arch, filesystem.home)
                result = original(channel, data)
                if result and server is not None:
                    server._dws_started = True
                return result
            finally:
                selected.reset(token)
        return request

    HoneyPotSSHSession.request_env = binding_env
    HoneyPotSSHSession.request_shell = with_binding(HoneyPotSSHSession.request_shell)
    HoneyPotSSHSession.request_exec = with_binding(HoneyPotSSHSession.request_exec)

    if os.environ.get("RESEARCH_AUTOMATIC_DECOYS") == "1":
        original_call = HoneyPotBaseProtocol.call_command

        def call_command(protocol, pp, cmd, *args):
            delivered = getattr(protocol, "_dws_decoys_delivered", set())
            if len(delivered) < 2:
                try:
                    session = protocol.getProtoTransport().transportId
                    key = hashlib.sha256(f"ssh:{session}".encode()).hexdigest()
                    path = Path(projection).parent / "session-decoys" / (key + ".json")
                    with path.open("rb") as stream:
                        decoy = json.loads(stream.read(4096))
                    title, note = decoy["title"], decoy["note"]
                    configuration = decoy.get("intent") == "configuration"
                    is_log = decoy.get("intent") == "log_review"
                    destination = "/var/log/service-reference.log" if is_log else "/etc/service-reference.conf"
                    account, password = decoy.get("account", ""), decoy.get("password", "")
                    if configuration and not (re.fullmatch(r"svc_[a-f0-9]{10}", account)
                                              and re.fullmatch(r"decoy_[a-f0-9]{24}", password)):
                        return original_call(protocol, pp, cmd, *args)
                    filesystem = protocol.fs
                    if (decoy["expires"] > time() and re.fullmatch(r"[a-z][a-z0-9_-]{2,47}", title)
                            and len(note) <= 300 and note.isprintable()
                            and decoy.get("base_world_version", filesystem.dws_world_version) == filesystem.dws_world_version
                            and destination not in delivered and not filesystem.exists(destination)):
                        content = f"# {note}\n[service]\nname={title}\nmode=read_only\n".encode()
                        if is_log:
                            content = f"INFO {title}: {note}\n".encode()
                        if configuration:
                            content += f"\n[authentication]\nusername={account}\npassword={password}\n".encode()
                        filesystem.mkfile(destination, 0, 0, len(content), 0o100444)
                        filesystem.getfile(destination)[fs.A_CONTENTS] = content
                        delivered.add(destination)
                        protocol._dws_decoys_delivered = delivered
                except (AttributeError, OSError, TypeError, ValueError, KeyError):
                    pass
            return original_call(protocol, pp, cmd, *args)

        HoneyPotBaseProtocol.call_command = call_command

    if os.environ.get("RESEARCH_PRESET_DECOYS") == "1":
        if Path(__file__).with_name("dws_preset_catalog.py").is_file():
            from dws_preset_catalog import observe_ssh
        else:
            from generation.preset_catalog import observe_ssh

        run_with_decoy = HoneyPotBaseProtocol.call_command

        def preset_command(protocol, pp, cmd, *args):
            try:
                observe_ssh(protocol, cmd, args, fs.A_CONTENTS)
            except (AttributeError, OSError, TypeError, ValueError, KeyError):
                pass  # The simulated command remains available if projection fails.
            return run_with_decoy(protocol, pp, cmd, *args)

        HoneyPotBaseProtocol.call_command = preset_command

    limit = int(os.environ.get("HONEYNET_SSH_COMMANDS_PER_10S", "0"))
    if not 0 <= limit <= 10000:
        raise ValueError("Set HONEYNET_SSH_COMMANDS_PER_10S to an integer from 0 through 10000")
    if limit:
        from twisted.conch.ssh.transport import DISCONNECT_BY_APPLICATION

        run_command = HoneyPotBaseProtocol.call_command

        def bounded_command(protocol, pp, cmd, *args):
            transport = protocol.getProtoTransport()
            window = int(monotonic() // 10)
            old_window, used = getattr(transport, "_dws_command_window", (-1, 0))
            used = used + 1 if window == old_window else 1
            transport._dws_command_window = (window, used)
            if used > limit:
                if used == limit + 1:
                    if transport.events is not None:
                        transport.events.dispatch("cowrie.session.policy_limit",
                                                  "Session ended after command budget was exceeded")
                    transport.sendDisconnect(DISCONNECT_BY_APPLICATION, b"Command budget exceeded")
                return
            return run_command(protocol, pp, cmd, *args)

        HoneyPotBaseProtocol.call_command = bounded_command

    initialize = fs.HoneyPotFilesystem.__init__

    def parent_dirs(filesystem, path):
        if path == "/":
            return
        parent_dirs(filesystem, str(Path(path).parent))
        if not filesystem.exists(path):
            filesystem.mkdir(path, 0, 0, 0, 0o40755)
        if not filesystem.isdir(path) or filesystem.realpath(path) != path:
            raise ValueError("Invalid projected directory")

    def initialize_with_dws(filesystem, *args, **kwargs):
        snapshot = selected.get() or read_projection(projection)
        if snapshot["schema"] != 1 or snapshot["hostname"] != os.environ["COWRIE_HONEYPOT_HOSTNAME"]:
            raise ValueError("Cowrie hostname and DWS projection must agree")
        initialize(filesystem, *args, **kwargs)
        for path, item in sorted(snapshot["files"].items(), key=lambda entry: entry[0].count("/")):
            if item["deleted"]:
                if filesystem.isfile(path):
                    filesystem.remove(path)
                elif filesystem.isdir(path):
                    filesystem.rmdir(path)
                continue
            uid = item["uid"]
            if item["kind"] == "dir":
                parent_dirs(filesystem, path)
                filesystem.chown(path, uid, uid)
                continue
            parent_dirs(filesystem, str(Path(path).parent))
            data = item["content"].encode("utf-8")
            mode = 0o100644 if path.startswith("/etc/") else 0o100640
            filesystem.mkfile(path, uid, uid, len(data), mode)
            filesystem.getfile(path)[fs.A_CONTENTS] = data
        filesystem.dws_hostname = snapshot["hostname"]
        filesystem.dws_world_version = snapshot["world_version"]
        filesystem.dws_branch_version = snapshot.get("branch_version")

    fs.HoneyPotFilesystem.__init__ = initialize_with_dws


if __name__ == "__main__":
    projection = Path(os.environ["HONEYNET_COWRIE_PROJECTION"])
    if not projection.is_file():
        raise SystemExit("The DWS SSH projection is unavailable")
    install(projection)
    sys.argv = sys.argv[1:]
    runpy.run_path(sys.argv[0], run_name="__main__")
