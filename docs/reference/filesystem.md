# Filesystem layout

Standard locations for application state, configuration, and installed components.

## Application state

| Path | Owner | Mode | Purpose |
|---|---|---|---|
| `/var/lib/nova-ve/labs/` | `nova-ve` service user | 0755 | Lab JSON files. |
| `/var/lib/nova-ve/labs/<lab>.json` | `nova-ve` service user | 0644 (umask) | A single lab's topology. |
| `/var/lib/nova-ve/labs/<lab>.json.lock` | `nova-ve` service user | 0644 (umask) | Cooperative write lock. |
| `/var/lib/nova-ve/labs/.folder-namespace.lock` | `nova-ve` service user | 0644 (umask) | Coordinates folder rename and deletion with lab writes and moves. |
| `/var/lib/nova-ve/labs/.folder-deletions/` | `nova-ve` service user | 0700 | Internal staging during folder deletion. A database failure restores the folder to its original path. |
| `/var/lib/nova-ve/tmp/<lab>/<node-id>/` | `nova-ve` service user | 0755 | Per-node runtime state — qcow2 overlays (`<disk-id>.qcow2` with slot-name symlinks such as `virtioa.qcow2` for managed disk layouts, or legacy `<bus><slot>.qcow2` files), the disk-operation journal `disks-op.json` while an operation is in flight, stdout/stderr logs, QMP sockets, config backups. |
| `/var/lib/nova-ve/tmp/node-runtime/` | `nova-ve` service user | 0755 | Persisted per-node runtime records (`<lab>-<node>.json`). |
| `/var/lib/nova-ve/runtime/pids.json` | `nova-ve` service user | 0644 | Registered process PIDs (survive backend restarts for re-adoption). |
| `/var/lib/nova-ve/runtime/idle_pc_cache.json` | `nova-ve` service user | 0644 | Dynamips idle-PC values, keyed by image SHA-256. |
| `/var/lib/nova-ve/system-settings.json` | `nova-ve` service user | 0600 after an MCP & Assistant save (umask otherwise) | Persisted editable settings. Saving [MCP and assistant settings](../lab-assistant/setup.md) applies them immediately. A change to MCP browser origins requires a backend restart to update CORS preflight. Other editable settings apply at backend startup. |
| `/var/lib/nova-ve/iourc/` | `nova-ve` service user | 0700 | System IOURC license directory for IOL nodes. |
| `/var/lib/nova-ve/guacamole/` | root | 0755 | Guacamole compose stack state. |
| `/var/lib/nova-ve/images/` | `nova-ve` service user | 0755 | Vendor base images. |
| `/var/lib/nova-ve/images/<type>/<image>/` | `nova-ve` service user | 0755 | One image of a node type (qemu / dynamips / iol / docker). |
| `/var/lib/nova-ve/templates/` | `nova-ve` service user | 0755 | Node templates (importer output, library edits, hand-authored). |
| `/var/lib/nova-ve/templates/<type>/<key>.yml` | `nova-ve` service user | 0644 | One template (legacy `*.json` is still read). |
| `/var/lib/nova-ve/templates/icons/` | `nova-ve` service user | 0755 (umask) | Shared icon library (PNG/SVG) referenced by templates by file name. Written only by the icon upload endpoint. |
| `/var/lib/nova-ve/snippets/` | `nova-ve` service user | 0700 | Custom console snippet definitions, one `<id>.yml` each (#429). Written only by the snippet library endpoints; treat the files as configuration. |
| `/var/lib/nova-ve/labs/.recordings/<lab>.json/<lab id>/` | `nova-ve` service user | 0700 | Storage that travels with a lab file: session recordings (`<node id>/*.cast`, `*.log`) and console snippet runs (`snippets/<run id>/run.meta` plus one `.txt` per capture). Keyed by lab id, so a lab created later under the same file name does not inherit it. Never served from the filesystem; readable only through the recordings and snippets APIs. |
| `/var/lib/nova-ve/www/` | `nova-ve` service user | 0755 | SvelteKit static build, served by Caddy. |
| `/var/lib/nova-ve/import-manifest.json` | root | 0644 | Last EVE-NG importer run summary. |
| `/var/lib/nova-ve/cluster/` | `nova-ve` service user | 0700 | Controller certificate authority and cluster state for enrolled compute hosts. Not recreated once hosts are enrolled; include it in backups. |
| `/run/nova-ve/dnsmasq/<bridge>/` | root | 0755 | DHCP server state for a NAT-Cloud or bridge network. The helper writes `dnsmasq.conf` and a one-time legacy lease copy; dnsmasq writes `dnsmasq.pid` and `leases`, which the backend reads. The tree is recreated on start and its leases do not survive a reboot because `/run` is tmpfs. |
| `/run/nova-ve/oob-leases/` | root | 0755 | One lease file per QEMU node whose management NIC serves DHCP, named after the node's namespace (`<namespace>.json`, 0644). The helper writes the file before it starts the DHCP client, and the client records there the address the node offered. Created on demand; its contents do not survive a reboot because `/run` is tmpfs. |

## Console terminal fonts

| Path | Purpose |
|---|---|
| `<repo>/deploy/guacamole/fonts/` | Vendored terminal fonts (Roboto Mono + three Nerd Fonts, SIL OFL 1.1). |
| guacd container `/usr/local/share/fonts/nova-ve/` | Where `run-guacamole.sh` installs them (docker cp + fc-cache) for the server-side terminal renderer. |

## Configuration

| Path | Owner | Mode | Purpose |
|---|---|---|---|
| `/etc/sudoers.d/nova-ve` | root | 0440 | Visudo-validated `NOPASSWD:` sudoers fragment for the service user's privileged network helper calls. |
| `/etc/caddy/Caddyfile` (or fragment) | root | 0644 | Caddy reverse-proxy config for the SPA + WS. |
| `/etc/systemd/system/nova-ve-backend.service` | root | 0644 | Backend systemd unit. |
| `/etc/nova-ve/backend.env` | root | 0600 | Backend environment file (generated from `deploy/env/backend.env.example`); referenced by the unit's absolute path. |
| `/etc/nova-ve/instance_id` | root | 0644 | Per-host UUID written once at provisioning; bridge and TAP names derive from it. |
| `/etc/nova-ve/nova-ve.env` | root | — | Optional `NOVA_VE_KSM_*` overrides read by the KSM tuner script; not created by the installer. |
| `/etc/systemd/system/nova-ve-ksm.service` | root | 0644 | KSM tuner unit installed alongside the backend. |
| `/etc/systemd/system/nova-ve-postboot.service`, `nova-ve-bridge-cloud-learning.service` | root | 0644 | Bridge-Cloud units; installed only when Bridge-Cloud is configured (absent after `--skip-bridge-cloud` until `install.sh --configure-bridge-cloud`). |

## Source repo

| Path | Purpose |
|---|---|
| `/var/lib/nova-ve/nova-ve-git/` | Clone of this repo; existing legacy `~${SUDO_USER}/nova-ve-git/` checkouts are reused during migration when present. |
| `/var/lib/nova-ve/nova-ve-git/backend/.venv/` | Backend Python venv. |
| `/var/lib/nova-ve/nova-ve-git/frontend/build/` | Frontend Vite build output (copied into `/var/lib/nova-ve/www/`). |
| `/var/lib/nova-ve/nova-ve-git/deploy/scripts/` | Bootstrap / deploy / smoke-check scripts, and `prepare-vyos-image.py`, which writes a cleaned copy of a VyOS image (see [VyOS disk images](../user-guides/adding-nodes.md#vyos-disk-images-interface-names-start-at-eth1)). |
| `/var/lib/nova-ve/nova-ve-git/backend/snippets/` | Shipped, read-only console snippet definitions (#429). Custom definitions live in `/var/lib/nova-ve/snippets/`, never here. |

## Privileged helper

| Path | Owner | Mode | Purpose |
|---|---|---|---|
| `/opt/nova-ve/bin/` | root | 0755 | Privileged helper binaries. |
| `/opt/nova-ve/bin/nova-ve-net.py` | root | 0755 | Bridge / veth / TAP / NAT / dnsmasq operations. Invoked via sudo from the backend. |
| `/opt/nova-ve/bin/nova-ve-console-proxy.py` | root | 0755 | Console and port forward proxy: Docker / Dynamips consoles and QEMU port forwards. |
| `/opt/nova-ve/bin/nova-ve-oob-dhcp.py` | root | 0755 | DHCP client that `nova-ve-net.py` starts for the host end of a QEMU node's management segment. It has no sudoers entry; only the helper runs it. |
| `/opt/nova-ve/bin/nova-ve-ksm.sh` | root | 0755 | Turns on and tunes Kernel Samepage Merging at boot (`nova-ve-ksm.service`). |
| `/opt/nova-ve/bin/nova-ve-netplan-gen.py` | root | 0755 | Generates the netplan for Bridge-Cloud provisioning. |
| `/opt/nova-ve/bin/nova-ve-backup.py` | root | 0755 | Netplan snapshot / restore used by Bridge-Cloud provisioning. |
| `/opt/nova-ve/bin/nova-ve-marker.sh` | root | 0755 | Writes the Bridge-Cloud install-flow marker atomically; sourced by the provision script and the post-boot service. |
| `/opt/nova-ve/bin/nova-ve-bridge-cloud.sh` | root | 0755 | Bridge-Cloud install phase that runs once after the reboot: generates and applies the netplan and verifies outbound reachability. |
| `/opt/nova-ve/bin/nova-ve-bridge-cloud-learning.sh` | root | 0755 | Disables MAC learning on the uplink of every Bridge-Cloud bridge (post-boot service). |
| `/opt/nova-ve/bin/nova-ve-capture.py` | root | 0755 | Privileged packet-capture helper; writes the PCAP to stdout, never to a file. |
| `/opt/nova-ve/qemu/<version>/` | root | 0755 | Side-by-side QEMU builds for per-node QEMU version selection (installed by `install.sh` from the `nova-ve-qemu` pack; optional). |

## What you can safely move

- `/var/lib/nova-ve/labs/` and `/var/lib/nova-ve/templates/` — both can be symlinked elsewhere, e.g. onto NFS, with no app changes.
- `/var/lib/nova-ve/images/` — symlinking is fine; the images directory is large and a separate-volume target is common.

## What you should *not* move

- The backend environment file — the systemd unit references it by absolute path.
- `/opt/nova-ve/bin/` — the sudoers fragment matches this exact prefix.
- `/var/lib/nova-ve/www/` — Caddy is configured to serve this exact path.
