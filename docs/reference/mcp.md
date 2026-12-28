# Model Context Protocol

nova-ve exposes a Streamable HTTP MCP endpoint at `/mcp`. A client can inspect labs, validate a new lab design, create the reviewed design, and operate authorized nodes without a browser session. The optional canvas assistant uses a separately configured model.

## Enable access

Use [MCP server settings](../lab-assistant/setup.md#mcp-server) to enable remote access and choose allowed roles and browser origins. A reverse proxy must route the exact `/mcp` path to the backend. The nova-ve Caddy configuration includes that route.

CLI clients generally send no `Origin` header. Browser clients must send an allowed origin. Use HTTPS for access across a network.

## Create a personal access token

Open **Account → Profile → MCP tab**. Under **Personal access tokens**, choose a name, expiry and scopes. To limit the token to a folder or lab, supply a path such as `/training` or `/training/routing.json`. The account's current folder and role permissions still apply. Nodes built with personal tokens start with catalog-supplied launch settings. A token with `labs:write` can then change supported QEMU launch options on a stopped node. Raw launcher extras and host placement require a signed-in session. Copy the token when it is created. Later the profile shows its public prefix, expiry and last use.

| Scope | MCP capabilities |
| --- | --- |
| `labs:read` | Identity, accessible labs, topology, annotations, observed node and link state, lifecycle history, layout previews, interfaces, catalog, folder and shared lab listings, event cursors and allowlisted API reads. |
| `labs:write` | Read access plus lab builds and edits, wiring, moving, renaming, sharing or cloning a lab, creating and renaming folders, ownership transfers, instructions and the workflows for approved lab and folder deletion. |
| `nodes:run` | Read access plus start, stop, durable lifecycle operations, bounded state waits, link controls and the workflow for approved wipes. |
| `console:config` | Read access plus logs, recordings, snippet runs and captures, [console commands](#run-commands-on-a-console), approved console and startup configuration, and interface packet capture. |
| `admin` | Controller capacity for an administrator. With `labs:write`, also transfer other users' labs and folders, and anything under `Shared/`. Lab capabilities require an explicit lab scope; with one, an administrator's token already reaches every lab its restriction allows. |

Each account can hold up to 20 active tokens. The Profile form offers expiry after 7, 30 (default), 90 or 365 days. A personal token cannot manage other tokens. For scripted bootstrap, a signed-in session or the short-lived login bearer can call `POST /api/account/api-tokens` with `name`, `scopes`, `expires_in_days` and optional `lab_prefix`. The API requires `expires_in_days` from 1 to 365 and has no default. Read the one-time secret from `data.token`. In Profile, **Test connection** checks a newly issued or pasted token's identity and grants through `GET /api/account/api-tokens/connection`. Initialize the client's Streamable HTTP connection to check the complete proxy and protocol path.

Revoke a retired or exposed token in Profile. Its next HTTP call is rejected. Its WebSocket event stream closes when the next event checks the grant or at the periodic recheck.

Repeated invalid credentials from the same client address share a throttle across MCP, REST and WebSockets. Clients should honor `Retry-After` on HTTP responses.

## Connect a client

Configure your client for Streamable HTTP. Use `https://your-nova-ve.example/mcp` as the URL and the header `Authorization: Bearer <token>`. Keep the token in the client's secret store.

The server authenticates each request independently. Calls return JSON, and modern resource subscriptions use a response stream. Closing the connection cancels pending request work. An operation already committing may finish, so use an idempotent retry or read back state after a disconnect. It supports the `2026-07-28` discovery protocol and the `2025-11-25`, `2025-06-18` and `2025-03-26` initialization protocols. Iterate `nextCursor` on discovery responses until the field is absent.

For example, initialize and list tools using the `2025-11-25` protocol. Set `NOVA_URL` to the nova-ve base URL and `NOVA_TOKEN` to the token.

```sh
curl --fail-with-body -sS "$NOVA_URL/mcp" \
  -H "Authorization: Bearer $NOVA_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"nova-ve-example","version":"1"}}}'

curl --fail-with-body -sS "$NOVA_URL/mcp" \
  -H "Authorization: Bearer $NOVA_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2025-11-25' \
  --data '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'
```

For a first read, use `tools/call` with `{"name":"whoami","arguments":{}}`. The result contains effective scopes, identity and account quotas. Call `list_labs` for authorized paths and `get_lab` with an explicit `lab` path to read the topology. Use `fields` to choose among `nodes`, `networks` and `links`. Set `detail` to `full` for positions, image names and link settings. Retrieve adjacent pages using `next_offset`.

## Validate and build a lab

1. Call `list_templates` for the available template and image combinations. Select installed images for your design.
2. Follow the [full-lab API reference](lab-build-api.md) for the design body. Call `validate_lab_build` with `{"design": <design>}`. Read the estimated CPU and RAM, resolved references, and any field errors.
3. Review the design, then call `build_lab` with the same design, the returned `plan_id`, and a fresh `idempotency_key`. The plan is bound to the token and exact submitted design for 30 minutes.
4. Open the returned path. The result includes the lab ID, revision and node, network and link reference maps. A direct node-to-node connection returns two persisted link IDs. Nodes remain stopped. Provisioning is deferred.

A retry with identical arguments and the original key returns the same lab ID and marks the result `replayed`. For a targeted change, `set_lab_layout`, `add_node`, `rename_node` and `rename_network` take the expected lab ID, revision and idempotency key. `update_node` and `update_interface` use the current lab identity and revision when omitted. They send an idempotency key only when you supply one. Read the lab again before retrying a changed design.

Use `clone_lab` to copy an existing design to a new destination. Provide the source and destination paths and an idempotency key. A clone gets a new identity with the original topology and canvas layout, a fresh revision and stopped nodes. The result identifies stripped fields. Both paths must be covered by the token grant. Review copied configuration and configsets before sharing the clone, since these may contain secrets.

To delete an entire lab, call `request_lab_deletion` with its path, then review the named lab, revision, nodes and effects in **Account → Profile → MCP tab → Lab deletion approvals**. Call `get_lab_deletion_approval` to check the decision. Apply an approved request once using `delete_lab` and its approval ID. The backend rechecks lab identity and effects before removal and reports an incomplete cleanup if one occurs.

| Tool | Use |
| --- | --- |
| `whoami`, `host_capacity` | See authorization and quotas, or administrator-only controller capacity. |
| `list_labs`, `get_lab` | Discover visible lab paths and read their topology. |
| `get_node` | Read one node's settings, observed state, resource use and what each interface connects to. Needs `labs:read`. |
| `list_templates`, `list_network_types`, `get_node_interfaces` | Discover usable appliances and network types and inspect specific interface indexes. Each `list_templates` entry has a `console_profile` field: the id of the [console profile](console-profiles.md) the template names, or `null` when the template names none. Paired entries do not carry it. |
| `api_get` | Read an allowed nova-ve `GET` endpoint as the caller, as JSON with secret-looking fields blanked. Needs `labs:read`. See [Read other endpoints](#read-other-endpoints-with-api_get). |
| `get_lab_events` | Read bounded event cursors. On an event gap, retrieve a fresh snapshot. |
| `validate_lab_build`, `build_lab` | Validate and create a complete lab through the same operation as `POST /api/labs/build`. |
| `set_lab_layout`, `rename_node`, `add_node`, `connect`, `disconnect` | Edit positions, rename a node, place a template node or change wiring. |
| `update_node`, `update_interface` | Change a node's settings, planned MAC address or port anchor. Need `labs:write`. The registered `remove_node` tool requires a signed-in session, so token calls are refused. See [Change node settings](#change-node-settings). |
| `list_node_disks`, `migrate_node_disks`, `move_node_disk`, `swap_node_disks`, `detach_node_disk`, `attach_node_disk`, `add_node_disk`, `grow_node_disk`, `delete_node_disk` | Inspect and manage a stopped QEMU node's disks by identity. Writes need `labs:write`; `delete_node_disk` is destructive. See [Node disks](../user-guides/node-disks.md). |
| `move_lab`, `clone_lab`, `set_lab_instructions` | Move or copy an authorized lab or update exercise instructions. `move_lab` needs every node stopped. |
| `request_lab_deletion`, `get_lab_deletion_approval`, `delete_lab` | Request, check and apply a human-approved lab deletion. |
| `list_folders`, `list_shared_labs`, `create_folder`, `rename_folder`, `rename_lab`, `share_lab`, `unshare_lab`, `transfer_lab_owner`, `transfer_folder_owner` | Organize folders, share labs and change owners. See [Folders, sharing and ownership](#folders-sharing-and-ownership). |
| `request_folder_deletion`, `get_folder_deletion_approval`, `delete_folder` | Request, check and apply a human-approved folder deletion. See [Delete a folder](#delete-a-folder). |
| `start_nodes`, `stop_nodes`, `wait_for_node` | Operate and observe the selected lab. |
| `request_node_wipe`, `get_wipe_approval`, `wipe_nodes` | Request, check and apply a human-approved wipe. |
| `run_console_command`, `run_console_commands`, `read_console`, `get_console_profile` | Run read-only and diagnostic CLI commands on running nodes, read an open console, or see what a node allows. Need `console:config`. See [Run commands on a console](#run-commands-on-a-console). |
| `get_node_logs`, `read_console_capture` | Read bounded logs or an existing console snippet capture. |
| `list_recordings`, `read_recording` | List a lab's console session recordings (optionally for one node) and read a page of a recording's text with ANSI and control characters removed. Needs `console:config`. |
| `list_console_runs` | List a lab's console snippet runs, newest first, with status, reason and capture names. Needs `console:config`. |
| `get_headless_console`, `export_running_config`, `run_readonly_snippet` | Check console support, export running config or run an allowed read-only snippet. |
| `request_console_config`, `get_console_approval`, `apply_console_config` | Review and apply a versioned configuration snippet. |
| `capture_interface` | Collect a bounded PCAP on a supported running interface. |

## Inspect a node, its consoles and run history

These read-only tools return bounded pages of structured data. The recording and run lists are newest first and take `offset` and `limit` (default 30, at most 100). A result with a `next_offset` has more.

| Tool | Scope | Input | Result |
| --- | --- | --- | --- |
| `get_node` | `labs:read` | `lab`, `node_id` | `id`, `name`, `type`, `template`, `image`, `cpu`, `ram`, `ethernet`, `console`, `second_console`, `delay`, `icon`, `startup_config` (whether one is saved, not its text), `status`, `runtime_state`, optional `resources` (CPU, RAM and disk use), and `interfaces`. Each interface has `index`, `name`, `link_id` and `peer`: the node (`node_id`, `node`, `interface_index`) or network (`network_id`, `network`) at the other end, or `null` if unwired. |
| `list_recordings` | `console:config` | `lab`, optional `node_id`, `offset`, `limit` | `recordings`, each with `id`, `node_id`, `node_name`, `console`, `started_at`, `stopped_at`, `duration`, `log_size` and `in_progress`; and `next_offset`. |
| `read_recording` | `console:config` | `lab`, `recording_id` from `list_recordings`, `offset` (default 0), `limit` (default 8000, at most 20000) | `text` with ANSI sequences and control characters removed, `offset`, `next_offset`, `total_chars` and `truncated`. It reads the most recent 512 KiB of the recording's log. |
| `list_console_runs` | `console:config` | `lab`, optional `node_id`, `offset`, `limit` | `runs`, each with `id`, `node_id`, `node_name`, `snippet_id`, `status`, `reason`, `started_at`, `finished_at`, `captures` (capture names for `read_console_capture`), and `unresolved_settings` and `headless` when present; and `next_offset`. |

A read of a lab or node outside the token's grant fails the same way as the REST route it uses.

## Run commands on a console

These tools need `console:config`, lab access and the HTML5 console right on the account behind the token. In the lab assistant, an administrator must also turn on **Let the assistant read node consoles**. Console snippets must be enabled to read a screen or run a command. Running commands requires a node running on this host with a telnet console and a template that names a [console profile](console-profiles.md). Both command tools and `read_console` use the node's telnet console, whether it is the first or the second one; you do not name it. A command is classified by the node's profile before anything is typed, and only `read_only` and `diagnostic` commands run. Configuration commands are refused. One refused command prevents the command list from running on that node.

| Tool | Input | Result |
| --- | --- | --- |
| `get_console_profile` | `lab`, `node_id` | `supported`, the profile `id` and `name`, `read_only_examples`, `diagnostic_examples`, `never_allowed_first_words` and `login` (`username`, `password`, `enable_secret`: whether each is saved, never the values). With no profile, `supported` is false for commands and `note` explains that you can still read your open console. |
| `run_console_command` | `lab`, `node_id`, `command` (1 to 256 characters) | One run: `node_id`, `via` (`shared` when your open console was used, `headless` otherwise), `status`, optional `reason` and `run_id`, `outputs` (each with `command`, `output` with secret-looking values replaced by `[redacted]`, `truncated` and, for a command interrupted at its time limit, `reason`), `prompt`, `not_run` (the commands that did not run because the run stopped first, empty after a successful run) and `unresolved_settings` (console settings the run could not restore, such as paging). |
| `run_console_commands` | `lab`, `node_ids` (1 to 8, distinct), `commands` (1 to 10, run in order on every node) | `results`: one run as above per node, or `{ node_id, error }` with `code`, `message` and `reason` when that node was refused. The nodes run one after another within a five-minute batch budget. A refusal on one node leaves the others eligible to run. |
| `read_console` | `lab`, `node_id` | The tail of the caller's own open telnet console (first or second), without typing or attaching: `node_id`, `open` (false when none is open), `text`, `output_age_s`, `input_pending`, `leased` and `profile`. With no console profile, `profile` is null and a `note` explains that console access is read-only with best-effort generic redaction. |

A run that did not finish reports a `status` other than `success` with a `reason`, and lists the commands that did not run in `not_run`. A failed run interrupts the running command and restores console paging; a setting it could not restore is listed in `unresolved_settings`. While the assistant runs a command on a console the user has open, the user's tab shows a banner and the keys they type are ignored (dropped, not held) until the run ends.

See [Console runs and screen reads](../lab-assistant/troubleshooting.md#console-runs-and-screen-reads) for refusal and failure reasons, and [Redaction and untrusted output](../lab-assistant/security.md#redaction-and-untrusted-output) for what the server filters. `get_console_run` and `cancel_console_run` return `id`, `node_id`, `node_name`, `snippet_id`, `status`, `reason`, `message`, `started_at`, `finished_at`, `captures`, `unresolved_settings` and `headless` when present. The run's commands and variables stay on the server. Screen reads through the console API are audited by lab and node, without screen text.

`api_get` refuses the console screen, console profile and console sign-in routes. Use the tools above for those.

### Console sign-in routes

A signed-in session can save or clear a node's console sign-in. A token with `console:config` can check which fields are saved. The values are write-only.

| Route | Use |
| --- | --- |
| `GET {node}/console-login` | `data` has `username`, `password` and `enable_secret`, each a boolean for whether it is saved. |
| `PUT {node}/console-login` | Body with any of `username`, `password` and `enable_secret` (printable ASCII strings). A field left out keeps its saved value, and an empty string clears it. Send at least one field. |
| `DELETE {node}/console-login` | Clear all saved fields for the node. |

## Read other endpoints with `api_get`

When no dedicated tool returns a fact, `api_get` reads an existing `GET` route as the caller. It needs `labs:read`, and the route's own scope and folder checks still apply. It takes:

- `path`: an API path that starts with `/api/`, at most 512 characters, with no query string, fragment, escapes, control characters, empty segments or `.` and `..` segments;
- `query` (optional): up to 20 string parameters. Keys are up to 64 characters of letters, digits and `_ . - [ ]`. Values are up to 512 visible characters.

The result is `{ "path": ..., "data": ... }`.

| Allowed | Refused |
| --- | --- |
| A route a personal access token may call with `GET`, resolved from the path before the call. | Any other route, with `route_not_permitted` (403). |
| JSON responses. | A response that is not a JSON object, with `unsupported_content` (415). |

Even for token-readable routes, `api_get` refuses:

- account, sign-in, user, system settings, IOU license and system log routes (`/api/account`, `/api/auth`, `/api/users`, `/api/system/settings`, `/api/system/iourc`, `/api/system/logs`);
- downloads and bulk artifacts: recording `cast` files, snippet capture files, IOL snapshots and any `export` or `capture` route;
- console and session launchers such as `console`, `telnet`, `rdp`, `html5`, `external-console` and `qemu-preview`;
- the approval queues, for example `/api/labs/_/wipe-approvals` and `/api/folders/_/delete-approvals`, because an approval is reviewed by a person;
- older `GET` routes that change something, such as starting, stopping or wiping a node, so a read can never act on the lab;
- responses that are not JSON or never end: icon files, raw recording logs (use `read_recording`) and log requests with `follow`.

The set of readable routes is fixed in the test suite, so a new readable route needs a deliberate review before `api_get` can reach it.

Before a result is returned, the value under every key whose words name a credential (for example `password`, `pwd`, `secret`, `token`, `api key`, `private key`, `pre-shared key`, `psk`, `community`, `authorization`, `cookie` or `credential`) is replaced with `[redacted]`, and so is the `value` of a `key`/`value` pair whose key names one. Keys are split into words, so `passive` or `bypass_cache` stay readable. Redaction goes by key name only. Secrets inside free text, such as a saved configuration or a log, are not removed.

## Review edits to an existing lab

Call `get_lab` for the current `lab_id` and `revision`. Use `validate_lab_edit` with the lab path and a `batch` containing `expected_lab_id`, `expected_revision` and up to 200 authored edits. A batch can rename nodes or networks, change the settings of existing nodes, move them, change layout defaults, add template nodes and isolated networks, and add or remove links on eligible stopped endpoints. New objects use batch-local aliases. A removal includes the saved ID and the current endpoint identities. Removing a node or network through an edit batch requires a signed-in session, including for validation. The signed-in canvas assistant can also propose removing eligible stopped nodes and isolated networks before they acquire runtime files or host resources.

Review the returned diff, then send the original batch and `plan_id` to `apply_lab_edit` with an idempotency key. The backend rechecks the identity and revision and commits the batch as one revision. After a conflict, read the lab again and revalidate. Structural edits on running endpoints can be refused before a save.

The REST equivalent is `POST /api/labs/{lab}/edits?mode=validate|apply` with an optional `Idempotency-Key` header on apply.

### Change node settings

The batch's `settings` list changes existing nodes under the rules of the node edit dialog. Each entry names a `node_id` and any of `image`, `cpu`, `ram` (MB), `ethernet`, `console`, `second_console` (`null` clears it), `icon`, `delay` and `launch_options`. It also accepts `interfaces`, a list of `{index, planned_mac, port_position}` entries where `null` clears a value. A node's name stays in `rename`. Unknown fields and a node listed twice are refused with reason `invalid_edit`. A value equal to the stored one is no change: it is ignored and not checked, so repeating a node's current icon never refuses the rest. A batch whose settings change nothing and that asks for nothing else is refused with `invalid_edit` ("nothing to change"); `update_node` and `update_interface` refuse such a request the same way. An icon that is not in the catalog is refused with a few valid icon names in the message. Each entry and each interface entry counts toward the 200 operations.

- A stopped node accepts every field. A running node accepts `cpu`, `ram` and `delay`; they apply at its next start and the diff lists them under `restart_required`. `image`, `ethernet`, `console` and `second_console` are refused with reason `node_running` until the node is stopped.
- `ethernet` cannot go below the highest connected interface: the batch is refused with reason `interface_linked`. Interfaces are added or removed in the same write, and each entry's `interfaces` indexes are checked against the node's interfaces after that change.
- `cpu` and `ram` above the lab owner's per-node limit are refused with reason `quota_exceeded`, for settings and for nodes the batch adds. A limit of `-1` is unlimited.
- `planned_mac` must be a unicast address that is free on the interface's network; a clash is refused with reason `mac_collision` and a `suggested_mac`.

The diff gains three lists beside the existing keys: `changed` (`node_id`, `node`, `field`, `before`, `after`), `interfaces_changed` (the same with `index`) and `restart_required` (`node_id`, `node`, `fields`). Only real changes are listed. The audit entry records counts, never values.

`update_node` takes `lab`, `node_id` and `changes` (`name`, `image`, `cpu`, `ram`, `ethernet`, `console`, `second_console`, `icon`, `delay`, `launch_options`). Give only the fields to change. `update_interface` takes `lab`, `node_id`, `interface_index` and `changes` (`planned_mac`, `port_position`). `remove_node` takes `lab` and `node_id`, and lists every link of the node in the same batch. All three accept `expected_revision`, `expected_lab_id` and `idempotency_key`, and return the edit result with its diff. Removing a node needs a signed-in session: a token receives `session_required`.

`DELETE /api/labs/{lab}/nodes/{node_id}` accepts an optional `If-Match` header carrying the lab's revision. A different revision answers `412` with reason `stale_revision` and the current revision, and nothing is removed. The header is checked before the node is stopped and again under the lab lock. A change that lands between those two checks is still refused, but only after the node's host files were removed.

Call `plan_auto_layout` for a preview arranged by connectivity, with optional direction and spacing. Use the returned batch to validate and apply the proposed positions. Use `list_lab_annotations` to read saved plain-text notes. An edit batch can add, move, update or remove a note through its `annotations` field.

#### Override QEMU launch options

Build or add the node from the catalog first. While the node is stopped, call `update_node` with `changes.launch_options`. The token needs `labs:write` and access to edit the lab. The REST equivalent is `settings[].launch_options` on `POST /api/labs/{lab}/edits?mode=validate|apply`. Get the lab's current ID and revision before submitting a REST batch.

| Option | Accepted values |
| --- | --- |
| `architecture` | `x86_64`, `aarch64`, `i386` |
| `qemu_nic` | `virtio-net-pci`, `e1000`, `e1000e`, `rtl8139`, `vmxnet3`, `pcnet` |
| `boot_order` | `cd` for disk first, `dc` for CD-ROM first, `""` for the runtime default |
| `nested_virt` | Boolean `true` or `false` |

Choose an architecture supported by the image and its compute host. When no QEMU version is pinned, nova-ve looks for the requested non-`x86_64` emulator and falls back to the host's configured QEMU binary if that emulator is missing. `nested_virt` takes effect only when the node runs with KVM acceleration and the host supports nested virtualization.

For example, pass these arguments to `update_node` to change the boot order of node `1`.

```json
{
  "lab": "/training/routing.json",
  "node_id": 1,
  "changes": {"launch_options": {"boot_order": "dc"}}
}
```

Include at least one key in `launch_options` and omit any options you want to keep. Set an individual option to `null` to restore its catalog default, or remove it if the template has no supported default. Changes take effect at the next start. Read `get_node` to confirm the saved `launch_options`. The object contains supported stored values and may be empty. The edit diff names each changed option, for example `launch_options.boot_order`.

Changing or resetting an option returns `409 launch_option_conflict` if the node's **Extra QEMU args** would override it. The conflicting flags are `-boot` for `boot_order`, `-cpu` for `nested_virt` and `-device` for `qemu_nic`. Malformed Extra QEMU args also prevent launch option changes. Edit those arguments in a signed-in session before retrying. Tokens receive the conflict reason without the saved argument values.

Raw extras, including emulator arguments and host paths, can affect the host that runs the node and require a signed-in session. See [Edit raw launch settings with a signed-in session](lab-build-api.md#edit-raw-launch-settings-with-a-signed-in-session).

## Operate a lab

A token with `nodes:run` can call `start_nodes` or `stop_nodes` with the lab path, `expected_lab_id` from `get_lab`, and an explicit `node_ids` list. Omit the list to target every node. Read each result for failures and the observed state. Use `wait_for_node` with a deadline to wait for one node to reach `running` or `stopped`. Starts use the lab owner's normal quota and placement rules.

For work that should continue when the client disconnects, use `submit_lifecycle_operation` with the same selection, `operation` set to `start` or `stop`, and an idempotency key. Check `get_lifecycle_operation` for per-node results or use `list_lifecycle_operations` to find a previous run. `cancel_lifecycle_operation` skips pending targets and lets the in-flight target finish. Restarted controllers mark interrupted operations for inspection. A replay with the same key returns the retained operation record.

For a supported locally hosted QEMU link, call `get_link_runtime` to inspect support, saved settings and observed state. Use `set_link_runtime` with `settings.mode=preflight`, the interface and expected revision to check changes. Apply with `settings.mode=apply` to set carrier, delay, jitter, loss or bandwidth. A stopped node retains settings for its next start. An unsupported endpoint returns a reason before any settings are applied.

When `advanced_impairment_supported` is true, include an `advanced` object with `version: 1` to set the [advanced profile](../user-guides/connecting-nodes.md#advanced-impairment). Sending the object replaces the advanced profile and uses defaults for its omitted fields. Leaving the object out preserves it when you edit basic settings. Use `reset_impairment: true` without other impairment fields to clear both parts of the profile. The same fields are available on each REST target.

Over REST, `POST /api/labs/{lab}/link-runtime` sets one or two link endpoints in one request, typically both ends of a point-to-point link with one direction each. Each target names its link, the node interface at its end and the settings to change. The request takes one expected revision and saves every endpoint under one new revision, or none. An endpoint that cannot be controlled refuses the whole request with a report for each endpoint. When applying fails part-way, the saved settings are restored and endpoints that already changed get their previous settings again. A `reconciliation_required` failure lists the links whose state could not be restored. Apply or reset their settings again.

A wipe deletes the selected nodes' runtime disks. Request a wipe approval for the exact lab and node IDs, then review it in **Account → Profile → MCP tab**, under **Node wipe approvals**. Apply with the returned approval ID only after approval. A change to the lab or an expired or denied request requires a new approval.

For REST, the equivalent bulk endpoints are `POST /api/labs/{lab}/nodes/start` and `POST /api/labs/{lab}/nodes/stop`. The single-node POST endpoints append `/{node_id}/start` or `/{node_id}/stop` after `/nodes`.
For synchronous lifecycle, move, rename, lab ownership transfer, instructions and wiring, send the expected identity as `X-Nova-Lab-ID`. Durable lifecycle requests carry `expected_lab_id` in the JSON body.

| Capability | Runtime eligibility |
| --- | --- |
| Start, stop and wait | Supported node types use normal launcher, placement and quota checks. |
| Link carrier and impairment | TAP-backed links with supported local QEMU endpoints. Preflight reports required capabilities and the read tool returns observed state. |
| Headless read or configuration | Matching image filter, running local Telnet node and enabled console snippets. Writes require signed-in approval. |
| Packet capture | Running TAP-backed QEMU, IOL or Dynamips interface with capture enabled on its execution host. Returns bounded base64 PCAP, packet count and stop reason. |

## Folders, sharing and ownership

`list_labs` and `get_lab` report each lab's registered `owner`, or `null` for a lab file with no registration. The tools that change a lab take `lab` and `expected_lab_id` from `get_lab`.

| Tool | Scope | Input | Use | Who may call it |
| --- | --- | --- | --- | --- |
| `list_folders` | `labs:read` | optional `path`, `offset`, `limit` | `folders` (`name`, `path`, `owner`), `labs` (`file`, `path`, `owner`, `nodes_running`) and `next_offset`. Without `path`, the whole visible tree; with it, that folder's direct children. `offset` and `limit` page each list separately. | Any account. One that is not an administrator sees its own folder, `Shared/` and the labs registered to it. |
| `list_shared_labs` | `labs:read` | `offset`, `limit` | The labs under `Shared/`. | Any account. |
| `create_folder` | `labs:write` | `name`, optional parent `path` | Create a folder. | Any account. One limited to its own folder can create only there or under `Shared/`. |
| `rename_folder` | `labs:write` | `path`, `new_path` | Rename or move a folder with every lab in it. | An administrator, or an account to which every lab file in the folder is registered. |
| `rename_lab` | `labs:write` | `name`, optional `filename` | Change a lab's name and file name in the same folder. | The lab's registered owner or an administrator. |
| `share_lab` | `labs:write` | optional `subfolder` | Move a lab to `Shared/` or a folder inside it. | The lab's owner or an administrator. A lab already under `Shared/` can be moved inside it by any account. |
| `unshare_lab` | `labs:write` | optional `target_folder` | Move a lab out of `Shared/`. Without a target, to the registered owner's folder. | The lab's owner or an administrator. |
| `transfer_lab_owner` | `labs:write` | `owner` (user name) | Give a lab to another account. | The owner, for a lab outside `Shared/`. Otherwise an administrator, with the `admin` scope on a token. |
| `transfer_folder_owner` | `labs:write` | `path`, `owner` | Give a folder and its labs to another account. | An account whose folder outside `Shared/` holds at least one lab and only its own labs. Otherwise an administrator, with the `admin` scope on a token. |
| `request_folder_deletion` | `labs:write` | `path` | Ask for approval to delete a folder. | An administrator, or an account to which every lab file in the folder is registered. |
| `get_folder_deletion_approval` | `labs:write` | `path`, `approval_id` | Read the state of the request. | The token that made the request. |
| `delete_folder` | `labs:write` | `path`, `approval_id` | Delete the folder once a signed-in user of the account has approved. | The token that made the request. |

The [lab lifecycle guide](../user-guides/lab-lifecycle.md#changes-that-need-stopped-nodes) has the rules for these changes. In short, every affected node must be stopped, and a transfer of another user's lab or of anything under `Shared/` needs an administrator account and, for a token, the `admin` scope as well as `labs:write`. See [Transferring ownership](../user-guides/lab-lifecycle.md#transferring-ownership).

Folder paths are read as follows:

- `path` in `list_folders`, `rename_folder`, `transfer_folder_owner` and the folder deletion tools, and `target_folder` in `unshare_lab`, start at the labs root.
- `path` in `create_folder` and `new_path` in `rename_folder`: an account limited to its own folder gets a relative path inside that folder, and is refused a leading-slash path outside it. For other accounts, both forms start at the labs root. The exception for every account: `Shared`, and any path starting with `Shared/`, always means the top-level Shared folder, which every user can see and change. A relative `Shared/project` does not name a folder inside the account's own folder.
- `subfolder` in `share_lab` is always inside `Shared/`; a leading slash is ignored.

A token restricted to one folder or lab cannot list, create or rename folders, delete a folder or transfer ownership; these calls answer `lab_prefix_restricted`. It can use `move_lab`, `rename_lab`, `share_lab` and `unshare_lab` only when the new path is inside the restriction. A token restricted to one lab can therefore change that lab's name only by passing its current file name as `filename`.

### Delete a folder

1. Call `request_folder_deletion` with the folder `path`.
2. A signed-in user of the account reviews the labs, nodes and effects in **Account → Profile → MCP tab → Folder deletion approvals** and approves or denies the request.
3. Call `get_folder_deletion_approval` to check the decision.
4. Call `delete_folder` with the `path` and `approval_id`.

The approval lasts 10 minutes, only the requesting token can apply it, and a backend restart discards it. A lab added, removed or changed in the folder, a new or removed subfolder or a changed owner makes it stale; recordings that grow do not. An account that is not an administrator can delete only a folder whose lab files are all registered to it. A request is refused with `shared_network_in_use` while a lab outside the folder uses a network shared by a lab inside it, and with `folder_too_large` (413) when the review would exceed 200 KiB: delete parts of the folder first, or delete it in the web UI.

The result is `deleted`, or `incomplete` when the folder is still there after the deletion started. Inspect an incomplete folder and request a new approval. Repeating `delete_folder` returns the recorded outcome. A refusal before anything is removed, such as a busy node, leaves the approval usable until it expires.

## Headless console and configuration

For operator-driven runs and the YAML definition format, see the [Console snippets reference](snippets/index.md).

Use a `console:config` token. On a locally hosted Telnet node with console snippets enabled, call `get_headless_console` to check support and see the snippets that match its image. `export_running_config` uses the packaged running-config snippet when it matches the image. `run_readonly_snippet` takes an allowed snippet ID, its revision and validated variables. Use the run ID with `get_console_run` to check progress or `cancel_console_run` to stop a pending run. Use the run ID and capture name to read an output artifact when available. Inline configuration and capture text returned by `export_running_config`, `run_readonly_snippet` and startup-configuration tools can contain unredacted secrets.

A configuration change requires `request_console_config`, followed by signed-in approval in **Account → Profile → MCP tab → Console configuration approvals**. The reviewer sees the lab, node, exact snippet effects, and expiry. Use `apply_console_config` with the approval ID after the reviewer approves it. Changes to the lab, node, or snippet invalidate the approval. Operations send only image-matched snippets over a locally owned relay.

For startup configuration, call `get_startup_config_capabilities` before a read. Its `config` object reports the template's declared `save`, `snapshot` and `checkpoint` axes (see [node configuration backup](node-config-backup.md#declared-capability-axes-config)), with `config_reasons` explaining unavailable axes. Eligible CSR nodes support `read_startup_config`, with separate running and saved configuration digests and bounded text. An unfinished read returns a run ID for `get_startup_config_read`. Use `request_startup_config_save` with the completed read ID, then review the changes in **Account → Profile → MCP tab → Startup configuration approvals**. After `get_startup_config_approval` reports approval, call `save_startup_config`. The guest's running configuration is checked against the reviewed content before saving to startup configuration and read back afterward. A save needs a complete capture of both configurations. Use the interactive console to create the first startup configuration on a node that has none.

## Resources, prompts and events

- `nova-ve://catalog/templates` provides a compact catalog.
- `nova-ve://labs/{path}` reads the topology for an authorized lab.
- `nova-ve://host/capacity` provides controller capacity for authorized administrators.
- `nova-ve://console/{lab}/{run_id}/{capture}` reads an authorized console snippet capture. The capture tool returns its resource URI.
- The reusable prompts are `build_lab(goal)`, `troubleshoot_lab(lab)` and `lab_walkthrough(lab)`.

With protocol `2026-07-28`, a client can call `subscriptions/listen` with one or more authorized topology resource URIs in `params.notifications.resourceSubscriptions`. The response acknowledges the subscription and emits `notifications/resources/updated` when the lab changes. Read the resource again for its latest contents. The connection rechecks access and finishes after at most five minutes. Reopen the subscription to continue observing the lab.

A `labs:read` token can receive lab change cursors over `/ws/labs/{lab_path}?last_seq=0`. Send the token using an Authorization header from a non-browser client. The stream sends event types, sequence numbers and the committed revision when an event carries it. Fetch topology with `get_lab` after a `snapshot_required` notice.

## Canvas assistant

The in-app assistant uses some of the same read tools and has its own session-only REST API. See [Setting up](../lab-assistant/setup.md), [Using the assistant](../user-guides/lab-assistant.md) and [Security and privacy](../lab-assistant/security.md).

All paths below start with `/api/lab-assistant`.

| Workflow | Routes |
| --- | --- |
| Check status and available modes | `GET /status` with optional `lab` query parameter. |
| Start and follow a turn | `POST /turns` with a message and optional lab, conversation ID, mode and [context](../user-guides/lab-assistant.md#turn-context). Follow `GET /turns/{turn_id}/events` for server-sent events or poll `GET /turns/{turn_id}`. Stop it with `POST /turns/{turn_id}/cancel`. |
| Reopen a conversation | `GET /conversations/{conversation_id}` |
| Review, refresh, apply or discard a plan | `GET /plans/{plan_id}`, `POST /plans/{plan_id}/refresh`, `POST /plans/{plan_id}/apply`, `DELETE /plans/{plan_id}`. Apply accepts the reviewed `revision` and `binding_version`, and `confirm: true` for a request that needs the second confirmation. If the response is lost, confirm the same plan to recover its recorded outcome when available. If the outcome remains unknown, check the lab before asking again. |
| Start, inspect or stop Autonomous mode | `POST /autonomy` with the lab and `confirm: true`, plus an optional conversation ID and lower limits. Use `GET /autonomy/{grant_id}` for state or `POST /autonomy/{grant_id}/stop` to end it. |
| Inspect changes or request a console restore | `GET /autonomy/{grant_id}/summary`, `POST /autonomy/{grant_id}/summary/refresh`, `POST /autonomy/{grant_id}/nodes/{node_id}/restore`. The restore route creates a plan for approval. |

See also the [assistant API notes for guided tasks and practice faults](../user-guides/lab-assistant.md#assistant-api) and [what a backend restart clears](../user-guides/lab-assistant.md#backend-restarts).

## REST equivalents

Here `{node}` means `/api/labs/{lab}/nodes/{node_id}` and `{lab}` means the saved lab path when used in a route.

| MCP workflow | REST routes |
| --- | --- |
| Validate or build a full lab | `POST /api/labs/build?mode=validate\|apply` |
| Batch edit, change node settings, place a node, rename or move objects on the canvas | `POST /api/labs/{lab}/edits?mode=validate\|apply` |
| Preview automatic layout and list notes | `GET /api/labs/{lab}/auto-layout`, `GET /api/labs/{lab}/annotations` |
| Clone | `POST /api/labs/clone` |
| Request, inspect and apply deletion | `POST /api/labs/{lab}/delete-approvals`, `GET /api/labs/{lab}/delete-approvals/{id}`, `POST /api/labs/{lab}/delete` |
| List, create and rename folders | `GET /api/folders/`, `GET /api/folders/{path}`, `POST /api/folders/`, `PUT /api/folders/{path}` |
| Rename a lab; move, share or unshare it | `POST /api/labs/_/{lab}/rename` with `name` and optional `filename`; `POST /api/labs/_/{lab}/move` with `target_folder` |
| Transfer ownership | `PUT /api/labs/_/{lab}/owner` or `PUT /api/folders/_/{path}/owner`, with `owner` |
| Request, inspect and apply folder deletion | `POST /api/folders/_/{path}/delete-approvals`, `GET /api/folders/_/{path}/delete-approvals/{id}`, `POST /api/folders/_/{path}/delete` with `approval_id` |
| Review folder deletion approvals (signed-in session only) | `GET /api/folders/_/delete-approvals`, `POST /api/folders/_/delete-approvals/{id}/decision` |
| Durable lifecycle execution and history | `POST` or `GET /api/labs/{lab}/operations`, `GET /api/labs/{lab}/operations/{id}`, `POST /api/labs/{lab}/operations/{id}/cancel` |
| Link controls | `GET` or `POST /api/labs/{lab}/links/{link_id}/runtime`; both ends of a link: `POST /api/labs/{lab}/link-runtime` |
| Headless console | `{node}/console/headless` and its `export`, `snippets` and `config` routes |
| Console commands | `POST {node}/console/commands` with `commands` and optional `allow` (`read_only`, `diagnostic`), `GET {node}/console/screen`, `GET {node}/console/profile`. `POST {node}/console/stop` (optional `?console=primary\|second`; by default the node's telnet console) stops the assistant run that holds the console. Pass the `lease_id` query parameter from the active `console_lease` WebSocket event. A missing or stale ID returns `404 no_active_run` with “No assistant run holds this console now. If the banner stays, reload the page and try again.” The run's user or an administrator can call it from a signed-in session. A token receives `403`, another user receives `403 not_your_run`, and an unauthenticated request receives `401`. |
| Console sign-in | `GET`, `PUT` or `DELETE {node}/console-login` |
| Startup configuration | `{node}/startup-config` and its `read`, `reads`, `approvals` and `apply` routes |
| Interface capture | `POST {node}/interfaces/{interface_index}/capture` |

A token cannot call `DELETE /api/folders/{path}`; it uses the approval routes. The `/api/folders/_/…` routes take precedence over a folder literally named `_` for the matching sub-paths.

See [the console lease and Stop button](../user-guides/lab-assistant.md#if-you-already-have-the-console-open) for browser behavior.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| 404 on `/mcp` | Check that MCP is enabled and the proxy forwards the exact path. |
| 401 from the endpoint | Use an unexpired, unrevoked personal access token. |
| A tool is missing or its call is denied | Check the token's effective scopes and lab restriction. |
| 409 `lab_running` | Stop the nodes named in the message, then retry. See [Changes that need stopped nodes](../user-guides/lab-lifecycle.md#changes-that-need-stopped-nodes). |
| 403 from the endpoint or a browser CORS error | Check the allowed role or origin for the reported reason. See [MCP troubleshooting](../lab-assistant/troubleshooting.md#provider-and-setup). |
| 429 from the endpoint | Honor `Retry-After`. The server limits concurrent calls and repeated invalid credentials. |
| 405 for `GET /mcp` | Send protocol messages via POST. The lab WebSocket endpoint delivers change cursors. |
| Plan rejected at apply | Revalidate the unchanged design and check that its destination path is still free. |
