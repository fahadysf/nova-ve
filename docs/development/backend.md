# Backend

Async FastAPI app under `backend/app/`. Driven by Pydantic schemas, talks to Postgres via SQLAlchemy async, and persists lab topology to JSON files on disk.

## Module layout

```
backend/app/
├── main.py             # FastAPI application, router wiring, exception handlers, version routes
├── openapi.py          # Swagger metadata: tag descriptions, API-wide conventions, shared error responses
├── config.py           # Settings (Pydantic BaseSettings)
├── database.py         # Async engine + session factory
├── dependencies.py     # FastAPI dependency injectors (current user, admin)
├── request_context.py  # Middleware exposing the client address to the audit writer
├── core/               # Constants and password / token security helpers
├── models/             # SQLAlchemy models — users, labs, pods, audit, HTML5 sessions
├── schemas/            # Pydantic request/response models
├── routers/            # HTTP + WebSocket route handlers
└── services/           # Business logic — pure Python, no FastAPI coupling
```

## HTTP API

The endpoint reference is generated from the code: Swagger UI at `/api/docs`, ReDoc at `/api/redoc`, and the raw spec at `/api/openapi.json`. Those URLs must stay under `/api/*` — the reverse proxy forwards `/api/*`, `/ws/*`, `/html5*` and the three root-level version routes (`/VERSION`, `/local_version`, `/online_version`) to the backend; paths match case-insensitively. `openapi.py` holds the tag descriptions and the API-wide conventions. Three things to keep in mind when adding a route:

- **Errors are reported two ways.** Most lab, folder, recording, library, snippet and management handlers return HTTP 200 with `{code, status, message}` in the body, where `code` carries the HTTP-like status. The link, network, user, Dynamips and system handlers answer with the real status code and the same body (a missing lab on link and network routes is still HTTP 200 with `code: 404`), and routes that raise `HTTPException` answer with FastAPI's `{"detail": ...}`. Clients must read the body. Declare the codes a route can really return — `COMMON_RESPONSES` is spread on the router, and router-level responses are merged into every route of that router.
- **Authentication is a dependency.** `get_current_user` accepts the `nova_session` and `nova_user` cookies or a bearer token; `get_current_admin` adds the role check. Routes with a `{lab_path}` additionally declare `LAB_ACCESS`, which allows administrators, the registered lab owner, or a lab in `/Shared` before the handler runs. An ownership transfer that only an administrator may make also needs the `admin` scope when it comes from a personal access token; handlers ask `may_act_as_admin`.
- **Summaries come from the function name** unless the route passes `summary=`. Give a route whose derived name says nothing (or the wrong thing) an explicit one.

A router mounted before another wins when both declare the same path and method (see the include order in `main.py`). A shadowed handler must set `include_in_schema=False`, otherwise the spec documents a handler that never runs.

WebSocket endpoints are not part of the OpenAPI spec. The single endpoint, `/ws/labs/{lab_path}?last_seq=<n>` in `ws.py`, authenticates from the cookies, replays the lab events after `last_seq`, sends `force_resnapshot` followed by a `lab_topology` frame when the replay ring no longer covers `last_seq`, and closes with code `1008` on an authentication, scope or missing-lab failure. `tests/test_openapi_spec.py` pins these spec properties.

## Routers

Each module under `routers/` mounts an `APIRouter` at a path prefix:

