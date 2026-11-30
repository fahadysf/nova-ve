# Development

Contributor and architecture content. If you are an operator running labs, the rest of this site is what you want — this section assumes you are reading or modifying the codebase.

## Start here

- [Architecture overview](architecture.md) — the big picture: services, data flow, where state lives.
- [Backend](backend.md) — FastAPI app structure, HTTP API conventions, services, the EVE-NG importer module.
- [Frontend](frontend.md) — SvelteKit app structure, the canvas, design system.

## Specific subsystems

- [Node add/edit workflow](node-add-edit-workflow.md) — modal + backend contract for creating and editing nodes.
- [NAT-Cloud network](nat-cloud-network.md) — routed lab network design with DHCP and outbound NAT.
- [Design system adoption](design-system.md) — how the bundled design tokens propagated through the app.
- [Isolated bridge DHCP](bridge-dhcp.md) — how bridge subnets and their DHCP servers are wired on the host.
- [Multi-host clusters](cluster.md) — one controller with enrolled compute hosts: enrollment, agent upgrades, placement, maintenance and limits.
- [Deployment contract](deployment-contract.md) — what every host-side install must satisfy, what may not change without a contract bump.

## Research notes

- [Directional link impairment](link-research/link-impairment.md)
- [Endpoint packet capture](link-research/endpoint-packet-capture.md)

## CI

- [Self-hosted runner](ci/self-hosted-runner.md) — how the GitHub Actions self-hosted runner is set up.
- [Ubuntu 26.04 LTS ISO](ci/ubuntu-2604-iso.md) — base image notes for the CI runner.

## Contributing

See [`CONTRIBUTING.md`](https://github.com/fahadysf/nova-ve/blob/main/CONTRIBUTING.md) in the repo root for the canonical contributor guide (it lives at the root so GitHub's "Open a PR" flow surfaces it). [Local mirror →](contributing.md).
