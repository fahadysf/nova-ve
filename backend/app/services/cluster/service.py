# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Controller orchestration: enrollment, placement, dispatch, reconciliation (#436).

Invariants:

* a reservation is committed to the database before anything is sent to a host;
* an unanswered request leaves the node ``unknown`` and releases nothing;
* a second copy is started only after the owning host proves the first stopped;
* a node with writable state stays on the host that holds it.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import ipaddress
import itertools
import json
import logging
import re
import secrets
import shlex
import time
import uuid
from concurrent.futures import Executor, ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncContextManager, AsyncIterator, Callable, Iterable

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import async_session_maker
from app.models.cluster import (
    ClusterEnrollment,
    ClusterHost,
    ClusterNetworkRecord,
    ClusterPlacement,
)
from app.services import audit_service
from app.services.async_utils import wait_for_mutation
from app.services.cluster import artifacts, hosts as host_rules, networks
from app.services.cluster.agent_client import LocalAgent
from app.services.cluster.protocol import (
    ACTIVE_STATES,
    HOST_LIMIT,
    ClusterError,
    HostUnreachable,
    enrollment_proof,
    token_key,
)
from app.services.cluster.registry import cluster_registry
from app.services.cluster.relay import console_relay
from app.services.host_net import HostNetError
from app.services.lab_paths import find_runtime_lab_path, runtime_lab_paths
from app.services.lab_service import LabService
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.ws_hub import ws_hub

_logger = logging.getLogger("nova-ve.cluster")

_PLACEMENT_FIELDS = (
    "lab_path", "owner", "host_id", "data_host_id", "state", "kind", "cpu", "ram_mb",
    "operation_id", "revision", "link_digest", "error", "networks",
)
_HOSTNAME = re.compile(r"(?=.{1,253}\Z)[A-Za-z0-9]([A-Za-z0-9-]{0,62})(\.[A-Za-z0-9]([A-Za-z0-9-]{0,62}))*")
_INTERFACE = re.compile(r"[A-Za-z0-9_.@-]{0,15}")
# A reservation this old with no record on its host never arrived there.
_UNSEEN_OPERATION_GRACE_S = 60
# Remote captures the controller buffers at once, in total.
_REMOTE_CAPTURES = 4
# Periodic network re-convergence, in poll cycles.
_NETWORK_EVERY = 12
# ``link_digest`` of a runtime seen alive whose links have not been recorded.
_OBSERVED = "observed"


def confirmed_on_host(entry: dict[str, Any]) -> bool:
    """Whether the controller has seen this placement's runtime alive."""
    return bool(entry.get("link_digest"))


def overlay_uids(lab: dict[str, Any], node_id: int) -> list[str]:
    """Identities of every network a node could share across hosts."""
    lab_id = str(lab.get("id") or "")
    return sorted(
        networks.network_uid(lab_id, i, lab["networks"][str(i)])[0]
        for i in networks.node_network_ids(lab, node_id)
        if not networks.host_bound(lab["networks"][str(i)])
    )


def link_digest(lab: dict[str, Any], node_id: int) -> str:
    """Identity of a node's declared attachments."""
    ends = []
    for network_id in sorted(networks.node_network_ids(lab, node_id)):
        network = lab["networks"][str(network_id)]
        ends.append([network_id, networks.network_uid(str(lab["id"]), network_id, network)[0]])
    links = sorted(
        json.dumps([link.get("from"), link.get("to")], sort_keys=True)
        for link in lab.get("links") or []
        if any(
            int((end or {}).get("node_id", -1)) == int(node_id)
            for end in (link.get("from"), link.get("to"))
        )
    )
    return hashlib.sha256(json.dumps([ends, links]).encode()).hexdigest()


# Node fields whose change does not affect what a start launches.
_COSMETIC_FIELDS = frozenset(
    {"left", "top", "name", "icon", "interfaces", "assigned_host_id", "status", "width"}
)
# How long teardown waits for background reconciliation to let go of a node.
_NODE_WAIT_S = 30


def launch_definition(node: dict[str, Any]) -> str:
    return json.dumps(
        {k: v for k, v in node.items() if k not in _COSMETIC_FIELDS}, sort_keys=True, default=str
    )


@dataclass
class HostSample:
    """One poll of one host, ordered by when it began."""

    sequence: int
    host: dict[str, Any]
    # Placement revisions when the poll began.
    before: dict[tuple[str, int], int]
    report: dict[str, Any] | None
    inventory: list[dict[str, Any]] | None
    error: str | None


@dataclass
class StartView:
    """A lab as read under its file and quota locks, for one reservation."""

    lab: dict[str, Any]
    lab_path: str
    quota: Any
    # Persists the chosen host in the lab file; called while the locks are held.
    assign: Callable[[str], None] = lambda _host_id: None


