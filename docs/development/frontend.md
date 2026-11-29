# Frontend

SvelteKit 2 app on Svelte 5 (runes-friendly), bundled with Vite, styled with Tailwind CSS, with [@xyflow/svelte](https://github.com/xyflow/xyflow) (Svelte Flow) powering the lab canvas.

## Module layout

```
frontend/
├── src/
│   ├── routes/
│   │   ├── labs/[...id]/+page.svelte    # The lab editor — top bar, canvas, console workspace
│   │   └── (shell)/                     # Shell-group routes: labs index, profile, admin, library, system settings
│   └── lib/
│       ├── api.ts                       # Typed wrappers over the backend REST API
│       ├── components/
│       │   ├── ToastStack.svelte        # Top-level toast renderer
│       │   ├── NodeConfigModal.svelte   # Add/edit node modal (see canvas/)
│       │   └── canvas/                  # Every editor component (see below)
│       ├── stores/                      # Svelte writables (auth/session, labState, ws, info panels, drag state, toasts)
│       ├── services/                    # Pure-TS helpers (port layout, edge routing, naming, etc.)
│       └── types/                       # Hand-rolled TS types mirroring backend Pydantic models
├── tests/                               # Vitest unit tests for components + stores
└── package.json
```

## Canvas components

The canvas lives entirely under `src/lib/components/canvas/`. Key files:

| File | What it does |
|---|---|
| `TopologyCanvas.svelte` | Top-level canvas orchestrator. Owns the Svelte Flow viewport, applies layout, drives edges from links. |
| `CustomNode.svelte` | One node card (Docker / QEMU / IOL). Renders status badge, template, console handle, the bottom-left info `(i)` button, and the opt-in compute-host badge (#436). |
| `NetworkNode.svelte` | One network pill. Renders count badge and the `(i)` button next to it. |
| `Port.svelte` | One port handle on a node card. Owns hover tooltip, click-vs-drag detection, and the pinned label for connected ports. |
| `PortLayer.svelte` | Positions ports around a node card's perimeter and dispatches port events to the canvas. |
| `NetworkPort.svelte` | One connection slot on a network pill (N + 1 slots: linked + always-open). |
| `LinkEdge.svelte` | One edge between two endpoints. Owns hover boldening + wide invisible hit-area. |
| `LinkPreview.svelte` | The temporary line that follows the cursor during a link drag. |
| `LinkConfirmModal.svelte` | Modal that surfaces metric / style / label config for a link. |
| `PortTooltip.svelte` | Floating hover tooltip with planned + live MAC. |
| `PortInfoPopover.svelte` | Per-port info popover (single-click on a port). |
| `NodeConfigModal.svelte` | Add / edit a node — type tabs, template picker, image picker, NIC count, interface naming, extras (NIC model, QEMU version, …). |
| `NetworkConfigModal.svelte` | Add / edit a network — type (bridge / NAT-Cloud), display name, CIDR / DHCP fields for NAT-Cloud. |
| `InfoPanel.svelte` | One floating draggable info panel. Pointer-capture drag + viewport clamp. |
| `InfoPanelStack.svelte` | Renders the up-to-4 open info panels in a stack. |

## Canvas interaction rules

The canvas keeps its graph and interface positions in the lab state. Port
visibility is presentation only: do not remove or move the invisible Svelte
Flow handles when hiding the visible affordances, or connected edges will
change their attachment points.

| Interaction | Behavior |
|---|---|
| Hover or keyboard-focus a node or network | Reveal its port markers. Connected interface names remain visible at rest. A link drag reveals eligible targets across the canvas; touch devices keep them available without hover. |
| Drag a connection point | The `dragLink` store tracks the press, drag, target, and cancellation. Escape cancels the drag; a valid drop opens the existing confirmation flow. |
| Right-click a node | Open its context menu for lifecycle, console, configuration, information, deletion, and focus actions. Destructive actions use their normal confirmations. |
| Select Focus from a context menu | Keep the focused element and its connected neighborhood visible and dim unrelated elements. Exit explicitly with the focus control or Escape. Ordinary clicks do not enter focus. |
| Hover a node | Pulse its connected neighborhood without dimming the rest of the graph. This lightweight hover feedback is separate from explicit Focus mode. |
| Use an in-card lifecycle control | Run the same start/stop path as the context menu; pending transitions prevent duplicate requests. |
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
| `labState` | `src/lib/stores/labState.ts` | Single owner of lab editor state (nodes/networks/topology/links + revision If-Match guard) — the canvas and lab page both read it (#245). |
| `canvasPrefs` | `src/lib/stores/canvasPrefs.ts` | Per-browser canvas preferences (minimap expanded state), persisted to localStorage. |
| `externalConsoleStore` | `src/lib/stores/externalConsole.ts` | Per-browser external-console toggle (emit `telnet://` / `vnc://` / `rdp://` links vs in-browser console). |
| `labWs` | `src/lib/stores/labWs.ts` | WebSocket subscription to the backend runtime feed. Cluster installs additionally feed `node_runtime` / `network_runtime` events (#436): placement transitions trigger the page's re-snapshot path, progress updates the Start All per-host report, and network observations nudge the network info panels to re-read. Standalone installs never see these events. |
| `dragLink` | `src/lib/stores/dragLink.ts` | Active link-drag state machine. |
| `portInfo` | `src/lib/stores/portInfo.ts` | Per-port popover state. |
| `infoPanels` | `src/lib/stores/infoPanels.ts` | Open info panel list (max 4, LRU drop, drag positions). |
| `toasts` | `src/lib/stores/toasts.ts` | Toast notification queue. |

## Building

```bash
# Dev server with hot reload (proxies API + WS to a local backend on :8000)
cd frontend && npm run dev

# Production build (used by install.sh)
npm run build
# Output: frontend/build/ — gets rsync'd into /var/lib/nova-ve/www/
```

## Type checking & tests

```bash
npm run check    # svelte-kit sync + svelte-check (what CI runs)
npm test         # vitest suite
```

Vitest tests render components with `@testing-library/svelte` against the JSDOM environment. End-to-end tests under `tests/e2e/` run with Playwright and need a live backend.

## Design system

A Tailwind-based component set with a small token palette. See [Design system adoption](design-system.md) for the architectural notes around how it was wired in.
