#!/usr/bin/env bash
# Copyright (c) 2026 Fahad Yousuf <fahadysuf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
#
# Quality-control smoke check for the platform containers (#288).
#
# Usage:
#   deploy/scripts/verify-platform-images.sh mgmt-server <container-name>
#   deploy/scripts/verify-platform-images.sh browser <container-name>
#   deploy/scripts/verify-platform-images.sh desktop <container-name>
#   deploy/scripts/verify-platform-images.sh dhcp <container-name>
#
# Runs against a STARTED container (docker exec) and asserts the version
# floors declared for each image plus the console services the templates
# rely on (telnetd on 23, VNC on 5900, RDP on 3389, sshd on 22). Exits non-zero on the
# first failed assertion so build pipelines and operator checks stop loudly.
#
# ``dhcp`` plugs a test eth0 and DHCP server into any platform image. It needs
# a disposable container started with --network none --cap-add NET_ADMIN.

set -euo pipefail

kind="${1:-}"
container="${2:-}"

if [[ -z "$container" || ! "$kind" =~ ^(mgmt-server|browser|desktop|dhcp)$ ]]; then
  echo "usage: $0 <mgmt-server|browser|desktop|dhcp> <container-name>" >&2
  exit 2
fi

run() { docker exec "$container" /bin/sh -c "$1"; }
run_as_lab() { docker exec -u lab "$container" /bin/sh -c "$1"; }

say() { echo "verify($kind/$container): $*"; }

fail() {
  echo "verify($kind/$container): FAIL — $*" >&2
  exit 1
}

require_floor() {
  # require_floor <label> <observed-major> <observed-minor> <floor-major> <floor-minor>
  if (( $2 * 100 + $3 < $4 * 100 + $5 )); then
    fail "$1 version $2.$3 below floor $4.$5"
  fi
  say "$1 version $2.$3 >= floor $4.$5"
}

listener_up() {
  # listener_up <port> — busybox netstat is present in every platform image;
  # pgrep -x is NOT reliable across busybox versions (comm matching differs).
  run "netstat -ltn 2>/dev/null | grep -q ':$1 '"
}

verify_rdp() {
  listener_up 3389 || fail "RDP console is not listening on 3389"
  run 'test -s /run/nova-ve/rdp-password && [ "$(stat -c "%u:%a" /run/nova-ve/rdp-password)" = "0:600" ]' \
    || fail "RDP credential is missing or has incorrect permissions"
  run 'test -s /etc/xrdp/cert.pem && test -x /usr/libexec/Xorg && test -x /etc/xrdp/startwm.sh' \
    || fail "xRDP TLS or Xorg startup files are missing"
  say "RDP listener, TLS, credentials and Xorg startup files ready"
}

verify_lab_sudo() {
  # The lab user administers the desktop with sudo and no password (#691).
  # A plain command also proves that sudo resolves ip on its PATH.
  run_as_lab 'sudo -n true' || fail "lab user cannot run sudo without a password"
  [[ "$(run_as_lab 'sudo -n id -u')" == 0 ]] || fail "sudo does not run commands as root"
  run_as_lab 'sudo -n ip -br link show lo >/dev/null' || fail "sudo cannot find ip on its PATH"
  [[ "$(run_as_lab 'echo "id -u" | sudo -n su -')" == 0 ]] || fail "sudo su - does not open a root shell"
  say "lab user has passwordless sudo (sudo <command> and sudo su -)"
}

verify_wallpaper() {
  run 'test -s /usr/local/share/nova-ve/wallpaper.png' || fail "wallpaper asset missing"
  say "wallpaper asset present"
}

