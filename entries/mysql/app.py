"""Loopback MySQL protocol projection of a DWS checkpoint."""

import asyncio
import os
import re
import sqlite3
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from mysql_mimic import MysqlServer, Session
from mysql_mimic.auth import Forbidden, IdentityProvider, NativePasswordAuthPlugin, Success, User
from mysql_mimic.errors import MysqlError

from agent_runtime.service_identity import service_secret
from audit import export_queue
from audit.alerts import record as record_alert
from audit.flow_evidence import observe_direct
from business.atomic_state import read
from business.storage import location
from dws.ids import entity_uuid, ulid_now
from entries.ingress_limits import BurstBudget, configured_limit, socket_peer
from research import handoffs, presets, protocol_decoys, warm_mysql, warm_pool
from research.bindings import MYSQL_PREFIX, resolve
from research.lab import MYSQL_CANARY_ID_LENGTH, MYSQL_CANARY_PREFIX

HOST = "db01"
QUERY = "select name, engine from collab_core.catalog"
HANDOFF_QUERY = "select next_hop from collab_core.handoff"
SHOW_TABLES = {"show tables", "show tables from collab_core"}
QUERY_ACTIVITIES = {QUERY: "list_catalog", HANDOFF_QUERY: "read_handoff",
                    warm_mysql.REFERENCE_QUERY: "read_reference", "select 1": "server_probe",
                    **dict.fromkeys(SHOW_TABLES, "describe_schema")}
transport_session = ContextVar("mysql_transport_session")
transport_peer = ContextVar("mysql_transport_peer", default="unknown")
restricted_grant = ContextVar("mysql_restricted_grant", default=None)
delivery = ContextVar("mysql_delivery", default=None)


def audit_mysql(kind, **details):
    export_queue.observation("mysql", "mysql." + kind, transport_session.get("unknown"),
                             peer=transport_peer.get(), dst={"host": HOST, "port": 3307}, **details)


def observe_alert(kind):
    record_alert("mysql", kind)
    audit_mysql(kind)


class ReceiptWriter:
    def __init__(self, writer):
        self.writer = writer
        self.receipt = None

    def __getattr__(self, name):
        return getattr(self.writer, name)

    def write(self, data):
        self.writer.write(data)
        pending = delivery.get()
        if pending and pending[2] in data:
            self.receipt = pending[:2]
            delivery.set(None)

    async def drain(self):
        await self.writer.drain()
        if self.receipt:
            await asyncio.to_thread(handoffs.delivered, *self.receipt)
            self.receipt = None


class CatalogServer(MysqlServer):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.connection_budget = BurstBudget(configured_limit("HONEYNET_MYSQL_CONNECTIONS_PER_10S"))

    async def _client_connected_cb(self, reader, writer):
        peer = writer.get_extra_info("peername")
        rejected, first = self.connection_budget.check(socket_peer(peer))
        if rejected:
            writer.close()
            if first:
                await asyncio.to_thread(record_alert, "mysql", "rate_limited")
            return
        session = ulid_now()
        context = transport_session.set(session)
        peer_context = transport_peer.set(str(socket_peer(peer) or "unknown"))
        try:
            if export_queue.enabled():
                await asyncio.to_thread(audit_mysql, "connection")
            await asyncio.to_thread(observe_direct, "mysql", session,
                                    peer, writer.get_extra_info("sockname"))
            await super()._client_connected_cb(reader, ReceiptWriter(writer) if handoffs.enabled() else writer)
        finally:
            transport_peer.reset(peer_context)
            transport_session.reset(context)
            writer.close()


@dataclass
class CanaryUser(User):
    credential_id: str = ""
    directed: bool = False


class EmployeeUser(User):
    pass


class CatalogNativePassword(NativePasswordAuthPlugin):
    """Observe authentication and reject Canary credentials after proof is recorded."""

    def __init__(self, lab):
        self.lab = lab

    async def auth(self, auth_info=None):
        async with aclosing(super().auth(auth_info)) as exchange:
            result = await anext(exchange)
            if isinstance(result, bytes):
                auth_info = yield result
                result = await exchange.asend(auth_info)
            if isinstance(result, Success) and isinstance(auth_info.user, CanaryUser):
                if auth_info.user.directed and handoffs.enabled():
                    accepted, child = await asyncio.to_thread(
                        handoffs.accept, self.lab, auth_info.user.credential_id, "mysql", transport_session.get()
                    )
                    if accepted and child:
                        restricted_grant.set((self.lab, child))
                    else:
                        result = Forbidden()
                else:
                    await asyncio.to_thread(self.lab.observe_canary_proof, auth_info.user.credential_id,
                                            "mysql", transport_session.get())
                    result = Forbidden()
            if isinstance(result, Forbidden):
                await asyncio.to_thread(observe_alert, "login_failed")
            elif isinstance(result, Success) and not isinstance(auth_info.user, EmployeeUser):
                await asyncio.to_thread(observe_alert, "login")
            yield result


