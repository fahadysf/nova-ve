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

**Wipe** in a node's right-click menu stops the node and deletes its guest disks and runtime state, so the node starts again from its base image with empty disks. For a Dynamips node, wipe (and node or lab deletion) also deletes its base NVRAM and flash files from the emulator's VM directory, while an ordinary stop/start keeps them so an **Unconfigured** boot reloads the guest's saved configuration. The lab JSON is unchanged; for a Docker node the wipe also deletes the volumes of its persistent paths. **Platform-held configuration backups survive wipe** — a QEMU node's configuration backup archives and an IOL or Dynamips node's full NVRAM recovery history with its active selection, plus any legacy snapshot. The confirmation dialog and wipe response tell you what is kept. To destroy those backups without wiping the guest's disks, choose **Purge backups…** on a stopped node and confirm. Deleting a node or a lab removes its backups along with everything else.

## Saving

Canvas changes are saved automatically. Every change you make on the canvas — adding / removing nodes, adding / removing links, moving nodes and networks — is committed to the lab JSON server-side as you make it. The frontend treats the lab JSON as the canonical source of truth, and re-fetches it whenever the live runtime view needs reconciliation.

### Saving an IOL, IOU or Dynamips snapshot

Save the device configuration inside the guest (`write memory`) and stop the node. Then choose **Save snapshot** in its right-click menu. This captures the last stopped run's NVRAM state as a new **versioned recovery point** and selects it — earlier points stay in the node's history. Capturing while the node is running is refused.

**NVRAM recovery…** in the node's right-click menu opens the recovery history: capture a point with an optional label, list points newest first, compare two points by component checksum, download a point's archive, delete inactive points, and review/select a point for the next **Saved** boot.

A typical go-back workflow: configure **A** → save in the guest, stop, capture A ("before change"). Reconfigure to **B** → save in the guest, stop, capture B. To return to A, open **NVRAM recovery…**, **Restore** point A, read the review (per-component create/replace/unchanged with hashes, plus any template/image mismatch to acknowledge) and **Select for next Saved boot** while the node is stopped, then start the node with **Saved** — the guest comes up with configuration A. An ordinary **Unconfigured** start in between would not have applied A: only the explicit **Saved** boot materializes the selection, and any ordinary start keeps booting the node's native NVRAM. If the node's NVRAM changed after the review, the selection refuses as stale — review again and retry.

**Saved** startup mode (the node's **Config** field) boots from a private copy of the selected recovery point; writes during that run do not alter the history until you capture again. **Unconfigured** uses the node's native NVRAM instead. Older IOL labs with the **Exported** startup setting now use **Unconfigured** behavior.

Choose **Export snapshot** in the node's right-click menu to download the active point as a TAR archive — the runtime-native archive a **Saved** boot would materialize (for Dynamips: a `manifest.json` with platform and per-file SHA-256 plus the VM's ROM/NVRAM file and any ROMMON variables under `files/`). The action is available while the node is running or stopped. The archive can contain private device configuration, so store and share it accordingly. **Wipe** keeps the full recovery history, the active selection and any legacy snapshot; **Purge backups…** (or deleting the node or lab) removes them.

