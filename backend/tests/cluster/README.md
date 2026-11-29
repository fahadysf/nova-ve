# Three-host cluster qualification (#436)

Checks that three machines and the network between them can carry a Nova-VE
cluster. It does **not** test Nova-VE cluster features; passing these checks
is a precondition for the release acceptance tests.

| Check | Changes hosts |
| --- | --- |
| Architecture, OS, KVM, nested virtualization, CPU, memory, disk, tools | No |
| Distinct machine IDs and clock agreement | No |
| Bidirectional unfragmented underlay packets at the declared MTU | No |
| VXLAN forwarding between all pairs, untagged and VLAN 100, at the guest MTU | Yes |
| Oversize rejection and isolation of segments with overlapping addresses | Yes |

## Product API smoke (#436)

`test_cluster_product.py` drives the shipped application over HTTP: it logs
in through the real auth route, reads the cluster inventory, and — only when
a lab run ID is supplied — runs one throwaway lab through pinned node
placement, start/status, an optional remote console lookup and an optional
managed-network identity check, then stops the node, deletes the lab and
verifies it is gone. It never contacts compute hosts, executes nothing
itself, and never touches anything outside the one lab it created. The one
node it starts runs the product's documented container-command override
(``tail -f /dev/null``) so a generic image stays up; an image whose default
CMD exits immediately would fail the start before the app can resolve a
container PID.

| Check | Changes the app |
| --- | --- |
| `GET /api/cluster/hosts`, `/placement`, `/status` shape and enrolled hosts | No |
| Temporary lab, pinned and automatic node placement round-trip | Yes (one lab) |
| Start/status with the correct assigned host, then stop | Yes (one node) |
| Remote primary console endpoint, managed network identity | Only with the opt-ins below |

### Run

```bash
cd backend
NOVA_VE_PRODUCT_SMOKE=1 NOVA_VE_API_BASE=https://nova.example.com \
NOVA_VE_API_USERNAME=admin NOVA_VE_API_PASSWORD="$PW" \
python -m pytest tests/cluster/test_cluster_product.py -v
```

Add `NOVA_VE_CLUSTER_LAB_RUN=<run-id>` (6–32 chars of `a-z 0-9 -`, new per
run) for the lab lifecycle. Set `NOVA_VE_CLUSTER_HOSTS=1` to run against a
standalone install: the cluster routes must exist with only the local host
enrolled, and the pin falls back to the local host. Without
`NOVA_VE_PRODUCT_SMOKE=1` every live test is skipped; the offline guard
tests always run.

| Variable | Purpose |
| --- | --- |
| `NOVA_VE_API_TOKEN` | Alternative to username/password (preferred) |
| `NOVA_VE_API_VERIFY_TLS=0` | Accept a lab-only self-signed certificate |
| `NOVA_VE_CLUSTER_HOSTS` | Expected enrolled hosts, default 3 |
| `NOVA_VE_CLUSTER_PIN_HOST` | Pin a specific host id instead of the first ready remote |
| `NOVA_VE_CLUSTER_NODE_TYPE/TEMPLATE/IMAGE` | Node to start; defaults `docker`/`docker`/`alpine:latest`, started with the documented `extras.command` override so a generic image stays running |
| `NOVA_VE_CLUSTER_CONSOLE=1` | Also check the remote primary console endpoint |
| `NOVA_VE_CLUSTER_NETWORK=1` | Also create a managed network with a service host |
| `NOVA_VE_CLUSTER_START_TIMEOUT` | Seconds to wait for `running` (default 300) |

Credentials live only in the environment: failure messages are redacted and
nothing is committed. The lab is named `zz-436-product-smoke-<run-id>`; the
tests refuse to stop, delete or report any lab whose path does not match
that pattern, disposal runs in the fixture teardown even after a failure,
and the last check verifies the lab is gone and no file with this run's
name remains in the user's tree. A deleted lab is proven by a plain HTTP
404 or by the app's legacy missing-lab answer — HTTP 200 carrying a JSend
failure envelope with `code` 404 — and by nothing else: a success envelope
never counts, so a lab that still loads is never mistaken for a deleted
one, and neither is a refusal or an unreachable server. Disposal (and the
teardown that repeats it) is idempotent: once the lab answers either
shape, there is nothing left of this run to stop or delete.

### Unsupported setups