verify_telnet_shell() {
  listener_up 23 || fail "telnet console is not listening on 23"

  # One session that is dropped, never exited, as a closed console tab does.
  # A quote inside each marker prevents the input echo from matching.
  local console_state
  console_state="$(docker exec -i "$container" /bin/bash -s <<'EOF' 2>/dev/null || true
exec 3<>/dev/tcp/127.0.0.1/23
# A fresh tag per run, so a line left by an earlier attempt cannot pass this one.
tag="${RANDOM}${RANDOM}"
printf 'echo nova-ve-console-"ok"-%s; [ "$PWD" = "$HOME" ] && echo nova-ve-console-"home"\n' "${tag}" >&3
shell=no home=no saved=no
for _ in {1..10}; do
  IFS= read -r -t 1 line <&3 || continue
  [[ "${line}" == *nova-ve-console-ok* ]] && shell=yes
  [[ "${line}" == *nova-ve-console-home* ]] && { home=yes; break; }
done
# The command must reach the history file while the session is still open.
for _ in {1..10}; do
  grep -qs "nova-ve-console-\"ok\"-${tag}" "${HOME}/.bash_history" && { saved=yes; break; }
  sleep 0.5
done
exec 3>&-
sed -i '/nova-ve-console-/d' "${HOME}/.bash_history" 2>/dev/null
echo "${shell} ${home} ${saved}"
EOF
  )"
  local shell home saved
  read -r shell home saved <<<"${console_state:-no no no}"
  [[ "${shell}" == yes ]] || fail "telnet console does not offer a shell"
  say "telnet console offers a shell"
  [[ "${home}" == yes ]] || fail "telnet console does not start in the home directory"
  say "telnet console starts in the home directory"
  [[ "${saved}" == yes ]] || fail "telnet console does not save history before the session ends"
  say "telnet console saves history as commands run"
}

verify_eth0_dhcp_client() {
  if run '[ "${NOVA_VE_ETH0_DHCP:-1}" = 0 ]'; then
    say "eth0 DHCP is turned off"
    return 0
  fi
  # The bracket keeps pgrep from matching the shell that runs it.
  run 'pgrep -f "[n]ova-ve-eth0-dhcp" >/dev/null' || fail "eth0 DHCP client is not running"
  say "eth0 DHCP client running"

  case "$(docker inspect --format '{{.HostConfig.NetworkMode}}' "$container")" in
    default|bridge)
      run 'ip -4 -o addr show dev eth0 scope global | grep -q inet' \
        || fail "eth0 lost the address Docker assigned"
      say "eth0 keeps its Docker address"
      ;;
  esac
}

# plug_in_eth0 <first-three-octets> — give the container a new eth0 whose far
# end answers DHCP, as a lab network does after a node starts.
plug_in_eth0() {
  docker exec -i "$container" /bin/sh -s -- "$1" <<'EOF'
set -eu
net="$1"
ip link add nv-dhcpd type veth peer name nv-peer
ip addr add "$net.1/24" dev nv-dhcpd
ip link set dev nv-dhcpd up
cat > /tmp/nv-dhcpd.conf <<CONF
start $net.10
end $net.20
interface nv-dhcpd
lease_file /tmp/nv-dhcpd.leases
pidfile /tmp/nv-dhcpd.pid
option subnet 255.255.255.0
option router $net.1
option dns $net.1
option mtu 1400
CONF
: > /tmp/nv-dhcpd.leases
udhcpd /tmp/nv-dhcpd.conf
ip link set dev nv-peer name eth0
ip link set dev eth0 up
EOF
}

await_lease() {
  local net="$1"
  for _ in {1..30}; do
    if run "ip -4 -o addr show dev eth0 | grep -qF ' $net.' \
        && ip route show default | grep -qF 'via $net.1 ' \
        && grep -qx 'nameserver $net.1' /etc/resolv.conf \
        && grep -qx 1400 /sys/class/net/eth0/mtu" 2>/dev/null; then
      say "eth0 took its address, route, DNS and MTU from DHCP ($net.0/24)"
      return 0
    fi
    sleep 1
  done
  run 'ip addr show; ip route show; cat /etc/resolv.conf' >&2 || true
  fail "eth0 was not configured by DHCP on $net.0/24"
}

