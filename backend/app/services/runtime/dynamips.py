"""Dynamips runtime backend.

Dynamips emulates Cisco router hardware (c3725, c7200, ...) by running an
unpacked IOS ``.bin`` image under a MIPS/PowerPC instruction translator.
nova-ve drives Dynamips through its hypervisor TCP protocol: one long-lived
``dynamips -H 0`` process per host, with per-node VM instances created
through line-oriented requests.

Phase 1 scope (locked in plan):
  - c3725 + c7200 platforms only.
  - Initial-attach interface binding only (no hot-attach; link changes
    require node restart, matching the established iol/vpcs pattern in
    ``link_service.py``).
  - Idle-PC sourced from template ``idlepc`` field or the per-image
    ``IdlePcCache``. **A node will refuse to start with no idle-PC.** This
    is a deliberate fail-fast: an unset idle-PC pegs a CPU core at 100%
    per node, so silently proceeding would be a worse outcome than
    surfacing a clear error.

The per-host singleton model matches how GNS3 and EVE-NG operate Dynamips:
the hypervisor process is shared by all running labs on the host, and each
VM is identified by a name that embeds the lab + node IDs.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import stat
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from app.services import runtime_pids
from app.services.runtime.dynamips_snapshot import (
    DynamipsSnapshotError,
    DynamipsSnapshotStore,
)
from app.services.template_service import (
    DYNAMIPS_ETHERNET_ONLY,
    DYNAMIPS_MIDPLANE_OPTIONS,
    DYNAMIPS_NIO_PORT_COUNT,
    DYNAMIPS_NPE_OPTIONS,
    TemplateError,
    dynamips_attachment_inventory,
    dynamips_nvram_size,
    dynamips_slot_inventory,
)


_logger = logging.getLogger("nova-ve.runtime.dynamips")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


_RUNTIME_ROOT = Path("/var/lib/nova-ve/runtime")
_IMAGES_ROOT = Path("/var/lib/nova-ve/images/dynamips")
_DYNAMIPS_VM_ROOT = Path("/var/lib/nova-ve/runtime/dynamips")
_IDLE_PC_CACHE_PATH = _RUNTIME_ROOT / "idle_pc_cache.json"
_HYPERVISOR_HOST = "127.0.0.1"
_HYPERVISOR_CONNECT_TIMEOUT_S = 5.0
# ``vm start`` triggers IOS image load + decompress + initial MIPS
# translation; for a stock c3725 with 12.4 IOS this can take 30-50s
# before the hypervisor returns ``100-OK``. Give it room.
_HYPERVISOR_READ_TIMEOUT_S = 120.0
_DYNAMIPS_BINARY = os.environ.get("NOVA_VE_DYNAMIPS_BIN", "dynamips")


# Platforms and their hypervisor command-module names. In dynamips 0.2.14
# every supported platform is its OWN module (verified via
# ``hypervisor module_list``: c1700, c2600, c2691, c3745, c3725, c3600,
# c7200). The c3600 module is reserved for the true c3600 family
# (3620/3640/3660); c3725 is independent. Phase 1 ships the two below;
# extending to c3745/c2691/c2600/c1700 is a 1-line addition.
_PLATFORM_MODULE = {
    "c3725": "c3725",
    "c7200": "c7200",
}

# Dynamips' c3600 module requires `set_chassis` so it knows which c3600
# variant to emulate (3620 / 3640 / 3660). c3725 / c3745 are SEPARATE
# top-level modules in 0.2.14 (created via ``vm create ... c3725``) — they
# do NOT support set_chassis (the c3725 module doesn't expose it, and
# trying ``c3600 set_chassis`` on them errors with "is not a VM type
# c3600"). So this map is empty in Phase 1 and only gets populated if
# we add a true c3600-class platform.
_PLATFORM_CHASSIS: dict[str, str] = {}

# RAM defaults per platform. User can override via template ``ram`` field.
_PLATFORM_RAM_DEFAULT_MB = {
    "c3725": 256,
    "c7200": 512,
}

# Platforms whose slot 0 is fixed hardware that dynamips pre-binds at
# ``vm create`` time. Re-binding fails with "unable to add binding for
# slot 0/0", so we skip the explicit slot_add_binding for these.
_PLATFORM_SLOT0_PREBOUND = {"c3725"}

# Default flash (disk0) size in MB per platform. User can override via
# template ``disk0`` field.
_PLATFORM_DISK0_DEFAULT_MB = {"c3725": 16, "c7200": 64}

# c7200 NPE (Network Processing Engine) selector. Templates may override.
_PLATFORM_DEFAULT_NPE = {
    "c7200": "npe-400",
}


class DynamipsError(RuntimeError):
    """Raised on hypervisor or launcher failures."""


@dataclass
class _Reply:
    code: int
    lines: list[str]

    @property
    def ok(self) -> bool:
        return 100 <= self.code < 200


class HypervisorClient:
    """Text-line TCP client for the Dynamips hypervisor protocol.

    Each ``request`` call sends one command, reads the multi-line reply
    until a terminal line is received, and returns the parsed reply.
    The client is not thread-safe; the launcher serialises access through
    a single lock.
    """

    def __init__(self, port: int, host: str = _HYPERVISOR_HOST) -> None:
        self._host = host
        self._port = port
        self._sock: socket.socket | None = None
        self._buf = b""

    def connect(self) -> None:
        if self._sock is not None:
            return
        sock = socket.create_connection(
            (self._host, self._port), timeout=_HYPERVISOR_CONNECT_TIMEOUT_S
        )
        sock.settimeout(_HYPERVISOR_READ_TIMEOUT_S)
        self._sock = sock

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
                self._buf = b""

    def _readline(self) -> bytes:
        assert self._sock is not None
        while b"\n" not in self._buf:
            try:
                chunk = self._sock.recv(4096)
            except ConnectionResetError as exc:
                raise DynamipsError(
                    "hypervisor closed the connection unexpectedly"
                ) from exc
            except socket.timeout as exc:
                raise DynamipsError(
                    f"hypervisor read timed out after "
                    f"{_HYPERVISOR_READ_TIMEOUT_S}s — the previous command "
                    f"did not complete"
                ) from exc
            if not chunk:
                raise DynamipsError("hypervisor closed the connection unexpectedly")
            self._buf += chunk
        line, _, rest = self._buf.partition(b"\n")
        self._buf = rest
        return line.rstrip(b"\r")

    def request(self, command: str) -> _Reply:
        """Send one command, read until the terminal reply line.

        Dynamips uses ``CODE text`` for intermediate lines and ``CODE-text``
        for the completed reply. A single-line success or error also ends
        with a hyphen-separated reply such as ``100-OK`` or ``209-invalid``.
        """
        if self._sock is None:
            self.connect()
        assert self._sock is not None
        self._sock.sendall(command.encode("utf-8") + b"\n")

        code = 0
        lines: list[str] = []
        while True:
            raw = self._readline().decode("utf-8", errors="replace")
            if len(raw) < 4 or not raw[:3].isdigit():
                raise DynamipsError(f"malformed hypervisor reply: {raw!r}")
            code = int(raw[:3])
            sep = raw[3]
            payload = raw[4:]
            lines.append(payload)
            if sep == "-":
                break
            if sep != " ":
                raise DynamipsError(f"unknown reply separator {sep!r} in {raw!r}")
        reply = _Reply(code=code, lines=lines)
        if not reply.ok:
            raise DynamipsError(
                f"hypervisor refused command {command!r}: {code} {'; '.join(lines)}"
            )
        return reply


# ---------- Idle-PC cache -----------------------------------------------


class IdlePcCache:
    """JSON-backed cache mapping image SHA-256 → idle-PC string.

    Lives at ``/var/lib/nova-ve/runtime/idle_pc_cache.json``. Concurrency
    is handled by reading the whole file, mutating in memory, and writing
    atomically (write-temp-then-rename).
    """

    def __init__(self, path: Path | None = None) -> None:
        # Defer to the module-level constant at call time so tests that
        # monkeypatch ``_IDLE_PC_CACHE_PATH`` see their override take
        # effect (default-argument evaluation happens once at class-
        # definition time and would otherwise capture the production
        # path forever).
        self._path = path or _IDLE_PC_CACHE_PATH
        self._lock = threading.Lock()

    @staticmethod
    def hash_image(image_path: Path) -> str:
        h = hashlib.sha256()
        with image_path.open("rb") as fp:
            for chunk in iter(lambda: fp.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    def _read(self) -> dict[str, str]:
        try:
            with self._path.open("r") as fp:
                data = json.load(fp)
        except FileNotFoundError:
            return {}
        except json.JSONDecodeError:
            _logger.warning("idle_pc_cache.malformed", extra={"path": str(self._path)})
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}

    def _write(self, data: dict[str, str]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        with tmp.open("w") as fp:
            json.dump(data, fp, indent=2, sort_keys=True)
        tmp.replace(self._path)

    def get(self, image_sha: str) -> str | None:
        with self._lock:
            return self._read().get(image_sha)

    def set(self, image_sha: str, idle_pc: str) -> None:
        with self._lock:
            data = self._read()
            data[image_sha] = idle_pc
            self._write(data)


# ---------- Launcher ----------------------------------------------------


@dataclass
class _Vm:
    lab_id: str
    node_id: int
    vm_name: str
    vm_id: int
    platform: str
    work_dir: Path
    console_port: int
    tap_names: list[str]


class DynamipsLauncher:
    """Per-host singleton that owns one hypervisor process and dispatches
    create/start/stop calls for every Dynamips node on the host.
    """

    _instance: "DynamipsLauncher | None" = None
    _instance_lock = threading.Lock()

    @classmethod
    def instance(cls) -> "DynamipsLauncher":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    # ------------------------------------------------------------------

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hypervisor_proc: subprocess.Popen[bytes] | None = None
        self._hypervisor_port: int = 0
        self._client: HypervisorClient | None = None
        self._next_vm_id = 1
        self._idle_pc_cache = IdlePcCache()

    # ------------------------------------------------------------------
    # Hypervisor process management
    # ------------------------------------------------------------------

    def _hypervisor_running(self) -> bool:
        proc = self._hypervisor_proc
        return proc is not None and proc.poll() is None

    def _start_hypervisor(self) -> None:
        if self._hypervisor_running():
            return
        if self._hypervisor_proc is not None:
            runtime_pids.unregister(self._hypervisor_proc.pid)
            self._hypervisor_proc = None
        if shutil.which(_DYNAMIPS_BINARY) is None:
            raise DynamipsError(
                f"{_DYNAMIPS_BINARY!r} not found on PATH — "
                "install the dynamips package or set NOVA_VE_DYNAMIPS_BIN"
            )
        # Pre-pick a free TCP port. ``dynamips -H 0`` is NOT an
        # "auto-pick" knob in 0.2.14 — it prints "Hypervisor: unable
        # to create TCP sockets." and silently falls back to its
        # default port (7200), which would collide with any other
        # dynamips on the host. Choose explicitly.
        port = self._pick_free_tcp_port()
        proc = subprocess.Popen(
            [_DYNAMIPS_BINARY, "-H", f"{_HYPERVISOR_HOST}:{port}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Poll connect() until dynamips is listening, capped at 10s.
        # No stdout parsing — we KNOW the port.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise DynamipsError(
                    f"dynamips hypervisor exited before binding port {port} "
                    f"(exit code {proc.returncode})"
                )
            try:
                with socket.create_connection(
                    (_HYPERVISOR_HOST, port), timeout=0.5
                ) as probe:
                    probe.close()
                break
            except OSError:
                time.sleep(0.2)
        else:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            raise DynamipsError(
                f"dynamips hypervisor did not start listening on 127.0.0.1:{port} "
                f"within 10s"
            )

        # The console proxy helper republishes only ports of a registered
        # hypervisor. The registry entry carries its own label instead of a lab and node.
        try:
            runtime_pids.register(proc.pid, "dynamips", "__dynamips_hypervisor__", 0)
        except Exception as exc:
            proc.terminate()
            raise DynamipsError(f"failed to register the dynamips hypervisor pid: {exc}") from exc
        self._hypervisor_proc = proc
        self._hypervisor_port = port
        self._client = HypervisorClient(port)
        self._client.connect()
        _logger.info(
            "dynamips.hypervisor.started",
            extra={"pid": proc.pid, "port": port},
        )

    @staticmethod
    def _pick_free_tcp_port() -> int:
        """Bind to port 0, read back the kernel-assigned port, close.

        A tiny TOCTOU window exists between the close and dynamips
        binding the same port — acceptable for a per-host singleton
        started once at first use.
        """
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    def _client_locked(self) -> HypervisorClient:
        if not self._hypervisor_running() or self._client is None:
            self._start_hypervisor()
        assert self._client is not None
        return self._client

    # ------------------------------------------------------------------
    # Lifecycle API (called by NodeRuntimeService)
    # ------------------------------------------------------------------

    def start_node(
        self,
        *,
        lab_id: str,
        node_id: int,
        template: dict[str, Any],
        node: dict[str, Any],
        attachments: Iterable[dict[str, Any]],
        console_port: int,
        tap_factory,
        node_work_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Bring one Dynamips VM up and return the runtime record.

        ``tap_factory(interface_index, bridge_name)`` is supplied by the
        caller (node_runtime_service); it must create and bring up a TAP
        device mastered to ``bridge_name``, and return the TAP name. This
        keeps host-net side effects in the caller's lock domain.
        """
        platform = self._resolve_platform(template)
        module = _PLATFORM_MODULE[platform]
        image_path = self._resolve_image_path(template)
        idle_pc = self._resolve_idle_pc(template, image_path)
        try:
            nvram = dynamips_nvram_size(template)
        except TemplateError as exc:
            raise DynamipsError(str(exc)) from exc
        npe = template.get("npe") or _PLATFORM_DEFAULT_NPE.get(platform)
        midplane = template.get("midplane")
        if platform == "c7200":
            if npe not in {option["value"] for option in DYNAMIPS_NPE_OPTIONS}:
                raise DynamipsError("Unsupported c7200 NPE.")
            if midplane and midplane not in {option["value"] for option in DYNAMIPS_MIDPLANE_OPTIONS}:
                raise DynamipsError("Unsupported c7200 midplane.")

        # Allocate the port dynamips itself will bind (127.0.0.1 only —
        # dynamips' ``vm set_con_tcp_port`` has no listen-addr knob in
        # 0.2.14). The caller-supplied ``console_port`` is the EXTERNAL
        # port guacd will dial via ``host.docker.internal``; the runtime
        # service spawns a 0.0.0.0:<external> → 127.0.0.1:<internal>
        # proxy after we return. Allocating before lock entry keeps the
        # critical section short.
        console_internal_port = self._pick_free_tcp_port()

        with self._lock:
            client = self._client_locked()
            vm_name = self._vm_name(lab_id, node_id)
            vm_id = self._next_vm_id
            self._next_vm_id += 1
            work_dir = _DYNAMIPS_VM_ROOT / vm_name
            work_dir.mkdir(parents=True, exist_ok=True)
            # #695: a Saved start materializes the captured NVRAM snapshot
            # into a private workspace so the run never mutates the snapshot
            # or the base NVRAM files. ``hypervisor working_dir`` is issued
            # under the launcher lock immediately before ``vm create``.
            persisted_extras = node.get("extras") or {}
            saved_work: Path | None = None
            if persisted_extras.get("config") == "Saved":
                try:
                    saved_work = DynamipsSnapshotStore.materialize(
                        node_work_dir or work_dir, platform=platform, vm_name=vm_name
                    )
                except DynamipsSnapshotError as exc:
                    raise DynamipsError(str(exc)) from exc
            vm_work_dir = saved_work if saved_work is not None else _DYNAMIPS_VM_ROOT
            try:
                client.request(f"hypervisor working_dir {vm_work_dir}")

                # 1. Create the VM under the generic ``vm`` namespace — in
                #    dynamips 0.2.14 only ``vm create`` exists; the
                #    platform-prefixed modules (c3600/c7200) have no
                #    ``create`` command.
                client.request(f"vm create {vm_name} {vm_id} {platform}")
                # 2. Per-VM configuration. Everything common (RAM, IOS
                #    image, idle-PC, console port) lives in the ``vm``
                #    namespace; only hardware-shape knobs (chassis, NPE)
                #    live under the platform module.
                ram = self.configured_ram_mib(template)
                client.request(f"vm set_ram {vm_name} {ram}")
                if nvram is not None:
                    client.request(f"vm set_nvram {vm_name} {nvram}")
                client.request(f"vm set_ios {vm_name} {image_path}")
                client.request(f"vm set_idle_pc {vm_name} {idle_pc}")
                client.request(
                    f"vm set_con_tcp_port {vm_name} {console_internal_port}"
                )

                chassis = _PLATFORM_CHASSIS.get(platform)
                if chassis and module == "c3600":
                    # c3600 family needs the chassis variant (3620/3640/3660),
                    # but c3725 is its own module without a chassis command.
                    client.request(f"{module} set_chassis {vm_name} {chassis}")
                if platform == "c7200":
                    client.request(f"{module} set_npe {vm_name} {npe}")
                    if midplane:
                        client.request(f"{module} set_midplane {vm_name} {midplane}")

                disk0_mb = int(
                    template.get("disk0") or _PLATFORM_DISK0_DEFAULT_MB[platform]
                )
                client.request(f"vm set_disk0 {vm_name} {disk0_mb}")

                # 3. Slot bindings for all populated slots.
                #    Build a slot inventory from the template, then emit
                #    slot_add_binding for each slot that isn't pre-bound
                #    at vm create time (c3725 slot 0 is motherboard-fixed).
                inventory = self._build_slot_inventory(
                    platform, template, legacy=persisted_extras.get(DYNAMIPS_ETHERNET_ONLY) is not True,
                )
                for slot_idx, pa_name in inventory:
                    if slot_idx == 0 and platform in _PLATFORM_SLOT0_PREBOUND:
                        # c3725 slot 0 is pre-bound at vm create; re-binding errors.
                        continue
                    client.request(
                        f"vm slot_add_binding {vm_name} {slot_idx} 0 {pa_name}"
                    )

                # 4. Per-interface TAP+NIO wiring.
                #
                # Sweep any stale NIO with the same name BEFORE creating it:
                # the dynamips hypervisor is a long-lived per-host process
                # and ``vm delete`` only frees slot bindings, NOT the
                # named NIOs themselves. Without this sweep, a stop/start
                # cycle on the same node hits ``206 unable to create TAP
                # NIO`` (the dynamips error for a duplicate-name nio_create
                # collision; the message is misleadingly generic).
                tap_names: list[str] = []
                nio_names: list[str] = []
                attachment_inventory = dynamips_attachment_inventory(inventory, persisted_extras)
                for attachment in attachments:
                    iface_idx = int(attachment["interface_index"])
                    slot_idx, port_in_slot = self._resolve_slot_port(
                        attachment_inventory, iface_idx
                    )
                    bridge_name = str(attachment["bridge_name"])
                    tap = tap_factory(iface_idx, bridge_name)
                    nio_name = self._nio_name(lab_id, node_id, iface_idx)
                    self._delete_nio_locked(client, nio_name)
                    client.request(f"nio create_tap {nio_name} {tap}")
                    client.request(
                        f"vm slot_add_nio_binding {vm_name} {slot_idx} {port_in_slot} {nio_name}"
                    )
                    tap_names.append(tap)
                    nio_names.append(nio_name)

                # 5. Start the VM, then restore the shared hypervisor's
                # working_dir: it is a process-wide chdir() in dynamips, and
                # leaving it inside a per-node Saved workspace would pollute
                # calibration VMs or point at a deleted directory.
                client.request(f"vm start {vm_name}")
                client.request(f"hypervisor working_dir {_DYNAMIPS_VM_ROOT}")
            except Exception:
                # Best-effort teardown of the half-built VM so a retry can succeed.
                # Use _purge_vm_locked (clean_delete) — the partial VM has no
                # startup-config worth keeping and leaving files behind would break
                # the next attempt's directory layout.
                # clean_delete runs while cwd is still the launch workspace so
                # it only unlinks this attempt's files, never base NVRAM/flash.
                self._purge_vm_locked(client, vm_name)
                try:
                    client.request(f"hypervisor working_dir {_DYNAMIPS_VM_ROOT}")
                except DynamipsError:
                    pass
                if saved_work is not None:
                    DynamipsSnapshotStore.discard_work(saved_work.parent, saved_work.name)
                raise

            runtime = {
                "kind": "dynamips",
                "lab_id": lab_id,
                "node_id": node_id,
                "vm_name": vm_name,
                "vm_id": vm_id,
                "platform": platform,
                "workspace": saved_work.name if saved_work is not None else ".",
                # External port: what guacd dials via host.docker.internal.
                # Internal port: what dynamips bound on 127.0.0.1. The
                # runtime service bridges them with a 0.0.0.0 proxy.
                "console_port": console_port,
                "console_internal_port": console_internal_port,
                "hypervisor_port": self._hypervisor_port,
                "hypervisor_pid": self._hypervisor_proc.pid,
                "work_dir": str(work_dir),
                "tap_names": tap_names,
                "nio_names": nio_names,
                "idle_pc": idle_pc,
                "image": str(image_path),
            }
            self._persist_runtime(runtime)
            return runtime

    def stop_node(self, runtime: dict[str, Any], *, confirm_stopped: bool = False) -> None:
        vm_name = str(runtime["vm_name"])
        # Older runtime records (pre-NIO-cleanup) don't carry ``nio_names``;
        # reconstruct from the lab/node/tap layout so stop is still safe.
        nio_names = list(runtime.get("nio_names") or [])
        if not nio_names:
            lab_id = str(runtime.get("lab_id") or "")
            node_id = runtime.get("node_id")
            if lab_id and node_id is not None:
                nio_names = [
                    self._nio_name(lab_id, int(node_id), idx)
                    for idx in range(len(runtime.get("tap_names") or []))
                ]
        with self._lock:
            if confirm_stopped:
                # Query the hypervisor that owns the VM without reconnecting
                # to an unknown process or starting a replacement.
                if self._hypervisor_proc is None or runtime.get("hypervisor_port") != self._hypervisor_port:
                    raise DynamipsError("The VM's hypervisor could not be verified.")
                if self._hypervisor_running():
                    if self._client is None:
                        raise DynamipsError("The VM's hypervisor is unavailable.")
                    client = self._client
                    # Start with a fresh protocol stream so an earlier
                    # timed-out command cannot be mistaken for a VM list.
                    client.close()
                    try:
                        if self._vm_list_contains(client, vm_name):
                            if client.request(f"vm get_status {vm_name}").lines[-1].strip() != "0":
                                client.request(f"vm stop {vm_name}")
                            client.request(f"vm delete {vm_name}")
                            if self._vm_list_contains(client, vm_name):
                                raise DynamipsError("The hypervisor still reports the VM.")
                        for nio_name in nio_names:
                            self._delete_nio_locked(client, nio_name)
                    except (DynamipsError, OSError):
                        client.close()
                        raise
            else:
                client = self._client_locked()
                self._destroy_vm_locked(client, vm_name, nio_names=nio_names)
            self._clear_runtime(runtime)

    def delete_vm_artifacts(
        self,
        runtime: dict[str, Any],
        *,
        lab_id: str,
        node_id: int,
        node_work_dir: Path | None = None,
    ) -> None:
        """Destructively delete a VM (when still present) and its on-disk artifacts (#762).

        Unlike ``stop_node`` — which preserves NVRAM/flash for a later start —
        wipe, node deletion and lab deletion remove every ``<platform>_<vm>_``
        file plus the per-VM metadata directory. When the running hypervisor
        still owns the VM we issue ``vm clean_delete`` first; otherwise (or if
        it fails) a contained, symlink-safe filesystem sweep removes the rest.
        """
        if (
            not lab_id
            or lab_id in {".", ".."}
            or any(c in lab_id for c in "/\\\0")
            or type(node_id) is not int
            or node_id < 0
        ):
            raise DynamipsError("Invalid lab or node id for Dynamips cleanup.")
        vm_name = self._vm_name(lab_id, node_id)
        if not re.fullmatch(r"nv_[A-Za-z0-9][A-Za-z0-9_.-]*_n[0-9]+", vm_name):
            raise DynamipsError("Invalid Dynamips VM name for cleanup.")
        recorded_vm = runtime.get("vm_name")
        if recorded_vm and str(recorded_vm) != vm_name:
            raise DynamipsError("The recorded Dynamips VM name does not match this node.")

        with self._lock:
            sidecar = self._read_vm_sidecar(vm_name)
            # Resolve (platform, vm_id) from one record so fields never mix.
            platform, vm_id = self._valid_platform(runtime.get("platform")), self._valid_vm_id(runtime.get("vm_id"))
            if (platform is None or vm_id is None) and sidecar is not None:
                platform, vm_id = sidecar.get("platform"), sidecar.get("vm_id")
            if vm_id is not None and self._vm_id_claimed_by_other(
                node_work_dir, vm_name, platform=platform, vm_id=vm_id
            ):
                vm_id = None
            if self._hypervisor_running() and self._client is not None:
                self._clean_delete_owned_vm_locked(runtime, sidecar, vm_name, node_work_dir=node_work_dir)
            self._unlink_vm_artifacts_locked(vm_name, platform=platform, vm_id=vm_id)

    @staticmethod
    def _vm_id_claimed_by_other(
        node_work_dir: Path | None, vm_name: str, *, platform: str | None, vm_id: int
    ) -> bool:
        """Conservative guard: never unlink ``<platform>_i<vm_id>_*`` when another
        node's launch marker claims the same id (``vm_id`` resets per backend process)."""
        if node_work_dir is None or platform is None:
            return False
        lab_work_root = node_work_dir.parent
        tmp_root = lab_work_root.parent
        if not lab_work_root.name or not node_work_dir.name or not tmp_root.is_dir():
            return False
        try:
            with os.scandir(tmp_root) as labs:
                for lab_entry in labs:
                    if not lab_entry.is_dir(follow_symlinks=False):
                        continue
                    lab_dir = Path(lab_entry.path)
                    with os.scandir(lab_dir) as nodes:
                        for node_entry in nodes:
                            if lab_dir == lab_work_root and node_entry.name == node_work_dir.name:
                                continue
                            if not node_entry.is_dir(follow_symlinks=False):
                                continue
                            source_path = Path(node_entry.path) / ".dynamips-source.json"
                            try:
                                if not stat.S_ISREG(source_path.lstat().st_mode):
                                    continue
                                data = json.loads(source_path.read_text(encoding="utf-8"))
                            except (OSError, ValueError):
                                continue
                            if (
                                isinstance(data, dict)
                                and data.get("vm_name") != vm_name
                                and data.get("platform") == platform
                                and type(data.get("vm_id")) is int
                                and data.get("vm_id") == vm_id
                            ):
                                return True
        except OSError:
            return True
        return False

    @staticmethod
    def _valid_platform(value: Any) -> str | None:
        return value if isinstance(value, str) and re.fullmatch(r"[a-z0-9]+", value) else None

    @staticmethod
    def _valid_vm_id(value: Any) -> int | None:
        return value if type(value) is int and value > 0 else None

    def _read_vm_sidecar(self, vm_name: str) -> dict[str, Any] | None:
        vm_dir = _DYNAMIPS_VM_ROOT / vm_name
        path = vm_dir / "dynamips.json"
        try:
            if not stat.S_ISDIR(vm_dir.lstat().st_mode) or not stat.S_ISREG(path.lstat().st_mode):
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("vm_name") != vm_name:
            return None
        return {
            "platform": self._valid_platform(data.get("platform")),
            "vm_id": self._valid_vm_id(data.get("vm_id")),
            "workspace": data.get("workspace") if isinstance(data.get("workspace"), str) else None,
        }

    def _clean_delete_owned_vm_locked(
        self,
        runtime: dict[str, Any],
        sidecar: dict[str, Any] | None,
        vm_name: str,
        *,
        node_work_dir: Path | None,
    ) -> None:
        client = self._client
        assert client is not None
        try:
            client.close()
        except OSError:
            pass
        try:
            if not self._vm_list_contains(client, vm_name):
                return
            workspace = runtime.get("workspace") or (sidecar or {}).get("workspace")
            working_dir = _DYNAMIPS_VM_ROOT
            if (
                node_work_dir is not None
                and isinstance(workspace, str)
                and re.fullmatch(r"\.dynamips-saved-[A-Za-z0-9_]+", workspace)
            ):
                candidate = node_work_dir / workspace
                try:
                    if stat.S_ISDIR(candidate.lstat().st_mode):
                        working_dir = candidate
                except OSError:
                    pass
            client.request(f"hypervisor working_dir {working_dir}")
            client.request(f"vm clean_delete {vm_name}")
            client.request(f"hypervisor working_dir {_DYNAMIPS_VM_ROOT}")
        except (DynamipsError, OSError) as exc:
            # A timed-out or malformed reply desynchronizes the shared socket;
            # drop it so a late reply cannot be read as the next command's reply.
            try:
                client.close()
            except OSError:
                pass
            _logger.warning(
                "dynamips.clean_delete.failed",
                extra={"vm_name": vm_name, "error": str(exc)},
            )

    def _unlink_vm_artifacts_locked(
        self, vm_name: str, *, platform: str | None, vm_id: int | None
    ) -> None:
        patterns = [re.compile(rf"\A[a-z0-9]+_{re.escape(vm_name)}_.+\Z")]
        if platform and vm_id is not None:
            patterns.append(re.compile(rf"\A{re.escape(platform)}_i{vm_id}_.+\Z"))
        try:
            with os.scandir(_DYNAMIPS_VM_ROOT) as entries:
                for entry in entries:
                    if not any(p.match(entry.name) for p in patterns):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                            os.unlink(entry.path)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        raise DynamipsError(f"could not remove Dynamips artifact {entry.name}: {exc}") from exc
        except FileNotFoundError:
            pass
        except NotADirectoryError as exc:
            raise DynamipsError("Dynamips VM root is not a directory.") from exc

        vm_dir = _DYNAMIPS_VM_ROOT / vm_name
        try:
            mode = vm_dir.lstat().st_mode
        except FileNotFoundError:
            return
        except OSError as exc:
            raise DynamipsError(f"could not inspect Dynamips VM directory: {exc}") from exc
        try:
            if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
                vm_dir.unlink()
            else:
                shutil.rmtree(vm_dir)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise DynamipsError(f"could not remove Dynamips VM directory {vm_name}: {exc}") from exc

    @staticmethod
    def _vm_list_contains(client: HypervisorClient, vm_name: str) -> bool:
        lines = client.request("vm list").lines
        if not lines or lines[-1].strip() != "OK" or any(
            " (" not in line or not line.endswith(")") for line in lines[:-1]
        ):
            raise DynamipsError("Could not verify the hypervisor's VM list.")
        return any(line.partition(" (")[0] == vm_name for line in lines[:-1])

    def _vm_status(self, runtime: dict[str, Any]) -> str | None:
        vm_name = str(runtime.get("vm_name") or "")
        if not vm_name:
            return None
        with self._lock:
            if self._hypervisor_proc is None or runtime.get("hypervisor_port") != self._hypervisor_port:
                return None
            if not self._hypervisor_running():
                return "0"
            client = self._client
            if client is None:
                return None
            try:
                lines = client.request(f"vm get_status {vm_name}").lines
            except (DynamipsError, OSError):
                # Discard replies that might arrive after a timed-out command.
                client.close()
                return None
            return lines[-1].strip() if lines else None

    def is_alive(self, runtime: dict[str, Any]) -> bool:
        return self._vm_status(runtime) == "2"

    def vm_running_state(
        self,
        vm_name: str,
        hypervisor_port: int | None,
        hypervisor_pid: int | None = None,
    ) -> bool | None:
        """Whether ``vm_name`` is running on its recorded hypervisor.

        Never spawns a hypervisor: if this launcher owns the recorded port it
        reuses its client; otherwise it probes the existing listener with a
        short-lived read-only connection. Returns ``True`` (running),
        ``False`` (confirmed stopped or hypervisor gone), or ``None`` when
        liveness cannot be verified.
        """
        if not hypervisor_port or not 1 <= hypervisor_port <= 65535:
            return None
        with self._lock:
            if self._hypervisor_port == hypervisor_port and self._hypervisor_proc is not None:
                if not self._hypervisor_running():
                    return False
                if self._client is None:
                    return None
                client = self._client
                try:
                    if not self._vm_list_contains(client, vm_name):
                        return False
                    return client.request(f"vm get_status {vm_name}").lines[-1].strip() != "0"
                except (DynamipsError, OSError):
                    client.close()
                    return None
        if hypervisor_pid and not _pid_alive(hypervisor_pid):
            return False
        probe = HypervisorClient(hypervisor_port)
        try:
            if not self._vm_list_contains(probe, vm_name):
                return False
            return probe.request(f"vm get_status {vm_name}").lines[-1].strip() != "0"
        except DynamipsError as exc:
            if "connection refused" in str(exc).lower():
                return False
            return None
        except OSError as exc:
            return False if exc.errno in (errno.ECONNREFUSED, errno.ECONNRESET) else None
        finally:
            probe.close()

    def quota_liveness(self, runtime: dict[str, Any]) -> bool | None:
        """An unreachable hypervisor cannot prove that a VM freed its quota."""
        status = self._vm_status(runtime)
        if status in ("1", "2"):
            return True
        if status == "0":
            return False
        return None

    # ------------------------------------------------------------------
    # Idle-PC calibration
    # ------------------------------------------------------------------

    def calibrate_image(
        self,
        image_path: Path,
        *,
        boot_wait_s: float = 90.0,
        retry_wait_s: float = 20.0,
    ) -> dict[str, Any]:
        """Boot a throwaway VM against ``image_path``, harvest idle-PC
        candidates via the hypervisor's ``vm get_idle_pc_prop`` command,
        cache the first candidate keyed by image SHA-256, and return
        a result record.

        Blocks for ``boot_wait_s`` seconds while IOS settles. Caller
        is responsible for surfacing that latency to the user (the
        HTTP layer treats this as a long-running sync call).

        Result shape::

            {
              "image": <basename>,
              "image_sha256": <hex>,
              "idle_pc": "0x...",
              "candidates": ["0x...", ...],
              "duration_s": <float>,
              "platform": "c3725" | "c7200",
            }
        """
        platform = self._platform_for_image(image_path.name)
        module = _PLATFORM_MODULE[platform]
        ram = _PLATFORM_RAM_DEFAULT_MB[platform]
        vm_name = f"calibrate_{platform}_{int(time.time())}"
        vm_id = (int(time.time()) % 65000) + 1
        started = time.monotonic()

        with self._lock:
            client = self._client_locked()
            client.request(f"hypervisor working_dir {_DYNAMIPS_VM_ROOT}")
            client.request(f"vm create {vm_name} {vm_id} {platform}")
            try:
                client.request(f"vm set_ram {vm_name} {ram}")
                client.request(f"vm set_ios {vm_name} {image_path}")
                chassis = _PLATFORM_CHASSIS.get(platform)
                if chassis and module == "c3600":
                    client.request(f"{module} set_chassis {vm_name} {chassis}")
                if platform == "c7200":
                    client.request(
                        f"{module} set_npe {vm_name} "
                        f"{_PLATFORM_DEFAULT_NPE[platform]}"
                    )
                client.request(f"vm start {vm_name}")
            except Exception:
                self._purge_vm_locked(client, vm_name)
                raise

        # Release the launcher lock while IOS boots — calibration is
        # the only consumer of this VM, but holding the lock would
        # serialise unrelated start_node calls behind the 90 s wait.
        # The retry sleep is also outside the lock-held window so a
        # caller starting a regular node can interleave.
        try:
            time.sleep(boot_wait_s)
            with self._lock:
                client = self._client_locked()
                candidates = self._extract_idle_pc_candidates(client, vm_name)
            if not candidates:
                time.sleep(retry_wait_s)
                with self._lock:
                    client = self._client_locked()
                    candidates = self._extract_idle_pc_candidates(client, vm_name)
        finally:
            with self._lock:
                client = self._client_locked()
                self._purge_vm_locked(client, vm_name)

        if not candidates:
            raise DynamipsError(
                f"dynamips extracted no idle-PC candidates for "
                f"{image_path.name} after {boot_wait_s + retry_wait_s}s"
            )

        idle_pc = candidates[0]
        image_sha = IdlePcCache.hash_image(image_path)
        self._idle_pc_cache.set(image_sha, idle_pc)
        duration = time.monotonic() - started

        return {
            "image": image_path.name,
            "image_sha256": image_sha,
            "idle_pc": idle_pc,
            "candidates": candidates,
            "duration_s": round(duration, 2),
            "platform": platform,
        }

    @staticmethod
    def _platform_for_image(image_name: str) -> str:
        lower = image_name.lower()
        for platform in _PLATFORM_MODULE:
            if lower.startswith(platform):
                return platform
        raise DynamipsError(
            f"cannot infer platform from image name {image_name!r}; "
            f"expected a prefix in {sorted(_PLATFORM_MODULE)}"
        )

    @staticmethod
    def _extract_idle_pc_candidates(
        client: HypervisorClient, vm_name: str
    ) -> list[str]:
        """Run idle-PC discovery on CPU 0 of ``vm_name`` and return the
        candidate PCs.

        ``vm get_idle_pc_prop <vm> <cpu_id>`` runs the hypervisor's
        discovery routine (~10 s of PC sampling, well inside the read
        timeout) and prints each candidate as a 101-data line like
        ``0x60c09320 [12]``. ``vm show_idle_pc_prop`` has identical
        output but only reads the proposal list, which nothing else
        populates — it never yields candidates on its own (#662).
        """
        reply = client.request(f"vm get_idle_pc_prop {vm_name} 0")
        candidates: list[str] = []
        for line in reply.lines:
            text = line.strip()
            # Format: ``0x<hex> [<count>]`` — we only want the PC value.
            if text.startswith("0x"):
                candidates.append(text.split(None, 1)[0])
        return candidates

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _vm_name(lab_id: str, node_id: int) -> str:
        # Hypervisor identifiers can include dashes; namespacing prevents
        # collisions across labs sharing the host.
        return f"nv_{lab_id}_n{node_id}"

    @staticmethod
    def _allocated_bytes(info: os.stat_result) -> int:
        blocks = getattr(info, "st_blocks", None)
        return int(blocks) * 512 if blocks is not None else int(info.st_size)

    @classmethod
    def _tree_allocated_bytes(cls, root: Path, seen: set[tuple[int, int]]) -> int:
        total = 0
        for directory, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(directory, d))]
            for name in files:
                try:
                    info = os.lstat(os.path.join(directory, name))
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) not in seen:
                    seen.add((info.st_dev, info.st_ino))
                    total += cls._allocated_bytes(info)
        return total

    @classmethod
    def _vm_id_artifact_pattern(cls, node_dir: Path) -> re.Pattern[str] | None:
        """Read ``vm_id``/``platform`` from ``dynamips.json`` to also match ``<platform>_i<vm_id>_*``."""
        record_path = node_dir / "dynamips.json"
        try:
            if not record_path.exists() or record_path.is_symlink():
                return None
            data = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        platform = str(data.get("platform") or "").strip().lower()
        vm_id = data.get("vm_id")
        if not platform or not isinstance(vm_id, int) or vm_id < 0:
            return None
        return re.compile(rf"^{re.escape(platform)}_i{vm_id}_.+$")

    @classmethod
    def node_storage_bytes(cls, lab_id: str, node_id: int) -> int:
        """Actual allocated bytes for a Dynamips node under ``_DYNAMIPS_VM_ROOT``.

        Dynamips stores per-VM NVRAM, flash (disk0), ROM, and log files in
        ``_DYNAMIPS_VM_ROOT`` named ``<platform>_<vm_name>_*`` (or
        ``<platform>_i<vm_id>_*``) alongside the nova-ve metadata directory
        ``_DYNAMIPS_VM_ROOT/<vm_name>/``.
        """
        if not lab_id or lab_id in {".", ".."} or any(c in lab_id for c in "/\\\0"):
            return 0
        if not _DYNAMIPS_VM_ROOT.exists():
            return 0
        vm_name = cls._vm_name(lab_id, node_id)
        artifact_patterns = [re.compile(rf"^[a-z0-9]+_{re.escape(vm_name)}_.+$")]
        seen: set[tuple[int, int]] = set()
        total = 0
        node_dir = _DYNAMIPS_VM_ROOT / vm_name
        try:
            if node_dir.exists() and not node_dir.is_symlink() and node_dir.is_dir():
                total += cls._tree_allocated_bytes(node_dir, seen)
                vm_id_pattern = cls._vm_id_artifact_pattern(node_dir)
                if vm_id_pattern is not None:
                    artifact_patterns.append(vm_id_pattern)
        except OSError:
            pass
        try:
            with os.scandir(_DYNAMIPS_VM_ROOT) as entries:
                for entry in entries:
                    if not any(p.match(entry.name) for p in artifact_patterns):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) not in seen:
                        seen.add((info.st_dev, info.st_ino))
                        total += cls._allocated_bytes(info)
        except OSError:
            pass
        return total

    @classmethod
    def lab_storage_bytes(cls, lab_id: str) -> int:
        """Actual allocated bytes for all Dynamips nodes belonging to *lab_id*."""
        if not lab_id or lab_id in {".", ".."} or any(c in lab_id for c in "/\\\0"):
            return 0
        if not _DYNAMIPS_VM_ROOT.exists():
            return 0
        dir_pattern = re.compile(rf"^nv_{re.escape(lab_id)}_n\d+$")
        artifact_patterns = [re.compile(rf"^[a-z0-9]+_nv_{re.escape(lab_id)}_n\d+_.+$")]
        seen: set[tuple[int, int]] = set()
        total = 0
        file_entries: list[os.DirEntry[str]] = []
        try:
            with os.scandir(_DYNAMIPS_VM_ROOT) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(info.st_mode) and dir_pattern.match(entry.name):
                        node_dir = Path(entry.path)
                        total += cls._tree_allocated_bytes(node_dir, seen)
                        vm_id_pattern = cls._vm_id_artifact_pattern(node_dir)
                        if vm_id_pattern is not None:
                            artifact_patterns.append(vm_id_pattern)
                    elif stat.S_ISREG(info.st_mode):
                        file_entries.append(entry)
            for entry in file_entries:
                if not any(p.match(entry.name) for p in artifact_patterns):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) not in seen:
                    seen.add((info.st_dev, info.st_ino))
                    total += cls._allocated_bytes(info)
        except OSError:
            pass
        return total

    @staticmethod
    def _nio_name(lab_id: str, node_id: int, interface_index: int) -> str:
        return f"nv_{lab_id}_n{node_id}_i{interface_index}"

    @staticmethod
    def _build_slot_inventory(
        platform: str, template: dict[str, Any], *, legacy: bool = False
    ) -> list[tuple[int, str]]:
        try:
            return dynamips_slot_inventory(platform, template, validate_slots=not legacy)
        except TemplateError as exc:
            raise DynamipsError(str(exc)) from exc

    @staticmethod
    def _resolve_slot_port(
        inventory: list[tuple[int, str]], interface_index: int
    ) -> tuple[int, int]:
        """Map a flat ``interface_index`` to ``(slot_idx, port_in_slot)``
        by walking the slot inventory cumulatively. Empty slots between
        populated ones are skipped (they have no ports).

        Raises ``DynamipsError`` if ``interface_index >= total_ports``.
        """
        total = 0
        for slot_idx, pa_name in inventory:
            count = DYNAMIPS_NIO_PORT_COUNT[pa_name]
            if interface_index < total + count:
                return slot_idx, interface_index - total
            total += count
        raise DynamipsError(
            f"interface_index {interface_index} exceeds total port count "
            f"{total} from slot inventory {inventory}"
        )

    @classmethod
    def configured_ram_mib(cls, template: dict[str, Any]) -> int:
        platform = cls._resolve_platform(template)
        try:
            return int(template.get("ram") or _PLATFORM_RAM_DEFAULT_MB[platform])
        except (TypeError, ValueError, OverflowError) as exc:
            raise DynamipsError("Invalid Dynamips RAM allocation.") from exc

    @staticmethod
    def _resolve_platform(template: dict[str, Any]) -> str:
        platform = str(template.get("platform") or "c7200").lower()
        if platform not in _PLATFORM_MODULE:
            raise DynamipsError(
                f"unsupported dynamips platform {platform!r}: "
                f"only {sorted(_PLATFORM_MODULE)} are supported in Phase 1"
            )
        return platform

    @staticmethod
    def _resolve_image_path(template: dict[str, Any], images_root: Path | None = None) -> Path:
        """Resolve a dynamips template's ``image`` field to a real path.

        Three input shapes are accepted, all reflecting how the frontend
        catalog labels images:

        * **Full filename with extension** (``foo.image`` / ``foo.bin``)
          — what hand-authored templates typically write.
        * **Stem only** (``foo``) — what the node-create catalog hands
          back when the EVE-NG importer used the per-image-subdir
          layout: ``TemplateService._image_info`` reports
          ``dir.name`` (no extension) as the image label, so when the
          frontend saves the user's selection onto the node, the bare
          stem is what we see at start time.
        * **Absolute path** — passes through if it exists.

        For each of the first two, both the flat
        (``/var/lib/nova-ve/images/dynamips/<file>``) and EVE-NG nested
        (``.../dynamips/<stem>/<file>``) layouts are searched. Known
        extensions ``.image`` (EVE-NG) and ``.bin`` (Cisco) are probed
        when a stem is supplied.
        """
        image = template.get("image")
        if not image:
            raise DynamipsError("dynamips template has no image path")
        path = Path(str(image))
        if path.is_absolute():
            if not path.is_file():
                raise DynamipsError(f"dynamips image not found at {path}")
            return path

        # Cisco image filenames have dots that ``Path.suffix`` happily
        # treats as extensions (``...mz.124-25d`` → suffix=``.124-25d``),
        # so we cannot use ``path.suffix`` to decide "is this a stem or a
        # filename". Instead, probe every plausible layout in order and
        # return the first hit.
        name = path.name
        images_root = images_root or _IMAGES_ROOT
        candidates: list[Path] = [
            # Input is exactly the filename (flat layout).
            images_root / name,
            # Input is the filename and EVE-NG used a subdir of that
            # filename's stem.
            images_root / path.stem / name,
        ]
        # Input might also be a stem (no extension). Probe each known
        # extension in both layouts. ``.image`` comes first because
        # that's what the EVE-NG importer — the most common source of
        # stem-style image labels — produces.
        for ext in (".image", ".bin"):
            candidates.append(images_root / f"{name}{ext}")
            candidates.append(images_root / name / f"{name}{ext}")

        for candidate in candidates:
            if candidate.is_file():
                return candidate
        searched = ", ".join(str(c) for c in candidates)
        raise DynamipsError(
            f"dynamips image {name!r} not found; searched: {searched}"
        )

    def _resolve_idle_pc(self, template: dict[str, Any], image_path: Path) -> str:
        # 1. Explicit template override always wins.
        explicit = str(template.get("idlepc") or template.get("idle_pc") or "").strip()
        if explicit:
            return explicit
        # 2. Cached value for this image.
        sha = IdlePcCache.hash_image(image_path)
        cached = self._idle_pc_cache.get(sha)
        if cached:
            return cached
        # 3. No value available — fail fast. Silently booting with no
        #    idle-pc pegs a CPU core per node and degrades the whole host,
        #    which is a worse outcome than a clear error.
        raise DynamipsError(
            f"no idle-PC value for image {image_path.name} (sha256 prefix "
            f"{sha[:12]}). Set the `idlepc` field on the template, or run "
            f"the dynamips calibration CLI to populate the cache."
        )

    def _destroy_vm_locked(
        self,
        client: HypervisorClient,
        vm_name: str,
        *,
        nio_names: Iterable[str] = (),
    ) -> None:
        # Non-destructive stop+delete preserves NVRAM/disk0 files on disk
        # so the next start of the same node reloads the saved startup-config
        # and flash contents. Stop flushes config; delete frees the in-memory
        # VM object without unlinking files.
        # We log and swallow errors here so a failed teardown never
        # masks the original lifecycle error in the caller.
        try:
            client.request(f"vm stop {vm_name}")
        except DynamipsError as exc:
            _logger.warning(
                "dynamips.stop.failed",
                extra={"vm_name": vm_name, "error": str(exc)},
            )
        try:
            client.request(f"vm delete {vm_name}")
        except DynamipsError as exc:
            _logger.warning(
                "dynamips.delete.failed",
                extra={"vm_name": vm_name, "error": str(exc)},
            )
        # ``vm delete`` frees slot bindings but leaves the named NIOs in
        # the hypervisor's global registry. Reusing the same NIO name on
        # the next start fails with 206 "unable to create TAP NIO", so
        # sweep them here.
        for nio_name in nio_names:
            self._delete_nio_locked(client, nio_name)

    def _purge_vm_locked(
        self,
        client: HypervisorClient,
        vm_name: str,
    ) -> None:
        """Destructively delete a throwaway VM using ``vm clean_delete``.

        Use this for calibration VMs and partial/failed-start VMs where
        we intentionally want dynamips to also unlink on-disk artifacts
        (NVRAM, disk0). Do NOT use for production stop/start cycles —
        use ``_destroy_vm_locked`` there to preserve saved config.
        """
        try:
            client.request(f"vm clean_delete {vm_name}")
        except DynamipsError as exc:
            _logger.warning(
                "dynamips.purge.failed",
                extra={"vm_name": vm_name, "error": str(exc)},
            )

    def _delete_nio_locked(self, client: HypervisorClient, nio_name: str) -> None:
        try:
            client.request(f"nio delete {nio_name}")
        except DynamipsError as exc:
            # Absent NIO is the expected case on first start; only log at
            # debug so a clean run isn't noisy.
            _logger.debug(
                "dynamips.nio_delete.skipped",
                extra={"nio_name": nio_name, "error": str(exc)},
            )

    def _persist_runtime(self, runtime: dict[str, Any]) -> None:
        work_dir = Path(runtime["work_dir"])
        with (work_dir / "dynamips.json").open("w") as fp:
            json.dump(runtime, fp, indent=2)

    def _clear_runtime(self, runtime: dict[str, Any]) -> None:
        work_dir = Path(runtime["work_dir"])
        record = work_dir / "dynamips.json"
        if record.exists():
            record.unlink()


