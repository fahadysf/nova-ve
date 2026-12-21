# nova-ve

> [!WARNING]
> Beta Development Version: Nova-VE is usable for testing and feedback,
> but still expect incomplete features, workflow changes, and runtime instability.

A clean-room network virtualization environment built with modern tooling.

[![CI](https://github.com/fahadysf/nova-ve/actions/workflows/ci.yml/badge.svg)](https://github.com/fahadysf/nova-ve/actions/workflows/ci.yml)
[![Docs](https://img.shields.io/badge/docs-docs.nova--ve.com-blue)](https://docs.nova-ve.com/)
[![Release](https://img.shields.io/badge/release-beta-blue)](https://github.com/fahadysf/nova-ve/releases)
[![License](https://img.shields.io/github/license/fahadysf/nova-ve)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Ubuntu_26.04_LTS-orange)
![Self-hosted](https://img.shields.io/badge/self--hosted-yes-brightgreen)
![Python](https://img.shields.io/badge/python-3.12%2B-informational)
[![Telegram](https://img.shields.io/badge/Telegram-community-26A5E4?logo=telegram&logoColor=white)](https://t.me/+-xHf0vpsUHI1MmY0)

![Frontend](https://img.shields.io/badge/frontend-Svelte_5-FF3E00?logo=svelte&logoColor=white)
![Backend](https://img.shields.io/badge/backend-FastAPI-009688?logo=fastapi&logoColor=white)
![Database](https://img.shields.io/badge/database-PostgreSQL-4169E1?logo=postgresql&logoColor=white)
![Virtualization](https://img.shields.io/badge/virtualization-QEMU%2FKVM-FF6600?logo=qemu&logoColor=white)
![Containers](https://img.shields.io/badge/containers-Docker-2496ED?logo=docker&logoColor=white)
![Console](https://img.shields.io/badge/console-Apache_Guacamole-578B34?logo=apacheguacamole&logoColor=white)
![Proxy](https://img.shields.io/badge/proxy-Caddy-1F88C0?logo=caddy&logoColor=white)

## Community

Official Telegram channel for Nova-VE updates and discussion:
<https://t.me/+-xHf0vpsUHI1MmY0>

## Stack

| Layer | Technology |
|-------|-----------|
| Frontend | Svelte 5 + SvelteKit + Svelte Flow + Tailwind CSS |
| Backend | FastAPI + Pydantic + SQLAlchemy (async) |
| Database | PostgreSQL (app data) + JSON files (lab topology) |
| Virtualization | QEMU/KVM + Docker + Cisco IOL + Dynamips |
| Console | Apache Guacamole (HTML5) |
| Reverse Proxy | Caddy |
| Base OS | Ubuntu 26.04 LTS |

## Quick Start

On a fresh Ubuntu 26.04 LTS x86_64 host with sudo access:

```bash
curl -fsSL https://raw.githubusercontent.com/fahadysf/nova-ve/main/install.sh | sudo bash
```

> **Full documentation** lives at <https://docs.nova-ve.com/> (built from `docs/`).
> A GitHub Pages mirror remains available at <https://fahadysf.github.io/nova-ve/>.
>
> **Migrating from EVE-NG / UNetLab / PNETLab?** See the [Importing from EVE-NG](docs/importing-eveng/index.md) section for the importer walk-through (default image mode is move + symlink back — the original path keeps working via a symlink; `--copy-only` restores the conservative copy+verify mode and `--delete-source` is the destructive option).

That single command:

1. Installs git, Docker, PostgreSQL, Caddy, Node.js, Python 3 + venv, `dnsmasq-base`, `nftables`, build tooling, and other OS deps.
2. Creates/reuses the dedicated `nova-ve` service user and clones this repo to `/var/lib/nova-ve/nova-ve-git` by default.
3. Bootstraps the host PostgreSQL role/db (`nova` / `novadb`) and the dockerized Guacamole stack (`guacdb` / `guacd` / `guacamole`).
4. Builds the FastAPI backend (Python venv + Alembic migrations + initial seed).
5. Builds the SvelteKit frontend (`npm install` + `vite build`) into `/var/lib/nova-ve/www`.
6. Installs the privileged network helper at `/opt/nova-ve/bin/` plus its `visudo`-validated sudoers fragment, including NAT-Cloud DHCP, NAT, and forwarding verbs.
7. Optionally installs the side-by-side QEMU version pack (`/opt/nova-ve/qemu/<version>`) from the `nova-ve-qemu` companion repo — enables per-node QEMU version selection; disable with `NOVA_VE_QEMU_PKGS=0`.
8. Builds the bundled demo images (`nova-ve/alpine-telnet`, `nova-ve/alpine-vnc`) and installs the platform images (management server, browser station, lab desktop); skip with `NOVA_VE_SKIP_DEMO_IMAGES=1` and `NOVA_VE_SKIP_PLATFORM_IMAGES=1`.
9. Drops the systemd units (`nova-ve-backend`, `caddy`, `nova-ve-ksm`) and starts them. When Bridge-Cloud is configured, it also installs `nova-ve-postboot` and `nova-ve-bridge-cloud-learning`; with `--skip-bridge-cloud` these two are added later by `install.sh --configure-bridge-cloud`.
10. Reconciles existing NAT-Cloud bridge state on upgraded hosts and deploys Docker runtime reconciliation for stale same-name containers.
11. Runs the in-tree smoke check.
12. Writes a private installation summary and reports its path.

The script is idempotent: re-running it fast-forwards the repo, reapplies templates, reinstalls the helper, reconciles NAT-Cloud runtime state for existing bridges, and restarts services without rotating existing secrets.

Override knobs (env vars):

| Var | Default | Purpose |
|-----|---------|---------|
| `NOVA_VE_REPO_URL` | `https://github.com/fahadysf/nova-ve.git` | Source repo |
| `NOVA_VE_REPO_REF` | `main` | Branch / tag / SHA to check out |
| `NOVA_VE_REPO_DIR` | `/var/lib/nova-ve/nova-ve-git` | Clone destination; legacy `~${SUDO_USER}/nova-ve-git` checkouts are reused during migration when present |
| `NOVA_VE_SERVICE_USER` | `nova-ve` | Dedicated UNIX service user that owns runtime state and runs the backend |
| `NOVA_VE_OWNER` | (unset) | Compatibility alias for `NOVA_VE_SERVICE_USER` |
| `NOVA_VE_SKIP_DEMO_IMAGES` | (unset) | Set to `1` to skip building the bundled demo images (`alpine:3.22` pull, `nova-ve/alpine-telnet`, `nova-ve/alpine-vnc`) |
| `NOVA_VE_SKIP_PLATFORM_IMAGES` | (unset) | Set to `1` to skip installing the platform images (management server, browser station, lab desktop) |
| `NOVA_VE_QEMU_PKGS` | `1` | Install the side-by-side QEMU version pack (per-node QEMU version selection) |
| `NOVA_VE_QEMU_RELEASE` | `v1.0.0` | `nova-ve-qemu` GitHub Release tag to pull the pack from |
| `NOVA_VE_QEMU_VERSIONS` | `2.12.1 4.1.0 5.2.0 11.1.3` | QEMU versions to install side-by-side under `/opt/nova-ve/qemu/` |

After install, open `http://<host>/` and log in with the admin credentials reported by the installer.

To try or work on the web UI without a lab host, run the bundled Docker sandbox from the repository root (`docker compose up -d --build`, UI at `http://127.0.0.1:5173`; nodes cannot start there).

For development workflows (running the backend with `--reload`, the frontend dev server, or a Rancher Desktop loop on macOS), see the [Deployment contract](docs/development/deployment-contract.md) and the helper scripts in [`deploy/scripts/`](deploy/scripts/).

### Multi-host clusters

A standalone install needs no cluster setup. To run labs across machines, enroll compute hosts with the controller (up to two besides the controller) through **System → Cluster**. See [Multi-host clusters](docs/development/cluster.md).

### Console recording retention

Saved telnet console recordings are kept until manually deleted by default.
To enable automatic expiration, set `NOVA_VE_RECORDINGS_RETENTION_DAYS` in the
backend environment to a positive whole number and restart the backend. Set
it to `0` to disable expiration. The backend checks lab-local and legacy
recording storage at startup and hourly, using the newer modification time
of the cast and its matching log. Active recordings and downloads are
skipped. Invalid casts, standalone logs and files staged by a failed deletion
require manual inspection.

Enabling expiration can immediately remove existing recordings that have
reached the configured age. Download any recordings you want to keep before
enabling it.

## Project Structure

```
nova-ve/
├── backend/
│   ├── app/
│   │   ├── models/          # SQLAlchemy models
│   │   ├── routers/         # FastAPI route handlers
│   │   ├── schemas/         # Pydantic models
│   │   ├── services/        # Business logic
│   │   ├── config.py        # Settings
│   │   ├── database.py      # Async DB engine
│   │   └── main.py          # App entrypoint
│   ├── labs/                # Sample lab JSON files
│   ├── alembic/             # Database migrations
│   └── requirements.txt
├── frontend/
│   ├── src/
│   │   ├── lib/
│   │   │   ├── components/  # Svelte components
│   │   │   ├── stores/      # Svelte stores (auth, etc.)
│   │   │   └── types/       # TypeScript types
│   │   └── routes/          # SvelteKit pages
│   └── package.json
├── docker-compose.yml
└── README.md
```

## License

Copyright (c) 2026 Fahad Yousuf <fahadysf [at] gmail.com>.

This repository is licensed under the `Apache License 2.0`.
See [LICENSE](LICENSE) and [NOTICE](NOTICE).
