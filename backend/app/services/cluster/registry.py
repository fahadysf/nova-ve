# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""The controller's synchronous view of hosts and placements (#436).

The node runtime service is synchronous and consulted on request paths that
must not wait for the database, so the controller (a single process) mirrors
cluster state here. The cluster service writes changes through to the database;
changes made on synchronous paths are marked dirty and flushed before the next
admission decision and by the background cycle. If the controller dies before a
flush, reconciliation against the host's inventory restores the observed state.
"""

from __future__ import annotations

import ipaddress
import threading
import uuid
from copy import deepcopy
from typing import Any, BinaryIO, Callable

from app.config import get_settings
from app.services.cluster.agent_client import LocalAgent, RemoteAgent
from app.services.cluster.agent_core import AgentCore
from app.services.cluster.pki import ControllerPki, agent_server_name
from app.services.cluster.protocol import ACTIVE_STATES, ClusterError, HostUnreachable
from app.services.cluster.relay import console_relay, tunnel_connect

Key = tuple[str, int]


class ClusterRegistry:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.local_core = AgentCore(mirror_labs=False)
        # Replaceable so tests can stand in for a host.
        self.agent_factory: Callable[[dict[str, Any]], Any] = self._default_agent
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.loaded = False
            self.local_id: str | None = None
            self.hosts: dict[str, dict[str, Any]] = {}
            self.placements: dict[Key, dict[str, Any]] = {}
            self.dirty: set[Key] = set()

    # -- hosts -----------------------------------------------------------

    @property
    def enabled(self) -> bool:
        """True once a second compute host is enrolled."""
        return any(not host["is_local"] for host in self.hosts.values())

    def pki(self) -> ControllerPki:
        return ControllerPki(
            get_settings().BASE_DATA_DIR / "cluster", may_create_ca=not self.enabled
        )

    def _default_agent(self, host: dict[str, Any]):
        if host["is_local"]:
            return LocalAgent(host["id"], self.local_core)
        return RemoteAgent(host["id"], host["address"], host["port"], self.pki().client_context())

    def agent(self, host_id: str):
        host = self.hosts.get(host_id)
        if host is None:
            raise ClusterError("pinned_host_unavailable", "That compute host is no longer enrolled.")
        return self.agent_factory(host)

    def host_name(self, host_id: str) -> str:
        return str((self.hosts.get(host_id) or {}).get("name") or host_id)

    # -- placements ------------------------------------------------------

    @staticmethod
    def target(entry: dict[str, Any]) -> str | None:
        """The host that currently owns the node's runtime or its disks."""
        if entry["state"] in ACTIVE_STATES:
            return entry["host_id"]
        return entry.get("data_host_id")

    def get(self, lab_id: str, node_id: int) -> dict[str, Any] | None:
        with self.lock:
            entry = self.placements.get((str(lab_id), int(node_id)))
            return deepcopy(entry) if entry else None

    def put(self, entry: dict[str, Any], *, dirty: bool = True) -> None:
        key = (entry["lab_id"], int(entry["node_id"]))
        with self.lock:
            self.placements[key] = deepcopy(entry)
            if dirty:
                self.dirty.add(key)

    def update(self, key: Key, **changes: Any) -> dict[str, Any]:
        with self.lock:
            entry = self.placements[key]
            entry.update(changes)
            self.dirty.add(key)
            return deepcopy(entry)

    def remote(self, lab_id: str, node_id: int) -> dict[str, Any] | None:
        """The placement when another host owns the node, else ``None``."""
        if self.local_id is None:
            return None
        entry = self.get(lab_id, node_id)
        if entry is None or self.target(entry) in (None, self.local_id):
            return None
        return entry

    def holds_lab_path(self, lab_path: str) -> bool:
        """Whether a runtime or disk may exist for the lab stored at this path."""
        wanted = lab_path.strip("/")
        with self.lock:
            return any(
                str(entry.get("lab_path") or "").strip("/") == wanted and self.target(entry)
                for entry in self.placements.values()
            )

    def remote_node_ids(self, lab_id: str) -> set[int]:
        with self.lock:
            return {
                node_id for (lab, node_id), entry in self.placements.items()
                if lab == lab_id and self.target(entry) not in (None, self.local_id)
            }

    def lab_node_ids(self, lab_id: str) -> set[int]:
        with self.lock:
            return {node_id for lab, node_id in self.placements if lab == lab_id}

    def relocate_lab(self, lab_id: str, old_path: str, lab_path: str) -> bool:
        """Point the placements of the lab file at ``old_path`` at ``lab_path``; whether any changed.

        Another file may carry the same id: its placements stay.
        """
        changed = False
        with self.lock:
            for key, entry in self.placements.items():
                if key[0] == lab_id and entry.get("lab_path") in (old_path, "", None):
                    entry["lab_path"] = lab_path
                    self.dirty.add(key)
                    changed = True
        return changed

    def remote_active(self, owner: str | None = None) -> list[dict[str, Any]]:
        """Reservations that local runtime records do not account for.

        Besides other hosts' nodes, this holds starts on the controller's own
        host whose runtime does not exist yet: the quota lock is released
        before they launch.
        """
        from app.services.node_runtime_service import NodeRuntimeService

        with self.lock:
            entries = [
                deepcopy(entry) for entry in self.placements.values()
                if entry["state"] in ACTIVE_STATES
                and (owner is None or entry.get("owner") == owner)
            ]
        runtime = NodeRuntimeService()
        return [
            entry for entry in entries
            if entry["host_id"] != self.local_id
            or entry["state"] != "running"
            and runtime._runtime_record(entry["lab_id"], entry["node_id"]) is None
        ]

    # -- synchronous operations on another host's node -------------------

    def run_operation(
        self, action: str, lab: dict[str, Any], entry: dict[str, Any], **extra: Any,
    ) -> dict[str, Any]:
        """Dispatch ``action`` to the owning host and record what it observed."""
        key = (entry["lab_id"], entry["node_id"])
        host_id = self.target(entry)
        operation_id = str(uuid.uuid4())
        revision = int(self.update(key, revision=int(entry["revision"]) + 1)["revision"])
        agent = self.agent(host_id)
        try:
            result = agent.execute(
                {"operation_id": operation_id, "action": action, "lab": lab,
                 "node_id": entry["node_id"], "revision": revision,
                 "expect_known": bool(entry.get("link_digest")), **extra}
            )
        except HostUnreachable as exc:
            if entry["state"] in ACTIVE_STATES:
                self.update(key, state="unknown", error=exc.message, operation_id=operation_id)
            raise ClusterError(
                "host_unreachable",
                f"Host {self.host_name(host_id)} is unreachable; the node's state is unknown "
                "and nothing was released. Retry when the host returns.",
                status=503,
            ) from exc
        changes: dict[str, Any] = {"operation_id": operation_id, "error": result.get("error")}
        if result.get("running") is False and action in ("start", "prestop", "stop", "wipe"):
            changes.update(state="stopped", generation=None, networks=[])
            console_relay.close(key)
        succeeded = result.get("state") == "succeeded"
        if action in ("prestop", "stop", "wipe") and result.get("running") is not False:
            # Teardown without proof is a failure, whatever the host called it.
            succeeded = False
            if entry["state"] in ACTIVE_STATES:
                changes["state"] = "unknown"
            result = {
                **result,
                "reason": result.get("reason") or "host_unknown_state",
                "error": result.get("error") or "The node could not be confirmed stopped.",
            }
            changes["error"] = result["error"]
        if succeeded and action in ("wipe", "config_purge") and result.get("has_data") is False:
            changes["data_host_id"] = None
        self.update(key, **changes)
        if not succeeded:
            # A recorded status (today: a config_restore's typed refusal)
            # answers with the agent's HTTP status; anything else keeps 400.
            raise ClusterError(
                result.get("reason") or "operation_failed",
                f"Host {self.host_name(host_id)}: {result.get('error') or 'operation failed'}",
                status=int(result.get("status") or 400),
            )
        return result

    def query(self, name: str, entry: dict[str, Any], **args: Any) -> Any:
        host_id = self.target(entry)
        try:
            return self.agent(host_id).query(name, entry["lab_id"], entry["node_id"], args)
        except HostUnreachable as exc:
            raise ClusterError(
                "host_unreachable", f"Host {self.host_name(host_id)} is unreachable.", status=503
            ) from exc

    def open_iol_snapshot(self, lab: dict[str, Any], entry: dict[str, Any]) -> BinaryIO:
        return self.agent(self.target(entry)).open_iol_snapshot(lab, entry["node_id"])

    def open_config_snapshot(self, lab: dict[str, Any], entry: dict[str, Any]) -> BinaryIO:
        return self.agent(self.target(entry)).open_config_snapshot(lab, entry["node_id"])

    def open_config_backup(
        self, lab: dict[str, Any], entry: dict[str, Any], name: str
    ) -> BinaryIO:
        return self.agent(self.target(entry)).open_config_backup(
            lab, entry["node_id"], name
        )

    def nvram_recovery_operation(
        self, lab: dict[str, Any], entry: dict[str, Any], action: str, **kwargs: Any
    ) -> dict[str, Any]:
        """One NVRAM recovery action on the owning host; metadata only.

        The agent's typed refusal (stale_review, node_running, …) propagates
        unchanged — no remapping to a generic failure.
        """
        host_id = self.target(entry)
        try:
            return self.agent(host_id).nvram_recovery_operation(lab, entry, action, **kwargs)
        except HostUnreachable as exc:
            raise ClusterError(
                "host_unreachable", f"Host {self.host_name(host_id)} is unreachable.", status=503
            ) from exc

    def open_nvram_recovery_point(
        self, lab: dict[str, Any], entry: dict[str, Any], name: str
    ) -> tuple[BinaryIO, str]:
        """The verified archive stream of one named point, planned filename included."""
        return self.agent(self.target(entry)).open_nvram_recovery_point(lab, entry, name)

    def console(self, lab: dict[str, Any], entry: dict[str, Any], mode: str) -> dict[str, Any]:
        """Console details of a remote node, as ports on the controller.

        Its TCP port forwards become controller ports too, one relay each;
        the relay carries TCP only, so a UDP forward stays as the host reports it.
        """
        info = self.query("console", entry, lab=lab, mode=mode)
        host = dict(self.hosts[self.target(entry)])
        context = self.pki().client_context()

        # Native console launching dials the controller from outside, exactly
        # as it does for a local node.
        external = str(getattr(get_settings(), "EXTERNAL_CONSOLE_HOST", "") or "").strip()
        bind = "127.0.0.1"
        if external:
            bind = "0.0.0.0"
            try:
                if ipaddress.ip_address(external).version == 6:
                    bind = "::"
            except ValueError:
                pass
        controller_host = "127.0.0.1" if bind != "::" else "::1"

        def relay(key: tuple, request: dict) -> int:
            async def connect():
                return await tunnel_connect(
                    host["address"], host["tunnel_port"], context, agent_server_name(host["id"]), request
                )

            return console_relay.ensure((*key, host["id"], bind), bind, connect)

        node = (entry["lab_id"], entry["node_id"])
        identity = {"lab_id": entry["lab_id"], "node_id": entry["node_id"]}
        port = relay((*node, mode), {**identity, "mode": mode})
        forwards = []
        for forward in info.get("port_forwards") or []:
            if forward.get("protocol", "tcp") != "tcp":
                forwards.append(forward)
                continue
            role = forward.get("console_role")
            if role:
                forwarded_port = relay((*node, role), {**identity, "mode": role})
            else:
                forwarded_port = relay((*node, "forward", forward["id"]), {**identity, "forward": forward["id"]})
            forwards.append({**forward, "host": controller_host, "port": forwarded_port})
        return {**info, "host": controller_host, "port": port, "port_forwards": forwards}


cluster_registry = ClusterRegistry()
