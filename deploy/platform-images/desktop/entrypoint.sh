#!/bin/sh
set -eu

# Lab interfaces take their address from DHCP.
/usr/local/bin/nova-ve-eth0-dhcp &

# A home directory kept across starts can hold the lock of a Chromium that
# died with the previous container. Nothing runs yet, so every lock is stale.
rm -f /root/.config/chromium/Singleton* /home/lab/.config/chromium/Singleton*

telnetd -p 23 -l /usr/local/bin/console-shell
exec /usr/local/bin/nova-ve-rdp-server