class CatalogCredentials(IdentityProvider):
    def __init__(self, password, lab=None, bindings=None):
        if not password:
            raise ValueError("HONEYNET_MYSQL_PASSWORD is required")
        self.auth_string = NativePasswordAuthPlugin.create_auth_string(password)
        self.lab = lab
        self.bindings = bindings

    def get_plugins(self):
        return [CatalogNativePassword(self.lab)]

    async def get_user(self, username):
        if username == "catalog_reader":
            return User(username, self.auth_string, NativePasswordAuthPlugin.name)
        employee_password = service_secret("mysql", username)
        if employee_password:
            return EmployeeUser(username, NativePasswordAuthPlugin.create_auth_string(employee_password),
                                NativePasswordAuthPlugin.name)
        if self.bindings and username.startswith(MYSQL_PREFIX):
            try:
                await asyncio.to_thread(resolve, self.bindings, username.removeprefix(MYSQL_PREFIX), entry="mysql")
            except KeyError:
                await asyncio.to_thread(observe_alert, "login_failed")
                return None
            return User(username, self.auth_string, NativePasswordAuthPlugin.name)
        short_id = username.removeprefix(MYSQL_CANARY_PREFIX)
        if self.lab and username.startswith(MYSQL_CANARY_PREFIX) and re.fullmatch(
            rf"[0-9a-f]{{{MYSQL_CANARY_ID_LENGTH}}}", short_id
        ):
            credential = await asyncio.to_thread(self.lab.mysql_canary, short_id)
            if credential:
                credential_id, token, directed = credential
                return CanaryUser(username, NativePasswordAuthPlugin.create_auth_string(token),
                                  NativePasswordAuthPlugin.name, credential_id=credential_id, directed=directed)
        await asyncio.to_thread(observe_alert, "login_failed")
        return None