| Router | Prefix | Surface |
|---|---|---|
| `auth.py` | `/api/auth` | Login, logout, current-user profile, and registration (`/register` is administrator-only once an account exists). |
| `users.py` | `/api/users` | User CRUD. Listing, creating and deleting are administrator-only; a signed-in user may read and update their own profile (limited fields). |
| `folders.py` | `/api/folders` | Lab folder hierarchy. Listing entries carry an `owner`: a top-level `/<user>` folder is owned by that user (children inherit), `/Shared` by all users (`*`), `Running`/`Users` by `system`; labs report their stored owner. `PUT /api/folders/_/{folder_path}/owner` transfers a folder and its labs. Each listed lab also carries `nodes_running`, read from the runtime registry — updated at once on start/stop, and pruned of workloads that die on their own by the node heartbeat within one interval (after its 30 s post-start/stop window if it dies that soon) — and the Labs browser derives its virtual `Running` folder and running indicators from it. |
| `folder_approvals.py` | `/api/folders` | Human-approved folder deletion for personal access tokens (#782): request, read, decide and apply. Included before `folders.py`, whose catch-all would take these paths. |
| `labs.py` | `/api/labs` | Lab CRUD (delete, move, rename and owner transfer under `/api/labs/_/`), metadata, topology and layout, node CRUD and lifecycle, interfaces, consoles, node logs, QEMU command preview, node catalog, IOL snapshots, and the legacy network `PUT`. |
| `lab_build.py` | `/api/labs` | The one-operation lab build: `POST /api/labs/build` validates or creates a complete lab design (#439). |
| `capture.py` | `/api/labs` | Bounded packet capture of one running node interface (PCAP download) and the cross-host view of a lab's networks (#436). Included before `labs.py`. |
| `recordings.py` | `/api/labs` | Console session recordings: per-node recording status and control, lab recording list, delete, and cast / log / text downloads. Included before `labs.py`, like `snippets.py`. |
| `links.py` | `/api/labs/{lab}/links` | Link list / create / delete / patch. |
| `networks.py` | `/api/labs/{lab}/networks` | Network list / create / patch / delete, configuration validators, the live info panel, sharing, and runtime bridge reconciliation. Included before `labs.py`, so its handlers serve the verbs that `labs.py` also declares. |
| `listing.py` | `/api/list` | Vendor template + image listings, image upload, and registered node icons. |
| `system.py` | `/api` | Health (public, on `public_router`), status, poll, editable settings, IOURC license, QEMU versions, clouds, shared networks, log files and the activity log. |
| `dynamips.py` | `/api/dynamips` | Dynamips image catalogue and idle-PC calibration. |
| `docker_images.py` | `/api/docker/images` | Local Docker image listing and the administrator mark / unmark / pull curation. |
| `library.py` | `/api/library` | Image, template and icon library; administrator-only except listing icons. |
| `snippet_library.py` | `/api/library/snippets` | Console snippet definition library: list, view, create, edit, delete, import, export (#429). Administrator-only. |
| `snippets.py` | `/api/labs` | Console snippets per lab (#429): what a node's attached console may run, command preview, start/cancel of a run, run history and capture downloads. Included before `labs.py`, like `recordings.py`. |
| `cluster.py` | `/api/cluster` | Multi-host clusters (#436): compute-host enrollment, inventory, readiness checks, drain / resume, removal, placement options and cluster status. |
| `manage.py` | `/api/manage/labs`, `/api/manage/nodes` | Lab management views: lab instances, lab-wide stop / wipe (administrators), cross-lab node inventory (administrators). |
| `ws.py` | `/ws` | WebSocket event stream for labs (`/ws/labs/{lab_path}`); not part of the OpenAPI spec. |

## Services

Each service owns one concern. Routers stay thin and delegate everywhere:

| Service | What it owns |
|---|---|
| `auth_service` | Password hashing, session token issuance, role checks. |
| `audit_service` | User activity trail (#297): one row per security-relevant or destructive action, persisted best-effort (a failed write never fails the request). |
| `resource_quota` | Per-owner CPU / RAM quotas (`User.cpu`, `User.ram`, `-1` = unlimited) checked when a node starts. |
| `lab_service` | Lab JSON read/write, validation, schema upgrades. |
| `lab_relocation` | The stopped-nodes check before a lab is moved, renamed or transferred, and the update of its compute placements afterwards (#782). |
| `lab_paths` | Lab path normalisation and identity helpers. |
| `lab_lock` | Exclusive `flock` next to the lab file for every lab read-modify-write, plus the folder-namespace lock for folder and lab-membership changes. |
| `folder_service` | Lab folder hierarchy. |
| `link_service` | Link create / delete with cascading runtime detach. |
| `link_utils` | Pure helpers for link endpoint shape. |
| `network_service` | Bridge create / delete / rename, display-name uniqueness, NAT-Cloud + Bridge-Cloud runtime state. |
| `network_info_service` | Read-only details for one network, for the canvas info panel (#318). |
| `shared_network_service` | Cross-lab network sharing (#319). |
| `node_runtime_service` | Start / stop nodes, attach / detach interfaces at runtime, console ports and proxies. |
| `node_catalog_service` | Background refresh of the per-lab node catalog. |
| `runtime/` | Per-kind launchers (`iol`, `dynamips`) used by the runtime service, and `iol_console`, the standard-library-only process that owns one IOL node's console. |
| `runtime_mutex` | Per-(lab, node, iface) async locks gating runtime mutations. |
| `runtime_pids` | PID tracking and exit-watcher per running node. |
| `host_net` | Shell-out to the privileged helper for bridge / veth / TAP ops. |
| `dnsmasq_layout` | Secure dnsmasq state layout; refuses startup on the pre-#334 layout. |
| `mac_registry` | Live-MAC reader + planned-MAC comparator. |
| `template_service` | Template discovery and instantiation. |
| `qemu_versions` | Side-by-side QEMU version resolution (#278). |
| `docker_image_service` | Local Docker image listing/inspection. |
| `image_library_service` | User image library. |
| `icon_assets` | Pure PNG/SVG validation and the icon naming rules (#422). |
| `icon_library_service` | Shared icon library: validated, no-overwrite publishing and listing (#422). |
| `bridge_cloud_service` | Host Bridge-Cloud (`br-eth*`) listing. |
| `cloud_inventory_service` | NAT-Cloud egress inventory. |
| `iourc_service` | IOURC license storage/status for IOL nodes. |
| `guacamole_db_service` | Wire console connections into the Guacamole DB. |
| `html5_service` | HTML5 console URL builder. |
| `console_recording` | Console session recording (#291): per-session relay proxy that writes the asciinema cast and raw log. |
| `recording_retention` | Opt-in expiration of saved console recordings and snippet runs. |
| `ws_hub` | WebSocket fan-out — subscribe-by-lab, broadcast runtime events. |
| `snippet_definitions` | Strict YAML schema, typed variables and one-pass command rendering for console snippet definitions (#429). No I/O. |
| `snippet_library` | Definition library storage (#429): shipped read-only definitions, custom ones written atomically owner-only, import/export. |
| `cluster/` | Multi-host clusters (#436): the controller's registry of hosts and placements, orchestration (enrollment, placement, dispatch, reconciliation), host health and capacity rules, cross-host networks, console relays, artifact (image and template) transfer, PKI, and the compute agent's API. |
| `lab_build_store` / `lab_build_nodes` / `lab_build_wiring` | The one-operation lab build (#439): nodes, paired appliances, networks and links assembled in a new lab's working copy and published at one point. |
| `interface_capture` | Bounded packet capture of one node interface through the privileged capture helper (#436). |
| `console_snippets` | Console snippet runs (#429): eligibility, arming from an idle prompt, step execution and capture on the caller's attached relay, durable run history. |

## EVE-NG importer

The EVE-NG importer is **not** part of the running backend. It lives at `backend/scripts/import_eveng/` and runs as an offline CLI:

```
backend/scripts/import_eveng/
├── __main__.py         # `python -m scripts.import_eveng` entry
├── cli.py              # argparse entry; resolves modes, walks, plans, migrates
├── walker.py           # KIND_QEMU / KIND_DYNAMIPS / KIND_IOL / KIND_DOCKER discovery
├── copy_engine.py      # Idempotent move+symlink / copy + sha256 verify (#271)
├── idempotency.py      # Per-file skip decisions
├── migrate.py          # Top-level run orchestrator (step reporter wiring)
├── manifest.py         # Manifest schema + writer
├── template_match.py   # Resolves existing templates with the node picker's image matcher
├── permissions.py      # chown / chmod after migration
├── _app_owner.py       # Service-user resolution (NOVA_VE_SERVICE_USER → NOVA_VE_OWNER → nova-ve)
├── _hash.py            # sha256 helper
├── logging_setup.py    # Step reporter + rotating run-log config (#271)
├── template_schema.py  # Result schema for adapter convert()
├── parsers/            # PHP / YAML parsers for EVE-NG source templates
└── adapters/           # One module per vendor (arista_veos, cisco_iol, …)
```

See [CLI — `import-eveng-templates`](../reference/cli-import-eveng.md) for the user-facing flags and [Vendor coverage](../importing-eveng/vendor-coverage.md) for the adapter list.

## Testing

```bash
# Full suite
cd backend && .venv/bin/python -m pytest tests/

# A subset
.venv/bin/python -m pytest tests/test_networks_api.py -k "test_create_network_duplicate"

# Importer-only
.venv/bin/python -m pytest tests/scripts/test_import_eveng/

# The generated OpenAPI spec
.venv/bin/python -m pytest tests/test_openapi_spec.py
```

The suite runs without a database or root: `tests/conftest.py` stubs the host-network surface and captures audit events in memory, and `DATABASE_URL` / `SECRET_KEY` / the data directories only need values that satisfy `Settings` validation (see the `backend` job in `.github/workflows/ci.yml`).
