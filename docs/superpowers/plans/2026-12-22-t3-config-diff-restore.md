# T3 Single-Disk Configuration Diff and Reviewed Restore Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add verified configuration-backup diffs and reviewed, crash-safe restore for stopped single-disk QEMU nodes, including browser workflows and a live VyOS A/B/restore-A proof.

**Architecture:** Share one strict archive verifier across download, diff, and restore. Keep comparison and writable staging in focused modules, while #701 owns disk identity, atomic publication, and startup recovery. `NodeRuntimeService` orchestrates lifecycle guards and cluster routing; a credential-bound approval store controls token restore.

**Tech Stack:** Python 3.12, FastAPI, pytest, libguestfs/guestfish, QCOW2/QEMU, Svelte 4, TypeScript, Vitest, Testing Library.

---

## Execution contract

Work in `/Users/fahad/code/nova-ve-wt-767` on `feat/config-diff-restore-767`.
Run backend commands from `backend/` with
`/Users/fahad/code/nova-ve/backend/.venv/bin/python`. Run frontend commands
from `frontend/`. Do not edit the main checkout. Commit each completed task.
The approved contract is
`docs/superpowers/specs/2026-12-22-t3-config-diff-restore-design.md`.

### File map

- `backend/app/services/node_config_backup.py`: verified archive model/loader;
  existing capture and safe download.
- `backend/app/services/node_config_diff.py`: source types, comparison,
  bounded unified diff, restore-review projection.
- `backend/app/services/node_config_restore.py`: writable runner protocol,
  staged disk writer, read-back verification.
- `backend/app/services/node_disk_ops.py`: confined restore publication and
  crash recovery.
- `backend/app/services/node_runtime_service.py`: local orchestration and
  lifecycle guards.
- `backend/app/routers/labs.py`: diff, review, interactive restore routes.
- `backend/app/routers/lab_config_restore_approvals.py`: token approval
  request/read/decision/apply routes and bounded store.
- `backend/app/schemas/lab_operations.py`: restore review/approval schemas.
- `backend/app/services/cluster/{agent_core,agent_client,registry}.py`:
  compute-host diff and restore delegation.
- `backend/app/services/api_tokens.py`: `console:config` route registration.
- `backend/app/services/lab_assistant.py`: deny configuration diff/restore.
- `backend/tests/test_node_config_backup.py`: archive verification regressions.
- `backend/tests/test_node_config_diff.py`: diff and review unit/route tests.
- `backend/tests/test_node_config_restore.py`: staging, publication, restore,
  approval, cluster, and redaction tests.
- `backend/tests/test_node_disk_ops_journal.py`: crash-injection recovery.
- `frontend/src/lib/services/configBackups.ts`: typed API client and DTOs.
- `frontend/src/lib/components/canvas/ConfigBackupsDialog.svelte`: archive
  list, comparison, and restore review.
- `frontend/src/lib/components/canvas/ConfigBackupsDialog.test.ts`: browser
  behavior tests.
- `frontend/src/lib/components/canvas/TopologyCanvas.svelte`: menu action and
  dialog mounting only.
- `frontend/src/lib/components/profile/LabApprovalPanel.svelte` and
  `LabApprovals.svelte`: restore approval summary.
- `docs/reference/node-config-backup.md` and
  `docs/user-guides/lab-lifecycle.md`: operator contract.

### Shared source and review types

Use these names consistently in Tasks 1–12:

```python
@dataclass(frozen=True)
class ConfigFileVersion:
    path: str
    fs: str
    disk_path: str
    payload: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.payload).hexdigest()

    @property
    def size(self) -> int:
        return len(self.payload)

@dataclass(frozen=True)
class ConfigSource:
    kind: str
    identity: dict[str, Any]
    files: dict[str, ConfigFileVersion]
```

`kind` is `archive` or `disk`. Restore review entries use `create`, `replace`,
`unchanged`, or `disk_only`; diff entries use `added`, `removed`, `changed`, or
`unchanged`. Digests are lower-case hexadecimal SHA-256.

## Phase 1: Verified reading and diff

### Task 1: Strict verified archive loader

**Files:**
- Modify: `backend/app/services/node_config_backup.py:57-68,990-1106`
- Test: `backend/tests/test_node_config_backup.py`

- [ ] **Step 1: Write failing hash, schema, and limit tests**

Add tests using the existing `_capture`, `_crafted_archive`, and `backup_env`
helpers. Corrupt one payload without changing its manifest; create a manifest
whose declared size differs; omit a required file; exceed the aggregate limit
with a sparse tar member declared just above 64 MiB.

```python
def test_verified_loader_returns_hash_checked_payloads(backup_env):
    captured = _capture(backup_env, FakeGuestfish({"/config/config.boot": b"hostname r1\n"}))
    loaded = read_config_backup_archive(backup_env.work_dir, captured["name"])
    assert loaded.files["/config/config.boot"].payload == b"hostname r1\n"
    assert loaded.files["/config/config.boot"].size == 12
    assert len(loaded.manifest_sha256) == 64


def test_verified_loader_refuses_a_payload_hash_mismatch(backup_env):
    captured = _capture(backup_env, FakeGuestfish({"/config/config.boot": b"original"}))
    path = backup_env.work_dir / "config-backups" / captured["name"]
    _rewrite_tar_member(path, "files/0/config.boot", b"tampered")
    with pytest.raises(ConfigBackupError) as caught:
        read_config_backup_archive(backup_env.work_dir, path.name)
    assert caught.value.reason == "invalid_backup"
```

Add `_rewrite_tar_member` to the test module by reading every member into a
list and writing a new mode-0600 archive with only the named payload replaced.
Assert that the error message names the archive but contains neither payload.

- [ ] **Step 2: Run the loader tests and verify RED**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_backup.py -k verified_loader`
Expected: collection errors or failures because `read_config_backup_archive`
and its result model do not exist.

- [ ] **Step 3: Implement the loader and shared archive-path guard**

Export `VerifiedBackupFile`, `VerifiedBackup`, and
`read_config_backup_archive`. Use these exact limits:

```python
MAX_BACKUP_FILE_BYTES = 16 * 1024 * 1024
MAX_BACKUP_PAYLOAD_BYTES = 64 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024

@dataclass(frozen=True)
class VerifiedBackupFile:
    path: str
    member: str
    fs: str
    disk_path: str
    payload: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.payload).hexdigest()

    @property
    def size(self) -> int:
        return len(self.payload)

