<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Guided tasks of the open lab (#564), beside the assistant's conversation.

  Each step shows what the server last found on the devices: its status chip
  is an icon and words, never colour alone. "Check my work" asks the server to
  run the step's read-only checks and shows why it answered as it did (the
  device output it matched, collapsed). Nothing on this page can set a status.

  Hints come in three levels. An authored hint is shown as written; where the
  author wrote none, the panel offers to ask the assistant, which answers in
  the conversation and still changes no status. The full solution asks first.

  A practice fault (#564) is listed as a task of its own while it is on the
  device: its one step is checked the same way, and it has no hints. The
  faults themselves (reveal, restore) are listed below the tasks.
-->
<script lang="ts">
  import { onDestroy, onMount, tick } from 'svelte';
  import { CircleCheck, CircleHelp, CircleX, Lightbulb, LoaderCircle, Pencil, TriangleAlert } from 'lucide-svelte';
  import LabFaults from './LabFaults.svelte';
  import LabTasksEditor from './LabTasksEditor.svelte';
  import {
    HINT_LABELS,
    HINT_LEVELS,
    STATUS_TEXT,
    checkBlockedReason,
    checkStep,
    describeReason,
    isFaultTask,
    loadProgress,
    loadTasks,
    requestHint,
    resetProgress,
    stepProgress,
    stepStatus,
    taskCounts,
    type CheckResult,
    type HintLevel,
    type ListedTask,
    type Progress,
    type StepStatus,
    type Task,
    type TasksData
  } from '$lib/services/labTasks';

  /** Lab the tasks belong to. */
  export let labId: string;
  /** The lab's nodes, for the editor's node choice. */
  export let nodes: { id: number; name: string }[] = [];
  /** The lab's revision as the canvas holds it: a change reloads the list. */
  export let labRevision: number | null = null;
  /** The assistant's console tools are on (the server refuses a check otherwise). */
  export let consoleEnabled = false;
  /** Starts an assistant turn asking for a hint; the conversation shows the answer. */
  export let onAskHint: (request: { task_id: number; step_id: number; level: HintLevel; confirm: boolean }) => void = () => {};
  /** Tells the parent whether the lab has tasks, or may have them edited, so it can show or hide the tab. */
  export let onAvailable: (available: boolean) => void = () => {};
  /** Tells the parent whether the user may write the lab's tasks (the server's ``editable``). */
  export let onEditable: (editable: boolean) => void = () => {};
  /** Changes when something outside the panel added a task (a practice fault was typed): the lists are read again. */
  export let reloadKey = 0;

  const buttonClass =
    'inline-flex items-center gap-1 rounded-md border border-gray-700 px-2 py-1 text-[11px] text-gray-300 hover:border-blue-500 hover:text-white focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400 disabled:cursor-not-allowed disabled:opacity-40';

  let data: TasksData | null = null;
  let progress: Progress | null = null;
  let loadError = '';
  let loading = true;
  let editing = false;
  let editorData: TasksData | null = null;
  let editorError = '';
  let destroyed = false;
  let loadedRevision: number | null | undefined;
  // Per step, keyed `task:step`: a check running, its last result and error, and the hints shown.
  let checking: Record<string, boolean> = {};
  let results: Record<string, CheckResult> = {};
  let stepErrors: Record<string, string> = {};
  let shownHints: Partial<Record<string, Partial<Record<HintLevel, string>>>> = {};
  let confirmingSolution: Record<string, boolean> = {};
  let hintErrors: Record<string, string> = {};
  let resetting = false;
  let editButton: HTMLButtonElement | undefined;
  let faultCount = 0;

  // The student's list: authored tasks, then the practice faults' (#564).
  $: tasks = (data?.tasks ?? []) as ListedTask[];
  $: onAvailable(tasks.length > 0 || !!data?.editable || faultCount > 0);
  $: onEditable(!!data?.editable);
  $: if (labRevision !== loadedRevision && !loading) void load();
  let loadedKey = reloadKey;
  $: if (reloadKey !== loadedKey && !loading) {
    loadedKey = reloadKey;
    void load();
  }

  const key = (taskId: number | string, stepId: number) => `${taskId}:${stepId}`;
  const nodeName = (id: number) => nodes.find((node) => node.id === id)?.name || `node ${id}`;
  const messageOf = (failure: unknown, fallback: string) =>
    failure instanceof Error && failure.message ? failure.message : fallback;

  async function load() {
    loadedRevision = labRevision;
    loading = true;
    try {
      const [list, mine] = await Promise.all([loadTasks(labId), loadProgress(labId)]);
      if (destroyed) return;
      data = list;
      progress = mine;
      // A verdict shown from an earlier check may belong to checks that have changed since.
      results = {};
      loadError = '';
    } catch (failure) {
      if (!destroyed) loadError = messageOf(failure, 'Could not load the tasks.');
    } finally {
      if (!destroyed) loading = false;
    }
  }

  async function refreshProgress() {
    try {
      progress = await loadProgress(labId);
    } catch {
      // The result of the check is already on screen.
    }
  }

  function chipIcon(status: StepStatus) {
    return status === 'done' ? CircleCheck : status === 'not_done' ? CircleX : status === 'error' ? TriangleAlert : CircleHelp;
  }

  function chipClass(status: StepStatus): string {
    const tone = {
      done: 'border-emerald-500/50 text-emerald-200',
      not_done: 'border-red-500/50 text-red-200',
      error: 'border-amber-500/50 text-amber-200',
      not_checked: 'border-gray-700 text-gray-300'
    }[status];
    return `inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-medium ${tone}`;
  }

  function chipText(status: StepStatus, taskId: number | string, stepId: number): string {
    const reason = stepProgress(progress, taskId, stepId)?.reason;
    return status === 'error' && reason ? `${STATUS_TEXT.error}: ${describeReason(reason)}` : STATUS_TEXT[status];
  }

  function blocked(step: Task['steps'][number]): string {
    return checkBlockedReason({ consoleEnabled, assistantEnabled: true, hasChecks: step.checks.length > 0 });
  }

  async function check(task: ListedTask, step: Task['steps'][number]) {
    const id = key(task.id, step.id);
    if (checking[id] || blocked(step)) return;
    checking = { ...checking, [id]: true };
    stepErrors = { ...stepErrors, [id]: '' };
    try {
      const result = await checkStep(labId, task.id, step.id);
      if (destroyed) return;
      results = { ...results, [id]: result };
      await refreshProgress();
    } catch (failure) {
      if (!destroyed) {
        const reason = (failure as { reason?: string }).reason;
        stepErrors = {
          ...stepErrors,
          [id]: reason === 'console_disabled' ? describeReason(reason) : messageOf(failure, 'The check could not run.')
        };
      }
    } finally {
      if (!destroyed) checking = { ...checking, [id]: false };
    }
  }

  async function hint(task: ListedTask, step: Task['steps'][number], level: HintLevel, confirmed = false) {
    // A practice fault's task has no hints (and no buttons for them).
    if (typeof task.id !== 'number') return;
    const taskId = task.id;
    const id = key(taskId, step.id);
    hintErrors = { ...hintErrors, [id]: '' };
    if (!step.hints_available?.[level]) {
      // No authored hint at this level: the assistant may be asked, in the conversation.
      if (level === 'solution' && !confirmed) {
        confirmingSolution = { ...confirmingSolution, [id]: true };
        return;
      }
      confirmingSolution = { ...confirmingSolution, [id]: false };
      onAskHint({ task_id: taskId, step_id: step.id, level, confirm: confirmed });
      return;
    }
    if (level === 'solution' && !confirmed) {
      confirmingSolution = { ...confirmingSolution, [id]: true };
      return;
    }
    confirmingSolution = { ...confirmingSolution, [id]: false };
    try {
      const served = await requestHint(labId, taskId, step.id, level, confirmed);
      if (destroyed) return;
      shownHints = { ...shownHints, [id]: { ...(shownHints[id] ?? {}), [level]: served.text } };
      await refreshProgress();
    } catch (failure) {
      if (!destroyed) hintErrors = { ...hintErrors, [id]: messageOf(failure, 'Could not load the hint.') };
    }
  }

  async function startOver() {
    resetting = true;
    try {
      progress = await resetProgress(labId);
      results = {};
      shownHints = {};
    } catch (failure) {
      if (!destroyed) loadError = messageOf(failure, 'Could not clear your progress.');
    } finally {
      if (!destroyed) resetting = false;
    }
  }

  async function edit() {
    editorError = '';
    try {
      editorData = await loadTasks(labId, true);
      editing = true;
    } catch (failure) {
      editorError = messageOf(failure, 'Could not open the editor.');
    }
  }

  async function cancelEdit() {
    editing = false;
    editorData = null;
    await tick();
    editButton?.focus();
  }

  async function saved() {
    editing = false;
    editorData = null;
    await load();
    await tick();
    editButton?.focus();
  }

  onMount(() => {
    loadedRevision = labRevision;
    void load();
  });

  onDestroy(() => {
    destroyed = true;
  });
</script>

<section aria-labelledby="lab-tasks-heading" class="min-h-0 flex-1 space-y-3 overflow-y-auto px-3 py-3 text-xs" data-testid="lab-tasks">
  <div class="flex items-center justify-between gap-2">
    <h3 id="lab-tasks-heading" class="text-xs font-semibold text-gray-100">Tasks</h3>
    <div class="flex gap-2">
      {#if tasks.length}
        <button type="button" class={buttonClass} on:click={startOver} disabled={resetting} data-testid="tasks-reset">Clear my progress</button>
      {/if}
      {#if data?.editable && !editing}
        <button type="button" bind:this={editButton} class={buttonClass} on:click={edit} data-testid="tasks-edit">
          <Pencil class="h-3 w-3" aria-hidden="true" />Edit tasks
        </button>
      {/if}
    </div>
  </div>

  {#if editorError}
    <p role="alert" class="text-red-300" data-testid="tasks-editor-error">{editorError}</p>
  {/if}

  {#if editing && editorData}
    <!-- A reload hands the form a new list: it is built again, not kept as it was. -->
    {#key editorData}
      <LabTasksEditor
        {labId}
        {nodes}
        initial={editorData}
        onSaved={saved}
        onCancel={cancelEdit}
        onReload={edit}
      />
    {/key}
  {:else if loading && !data}
    <p role="status" class="flex items-center gap-2 text-gray-400"><LoaderCircle class="h-3.5 w-3.5 animate-spin" aria-hidden="true" />Loading the tasks…</p>
  {:else if loadError}
    <p role="alert" class="text-red-300" data-testid="tasks-error">{loadError}</p>
    <button type="button" class={buttonClass} on:click={load}>Try again</button>
  {:else if !tasks.length}
    <p class="text-gray-400" data-testid="tasks-empty">This lab has no tasks yet. Use “Edit tasks” to write some, or ask the assistant in Review mode to draft them.</p>
  {:else}
    {#if !consoleEnabled}
      <p role="note" class="rounded-md border border-amber-500/40 bg-amber-500/10 px-2 py-1.5 text-amber-100" data-testid="tasks-console-off">
        Console access for the assistant is turned off, so “Check my work” is unavailable.
      </p>
    {/if}
    {#each tasks as task (task.id)}
      {@const counts = taskCounts(task, progress)}
      <article class="space-y-2 rounded-md border border-gray-800 bg-gray-950/50 px-2.5 py-2" data-testid="task" data-task-id={task.id}>
        <header>
          {#if isFaultTask(task)}
            <p class="mb-0.5 inline-flex items-center gap-1 rounded-full border border-amber-500/50 px-2 py-0.5 text-[10px] font-medium text-amber-200" data-testid="task-fault-badge">
              <TriangleAlert class="h-3 w-3" aria-hidden="true" />Practice fault
            </p>
          {/if}
          <h4 class="break-words font-semibold text-gray-100">{task.title}</h4>
          <p class="text-[10px] text-gray-400" data-testid="task-counts">{counts.done} of {counts.total} steps done</p>
          {#if task.body}<p class="mt-1 whitespace-pre-wrap break-words text-gray-300">{task.body}</p>{/if}
        </header>
        <ol class="space-y-2">
          {#each task.steps as step, index (step.id)}
            {@const id = key(task.id, step.id)}
            {@const status = stepStatus(progress, task.id, step.id)}
            {@const why = blocked(step)}
            {@const result = results[id]}
            {@const evidence = result?.evidence ?? stepProgress(progress, task.id, step.id)?.evidence ?? []}
            <li class="space-y-1.5 border-t border-gray-800 pt-2 first:border-t-0 first:pt-0" data-testid="task-step" data-status={status}>
              <div class="flex items-start justify-between gap-2">
                <p class="min-w-0 break-words text-gray-100"><span class="text-gray-400">{index + 1}.</span> {step.text}</p>
                <span class={chipClass(status)} data-testid="step-status">
                  <svelte:component this={chipIcon(status)} class="h-3 w-3" aria-hidden="true" />{chipText(status, task.id, step.id)}
                </span>
              </div>
              <div class="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  class={buttonClass}
                  disabled={!!why || checking[id]}
                  title={why || 'Run this step’s read-only checks on the lab’s consoles'}
                  aria-describedby={why ? `why-${id}` : undefined}
                  on:click={() => check(task, step)}
                  data-testid="step-check"
                >
                  {#if checking[id]}<LoaderCircle class="h-3 w-3 animate-spin" aria-hidden="true" />Checking…{:else}Check my work{/if}
                </button>
                {#if !isFaultTask(task)}
                <span class="inline-flex items-center gap-1" role="group" aria-label="Hints">
                  <Lightbulb class="h-3 w-3 text-gray-400" aria-hidden="true" />
                  {#each HINT_LEVELS as level (level)}
                    <button
                      type="button"
                      class={buttonClass}
                      title={step.hints_available?.[level] ? `Show the ${level} hint` : `Ask the assistant for a ${level} hint`}
                      on:click={() => hint(task, step, level)}
                      data-testid={`step-hint-${level}`}
                    >{HINT_LABELS[level]}</button>
                  {/each}
                </span>
                {/if}
              </div>
              {#if why}<p id={`why-${id}`} class="text-[10px] text-gray-400" data-testid="step-check-blocked">{why}</p>{/if}
              {#if stepErrors[id]}<p role="alert" class="text-red-300" data-testid="step-error">{stepErrors[id]}</p>{/if}
              {#if confirmingSolution[id]}
                <div role="group" aria-label="Confirm the solution" class="rounded-md border border-amber-500/40 bg-amber-500/10 p-2" data-testid="solution-confirm">
                  <p class="text-amber-100">Show the full solution?</p>
                  <div class="mt-1.5 flex gap-2">
                    <button type="button" class={buttonClass} on:click={() => (confirmingSolution = { ...confirmingSolution, [id]: false })}>No</button>
                    <button type="button" class={buttonClass} on:click={() => hint(task, step, 'solution', true)} data-testid="solution-confirm-yes">Show the solution</button>
                  </div>
                </div>
              {/if}
              {#if hintErrors[id]}<p role="alert" class="text-red-300">{hintErrors[id]}</p>{/if}
              {#each HINT_LEVELS as level (level)}
                {#if shownHints[id]?.[level]}
                  <p class="whitespace-pre-wrap break-words rounded-md bg-gray-800 px-2 py-1.5 text-gray-100" data-testid="step-hint-text" data-level={level}>
                    <span class="font-medium text-gray-300">{HINT_LABELS[level]}:</span> {shownHints[id]?.[level]}
                  </p>
                {/if}
              {/each}
              {#if evidence.length}
                <details class="text-[10px] text-gray-300" data-testid="step-evidence">
                  <summary class="cursor-pointer text-gray-400 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400">Why: what the devices showed</summary>
                  <ul class="mt-1 space-y-1.5">
                    {#each evidence as entry, position (position)}
                      <li>
                        <p class="break-words">
                          <span class="font-mono">{entry.command}</span> on {nodeName(entry.node_id)}{#if entry.reason}: could not run ({describeReason(entry.reason)}){:else if entry.matched.length}: {entry.matched.map((hit) => (hit ? 'matched' : 'no match')).join(', ')}{/if}
                        </p>
                        {#if entry.excerpt}
                          <!-- A scrollable region must be focusable so keyboard users can scroll it. -->
                          <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
                          <pre tabindex="0" class="mt-0.5 max-h-32 overflow-auto whitespace-pre-wrap break-words rounded border border-gray-800 bg-gray-950 p-1.5 font-mono text-[10px] focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400" data-testid="step-evidence-text">{entry.excerpt}</pre>
                        {/if}
                      </li>
                    {/each}
                  </ul>
                </details>
              {/if}
            </li>
          {/each}
        </ol>
      </article>
    {/each}
  {/if}
  {#if !editing}
    <LabFaults {labId} {labRevision} {reloadKey} onCount={(count) => (faultCount = count)} onChanged={load} />
  {/if}
</section>