class CatalogSession(Session):
    def __init__(self, checkpoint, bindings=None):
        super().__init__()
        self.checkpoint = checkpoint
        self.bindings = bindings
        self.query_budget = BurstBudget(configured_limit("HONEYNET_MYSQL_QUERIES_PER_10S"))
        self.catalog_observations = set()
        self.preset_subject = None
        self.opened_preset = False
        self.load()

    def load(self, binding=None):
        state = read(self.checkpoint)
        version = state["meta"]["world_version"]
        self.world_id = state["meta"]["world_id"]
        self.world_version = binding["world_version"] if binding else version
        if binding and (self.world_version > version or binding["world_id"] != state["meta"]["world_id"]):
            raise MysqlError("Catalog version unavailable")
        private = set(state.get("private_versions", ()))
        overlay = binding.get("branch_version") if binding else None
        if overlay is not None and overlay not in private:
            raise MysqlError("Catalog branch unavailable")

        def visible(rows):
            return next((row for row in reversed(rows or ())
                         if row["world_version"] == overlay or
                         (row["world_version"] <= self.world_version and row["world_version"] not in private)), None)

        facts = state["facts"]
        host = visible(facts["host"].get(entity_uuid("host", HOST)))
        if not host or not any(service.get("proto") == "mysql" for service in host["payload"]["services"]):
            raise ValueError("MySQL service is absent from the DWS")
        self.rows = []
        for versions in facts["object"].values():
            fact = visible(versions)
            if fact is None:
                continue
            payload = fact["payload"]
            data = payload["data"]
            if payload["type"] == "database" and data.get("host") == HOST and not data.get("graph_retired"):
                self.rows.append((data["name"], data["engine"]))
        self.rows.sort()
        self.projection_version = overlay or self.world_version

    async def init(self, connection):
        await super().init(connection)
        if not self.username:
            connection.stream.writer.close()
            return
        if self.bindings and self.username.startswith(MYSQL_PREFIX) and self.username != "catalog_reader":
            binding = await asyncio.to_thread(resolve, self.bindings, self.username.removeprefix(MYSQL_PREFIX),
                                              entry="mysql")
            await asyncio.to_thread(self.load, binding)

    async def close(self):
        if self.opened_preset and warm_pool.enabled("mysql"):
            try:
                await asyncio.to_thread(warm_mysql.release, self.bindings, transport_session.get())
            except sqlite3.Error:
                pass  # The bounded lease is reclaimed even when the state store is busy.
        await super().close()

    async def observe_catalog(self, activity):
        from research.worker import automatic_enabled

        if not self.bindings or service_secret("mysql", self.username):
            return None
        session = transport_session.get()
        generate = automatic_enabled()
        try:
            if presets.enabled():
                if self.preset_subject is not None:
                    if self.opened_preset:
                        await asyncio.to_thread(presets.continue_mysql, self.bindings, session, activity,
                                                generate=generate, base_version=self.world_version)
                elif any(name == "collab_core" for name, _ in self.rows):
                    self.catalog_observations.add(activity)
                    if len(self.catalog_observations) == 2 and await asyncio.to_thread(
                        presets.offer_mysql, self.bindings, session, "collab_core", self.projection_version,
                        presets._now(),
                    ):
                        self.preset_subject = "collab_core"
            elif generate and activity == "list_catalog":
                await asyncio.to_thread(protocol_decoys.observe, self.bindings, "mysql", session, activity)
                return await asyncio.to_thread(protocol_decoys.available, self.bindings, "mysql", session)
        except sqlite3.Error:
            pass
        return None

    async def read_preset(self):
        session = transport_session.get()
        row = await asyncio.to_thread(warm_mysql.query, self.bindings, session, self.preset_subject,
                                      self.projection_version)
        self.opened_preset = True
        rows = [row]
        try:
            await asyncio.to_thread(presets.open_mysql, self.bindings, session)
            released = await asyncio.to_thread(protocol_decoys.available, self.bindings, "mysql", session)
            if released and released.get("base_world_version") == self.world_version and released.get("dws_version"):
                rows.append((released["title"], released["note"], released["dws_version"]))
        except sqlite3.Error:
            pass
        return rows, warm_mysql.REFERENCE_COLUMNS

    async def handle_query(self, sql, attrs):
        if not self.username:
            raise MysqlError("Authentication required")
        rejected, _ = self.query_budget.check("query")
        if rejected:
            self.connection.stream.writer.close()
            await asyncio.to_thread(observe_alert, "session_ended")
            return [], []
        statement = " ".join(sql.casefold().split()).removesuffix(";") if len(sql) <= 512 else None
        if not export_queue.enabled():
            return await self.dispatch_query(statement)
        activity = QUERY_ACTIVITIES.get(statement, "session_setup" if (statement or "").startswith("set ") else "other")
        outcome = "rejected"
        try:
            result = await self.dispatch_query(statement)
            outcome = "accepted"
            return result
        finally:
            if not service_secret("mysql", self.username):
                await asyncio.to_thread(audit_mysql, "query", activity=activity, outcome=outcome,
                                        world_id=self.world_id, version=self.projection_version)

    async def dispatch_query(self, statement):
        if statement is None:
            raise MysqlError("Statement is outside the supported catalog subset")
        grant = restricted_grant.get()
        if grant and statement == HANDOFF_QUERY:
            lab, (identifier, target) = grant
            if not await asyncio.to_thread(handoffs.permits_for, lab, identifier):
                raise MysqlError("Verification is unavailable")
            key = target["verification_key"]
            delivery.set((lab, identifier, key.encode()))
            return [(key,)], ["next_hop"]
        if re.fullmatch(r"set (names (utf8mb4|utf8mb3|utf8|latin1)( collate [a-z0-9_]+)?|autocommit\s*=\s*[01])", statement):
            return [], []
        if grant or self.username.startswith(MYSQL_CANARY_PREFIX):
            raise MysqlError("Statement is outside the supported verification subset")
        if statement == QUERY:
            decoy = await self.observe_catalog("list_catalog")
            if decoy:
                name = "reference_" + decoy["title"].replace("-", "_")
                if all(row[0] != name for row in self.rows):
                    return [*self.rows, (name, "MySQL")], ["name", "engine"]
            return self.rows, ["name", "engine"]
        if statement in SHOW_TABLES:
            await self.observe_catalog("describe_schema")
            visible = [("catalog",)]
            if self.preset_subject is not None:
                visible.append((warm_mysql.REFERENCE_TABLE,))
            return visible, ["Tables_in_collab_core"]
        if statement == warm_mysql.REFERENCE_QUERY and self.preset_subject is not None:
            return await self.read_preset()
        if statement == "select 1":
            return [(1,)], ["1"]
        raise MysqlError("Statement is outside the supported catalog subset")


def create_server(checkpoint, password, lab=None, *, bindings=None):
    checkpoint = Path(checkpoint)
    CatalogSession(checkpoint)
    async def session_factory():
        await asyncio.to_thread(record_alert, "mysql", "connection")
        return await asyncio.to_thread(CatalogSession, checkpoint, bindings)

    return CatalogServer(session_factory=session_factory,
                       identity_provider=CatalogCredentials(password, lab, bindings))


async def main():
    checkpoint = location()
    if checkpoint is None or not checkpoint.is_file():
        raise SystemExit("Start the business service and initialize a DWS checkpoint first")
    from research.api import current_lab

    lab = current_lab()
    canaries = lab if handoffs.enabled() or os.environ.get("HONEYNET_ENABLE_MYSQL_CANARY") == "1" else None
    server = create_server(checkpoint, os.environ.get("HONEYNET_MYSQL_PASSWORD", ""), canaries, bindings=lab)
    await server.start_server(host=os.environ.get("HONEYNET_MYSQL_BIND", "127.0.0.1"),
                              port=int(os.environ.get("HONEYNET_MYSQL_PORT", "3307")))
    await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
