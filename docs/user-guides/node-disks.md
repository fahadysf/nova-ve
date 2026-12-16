# Node disks

A QEMU node's disks can be managed by identity. Each disk is an object with a
stable id; its slot, bus and boot role are stored on the node instead of being
derived from an overlay file name. The runtime stores the data in a
`<disk-id>.qcow2` file in the node's work directory and keeps a symbolic link
named after the slot (for example `virtioa.qcow2`) for the QEMU command line.

Nodes that have not been upgraded yet keep their existing file-name layout and
QEMU command line. Upgrading records the current effective layout and leaves
the command line identical.

## Open the Disks section

Stop the node and open its editor; expand **Disks** (QEMU nodes only).

A running node shows its disks read-only — stop it to make changes. A remote
node (placed on another compute host) is also read-only.

A legacy node shows the layout derived from its image and current settings with
an **Upgrade to managed disks** button. Upgrading is also done automatically by
the first disk operation. The node's **Disk bus** field is ignored once a
managed layout exists; each disk carries its own bus.

## Manage disks

Every operation requires a stopped node:

- **Add blank disk** — choose bus, slot and size (default 10 GiB, at most
  4096 GiB).
- **Move** — change a disk's bus and/or slot, optionally making it the boot
  disk.
- **Swap** — pick a disk, then **Swap with** another to exchange their slots.
- **Detach** — keeps the disk and its data in the detached list.
- **Attach** — puts a detached disk back on a chosen bus and slot.
- **Grow** — set an absolute size in GiB; a disk never shrinks.
- **Delete** — two-step confirmation; removes the disk data and its slot link.

Detaching or deleting the boot disk hands the boot role to the next disk. A
disk's data file, slot, bus and boot role are checked against the platform's
slot limits before any file is touched; a refused layout leaves everything as
it was.

Work-directory disk files that no layout references (orphans) are listed in a
note and are never attached.

## Storage layout boundary

A node with one attached disk uses the single-disk layout and a node with
several uses the multi-disk layout. Moving between the two changes how QEMU
places storage and the guest's PCI addresses, so nova-ve refuses the operation
unless you confirm it in the dialog (the API requires `force: true`).

## Wipe and images

Wiping a node deletes its disks, slot links and managed layout; the next start
re-derives a fresh layout from the node's image. Changing the image of a
managed node does not move its disks: the layout stays as stored.

## API and MCP

The API lives under `/api/labs/{lab_path}/nodes/{node_id}/disks`:

- `GET` — list attached, detached and orphaned disks
- `POST …/migrate`, `…/move`, `…/swap`, `…/attach`, `…` (add blank disk)
- `POST …/{disk_id}/detach`, `…/{disk_id}/grow`
- `DELETE …/{disk_id}?confirm=true`

Mutation responses carry the lab `revision` for the next `If-Match` write.
A layout change is staged behind a work-directory journal and is idempotent to
resume if the backend stops mid-operation.

The matching MCP tools are `list_node_disks`, `migrate_node_disks`,
`move_node_disk`, `swap_node_disks`, `detach_node_disk`, `attach_node_disk`,
`add_node_disk`, `grow_node_disk` and `delete_node_disk`. Disk writes need
`labs:write`; `delete_node_disk` is destructive and is not routed through the
node-wipe approval flow.
