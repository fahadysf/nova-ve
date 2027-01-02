# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""The controller's typed view of a compute host, local or remote (#436)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import ssl
import tempfile
import time
from typing import Any, BinaryIO, Callable

import httpx

from app.services.cluster import artifacts
from app.services.cluster.agent_core import AgentCore
from app.services.cluster.pki import agent_server_name
from app.services.cluster.protocol import ClusterError, HostUnreachable


# Largest PCAP any capture may return; the host enforces the same bound.
CAPTURE_MAX_BYTES = 16 * 1024 * 1024
_CAPTURE_DEFAULT_BYTES = 8 * 1024 * 1024
_CAPTURE_MAX_DURATION_S = 60
_MAX_ERROR_BYTES = 64 * 1024
# A recovery archive is verified on the host at MAX_ARCHIVE_BYTES; the stream
# answers with a small slack so a tampered or broken host cannot make the
# controller spool an unbounded download.
_NVRAM_STREAM_MAX_BYTES = 100 * 1024 * 1024 + (1 << 20)

Progress = Callable[[int, int], None]


def _nvram_operation_body(
    action: str,
    *,
    name: str | None = None,
    label: str | None = None,
    left: str | None = None,
    right: str | None = None,
    review_digest: str | None = None,
    acknowledge_mismatch: bool = False,
) -> dict[str, Any]:
    """Exactly the fields the agent accepts; unset options stay absent."""
    body: dict[str, Any] = {"action": action}
    for key, value in (
        ("name", name), ("label", label), ("left", left),
        ("right", right), ("review_digest", review_digest),
    ):
        if value is not None:
            body[key] = value
    if acknowledge_mismatch:
        body["acknowledge_mismatch"] = True
    return body


def _counted(handle: BinaryIO, report: Callable[[int], None]):
    while chunk := handle.read(1 << 20):
        yield chunk
        report(len(chunk))


class LocalAgent:
    """The controller's own host, through the same contract, in process."""

    def __init__(self, host_id: str, core: AgentCore) -> None:
        self.host_id = host_id
        self.core = core
        self.status = core.status
        self.inventory = core.inventory
        self.operation = core.operation
        self.execute = core.execute
        self.query = core.query
        self.open_iol_snapshot = core.open_iol_snapshot
        self.open_config_snapshot = core.open_config_snapshot
        self.resolve_image = core.resolve_image
        self.capture = core.capture

    def nvram_recovery_operation(
        self, lab: dict[str, Any], entry: dict[str, Any], action: str, **kwargs: Any
    ) -> dict[str, Any]:
        body = _nvram_operation_body(action, **kwargs)
        return self.core.nvram_recovery_operation(entry["lab_id"], int(entry["node_id"]), body)

    def open_nvram_recovery_point(
        self, lab: dict[str, Any], entry: dict[str, Any], name: str
    ) -> tuple[BinaryIO, str]:
        return self.core.open_nvram_recovery_point(
            entry["lab_id"], int(entry["node_id"]), name
        )

    def sync_artifacts(self, entries: list[dict[str, Any]], progress: Progress | None = None) -> int:
        return 0

    def network(self, action: str, intent: dict[str, Any], *, release: bool = False) -> dict[str, Any]:
        return self.core.network(action, intent, self.host_id, release=release)


