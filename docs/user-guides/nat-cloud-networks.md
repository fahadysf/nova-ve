# NAT-Cloud networks

A NAT-Cloud network is the lab network type to use when nodes need outbound
access beyond the isolated lab. It is still a nova-ve bridge, so nodes attach
to it the same way they attach to an isolated bridge, but nova-ve also adds a
host gateway, DHCP, IPv4 forwarding, and outbound NAT through the host
interface that owns the default route.

Use NAT-Cloud for Docker or VM nodes that need package repositories, external
DNS, license checks, or other outbound-only access. Use a regular isolated
bridge when the segment should only connect nodes inside the lab.

## Create one

1. Open a lab in the canvas.
2. Add a network and choose **NAT-Cloud** as the network type.
3. Leave **CIDR**, **Gateway**, **Egress** and the DHCP range blank for the
   default behavior, or set them.
4. Attach node interfaces to the NAT-Cloud network the same way you attach
   them to an isolated network.
5. Start or restart the attached node so it can request a DHCP lease.

By default nova-ve allocates a `/24` from `10.255.0.0/16`, assigns the bridge
gateway as `.1`, and serves DHCP from `.100` through the last usable address.
For example, a default NAT-Cloud subnet can lease addresses such as
`10.255.0.144` to attached clients.

A Docker node keeps the same MAC address across restarts, so the DHCP server
recognises it and normally offers the same IP address again. nova-ve derives
the MAC address from the lab, node and interface, and uses the interface's
planned MAC instead when one is set to a unicast address. After an upgrade from
a release that used random addresses, a node changes MAC address once, at its
next start.

A subnet that overlaps a host interface or another NAT-Cloud is rejected;
the dialog shows the reason next to the field and keeps what you typed.
An isolated bridge may share the subnet only while it does not run DHCP
(see [Bridge subnets and DHCP](bridge-dhcp.md)).

## Editing a NAT-Cloud

Choose **Configure…** in the network's context menu to reopen the dialog
in edit mode. DHCP and its range can be changed; the CIDR, gateway and
egress interface are fixed once the network exists, and the dialog says
so. Members of a shared NAT-Cloud cannot change the owner's settings.

The dialog shows the live state of the DHCP server and how many leases it
has handed out, and warns when the server's real state differs from the
setting; a server that has drifted can be started or stopped from there.
**Network Info** shows the same status together with the current leases.

## Turning DHCP on or off

Right-click the NAT-Cloud and choose **Enable DHCP** or **Disable DHCP**, or
change it in **Configure…**. The bridge and its links stay as they are.
Disabling DHCP does not withdraw leases already given out: nodes keep their
addresses until the lease expires (12 hours) or they renew it.

## What nova-ve configures

When the network is created or reconciled, nova-ve:

- creates the lab bridge if needed;
- assigns the configured gateway address to that bridge;
- enables host IPv4 forwarding;
- resolves the host egress interface from the live default route unless you
  configured an explicit egress interface;
- applies outbound masquerade NAT for the NAT-Cloud subnet;
- applies forwarding allow rules for outbound traffic and established return
  traffic; and
- starts a per-bridge `dnsmasq` DHCP process when DHCP is enabled.

Docker hosts commonly set the `FORWARD` path to drop by default. nova-ve
therefore installs the NAT-Cloud forwarding rules in Docker's `DOCKER-USER`
chain when that chain exists, so Docker's firewall policy does not block the
lab clients.

## Upgrade behavior

Re-running `install.sh` on a host deployed by an earlier release deploys the NAT-Cloud helper
verbs and reconciles existing NAT-Cloud bridges after Docker and the backend
restart. The reconciliation is intentionally conservative: it re-applies DHCP,
NAT, and forwarding state only for NAT-Cloud bridges that already exist, and it
does not rewrite lab JSON.

Before stopping DHCP, the helper verifies the bridge's dnsmasq executable,
process credentials, and host namespaces, then sends signals through a Linux process
descriptor. If verification fails for a candidate daemon, the helper
reports the error and leaves the process in place. A DHCP restart in this
state stops before launching a replacement. Keep the Nova VE service
account distinct from dnsmasq's `nobody` runtime account.

The upgraded backend also reconciles deterministic Docker node container names
at node start. If a same-name nova-ve container is already running, nova-ve
adopts it into runtime state. If the same-name container is stopped, nova-ve
removes it before starting the node so Docker does not fail with a name
conflict.

## Troubleshooting

If a client receives a DHCP address but cannot reach the internet, check these
host-side facts:

```bash
ip route show default
cat /proc/sys/net/ipv4/ip_forward
sudo nft list table ip nova_ve
sudo nft list chain ip filter DOCKER-USER
pgrep -af 'dnsmasq.*nove'
```

Expected state:

- `ip route show default` shows the host egress interface.
- `/proc/sys/net/ipv4/ip_forward` is `1`.
- `table ip nova_ve` contains a masquerade rule for the NAT-Cloud subnet.
- `DOCKER-USER` contains one outbound and one established-return allow rule for
  the active NAT-Cloud bridge.
- `dnsmasq` is running for the bridge when DHCP is enabled.

If those are missing after an upgrade, re-run the installer:

```bash
curl -fsSL https://raw.githubusercontent.com/fahadysf/nova-ve/main/install.sh | sudo bash
```
