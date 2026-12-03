# Glossary

Project-specific terms, in alphabetical order.

**Adapter**
:   A Python class under `backend/scripts/import_eveng/adapters/` that converts one EVE-NG template into one nova-ve template. See [Vendor coverage](../importing-eveng/vendor-coverage.md).

**Autonomous mode**
:   Assistant mode that applies eligible changes in the open lab under a time, change and console-line budget. See [Autonomous mode](../user-guides/lab-assistant.md#autonomous-mode).

**Autonomous session (grant)**
:   Your explicit, time-limited opt-in to Autonomous mode for one conversation and lab. You can end it with **Stop**. See [Autonomous guardrails](../lab-assistant/security.md#autonomous-guardrails).

**Bridge**
:   The host-side Linux bridge behind a lab's isolated **network**, joining node interfaces at L2. Bridge name: `nove<lab_hash:04x>n<network_id>`.

**Bridge-Cloud**
:   A network that attaches nodes to a bridge the host owns (`br-eth*`), typically bound to a physical interface, so that lab nodes share the host's L2 segment. See [VMware deployment](../operations/vmware-deployment.md) for the hypervisor settings this can require.

**Canvas**
:   The drag-pannable Svelte Flow editor surface in the lab UI.

**Cluster**
:   One controller plus up to two enrolled compute hosts that run lab nodes. A standalone installation is not a cluster and needs no setup. See [Multi-host clusters](../development/cluster.md).

**Compute host**
:   A host enrolled with the controller on which nodes run. The controller's own host is also a compute host.

**Console**
:   An HTML5 terminal pane backed by Apache Guacamole. Tabbed or floating layout, chosen from the top bar.

**Console lease**
:   Temporary control of a console by an automated run. While the run holds it, the relay drops keys typed by a viewer.

**Console profile**
:   The server-side rules for a device family's prompts, sign-in, permitted commands and optional configuration and snapshots. See [Console profiles](console-profiles.md).

**Controller**
:   The nova-ve instance that owns the database, the lab files and, in a cluster, the placement of nodes on compute hosts.

**Display name**
:   The human-friendly name shown on the canvas (e.g. `mgmt-net`). nova-ve enforces uniqueness on display names within a lab — duplicate creates return HTTP 409.

**Dynamips**
:   A node runtime that emulates Cisco router hardware (c3725, c7200) to run unpacked IOS images. See [Dynamips nodes](../user-guides/dynamips-nodes.md).

**Implicit network**
:   A bridge that exists in runtime state but is not declared in the lab JSON (e.g. an auto-created management bridge). Implicit networks are excluded from display-name uniqueness checks.

**Info panel**
:   A floating, draggable card that shows metadata about a node or network. Opened from the `(i)` button on the node or network card. Max 4 open simultaneously; LRU drop.

**Instance ID**
:   A per-host UUID stored in `/etc/nova-ve/instance_id`. Bridge and TAP names derive from it, so interface names do not collide across hosts.

**Interface index**
:   The 0-based ordinal position of an interface within a node's NIC list. Used as the stable key for (node, interface) tuples in link endpoints and runtime attachment records.

**IOL**
:   Cisco IOS on Unix: a node runtime that runs IOS images as Linux processes on the host. Needs an IOURC license file.

**KSM**
:   Kernel Samepage Merging, the Linux memory deduplicator. The installer enables and tunes it so guests running the same image share memory pages.

**KVM acceleration**
:   The hardware-virtualization mode that makes QEMU nodes fast. Requires VT-x (Intel) or AMD-V (AMD) plus the `kvm` and `kvm-intel` / `kvm-amd` kernel modules. Verify with `egrep -c '(vmx|svm)' /proc/cpuinfo`.

**Lab**
:   A JSON file under `/var/lib/nova-ve/labs/` describing the topology, plus its per-node runtime state under `/var/lib/nova-ve/tmp/`. Owned by the `nova-ve` service user.

**Link**
:   An attachment between two endpoints. One endpoint is always a node interface; the other is either a node interface (peer link) or a network (network link).

**Live MAC**
:   The MAC address currently bound to a running node's interface, as observed by the backend MAC reader. Compared against the planned MAC to flag mismatches in the port tooltip.

**MCP (Model Context Protocol)**
:   The protocol external clients use to discover and call nova-ve tools at `/mcp`. See [MCP clients and tools](mcp.md).

**NAT-Cloud**
:   A lab network with a host gateway, DHCP and outbound NAT. See [NAT-Cloud networks](../user-guides/nat-cloud-networks.md).

**`needs-manual-review`**
:   A template status flag the importer sets when an adapter cannot fully convert a source template. The manifest entry carries a human-readable `reason`. See [Reading the manifest](../importing-eveng/manifest.md).

**Node disk**
:   The per-node qcow2 overlay under `/var/lib/nova-ve/tmp/<lab>/<node-id>/` that holds everything the node wrote on top of its base image. **Wipe**, and deleting the node or its lab, remove it.

**Observe mode**
:   Assistant mode that reads lab data and drafts proposals for you to review. Allowed console diagnostics are available when console access is enabled.

**Open slot**
:   The always-empty connection slot on a network pill, used to draw a new link. A network with N existing links displays N + 1 slots; the last one is the open slot.

**Paired-VM template**
:   A multi-node template that ships as one logical unit but spawns two coordinated VMs (e.g. Juniper vMX RE + PFE, Juniper vQFX RE + PFE).

**Personal access token**
:   An expiring credential for external clients, limited by its scopes, optional lab or folder grant, and the current permissions of its account.

**Pinned port label**
:   The small rounded interface-name pill that sits next to a connected port. Visible by default while a link is attached, hidden when the link is removed.

**Plan / approval**
:   A plan is the server's record of the proposed change. Your approval authorizes that stored change. See [What approval covers](../lab-assistant/security.md#what-approval-covers).

**Planned MAC**
:   The MAC the lab JSON declared for a node interface, before runtime. Compared against the live MAC at runtime.

**Port handle**
:   The small circle around a node's perimeter where a link attaches. Click + drag to draw a new link.

**Recording**
:   An asciinema capture of an in-browser console session, stored beside the lab and playable in the editor. See [Console access](../user-guides/console-access.md).

**Review mode**
:   Assistant mode that can request changes. The assistant shows an approval card and applies the stored request after you approve it.

**Runtime tracker**
:   The backend in-memory record of every running node — PID, console port, live MAC per interface, interface-to-bridge attachments. Cleared per-node on stop.

**Shared network**
:   A network owned by one lab that other labs join; every attached node is on the same L2 segment. See [Shared networks](../user-guides/shared-networks.md).

**Slot index**
:   The 0-based ordinal slot position on a network pill. Slot 0 is the lexicographically-first attached link; slot N (where N is the link count) is the always-open free slot.

**Snippet**
:   A reviewed command sequence run against a node's built-in console, with chosen outputs saved as captures. See [Console snippets](../user-guides/console-snippets.md).

**Template**
:   A YAML file that pre-fills the parameters of a new node: built in under `backend/templates/<type>/`, or imported, edited and hand-authored under `/var/lib/nova-ve/templates/<type>/` (legacy JSON files are still read).

**veth pair**
:   The pair of virtual Ethernet devices used to connect a Docker container to a host bridge. One end lives in the container's network namespace; the other end is enslaved to the bridge.