See the [node configuration backup reference](../reference/node-config-backup.md#nvram-recovery-points-796) for the storage layout, limits, comparison rules, token-approval flow and API.

### Backing up node configuration

Templates that declare a configuration recipe — VyOS does, for the saved `config.boot` in its live-boot persistence filesystem — can have that configuration captured on demand with `POST /api/labs/{lab}/nodes/{node}/config-backup`. Capture is API-only; the node's right-click **Config backups…** dialog lists and downloads the captured archives and drives compare and restore, but never captures. The capture downloads the recipe's files from the node's own disk as a TAR archive with a manifest (capture time, method, per-file checksums, and which filesystem each file came from), so a recovery can be verified. Recipe paths are relative to a filesystem on the node's disk and may contain one wildcard segment (the VyOS recipe uses it for the boot version directory), so the capture also reaches files that live outside an inspectable operating system — the shipped VyOS rolling images included. The action needs `libguestfs-tools` installed on the host running the node — and on Ubuntu, the kernel images made readable for the service user (`sudo chmod 0644 /boot/vmlinuz-*`; kernel upgrades restore the restriction). No guest agent is required. See the [node configuration backup reference](../reference/node-config-backup.md) for the recipe schema, archive format and API.

- **Stopped node:** the files are read from the node's disk (its overlay, or the base image before the first start). The capture is labelled `stopped-clean` in the manifest.
- **Running node:** the platform first takes a point-in-time copy of the live disk through the hypervisor, then reads that copy. The guest is not paused, so the manifest labels the capture `crash-consistent` — like recovering configuration after a power cut. Save the configuration inside the guest first.

The backup is read-only: the node's disk is never written to, and the platform never issues a command inside the guest. Missing optional recipe files are noted in the manifest; a missing required file fails the backup. Each node keeps its backups under its runtime directory, a new capture never overwrites an earlier one, and **wipe** keeps them; **Purge backups…** or deleting the node or lab removes them. The archive can contain private device configuration, so store and share it accordingly.

### Comparing backups and the disk

**Config backups…** in the node's right-click menu also compares sources. Pick a **baseline** archive and a **candidate** — another archive, or the node's **stopped disk** — and **Compare**. Every recipe file is listed as added, removed, changed or unchanged with its size, checksum and which disk filesystem it came from; changed text files show a bounded diff (at most 64 KiB per side and 200 diff lines, flagged `truncated` when cut). A disk comparison needs the node stopped and never creates an archive. If the files you expected differ from the backup, capture a fresh backup via the API after saving in the guest.

### Restoring a configuration backup

To put a node's configuration back from a backup — for example after a **wipe** reset the node but kept the archives. The recovery flow is **capture via the API → Wipe → Restore via Config backups… → Start**:

1. **Stop the node.** Restoring reads and rewrites the stopped disk; a running node is refused, and the node stays down for the restore, so plan the downtime.
2. Open **Config backups…** and choose **Restore** on the archive. The review lists every recipe file as **create**, **replace**, **unchanged** or **disk only** — restore never deletes, and files only on the disk are left untouched.
3. Read the warnings. A `crash-consistent` archive (captured from a running node) may not reflect a clean shutdown. If the archive's template or image differs from the node's, the review says so and asks for an explicit acknowledgement before it can execute.
4. **Restore.** The platform writes the reviewed files onto a staged copy of the disk, verifies each one reads back exactly as the archive's checksums, and only then swaps the disk — replaced files keep their ownership and permissions, newly created ones land `root:root` `0600`. If the node's configuration changed since the review, the restore refuses as stale: review again and retry.
5. **Start the node** and check the configuration came back.

A restore requested by an API token works differently: the token's request waits in the **Configuration restore approvals** panel of your profile, you approve or deny it there, and the token then applies it by id within ten minutes of the request.

## Exporting and importing a lab bundle

On the **Labs** page, **Export** on a lab row downloads one `.tar.gz` bundle holding the lab's topology plus its platform-held configuration records: IOL and Dynamips NVRAM snapshots and every versioned recovery point (with the selected one marked), configuration backup archives, and finished startup-config console read/save records. Live guest disks and running state are never included.

**Import bundle** in the Labs toolbar uploads a bundle into the current folder as a **new lab** with a fresh identity, so importing next to the original never overwrites its runtime files. Every archive and manifest checksum is verified before anything is created; corrupt bundles are refused. After import, a summary lists the restored artifacts per node and flags any nodes whose template or image changed since export. Bundles can contain private device configuration, so store and share them accordingly.

## Deleting a lab

From the **Labs** page:

1. Hover the lab's row → click **Delete**.
2. Confirm with **Delete lab**. The dialog warns that the lab file and all of its nodes' disks and data are deleted immediately and may not be recoverable.

Deleting:

- Stops every node in the lab and waits for each stop to finish. A node that is busy makes the delete refuse with a lock error; retry a moment later.
- Tears down the lab's host bridges, stopping the DHCP server and removing the forwarding and NAT rules of NAT-Cloud networks. Bridges owned by the host (Bridge-Cloud) and by another lab (a shared network you joined) are preserved.
- Removes the lab's runtime directory (`/var/lib/nova-ve/tmp/<lab>/`) with every node's disks and data, then the lab JSON.

## Deleting a folder

From the **Labs** page:

1. Hover the folder's row → click **Delete**.
2. Confirm the deletion.

A personal access token deletes a folder only after the account's signed-in user approves the request. See [Delete a folder](../reference/mcp.md#delete-a-folder).

Deleting a folder deletes every lab inside it, nested folders included, each the way **Deleting a lab** describes: the nodes are stopped, the lab's bridges, DHCP/NAT state and Docker volumes are torn down, and every runtime directory is removed before the lab files and database rows go. A lab that cannot be cleaned up — a node is busy, or a compute host still holds nodes of an unreadable lab — refuses the whole deletion and leaves the folder with every lab file exactly as it was.

## Moving a lab

From the **Labs** page:

1. Hover the lab's row → click **Move…**.
2. Pick the target folder and click **Move**.

The lab keeps its file name and owner when moved. Every node must be [stopped](#changes-that-need-stopped-nodes). The **Shared** folder is a read-write space visible to every signed-in user. Outside Shared, a lab is accessible to its owner and administrators.

## Changes that need stopped nodes

These changes need every node of the affected labs to be stopped:

- moving, sharing or unsharing a lab;
- renaming a lab, or changing its name through the API;
- renaming a folder;
- transferring a lab or a folder to another user.

Otherwise the request is refused with `409` (reason `lab_running`) and nothing changes. The message names up to 10 of the nodes and says how many more there are. A node whose state cannot be verified counts as running. Stopped nodes keep their disks, which stay with the lab, including disks on another compute host. Deleting a lab or a folder is not covered by this rule: it stops the nodes itself.

## Renaming a lab

Renaming is available through the API (`POST /api/labs/_/{lab}/rename`) and the MCP `rename_lab` tool. The web UI has no action for it. The lab's owner or an administrator can rename a registered lab.

A rename changes the lab's name and its file name in the same folder. Without `filename`, the file name is the lab name with every character other than letters, digits, `-` and `_` replaced by `-`, then with leading and trailing `-` and `_` removed, plus `.json`; a name that leaves nothing becomes `lab.json`. A file name containing `/`, `\`, `?`, `#` or `%`, ending in `.v1.bak.json`, or consisting of `.json` alone is refused. So is a file name that already exists in the folder.

## Renaming a folder

On the **Labs** page, hover the folder's row and click **Rename**. The API and the MCP `rename_folder` tool do the same. Every lab in the folder moves with it, so all their nodes must be stopped. An account that is not an administrator can rename only a folder whose lab files are all registered to it.

## Sharing a lab

Share a lab by moving it into **Shared** (**Move…**, or the MCP `share_lab` tool). Every signed-in user can then see and change it, and anyone can move it between folders inside Shared. The registered owner does not change, so node starts still count against the owner's quota.

To take a lab out of Shared, move it to another folder or use `unshare_lab`. Only the owner or an administrator can do that. `unshare_lab` without a target returns the lab to the owner's folder.

## Transferring ownership

Transfers are available through the API (`PUT /api/labs/_/{lab}/owner` and `PUT /api/folders/_/{path}/owner`) and the MCP `transfer_lab_owner` and `transfer_folder_owner` tools. The web UI has no action for them. The new owner does not have to accept. The labs root and `Shared` itself cannot be transferred.

| What | Who can transfer it |
|---|---|
| Your own lab outside `Shared/` | You. |
| A folder outside `Shared/` that holds at least one lab, with every lab file in it registered to you | You. |
| Another user's lab, a folder that is not all yours, an empty folder, or anything under `Shared/` | An administrator. A personal access token also needs the `admin` scope. |

Where the lab or folder ends up:

- Under `Shared/`, or already inside the new owner's folder, it keeps its path.
- Otherwise it moves into the new owner's folder (the folder configured on the account, or one named after the user), keeping its own file or folder name. The transfer is refused if that name is already taken there, or if the account has no folder of its own to use.

These travel with a lab: node disks, configuration snapshots and backups, console recordings, snippet run history, saved console sign-ins, and the lab assistant's task progress and practice faults. Later node starts count against the new owner's quota. The previous owner loses access unless the lab is under `Shared/` or they are an administrator.

These do not follow a lab or folder to a new path, whether it was transferred, renamed or moved: folder or lab restrictions on personal access tokens, the folder setting on a user account, and the history of lifecycle operations.

In folder listings, a folder's `owner` is taken from its top-level folder name, so it names the new owner only when that account uses the folder named after the user. A lab's `owner` is always the registered one.

## Files and ownership

| Path | Owner | Purpose |
|---|---|---|
| `/var/lib/nova-ve/labs/<name>.json` | `nova-ve` service user | Lab topology |
| `/var/lib/nova-ve/tmp/<name>/<node-id>/` | `nova-ve` service user | Per-node runtime state (qcow2 overlays, logs, IOL snapshots) |
| `/var/lib/nova-ve/labs/<name>.json.lock` | `nova-ve` service user | Cooperative write lock used by the backend |

If you need to inspect a lab JSON from the host, `sudo cat /var/lib/nova-ve/labs/<name>.json | jq` is the canonical recipe.

For backing labs up, see [Backups](../operations/backups.md).