class RemoteAgent:
    def __init__(self, host_id: str, address: str, port: int, context: ssl.SSLContext) -> None:
        self.host_id = host_id
        netloc = f"[{address}]" if ":" in address else address
        self.base_url = f"https://{netloc}:{port}/v1"
        self.context = context

    def _request(self, method: str, path: str, *, timeout: float = 15, **kwargs: Any) -> httpx.Response:
        try:
            with httpx.Client(verify=self.context, timeout=httpx.Timeout(timeout, connect=5),
                              trust_env=False) as client:
                response = client.request(
                    method, self.base_url + path,
                    headers={"X-Nova-Host-Id": self.host_id},
                    # The certificate must name this host id, wherever it listens.
                    extensions={"sni_hostname": agent_server_name(self.host_id)},
                    **kwargs,
                )
        except (httpx.HTTPError, OSError) as exc:
            raise HostUnreachable(f"The compute host did not answer ({type(exc).__name__}).") from exc
        if response.status_code >= 400:
            try:
                body = response.json()
                reason, message = body["reason"], body["message"]
            except (ValueError, KeyError, TypeError):
                raise HostUnreachable(f"The compute host failed with HTTP {response.status_code}.") from None
            raise ClusterError(reason, message, status=response.status_code)
        return response

    def status(self) -> dict[str, Any]:
        return self._request("GET", "/status").json()

    def inventory(self) -> list[dict[str, Any]]:
        return self._request("GET", "/inventory", timeout=60).json()["runtimes"]

    def operation(self, operation_id: str) -> dict[str, Any]:
        return self._request("GET", f"/operations/{operation_id}").json()

    def execute(self, request: dict[str, Any]) -> dict[str, Any]:
        action = request.get("action")
        if action in ("start", "iol_snapshot", "config_backup", "config_restore"):
            timeout = 900
        elif action in ("prestop", "stop", "wipe"):
            lab = request.get("lab") or {}
            nodes = lab.get("nodes") or {}
            node = nodes.get(str(request.get("node_id"))) if isinstance(nodes, dict) else None
            node_type = node.get("type") if isinstance(node, dict) else None
            timeout = 900 if node_type in (None, "", "qemu") else 180
        else:
            timeout = 180
        return self._request("POST", "/operations", json=request, timeout=timeout).json()

    def query(self, name: str, lab_id: str, node_id: int, args: dict[str, Any]) -> Any:
        body = {"name": name, "lab_id": lab_id, "node_id": node_id, "args": args}
        timeout = 2 if name == "qemu_guest_agent_status" else 15
        return self._request("POST", "/query", json=body, timeout=timeout).json()["result"]

    def open_iol_snapshot(self, lab: dict[str, Any], node_id: int) -> BinaryIO:
        return self._stream_binary("/snapshot", {"lab": lab, "node_id": node_id})

    def open_config_snapshot(self, lab: dict[str, Any], node_id: int) -> BinaryIO:
        return self._stream_binary("/config-snapshot", {"lab": lab, "node_id": node_id})

    def open_config_backup(self, lab: dict[str, Any], node_id: int, name: str) -> BinaryIO:
        return self._stream_binary(
            "/config-backup", {"lab": lab, "node_id": node_id, "name": name}
        )

    def nvram_recovery_operation(
        self, lab: dict[str, Any], entry: dict[str, Any], action: str, **kwargs: Any
    ) -> dict[str, Any]:
        body = _nvram_operation_body(action, **kwargs)
        return self._request(
            "POST", f"/nvram-recovery/{entry['lab_id']}/{int(entry['node_id'])}",
            json=body, timeout=120,
        ).json()

    def open_nvram_recovery_point(
        self, lab: dict[str, Any], entry: dict[str, Any], name: str
    ) -> tuple[BinaryIO, str]:
        handle, headers = self._stream_binary(
            f"/nvram-recovery/{entry['lab_id']}/{int(entry['node_id'])}/download",
            {"name": name}, with_headers=True, limit=_NVRAM_STREAM_MAX_BYTES,
        )
        filename = _filename_from_disposition(
            headers.get("content-disposition"),
            f"node-{int(entry['node_id'])}-nvram-recovery-{name}",
        )
        return handle, filename

    def _stream_binary(
        self, path: str, body: dict[str, Any], *, with_headers: bool = False,
        limit: int | None = None,
    ) -> BinaryIO | tuple[BinaryIO, dict[str, str]]:
        # Spooled to disk as it arrives, never held in memory.
        handle = tempfile.TemporaryFile()
        received = 0
        try:
            with httpx.Client(verify=self.context, timeout=httpx.Timeout(600, connect=5),
                              trust_env=False) as client, client.stream(
                "POST", self.base_url + path, json=body,
                headers={"X-Nova-Host-Id": self.host_id},
                extensions={"sni_hostname": agent_server_name(self.host_id)},
            ) as response:
                if response.status_code >= 400:
                    error_body = b""
                    for chunk in response.iter_bytes():
                        error_body += chunk
                        if len(error_body) > _MAX_ERROR_BYTES:
                            break
                    raise self._refusal(response.status_code, error_body)
                headers = dict(response.headers)
                for chunk in response.iter_bytes():
                    received += len(chunk)
                    if limit is not None and received > limit:
                        raise ClusterError(
                            "stream_too_large", "The compute host sent more data than allowed.",
                            status=502,
                        )
                    handle.write(chunk)
        except (httpx.HTTPError, OSError) as exc:
            handle.close()
            raise HostUnreachable(f"The compute host did not answer ({type(exc).__name__}).") from exc
        except BaseException:
            handle.close()
            raise
        handle.seek(0)
        if with_headers:
            return handle, headers
        return handle

    @staticmethod
    def _refusal(status: int, body: bytes) -> ClusterError:
        try:
            error = json.loads(body)
            return ClusterError(str(error["reason"]), str(error["message"]), status=status)
        except (ValueError, KeyError, TypeError):
            return HostUnreachable(f"The compute host failed with HTTP {status}.")

    async def capture(
        self, lab: dict[str, Any], node_id: int, interface_index: int, limits: dict[str, Any],
    ) -> dict[str, Any]:
        # Asynchronous so that cancelling the caller closes the connection and
        # thereby stops the capture on the host.
        body = {"lab": lab, "node_id": node_id, "interface_index": interface_index, "limits": limits}
        requested = limits.get("max_bytes")
        cap = min(requested, CAPTURE_MAX_BYTES) if type(requested) is int and requested > 0 \
            else _CAPTURE_DEFAULT_BYTES

        async def receive() -> tuple[bytes, dict[str, str]]:
            async with httpx.AsyncClient(
                verify=self.context, timeout=httpx.Timeout(90, connect=5), trust_env=False
            ) as client, client.stream(
                "POST", self.base_url + "/capture", json=body,
                headers={"X-Nova-Host-Id": self.host_id},
                extensions={"sni_hostname": agent_server_name(self.host_id)},
            ) as response:
                failed = response.status_code >= 400
                limit = _MAX_ERROR_BYTES if failed else cap
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data += chunk
                    if len(data) > limit:
                        raise ClusterError(
                            "capture_failed", "The compute host sent more data than allowed.",
                            status=502,
                        )
                if failed:
                    raise self._refusal(response.status_code, bytes(data))
                return bytes(data), dict(response.headers)

        try:
            # The whole exchange is bounded, however slowly the bytes arrive.
            data, received = await asyncio.wait_for(receive(), _CAPTURE_MAX_DURATION_S + 60)
        except (httpx.HTTPError, OSError, asyncio.TimeoutError) as exc:
            raise HostUnreachable(f"The compute host did not answer ({type(exc).__name__}).") from exc
        # Only capture metadata is passed on; the file name is chosen here.
        headers = {
            name: value for name, value in received.items()
            if name.lower().startswith("x-capture-")
        }
        filename = f"node{int(node_id)}-if{int(interface_index)}-{int(time.time())}.pcap"
        return {"pcap": data, "filename": filename, "headers": headers}

    def resolve_image(self, node: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/images/resolve", json={"node": node}, timeout=60).json()

    def sync_artifacts(self, entries: list[dict[str, Any]], progress: Progress | None = None) -> int:
        """Send the files the host lacks; returns how many were transferred."""
        if not entries:
            return 0
        wanted = self._request(
            "POST", "/artifacts/check", json={"entries": entries}, timeout=900
        ).json()["missing"]
        total, sent = sum(int(entry.get("size") or 0) for entry in wanted), 0

        def report(count: int) -> None:
            nonlocal sent
            sent += count
            if progress and total:
                progress(min(sent, total), total)

        for entry in wanted:
            path = artifacts.safe_path(entry["root"], entry["path"])
            with path.open("rb") as handle:
                self._request(
                    "PUT", f"/artifacts/{entry['root']}",
                    params={"path": entry["path"], "sha256": entry["sha256"]},
                    content=_counted(handle, report), timeout=900,
                )
        return len(wanted)

    def send_docker_image(self, handle: BinaryIO, progress: Progress | None = None) -> None:
        total, sent = os.fstat(handle.fileno()).st_size, 0

        def report(count: int) -> None:
            nonlocal sent
            sent += count
            if progress and total:
                progress(min(sent, total), total)

        self._request("PUT", "/docker/images", content=_counted(handle, report), timeout=1800)

    def network(self, action: str, intent: dict[str, Any], *, release: bool = False) -> dict[str, Any]:
        body = {"intent": intent, "release": release}
        return self._request("POST", f"/networks/{action}", json=body, timeout=120).json()


def _filename_from_disposition(disposition: str | None, planned: str) -> str:
    """The filename the host planned, else the caller's planned name."""
    if disposition:
        match = re.search(r'filename="([^"]+)"', disposition)
        if match:
            return match.group(1)
    return planned
