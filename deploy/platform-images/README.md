# Platform images

Run `deploy/scripts/build-platform-images.sh` from the checkout to build the
images and add them to Nova VE's lab image catalog.

- **Browser Station** (`nova-ve/browser:latest`) provides Firefox, an Openbox
  desktop, a taskbar, a terminal, and the Nova VE wallpaper. Existing nodes
  can keep their VNC console. Choose RDP on the node to use a desktop that
  follows the size of its console window. VNC and RDP open separate Firefox
  sessions. Allocate more than 1 GiB to a node running both graphical
  consoles. For a standalone RDP-only container, set `NOVA_VE_BROWSER_VNC=0`.
- **Lab Desktop** (`nova-ve/desktop:latest`) provides an Alpine MATE desktop
  and the same wallpaper. It includes Firefox, Chromium, Wireshark,
  FileZilla, Remmina, FreeRDP, VLC, and tools for documents and archives.
  Network tools cover DNS, SNMP, DHCP, SSH, FTP, TFTP, packet capture, and
  throughput testing. Python, Ansible, NAPALM, Netmiko, Git, and a Java 8
  runtime are included. Start Apache/PHP, dnsmasq, SSH, FTP, and TFTP services
  as needed. The default console is RDP. The `lab` user has passwordless `sudo`
  inside the container, so `sudo <command>` and `sudo su -` both work. The
  grant covers this container only, not the host.

## Networking

All three platform images, including **Mgmt Server**
(`nova-ve/mgmt-server:latest`), configure `eth0` with DHCP by default. The
client waits for the link, so an interface connected or re-connected while the
node runs gets a new lease. It applies the address, default route, DNS servers
and MTU that the server offers, and sends the container hostname. Each new
lease is written to the container log. In a Nova VE lab, an interface keeps its
MAC address across restarts, so the server normally offers the same address.

An `eth0` that already has an IPv4 address, such as one set up by Docker
networking for a standalone container, is left unchanged. So is a hardware or
bridged NIC seen through host networking.

A lease renewal replaces addresses set by hand. To configure `eth0` yourself,
set `NOVA_VE_ETH0_DHCP=0` in the node's environment, or run
`pkill -f nova-ve-eth0-dhcp` inside a running node.

## Consoles and verification

Browser Station and Lab Desktop have a secondary telnet shell for use on lab
networks. In Nova VE, the built-in RDP launcher connects as the unprivileged
`lab` user. For a standalone container, set `NOVA_VE_RDP_PASSWORD` at startup
and connect with that password on port 3389. Leave the variable unset to
generate a password at startup. A container administrator can retrieve it from
`/run/nova-ve/rdp-password`. Each container generates its own TLS certificate.

Verify a running image with
`deploy/scripts/verify-platform-images.sh <kind> <container>`, where `<kind>` is
`mgmt-server`, `browser` or `desktop`. To test DHCP, start a disposable
container with `--network none --cap-add NET_ADMIN` and run
`deploy/scripts/verify-platform-images.sh dhcp <container>`.
