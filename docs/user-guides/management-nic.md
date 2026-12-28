# Management NIC

A management NIC is an interface of a node that leads to the host and to the
management interfaces of the other nodes of the lab. Use it to reach a node's
operating system while its data interfaces carry lab traffic.

## Attach one

1. Stop the node and open its editor.
2. Tick **Attach a management NIC** under **Management NIC**.
3. Save and start the node.

The options of a running node are read-only, so the NIC is attached at the
next start.

A Docker node gets one more interface inside its container, `mgmt0`, with a
static address on the lab's management bridge.

## Choose the wiring of a QEMU node

**Wiring** offers three ways to connect the NIC.

### DHCP client on the lab management bridge

The NIC takes its address from a DHCP server that nova-ve runs on the lab's
management bridge. The server knows the NIC's MAC and always offers the same
address. It offers an address only: the NIC gets neither a default route nor
a DNS server. It reaches the host and the management interfaces of the lab's
other nodes on that bridge.

The server starts with the first QEMU node that uses it and stops when the
last one stops. Deleting the lab removes the management bridge.

### Static address on a segment of its own

Enter the node's address under **Device address**. nova-ve gives the node a
segment of its own and puts the host on its other end. The host end takes the
first usable address of the subnet other than the device address. Enter
another one under **Host address** to choose it.

Configure the node's operating system with the device address you entered.

### Node serves DHCP on a segment of its own

The node runs a DHCP server on its management interface. nova-ve puts a DHCP
client on the other end of a segment of its own and takes the address the node
offers. The host end records the node's router, or the node's DHCP server
address when it hands out none, as its management target. Enter an IPv4
address under **Management target** to record a different one.

Each node in these last two wirings has a segment of its own, so the nodes of
one lab can share a subnet and an address on their management interfaces.

## Place the NIC in a QEMU node

**Position** chooses where the guest sees the NIC:

- **After the data interfaces** (the default) adds it as the guest's last NIC.
- **Interface 0** makes it the guest's first NIC and takes interface index 0.
  The data interfaces keep the remaining indices.
- **A chosen interface** puts it at the index entered under
  **Interface index**.

A link cannot use the interface index the NIC occupies. The canvas marks that
port `mgmt`. A node whose lab file has a link there fails to start with a
message that names the interface.

## Templates that attach one

These templates reserve interface 0 for management and add a second
[web console](console-access.md). For static addresses, the forwarding
target must match the address configured in the guest.

| Template | Management address | Web console |
| --- | --- | --- |
| FortiGate, FortiAnalyzer, FortiManager, FortiWeb, Palo Alto | DHCP client | HTTPS |
| Check Point Security Gateway | `10.0.0.111/24` | HTTPS |
| FortiADC | `192.168.1.99/24` | HTTPS |
| Huawei USG6000v | `192.168.0.1/24` | HTTPS on port 8443 |
| OPNsense | `192.168.1.1/24` | HTTPS |
| Cisco vWLC | `192.168.1.1/24` | HTTP |

## Limits

- Only QEMU nodes choose a position or a wiring other than the lab management
  bridge.
- A device address is an IPv4 address with a prefix length from `/1` to
  `/30`. A host address and a management target are IPv4 addresses.
- Loopback, link-local, multicast, unspecified and reserved addresses are
  refused for all three.