@dataclass(frozen=True)
class VerifiedBackup:
    name: str
    manifest: dict[str, Any]
    manifest_sha256: str
    files: dict[str, VerifiedBackupFile]
```

Implement `_archive_path(work_dir, name)` for name, symlink, regular-file, and
mode checks. Implement `_read_verified_archive(handle, name)` so it rejects
more than 17 members, duplicate names, oversized manifests/payloads, unknown
or missing members, invalid recipes, missing required files, and size/hash
mismatches. Call template recipe validation through a local import to avoid a
module cycle. Compute `manifest_sha256` from the raw manifest bytes. Convert
`OSError`, `ValueError`, `KeyError`, `TypeError`, and `tarfile.TarError` to the
existing typed `invalid_backup`/`backup_not_found` errors without payload text.

- [ ] **Step 4: Run the focused and complete backup tests**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_backup.py`
Expected: all tests pass, including the pre-existing 88 capture/list/download
tests and the new verifier cases.

- [ ] **Step 5: Commit**

```bash
git add backend/app/services/node_config_backup.py backend/tests/test_node_config_backup.py
git commit -m "feat: verify config backup payloads before reading (#767)"
```

### Task 2: Make download use the same verifier

**Files:**
- Modify: `backend/app/services/node_config_backup.py:1043-1106`
- Test: `backend/tests/test_node_config_backup.py`

- [ ] **Step 1: Write the failing download-corruption regression**

```python
def test_open_refuses_a_hash_mismatch_before_streaming(backup_env):
    captured = _capture(backup_env, FakeGuestfish({"/config/config.boot": b"before"}))
    path = backup_env.work_dir / "config-backups" / captured["name"]
    _rewrite_tar_member(path, "files/0/config.boot", b"after")
    with pytest.raises(ConfigBackupError) as caught:
        open_config_backup_archive(backup_env.work_dir, path.name)
    assert caught.value.reason == "invalid_backup"
```

- [ ] **Step 2: Verify RED**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_backup.py::test_open_refuses_a_hash_mismatch_before_streaming`
Expected: FAIL because the current opener checks structure but not hashes.

- [ ] **Step 3: Route open through `_read_verified_archive`**

Keep `open_config_backup_archive` returning a caller-owned binary handle:

```python
def open_config_backup_archive(work_dir: Path, name: str) -> BinaryIO:
    path = _archive_path(work_dir, name)
    handle = path.open("rb")
    try:
        _read_verified_archive(handle, name)
        handle.seek(0)
        return handle
    except Exception:
        handle.close()
        raise
```

Keep missing-name/status behavior identical by preserving the existing typed
error mapping around this body.

- [ ] **Step 4: Verify GREEN**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_backup.py -k 'open or download or verified'`
Expected: all selected tests pass.

- [ ] **Step 5: Commit**

```bash
git add backend/app/services/node_config_backup.py backend/tests/test_node_config_backup.py
git commit -m "fix: verify downloaded backup hashes (#767)"
```

### Task 3: Archive-to-archive diff and bounded text rendering

**Files:**
- Create: `backend/app/services/node_config_diff.py`
- Create: `backend/tests/test_node_config_diff.py`

- [ ] **Step 1: Write failing classification, direction, binary, and bound tests**

```python
def test_diff_classifies_files_from_baseline_to_candidate():
    left = _source("a.tar", {"same": b"same", "change": b"old", "gone": b"x"})
    right = _source("b.tar", {"same": b"same", "change": b"new", "new": b"y"})
    result = diff_sources(left, right)
    assert {entry["path"]: entry["status"] for entry in result["files"]} == {
        "change": "changed", "gone": "removed", "new": "added", "same": "unchanged",
    }
    assert result["counts"] == {"added": 1, "removed": 1, "changed": 1, "unchanged": 1}


def test_changed_text_diff_is_bounded_and_binary_is_labelled():
    left = _source("a.tar", {"text": b"a\n", "bin": b"\xff"})
    right = _source("b.tar", {"text": b"b\n", "bin": b"\xfe"})
    result = diff_sources(left, right)
    entries = {entry["path"]: entry for entry in result["files"]}
    assert "-a" in entries["text"]["diff"]
    assert entries["bin"]["text"] is False
    assert entries["bin"]["diff"] is None
```

Define `_source` with the shared `ConfigSource`/`ConfigFileVersion` classes,
`fs="/dev/sda3"`, and `disk_path="/" + path`. Add a 250-line case asserting
exactly 200 returned diff lines and `truncated=True`; add invalid UTF-8 and
64-KiB truncation cases.

- [ ] **Step 2: Verify RED**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_diff.py`
Expected: import failure for `app.services.node_config_diff`.

- [ ] **Step 3: Implement pure comparison**

Create the shared dataclasses, `verified_backup_source(backup)`, and
`diff_sources(left, right)`. Sort output by path. Canonicalize source identity
and per-file metadata with `json.dumps(canonical, sort_keys=True, separators=(",", ":"))`
and SHA-256 for `diff_digest`. Use `difflib.unified_diff` with
`fromfile=left.disk_path` and `tofile=right.disk_path`. Decode with strict
UTF-8, cap each input at 65,536 bytes, cap rendered lines at 200, and return
explicit `text`/`truncated` fields. Include side metadata as:

```python
def _side(file: ConfigFileVersion | None) -> dict[str, Any] | None:
    if file is None:
        return None
    return {
        "fs": file.fs, "disk_path": file.disk_path,
        "bytes": file.size, "sha256": file.sha256,
    }
```

- [ ] **Step 4: Verify GREEN**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_diff.py`
Expected: all diff unit tests pass.

- [ ] **Step 5: Commit**

```bash
git add backend/app/services/node_config_diff.py backend/tests/test_node_config_diff.py
git commit -m "feat: compare verified config backup archives (#767)"
```

### Task 4: Stopped-disk source and runtime orchestration

**Files:**
- Modify: `backend/app/services/node_config_diff.py`
- Modify: `backend/app/services/node_runtime_service.py:2340-2424`
- Test: `backend/tests/test_node_config_diff.py`

- [ ] **Step 1: Write failing stopped/running and provenance tests**

Use `FakeGuestfish` from `test_node_config_backup` and a stopped capture as the
left archive. Assert that right-side `disk_path` and `fs` come from the fake
reader, that no new tar is published, and that a running node gets status 409.

