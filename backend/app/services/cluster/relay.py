# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Controller-side console listeners for nodes on other hosts (#436).

A remote console appears as a port on the controller, so Guacamole, the
recording relay, snippets and native client launches work unchanged. The
listeners run on their own thread and event loop: route handlers that block
their loop cannot stall an open console.
"""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import suppress
from typing import Awaitable, Callable

Connector = Callable[[], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


async def pipe(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    other_reader: asyncio.StreamReader, other_writer: asyncio.StreamWriter,
) -> None:
    """Copy both directions until either side closes."""

    async def copy(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        with suppress(OSError):
            while chunk := await source.read(65536):
                sink.write(chunk)
                await sink.drain()

    tasks = [
        asyncio.create_task(copy(reader, other_writer)),
        asyncio.create_task(copy(other_reader, writer)),
    ]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def tunnel_connect(address: str, port: int, context, server_name: str, request: dict):
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(address, port, ssl=context, server_hostname=server_name), timeout=10
    )
    writer.write(json.dumps(request).encode() + b"\n")
    await writer.drain()
    answer = await asyncio.wait_for(reader.readline(), timeout=15)
    if answer != b"OK\n":
        writer.close()
        raise OSError(f"console tunnel refused: {answer.decode(errors='replace').strip()}")
    return reader, writer


async def cancel_on_disconnect(request, work):
    """Await ``work``, cancelling it if the HTTP client goes away."""
    task = asyncio.ensure_future(work)
    try:
        while not task.done():
            await asyncio.wait([task], timeout=0.5)
            if not task.done() and await request.is_disconnected():
                task.cancel()
                break
        return await task
    finally:
        if not task.done():
            task.cancel()


class ConsoleRelay:
    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._listeners: dict[tuple, tuple[asyncio.AbstractServer, int, set]] = {}

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            loop = asyncio.new_event_loop()
            threading.Thread(target=loop.run_forever, name="cluster-console-relay", daemon=True).start()
            self._loop = loop
        return self._loop

    def ensure(self, key: tuple, bind: str, connector: Connector) -> int:
        """Listening port for ``key``, creating it on first use."""
        with self._guard:
            existing = self._listeners.get(key)
            if existing:
                return existing[1]
            future = asyncio.run_coroutine_threadsafe(self._listen(bind, connector), self._ensure_loop())
            self._listeners[key] = future.result(timeout=10)
            return self._listeners[key][1]

    async def _listen(self, bind: str, connector: Connector):
        open_writers: set = set()

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            open_writers.add(writer)
            upstream = None
            try:
                upstream_reader, upstream = await connector()
                await pipe(reader, writer, upstream_reader, upstream)
            except (OSError, asyncio.TimeoutError):
                pass
            finally:
                open_writers.discard(writer)
                for item in (upstream, writer):
                    if item is not None:
                        with suppress(Exception):
                            item.close()

        server = await asyncio.start_server(handle, bind, 0)
        return server, server.sockets[0].getsockname()[1], open_writers

    def close(self, prefix: tuple) -> None:
        """Close listeners and their sessions whose key starts with ``prefix``."""
        with self._guard:
            keys = [key for key in self._listeners if key[: len(prefix)] == prefix]
            entries = [self._listeners.pop(key) for key in keys]
            loop = self._loop
        for server, _port, writers in entries:
            def shut(server=server, writers=writers) -> None:
                server.close()
                for writer in list(writers):
                    writer.close()

            if loop is not None:
                loop.call_soon_threadsafe(shut)


console_relay = ConsoleRelay()
