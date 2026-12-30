<script lang="ts">
  // Spread-through so canvas props render as attributes in tests.
  let { ...rest } = $props();

  // Legacy-syntax parents pass ``on:foo`` handlers through the component
  // events channel ($$events), never through $props() — so a spread cannot
  // forward them. Tests instead dispatch a ``mock-flow-event`` DOM
  // CustomEvent ({ type, detail }) on the mock root; this bridge
  // re-dispatches it as a real component event the canvas can handle.
  import { createEventDispatcher } from 'svelte';
  const dispatch = createEventDispatcher();

  let latestNodes: Array<{
    id: string;
    style?: string;
    data?: {
      secondConsole?: string | null;
      onOpenConsole?: (nodeId: number, mode: 'primary' | 'second') => void;
    };
  }> = [];

  let latestEdges: unknown[] = [];

  function bridgeFlowEvents(node: HTMLElement) {
    const handler = (event: Event) => {
      const { type, detail } = (event as CustomEvent<{ type: string; detail: unknown }>).detail;
      dispatch(type, detail);
    };
    const beforeDeleteHandler = async (event: Event) => {
      const { nodes = [], edges = [], onResult } = (
        event as CustomEvent<{
          nodes?: unknown[];
          edges?: unknown[];
          onResult?: (result: unknown) => void;
        }>
      ).detail;
      const fn = rest.onbeforedelete as
        | ((params: { nodes: unknown[]; edges: unknown[] }) => Promise<unknown> | unknown)
        | undefined;
      const result = fn ? await fn({ nodes, edges }) : true;
      onResult?.(result);
    };
    const consoleHandler = (event: Event) => {
      const { nodeId, mode } = (event as CustomEvent<{ nodeId: string; mode: 'primary' | 'second' }>).detail;
      const target = latestNodes.find((item) => item.id === nodeId);
      const numericId = Number(nodeId.replace(/^node/, ''));
      target?.data?.onOpenConsole?.(numericId, mode);
    };
    const readProjection = (event: Event) => {
      const { onResult } = (event as CustomEvent<{ onResult: (nodes: unknown[], edges: unknown[]) => void }>).detail;
      onResult(latestNodes, latestEdges);
    };
    node.addEventListener('mock-flow-read-projection', readProjection);
    node.addEventListener('mock-flow-event', handler);
    node.addEventListener('mock-before-delete', beforeDeleteHandler);
    node.addEventListener('mock-flow-invoke-console', consoleHandler);
    return {
      destroy: () => {
        node.removeEventListener('mock-flow-read-projection', readProjection);
        node.removeEventListener('mock-flow-event', handler);
        node.removeEventListener('mock-before-delete', beforeDeleteHandler);
        node.removeEventListener('mock-flow-invoke-console', consoleHandler);
      },
    };
  }

  // Test summaries of the nodes/edges props: id, class, style, and console
  // projection flags only (node data carries DOM/function refs, so a full
  // JSON dump would fail or lose functions).
  // The canvas passes STORES — a plain attribute expression would compute
  // once from the stable store object, so subscribe to keep the summary
  // live as the store republishes.
  function summarize(items: unknown) {
    const list = Array.isArray(items) ? items : [];
    return JSON.stringify(
      list.map(
        (item: {
          id: string;
          class?: string;
          style?: string;
          data?: { secondConsole?: unknown; onOpenConsole?: unknown };
        }) => ({
          id: item.id,
          class: item.class ?? null,
          style: item.style ?? null,
          data: item.data
            ? {
                secondConsole: item.data.secondConsole ?? null,
                hasOnOpenConsole: typeof item.data.onOpenConsole === 'function',
              }
            : undefined,
        })
      )
    );
  }

  // #421: artwork projection (fallback glyph + number of image sources) so
  // tests can follow theme changes through the canvas node store.
  function summarizeIcons(items: unknown) {
    const list = Array.isArray(items) ? items : [];
    return JSON.stringify(
      list.map((item: { id: string; data?: { fallbackGlyph?: string; iconSources?: string[] } }) => ({
        id: item.id,
        glyph: item.data?.fallbackGlyph ?? null,
        sources: item.data?.iconSources?.length ?? 0
      }))
    );
  }

  // #431: library icon rendering the canvas passes to each node.
  function summarizeIconStyles(items: unknown) {
    const list = Array.isArray(items) ? items : [];
    return JSON.stringify(
      list.map((item: { id: string; data?: { iconStyle?: string; iconColors?: string } }) => ({
        id: item.id,
        style: item.data?.iconStyle ?? null,
        colors: item.data?.iconColors ?? null
      }))
    );
  }

  // #436: host badge projection (id → assigned host label) so tests can
  // follow the opt-in toggle and late host-name primes through node data.
  function summarizeHosts(items: unknown) {
    const list = Array.isArray(items) ? items : [];
    return JSON.stringify(
      list.map((item: { id: string; data?: { hostLabel?: string | null } }) => ({
        id: item.id,
        host: item.data?.hostLabel ?? null
      }))
    );
  }
  // $state: the mock is runes mode — plain ``let`` assignments in
  // the subscribe callbacks below would not invalidate the template.
  let nodeSummary = $state('[]');
  let edgeSummary = $state('[]');
  let iconSummary = $state('[]');
  let iconStyleSummary = $state('[]');
  let hostSummary = $state('[]');
  let nodePublications = $state(0);
  let edgePublications = $state(0);
  if (typeof (rest.nodes as { subscribe?: unknown } | undefined)?.subscribe === 'function') {
    (rest.nodes as { subscribe: (run: (value: unknown) => void) => void }).subscribe((items) => {
      latestNodes = Array.isArray(items) ? items : [];
      nodeSummary = summarize(items);
      iconSummary = summarizeIcons(items);
      iconStyleSummary = summarizeIconStyles(items);
      hostSummary = summarizeHosts(items);
      nodePublications += 1;
    });
  } else {
    latestNodes = Array.isArray(rest.nodes) ? rest.nodes : [];
    nodeSummary = summarize(rest.nodes);
    iconSummary = summarizeIcons(rest.nodes);
    iconStyleSummary = summarizeIconStyles(rest.nodes);
    hostSummary = summarizeHosts(rest.nodes);
  }
  if (typeof (rest.edges as { subscribe?: unknown } | undefined)?.subscribe === 'function') {
    (rest.edges as { subscribe: (run: (value: unknown) => void) => void }).subscribe((items) => {
      latestEdges = Array.isArray(items) ? items : [];
      edgeSummary = summarize(items);
      edgePublications += 1;
    });
  } else {
    latestEdges = Array.isArray(rest.edges) ? rest.edges : [];
    edgeSummary = summarize(rest.edges);
  }
</script>

<div
  data-testid="svelte-flow-mock"
  data-flow-nodes={nodeSummary}
  data-flow-icons={iconSummary}
  data-flow-icon-styles={iconStyleSummary}
  data-flow-hosts={hostSummary}
  data-flow-edges={edgeSummary}
  data-node-publications={nodePublications}
  data-edge-publications={edgePublications}
  {...rest}
  use:bridgeFlowEvents
>
  <slot />
</div>
