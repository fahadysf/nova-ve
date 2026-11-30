# Architecture overview

## Big picture

```
                      ┌────────────────────────────┐
   Browser ────────►  │  Caddy (reverse proxy)     │
                      └─────────────┬──────────────┘
                                    │
                  ┌─────────────────┴───────────────┐
                  │                                 │
                  ▼                                 ▼
       ┌──────────────────────┐         ┌────────────────────┐
       │  Static SPA          │         │  FastAPI backend   │
       │  (Svelte 5 + Vite,   │         │  uvicorn :8000     │
       │   built into         │         │  + Pydantic + SQLA │
       │   /var/lib/nova-ve/  │         │                    │
       │   www/)              │         │  + WS              │
       └──────────────────────┘         └─────┬──────────────┘
                                              │
              ┌───────────────────────────────┼─────────────────────────────┐
              ▼                               ▼                             ▼
      ┌───────────────┐            ┌──────────────────────┐    ┌────────────────────┐
      │  PostgreSQL   │            │  Lab JSON files      │    │  Guacamole stack   │
      │  novadb       │            │  /var/lib/nova-ve/   │    │  guacd / guacamole │
      │  (host pkg,   │            │    labs/<lab>.json   │    │  /  guacdb         │
      │   127.0.0.1)  │            │                      │    │  (Docker)          │
      └───────────────┘            └─────────┬────────────┘    └─────────▲──────────┘
                                             │                           │
                                             ▼                           │
                                   ┌─────────────────────────┐           │
                                   │  Privileged net helper  │           │
                                   │  /opt/nova-ve/bin/      │           │
                                   │  (bridges, veth, TAP)   │           │
                                   └─────────┬───────────────┘           │
                                             │                           │
                                             ▼                           │
                                   ┌─────────────────────────┐           │
                                   │  QEMU / Docker runtimes │───────────┘
                                   │  on the host            │  (console connects via Guacamole)
                                   └─────────────────────────┘
```

## Data flow

The FastAPI backend is the only writer to lab JSON. The frontend treats the lab JSON (and a runtime view served via a WebSocket) as the canonical source of truth.

| Concern | Source of truth |
|---|---|
| Lab topology (nodes / networks / links / per-node config) | `<lab>.json` |
| Runtime state (running PIDs, live MACs, interface attachments) | In-memory runtime tracker in the backend, persisted to `/var/lib/nova-ve/tmp/node-runtime/` + `/var/lib/nova-ve/runtime/pids.json` |
| Per-node disk overlays and logs | `/var/lib/nova-ve/tmp/<lab>/<node-id>/` on the host filesystem |
| User accounts, sessions, audit log | Postgres `novadb` |
| Node images | `/var/lib/nova-ve/images/<type>/<image>/` |
| Templates | Built in: `backend/templates/<type>/<key>.yml`. Imported and user-created: `/var/lib/nova-ve/templates/` (`*.yml`, legacy `*.json`), which shadows a built-in of the same type and key |

## Process model

| Process | Where | Owner | Privilege |
|---|---|---|---|
| `nova-ve-backend` (uvicorn) | systemd unit | dedicated `nova-ve` service user by default | Unprivileged; shells out to the helper for net ops |
| `caddy` | systemd unit | caddy user | CAP_NET_BIND_SERVICE for ports 80/443 |
| `nova-ve-net.py` (privileged helper) | invoked per call | root (via sudoers fragment) | Bridge / veth / TAP create-and-attach, NAT-Cloud and bridge DHCP |
| `guacd` + `guacamole` + `guacdb` | Docker compose | Docker | Console proxy |
| `nova-ve-agent` (compute hosts only) | systemd unit, installed by `install-agent.sh` | `nova-ve` service user (unprivileged) | Runs nodes on an enrolled compute host; answers only the controller, over TLS with the controller's client certificate |
| QEMU / Docker children | per-node | service user or root depending on runtime path | Per-process; cleaned up on node stop |

In a multi-host cluster the controller keeps the database, the lab files and the cluster registry, and each enrolled compute host runs an agent that starts and stops the nodes placed on it. The controller reaches the agent API on TCP 7443 and the console tunnel on 7444; hosts join lab networks over VXLAN (UDP 4789). Node disks stay on the host that runs the node, and base images are copied to a host on first use. See [Multi-host clusters](cluster.md).

## Key contracts

- **The backend does not self-migrate.** Alembic migrations are operator-driven (`alembic upgrade head` then restart). The contract lets the unit fail fast on missing migrations rather than silently mutate the schema.
- **The privileged helper is the only path to host networking.** The backend never calls `ip link` or `brctl` directly; everything goes through `/opt/nova-ve/bin/nova-ve-net.py` via the sudoers fragment.
- **Lab JSON is the topology source of truth.** Runtime state is derived, not authoritative. After a restart, the backend rebuilds runtime state from the lab JSON **plus** process re-adoption: orphan QEMU processes that survived the restart are identified and re-registered from their argv and the persisted PID/runtime records.
- **An IOL console runs outside the service process.** An IOL image is reachable only through its terminal, so each IOL node has a small console process (`runtime/iol_console.py`) that owns the terminal, runs the image and serves its telnet port. The service records both process IDs; a restart leaves them running and has nothing to reconnect. If the console process dies, Linux kills its image, so no node runs without a console.

## Further reading

- [Backend](backend.md) — module layout.
- [Frontend](frontend.md) — Svelte app layout and the canvas.
- [Deployment contract](deployment-contract.md) — the formal version of the contracts above.
- [Isolated bridge DHCP](bridge-dhcp.md) — how bridge subnets and their DHCP servers are wired on the host.