def list_dynamips_images(
    *, images_root: Path | None = None
) -> list[dict[str, Any]]:
    """Enumerate Dynamips images on disk and report calibration status.

    Mirrors the launcher's image-path resolution: both flat
    (``<root>/<file>``) and per-image-subdir (``<root>/<stem>/<file>``)
    layouts are accepted, so a single image is reported once regardless
    of which on-disk layout the importer or operator used.

    Each entry::

        {
          "image": "<basename>",
          "path": "<absolute path>",
          "size_bytes": <int>,
          "platform": "c3725" | "c7200" | null,
          "image_sha256": "<hex>",
          "calibrated": <bool>,
          "idle_pc": "0x..." | null,
        }
    """
    root = images_root or _IMAGES_ROOT
    if not root.is_dir():
        return []

    cache = IdlePcCache()
    seen: set[str] = set()
    entries: list[dict[str, Any]] = []

    def _report(image_path: Path) -> None:
        name = image_path.name
        if name in seen:
            return
        seen.add(name)
        try:
            platform = DynamipsLauncher._platform_for_image(name)
        except DynamipsError:
            platform = None
        sha = IdlePcCache.hash_image(image_path)
        idle_pc = cache.get(sha)
        entries.append(
            {
                "image": name,
                "path": str(image_path),
                "size_bytes": image_path.stat().st_size,
                "platform": platform,
                "image_sha256": sha,
                "calibrated": idle_pc is not None,
                "idle_pc": idle_pc,
            }
        )

    # Flat layout first, then nested. The launcher prefers flat → nested
    # for path resolution; mirror that order here so the "primary" path
    # surfaced in the report matches what start_node would pick.
    for child in sorted(root.iterdir()):
        if child.is_file() and child.suffix in {".bin", ".image"}:
            _report(child)
        elif child.is_dir():
            for grandchild in sorted(child.iterdir()):
                if grandchild.is_file() and grandchild.suffix in {".bin", ".image"}:
                    _report(grandchild)

    return entries


__all__ = [
    "DynamipsError",
    "DynamipsLauncher",
    "HypervisorClient",
    "IdlePcCache",
    "list_dynamips_images",
]