```python
def test_archive_against_stopped_disk_uses_private_extraction(backup_env, monkeypatch):
    archive = _capture(backup_env, FakeGuestfish({"/config/config.boot": b"old"}))
    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine",
        lambda: ConfigDiffEngine(
            guestfish_runner=FakeGuestfish({"/config/config.boot": b"new"})
        ),
    )
    service = NodeRuntimeService()
    result = service.diff_config_backups(
        backup_env.lab_data, 7, archive["name"], None
    )
    assert result["right"]["kind"] == "disk"
    assert result["files"][0]["status"] == "changed"
    assert len(list((backup_env.work_dir / "config-backups").glob("*.tar"))) == 1
```

- [ ] **Step 2: Verify RED**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_diff.py -k stopped_disk`
Expected: FAIL because `diff_config_backups` is absent.

- [ ] **Step 3: Implement disk extraction and the runtime wrapper**

Add `ConfigDiffEngine.disk_source(node, work_dir, recipe)` using the existing
`_node_boot_disk`, `_resolve_node_image`, temporary directory, and its injected
`GuestfishRunner.extract`. Its constructor defaults to
`GuestfishProcessRunner()` and accepts `guestfish_runner` for tests. Convert
extracted payloads and provenance to `ConfigFileVersion`. Required missing
files raise the existing `file_missing`; optional missing files stay absent.

Add:

```python
def diff_config_backups(
    self, lab_data: dict[str, Any], node_id: int,
    left_archive: str, right_archive: str | None,
) -> dict[str, Any]:
    node = self._config_backup_node(lab_data, node_id)
    work_dir = self._work_dir(self._lab_id(lab_data), node_id)
    left = verified_backup_source(read_config_backup_archive(work_dir, left_archive))
    if right_archive is not None:
        right = verified_backup_source(read_config_backup_archive(work_dir, right_archive))
        return diff_sources(left, right)
    with self._node_lifecycle_lock(self._lab_id(lab_data), node_id):
        if self.is_node_running(self._lab_id(lab_data), node_id):
            raise ConfigBackupError("node_running", "Stop the node before comparing its disk.", status=409)
        recipe = _config_backup_recipe(node)
        right = ConfigDiffEngine().disk_source(node, work_dir, recipe)
        return diff_sources(left, right)
```

Factor the existing QEMU/type/recipe lookup into `_config_backup_node` and
`_config_backup_recipe`; preserve capture's 422 behavior. The runtime wrapper
routes remote nodes in Task 5.

- [ ] **Step 4: Verify GREEN and capture regressions**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_diff.py tests/test_node_config_backup.py`
Expected: all tests pass.

- [ ] **Step 5: Commit**

```bash
git add backend/app/services/node_config_diff.py backend/app/services/node_runtime_service.py backend/tests/test_node_config_diff.py
git commit -m "feat: diff a backup against a stopped disk (#767)"
```

### Task 5: Diff HTTP route, cluster query, scopes, and assistant denial

**Files:**
- Modify: `backend/app/routers/labs.py:3120-3300`
- Modify: `backend/app/services/cluster/agent_core.py:480-510`
- Modify: `backend/app/services/cluster/registry.py`
- Modify: `backend/app/services/cluster/agent_client.py`
- Modify: `backend/app/services/api_tokens.py:1079-1115`
- Modify: `backend/app/services/lab_assistant.py`
- Test: `backend/tests/test_node_config_diff.py`
- Test: `backend/tests/test_cluster_agent.py`
- Test: `backend/tests/test_api_tokens.py`
- Test: `backend/tests/test_mcp_api_get.py`

- [ ] **Step 1: Write failing route, remote, and scope tests**

Monkeypatch the runtime method for the route contract. Require both archive
names in one test, omit `right_archive` in another, and assert typed error
status mapping. Add a cluster query test asserting `config_backup_diff` args.

```python
def test_diff_route_contract(route_client, monkeypatch):
    monkeypatch.setattr(
        NodeRuntimeService, "diff_config_backups",
        lambda self, data, node_id, left, right: {
            "left": {"kind": "archive", "name": left},
            "right": {"kind": "disk"} if right is None else {"kind": "archive", "name": right},
            "files": [], "counts": {"added": 0, "removed": 0, "changed": 0, "unchanged": 0},
            "diff_digest": "a" * 64,
        },
    )
    response = route_client.post(
        "/api/labs/test.unl/nodes/7/config-backups/diff",
        json={"left_archive": "20261222T000000Z-stopped.tar"},
    )
    assert response.status_code == 200
    assert response.json()["data"]["right"]["kind"] == "disk"
```

- [ ] **Step 2: Verify RED**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_diff.py -k route`
Expected: 404 because the diff route is not registered.

- [ ] **Step 3: Implement route and delegation**

Add a strict body model with `left_archive` matching the archive-name regex,
optional `right_archive`, and `extra="forbid"`. Add
`POST /{lab_path:path}/nodes/{node_id}/config-backups/diff` with `LAB_ACCESS`,
threadpool/mutation cancellation, and `ConfigBackupError` mapping matching the
capture routes.

For remote placement, call `self._cluster().query("config_backup_diff", entry,
lab=lab_data, left_archive=left_archive, right_archive=right_archive)`. Add the
agent-core query and client/registry forwarding. Register POST diff under
`console:config`; add both diff and future restore route literals to the
assistant's denied route/capability table so configuration content cannot be
returned by assistant tools.

- [ ] **Step 4: Run route, cluster, and enumeration suites**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_diff.py tests/test_cluster_agent.py tests/test_api_tokens.py tests/test_mcp_api_get.py`
Expected: all pass; update route-enumeration expectations only with the new
literal routes and their intended scope.

- [ ] **Step 5: Commit**

```bash
git add backend/app/routers/labs.py backend/app/services/cluster backend/app/services/api_tokens.py backend/app/services/lab_assistant.py backend/tests/test_node_config_diff.py backend/tests/test_cluster_agent.py backend/tests/test_api_tokens.py backend/tests/test_mcp_api_get.py
git commit -m "feat: expose reviewed config diffs through the API (#767)"
```

## Phase 2: Crash-safe reviewed restore

### Task 6: Restore review projection and preview endpoint

**Files:**
- Modify: `backend/app/services/node_config_diff.py`
- Modify: `backend/app/services/node_runtime_service.py`
- Modify: `backend/app/routers/labs.py`
- Modify: `backend/app/schemas/lab_operations.py`
- Test: `backend/tests/test_node_config_diff.py`

