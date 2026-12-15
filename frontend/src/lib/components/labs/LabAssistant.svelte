<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Lab assistant (#438). A panel beside the canvas that turns a request into a
  reviewed lab:

  1. it says where the request will go and what is left of today's usage
     before anything is sent;
  2. it follows one model turn over the server's event stream (reconnecting
     by itself, with a bounded poll as the fallback) and can cancel it;
  3. a design the server validated becomes a plan: the exact target and
     effects, a keyboard-readable text diff and a ghost topology on the canvas;
  4. only an explicit confirmation applies the stored plan — by id, never by
     content — and nothing is sent to the model for that.

  The panel never builds a URL for the model: the server names the endpoint.
-->
<script lang="ts">
  import { onDestroy, onMount, tick } from 'svelte';
  import {
    CircleStop, Eye, LoaderCircle, LocateFixed, Paperclip, RefreshCw, Trash2, TriangleAlert, X
  } from 'lucide-svelte';
  import AssistantActivity from './AssistantActivity.svelte';
  import AutonomyBanner from './AutonomyBanner.svelte';
  import AutonomyDialog from './AutonomyDialog.svelte';
  import AutonomySummaryPanel from './AutonomySummaryPanel.svelte';
  import LabTasks from './LabTasks.svelte';
  import {
    applyAssistantPlan,
    attachmentContext,
    DRAFT_SNIPPET_TEXT,
    DRAFT_TASKS_TEXT,
    cancelAssistantTurn,
    createAutonomyGrant,
    loadAutonomyGrant,
    loadAutonomySummary,
    refreshAutonomySummary,
    requestNodeRestore,
    stopAutonomy,
    describeApplyError,
    describeBlockedReason,
    describeDesignErrors,
    describePlanEffects,
    planLabName,
    planOutlivedRevision,
    planTargetPath,
    describeTurnFailure,
    describeUsage,
    discardAssistantPlan,
    formatCountdown,
    isReviewPlan,
    isTerminalPlanStatus,
    loadAssistantConversation,
    loadAssistantPlan,
    loadAssistantTurn,
    loadLabAssistantStatus,
    noticeFromEvent,
    isAutonomyHaltReason,
    planIsApplicable,
    planSecondsLeft,
    readEnterToSendPreference,
    readStoredConversation,
    refreshAssistantPlan,
    replyText,
    NO_REQUEST_REASON,
    REPLY_NOTICE_REASONS,
    TOOLS_UNSUPPORTED_REASON,
    TOOLS_UNAVAILABLE_REASON,
    startAssistantTurn,
    stepFromEvent,
    storeConversation,
    storeEnterToSendPreference,
    subscribeAssistantTurn,
    upsertStep,
    usableMode,
    MODE_HINTS,
    MODE_LABELS,
    READ_ONLY_HINT,
    type AssistantAutonomyStatus,
    type AutonomyGrant,
    type AutonomySummary,
    type AssistantConsoleRestorePlan,
    type AssistantAnyApplyResult,
    type AssistantAnyPlan,
    type AssistantAttachment,
    type AssistantRequest,
    type AssistantTurnContext,
    type AssistantApplyResult,
    type AssistantConversation,
    type AssistantMessage,
    type AssistantMode,
    type AssistantNotice,
    type AssistantOpenConsoleEvent,
    type AssistantPlan,
    type AssistantProgress,
    type AssistantStatus,
    type AssistantStep,
    type AssistantTurn,
    type AssistantTurnEvent,
    type AssistantUsage
  } from '$lib/services/labAssistant';
  import type { HintLevel } from '$lib/services/labTasks';

  /** Route path of the open lab, or null for the labs index. */
  export let labId: string | null = null;
  export let labName: string = '';
  /** The open lab's nodes, for the task editor's node choice. */
  export let labNodes: { id: number; name: string }[] = [];
  /** Lab identity and running nodes from the page's current snapshot. */
  export let labRecordId: string | null = null;
  export let consoleNodeIds: number[] = [];
  export let onOpenConsole: (nodeId: number, mode: AssistantOpenConsoleEvent['console']) => void = () => {};
  export let onClose: () => void = () => {};
  /**
   * Revision of the open lab as the canvas currently holds it. A layout plan
   * was reviewed at one revision; when the lab moves on, the preview is stale.
   */
  export let labRevision: number | null = null;
  /** The plan on review (null once discarded or applied), for the canvas overlay. */
  export let onPlan: (plan: AssistantPlan | null) => void = () => {};
  /** The user finished reviewing the outcome of an apply. */
  export let onApplied: (result: AssistantAnyApplyResult) => void = () => {};
  /** The user asked the canvas to bring the proposed topology into view. */
  export let onShowPlan: () => void = () => {};
  /**
   * "Ask about this output" and "Summarize this recording" (#564) open the panel with a prefilled draft and an
   * attachment chip. A new ``id`` is a new ask; the same one is not applied twice.
   */
  export let request: AssistantRequest | null = null;
  /** Called once the panel has taken a request, so the page can forget it: a remount must not bring it back. */
  export let onRequestTaken: () => void = () => {};

  // The event stream is the normal path; a refused or unreachable stream falls
  // back to reading the conversation a bounded number of times.
  const RESTORE_POLL_MS = 1000;
  const RESTORE_POLL_LIMIT = 8;
  const EXPIRY_TICK_MS = 1000;
  // The banner counts down locally; the grant is re-read this often so the server stays the clock.
  const GRANT_SYNC_MS = 15000;
  const DEFAULT_AUTONOMY_CAPS: AssistantAutonomyStatus = { enabled: true, max_minutes: 30, max_plans: 20, max_config_lines: 200, console_config: false };

  const buttonClass =
    'inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-2 py-1 text-xs text-gray-300 hover:border-blue-500 hover:text-white disabled:cursor-not-allowed disabled:opacity-40';
  const primaryButtonClass =
    'rounded-md bg-[var(--primary-action)] px-3 py-1.5 text-xs font-medium text-white transition hover:bg-[var(--primary-action-hover)] disabled:cursor-not-allowed disabled:opacity-40';

  let sectionElement: HTMLElement;
  let logElement: HTMLElement;
  let planElement: HTMLElement;
  let confirmButton: HTMLButtonElement;
  let inputElement: HTMLTextAreaElement;
  let destroyed = false;

  let status: AssistantStatus | null = null;
  let statusError = '';
  let usage: AssistantUsage | null = null;
  let conversation: AssistantConversation | null = null;
  let messages: AssistantMessage[] = [];
  let plan: AssistantPlan | null = null;
  let turn: AssistantTurn | null = null;
  let progress: AssistantProgress | null = null;
  let draft = '';
  let enterToSend = readEnterToSendPreference(browserLocalStorage());
  // What the next request is about (a console screen or a recording): the server reads it, the chip only names it.
  let attachment: AssistantAttachment | null = null;
  let appliedRequestId = 0;
  // Set once a request with an attachment was sent: the follow-up actions it offers under the answer.
  let askedAbout = false;
  // A follow-up action was just sent: the other one stays available on its answer.
  let keepFollowUps = false;
  let sending = false;
  let cancelling = false;
  let error = '';
  let confirming = false;
  let applying = false;
  let applyError = '';
  let applied: AssistantApplyResult | null = null;
  let refreshing = false;
  let now = Date.now();
  // What the tool-using assistant did this turn, and what it wants the user to know.
  let steps: AssistantStep[] = [];
  let notices: AssistantNotice[] = [];
  // This turn fell back to answering without tools: read the status when it ends, to show the banner (#624).
  let toolsNoticeSeen = false;
  let toolsUnavailableMessage: string | null = null;
  // A tool step means the remembered rejection no longer applies to this turn.
  $: toolsBannerMessage = toolsUnavailableMessage ??
    (!steps.length && status?.tools?.provider_rejects_tools ? status.tools.provider_rejects_tools_message : null);
  // What the assistant may do in the next turn, and the requests it made for approval (#562).
  let mode: AssistantMode = 'observe';
  let reviewPlans: Record<string, AssistantAnyPlan> = {};
  // Applies in flight, and the plans whose outcome the page was already told about.
  let applyingIds: Record<string, true> = {};
  const toldApplied = new Set<string>();
  // What each card told the user last, for the card that is on screen when the answer comes.
  let reviewNotes: Record<string, { error: string; rechecked: boolean }> = {};
  // The task panel (#564) is a tab, shown when the lab has tasks or the user may write them.
  let tab: 'chat' | 'tasks' = 'chat';
  let tasksAvailable = false;
  // Counts practice faults applied in this panel: each one makes the Tasks tab read its lists again.
  let tasksReload = 0;
  // Whether the user may write the lab's tasks: only then is "Draft lab tasks from this" offered.
  let tasksEditable = false;

  // Autonomous mode (#563): the live grant, how it ended, the opt-in dialog and the summary.
  let grant: AutonomyGrant | null = null;
  let grantEnded = false;
  let stopping = false;
  let dialogOpen = false;
  let dialogBusy = false;
  let dialogError = '';
  let summaryOpen = false;
  let summaryLoading = false;
  let summaryError = '';
  let summary: AutonomySummary | null = null;
  // Fresh diffs, and a restore plan being asked for (by node id) with why the last request failed.
  let summaryRefreshing = false;
  let restoring: number | null = null;
  let restoreError = '';
  let lastGrantId: string | null = null;
  let grantTimer: ReturnType<typeof setInterval> | null = null;
  let dialogReturnFocus: HTMLElement | null = null;

  let expiryTimer: ReturnType<typeof setInterval> | null = null;
  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let restorePolls = 0;
  let unsubscribe: (() => void) | null = null;
  let restoreRequest: AbortController | null = null;

  $: if (request && request.id !== appliedRequestId) takeRequest(request);
  $: running = turn?.status === 'running';
  $: canSend =
    !!status?.can_send && !running && !sending && !applied && draft.trim().length > 0 && draft.length <= (status?.limits.max_request_chars ?? 0);
  $: expiresLeft = plan ? planSecondsLeft(plan, now) : 0;
  // Someone edited the open lab after a plan for it was reviewed.
  $: revisionStale = planOutlivedRevision(plan, labRevision);
  $: planUsable = planIsApplicable(plan, now) && !revisionStale && !applying && !applied;
  // The activity sits under the request it answers, not under the reply.
  $: lastUserIndex = messages.map((message) => message.role).lastIndexOf('user');
  // Every review tool needs an open lab: the labs index is read-only.
  $: allowedModes = labId ? modesFor(status) : (['observe'] as AssistantMode[]);
  $: if (!allowedModes.includes(mode)) mode = 'observe';
  $: grantLive = !!grant && grant.state === 'active' && !grantEnded;
  // The live session is this conversation's: only then is the mode, the intro and New conversation about it.
  // A session elsewhere (another conversation or lab) keeps its banner and Stop, and names where it is on.
  $: grantHere = grantLive && !!grant && grant.conversation_id === conversation?.id;
  $: grantElsewhere = grantLive && grant && !grantHere ? describeGrantPlace(grant) : null;
  $: if (mode === 'autonomous' && !grantHere && !dialogOpen) mode = fallbackMode();
  $: autonomyCaps = status?.tools?.autonomy ?? DEFAULT_AUTONOMY_CAPS;
  $: if (!tasksAvailable && tab === 'tasks') tab = 'chat';
  // Restore requests of the summary's session (#563): approval cards with a second confirmation.
  $: restorePlans = Object.values(reviewPlans).filter(
    (entry): entry is AssistantConsoleRestorePlan =>
      entry.kind === 'console_restore' && (!summary || entry.conversation_id === summary.grant.conversation_id)
  );
  $: blockedText = status && !status.can_send ? describeBlockedReason(status.blocked_reason) : '';

  /** The modes this user may pick: read-only unless the server lists more. */
  function modesFor(current: AssistantStatus | null): AssistantMode[] {
    return current?.tools?.enabled && current.tools.modes?.length ? current.tools.modes : ['observe'];
  }

  function fallbackMode(): AssistantMode {
    return allowedModes.includes('review') ? 'review' : 'observe';
  }

  function describeGrantPlace(live: AutonomyGrant): string {
    const path = live.lab.path;
    const here = !!labId && path.replace(/^\/+/, '') === labId.replace(/^\/+/, '');
    return here ? `another conversation of ${path}` : path;
  }

  function stopGrantSync() {
    if (grantTimer !== null) clearInterval(grantTimer);
    grantTimer = null;
  }

  /** Take a grant view from the server; a grant that is not active ends Autonomous mode. */
  function adoptGrant(next: AutonomyGrant | null) {
    grant = next;
    if (!next) return;
    lastGrantId = next.id;
    if (next.state === 'active') {
      grantEnded = false;
      if (grantTimer === null) grantTimer = setInterval(() => void syncGrant(), GRANT_SYNC_MS);
    } else {
      endAutonomy();
    }
  }

  /**
   * The user's live session as the status reports it (#563): its banner and Stop are shown whatever this
   * panel holds, also in another tab or after a reload. A session for this lab brings its conversation back
   * when the page has none.
   */
  function adoptOwnGrant(own: AutonomyGrant | null) {
    if (!own || own.state !== 'active' || (grantLive && grant?.id === own.id)) return;
    adoptGrant(own);
    const forThisLab = !!labId && own.lab.path.replace(/^\/+/, '') === labId.replace(/^\/+/, '');
    if (forThisLab && !readStoredConversation(window.sessionStorage, labId)) {
      storeConversation(window.sessionStorage, labId, own.conversation_id);
    }
  }

  /** Read the open summary again (a plan changed, or the session ended), without a loading state. */
  async function refreshSummary() {
    const id = grant?.id ?? lastGrantId;
    if (!summaryOpen || !id || summaryLoading) return;
    try {
      const loaded = await loadAutonomySummary(id);
      if (!destroyed && summaryOpen) summary = loaded;
    } catch {
      // The open summary keeps what it showed; "Changes so far" loads it again.
    }
  }

  function endAutonomy() {
    grantEnded = true;
    stopGrantSync();
    void refreshSummary();
    if (mode === 'autonomous') mode = fallbackMode();
  }

  /** Read the grant again: the server's answer decides, a 404 means the server lost it. */
  async function syncGrant() {
    const id = grant?.id ?? lastGrantId;
    if (!id || destroyed || grantEnded) return;
    try {
      const fresh = await loadAutonomyGrant(id);
      if (!destroyed) adoptGrant(fresh);
    } catch (failure) {
      if (destroyed) return;
      if ((failure as { statusCode?: number }).statusCode === 404) {
        grant = null;
        endAutonomy();
      }
    }
  }

  async function stopGrant() {
    if (!grant || stopping) return;
    stopping = true;
    try {
      const stopped = await stopAutonomy(grant.id);
      if (!destroyed) adoptGrant(stopped);
    } catch (failure) {
      if (destroyed) return;
      error = messageOf(failure, 'Could not stop Autonomous mode.');
      // The grant may have ended anyway; read it back.
      void syncGrant();
    } finally {
      if (!destroyed) stopping = false;
    }
  }

  function chooseMode(option: AssistantMode) {
    if (option === 'autonomous' && !grantHere) {
      dialogReturnFocus = document.activeElement as HTMLElement | null;
      dialogError = '';
      dialogOpen = true;
      return;
    }
    mode = option;
  }

  async function closeDialog() {
    dialogOpen = false;
    dialogBusy = false;
    dialogError = '';
    if (mode === 'autonomous' && !grantHere) mode = fallbackMode();
    await tick();
    dialogReturnFocus?.focus();
  }

  async function confirmGrant(values: { minutes: number; max_plans: number; max_config_lines?: number }) {
    if (!labId || dialogBusy) return;
    dialogBusy = true;
    dialogError = '';
    try {
      const created = await createAutonomyGrant({
        lab: labId,
        conversation_id: conversation?.id ?? readStoredConversation(window.sessionStorage, labId),
        ...values
      });
      if (destroyed) return;
      if (!conversation) {
        conversation = {
          id: created.conversation_id, target: { kind: 'none' }, messages: [], plan: null, active_turn_id: null,
          turns_used: 0, max_turns: status?.limits.max_turns_per_conversation ?? 0, usage: usage as AssistantUsage, limits: status!.limits
        };
      }
      storeConversation(window.sessionStorage, labId, created.conversation_id);
      summary = null;
      summaryOpen = false;
      adoptGrant(created.grant);
      mode = 'autonomous';
      dialogOpen = false;
      await tick();
      inputElement?.focus();
    } catch (failure) {
      if (destroyed) return;
      const reason = (failure as { reason?: string }).reason;
      if (reason === 'invalid_request') {
        dialogError = messageOf(failure, 'Autonomous mode could not be turned on.');
      } else {
        // Refused (not allowed, already active, lab gone): back to Review with the server's words.
        await closeDialog();
        error = messageOf(failure, 'Autonomous mode could not be turned on.');
        void loadStatus();
      }
    } finally {
      if (!destroyed) dialogBusy = false;
    }
  }

  async function openSummary() {
    const id = grant?.id ?? lastGrantId;
    if (!id) return;
    summaryOpen = true;
    summaryLoading = true;
    summaryError = '';
    try {
      const loaded = await loadAutonomySummary(id);
      if (!destroyed) summary = loaded;
    } catch (failure) {
      if (!destroyed) summaryError = (failure as { statusCode?: number }).statusCode === 404
        ? 'The summary is no longer available.'
        : messageOf(failure, 'Could not load the summary.');
    } finally {
      if (!destroyed) summaryLoading = false;
    }
  }

  /** Export the session's changed nodes again and show the fresh diffs. */
  async function refreshDiffs() {
    const id = summary?.grant.id ?? grant?.id ?? lastGrantId;
    if (!id || summaryRefreshing) return;
    summaryRefreshing = true;
    summaryError = '';
    try {
      const loaded = await refreshAutonomySummary(id);
      if (!destroyed) summary = loaded;
    } catch (failure) {
      if (!destroyed) summaryError = (failure as { reason?: string }).reason === 'run_in_progress'
        ? 'A console run is in progress. Refresh again when it ends.'
        : messageOf(failure, 'Could not refresh the diffs.');
    } finally {
      if (!destroyed) summaryRefreshing = false;
    }
  }

  /** Ask for a restore plan of one node: it appears as an approval card that needs a second confirmation. */
  async function askRestore(nodeId: number) {
    const id = summary?.grant.id ?? grant?.id ?? lastGrantId;
    if (!id || restoring !== null) return;
    restoring = nodeId;
    restoreError = '';
    try {
      const requested = await requestNodeRestore(id, nodeId);
      if (!destroyed) keepReviewPlan(requested);
    } catch (failure) {
      if (!destroyed) restoreError = messageOf(failure, 'Could not prepare the restore.');
    } finally {
      if (!destroyed) restoring = null;
    }
  }

  function messageOf(failure: unknown, fallback: string): string {
    return failure instanceof Error && failure.message ? failure.message : fallback;
  }

  function startExpiryTicker() {
    stopExpiryTicker();
    expiryTimer = setInterval(() => {
      now = Date.now();
    }, EXPIRY_TICK_MS);
  }

  function stopExpiryTicker() {
    if (expiryTimer !== null) clearInterval(expiryTimer);
    expiryTimer = null;
  }

  async function scrollLog() {
    await tick();
    if (destroyed || !logElement) return;
    logElement.scrollTop = logElement.scrollHeight;
  }

  // -------------------------------------------------------------------------
  // Status and conversation
  // -------------------------------------------------------------------------

  let statusRequest = 0;

  async function loadStatus({ quiet = false } = {}) {
    const request = ++statusRequest;
    try {
      const loaded = await loadLabAssistantStatus(labId);
      // A newer read is under way: this one is out of date.
      if (destroyed || request !== statusRequest) return;
      status = loaded;
      usage = status.usage;
      statusError = '';
      adoptOwnGrant(status.autonomy_grant ?? null);
    } catch (failure) {
      if (destroyed || request !== statusRequest) return;
      if (!quiet) statusError = messageOf(failure, 'Could not reach the lab assistant.');
    }
  }

  function adoptPlan(next: AssistantPlan | null) {
    plan = next;
    onPlan(next);
    if (next && next.status === 'proposed') startExpiryTicker();
    else stopExpiryTicker();
  }

  /**
   * A plan as the server reported it. While an apply of it is in flight the
   * parent's own view wins: a snapshot taken before the server saw the apply
   * must not put "waiting for approval" back.
   */
  function keepReviewPlan(next: AssistantAnyPlan, fromCard = false) {
    if (!fromCard && applyingIds[next.id]) return;
    // An answer that predates the plan's end must not make it wait or run again.
    const known = reviewPlans[next.id];
    if (known && isTerminalPlanStatus(known.status) && !isTerminalPlanStatus(next.status)) return;
    // A practice fault just typed (#564) is a new task and a new fault: the Tasks tab reads them again.
    if (next.kind === 'console_config' && next.preview.fault && next.status === 'applied' && known?.status !== 'applied') {
      tasksReload += 1;
    }
    reviewPlans = { ...reviewPlans, [next.id]: next };
  }

  /** A plan a turn stored that no event delivered (the stream dropped): read it back. */
  async function fetchMissingPlans(ids: string[]) {
    for (const id of ids) {
      if (reviewPlans[id] || plan?.id === id) continue;
      try {
        const found = await loadAssistantPlan<AssistantAnyPlan>(id);
        if (!destroyed && isReviewPlan(found)) keepReviewPlan(found);
      } catch {
        // The plan is gone (expired or discarded); its step shows no card.
      }
    }
  }

  function adoptConversation(data: AssistantConversation) {
    conversation = data;
    messages = data.messages;
    usage = data.usage ?? usage;
    for (const entry of data.plans ?? []) keepReviewPlan(entry);
    // An ended session of this conversation never hides another live one (its banner holds the Stop).
    const otherLive = grantLive && !!grant && grant.id !== data.autonomy?.id;
    if (data.autonomy && !(otherLive && data.autonomy.state !== 'active')) adoptGrant(data.autonomy);
    if (data.plan && (!plan || plan.id !== data.plan.id || plan.status !== data.plan.status)) {
      adoptPlan(data.plan);
    } else if (!data.plan && plan && plan.status === 'proposed') {
      // The server dropped it (expired, or a newer turn replaced it).
      adoptPlan(null);
    }
    storeConversation(window.sessionStorage, labId, data.id);
    void scrollLog();
  }

  function adoptTurn(snapshot: AssistantTurn) {
    turn = snapshot;
    // Only a snapshot that carries the steps may rebuild the timeline.
    if (Array.isArray(snapshot.steps)) steps = snapshot.steps;
    if (snapshot.status !== 'running') {
      progress = null;
      stopFollowing();
      if (snapshot.status === 'failed') error = describeTurnFailure(snapshot);
      if (snapshot.plan_ids?.length) void fetchMissingPlans(snapshot.plan_ids);
    }
  }

  /** Bring back the conversation this lab had, and follow a turn still running. */
  async function restore() {
    const stored = readStoredConversation(window.sessionStorage, labId);
    if (!stored) return;
    restoreRequest?.abort();
    const request = new AbortController();
    restoreRequest = request;
    try {
      const data = await loadAssistantConversation(stored, request.signal);
      if (request.signal.aborted || destroyed) return;
      adoptConversation(data);
      mode = usableMode(data.mode, modesFor(status));
      if (mode === 'autonomous') {
        if (data.autonomy?.state === 'active') grantEnded = false;
        else if (grantLive && grant && grant.conversation_id !== data.id) mode = fallbackMode();
        else {
          // No live grant (ended, or lost with a restart): show it and fall back to Review.
          if (!data.autonomy) grant = null;
          endAutonomy();
        }
      }
      if (data.active_turn_id) follow(data.active_turn_id);
    } catch {
      if (!request.signal.aborted) storeConversation(window.sessionStorage, labId, null);
    }
  }

  // -------------------------------------------------------------------------
  // One turn
  // -------------------------------------------------------------------------

  function follow(turnId: string) {
    stopFollowing();
    turn = { id: turnId, conversation_id: conversation?.id ?? '', status: 'running', reason: null, message: null,
      reply: null, plan_id: null, design_error: null, usage: null, created_at: null, finished_at: null };
    progress = null;
    steps = [];
    notices = [];
    toolsNoticeSeen = false;
    toolsUnavailableMessage = null;
    restorePolls = 0;
    unsubscribe = subscribeAssistantTurn(turnId, { onEvent: handleEvent, onClosed: handleClosed });
  }

  function stopFollowing() {
    unsubscribe?.();
    unsubscribe = null;
  }

  function handleEvent(event: AssistantTurnEvent) {
    const data = event.data as Record<string, unknown>;
    switch (event.event) {
      case 'reset':
        if (data && typeof data === 'object' && 'status' in data) adoptTurn(data as unknown as AssistantTurn);
        break;
      case 'progress':
        progress = data as unknown as AssistantProgress;
        break;
      case 'message': {
        const entry = (data as { message: AssistantMessage }).message;
        const index = messages.findIndex((message) => message.id === entry.id);
        messages = index === -1 ? [...messages, entry] : messages.map((message) => (message.id === entry.id ? entry : message));
        void scrollLog();
        break;
      }
      case 'plan': {
        const stored = (data as { plan: AssistantAnyPlan }).plan;
        // A request for approval is decided under its step; only a proposal takes the plan section.
        // A plan event is the plan as created (the server replays them to a panel that reopens):
        // it must not undo what happened to the plan since.
        // A proposal Autonomous mode already applied is a step's outcome, not a plan to review (#563).
        if (isReviewPlan(stored) || stored.applied_by === 'autonomy') {
          if (!reviewPlans[stored.id]) keepReviewPlan(stored);
          if (grantLive) void syncGrant();
        } else {
          adoptPlan(stored as AssistantPlan);
          void focusPlan();
        }
        void refreshSummary();
        break;
      }
      case 'design_error': {
        const failure = data as { errors: AssistantMessage['design_error'] };
        messages = messages.map((message, index) =>
          index === messages.length - 1 && message.role === 'assistant' ? { ...message, design_error: failure.errors } : message
        );
        void scrollLog();
        break;
      }
      case 'step': {
        const step = stepFromEvent(data);
        if (step) {
          steps = upsertStep(steps, step);
          void scrollLog();
        }
        break;
      }
      case 'open_console': {
        const request = event.data as Partial<AssistantOpenConsoleEvent> | null;
        if (
          labId && labRecordId && request?.lab_id === labRecordId &&
          typeof request.node_id === 'number' && consoleNodeIds.includes(request.node_id) &&
          (request.console === 'primary' || request.console === 'second')
        ) {
          onOpenConsole(request.node_id, request.console);
        }
        break;
      }
      case 'notice': {
        const notice = noticeFromEvent(data);
        if (notice?.reason === TOOLS_UNAVAILABLE_REASON) {
          toolsUnavailableMessage = notice.message;
          break;
        }
        // Lines about a reply belong to it: the message event carries them, so each reply shows its own.
        if (notice && !REPLY_NOTICE_REASONS.includes(notice.reason) && !notices.some((entry) => entry.reason === notice.reason && entry.message === notice.message)) {
          notices = [...notices, notice];
        }
        // Autonomous mode stopped applying changes in this answer (#563): the session may have ended.
        if (notice && grantLive && isAutonomyHaltReason(notice.reason)) void syncGrant();
        // The server may now remember a rejection: the status is read once the turn is over (not before, or it
        // would report this very turn as busy).
        if (notice?.reason === TOOLS_UNSUPPORTED_REASON) toolsNoticeSeen = true;
        break;
      }
      case 'usage':
        if (data && typeof data === 'object' && 'today' in data) usage = (data as { today: AssistantUsage }).today;
        break;
      case 'autonomy_summary':
        // The answer's wrap-up exported the changed nodes: an open summary shows the new diffs.
        void syncGrant();
        void refreshSummary();
        break;
      case 'done':
        if (grantLive) void syncGrant();
        // The banner follows the status: it appears when this turn confirmed a rejection, and clears when settings
        // changed since it was reported.
        if (toolsNoticeSeen || status?.tools?.provider_rejects_tools) {
          toolsNoticeSeen = false;
          void loadStatus({ quiet: true });
        }
        if (turn) {
          adoptTurn({ ...turn, steps, status: (data as { status: AssistantTurn['status'] }).status,
            reason: (data as { reason?: string }).reason ?? null, message: (data as { message?: string }).message ?? null });
        }
        break;
      default:
        break;
    }
  }

  /** The stream is gone for good: read the conversation instead, a bounded number of times. */
  async function handleClosed() {
    if (destroyed || !conversation) return;
    stopFollowing();
    await resync();
  }

  async function resync() {
    if (pollTimer !== null) clearTimeout(pollTimer);
    pollTimer = null;
    if (destroyed || !conversation) return;
    try {
      const data = await loadAssistantConversation(conversation.id);
      if (destroyed) return;
      adoptConversation(data);
      if (!data.active_turn_id) {
        const finished = await loadFinishedTurn();
        if (finished) adoptTurn(finished);
        return;
      }
    } catch {
      // Fall through to the bounded retry.
    }
    restorePolls += 1;
    if (restorePolls >= RESTORE_POLL_LIMIT) {
      progress = null;
      error = 'Lost contact with the assistant. Check the connection, then try again.';
      return;
    }
    pollTimer = setTimeout(() => void resync(), RESTORE_POLL_MS);
  }

  async function loadFinishedTurn(): Promise<AssistantTurn | null> {
    if (!turn) return null;
    try {
      return await loadAssistantTurn(turn.id);
    } catch {
      return null;
    }
  }

  async function focusPlan() {
    await tick();
    if (!destroyed && planElement && document.activeElement !== planElement) planElement.focus();
  }

  function takeRequest(next: AssistantRequest) {
    appliedRequestId = next.id;
    onRequestTaken();
    draft = next.text;
    attachment = next.attachment;
    tab = 'chat';
    void tick().then(() => inputElement?.focus());
  }

  /** The follow-up actions under an answer about an attachment: plain requests in the same conversation. */
  async function followUp(text: string, review: boolean) {
    // Drafting tasks needs Review. A snippet draft is an observe tool: never the panel's current mode, which may be Autonomous.
    mode = review ? 'review' : 'observe';
    draft = text;
    attachment = null;
    await tick();
    keepFollowUps = true;
    await send();
    keepFollowUps = false;
  }

  /** A hint asked for from the task panel: the server reads the step, the conversation shows the answer. */
  function askHint(request: { task_id: number; step_id: number; level: HintLevel; confirm: boolean }) {
    tab = 'chat';
    if (!status?.can_send || running || sending || applied) {
      // Nothing is sent: leave focus where the reason is shown (the conversation), not on a button that is hidden now.
      void tick().then(() => (inputElement && !inputElement.disabled ? inputElement : document.getElementById('assistant-tab-chat'))?.focus());
      return;
    }
    void send({
      text: `Give me a ${request.level === 'nudge' ? 'nudge' : request.level === 'command' ? 'hint about the command to use' : 'full solution'} for step ${request.step_id} of task ${request.task_id}.`,
      context: { kind: 'hint', ...request }
    });
  }

  async function send(extra?: { text: string; context: AssistantTurnContext }) {
    if (!status) return;
    if (extra ? !status.can_send || running || sending || !!applied : !canSend) return;
    if (mode === 'autonomous' && !grantHere && !extra && !attachment) {
      chooseMode('autonomous');
      return;
    }
    const text = extra?.text ?? draft.trim();
    sending = true;
    error = '';
    applied = null;
    applyError = '';
    confirming = false;
    try {
      const started = await startAssistantTurn({
        message: text,
        conversation_id: conversation?.id ?? readStoredConversation(window.sessionStorage, labId),
        lab: labId,
        // A hint, or a question about an attachment, is an answer, never an action: it always runs in observe mode.
        mode: extra || attachment ? 'observe' : mode,
        ...(extra ? { context: extra.context } : attachment ? { context: attachmentContext(attachment) } : {})
      });
      if (destroyed) return;
      if (!extra) {
        draft = '';
        askedAbout = !!attachment || keepFollowUps;
        attachment = null;
      }
      if (!conversation) {
        conversation = {
          id: started.conversation_id, target: { kind: 'none' }, messages: [], plan: null, active_turn_id: started.id,
          turns_used: 1, max_turns: status.limits.max_turns_per_conversation, usage: usage as AssistantUsage, limits: status.limits
        };
        storeConversation(window.sessionStorage, labId, started.conversation_id);
      }
      messages = [...messages, { id: `local-${Date.now()}`, role: 'user', text, at: null }];
      follow(started.id);
      void scrollLog();
      await tick();
      inputElement?.focus();
    } catch (failure) {
      if (destroyed) return;
      error = messageOf(failure, 'The request could not be sent.');
      if ((failure as { reason?: string }).reason === 'autonomy_grant_required') {
        // The server has no live grant for this conversation (it restarted, or it ended).
        void syncGrant();
      }
      if ((failure as { reason?: string }).reason === 'mode_not_allowed') {
        // The role list changed under us: fall back to read-only and show what is allowed now.
        mode = 'observe';
        void loadStatus();
      }
    } finally {
      if (!destroyed) sending = false;
    }
  }

  function browserLocalStorage(): Storage | null {
    try {
      return typeof window !== 'undefined' ? window.localStorage ?? null : null;
    } catch {
      return null;
    }
  }

  function handleEnterToSendChange() {
    storeEnterToSendPreference(browserLocalStorage(), enterToSend);
  }

  function handleInputKeydown(event: KeyboardEvent) {
    if (event.key !== 'Enter' || event.isComposing || event.keyCode === 229) return;
    const modSend = (event.ctrlKey || event.metaKey) && !event.altKey;
    const plainEnterSend = enterToSend && !event.shiftKey && !event.altKey && !event.ctrlKey && !event.metaKey;
    if (!modSend && !plainEnterSend) return;
    event.preventDefault();
    if (!event.repeat && canSend) void send();
  }

  async function cancel() {
    if (!turn || turn.status !== 'running' || cancelling) return;
    cancelling = true;
    try {
      const updated = await cancelAssistantTurn(turn.id);
      if (destroyed) return;
      adoptTurn(updated);
      usage = (updated as AssistantTurn & { today?: AssistantUsage }).today ?? usage;
    } catch (failure) {
      if (!destroyed) error = messageOf(failure, 'Could not cancel the request.');
    } finally {
      if (!destroyed) cancelling = false;
    }
  }

  // -------------------------------------------------------------------------
  // Plan review
  // -------------------------------------------------------------------------

  async function askApply() {
    if (!planUsable) return;
    confirming = true;
    applyError = '';
    await tick();
    if (!destroyed && confirmButton) confirmButton.focus();
  }

  function confirmLabel(kind: AssistantPlan['kind'], destructive: boolean): string {
    if (kind === 'layout') return 'Confirm and move the objects';
    if (kind === 'build') return 'Confirm and create the lab';
    return destructive ? 'Confirm removal and save changes' : 'Confirm and save the changes';
  }

  /**
   * After a failed edit the server knows whether the plan can still be applied,
   * must be checked again, or was saved after all. A plan that cannot be read
   * stays on screen so it can be confirmed again.
   */
  async function reconcileApply() {
    if (!plan) return;
    try {
      const latest = await loadAssistantPlan(plan.id);
      if (destroyed) return;
      if (latest.status !== 'applied') {
        adoptPlan(latest);
        return;
      }
      // Applying an applied plan only returns the stored result.
      const result = await applyAssistantPlan(latest.id);
      if (destroyed) return;
      markApplied(result);
    } catch (failure) {
      if ((failure as { reason?: string }).reason === 'plan_expired') adoptPlan(null);
    }
  }

  function markApplied(result: AssistantApplyResult) {
    if (!plan) return;
    applied = result;
    // Applying replays the stored plan: no model call, so the usage is unchanged.
    plan = { ...plan, status: 'applied', valid: false };
    stopExpiryTicker();
    // The canvas shows the saved result itself; the ghosts have done their job.
    onPlan(null);
    confirming = false;
    applyError = '';
    error = '';
  }

  async function apply() {
    if (!plan || !planUsable || applying) return;
    applying = true;
    applyError = '';
    try {
      const result = await applyAssistantPlan(plan.id);
      if (destroyed) return;
      markApplied(result);
    } catch (failure) {
      if (destroyed) return;
      applyError = describeApplyError(failure);
      confirming = false;
      const reason = (failure as { reason?: string }).reason;
      if (plan.kind === 'edit' || reason === 'apply_uncertain' || reason === 'outcome_unknown') {
        await reconcileApply();
      } else if (reason === 'plan_expired' || reason === 'plan_stale') {
        await reloadPlan();
      }
    } finally {
      if (!destroyed) applying = false;
    }
  }

  async function reloadPlan() {
    if (!plan) return;
    try {
      adoptPlan(await loadAssistantPlan<AssistantPlan>(plan.id));
    } catch {
      adoptPlan(null);
    }
  }

  async function refresh() {
    if (!plan || refreshing || applying) return;
    refreshing = true;
    try {
      adoptPlan(await refreshAssistantPlan<AssistantPlan>(plan.id));
    } catch (failure) {
      if (!destroyed) applyError = messageOf(failure, 'Could not check the plan again.');
    } finally {
      if (!destroyed) refreshing = false;
    }
  }

  async function discard() {
    if (!plan || applying) return;
    try {
      await discardAssistantPlan(plan.id);
    } catch {
      // The plan is already gone server-side.
    }
    if (destroyed) return;
    adoptPlan(null);
    confirming = false;
    applyError = '';
    applied = null;
    await tick();
    inputElement?.focus();
  }

  function onCardUpdate(next: AssistantAnyPlan) {
    keepReviewPlan(next, true);
    // A restore changed the device: the summary's diffs are read again.
    if (next.kind === 'console_restore' && isTerminalPlanStatus(next.status)) void refreshSummary();
  }

  function onCardNote(planId: string, patch: { error?: string; rechecked?: boolean }) {
    const known = reviewNotes[planId] ?? { error: '', rechecked: false };
    reviewNotes = { ...reviewNotes, [planId]: { ...known, ...patch } };
  }

  function onApplyStart(planId: string) {
    applyingIds = { ...applyingIds, [planId]: true };
  }

  function onApplyEnd(planId: string) {
    const { [planId]: _ended, ...rest } = applyingIds;
    applyingIds = rest;
  }

  /** The assistant's own approved change: let the page pick it up where the lab is open, once. */
  function onCardApplied(result: AssistantAnyApplyResult) {
    if (toldApplied.has(result.plan_id)) return;
    toldApplied.add(result.plan_id);
    onApplied(result);
  }

  function finishApplied() {
    if (applied) onApplied(applied);
  }

  function startOver() {
    // A live Autonomous session belongs to this conversation: leaving it would hide its banner and Stop.
    if (grantHere) return;
    conversation = null;
    mode = 'observe';
    if (!grantLive) {
      // A live session elsewhere keeps its banner and Stop; an ended one goes with the conversation.
      grant = null;
      grantEnded = false;
      lastGrantId = null;
      summary = null;
      summaryOpen = false;
      stopGrantSync();
    }
    reviewPlans = {};
    applyingIds = {};
    reviewNotes = {};
    toldApplied.clear();
    messages = [];
    steps = [];
    notices = [];
    toolsUnavailableMessage = null;
    adoptPlan(null);
    applied = null;
    error = '';
    applyError = '';
    confirming = false;
    storeConversation(window.sessionStorage, labId, null);
    inputElement?.focus();
  }

  function requestClose() {
    // A running request keeps costing usage; it must be cancellable first.
    if (running && !cancelling) {
      void cancel();
    }
    onClose();
  }

  function formatTime(at: string | null): string {
    if (!at) return '';
    const parsed = Date.parse(at);
    return Number.isFinite(parsed) ? new Date(parsed).toLocaleTimeString() : '';
  }

  onMount(() => {
    enterToSend = readEnterToSendPreference(browserLocalStorage());
    void loadStatus().then(() => void restore());
    inputElement?.focus();
  });

  onDestroy(() => {
    destroyed = true;
    stopFollowing();
    stopExpiryTicker();
    stopGrantSync();
    if (pollTimer !== null) clearTimeout(pollTimer);
    restoreRequest?.abort();
  });
