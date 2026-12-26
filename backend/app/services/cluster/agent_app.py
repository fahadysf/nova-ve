# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""The compute agent's network surface (#436).

Served only over TLS that requires the controller's client certificate. It has
no database, accounts or lab management: just the scoped execution contract.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import tempfile
from contextlib import suppress
from typing import Any, Iterator

from fastapi import APIRouter, Depends, FastAPI, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.services.cluster.agent_core import AgentCore
from app.services.cluster.protocol import ClusterError
from app.services.cluster.relay import cancel_on_disconnect, pipe

_logger = logging.getLogger("nova-ve.cluster.agent")


def create_agent_app(core: AgentCore, host_id: str) -> FastAPI:
    def require_identity(x_nova_host_id: str = Header(default="")) -> None:
        if x_nova_host_id != host_id:
            raise ClusterError("wrong_host", "The request is addressed to another host.", status=403)

    app = FastAPI(title="nova-ve compute agent", docs_url=None, redoc_url=None, openapi_url=None)
    router = APIRouter(prefix="/v1", dependencies=[Depends(require_identity)])

    @app.exception_handler(ClusterError)
    def refused(_request: Request, exc: ClusterError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content=exc.envelope())

    @router.get("/status")
    def status():
        return core.status()

    @router.get("/inventory")
    def inventory():
        return {"runtimes": core.inventory()}

    @router.get("/operations/{operation_id}")
    def operation(operation_id: str):
        return core.operation(operation_id)

    @router.post("/operations")
    def execute(body: dict[str, Any]):
        return core.execute(body)

    @router.post("/query")
    def query(body: dict[str, Any]):
        return {
            "result": core.query(
                str(body.get("name")), str(body.get("lab_id")), int(body.get("node_id")),
                body.get("args") or {},
            )
        }

    @router.post("/snapshot")
    def snapshot(body: dict[str, Any]):
        handle = core.open_iol_snapshot(body["lab"], int(body["node_id"]))
        return _tar_stream(handle)

    @router.post("/config-snapshot")
    def config_snapshot(body: dict[str, Any]):
        handle = core.open_config_snapshot(body["lab"], int(body["node_id"]))
        return _tar_stream(handle)

    @router.post("/config-backup")
    def config_backup(body: dict[str, Any]):
        handle = core.open_config_backup(body["lab"], int(body["node_id"]), str(body["name"]))
        return _tar_stream(handle)

    @router.post("/nvram-recovery/{lab_id}/{node_id}")
    def nvram_recovery_operation(lab_id: str, node_id: int, body: dict[str, Any]):
        # Metadata only: the archive bytes move exclusively over the
        # download route, never inside an operation response.
        return core.nvram_recovery_operation(lab_id, int(node_id), body)

    @router.post("/nvram-recovery/{lab_id}/{node_id}/download")
    def nvram_recovery_download(lab_id: str, node_id: int, body: dict[str, Any]):
        if set(body) - {"name"}:
            raise ClusterError("invalid_request", "Unknown field.", status=400)
        handle, filename = core.open_nvram_recovery_point(
            lab_id, int(node_id), str(body.get("name") or "")
        )
        return _tar_stream(handle, filename)

    def _tar_stream(handle, filename: str | None = None) -> StreamingResponse:
        def stream() -> Iterator[bytes]:
            with handle:
                while chunk := handle.read(1 << 20):
                    yield chunk

        headers = (
            {"Content-Disposition": f'attachment; filename="{filename}"'} if filename else None
        )
        return StreamingResponse(stream(), media_type="application/x-tar", headers=headers)

    @router.post("/capture")
    async def capture(body: dict[str, Any], request: Request):
        result = await cancel_on_disconnect(request, core.capture(
            body["lab"], int(body["node_id"]), int(body["interface_index"]), body.get("limits") or {},
        ))
        return Response(
            result["pcap"], media_type="application/vnd.tcpdump.pcap",
            headers={**result["headers"], "X-Nova-Capture-Filename": result["filename"]},
        )

    @router.post("/images/resolve")
    def resolve_image(body: dict[str, Any]):
        return core.resolve_image(body.get("node") or {})

    @router.post("/artifacts/check")
    def check_artifacts(body: dict[str, Any]):
        return {"missing": core.check_artifacts(body.get("entries") or [])}

    async def spool(request: Request):
        handle = tempfile.TemporaryFile()
        async for chunk in request.stream():
            await run_in_threadpool(handle.write, chunk)
        handle.seek(0)
        return handle

    @router.put("/artifacts/{root}")
    async def receive_artifact(root: str, path: str, sha256: str, request: Request):
        target = core
        # Stream straight into the destination filesystem; images can exceed /tmp.
        loop = asyncio.get_running_loop()
        stream = request.stream().__aiter__()

        def chunks() -> Iterator[bytes]:
            while True:
                try:
                    yield asyncio.run_coroutine_threadsafe(stream.__anext__(), loop).result(timeout=300)
                except StopAsyncIteration:
                    return

        await run_in_threadpool(target.receive_artifact, root, path, sha256, chunks())
        return {"ok": True}

    @router.put("/docker/images")
    async def load_docker_image(request: Request):
        handle = await spool(request)
        with handle:
            await run_in_threadpool(core.load_docker_image, iter(lambda: handle.read(1 << 20), b""))
        return {"ok": True}

    @router.post("/networks/{action}")
    def network(action: str, body: dict[str, Any]):
        return core.network(
            action, body.get("intent") or {}, host_id, release=body.get("release") is True
        )

    app.include_router(router)
    return app


def server_context(cert: str, key: str, ca: str) -> ssl.SSLContext:
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=ca)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_cert_chain(cert, key)
    return context


def owned_loopback_port(info: dict, forward_id: str | None) -> int:
    """The loopback port of a node's console, or of the port forward ``forward_id`` of that node."""
    if forward_id is None:
        return int(info["port"])
    for forward in info.get("port_forwards") or []:
        if forward.get("id") == forward_id:
            return int(forward["host_port"])
    raise KeyError(f"unknown port forward {forward_id!r}")


async def start_tunnel_server(core: AgentCore, host: str, port: int, context: ssl.SSLContext):
    """Console tunnel: one authorised node console or port forward per mutually-authenticated stream."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream: asyncio.StreamWriter | None = None
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=10)
            try:
                request = json.loads(line)
                info = await asyncio.to_thread(
                    core.query, "console", str(request["lab_id"]), int(request["node_id"]),
                    {"mode": request.get("mode") or "primary"},
                )
                # Only a port the runtime owns on loopback can be reached.
                upstream_reader, upstream = await asyncio.open_connection(
                    "127.0.0.1", owned_loopback_port(info, request.get("forward"))
                )
            except (ClusterError, OSError, ValueError, KeyError, TypeError) as exc:
                writer.write(f"ERR {exc}\n".encode())
                await writer.drain()
                return
            writer.write(b"OK\n")
            await writer.drain()
            await pipe(reader, writer, upstream_reader, upstream)
        except (asyncio.TimeoutError, OSError):
            pass
        finally:
            for item in (upstream, writer):
                if item is not None:
                    with suppress(Exception):
                        item.close()

    return await asyncio.start_server(handle, host, port, ssl=context, limit=65536)
