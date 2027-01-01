# Frontend

SvelteKit 2 app on Svelte 5 (runes-friendly), bundled with Vite, styled with Tailwind CSS, with [@xyflow/svelte](https://github.com/xyflow/xyflow) (Svelte Flow) powering the lab canvas.

## Module layout

```
frontend/
├── src/
│   ├── routes/
│   │   ├── labs/[...id]/+page.svelte    # The lab editor — top bar, canvas, console workspace
│   │   └── (shell)/                     # App-shell routes (top bar + left nav): labs, manage/{labs,nodes,users},
│   │                                   #   library/{images,icons,snippets}, system/{status,logs,settings,cluster}, profile, admin/docker-images
│   └── lib/
│       ├── api.ts                       # Typed wrappers over the backend REST API
│       ├── components/
│       │   ├── shell/                   # AppShell.svelte (top bar + left nav), nav.ts (NAV_SECTIONS), PageHeader.svelte
│       │   ├── canvas/                  # Every editor component (see below)
│       │   ├── labs/ manage/ profile/ system/   # Per-route components (labs explorer, dialogs, appearance editor, logs)
│       │   ├── ThemeToggle.svelte       # Quick Dark/Light switch (nav footer + login page)
│       │   ├── ToastStack.svelte        # Top-level toast renderer
│       │   └── BrandMark.svelte NodeGlyphIcon.svelte DeleteConfirmDialog.svelte
│       ├── icons/                       # Built-in icon library (glyph names, vendor marks)
│       ├── stores/                      # Svelte stores (session/auth, labState, labWs, appearance, canvasPrefs, info panels, drag state, toasts)
│       ├── services/                    # Pure-TS helpers (port layout, edge routing, naming, forms, snippets, wsClient, …)
│       └── types/                       # Hand-rolled TS types mirroring backend Pydantic models
├── tests/                               # Vitest: components, stores, services; tests/router benches, tests/shell pages; tests/e2e = Playwright
└── package.json
```

The shell navigation is declared once in `src/lib/components/shell/nav.ts` (`NAV_SECTIONS`); add a page there. Sections marked `adminOnly` are hidden from non-administrators.

## Canvas components

The canvas lives entirely under `src/lib/components/canvas/`. Key files:

| File | What it does |
|---|---|
| `TopologyCanvas.svelte` | Top-level canvas orchestrator. Owns the Svelte Flow viewport, applies layout, drives edges from links. |
| `CustomNode.svelte` | One node card (Docker / QEMU / IOL / Dynamips). Icon glyph or image, status dot, name, the `N NICs · console` subtitle, the hover-revealed Start/Stop control and running-node console shortcut buttons (top-right, also revealed on selection), blank-body double-click console launch for running nodes, and the info `(i)` button (bottom-right). On cluster installs the card also shows the opt-in compute-host badge (#436). |
| `NetworkNode.svelte` | One network pill. Name + connection count, N + 1 `NetworkPort` slots, the connections frame toggle (`+` / `−`, up to six rows), the shared-network badge and the info `(i)` button (bottom-right). |
| `Port.svelte` | One port handle on a node card. Owns hover tooltip, click-vs-drag detection, and the pinned label for connected ports. |
| `PortLayer.svelte` | Positions ports around a node card's perimeter and dispatches port events to the canvas. |
| `NetworkPort.svelte` | One connection slot on a network pill (N + 1 slots: linked + always-open). |
| `LinkEdge.svelte` | One edge between two endpoints. Owns hover boldening + wide invisible hit-area. |
| `LinkPreview.svelte` | The temporary line that follows the cursor during a link drag. |
| `LinkConfirmModal.svelte` | Modal that surfaces metric / style / label config for a link. |
| `PortTooltip.svelte` | Floating hover tooltip with planned + live MAC. |
| `PortInfoPopover.svelte` | Per-port info popover (single-click on a port). |
| `NodeConfigModal.svelte` | Add / edit a node — type tabs, template picker, image picker, NIC count, interface naming, extras (NIC model, QEMU version, …). |
| `NetworkConfigModal.svelte` | Add / edit a network — type (bridge / NAT-Cloud / Bridge-Cloud / shared network joined from another lab), display name, subnet + DHCP fields for bridges, CIDR / DHCP / egress fields for NAT-Cloud, and the shared-network picker. |
| `NetworkInfoContent.svelte` / `InfoFields.svelte` | Body of the network info panel (members, live DHCP state, sharing). |
| `RecordButton.svelte` / `RecordingsPanel.svelte` / `RecordingPlayback.svelte` | Console recording control, recording list and asciinema playback. |
| `LabSnippetsPanel.svelte` / `SnippetRunner.svelte` / `SnippetRunsPanel.svelte` | Lab snippet browser and editor, image grouping and per-console run control, and run history. |
| `InfoPanel.svelte` | One floating draggable info panel. Pointer-capture drag + viewport clamp. |
| `InfoPanelStack.svelte` | Renders the up-to-4 open info panels in a stack. |

## Canvas interaction rules

The canvas keeps its graph in the lab state. Connection points are not stored
anywhere: the canvas recomputes each port's perimeter position from the link's
peer on every render, and the legacy `port_position` field is ignored. Port
visibility is presentation only: do not remove or move the invisible Svelte
Flow handles when hiding the visible affordances, or connected edges will
change their attachment points.

| Interaction | Behavior |
|---|---|
| Hover or keyboard-focus a node or network | Reveal its port markers. Connected interface names remain visible at rest. A link drag reveals eligible targets across the canvas; touch devices keep them available without hover. |
| Drag a connection point | The `dragLinkStore` store tracks the press, drag, target, and cancellation. Escape cancels the drag; a valid drop opens the existing confirmation flow. |
| Right-click a node | Open its context menu for lifecycle, console (primary and secondary), IOL snapshot, recordings, snippets, configuration, information, deletion, and focus actions. Destructive actions use their normal confirmations. |
| Select Focus from a context menu | Keep the focused element and its connected neighborhood visible and dim unrelated elements. Exit explicitly with the focus control or Escape. Ordinary clicks do not enter focus. |
| Hover a node | Pulse its connected neighborhood without dimming the rest of the graph. This lightweight hover feedback is separate from explicit Focus mode. |
| Use an in-card lifecycle control | Run the same start/stop path as the context menu; pending transitions prevent duplicate requests. |
| Click a card console shortcut or double-click card body | On running, settled nodes, open the primary (or optional secondary) console through the editor's launch handler; stopped and transitioning nodes omit shortcuts and ignore double-clicks. Clicking buttons stops drag propagation and double-clicking interactive controls (buttons, links, inputs, `.nodrag`, ports) is ignored. |
| Expand a network’s connections | Display up to six linked interface rows and a count of further connections. The frame is a view of the existing graph: nodes are not reparented or moved, and toggling the frame does not save coordinates. |
| Zoom or expand a network frame | At low zoom the frame returns to its compact representation; zooming back in restores a requested expansion. Expansions that would cover another canvas item are refused so the user can move items or open network info. |

When changing these interactions, extend `tests/e2e/canvas_interactions.spec.ts`
and the focused Vitest component/store tests. The browser interaction fixture
mocks API and WebSocket traffic so its lifecycle and connection tests cannot
change a live lab. For a local browser run, start the frontend and run
`FRONTEND_URL=http://127.0.0.1:5173 npm run test:e2e -- tests/e2e/canvas_interactions.spec.ts`.

## Stores

| Store | Lives in | Purpose |
|---|---|---|
| `authStore` | `src/lib/stores/session.ts` (re-exported by `auth.ts`) | Current-user + role/session state. |
| `labState` | `src/lib/stores/labState.ts` | Single owner of lab editor state (nodes/networks/topology/links + revision If-Match guard) — the canvas and lab page both read it. |
| `canvasPrefs` | `src/lib/stores/canvasPrefs.ts` | Per-browser canvas preferences (minimap expanded state), persisted to localStorage. |
| `appearance` | `src/lib/stores/appearance.ts` | Saved appearance themes: active theme + custom themes, per browser in localStorage (`nova-ve.appearance`); `activate` / `saveTheme` / `removeTheme` / `preview` / `reload`. Dark is the default; the inline boot script in `app.html` applies the saved theme before first paint. |
| `externalConsoleStore` | `src/lib/stores/externalConsole.ts` | Per-browser external-console toggle (`telnet://` / `vnc://` / `rdp://` / `ssh://` OS links vs in-browser HTML5; `http://` / `https://` open in a new browser tab via `/external-console`). |
| `createLabWsStores(client)` | `src/lib/stores/labWs.ts` | Stores derived from a `WsClient` (`src/lib/services/wsClient.ts`, `/ws/labs/{labId}?last_seq=`): `liveMacs`, `linkStates`, `nodeStates`, `linkReconciliation`, `onLinkChange`, `connected`. Cluster installs additionally feed `node_runtime` / `network_runtime` events (#436): placement transitions trigger the page's re-snapshot path, progress updates the Start All per-host report, and network observations nudge the network info panels to re-read. Standalone installs never see these events. |
| `dragLinkStore` | `src/lib/stores/dragLink.ts` | Active link-drag state machine; also exports `isLegalEndpointPair`. |
| `selectedPortInfoStore` | `src/lib/stores/portInfo.ts` | Per-port popover state (`togglePortInfo`). |
| `infoPanels` | `src/lib/stores/infoPanels.ts` | Open info panel list (max 4, LRU drop, drag positions). |
| `toastStore` | `src/lib/stores/toasts.ts` | Toast notification queue. |

## Building

```bash
# Dev server with hot reload. Proxies /api, /ws and the three root-level version routes
# (/VERSION, /local_version, /online_version) to NOVA_VE_BACKEND_ORIGIN
# (default http://127.0.0.1:8000) and /html5 to NOVA_VE_HTML5_ORIGIN (default http://127.0.0.1:18081);
# the port comes from NOVA_VE_FRONTEND_PORT (default 5173).
cd frontend && npm run dev

# Production build (used by install.sh through deploy/scripts/build-frontend.sh)
npm run build
# Output: frontend/build/ — build-frontend.sh copies it into /var/lib/nova-ve/www/
# (NOVA_VE_FRONTEND_ROOT overrides the destination)
```

Svelte compiles the TypeScript in components itself; the preprocessor handles styles only. Keep constructs that emit code (`enum`, constructor parameter properties, decorators) in `.ts` modules. Do not turn script preprocessing back on: its pure annotations can end up on an `onMount` call, which the production build then removes while component tests still pass. `tests/productionCompile.test.ts` guards this.

## Type checking & tests

```bash
npm run check    # svelte-kit sync + svelte-check (what CI runs)
npm test         # vitest suite
```

Vitest tests render components with `@testing-library/svelte` against JSDOM. Local `npm test` includes the Vitest routing benchmarks in `tests/e2e/bench/`. The frontend CI job runs each benchmark separately from the unit tests: the 200-node fixture must route with a p95 of at most 150 ms over 10 runs and at most 0.5 crossings per edge, and the 500-node fixture with a p95 of at most 300 ms. The same job checks the orthogonal router's 1,500-line limit. On pull requests from the same repository that touch router code or fixtures, a measured tripwire violation can promote the open tracker issue.

On pull requests and pushes to main, CI runs only the affected suite when every changed file belongs to one component. The suites share the backend's bundled templates and the frontend's Vite proxy configuration, so changes to either run both. Deployment changes, other shared inputs, uncertain diffs, and manually triggered CI also run both suites.

End-to-end tests under `tests/e2e/*.spec.ts` run with Playwright (`npm run test:e2e`, from `frontend/`, against a dev server you started yourself). `canvas_interactions`, `floating_console`, `recordings` and `live_topology_refresh` mock every API and WebSocket call and need only the frontend. `drag_to_connect`, `layout_debounce`, `port_drag`, `ws_reconnect_resync` and `lab_v1_rejection` need a live backend and skip themselves when `BACKEND_URL` (default `http://127.0.0.1:8000`) or `FRONTEND_URL` (default `http://127.0.0.1:5173`) is unreachable.

## Design system

A Tailwind-based component set with a small token palette. See [Design system adoption](design-system.md) for the architectural notes around how it was wired in.

Theme-aware styling: do not hard-code palette colors in new components. Tailwind's default palettes are bound to per-shade channel variables (`--gray-800-rgb`) in `tailwind.config.js`, so `bg-gray-800/70` follows the active theme; use the semantic variables from `src/app.css` (`--accent`, `--primary-action`, `--card-canvas-*`) for anything that must follow the user's accent.
