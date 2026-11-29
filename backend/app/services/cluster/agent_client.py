# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""The controller's typed view of a compute host, local or remote (#436)."""

from __future__ import annotations

import ssl
import tempfile
from typing import Any, BinaryIO

import httpx

from app.services.cluster import artifacts
from app.services.cluster.agent_core import AgentCore
from app.services.cluster.pki import agent_server_name
from app.services.cluster.protocol import ClusterError, HostUnreachable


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
        self.resolve_image = core.resolve_image
        self.capture = core.capture

    def sync_artifacts(self, entries: list[dict[str, Any]]) -> int:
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
        timeout = 900 if request.get("action") in ("start", "iol_snapshot") else 180
        return self._request("POST", "/operations", json=request, timeout=timeout).json()

    def query(self, name: str, lab_id: str, node_id: int, args: dict[str, Any]) -> Any:
        body = {"name": name, "lab_id": lab_id, "node_id": node_id, "args": args}
        return self._request("POST", "/query", json=body).json()["result"]

    def open_iol_snapshot(self, lab: dict[str, Any], node_id: int) -> BinaryIO:
        response = self._request("POST", "/snapshot", json={"lab": lab, "node_id": node_id}, timeout=600)
        handle = tempfile.TemporaryFile()
        handle.write(response.content)
        handle.seek(0)
        return handle

    async def capture(
        self, lab: dict[str, Any], node_id: int, interface_index: int, limits: dict[str, Any],
    ) -> dict[str, Any]:
        # Asynchronous so that cancelling the caller closes the connection and
        # thereby stops the capture on the host.
        body = {"lab": lab, "node_id": node_id, "interface_index": interface_index, "limits": limits}
        try:
            async with httpx.AsyncClient(
                verify=self.context, timeout=httpx.Timeout(660, connect=5), trust_env=False
            ) as client:
                response = await client.post(
                    self.base_url + "/capture", json=body,
                    headers={"X-Nova-Host-Id": self.host_id},
                    extensions={"sni_hostname": agent_server_name(self.host_id)},
                )
        except (httpx.HTTPError, OSError) as exc:
            raise HostUnreachable(f"The compute host did not answer ({type(exc).__name__}).") from exc
        if response.status_code >= 400:
            try:
                error = response.json()
                raise ClusterError(error["reason"], error["message"], status=response.status_code)
            except (ValueError, KeyError, TypeError):
                raise HostUnreachable(
                    f"The compute host failed with HTTP {response.status_code}."
                ) from None
        headers = {
            name: value for name, value in response.headers.items()
            if name.lower() not in ("content-length", "content-type", "date", "server")
        }
        filename = headers.pop("x-nova-capture-filename", "capture.pcap")
        return {"pcap": response.content, "filename": filename, "headers": headers}

    def resolve_image(self, node: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/images/resolve", json={"node": node}, timeout=60).json()

    def sync_artifacts(self, entries: list[dict[str, Any]]) -> int:
        """Send the files the host lacks; returns how many were transferred."""
        if not entries:
            return 0
        wanted = self._request(
            "POST", "/artifacts/check", json={"entries": entries}, timeout=900
        ).json()["missing"]
        for entry in wanted:
            path = artifacts.safe_path(entry["root"], entry["path"])
            with path.open("rb") as handle:
                self._request(
                    "PUT", f"/artifacts/{entry['root']}",
                    params={"path": entry["path"], "sha256": entry["sha256"]},
                    content=iter(lambda: handle.read(1 << 20), b""), timeout=900,
                )
        return len(wanted)

    def send_docker_image(self, handle: BinaryIO) -> None:
        self._request(
            "PUT", "/docker/images", content=iter(lambda: handle.read(1 << 20), b""), timeout=1800
        )

    def network(self, action: str, intent: dict[str, Any], *, release: bool = False) -> dict[str, Any]:
        body = {"intent": intent, "release": release}
        return self._request("POST", f"/networks/{action}", json=body, timeout=120).json()