- [ ] **Step 1: Write failing action, compatibility, and stale-digest tests**

Cover `create`, `replace`, `unchanged`, and `disk_only`; archive recipe versus
current recipe mismatch; template/image mismatch with and without
acknowledgement; crash-consistent warning; and changed current hash producing
a different review digest.

```python
def _review_node():
    return {"id": 7, "template": "vyos", "image": "vyos-test"}


def _review_recipe():
    return ConfigBackupRecipe(
        notes=None,
        files=(
            ConfigBackupFileSpec("/keep", optional=True),
            ConfigBackupFileSpec("/new"),
            ConfigBackupFileSpec("/same"),
        ),
    )


def _review_archive(recipe):
    files = {
        path: VerifiedBackupFile(
            path=path, member=f"files/{index}/payload", fs="/dev/sda3",
            disk_path=path, payload=payload,
        )
        for index, (path, payload) in enumerate((("/new", b"n"), ("/same", b"x")))
    }
    return VerifiedBackup(
        name="a.tar",
        manifest={
            "template": "vyos", "image": "vyos-test", "recipe": recipe.as_declared(),
        },
        manifest_sha256="a" * 64,
        files=files,
    )


def test_restore_review_never_turns_disk_only_into_delete():
    current = _source("disk", {"/keep": b"current", "/same": b"x"})
    recipe = _review_recipe()
    archive = _review_archive(recipe)
    review = build_restore_review(
        current, archive, node=_review_node(), recipe=recipe, acknowledge_mismatch=False,
    )
    actions = {entry["path"]: entry["action"] for entry in review["files"]}
    assert actions == {"/keep": "disk_only", "/new": "create", "/same": "unchanged"}
    assert review["executable"] is True
```

- [ ] **Step 2: Verify RED**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_diff.py -k restore_review`
Expected: import failure for `build_restore_review`.

- [ ] **Step 3: Implement canonical review and preview route**

Implement `build_restore_review(current, archive, node, recipe,
acknowledge_mismatch)` returning node/current/archive identity, actions,
warnings, `acknowledgement_required`, `executable`, and nullable
`review_digest`. Require exact declared recipe equality. Bind the digest to
canonical lab/node identity, recipe, acknowledgement, archive manifest digest,
and every current/archive hash. Never include payloads or diff lines.

Add runtime `review_config_backup_restore(lab_data, node_id, archive_name,
acknowledge_mismatch)` under the lifecycle lock with stopped/QEMU/recipe and
single-attached-disk guards. Add
`POST /{lab_path:path}/nodes/{node_id}/config-backups/{backup_name}/restore-review`
using the same route mapping as diff. Return `review_required` for a later
restore missing its digest and `stale_review` for a mismatch.

- [ ] **Step 4: Verify GREEN**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_diff.py tests/test_node_config_backup.py`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add backend/app/services/node_config_diff.py backend/app/services/node_runtime_service.py backend/app/routers/labs.py backend/app/schemas/lab_operations.py backend/tests/test_node_config_diff.py
git commit -m "feat: review exact config restore effects (#767)"
```

### Task 7: Confined crash-safe disk publication

**Files:**
- Modify: `backend/app/services/node_disk_ops.py:61-120,877-952`
- Modify: `backend/app/services/node_runtime_service.py` common QEMU start path
- Test: `backend/tests/test_node_disk_ops_journal.py`

- [ ] **Step 1: Write failing publication and crash-point tests**

Use plain files named `target.qcow2`, `.restore-stage.qcow2`, and
`.restore-rollback.qcow2`. Test success, failure before the first rename,
failure between target→rollback and stage→target, and recovery when stage is
missing. Validate that paths outside `work_dir` and symlink targets are refused.

```python
def test_recovery_completes_a_verified_stage_after_mid_publish_crash(tmp_path):
    target = tmp_path / "target.qcow2"
    stage = tmp_path / ".restore-stage.qcow2"
    rollback = tmp_path / ".restore-rollback.qcow2"
    rollback.write_bytes(b"original")
    stage.write_bytes(b"verified")
    _write_journal(tmp_path, {
        "kind": "config-restore", "phase": "publish",
        "target": target.name, "stage": stage.name, "rollback": rollback.name,
    })
    recover_disks_journal(tmp_path)
    assert target.read_bytes() == b"verified"
    assert not stage.exists()
    assert not rollback.exists()
    assert not (tmp_path / DISKS_JOURNAL).exists()
```

Add the inverse assertion (`original`) when both target and stage are absent
and rollback exists. Monkeypatch `os.replace` to stop after the first rename
for the crash-injection case.

- [ ] **Step 2: Verify RED**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_disk_ops_journal.py -k config_restore`
Expected: failures because the journal variant is rejected and no publication
helper exists.

- [ ] **Step 3: Implement publication and recovery**

Add `publish_config_restore(work_dir, target, staged)` and
`_recover_config_restore(work_dir, journal)`. Resolve and confine every path
to `work_dir`; reject symlinks and non-regular files. Use unique hidden stage
and rollback names, `os.replace`, and directory fsync. Write the journal before
the first rename, advance to `cleanup` only after the new target exists, and
return `restored` or `restored_cleanup_pending` explicitly.

Extend `_journal_valid`, `_recover`, and `recover_disks_journal` to dispatch
`kind == "config-restore"` before the existing layout-journal rules. Call
`recover_disks_journal(work_dir)` in the common QEMU start path before either
legacy or managed disk materialization. Add
`NodeDiskOperations.publish_config_restore(lab_data, node_id, staged)` to
resolve the #701 boot data file (managed `file_path`, legacy overlay), re-check
stopped state, and hold `_node_lifecycle_lock` around publication.