- An account that is not an admin: host listing is admin-only.
- A build without the `/api/cluster` routes (pre-#436): the live tests fail
  by design rather than skip.
- `GET`-blocked proxies or TLS-terminating proxies that rewrite the API:
  point `NOVA_VE_API_BASE` at the controller origin.
- The console check needs a started node on a remote host; the network
  check needs DHCP-capable isolated bridges on the service host. The
  service host itself must be enrolled, not draining, and able to carry
  cross-host networks — the product refuses anything else at network
  create, and the check reports that refusal instead of passing.

### Contract gaps (asserted anyway, listed for the controller lane)

The assertions follow the #436 controller contract. The payload of a remote
console beyond host/port/console mode (any token field is checked when
present), and the cluster fields of network info (scope, participating
hosts, VNI) are not in the contract; only the documented subset is checked.
Node placement (`placement_host_id`, with an explicit null meaning
automatic) and a managed network's `config.service_host_id` are in the
contract and asserted as round-trips: the network check pins the service
host to the same host as the node placement, so a cluster that silently
dropped either field fails the run.

## Requirements (underlay checks)

- Python 3.12 with the backend requirements on the machine running pytest.
- Key-based SSH to each host with its host key already trusted. Host keys are
  never accepted automatically.
- For the dataplane checks: passwordless `sudo`, and UDP `vxlan_port` open
  between the hosts. The harness does not edit firewall rules.
- IPv4 underlay on a trusted or encrypted network; VXLAN is unencrypted.

### Transport and MTU arithmetic

The transport under qualification is the one Nova-VE uses between compute
hosts: VXLAN in IPv4 UDP (default port 4789) with static FDB peers, carrying
guest Ethernet frames with at most one 802.1Q tag. A tagged guest frame costs
54 bytes on the underlay (20 IPv4 + 8 UDP + 8 VXLAN + 14 Ethernet + 4 tag),
so each segment is built at the MTUs the underlay can actually carry:
`underlay_mtu` minus 50 untagged, 4 less for the VLAN sub-interface, and the
oversize check proves that limit is enforced. VXLAN devices are created with
DF set: a guest frame too large for the underlay is dropped and reported,
never fragmented onto the outer packet. This arithmetic is proven compatible
on an encrypted IPv4 underlay carrying full-MTU guest frames, untagged and
tagged, in both directions.

`underlay_mtu` must be at least 630, a derived floor rather than an
arbitrary one: 576 is the smallest usable guest IPv4 MTU (RFC 791 requires
every IPv4 host to accept 576-byte datagrams, and the overlay helper
enforces the same floor), and the smallest acceptable underlay is the one
that still carries a full tagged 576-byte guest frame, 576 + 54.

A raw LAN and an encrypted tunnel are qualified the same way: point the
inventory at the addresses the overlay will use and declare that path's
effective MTU — for a tunnel, the tunnel interface's MTU. A raw LAN is a
separate run with its own inventory: it proves nothing about a tunnel
between the same hosts, and neither run covers a path the inventory does
not name.

### Free-space floor

The disk check compares the free space under `/var/lib` with the run's
floor, `min_free_disk_kib` in the inventory. The default is derived, not
arbitrary: 10 GiB is the shipped application's own runtime storage
admission — `mindisk`, the number `/api/system/status` and
`/api/system/poll` report next to the free space they measure, so a host
below it is one the product itself refuses to run labs on — plus a 1 GiB
round-up of what a qualification stages on top of the installed product
(the product smoke's docker node image, alpine, is ~13 MiB, with writable
layers and logs inside the round-up). The floor is configurable per run,
but values below the product's 10 GiB admission are rejected: the harness
must not qualify a host the application itself would refuse, so lowering
the harness number never bypasses the product's storage validation. Raise
the floor — don't lower it — when a run stages licensed multi-GiB vendor
images; the preflight message always names the floor it applied.

## Run (underlay checks)

Copy `inventory.example.json` **outside the repository** and edit it. Use a new
`run_id` for every run. `underlay_mtu` is the MTU you expect to hold between
every pair of hosts — the tunnel interface's MTU when the underlay is
encrypted, not the physical network's.

Read-only checks:

```bash
cd backend
NOVA_VE_CLUSTER_SMOKE=1 NOVA_VE_CLUSTER_INVENTORY=/path/to/inventory.json \
  python -m pytest tests/cluster -v
```

Dataplane checks, **only on hosts you will throw away**. First mark each one:

```bash
echo "<run_id>" | sudo tee /etc/nova-ve-disposable-test
```

Then add `NOVA_VE_CLUSTER_MUTATE=<run_id>` to the command above.

Without these variables the live tests are skipped; the offline safety tests
always run.

## What the underlay checks create, and cleanup

Per host: two network namespaces named `n436-<tag>-{1,2}`, each holding one
VXLAN interface and one VLAN sub-interface. `<tag>` derives from `run_id`. No
bridge, route, firewall rule or address is added to the host namespace.

Cleanup runs automatically, including after a partial setup, and verifies that
the names are gone. If a run is interrupted:

```bash
cd backend/tests
python -m cluster.harness cleanup /path/to/inventory.json
```

Setup refuses to start unless the marker on every host matches `run_id`, or if
any of its names already exist. Cleanup changes only hosts whose marker
matches, continues past hosts that fail, and reports them. Delete the marker, or
the disposable hosts, when finished.
