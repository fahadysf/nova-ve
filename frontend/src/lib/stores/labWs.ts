// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * labWs — US-073 / US-403 / US-404. Svelte stores derived from a
 * {@link WsClient}, tracking granular live state surfaced via WS events:
 *
 *  - ``liveMacs``           keyed by ``${nodeId}:${interfaceIndex}`` from
 *                            ``interface_live_mac`` events.
 *  - ``linkStates``         keyed by ``link_id`` (numeric) from ``link_state``
 *                            events.
 *  - ``nodeStates``         keyed by ``node_id`` (numeric) from ``node_state``
 *                            events.
 *  - ``linkReconciliation`` overlay store (US-404): keyed by
 *                            ``'link:<link_id>'`` for ``link_divergent``
 *                            events (removed by ``link_divergence_cleared``).
 *                            Entries are {@link LinkReconciliation} records
 *                            and drive the canvas red divergent overlay.
 *  - ``nodeRuntime``        #436: keyed by ``node_id`` from ``node_runtime``
 *                            cluster events — the controller's placement /
 *                            operation progress for cluster-placed nodes.
 *                            Absent entirely on standalone installs.
 *  - ``networkRuntime``     #436: module-level store keyed by
 *                            ``network_id`` → per-host observation map from
 *                            ``network_runtime`` cluster events. Module-level
 *                            because the network info panels render outside
 *                            the canvas (the ``labState`` singleton pattern:
 *                            one lab editor is mounted at a time).
 *  - ``connected``          reflects ``client.isOpen``; updated on every event.
 *
 * On ``lab_topology`` snapshots ALL derived stores are cleared — the snapshot
 * resets the world; subsequent granular events repopulate.
 *
 * The full backend unification to a single ``link_reconciliation`` event is
 * deferred (see codex comment on #106); this store is the frontend seam that
 * absorbs both event types without exposing the split to consumers.
 */

import { readable, writable, type Readable } from 'svelte/store';

import type { WsClient, WsMessage } from '$lib/services/wsClient';
import type { Link, LinkReconciliation, LiveMacState } from '$lib/types';

export type { LinkReconciliation };

/**
 * #153: granular link-mutation event surfaced from the WS hub so the page can
 * react to single link create/delete/patch without a full ``loadLab()``.
 *
 * The backend currently only emits ``link_created`` and ``link_deleted``;
 * ``patched`` is reserved for a future link-edit flow so subscribers can be
 * exhaustive on ``kind`` from day one without churn.
 */
export type LinkChangeEvent =
  | { kind: 'created'; link: Link }
  | { kind: 'deleted'; link_id: string }
  | { kind: 'patched'; link: Link };

export type LabWsStores = {
  liveMacs: Readable<Record<string, LiveMacState>>;
  linkStates: Readable<Record<number, string>>;
  nodeStates: Readable<Record<number, string>>;
  /** Reconciliation overlay: divergent (red) declared links. */
  linkReconciliation: Readable<Record<string, LinkReconciliation>>;
  /**
   * #153: subscribe to per-link mutation events. Returns an unsubscribe fn.
   * The callback fires once per matching WS event in arrival order — no
   * coalescing, so cascade deletes (one ``link_deleted`` per half) deliver
   * both events to the subscriber.
   */
  onLinkChange: (cb: (event: LinkChangeEvent) => void) => () => void;
  /**
   * #436: latest ``node_runtime`` cluster event per node id. Standalone
   * installs never emit the event, so the map stays empty.
   */
  nodeRuntime: Readable<Record<number, NodeRuntimeEvent>>;
  /**
   * #436: subscribe to ``node_runtime`` cluster events in arrival order
   * (one callback per event, like ``onLinkChange``). The store above is
   * coalesced last-write-wins; this delivers every step of a placement
   * (assigned → images → running / failed).
   */
  onNodeRuntime: (cb: (event: NodeRuntimeEvent) => void) => () => void;
  connected: Readable<boolean>;
};

interface LiveMacPayload {
  node_id: number;
  interface_index: number;
  state: LiveMacState['state'];
  planned_mac: string;
  live_mac?: string;
  reason?: string;
}

interface LinkStatePayload {
  link_id: number;
  state: string;
}

interface NodeStatePayload {
  node_id: number;
  state: string;
}

interface LinkDivergentPayload {
  link_id: string;
  lab_id?: string;
  reason?: string;
  last_checked: string;
  generation?: number;
}

/**
 * #436 — ``node_runtime`` cluster event payload, published by the
 * controller's cluster service whenever a placement's state or progress
 * changes (``app/services/cluster/service.py``):
 * ``ws_hub.publish(lab_path, "node_runtime", {node_id, host_id,
 * operation_id, state, message?, reason?, progress?})``.
 */
export interface NodeRuntimeEvent {
  node_id: number;
  /** Compute host the node is placed on; null until placement resolves. */
  host_id: string | null;
  /** Controller operation id (durable; retries resume the same operation). */
  operation_id: string | null;
  /** Placement state: ``reserved`` | ``running`` | ``stopped`` | ``failed`` | ``unknown``. */
  state: string;
  /** Progress or failure detail (e.g. "Preparing images on Host B."). */
  message?: string | null;
  /** Structured failure reason on reconciliation failures. */
  reason?: string | null;
  /** Transfer phase marker, e.g. ``images`` while an image is copied. */
  progress?: string | null;
}

/**
 * #436 — ``network_runtime`` cluster event payload: the controller's
 * per-host observation of one cross-host network after convergence
 * (``ws_hub.publish(lab_path, "network_runtime", {network_id,
 * network_uid, host_id, observation})``). The observation follows the
 * network lane's contract dict (``ready``, ``overlay`` {state, issues},
 * ``service``, ``peers``, ``removed`` …) and is rendered defensively.
 */
export interface NetworkRuntimeEvent {
  network_id: number;
  network_uid: string;
  host_id: string;
  observation: Record<string, unknown> | null;
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

// ── #436: cluster runtime feed ──────────────────────────────────────────────
//
// ``network_runtime`` state lives at module level (not inside the per-client
// factory) because its consumer — the network info panels — render from the
// lab page, outside the canvas that owns the WsClient. Same single-editor
// assumption the ``labState`` singleton is built on; ``lab_topology``
// snapshots and the factory reset clear it, and tests get an explicit hook.

const networkRuntimeSource = writable<Record<number, Record<string, NetworkRuntimeEvent>>>({});
/** #436: latest ``network_runtime`` observation per network id × host id. */
export const networkRuntime: Readable<Record<number, Record<string, NetworkRuntimeEvent>>> = {
  subscribe: networkRuntimeSource.subscribe
};

/** Test hook: clear the module-level network runtime store between cases. */
export function resetNetworkRuntimeStore(): void {
  networkRuntimeSource.set({});
}

/**
 * Validate and apply one ``network_runtime`` payload to the module store
 * (last observation per network × host wins). Returns the normalized event
 * or null when the payload is malformed. Exported for tests.
 */
export function applyNetworkRuntimeEvent(
  payload: Partial<NetworkRuntimeEvent>
): NetworkRuntimeEvent | null {
  if (typeof payload.network_id !== 'number' || typeof payload.host_id !== 'string') return null;
  const event: NetworkRuntimeEvent = {
    network_id: payload.network_id,
    network_uid: typeof payload.network_uid === 'string' ? payload.network_uid : '',
    host_id: payload.host_id,
    observation: isObject(payload.observation) ? payload.observation : null,
  };
  networkRuntimeSource.update((current) => {
    const perHost = { ...(current[event.network_id] ?? {}) };
    perHost[event.host_id] = event;
    return { ...current, [event.network_id]: perHost };
  });
  return event;
}

// ── #561: console leases ────────────────────────────────────────────────────
//
// ``console_lease`` {node_id, console, owner, active, lease_id?}: the assistant
// or a snippet holds a node console and browser keystrokes are ignored. Module
// level, like ``networkRuntime``: the console tabs render on the lab page,
// outside the canvas that owns the WsClient. Keyed ``${node_id}:${console}``.

export type ConsoleLeaseOwner = 'assistant' | 'snippet';
export type ConsoleLease = { owner: ConsoleLeaseOwner; leaseId?: string };
export type ConsoleLeases = Partial<Record<string, ConsoleLease>>;

export function consoleLeaseKey(nodeId: number, console: string): string {
  return `${nodeId}:${console}`;
}

/**
 * Pure reducer for one ``console_lease`` payload. Malformed payloads return
 * ``current`` untouched; unknown owners count as ``assistant`` so the tab
 * still pauses typing; unknown extra fields are ignored.
 */
export function reduceConsoleLease(current: ConsoleLeases, payload: unknown): ConsoleLeases {
  if (!isObject(payload)) return current;
  const { node_id: nodeId, console: consoleName, owner, active, lease_id: id } = payload;
  if (typeof nodeId !== 'number' || !Number.isFinite(nodeId)) return current;
  if (consoleName !== 'primary' && consoleName !== 'second') return current;
  if (typeof active !== 'boolean') return current;
  const key = consoleLeaseKey(nodeId, consoleName);
  const previous = current[key];
  const leaseId = typeof id === 'string' && id.length > 0 ? id : undefined;
  if (!active) {
    if (!previous || previous.leaseId !== leaseId) return current;
    const { [key]: _released, ...rest } = current;
    return rest;
  }
  const next: ConsoleLeaseOwner = owner === 'snippet' ? 'snippet' : 'assistant';
  if (previous?.owner === next && previous.leaseId === leaseId) return current;
  return { ...current, [key]: { owner: next, leaseId } };
}

const consoleLeasesSource = writable<ConsoleLeases>({});
/** #561: consoles currently leased away from the browser user. */
export const consoleLeases: Readable<ConsoleLeases> = { subscribe: consoleLeasesSource.subscribe };

/** Test hook and reconnect handler: forget every lease. */
export function resetConsoleLeases(): void {
  consoleLeasesSource.set({});
}

function applyNodeRuntimeEvent(
  payload: Partial<NodeRuntimeEvent>,
  lastByNode: Record<number, NodeRuntimeEvent>
): NodeRuntimeEvent | null {
  if (typeof payload.node_id !== 'number' || typeof payload.state !== 'string') return null;
  const event: NodeRuntimeEvent = {
    node_id: payload.node_id,
    host_id: typeof payload.host_id === 'string' ? payload.host_id : null,
    operation_id: typeof payload.operation_id === 'string' ? payload.operation_id : null,
    state: payload.state,
  };
  if (typeof payload.message === 'string') event.message = payload.message;
  if (typeof payload.reason === 'string') event.reason = payload.reason;
  if (typeof payload.progress === 'string') event.progress = payload.progress;
  lastByNode[event.node_id] = event;
  return event;
}

export function createLabWsStores(client: WsClient): LabWsStores {
  resetConsoleLeases();
  const liveMacs = writable<Record<string, LiveMacState>>({});
  const linkStates = writable<Record<number, string>>({});
  const nodeStates = writable<Record<number, string>>({});
  const linkReconciliation = writable<Record<string, LinkReconciliation>>({});
  /**
   * MEDIUM-3: epoch counter incremented on every ``lab_topology`` snapshot.
   * Each reconciliation event handler captures the epoch at the start of the
   * call; if it has been bumped by a ``lab_topology`` before the handler
   * writes, the event is treated as stale and discarded.  This prevents a
   * ``link_divergent`` in-flight from the previous
   * discovery pass from repopulating the store after a reset.
   *
   * Kept as defense-in-depth for synchronous handler interleaving — the
   * producer-side ``lastTopologyGeneration`` gate below is the load-bearing
   * piece for the real async race.
   */
  let topologyEpoch = 0;

  /**
   * MEDIUM-3 (producer-side gen-token fix): generation recorded from the last
   * ``lab_topology`` snapshot.  Events with ``generation <= lastTopologyGeneration``
   * predate the snapshot and are rejected.
   *
   * Sentinel ``-1``: no snapshot seen yet → accept all events regardless of
   * their generation field.  Also used when the backend omits the field
   * (older deployment) so the ``??`` fallback to ``-1`` restores the
   * pre-fix behavior transparently.
   *
   * ``<=`` semantics are intentional: events from the SAME cycle as the
   * ``lab_topology`` (same generation value) are also stale — they represent
   * pre-snapshot state and will be re-emitted on the next cycle.
   */
  let lastTopologyGeneration: number = -1;

  const connected = readable<boolean>(client.isOpen, (set) => {
    const sync = () => set(client.isOpen);
    const unsubOpen = client.on('__open', sync);
    const unsubClose = client.on('__close', sync);
    sync();
    return () => {
      unsubOpen();
      unsubClose();
    };
  });

  client.on('interface_live_mac', (msg: WsMessage) => {
    if (!isObject(msg.payload)) return;
    const payload = msg.payload as Partial<LiveMacPayload>;
    if (typeof payload.node_id !== 'number' || typeof payload.interface_index !== 'number') {
      return;
    }
    if (typeof payload.state !== 'string' || typeof payload.planned_mac !== 'string') {
      return;
    }
    const key = `${payload.node_id}:${payload.interface_index}`;
    const next: LiveMacState = {
      state: payload.state,
      planned_mac: payload.planned_mac,
    };
    if (typeof payload.live_mac === 'string') next.live_mac = payload.live_mac;
    if (typeof payload.reason === 'string') next.reason = payload.reason;
    liveMacs.update((current) => ({ ...current, [key]: next }));
  });

  client.on('link_state', (msg: WsMessage) => {
    if (!isObject(msg.payload)) return;
    const payload = msg.payload as Partial<LinkStatePayload>;
    if (typeof payload.link_id !== 'number' || typeof payload.state !== 'string') return;
    linkStates.update((current) => ({
      ...current,
      [payload.link_id as number]: payload.state as string,
    }));
  });

  // #153: per-link mutation events. The backend emits ``link_created`` /
  // ``link_deleted`` from link_service.py whenever a link is added or removed
  // (including cascade deletes of orphan implicit-bridge halves, which fire
  // one ``link_deleted`` per half). Subscribers register via ``onLinkChange``
  // below; we keep the listener list local rather than going through a
  // Svelte store so cascade deletes aren't coalesced into a single notification
  // — the page needs to splice both link_ids out of its links[] array.
  const linkChangeListeners = new Set<(event: LinkChangeEvent) => void>();
  const emitLinkChange = (event: LinkChangeEvent) => {
    for (const listener of linkChangeListeners) {
      try {
        listener(event);
      } catch (err) {
        // A buggy subscriber must not break the WS hub for every other store.
        // eslint-disable-next-line no-console
        console.error('labWs.onLinkChange listener threw', err);
      }
    }
  };

  client.on('link_created', (msg: WsMessage) => {
    if (!isObject(msg.payload)) return;
    const link = (msg.payload as { link?: unknown }).link;
    if (!isObject(link)) return;
    emitLinkChange({ kind: 'created', link: link as unknown as Link });
  });

  client.on('link_deleted', (msg: WsMessage) => {
    if (!isObject(msg.payload)) return;
    const rawId = (msg.payload as { link_id?: unknown }).link_id;
    if (rawId === undefined || rawId === null) return;
    emitLinkChange({ kind: 'deleted', link_id: String(rawId) });
  });

  // ``link_updated`` is what the backend publishes for an appearance PATCH
  // and for a link-runtime change (#473); its payload is the whole
  // serialized link, ``control`` included, so the receiver can replace the
  // record and the impaired/down indicators follow without a reload.
  for (const type of ['link_patched', 'link_updated']) {
    client.on(type, (msg: WsMessage) => {
      if (!isObject(msg.payload)) return;
      const link = (msg.payload as { link?: unknown }).link;
      if (!isObject(link) || link.id === undefined || link.id === null) return;
      emitLinkChange({ kind: 'patched', link: link as unknown as Link });
    });
  }

  client.on('node_state', (msg: WsMessage) => {
    if (!isObject(msg.payload)) return;
    const payload = msg.payload as Partial<NodeStatePayload>;
    if (typeof payload.node_id !== 'number' || typeof payload.state !== 'string') return;
    nodeStates.update((current) => ({
      ...current,
      [payload.node_id as number]: payload.state as string,
    }));
  });

  // ── #436: cluster runtime feed ──────────────────────────────────────────
  // The controller's cluster service publishes ``node_runtime`` whenever a
  // placement's state or progress changes. Each event updates the coalesced
  // last-write-wins store and notifies ``onNodeRuntime`` subscribers in
  // arrival order. Standalone installs never emit it: stores stay empty and
  // every consumer must tolerate that.
  const nodeRuntime = writable<Record<number, NodeRuntimeEvent>>({});
  let lastByNode: Record<number, NodeRuntimeEvent> = {};
  const nodeRuntimeListeners = new Set<(event: NodeRuntimeEvent) => void>();
  const emitNodeRuntime = (event: NodeRuntimeEvent) => {
    for (const listener of nodeRuntimeListeners) {
      try {
        listener(event);
      } catch (err) {
        // A buggy subscriber must not break the WS hub for every other store.
        // eslint-disable-next-line no-console
        console.error('labWs.onNodeRuntime listener threw', err);
      }
    }
  };

  client.on('node_runtime', (msg: WsMessage) => {
    if (!isObject(msg.payload)) return;
    const event = applyNodeRuntimeEvent(msg.payload as Partial<NodeRuntimeEvent>, lastByNode);
    if (!event) return;
    nodeRuntime.set({ ...lastByNode });
    emitNodeRuntime(event);
  });

  client.on('console_lease', (msg: WsMessage) => {
    consoleLeasesSource.update((current) => reduceConsoleLease(current, msg.payload));
  });

  // A lease release sent while the socket was down is lost; the backend does
  // not replay it, so forget leases on disconnect rather than show a stale pause.
  client.on('__close', resetConsoleLeases);

  client.on('network_runtime', (msg: WsMessage) => {
    if (!isObject(msg.payload)) return;
    applyNetworkRuntimeEvent(msg.payload as Partial<NetworkRuntimeEvent>);
  });

  // US-404: declared link with no matching kernel veth/TAP → red dashed overlay.
  // MEDIUM-3: producer-side gen-token gate + epoch defense-in-depth.
  client.on('link_divergent', (msg: WsMessage) => {
    const myEpoch = topologyEpoch;
    if (!isObject(msg.payload)) return;
    const payload = msg.payload as Partial<LinkDivergentPayload>;
    if (typeof payload.link_id !== 'string' || payload.link_id.length === 0) return;
    if (typeof payload.last_checked !== 'string') return;
    // Producer-side generation gate: drop events from cycles that predate
    // the last lab_topology snapshot.
    const eventGen = payload.generation;
    if (typeof eventGen === 'number' && eventGen <= lastTopologyGeneration) return;
    if (topologyEpoch !== myEpoch) return;
    const key = `link:${payload.link_id}`;
    const next: LinkReconciliation = {
      kind: 'divergent',
      key,
      link_id: payload.link_id,
      last_checked: payload.last_checked,
      reason: typeof payload.reason === 'string' ? payload.reason : '',
    };
    linkReconciliation.update((current) => ({ ...current, [key]: next }));
  });

  // The backend sends ``link_divergence_cleared`` when a link it reported
  // divergent is consistent again (or its node stopped), so the red overlay
  // does not outlive the problem. Same generation gate as ``link_divergent``.
  client.on('link_divergence_cleared', (msg: WsMessage) => {
    if (!isObject(msg.payload)) return;
    const payload = msg.payload as { link_id?: unknown; generation?: unknown };
    if (typeof payload.link_id !== 'string' || payload.link_id.length === 0) return;
    const eventGen = payload.generation;
    if (typeof eventGen === 'number' && eventGen <= lastTopologyGeneration) return;
    const key = `link:${payload.link_id}`;
    linkReconciliation.update((current) => {
      if (!(key in current)) return current;
      const { [key]: _cleared, ...rest } = current;
      return rest;
    });
  });

  // A fresh lab_topology snapshot resets the world.
  // MEDIUM-3: bump the epoch BEFORE clearing the store so any in-flight
  // link_divergent handlers that captured the old epoch
  // will discard their writes.
  // MEDIUM-3 (gen-token): capture the producer-side generation from the
  // snapshot.  Subsequent events with generation <= this value are stale
  // (they were emitted by a discovery cycle that ran BEFORE the snapshot)
  // and are silently dropped.  ``?? -1`` keeps backward-compat when the
  // backend omits the field — falling back to the sentinel means no gating.
  client.on('lab_topology', (msg: WsMessage) => {
    topologyEpoch += 1;
    // The backend includes ``generation`` as a top-level field on the WS
    // message (alongside ``seq``, ``type``, ``rev``, ``payload``).  Cast
    // through unknown to read it without widening WsMessage for all callers.
    const raw = msg as unknown as Record<string, unknown>;
    lastTopologyGeneration = typeof raw['generation'] === 'number' ? (raw['generation'] as number) : -1;
    liveMacs.set({});
    linkStates.set({});
    nodeStates.set({});
    linkReconciliation.set({});
    // #436: the snapshot also resets the cluster runtime overlay — a fresh
    // replay of ``node_runtime`` / ``network_runtime`` events (or nothing,
    // on a standalone install) repopulates them afterwards.
    nodeRuntime.set({});
    lastByNode = {};
    resetNetworkRuntimeStore();
  });

  return {
    liveMacs: { subscribe: liveMacs.subscribe },
    linkStates: { subscribe: linkStates.subscribe },
    nodeStates: { subscribe: nodeStates.subscribe },
    linkReconciliation: { subscribe: linkReconciliation.subscribe },
    onLinkChange(cb: (event: LinkChangeEvent) => void) {
      linkChangeListeners.add(cb);
      return () => {
        linkChangeListeners.delete(cb);
      };
    },
    nodeRuntime: { subscribe: nodeRuntime.subscribe },
    onNodeRuntime(cb: (event: NodeRuntimeEvent) => void) {
      nodeRuntimeListeners.add(cb);
      return () => {
        nodeRuntimeListeners.delete(cb);
      };
    },
    connected,
  };
}