- [ ] **Step 4: Run all disk journal/API tests**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_disk_ops_journal.py tests/test_node_disks_api.py`
Expected: all existing and new recovery tests pass.

- [ ] **Step 5: Commit**

```bash
git add backend/app/services/node_disk_ops.py backend/app/services/node_runtime_service.py backend/tests/test_node_disk_ops_journal.py
git commit -m "feat: publish restored boot disks crash-safely (#767)"
```

### Task 8: Writable guestfish runner with metadata preservation

**Files:**
- Create: `backend/app/services/node_config_restore.py`
- Create: `backend/tests/test_node_config_restore.py`
- Modify: `backend/app/services/node_config_backup.py:394-403`

- [ ] **Step 1: Write failing script-contract tests**

Model the appliance with the existing `FakeGuestfishDisk` style. Assert the
command contains `--rw`, `--format=qcow2`, and only the staged path. Assert
`mount`, not `mount-ro`; upload to a sibling temporary path; `statns` before
replacement; `chown`/`chmod` after rename; explicit `0 0` and `600` for create;
and `exit` before any read-back session.

```python
def test_default_writer_uses_rw_only_on_stage_and_preserves_metadata(tmp_path, monkeypatch):
    appliance = FakeRestoreDisk(existing=True, uid=1000, gid=1000, mode=0o640)
    monkeypatch.setattr(restore_module.subprocess, "run", appliance.run)
    payload = tmp_path / "payload"
    payload.write_bytes(b"hostname restored\n")
    GuestfishRestoreProcessRunner().write(
        tmp_path / "stage.qcow2", "qcow2",
        [RestoreWrite(path="/config/config.boot", payload=payload, exists=True)],
    )
    assert appliance.commands[0][1:5] == ["--rw", "--format=qcow2", "-a", str(tmp_path / "stage.qcow2")]
    script = appliance.scripts[-1]
    assert any(line.startswith("chown 1000 1000 ") for line in script)
    assert any(line.startswith("chmod 640 ") for line in script)
    assert all("base.qcow2" not in arg for arg in appliance.commands[0])
```

Add wildcard-create ambiguity/no-candidate tests and a missing-parent test.

- [ ] **Step 2: Verify RED**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_restore.py -k default_writer`
Expected: import failure for the restore module.

- [ ] **Step 3: Implement the writer**

Define `RestoreWrite`, `ResolvedRestoreFile`, `GuestfishRestoreRunner`, and
`GuestfishRestoreProcessRunner(GuestfishProcessRunner)`. Reuse `_session` and
`_enumerate_mounts`. Change `_mount_script(mounts, read_only=True)` so the
existing capture output is unchanged and the writer passes `False` to emit
`mount`. Reuse `_resolve_wildcards` in a read-only session before opening the
write session.

Resolve every destination first. For each write use `statns`, `upload`,
`chown`, `chmod`, and `mv`; for a create use `chown 0 0` and `chmod 600`.
Do not use `-i`, guest console commands, `mkdir-p`, shell interpolation, or a
writable base/current disk argument. Missing guestfish remains 503; write
failures use `restore_write_failed` with status 500 and only the first stderr
line.

- [ ] **Step 4: Verify GREEN plus read-only capture regression**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_restore.py tests/test_node_config_backup.py -k 'writer or capture or download'`
Expected: all selected tests pass; capture scripts still contain `mount-ro`.

- [ ] **Step 5: Commit**

```bash
git add backend/app/services/node_config_restore.py backend/app/services/node_config_backup.py backend/tests/test_node_config_restore.py
git commit -m "feat: write config files only to staged disks (#767)"
```

### Task 9: Stage, write, close, and read-back verification

**Files:**
- Modify: `backend/app/services/node_config_restore.py`
- Test: `backend/tests/test_node_config_restore.py`

- [ ] **Step 1: Write failing staging and failure-atomicity tests**

Use a fake writer that edits a staged representation and a fake reader that
returns either the expected or a wrong hash. Snapshot the original target
bytes before calling. Assert stage deletion on every pre-publication failure.

```python
def test_hash_verification_failure_preserves_original_and_removes_stage(tmp_path):
    target = tmp_path / "disk.qcow2"
    target.write_bytes(b"original-qcow2")
    recipe = ConfigBackupRecipe(None, (ConfigBackupFileSpec("/config/config.boot"),))
    backup = VerifiedBackup(
        name="a.tar",
        manifest={"template": "vyos", "image": "vyos-test", "recipe": recipe.as_declared()},
        manifest_sha256="a" * 64,
        files={
            "/config/config.boot": VerifiedBackupFile(
                path="/config/config.boot", member="files/0/config.boot",
                fs="/dev/sda3", disk_path="/config/config.boot", payload=b"expected",
            )
        },
    )
    review = {
        "files": [{"path": "/config/config.boot", "action": "replace"}],
        "review_digest": "b" * 64,
    }
    engine = ConfigRestoreEngine(
        writer=FakeRestoreWriter(),
        reader=FakeGuestfish({"/config/config.boot": b"wrong"}),
        overlay_copier=_copy_overlay,
    )
    with pytest.raises(ConfigBackupError) as caught:
        engine.stage(
            work_dir=tmp_path, target=target, base_image=None,
            backup=backup, review=review,
        )
    assert caught.value.reason == "verification_failed"
    assert target.read_bytes() == b"original-qcow2"
    assert not list(tmp_path.glob(".config-restore-*"))
```

Add the no-existing-overlay case asserting `overlay_copier(stage, base_image)`
and a successful `StagedRestore` containing target/stage and resolved paths.

- [ ] **Step 2: Verify RED**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_restore.py -k verification`
Expected: FAIL because `ConfigRestoreEngine.stage` is absent.

- [ ] **Step 3: Implement staged restore**

Define:

```python
@dataclass(frozen=True)
class StagedRestore:
    work_dir: Path
    target: Path
    stage: Path
    files: tuple[ResolvedRestoreFile, ...]

    def cleanup(self) -> None:
        self.stage.unlink(missing_ok=True)
```

`ConfigRestoreEngine.stage` copies the existing target or creates a new overlay
from the base through the injected callable, writes only actionable review
entries, closes the writer, then calls the read-only extractor on the stage.
Compare every created/replaced file's bytes and SHA-256 with the verified
archive. Call `StagedRestore.cleanup()` on every exception. Do not publish in
this class.

