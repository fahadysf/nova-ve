# Console snippets HTTP API

Use signed-in session cookies or the short-lived login bearer returned by `POST /api/auth/login`. Personal access tokens (PATs) support these operations:

| Operation | Credentials |
|---|---|
| Discover, preview, list or read runs, download captures, cancel, and delete finished runs | A session or a PAT with `console:config` and access to the lab. |
| Launch the HTML5 console or start a manual snippet | A signed-in session or login bearer. |
| List, read, or export from the definition library | An administrator session or an administrator's `admin` PAT without a lab-prefix restriction. |
| Create, edit, import, or delete definitions and invalid files | An administrator session or login bearer. |

Lab access still applies. Catalog, eligibility, preview, and start also require the account's HTML5 console permission. See [Personal access tokens](../mcp.md#create-a-personal-access-token).

Most routes return a JSON envelope with `code`, `status`, `message`, and `data`. Check both HTTP status and envelope `code`. A domain refusal such as a stale snippet revision can arrive with HTTP 200 and an error code in the envelope. Framework validation or auth errors can use an HTTP error status. Successful capture downloads and YAML exports return file content.

In the routes below, `{lab_path}` is the lab's path, including its filename and any folders. URL-encode each path segment and keep the slashes between folders. `{node_id}` is the numeric ID within that lab. `{snippet_id}` is the ID in the definition. Use the returned run ID and artifact name in the history routes.

## Discover and run

| Method and route | Request and result |
|---|---|
| `GET /api/labs/{lab_path}/snippet-catalog` | Lists definitions with `matching_node_ids`. Matches appear first. A definition with no node match has `out_of_scope: ["image"]`. |
| `GET /api/labs/{lab_path}/nodes/{node_id}/snippets` | Lists definitions for the requested `console` role and reports the caller's attachment state. Query parameters are `console` and `attachment`. |
| `POST /api/labs/{lab_path}/nodes/{node_id}/snippets/{snippet_id}/preview` | Renders `steps` and `restore` commands for the requested revision and variables. The response also reports image mismatch. |
| `POST /api/labs/{lab_path}/nodes/{node_id}/snippets/{snippet_id}/runs` | Starts execution on the exact attached session and returns the run record immediately. Poll the run for its final status. |

### Console launch and eligibility

A browser client can open the console through `GET /api/labs/{lab_path}/nodes/{node_id}/html5`. This redirects to the HTML5 console. Use the same `console` role and `attachment` value on that launch and on the node snippets GET. Use `second` for the secondary console. The default is `primary`. The app generates a fresh attachment nonce of 32 lowercase hexadecimal characters for each launch. Omitting `attachment` selects the latest attached session for that account, node, and role.

The node snippets response includes `enabled`, `running`, `console_type`, `console_attached`, `console_busy`, and a nullable `reason`. Use the entry's `revision` in preview and start. If `console_attached` is true and the console is ready, use the returned `console_session` and `runtime_generation` in start. A reload or a node restart can replace these values.

### Preview and start bodies

Preview takes `revision`, optional `console` (defaults to `primary`), and optional `variables` (defaults to an empty object). For the built-in `ios-interface-config` snippet, an example body is:

```json
{
  "revision": "<revision from discovery>",
  "console": "primary",
  "variables": {
    "interface": "GigabitEthernet1"
  }
}
```

Check the rendered plan and any image mismatch. To start, submit those same fields plus the two values from node eligibility:

```json
{
  "revision": "<revision from discovery>",
  "console": "primary",
  "variables": {
    "interface": "GigabitEthernet1"
  },
  "console_session": "<console_session from eligibility>",
  "runtime_generation": "<runtime_generation from eligibility>"
}
```

A refusal can include a machine-readable `data.reason`. For invalid variables, `field` identifies the first offending value and `fields` maps variable names to validation messages. See [Troubleshoot a run](execution.md#troubleshoot-a-run) for cause and recovery.

For execution without a browser attachment, use the distinct [headless console API](../mcp.md#headless-console-and-configuration). Headless tools have different access, command classification, and approval requirements.

## Runs and captures

| Method and route | Request and result |
|---|---|
| `GET /api/labs/{lab_path}/snippets/runs` | Lists recent accessible runs, newest first. Filters are `node_id`, `snippet_id`, and `status`. The backend considers up to 500 recent runs before applying visibility and these filters. |
| `GET /api/labs/{lab_path}/snippets/runs/{run_id}` | Reads one run and its current status. |
| `POST /api/labs/{lab_path}/snippets/runs/{run_id}/cancel` | Requests cancellation. Poll the run again until it has reached a terminal state. |
| `GET /api/labs/{lab_path}/snippets/runs/{run_id}/files/{capture}` | Downloads the complete published UTF-8 text artifact. Use its `name` from `artifacts`, without the `.txt` suffix. |
| `GET /api/labs/{lab_path}/snippets/runs/{run_id}/files/{capture}/content` | Returns `name`, `text`, and `truncated` in JSON. The viewer returns at most the first 256 KiB of the file. Use the download route for the full capture. |
| `DELETE /api/labs/{lab_path}/snippets/runs/{run_id}` | Deletes a terminal run and its captures. Cancel a running run and wait for it to stop before deleting. |

A run status is `running`, `succeeded`, `failed`, `cancelled`, or `interrupted`. The record includes the rendered `plan` and its `sent` entries. `sent[].index` is the zero-based plan index. `current_step`, when set, is one-based. Dispatch states include `pending`, `done`, `failed`, and `unknown`. Restore commands have their own status entries. `artifacts` lists only published files, with each artifact's `name`, `filename`, and size in bytes.

The run's actor, lab owner, and administrators can access its record and captures subject to lab access. A run outside the caller's visibility is returned as missing. Captures can contain sensitive device data. See [Run history and storage](execution.md#run-history-and-storage).

## Definition library

| Method and route | Request and result |
|---|---|
| `GET /api/library/snippets` | Lists definitions, invalid files, schema version, and library limits. |
| `GET /api/library/snippets/{snippet_id}` | Reads one definition and its `yaml` source. |
| `POST /api/library/snippets` | Accepts JSON with one string field, `yaml`. Creates a custom definition or replaces an existing custom definition with that ID. |
| `PUT /api/library/snippets/{snippet_id}` | Replaces an existing custom definition from the same JSON body. The YAML ID must match the route ID. |
| `DELETE /api/library/snippets/{snippet_id}` | Deletes a custom definition. Its historical runs remain available. |
| `POST /api/library/snippets/import` | Imports one or more YAML documents with multipart form fields `file` and optional `overwrite`. Send `overwrite=1` to replace changed custom definitions. The default is `0`. |
| `GET /api/library/snippets/{snippet_id}/export` | Downloads a definition as YAML. |
| `GET /api/library/snippets/export` | Downloads the library as a multi-document YAML stream. |
| `GET /api/library/snippets/files/{filename}/export` | Downloads a file that failed validation, for inspection. |
| `DELETE /api/library/snippets/files/{filename}` | Removes an invalid custom file. Use the definition ID route for valid custom definitions. |

The library keeps built-in definitions read-only. Import validates the entire stream and checks capacity and conflicts before writing. Identical revisions are left in place. The import result's `imported` list contains the definitions actually written. A changed custom definition requires overwrite consent, while a changed built-in is refused. The library reports its caps as `max_file_bytes` (64 KiB), `max_import_documents` (64), and `max_definitions` (256 custom definitions).

To change an exported example into a new custom definition, choose a new ID and edit its [YAML fields](definition.md). On a running nova-ve instance, open `/api/docs` for the interactive API schema or use `/api/openapi.json` for the machine-readable schema.
