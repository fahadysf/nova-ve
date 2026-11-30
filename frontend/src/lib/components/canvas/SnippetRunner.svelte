<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Console snippet runner (#429). A modal over one built-in Telnet console:
  it lists the snippets the server allows on that node and console role,
  collects the typed variables the definition declares, previews the exact
  commands while the values are edited, then starts the run on the caller's
  own attached console and follows it to the end.

  Show all (#463) is the operator's explicit override: the list then includes
  every definition written for this console, each one outside the node's
  template or image marked, and only such a choice sends the override.

  The dialog stays open, and the console stays reserved for the snippet, until
  the run is over or cancelled, so the one control that can stop it is always
  in reach. Readiness of that exact console is always on screen: the Run
  button waits until the server has named the session this tab attached.
-->
<script lang="ts">
  import { onDestroy, onMount, tick } from 'svelte';
  import { Check, CircleHelp, CircleStop, Download, History, LoaderCircle, RefreshCw, X } from 'lucide-svelte';
  import {
    cancelSnippetRun,
    describeSnippetReason,
    loadEligibleSnippets,
    loadSnippetRun,
    previewSnippet,
    snippetFileUrl,
    snippetOutputLimitLabel,
    snippetStatusLabel,
    startSnippetRun
  } from '$lib/services/consoleSnippets';
  import {
    consoleRoleLabel,
    deriveSnippetForm,
    describePreviewFailure,
    describeStartFailure,
    isOutOfScope,
    runnerStepStates,
    snippetChoiceLabel,
    snippetInputDefaults,
    snippetListOffered,
    snippetReadiness,
    snippetScopeProblems,
    type SnippetReadiness,
    type SnippetReadinessTone
  } from '$lib/services/consoleSnippetUi';
  import { formatSize } from '$lib/services/recordingSearch';
  import type {
    EligibleSnippets,
    SnippetConsoleRole,
    SnippetPreview,
    SnippetRun,
    SnippetRunStatus,
    SnippetSummary
  } from '$lib/types';

  export let labId: string;
  export let labName: string;
  export let nodeId: number;
  export let nodeName: string;
  export let consoleRole: SnippetConsoleRole;
  /**
   * Per-launch nonce of the console tab this runner belongs to. The server
   * answers with that exact console session, never another window's.
   */
  export let attachment: string | null = null;
  export let onClose: () => void;
  /** The user asked for the lab's run history, opened on a run. */
  export let onViewRun: (runId: string) => void = () => {};

  // The console attaches within seconds of opening; a busy console belongs
  // to another run that may take a while longer.
  const ATTACH_POLL_MS = 1000;
  const ATTACH_POLL_LIMIT = 20;
  const BUSY_POLL_MS = 2000;
  const BUSY_POLL_LIMIT = 15;
  const RUN_POLL_MS = 1000;
  const RUN_POLL_FAILURE_LIMIT = 5;
  const PREVIEW_DEBOUNCE_MS = 400;

  const buttonClass = 'inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-2 py-1 text-xs text-gray-300 hover:border-blue-500 hover:text-white disabled:opacity-40';
  const primaryButtonClass = 'rounded-md bg-[var(--primary-action)] px-3 py-1.5 text-xs font-medium text-white transition hover:bg-[var(--primary-action-hover)] disabled:opacity-40';
  const selectClass = 'w-full rounded-md border border-gray-700 bg-gray-950 px-2 py-1 text-xs text-gray-200 outline-none focus:border-blue-500';
  const inputClass = 'w-full rounded-md border border-gray-700 bg-gray-950 px-2 py-1 text-xs text-gray-100 outline-none focus:border-blue-500 aria-invalid:border-red-500';
  const bannerClass: Record<SnippetReadinessTone, string> = {
    ready: 'border-emerald-500/40 bg-emerald-500/10',
    waiting: 'border-amber-500/40 bg-amber-500/10',
    busy: 'border-amber-500/40 bg-amber-500/10',
    blocked: 'border-gray-700 bg-gray-950/60'
  };
  const dotClass: Record<SnippetReadinessTone, string> = {
    ready: 'bg-emerald-400',
    waiting: 'bg-amber-300 animate-pulse',
    busy: 'bg-amber-300',
    blocked: 'bg-gray-500'
  };
  const statusChip: Record<SnippetRunStatus, string> = {
    running: 'border-blue-500/40 text-blue-300',
    succeeded: 'border-emerald-500/40 text-emerald-300',
    failed: 'border-red-500/40 text-red-300',
    cancelled: 'border-gray-600 text-gray-400',
    interrupted: 'border-amber-500/40 text-amber-300'
  };

  let dialog: HTMLDialogElement;
  let closeButton: HTMLButtonElement;
  let snippetSelect: HTMLSelectElement;
  let destroyed = false;

  // What the server allows on this console.
  let eligibility: EligibleSnippets | null = null;
  let eligibilityLoading = true;
  let eligibilityError = '';
  let eligibilityRequest: AbortController | null = null;
  let attachPolls = 0;
  let busyPolls = 0;
  let readinessTimer: ReturnType<typeof setTimeout> | null = null;
  // The Show all checkbox, and the mode of the list that is on screen.
  let showAll = false;
  let listedAll = false;

  // The chosen definition and its values.
  let selectedId = '';
  let inputs: Record<string, string> = {};
  let preview: SnippetPreview | null = null;
  let previewLoading = false;
  let previewError = '';
  let previewStale = false;
  let previewTimer: ReturnType<typeof setTimeout> | null = null;
  let previewRequest: AbortController | null = null;

  // The run started here.
  let starting = false;
  let startError = '';
  let serverField = '';
  let run: SnippetRun | null = null;
  let runTimer: ReturnType<typeof setTimeout> | null = null;
  let runRequest: AbortController | null = null;
  let runPollFailures = 0;
  let runPollError = '';
  let cancelling = false;
  let cancelError = '';

  $: snippet = eligibility?.snippets.find((entry) => entry.id === selectedId) ?? null;
  $: form = deriveSnippetForm(snippet, inputs);
  let readiness: SnippetReadiness | null = null;
  $: readiness = eligibility
    ? snippetReadiness(eligibility, { attach: attachPolls < ATTACH_POLL_LIMIT, busy: busyPolls < BUSY_POLL_LIMIT }, listedAll)
    : null;
  // Nothing starts while the list on screen is not the one the checkbox asks for.
  $: switching = showAll !== listedAll;
  $: canRun = !switching && readiness !== null && readiness.ready && snippet !== null && form.valid;
  $: stepStates = run ? runnerStepStates(run) : [];

  function messageOf(error: unknown, fallback: string): string {
    return error instanceof Error && error.message ? error.message : fallback;
  }

  // -------------------------------------------------------------------------
  // Eligibility and readiness of the caller's console
  // -------------------------------------------------------------------------

  function definitionById(id: string): SnippetSummary | null {
    return eligibility?.snippets.find((entry) => entry.id === id) ?? null;
  }

  /** Read eligibility again. ``quiet`` keeps the current data on screen (automatic checks). */
  async function loadEligibility({ quiet = false } = {}) {
    eligibilityRequest?.abort();
    const request = new AbortController();
    eligibilityRequest = request;
    if (!quiet) eligibilityLoading = true;
    const everything = showAll;
    try {
      const data = await loadEligibleSnippets(labId, nodeId, consoleRole, {
        signal: request.signal,
        attachment,
        ...(everything ? { showAll: true } : {})
      });
      if (request.signal.aborted || destroyed) return;
      adoptEligibility(data, everything);
    } catch (error) {
      if (request.signal.aborted || destroyed) return;
      eligibilityError = messageOf(error, 'Could not check what this console can run.');
    } finally {
      if (!request.signal.aborted) eligibilityLoading = false;
    }
  }

  function adoptEligibility(data: EligibleSnippets, everything: boolean) {
    eligibility = data;
    listedAll = everything;
    eligibilityError = '';
    const snippets = data.snippets ?? [];
    if (snippets.some((entry) => entry.id === selectedId)) {
      // The definition may have been edited meanwhile: show the new plan.
      const definition = definitionById(selectedId);
      if (definition && preview && preview.revision !== definition.revision) {
        preview = null;
        schedulePreview(0);
      }
    } else {
      // One snippet in scope needs no choice; anything else waits for a deliberate one.
      selectSnippet(snippets.length === 1 && !isOutOfScope(snippets[0]) ? snippets[0].id : '');
    }
    syncReadinessPolling();
    if (snippets.length) {
      void tick().then(() => {
        if (!destroyed && snippetSelect && document.activeElement === closeButton) snippetSelect.focus();
      });
    }
  }

  function stopReadinessPolling() {
    if (readinessTimer !== null) clearTimeout(readinessTimer);
    readinessTimer = null;
  }

  /** Keep re-reading while the console is still attaching or busy, within bounds. */
  function syncReadinessPolling() {
    stopReadinessPolling();
    if (destroyed || !eligibility || run || starting) return;
    const state = snippetReadiness(eligibility, { attach: attachPolls < ATTACH_POLL_LIMIT, busy: busyPolls < BUSY_POLL_LIMIT }, listedAll);
    if (!state.polling) return;
    const busy = state.tone === 'busy';
    if (busy) busyPolls += 1;
    else attachPolls += 1;
    readinessTimer = setTimeout(() => void loadEligibility({ quiet: true }), busy ? BUSY_POLL_MS : ATTACH_POLL_MS);
  }

  /** Manual check: starts the automatic checks over. */
  function checkAgain() {
    attachPolls = 0;
    busyPolls = 0;
    void loadEligibility();
  }

  function setShowAll(value: boolean) {
    showAll = value;
    // Narrowing takes an out-of-scope choice off the form at once.
    if (!value && isOutOfScope(snippet)) selectSnippet('');
    startError = '';
    stopReadinessPolling();
    attachPolls = 0;
    busyPolls = 0;
    void loadEligibility({ quiet: true });
  }

  // -------------------------------------------------------------------------
  // Snippet choice, variables and preview
  // -------------------------------------------------------------------------

  function selectSnippet(id: string) {
    // An answer still on its way belongs to the previous choice.
    previewRequest?.abort();
    previewLoading = false;
    selectedId = id;
    inputs = snippetInputDefaults(definitionById(id)?.variables ?? []);
    preview = null;
    previewError = '';
    previewStale = false;
    startError = '';
    serverField = '';
    schedulePreview(0);
  }

  function setVariableInput(name: string, value: string) {
    inputs = { ...inputs, [name]: value };
    serverField = '';
    startError = '';
    // An invalid value has no plan to show; a valid one updates it shortly.
    if (!deriveSnippetForm(snippet, inputs).valid) {
      if (previewTimer !== null) clearTimeout(previewTimer);
      previewTimer = null;
      previewRequest?.abort();
      preview = null;
      previewLoading = false;
      previewStale = false;
      return;
    }
    previewStale = preview !== null;
    schedulePreview();
  }

  function schedulePreview(delay = PREVIEW_DEBOUNCE_MS) {
    if (previewTimer !== null) clearTimeout(previewTimer);
    previewTimer = null;
    if (destroyed || !selectedId) return;
    previewTimer = setTimeout(() => void loadPreview(), delay);
  }

  async function loadPreview() {
    const definition = snippet;
    const state = deriveSnippetForm(definition, inputs);
    if (!definition || !state.valid) return;
    previewRequest?.abort();
    const request = new AbortController();
    previewRequest = request;
    previewLoading = true;
    previewError = '';
    try {
      const data = await previewSnippet(
        labId,
        nodeId,
        definition.id,
        {
          variables: state.values,
          revision: definition.revision,
          console: consoleRole,
          ...(isOutOfScope(definition) ? { show_all: true } : {})
        },
        request.signal
      );
      if (request.signal.aborted || destroyed) return;
      preview = data;
      previewStale = false;
    } catch (error) {
      if (request.signal.aborted || destroyed) return;
      const failure = describePreviewFailure(error);
      previewError = failure.message;
      serverField = failure.field;
      preview = null;
      previewStale = false;
      if (failure.refresh) void loadEligibility({ quiet: true });
    } finally {
      if (!request.signal.aborted) previewLoading = false;
    }
  }

  // -------------------------------------------------------------------------
  // Run
  // -------------------------------------------------------------------------

  async function startRun() {
    const definition = snippet;
    const state = deriveSnippetForm(definition, inputs);
    if (starting || run || switching || !definition || !state.valid || !readiness?.ready || !eligibility) return;
    starting = true;
    startError = '';
    serverField = '';
    stopReadinessPolling();
    try {
      const started = await startSnippetRun(labId, nodeId, definition.id, {
        variables: state.values,
        revision: definition.revision,
        console: consoleRole,
        console_session: eligibility.console_session as string,
        runtime_generation: eligibility.runtime_generation as string,
        ...(isOutOfScope(definition) ? { show_all: true } : {})
      });
      if (destroyed) return;
      runPollFailures = 0;
      runPollError = '';
      applyRunUpdate(started);
    } catch (error) {
      if (destroyed) return;
      const failure = describeStartFailure(error);
      startError = failure.message;
      serverField = failure.field;
      if (failure.refresh) {
        // A refusal is a fresh signal about the console: check it again, from the top.
        attachPolls = 0;
        busyPolls = 0;
        void loadEligibility({ quiet: true });
      }
    } finally {
      starting = false;
    }
  }

  function applyRunUpdate(updated: SnippetRun) {
    run = updated;
    if (updated.status === 'running') {
      scheduleRunPoll();
    } else if (runTimer !== null) {
      clearTimeout(runTimer);
      runTimer = null;
    }
  }

  function scheduleRunPoll(delay = RUN_POLL_MS) {
    if (runTimer !== null) clearTimeout(runTimer);
    runTimer = null;
    if (destroyed || !run || run.status !== 'running') return;
    runTimer = setTimeout(() => void pollRun(), delay);
  }

  async function pollRun() {
    if (destroyed || !run || run.status !== 'running') return;
    runRequest?.abort();
    const request = new AbortController();
    runRequest = request;
    try {
      const updated = await loadSnippetRun(labId, run.id, request.signal);
      if (request.signal.aborted || destroyed) return;
      runPollFailures = 0;
      runPollError = '';
      applyRunUpdate(updated);
    } catch (error) {
      if (request.signal.aborted || destroyed) return;
      runPollFailures += 1;
      if (runPollFailures < RUN_POLL_FAILURE_LIMIT) {
        scheduleRunPoll(RUN_POLL_MS * 2);
      } else {
        runPollError = messageOf(error, 'Lost contact with the run.');
      }
    }
  }

  function retryRunPoll() {
    runPollFailures = 0;
    runPollError = '';
    void pollRun();
  }

  async function cancelRun() {
    if (!run || run.status !== 'running' || cancelling) return;
    // A status read still in flight could otherwise bring back "running"
    // after the cancellation was confirmed.
    runRequest?.abort();
    cancelling = true;
    cancelError = '';
    try {
      const updated = await cancelSnippetRun(labId, run.id);
      if (destroyed) return;
      applyRunUpdate(updated);
    } catch (error) {
      if (!destroyed) cancelError = messageOf(error, 'Could not cancel the run.');
    } finally {
      if (!destroyed) cancelling = false;
    }
  }

  /** Back to the form; the console may have changed while the run went on. */
  function resetRun() {
    run = null;
    startError = '';
    cancelError = '';
    void loadEligibility();
  }

  // -------------------------------------------------------------------------
  // Lifecycle
  // -------------------------------------------------------------------------

  function requestClose() {
    // While the snippet owns the console this dialog is the only way to stop
    // it, so it stays until the run is over.
    if (run?.status === 'running' || starting) return;
    dialog.close();
    onClose();
  }

  onMount(() => {
    dialog.showModal();
    closeButton.focus();
    void loadEligibility();
  });

  onDestroy(() => {
    destroyed = true;
    for (const timer of [readinessTimer, previewTimer, runTimer]) {
      if (timer !== null) clearTimeout(timer);
    }
    eligibilityRequest?.abort();
    previewRequest?.abort();
    runRequest?.abort();
    if (dialog?.open) dialog.close();
  });
</script>

<dialog
  bind:this={dialog}
  class="m-auto max-h-[90dvh] w-[calc(100%-1rem)] max-w-2xl overflow-hidden rounded-2xl border border-gray-700 bg-gray-900 text-gray-200 shadow-2xl backdrop:bg-black/70 sm:w-[calc(100%-2rem)]"
  aria-labelledby="snippet-runner-heading"
  on:cancel|preventDefault={requestClose}
  on:pointerdown={(event) => { if (event.target === dialog && event.button === 0) requestClose(); }}
  data-testid="snippet-runner"
>
  <div class="flex max-h-[90dvh] flex-col overflow-hidden rounded-2xl">
    <header class="flex shrink-0 items-start justify-between gap-2 border-b border-gray-800 px-4 py-3">
      <div class="min-w-0">
        <h2 id="snippet-runner-heading" class="text-sm font-semibold text-gray-100">Run snippet</h2>
        <p class="mt-0.5 truncate text-xs text-gray-300">{labName} · {nodeName} · {consoleRoleLabel(consoleRole)}</p>
      </div>
      <div class="flex shrink-0 items-center gap-2">
        <button type="button" class={buttonClass} title="Check the console again" aria-label="Check the console again"
          disabled={starting || run !== null} on:click={checkAgain} data-testid="snippet-runner-refresh">
          <RefreshCw class="h-4 w-4" aria-hidden="true" />
        </button>
        <button type="button" class={buttonClass} bind:this={closeButton}
          aria-label={run?.status === 'running' ? 'Cancel the run before closing' : 'Close snippet runner'}
          title={run?.status === 'running' ? 'Cancel the run before closing' : 'Close'}
          disabled={starting || run?.status === 'running'} on:click={requestClose} data-testid="snippet-runner-close">
          <X class="h-4 w-4" aria-hidden="true" />
        </button>
      </div>
    </header>

    {#if run}
      <section class="min-h-0 overflow-y-auto px-4 py-3 space-y-3" aria-labelledby="snippet-runner-run-heading" data-testid="snippet-runner-panel">
        <div class="flex flex-wrap items-center gap-2">
          <h3 id="snippet-runner-run-heading" class="text-sm font-semibold text-gray-100">{run.snippet_name}</h3>
          {#if run.status === 'running'}
            <span role="status" class="inline-flex items-center gap-1.5 text-xs text-blue-300" data-testid="snippet-runner-progress">
              <LoaderCircle class="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
              Step {run.current_step ?? 1} of {run.step_count}
            </span>
          {:else}
            <span class={`rounded border px-1.5 py-0.5 text-[11px] font-medium ${statusChip[run.status]}`}>
              {snippetStatusLabel(run.status)}
            </span>
          {/if}
          {#if run.out_of_scope?.length}
            <span class="rounded border border-amber-500/40 px-1.5 py-0.5 text-[11px] font-medium text-amber-300"
              data-testid="snippet-runner-out-of-scope">Out of scope</span>
          {/if}
        </div>

        {#if Object.keys(run.variables).length}
          <dl class="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-0.5 text-[11px]">
            {#each Object.entries(run.variables) as [name, value] (name)}
              <dt class="text-gray-500">{name}</dt>
              <dd class="truncate font-mono text-gray-300">{value}</dd>
            {/each}
          </dl>
        {/if}

        <ol class="space-y-1" aria-label="Commands" data-testid="snippet-runner-steps">
          {#each run.plan as step, index (index)}
            {@const state = stepStates[index]}
            <li class="flex items-start gap-2" data-state={state} data-testid="snippet-runner-step">
              <span class="mt-0.5 inline-flex w-3.5 shrink-0 justify-center" aria-hidden="true">
                {#if state === 'done'}
                  <Check class="h-3.5 w-3.5 text-emerald-400" />
                {:else if state === 'failed'}
                  <X class="h-3.5 w-3.5 text-red-400" />
                {:else if state === 'current'}
                  <LoaderCircle class="h-3.5 w-3.5 animate-spin text-blue-300" />
                {:else if state === 'unconfirmed'}
                  <span
                    title="Sent, but the run ended before the console confirmed it"
                    data-testid="snippet-runner-step-unconfirmed"
                  >
                    <CircleHelp class="h-3.5 w-3.5 text-amber-300" aria-hidden="true" />
                  </span>
                {:else}
                  <span class="mt-1 inline-block h-1.5 w-1.5 rounded-full bg-gray-600"></span>
                {/if}
              </span>
              <code class={`break-all font-mono text-[11px] ${state === 'pending' ? 'text-gray-500' : state === 'failed' ? 'text-red-300' : state === 'unconfirmed' ? 'text-amber-200' : 'text-gray-200'}`}>
                {step.kind === 'command' ? step.command : `wait ${step.seconds}s`}
              </code>
              {#if step.capture}
                <span class="mt-px rounded bg-gray-800 px-1 py-px text-[10px] text-gray-400">{step.capture}</span>
              {/if}
              {#if step.when_mode}
                <span class="mt-px text-[10px] text-gray-500">only in {step.when_mode} mode</span>
              {/if}
            </li>
          {/each}
        </ol>

        {#if run.status !== 'running'}
          {#if run.reason}
            <p role={run.status === 'failed' ? 'alert' : 'status'}
              class={`text-xs leading-relaxed ${run.status === 'failed' ? 'text-red-300' : 'text-gray-300'}`}
              data-testid="snippet-runner-reason">
              {describeSnippetReason(run.reason, run.message)}
            </p>
          {/if}
          {#if run.pending_capture}
            <p class="text-xs text-amber-300" data-testid="snippet-runner-pending">
              {run.pending_capture} was still being captured when the run ended, so it was not saved.
            </p>
          {/if}
          {#if run.unresolved_settings.length}
            <p class="text-xs text-amber-300" data-testid="snippet-runner-unrestored">
              Could not restore: {run.unresolved_settings.join(', ')}
            </p>
          {/if}
        {/if}

        {#if run.artifacts.length}
          <div>
            <h4 class="text-[11px] uppercase tracking-wide text-gray-500">Captured files</h4>
            <ul class="mt-1 space-y-1">
              {#each run.artifacts as artifact (artifact.name)}
                <li class="flex items-center gap-2">
                  <a href={snippetFileUrl(labId, run.id, artifact.name)} download={artifact.filename}
                    class="inline-flex items-center gap-1.5 text-xs text-blue-300 hover:text-white hover:underline"
                    data-testid="snippet-runner-artifact">
                    <Download class="h-3.5 w-3.5" aria-hidden="true" />{artifact.filename}
                  </a>
                  <span class="text-[11px] text-gray-500">{formatSize(artifact.size)}</span>
                </li>
              {/each}
            </ul>
          </div>
        {/if}

        {#if runPollError}
          <p role="alert" class="text-xs text-red-300">{runPollError}</p>
          <button type="button" class={buttonClass} on:click={retryRunPoll} data-testid="snippet-runner-poll-retry">Check again</button>
        {/if}
      </section>

      <footer class="flex shrink-0 flex-wrap items-center justify-end gap-2 border-t border-gray-800 px-4 py-3">
        {#if run.status === 'running'}
          <p class="mr-auto text-[11px] text-gray-500">The console is reserved for the snippet until the run ends.</p>
          {#if cancelError}
            <p role="alert" class="text-xs text-red-300">{cancelError}</p>
          {/if}
          <button type="button" class="inline-flex items-center gap-1.5 rounded-md border border-red-500/40 px-2 py-1 text-xs text-red-200 hover:bg-red-500/15 disabled:opacity-40"
            disabled={cancelling} on:click={cancelRun} data-testid="snippet-runner-cancel">
            <CircleStop class="h-3.5 w-3.5" aria-hidden="true" />{cancelling ? 'Cancelling…' : 'Cancel run'}
          </button>
        {:else}
          <button type="button" class={buttonClass} on:click={resetRun} data-testid="snippet-runner-again">
            <RefreshCw class="h-3.5 w-3.5" aria-hidden="true" />Run again
          </button>
          <button type="button" class={buttonClass} on:click={() => run && onViewRun(run.id)} data-testid="snippet-runner-view">
            <History class="h-3.5 w-3.5" aria-hidden="true" />View run
          </button>
          <button type="button" class={primaryButtonClass} on:click={requestClose} data-testid="snippet-runner-done">Done</button>
        {/if}
      </footer>
    {:else}
      <form class="flex min-h-0 flex-col overflow-hidden" on:submit|preventDefault={startRun}>
        <div class="min-h-0 space-y-4 overflow-y-auto px-4 py-3">
          {#if eligibilityLoading && !eligibility}
            <p role="status" class="text-xs text-gray-400">Checking what this console can run…</p>
          {:else if !eligibility}
            <p role="alert" class="text-xs text-red-300" data-testid="snippet-runner-error">{eligibilityError}</p>
            <button type="button" class={buttonClass} on:click={checkAgain} data-testid="snippet-runner-retry">Try again</button>
          {:else}
            {#if eligibilityError}
              <p role="alert" class="text-xs text-red-300" data-testid="snippet-runner-error">
                {eligibilityError}
                <button type="button" class="ml-2 underline hover:text-white" on:click={checkAgain}>Try again</button>
              </p>
            {/if}

            {#if readiness}
              <div role="status" aria-live="polite" data-testid="snippet-runner-status" data-tone={readiness.tone}
                class={`flex items-start gap-2 rounded-md border px-3 py-2 text-xs ${bannerClass[readiness.tone]}`}>
                <span class={`mt-1 h-2 w-2 shrink-0 rounded-full ${dotClass[readiness.tone]}`} aria-hidden="true"></span>
                <div class="min-w-0 flex-1">
                  <p class="text-gray-100">{readiness.text}</p>
                  <!-- An empty list's hint is out of date while its replacement is pending. -->
                  {#if readiness.hint && !(switching && readiness.tone === 'blocked')}
                    <p class="mt-0.5 text-gray-300">{readiness.hint}</p>
                  {/if}
                </div>
                {#if readiness.tone !== 'ready' && !readiness.polling}
                  <button type="button" class={buttonClass} on:click={checkAgain} data-testid="snippet-runner-check">Check again</button>
                {/if}
              </div>
            {/if}

            {#if snippetListOffered(eligibility)}
              <label class="flex flex-wrap items-center gap-x-2 text-xs text-gray-200">
                <input type="checkbox" class="accent-blue-500" checked={showAll} disabled={starting}
                  on:change={(event) => setShowAll(event.currentTarget.checked)}
                  aria-describedby="snippet-show-all-help" data-testid="snippet-show-all" />
                <span class="font-medium">Show all</span>
                <span id="snippet-show-all-help" class="text-[11px] text-gray-500" aria-live="polite">
                  {switching && !eligibilityError ? 'Updating the list…' : 'Include snippets outside this node’s template or image'}
                </span>
              </label>
            {/if}

            {#if readiness && readiness.tone !== 'blocked'}
              <div class="space-y-1">
                <label for="snippet-select" class="text-xs font-medium text-gray-200">Snippet</label>
                <select id="snippet-select" bind:this={snippetSelect} class={selectClass} value={selectedId}
                  disabled={switching}
                  on:change={(event) => selectSnippet(event.currentTarget.value)} data-testid="snippet-select">
                  <option value="" disabled>Select a snippet</option>
                  {#each eligibility.snippets as entry (entry.id)}
                    <option value={entry.id}>{snippetChoiceLabel(entry, eligibility.snippets)}</option>
                  {/each}
                </select>
                {#if snippet && isOutOfScope(snippet)}
                  <div role="status" class="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs"
                    data-testid="snippet-scope-warning">
                    <p class="font-medium text-amber-300">Outside this node’s normal applicability</p>
                    <ul class="mt-0.5 list-disc pl-4 text-gray-200">
                      {#each snippetScopeProblems(snippet) as problem (problem)}
                        <li>{problem}</li>
                      {/each}
                    </ul>
                    <p class="mt-0.5 text-gray-300">Check the preview first: this device may respond differently.</p>
                  </div>
                {/if}
                {#if snippet}
                  {#if snippet.description}
                    <p class="text-xs leading-relaxed text-gray-400">{snippet.description}</p>
                  {/if}
                  <p class="text-[11px] text-gray-500" data-testid="snippet-summary">
                    {snippet.captures.length ? `Captures ${snippet.captures.join(', ')}` : 'Captures nothing'}
                    · up to {snippet.limits.run_timeout}s
                    · {snippetOutputLimitLabel(snippet.limits.max_output_bytes)} per step
                  </p>
                {/if}
              </div>

              {#if snippet && snippet.variables.length}
                <fieldset class="space-y-3">
                  <legend class="text-xs font-semibold uppercase tracking-wide text-gray-400">Variables</legend>
                  {#each form.fields as field (field.variable.name)}
                    {@const name = field.variable.name}
                    {@const problem = form.errors[name] ?? null}
                    <div>
                      <label for={`snippet-variable-${name}`} class="block text-xs font-medium text-gray-200">
                        {name}{#if field.variable.required}<span class="text-red-300" aria-hidden="true"> *</span>{/if}
                        <span class="font-normal text-gray-500"> · {field.constraint}</span>
                      </label>
                      <input
                        id={`snippet-variable-${name}`}
                        type="text"
                        inputmode={field.variable.type === 'integer' ? 'numeric' : field.variable.type === 'float' ? 'decimal' : 'text'}
                        class={`${inputClass} mt-1 font-mono`}
                        value={field.value}
                        aria-invalid={problem !== null || serverField === name}
                        aria-describedby={`snippet-variable-${name}-help`}
                        spellcheck="false"
                        autocomplete="off"
                        data-testid={`snippet-variable-${name}`}
                        on:input={(event) => setVariableInput(name, event.currentTarget.value)}
                      />
                      <p id={`snippet-variable-${name}-help`} class={`mt-1 text-[11px] ${problem ? 'text-red-300' : 'text-gray-400'}`}
                        data-testid={`snippet-variable-${name}-help`}>
                        {#if problem}{problem}{:else}{field.variable.description ?? ''}{/if}
                      </p>
                    </div>
                  {/each}
                </fieldset>
              {/if}

              {#if snippet}
                <div class="space-y-2">
                  <div class="flex items-center gap-2">
                    <h3 class="text-xs font-semibold uppercase tracking-wide text-gray-400">Commands</h3>
                    {#if previewLoading}
                      <span role="status" class="text-[11px] text-gray-500">Resolving…</span>
                    {:else if previewStale}
                      <span class="text-[11px] text-amber-300">Values changed — updating</span>
                    {/if}
                  </div>
                  {#if previewError}
                    <p role="alert" class="text-xs text-red-300" data-testid="snippet-preview-error">{previewError}</p>
                    <button type="button" class={buttonClass} on:click={() => schedulePreview(0)} data-testid="snippet-preview-retry">Try again</button>
                  {:else if preview}
                    <ol class="space-y-1 rounded-md border border-gray-800 bg-gray-950/60 p-2" aria-label="Resolved commands" data-testid="snippet-preview-steps">
                      {#each preview.steps as step, index (index)}
                        <li class="flex items-start gap-2">
                          <span class="w-4 shrink-0 text-right text-[11px] text-gray-500">{index + 1}</span>
                          <code class="break-all font-mono text-[11px] text-gray-200">
                            {step.kind === 'command' ? step.command : `wait ${step.seconds}s`}
                          </code>
                          {#if step.capture}
                            <span class="mt-px rounded bg-gray-800 px-1 py-px text-[10px] text-gray-400">{step.capture}</span>
                          {/if}
                          {#if step.when_mode}
                            <span class="mt-px text-[10px] text-gray-500">only in {step.when_mode} mode</span>
                          {/if}
                        </li>
                      {/each}
                    </ol>
                    {#if preview.restore.length}
                      <p class="text-[11px] text-gray-400">
                        Then restores
                        {#each preview.restore as command, index (index)}{#if index}, {/if}<code class="font-mono text-gray-300">{command}</code>{/each}.
                      </p>
                    {/if}
                  {/if}
                </div>
              {/if}
            {/if}
          {/if}
        </div>

        <footer class="shrink-0 border-t border-gray-800 px-4 py-3">
          {#if startError}
            <p role="alert" class="mb-2 text-xs text-red-300" data-testid="snippet-runner-alert">{startError}</p>
          {/if}
          <div class="flex justify-end gap-2">
            {#if readiness && readiness.tone !== 'blocked'}
              <button type="button" class={buttonClass} on:click={requestClose} disabled={starting}>Cancel</button>
              <button type="submit" class={primaryButtonClass} disabled={!canRun || starting} data-testid="snippet-runner-start">
                {starting ? 'Starting…' : 'Run snippet'}
              </button>
            {:else}
              <button type="button" class={primaryButtonClass} on:click={requestClose} data-testid="snippet-runner-dismiss">Close</button>
            {/if}
          </div>
        </footer>
      </form>
    {/if}
  </div>
</dialog>
