<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  The task editor (#564), a form with no JSON: title, instructions, steps,
  checks (node, read-only command, patterns that must or must not appear,
  all or any) and hints. Saving sends the whole list with the revision it was
  loaded at; "the lab changed" (412) asks for a reload rather than overwriting
  somebody else's change. The server checks every command again: only
  read-only commands can be saved.
-->
<script lang="ts">
  import { onMount, tick } from 'svelte';
  import { Plus, Trash2 } from 'lucide-svelte';
  import { ApiError } from '$lib/api';
  import {
    HINT_LABELS,
    HINT_LEVELS,
    MAX_CHECKS,
    MAX_EXPECT,
    MAX_STEPS,
    MAX_TASKS,
    blankCheck,
    blankStep,
    blankTask,
    cloneTasks,
    describePath,
    draftProblems,
    saveTasks,
    tidyTasks,
    type Task,
    type TasksData
  } from '$lib/services/labTasks';

  export let labId: string;
  export let nodes: { id: number; name: string }[] = [];
  /** The list as loaded for editing (hints included) and the revision it was read at. */
  export let initial: TasksData;
  export let onSaved: () => void = () => {};
  export let onCancel: () => void = () => {};
  /** The lab changed since this form was opened: load it again. */
  export let onReload: () => void = () => {};

  const buttonClass =
    'inline-flex items-center gap-1 rounded-md border border-gray-700 px-2 py-1 text-[11px] text-gray-300 hover:border-blue-500 hover:text-white focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400 disabled:cursor-not-allowed disabled:opacity-40';
  const primaryClass =
    'rounded-md bg-[rgb(var(--blue-700-rgb))] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[rgb(30_64_175)] focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400 disabled:cursor-not-allowed disabled:opacity-40';
  const fieldClass =
    'w-full rounded-md border border-gray-700 bg-gray-950 px-2 py-1 text-[11px] text-gray-100 outline-none focus:border-blue-500';

  let tasks: Task[] = cloneTasks(initial.tasks);
  let revision = initial.revision;
  let saving = false;
  let stale = false;
  let serverError = '';
  let problems: { path: string; message: string }[] = [];
  let alertElement: HTMLElement | undefined;
  let formElement: HTMLFormElement | undefined;

  // A form opened or reloaded starts at its first field.
  onMount(() => formElement?.querySelector<HTMLInputElement>('[data-testid="editor-task-title"]')?.focus());
  let summary = '';

  /** Move the user to the alert that just appeared: it can be above the part of the form on screen. */
  async function showAlert() {
    await tick();
    alertElement?.focus();
    alertElement?.scrollIntoView?.({ block: 'center' });
  }

  $: nodeIds = nodes.map((node) => node.id);

  function touch() {
    tasks = tasks;
  }

  function addTask() {
    tasks = [...tasks, blankTask(tasks)];
  }

  function removeTask(index: number) {
    tasks = tasks.filter((_, position) => position !== index);
  }

  function addStep(task: Task) {
    task.steps = [...task.steps, blankStep(tasks, task)];
    touch();
  }

  function removeStep(task: Task, index: number) {
    task.steps = task.steps.filter((_, position) => position !== index);
    touch();
  }

  function addCheck(step: Task['steps'][number]) {
    step.checks = [...step.checks, blankCheck(nodes[0]?.id ?? 0)];
    touch();
  }

  function removeCheck(step: Task['steps'][number], index: number) {
    step.checks = step.checks.filter((_, position) => position !== index);
    touch();
  }

  function addExpect(check: Task['steps'][number]['checks'][number]) {
    check.expect = [...check.expect, { pattern: '', present: true }];
    touch();
  }

  function removeExpect(check: Task['steps'][number]['checks'][number], index: number) {
    check.expect = check.expect.filter((_, position) => position !== index);
    touch();
  }

  function setHint(step: Task['steps'][number], level: (typeof HINT_LEVELS)[number], value: string) {
    step.hints = { ...(step.hints ?? {}), [level]: value };
    touch();
  }

  async function save() {
    serverError = '';
    summary = '';
    stale = false;
    const tidy = tidyTasks(tasks);
    problems = draftProblems(tidy, nodeIds);
    if (problems.length) {
      summary = `Not saved: ${problems.length} ${problems.length === 1 ? 'problem' : 'problems'} to fix, listed at the top of the form.`;
      void showAlert();
      return;
    }
    saving = true;
    try {
      await saveTasks(labId, tidy, revision);
      onSaved();
    } catch (failure) {
      if (failure instanceof ApiError && failure.statusCode === 412) {
        stale = true;
        summary = 'Not saved: the lab changed. Reload to see the current tasks.';
      } else {
        const where = describePath(failure instanceof ApiError ? failure.path : '');
        const message = failure instanceof Error && failure.message ? failure.message : 'The tasks could not be saved.';
        serverError = where ? `${where}: ${message}` : message;
        summary = `Not saved: ${serverError}`;
      }
      void showAlert();
    } finally {
      saving = false;
    }
  }
</script>

<form bind:this={formElement} class="space-y-3" on:submit|preventDefault={save} aria-label="Edit tasks" data-testid="tasks-editor">
  {#if initial.unsupported}
    <p role="note" class="text-[11px] text-gray-400" data-testid="tasks-editor-unsupported">
      {initial.unsupported} task {initial.unsupported === 1 ? 'entry' : 'entries'} from another format {initial.unsupported === 1 ? 'is' : 'are'} kept but not shown.
    </p>
  {/if}
  {#if stale}
    <div role="alert" tabindex="-1" bind:this={alertElement} class="rounded-md border border-amber-500/40 bg-amber-500/10 px-2 py-1.5 text-amber-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-400" data-testid="tasks-editor-stale">
      The lab changed since you opened this form, so nothing was saved. Reload to see the current tasks.
      <button type="button" class={`${buttonClass} ml-2`} on:click={onReload} data-testid="tasks-editor-reload">Reload</button>
    </div>
  {/if}
  {#if problems.length}
    <div role="alert" tabindex="-1" bind:this={alertElement} class="rounded-md border border-red-500/40 bg-red-500/10 px-2 py-1.5 text-red-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-400" data-testid="tasks-editor-problems">
      <p class="font-medium">Fix these before saving:</p>
      <ul class="list-disc pl-4">
        {#each problems as problem (problem.path + problem.message)}<li>{problem.message}</li>{/each}
      </ul>
    </div>
  {/if}
  {#if serverError}<p role="alert" tabindex="-1" bind:this={alertElement} class="text-red-300 focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-400" data-testid="tasks-editor-server-error">{serverError}</p>{/if}

  {#each tasks as task, ti (task.id)}
    <fieldset class="space-y-2 rounded-md border border-gray-800 px-2.5 py-2" data-testid="editor-task">
      <legend class="px-1 text-[11px] font-medium text-gray-300">Task {ti + 1}</legend>
      <label class="block text-[11px] text-gray-300">Title
        <input class={fieldClass} bind:value={task.title} maxlength="200" data-testid="editor-task-title" />
      </label>
      <label class="block text-[11px] text-gray-300">Instructions (plain text)
        <textarea class={fieldClass} rows="2" bind:value={task.body} maxlength="4000"></textarea>
      </label>
      {#each task.steps as step, si (step.id)}
        <fieldset class="space-y-2 rounded-md border border-gray-800 bg-gray-950/50 px-2 py-2" data-testid="editor-step">
          <legend class="px-1 text-[11px] text-gray-300">Step {si + 1}</legend>
          <label class="block text-[11px] text-gray-300">What the student does
            <textarea class={fieldClass} rows="2" bind:value={step.text} maxlength="1000" data-testid="editor-step-text"></textarea>
          </label>
          {#each step.checks as check, ci (ci)}
            <fieldset class="space-y-1.5 rounded-md border border-gray-800 px-2 py-1.5" data-testid="editor-check">
              <legend class="px-1 text-[11px] text-gray-300">Check {ci + 1}</legend>
              <div class="grid grid-cols-2 gap-2">
                <label class="block text-[11px] text-gray-300">Node
                  <select class={fieldClass} bind:value={check.node_id} data-testid="editor-check-node">
                    {#each nodes as node (node.id)}<option value={node.id}>{node.name || `Node ${node.id}`}</option>{/each}
                  </select>
                </label>
                <label class="block text-[11px] text-gray-300">Passes when
                  <select class={fieldClass} bind:value={check.match}>
                    <option value="all">all patterns agree</option>
                    <option value="any">any pattern agrees</option>
                  </select>
                </label>
              </div>
              <label class="block text-[11px] text-gray-300">Read-only command
                <input class={`${fieldClass} font-mono`} bind:value={check.command} maxlength="200" placeholder="show ip ospf neighbor" data-testid="editor-check-command" />
              </label>
              {#each check.expect as expect, ei (ei)}
                <div class="flex items-end gap-1.5" data-testid="editor-expect">
                  <label class="block min-w-0 flex-1 text-[11px] text-gray-300">Pattern (regular expression)
                    <input class={`${fieldClass} font-mono`} bind:value={expect.pattern} maxlength="300" data-testid="editor-expect-pattern" />
                  </label>
                  <label class="block text-[11px] text-gray-300">
                    <span class="sr-only">Pattern must</span>
                    <select class={fieldClass} bind:value={expect.present} aria-label="Pattern must appear or must not appear">
                      <option value={true}>must appear</option>
                      <option value={false}>must not appear</option>
                    </select>
                  </label>
                  <button type="button" class={buttonClass} aria-label={`Remove pattern ${ei + 1}`} on:click={() => removeExpect(check, ei)} disabled={check.expect.length <= 1}>
                    <Trash2 class="h-3 w-3" aria-hidden="true" />
                  </button>
                </div>
              {/each}
              <div class="flex gap-2">
                <button type="button" class={buttonClass} on:click={() => addExpect(check)} disabled={check.expect.length >= MAX_EXPECT}>
                  <Plus class="h-3 w-3" aria-hidden="true" />Add a pattern
                </button>
                <button type="button" class={buttonClass} on:click={() => removeCheck(step, ci)}>
                  <Trash2 class="h-3 w-3" aria-hidden="true" />Remove this check
                </button>
              </div>
            </fieldset>
          {/each}
          <button type="button" class={buttonClass} on:click={() => addCheck(step)} disabled={step.checks.length >= MAX_CHECKS || !nodes.length} data-testid="editor-add-check">
            <Plus class="h-3 w-3" aria-hidden="true" />Add a check
          </button>
          {#each HINT_LEVELS as level (level)}
            <label class="block text-[11px] text-gray-300">{HINT_LABELS[level]} hint (optional)
              <textarea class={fieldClass} rows="2" value={step.hints?.[level] ?? ''} maxlength={level === 'solution' ? 4000 : 1000}
                on:input={(event) => setHint(step, level, event.currentTarget.value)}></textarea>
            </label>
          {/each}
          <button type="button" class={buttonClass} on:click={() => removeStep(task, si)} disabled={task.steps.length <= 1}>
            <Trash2 class="h-3 w-3" aria-hidden="true" />Remove this step
          </button>
        </fieldset>
      {/each}
      <div class="flex gap-2">
        <button type="button" class={buttonClass} on:click={() => addStep(task)} disabled={task.steps.length >= MAX_STEPS} data-testid="editor-add-step">
          <Plus class="h-3 w-3" aria-hidden="true" />Add a step
        </button>
        <button type="button" class={buttonClass} on:click={() => removeTask(ti)}>
          <Trash2 class="h-3 w-3" aria-hidden="true" />Remove this task
        </button>
      </div>
    </fieldset>
  {/each}

  {#if summary}<p role="status" class="text-[11px] text-red-300" data-testid="editor-save-summary">{summary}</p>{/if}
  <div class="flex flex-wrap justify-between gap-2">
    <button type="button" class={buttonClass} on:click={addTask} disabled={tasks.length >= MAX_TASKS} data-testid="editor-add-task">
      <Plus class="h-3 w-3" aria-hidden="true" />Add a task
    </button>
    <span class="flex gap-2">
      <button type="button" class={buttonClass} on:click={onCancel} disabled={saving}>Cancel</button>
      <button type="submit" class={primaryClass} disabled={saving} data-testid="editor-save">{saving ? 'Saving…' : 'Save tasks'}</button>
    </span>
  </div>
</form>
