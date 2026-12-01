# Lab lifecycle

A lab is the JSON file at `/var/lib/nova-ve/labs/<name>.json`. Its **runtime state** (which nodes are running, console ports, live MACs, host bridges) is separate from the on-disk topology and lives in the backend's runtime tracker.

## Starting a node

- Click a node → **Start** in the right-click menu, hover it and use the in-card control, or
- use the canvas's **Start all nodes** control.

Starting a node:

1. Resolves the runtime (Docker, QEMU, IOL or Dynamips).
2. Builds + plumbs every interface (veth pair or TAP) into the right bridge.
3. Launches the process (Docker container, QEMU process, IOL instance or Dynamips router).
4. Records the runtime entry: PID, console port, started-at timestamp, and per-interface live-MAC state.
5. Flips the node's status dot from gray ("stopped") to amber ("starting") and then to emerald ("running").

If start fails, the node stays in the "stopped" state and the error surfaces in the backend log (`journalctl -u nova-ve-backend`).

## Stopping a node

- Click a node → **Stop**, hover it and use the in-card control, or use **Stop all nodes**.

Stopping:

1. Sends the runtime its terminate signal (Docker: `docker rm -f <id>`; QEMU: `kill` + cleanup).
2. Removes the veth / TAP devices from the host bridges.
3. Clears the runtime tracker entry.
4. Flips the status dot to gray.

The lab JSON is unchanged — node configuration survives stops. Re-starting the node re-creates the runtime state from scratch.

### What a Docker node keeps

Stopping a Docker node removes its container, so files written inside it are gone at the next start. To keep some of them, list the container paths in the node's **Persistent paths** field, one absolute path per line, for example `/root` or `/etc/frr`. The field can be edited while the node is stopped.

- Each path is stored in its own Docker volume on the host that runs the node. An empty volume is filled with what the image has at that path, so a kept path does not pick up later changes to the image; wipe the node to start from the image again.
- Every bundled Docker template lists `/root` by default, and the browser station and lab desktop also list `/home/lab`, so shell history, SSH keys and browser profiles survive a stop. Clear the field to keep nothing. Nodes created before this default existed keep an empty field until you fill it in.
- Removing a path from the field stops mounting it. Its stored data is deleted at the next wipe.
- A cloned lab starts with empty volumes.

## Wiping a node

**Wipe** in a node's right-click menu stops the node and deletes its runtime directory, so the node starts again from its base image with empty disks. The lab JSON is unchanged; for an IOL node the saved snapshot is removed as well. For a Docker node the wipe also deletes the volumes of its persistent paths. Deleting a node or a lab does the same.

## Saving

Canvas changes are saved automatically. Every change you make on the canvas — adding / removing nodes, adding / removing links, moving nodes and networks — is committed to the lab JSON server-side as you make it. The frontend treats the lab JSON as the canonical source of truth, and re-fetches it whenever the live runtime view needs reconciliation.

### Saving an IOL or IOU snapshot

Save the device configuration into native NVRAM before stopping the node. Then choose **Save snapshot** in its right-click menu. This captures the last stopped run and replaces any snapshot previously saved for that node.

**Saved** startup mode uses a fresh copy of this snapshot. **Unconfigured** preserves the node's native IOL NVRAM. Older labs with the **Exported** startup setting now use **Unconfigured** behavior.

Choose **Export snapshot** in the node's right-click menu to download the existing snapshot as a TAR archive. The action is available while the node is running or stopped. The archive can contain private device configuration, so store and share it accordingly. **Wipe** removes the node's saved snapshot.

## Deleting a lab

From the **Labs** page:

1. Hover the lab's row → click **Delete**.
2. Confirm with **Delete lab**. The dialog warns that the lab file and all of its nodes' disks and data are deleted immediately and may not be recoverable.

Deleting:

- Stops every node in the lab and waits for each stop to finish. A node that is busy makes the delete refuse with a lock error; retry a moment later.
- Tears down the lab's host bridges, stopping the DHCP server and removing the forwarding and NAT rules of NAT-Cloud networks. Bridges owned by the host (Bridge-Cloud) and by another lab (a shared network you joined) are preserved.
- Removes the lab's runtime directory (`/var/lib/nova-ve/tmp/<lab>/`) with every node's disks and data, then the lab JSON.

## Moving a lab

From the **Labs** page:

1. Hover the lab's row → click **Move…**.
2. Pick the target folder and click **Move**.

The lab keeps its file name — only its folder changes. You can move labs between your own folders and the **Shared** folder, a read-write space visible to every signed-in user (use it to publish a lab for others, or pick one up into your own folder). Moving a lab never disturbs a running node or its console: runtime state tracks the lab's internal ID, not its file path.

## Files and ownership

| Path | Owner | Purpose |
|---|---|---|
| `/var/lib/nova-ve/labs/<name>.json` | `nova-ve` service user | Lab topology |
| `/var/lib/nova-ve/tmp/<name>/<node-id>/` | `nova-ve` service user | Per-node runtime state (qcow2 overlays, logs, IOL snapshots) |
| `/var/lib/nova-ve/labs/<name>.json.lock` | `nova-ve` service user | Cooperative write lock used by the backend |

If you need to inspect a lab JSON from the host, `sudo cat /var/lib/nova-ve/labs/<name>.json | jq` is the canonical recipe.

For backing labs up, see [Backups](../operations/backups.md).
