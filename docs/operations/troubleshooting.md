# Troubleshooting

## Diagnostics bundle

When an install misbehaves — for example the browser shows the default Caddy
welcome page instead of the app — collect everything support needs in one go:

```bash
sudo bash /var/lib/nova-ve/nova-ve-git/deploy/scripts/collect-diagnostics.sh
```

The script never restarts services or changes configuration; its only writes
are the bundle and tarball under `/tmp`. It is safe to run on a half-installed
host. It writes a `nova-ve-diagnostics-<host>-<timestamp>-*/.tar.gz` under
`/tmp` containing service status and journals, the Caddy config and webroot
state, HTTP probes of `/`, `/api/health` and `/html5/` (plus the backend
directly on `127.0.0.1:8000`), the backend env file with secret values
redacted, package versions and docker/guacamole status. Open `REPORT.txt` inside the
bundle first: it flags the common failure modes automatically. Send the
tarball back for analysis.

## First-touch diagnostics

```bash
# Is the backend running?
sudo systemctl status nova-ve-backend

# Recent backend log:
sudo journalctl -u nova-ve-backend -n 200 --no-pager

# Is Caddy serving?
sudo systemctl status caddy

# Is Postgres up?
sudo systemctl status postgresql

# Is the Guacamole stack up?
sudo docker ps | grep -E 'guacd|guacamole|guacdb'

# Live API health check:
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8000/api/health   # → 200

# Frontend reachable through Caddy?
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1/                   # → 200
```

If the in-tree smoke check exists in the repo on the host, it bundles all of the above into one command:

```bash
sudo bash /var/lib/nova-ve/nova-ve-git/deploy/scripts/smoke-check.sh
```

## Symptom → first step

| Symptom | Most likely cause | First step |
|---|---|---|
| UI does not load (`Caddy: bad gateway`) | `nova-ve-backend` is down or returning 5xx. | `journalctl -u nova-ve-backend -n 100` |
| UI loads but every API call returns 401 | Session cookie expired or Postgres `novadb` is unreachable. | `sudo -u postgres psql -d novadb -c '\l'` |
| Node will not start (`docker: conflicting options`) | An older lab JSON specifies both `--rm` and `--restart`. | Already fixed on `main`; if still seen, pull the latest commit. |
| Console blank / disconnects | Guacamole stack flapping, or QEMU display set to `none`. | `sudo docker compose -f /var/lib/nova-ve/nova-ve-git/deploy/compose/guacamole-compose.yml logs --tail 100 guacamole` and check the node's VNC config. |
| A running IOL node refuses console connections after a service restart and uses a full CPU core | The node was started by a release without per-node IOL console processes. | Stop and start the node. For a start that fails, read `stderr.log` in the node's work directory. |
| Link create fails with `interface_index=0 already attached to network N` | Orphan runtime attachment (a previous detach failure). | nova-ve auto-heals on the next link change; if it persists, restart the node. |
| Network name collision (HTTP 409 on create) | A network with the same display name already exists in the lab. | Pick a different name — the canvas's smart default auto-skips collisions. |
| Lab editor hangs while loading | Backend WebSocket failed to upgrade. | Check Caddy is forwarding `/ws/*` and that `nova-ve-backend` is reachable on `127.0.0.1:8000`. |
| No "Run snippet" action on a console | The console is not a built-in telnet console (VNC, RDP and desktop-app consoles have none). | Open the node's built-in text console. |
| "The library has no snippets for this console" | There are no definitions for this console role. | In the lab toolbar, open **Snippets** to see the definitions and their console roles. An administrator can add a definition there. |
| The picker says snippets are disabled, or HTML5 access is refused | `NOVA_VE_CONSOLE_SNIPPETS_ENABLED=false`, or the user lacks HTML5 console access. | Check the setting, then the user's account. |
| A cluster host shows unreachable, or its consoles drop | The agent on that host is down or being upgraded. | On the host, `journalctl -u nova-ve-agent`; in **System → Cluster** use **Retry checks**. See [Multi-host clusters](../development/cluster.md). |
| Snippet refused: "not at an idle command prompt" | The console has a half-typed command line or has not shown a prompt yet. | Press Enter at the console so the prompt shows on its own, then start again. See [Console snippets](../user-guides/console-snippets.md). |

## Console proxy diagnostics

Docker and Dynamips console forwarders record listener startup, connection failures, and fatal proxy errors in root-readable logs under `/var/log/nova-ve-console-proxy/`. Each console has a stable log identifier across proxy restarts. Look for `--log-id` on the corresponding proxy-start entry in the system's sudo log, then open `<log-id>.log` in that directory. Each file retains up to 64 KiB and starts fresh when it reaches that limit. The directory retains up to 1,024 logs and removes the least recently updated log when a new one needs room. Diagnostics may skip entries when another proxy is writing. Console traffic is carried separately on sockets.

## Lab JSON files

```bash
# Read a lab JSON (owned by the nova-ve service user):
sudo cat /var/lib/nova-ve/labs/<lab-name>.json | jq .

# Show every node in a lab:
sudo cat /var/lib/nova-ve/labs/<lab-name>.json | jq '.nodes | map({id, name, type})'

# Show every link:
sudo cat /var/lib/nova-ve/labs/<lab-name>.json | jq '.links'
```

If a lab JSON gets corrupt (e.g. partial write during a crash), the backend refuses to load it and emits a structured error in the log. There is no auto-repair — restore the JSON from your latest [backup](backups.md).

## Reset everything

This nukes labs, images, templates, and the database. Do not run on a production host.

```bash
# Stop services
sudo systemctl stop nova-ve-backend
sudo docker compose -f /var/lib/nova-ve/nova-ve-git/deploy/compose/guacamole-compose.yml down

# Wipe state
sudo rm -rf /var/lib/nova-ve/{labs,images,templates}
sudo install -d -o nova-ve -g nova-ve /var/lib/nova-ve/{labs,images,templates}

# Drop + recreate the database
sudo -u postgres psql -c 'DROP DATABASE IF EXISTS novadb;'
sudo -u postgres psql -c 'CREATE DATABASE novadb OWNER nova;'

# Re-run the installer to re-seed
curl -fsSL https://raw.githubusercontent.com/fahadysf/nova-ve/main/install.sh | sudo bash
```