class ClusterService:
    def __init__(self) -> None:
        self._loop = None
        self._locks: dict[tuple, asyncio.Lock] = {}
        self._task: asyncio.Task | None = None
        self._cycle = 0
        self._lab_stamps: dict[str, int] = {}
        # Nodes with a start between reservation and the host's answer.
        self._starting: set[tuple[str, int]] = set()
        self._captures: set[tuple[str, int, int]] = set()
        # Background work: at most one task per name, each with coalesced input.
        self._tasks: dict[tuple, asyncio.Task] = {}
        self._closed = False
        self._pool: ThreadPoolExecutor | None = None
        self._sequence = itertools.count(1)
        # Per host: newest poll applied and reconciled, and failed polls so far.
        self._applied: dict[str, int] = {}
        self._reconciled: dict[str, int] = {}
        self._failures: dict[str, int] = {}
        # Newest healthy poll awaiting reconciliation, one per host.
        self._pending: dict[str, tuple[HostSample, int]] = {}
        # Hosts reconciled or found unreachable at least once, and hosts back
        # from a stale spell whose networks still need repair.
        self._surveyed: set[str] = set()
        self._rejoined: set[str] = set()
        self._converge_due = False
        self._announcements: set[tuple[str, int]] = set()

    def _lock(self, *key: Any) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if loop is not self._loop:
            self._loop, self._locks = loop, {}
        return self._locks.setdefault(key, asyncio.Lock())

    def is_starting(self, lab_id: str, node_id: int) -> bool:
        return (str(lab_id), int(node_id)) in self._starting

    def starting_node_ids(self, lab_id: str) -> set[int]:
        # Copied first: callers may be off the event loop that changes the set.
        return {node_id for lab, node_id in tuple(self._starting) if lab == str(lab_id)}

    @staticmethod
    def _busy() -> ClusterError:
        return ClusterError(
            "operation_pending",
            "A node operation is still in progress. Nothing was changed; retry when it finishes.",
        )

    @asynccontextmanager
    async def exclusive(self, lab_id: str, node_ids: Iterable[int]) -> AsyncIterator[None]:
        """Keep starts and reconciliation away from nodes that are being removed."""
        keys = [(str(lab_id), int(node_id)) for node_id in sorted(set(node_ids))]
        held: list[asyncio.Lock] = []
        try:
            for key in keys:
                if key in self._starting:
                    raise self._busy()
                lock = self._lock("node", *key)
                try:
                    await asyncio.wait_for(lock.acquire(), _NODE_WAIT_S)
                except asyncio.TimeoutError:
                    raise self._busy() from None
                held.append(lock)
            yield
        finally:
            for lock in held:
                lock.release()

    # -- state -----------------------------------------------------------

    async def require_state(self, db: AsyncSession) -> None:
        """Load cluster state before deciding where a node lives; fail closed."""
        if cluster_registry.loaded:
            return
        try:
            await self.load(db)
        except Exception as exc:  # noqa: BLE001 - any failure leaves ownership unknown
            _logger.warning("cluster state could not be loaded", exc_info=True)
            raise ClusterError(
                "host_unknown_state",
                "Cluster state cannot be loaded, so the node's host is unknown. Nothing was changed.",
                status=503,
            ) from exc

    async def load(self, db: AsyncSession) -> None:
        """Fill the registry mirror from the database (idempotent)."""
        async with self._lock("load"):
            if cluster_registry.loaded:
                return
            for row in (await db.execute(select(ClusterHost))).scalars().all():
                self._mirror_host(row)
            for row in (await db.execute(select(ClusterPlacement))).scalars().all():
                entry = {field: getattr(row, field) for field in _PLACEMENT_FIELDS}
                entry.update(lab_id=row.lab_id, node_id=row.node_id)
                cluster_registry.put(entry, dirty=False)
            cluster_registry.loaded = True
            await db.rollback()

    async def announce(self, lab_id: str, node_id: int) -> None:
        """Publish the current placement after a synchronous lifecycle request."""
        entry = cluster_registry.get(lab_id, node_id)
        if entry:
            await self._publish(entry, message=entry.get("error"))

    @staticmethod
    def _mirror_host(row: ClusterHost) -> None:
        previous = cluster_registry.hosts.get(row.id) or {}
        cluster_registry.hosts[row.id] = {
            "id": row.id, "name": row.name, "is_local": row.is_local, "address": row.address,
            "port": row.port, "tunnel_port": row.tunnel_port,
            "underlay_interface": row.underlay_interface, "drained": row.drained,
            "last_seen": row.last_seen, "last_error": row.last_error,
            "report": dict(row.report or {}), "checks": list(row.checks or []),
            "inventory": previous.get("inventory") or [],
        }
        if row.is_local:
            cluster_registry.local_id = row.id

    async def flush(self, db: AsyncSession) -> None:
        """Write changes made on synchronous paths to the database."""
        async with self._lock("flush"):
            await self._flush(db)

    async def _flush(self, db: AsyncSession) -> None:
        with cluster_registry.lock:
            dirty = list(cluster_registry.dirty)
            cluster_registry.dirty.clear()
            entries = [copy.deepcopy(cluster_registry.placements[key]) for key in dirty]
        if not entries:
            return
        try:
            for entry in entries:
                row = await db.get(
                    ClusterPlacement, (entry["lab_id"], entry["node_id"]), populate_existing=True
                )
                if row is None:
                    row = ClusterPlacement(lab_id=entry["lab_id"], node_id=entry["node_id"])
                    db.add(row)
                defaults = {"lab_path": "", "kind": "", "link_digest": "", "networks": [], "revision": 1}
                for field in _PLACEMENT_FIELDS:
                    value = entry.get(field)
                    setattr(row, field, defaults.get(field) if value is None else value)
                row.updated_at = int(time.time())
            await db.commit()
        except BaseException:
            with cluster_registry.lock:
                cluster_registry.dirty.update(dirty)
            await db.rollback()
            raise

    async def ensure_local_host(self, db: AsyncSession) -> str:
        await self.load(db)
        async with self._lock("local"):
            if cluster_registry.local_id is None:
                import socket

                row = ClusterHost(
                    id=str(uuid.uuid4()), name=socket.gethostname()[:128], is_local=True,
                    address="", port=0, tunnel_port=0, underlay_interface="", drained=False,
                    created_at=int(time.time()), report={}, checks=[],
                )
                db.add(row)
                await db.commit()
                self._mirror_host(row)
        if not cluster_registry.hosts[cluster_registry.local_id].get("report"):
            await self.refresh_host(db, cluster_registry.local_id)
        return cluster_registry.local_id

    # -- enrollment ------------------------------------------------------

    @staticmethod
    def _limit_error() -> ClusterError:
        return ClusterError(
            "host_limit",
            f"This release supports at most {HOST_LIMIT} compute hosts, including the controller. "
            "Remove a host or a pending enrollment first.",
        )

    async def create_enrollment(
        self, db: AsyncSession, *, actor: str, name: str, controller_url: str,
    ) -> dict[str, Any]:
        await self.ensure_local_host(db)
        settings = get_settings()
        url = (settings.CLUSTER_CONTROLLER_URL.strip() or controller_url).rstrip("/")
        async with self._lock("enroll"):
            now = int(time.time())
            # An unused, unexpired command holds one of the release's slots.
            pending = await self.pending_enrollments(db)
            if len(cluster_registry.hosts) + len(pending) >= HOST_LIMIT:
                raise self._limit_error()
            token_id, secret = secrets.token_hex(8), secrets.token_urlsafe(32)
            expires = now + settings.CLUSTER_ENROLLMENT_TTL_SECONDS
            db.add(ClusterEnrollment(
                id=token_id, token_hash=token_key(secret), name=name[:128], created_by=actor,
                created_at=now, expires_at=expires,
            ))
            await db.commit()
        pki = cluster_registry.pki()
        from app.services.cluster.pki import fingerprint

        ca_fingerprint = await asyncio.to_thread(lambda: fingerprint(pki.ca_pem()))
        # The token travels on standard input from a shell builtin, so it is in
        # no process list and not in sudo's log of the command.
        command = shlex.join(["printf", "%s\\n", f"{token_id}.{secret}"]) + " | " + shlex.join([
            "sudo", "./deploy/scripts/install-agent.sh", "--controller", url,
            "--ca-fingerprint", ca_fingerprint, "--token-stdin",
        ])
        await audit_service.record(
            "cluster.enrollment_create", actor=actor, target_type="cluster_enrollment",
            target_id=token_id, target_name=name or None, detail={"expires_at": expires},
        )
        return {
            "enrollment_id": token_id, "command": command, "expires_at": expires,
            "ca_fingerprint": ca_fingerprint,
        }

    async def pending_enrollments(self, db: AsyncSession) -> list[dict[str, Any]]:
        rows = (await db.execute(
            select(ClusterEnrollment).where(
                ClusterEnrollment.used_at.is_(None),
                ClusterEnrollment.expires_at > int(time.time()),
            )
        )).scalars().all()
        return [
            {"enrollment_id": r.id, "name": r.name, "expires_at": r.expires_at,
             "created_by": r.created_by}
            for r in rows
        ]

    async def cancel_enrollment(self, db: AsyncSession, enrollment_id: str, *, actor: str) -> None:
        async with self._lock("enroll"):
            row = await db.get(ClusterEnrollment, enrollment_id)
            if row is None or row.used_at is not None:
                raise ClusterError("enrollment_missing", "No unused enrollment with that id.", status=404)
            await db.delete(row)
            await db.commit()
        await audit_service.record(
            "cluster.enrollment_cancel", actor=actor, target_type="cluster_enrollment",
            target_id=enrollment_id,
        )

    async def complete_enrollment(self, db: AsyncSession, request: dict[str, Any]) -> dict[str, Any]:
        await self.ensure_local_host(db)
        proof = str(request.pop("proof", ""))
        invalid = ClusterError("enrollment_token_invalid", "The enrollment token is not valid.", status=403)
        async with self._lock("enroll"):
            row = await db.get(ClusterEnrollment, str(request.get("token_id", "")))
            # Verify possession of the secret before revealing anything about it.
            if row is None or not hmac.compare_digest(proof, enrollment_proof(row.token_hash, request)):
                raise invalid
            now = int(time.time())
            if row.used_at is not None:
                raise ClusterError(
                    "enrollment_token_used", "This enrollment token was already used.", status=403
                )
            if row.expires_at <= now:
                raise ClusterError(
                    "enrollment_token_expired",
                    "This enrollment token has expired. Generate a new command.", status=403,
                )
            if len(cluster_registry.hosts) >= HOST_LIMIT:
                raise self._limit_error()
            address = str(request.get("address") or "").strip()
            try:
                parsed = ipaddress.ip_address(address)
                usable = not (parsed.is_unspecified or parsed.is_multicast)
            except ValueError:
                usable = bool(_HOSTNAME.fullmatch(address))
            ports = [request.get("port"), request.get("tunnel_port")]
            interface = str(request.get("underlay_interface") or "")
            if (
                not usable or not _INTERFACE.fullmatch(interface)
                or any(type(p) is not int or not 0 < p < 65536 for p in ports) or ports[0] == ports[1]
            ):
                raise ClusterError("invalid_request", "The agent address or ports are invalid.", status=400)
            if any(
                h["address"] == address and h["port"] == ports[0] for h in cluster_registry.hosts.values()
            ):
                raise ClusterError("host_exists", "A host with this address is already enrolled.")
            host_id = str(uuid.uuid4())
            pki = cluster_registry.pki()
            try:
                certificate = await asyncio.to_thread(
                    pki.sign_agent, str(request.get("csr", "")).encode(), host_id
                )
            except ValueError as exc:
                raise ClusterError("invalid_request", "Invalid certificate request.", status=400) from exc
            claimed = await db.execute(
                update(ClusterEnrollment)
                .where(ClusterEnrollment.id == row.id, ClusterEnrollment.used_at.is_(None))
                .values(used_at=now, host_id=host_id)
            )
            if claimed.rowcount != 1:
                await db.rollback()
                raise ClusterError("enrollment_token_used", "This enrollment token was already used.", status=403)
            host = ClusterHost(
                id=host_id, name=(row.name or str(request.get("name") or address))[:128],
                is_local=False, address=address, port=ports[0], tunnel_port=ports[1],
                underlay_interface=interface, drained=False, created_at=now, report={},
                checks=[{"id": "identity", "state": "ok", "message": "Enrollment token verified."},
                        {"id": "runtime", "state": "pending", "message": "Waiting for the agent."},
                        {"id": "overlay", "state": "pending", "message": "Waiting for the agent."},
                        {"id": "ready", "state": "pending", "message": "Waiting for the agent."}],
            )
            actor, host_name = row.created_by, host.name
            db.add(host)
            await db.commit()
            self._mirror_host(host)
        await audit_service.record(
            "cluster.host_enroll", actor=actor, target_type="cluster_host",
            target_id=host_id, target_name=host_name, detail={"address": address},
        )
        return {
            "host_id": host_id, "certificate": certificate.decode(),
            "ca_certificate": (await asyncio.to_thread(pki.ca_pem)).decode(),
        }

    # -- health ----------------------------------------------------------

    @staticmethod
    def _checks(host: dict[str, Any], report: dict[str, Any] | None, error: str | None) -> list[dict]:
        name = host["name"]

        def check(check_id: str, ok: bool, message: str) -> dict:
            return {"id": check_id, "state": "ok" if ok else "failed", "message": message}

        if report is None:
            return [
                check("identity", False, f"{name}: {error}"),
                {"id": "runtime", "state": "pending", "message": "Waiting for the agent."},
                {"id": "overlay", "state": "pending", "message": "Waiting for the agent."},
                check("ready", False, f"{name}: the host is not reachable."),
            ]
        capabilities = report.get("capabilities") or {}
        found = sorted(k for k, v in (capabilities.get("runtimes") or {}).items() if v)
        runtime_ok = bool(found) or bool(host["is_local"])
        overlay_ok = bool(capabilities.get("overlay")) or bool(host["is_local"])
        return [
            check("identity", True, "Mutually authenticated." if not host["is_local"] else "Local host."),
            check("runtime", runtime_ok,
                  f"Available: {', '.join(found)}." if found else f"{name}: no runtime was found."),
            check("overlay", overlay_ok,
                  "Overlay networking supported." if capabilities.get("overlay")
                  else f"{name}: overlay networking is not supported."),
            check("ready", runtime_ok and overlay_ok,
                  "Ready." if runtime_ok and overlay_ok else f"{name}: resolve the failed checks and retry."),
        ]

    async def _sample(self, host_id: str, executor: Executor | None = None) -> HostSample | None:
        """Ask one host for telemetry and inventory. No database access."""
        host = cluster_registry.hosts.get(host_id)
        if host is None:
            return None
        sequence = next(self._sequence)
        with cluster_registry.lock:
            before = {
                key: entry["revision"] for key, entry in cluster_registry.placements.items()
                if entry["host_id"] == host_id
            }

        async def call(function):
            if executor is None:
                return await asyncio.to_thread(function)
            return await asyncio.get_running_loop().run_in_executor(executor, function)

        try:
            agent = cluster_registry.agent(host_id)
            report = await call(agent.status)
            inventory = await call(agent.inventory)
            error = None
        except ClusterError as exc:
            report, inventory, error = None, None, exc.message
        except Exception as exc:  # noqa: BLE001 - one host must not stop the others
            _logger.exception("sampling host %s failed", host_id)
            report, inventory, error = None, None, type(exc).__name__
        return HostSample(sequence, host, before, report, inventory, error)

    async def refresh_host(self, db: AsyncSession, host_id: str) -> None:
        """Sample one host and reconcile the placements it owns."""
        await self._apply_sample(db, host_id, await self._sample(host_id))

    async def _apply_sample(
        self, db: AsyncSession, host_id: str, sample: HostSample | None,
    ) -> None:
        if sample is None:
            return
        failures = await self._apply_health(db, host_id, sample)
        if failures is None:
            return
        if self._lock("reconcile", host_id).locked():
            # A request must not wait behind slow recovery of this host.
            self._queue_recovery(host_id, sample, failures)
        else:
            await self._recover(db, host_id, sample, failures)

    async def _apply_health(
        self, db: AsyncSession, host_id: str, sample: HostSample,
    ) -> int | None:
        """Record one poll's verdict on a host. Never calls a host.

        Events are always sent after the host lock is released: a slow
        subscriber must not hold up this host's polls or its drain.

        Returns the host's failure count when the sample is healthy and may be
        reconciled, else ``None``. An older poll never overrides a newer one.
        """
        async with self._lock("host", host_id):
            if sample.sequence < self._applied.get(host_id, 0):
                return None
            row = await db.get(ClusterHost, host_id, populate_existing=True)
            if row is None:
                return None
            self._applied[host_id] = sample.sequence
            report = sample.report
            if report is None:
                # Before any await: recovery from earlier polls is now void.
                self._failures[host_id] = self._failures.get(host_id, 0) + 1
                self._pending.pop(host_id, None)
            elif host_rules.is_stale(cluster_registry.hosts.get(host_id) or {}):
                self._rejoined.add(host_id)
            row.checks = self._checks(sample.host, report, sample.error)
            row.last_error = sample.error
            if report is not None:
                row.report = report
                row.last_seen = int(time.time())
            await db.commit()
            self._mirror_host(row)
            cluster_registry.hosts[host_id]["inventory"] = sample.inventory or []
            if report is not None:
                return self._failures.get(host_id, 0)
            # Last sample is kept for display; it is stale, and says so.
            cluster_registry.hosts[host_id]["last_seen"] = None
            self._surveyed.add(host_id)
            await self._mark_unreachable(db, host_id, defer=True)
            return None

    async def _recover(
        self, db: AsyncSession, host_id: str, sample: HostSample, failures: int,
    ) -> None:
        """Reconcile one host's placements from a healthy poll, one at a time."""
        def current() -> bool:
            return self._failures.get(host_id, 0) == failures

        async with self._lock("reconcile", host_id):
            if sample.sequence < self._reconciled.get(host_id, 0) or not current():
                return
            self._reconciled[host_id] = sample.sequence
            try:
                await self._reconcile_host(db, host_id, sample.inventory, sample.before, current)
            finally:
                self._surveyed.add(host_id)
            if host_id in self._rejoined:
                self._rejoined.discard(host_id)
                self._converge_due = True

    async def _publish(self, entry: dict[str, Any], **extra: Any) -> None:
        if not entry.get("lab_path"):
            return
        await ws_hub.publish(entry["lab_path"], "node_runtime", {
            "node_id": entry["node_id"], "host_id": entry["host_id"],
            "operation_id": entry["operation_id"], "state": entry["state"], **extra,
        }, identity=entry["lab_id"])

    async def _set(
        self, db: AsyncSession, key: tuple, *, defer: bool = False, **changes: Any,
    ) -> dict[str, Any]:
        previous = cluster_registry.get(*key)
        entry = cluster_registry.update(key, **changes)
        if entry["state"] not in ACTIVE_STATES:
            # Reconciliation found it stopped: its relay must not stay open.
            console_relay.close(key)
        changed = previous["state"] != entry["state"]
        if changed and defer:
            # Queued first: a failed flush must not lose the transition, which
            # later passes no longer see as a change.
            self._announcements.add(key)
            self._spawn(("announce",), self._announce_pending)
        await self.flush(db)
        if changed and not defer:
            # Publish what holds now: another task may have changed it.
            latest = cluster_registry.get(*key) or entry
            await self._publish(latest, message=latest.get("error"))
        return entry

    async def _announce_pending(self) -> None:
        """Send deferred events, so a slow subscriber cannot delay health polls."""
        while self._announcements:
            key = self._announcements.pop()
            try:
                await self.announce(*key)
            except Exception:  # noqa: BLE001 - one event must not drop the rest
                _logger.warning("node %s/%s was not announced", *key, exc_info=True)

    async def _mark_unreachable(
        self, db: AsyncSession, host_id: str, *, defer: bool = False,
    ) -> None:
        with cluster_registry.lock:
            keys = list(cluster_registry.placements)
        for key in keys:
            # Read again each time: it may have changed while the last was saved.
            entry = cluster_registry.get(*key)
            if entry and entry["host_id"] == host_id and entry["state"] == "running":
                await self._set(
                    db, key, defer=defer, state="unknown",
                    error="The compute host stopped answering.",
                )

    async def _reconcile_host(
        self, db: AsyncSession, host_id: str, inventory: list[dict], before: dict,
        current: Callable[[], bool],
    ) -> None:
        """``current`` turns false once a later poll of the host has failed."""
        observed = {(item["lab_id"], item["node_id"]): item for item in inventory}
        local = host_id == cluster_registry.local_id
        for key, revision in before.items():
            lock = self._lock("node", *key)
            if lock.locked():
                continue
            async with lock:
                entry = cluster_registry.get(*key)
                # Anything that changed since sampling began is newer than the sample.
                if not current():
                    return
                if entry is None or entry["revision"] != revision or entry["host_id"] != host_id:
                    continue
                item = observed.get(key)
                if item is not None and item.get("running") is True:
                    cluster_registry.update(
                        key, generation=item.get("generation"), metrics=item.get("metrics") or {}
                    )
                    changes: dict[str, Any] = {
                        "state": "running", "error": None, "data_host_id": host_id,
                    }
                    if not entry.get("link_digest"):
                        changes["link_digest"] = _OBSERVED
                    if not entry.get("networks"):
                        changes["networks"] = await self._lab_uids(key)
                        if not current() or self._moved(key, revision):
                            continue
                    if any(entry.get(name) != value for name, value in changes.items()):
                        await self._set(db, key, **changes)
                    continue
                if entry["state"] not in ACTIVE_STATES:
                    continue
                if item is None and confirmed_on_host(entry):
                    # Seen alive here and now unknown to the host: no proof of a
                    # stop, so nothing is released.
                    if entry["state"] != "unknown":
                        await self._set(
                            db, key, state="unknown",
                            error="The compute host no longer knows this node; it cannot be "
                                  "proven stopped.",
                        )
                    continue
                if item is not None and item.get("running") is None:
                    if entry["state"] == "running":
                        await self._set(
                            db, key, state="unknown",
                            error="The compute host cannot determine the node's state.",
                        )
                    continue
                if entry["state"] in ("reserved", "unknown"):
                    try:
                        operation = await asyncio.to_thread(
                            cluster_registry.agent(host_id).operation, entry["operation_id"]
                        )
                    except ClusterError:
                        continue
                    if not current() or self._moved(key, revision):
                        continue
                    state = operation.get("state")
                    if state == "running":
                        continue
                    age = time.time() - float(entry.get("reserved_at") or 0)
                    if state == "unknown" and age < _UNSEEN_OPERATION_GRACE_S:
                        continue
                    # Absence needs a fence: an explicit probe that also keeps a
                    # delayed copy of the request from starting.
                    if item is None or state in ("unknown", "interrupted"):
                        try:
                            await asyncio.to_thread(self._fence, host_id, entry)
                        except ClusterError:
                            continue
                        # The fence itself advanced the revision by one.
                        if not current() or self._moved(key, revision + 1):
                            continue
                    new_state = "stopped" if state == "succeeded" else "failed"
                    await self._set(
                        db, key, state=new_state, networks=[],
                        revision=cluster_registry.get(*key)["revision"],
                        error=operation.get("error") or "The start did not complete.",
                    )
                else:
                    await self._set(db, key, state="stopped", networks=[], error=None)
        if local:
            return
        # Runtimes the controller has no row for (for example after a restore).
        for key, item in observed.items():
            if not item.get("running"):
                continue
            entry = cluster_registry.get(*key)
            if entry is None:
                async with self._lock("adopt"):
                    await self._adopt(db, host_id, key, item, current)
            elif entry["host_id"] != host_id:
                # Never remove either copy automatically; an operator decides.
                _logger.error(
                    "node %s/%s is also running on host %s, but is assigned to %s",
                    key[0], key[1], host_id, entry["host_id"],
                )

    @staticmethod
    def _moved(key: tuple, revision: int) -> bool:
        """Whether a request replaced the placement while a host was asked."""
        entry = cluster_registry.get(*key)
        return entry is None or entry["revision"] != revision

    def _fence(self, host_id: str, entry: dict[str, Any]) -> None:
        """Make the host reject the unfinished request, and confirm it is stopped."""
        revision = int(entry["revision"]) + 1
        cluster_registry.update((entry["lab_id"], entry["node_id"]), revision=revision)
        result = cluster_registry.agent(host_id).execute({
            "operation_id": str(uuid.uuid4()), "action": "stop", "revision": revision,
            "node_id": entry["node_id"],
            "expect_known": confirmed_on_host(entry),
            "lab": {"id": entry["lab_id"], "nodes": {str(entry["node_id"]): {
                "id": entry["node_id"], "type": entry.get("kind") or "qemu"}}},
        })
        if result.get("running") is not False:
            raise ClusterError("operation_pending", "The node could not be confirmed stopped.")

    async def _lab_uids(self, key: tuple) -> list[str]:
        path = await find_runtime_lab_path(get_settings().LABS_DIR, key[0])
        if not path:
            return []
        try:
            lab = await asyncio.to_thread(LabService.read_lab_json_static, path)
            return overlay_uids(lab, key[1])
        except (OSError, ValueError, KeyError):
            return []

    async def _adopt(
        self, db: AsyncSession, host_id: str, key: tuple, item: dict,
        current: Callable[[], bool],
    ) -> None:
        path = await find_runtime_lab_path(get_settings().LABS_DIR, key[0])
        if not path:
            return
        data = await asyncio.to_thread(LabService.read_lab_json_static, path)
        node = (data.get("nodes") or {}).get(str(key[1]))
        if not node:
            return
        cpu, ram = NodeRuntimeService().node_quota_resources(node)
        entry = {
            "lab_id": key[0], "node_id": key[1], "lab_path": path, "owner": None,
            "host_id": host_id, "data_host_id": host_id, "state": "running",
            "kind": item.get("kind") or node.get("type") or "", "cpu": cpu, "ram_mb": ram,
            "operation_id": str(uuid.uuid4()), "revision": 1, "link_digest": _OBSERVED, "error": None,
            "networks": overlay_uids(data, key[1]), "generation": item.get("generation"),
        }
        # Removal holds this lock while it deletes the host's placements, so a
        # host removed during the reads above is seen here and nothing is saved.
        async with self._lock("host", host_id):
            if host_id not in cluster_registry.hosts or not current() or cluster_registry.get(*key):
                return
            cluster_registry.put(entry)
        self._converge_due = True
        await self.flush(db)

    # -- placement -------------------------------------------------------

    def should_handle(self, node: dict[str, Any]) -> bool:
        """Whether a start must go through cluster placement.

        A standalone installation keeps its existing start path.
        """
        return bool(
            cluster_registry.enabled
            or node.get("placement_host_id")
            or node.get("assigned_host_id")
        )

    async def _agent_has_image(self, host_id: str, node: dict[str, Any]) -> dict[str, Any]:
        try:
            agent = cluster_registry.agent(host_id)
            return await asyncio.to_thread(agent.resolve_image, node)
        except ClusterError:
            return {"present": False}

    def _choose_host(
        self, node: dict[str, Any], key: tuple, *, pinned: str | None,
        data_host: str | None, cpu, ram, network_list: list[dict], images: dict[str, dict],
    ) -> str:
        """Pick a host from samples already taken. No I/O with other hosts."""
        kind = str(node.get("type") or "")
        required = data_host or pinned
        if required and required not in cluster_registry.hosts:
            raise ClusterError(
                "pinned_host_unavailable", "The node's assigned compute host is no longer enrolled."
            )
        candidates = [required] if required else sorted(cluster_registry.hosts)
        local = cluster_registry.local_id
        if any(host_id not in images for host_id in candidates):
            raise ClusterError(
                "operation_superseded", "Placement changed while hosts were checked. Retry the start."
            )
        local_image = images.get(local) or {"present": False}
        eligible, refusals = [], []
        for host_id in candidates:
            host = cluster_registry.hosts[host_id]
            reasons = host_rules.ineligibility(
                host, kind=kind, cpu=cpu, ram_mb=ram, exclude=key
            )
            if host_id != local and any(networks.host_bound(n) for n in network_list):
                reasons.append({
                    "reason": "network_unavailable",
                    "message": f"{host['name']}: the node uses a network bound to the controller host.",
                })
            capabilities = (host.get("report") or {}).get("capabilities") or {}
            if host_id != local and not capabilities.get("overlay") and any(
                not networks.host_bound(n) for n in network_list
            ):
                reasons.append({
                    "reason": "network_unavailable",
                    "message": f"{host['name']}: overlay networking is not supported, and the "
                               "node has network links.",
                })
            if not reasons:
                image = images[host_id]
                if not image.get("present") and not local_image.get("present"):
                    reasons.append({
                        "reason": "missing_image",
                        "message": f"{host['name']}: image {node.get('image')!r} is not available.",
                    })
                elif not image.get("present") and self._transfer_short_of_disk(host, local_image):
                    reasons.append({
                        "reason": "insufficient_disk",
                        "message": f"{host['name']}: not enough free storage to copy the image.",
                    })
                else:
                    eligible.append((host_rules.rank_key(host, bool(image.get("present"))), host_id))
            refusals.extend(reasons)
        if eligible:
            return min(eligible)[1]
        if data_host:
            raise ClusterError(
                refusals[0]["reason"],
                f"This node's disk is on {cluster_registry.host_name(data_host)} and cannot move. "
                + " ".join(r["message"] for r in refusals),
                data={"reasons": refusals},
            )
        if pinned:
            raise ClusterError(
                "pinned_host_unavailable", " ".join(r["message"] for r in refusals),
                data={"reasons": refusals},
            )
        distinct = {r["reason"] for r in refusals}
        raise ClusterError(
            distinct.pop() if len(distinct) == 1 else "no_eligible_host",
            "No eligible compute host. " + " ".join(r["message"] for r in refusals),
            data={"reasons": refusals},
        )

    @staticmethod
    def _transfer_short_of_disk(host: dict[str, Any], local_image: dict[str, Any]) -> bool:
        """Whether copying the controller's image would eat into the free-disk floor.

        Docker image sizes are not known here and are not counted.
        """
        needed = 0
        for relative in local_image.get("files") or []:
            try:
                needed += artifacts.safe_path("images", relative).stat().st_size
            except (OSError, ClusterError):
                continue
        free = int(((host.get("report") or {}).get("resources") or {}).get("disk_free_mb") or 0)
        return free - needed // 1048576 < get_settings().CLUSTER_MIN_FREE_DISK_MB

    def _group_host(self, lab: dict[str, Any], key: tuple) -> str | None:
        """The host the node's co-location group is bound to, if any member is."""
        nodes = lab.get("nodes") or {}
        group = (nodes.get(str(key[1])) or {}).get("placement_group")
        if not group:
            return None
        held, pinned = set(), set()
        for node_id, member in nodes.items():
            if int(node_id) == key[1] or member.get("placement_group") != group:
                continue
            entry = cluster_registry.get(key[0], int(node_id))
            holder = cluster_registry.target(entry) if entry else None
            runtime = NodeRuntimeService()
            if holder is None and (
                runtime.is_node_running(key[0], int(node_id))
                or runtime._work_dir(key[0], int(node_id)).exists()
            ):
                holder = cluster_registry.local_id
            if holder:
                held.add(holder)
            elif member.get("placement_host_id"):
                pinned.add(member["placement_host_id"])
        found = held or pinned
        if len(found) > 1:
            raise ClusterError(
                "pinned_host_unavailable",
                "This node's template keeps it with its partner nodes, which are on or pinned to "
                "different hosts. Give them one host.",
            )
        return next(iter(found), None)

    def _network_guests(self, current: tuple):
        """Hosts that already have guests on a network."""

        def guests_for(uid: str, lab: dict[str, Any], network_id: int) -> set[str]:
            found = set()
            with cluster_registry.lock:
                for key, entry in cluster_registry.placements.items():
                    if key != current and entry["state"] in ACTIVE_STATES and uid in (entry.get("networks") or []):
                        found.add(entry["host_id"])
            # Local nodes started without placement are on this host.
            lab_id = str(lab["id"])
            runtime = NodeRuntimeService()
            for node_id in (lab.get("nodes") or {}):
                key = (lab_id, int(node_id))
                if key == current or cluster_registry.get(*key):
                    continue
                if network_id in networks.node_network_ids(lab, int(node_id)) and runtime.is_node_running(*key):
                    found.add(cluster_registry.local_id)
            return found

        return guests_for

    async def _transfer(self, host_id: str, node: dict[str, Any], publish) -> None:
        """Copy the node's immutable inputs to a remote host."""
        if host_id == cluster_registry.local_id:
            return
        agent = cluster_registry.agent(host_id)
        name = cluster_registry.host_name(host_id)
        kind = str(node.get("type") or "")

        loop = asyncio.get_running_loop()
        shown = [-1]

        def progress(sent: int, total: int) -> None:
            # Called from the transfer thread; every fifth percent is enough.
            percent = sent * 100 // total
            if percent // 5 != shown[0] // 5 or percent == 100 and shown[0] != 100:
                shown[0] = percent
                asyncio.run_coroutine_threadsafe(publish(
                    progress="images", percent=percent, bytes_sent=sent, bytes_total=total,
                    message=f"Copying image data to {name}: {percent}%.",
                ), loop)

        def send() -> None:
            shown[0] = -1
            templates = artifacts.manifest(("templates", p) for p in artifacts.template_files(node))
            agent.sync_artifacts(templates)
            if kind == "docker":
                reference = str(node.get("image") or "")
                source = artifacts.docker_image_id(reference)
                present = agent.resolve_image(node)
                if source is None:
                    if present.get("present"):
                        return
                    raise ClusterError("missing_image", f"Docker image {reference!r} is not available.")
                if present.get("docker_id") == source:
                    return
                if present.get("present"):
                    raise ClusterError(
                        "image_conflict", f"{name} holds a different image tagged {reference!r}."
                    )
                with artifacts.docker_save(reference) as handle:
                    agent.send_docker_image(handle, progress=progress)
                return
            files = artifacts.image_files(node)
            if files:
                shown[0] = -1
                agent.sync_artifacts(
                    artifacts.manifest(("images", p) for p in files), progress=progress
                )
            elif not agent.resolve_image(node).get("present"):
                raise ClusterError("missing_image", f"Image {node.get('image')!r} is not available.")

        await publish(progress="images", message=f"Preparing images on {name}.")
        await asyncio.to_thread(send)

    async def start_node(
        self, db: AsyncSession, lab: dict[str, Any], node_id: int, *, lab_path: str, quota: Any,
        admission: Callable[[], AsyncContextManager[StartView]] | None = None,
    ) -> dict[str, Any]:
        """Place and start one node. Safe to repeat; finishes once begun.

        ``admission`` holds the lab file and quota locks for the reservation
        alone; host RPCs and image transfer run without them. Without it the
        given lab and quota are used as they are.
        """
        @asynccontextmanager
        async def as_given() -> AsyncIterator[StartView]:
            yield StartView(lab, lab_path, quota)

        task = asyncio.ensure_future(self._start_node(db, lab, node_id, admission or as_given))
        entry, cancelled = await wait_for_mutation(task)
        if cancelled:
            raise asyncio.CancelledError
        return entry

    async def _start_node(
        self, db: AsyncSession, lab: dict[str, Any], node_id: int,
        admission: Callable[[], AsyncContextManager[StartView]],
    ) -> dict[str, Any]:
        await self.ensure_local_host(db)
        await self.flush(db)
        key = (str(lab.get("id") or ""), int(node_id))
        if not isinstance((lab.get("nodes") or {}).get(str(node_id)), dict):
            raise ClusterError("node_missing", "Node does not exist.", status=404)
        async with self._lock("node", *key):
            self._starting.add(key)
            try:
                entry = cluster_registry.get(*key)
                resume = None
                if entry and entry["state"] in ACTIVE_STATES:
                    resume = await self._resolve_active(db, key, entry)
                    entry = cluster_registry.get(*key)
                    if entry["state"] == "running":
                        return entry
                images = await self._probe(db, lab, key, resume)
                async with admission() as view:
                    ticket = await self._reserve(db, view, key, resume, images)
                return await self._dispatch(db, key, ticket)
            finally:
                self._starting.discard(key)

    def _requirements(self, lab: dict[str, Any], key: tuple) -> dict[str, Any]:
        """Where a node is allowed to start, from the lab and its history."""
        local = cluster_registry.local_id
        node = (lab.get("nodes") or {}).get(str(key[1]))
        if str(lab.get("id") or "") != key[0] or not isinstance(node, dict):
            raise ClusterError("node_missing", "Node does not exist.", status=404)
        runtime = NodeRuntimeService()
        entry = cluster_registry.get(*key)
        local_running = runtime.is_node_running(*key)
        data_host = (entry or {}).get("data_host_id")
        if data_host is None and (local_running or runtime._work_dir(*key).exists()):
            data_host = local
        pinned = node.get("placement_host_id")
        if "placement_host_id" not in node and data_host is None:
            # Existing and legacy nodes stay on the controller's host.
            pinned = local
        together = self._group_host(lab, key)
        if together:
            mine = data_host or pinned or (local if local_running else None)
            if mine and mine != together:
                raise ClusterError(
                    "pinned_host_unavailable",
                    "This node's template keeps it with its partner nodes on "
                    f"{cluster_registry.host_name(together)}.",
                )
            pinned = pinned or together
        return {
            "node": node, "entry": entry, "local_running": local_running,
            "data_host": data_host, "pinned": pinned,
        }

    async def _probe(
        self, db: AsyncSession, lab: dict[str, Any], key: tuple, resume: dict | None,
    ) -> dict[str, Any]:
        """Everything placement needs from other hosts, gathered before any lock."""
        if resume:
            return {}
        need = self._requirements(lab, key)
        local = cluster_registry.local_id
        if need["local_running"]:
            return {}
        required = need["data_host"] or need["pinned"]
        candidates = [required] if required in cluster_registry.hosts else (
            [] if required else sorted(cluster_registry.hosts)
        )
        stale = [h for h in candidates if host_rules.is_stale(cluster_registry.hosts[h])]
        for host_id, sample in await asyncio.gather(*(self._tagged_sample(h) for h in stale)):
            await self._apply_sample(db, host_id, sample)
        wanted = sorted({local, *candidates})
        found = await asyncio.gather(*(self._agent_has_image(h, need["node"]) for h in wanted))
        return {"definition": launch_definition(need["node"]), "hosts": dict(zip(wanted, found))}

    async def _tagged_sample(self, host_id: str) -> tuple[str, HostSample | None]:
        return host_id, await self._sample(host_id)

    async def _reserve(
        self, db: AsyncSession, view: StartView, key: tuple, resume: dict | None,
        images: dict[str, Any],
    ) -> dict[str, Any]:
        """Commit the reservation and the assignment. Runs under the lab locks."""
        runtime = NodeRuntimeService()
        async with self._lock("admission"):
            need = self._requirements(view.lab, key)
            node, entry, quota = need["node"], need["entry"], view.quota
            data_host, pinned = need["data_host"], need["pinned"]
            if data_host and pinned and pinned != data_host:
                raise ClusterError(
                    "data_pinned",
                    f"This node's disk is on {cluster_registry.host_name(data_host)}. Reassignment "
                    "is disabled; wipe the node to place it elsewhere.",
                )
            cpu, ram = runtime.node_quota_resources(node, quota=quota)
            # Committed with the reservation, so that concurrent convergence
            # counts this host before anything is sent to it. An unfinished
            # attempt may have left attachments behind: keep those too.
            uids = set(overlay_uids(view.lab, key[1]))
            if resume:
                target = resume["host_id"]
                operation_id, revision = resume["operation_id"], resume["revision"]
                if (entry or {}).get("operation_id") != operation_id or entry["revision"] != revision:
                    raise ClusterError("operation_superseded", "A newer operation replaced this start.")
                uids |= set(resume.get("networks") or [])
            else:
                if need["local_running"]:
                    target = cluster_registry.local_id
                else:
                    if images.get("definition") != launch_definition(node):
                        raise ClusterError(
                            "operation_superseded",
                            "The node changed while hosts were checked. Retry the start.",
                        )
                    network_list = [
                        view.lab["networks"][str(i)]
                        for i in sorted(networks.node_network_ids(view.lab, key[1]))
                    ]
                    target = self._choose_host(
                        node, key, pinned=pinned, data_host=data_host, cpu=cpu, ram=ram,
                        network_list=network_list, images=images["hosts"],
                    )
                    if quota is not None:
                        try:
                            runtime._enforce_node_quota(quota, cpu, ram)
                        except NodeRuntimeError as exc:
                            raise ClusterError("quota_exceeded", str(exc), status=400) from exc
                operation_id = str(uuid.uuid4())
                revision = int((entry or {}).get("revision") or 0) + 1
            uids = sorted(uids)
            previous_digest = (entry or {}).get("link_digest") if resume else ""
            cluster_registry.put({
                "lab_id": key[0], "node_id": key[1], "lab_path": view.lab_path,
                "owner": getattr(quota, "owner", None) or (entry or {}).get("owner"),
                "host_id": target, "data_host_id": data_host, "state": "reserved",
                "kind": str(node.get("type") or ""), "cpu": cpu, "ram_mb": ram,
                "operation_id": operation_id, "revision": revision,
                "link_digest": previous_digest or "",
                "error": None, "networks": uids, "reserved_at": time.time(),
            })
            await self.flush(db)
            ticket = {
                "lab": copy.deepcopy(view.lab), "lab_path": view.lab_path, "target": target,
                "operation_id": operation_id, "revision": revision, "networks": uids,
                "resume": bool(resume), "data_host": data_host,
                "definition": launch_definition(node),
            }
            try:
                view.assign(target)
            except BaseException as exc:
                await self._abandon(db, key, ticket, str(exc) or type(exc).__name__)
                raise
        return ticket

    @staticmethod
    def _superseded(key: tuple, ticket: dict[str, Any]) -> bool:
        entry = cluster_registry.get(*key)
        return (
            entry is None or entry["operation_id"] != ticket["operation_id"]
            or entry["revision"] != ticket["revision"]
        )

    async def _abandon(self, db: AsyncSession, key: tuple, ticket: dict, message: str) -> None:
        """Nothing was sent to start: release, unless an earlier attempt may exist."""
        # Whatever failed may have left the session unusable.
        await db.rollback()
        if self._superseded(key, ticket):
            await self.flush(db)
            return
        await self._set(
            db, key, state="unknown" if ticket["resume"] else "failed", error=message,
            networks=ticket["networks"] if ticket["resume"] else [],
        )

    async def _check_current(self, db: AsyncSession, key: tuple, ticket: dict) -> None:
        """The locks were released: confirm the start is still wanted."""
        replaced = ClusterError(
            "operation_superseded",
            "The node or its reservation changed while the start was prepared. Retry the start.",
        )
        if self._superseded(key, ticket):
            raise replaced
        lab = None
        paths = [ticket["lab_path"], await find_runtime_lab_path(get_settings().LABS_DIR, key[0])]
        for path in filter(None, paths):
            try:
                found = await asyncio.to_thread(LabService.read_lab_json_static, path)
            except (OSError, ValueError):
                continue
            if str(found.get("id")) == key[0]:
                lab = found
                if path != cluster_registry.get(*key)["lab_path"]:
                    cluster_registry.update(key, lab_path=path)
                break
        node = ((lab or {}).get("nodes") or {}).get(str(key[1]))
        if not isinstance(node, dict) or launch_definition(node) != ticket["definition"]:
            raise replaced

    async def _dispatch(self, db: AsyncSession, key: tuple, ticket: dict[str, Any]) -> dict[str, Any]:
        """Prepare the host and send the start. Holds only the node lock."""
        lab, target = ticket["lab"], ticket["target"]
        operation_id, revision = ticket["operation_id"], ticket["revision"]
        resume, data_host, uids = ticket["resume"], ticket["data_host"], ticket["networks"]
        node_id = key[1]
        node = lab["nodes"][str(node_id)]
        replaced = ClusterError("operation_superseded", "A newer operation replaced this start.")

        async def publish(**extra: Any) -> None:
            await self._publish(cluster_registry.get(*key), **extra)

        try:
            await publish(message=f"Assigned to {cluster_registry.host_name(target)}.")
            request_lab = copy.deepcopy(lab)
            request_lab["nodes"][str(node_id)]["assigned_host_id"] = target
            prepared, attached = await networks.ensure_for_node(
                db, request_lab, node_id, target, self._network_guests(key)
            ) if cluster_registry.enabled else (request_lab, [])
            uids = ticket["networks"] = sorted(set(uids) | set(attached))
            if not self._superseded(key, ticket):
                cluster_registry.update(key, networks=uids)
                await self.flush(db)
            await self._transfer(target, node, publish)
            await self._check_current(db, key, ticket)
        except BaseException as exc:
            message = getattr(exc, "message", None) or str(exc)
            await self._abandon(db, key, ticket, message)
            if isinstance(exc, (OSError, HostNetError)):
                raise ClusterError("operation_failed", message, status=400) from exc
            raise
        cluster_registry.update(key, data_host_id=target)
        await self.flush(db)
        try:
            result = await asyncio.to_thread(
                cluster_registry.agent(target).execute,
                {"operation_id": operation_id, "action": "start", "revision": revision,
                 "lab": prepared, "node_id": int(node_id)},
            )
        except HostUnreachable as exc:
            if not self._superseded(key, ticket):
                await self._set(db, key, state="unknown", error=exc.message)
            raise ClusterError(
                "operation_pending",
                f"{cluster_registry.host_name(target)} did not confirm the start. The reservation "
                "is kept; retry to resume the same operation.", status=503,
            ) from exc
        except ClusterError as exc:
            if exc.reason == "operation_pending":
                raise
            if self._superseded(key, ticket):
                raise replaced from exc
            # A refused resume says nothing about the earlier attempt.
            await self._set(
                db, key, state="unknown" if resume else "failed", error=exc.message,
                data_host_id=target if resume else data_host, networks=uids if resume else [],
            )
            raise
        if self._superseded(key, ticket):
            # A stop was accepted while this start was in flight.
            await self.flush(db)
            raise replaced
        if result.get("state") != "succeeded" or result.get("running") is False:
            if result.get("running") is True:
                await self._set(
                    db, key, state="running", error=result.get("error"),
                    link_digest=_OBSERVED,
                )
            else:
                await self._set(
                    db, key,
                    state="failed" if result.get("running") is False else "unknown",
                    error=result.get("error"),
                    data_host_id=target if result.get("has_data") else data_host,
                    networks=[] if result.get("running") is False else uids,
                )
            raise ClusterError(
                result.get("reason") or "operation_failed",
                f"{cluster_registry.host_name(target)}: {result.get('error') or 'start failed'}",
                status=400,
            )
        cluster_registry.update(key, reserved_at=None)
        return await self._set(
            db, key, state="running", error=None, link_digest=link_digest(lab, node_id),
            data_host_id=target if result.get("has_data") else data_host,
        )

    async def _resolve_active(self, db: AsyncSession, key: tuple, entry: dict) -> dict | None:
        """Learn the truth about an unfinished placement.

        Returns the entry when its operation must be resumed on the same host.
        """
        host_id = entry["host_id"]
        name = cluster_registry.host_name(host_id)
        try:
            agent = cluster_registry.agent(host_id)
            inventory = await asyncio.to_thread(agent.inventory)
            operation = await asyncio.to_thread(agent.operation, entry["operation_id"])
        except HostUnreachable as exc:
            await self._set(db, key, state="unknown", error=exc.message)
            raise ClusterError(
                "host_unknown_state",
                f"{name} is unreachable, so this node may still be running there. A second copy "
                "will not be started.", status=503,
            ) from exc
        item = next((i for i in inventory if (i["lab_id"], i["node_id"]) == key), None)
        if item is not None and item.get("running") is True:
            await self._set(
                db, key, state="running", error=None, data_host_id=host_id,
                link_digest=entry.get("link_digest") or _OBSERVED,
            )
            return None
        if item is None and confirmed_on_host(entry):
            raise ClusterError(
                "host_unknown_state",
                f"{name} no longer knows this node, so it cannot be proven stopped. A second "
                "copy will not be started. Drain the host and verify it by hand.",
            )
        if item is not None and item.get("running") is None:
            raise ClusterError("host_unknown_state", f"{name} cannot determine the node's state.")
        if operation.get("state") == "running":
            raise ClusterError("operation_pending", f"The start is still running on {name}.")
        if operation.get("state") in ("unknown", "interrupted"):
            return entry
        if item is None:
            # A finished operation without any trace of the node is not proof.
            raise ClusterError("host_unknown_state", f"{name} cannot prove the node stopped.")
        # Proven stopped with a finished operation: a new attempt is safe.
        await self._set(db, key, state="stopped", networks=[], error=operation.get("error"))
        return None

    # -- convergence -----------------------------------------------------

    async def sync_lab(self, db: AsyncSession, lab_path: str) -> None:
        """Apply link and network edits to nodes managed on any host."""
        if not cluster_registry.enabled:
            return
        try:
            lab = await asyncio.to_thread(LabService.read_lab_json_static, lab_path)
        except (OSError, ValueError):
            return
        lab_id = str(lab.get("id"))
        with cluster_registry.lock:
            keys = [
                key for key, e in cluster_registry.placements.items()
                if key[0] == lab_id and e["state"] == "running"
            ]
        for key in keys:
            lock = self._lock("node", *key)
            if lock.locked():
                continue
            async with lock:
                entry = cluster_registry.get(*key)
                if not entry or entry["state"] != "running" or str(key[1]) not in (lab.get("nodes") or {}):
                    continue
                digest = link_digest(lab, key[1])
                if digest == entry.get("link_digest"):
                    continue
                try:
                    # Old and new memberships both count until the host confirms.
                    union = sorted(set(entry.get("networks") or []) | set(overlay_uids(lab, key[1])))
                    cluster_registry.update(key, networks=union)
                    await self.flush(db)
                    prepared, attached = await networks.ensure_for_node(
                        db, lab, key[1], entry["host_id"], self._network_guests(key)
                    )
                    if entry["host_id"] != cluster_registry.local_id:
                        await asyncio.to_thread(
                            cluster_registry.run_operation, "reconcile_links", prepared,
                            cluster_registry.get(*key),
                        )
                    applied: dict[str, Any] = {"networks": attached, "link_digest": digest}
                    # Health may have changed meanwhile: keep its explanation.
                    if cluster_registry.get(*key)["state"] == "running":
                        applied["error"] = None
                    cluster_registry.update(key, **applied)
                except Exception as exc:  # noqa: BLE001 - one node must not stop the others
                    if not isinstance(exc, ClusterError):
                        _logger.exception("link convergence of %s/%s failed", *key)
                    await db.rollback()
                    message = getattr(exc, "message", None) or str(exc)
                    cluster_registry.update(key, error=message)
                    await self._publish(
                        cluster_registry.get(*key),
                        reason=getattr(exc, "reason", "operation_failed"), message=message,
                    )
                await self.flush(db)

    @staticmethod
    def _network_in_use(uid: str) -> bool:
        """Whether a placement that may be running is attached to the network."""
        with cluster_registry.lock:
            return any(
                entry["state"] in ACTIVE_STATES and uid in (entry.get("networks") or [])
                for entry in cluster_registry.placements.values()
            )

    async def _owner_lab(self, lab_id: str) -> tuple[str | None, dict[str, Any] | None]:
        """The lab file, only when it is unambiguous and readable."""
        path = await find_runtime_lab_path(get_settings().LABS_DIR, lab_id)
        if not path:
            return None, None
        try:
            lab = await asyncio.to_thread(LabService.read_lab_json_static, path)
        except (OSError, ValueError):
            return path, None
        if str(lab.get("id")) != lab_id or not isinstance(lab.get("networks"), dict):
            return path, None
        return path, lab

    async def tombstone_lab(self, db: AsyncSession, lab_id: str) -> None:
        """Record that a lab was deleted, so its networks may be removed."""
        await db.execute(
            update(ClusterNetworkRecord).where(ClusterNetworkRecord.lab_id == lab_id)
            .values(deleting=True, updated_at=int(time.time()))
        )
        await db.commit()

    async def converge_networks(self, db: AsyncSession) -> None:
        """Repair membership and services, and finish pending removals.

        Removal needs positive proof: a deletion already recorded, or a readable
        owner lab without the network. A lab that cannot be resolved (missing,
        unreadable, duplicated id) leaves its networks as they are.
        """
        records = (await db.execute(select(ClusterNetworkRecord))).scalars().all()
        known = [(r.network_uid, r.lab_id, r.network_id, r.deleting) for r in records]
        for uid, lab_id, network_id, deleting in known:
            try:
                path, lab = await self._owner_lab(lab_id)
                if deleting or (lab is not None and str(network_id) not in lab["networks"]):
                    if self._network_in_use(uid):
                        _logger.warning(
                            "network %s is no longer declared but nodes are attached; kept", uid
                        )
                        continue
                    await networks.remove(db, uid)
                    continue
                if lab is None:
                    _logger.warning(
                        "network %s: its owner lab cannot be resolved; state is unknown", uid
                    )
                    await self._mark_unknown(
                        db, uid, "lab_unresolved",
                        "The lab that owns this network cannot be resolved.",
                    )
                    continue
                guests = self._network_guests((None, None))(uid, lab, network_id)
                record = await networks.converge(db, uid, guests, lab=lab, network_id=network_id)
                if record is not None:
                    for host_id, observation in (record.observed or {}).items():
                        await ws_hub.publish(path, "network_runtime", {
                            "network_id": network_id, "network_uid": uid, "host_id": host_id,
                            "observation": observation,
                        }, identity=str(lab["id"]))
            except Exception as exc:  # noqa: BLE001 - one bad network must not stop the rest
                _logger.warning(
                    "network %s did not converge: %s", uid, getattr(exc, "message", exc),
                    exc_info=not isinstance(exc, ClusterError),
                )
                await db.rollback()
                # An earlier "ready" no longer describes the network.
                try:
                    await self._mark_unknown(
                        db, uid, "converge_failed",
                        getattr(exc, "message", None) or "The network could not be reconciled.",
                    )
                except Exception:  # noqa: BLE001 - the next network still gets its turn
                    _logger.warning("network %s: its state could not be recorded", uid, exc_info=True)
                    await db.rollback()
        if cluster_registry.enabled:
            await self._apply_unrecorded(db, {uid for uid, *_ in known})

    async def _apply_unrecorded(self, db: AsyncSession, recorded: set[str]) -> None:
        """Retry first applies that failed before a record could be kept."""
        for uid, lab, network_id in await networks.unapplied_remote_networks(recorded):
            try:
                await networks.converge(
                    db, uid, set(), lab=lab, network_id=network_id, saved_only=True
                )
            except Exception as exc:  # noqa: BLE001 - one bad network must not stop the rest
                _logger.warning(
                    "network %s was not applied: %s", uid, getattr(exc, "message", exc),
                    exc_info=not isinstance(exc, ClusterError),
                )
                await db.rollback()

    async def _mark_unknown(self, db: AsyncSession, uid: str, reason: str, error: str) -> None:
        record = await db.get(ClusterNetworkRecord, uid)
        if record is None:
            return
        observed = dict(record.observed or {})
        for host_id in record.participants or []:
            observed[host_id] = {
                **(observed.get(host_id) or {}), "ready": False, "reason": reason, "error": error,
            }
        record.observed = observed
        await db.commit()

    async def run_cycle(self, db: AsyncSession) -> None:
        """One complete pass in order: poll, reconcile, converge.

        The background tasks run the same steps independently of each other.
        """
        await self.load(db)
        if not cluster_registry.hosts:
            return
        await self.flush(db)

        # Hosts are asked concurrently so a slow one cannot make the others
        # stale; results are applied one at a time on the session.
        for found in asyncio.as_completed(
            [self._tagged_sample(h) for h in list(cluster_registry.hosts)]
        ):
            await self._apply_sample(db, *(await found))
        await self._network_pass(db)

    async def _network_pass(self, db: AsyncSession) -> None:
        """Apply link edits, and converge networks when due."""
        if not cluster_registry.enabled:
            # With the last remote host gone, existing networks still have to
            # return to standalone use.
            if self._cycle % _NETWORK_EVERY == 0 and (
                await db.execute(select(ClusterNetworkRecord.network_uid).limit(1))
            ).first():
                await self.converge_networks(db)
            self._cycle += 1
            return
        paths = await self._current_paths(db)
        for path in paths:
            await self.sync_lab(db, path)
        edited = await asyncio.to_thread(self._labs_changed, paths)
        if self._converge_due or edited or self._cycle % _NETWORK_EVERY == 0:
            # Cleared first, so a request raised during the pass is kept.
            self._converge_due = False
            try:
                await self.converge_networks(db)
            except BaseException:
                self._converge_due = True
                raise
        self._cycle += 1

    async def _current_paths(self, db: AsyncSession) -> set[str]:
        """Lab files of running placements, following labs that were moved."""
        by_id = await runtime_lab_paths(Path(get_settings().LABS_DIR))
        paths = set()
        with cluster_registry.lock:
            for key, entry in cluster_registry.placements.items():
                if entry["state"] != "running":
                    continue
                path = by_id.get(key[0])
                if not path:
                    continue
                if entry.get("lab_path") != path:
                    entry["lab_path"] = path
                    cluster_registry.dirty.add(key)
                paths.add(path)
        await self.flush(db)
        return paths

    def _labs_changed(self, paths: set[str]) -> bool:
        """Whether any lab that matters to cluster networking was edited."""
        root = Path(get_settings().LABS_DIR)
        stamps = {}
        for path in paths | set(self._lab_stamps):
            try:
                stamps[path] = (root / path).stat().st_mtime_ns
            except OSError:
                stamps[path] = 0
        changed = stamps != self._lab_stamps
        self._lab_stamps = {path: stamp for path, stamp in stamps.items() if stamp}
        return changed

    async def capture(
        self, lab: dict[str, Any], node_id: int, interface_index: int, limits: dict[str, Any],
    ) -> dict[str, Any]:
        """Capture on the host that runs the selected interface."""
        lab_id = str(lab.get("id") or "")
        entry = cluster_registry.get(lab_id, node_id)
        node = (lab.get("nodes") or {}).get(str(node_id)) or {}
        if node.get("assigned_host_id") and not cluster_registry.loaded:
            raise ClusterError("host_unknown_state", "Cluster state is not loaded yet.", status=503)
        selected = (lab_id, int(node_id), int(interface_index))
        host_id = cluster_registry.target(entry) if entry else None
        if host_id in (None, cluster_registry.local_id):
            agent = LocalAgent(host_id or "local", cluster_registry.local_core)
        else:
            if entry["state"] != "running":
                raise ClusterError("node_not_running", f"The node is {entry['state']}.")
            agent = cluster_registry.agent(host_id)
            if selected in self._captures or len(self._captures) >= _REMOTE_CAPTURES:
                raise ClusterError(
                    "capture_busy", "Too many remote captures are running. Retry shortly.", status=429
                )
            self._captures.add(selected)
            try:
                return await agent.capture(lab, node_id, interface_index, limits)
            finally:
                self._captures.discard(selected)
        return await agent.capture(lab, node_id, interface_index, limits)

    # -- background ------------------------------------------------------
    #
    # Health polls, placement recovery, network convergence and event delivery
    # are separate tasks, so slow work in one cannot make healthy hosts stale.
    # Each name has at most one task, and waiting input is coalesced.

    def _spawn(self, name: tuple, function: Callable[..., Any], *args: Any) -> None:
        """Start the named task unless it is running or the service is stopping."""
        if self._closed:
            return
        loop = asyncio.get_running_loop()
        task = self._tasks.get(name)
        if task is None or task.done() or task.get_loop() is not loop:
            self._tasks[name] = loop.create_task(function(*args))

    async def _poll_host(self, host_id: str) -> None:
        """Keep one host's health current. Polls of a host never overlap."""
        loop = asyncio.get_running_loop()
        while host_id in cluster_registry.hosts:
            began = loop.time()
            try:
                if self._pool is None:
                    # Not shared with operations and transfers, which can hold
                    # every default worker for minutes.
                    self._pool = ThreadPoolExecutor(HOST_LIMIT, thread_name_prefix="cluster-poll")
                sample = await self._sample(host_id, self._pool)
                if sample is not None:
                    async with async_session_maker() as db:
                        failures = await self._apply_health(db, host_id, sample)
                    if failures is not None:
                        self._queue_recovery(host_id, sample, failures)
            except Exception:  # noqa: BLE001 - the loop outlives database outages
                _logger.warning("health poll of host %s failed", host_id, exc_info=True)
            await asyncio.sleep(max(0, get_settings().CLUSTER_POLL_SECONDS - (loop.time() - began)))

    def _queue_recovery(self, host_id: str, sample: HostSample, failures: int) -> None:
        self._pending[host_id] = (sample, failures)
        self._spawn(("recover", host_id), self._recover_pending, host_id)

    async def _recover_pending(self, host_id: str) -> None:
        while host_id in self._pending:
            sample, failures = self._pending.pop(host_id)
            try:
                async with async_session_maker() as db:
                    await self._recover(db, host_id, sample, failures)
            except Exception:  # noqa: BLE001 - the next poll retries
                _logger.warning("recovery of host %s failed", host_id, exc_info=True)

    async def _converge_once(self) -> None:
        try:
            async with async_session_maker() as db:
                await self._network_pass(db)
        except Exception:  # noqa: BLE001 - the next tick retries
            _logger.warning("cluster network pass failed", exc_info=True)

    async def _background(self) -> None:
        """Keep one poller per enrolled host and one network pass at a time."""
        while True:
            try:
                async with async_session_maker() as db:
                    await self.load(db)
                    await self.flush(db)
            except Exception:  # noqa: BLE001 - the loop outlives database outages
                _logger.warning("cluster cycle failed", exc_info=True)
            hosts = set(cluster_registry.hosts)
            for name, task in list(self._tasks.items()):
                if name[0] == "poll" and name[1] not in hosts:
                    task.cancel()
                    del self._tasks[name]
            for host_id in sorted(hosts):
                self._spawn(("poll", host_id), self._poll_host, host_id)
            # Membership is only trustworthy once every host has been heard
            # from (or found unreachable) since this process started.
            if hosts and hosts <= self._surveyed:
                self._spawn(("networks",), self._converge_once)
            await asyncio.sleep(get_settings().CLUSTER_POLL_SECONDS)

    def start_background(self) -> None:
        if self._task is None or self._task.done():
            self._closed = False
            self._surveyed.clear()
            self._task = asyncio.get_running_loop().create_task(self._background())

    async def stop_background(self) -> None:
        """Cancel every background task and wait for them to finish."""
        self._closed = True
        loop = asyncio.get_running_loop()
        tasks = [
            task for task in (self._task, *self._tasks.values())
            if task is not None and task.get_loop() is loop
        ]
        self._task = None
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._pending.clear()
        self._announcements.clear()
        pool, self._pool = self._pool, None
        if pool is not None:
            # A poll already on the wire ends at its own request timeout.
            pool.shutdown(wait=False, cancel_futures=True)

    # -- maintenance -----------------------------------------------------

    def _host(self, host_id: str) -> dict[str, Any]:
        host = cluster_registry.hosts.get(host_id)
        if host is None:
            raise ClusterError("host_missing", "Compute host not found.", status=404)
        return host

    async def dependencies(self, db: AsyncSession, host_id: str) -> dict[str, list]:
        await self.flush(db)
        running, stored = [], []
        with cluster_registry.lock:
            entries = [dict(e) for e in cluster_registry.placements.values()]
        for e in entries:
            item = {"lab_id": e["lab_id"], "node_id": e["node_id"], "lab_path": e["lab_path"], "state": e["state"]}
            if e["state"] in ACTIVE_STATES and e["host_id"] == host_id:
                running.append(item)
            if e.get("data_host_id") == host_id:
                stored.append(item)
        records = (await db.execute(select(ClusterNetworkRecord))).scalars().all()
        used = [
            {"network_uid": r.network_uid, "lab_id": r.lab_id, "network_id": r.network_id,
             "service_host": r.service_host_id == host_id}
            for r in records if r.service_host_id == host_id or host_id in (r.participants or [])
        ]
        return {"running_nodes": running, "stored_nodes": stored, "networks": used}

    async def set_drained(self, db: AsyncSession, host_id: str, drained: bool, *, actor: str) -> dict:
        await self.ensure_local_host(db)
        host = self._host(host_id)
        async with self._lock("admission"), self._lock("host", host_id):
            row = await db.get(ClusterHost, host_id, populate_existing=True)
            row.drained = drained
            await db.commit()
            # A failed poll's staleness is held in memory only; keep it.
            last_seen = cluster_registry.hosts[host_id]["last_seen"]
            self._mirror_host(row)
            cluster_registry.hosts[host_id]["last_seen"] = last_seen
        await audit_service.record(
            "cluster.host_drain" if drained else "cluster.host_resume", actor=actor,
            target_type="cluster_host", target_id=host_id, target_name=host["name"],
        )
        return {
            "host": host_rules.public_view(cluster_registry.hosts[host_id]),
            "dependencies": await self.dependencies(db, host_id),
        }

    async def remove_host(self, db: AsyncSession, host_id: str, *, actor: str) -> None:
        await self.ensure_local_host(db)
        host = self._host(host_id)
        if host["is_local"]:
            raise ClusterError("local_host_required", "The controller's own host cannot be removed.")
        async with self._lock("admission"):
            found = await self.dependencies(db, host_id)
            if any(found.values()):
                raise ClusterError(
                    "host_has_dependencies",
                    f"{host['name']} still holds running nodes, node disks or networks. Resolve "
                    "them before removal.", data={"dependencies": found},
                )
            async with self._lock("host", host_id), self._lock("flush"):
                with cluster_registry.lock:
                    for key, e in cluster_registry.placements.items():
                        if e["host_id"] == host_id:
                            console_relay.close(key)
                    # Finished history rows no longer point anywhere.
                    for key, e in list(cluster_registry.placements.items()):
                        if e["host_id"] == host_id:
                            del cluster_registry.placements[key]
                            cluster_registry.dirty.discard(key)
                await db.execute(delete(ClusterPlacement).where(ClusterPlacement.host_id == host_id))
                await db.execute(delete(ClusterHost).where(ClusterHost.id == host_id))
                await db.commit()
                cluster_registry.hosts.pop(host_id, None)
        await audit_service.record(
            "cluster.host_remove", actor=actor, target_type="cluster_host",
            target_id=host_id, target_name=host["name"],
        )


cluster_service = ClusterService()