</script>

<section
  bind:this={sectionElement}
  aria-labelledby="lab-assistant-heading"
  class="flex h-full w-full min-h-0 flex-col bg-gray-900 text-gray-200"
  data-testid="lab-assistant"
>
  <header class="flex shrink-0 items-start justify-between gap-2 border-b border-gray-800 px-3 py-2">
    <div class="min-w-0">
      <h2 id="lab-assistant-heading" class="text-sm font-semibold text-gray-100">Lab assistant</h2>
      <p class="truncate text-[11px] text-gray-400" data-testid="assistant-context">
        {#if labId}{labName || labId}{:else}Labs index{/if}
      </p>
      {#if status?.tools?.enabled}
        {#if allowedModes.length > 1}
          <div role="group" aria-label="Assistant mode" class="mt-1 inline-flex rounded-full border border-gray-700 bg-gray-950 p-0.5" data-testid="assistant-mode-selector">
            {#each allowedModes as option (option)}
              <button
                type="button"
                aria-pressed={mode === option}
                title={MODE_HINTS[option]}
                disabled={running || sending}
                class={`rounded-full px-2.5 py-0.5 text-[10px] font-medium focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400 disabled:cursor-not-allowed disabled:opacity-60 ${
                  mode === option ? 'bg-[var(--primary-action)] text-white' : 'text-gray-300 hover:text-white'
                }`}
                on:click={() => chooseMode(option)}
                data-testid={`assistant-mode-${option}`}
              >{MODE_LABELS[option]}</button>
            {/each}
          </div>
          {#if mode === 'review'}
            <p class="mt-1 text-[10px] text-gray-400" data-testid="assistant-review-hint">{MODE_HINTS.review}</p>
          {/if}
        {:else}
          <!-- Focusable so the explanation is reachable without a pointer. -->
          <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
          <span
            tabindex="0"
            role="note"
            title={READ_ONLY_HINT}
            aria-label={`Read-only mode. ${READ_ONLY_HINT}`}
            class="mt-1 inline-flex items-center gap-1 rounded-full border border-gray-700 bg-gray-950 px-2 py-0.5 text-[10px] font-medium text-gray-300 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
            data-testid="assistant-mode-chip"
          >
            <Eye class="h-3 w-3" aria-hidden="true" />Read-only
          </span>
        {/if}
      {/if}
    </div>
    <button type="button" class={buttonClass} aria-label="Close the lab assistant" title="Close" on:click={requestClose} data-testid="assistant-close">
      <X class="h-4 w-4" aria-hidden="true" />
    </button>
  </header>

  {#if grantLive || grantEnded}
    <AutonomyBanner
      {grant}
      elsewhere={grantElsewhere}
      ended={grantEnded}
      {stopping}
      onStop={stopGrant}
      onSummary={openSummary}
      onExpired={() => void syncGrant()}
      onDismissEnded={() => { grantEnded = false; grant = null; }}
    />
  {/if}

  {#if labId && tasksAvailable}
    <div role="tablist" aria-label="Assistant views" class="flex shrink-0 gap-1 border-b border-gray-800 px-3 pt-1.5" data-testid="assistant-tabs">
      {#each [['chat', 'Conversation'], ['tasks', 'Tasks']] as [name, label] (name)}
        <button
          type="button"
          role="tab"
          id={`assistant-tab-${name}`}
          aria-selected={tab === name}
          aria-controls={`assistant-view-${name}`}
          class={`rounded-t-md border border-b-0 px-3 py-1 text-[11px] font-medium focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400 ${
            tab === name ? 'border-gray-700 bg-gray-950 text-gray-100' : 'border-transparent text-gray-400 hover:text-white'
          }`}
          on:click={() => (tab = name === 'tasks' ? 'tasks' : 'chat')}
          data-testid={`assistant-tab-${name}`}
        >{label}</button>
      {/each}
    </div>
  {/if}

  {#if labId && status?.enabled}
    <!-- Mounted from the start so it can tell the panel whether the lab has tasks; hidden until its tab is chosen. -->
    <div id="assistant-view-tasks" role="tabpanel" aria-labelledby="assistant-tab-tasks" class={tab === 'tasks' ? 'flex min-h-0 flex-1 flex-col' : 'hidden'}>
      <LabTasks
        {labId}
        nodes={labNodes}
        {labRevision}
        consoleEnabled={!!status.tools?.console}
        onAskHint={askHint}
        reloadKey={tasksReload}
        onAvailable={(available) => (tasksAvailable = available)}
        onEditable={(editable) => (tasksEditable = editable)}
      />
    </div>
  {/if}

  {#if statusError}
    <div class={`px-3 py-3 ${tab === 'tasks' ? 'hidden' : ''}`}>
      <p role="alert" class="text-xs text-red-300" data-testid="assistant-status-error">{statusError}</p>
      <button type="button" class={`${buttonClass} mt-2`} on:click={() => void loadStatus()}>Try again</button>
    </div>
  {:else if !status}
    <p role="status" class={`px-3 py-3 text-xs text-gray-400 ${tab === 'tasks' ? 'hidden' : ''}`}>Checking the assistant…</p>
  {:else}
    <div id="assistant-view-chat" role={tasksAvailable ? 'tabpanel' : undefined} aria-labelledby={tasksAvailable ? 'assistant-tab-chat' : undefined} class={tab === 'tasks' ? 'hidden' : 'flex min-h-0 flex-1 flex-col'}>
    <div class="shrink-0 space-y-1 border-b border-gray-800 px-3 py-2 text-[11px] text-gray-400">
      {#if status.provider}
        <p class="break-all" data-testid="assistant-provider">
          {#if 'url' in status.provider}
            Requests go to <span class="font-mono text-gray-300">{status.provider.url}</span>
            · model <span class="font-mono text-gray-300">{status.provider.model}</span>
          {:else}
            Requests go to {status.provider.label}.
          {/if}
        </p>
      {/if}
      <p data-testid="assistant-usage">{describeUsage(usage)}</p>
      {#if blockedText}
        <p role="status" class="text-amber-300" data-testid="assistant-blocked">{blockedText}</p>
      {/if}
    </div>

    {#if toolsBannerMessage}
      <div role="status" class="flex shrink-0 items-start gap-2 border-b border-amber-500/40 bg-amber-500/10 px-3 py-1.5 text-[11px] leading-snug text-amber-100" data-testid="assistant-tools-banner">
        <TriangleAlert class="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        <span class="min-w-0 break-words">{toolsBannerMessage}</span>
      </div>
    {/if}

    <div
      bind:this={logElement}
      role="log"
      aria-live="polite"
      aria-relevant="additions"
      aria-label="Conversation"
      class="min-h-0 flex-1 space-y-2 overflow-y-auto px-3 py-3"
      data-testid="assistant-log"
    >
      {#if !messages.length}
        {#if mode === 'autonomous' && grantHere}
          <p class="text-xs text-gray-400" data-testid="assistant-intro">
            Ask for changes to this lab. In Autonomous mode they are applied without asking, within this session's time and change limits. Removing or wiping nodes, external networks and new labs still wait for your confirmation.{#if grant?.console_config} Console configuration is applied too, after a snapshot of each node's configuration.{:else} Console configuration still waits for your confirmation.{/if}
          </p>
        {:else}
          <p class="text-xs text-gray-400" data-testid="assistant-intro">
            Describe the lab you need. The assistant proposes a design; you review every node, network and link before anything is created.
          </p>
        {/if}
      {/if}
      {#each messages as message, index (message.id)}
        <div class={`flex flex-col ${message.role === 'user' ? 'items-end' : 'items-start'}`} data-testid="assistant-message" data-role={message.role}>
          {#if message.role === 'assistant'}
            <!-- Above the reply, like the live turn: the activity answers the request. The live
                 turn's steps (with details) win; earlier replies carry compact ones. -->
            {@const current = lastUserIndex >= 0 && index === lastUserIndex + 1}
            {@const shown = current && steps.length ? steps : (message.steps ?? [])}
            {#if shown.length}
              <div class="mb-1 flex w-full">
                <AssistantActivity steps={shown} turnRunning={current && running} plans={reviewPlans} {applyingIds} notes={reviewNotes} onPlanNote={onCardNote} onPlanUpdate={onCardUpdate} onPlanApplied={onCardApplied} {onApplyStart} {onApplyEnd} />
              </div>
            {/if}
          {/if}
          <div class={`max-w-[92%] whitespace-pre-wrap break-words rounded-lg px-3 py-2 text-xs leading-relaxed ${
            message.role === 'user' ? 'bg-blue-500/15 text-gray-100' : 'bg-gray-800 text-gray-100'
          }`}>{replyText(message)}</div>
          {#if message.role === 'user' && message.at}
            <span class="mt-0.5 text-[10px] text-gray-400">{formatTime(message.at)}</span>
          {/if}
          {#if message.role === 'user' && index === lastUserIndex && steps.length && !messages[index + 1]}
            <AssistantActivity {steps} turnRunning={running} plans={reviewPlans} {applyingIds} notes={reviewNotes} onPlanNote={onCardNote} onPlanUpdate={onCardUpdate} onPlanApplied={onCardApplied} {onApplyStart} {onApplyEnd} />
          {/if}
          {#each message.notices ?? [] as notice (notice.reason + notice.message)}
            {#if notice.reason === NO_REQUEST_REASON}
              <!-- A plain fact about the reply, not a warning: small secondary text. -->
              <p class="mt-1 max-w-[92%] text-[10px] text-gray-400" data-testid="assistant-claim-note" data-reason={notice.reason}>{notice.message}</p>
            {:else}
              <div role="status" class="mt-1 flex max-w-[92%] items-start gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-2 py-1.5 text-[11px] text-amber-100" data-testid="assistant-notice" data-reason={notice.reason}>
                <TriangleAlert class="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span class="min-w-0 break-words">{notice.message}</span>
              </div>
            {/if}
          {/each}
          {#if message.design_error}
            <div role="note" class="mt-1 max-w-[92%] rounded-md border border-amber-500/40 bg-amber-500/10 px-2 py-1 text-[11px] text-amber-100" data-testid="assistant-design-error">
              <span class="font-medium">The proposed design was not valid:</span>
              <span class="whitespace-pre-wrap break-words">{describeDesignErrors(message.design_error)}</span>
            </div>
          {/if}
        </div>
      {/each}

      {#if lastUserIndex === -1 && steps.length}
        <AssistantActivity {steps} turnRunning={running} plans={reviewPlans} {applyingIds} notes={reviewNotes} onPlanNote={onCardNote} onPlanUpdate={onCardUpdate} onPlanApplied={onCardApplied} {onApplyStart} {onApplyEnd} />
      {/if}

      {#each notices as notice (notice.reason + notice.message)}
        {#if notice.reason !== TOOLS_UNSUPPORTED_REASON || notice.message !== toolsBannerMessage}
          <div role="status" class="flex items-start gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-2 py-1.5 text-[11px] text-amber-100" data-testid="assistant-notice" data-reason={notice.reason}>
            <TriangleAlert class="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span class="min-w-0 break-words">{notice.message}</span>
          </div>
        {/if}
      {/each}

      {#if running}
        <div role="status" class="flex items-center gap-2 text-xs text-blue-300" data-testid="assistant-progress">
          <LoaderCircle class="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
          <span>
            {#if progress}
              {cancelling ? 'Stopping…' : `Thinking… ${progress.received_chars.toLocaleString('en-US')} characters received`}
            {:else}
              {cancelling ? 'Stopping…' : 'Waiting for the model…'}
            {/if}
          </span>
        </div>
      {/if}

      {#if error}
        <p role="alert" class="text-xs text-red-300" data-testid="assistant-error">{error}</p>
      {/if}
    </div>

    {#if summaryOpen}
      <AutonomySummaryPanel {summary} loading={summaryLoading} error={summaryError} onClose={() => (summaryOpen = false)}
        onRefresh={refreshDiffs} refreshing={summaryRefreshing} onRestore={askRestore} {restoring} {restoreError}
        {restorePlans} {applyingIds} notes={reviewNotes} onPlanUpdate={onCardUpdate} onPlanApplied={onCardApplied}
        onPlanNote={onCardNote} {onApplyStart} {onApplyEnd} />
    {/if}

    {#if plan}
      <section
        bind:this={planElement}
        tabindex="-1"
        aria-labelledby="assistant-plan-heading"
        class="max-h-[55%] shrink-0 overflow-y-auto border-t border-gray-800 bg-gray-950/60 px-3 py-2 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
        data-testid="assistant-plan"
        data-status={plan.status}
        data-kind={plan.kind}
      >
        <div class="flex items-start justify-between gap-2">
          <h3 id="assistant-plan-heading" class="text-xs font-semibold text-gray-100">
            {#if plan.kind === 'layout'}Proposed layout changes: {planLabName(plan)}{:else if plan.kind === 'edit'}Proposed lab changes: {planLabName(plan)}{:else}Proposed lab: {planLabName(plan)}{/if}
          </h3>
          {#if plan.status === 'proposed'}
            <span class={`shrink-0 text-[11px] ${planUsable ? 'text-gray-400' : 'text-amber-300'}`} data-testid="assistant-plan-expiry">
              {#if plan.stale || revisionStale}Stale{:else if expiresLeft === 0}Expired{:else}Expires in {formatCountdown(expiresLeft)}{/if}
            </span>
          {/if}
        </div>
        <p class="mt-1 break-all text-[11px] text-gray-300" data-testid="assistant-plan-target">
          {planTargetPath(plan)}{#if plan.kind !== 'build'}{' · reviewed at revision '}{plan.lab.revision}{/if}
        </p>

        {#if plan.kind === 'edit' && plan.preview.destructive && plan.status === 'proposed'}
          <p role="note" class="mt-1 rounded-md border border-red-500/40 bg-red-500/10 px-2 py-1 text-[11px] text-red-200" data-testid="assistant-plan-destructive">
            This plan removes objects from the lab. Check every line starting with “-” before confirming.
          </p>
        {/if}

        {#if revisionStale && plan.status === 'proposed'}
          <p role="status" class="mt-1 text-[11px] text-amber-200" data-testid="assistant-plan-stale-revision">
            The lab changed after this plan was reviewed (now at revision {labRevision}). Check it again before applying.
          </p>
        {/if}
        {#if plan.errors.length}
          <ul class="mt-1 list-disc pl-4 text-[11px] text-amber-200" data-testid="assistant-plan-errors">
            {#each plan.errors as entry, index (index)}
              <li>{describeDesignErrors([entry])}</li>
            {/each}
          </ul>
        {/if}

        <!-- A scrollable region must be focusable so keyboard users can scroll the diff. -->
        <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
        <div
          role="region"
          aria-label={plan.kind === 'layout'
            ? 'Text diff of the proposed layout changes'
            : plan.kind === 'edit'
              ? 'Text diff of the proposed lab changes'
              : 'Text diff of the proposed lab'}
          tabindex="0"
          class="mt-2 max-h-40 overflow-auto rounded-md border border-gray-800 bg-gray-950 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
          data-testid="assistant-plan-text"
        ><pre class="p-2 font-mono text-[11px] leading-relaxed text-gray-200">{plan.preview.text}</pre></div>

        {#if confirming}
          <div role="group" aria-labelledby="assistant-confirm-heading" class="mt-2 rounded-md border border-blue-500/40 bg-blue-500/10 p-2" data-testid="assistant-confirm">
            <p id="assistant-confirm-heading" class="text-xs text-blue-100">{describePlanEffects(plan)}</p>
            <div class="mt-2 flex flex-wrap justify-end gap-2">
              <button type="button" class={buttonClass} on:click={() => (confirming = false)} disabled={applying} data-testid="assistant-confirm-back">Back</button>
              <button type="button" bind:this={confirmButton} class={primaryButtonClass} on:click={apply} disabled={applying || !planUsable} data-testid="assistant-confirm-apply">
                {applying ? 'Applying…' : confirmLabel(plan.kind, plan.kind === 'edit' && plan.preview.destructive)}
              </button>
            </div>
          </div>
        {:else if applied}
          <p role="status" class="mt-2 text-xs text-emerald-300" data-testid="assistant-applied">
            {#if applied.kind === 'layout'}
              Layout updated: revision {plan.kind === 'layout' ? plan.lab.revision : ''} → {applied.layout.revision}{applied.replayed ? ' (already saved by an earlier confirmation)' : ''}.
            {:else if applied.kind === 'edit'}
              Lab updated: revision {applied.edit.base_revision} → {applied.edit.revision}{applied.replayed ? ' (already saved by an earlier confirmation)' : ''}.
            {:else}
              Lab created at {applied.build.lab.path}{applied.replayed ? ' (already created by an earlier confirmation)' : ''}. Nodes are stopped.
            {/if}
          </p>
          <div class="mt-2 flex flex-wrap justify-end gap-2">
            <button type="button" class={primaryButtonClass} on:click={finishApplied} data-testid="assistant-finish">
              {applied.kind === 'build' ? 'Open the new lab' : 'Done'}
            </button>
          </div>
        {:else if plan.status === 'proposed'}
          <div class="mt-2 flex flex-wrap justify-end gap-2">
            <button type="button" class={buttonClass} title="Bring the proposed changes into view" on:click={onShowPlan} data-testid="assistant-show-plan">
              <LocateFixed class="h-3.5 w-3.5" aria-hidden="true" />Show on canvas
            </button>
            <button type="button" class={buttonClass} title="Check the plan against the server as it is now" on:click={refresh} disabled={refreshing || applying} data-testid="assistant-refresh">
              <RefreshCw class={`h-3.5 w-3.5 ${refreshing ? 'animate-spin' : ''}`} aria-hidden="true" />Check again
            </button>
            <button type="button" class={buttonClass} title="Discard the proposal; nothing was changed" on:click={discard} disabled={applying} data-testid="assistant-discard">
              <Trash2 class="h-3.5 w-3.5" aria-hidden="true" />Discard
            </button>
            <button type="button" class={primaryButtonClass} on:click={askApply} disabled={!planUsable} data-testid="assistant-apply">
              Apply plan
            </button>
          </div>
        {/if}
        {#if applyError}
          <p role="alert" class="mt-2 text-xs text-red-300" data-testid="assistant-apply-error">{applyError}</p>
        {/if}
      </section>
    {/if}

    {#if askedAbout && !running && !error && messages.length && messages[messages.length - 1].role === 'assistant'}
      <div class="flex shrink-0 flex-wrap items-center gap-2 border-t border-gray-800 px-3 py-2" data-testid="assistant-follow-ups">
        {#if tasksEditable}
          <button
            type="button"
            class={buttonClass}
            disabled={!allowedModes.includes('review') || !status.can_send}
            title={allowedModes.includes('review') ? 'Ask for guided tasks you approve before they are saved' : 'Needs Review mode, which is not available to you'}
            on:click={() => followUp(DRAFT_TASKS_TEXT, true)}
            data-testid="assistant-draft-tasks"
          >Draft lab tasks from this</button>
        {/if}
        <button
          type="button"
          class={buttonClass}
          disabled={!status.can_send}
          title="Ask for a console snippet; nothing is saved or run"
          on:click={() => followUp(DRAFT_SNIPPET_TEXT, false)}
          data-testid="assistant-draft-snippet"
        >Draft a snippet</button>
      </div>
    {/if}

    <form class="shrink-0 border-t border-gray-800 p-2" on:submit|preventDefault={() => send()} data-testid="assistant-form">
      {#if attachment}
        <div class="mb-1.5 flex items-center" data-testid="assistant-attachment">
          <span class="inline-flex max-w-full items-center gap-1 rounded-full border border-gray-700 bg-gray-950 py-0.5 pl-2 pr-1 text-[11px] text-gray-200">
            <Paperclip class="h-3 w-3 shrink-0" aria-hidden="true" />
            <span class="min-w-0 truncate" title={attachment.label}>{attachment.label}</span>
            <button
              type="button"
              class="rounded-full p-0.5 text-gray-400 hover:text-white focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
              aria-label={`Remove attachment: ${attachment.label}`}
              on:click={() => (attachment = null)}
              data-testid="assistant-attachment-remove"
            ><X class="h-3 w-3" aria-hidden="true" /></button>
          </span>
        </div>
      {/if}
      <label for="assistant-input" class="sr-only">Ask the lab assistant</label>
      <textarea
        id="assistant-input"
        bind:this={inputElement}
        bind:value={draft}
        rows="3"
        maxlength={status.limits.max_request_chars}
        placeholder={status.can_send || running
          ? (mode === 'autonomous' && grantHere ? 'Ask for a change to this lab…' : 'Describe the lab you need…')
          : describeBlockedReason(status.blocked_reason)}
        disabled={!status.can_send && !running}
        aria-describedby={enterToSend ? 'assistant-enter-hint' : undefined}
        on:keydown={handleInputKeydown}
        class="w-full resize-none rounded-md border border-gray-700 bg-gray-950 px-2 py-1.5 text-xs text-gray-100 outline-none focus:border-blue-500 disabled:cursor-not-allowed disabled:opacity-60"
        data-testid="assistant-input"
      ></textarea>
      {#if enterToSend}
        <p id="assistant-enter-hint" class="mt-1 text-[10px] text-gray-400" data-testid="assistant-enter-hint">
          Enter to send, Shift+Enter for newline
        </p>
      {/if}
      <div class="mt-1.5 flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-x-2.5 gap-y-1">
          <span class="text-[10px] text-gray-400" data-testid="assistant-counter">{draft.length} / {status.limits.max_request_chars}</span>
          <label
            class="inline-flex cursor-pointer select-none items-center gap-1 text-[10px] text-gray-400 hover:text-gray-200"
            title="Enter to send, Shift+Enter for newline (Ctrl+Enter always sends)"
          >
            <input
              type="checkbox"
              bind:checked={enterToSend}
              on:change={handleEnterToSendChange}
              aria-label="Enter to send"
              class="h-3 w-3 rounded border-gray-700 bg-gray-950 accent-blue-500 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
              data-testid="assistant-enter-to-send"
            />
            <span>Enter to send</span>
          </label>
        </div>
        <div class="flex gap-2">
          {#if conversation && !running && !applied}
            {#if grantHere}
              <span class="self-center text-[10px] text-amber-200" id="assistant-new-blocked" data-testid="assistant-new-blocked">Stop Autonomous mode first</span>
            {/if}
            <button type="button" class={buttonClass} on:click={startOver} disabled={grantHere}
              aria-describedby={grantHere ? 'assistant-new-blocked' : undefined} data-testid="assistant-new">New conversation</button>
          {/if}
          {#if running}
            <button type="button" class="inline-flex items-center gap-1.5 rounded-md border border-red-500/60 bg-red-500/15 px-3 py-1.5 text-xs font-medium text-red-100 hover:bg-red-500/25 disabled:opacity-40"
              aria-label="Stop the assistant" title="Stop this answer"
              on:click={cancel} disabled={cancelling} data-testid="assistant-cancel">
              <CircleStop class="h-3.5 w-3.5" aria-hidden="true" />{cancelling ? 'Stopping…' : 'Stop'}
            </button>
          {:else}
            <button type="submit" class={primaryButtonClass} disabled={!canSend} data-testid="assistant-send">Send</button>
          {/if}
        </div>
      </div>
    </form>
    </div>
  {/if}
</section>

{#if dialogOpen && labId}
  <AutonomyDialog
    labName={labName}
    labPath={labId}
    caps={autonomyCaps}
    busy={dialogBusy}
    error={dialogError}
    onCancel={closeDialog}
    onConfirm={confirmGrant}
  />
{/if}