- [ ] **Step 4: Verify GREEN**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_restore.py`
Expected: all writer and staging tests pass.

- [ ] **Step 5: Commit**

```bash
git add backend/app/services/node_config_restore.py backend/tests/test_node_config_restore.py
git commit -m "feat: verify staged config restores before publish (#767)"
```

### Task 10: Interactive restore orchestration and audit

**Files:**
- Modify: `backend/app/services/node_runtime_service.py`
- Modify: `backend/app/routers/labs.py`
- Modify: `backend/app/services/api_tokens.py`
- Test: `backend/tests/test_node_config_restore.py`
- Test: `backend/tests/test_api_tokens.py`

- [ ] **Step 1: Write failing end-to-end service and route tests**

Inject fake stage/publish collaborators. Cover happy path, stale review,
running, multi-disk, recipe mismatch, acknowledgement required, stage failure,
publication cleanup pending, and audit redaction.

```python
async def test_restore_route_publishes_only_the_reviewed_stage(route_client, monkeypatch, audit_events):
    monkeypatch.setattr(
        NodeRuntimeService, "restore_config_backup",
        lambda self, data, node_id, name, review_digest, acknowledge_mismatch: {
            "archive": name, "restored": ["replace"], "outcome": "restored",
        },
    )
    response = route_client.post(
        "/api/labs/test.unl/nodes/7/config-backups/20261222T000000Z-stopped.tar/restore",
        json={"review_digest": "b" * 64, "acknowledge_mismatch": False},
    )
    assert response.status_code == 200
    assert response.json()["data"]["outcome"] == "restored"
```

For the service test, modify the current source after review and assert 409
`stale_review` with no writer/publisher call. Serialize `audit_events` and
assert it contains archive/diff/review digests and counts but no `hostname`,
payload, or diff line.

- [ ] **Step 2: Verify RED**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_restore.py -k interactive`
Expected: 404/missing-method failures.

- [ ] **Step 3: Implement restore orchestration and route**

`restore_config_backup` must recompute review under the lifecycle lock,
compare the supplied digest, stage, then call the Task 7 publisher. Recheck
archive manifest digest and current recipe immediately before publication.
On stage failure, audit `failed` and re-raise; on publication result, audit
`restored` or `restored_cleanup_pending`. Return counts/digests only.

Add `POST /{lab_path:path}/nodes/{node_id}/config-backups/{backup_name}/restore`
with strict body fields `review_digest` and `acknowledge_mismatch=False`.
Require an interactive session; token behavior is added in Task 12. Emit
`node.config_backup_restore` through `audit_service.node_context`. Register
review and restore under `console:config`; keep interactive restore restricted
to sessions.

- [ ] **Step 4: Verify GREEN**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_restore.py tests/test_node_config_diff.py tests/test_api_tokens.py`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add backend/app/services/node_runtime_service.py backend/app/routers/labs.py backend/app/services/api_tokens.py backend/tests/test_node_config_restore.py backend/tests/test_api_tokens.py
git commit -m "feat: restore reviewed config into stopped nodes (#767)"
```

### Task 11: Cluster execution for disk diff and restore

**Files:**
- Modify: `backend/app/services/cluster/agent_core.py`
- Modify: `backend/app/services/cluster/agent_client.py`
- Modify: `backend/app/services/cluster/registry.py`
- Modify: `backend/app/services/node_runtime_service.py`
- Test: `backend/tests/test_node_config_restore.py`
- Test: `backend/tests/test_cluster_agent.py`
- Test: `backend/tests/test_cluster_api.py`

- [ ] **Step 1: Write failing remote review/restore tests**

Assert remote review uses `config_backup_restore_review`; remote restore uses
an operation action `config_restore` with archive name, review digest, and
acknowledgement; and remote outcomes propagate without payload text.

```python
def test_remote_restore_uses_compute_agent(backup_env, monkeypatch):
    entry = {"host_id": "compute-2", "node_id": 7}
    monkeypatch.setattr(NodeRuntimeService, "_routed", lambda self, data, node_id: entry)
    cluster = FakeCluster(restore_result={"outcome": "restored", "files": 1})
    monkeypatch.setattr(NodeRuntimeService, "_cluster", lambda self: cluster)
    result = NodeRuntimeService().restore_config_backup(
        backup_env.lab_data, 7, "20261222T000000Z-stopped.tar", "b" * 64, False,
    )
    assert cluster.calls[-1][0] == "config_restore"
    assert result["outcome"] == "restored"
```

- [ ] **Step 2: Verify RED**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_restore.py -k remote`
Expected: missing query/action failures.

- [ ] **Step 3: Implement agent query/action and registry/client methods**

Add `config_backup_restore_review` to agent-core queries and `config_restore`
to `_ACTIONS`. The action invokes local runtime restore and puts only the
manifest/digest/count result in the operation outcome. Extend client execute
timeout to 900 seconds for `config_restore`. Add registry methods and runtime
`_routed` branches. Map `ConfigBackupError` to `ClusterError(reason, message,
status)` exactly as capture does.

- [ ] **Step 4: Verify GREEN**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_cluster_agent.py tests/test_cluster_api.py tests/test_node_config_restore.py -k 'cluster or remote or restore'`
Expected: all selected tests pass.

- [ ] **Step 5: Commit**

```bash
git add backend/app/services/cluster backend/app/services/node_runtime_service.py backend/tests/test_cluster_agent.py backend/tests/test_cluster_api.py backend/tests/test_node_config_restore.py
git commit -m "feat: run config restore on the compute host (#767)"
```

### Task 12: Token request, signed-in decision, apply, and replay

**Files:**
- Create: `backend/app/routers/lab_config_restore_approvals.py`
- Modify: `backend/app/schemas/lab_operations.py`
- Modify: `backend/app/routers/lab_operations.py:600-601`
- Modify: `backend/app/routers/labs.py` restore route token branch
- Modify: `backend/app/services/api_tokens.py`
- Test: `backend/tests/test_node_config_restore.py`
- Test: `backend/tests/test_api_tokens.py`
- Test: `backend/tests/test_mcp_api_get.py`

- [ ] **Step 1: Write failing lifecycle, binding, and redaction tests**

Mirror wipe's auth fixtures and cover: token request 201; session decision;
token apply; repeated apply replay; pending/denied/expired/stale/concurrent
409; wrong token/account 404/403; lab revision/node identity/archive/current
hash/running changes making approval stale; no writer on any refusal.

```python
async def test_token_restore_requires_signed_in_approval(token_client, route_client, monkeypatch):
    response = await token_client.post(
        "/api/labs/test.unl/nodes/7/config-backups/20261222T000000Z-stopped.tar/restore",
        json={"acknowledge_mismatch": False},
    )
    assert response.status_code == 201
    approval = response.json()["data"]
    assert approval["state"] == "pending"
    assert approval["review_digest"]
    assert "payload" not in response.text
```

Add a decision call to `/api/labs/_/config-restore-approvals/{id}/decision`,
then apply through the node `apply-restore` route with only `approval_id`.
Assert the recorded result replays with `replayed=True` and only one publisher
call.

