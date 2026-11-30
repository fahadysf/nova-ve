# Connecting nodes

A **link** in nova-ve attaches one node interface to a network (bridge) or to another node directly. The canvas surfaces this as a line between two endpoints.

## The two shapes of a link

| Shape | Endpoints | When to use |
|---|---|---|
| Node → Network | One node interface + one network (bridge) | The common case — you want a shared L2 segment that multiple nodes can join. |
| Node → Node (peer) | Two node interfaces | A point-to-point link with no shared bridge. Slightly leaner; cannot host more than two endpoints. |

## How networks work

A **network** is a Linux bridge on the host, named `nove<lab_hash:04x>n<network_id>` for a lab-owned bridge. Every node interface attached to that network gets a veth pair (Docker) or TAP device (QEMU, IOL, Dynamips) plumbed into the bridge. Besides plain bridges, a network can be a NAT-Cloud network (bridge plus DHCP and outbound NAT), a Bridge-Cloud network that reuses a bridge the host owns, or a network shared from another lab, which reuses the owner lab's bridge; see [NAT-Cloud networks](nat-cloud-networks.md) and [Shared networks](shared-networks.md).

In the canvas, networks are rendered as blue pill-shaped nodes with a connection count badge. Each network exposes **N + 1** slots: one slot per existing link plus one always-open slot for the next connection. Drag from a node port into the open slot to attach a new link.

!!! note "Display names are unique"
    nova-ve rejects creating two networks with the same display name (returns HTTP 409). The smart default-name picker in the canvas auto-skips conflicts (`net-1`, `net-2`, …). Backing bridges remain unique regardless of display name (each network has its own `network_id`).

## Drawing a link

1. Hover over a node — port handles light up around its perimeter.
2. Click + drag from a port handle.
3. Drop on:
    - a free port on another node — produces a peer link.
    - the open slot on a network — produces a node-to-network link.
4. The canvas commits the link to the lab JSON and — for Docker, QEMU and Dynamips nodes that are running — hot-attaches the interface at runtime. A Dynamips interface that has no TAP device yet waits for the node's next start. Running IOL nodes cannot be rewired: the canvas blocks the drag and asks for a restart.

## Pinned port labels

Connected ports display the interface name as a small rounded pill next to the port handle. The pill is visible by default so you can glance at the topology and read which interface is bound to which link, without hovering. Open ports (not yet linked) stay label-less.

The hover tooltip still works on a port — it shows the full planned MAC and live MAC (with mismatch warning) on top of the pinned label.

## Hovering over a link

Mouse near a link line and it boldens within ~3 px of the path. The wider hit area also makes the link easier to click — useful for deleting a single link or opening its config.

## Deleting a link

- Click the link line to select it.
- Press **Delete** or right-click → **Delete Link**.

The canvas cascades: the link is removed from the lab JSON, the interface is detached from the bridge at runtime, and any orphan runtime attachment is auto-healed on the next link change (so you do not have to chase ghost attachments by hand).

## Link settings

Open **Link settings** from the link's right-click menu, from the **Selected link** panel after you click a link, or with the keyboard: Tab to the link and press Enter (Shift+F10 opens its menu). The panel opens beside the canvas, or as a sheet on a narrow screen. Its heading names both devices and interfaces, or the device interface and the network for a link to a shared network. Escape closes it and returns focus to where you started.

### Appearance

Set the label, the color and the line routing (straight, curved or orthogonal) of the drawn link. **Lab default** returns color and routing to the lab's defaults. Changes preview on the canvas and are saved with **Save appearance**. A node-to-node link is stored as two endpoint records, which both receive the same appearance.

### Link behavior

Link behavior adds delay, jitter, loss and a bandwidth limit to traffic, and can bring a link's carrier down. It applies to QEMU nodes on the host that runs them. For any other endpoint the panel shows **Unavailable** with the reason.

Shaping acts on traffic as it **arrives** at an interface:

- On a node-to-node link, choose `A eth0 → B eth1` to shape traffic sent by A as it arrives at B, the reverse direction, or **Both directions**. When the two directions hold different values, **Both directions** shows both and asks you to confirm before one profile overwrites them.
- On a link to a shared network the scope is **Traffic arriving at this port from the network**: traffic from every peer on that network, as it reaches this port.

| Field | Range | Default |
|---|---|---|
| Delay | 0–10,000 ms | 0 |
| Jitter | 0–1,000 ms, at most the delay | 0 |
| Loss | 0–100 % | 0 |
| Bandwidth | 0–10,000,000 kbit/s; 0 is unlimited | 0 |

**Apply** saves the four values for the selected direction(s); **Reset impairment** sets them back to zero. The carrier is separate: **Bring link down** names the interface whose carrier changes and asks for confirmation, because it interrupts traffic through the interface; **Bring link up** restores it. A two-direction change is one operation: both endpoints change, or neither does.

Each endpoint shows its state:

- **Applied**: the node runs and the host reports the settings. Shaping is confirmed by reading the host's queue back; a carrier change is acknowledged by the hypervisor, which cannot report it back.
- **Saved for next start**: the node is stopped. The settings are applied when it starts.
- **Unavailable**: the endpoint cannot be controlled here, with the reason.
- **Needs attention**: what the host reports differs from the saved settings, or an operation could not be completed. Apply again or reset.

If someone else changed the lab after you opened the panel, nothing is overwritten: the panel offers **Reload and review**, and keeps your unsaved values. Links with shaping, a downed carrier or a running capture carry a small marker on the canvas: ≈ shaped, ⊘ carrier down, ◉ capturing.

## Capturing packets on an interface

Capture from a port (click the port and use the **Packet capture** section of its info panel) or from a link (**Capture packets** in its right-click menu, or the **Capture** section of **Link settings**). On a node-to-node link, pick the endpoint to capture; a link to a shared network captures on the device port, as the network itself cannot be captured directly. Choose a duration and press **Start capture**. The capture keeps running when you close the panel and can be cancelled from the capture bar; when it ends, the panel shows the packet count and why it stopped, and offers the PCAP for download.

A capture records what the host interface of the selected endpoint saw. It does not prove that a frame crossed the link, or that the guest received it.

The same capture is available through the API, which returns the PCAP file:

```bash
curl -b cookie-jar -o capture.pcap -D capture-headers.txt -X POST \
  "http://localhost/api/labs/<lab>.json/nodes/<node-id>/interfaces/<index>/capture?duration_s=10"
```

The node must be running, and only TAP-backed interfaces (QEMU, IOL, Dynamips) can be captured. The limits are `duration_s` (default 10, at most 60 seconds), `max_bytes` (default 8 MiB, at most 16 MiB), `max_packets` (default 10,000, at most 100,000) and `snaplen` (default 65,535); an out-of-range value is refused with status 400. The capture is held in memory, a host runs two at a time, and the response headers `X-Capture-Stop-Reason` and `X-Capture-Packets` say why it ended and how many packets it holds.
