# Directional link impairment

## Endpoint identity and saved state

An Ethernet link can have a different impairment profile in each direction. The profile belongs to a node interface attachment and resolves to its current TAP on the execution host. Link appearance uses separate presentation fields such as a label, line style, and color. Changing appearance has no effect on forwarding.

A root netem queue shapes traffic leaving a Linux device. On a guest TAP, this is traffic going **into the guest**. On a two-port bridge, an A → B profile belongs on B's TAP. A B → A profile belongs on A's TAP. On a shared segment, shaping one receiving port affects frames from every peer that reach that port. A synthetic Ethernet probe across a two-TAP bridge confirmed the one-way effect. [Linux TUN/TAP documentation](https://www.kernel.org/doc/html/latest/networking/tuntap.html#description) · [netem manual](https://github.com/iproute2/iproute2/blob/main/man/man8/tc-netem.8)

The endpoint configuration path stages the requested values, applies them to the current attachment when it exists, and retains them for subsequent starts. A live apply or persistence failure can require compensating host changes. A missing TAP can mean a saved profile is waiting for the next start. Carrier is a separate operation. A running VM's guest-visible link can be changed through its monitor, while attachment and bridge membership have their own lifecycle.

## Kernel enforcement

| Control | Host behavior |
| --- | --- |
| Delay and jitter | Delay adds a wait to packets. Jitter varies that wait and can affect packet order. |
| Loss | A random probability can discard individual packets. Burst loss requires a separate model and explicitly defined parameters. |
| Bandwidth | A rate in kbit/s limits the queue's transmission rate. Shaping precision depends on kernel timing and packet size. |
| Advanced options | Netem also supports distributions, correlation, duplication, corruption, explicit reordering, and a queue limit in packets. Options have dependencies. Reordering requires delay. |
| Reset | Delete the owned root queue and verify the kernel default. Repeating a reset succeeds when the default is already present. |

A focused broker can validate typed arguments, build the netem invocation, reserve its own root handle, and reject an independently managed root. Live inspection confirmed that delay, jitter, fractional loss, and rate appeared in queue readback. It also confirmed that repeated reset succeeded and a foreign root survived a refused apply. Normalize kernel readback units before comparing settings with the saved profile. For example, some JSON output represents delay and jitter in seconds, loss as a fraction, and rate in bytes per second.

A two-direction UI can issue two endpoint writes, which allows one direction to succeed when the other fails. The same risk exists when the two host writes are part of a single request. Validate both endpoints first, then compensate a partial host write and surface any failed compensation. Draw status from the latest endpoint reports after either direction changes.

## Nova VE touchpoints

- The v2 model uses one attachment link per node interface. The canvas collapses a two-ended implicit bridge into one rendered edge. The collapsed edge carries both attachment IDs.
- The revisioned link runtime API already exposes saved values, host capability, and observed state. It applies basic shaping through `host_net` for supported local QEMU TAPs and replays desired controls during node start and reattach. QEMU carrier control reports command acknowledgement. See [MCP and the lab assistant](../../reference/mcp.md#operate-a-lab).
- The existing fields under link `metrics` can carry topology or import data. Use the runtime `control` record for enforcement. Keep label, color, and routing in appearance metadata.
- Start with explicit receiving direction labels, pending state for stopped nodes, and a separate action for carrier. [Implementation proposal #473](https://github.com/fahadysf/nova-ve/issues/473)
