# Endpoint packet capture

## Capture paths

An Ethernet capture starts at a resolved lab interface. Use the authorized lab, node, and interface to look up the current attachment on its execution host. Bind the worker to that runtime identity, since an interface name can be reused after a restart. The selected endpoint and actual observation point belong in the UI and capture metadata.

Two capture paths illustrate different observation points:

| Path | Packet source | Lifecycle |
| --- | --- | --- |
| Direct endpoint capture | A packet socket or libpcap reads the selected TAP. Host direction is relative to that interface. TAP outbound means traffic toward the guest. | A worker can return a bounded PCAP. A native Wireshark flow can also consume a PCAP pipe from a host capture process. |
| Mirrored browser capture | A `clsact` queue hosts matching filters on ingress and egress. Each filter mirrors frames into a dedicated veth. Its peer is in an isolated capture worker's namespace. | An authenticated viewer can show live packets and offer a PCAP download. Use a session identity to control creation, access, and teardown. |

An isolated Ethernet probe confirmed that the two mirror filters coexisted with root netem and carried both directions. With a deterministic loss rule, the egress mirror captured a frame that root netem dropped. A direct capture on the same receiving TAP did not see that frame. The hooks explain the difference: on this Linux transmit path, the egress classifier runs before root queuing, and the ordinary outgoing packet socket tap runs after dequeue, before the driver. A frame visible there can still be dropped by the driver. Compare observation points or queue counters when testing loss or delay. [Linux transmit path](https://github.com/torvalds/linux/blob/38fec10eb60d687e30c8c6b5420d86e8149f7557/net/core/dev.c) · [libpcap direction API](https://www.tcpdump.org/manpages/pcap_setdirection.3pcap.html)

## Isolation and cleanup

- Capture teardown can remove only the mirror filters and veth owned by that session. Live inspection confirmed that removing the mirror left the root impairment queue installed. A shared `clsact` can remain if another consumer may use it.
- A live viewer can use a short-lived authorized proxy route to a per-interface worker. Reopening or moving the viewer can reuse that session. Stop, cancellation, node exit, and an enforced deadline each need a cleanup path.
- Selecting a peer on another host changes the capture point. A peer can see different frames when delay, loss, or intermediate network behavior applies. Capture on the endpoint's actual execution host when available. If offering a peer instead, label it explicitly and require the operator to choose it.
- Use duration, byte, packet, and concurrency bounds. Treat capture files as sensitive, avoid putting packet data into logs, and keep browser capture private. Classic Ethernet PCAP stores timestamps and lengths with each packet. It has no per-packet interface or direction field. [PCAP savefile format](https://github.com/the-tcpdump-group/libpcap/blob/bbcbc9174df3298a854daee2b3e666a4b6e5383a/pcap-savefile.manfile.in#L150-L180)

## Nova VE touchpoints

- The existing capture route resolves the runtime interface and can relay to the assigned compute host. The privileged helper captures one TAP and the backend enforces bounded time, size, and packet count. See the [backend capture overview](../backend.md) and [MCP capture support](../../reference/mcp.md).
- The canvas port popover starts a capture through a shared frontend session that handles cancellation and download. Reuse it for the link inspector. Ask which endpoint to observe on a two-ended edge and preserve the choice while the capture is running.
- A bounded PCAP is the first milestone. A browser preview can build on the same endpoint identity, capability checks, and cleanup rules. [Implementation proposal #473](https://github.com/fahadysf/nova-ve/issues/473)
