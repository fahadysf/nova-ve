# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""The execution contract of one compute host (#436).

The same object serves a remote agent (behind mutual TLS) and the controller's
own host (called in-process). Every lifecycle request carries a durable
operation id and a per-node revision, so a retried request returns the original
result and a delayed one cannot overtake a newer request.

All methods block; callers on an event loop run them in a thread.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import platform
import re
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO

import psutil

from app.config import get_settings
from app.services import host_net
from app.services.cluster import artifacts
from app.services.cluster.protocol import PROTOCOL_VERSION, RELEASE_VERSION, ClusterError
from app.services.node_config_backup import ConfigBackupError
from app.services.node_runtime_service import (
    NodeRuntimeError,
    NodeRuntimeService,
    local_execution,
)
from app.services.runtime.nvram_recovery import HEX_RE, NvramRecoveryError

_logger = logging.getLogger("nova-ve.cluster.agent")

_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_ACTIONS = (
    "start", "prestop", "stop", "wipe", "reconcile_links",
    "iol_snapshot", "nvram_snapshot", "config_backup", "config_purge", "config_restore",
)
_NVRAM_REQUIRED = {
    "capture": set(),
    "list": set(),
    "compare": {"left", "right"},
    "delete": {"name"},
    "review": {"name"},
    "restore": {"name", "review_digest"},
}
_NVRAM_FIELDS = {
    "capture": {"label"},
    "list": set(),
    "compare": {"left", "right"},
    "delete": {"name"},
    "review": {"name", "acknowledge_mismatch"},
    "restore": {"name", "review_digest", "acknowledge_mismatch"},
}


def as_host(function):
    """Run ``function`` as the owning host, bypassing controller routing."""

    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        with local_execution():
            return function(*args, **kwargs)

    return wrapper


def interface_capture_module():
    try:
        from app.services import interface_capture
    except ImportError:
        return None
    return interface_capture


def safe_id(value: Any) -> str:
    text = str(value or "")
    if not _SAFE_ID.fullmatch(text):
        raise ClusterError("invalid_request", "Invalid identifier.", status=400)
    return text


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
    temporary.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temporary, path)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def cluster_network_module():
    """The overlay implementation, or a visible refusal when this build lacks it."""
    try:
        from app.services import cluster_network
    except ImportError as exc:
        raise ClusterError(
            "network_unavailable", "Cross-host networking is not installed on this host."
        ) from exc
    return cluster_network