- [ ] **Step 2: Verify RED**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_restore.py -k approval`
Expected: missing routes/store failures.

- [ ] **Step 3: Implement focused approval store and routes**

Follow `lab_approvals.py` constants and state transitions without changing the
wipe store. Use strict Pydantic models for restore approval, decision, response,
and list. Store actor, credential/token id, lab path/id/revision, node identity,
archive name/manifest digest, recipe, review digest, acknowledgement, stopped
observation, expiry, and apply result. Use ten-minute expiry, 500-record bound,
50-record list, and one-hour terminal retention.

Mount routes ahead of the labs catch-all by importing the new module at the
same seam as `lab_approvals`. The token branch of the interactive restore route
creates an approval; the signed-in global list/decision routes reject tokens.
`apply-restore` requires the requesting token, recomputes review before
execution, records response/outcome, and supports replay. Audit request,
decision, stale, and applied events with IDs/digests/counts only.

- [ ] **Step 4: Run approval and route-enumeration tests**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_node_config_restore.py tests/test_api_tokens.py tests/test_mcp_api_get.py`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add backend/app/routers/lab_config_restore_approvals.py backend/app/routers/lab_operations.py backend/app/routers/labs.py backend/app/schemas/lab_operations.py backend/app/services/api_tokens.py backend/tests/test_node_config_restore.py backend/tests/test_api_tokens.py backend/tests/test_mcp_api_get.py
git commit -m "feat: require signed-in approval for token restore (#767)"
```

## Phase 3: Browser, docs, and full verification

### Task 13: Typed client, archive list, and comparison dialog

**Files:**
- Create: `frontend/src/lib/services/configBackups.ts`
- Create: `frontend/src/lib/components/canvas/ConfigBackupsDialog.svelte`
- Create: `frontend/src/lib/components/canvas/ConfigBackupsDialog.test.ts`
- Modify: `frontend/src/lib/components/canvas/TopologyCanvas.svelte`
- Modify: `frontend/src/lib/types/index.ts` only if shared DTOs belong there

- [ ] **Step 1: Write failing list, compare, direction, and truncation tests**

```typescript
it('compares the selected baseline with the current stopped disk', async () => {
  listConfigBackups.mockResolvedValue([BACKUP_A, BACKUP_B]);
  diffConfigBackups.mockResolvedValue(DIFF_WITH_DISK);
  render(ConfigBackupsDialog, { labId: 'test.unl', node: STOPPED_NODE, open: true });
  await fireEvent.click(await screen.findByRole('button', { name: 'Compare with disk' }));
  expect(diffConfigBackups).toHaveBeenCalledWith('test.unl', 7, BACKUP_A.name, null);
  expect(await screen.findByText('changed')).toBeInTheDocument();
  expect(screen.getByText('Diff truncated')).toBeInTheDocument();
});
```

Add archive/archive direction, empty list, load failure, download link, and
running-node disabled disk comparison tests. Mock the new service module, not
global fetch.

- [ ] **Step 2: Verify RED**

Run:
`npx vitest run src/lib/components/canvas/ConfigBackupsDialog.test.ts`
Expected: module-not-found for the dialog/service.

- [ ] **Step 3: Implement service and focused dialog**

Define `ConfigBackupSummary`, `ConfigDiffResponse`, and functions:

```typescript
export function diffConfigBackups(
  labId: string, nodeId: number, leftArchive: string, rightArchive: string | null
) {
  return apiRequest<ConfigDiffResponse>(
    `/labs/${encodeLabId(labId)}/nodes/${nodeId}/config-backups/diff`,
    { method: 'POST', body: { left_archive: leftArchive, right_archive: rightArchive } }
  ).then((response) => response.data);
}
```

Use the project's existing lab-path encoder; if `api.ts` exports none, keep the
same inline encoding used by `TopologyCanvas`. Implement list/download/compare
in the dialog with accessible selects, status counts, provenance, and
`<pre>` bounded diffs. Add **Config backups…** to the node menu only when
`config_capabilities.snapshot === 'disk'`; mount the dialog and keep API logic
out of `TopologyCanvas`.

- [ ] **Step 4: Run component and affected canvas tests**

Run:
`npx vitest run src/lib/components/canvas/ConfigBackupsDialog.test.ts src/lib/components/canvas/TopologyCanvas.test.ts`
Expected: all selected tests pass. If canvas behavior is covered in another
test file, run that file explicitly as well.

- [ ] **Step 5: Commit**

```bash
git add frontend/src/lib/services/configBackups.ts frontend/src/lib/components/canvas/ConfigBackupsDialog.svelte frontend/src/lib/components/canvas/ConfigBackupsDialog.test.ts frontend/src/lib/components/canvas/TopologyCanvas.svelte frontend/src/lib/types/index.ts
git commit -m "feat: compare node config backups in the canvas (#767)"
```

### Task 14: Restore review UI and token approval surfacing

**Files:**
- Modify: `frontend/src/lib/services/configBackups.ts`
- Modify: `frontend/src/lib/components/canvas/ConfigBackupsDialog.svelte`
- Modify: `frontend/src/lib/components/canvas/ConfigBackupsDialog.test.ts`
- Create: `frontend/src/lib/components/profile/LabApprovalPanel.test.ts`
- Modify: `frontend/src/lib/components/profile/LabApprovalPanel.svelte`
- Modify: `frontend/src/lib/components/profile/LabApprovals.svelte`

- [ ] **Step 1: Write failing review/acknowledgement/stale/approval tests**

Cover stopped-only restore, crash-consistency warning, mismatch review with
`executable=false`, second review with acknowledgement, restore submission
with returned digest, stale-review refresh, and profile summary with archive
name/digest and no payload.

```typescript
it('requires mismatch acknowledgement before restore can execute', async () => {
  reviewConfigBackupRestore
    .mockResolvedValueOnce({ ...REVIEW_MISMATCH, executable: false, review_digest: null })
    .mockResolvedValueOnce({ ...REVIEW_MISMATCH, executable: true, review_digest: 'b'.repeat(64) });
  render(ConfigBackupsDialog, { labId: 'test.unl', node: STOPPED_NODE, open: true });
  await fireEvent.click(await screen.findByRole('button', { name: 'Restore…' }));
  await fireEvent.click(screen.getByRole('checkbox', { name: /template or image changed/i }));
  expect(reviewConfigBackupRestore).toHaveBeenLastCalledWith(
    'test.unl', 7, BACKUP_A.name, true
  );
  expect(screen.getByRole('button', { name: 'Restore configuration' })).toBeEnabled();
});
```

- [ ] **Step 2: Verify RED**

Run:
`npx vitest run src/lib/components/canvas/ConfigBackupsDialog.test.ts src/lib/components/profile/LabApprovalPanel.test.ts`
Expected: missing buttons/summary failures.

- [ ] **Step 3: Implement review and approval UI**

Add typed `reviewConfigBackupRestore` and `restoreConfigBackup` client calls.
The dialog requests review on Restore, shows create/replace/unchanged and
`disk_only` as informational, and disables confirmation until executable.
On `stale_review`, discard the old digest and reload the review. On success,
close the review, show the outcome, and dispatch a node/disk refresh event.

Add `restore` to `operationInfo` with path `config-restore-approvals`; render
optional `archive`, `review_digest`, `consistency`, `actions`, and mismatch
fields in `LabApprovalPanel`. Mount `<LabApprovalPanel operation="restore" />`
in `LabApprovals.svelte`.

- [ ] **Step 4: Run UI tests, check, and build**

Run:
`npx vitest run src/lib/components/canvas/ConfigBackupsDialog.test.ts src/lib/components/profile/LabApprovalPanel.test.ts && npm run check && npm run build`
Expected: tests pass, Svelte/TypeScript check exits 0, production build exits
0.

- [ ] **Step 5: Commit**

```bash
git add frontend/src/lib/services/configBackups.ts frontend/src/lib/components/canvas/ConfigBackupsDialog.svelte frontend/src/lib/components/canvas/ConfigBackupsDialog.test.ts frontend/src/lib/components/profile
git commit -m "feat: review config restore effects in the UI (#767)"
```

### Task 15: Document diff, restore, ownership, approval, and recovery

**Files:**
- Modify: `docs/reference/node-config-backup.md`
- Modify: `docs/user-guides/lab-lifecycle.md`
- Modify: `AGENTS.md` live-check section (gitignored; do not commit)
- Test: `backend/tests/test_docs_api_paths.py`

- [ ] **Step 1: Add failing route-literal coverage expectations**

Run the existing docs API-path test after adding the intended new route
literals to the reference; it must pass because Tasks 5–12 already registered
them. Add a small assertion to `test_docs_api_paths.py` only if a route
placeholder form is not already normalized correctly.

- [ ] **Step 2: Run the docs route test before editing**

Run:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_docs_api_paths.py`
Expected: PASS on current docs; use this as the baseline for detecting a typo
in newly documented paths.

