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

## Requirements

- Python 3.12 with the backend requirements on the machine running pytest.
- Key-based SSH to each host with its host key already trusted. Host keys are
  never accepted automatically.
- For the dataplane checks: passwordless `sudo`, and UDP `vxlan_port` open
  between the hosts. The harness does not edit firewall rules.
- IPv4 underlay on a trusted or encrypted network; VXLAN is unencrypted.

## Run

Copy `inventory.example.json` **outside the repository** and edit it. Use a new
`run_id` for every run. `underlay_mtu` is the MTU you expect to hold between
every pair of hosts.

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

## What is created, and cleanup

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
