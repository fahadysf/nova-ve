# Vendor adapter coverage

After image migration, the importer attempts to emit a nova-ve template per priority-vendor image. Adapters live under `backend/scripts/import_eveng/adapters/`. The current supported set:

| Vendor | Image kind | Adapter |
|---|---|---|
| Arista vEOS | QEMU | `arista_veos.py` |
| Cisco CSR1000v | QEMU | `cisco_csr1000v.py` |
| Cisco IOL | IOL | `cisco_iol.py` |
| Cisco IOSv L2 | QEMU | `cisco_iosv_l2.py` |
| Cisco IOSv L3 | QEMU | `cisco_iosv_l3.py` |
| Cisco Dynamips (c3725, c7200) | Dynamips | `dynamips.py` — c3725 and c7200; c1700/c2600/c2691/c3620/c3640/c3745 are matched but flagged `needs-manual-review` because the runtime does not support them |
| Generic Linux | QEMU | `generic_linux.py` (catch-all for unmatched qemu images) |
| Juniper vMX | QEMU (paired VM) | `juniper_vmx.py` |
| Juniper vQFX | QEMU (paired VM) | `juniper_vqfx.py` |
| Juniper vSRX | QEMU | `juniper_vsrx.py` |
| MikroTik CHR | QEMU | `mikrotik_chr.py` |
| VyOS | QEMU | `vyos.py` |

Anything outside this set still has its image migrated — only the *template* layer is skipped. The image is available; hand-author a template under `/var/lib/nova-ve/templates/<type>/<key>.yml` (or create it in **Library → Images & Templates**) and the node modal picks it up.

## Paired-VM templates

Juniper vMX and vQFX ship as **paired VMs** — a routing-engine (RE) image and a packet-forwarding (PFE) image that must be launched together with a private bridge between them. The dedicated adapters emit a multi-node template that the "Add node" picker presents as a single entry; instantiating it produces the RE + PFE pair correctly wired up. See [#188](https://github.com/fahadysf/nova-ve/issues/188) for the paired-template flow.

## QEMU version selection

QEMU adapters carry each template's `qemu_version` through to node `extras`. At node start the runtime resolves it against the side-by-side QEMU builds installed under `/opt/nova-ve/qemu/<version>/` (installed by `install.sh` from the `nova-ve-qemu` companion release pack; see the `NOVA_VE_QEMU_*` knobs in the [Quick start](../getting-started/quick-start.md) table). Templates without a pinned version use the host default QEMU.

## Adding a new adapter

Each adapter inherits from `adapters/base.py` and implements `match(raw)` plus `convert(raw, image_dir)` — the latter returning a template dict validated by `template_schema.validate_template()`. To add a new vendor:

1. Drop a Python file at `backend/scripts/import_eveng/adapters/<vendor>.py`.
2. Implement `match()` and `convert()`.
3. Register the adapter in `adapters/__init__.py`.
4. Add a unit test under `backend/tests/scripts/test_import_eveng/` exercising a representative EVE-NG fixture.
5. Re-run the importer on a host that has the EVE-NG source tree.

See [Development → Backend](../development/backend.md) for the broader Python module layout.
