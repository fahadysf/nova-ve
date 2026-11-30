#!/bin/sh
set -eu

# Lab interfaces take their address from DHCP.
/usr/local/bin/nova-ve-eth0-dhcp &

telnetd -p 23 -l /usr/local/bin/console-shell
exec /usr/local/bin/nova-ve-rdp-server