case "$kind" in
  dhcp)
    run '! test -e /sys/class/net/eth0' \
      || fail "needs a disposable container started with --network none"
    plug_in_eth0 10.231.0 || fail "could not plug in a test eth0 (is NET_ADMIN granted?)"
    await_lease 10.231.0
    run 'kill "$(cat /tmp/nv-dhcpd.pid)" && ip link del dev eth0' \
      || fail "could not unplug the test eth0"
    plug_in_eth0 10.232.0 || fail "could not re-plug the test eth0"
    await_lease 10.232.0
    ;;
  mgmt-server)
    python_version="$(run 'python3 -c "import sys; print(f\"{sys.version_info.major} {sys.version_info.minor}\")"')" \
      || fail "python3 not runnable"
    # shellcheck disable=SC2046
    require_floor "python" $python_version 3 13

    ansible_version="$(run 'python3 -c "import ansible; print(ansible.__version__)"')" \
      || fail "ansible import failed"
    ansible_major="${ansible_version%%.*}"
    ansible_minor="$(echo "$ansible_version" | cut -d. -f2)"
    require_floor "ansible-core" "$ansible_major" "$ansible_minor" 2 18

    napalm_version="$(run 'python3 -c "import napalm; print(napalm.__version__)"')" \
      || fail "napalm import failed"
    napalm_major="${napalm_version%%.*}"
    napalm_minor="$(echo "$napalm_version" | cut -d. -f2)"
    require_floor "napalm" "$napalm_major" "$napalm_minor" 5 0

    netmiko_version="$(run 'python3 -c "import netmiko; print(netmiko.__version__)"')" \
      || fail "netmiko import failed"
    netmiko_major="${netmiko_version%%.*}"
    netmiko_minor="$(echo "$netmiko_version" | cut -d. -f2)"
    require_floor "netmiko" "$netmiko_major" "$netmiko_minor" 4 4

    listener_up 22 || fail "sshd is not listening on 22"
    say "sshd listening (port 22)"

    verify_telnet_shell

    for tool in ssh iperf3 tcpdump git curl; do
      run "command -v $tool >/dev/null" || fail "$tool missing"
    done
    say "tools present: ssh iperf3 tcpdump git curl"

    verify_eth0_dhcp_client
    ;;
  browser)
    firefox_version="$(run 'firefox --version')" || fail "firefox not runnable"
    firefox_major="$(echo "$firefox_version" | awk '{print $NF}' | cut -d. -f1)"
    firefox_minor="$(echo "$firefox_version" | awk '{print $NF}' | cut -d. -f2)"
    require_floor "firefox" "$firefox_major" "$firefox_minor" 125 0

    verify_telnet_shell
    verify_rdp

    if run '[ "${NOVA_VE_BROWSER_VNC:-1}" = 0 ]'; then
      if listener_up 5900 || run 'pgrep -x Xvfb >/dev/null'; then
        fail "RDP-only browser started VNC or Xvfb"
      fi
      say "RDP-only browser has no VNC display"
    else
      listener_up 5900 || fail "VNC console is not listening on 5900"
      docker exec "$container" /bin/bash -c 'exec 3<>/dev/tcp/127.0.0.1/5900; read -t 5 -r banner <&3 && [[ "$banner" == "RFB 003."* ]]' \
        || fail "VNC console did not send an RFB greeting"
      say "VNC console sent an RFB greeting (port 5900)"

      run 'pgrep -x Xvfb >/dev/null' || fail "Xvfb is not running"
      say "Xvfb running"

      run 'pgrep -x openbox >/dev/null' || fail "window manager is not running"
      say "window manager running"

      run 'pids=$(pidof tint2) && for pid in $pids; do
        [ "$(readlink "/proc/$pid/exe")" = /usr/local/bin/tint2 ] || exit 1
      done' || fail "patched taskbar executable is not running"
      say "patched taskbar running"
    fi

    verify_wallpaper
    verify_eth0_dhcp_client
    ;;
  desktop)
    verify_eth0_dhcp_client
    verify_rdp
    verify_telnet_shell
    verify_wallpaper
    verify_lab_sudo

    for tool in mate-session marco caja mate-terminal engrampa eom pluma zathura firefox chromium \
                wireshark tshark dumpcap filezilla xfreerdp3 remmina vlc java dig snmpget iperf iperf3 mtr \
                traceroute tcpdump git ssh sshd lftp tftp in.tftpd dhcpcd dnsmasq \
                vsftpd httpd php85 vim asciidoctor dconf-editor xmllint xsltproc; do
      run "command -v $tool >/dev/null" || fail "$tool missing"
    done
    run '/opt/nova-ve/venv/bin/python -c "import ansible, napalm, netmiko"' \
      || fail "Python automation imports failed"
    say "desktop, network and automation tools present"
    ;;
esac

say "all checks passed"
