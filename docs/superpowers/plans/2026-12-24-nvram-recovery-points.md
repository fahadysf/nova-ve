# Versioned NVRAM Recovery Points Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add verified, named IOL/IOU and Dynamips NVRAM recovery history with legacy compatibility, hash comparison, reviewed selection for `Saved` boot, cluster/token/bundle/UI integration, and live recovery proof.

**Architecture:** A standalone runtime store owns self-contained archives and an atomic active pointer. Runtime adapters translate native IOL/Dynamips state and legacy snapshots into that store; a node-level engine owns comparison and digest-bound selection while existing launchers retain private-workspace boot behavior. Thin runtime, HTTP, cluster, approval, bundle, and frontend integrations reuse the #695/#696/#767 contracts.

**Tech Stack:** Python 3.12, FastAPI, Pydantic v2, tarfile, hashlib, pytest, Svelte, TypeScript, Vitest, Playwright, MkDocs.

**Worktree:** `/Users/fahad/code/nova-ve-wt-796`, branch `feat/nvram-recovery-points-796`.

**Approved spec:** `docs/superpowers/specs/2026-12-24-nvram-recovery-points-design.md`.

---

## File map

- Create `backend/app/services/runtime/nvram_recovery.py`: archive schema, strict reader/writer, point store, active pointer, list/open/delete.
- Create `backend/app/services/runtime/iol_nvram_adapter.py`: native IOL capture/current/legacy adapter and legacy archive export.
- Create `backend/app/services/runtime/dynamips_nvram_adapter.py`: native Dynamips capture/current/legacy adapter and legacy archive export.
- Create `backend/app/services/node_nvram_recovery.py`: runtime-neutral capture/list/compare/review/restore engine and adapter protocol.
- Create `backend/app/routers/lab_nvram_recovery.py`: versioned-point HTTP routes.
- Create `backend/app/schemas/nvram_recovery.py`: strict request schemas.
- Create `backend/tests/test_nvram_recovery_store.py`: archive and store contracts.
- Create `backend/tests/test_nvram_recovery_runtime.py`: adapters, engine, boot, and runtime-service contracts.
- Create `backend/tests/test_nvram_recovery_routes.py`: routes, approvals, cluster, wipe, bundle, and audit integration.
- Create `frontend/src/lib/services/nvramRecoveryPoints.ts`: typed API client.
- Create `frontend/src/lib/components/canvas/NvramRecoveryDialog.svelte`: history/compare/review UI.
- Create focused frontend tests beside the new service/component and a dialog harness.
- Modify existing runtime, runtime-service, cluster, approval, wipe, bundle, canvas, approval-panel, documentation, and navigation files listed in each task.

### Task 1: Strict recovery archive model and validator

**Files:**
- Create: `backend/app/services/runtime/nvram_recovery.py`
- Test: `backend/tests/test_nvram_recovery_store.py`

- [x] **Step 1: Write the failing archive validation tests**

```python
import pytest

from app.services.runtime.nvram_recovery import (
    NvramRecoveryError,
    NativeComponent,
    validate_manifest,
    validate_point_name,
)


def iol_manifest():
    return {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": "20261224T120000Z-base.tar",
        "label": "base",
        "captured_at": "2026-12-24T12:00:00Z",
        "legacy_source": False,
        "lab_id": "lab-a",
        "node": {"id": 1, "name": "R1", "type": "iol", "template": "iol", "image": "iol.bin"},
        "runtime": {"platform": None, "application_id": 1, "vm_name": None, "vm_id": None},
        "files": [{
            "name": "nvram_00001", "member": "files/nvram_00001", "component": "nvram",
            "bytes": 4, "sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        }],
    }


def test_iol_manifest_and_name_validate():
    manifest = iol_manifest()
    validate_point_name(manifest["name"])
    validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


@pytest.mark.parametrize("name", ["../a.tar", "a/b.tar", "20261224T120000Z Base.tar", "iol-snapshot.tar"])
def test_unsafe_or_legacy_names_are_refused(name):
    with pytest.raises(NvramRecoveryError):
        validate_point_name(name)


def test_unknown_manifest_key_is_refused():
    manifest = {**iol_manifest(), "payload": "not-allowed"}
    with pytest.raises(NvramRecoveryError, match="unknown manifest keys"):
        validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))
```

- [x] **Step 2: Run the tests to verify they fail**

Run from `backend`:

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_store.py
```

Expected: collection fails because `app.services.runtime.nvram_recovery` does not exist.

- [x] **Step 3: Implement the archive model and strict validation**

```python
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

POINT_NAME_RE = re.compile(r"^\d{8}T\d{6}Z(?:-[a-z0-9]+(?:-[a-z0-9]+)*)?\.tar$")
HEX_RE = re.compile(r"^[0-9a-f]{64}$")
MANIFEST_KEYS = {
    "version", "kind", "name", "label", "captured_at", "legacy_source", "lab_id",
    "node", "runtime", "files",
}
NODE_KEYS = {"id", "name", "type", "template", "image"}
RUNTIME_KEYS = {"platform", "application_id", "vm_name", "vm_id"}
FILE_KEYS = {"name", "member", "component", "bytes", "sha256"}


