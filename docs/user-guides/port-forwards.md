# Port forwards

A port forward publishes one port of a node on the nova-ve host. A client outside the lab connects to that port and reaches a service the node runs: a web page, an SSH server or a DNS resolver. VMs and containers take port forwards; IOL and Dynamips nodes do not.

## Adding a forward

1. Open the node editor.
2. In **Port forwards**, select **Add a port forward**.
3. Fill the rule and save the node.

| Field | Meaning |
|---|---|
| **Protocol** | TCP or UDP. |
| **Host port** | Port on the nova-ve host. Leave it empty to pick a free port when the node starts. |
| **Interface** | The VM's NIC the forward leaves through. VMs only. |
| **Target address** | The address the forward connects to. Leave it empty for the node's own address on that interface. |
| **Console** | Binds the rule to the primary or the secondary console. That console then uses the host port and the target port of this rule. |

A node takes up to 32 rules. The server rejects a rule with an unknown protocol, a target port outside 1–65535, a host port outside 1024–65535, a malformed target address, or two rules on the same host port and protocol. The rules apply when the node next starts.

## What a forward needs

The interface of a rule decides how the forward reaches the node.

| Interface | How the forward works | Target address |
|---|---|---|
| Uplink interface of a VM | QEMU's user-mode networking forwards the port to the guest. | Must be empty: the forward reaches the node itself. |
| Interface on a lab network that has a bridge subnet | A proxy on the host connects to the address. | Required, and inside the bridge subnet. |
| Management NIC, wired as a DHCP client | A proxy on the host connects to the node's management address on the lab management bridge. | Optional; the management bridge subnet only. |
| Management NIC, wired with a static address | A proxy in the node's management namespace connects to the node's address. | Optional; another address of the management segment. |
| Management NIC, wired as a DHCP server | A proxy in the node's management namespace connects to the management target after the lease is bound. | Must be empty. |
| Container | A proxy on the host connects to the container's loopback address. | Optional. |

A VM with a management NIC sends a rule without an interface through that NIC. Other VMs send it through the first interface. A rule on an interface that offers none of these paths refuses the start, and the error names the interface.

An interface is an uplink when its entry in the lab file carries `extras.uplink: true`; the node editor and the API have no switch for it.

The management NIC and its three wirings are described in [Management NIC](management-nic.md).

## Finding the port

Start the node and open its info panel. Below the node details it lists the forwards of a running node:

| | |
|---|---|
| Forward host | `192.168.7.9` |
| TCP 40001 | `10.0.0.9:8080` |

The host port comes from one of three ranges: 20001–24999 for an SSH console, 30001–34999 for an HTTP or HTTPS console, and 40001–45000 for every other forward. Operators change them with the `CONSOLE_PORT_RANGE_SSH`, `CONSOLE_PORT_RANGE_HTTP` and `PORT_FORWARD_RANGE` settings.

## Nodes on other hosts

The forwards of a node placed on another host listen on that host. The controller relays each TCP forward to a port of its own, and the info panel lists the relay ports with the controller as the forward host. A UDP forward stays on the host that runs the node, and the info panel names that host. A relay port is chosen by the operating system and lies outside the ranges above.

## Life cycle

- A proxy of a QEMU node exits with the QEMU process. The next start of the node starts it again.
- Opening a console of a node restarts a forward proxy that died.
- Stopping the node stops every forward proxy. An uplink forward needs none.
