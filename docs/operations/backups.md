# Backups

A working nova-ve install carries state in several places. A complete backup captures all of them.

## What to back up

| Source | What's in it | Frequency |
|---|---|---|
| `/var/lib/nova-ve/labs/` | Lab JSON, console recordings, and snippet run history | Per change (continuous) or daily |
| `/var/lib/nova-ve/tmp/` | Node disks: each node's qcow2 overlay (and IOL / Dynamips NVRAM), where everything a node wrote lives | After configuration changes; copy with the nodes stopped |
| `/var/lib/nova-ve/iourc/` | System IOURC license file for IOL nodes | After installation |
| `/var/lib/nova-ve/system-settings.json` | Settings edited in **System → Settings** | After every settings change |
| `/var/lib/nova-ve/cluster/` | The controller's certificate authority and cluster state for enrolled compute hosts | After installation and after enrolling a host; not recreated once hosts are enrolled |
| `/var/lib/nova-ve/templates/` | Vendor-converted templates from the EVE-NG importer + any hand-authored templates | After every importer run; otherwise rarely changes |
| `/var/lib/nova-ve/snippets/` | Custom console snippet definitions (#429) | After every definition change |
| `/var/lib/nova-ve/images/` | Vendor boot disks (qcow2 / .image / .bin / Docker markers) | Once per major import; large but mostly static |
| Postgres database `novadb` | User accounts, session state, audit log, app metadata | Daily |
| Backend configuration | Environment settings and deployment credentials | After installation and after configuration or credential changes |

## Backups to automate

The commands below use `rsync`, which is not part of the provisioner's package list — `apt-get install rsync` if it is missing on your host.

**A — Application state (small, fast, frequent):**

```bash
# Lab JSON, templates, license and settings (skipping images and node disks):
sudo rsync -a --delete \
  /var/lib/nova-ve/labs/ \
  /var/lib/nova-ve/templates/ \
  /var/lib/nova-ve/snippets/ \
  /var/lib/nova-ve/iourc/ \
  /var/lib/nova-ve/system-settings.json \
  /var/lib/nova-ve/cluster/ \
  /etc/nova-ve/ \
  /backup/dest/nova-ve-state/
```

The labs tree includes each lab's hidden `.recordings/` sidecar: session recordings and, since #429, console snippet runs with their captured output. Treat that backup as sensitive — a captured running configuration contains whatever secrets the devices hold.

**B — Postgres dump:**

```bash
sudo -u postgres pg_dump -Fc novadb > /backup/dest/novadb-$(date +%F).dump
```

**C — Node disks (only if saved device configuration must survive):**

Node disks live under `/var/lib/nova-ve/tmp/<lab>/<node-id>/`, outside the labs tree. Without them a restored node starts from its pristine base image and whatever was configured on it is gone. Stop the nodes before copying — a disk copied while its node runs is, at best, crash-consistent:

```bash
sudo rsync -a --delete /var/lib/nova-ve/tmp/ /backup/dest/nova-ve-node-disks/
```

## Vendor images (slow, large, infrequent)

`/var/lib/nova-ve/images/` is reproducible from the source EVE-NG / PNETLab tree by re-running `deploy/scripts/import-eveng-templates.sh` from the nova-ve checkout. The default checkout is `/var/lib/nova-ve/nova-ve-git`, unless `NOVA_VE_REPO_DIR` was set during install. If you have the source tree archived, you do not strictly need to back the images directory up. One caveat: the importer's default mode **moves** source files into the images tree and symlinks the original `/opt/unetlab` paths back at them, so an already-migrated source tree holds symlinks, not real files. If you archive the source tree as-is, re-importing from it will mostly skip (each symlink source is recognised as already migrated); archive a real copy (`rsync -aL` dereferences symlinks) or keep an images backup instead. To keep an images backup:

```bash
sudo rsync -a --delete \
  /var/lib/nova-ve/images/ \
  /backup/dest/nova-ve-images/
```

## Restore

On a freshly-provisioned target host:

1. Run `install.sh` to lay down the runtime, services, and a clean `/var/lib/nova-ve/` tree.
2. `sudo rsync` your state backup back onto `/var/lib/nova-ve/labs/`, `/var/lib/nova-ve/templates/`, `/var/lib/nova-ve/snippets/`, `/var/lib/nova-ve/iourc/`, `/var/lib/nova-ve/system-settings.json`, `/var/lib/nova-ve/cluster/` and `/etc/nova-ve/`, and — if you kept it — the node disk backup back onto `/var/lib/nova-ve/tmp/` before any node is started.
3. Restore ownership: files copied back as root are not writable by the service user. Give `system-settings.json` the same owner when it exists.
   ```bash
   sudo chown -R nova-ve:nova-ve /var/lib/nova-ve/labs /var/lib/nova-ve/templates /var/lib/nova-ve/snippets /var/lib/nova-ve/tmp /var/lib/nova-ve/iourc /var/lib/nova-ve/cluster
   ```
4. Re-import the Postgres dump:
   ```bash
   sudo -u postgres pg_restore --clean --if-exists -d novadb /backup/source/novadb-YYYY-MM-DD.dump
   ```
5. Restart the backend so it loads the restored configuration and lab JSON files:
   ```bash
   sudo systemctl restart nova-ve-backend
   ```
6. Re-import images if not part of the backup set:
   ```bash
   cd "${NOVA_VE_REPO_DIR:-/var/lib/nova-ve/nova-ve-git}"
   sudo ./deploy/scripts/import-eveng-templates.sh
   ```

## What is *not* in any backup

- Running node state. nova-ve does not snapshot live VM RAM. After restore, every node is back to "stopped"; the next start re-builds runtime state from the lab JSON and continues from the node disk, when the disk was restored.
- Host network configuration (apart from what `install.sh` re-creates).
- TLS certificates for Caddy (if you set up custom cert provisioning outside the bundled flow).
