# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Compute agent entrypoint (#436).

    python -m app.cluster_agent enroll --controller URL --token ID.SECRET \
        --ca-fingerprint HEX [--advertise-address ADDRESS]
    python -m app.cluster_agent run
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import socket
import ssl
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import psutil

from app.config import get_settings
from app.services.cluster import pki
from app.services.cluster.protocol import enrollment_proof, token_key

_logger = logging.getLogger("nova-ve.cluster.agent")

DEFAULT_PORT = 7443
DEFAULT_TUNNEL_PORT = 7444


def state_dir() -> Path:
    return Path(get_settings().BASE_DATA_DIR) / "agent"


def route_address(controller_url: str) -> str:
    """The local address used to reach the controller."""
    target = urlsplit(controller_url)
    family, _type, _proto, _name, remote = socket.getaddrinfo(
        target.hostname, target.port or 443, type=socket.SOCK_DGRAM
    )[0]
    with socket.socket(family, socket.SOCK_DGRAM) as probe:
        probe.connect(remote)
        return probe.getsockname()[0]


def interface_for(address: str) -> str:
    for name, entries in psutil.net_if_addrs().items():
        if any(entry.address.split("%")[0] == address for entry in entries):
            return name
    return ""


def enroll(args: argparse.Namespace, *, transport: httpx.BaseTransport | None = None) -> dict:
    directory = state_dir()
    if (directory / "config.json").exists() and not args.force:
        raise SystemExit("This host is already enrolled. Remove it on the controller, then use --force.")
    try:
        token_id, secret = args.token.split(".", 1)
    except ValueError:
        raise SystemExit("The enrollment token is not valid.") from None
    key = token_key(secret)
    address = args.advertise_address or route_address(args.controller)
    private = pki.new_key()
    payload = {
        "token_id": token_id,
        "csr": pki.new_csr(private).decode(),
        "name": args.name or socket.gethostname(),
        "address": address,
        "port": args.port,
        "tunnel_port": args.tunnel_port,
        "underlay_interface": args.underlay_interface or interface_for(address),
    }
    url = args.controller.rstrip("/")
    if urlsplit(url).scheme not in ("http", "https"):
        raise SystemExit("The controller URL must start with http:// or https://.")
    # Authenticity does not depend on the web certificate: the request carries a
    # MAC keyed by the one-time secret, and the returned authority must match
    # the fingerprint printed in the enrollment command.
    with httpx.Client(verify=not args.insecure_web_tls, timeout=30, transport=transport) as client:
        response = client.post(
            f"{url}/api/cluster/enroll",
            json={**payload, "proof": enrollment_proof(key, payload)},
        )
    try:
        body = response.json()
    except ValueError:
        raise SystemExit(f"Enrollment failed: HTTP {response.status_code}.") from None
    if response.status_code != 200 or body.get("status") != "success":
        raise SystemExit(f"Enrollment failed: {body.get('message') or response.status_code}")
    data = body["data"]
    ca = data["ca_certificate"].encode()
    if pki.fingerprint(ca) != args.ca_fingerprint.lower().replace(":", ""):
        raise SystemExit("Enrollment refused: the controller identity does not match the command.")
    config = {
        "host_id": data["host_id"],
        "listen": args.listen or address,
        "port": args.port,
        "tunnel_port": args.tunnel_port,
    }
    pki.write_private(directory / "agent.key", private)
    pki.write_private(directory / "agent.crt", data["certificate"].encode())
    pki.write_private(directory / "ca.crt", ca)
    pki.write_private(directory / "config.json", json.dumps(config).encode())
    print(f"Enrolled as host {data['host_id']}. Start the nova-ve-agent service.")
    return config


async def serve(config: dict, directory: Path, ready: asyncio.Event | None = None,
                stop: asyncio.Event | None = None) -> None:
    import uvicorn

    from app.services.cluster.agent_app import create_agent_app, server_context, start_tunnel_server
    from app.services.cluster.agent_core import AgentCore

    cert, key, ca = (str(directory / name) for name in ("agent.crt", "agent.key", "ca.crt"))
    core = AgentCore(mirror_labs=True)
    server = uvicorn.Server(
        uvicorn.Config(
            create_agent_app(core, config["host_id"]),
            host=config["listen"], port=int(config["port"]),
            ssl_certfile=cert, ssl_keyfile=key, ssl_ca_certs=ca,
            ssl_cert_reqs=ssl.CERT_REQUIRED, log_level="info", lifespan="off",
        )
    )
    tunnel = await start_tunnel_server(
        core, config["listen"], int(config["tunnel_port"]), server_context(cert, key, ca)
    )
    task = asyncio.create_task(server.serve())
    try:
        while not server.started and not task.done():
            await asyncio.sleep(0.02)
        if ready is not None:
            ready.set()
        if stop is not None:
            await stop.wait()
            server.should_exit = True
        await task
    finally:
        tunnel.close()


async def run(directory: Path) -> None:
    from app.services.dnsmasq_layout import require_secure_dnsmasq_layout
    from app.services.node_runtime_service import NodeRuntimeService

    config = json.loads((directory / "config.json").read_text())
    settings = get_settings()
    for path in (settings.LABS_DIR, settings.TMP_DIR):
        Path(path).mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(require_secure_dnsmasq_layout)
    # Guests keep running across agent restarts; adopt them before reporting.
    try:
        NodeRuntimeService.reconcile_orphan_qemu()
    except Exception:  # noqa: BLE001 - best effort, as on the controller
        _logger.exception("orphan runtime adoption failed")
    NodeRuntimeService.start_heartbeat()
    await serve(config, directory)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="nova-ve-agent")
    commands = parser.add_subparsers(dest="command", required=True)
    join = commands.add_parser("enroll", help="join this host to a controller")
    join.add_argument("--controller", required=True)
    token = join.add_mutually_exclusive_group(required=True)
    token.add_argument("--token", help="visible in process lists; prefer --token-stdin")
    token.add_argument("--token-stdin", action="store_true",
                       help="read the enrollment token from standard input")
    join.add_argument("--ca-fingerprint", required=True)
    join.add_argument("--advertise-address", default="",
                      help="address the controller and peers use to reach this host "
                           "(default: the address on the route to the controller)")
    join.add_argument("--underlay-interface", default="")
    join.add_argument("--listen", default="")
    join.add_argument("--port", type=int, default=DEFAULT_PORT)
    join.add_argument("--tunnel-port", type=int, default=DEFAULT_TUNNEL_PORT)
    join.add_argument("--name", default="")
    join.add_argument("--insecure-web-tls", action="store_true",
                      help="accept a self-signed controller web certificate")
    join.add_argument("--force", action="store_true")
    commands.add_parser("run", help="serve the compute agent")
    args = parser.parse_args(argv)
    # Set before the first settings load: an agent holds no database credential.
    os.environ.setdefault("NOVA_VE_AGENT_MODE", "true")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.command == "enroll":
        if args.token_stdin:
            args.token = sys.stdin.readline().strip()
        enroll(args)
        return
    directory = state_dir()
    if not (directory / "config.json").exists():
        sys.exit("This host is not enrolled yet.")
    asyncio.run(run(directory))


if __name__ == "__main__":
    main()
