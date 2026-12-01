# Ubuntu 26.04 LTS ISO Provenance

Current baseline media for the first nova-ve deployment lane:

- Filename: `ubuntu-26.04.1-live-server-amd64.iso`
- Official release page: `https://releases.ubuntu.com/26.04/`
- Official checksum file: `https://releases.ubuntu.com/26.04/SHA256SUMS`
- Expected SHA256: `cc8a95cde20f6ced61a322420de00f10cc3c90ced545daa46cb9c1a117f1d927`

## Acquisition

1. Download the ISO from the official Ubuntu release page.
2. Download the matching checksum file from the same official location.

## Checksum Verification

Example:

```bash
cd ~/Downloads
sha256sum ubuntu-26.04.1-live-server-amd64.iso
grep 'ubuntu-26.04.1-live-server-amd64.iso' SHA256SUMS
```

The two SHA256 values must match exactly before the image is used for validation.

## Base OS Rule

Use the Ubuntu 26.04.1 LTS point-release AMD64 server ISO as the base OS for the supported deployment lane. Do not use pre-release media for new installs.

## Validation Record

Validated on 2026-12-01 with nova-ve commit `7e9a866`, on an x86_64 virtual machine with nested virtualization:

| Check | Result |
|---|---|
| Runner prerequisites script, twice on a fresh install | Passed |
| `install.sh` with Bridge-Cloud enabled, including the reboot | Passed |
| Smoke check, during the install and after the reboot | Passed |
| QEMU node under KVM, with its console in the browser | Passed |
| NAT-Cloud DHCP lease and outbound ping from that node | Passed |

Package versions at validation time. The installer takes packages from the Ubuntu archive, so later installs can receive newer ones.

| Package | Version |
|---|---|
| `linux-generic` | `7.0.0-30.30` |
| `qemu-system-x86` | `1:10.2.1+ds-1ubuntu3.3` |
| `nftables` | `1.1.6-1` |
| `dnsmasq-base` | `2.92-1ubuntu0.5` |
| `docker.io` | `29.1.3-0ubuntu4.1` |
| `docker-compose-v2` | `2.40.3+ds1-0ubuntu1` |

Notes:

- The validation found no problem with KVM, `nftables` or per-network `dnsmasq` behaviour.
- After installation, the distribution's own `dnsmasq.service` fails because port 53 is already in use, so `systemctl is-system-running` reports `degraded`. NAT-Cloud DHCP runs its own `dnsmasq` process and worked. (#511: provisioning now installs `dnsmasq-base` and disables the distro unit when it is failed, so fresh installs have no failed unit; a system `dnsmasq` running successfully is left alone.)

## Refresh Rule

When a newer official `26.04.x` point-release AMD64 server ISO becomes available from Ubuntu's official release channels:

1. update this document
2. rerun the validation lane using the newer official image

Do not switch to daily or unofficial media for the main validation lane.
