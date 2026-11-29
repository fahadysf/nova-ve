# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Copying base images and user templates to the host that needs them (#436).

Only immutable inputs travel. Writable node disks never do. An image file that
exists on the target with different content is a conflict, not something to
overwrite: running nodes may use it as a backing file. IOL licence files stay
on the host they were installed on.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, BinaryIO, Iterable

from app.config import get_settings
from app.services.cluster.protocol import ClusterError

ROOTS = ("images", "templates")
_digest_cache: dict[tuple[str, int, int], str] = {}
_digest_lock = threading.Lock()


def root_path(root: str) -> Path:
    settings = get_settings()
    if root == "images":
        return Path(settings.IMAGES_DIR)
    if root == "templates":
        return Path(settings.USER_TEMPLATES_DIR)
    raise ClusterError("invalid_request", "Unknown artifact root.", status=400)


def safe_path(root: str, relative: str) -> Path:
    parts = Path(str(relative)).parts
    if not parts or Path(relative).is_absolute() or any(p in ("..", ".", "") or "\0" in p for p in parts):
        raise ClusterError("invalid_request", "Invalid artifact path.", status=400)
    base = root_path(root).resolve()
    target = (base / Path(*parts))
    # A symlinked directory must not carry a write outside the root.
    if not target.parent.resolve().is_relative_to(base):
        raise ClusterError("invalid_request", "Artifact path leaves its root.", status=400)
    return target


def file_digest(path: Path) -> str:
    info = path.stat()
    key = (str(path), info.st_size, info.st_mtime_ns)
    with _digest_lock:
        cached = _digest_cache.get(key)
    if cached:
        return cached
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    with _digest_lock:
        _digest_cache[key] = digest.hexdigest()
    return digest.hexdigest()


def image_files(node: dict[str, Any]) -> list[str]:
    """Paths under the images root that this host would use to start ``node``.

    Empty when the image is not available here. Docker images are handled by
    reference, see :func:`docker_image_id`.
    """
    images = root_path("images")
    kind = str(node.get("type") or "")
    name = str(node.get("image") or "").strip()
    found: list[Path] = []
    try:
        if kind == "qemu" and name:
            directory = safe_path("images", f"qemu/{name}")
            if directory.is_dir():
                found = sorted(p for p in directory.rglob("*") if p.is_file())
                if not any(p.suffix in (".qcow2", ".iso") for p in found):
                    found = []
        elif kind in ("iol", "iou"):
            from app.services.runtime.iol import IolLauncher

            found = [IolLauncher.resolve_image(node, images / "iol")]
        elif kind == "dynamips":
            from app.services.node_runtime_service import NodeRuntimeService
            from app.services.runtime.dynamips import DynamipsLauncher

            template = NodeRuntimeService()._dynamips_template_for_node(node)
            found = [DynamipsLauncher._resolve_image_path(template)]
    except ClusterError:
        raise
    except Exception:  # noqa: BLE001 - every resolver failure means "not here"
        return []
    relative = []
    for path in found:
        try:
            relative.append(path.relative_to(images).as_posix())
        except ValueError:
            return []
    return relative


def template_files(node: dict[str, Any]) -> list[str]:
    """Operator-defined templates for the node's runtime."""
    base = root_path("templates")
    kind = str(node.get("type") or "")
    if not base.is_dir() or not kind:
        return []
    return sorted(
        p.relative_to(base).as_posix()
        for p in base.rglob("*")
        if p.is_file() and kind in p.relative_to(base).parts[:-1]
        or p.is_file() and p.parent == base
    )


def manifest(files: Iterable[tuple[str, str]]) -> list[dict[str, Any]]:
    entries = []
    for root, relative in files:
        path = safe_path(root, relative)
        entries.append(
            {"root": root, "path": relative, "size": path.stat().st_size, "sha256": file_digest(path)}
        )
    return entries


def missing(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    wanted = []
    for entry in entries:
        path = safe_path(str(entry.get("root")), str(entry.get("path")))
        if not path.is_file():
            wanted.append(entry)
        elif path.stat().st_size != entry["size"] or file_digest(path) != entry["sha256"]:
            if entry["root"] == "images":
                raise ClusterError(
                    "image_conflict",
                    f"The target host holds a different file at images/{entry['path']}.",
                )
            wanted.append(entry)
    return wanted


def receive(root: str, relative: str, sha256: str, chunks: Iterable[bytes]) -> None:
    """Write one artifact atomically, accepting it only if its digest matches."""
    target = safe_path(root, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=".incoming-")
    digest = hashlib.sha256()
    try:
        with os.fdopen(descriptor, "wb") as handle:
            for chunk in chunks:
                digest.update(chunk)
                handle.write(chunk)
        if digest.hexdigest() != sha256:
            raise ClusterError("transfer_failed", "The transferred artifact failed verification.")
        os.chmod(temporary, 0o644)
        if root == "images" and target.exists():
            if file_digest(target) != sha256:
                raise ClusterError("image_conflict", f"A different file already exists at images/{relative}.")
            return
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)


# -- docker ----------------------------------------------------------------


def _docker(*args: str) -> list[str]:
    from app.services.node_runtime_service import NodeRuntimeService

    binary = NodeRuntimeService._resolve_binary("docker")
    if not binary:
        raise ClusterError("incompatible_runtime", "Docker is not installed on this host.")
    return [binary, "--host", get_settings().DOCKER_HOST, *args]


def docker_image_id(reference: str) -> str | None:
    if not reference or reference.startswith("-"):
        return None
    try:
        result = subprocess.run(
            _docker("image", "inspect", "--format", "{{.Id}}", reference),
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired, ClusterError):
        return None
    return result.stdout.strip() or None if result.returncode == 0 else None


def docker_save(reference: str) -> BinaryIO:
    """Export an image to an anonymous temporary file."""
    if not reference or reference.startswith("-"):
        raise ClusterError("missing_image", "Invalid image reference.")
    handle = tempfile.TemporaryFile()
    result = subprocess.run(_docker("save", reference), stdout=handle, stderr=subprocess.PIPE, timeout=1800)
    if result.returncode:
        handle.close()
        raise ClusterError("missing_image", f"Could not export Docker image {reference}.")
    handle.seek(0)
    return handle


def docker_load(chunks: Iterable[bytes]) -> None:
    with tempfile.NamedTemporaryFile() as handle:
        for chunk in chunks:
            handle.write(chunk)
        handle.flush()
        result = subprocess.run(
            _docker("load", "--input", handle.name), capture_output=True, text=True, timeout=1800
        )
    if result.returncode:
        raise ClusterError("transfer_failed", "The target host could not load the Docker image.")