class AgentCore:
    def __init__(self, *, mirror_labs: bool) -> None:
        # A remote agent keeps a private copy of each lab it runs, which the
        # runtime reads for drivers, NIC models and MACs. The controller's own
        # host already has the authoritative file and must never overwrite it.
        self.mirror_labs = mirror_labs
        self._running_ops: set[str] = set()
        self._guard = threading.Lock()
        self._node_locks: dict[tuple[str, int], threading.Lock] = {}

    # -- storage ---------------------------------------------------------

    @property
    def _journal_dir(self) -> Path:
        return get_settings().TMP_DIR / "agent-ops"

    def _operation_path(self, operation_id: str) -> Path:
        return self._journal_dir / f"op-{safe_id(operation_id)}.json"

    def _revision_path(self, lab_id: str, node_id: int) -> Path:
        return self._journal_dir / f"rev-{safe_id(lab_id)}-{int(node_id)}.json"

    def _node_lock(self, lab_id: str, node_id: int) -> threading.Lock:
        with self._guard:
            return self._node_locks.setdefault((lab_id, node_id), threading.Lock())

    def save_lab(self, lab: dict[str, Any]) -> None:
        if not self.mirror_labs:
            return
        lab_id = safe_id(lab.get("id"))
        _write_json(get_settings().LABS_DIR / f"{lab_id}.json", lab)

    def load_lab(self, lab_id: str) -> dict[str, Any]:
        data = _read_json(get_settings().LABS_DIR / f"{safe_id(lab_id)}.json")
        return data or {"id": lab_id, "nodes": {}}

    # -- operations ------------------------------------------------------

    def operation(self, operation_id: str) -> dict[str, Any]:
        record = _read_json(self._operation_path(operation_id))
        if record is None:
            return {"operation_id": operation_id, "state": "unknown"}
        if record.get("state") == "running" and operation_id not in self._running_ops:
            # The agent restarted mid-operation; a repeat request resumes it.
            record = {**record, "state": "interrupted"}
        return record

    @as_host
    def execute(self, request: dict[str, Any]) -> dict[str, Any]:
        operation_id = safe_id(request.get("operation_id"))
        action = request.get("action")
        if action not in _ACTIONS:
            raise ClusterError("invalid_request", f"Unknown action {action!r}.", status=400)
        lab = request.get("lab")
        if not isinstance(lab, dict):
            raise ClusterError("invalid_request", "Lab data is required.", status=400)
        lab_id = safe_id(lab.get("id"))
        node_id = int(request.get("node_id"))
        revision = int(request.get("revision") or 0)

        with self._guard:
            if operation_id in self._running_ops:
                raise ClusterError("operation_pending", "The operation is still running on this host.")
            self._running_ops.add(operation_id)
        try:
            with self._node_lock(lab_id, node_id):
                stored = _read_json(self._operation_path(operation_id))
                if stored and stored.get("state") in ("succeeded", "failed"):
                    return stored
                fence = _read_json(self._revision_path(lab_id, node_id)) or {}
                if revision < int(fence.get("revision") or 0):
                    raise ClusterError(
                        "stale_operation", "A newer operation for this node was already accepted."
                    )
                # Asked before this request leaves its own trace in the journal.
                unprovable = bool(request.get("expect_known")) and not self._knows(lab_id, node_id)
                self._journal_node(lab_id, node_id, revision, unproven=unprovable)
                record = {
                    "operation_id": operation_id, "action": action, "lab_id": lab_id,
                    "node_id": node_id, "revision": revision, "state": "running",
                    "started_at": time.time(),
                }
                _write_json(self._operation_path(operation_id), record)
                record.update(self._perform(action, lab, lab_id, node_id, request))
                if unprovable:
                    # The controller saw this node here, yet nothing here knows
                    # it: the data directory was reset or replaced. Finding no
                    # runtime record proves nothing about processes.
                    record.update(
                        state="failed", running=None, reason="host_unknown_state",
                        error="This host has no record of the node and cannot prove it stopped.",
                    )
                record["finished_at"] = time.time()
                _write_json(self._operation_path(operation_id), record)
                return record
        finally:
            with self._guard:
                self._running_ops.discard(operation_id)

    def _perform(
        self, action: str, lab: dict[str, Any], lab_id: str, node_id: int, request: dict[str, Any],
    ) -> dict[str, Any]:
        runtime = NodeRuntimeService()
        outcome: dict[str, Any] = {"state": "succeeded", "error": None}
        try:
            # A stop needs no definition on disk, and a reconciliation fence
            # carries a one-node stub: neither may replace the mirrored lab
            # that other running nodes depend on.
            if action not in ("stop", "prestop"):
                self.save_lab(lab)
            if action == "start":
                runtime.start_node(lab, node_id)
            elif action == "prestop":
                runtime.prestop_node(lab, node_id)
            elif action == "stop":
                runtime.stop_node(lab, node_id, confirm_stopped=bool(request.get("confirm_stopped")))
            elif action == "wipe":
                summary = runtime.wipe_node(lab, node_id, purge=bool(request.get("purge")))
                outcome["retained_configs"] = summary["retained"]
                outcome["purged_configs"] = summary["purged"]
            elif action == "config_purge":
                summary = runtime.purge_config_backups(lab, node_id)
                outcome["purged_configs"] = summary["purged"]
            elif action == "iol_snapshot":
                runtime.capture_iol_snapshot(lab, node_id)
            elif action == "nvram_snapshot":
                runtime.capture_config_snapshot(lab, node_id)
            elif action == "config_backup":
                # The manifest rides back inside the operation record so the
                # controller can report what was captured (never file contents).
                outcome.update(runtime.capture_config_backup(lab, node_id) or {})
            elif action == "config_restore":
                # Metadata, digests, counts and the outcome only — never
                # configuration text, which the runtime result never carries.
                restored = runtime.restore_config_backup(
                    lab, node_id,
                    str(request.get("archive_name") or ""),
                    str(request.get("review_digest") or ""),
                    acknowledge_mismatch=bool(request.get("acknowledge_mismatch")),
                ) or {}
                outcome.update({
                    key: restored[key]
                    for key in ("archive", "review_digest", "counts", "files", "target", "outcome")
                    if key in restored
                })
            else:
                outcome["links"] = self._reconcile_links(runtime, lab, lab_id, node_id)
        except Exception as exc:  # noqa: BLE001 - every failure is reported, never lost
            if not isinstance(exc, (NodeRuntimeError, host_net.HostNetError, ClusterError, FileNotFoundError)):
                _logger.exception("operation %s failed for %s/%s", action, lab_id, node_id)
            outcome = {
                "state": "failed",
                "error": str(exc) or type(exc).__name__,
                "reason": getattr(exc, "reason", None) if isinstance(exc, ClusterError) else None,
            }
            if action == "config_restore" and isinstance(exc, ConfigBackupError):
                # The typed refusal (review_required 422, stale_review 409, …)
                # must survive the operation record so the controller answers
                # the client with the same reason and HTTP status.
                outcome["reason"] = exc.reason
                outcome["status"] = exc.status
        # The observed result, not the requested one.
        outcome["running"] = self._liveness(runtime, lab, lab_id, node_id)
        outcome["has_data"] = runtime._work_dir(lab_id, node_id).exists()
        return outcome

    @staticmethod
    def _liveness(runtime: NodeRuntimeService, lab: dict[str, Any], lab_id: str, node_id: int) -> bool | None:
        """``False`` only when the runtime is proven gone; ``None`` when unsure."""
        try:
            if runtime.is_node_running(lab_id, node_id):
                return True
            node = (lab.get("nodes") or {}).get(str(node_id))
            if isinstance(node, dict) and node.get("type") == "qemu":
                return True if runtime._find_orphan_qemu_runtime(lab_id, node_id, node) else False
            record = runtime._runtime_record(
                lab_id, node_id, include_stopped=True, require_valid=True
            )
            if record is None:
                return False
            # A failed ``docker inspect`` or hypervisor query is not a stop.
            return False if runtime._quota_runtime_liveness(record) is False else None
        except Exception:  # noqa: BLE001 - an unanswerable probe is "unknown"
            _logger.warning("could not probe runtime %s/%s", lab_id, node_id, exc_info=True)
            return None

    def _journaled_nodes(self) -> set[tuple[str, int]]:
        found = set()
        for path in self._journal_dir.glob("rev-*.json"):
            data = _read_json(path) or {}
            if data.get("unproven"):
                continue
            if isinstance(data.get("lab_id"), str) and type(data.get("node_id")) is int:
                found.add((data["lab_id"], data["node_id"]))
        return found

    def _journal_node(
        self, lab_id: str, node_id: int, revision: int, *, unproven: bool = False,
    ) -> None:
        """Record the node's revision fence. ``unproven`` fences it without
        claiming knowledge of it, so asking twice never turns into proof."""
        _write_json(
            self._revision_path(lab_id, node_id),
            {"revision": revision, "lab_id": lab_id, "node_id": node_id, "unproven": unproven},
        )

    def _knows(self, lab_id: str, node_id: int) -> bool:
        runtime = NodeRuntimeService()
        journal = _read_json(self._revision_path(lab_id, node_id))
        return (
            journal is not None and not journal.get("unproven")
            or runtime._state_path(lab_id, node_id).exists()
            or runtime._work_dir(lab_id, node_id).exists()
        )

    def _reconcile_links(
        self, runtime: NodeRuntimeService, lab: dict[str, Any], lab_id: str, node_id: int,
    ) -> dict[str, Any]:
        """Converge a running node's interfaces on the declared links."""
        record = runtime._runtime_record(lab_id, node_id)
        if not record:
            return {"attached": [], "detached": []}
        node = runtime._node_data(lab, node_id)
        kind = record.get("kind")
        resolve = runtime._docker_attachments if kind == "docker" else runtime._qemu_attachments
        desired = {int(item["interface_index"]): item for item in resolve(lab, node)}
        runtime._ensure_attachment_bridges(lab, list(desired.values()))
        current = {
            int(item["interface_index"]): item
            for item in record.get("interface_attachments") or []
        }
        attached: list[int] = []
        detached: list[int] = []

        if kind in ("iol", "dynamips"):
            # IOL counts slots of four ports; probing absent TAPs is harmless.
            ports = int(node.get("ethernet", 0)) * (4 if kind == "iol" else 1)
            for index in range(max(ports, len(node.get("interfaces") or []))):
                tap = host_net.tap_name(lab_id, node_id, index)
                exists, master, _up = host_net.link_state(tap)
                if not exists:
                    continue
                wanted = desired.get(index)
                if wanted:
                    if master != wanted["bridge_name"]:
                        runtime.attach_tap_interface(
                            lab_id, node_id, index, wanted["bridge_name"], driver=wanted.get("driver")
                        )
                        attached.append(index)
                elif master:
                    runtime.detach_tap_interface(lab_id, node_id, index, master)
                    detached.append(index)
            return {"attached": attached, "detached": detached}

        boot = int(record.get("boot_ethernet") or 0) if kind == "qemu" else 0
        if kind == "qemu":
            runtime.reconcile_qemu_node_links(lab_id, lab, node)
        for index, item in current.items():
            if index < boot:
                continue
            wanted = desired.get(index)
            if wanted and int(wanted["network_id"]) == int(item.get("network_id") or 0):
                continue
            if kind == "docker":
                runtime.detach_docker_interface(lab_id, node_id, index)
            else:
                runtime.detach_qemu_interface(lab_id, node_id, index)
            detached.append(index)
        for index, wanted in desired.items():
            if index < boot:
                continue
            old = current.get(index)
            if old and index not in detached:
                continue
            attach = runtime.attach_docker_interface if kind == "docker" else runtime.attach_qemu_interface
            # A re-plugged container interface must get the MAC it started with.
            extra = {"planned_mac": wanted.get("mac")} if kind == "docker" else {}
            attach(
                lab_id, node_id, int(wanted["network_id"]), index,
                bridge_name=wanted["bridge_name"], **extra,
            )
            attached.append(index)
        return {"attached": attached, "detached": detached}

    # -- observation -----------------------------------------------------

    @as_host
    def inventory(self) -> list[dict[str, Any]]:
        """Every node this host knows about, with proof of its state.

        A node that is absent here is *unknown* to the controller, not stopped:
        ``running: False`` is only reported for a node in this host's journal
        or runtime records whose runtime is proven gone.
        """
        runtime = NodeRuntimeService()
        runtime._load_registry()
        journaled = self._journaled_nodes()
        keys: set[tuple[str, int]] = set(journaled)
        with runtime._lock:
            for record in runtime._registry.values():
                keys.add((str(record.get("lab_id")), int(record.get("node_id"))))
        for path in runtime.runtime_dir.glob("*.json"):
            record = runtime._read_runtime_record(path)
            if record:
                keys.add((record["lab_id"], record["node_id"]))
        entries = []
        for lab_id, node_id in sorted(keys):
            entry: dict[str, Any] = {"lab_id": lab_id, "node_id": node_id}
            try:
                record = runtime._runtime_record(lab_id, node_id)
                if record:
                    entry.update(
                        running=True,
                        kind=record.get("kind"),
                        generation=runtime.runtime_generation(lab_id, node_id),
                        metrics=runtime._runtime_metrics(record),
                    )
                    # Remember it after the runtime record is gone.
                    if (lab_id, node_id) not in journaled and _SAFE_ID.fullmatch(lab_id):
                        self._journal_node(lab_id, node_id, 0)
                else:
                    try:
                        lab = self.load_lab(lab_id)
                    except (FileNotFoundError, ValueError):
                        lab = {"id": lab_id, "nodes": {}}
                    entry["running"] = self._liveness(runtime, lab, lab_id, node_id)
            except Exception:  # noqa: BLE001 - one bad record must not hide the rest
                _logger.warning("could not probe runtime %s/%s", lab_id, node_id, exc_info=True)
                entry["running"] = None
            entries.append(entry)
        return entries

    @as_host
    def status(self) -> dict[str, Any]:
        settings = get_settings()
        runtime = NodeRuntimeService()
        memory = psutil.virtual_memory()
        try:
            disk = psutil.disk_usage(str(settings.BASE_DATA_DIR))
        except OSError:
            disk = psutil.disk_usage("/")
        kvm = os.access("/dev/kvm", os.R_OK | os.W_OK)
        from app.services import iourc_service

        overlay = False
        probe = getattr(host_net, "overlay_supported", None)
        if probe is not None:
            try:
                overlay = bool(probe())
            except Exception:  # noqa: BLE001
                overlay = False
        try:
            iourc = iourc_service.find_iourc_file() is not None
        except Exception:  # noqa: BLE001
            iourc = False
        capture = {"available": False, "reason": "capture_unavailable",
                   "message": "Interface capture is not installed on this host."}
        module = interface_capture_module()
        if module is not None:
            try:
                capture = module.capture_capability()
            except Exception:  # noqa: BLE001 - an optional feature must not hide health
                _logger.warning("capture capability probe failed", exc_info=True)
        interfaces = {
            name: {"rx_bytes": io.bytes_recv, "tx_bytes": io.bytes_sent,
                   "rx_dropped": io.dropin, "tx_dropped": io.dropout}
            for name, io in psutil.net_io_counters(pernic=True).items()
        }
        return {
            "protocol": PROTOCOL_VERSION,
            "version": RELEASE_VERSION,
            "sample_time": time.time(),
            "capabilities": {
                "arch": platform.machine(),
                "runtimes": {
                    "qemu": runtime._resolve_qemu_binary("x86_64") is not None,
                    "docker": runtime._resolve_binary("docker") is not None,
                    "iol": platform.machine() in ("x86_64", "AMD64"),
                    "dynamips": runtime._resolve_binary("dynamips") is not None,
                },
                "kvm": kvm,
                "overlay": overlay,
                "iourc": iourc,
                "capture": bool(capture.get("available")),
                "capture_detail": capture,
                "sandbox": host_net.sandbox_mode(),
            },
            "resources": {
                "cpu_count": psutil.cpu_count() or 1,
                "cpu_percent": psutil.cpu_percent(interval=None),
                "ram_total_mb": memory.total // 1048576,
                "ram_used_mb": (memory.total - memory.available) // 1048576,
                "disk_total_mb": disk.total // 1048576,
                "disk_free_mb": disk.free // 1048576,
            },
            "interfaces": interfaces,
            "underlay_mtu": self._underlay_mtu(),
        }

    def _underlay_mtu(self) -> dict[str, int]:
        return {name: stats.mtu for name, stats in psutil.net_if_stats().items()}

    # -- node queries ----------------------------------------------------

    @as_host
    def query(self, name: str, lab_id: str, node_id: int, args: dict[str, Any]) -> Any:
        runtime = NodeRuntimeService()
        lab_id = safe_id(lab_id)
        lab = args.get("lab") or self.load_lab(lab_id)
        try:
            if name == "console":
                return runtime.console_info(lab, node_id, mode=args.get("mode") or "primary")
            if name == "logs":
                return {"logs": runtime.read_logs(lab_id, node_id, tail=int(args.get("tail") or 200))}
            if name == "rdp_password":
                return {"password": runtime.platform_rdp_password(lab, node_id)}
            if name == "live_mac":
                return runtime.read_live_mac(
                    lab_id, node_id, int(args.get("interface_index") or 0), lab_data=lab
                )
            if name == "qemu_guest_agent_status":
                return {"running": runtime.qemu_guest_agent_running(lab_id, node_id)}
            if name == "qemu_preview":
                return runtime.qemu_command_preview(lab, node_id)
            if name == "config_backups":
                from app.services.node_config_backup import ConfigBackupError

                try:
                    return runtime.list_config_backups(lab, node_id)
                except ConfigBackupError as exc:
                    raise ClusterError(exc.reason, exc.message, status=exc.status) from exc
            if name == "config_backup_diff":
                from app.services.node_config_backup import ConfigBackupError

                try:
                    return runtime.diff_config_backups(
                        lab, node_id,
                        str(args.get("left_archive") or ""),
                        args.get("right_archive"),
                    )
                except ConfigBackupError as exc:
                    raise ClusterError(exc.reason, exc.message, status=exc.status) from exc
            if name == "config_backup_restore_review":
                from app.services.node_config_backup import ConfigBackupError

                try:
                    return runtime.review_config_backup_restore(
                        lab, node_id,
                        str(args.get("archive_name") or ""),
                        acknowledge_mismatch=bool(args.get("acknowledge_mismatch")),
                    )
                except ConfigBackupError as exc:
                    raise ClusterError(exc.reason, exc.message, status=exc.status) from exc
        except NodeRuntimeError as exc:
            raise ClusterError("runtime_error", str(exc), status=400) from exc
        raise ClusterError("invalid_request", f"Unknown query {name!r}.", status=400)

    @as_host
    def open_iol_snapshot(self, lab: dict[str, Any], node_id: int):
        try:
            return NodeRuntimeService().open_iol_snapshot(lab, node_id)
        except NodeRuntimeError as exc:
            raise ClusterError("runtime_error", str(exc), status=400) from exc

    @as_host
    def open_config_snapshot(self, lab: dict[str, Any], node_id: int):
        try:
            handle, _ = NodeRuntimeService().open_config_snapshot(lab, node_id)
            return handle
        except NodeRuntimeError as exc:
            raise ClusterError("runtime_error", str(exc), status=400) from exc

    @as_host
    def open_config_backup(self, lab: dict[str, Any], node_id: int, name: str):
        from app.services.node_config_backup import ConfigBackupError

        try:
            return NodeRuntimeService().open_config_backup(lab, node_id, name)
        except ConfigBackupError as exc:
            raise ClusterError(exc.reason, exc.message, status=exc.status) from exc
        except NodeRuntimeError as exc:
            raise ClusterError("runtime_error", str(exc), status=400) from exc

    # -- NVRAM recovery points (#796) -------------------------------------

    @as_host
    def nvram_recovery_operation(
        self, lab_id: str, node_id: int, body: dict[str, Any]
    ) -> dict[str, Any]:
        """One capture/list/compare/delete/review/restore on this host.

        The body carries exactly ``action`` plus the action's own optional
        fields; everything is validated here, before the runtime is invoked.
        Metadata only — the NVRAM bytes move exclusively over the download
        stream.
        """
        lab_id = safe_id(lab_id)
        try:
            node_id = int(node_id)
        except (TypeError, ValueError):
            raise ClusterError("invalid_request", "node_id must be an integer.", status=400)
        if not isinstance(body, dict):
            raise ClusterError("invalid_request", "The request body must be an object.", status=400)
        allowed = {"action", "name", "label", "left", "right", "review_digest", "acknowledge_mismatch"}
        unknown = set(body) - allowed
        if unknown:
            raise ClusterError(
                "invalid_request", f"Unknown field {sorted(unknown)[0]!r}.", status=400
            )
        action = body.get("action")
        if action not in _NVRAM_REQUIRED:
            raise ClusterError("invalid_request", f"Unknown action {action!r}.", status=400)
        unexpected = set(body) - {"action"} - _NVRAM_FIELDS[action]
        if unexpected:
            raise ClusterError(
                "invalid_request",
                f"Field {sorted(unexpected)[0]!r} is not valid for action {action!r}.",
                status=400,
            )
        values: dict[str, Any] = {}
        for key in _NVRAM_FIELDS[action]:
            if key not in body:
                continue
            value = body[key]
            if key == "acknowledge_mismatch":
                if type(value) is not bool:
                    raise ClusterError(
                        "invalid_request", f"Field {key!r} must be a boolean.", status=400
                    )
            elif not isinstance(value, str) or not value:
                raise ClusterError(
                    "invalid_request", f"Field {key!r} must be a non-empty string.", status=400
                )
            values[key] = value
        missing = _NVRAM_REQUIRED[action] - values.keys()
        if missing:
            raise ClusterError(
                "invalid_request",
                f"Action {action!r} requires field {sorted(missing)[0]!r}.",
                status=400,
            )
        if action == "restore" and not HEX_RE.fullmatch(values["review_digest"]):
            raise ClusterError(
                "invalid_request",
                "Field 'review_digest' must be 64 lowercase hex characters.",
                status=400,
            )

        lab = self.load_lab(lab_id)
        runtime = NodeRuntimeService()
        try:
            if action == "capture":
                return runtime.capture_nvram_recovery_point(lab, node_id, values.get("label"))
            if action == "list":
                return {"points": runtime.list_nvram_recovery_points(lab, node_id)}
            if action == "compare":
                return runtime.compare_nvram_recovery_points(
                    lab, node_id, values["left"], values["right"]
                )
            if action == "delete":
                runtime.delete_nvram_recovery_point(lab, node_id, values["name"])
                return {"deleted": values["name"]}
            if action == "review":
                return runtime.review_nvram_recovery_restore(
                    lab, node_id, values["name"],
                    acknowledge_mismatch=values.get("acknowledge_mismatch", False),
                )
            return runtime.restore_nvram_recovery_point(
                lab, node_id, values["name"], values["review_digest"],
                acknowledge_mismatch=values.get("acknowledge_mismatch", False),
            )
        except NvramRecoveryError as exc:
            raise ClusterError(exc.code, str(exc), status=exc.status) from exc
        except NodeRuntimeError as exc:
            raise ClusterError("runtime_error", str(exc), status=400) from exc

    @as_host
    def open_nvram_recovery_point(
        self, lab_id: str, node_id: int, name: str
    ) -> tuple[BinaryIO, str]:
        """The verified archive stream of one named point and its planned name."""
        lab_id = safe_id(lab_id)
        name = safe_id(name)
        try:
            node_id = int(node_id)
        except (TypeError, ValueError):
            raise ClusterError("invalid_request", "node_id must be an integer.", status=400)
        try:
            return NodeRuntimeService().open_nvram_recovery_point(
                self.load_lab(lab_id), node_id, name
            )
        except NvramRecoveryError as exc:
            raise ClusterError(exc.code, str(exc), status=exc.status) from exc
        except NodeRuntimeError as exc:
            raise ClusterError("runtime_error", str(exc), status=400) from exc

    # -- capture ---------------------------------------------------------

    async def capture(
        self, lab: dict[str, Any], node_id: int, interface_index: int, limits: dict[str, Any],
    ) -> dict[str, Any]:
        """Packet capture on one declared interface of a node on this host."""
        module = interface_capture_module()
        if module is None:
            raise ClusterError(
                "capture_unavailable", "Interface capture is not installed on this host.", status=503
            )
        self.save_lab(lab)
        try:
            with local_execution():
                result = await module.capture_interface(lab, node_id, interface_index, **limits)
        except module.CaptureError as exc:
            envelope = exc.envelope()
            raise ClusterError(
                envelope.get("reason") or "capture_failed", str(envelope.get("message") or exc),
                status=int(envelope.get("code") or 400),
            ) from exc
        return {
            "pcap": result.pcap, "filename": result.filename,
            "headers": dict(result.headers()), "metadata": result.metadata(),
        }

    # -- images ----------------------------------------------------------

    @as_host
    def resolve_image(self, node: dict[str, Any]) -> dict[str, Any]:
        """What this host already holds for ``node``."""
        if node.get("type") == "docker":
            image_id = artifacts.docker_image_id(str(node.get("image") or ""))
            return {"present": image_id is not None, "docker_id": image_id}
        files = artifacts.image_files(node)
        return {"present": bool(files), "files": files}

    def check_artifacts(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return artifacts.missing(entries)

    def receive_artifact(self, root: str, path: str, sha256: str, chunks) -> None:
        artifacts.receive(root, path, sha256, chunks)

    def load_docker_image(self, chunks) -> None:
        artifacts.docker_load(chunks)

    # -- networks --------------------------------------------------------

    def network(
        self, action: str, intent: dict[str, Any], local_host_id: str, *, release: bool = False,
    ) -> dict[str, Any]:
        """``release`` returns a removed network's bridge name to standalone use."""
        module = cluster_network_module()
        try:
            parsed = module.NetworkIntent.from_dict(intent)
            if action == "reconcile":
                return module.reconcile_network(parsed, local_host_id)
            if action == "observe":
                return module.observe_network(parsed, local_host_id)
            if action == "remove":
                return module.remove_network(parsed, local_host_id, release=release)
            if action == "preflight":
                module.preflight_service(parsed, local_host_id)
                return {"ok": True}
        except module.ClusterNetworkError as exc:
            raise ClusterError(exc.reason, exc.message) from exc
        raise ClusterError("invalid_request", f"Unknown network action {action!r}.", status=400)