- [ ] **Step 3: Write the operator contract**

Document left-baseline/right-candidate direction, added/removed semantics,
64-KiB/200-line bounds, stopped-only disk diff, create/replace/unchanged
restore actions, disk-only preservation, crash-consistency and mismatch
warnings, existing uid/gid/mode preservation, created `root:root 0600`,
required downtime, token approval, stale reviews, crash recovery, and
`restored_cleanup_pending`. Include the exact new API paths and the VyOS
A/B/restore-A workflow. Update the gitignored `AGENTS.md` live-check note with
the same generic host verification steps.

- [ ] **Step 4: Run docs checks**

Run from the worktree root:
`NOVA_VE_DOCS_DENYLIST=~/.config/nova-ve/docs-denylist.txt python3 scripts/check_docs.py`
Then from `backend/`:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q tests/test_docs_api_paths.py tests/test_check_docs.py`
Expected: documentation checks pass; all doc tests pass.

- [ ] **Step 5: Commit tracked docs only**

```bash
git add docs/reference/node-config-backup.md docs/user-guides/lab-lifecycle.md backend/tests/test_docs_api_paths.py
git commit -m "docs: describe config diff and reviewed restore (#767)"
```

### Task 16: Independent review, full suites, PR, deploy, and live proof

**Files:**
- Review all committed changes with `git diff origin/main...HEAD`.
- Create only disposable host test artifacts; remove them after verification.

- [ ] **Step 1: Run local full verification**

From `backend/`:
`/Users/fahad/code/nova-ve/backend/.venv/bin/python -m pytest -q`
From `frontend/`:
`npm run check && npx vitest run && npm run build`
From the worktree root:
`NOVA_VE_DOCS_DENYLIST=~/.config/nova-ve/docs-denylist.txt python3 scripts/check_docs.py`
Expected: no new failures. The known local macOS
`test_console_proxy_diagnostics.py::test_console_proxy_exits_when_the_watched_process_exits`
failure may remain; CI must be fully green. Record actual counts.

- [ ] **Step 2: Obtain independent code review and resolve findings**

Dispatch a separate reviewer under the project's dev-lane rule. Provide the
spec, plan, full diff, and test results. Require focused review of archive
bounds, writable disk arguments, review/approval binding, crash recovery,
cluster routing, configuration-text redaction, and UI stale-review behavior.
Add regression tests and fix every actionable finding before the PR.

- [ ] **Step 3: Rebase, push, and open the PR**

```bash
git fetch origin
git rebase origin/main
git push -u origin feat/config-diff-restore-767
gh pr create --title "Add T3 config diff and reviewed restore (#767)" --body "Closes #767. Implements the approved spec and verification plan."
gh pr checks --watch
```

Expected: backend, frontend, build, and docs checks report green. Merge only
when the user requests it, using the full head-SHA guard.

- [ ] **Step 4: Deploy and run the disposable VyOS A/B/restore-A proof**

After merge, follow `AGENTS.md` deployment checks. On the test host create a
`zz-` lab and a stopped VyOS node. Save config A with a unique hostname,
capture A, save config B with another hostname, capture B, and capture a
running crash-consistent B. Verify archive/archive and archive/stopped-disk
diffs. Review and restore stopped-clean A; start the node and verify hostname
A through the console. Stop, restore crash-consistent B, start, and verify
hostname B. Inject a read-back hash failure in a hermetic test only; do not
corrupt the shared host's images.

Read back base-image SHA-256 before/after, manifest and audit digests, zero
`.config-restore-*` scratch files after cleanup, and successful startup
recovery in the crash-injection tests. Delete the disposable lab, its lock,
and scratch artifacts.

- [ ] **Step 5: Close the lane**

Confirm issue #767 closes as COMPLETED after merge, post live evidence, sync
main with `git fetch origin && git merge --ff-only origin/main`, remove only
`nova-ve-wt-767` and its local/remote branches, and report exact test counts,
live results, and any deferred follow-up.