class NvramRecoveryError(RuntimeError):
    def __init__(self, code: str, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class NativeComponent:
    name: str
    component: str
    data: bytes


@dataclass(frozen=True)
class VerifiedRecoveryPoint:
    name: str
    path: Path
    manifest: dict[str, Any]
    archive_sha256: str
    manifest_sha256: str
    components: tuple[dict[str, Any], ...]
    handle: BinaryIO

    def close(self) -> None:
        self.handle.close()

    def __enter__(self) -> "VerifiedRecoveryPoint":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


def validate_point_name(name: str) -> None:
    if not isinstance(name, str) or not POINT_NAME_RE.fullmatch(name):
        raise NvramRecoveryError("invalid_point_name", "Invalid NVRAM recovery point name.")


def _invalid(message: str) -> NvramRecoveryError:
    return NvramRecoveryError("invalid_archive", message)


def validate_manifest(manifest: Any, components: tuple[NativeComponent, ...]) -> None:
    if not isinstance(manifest, dict) or set(manifest) != MANIFEST_KEYS:
        raise _invalid("The recovery point has unknown manifest keys or is incomplete.")
    if manifest["version"] != 1 or manifest["kind"] != "nvram-recovery-point":
        raise _invalid("The recovery point schema is unsupported.")
    validate_point_name(manifest["name"])
    if not isinstance(manifest["node"], dict) or set(manifest["node"]) != NODE_KEYS:
        raise _invalid("The recovery point node identity is invalid.")
    if not isinstance(manifest["runtime"], dict) or set(manifest["runtime"]) != RUNTIME_KEYS:
        raise _invalid("The recovery point runtime identity is invalid.")
    if not isinstance(manifest["files"], list) or len(manifest["files"]) != len(components):
        raise _invalid("The recovery point component list is invalid.")
    seen: set[str] = set()
    for entry, native in zip(manifest["files"], components, strict=True):
        if not isinstance(entry, dict) or set(entry) != FILE_KEYS:
            raise _invalid("The recovery point component metadata is invalid.")
        expected = {
            "name": native.name,
            "member": f"files/{native.name}",
            "component": native.component,
            "bytes": len(native.data),
            "sha256": hashlib.sha256(native.data).hexdigest(),
        }
        if entry != expected or native.component in seen or not native.data:
            raise _invalid("The recovery point component digest, size, or name is invalid.")
        if len(native.data) > 32 * 1024 * 1024:
            raise _invalid("The recovery point component exceeds the size limit.")
        seen.add(native.component)
```

Call this runtime validator at the end of `validate_manifest`:

```python
def _validate_runtime(manifest: dict[str, Any]) -> None:
    node_type = manifest["node"]["type"]
    runtime = manifest["runtime"]
    files = manifest["files"]
    components = {item["component"] for item in files}
    if node_type in ("iol", "iou"):
        application_id = runtime["application_id"]
        if (
            type(application_id) is not int or not 1 <= application_id <= 99999
            or len(files) != 1 or components != {"nvram"}
            or files[0]["name"] != f"nvram_{application_id:05d}"
            or any(runtime[key] is not None for key in ("platform", "vm_name", "vm_id"))
        ):
            raise _invalid("The IOL recovery point runtime identity is invalid.")
        return
    if node_type != "dynamips":
        raise _invalid("The recovery point node type is unsupported.")
    platform = runtime["platform"]
    vm_name = runtime["vm_name"]
    vm_id = runtime["vm_id"]
    if (
        not isinstance(platform, str) or not re.fullmatch(r"[a-z0-9]+", platform)
        or not isinstance(vm_name, str)
        or not re.fullmatch(r"nv_[A-Za-z0-9][A-Za-z0-9_.-]*_n[0-9]+", vm_name)
        or (vm_id is not None and (type(vm_id) is not int or vm_id <= 0))
        or runtime["application_id"] is not None
        or not components <= {"rom", "nvram", "rommon_vars"}
        or not components & {"rom", "nvram"}
    ):
        raise _invalid("The Dynamips recovery point runtime identity is invalid.")
    owners = {vm_name}
    if vm_id is not None:
        owners.add(f"i{vm_id}")
    for entry in files:
        expected_names = {f"{platform}_{owner}_{entry['component']}" for owner in owners}
        if entry["name"] not in expected_names:
            raise _invalid("The Dynamips native component name is invalid.")
```

Add `_validate_runtime(manifest)` as the final statement of `validate_manifest`.

- [x] **Step 4: Run the tests to verify they pass**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_store.py
```

Expected: all Task 1 tests pass.

- [x] **Step 5: Commit**

```bash
git add backend/app/services/runtime/nvram_recovery.py backend/tests/test_nvram_recovery_store.py
git commit -m "feat: validate NVRAM recovery archives (#796)"
```

### Task 2: Atomic archive publication, verified reads, active pointer, and deletion

**Files:**
- Modify: `backend/app/services/runtime/nvram_recovery.py`
- Test: `backend/tests/test_nvram_recovery_store.py`

- [x] **Step 1: Write failing store lifecycle tests**

```python
import hashlib
import json
import os
import tarfile

from app.services.runtime.nvram_recovery import NvramRecoveryStore


def publish(store, name="20261224T120000Z-base.tar"):
    manifest = iol_manifest()
    manifest["name"] = name
    return store.publish(name, manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


def test_publish_read_activate_list_and_delete(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    assert store.selection() is None
    with store.read(published["name"]) as point:
        assert point.components[0]["sha256"] == published["files"][0]["sha256"]
        assert point.handle.read(1)
    active = store.activate(published["name"])
    assert active["active"] is True
    assert store.selection()["sha256"] == published["sha256"]
    assert store.list()[0]["active"] is True


def test_active_delete_is_refused_and_inactive_delete_works(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    first = publish(store)
    store.activate(first["name"])
    second = iol_manifest()
    second["name"] = "20261224T120100Z-next.tar"
    second["files"][0]["sha256"] = hashlib.sha256(b"next").hexdigest()
    store.publish(second["name"], second, (NativeComponent("nvram_00001", "nvram", b"next"),))
    with pytest.raises(NvramRecoveryError, match="active"):
        store.delete(first["name"])
    store.delete(second["name"])
    assert [item["name"] for item in store.list()] == [first["name"]]


def test_pointer_corruption_does_not_fallback(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    store.activate(published["name"])
    (tmp_path / "nvram-recovery" / "active.json").write_text("{}", encoding="utf-8")
    with pytest.raises(NvramRecoveryError):
        store.open_active()
```

- [x] **Step 2: Run the tests to verify they fail**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_store.py -k "publish or pointer"
```

Expected: failures because `NvramRecoveryStore` is not defined.

- [x] **Step 3: Implement bounded tar publication and pointer operations**

```python
class NvramRecoveryStoreWriter:
    def __init__(self, work_dir: Path) -> None:
        self.work_dir = work_dir
        self.root = work_dir / "nvram-recovery"
        self.points = self.root / "points"
        self.pointer = self.root / "active.json"

    def publish(self, name: str, manifest: dict[str, Any], components: tuple[NativeComponent, ...]) -> dict[str, Any]:
        validate_point_name(name)
        manifest = {**manifest, "name": name}
        validate_manifest(manifest, components)
        self.points.mkdir(parents=True, mode=0o700, exist_ok=True)
        target = self.points / name
        if target.exists() or target.is_symlink():
            raise NvramRecoveryError("point_exists", "The NVRAM recovery point already exists.", status=409)
        temporary = self.points / f".{name}.tmp"
        try:
            with temporary.open("xb") as raw:
                os.chmod(raw.fileno(), 0o600)
                with tarfile.open(fileobj=raw, mode="w:") as archive:
                    manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
                    _add_member(archive, "manifest.json", manifest_bytes)
                    for component in components:
                        _add_member(archive, f"files/{component.name}", component.data)
                raw.flush()
                os.fsync(raw.fileno())
            os.link(temporary, target)
            temporary.unlink()
            with self.read(name) as verified:
                return self.summary(verified)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    def activate(self, name: str) -> dict[str, Any]:
        with self.read(name) as point:
            payload = json.dumps({"version": 1, "name": name, "sha256": point.archive_sha256}, sort_keys=True).encode()
            _atomic_private_write(self.pointer, payload)
            return {**self.summary(point), "active": True}

    def delete(self, name: str) -> None:
        selection = self.selection()
        if selection and selection["name"] == name:
            raise NvramRecoveryError("active_point", "Select another recovery point before deleting this one.", status=409)
        with self.read(name):
            pass
        _unlink_regular_nofollow(self.points, name)
```

Add these helpers and store methods; use `io`, `json`, `os`, `stat`, and `tarfile` imports:

```python
def _add_member(archive: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o600
    info.mtime = 0
    archive.addfile(info, io.BytesIO(data))


def _atomic_private_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    temporary = path.parent / f".{path.name}.tmp"
    try:
        with temporary.open("xb") as handle:
            os.chmod(handle.fileno(), 0o600)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _unlink_regular_nofollow(directory: Path, name: str) -> None:
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.unlink(name, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)


def _read_pointer(path: Path) -> dict[str, Any] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > 4096:
        raise NvramRecoveryError("invalid_selection", "The active NVRAM recovery selection is invalid.")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or set(value) != {"version", "name", "sha256"} or value["version"] != 1:
        raise NvramRecoveryError("invalid_selection", "The active NVRAM recovery selection is invalid.")
    validate_point_name(value["name"])
    if not isinstance(value["sha256"], str) or not HEX_RE.fullmatch(value["sha256"]):
        raise NvramRecoveryError("invalid_selection", "The active NVRAM recovery selection is invalid.")
    return value


class NvramRecoveryStore(NvramRecoveryStoreWriter):
    def read(self, name: str) -> VerifiedRecoveryPoint:
        validate_point_name(name)
        path = self.points / name
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077 or not 0 < info.st_size <= 100 * 1024 * 1024:
            raise NvramRecoveryError("invalid_archive", "The NVRAM recovery archive is invalid.")
        handle = path.open("rb")
        try:
            raw = handle.read(100 * 1024 * 1024 + 1)
            archive_sha256 = hashlib.sha256(raw).hexdigest()
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
                members = archive.getmembers()
                if not 2 <= len(members) <= 4 or members[0].name != "manifest.json" or members[0].size > 64 * 1024:
                    raise NvramRecoveryError("invalid_archive", "The NVRAM recovery archive members are invalid.")
                if any(not member.isreg() for member in members):
                    raise NvramRecoveryError("invalid_archive", "The NVRAM recovery archive contains a non-regular member.")
                manifest_bytes = archive.extractfile(members[0]).read()
                manifest = json.loads(manifest_bytes.decode("utf-8"))
                components = []
                for member in members[1:]:
                    if member.size > 32 * 1024 * 1024:
                        raise NvramRecoveryError("invalid_archive", "The NVRAM recovery component is too large.")
                    data = archive.extractfile(member).read()
                    components.append(NativeComponent(member.name.removeprefix("files/"), "", data))
                entries = manifest.get("files") if isinstance(manifest, dict) else None
                if not isinstance(entries, list) or len(entries) != len(components):
                    raise NvramRecoveryError("invalid_archive", "The NVRAM recovery component list is invalid.")
                components = tuple(
                    NativeComponent(native.name, entries[index].get("component"), native.data)
                    for index, native in enumerate(components)
                )
                validate_manifest(manifest, components)
                if [member.name for member in members[1:]] != [entry["member"] for entry in entries]:
                    raise NvramRecoveryError("invalid_archive", "The NVRAM recovery member order is invalid.")
            handle.seek(0)
            return VerifiedRecoveryPoint(
                name, path, manifest, archive_sha256, hashlib.sha256(manifest_bytes).hexdigest(),
                tuple(manifest["files"]), handle,
            )
        except Exception:
            handle.close()
            raise

    def open_active(self) -> VerifiedRecoveryPoint | None:
        pointer = _read_pointer(self.pointer)
        if pointer is None:
            return None
        point = self.read(pointer["name"])
        if point.archive_sha256 != pointer["sha256"]:
            point.close()
            raise NvramRecoveryError("invalid_selection", "The active NVRAM recovery archive digest does not match.")
        return point

    def selection(self) -> dict[str, Any] | None:
        point = self.open_active()
        if point is None:
            return None
        with point:
            return {**self.summary(point), "active": True}

    def summary(self, point: VerifiedRecoveryPoint) -> dict[str, Any]:
        return {
            "name": point.name, "label": point.manifest["label"], "captured_at": point.manifest["captured_at"],
            "bytes": point.path.stat().st_size, "sha256": point.archive_sha256,
            "manifest_sha256": point.manifest_sha256, "files": list(point.components),
            "legacy_source": point.manifest["legacy_source"], "legacy": False, "valid": True, "active": False,
        }

    def list(self) -> list[dict[str, Any]]:
        if not self.points.exists():
            return []
        selected = self.selection()
        active_name = selected["name"] if selected else None
        summaries = []
        for path in sorted(self.points.iterdir(), reverse=True):
            if path.name.startswith(".") or not POINT_NAME_RE.fullmatch(path.name):
                continue
            try:
                with self.read(path.name) as point:
                    summaries.append({**self.summary(point), "active": path.name == active_name})
            except (OSError, ValueError, tarfile.TarError, NvramRecoveryError) as exc:
                summaries.append({"name": path.name, "valid": False, "active": False, "error": str(exc)})
        return summaries
```

Wrap JSON, Unicode, tar, and OS failures in `NvramRecoveryError("invalid_archive", …)` without including payload. Use descriptor-relative no-follow opens in the final implementation wherever this illustrative `Path.open/lstat` sequence could race with replacement.

- [x] **Step 4: Run store and regression tests**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_store.py tests/test_iol_launcher.py tests/test_dynamips_saved_snapshot.py
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add backend/app/services/runtime/nvram_recovery.py backend/tests/test_nvram_recovery_store.py
git commit -m "feat: store versioned NVRAM recovery points (#796)"
```

### Task 3: IOL native and legacy adapter

**Files:**
- Create: `backend/app/services/runtime/iol_nvram_adapter.py`
- Test: `backend/tests/test_nvram_recovery_runtime.py`

- [x] **Step 1: Write failing native/legacy IOL adapter tests**

```python
import io
import tarfile

from app.services.runtime.iol import IolLauncher, IolSource
from app.services.runtime.iol_nvram_adapter import IolNvramAdapter


def test_iol_adapter_reads_native_and_legacy_without_writing_source(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"config-a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    native = adapter.capture()
    assert native.runtime["application_id"] == 1
    assert native.components[0].data == b"config-a"
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    legacy = adapter.legacy()
    assert legacy is not None
    assert legacy.components[0].data == b"config-a"
    assert (tmp_path / "nvram_00001").read_bytes() == b"config-a"


def test_iol_adapter_exports_legacy_archive(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"config-a")
    native = IolNvramAdapter(tmp_path, IolSource(application_id=1)).capture()
    handle = IolNvramAdapter.native_archive(native)
    with handle, tarfile.open(fileobj=handle, mode="r:") as archive:
        assert archive.getnames() == ["nvram_00001"]
        assert archive.extractfile("nvram_00001").read() == b"config-a"
```

- [x] **Step 2: Run the tests to verify they fail**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_runtime.py -k iol_adapter
```

Expected: collection fails because the adapter module does not exist.

- [x] **Step 3: Implement the IOL adapter**

```python
from __future__ import annotations

import hashlib
import io
import os
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from app.services.runtime.iol import IolError, IolLauncher, IolSource
from app.services.runtime.nvram_recovery import NativeComponent, NativeCapture, NvramRecoveryError


class IolNvramAdapter:
    legacy_name = "iol-snapshot.tar"

    def __init__(self, work_dir: Path, source: IolSource) -> None:
        self.work_dir = work_dir
        self.source = source

    def capture(self) -> NativeCapture:
        native = IolLauncher._open_native_file(
            IolLauncher.source_directory(self.work_dir, self.source), nonempty=True
        )
        if native is None:
            raise NvramRecoveryError("nvram_missing", "No canonical native IOL NVRAM file is available to capture.")
        handle, path, application_id = native
        with handle:
            if self.source.application_id not in (None, application_id):
                raise NvramRecoveryError("source_mismatch", "The native NVRAM application ID does not match the last launch.")
            data = handle.read(32 * 1024 * 1024 + 1)
        return NativeCapture(
            runtime={"platform": None, "application_id": application_id, "vm_name": None, "vm_id": None},
            components=(NativeComponent(path.name, "nvram", data),),
        )

    def current(self) -> NativeCapture | None:
        try:
            return self.capture()
        except NvramRecoveryError as exc:
            if exc.code == "nvram_missing":
                return None
            raise

    def legacy(self) -> NativeCapture | None:
        try:
            handle, application_id = IolLauncher.open_snapshot(self.work_dir)
        except IolError:
            return None
        with handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
            handle.seek(0)
            with tarfile.open(fileobj=handle, mode="r:") as archive:
                member = archive.getmembers()[0]
                data = archive.extractfile(member).read()
        stat_result = (self.work_dir / self.legacy_name).stat()
        return NativeCapture(
            runtime={"platform": None, "application_id": application_id, "vm_name": None, "vm_id": None},
            components=(NativeComponent(member.name, "nvram", data),),
            captured_at=datetime.fromtimestamp(stat_result.st_mtime, UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
            archive_name=self.legacy_name,
            archive_sha256=digest,
            archive_bytes=stat_result.st_size,
        )

    @staticmethod
    def native_archive(capture: NativeCapture) -> BinaryIO:
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:") as archive:
            for component in capture.components:
                info = tarfile.TarInfo(component.name)
                info.size = len(component.data)
                info.mode = 0o600
                info.mtime = 0
                archive.addfile(info, io.BytesIO(component.data))
        output.seek(0)
        return output
```

Add this model to `nvram_recovery.py` and use it in both adapters:

```python
@dataclass(frozen=True)
class NativeCapture:
    runtime: dict[str, Any]
    components: tuple[NativeComponent, ...]
    captured_at: str | None = None
    archive_name: str | None = None
    archive_sha256: str | None = None
    archive_bytes: int | None = None
```

In `IolNvramAdapter.capture`, compare `os.fstat(handle.fileno()).st_size` before and after the bounded read, reject more than 32 MiB, and raise `source_changed` if either size or application ID changed.

- [x] **Step 4: Run IOL adapter and existing IOL tests**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_runtime.py tests/test_iol_launcher.py tests/test_iol_saved_snapshot.py
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add backend/app/services/runtime/nvram_recovery.py backend/app/services/runtime/iol_nvram_adapter.py backend/tests/test_nvram_recovery_runtime.py
git commit -m "feat: adapt IOL NVRAM recovery state (#796)"
```

### Task 4: Dynamips native and legacy adapter

**Files:**
- Create: `backend/app/services/runtime/dynamips_nvram_adapter.py`
- Modify: `backend/app/services/runtime/dynamips_snapshot.py`
- Test: `backend/tests/test_nvram_recovery_runtime.py`

- [x] **Step 1: Write failing Dynamips adapter tests**

```python
from app.services.runtime.dynamips_nvram_adapter import DynamipsNvramAdapter
from app.services.runtime.dynamips_snapshot import DynamipsSnapshotStore, DynamipsSource


def test_dynamips_adapter_reads_components_and_legacy(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    (vm_root / f"c3725_{vm_name}_rommon_vars").write_bytes(b"vars-a")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    native = adapter.capture()
    assert [item.component for item in native.components] == ["rom", "rommon_vars"]
    DynamipsSnapshotStore.capture(tmp_path, vm_root=vm_root, platform="c3725", vm_name=vm_name)
    legacy = adapter.legacy()
    assert legacy is not None
    assert [(item.component, item.data) for item in legacy.components] == [("rom", b"rom-a"), ("rommon_vars", b"vars-a")]


def test_dynamips_legacy_export_retains_platform_manifest(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    capture = DynamipsNvramAdapter(tmp_path, vm_root, source).capture()
    with DynamipsNvramAdapter.native_archive(capture) as handle:
        assert handle.read(1)
```

- [x] **Step 2: Run the tests to verify they fail**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_runtime.py -k dynamips_adapter
```

Expected: collection fails because the Dynamips adapter does not exist.

- [x] **Step 3: Extract native component reads and implement the adapter**

Add a `DynamipsSnapshotStore.read_components(source_dir, platform, vm_name, vm_id)` classmethod that performs the existing no-follow bounded native reads and returns `tuple[NativeComponent, ...]`. Refactor `DynamipsSnapshotStore.capture` to call it so legacy capture behavior stays identical.

```python
class DynamipsNvramAdapter:
    legacy_name = "dynamips-snapshot.tar"

    def __init__(self, work_dir: Path, vm_root: Path, source: DynamipsSource) -> None:
        self.work_dir = work_dir
        self.vm_root = vm_root
        self.source = source

    def capture(self) -> NativeCapture:
        source_dir = DynamipsSnapshotStore.source_directory(self.work_dir, self.source, vm_root=self.vm_root)
        components = DynamipsSnapshotStore.read_components(
            source_dir, self.source.platform, self.source.vm_name, self.source.vm_id
        )
        return NativeCapture(runtime={
            "platform": self.source.platform,
            "application_id": None,
            "vm_name": self.source.vm_name,
            "vm_id": self.source.vm_id,
        }, components=components)

    def current(self) -> NativeCapture | None:
        try:
            return self.capture()
        except DynamipsSnapshotError as exc:
            if "no Dynamips NVRAM state" in str(exc):
                return None
            raise

    def legacy(self) -> NativeCapture | None:
        path = self.work_dir / self.legacy_name
        if not path.exists():
            return None
        handle, archive, specs, manifest = DynamipsSnapshotStore._open_archive(self.work_dir)
        with handle, archive:
            components = tuple(
                NativeComponent(Path(spec.member_name).name, spec.suffix, archive.extractfile(spec.member_name).read())
                for spec in specs
            )
        raw = path.read_bytes()
        return NativeCapture(
            runtime={"platform": manifest["platform"], "application_id": None,
                     "vm_name": manifest["vm_name"], "vm_id": self.source.vm_id},
            components=components,
            captured_at=manifest["captured_at"],
            archive_name=self.legacy_name,
            archive_sha256=hashlib.sha256(raw).hexdigest(),
            archive_bytes=len(raw),
        )
```

```python
@staticmethod
def native_archive(capture: NativeCapture) -> BinaryIO:
    output = io.BytesIO()
    captured_at = capture.captured_at or datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    files = [{
        "name": item.name,
        "member": f"files/{item.name}",
        "role": "rommon-vars" if item.component == "rommon_vars" else "nvram",
        "bytes": len(item.data),
        "sha256": hashlib.sha256(item.data).hexdigest(),
    } for item in capture.components]
    manifest = {
        "version": 1, "kind": "dynamips-nvram-snapshot",
        "platform": capture.runtime["platform"], "vm_name": capture.runtime["vm_name"],
        "captured_at": captured_at, "files": files,
    }
    with tarfile.open(fileobj=output, mode="w:") as archive:
        _add_member(archive, "manifest.json", json.dumps(manifest, indent=2, sort_keys=True).encode())
        for entry, component in zip(files, capture.components, strict=True):
            _add_member(archive, entry["member"], component.data)
    output.seek(0)
    return output
```

Use the shared `_add_member` from `nvram_recovery.py` so legacy members retain zero mtimes and mode `0600`.

- [x] **Step 4: Run Dynamips adapter and regression tests**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_runtime.py tests/test_dynamips_saved_snapshot.py tests/test_dynamips_wipe_cleanup.py
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add backend/app/services/runtime/dynamips_nvram_adapter.py backend/app/services/runtime/dynamips_snapshot.py backend/app/services/runtime/nvram_recovery.py backend/tests/test_nvram_recovery_runtime.py
git commit -m "feat: adapt Dynamips NVRAM recovery state (#796)"
```

### Task 5: Engine capture, lazy legacy import, list, download, and delete

**Files:**
- Create: `backend/app/services/node_nvram_recovery.py`
- Test: `backend/tests/test_nvram_recovery_runtime.py`

- [x] **Step 1: Write failing engine history tests**

```python
from app.services.node_nvram_recovery import NvramRecoveryEngine


def engine_for(tmp_path, adapter, node_type="iol"):
    node = {"id": 1, "name": "R1", "type": node_type, "template": "router", "image": "router.bin"}
    return NvramRecoveryEngine(tmp_path, "lab-a", node, adapter)


def test_capture_imports_legacy_and_selects_new_point(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    (tmp_path / "nvram_00001").write_bytes(b"b")
    engine = engine_for(tmp_path, adapter)
    captured = engine.capture("after change")
    history = engine.list()
    assert captured["active"] is True
    assert len(history) == 2
    assert sum(bool(item["legacy_source"]) for item in history) == 1
    assert (tmp_path / "iol-snapshot.tar").exists()


def test_legacy_list_is_read_only_and_legacy_restore_is_idempotent(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    before = (tmp_path / "iol-snapshot.tar").read_bytes()
    engine = engine_for(tmp_path, adapter)
    listed = engine.list()
    assert listed[0]["name"] == "iol-snapshot.tar"
    assert listed[0]["active"] is True
    assert not (tmp_path / "nvram-recovery").exists()
    review = engine.review("iol-snapshot.tar")
    result = engine.restore("iol-snapshot.tar", review["review_digest"])
    assert result["outcome"] == "already_selected"
    assert (tmp_path / "iol-snapshot.tar").read_bytes() == before
```

- [x] **Step 2: Run the tests to verify they fail**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_runtime.py -k "capture_imports or legacy_list"
```

Expected: collection fails because the engine does not exist.

- [x] **Step 3: Implement the engine and adapter protocol**

```python
class NvramAdapter(Protocol):
    legacy_name: str
    def capture(self) -> NativeCapture: ...
    def current(self) -> NativeCapture | None: ...
    def legacy(self) -> NativeCapture | None: ...
    @staticmethod
    def native_archive(capture: NativeCapture) -> BinaryIO: ...


class NvramRecoveryCaptureEngine:
    def __init__(self, work_dir: Path, lab_id: str, node: dict[str, Any], adapter: NvramAdapter) -> None:
        self.store = NvramRecoveryStore(work_dir)
        self.lab_id = lab_id
        self.node = node
        self.adapter = adapter

    def manifest(self, name: str, capture: NativeCapture, label: str | None, legacy: bool) -> dict[str, Any]:
        return {
            "version": 1, "kind": "nvram-recovery-point", "name": name, "label": label,
            "captured_at": capture.captured_at or datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "legacy_source": legacy, "lab_id": self.lab_id,
            "node": {key: self.node.get(key) for key in ("id", "name", "type", "template", "image")},
            "runtime": capture.runtime,
            "files": [component_metadata(item) for item in capture.components],
        }

    def capture(self, label: str | None = None) -> dict[str, Any]:
        label = validate_label(label)
        if len(self.list()) >= 64:
            raise NvramRecoveryError("point_limit", "Delete an inactive recovery point before capturing another.", status=409)
        selection = self.store.selection()
        legacy = self.adapter.legacy() if selection is None else None
        if legacy is not None and not self.store.list():
            legacy_name = unique_point_name(self.store, "legacy")
            self.store.publish(legacy_name, self.manifest(legacy_name, legacy, "Legacy snapshot", True), legacy.components)
        native = self.adapter.capture()
        name = unique_point_name(self.store, slugify(label))
        summary = self.store.publish(name, self.manifest(name, native, label, False), native.components)
        return self.store.activate(summary["name"])
```

Add these helpers and methods to the engine module:

```python
def component_metadata(component: NativeComponent) -> dict[str, Any]:
    return {
        "name": component.name, "member": f"files/{component.name}", "component": component.component,
        "bytes": len(component.data), "sha256": hashlib.sha256(component.data).hexdigest(),
    }


def validate_label(label: str | None) -> str | None:
    if label is None:
        return None
    label = label.strip()
    if not 1 <= len(label) <= 64 or not re.fullmatch(r"[A-Za-z0-9 ._-]+", label):
        raise NvramRecoveryError("invalid_label", "Use 1–64 letters, digits, spaces, dots, underscores, or hyphens.")
    return label


def slugify(label: str | None) -> str:
    if label is None:
        return ""
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", label.lower())).strip("-")[:32]


def unique_point_name(store: NvramRecoveryStore, slug: str) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    base = f"{stamp}-{slug}" if slug else stamp
    existing = {item["name"] for item in store.list()}
    for index in range(1, 1000):
        name = f"{base}.tar" if index == 1 else f"{base}-{index}.tar"
        if name not in existing:
            return name
    raise NvramRecoveryError("point_limit", "Could not allocate a recovery point name.", status=409)


class NvramRecoveryEngine(NvramRecoveryCaptureEngine):
    def _legacy_summary(self, capture: NativeCapture) -> dict[str, Any]:
        return {
            "name": capture.archive_name, "label": "Legacy snapshot", "captured_at": capture.captured_at,
            "bytes": capture.archive_bytes, "sha256": capture.archive_sha256,
            "manifest_sha256": capture.archive_sha256, "files": [component_metadata(item) for item in capture.components],
            "legacy_source": True, "legacy": True, "valid": True, "active": True,
            "native_capture": capture,
        }

    def list(self) -> list[dict[str, Any]]:
        points = self.store.list()
        if self.store.selection() is None:
            legacy = self.adapter.legacy()
            if legacy is not None:
                points.append(self._legacy_summary(legacy))
        return [{key: value for key, value in item.items() if key != "native_capture"} for item in points]

    def _read_any(self, name: str) -> tuple[dict[str, Any], NativeCapture | None]:
        if name == self.adapter.legacy_name and self.store.selection() is None:
            legacy = self.adapter.legacy()
            if legacy is not None:
                summary = self._legacy_summary(legacy)
                return {key: value for key, value in summary.items() if key != "native_capture"}, legacy
        with self.store.read(name) as point:
            summary = self.store.summary(point)
            capture = NativeCapture(
                runtime=point.manifest["runtime"],
                components=tuple(NativeComponent(item["name"], item["component"], b"") for item in point.components),
            )
            return summary, capture

    def open(self, name: str) -> BinaryIO:
        return self.store.read(name)

    def open_legacy_active(self) -> BinaryIO:
        selected = self.store.open_active()
        if selected is not None:
            with selected:
                components = []
                with tarfile.open(fileobj=selected.handle, mode="r:") as archive:
                    for entry in selected.components:
                        components.append(NativeComponent(
                            entry["name"], entry["component"], archive.extractfile(entry["member"]).read()
                        ))
                capture = NativeCapture(runtime=selected.manifest["runtime"], components=tuple(components))
                return self.adapter.native_archive(capture)
        legacy = self.adapter.legacy()
        if legacy is None:
            raise NvramRecoveryError("point_not_found", "No active NVRAM recovery point is available.", status=404)
        return self.adapter.native_archive(legacy)

    def delete(self, name: str) -> None:
        if name == self.adapter.legacy_name and self.store.selection() is None and self.adapter.legacy() is not None:
            raise NvramRecoveryError("active_point", "The active legacy recovery point can only be removed by purge.", status=409)
        self.store.delete(name)
```

`_read_any` supplies component data only for legacy/native export; comparison and review must use the returned metadata, not the empty byte strings in its versioned `NativeCapture`.

- [x] **Step 4: Run engine and runtime regression tests**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_store.py tests/test_nvram_recovery_runtime.py tests/test_iol_saved_snapshot.py tests/test_dynamips_saved_snapshot.py
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add backend/app/services/node_nvram_recovery.py backend/tests/test_nvram_recovery_runtime.py
git commit -m "feat: capture NVRAM recovery history (#796)"
```

### Task 6: Metadata comparison and digest-bound reviewed selection

**Files:**
- Modify: `backend/app/services/node_nvram_recovery.py`
- Test: `backend/tests/test_nvram_recovery_runtime.py`

- [x] **Step 1: Write failing comparison and review tests**

```python
import hmac
import pytest

from app.services.node_nvram_recovery import compare_component_sets, review_digest


def test_comparison_is_component_hash_only():
    left = ({"component": "nvram", "bytes": 1, "sha256": "a" * 64},)
    right = (
        {"component": "nvram", "bytes": 1, "sha256": "b" * 64},
        {"component": "rommon_vars", "bytes": 2, "sha256": "c" * 64},
    )
    result = compare_component_sets(left, right)
    assert [(item["component"], item["status"]) for item in result] == [
        ("nvram", "changed"), ("rommon_vars", "added"),
    ]


def test_restore_rejects_stale_current_state(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    point = engine.capture("a")
    (tmp_path / "nvram_00001").write_bytes(b"b")
    review = engine.review(point["name"])
    (tmp_path / "nvram_00001").write_bytes(b"c")
    with pytest.raises(NvramRecoveryError, match="stale"):
        engine.restore(point["name"], review["review_digest"])
    assert engine.store.selection()["name"] == point["name"]


def test_review_digest_is_constant_time_compared_and_stable():
    projection = {"node_id": 1, "archive": "a" * 64, "components": []}
    assert hmac.compare_digest(review_digest(projection), review_digest(dict(projection)))
```

- [x] **Step 2: Run the tests to verify they fail**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_runtime.py -k "comparison or stale or digest"
```

Expected: failures because comparison and review helpers are not defined.

- [x] **Step 3: Implement comparison, review projection, and restore**

```python
def compare_component_sets(left: Sequence[dict[str, Any]], right: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    left_by_key = {item["component"]: item for item in left}
    right_by_key = {item["component"]: item for item in right}
    results = []
    for key in sorted(set(left_by_key) | set(right_by_key)):
        old = left_by_key.get(key)
        new = right_by_key.get(key)
        status = "added" if old is None else "removed" if new is None else (
            "unchanged" if old["sha256"] == new["sha256"] else "changed"
        )
        results.append({"component": key, "status": status, "left": old, "right": new})
    return results


def review_digest(projection: dict[str, Any]) -> str:
    canonical = json.dumps(projection, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(canonical).hexdigest()
```

Add these methods to `NvramRecoveryEngine`:

```python
def compare(self, left_name: str, right_name: str) -> dict[str, Any]:
    left, _ = self._read_any(left_name)
    right, _ = self._read_any(right_name)
    return {
        "left": {key: left[key] for key in ("name", "sha256", "manifest_sha256")},
        "right": {key: right[key] for key in ("name", "sha256", "manifest_sha256")},
        "components": compare_component_sets(left["files"], right["files"]),
    }


def review(self, name: str, acknowledge_mismatch: bool = False) -> dict[str, Any]:
    selected, _ = self._read_any(name)
    if selected["legacy"]:
        legacy = self.adapter.legacy()
        source_manifest = {"node": self.node, "runtime": legacy.runtime}
    else:
        with self.store.read(name) as point:
            source_manifest = point.manifest
    active = self.store.selection()
    if active is None:
        legacy = self.adapter.legacy()
        if legacy is not None:
            legacy_summary = self._legacy_summary(legacy)
            active = {key: value for key, value in legacy_summary.items() if key != "native_capture"}
    current = self.adapter.current()
    current_files = [component_metadata(item) for item in current.components] if current else []
    selected_by_key = {item["component"]: item for item in selected["files"]}
    current_by_key = {item["component"]: item for item in current_files}
    components = []
    for key in sorted(set(selected_by_key) | set(current_by_key)):
        old = current_by_key.get(key)
        new = selected_by_key.get(key)
        action = "create" if old is None else "unchanged" if new is not None and old["sha256"] == new["sha256"] else "replace"
        components.append({"component": key, "action": action, "omitted": new is None,
                           "current": old, "archive": new})
    mismatches = []
    for field in ("template", "image"):
        if source_manifest["node"].get(field) != self.node.get(field):
            mismatches.append(field)
    source_family = "iol" if source_manifest["node"]["type"] in ("iol", "iou") else "dynamips"
    current_family = "iol" if self.node["type"] in ("iol", "iou") else "dynamips"
    if source_family != current_family:
        raise NvramRecoveryError("incompatible_runtime", "The recovery point belongs to another runtime family.", status=422)
    expected_platform = getattr(self.adapter, "platform", source_manifest["runtime"]["platform"])
    if self.node["type"] == "dynamips" and source_manifest["runtime"]["platform"] != expected_platform:
        raise NvramRecoveryError("incompatible_platform", "The Dynamips recovery point platform is incompatible.", status=422)
    projection = {
        "lab_id": self.lab_id, "node": self.node, "selected": selected,
        "active": active, "current_files": current_files, "components": components,
        "mismatches": sorted(mismatches), "acknowledged": acknowledge_mismatch,
        "next_boot": "Saved", "downtime": "Selection is immediate; the next explicit Saved start materializes it.",
    }
    return {**projection, "acknowledge_required": bool(mismatches) and not acknowledge_mismatch,
            "review_digest": review_digest(projection)}


def restore(self, name: str, digest: str, acknowledge_mismatch: bool = False) -> dict[str, Any]:
    review = self.review(name, acknowledge_mismatch)
    if review["acknowledge_required"]:
        raise NvramRecoveryError("mismatch_ack_required", "Acknowledge the template or image mismatch.", status=409)
    if not hmac.compare_digest(review["review_digest"], digest):
        raise NvramRecoveryError("stale_review", "The NVRAM recovery review is stale.", status=409)
    if review["selected"]["legacy"]:
        return {"outcome": "already_selected", "active": review["selected"], "next_boot": "Saved"}
    if review["active"] and review["active"].get("sha256") == review["selected"]["sha256"]:
        return {"outcome": "already_selected", "active": review["active"], "next_boot": "Saved"}
    active = self.store.activate(name)
    return {"outcome": "selected", "active": active, "next_boot": "Saved"}
```

Set `self.platform = source.platform` in `DynamipsNvramAdapter.__init__` and `self.platform = None` in `IolNvramAdapter.__init__`. Include active/current/archive hashes in the digest so any change makes apply stale.

- [x] **Step 4: Run comparison, review, and archive tests**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_store.py tests/test_nvram_recovery_runtime.py
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add backend/app/services/node_nvram_recovery.py backend/tests/test_nvram_recovery_runtime.py
git commit -m "feat: review and compare NVRAM recovery points (#796)"
```

### Task 7: IOL `Saved` boot resolves the verified active point

**Files:**
- Modify: `backend/app/services/runtime/iol.py`
- Test: `backend/tests/test_nvram_recovery_runtime.py`
- Regression: `backend/tests/test_iol_launcher.py`, `backend/tests/test_iol_saved_snapshot.py`

- [x] **Step 1: Write failing selected-boot and no-fallback tests**

```python
def test_iol_saved_start_materializes_selected_common_archive(saved_runtime, tmp_path):
    work_dir, source, node = saved_runtime
    (work_dir / "nvram_00001").write_bytes(b"config-a")
    adapter = IolNvramAdapter(work_dir, source)
    point = NvramRecoveryEngine(work_dir, "lab-a", node, adapter).capture("a")
    saved = IolLauncher._read_saved_snapshot(work_dir, set())
    assert saved.nvram == b"config-a"
    materialized = IolLauncher._materialize_saved_work(work_dir, saved)
    assert (materialized / "nvram_00001").read_bytes() == b"config-a"


def test_iol_invalid_active_pointer_never_uses_legacy(saved_runtime):
    work_dir, source, node = saved_runtime
    IolLauncher.capture_snapshot(work_dir, source)
    store = NvramRecoveryStore(work_dir)
    store.root.mkdir(parents=True)
    store.pointer.write_text("{}", encoding="utf-8")
    with pytest.raises(IolError, match="Saved mode"):
        IolLauncher._read_saved_snapshot(work_dir, set())
```

- [x] **Step 2: Run the tests to verify they fail**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_runtime.py -k "saved_start_materializes or invalid_active"
```

Expected: `_SavedSnapshot` has no verified `nvram` payload and the invalid pointer falls back or fails differently.

- [x] **Step 3: Implement common active selection before legacy fallback**

Extend `_SavedSnapshot` with `nvram: bytes | None = None`. In `_read_saved_snapshot`, call `NvramRecoveryStore.open_active()` first. If a point exists, validate its IOL runtime/application-id rules, read the sole verified component into `nvram`, close the archive, retain the existing active-id conflict check, and return the immutable payload. If no pointer exists, use the current legacy reader unchanged.

```python
if saved.nvram is not None:
    with native_path.open("xb") as handle:
        handle.write(saved.nvram)
        os.chmod(handle.fileno(), 0o600)
    return saved_work
```

Keep the existing legacy extraction branch for `nvram is None`. Convert store validation failures to the existing user-facing Saved error without invoking legacy fallback when a pointer exists.

- [x] **Step 4: Run IOL selected-boot and legacy regressions**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_runtime.py tests/test_iol_launcher.py tests/test_iol_saved_snapshot.py
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add backend/app/services/runtime/iol.py backend/tests/test_nvram_recovery_runtime.py
git commit -m "feat: boot IOL from selected NVRAM recovery (#796)"
```

### Task 8: Dynamips `Saved` boot resolves the verified active point

**Files:**
- Modify: `backend/app/services/runtime/dynamips_snapshot.py`
- Test: `backend/tests/test_nvram_recovery_runtime.py`
- Regression: `backend/tests/test_dynamips_saved_snapshot.py`

- [x] **Step 1: Write failing Dynamips selected-boot tests**

```python
def test_dynamips_materialize_uses_selected_components_under_current_vm_name(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    old_name = "nv_oldlab_n1"
    (vm_root / f"c3725_{old_name}_rom").write_bytes(b"rom-a")
    source = DynamipsSource(platform="c3725", vm_name=old_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    node = {"id": 1, "name": "R1", "type": "dynamips", "template": "c3725", "image": "c3725.bin"}
    NvramRecoveryEngine(tmp_path, "lab-a", node, adapter).capture("a")
    saved = DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name="nv_newlab_n1")
    assert (saved / "c3725_nv_newlab_n1_rom").read_bytes() == b"rom-a"


def test_dynamips_selected_platform_mismatch_is_refused(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    manifest = {
        "version": 1, "kind": "nvram-recovery-point", "name": "20261224T120000Z-base.tar",
        "label": None, "captured_at": "2026-12-24T12:00:00Z", "legacy_source": False, "lab_id": "lab-a",
        "node": {"id": 1, "name": "R1", "type": "dynamips", "template": "c7200", "image": "c7200.bin"},
        "runtime": {"platform": "c7200", "application_id": None, "vm_name": "nv_lab_n1", "vm_id": None},
        "files": [{"name": "c7200_nv_lab_n1_nvram", "member": "files/c7200_nv_lab_n1_nvram", "component": "nvram", "bytes": 4, "sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"}],
    }
    store.publish(manifest["name"], manifest, (NativeComponent("c7200_nv_lab_n1_nvram", "nvram", b"test"),))
    store.activate(manifest["name"])
    with pytest.raises(DynamipsSnapshotError, match="c7200"):
        DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name="nv_lab_n1")
```

- [x] **Step 2: Run the tests to verify they fail**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_runtime.py -k "dynamips_materialize or selected_platform"
```

Expected: common active points are ignored and legacy no-snapshot errors are returned.

- [x] **Step 3: Implement verified Dynamips materialization**

At the start of `DynamipsSnapshotStore.materialize`, open the common active point. If present, enforce manifest platform equality, read each verified member into bounded immutable byte strings, close the archive, create the fresh private workspace, and write each as `<current-platform>_<current-vm-name>_<component>` with exclusive mode and `0600`. If no pointer exists, execute the existing legacy path unchanged. Invalid pointers/archives raise Saved errors without fallback.

```python
for component in components:
    target = saved_work / f"{platform}_{vm_name}_{component.component}"
    with target.open("xb") as output:
        output.write(component.data)
        os.chmod(output.fileno(), 0o600)
```

Retain cleanup of partially created workspaces on every failure.

- [x] **Step 4: Run Dynamips selected-boot and legacy regressions**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_runtime.py tests/test_dynamips_saved_snapshot.py tests/test_dynamips_wipe_cleanup.py
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add backend/app/services/runtime/dynamips_snapshot.py backend/tests/test_nvram_recovery_runtime.py
git commit -m "feat: boot Dynamips from selected NVRAM recovery (#796)"
```

### Task 9: Local NodeRuntimeService orchestration and legacy aliases

**Files:**
- Modify: `backend/app/services/node_runtime_service.py`
- Test: `backend/tests/test_nvram_recovery_runtime.py`
- Regression: `backend/tests/test_iol_saved_snapshot.py`, `backend/tests/test_dynamips_saved_snapshot.py`

- [x] **Step 1: Write failing service tests**

```python
def test_local_service_capture_list_open_compare_review_and_restore(saved_runtime):
    service, lab_data, node_id = saved_runtime
    first = service.capture_nvram_recovery_point(lab_data, node_id, "a")
    second = service.capture_nvram_recovery_point(lab_data, node_id, "b")
    assert service.list_nvram_recovery_points(lab_data, node_id)[0]["name"] == second["name"]
    comparison = service.compare_nvram_recovery_points(lab_data, node_id, first["name"], second["name"])
    assert comparison["components"][0]["status"] == "changed"
    review = service.review_nvram_recovery_restore(lab_data, node_id, first["name"])
    restored = service.restore_nvram_recovery_point(
        lab_data, node_id, first["name"], review["review_digest"]
    )
    assert restored["outcome"] == "selected"
    handle, filename = service.open_nvram_recovery_point(lab_data, node_id, first["name"])
    with handle:
        assert handle.read(1)
    assert filename.endswith(first["name"])


def test_running_restore_is_refused_before_pointer_mutation(saved_runtime, monkeypatch):
    service, lab_data, node_id = saved_runtime
    first = service.capture_nvram_recovery_point(lab_data, node_id, "a")
    second = service.capture_nvram_recovery_point(lab_data, node_id, "b")
    review = service.review_nvram_recovery_restore(lab_data, node_id, first["name"])
    monkeypatch.setattr(service, "_runtime_record", lambda *args, **kwargs: {
        "kind": "iol", "pid": 12345, "pid_create_time": 1.0,
    })
    monkeypatch.setattr(service, "_cleanup_process", lambda pid, created: object())
    with pytest.raises(NodeRuntimeError, match="stopped"):
        service.restore_nvram_recovery_point(lab_data, node_id, first["name"], review["review_digest"])
    assert service.list_nvram_recovery_points(lab_data, node_id)[0]["name"] == second["name"]
```

Use the existing fake runtime fixtures and monkeypatch only process liveness; no production test helper is needed.

- [x] **Step 2: Run the tests to verify they fail**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_runtime.py -k local_service
```

Expected: failures because the new service methods do not exist.

- [x] **Step 3: Implement thin local wrappers with existing source/liveness checks**

```python
def capture_nvram_recovery_point(
    self, lab_data: dict[str, Any], node_id: int, label: str | None = None
) -> dict[str, Any]:
    lab_id = self._lab_id(lab_data)
    with self._node_lifecycle_lock(lab_id, node_id):
        engine = self._local_nvram_engine(lab_data, node_id, require_stopped=True)
        return engine.capture(label)


def list_nvram_recovery_points(self, lab_data: dict[str, Any], node_id: int) -> list[dict[str, Any]]:
    lab_id = self._lab_id(lab_data)
    with self._node_lifecycle_lock(lab_id, node_id):
        return self._local_nvram_engine(lab_data, node_id).list()


def restore_nvram_recovery_point(
    self, lab_data: dict[str, Any], node_id: int, name: str, review_digest: str,
    acknowledge_mismatch: bool = False,
) -> dict[str, Any]:
    lab_id = self._lab_id(lab_data)
    with self._node_lifecycle_lock(lab_id, node_id):
        engine = self._local_nvram_engine(lab_data, node_id, require_stopped=True)
        return engine.restore(name, review_digest, acknowledge_mismatch)
```

```python
def _local_nvram_engine(
    self, lab_data: dict[str, Any], node_id: int, *, require_stopped: bool = False
) -> NvramRecoveryEngine:
    from app.services.node_nvram_recovery import NvramRecoveryEngine
    from app.services.runtime.iol import IolLauncher
    from app.services.runtime.iol_nvram_adapter import IolNvramAdapter

    lab_id = self._lab_id(lab_data)
    node = self._node_data(lab_data, node_id)
    work_dir = self._work_dir(lab_id, node_id)
    runtime = self._runtime_record(lab_id, node_id, include_stopped=True, require_valid=True)
    if runtime and runtime.get("lab_cleanup_pending"):
        raise NodeRuntimeError("Retry the pending lab deletion before changing recovery points.")
    if node.get("type") in ("iol", "iou"):
        if runtime and runtime.get("iol_start_incomplete"):
            raise NodeRuntimeError("Stop the node to confirm cleanup before changing recovery points.")
        if runtime and runtime.get("work_dir") is not None:
            source = self._reconcile_iol_runtime_source(work_dir, runtime)
        else:
            source = IolLauncher.read_source(work_dir)
        if require_stopped and runtime:
            self._ensure_iol_capture_stopped(runtime.get("pid"), runtime.get("pid_create_time"))
        if require_stopped:
            self._ensure_iol_capture_stopped(source.pid, source.pid_create_time)
        adapter = IolNvramAdapter(work_dir, source)
    elif node.get("type") == "dynamips":
        adapter = self._dynamips_recovery_adapter(lab_data, node_id, node, work_dir, runtime, require_stopped)
    else:
        raise NodeRuntimeError("NVRAM recovery points are available only for IOL/IOU or Dynamips nodes.")
    identity = {**node, "id": node_id}
    return NvramRecoveryEngine(work_dir, lab_id, identity, adapter)
```

Move the existing Dynamips source/anchor block from `capture_config_snapshot` into this helper and return the adapter after the same liveness/source reconciliation:

```python
def _dynamips_recovery_adapter(self, lab_data, node_id, node, work_dir, runtime, require_stopped):
    from app.services.runtime import dynamips as dynamips_mod
    from app.services.runtime.dynamips import DynamipsLauncher
    from app.services.runtime.dynamips_nvram_adapter import DynamipsNvramAdapter
    from app.services.runtime.dynamips_snapshot import DynamipsSnapshotStore, DynamipsSource

    lab_id = self._lab_id(lab_data)
    launcher = DynamipsLauncher.instance()
    source = DynamipsSnapshotStore.read_source(work_dir)
    anchor = runtime if runtime and runtime.get("vm_name") else self._dynamips_sidecar(
        lab_id, node_id, source.vm_name if source else None
    )
    if anchor and anchor.get("vm_name"):
        platform = str(anchor["platform"])
        vm_name = str(anchor["vm_name"])
        vm_id = int(anchor["vm_id"]) if anchor.get("vm_id") is not None else None
        workspace = str(anchor.get("workspace") or (source.workspace if source else "."))
        port = anchor.get("hypervisor_port")
        pid = anchor.get("hypervisor_pid")
        if require_stopped and port is not None and launcher.vm_running_state(vm_name, port, pid) is not False:
            raise NodeRuntimeError("The Dynamips node must be stopped before changing recovery points.")
    elif source is not None:
        platform, vm_name, vm_id = source.platform, source.vm_name, source.vm_id
        workspace = source.workspace
        if require_stopped and source.hypervisor_port is not None and launcher.vm_running_state(
            vm_name, source.hypervisor_port, source.hypervisor_pid
        ) is not False:
            raise NodeRuntimeError("The Dynamips node must be stopped before changing recovery points.")
    else:
        if require_stopped and runtime and launcher.quota_liveness(runtime) is not False:
            raise NodeRuntimeError("The Dynamips node must be stopped before changing recovery points.")
        platform = DynamipsLauncher._resolve_platform(self._dynamips_template_for_node(node))
        vm_name = DynamipsLauncher._vm_name(lab_id, node_id)
        vm_id = None
        workspace = "."
    reconciled = DynamipsSource(
        workspace=workspace, platform=platform, vm_name=vm_name, vm_id=vm_id,
        hypervisor_port=int(anchor.get("hypervisor_port")) if anchor and anchor.get("hypervisor_port") else source.hypervisor_port if source else None,
        hypervisor_pid=int(anchor.get("hypervisor_pid")) if anchor and anchor.get("hypervisor_pid") else source.hypervisor_pid if source else None,
    )
    if source != reconciled:
        DynamipsSnapshotStore.publish_source(work_dir, reconciled)
    return DynamipsNvramAdapter(work_dir, dynamips_mod._DYNAMIPS_VM_ROOT, reconciled)
```

Add the remaining wrappers with the same lock and local/cluster split:

```python
def compare_nvram_recovery_points(self, lab_data, node_id, left, right):
    with self._node_lifecycle_lock(self._lab_id(lab_data), node_id):
        return self._local_nvram_engine(lab_data, node_id).compare(left, right)


def review_nvram_recovery_restore(self, lab_data, node_id, name, acknowledge_mismatch=False):
    with self._node_lifecycle_lock(self._lab_id(lab_data), node_id):
        return self._local_nvram_engine(lab_data, node_id).review(name, acknowledge_mismatch)


def delete_nvram_recovery_point(self, lab_data, node_id, name):
    with self._node_lifecycle_lock(self._lab_id(lab_data), node_id):
        self._local_nvram_engine(lab_data, node_id).delete(name)


def open_nvram_recovery_point(self, lab_data, node_id, name):
    with self._node_lifecycle_lock(self._lab_id(lab_data), node_id):
        handle = self._local_nvram_engine(lab_data, node_id).open(name)
        return handle, f"node-{node_id}-nvram-recovery-{name}"
```

Replace `capture_iol_snapshot` and `capture_config_snapshot` with `return self.capture_nvram_recovery_point(lab_data, node_id)`. Make `open_iol_snapshot` and `open_config_snapshot` return `engine.open_legacy_active()` so legacy GET remains the native active-point contract. Keep the existing return filenames.

- [x] **Step 4: Run local runtime and legacy regression suites**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_store.py tests/test_nvram_recovery_runtime.py tests/test_iol_saved_snapshot.py tests/test_iol_launcher.py tests/test_dynamips_saved_snapshot.py tests/test_dynamips_wipe_cleanup.py
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add backend/app/services/node_runtime_service.py backend/tests/test_nvram_recovery_runtime.py
git commit -m "feat: orchestrate NVRAM recovery points (#796)"
```

### Task 10: HTTP routes, strict schemas, scopes, and metadata-only audit

**Files:**
- Create: `backend/app/schemas/nvram_recovery.py`
- Create: `backend/app/routers/lab_nvram_recovery.py`
- Modify: `backend/app/main.py`
- Modify: `backend/app/services/api_tokens.py`
- Modify: `backend/app/services/mcp_api_get.py`
- Modify: `backend/app/routers/labs.py`
- Test: `backend/tests/test_nvram_recovery_routes.py`
- Regression: `backend/tests/test_api_tokens.py`, `backend/tests/test_api_tokens_auth.py`, `backend/tests/test_mcp_api_get.py`

- [x] **Step 1: Write failing route and scope tests**

```python
def test_capture_list_compare_review_restore_delete_and_download(client, lab_file, monkeypatch):
    runtime = FakeNvramRuntime()
    monkeypatch.setattr("app.routers.lab_nvram_recovery.NodeRuntimeService", lambda: runtime)
    base = f"/api/labs/{lab_file.name}/nodes/1/nvram-recovery-points"
    assert client.post(base, json={"label": "base"}).status_code == 200
    assert client.get(base).json()["data"]["points"][0]["name"] == POINT_A
    assert client.post(f"{base}/compare", json={"left": POINT_A, "right": POINT_B}).status_code == 200
    review = client.post(f"{base}/{POINT_A}/restore-review", json={}).json()["data"]
    restored = client.post(f"{base}/{POINT_A}/restore", json={"review_digest": review["review_digest"]})
    assert restored.status_code == 200
    assert client.get(f"{base}/{POINT_B}").headers["content-type"] == "application/x-tar"
    assert client.delete(f"{base}/{POINT_B}").status_code == 200


def test_unknown_request_keys_and_traversal_are_refused(client, lab_file):
    base = f"/api/labs/{lab_file.name}/nodes/1/nvram-recovery-points"
    assert client.post(base, json={"label": "a", "payload": "x"}).status_code == 422
    assert client.get(f"{base}/..%2Fsecret").status_code in (400, 404)


def test_nvram_scopes_match_console_config(api_scope):
    assert api_scope("GET", "/api/labs/lab.unl/nodes/1/nvram-recovery-points") == "console:config"
    assert api_scope("POST", "/api/labs/lab.unl/nodes/1/nvram-recovery-points") == "console:config"
    assert api_scope("DELETE", f"/api/labs/lab.unl/nodes/1/nvram-recovery-points/{POINT_B}") == "console:config"
```

- [x] **Step 2: Run the tests to verify they fail**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_routes.py
```

Expected: new routes return 404 and schemas/modules do not exist.

- [x] **Step 3: Implement strict request models and routes**

```python
class NvramCaptureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str | None = Field(default=None, max_length=64)


class NvramCompareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    left: str = Field(min_length=1, max_length=128)
    right: str = Field(min_length=1, max_length=128)


class NvramRestoreReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    acknowledge_mismatch: bool = False


class NvramRestoreRequest(NvramRestoreReviewRequest):
    review_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
```

Create an `APIRouter(prefix="/api/labs", tags=["labs"])` and use the existing `LAB_ACCESS`, lab-path, mutation, cancellation, and JSON error helpers. Register compare before `/{point_name}`. Handlers call the Task 9 methods and return `{"code": 200, "status": "success", "data": ...}`. A session restore requires a non-null digest; a token restore with a null digest enters Task 12's approval flow. Map `NvramRecoveryError.status/code` without exposing internal paths. Streaming downloads open inside the ASGI response lifetime and send `application/x-tar`, attachment disposition, and private no-store cache headers.

Record `node.nvram_recovery_capture`, `node.nvram_recovery_delete`, and `node.nvram_recovery_restore` with existing node context plus archive name/digest and counts only. Include the router in `main.py`. Register GET/POST/DELETE route patterns and apply-restore under `console:config`; keep approval queue decision routes session-only. Add safe list/download GET support to `mcp_api_get.py`. Update legacy route responses with the new capture summary while preserving their status/message shape.

- [x] **Step 4: Run route, token, and MCP suites**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_routes.py tests/test_api_tokens.py tests/test_api_tokens_auth.py tests/test_mcp_api_get.py tests/test_iol_saved_snapshot.py tests/test_dynamips_saved_snapshot.py
```

Expected: all tests pass and route enumerations include exactly the new methods.

- [x] **Step 5: Commit**

```bash
git add backend/app/schemas/nvram_recovery.py backend/app/routers/lab_nvram_recovery.py backend/app/main.py backend/app/services/api_tokens.py backend/app/services/mcp_api_get.py backend/app/routers/labs.py backend/tests/test_nvram_recovery_routes.py backend/tests/test_api_tokens.py backend/tests/test_api_tokens_auth.py backend/tests/test_mcp_api_get.py
git commit -m "feat: expose NVRAM recovery point APIs (#796)"
```

### Task 11: Cluster execution and bounded remote download

**Files:**
- Modify: `backend/app/services/cluster/agent_app.py`
- Modify: `backend/app/services/cluster/agent_core.py`
- Modify: `backend/app/services/cluster/agent_client.py`
- Modify: `backend/app/services/cluster/registry.py`
- Modify: `backend/app/services/node_runtime_service.py`
- Test: `backend/tests/test_nvram_recovery_routes.py`
- Regression: `backend/tests/test_cluster_agent.py`, `backend/tests/test_cluster_registry.py`

- [x] **Step 1: Write failing cluster routing tests**

```python
def test_remote_capture_review_restore_and_delete_use_compute_host(remote_nvram_runtime, lab_data):
    service, agent, node_id = remote_nvram_runtime
    captured = service.capture_nvram_recovery_point(lab_data, node_id, "remote")
    assert captured["host"] == "compute-a"
    assert agent.calls[-1] == ("capture", "remote")
    assert service.list_nvram_recovery_points(lab_data, node_id)[0]["name"] == captured["name"]
    review = service.review_nvram_recovery_restore(lab_data, node_id, captured["name"])
    result = service.restore_nvram_recovery_point(
        lab_data, node_id, captured["name"], review["review_digest"]
    )
    assert result["outcome"] == "already_selected"
    service.capture_nvram_recovery_point(lab_data, node_id, "other")
    service.delete_nvram_recovery_point(lab_data, node_id, captured["name"])


def test_remote_stream_and_typed_errors(remote_nvram_runtime, lab_data):
    service, agent, node_id = remote_nvram_runtime
    captured = service.capture_nvram_recovery_point(lab_data, node_id)
    handle, _ = service.open_nvram_recovery_point(lab_data, node_id, captured["name"])
    with handle:
        assert handle.read(1)
    agent.error = ClusterError("stale_review", "Review changed", status=409)
    with pytest.raises(NodeRuntimeError) as caught:
        service.restore_nvram_recovery_point(lab_data, node_id, captured["name"], "0" * 64)
    assert isinstance(caught.value.__cause__, ClusterError)
```

Use existing cluster fixtures and fakes; perform the second selection through the public API rather than adding production test helpers.

- [x] **Step 2: Run the tests to verify they fail**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_routes.py -k remote
```

Expected: remote calls are unsupported or fall through to local work directories.

- [x] **Step 3: Implement agent operations and streaming**

Add an authenticated agent POST operation accepting exactly `action`, `node_id`, optional `name`, `label`, `left`, `right`, `review_digest`, and `acknowledge_mismatch`, rejecting unknown keys. `AgentCore` dispatches to local `NodeRuntimeService` methods for capture/list/compare/delete/review/restore. Add a bounded binary GET/stream endpoint for one named archive. The agent client returns metadata JSON or an owned streaming handle; the registry exposes methods matching the service operations.

At the start of every Task 9 public method, retain the existing `_routed` pattern:

```python
entry = self._routed(lab_data, node_id)
if entry is not None:
    with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
        return self._cluster().nvram_recovery_operation(
            lab_data, entry, action="capture", label=label
        )
```

Use the corresponding action and arguments for each operation. Downloads hold the lifecycle lock only while opening the remote stream, as existing snapshot downloads do. Preserve agent status/code as the `NodeRuntimeError` cause.

- [x] **Step 4: Run cluster and runtime suites**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_routes.py tests/test_cluster_agent.py tests/test_cluster_registry.py tests/test_nvram_recovery_runtime.py
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add backend/app/services/cluster/agent_app.py backend/app/services/cluster/agent_core.py backend/app/services/cluster/agent_client.py backend/app/services/cluster/registry.py backend/app/services/node_runtime_service.py backend/tests/test_nvram_recovery_routes.py backend/tests/test_cluster_agent.py backend/tests/test_cluster_registry.py
git commit -m "feat: route NVRAM recovery through cluster agents (#796)"
```

### Task 12: Token approval request, human decision, apply, replay, and stale guards

**Files:**
- Modify: `backend/app/routers/lab_config_restore_approvals.py`
- Modify: `backend/app/routers/lab_nvram_recovery.py`
- Modify: `backend/app/schemas/lab_operations.py`
- Modify: `backend/app/schemas/nvram_recovery.py`
- Test: `backend/tests/test_nvram_recovery_routes.py`
- Regression: `backend/tests/test_node_config_restore.py`, `backend/tests/test_api_tokens_auth.py`, `frontend/tests/LabApprovals.test.ts`

- [x] **Step 1: Write failing token approval tests**

```python
def test_token_restore_requires_human_approval_and_replays(token_client, session_client, lab_file):
    base = f"/api/labs/{lab_file.name}/nodes/1/nvram-recovery-points/{POINT_A}"
    response = token_client.post(f"{base}/restore", json={})
    assert response.status_code == 202
    approval = response.json()["data"]
    assert approval["operation"] == "nvram_restore"
    assert approval["archive"]["name"] == POINT_A
    assert "data" not in approval["components"][0]["archive"]
    decided = session_client.post(
        f"/api/labs/_/config-restore-approvals/{approval['id']}/decision", json={"approve": True, "note": "recover A"}
    )
    assert decided.status_code == 200
    applied = token_client.post(f"{base}/apply-restore", json={"approval_id": approval["id"]})
    replayed = token_client.post(f"{base}/apply-restore", json={"approval_id": approval["id"]})
    assert applied.status_code == 200
    assert replayed.json()["replayed"] is True


def test_changed_active_selection_stales_approval(token_client, session_client, lab_file, select_other_point):
    base = f"/api/labs/{lab_file.name}/nodes/1/nvram-recovery-points/{POINT_A}"
    pending = token_client.post(f"{base}/restore", json={}).json()["data"]
    approval_id = pending["id"]
    session_client.post(
        f"/api/labs/_/config-restore-approvals/{approval_id}/decision",
        json={"approve": True, "note": "recover A"},
    )
    select_other_point()
    response = token_client.post(
        f"/api/labs/{lab_file.name}/nodes/1/nvram-recovery-points/{POINT_A}/apply-restore",
        json={"approval_id": approval_id},
    )
    assert response.status_code == 409
    assert response.json()["reason"] == "stale_review"
```

- [x] **Step 2: Run the tests to verify they fail**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_routes.py -k approval
```

Expected: token restore executes directly or returns an unsupported operation.

- [x] **Step 3: Extend the existing approval store and add NVRAM apply**

Expand `ConfigRestoreApproval.operation` to `Literal["config_restore", "nvram_restore"]`. Add optional runtime/platform and NVRAM component projections while keeping existing QEMU fields required for `config_restore`. Extend `_Record` with operation-specific archive/current metadata and the same review-digest binding. Do not create another in-memory queue.

Factor the existing request/decision/apply binding into helpers parameterized by operation. A token POST to NVRAM restore computes `engine.review`, stores a 202 pending approval bound to actor, credential, canonical lab path/id/revision, stable node identity, selected archive digest, active digest, current component hashes, and acknowledgement. Session users continue through the direct digest route. Token apply accepts exactly `approval_id`, recomputes under the runtime lifecycle lock, and records deterministic outcomes for replay.

```python
_STALE_REASONS = frozenset({
    "stale_review", "node_running", "mismatch_ack_required",
    "backup_not_found", "invalid_backup", "point_not_found", "invalid_archive",
})
```

Keep `SESSION_REQUIRED`, credential matching, ten-minute expiry, bounded store, one-hour terminal retention, decision authorization, and all existing QEMU response shapes unchanged. Return selected/already-selected counts and typed reasons only.

- [x] **Step 4: Run NVRAM and QEMU approval suites**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_routes.py tests/test_node_config_restore.py tests/test_api_tokens_auth.py
```

Expected: all tests pass, including existing #767 approval replay/staleness cases.

- [x] **Step 5: Commit**

```bash
git add backend/app/routers/lab_config_restore_approvals.py backend/app/routers/lab_nvram_recovery.py backend/app/schemas/lab_operations.py backend/app/schemas/nvram_recovery.py backend/tests/test_nvram_recovery_routes.py backend/tests/test_node_config_restore.py backend/tests/test_api_tokens_auth.py
git commit -m "feat: require approval for token NVRAM restores (#796)"
```

### Task 13: Wipe retention, explicit purge, and temporary-file cleanup

**Files:**
- Modify: `backend/app/services/node_runtime_service.py`
- Modify: `backend/app/services/runtime/nvram_recovery.py`
- Test: `backend/tests/test_nvram_recovery_routes.py`
- Regression: `backend/tests/test_dynamips_wipe_cleanup.py`, `backend/tests/test_node_runtime.py`

- [x] **Step 1: Write failing retention and purge tests**

```python
def populated_iol_engine(work_dir):
    work_dir.mkdir(parents=True)
    (work_dir / "nvram_00001").write_bytes(b"config-a")
    adapter = IolNvramAdapter(work_dir, IolSource(application_id=1))
    node = {"id": 1, "name": "R1", "type": "iol", "template": "iol", "image": "iol.bin"}
    engine = NvramRecoveryEngine(work_dir, "lab-a", node, adapter)
    engine.capture("a")
    return engine


def test_wipe_retains_complete_history_and_pointer(tmp_path):
    work_dir = tmp_path / "1"
    engine = populated_iol_engine(work_dir)
    active = engine.list()[0]
    (work_dir / ".saved-stale").mkdir()
    result = NodeRuntimeService._wipe_local_work_dir(work_dir, purge=False)
    assert {item["kind"] for item in result["retained"]} == {"nvram-recovery-point"}
    assert NvramRecoveryStore(work_dir).selection()["name"] == active["name"]
    assert not (work_dir / ".saved-stale").exists()


def test_purge_removes_versioned_and_legacy_artifacts(tmp_path):
    work_dir = tmp_path / "1"
    populated_iol_engine(work_dir)
    IolLauncher.capture_snapshot(work_dir, IolSource(application_id=1))
    purged = NodeRuntimeService._purge_local_config_artifacts(work_dir)
    assert purged
    assert not (work_dir / "nvram-recovery").exists()
    assert not (work_dir / "iol-snapshot.tar").exists()
```

- [x] **Step 2: Run the tests to verify they fail**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_routes.py -k "wipe or purge"
```

Expected: wipe deletes `nvram-recovery/` or retention summaries omit its points.

- [x] **Step 3: Implement store-aware retention**

Add `NvramRecoveryStore.artifact_summaries()` returning one `kind: nvram-recovery-point` metadata entry per point plus pointer state, and `remove_temporary_files()` removing only recognized private capture/pointer temporary names below the store root.

Update `_local_config_artifacts` to include legacy files and every versioned point. Update `_purge_local_config_artifacts` to remove `nvram-recovery` in addition to existing artifacts. Update `_wipe_local_work_dir` to preserve the store root and legacy snapshots, clean only recognized store temporary files, and remove every runtime workspace/artifact outside that retention set. Preserve the existing symlink refusal and disk/volume ordering.

```python
if entry.name == "nvram-recovery" and entry.is_dir() and not entry.is_symlink():
    NvramRecoveryStore(work_dir).remove_temporary_files()
    continue
```

Ensure node/lab deletion continues through `purge=True` and Dynamips VM cleanup remains unchanged.

- [x] **Step 4: Run retention and runtime regressions**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_routes.py tests/test_dynamips_wipe_cleanup.py tests/test_node_runtime.py tests/test_iol_saved_snapshot.py tests/test_dynamips_saved_snapshot.py
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add backend/app/services/node_runtime_service.py backend/app/services/runtime/nvram_recovery.py backend/tests/test_nvram_recovery_routes.py backend/tests/test_dynamips_wipe_cleanup.py backend/tests/test_node_runtime.py
git commit -m "feat: retain NVRAM recovery history across wipe (#796)"
```

### Task 14: Backward-compatible bundle export/import with active selection

**Files:**
- Modify: `backend/app/services/lab_bundle.py`
- Test: `backend/tests/test_nvram_recovery_routes.py`
- Regression: `backend/tests/test_lab_bundle.py`

- [x] **Step 1: Write failing old/new bundle round-trip tests**

```python
def test_bundle_round_trip_preserves_history_active_pointer_and_hashes(tmp_path, bundle_env):
    source = bundle_env.source
    points = source.service.list_nvram_recovery_points(source.lab_data, 1)
    archive_path, manifest = export_lab_bundle(
        source.path, source.lab_data, service=source.service, lab_file=source.lab_file
    )
    entries = [item for item in manifest["artifacts"] if item["kind"] == "nvram-recovery-point"]
    assert len(entries) == len(points)
    assert sum(item.get("active") is True for item in entries) == 1
    imported = import_bundle_for_test(archive_path, bundle_env)
    active = NvramRecoveryStore(imported.work_dir(1)).selection()
    assert active["name"] == next(item["name"] for item in entries if item.get("active"))
    with NvramRecoveryStore(imported.work_dir(1)).read(active["name"]) as point:
        assert point.archive_sha256 == active["sha256"]


def test_legacy_bundle_still_imports_without_pointer(legacy_bundle):
    imported = import_bundle_for_test(legacy_bundle.path, legacy_bundle.env)
    assert NvramRecoveryStore(imported.work_dir(1)).selection() is None
    assert (imported.work_dir(1) / "iol-snapshot.tar").is_file()


def test_bundle_rejects_duplicate_active_markers_before_publication(bundle_env, tamper_bundle):
    path = tamper_bundle(active_markers=2)
    with pytest.raises(LabBundleError, match="active"):
        import_bundle_for_test(path, bundle_env)
    assert not bundle_env.destination_work_dir.exists()
```

- [x] **Step 2: Run the tests to verify they fail**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_routes.py -k bundle
```

Expected: exports contain only legacy snapshots or imports reject the new artifact kind.

- [x] **Step 3: Implement additive bundle artifacts and two-phase pointer publication**

For local and remote nodes, enumerate `list_nvram_recovery_points` and stream every non-synthetic versioned point through `open_nvram_recovery_point`. Emit `kind: nvram-recovery-point`, `member: artifacts/<node>/nvram-recovery/<name>`, existing outer bytes/SHA-256, and `active: true` on the selected point. Keep legacy-only exports byte-contract compatible and omit ignored legacy duplicates once a pointer exists.

During `_validate_and_stage`, allow the new exact kind/name/member combination, cap counts by existing bundle limits plus the 64-point node limit, verify every common inner archive with `NvramRecoveryStore` in staging, and require zero or one active marker per node. During publication, move all verified points into a fresh store, then write active pointers only after every node artifact succeeds. On any failure remove all newly published work directories as the existing import transaction does.

Old `iol-snapshot` and `dynamips-snapshot` kinds retain their existing target and validation branches. Extend `_mapping_report` warnings for template/image/platform drift without treating original lab/node provenance as incompatibility.

- [x] **Step 4: Run bundle and cluster regressions**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_nvram_recovery_routes.py tests/test_lab_bundle.py tests/test_cluster_agent.py
```

Expected: all tests pass, including old bundle fixtures.

- [x] **Step 5: Commit**

```bash
git add backend/app/services/lab_bundle.py backend/tests/test_nvram_recovery_routes.py backend/tests/test_lab_bundle.py
git commit -m "feat: bundle NVRAM recovery history (#796)"
```

### Task 15: Typed frontend client and history dialog basics

**Files:**
- Create: `frontend/src/lib/services/nvramRecoveryPoints.ts`
- Create: `frontend/src/lib/components/canvas/NvramRecoveryDialog.svelte`
- Create: `frontend/src/lib/components/canvas/NvramRecoveryDialogHarness.svelte`
- Test: `frontend/tests/nvramRecoveryPoints.test.ts`
- Test: `frontend/src/lib/components/canvas/NvramRecoveryDialog.test.ts`

- [x] **Step 1: Write failing client and dialog tests**

```typescript
it('captures, lists, downloads, and deletes recovery points', async () => {
  apiRequestMock.mockResolvedValue({ data: { points: [pointA] } });
  const points = await listNvramRecoveryPoints('lab.unl', 1);
  expect(points).toEqual([pointA]);
  await captureNvramRecoveryPoint('lab.unl', 1, 'before upgrade');
  expect(apiRequestMock).toHaveBeenLastCalledWith(
    '/labs/lab.unl/nodes/1/nvram-recovery-points',
    expect.objectContaining({ method: 'POST', body: JSON.stringify({ label: 'before upgrade' }) })
  );
});

it('captures a label and renders active and invalid points', async () => {
  render(Harness, { props: { points: [pointA, invalidPoint] } });
  expect(screen.getByText('before upgrade')).toBeInTheDocument();
  expect(screen.getByText('Active')).toBeInTheDocument();
  expect(screen.getByText('Invalid archive')).toBeInTheDocument();
  await fireEvent.input(screen.getByLabelText('Recovery point label'), { target: { value: 'after upgrade' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Capture recovery point' }));
  expect(captureMock).toHaveBeenCalledWith('after upgrade');
});
```

- [x] **Step 2: Run the tests to verify they fail**

Run from `frontend`:

```bash
npx vitest run tests/nvramRecoveryPoints.test.ts src/lib/components/canvas/NvramRecoveryDialog.test.ts
```

Expected: modules do not exist.

- [x] **Step 3: Implement the typed client and accessible history dialog**

```typescript
export interface NvramRecoveryPoint {
  name: string;
  label: string | null;
  captured_at: string;
  bytes: number;
  sha256: string;
  active: boolean;
  valid: boolean;
  legacy: boolean;
  legacy_source: boolean;
  files: Array<{ component: string; bytes: number; sha256: string }>;
}

const base = (labId: string, nodeId: number) =>
  `/labs/${labId}/nodes/${nodeId}/nvram-recovery-points`;

export async function listNvramRecoveryPoints(labId: string, nodeId: number) {
  const response = await apiRequest<{ points: NvramRecoveryPoint[] }>(base(labId, nodeId));
  return response.data?.points ?? [];
}

export async function captureNvramRecoveryPoint(labId: string, nodeId: number, label: string | null) {
  const response = await apiRequest<NvramRecoveryPoint>(base(labId, nodeId), {
    method: 'POST', body: JSON.stringify({ label })
  });
  return response.data!;
}
```

Add the remaining typed client functions and basic dialog markup:

```typescript
export async function deleteNvramRecoveryPoint(labId: string, nodeId: number, name: string) {
  await apiRequest(`${base(labId, nodeId)}/${encodeURIComponent(name)}`, { method: 'DELETE' });
}

export async function compareNvramRecoveryPoints(labId: string, nodeId: number, left: string, right: string) {
  const response = await apiRequest<NvramComparison>(`${base(labId, nodeId)}/compare`, {
    method: 'POST', body: JSON.stringify({ left, right })
  });
  return response.data!;
}

export async function reviewNvramRecoveryPoint(
  labId: string, nodeId: number, name: string, acknowledgeMismatch = false
) {
  const response = await apiRequest<NvramRestoreReview>(
    `${base(labId, nodeId)}/${encodeURIComponent(name)}/restore-review`,
    { method: 'POST', body: JSON.stringify({ acknowledge_mismatch: acknowledgeMismatch }) }
  );
  return response.data!;
}

export async function restoreNvramRecoveryPoint(
  labId: string, nodeId: number, name: string, reviewDigest: string, acknowledgeMismatch = false
) {
  const response = await apiRequest<NvramRestoreResult>(
    `${base(labId, nodeId)}/${encodeURIComponent(name)}/restore`,
    { method: 'POST', body: JSON.stringify({ review_digest: reviewDigest, acknowledge_mismatch: acknowledgeMismatch }) }
  );
  return response.data!;
}

export function nvramRecoveryPointDownloadUrl(labId: string, nodeId: number, name: string) {
  return `/api${base(labId, nodeId)}/${encodeURIComponent(name)}`;
}
```

```typescript
export interface NvramComparison {
  left: { name: string; sha256: string; manifest_sha256: string };
  right: { name: string; sha256: string; manifest_sha256: string };
  components: Array<{
    component: string;
    status: 'added' | 'removed' | 'changed' | 'unchanged';
    left: NvramRecoveryPoint['files'][number] | null;
    right: NvramRecoveryPoint['files'][number] | null;
  }>;
}

export interface NvramRestoreReview {
  selected: NvramRecoveryPoint;
  active: NvramRecoveryPoint | null;
  components: Array<{ component: string; action: 'create' | 'replace' | 'unchanged'; omitted: boolean }>;
  mismatches: string[];
  acknowledge_required: boolean;
  review_digest: string;
  next_boot: 'Saved';
  downtime: string;
}

export interface NvramRestoreResult {
  outcome: 'selected' | 'already_selected';
  active: NvramRecoveryPoint;
  next_boot: 'Saved';
}
```

Start the dialog with this concrete structure, then apply the same focus-trap/restore-focus logic used by `ConfigBackupsDialog.svelte`:

```svelte
<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import {
    captureNvramRecoveryPoint, deleteNvramRecoveryPoint, listNvramRecoveryPoints,
    nvramRecoveryPointDownloadUrl, type NvramRecoveryPoint
  } from '$lib/services/nvramRecoveryPoints';

  export let labId: string;
  export let nodeId: number;
  export let nodeName: string;
  export let nodeStopped: boolean;
  const dispatch = createEventDispatcher<{ close: void }>();
  let points: NvramRecoveryPoint[] = [];
  let label = '';
  let busy = false;
  let error = '';

  async function load() {
    points = await listNvramRecoveryPoints(labId, nodeId);
  }
  async function capture() {
    if (!nodeStopped || busy) return;
    busy = true;
    error = '';
    try {
      await captureNvramRecoveryPoint(labId, nodeId, label.trim() || null);
      label = '';
      await load();
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Capture failed.';
    } finally {
      busy = false;
    }
  }
</script>

<div role="dialog" aria-modal="true" aria-label={`NVRAM recovery points for ${nodeName}`}>
  <button type="button" on:click={() => dispatch('close')}>Close</button>
  <label for="nvram-label">Recovery point label</label>
  <input id="nvram-label" bind:value={label} maxlength="64" />
  <button type="button" disabled={!nodeStopped || busy} on:click={capture}>Capture recovery point</button>
  {#if error}<p role="alert">{error}</p>{/if}
  {#each points as point (point.name)}
    <section data-active={point.active}>
      <h3>{point.label || point.name}</h3>
      <span>{point.active ? 'Active' : point.valid ? 'Inactive' : 'Invalid archive'}</span>
      <a href={nvramRecoveryPointDownloadUrl(labId, nodeId, point.name)}>Download</a>
      <button type="button" disabled={point.active || busy} on:click={() => deleteNvramRecoveryPoint(labId, nodeId, point.name).then(load)}>Delete</button>
    </section>
  {/each}
</div>
```

Call `load()` on mount, guard late responses after close, and keep binary payload out of every row and error message.

- [x] **Step 4: Run focused frontend tests**

```bash
npx vitest run tests/nvramRecoveryPoints.test.ts src/lib/components/canvas/NvramRecoveryDialog.test.ts
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add frontend/src/lib/services/nvramRecoveryPoints.ts frontend/src/lib/components/canvas/NvramRecoveryDialog.svelte frontend/src/lib/components/canvas/NvramRecoveryDialogHarness.svelte frontend/tests/nvramRecoveryPoints.test.ts frontend/src/lib/components/canvas/NvramRecoveryDialog.test.ts
git commit -m "feat: show NVRAM recovery history in the canvas (#796)"
```

### Task 16: Compare/review UI, canvas integration, and approval rendering

**Files:**
- Modify: `frontend/src/lib/components/canvas/NvramRecoveryDialog.svelte`
- Modify: `frontend/src/lib/components/canvas/TopologyCanvas.svelte`
- Modify: `frontend/src/lib/components/profile/LabApprovalPanel.svelte`
- Modify: `frontend/src/lib/services/configBackups.ts`
- Test: `frontend/src/lib/components/canvas/NvramRecoveryDialog.test.ts`
- Test: `frontend/src/lib/components/profile/LabApprovalPanel.test.ts`
- Test: `frontend/tests/TopologyCanvas.test.ts`
- Test: `frontend/tests/LabApprovals.test.ts`

- [x] **Step 1: Write failing interaction tests**

```typescript
it('compares two points without displaying payload', async () => {
  render(Harness, { props: { points: [pointA, pointB] } });
  await fireEvent.click(screen.getByLabelText(`Select ${pointA.name} for comparison`));
  await fireEvent.click(screen.getByLabelText(`Select ${pointB.name} for comparison`));
  expect(screen.getByText('changed')).toBeInTheDocument();
  expect(screen.getAllByText(/^[0-9a-f]{64}$/)).toHaveLength(2);
  expect(screen.queryByText('config-a')).not.toBeInTheDocument();
});

it('reviews mismatch acknowledgement and submits the exact digest', async () => {
  reviewMock.mockResolvedValue({ ...review, acknowledge_required: true });
  render(Harness, { props: { points: [pointB, pointA] } });
  await fireEvent.click(screen.getByRole('button', { name: `Restore ${pointA.label}` }));
  await fireEvent.click(screen.getByLabelText('I acknowledge the image or template mismatch'));
  await fireEvent.click(screen.getByRole('button', { name: 'Select for next Saved boot' }));
  expect(restoreMock).toHaveBeenCalledWith(pointA.name, review.review_digest, true);
  expect(screen.getByText('Start the node with Saved to apply this recovery point.')).toBeInTheDocument();
});

it('opens recovery history for NVRAM-capable nodes', async () => {
  await openNodeMenu('iol-node');
  await fireEvent.click(screen.getByTestId('node-menu-nvram-recovery'));
  expect(screen.getByRole('dialog', { name: /NVRAM recovery points/ })).toBeInTheDocument();
});
```

- [x] **Step 2: Run the tests to verify they fail**

```bash
npx vitest run src/lib/components/canvas/NvramRecoveryDialog.test.ts src/lib/components/profile/LabApprovalPanel.test.ts tests/TopologyCanvas.test.ts tests/LabApprovals.test.ts
```

Expected: comparison/review controls and the new menu action are absent.

- [x] **Step 3: Implement comparison/review and integration**

Add exactly two comparison checkboxes, component status/size/hash rows, restore review with selected/current/active metadata, compatibility warnings, acknowledgement when required, digest-bound submission, and the explicit Saved instruction. Disable restore while running and inactive-delete appropriately; surface typed API errors without clearing history.

In `TopologyCanvas.svelte`, import the dialog and add `nvram-recovery` to the node action union. Show `node-menu-nvram-recovery` when `supportsIolSnapshots(node)` is true. Keep existing Save/Export actions calling the legacy shortcuts. Bind dialog `open`, `nodeStopped`, and close events, and refresh node/action state after capture or selection.

Extend the shared approval types and `LabApprovalPanel.svelte` to branch on `operation === 'nvram_restore'`, rendering archive identity, active/current digests, component actions, runtime warnings, and expiry/decision/apply outcome. Keep the existing QEMU disk-file rendering unchanged. Share only generic digest formatting in `configBackups.ts`; do not route NVRAM state through the QEMU client.

- [x] **Step 4: Run focused and full frontend checks**

```bash
npx vitest run src/lib/components/canvas/NvramRecoveryDialog.test.ts src/lib/components/profile/LabApprovalPanel.test.ts tests/TopologyCanvas.test.ts tests/LabApprovals.test.ts tests/nvramRecoveryPoints.test.ts
npm run check
```

Expected: all focused tests and Svelte/TypeScript checks pass.

- [x] **Step 5: Commit**

```bash
git add frontend/src/lib/components/canvas/NvramRecoveryDialog.svelte frontend/src/lib/components/canvas/TopologyCanvas.svelte frontend/src/lib/components/profile/LabApprovalPanel.svelte frontend/src/lib/services/configBackups.ts frontend/src/lib/components/canvas/NvramRecoveryDialog.test.ts frontend/src/lib/components/profile/LabApprovalPanel.test.ts frontend/tests/TopologyCanvas.test.ts frontend/tests/LabApprovals.test.ts
git commit -m "feat: review and compare NVRAM recovery in the UI (#796)"
```

### Task 17: Documentation and navigation

**Files:**
- Modify: `docs/reference/node-config-backup.md`
- Modify: `docs/user-guides/lab-lifecycle.md`
- Modify: `mkdocs.yml`
- Modify: `backend/tests/test_docs_api_paths.py` if route examples require enumeration updates
- Test: documentation check

- [ ] **Step 1: Add failing documentation contract assertions**

Add the versioned list, compare, restore-review, restore, and download paths to the existing docs API-path test fixture and assert that `node-config-backup.md` contains `nvram-recovery-points`, `active.json`, `Saved`, `crash-consistent` only in the QEMU section, and the legacy compatibility statement.

- [ ] **Step 2: Run the docs contract test to verify it fails**

```bash
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_docs_api_paths.py
```

Expected: the new NVRAM API paths are undocumented.

- [ ] **Step 3: Write the operator/reference documentation**

Document the exact Task 1/2 storage schema, 64-point and size bounds, legacy read/lazy-import behavior, capture/latest selection, component-only comparison, reviewed digest selection, explicit Saved boot, ordinary-start non-restoration, inactive deletion, wipe/purge, token approvals, cluster behavior, and old/new bundle compatibility. Add an IOL and a Dynamips A → B → select A → Saved workflow with commands that use the actual new routes. Add the plan to the existing Design specs navigation directly below the design spec.

- [ ] **Step 4: Run documentation checks**

Run from the worktree root:

```bash
NOVA_VE_DOCS_DENYLIST=~/.config/nova-ve/docs-denylist.txt python3 scripts/check_docs.py
```

Expected: `documentation checks passed (nav, links, tables, paths, private-terms)`.

- [ ] **Step 5: Commit**

```bash
git add docs/reference/node-config-backup.md docs/user-guides/lab-lifecycle.md mkdocs.yml backend/tests/test_docs_api_paths.py docs/superpowers/plans/2026-12-24-nvram-recovery-points.md
git commit -m "docs: describe NVRAM recovery points (#796)"
```

### Task 18: Independent review, full verification, PR, deployment, and live recovery proof

**Files:**
- Modify only files implicated by review or verification failures; every fix gets a regression test in the owning suite.
- Update untracked `/Users/fahad/code/nova-ve/AGENTS.md` only after live proof, without committing private host details.

- [ ] **Step 1: Run the complete backend and frontend verification**

```bash
cd /Users/fahad/code/nova-ve-wt-796/backend
/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q
cd /Users/fahad/code/nova-ve-wt-796/frontend
npx vitest run
npm run check
npm run build
cd /Users/fahad/code/nova-ve-wt-796
NOVA_VE_DOCS_DENYLIST=~/.config/nova-ve/docs-denylist.txt python3 scripts/check_docs.py
```

Expected: all project tests/checks pass. Report exact pass/fail/skip counts. Do not dismiss new failures as environmental without reproducing them on the same base revision.

- [ ] **Step 2: Obtain independent spec and quality reviews**

Dispatch a fresh coder subagent with the approved spec, this plan, and the exact diff. Require separate spec-compliance and code-quality findings covering security confinement, atomicity, legacy compatibility, stale review/approval binding, cluster errors, bundle transactionality, binary-data redaction, accessibility, and test fidelity. Add failing regression tests for every valid finding, fix them, and rerun the affected suites.

- [ ] **Step 3: Exercise browser QA and commit review fixes**

Start a dedicated `nova-ve-796` sandbox after removing the frontend `node_modules` symlink. Use Playwright from the main frontend install to capture, list, compare, review, delete, and render token approvals in dark, light, and 390 px layouts. Verify keyboard focus, Escape, busy/disabled states, error announcements, and no horizontal overflow. Stop the sandbox with `docker compose -p nova-ve-796 down -v` and commit tested fixes.

- [ ] **Step 4: Rebase, open the PR, and wait for reported green checks**

```bash
cd /Users/fahad/code/nova-ve-wt-796
git fetch origin
git rebase origin/main
git push -u origin feat/nvram-recovery-points-796
gh pr create --title "Add versioned NVRAM recovery points (#796)" --body-file <(printf '%s\n' 'Closes #796' '' 'Adds verified IOL/Dynamips NVRAM history, comparison, reviewed Saved-boot selection, cluster/token/bundle/UI integration, documentation, and tests.')
gh pr checks --watch
```

Expected: backend, frontend, build, and docs checks report success on the exact head SHA. Use the full-SHA match guard when merging and sync the main checkout afterward.

- [ ] **Step 5: Deploy and run live IOL/Dynamips recovery acceptance**

Check host HEAD/reflog/builds/running IOL console-helper records before deployment. Pull the merged SHA, run only required build/migration/helper steps, restart the backend, and verify health. Using disposable `zz-…` labs for each runtime:

1. Save configuration A, stop, capture A; save configuration B, stop, capture B.
2. Verify list and compare metadata, download both archives, and independently verify archive/member hashes.
3. Review/select A, start with explicit `Saved`, and verify the guest configuration/hostname is A.
4. Select B while stopped, perform an ordinary start, and verify B was not materialized; then use Saved and verify B.
5. Verify stale digest, running target, corrupt archive, mismatch acknowledgement, and active-delete refusals leave selection unchanged.
6. Verify wipe retains all points and pointer; export/import a bundle and verify all hashes plus active selection; explicit purge removes history and legacy snapshots.
7. Verify token approval request/decision/apply/replay and metadata-only audit records.
8. Verify no recovery temporary files or stale Saved workspaces remain; remove labs, locks, and scratch.

Post the evidence on #796, update the untracked agent live-check note, close the issue, remove the worktree and local/remote branches, and leave other sessions' worktrees/artifacts untouched.
