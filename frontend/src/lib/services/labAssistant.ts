/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Lab assistant (#438): the typed client of `/api/lab-assistant`, its event
 * stream and the presentation helpers the panel and canvas overlay share.
 *
 * Everything here talks to the same-origin API and trusts only what the
 * server hands back: a plan is applied by id, never by content, and the model
 * endpoint is named by the server's status response — no function takes a URL
 * for it.
 */

import { apiRequest, ApiError } from '$lib/api';
import type { Task } from '$lib/services/labTasks';

// ---------------------------------------------------------------------------
// Types (wire shapes)
// ---------------------------------------------------------------------------

export type AssistantUsage = {
  limit: number;
  used: number;
  reserved: number;
  remaining: number | null;
  unlimited: boolean;
};

export type AssistantLimits = {
  max_request_chars: number;
  max_turns_per_conversation: number;
  max_active_per_user: number;
};

export type AssistantTarget =
  | { kind: 'none' }
  | { kind: 'lab'; path: string; name?: string; revision?: number };

/** What the assistant may do in one turn: read only, or also request changes for approval. */
export type AssistantMode = 'observe' | 'review' | 'autonomous';

export type AssistantToolsStatus = {
  enabled: boolean;
  /** The modes this user may pick (review only when allowed to this role). */
  modes: AssistantMode[];
  max_tool_calls: number;
  /** Admin caps for Autonomous mode (#563); absent on a server without it. */
  autonomy?: AssistantAutonomyStatus;
  /** The assistant's console tools are on (check my work needs them). */
  console?: boolean;
  /** The server confirmed that the current provider and model refuse tool calls (#624). Absent on an older server. */
  provider_rejects_tools?: boolean;
  /** The one plain message for it, with no provider detail: shown to every user as a banner. */
  provider_rejects_tools_message?: string | null;
};

export type AssistantAutonomyStatus = {
  enabled: boolean;
  max_minutes: number;
  max_plans: number;
  max_config_lines: number;
  /** Console configuration is available in Autonomous mode. */
  console_config: boolean;
};

export type AssistantStatus = {
  enabled: boolean;
  configured: boolean;
  /** Endpoint and model for administrators (#625); a generic label for everyone else. */
  provider: { url: string; model: string } | { label: string } | null;
  usage: AssistantUsage | null;
  active_requests: number;
  limits: AssistantLimits;
  can_send: boolean;
  blocked_reason: string | null;
  target: AssistantTarget | null;
  /** Absent on a server without tool calling. */
  tools?: AssistantToolsStatus;
  /** Autonomous mode (#563): the caller's live session, wherever it is, so its banner and Stop are always shown. */
  autonomy_grant?: AutonomyGrant | null;
};

export type AssistantDesignError = { loc?: (string | number)[]; message: string };

export type AssistantTurnStatus = 'running' | 'succeeded' | 'failed' | 'cancelled';

export type AssistantTurnUsage = {
  prompt_tokens: number;
  completion_tokens: number;
  total: number;
  estimated: boolean;
};

export type AssistantStepStatus = 'running' | 'ok' | 'error' | 'refused' | 'cancelled';

/** One tool call of a turn, in plain words with the raw details behind it. */
export type AssistantStep = {
  id: string;
  tool: string;
  label: string;
  status: AssistantStepStatus;
  summary: string | null;
  /** Absent on the compact steps stored with a reply; only live steps carry it. */
  detail?: { args: Record<string, unknown> | null; result_preview: string | null } | null;
  /** The plan this step stored (a proposal or a request awaiting approval). */
  plan_id?: string | null;
  plan_kind?: AssistantPlanKind | null;
  /** Autonomous mode (#563): the server applied this step's plan without asking. */
  applied_by?: 'autonomy' | null;
  /** A valid snippet definition the assistant drafted (``draft_snippet``). Nothing was saved or run. */
  draft?: AssistantSnippetDraft | null;
};

/** A snippet the assistant drafted: its YAML, which the server checked, and the id and name it declares. */
export type AssistantSnippetDraft = { yaml: string; id: string; name: string };

/** Something the user should know about how this answer is produced. */
export type AssistantNotice = { reason: string; message: string };

export type AssistantTurn = {
  id: string;
  conversation_id: string;
  status: AssistantTurnStatus;
  reason: string | null;
  message: string | null;
  reply: string | null;
  plan_id: string | null;
  design_error: AssistantDesignError[] | null;
  usage: AssistantTurnUsage | null;
  created_at: string | null;
  finished_at: string | null;
  /** The tool calls so far; absent on a server without tool calling. */
  steps?: AssistantStep[];
  /** What the assistant could do in this turn. */
  mode?: AssistantMode;
  /** Every plan stored this turn, proposals included. */
  plan_ids?: string[];
};

export type AssistantMessage = {
  id: string;
  role: 'user' | 'assistant';
  text: string;
  at: string | null;
  design_error?: AssistantDesignError[];
  /** Server-written lines about this reply (#581): ``no_request_created`` is a plain fact, ``unverified_claim`` a warning. */
  notices?: AssistantNotice[];
  /** What the assistant did for this reply, compact (no raw details). */
  steps?: AssistantStep[];
};

export type AssistantEndpoint = { node_id?: number; interface_index?: number; network_id?: number };

export type AssistantPlanNode = {
  id: number;
  ref: string | null;
  name: string;
  type: string;
  template: string;
  image: string;
  cpu: number;
  ram: number;
  left: number;
  top: number;
  interface_count: number;
  interfaces: { index: number; name: string }[];
};

export type AssistantPlanNetwork = {
  id: number;
  ref: string | null;
  name: string;
  type: string;
  left: number;
  top: number;
  implicit: boolean;
};

export type AssistantPlanLink = {
  id: string;
  /** Stored link records behind this connection (two for a node-to-node link). */
  ids: string[];
  ref: string | null;
  from: AssistantEndpoint;
  to: AssistantEndpoint;
  /** Hidden bridge of a node-to-node connection. */
  via?: number;
  label: string;
};

export type AssistantTopology = {
  nodes: AssistantPlanNode[];
  networks: AssistantPlanNetwork[];
  links: AssistantPlanLink[];
};

export type AssistantPlanStatus =
  | 'proposed'
  | 'applying'
  | 'applied'
  | 'failed'
  | 'discarded'
  | 'superseded'
  | 'expired';

/** One existing object and the position the plan gives it. */
export type AssistantPosition = { id: number; left: number; top: number };

export type AssistantPositions = {
  nodes: AssistantPosition[];
  networks: AssistantPosition[];
};

/** Where a moved object is now and where the plan puts it. */
export type AssistantMove = {
  id: number;
  name: string;
  from: { left: number; top: number };
  to: { left: number; top: number };
};

export type AssistantPlanTarget =
  | { kind: 'new_lab'; path: string; filename: string; name: string }
  | { kind: 'lab'; path: string; name: string; lab_id: string; revision: number };

export interface AssistantBuildPreview {
  kind: 'build';
  target: { kind: 'new_lab'; path: string; filename: string; name: string };
  lab: { name: string; description: string; body: string };
  topology: AssistantTopology;
  diff: {
    adds: {
      nodes: { id: number; ref: string | null; name: string; type: string; template: string; image: string }[];
      networks: { id: number; ref: string | null; name: string; type: string }[];
      links: { id: string; ids: string[]; ref: string | null; label: string }[];
    };
    removes: { nodes: unknown[]; networks: unknown[]; links: unknown[] };
    changes: unknown[];
  };
  resources: { cpu: number; ram_mb: number };
  /** The server-written text diff: the accessible form of the review. */
  text: string;
}

export interface AssistantLayoutPreview {
  kind: 'layout';
  target: { kind: 'lab'; path: string; name: string; lab_id: string; revision: number };
  moves: { nodes: AssistantMove[]; networks: AssistantMove[] };
  /** Objects the proposal named at the position they already have. */
  unchanged: { kind: string; id: number; name: string }[];
  /** The server-written before/after: the accessible form of the review. */
  text: string;
}

/** A node an edit plan adds or removes. */
export type AssistantEditNode = {
  id: number;
  ref?: string | null;
  name: string;
  type: string;
  template: string;
  image: string;
  cpu: number;
  ram: number;
  left: number;
  top: number;
  interface_count: number;
};

export type AssistantEditNetwork = {
  id: number;
  ref?: string | null;
  name: string;
  type: string;
  left: number;
  top: number;
  /** The hidden bridge behind a node-to-node connection. */
  implicit?: boolean;
};

/** One side of a connection an edit plan adds or removes. */
export type AssistantEditEnd = {
  kind: 'node' | 'network';
  id: number;
  name: string;
  /** Added by this plan. */
  new: boolean;
  left: number;
  top: number;
  interface_index: number | null;
  label: string;
  implicit: boolean;
};

export type AssistantEditLink = {
  id: string;
  ids?: string[];
  ref?: string | null;
  from: AssistantEditEnd;
  to: AssistantEditEnd;
  label: string;
};

export type AssistantEditRename = {
  kind: 'node' | 'network';
  id: number;
  from: string | null;
  to: string;
  left: number;
  top: number;
};

export type AssistantEditObjects = {
  nodes: AssistantEditNode[];
  networks: AssistantEditNetwork[];
  links: AssistantEditLink[];
};

/** One node setting an edit changes. */
export type AssistantSettingChange = { node_id: number; node: string; field: string; before: unknown; after: unknown };

/** One interface setting an edit changes. */
export type AssistantInterfaceChange = {
  node_id: number;
  node: string;
  index: number;
  field: string;
  before: unknown;
  after: unknown;
};

/** A running node whose change only takes effect after a restart. */
export type AssistantRestartRequired = { node_id: number; node: string; fields: string[] };

export interface AssistantEditPreview {
  kind: 'edit';
  target: { kind: 'lab'; path: string; name: string; lab_id: string; revision: number };
  diff: {
    added: AssistantEditObjects;
    removed: AssistantEditObjects;
    renamed: AssistantEditRename[];
    changed?: AssistantSettingChange[];
    interfaces_changed?: AssistantInterfaceChange[];
    restart_required?: AssistantRestartRequired[];
  };
  /** One line saying what the change does (review plans). */
  summary?: string;
  /** True when the plan removes anything. */
  destructive: boolean;
  resources: { cpu: number; ram_mb: number };
  lab_resources: { cpu: number; ram_mb: number };
  /** The server-written diff: the accessible form of the review. */
  text: string;
}

export type AssistantPlanKind =
  | 'build'
  | 'layout'
  | 'edit'
  | 'lifecycle'
  | 'link'
  | 'node_remove'
  | 'console_config'
  | 'tasks'
  | 'console_restore';

/** What a finished review plan stored: its message, or the reason it failed. */
export type AssistantPlanResult = {
  message?: string;
  reason?: string;
  status?: string;
  revision?: number;
  base_revision?: number;
  [key: string]: unknown;
};

interface AssistantPlanBase {
  id: string;
  conversation_id: string;
  status: AssistantPlanStatus;
  stale: boolean;
  errors: AssistantDesignError[];
  valid: boolean;
  /** A save ended without an answer; applying again returns or completes it, once. */
  recovery?: boolean;
  created_at: string | null;
  expires_at: string | null;
  expires_in: number;
  /** True for a change the assistant requested in review mode (approved inline). */
  review?: boolean;
  /** Who applied the plan (#563): the Autonomous grant or the user. */
  applied_by?: 'autonomy' | 'user' | null;
  /** Why an Autonomous turn left this plan as a card for the user. */
  autonomy_reason?: string | null;
  /** External networks applying the plan would connect the lab to; empty when none (every kind). */
  attaches_external?: { network_id: number | string; name: string; type: string }[];
  destructive?: boolean;
  /** Applying needs `{"confirm": true}`: the plan deletes data. */
  confirm_required?: boolean;
  /** The stored outcome of a review plan once applied or failed. */
  result?: AssistantPlanResult | null;
  /** What the server binds the approval to besides the revision; sent back on apply when present. */
  binding_version?: number | null;
}

/** A complete new lab, exactly as the build operation accepted it. */
export interface AssistantBuildPlan extends AssistantPlanBase {
  kind: 'build';
  design: Record<string, unknown>;
  positions: null;
  lab: null;
  preview: AssistantBuildPreview;
}

/** Positions in the open lab, pinned to that lab's identity and revision. */
export interface AssistantLayoutPlan extends AssistantPlanBase {
  kind: 'layout';
  design: null;
  positions: AssistantPositions;
  lab: { path: string; name: string | null; lab_id: string; revision: number };
  preview: AssistantLayoutPreview;
}

/** Additions, renames and removals in the open lab, bound to its identity and revision. */
export interface AssistantEditPlan extends AssistantPlanBase {
  kind: 'edit';
  /** The exact edit batch the server will save. */
  design: Record<string, unknown>;
  positions: null;
  lab: { path: string; name: string | null; lab_id: string; revision: number };
  preview: AssistantEditPreview;
}

/** The proposals: a new lab, positions or additions and removals the user reviews on the canvas. */
export type AssistantPlan = AssistantBuildPlan | AssistantLayoutPlan | AssistantEditPlan;

export type AssistantLifecycleState = 'running' | 'stopped' | 'starting' | 'unknown';

type AssistantReviewTarget = { kind: 'lab'; path: string; name: string; lab_id: string; revision: number };

export interface AssistantLifecyclePreview {
  kind: 'lifecycle';
  target: AssistantReviewTarget;
  text: string;
  summary: string;
  destructive: boolean;
  operation: 'start' | 'stop' | 'wipe';
  diff: { node_id: number; node: string; from_state: AssistantLifecycleState; to_state: AssistantLifecycleState }[];
}

/** The impairment settings of one link endpoint. */
export type AssistantLinkSettings = {
  up: boolean | null;
  delay_ms: number | null;
  jitter_ms: number | null;
  loss_pct: number | null;
  bandwidth_kbps: number | null;
};

export interface AssistantLinkPreview {
  kind: 'link';
  target: AssistantReviewTarget;
  text: string;
  summary: string;
  destructive: boolean;
  diff: {
    link_id: string;
    interface: { node_id: number; interface_index: number; label: string };
    before: AssistantLinkSettings;
    after: AssistantLinkSettings;
  };
}

export interface AssistantNodeRemovePreview {
  kind: 'node_remove';
  target: AssistantReviewTarget;
  text: string;
  summary: string;
  destructive: boolean;
  diff: {
    node: AssistantEditNode;
    links: { id: string; label: string }[];
    disk_state_deleted: boolean;
  };
}

/** Configuration lines typed on a node's console, or a save of its configuration (no lines). */
export interface AssistantConsoleConfigPreview {
  kind: 'console_config';
  target: AssistantReviewTarget;
  text: string;
  summary: string;
  destructive: boolean;
  changes_device: boolean;
  /** A practice fault (#564): the card names the exercise and keeps the lines behind a toggle. */
  fault?: boolean;
  diff: {
    node: { node_id: number; name: string };
    profile: { id: string; name: string };
    /** Exactly as they will be typed; `first-word [redacted]` once the plan has ended. */
    lines: { index: number; line: string }[];
    /** A practice fault's title, and the checks that tell it is fixed (shown only behind the spoiler toggle). */
    fault?: {
      title: string;
      checks: number;
      check_list?: {
        node_id: number;
        node: string;
        command: string;
        match: 'all' | 'any';
        expect: { pattern: string; present: boolean }[];
      }[];
    };
    save: boolean;
    apply_mode: 'line_by_line' | 'commit';
    /** How this platform applies the lines, in words. */
    note: string;
    /** The device prompt the lines were checked against, when known. */
    prompt: string | null;
    /** False when the device on the console was not confirmed to be this node. */
    device_confirmed?: boolean;
    /** The device name the console showed, and how it was learned. */
    host?: string | null;
    device_source?: string | null;
  };
}

/**
 * Put a node's configuration back to its Autonomous snapshot (#563): asked for by the user from the change
 * summary, applied only with their second confirmation.
 */
export interface AssistantConsoleRestorePreview {
  kind: 'console_restore';
  target: AssistantReviewTarget;
  text: string;
  summary: string;
  destructive: boolean;
  changes_device: boolean;
  diff: {
    node: { node_id: number; name: string };
    profile: { id: string; name: string };
    /** When the snapshot was taken (epoch seconds), and the checkpoint file on the device it restores. */
    taken_at: number;
    checkpoint_file: string;
    save: false;
    /** What the restore leaves of the startup configuration, in plain words, supplied by the server (#602). */
    startup_note?: string;
    /** Restoring a practice fault (#564): back to the checkpoint saved right before it was typed. */
    fault?: { fault_id: string; title: string };
  };
}

/** A configuration diff of two redacted exports: unified text, line counts, and whether it was cut. */
export type AutonomyConfigDiff = { unified: string; added: number; removed: number; truncated: boolean };

export type AssistantConsoleLineStatus = 'ok' | 'error' | 'unknown' | 'not_sent';

/** What a console configuration run did, with the device's answers redacted. */
export type AssistantConsoleConfigResult = {
  status: 'applied' | 'failed' | 'pending';
  reason?: string | null;
  message?: string;
  committed?: boolean | null;
  saved?: boolean | null;
  rolled_back?: boolean | null;
  discarded?: boolean | null;
  run_id?: string | null;
  via?: 'shared' | 'headless' | null;
  prompt?: string | null;
  unresolved_settings?: string[];
  lines: { index: number; line: string; status: AssistantConsoleLineStatus; output?: string }[];
  counts?: { lines: number; ok: number; error: number; unknown: number; not_sent: number };
};

interface AssistantReviewPlanBase extends AssistantPlanBase {
  design: Record<string, unknown> | null;
  positions: null;
  lab: { path: string; name: string | null; lab_id: string; revision: number };
  review: true;
}

export interface AssistantLifecyclePlan extends AssistantReviewPlanBase {
  kind: 'lifecycle';
  preview: AssistantLifecyclePreview;
}

export interface AssistantLinkPlan extends AssistantReviewPlanBase {
  kind: 'link';
  preview: AssistantLinkPreview;
}

export interface AssistantNodeRemovePlan extends AssistantReviewPlanBase {
  kind: 'node_remove';
  preview: AssistantNodeRemovePreview;
}

export interface AssistantConsoleConfigPlan extends AssistantReviewPlanBase {
  kind: 'console_config';
  preview: AssistantConsoleConfigPreview;
}

/** A new guided task list for the open lab: the before and after, with every hint. */
export interface AssistantTasksPreview {
  kind: 'tasks';
  target: AssistantReviewTarget;
  text: string;
  summary: string;
  destructive: boolean;
  diff: { before: Task[]; after: Task[] };
}

export interface AssistantTasksPlan extends AssistantReviewPlanBase {
  kind: 'tasks';
  preview: AssistantTasksPreview;
}

export interface AssistantConsoleRestorePlan extends AssistantReviewPlanBase {
  kind: 'console_restore';
  preview: AssistantConsoleRestorePreview;
}

/** A plan the plan endpoints can return: a proposal or a request awaiting approval. */
export type AssistantAnyPlan =
  | AssistantPlan
  | AssistantLifecyclePlan
  | AssistantLinkPlan
  | AssistantNodeRemovePlan
  | AssistantConsoleConfigPlan
  | AssistantTasksPlan
  | AssistantConsoleRestorePlan;

export type AssistantConversation = {
  id: string;
  target: AssistantTarget;
  messages: AssistantMessage[];
  /** The single pending proposal. */
  plan: AssistantPlan | null;
  /** Every request awaiting (or past) approval, oldest first. */
  plans?: AssistantAnyPlan[];
  /** The mode of the last turn the server accepted. */
  mode?: AssistantMode;
  /** The Autonomous grant of this conversation, if any (#563). */
  autonomy?: AutonomyGrant | null;
  active_turn_id: string | null;
  turns_used: number;
  max_turns: number;
  usage: AssistantUsage;
  limits: AssistantLimits;
};

export type AssistantBuildResult = {
  mode: string;
  lab: { id: string | null; filename: string; path: string };
  revision: number | null;
  refs: { nodes: Record<string, number>; networks: Record<string, number>; links: Record<string, string[]> };
  resources: { cpu: number; ram_mb: number };
  provisioning: string;
  replayed: boolean;
};

export type AssistantLayoutResult = {
  revision: number;
  node_ids: number[];
  network_ids: number[];
};

export interface AssistantBuildApplyResult {
  plan_id: string;
  kind: 'build';
  replayed: boolean;
  build: AssistantBuildResult;
}

export interface AssistantLayoutApplyResult {
  plan_id: string;
  kind: 'layout';
  replayed: boolean;
  layout: AssistantLayoutResult;
}

export interface AssistantEditApplyResult {
  plan_id: string;
  kind: 'edit';
  replayed: boolean;
  edit: { revision: number; base_revision: number };
}

export type AssistantApplyResult =
  | AssistantBuildApplyResult
  | AssistantLayoutApplyResult
  | AssistantEditApplyResult;

export interface AssistantLifecycleApplyResult {
  plan_id: string;
  kind: 'lifecycle';
  replayed: boolean;
  lifecycle: AssistantPlanResult;
}

export interface AssistantLinkApplyResult {
  plan_id: string;
  kind: 'link';
  replayed: boolean;
  link: AssistantPlanResult;
}

export interface AssistantNodeRemoveApplyResult {
  plan_id: string;
  kind: 'node_remove';
  replayed: boolean;
  node_remove: AssistantPlanResult;
}

export interface AssistantConsoleConfigApplyResult {
  plan_id: string;
  kind: 'console_config';
  replayed: boolean;
  console_config: AssistantPlanResult;
}

export interface AssistantTasksApplyResult {
  plan_id: string;
  kind: 'tasks';
  replayed: boolean;
  tasks: { revision: number; tasks: number; steps: number };
}

export interface AssistantConsoleRestoreApplyResult {
  plan_id: string;
  kind: 'console_restore';
  replayed: boolean;
  console_restore: AssistantPlanResult;
}

/** What applying any plan answers, requests awaiting approval included. */
export type AssistantAnyApplyResult =
  | AssistantApplyResult
  | AssistantLifecycleApplyResult
  | AssistantLinkApplyResult
  | AssistantNodeRemoveApplyResult
  | AssistantConsoleConfigApplyResult
  | AssistantTasksApplyResult
  | AssistantConsoleRestoreApplyResult;

export type AssistantTurnEventName =
  | 'accepted'
  | 'reset'
  | 'progress'
  | 'message'
  | 'plan'
  | 'design_error'
  | 'usage'
  | 'step'
  | 'notice'
  | 'open_console'
  | 'autonomy_summary'
  | 'done';

export type AssistantTurnEvent = {
  id: number | null;
  event: AssistantTurnEventName;
  data: unknown;
};

export type AssistantOpenConsoleEvent = {
  lab_id: string;
  node_id: number;
  console: 'primary' | 'second';
};

export type AutonomyGrantState = 'active' | 'stopped' | 'expired' | 'exhausted' | 'revoked';

/** The grant view of the server (§3 of the #563 contract). */
export type AutonomyGrant = {
  id: string;
  conversation_id: string;
  lab: { path: string; lab_id: string };
  state: AutonomyGrantState;
  end_reason: string | null;
  created_at: number;
  expires_at: number;
  expires_in: number;
  budgets: { max_plans: number; plans_applied: number; max_config_lines: number; lines_used: number };
  console_config: boolean;
};

export type AutonomySummaryPlan = {
  plan_id: string;
  kind: string;
  summary: string;
  applied_by: 'autonomy' | 'user' | null;
  outcome: 'applied' | 'applying' | 'failed' | 'stale' | 'awaiting_approval' | 'discarded' | 'expired' | 'unknown';
  reason: string | null;
  at: number | string | null;
};

export type AutonomyTopologyChange = {
  change: string;
  subject: string;
  before: unknown;
  after: unknown;
  plan_id: string;
  revert_hint: string | null;
};

/**
 * One node a console change was attempted on (#563): its snapshot, the diff between the snapshot and its latest
 * export (both redacted), and whether it can be restored from the checkpoint file on the device.
 */
export type AutonomySummaryNode = {
  node_id: number;
  name: string;
  profile_id: string;
  snapshot: 'taken' | 'none' | 'failed';
  /** Why there is no snapshot (failed or none). */
  reason: string | null;
  taken_at: number | null;
  checkpoint: boolean;
  /** The checkpoint file left on the device, when there is one. */
  checkpoint_file: string | null;
  saved_during_run: boolean;
  diff: AutonomyConfigDiff & {
    /** `hidden` (reason `practice_fault`): a practice fault on the node is active and unrevealed (#564). */
    status: 'ok' | 'not_refreshed' | 'unavailable' | 'hidden';
    reason: string | null;
    as_of: number | null;
  };
  restore: { available: boolean; reason: string | null };
};

export type AutonomySummary = {
  grant: AutonomyGrant;
  generated_at: number | string;
  counts: { plans_applied: number; lines_used: number; fallbacks: number };
  plans: AutonomySummaryPlan[];
  topology: AutonomyTopologyChange[];
  nodes: AutonomySummaryNode[];
};

export type AssistantProgress = { received_chars: number; elapsed_ms: number };

// ---------------------------------------------------------------------------
// API
// ---------------------------------------------------------------------------

const BASE = '/api/lab-assistant';

function idPath(id: string): string {
  if (!/^[0-9a-f]+$/.test(id)) throw new Error('Invalid assistant identifier.');
  return `/${id}`;
}

export async function loadLabAssistantStatus(lab: string | null, signal?: AbortSignal): Promise<AssistantStatus> {
  const params = new URLSearchParams();
  if (lab) params.set('lab', lab);
  const query = params.toString();
  const response = await apiRequest<AssistantStatus>(`${BASE}/status${query ? `?${query}` : ''}`, {
    signal,
    retry: 0,
    suppressToast: true
  });
  return response.data;
}

export type AssistantTurnContext =
  | { kind: 'hint'; task_id: number; step_id: number; level: 'nudge' | 'command' | 'solution'; confirm?: boolean }
  | { kind: 'console_output'; node_id: number }
  | { kind: 'recording'; recording_id: string };

/**
 * Something the user attached to the next request ("Ask about this output", "Summarize this recording"):
 * a chip in the panel. ``label`` is only for the chip; the request carries just the ids.
 */
export type AssistantAttachment =
  | { kind: 'console_output'; node_id: number; label: string }
  | { kind: 'recording'; recording_id: string; label: string };

/** What the panel is asked to open with: a draft, the attachment, and a number that tells a new ask from the last. */
export type AssistantRequest = { id: number; text: string; attachment: AssistantAttachment };

/** The turn context for an attachment: ids only, never the label or any text. */
export function attachmentContext(attachment: AssistantAttachment): AssistantTurnContext {
  return attachment.kind === 'console_output'
    ? { kind: 'console_output', node_id: attachment.node_id }
    : { kind: 'recording', recording_id: attachment.recording_id };
}

/** The request each action prefills. */
export const ASK_OUTPUT_TEXT = 'Explain this output.';
export const SUMMARIZE_RECORDING_TEXT = 'Summarize this recording.';
export const DRAFT_TASKS_TEXT = 'Draft lab tasks from this.';
export const DRAFT_SNIPPET_TEXT = 'Draft a console snippet from this.';

/** Why "Summarize with the assistant" cannot be used now, or an empty string. */
export function summarizeBlockedReason(status: AssistantStatus | null): string {
  if (!status?.enabled) return 'The lab assistant is off.';
  if (!status.tools?.enabled) return 'The assistant\u2019s tools are off, so it cannot read a recording.';
  return '';
}

/** Why "Ask the assistant about this output" cannot be used now, or an empty string. */
export function askOutputBlockedReason(status: AssistantStatus | null): string {
  if (!status?.enabled) return 'The lab assistant is off.';
  if (!status.tools?.enabled) return 'The assistant\u2019s tools are off, so it cannot read a console.';
  if (!status.tools?.console) return 'Needs the assistant\u2019s console tools, which an administrator has turned off.';
  return '';
}

export async function startAssistantTurn(body: {
  message: string;
  conversation_id?: string | null;
  lab?: string | null;
  /** What the assistant may do this turn; defaults to ``observe`` on the server. */
  mode?: AssistantMode;
  /** What the turn is about. The server reads the step, the screen or the recording itself: never any text. */
  context?: AssistantTurnContext;
}): Promise<AssistantTurn> {
  const response = await apiRequest<AssistantTurn>(`${BASE}/turns`, {
    method: 'POST',
    body,
    suppressToast: true
  });
  return response.data;
}

export async function loadAssistantTurn(turnId: string, signal?: AbortSignal): Promise<AssistantTurn> {
  const response = await apiRequest<AssistantTurn>(`${BASE}/turns${idPath(turnId)}`, {
    signal,
    retry: 0,
    suppressToast: true
  });
  return response.data;
}

export async function cancelAssistantTurn(turnId: string): Promise<AssistantTurn> {
  const response = await apiRequest<AssistantTurn>(`${BASE}/turns${idPath(turnId)}/cancel`, {
    method: 'POST',
    suppressToast: true
  });
  return response.data;
}

export async function loadAssistantConversation(
  conversationId: string,
  signal?: AbortSignal
): Promise<AssistantConversation> {
  const response = await apiRequest<AssistantConversation>(`${BASE}/conversations${idPath(conversationId)}`, {
    signal,
    retry: 0,
    suppressToast: true
  });
  return response.data;
}

export async function loadAssistantPlan<T extends AssistantAnyPlan = AssistantPlan>(
  planId: string,
  signal?: AbortSignal
): Promise<T> {
  const response = await apiRequest<T>(`${BASE}/plans${idPath(planId)}`, {
    signal,
    retry: 0,
    suppressToast: true
  });
  return response.data;
}

export async function refreshAssistantPlan<T extends AssistantAnyPlan = AssistantPlan>(planId: string): Promise<T> {
  const response = await apiRequest<T>(`${BASE}/plans${idPath(planId)}/refresh`, {
    method: 'POST',
    suppressToast: true
  });
  return response.data;
}

/**
 * Apply the server-stored plan. Nothing but its id is sent, with two guards a
 * request awaiting approval adds: the second confirmation of a plan that
 * deletes data (`confirm_required`), and the revision of the preview the user
 * approved (the server answers `plan_changed` when the plan moved on).
 */
export async function applyAssistantPlan<T extends AssistantAnyApplyResult = AssistantApplyResult>(
  planId: string,
  options?: { confirm?: boolean; revision?: number; binding_version?: number }
): Promise<T> {
  const body = {
    ...(options?.confirm ? { confirm: true } : {}),
    ...(typeof options?.revision === 'number' ? { revision: options.revision } : {}),
    ...(typeof options?.binding_version === 'number' ? { binding_version: options.binding_version } : {})
  };
  const response = await apiRequest<T>(`${BASE}/plans${idPath(planId)}/apply`, {
    method: 'POST',
    ...(Object.keys(body).length ? { body } : {}),
    suppressToast: true
  });
  return response.data;
}

/** Opt in to Autonomous mode for one lab: the server only grants it with `confirm: true`. */
export async function createAutonomyGrant(body: {
  lab: string;
  conversation_id?: string | null;
  minutes?: number;
  max_plans?: number;
  max_config_lines?: number;
}): Promise<{ grant: AutonomyGrant; conversation_id: string }> {
  const response = await apiRequest<{ grant: AutonomyGrant; conversation_id: string }>(`${BASE}/autonomy`, {
    method: 'POST',
    body: { ...body, confirm: true },
    suppressToast: true
  });
  return response.data;
}

export async function loadAutonomyGrant(grantId: string, signal?: AbortSignal): Promise<AutonomyGrant> {
  const response = await apiRequest<AutonomyGrant>(`${BASE}/autonomy${idPath(grantId)}`, {
    signal,
    retry: 0,
    suppressToast: true
  });
  return response.data;
}

export async function stopAutonomy(grantId: string): Promise<AutonomyGrant> {
  const response = await apiRequest<AutonomyGrant>(`${BASE}/autonomy${idPath(grantId)}/stop`, {
    method: 'POST',
    suppressToast: true
  });
  return response.data;
}

export async function loadAutonomySummary(grantId: string, signal?: AbortSignal): Promise<AutonomySummary> {
  const response = await apiRequest<AutonomySummary>(`${BASE}/autonomy${idPath(grantId)}/summary`, {
    signal,
    retry: 0,
    suppressToast: true
  });
  return response.data;
}

/** Export the nodes the session changed once more and read the summary with fresh diffs (#563). */
export async function refreshAutonomySummary(grantId: string): Promise<AutonomySummary> {
  const response = await apiRequest<AutonomySummary>(`${BASE}/autonomy${idPath(grantId)}/summary/refresh`, {
    method: 'POST',
    suppressToast: true
  });
  return response.data;
}

/** Ask to restore a node to its snapshot: the server answers with a plan that still needs a second confirmation. */
export async function requestNodeRestore(grantId: string, nodeId: number): Promise<AssistantConsoleRestorePlan> {
  if (!Number.isInteger(nodeId) || nodeId < 1) throw new Error('Invalid node.');
  const response = await apiRequest<{ plan: AssistantConsoleRestorePlan }>(
    `${BASE}/autonomy${idPath(grantId)}/nodes/${nodeId}/restore`,
    { method: 'POST', suppressToast: true }
  );
  return response.data.plan;
}

export async function discardAssistantPlan(planId: string): Promise<void> {
  await apiRequest(`${BASE}/plans${idPath(planId)}`, { method: 'DELETE', suppressToast: true });
}

// ---------------------------------------------------------------------------
// Event stream
// ---------------------------------------------------------------------------

export type AssistantEventHandlers = {
  onEvent: (event: AssistantTurnEvent) => void;
  /** The stream closed for good (refused or unreachable); the server will not retry. */
  onClosed: () => void;
};

export type EventSourceLike = {
  readyState: number;
  lastEventId: string;
  addEventListener: (type: string, listener: (event: MessageEvent) => void) => void;
  onerror: ((this: unknown, event: Event) => void) | null;
  close: () => void;
};

const EVENT_NAMES: AssistantTurnEventName[] = [
  'accepted',
  'reset',
  'progress',
  'message',
  'plan',
  'design_error',
  'usage',
  'step',
  'notice',
  'open_console',
  'autonomy_summary',
  'done'
];

function defaultEventSource(url: string): EventSourceLike {
  // Same origin: the session cookie rides along, no credential is ever in the URL.
  return new EventSource(url) as unknown as EventSourceLike;
}

/**
 * Follow one turn. The browser reconnects on its own and sends ``Last-Event-ID``,
 * so the server replays whatever was missed. Returns an unsubscribe function.
 */
export function subscribeAssistantTurn(
  turnId: string,
  handlers: AssistantEventHandlers,
  sourceFactory: (url: string) => EventSourceLike = defaultEventSource
): () => void {
  const source = sourceFactory(`${BASE}/turns${idPath(turnId)}/events`);
  let closed = false;
  let reported = false;
  for (const name of EVENT_NAMES) {
    source.addEventListener(name, (event) => {
      if (closed) return;
      handlers.onEvent({ id: Number(source.lastEventId) || null, event: name, data: parseEventData(event.data) });
    });
  }
  source.onerror = () => {
    // A refused stream (signed out, unknown turn) closes for good; a network
    // hiccup keeps ``CONNECTING`` and reconnects by itself.
    if (!closed && !reported && source.readyState === 2) {
      reported = true;
      handlers.onClosed();
    }
  };
  return () => {
    closed = true;
    source.close();
  };
}

function parseEventData(raw: string): unknown {
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

// ---------------------------------------------------------------------------
// Presentation
// ---------------------------------------------------------------------------

const BLOCKED_TEXT: Record<string, string> = {
  assistant_disabled: 'The lab assistant is turned off on this instance.',
  assistant_unconfigured: 'The lab assistant has no model endpoint configured.',
  usage_limit: 'You reached today’s assistant usage limit.',
  busy: 'You already have a request in progress.'
};

const TURN_FAILURE_TEXT: Record<string, string> = {
  cancelled: 'The request was cancelled.',
  usage_limit: 'You reached today’s assistant usage limit.',
  busy: 'The assistant is busy. Try again shortly.',
  timeout: 'The model did not answer in time.',
  bad_output: 'The model did not answer in the expected form. Try rephrasing the request.',
  output_limit: 'The model’s answer was too long. Ask for a smaller design.',
  provider_rejected: 'The model endpoint rejected the request. Ask an administrator to check the assistant settings.',
  provider_busy: 'The model endpoint is busy. Try again shortly.',
  provider_unreachable: 'The model endpoint could not be reached. Ask an administrator to check the assistant settings.',
  provider_error: 'The model endpoint reported an error. Try again shortly.',
  catalog_unavailable: 'The node catalog is unavailable. Try again shortly.',
  lab_not_found: 'The lab this conversation was about no longer exists.',
  access_denied: 'You may not open this lab.',
  internal_error: 'The request ended because of an unexpected server error.'
};

export function describeBlockedReason(reason: string | null): string {
  if (!reason) return '';
  return BLOCKED_TEXT[reason] ?? reason.replace(/_/g, ' ');
}

export function describeTurnFailure(turn: { reason: string | null; message: string | null }): string {
  return turn.message || TURN_FAILURE_TEXT[turn.reason ?? ''] || 'The request failed.';
}

/**
 * The steps with ``step`` applied: a step the stream already named is updated
 * where it stands (it moves from running to its outcome); a new one goes last.
 */
export function upsertStep(steps: AssistantStep[], step: AssistantStep): AssistantStep[] {
  const index = steps.findIndex((entry) => entry.id === step.id);
  if (index === -1) return [...steps, step];
  return steps.map((entry, position) => (position === index ? step : entry));
}

function isSnippetDraft(value: unknown): value is AssistantSnippetDraft {
  const draft = value as Partial<AssistantSnippetDraft> | null | undefined;
  return !!draft && typeof draft.yaml === 'string' && typeof draft.id === 'string' && typeof draft.name === 'string';
}

/** A ``step`` event's payload, or null when it is not shaped like one. */
export function stepFromEvent(data: unknown): AssistantStep | null {
  const step = (data as { step?: Partial<AssistantStep> } | null)?.step;
  if (!step || typeof step.id !== 'string' || typeof step.label !== 'string') return null;
  const status = step.status;
  if (
    status !== 'running' &&
    status !== 'ok' &&
    status !== 'error' &&
    status !== 'refused' &&
    status !== 'cancelled'
  )
    return null;
  return {
    id: step.id,
    tool: typeof step.tool === 'string' ? step.tool : '',
    label: step.label,
    status,
    summary: typeof step.summary === 'string' ? step.summary : null,
    detail: step.detail
      ? { args: step.detail.args ?? null, result_preview: step.detail.result_preview ?? null }
      : null,
    ...(typeof step.plan_id === 'string' && step.plan_id
      ? { plan_id: step.plan_id, plan_kind: (step.plan_kind as AssistantPlanKind | undefined) ?? null }
      : {}),
    ...(step.applied_by === 'autonomy' ? { applied_by: 'autonomy' as const } : {}),
    ...(isSnippetDraft(step.draft) ? { draft: { yaml: step.draft.yaml, id: step.draft.id, name: step.draft.name } } : {})
  };
}

/** A ``notice`` event's payload, or null when it is not shaped like one. */
export function noticeFromEvent(data: unknown): AssistantNotice | null {
  const notice = data as Partial<AssistantNotice> | null;
  if (!notice || typeof notice.message !== 'string' || !notice.message) return null;
  return { reason: typeof notice.reason === 'string' ? notice.reason : '', message: notice.message };
}

/** A reply's text without the lines the server appended to it: the panel shows them apart from the reply. */
export function replyText(message: Pick<AssistantMessage, 'text' | 'notices'>): string {
  let text = message.text;
  for (const notice of [...(message.notices ?? [])].reverse()) {
    if (text.endsWith(notice.message)) text = text.slice(0, text.length - notice.message.length).trimEnd();
  }
  return text;
}

/** The notice reason for a fallback after a confirmed refusal. */
export const TOOLS_UNSUPPORTED_REASON = 'tools_unsupported';

/** The notice reason for a fallback after an inconclusive probe. */
export const TOOLS_UNAVAILABLE_REASON = 'tools_unavailable_for_answer';

/** The notice reason of the plain line under a reply that created no change request. */
export const NO_REQUEST_REASON = 'no_request_created';

/** Notice reasons that belong to one reply: its message event carries them, so the panel does not list them again. */
export const REPLY_NOTICE_REASONS = [NO_REQUEST_REASON, 'unverified_claim'];

/** The words that carry a step's outcome, so colour is never the only signal. */
export const STEP_STATUS_TEXT: Record<AssistantStepStatus | 'interrupted', string> = {
  running: 'Running',
  ok: 'Done',
  error: 'Failed',
  refused: 'Not allowed',
  cancelled: 'Stopped',
  interrupted: 'Stopped'
};

export const READ_ONLY_HINT =
  'The assistant can read this lab, its nodes and logs. It cannot change anything without your review.';

export const MODE_LABELS: Record<AssistantMode, string> = { observe: 'Observe', review: 'Review', autonomous: 'Autonomous' };

export const MODE_HINTS: Record<AssistantMode, string> = {
  observe: 'The assistant reads this lab, its nodes and logs. It changes nothing.',
  review: 'Changes need your approval',
  autonomous: 'Changes are applied without asking, within a time and change budget'
};

/** The mode a conversation starts in, and the one a stored mode falls back to when it is not allowed. */
export function usableMode(wanted: AssistantMode | null | undefined, allowed: AssistantMode[]): AssistantMode {
  return wanted && allowed.includes(wanted) ? wanted : 'observe';
}

/** A plan the user approves inline under the step that requested it. */
export type AssistantReviewPlan =
  | AssistantEditPlan
  | AssistantLifecyclePlan
  | AssistantLinkPlan
  | AssistantNodeRemovePlan
  | AssistantConsoleConfigPlan
  | AssistantTasksPlan
  | AssistantConsoleRestorePlan;

/** A plan that has reached its end: nothing later may show it as waiting or running again. */
export function isTerminalPlanStatus(status: AssistantPlanStatus): boolean {
  return status === 'applied' || status === 'failed' || status === 'discarded' || status === 'expired' || status === 'superseded';
}

/** The run a finished console configuration plan stored, or null before one ran. */
export function consoleConfigRun(plan: AssistantConsoleConfigPlan): AssistantConsoleConfigResult | null {
  const result = plan.result as Partial<AssistantConsoleConfigResult> | null | undefined;
  return result && Array.isArray(result.lines) ? (result as AssistantConsoleConfigResult) : null;
}

/** A configuration line as a finished plan shows it: its first word, the rest redacted. */
export function redactedConfigLine(line: string): string {
  const words = line.trim().split(/\s+/);
  // A one-word line holds nothing to hide: it stays as it is, as on the server.
  return words.length <= 1 ? words[0] ?? '' : `${words[0]} [redacted]`;
}

/**
 * A configuration line as the words it is made of. The card puts a marker between them, so every
 * space is seen (a wrap can hide one, and a hyphen or a forced break looks the same with or
 * without it). A tab, which a profile never lets through, is shown as an arrow.
 */
export function configLineParts(line: string): string[] {
  return line.replace(/\t/g, '→').split(' ');
}

/** The words that name the console configuration tools, whose arguments hold the lines to type. */
export const CONSOLE_CONFIG_TOOLS = ['apply_console_config', 'save_node_config'];

/**
 * A step's arguments as shown: for a console configuration step only the line count and
 * the save choice, never the lines (the approval card shows those, and redacts them later).
 */
export function displayStepArgs(
  step: Pick<AssistantStep, 'tool' | 'plan_kind'>,
  args: Record<string, unknown> | null | undefined
): Record<string, unknown> | null {
  if (!args) return null;
  if (!CONSOLE_CONFIG_TOOLS.includes(step.tool) && step.plan_kind !== 'console_config') return args;
  const { lines, ...rest } = args;
  // The server already sends a count ("3 lines"); only a raw array of lines is replaced by one.
  return Array.isArray(lines) ? { ...rest, line_count: lines.length } : args;
}

/** A step's result preview as shown: withheld for a console configuration step, whose text holds the lines. */
export function displayStepResult(step: Pick<AssistantStep, 'tool' | 'plan_kind'>, preview: string | null): string | null {
  return CONSOLE_CONFIG_TOOLS.includes(step.tool) || step.plan_kind === 'console_config' ? null : preview;
}

export function isReviewPlan(plan: AssistantAnyPlan | null | undefined): plan is AssistantReviewPlan {
  return !!plan && plan.review === true;
}

/** `ram` is stored in MB; everything else is shown as the server stores it. */
export function formatSettingValue(field: string, value: unknown): string {
  if (value === null || value === undefined || value === '') return 'not set';
  if (typeof value === 'boolean') return value ? 'on' : 'off';
  if (field === 'ram' && typeof value === 'number') return `${value} MB`;
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

const LINK_FIELD_LABELS: Record<keyof AssistantLinkSettings, string> = {
  up: 'state',
  delay_ms: 'delay (ms)',
  jitter_ms: 'jitter (ms)',
  loss_pct: 'loss (%)',
  bandwidth_kbps: 'bandwidth (kbps)'
};

/** The link settings a plan changes, as before and after in words. */
export function linkSettingChanges(
  diff: AssistantLinkPreview['diff']
): { field: string; before: string; after: string }[] {
  const changes: { field: string; before: string; after: string }[] = [];
  for (const key of Object.keys(LINK_FIELD_LABELS) as (keyof AssistantLinkSettings)[]) {
    const before = diff.before?.[key] ?? null;
    const after = diff.after?.[key] ?? null;
    if (before === after) continue;
    const word = (value: boolean | number | null) =>
      key === 'up' && typeof value === 'boolean' ? (value ? 'up' : 'down') : formatSettingValue(key, value);
    changes.push({ field: LINK_FIELD_LABELS[key], before: word(before), after: word(after) });
  }
  return changes;
}

export function formatTokens(count: number): string {
  return count.toLocaleString('en-US');
}

export function describeUsage(usage: AssistantUsage | null): string {
  if (!usage) return '';
  if (usage.unlimited) return `${formatTokens(usage.used)} tokens used today · no daily limit`;
  const reserved = usage.reserved > 0 ? ` (+${formatTokens(usage.reserved)} reserved)` : '';
  return `${formatTokens(usage.used)}${reserved} of ${formatTokens(usage.limit)} tokens used today`;
}

export function describeDesignErrors(errors: AssistantDesignError[]): string {
  return errors
    .map((error) => (error.loc && error.loc.length ? `${error.loc.join('.')}: ${error.message}` : error.message))
    .join('\n');
}

export function planTargetPath(plan: AssistantPlan): string {
  return plan.preview.target.path;
}

/** The lab a plan is about, by name when the server knows it. */
export function planLabName(plan: AssistantPlan): string {
  return plan.kind === 'build' ? plan.preview.lab.name : plan.lab.name ?? plan.lab.path;
}

function describeObjects(objects: AssistantEditObjects): string {
  const parts: string[] = [];
  if (objects.nodes.length) {
    parts.push(`${count(objects.nodes.length, 'node')} (${objects.nodes.map((node) => node.name).join(', ')})`);
  }
  const networks = objects.networks.filter((network) => !network.implicit);
  if (networks.length) {
    parts.push(`${count(networks.length, 'network')} (${networks.map((network) => `“${network.name}”`).join(', ')})`);
  }
  if (objects.links.length) {
    parts.push(`${count(objects.links.length, 'link')} (${objects.links.map((link) => link.label).join(', ')})`);
  }
  return parts.join(', ');
}

function describeEditEffects(plan: AssistantEditPlan): string {
  const { added, removed, renamed } = plan.preview.diff;
  const effects: string[] = [];
  const removes = describeObjects(removed);
  if (removes) effects.push(`Removes ${removes}. Removal cannot be undone here.`);
  const adds = describeObjects(added);
  if (adds) {
    effects.push(`Adds ${adds} (${plan.preview.resources.cpu} vCPU, ${plan.preview.resources.ram_mb} MB).`);
  }
  if (renamed.length) {
    effects.push(`Renames ${renamed.map((change) => `“${change.from ?? ''}” to “${change.to}”`).join(', ')}.`);
  }
  if (added.nodes.length) effects.push('New nodes are saved stopped.');
  return `In lab “${planLabName(plan)}” (${plan.lab.path}, revision ${plan.lab.revision}): ${effects.join(' ')}`;
}

/** One sentence with the exact target and effects, shown before confirmation. */
export function describePlanEffects(plan: AssistantPlan): string {
  if (plan.kind === 'edit') return describeEditEffects(plan);
  if (plan.kind === 'layout') {
    const point = (at: { left: number; top: number }) => `${at.left},${at.top}`;
    const changes = [
      ...plan.preview.moves.nodes.map((move) => `${move.name} ${point(move.from)} → ${point(move.to)}`),
      ...plan.preview.moves.networks.map((move) => `“${move.name}” ${point(move.from)} → ${point(move.to)}`)
    ];
    return (
      `Moves ${count(plan.preview.moves.nodes.length, 'node')} and ${count(plan.preview.moves.networks.length, 'network')}` +
      ` in lab “${planLabName(plan)}” (${plan.lab.path}, revision ${plan.lab.revision}): ${changes.join('; ')}.` +
      ' Nothing is added, removed, renamed or connected.'
    );
  }
  const preview = plan.preview;
  const nodes = preview.diff.adds.nodes.length;
  const networks = preview.diff.adds.networks.length;
  const links = preview.diff.adds.links.length;
  const resources = `${preview.resources.cpu} vCPU, ${preview.resources.ram_mb} MB`;
  return `Creates lab “${preview.lab.name}” at ${preview.target.path} with ${count(nodes, 'node')}, ${count(
    networks,
    'network'
  )} and ${count(links, 'link')} (${resources}). Nodes are created stopped.`;
}

/**
 * True while the open lab's revision differs from the one a layout or edit plan
 * was reviewed at: someone edited the lab, so the preview no longer matches. A
 * plan awaiting recovery is exempt: its own save may be what moved the lab.
 */
export function planOutlivedRevision(plan: AssistantPlan | null, labRevision: number | null): boolean {
  return (
    plan !== null && plan.kind !== 'build' && !plan.recovery && labRevision !== null && plan.lab.revision !== labRevision
  );
}

function count(amount: number, noun: string): string {
  return `${amount} ${noun}${amount === 1 ? '' : 's'}`;
}

/** Whole seconds left, never negative. */
export function planSecondsLeft(plan: AssistantAnyPlan, now: number = Date.now()): number {
  if (!plan.expires_at) return 0;
  return Math.max(0, Math.ceil((Date.parse(plan.expires_at) - now) / 1000));
}

export function planIsExpired(plan: AssistantAnyPlan, now: number = Date.now()): boolean {
  return planSecondsLeft(plan, now) === 0;
}

export function formatCountdown(seconds: number): string {
  const whole = Math.max(0, seconds);
  const minutes = Math.floor(whole / 60);
  return `${minutes}:${String(whole % 60).padStart(2, '0')}`;
}

/** A plan the user may still apply. */
export function planIsApplicable(plan: AssistantPlan | null, now: number = Date.now()): plan is AssistantPlan {
  return plan !== null && plan.status === 'proposed' && !plan.stale && !planIsExpired(plan, now);
}

export interface OverlayBox {
  left: number;
  top: number;
  /** Stored card width, when the lab has one (nodes keep it as a string). */
  width?: number | string;
}

function boxWidth(box: OverlayBox): number {
  const parsed = typeof box.width === 'string' ? Number.parseInt(box.width, 10) : box.width;
  return typeof parsed === 'number' && Number.isFinite(parsed) && parsed > 0 ? parsed : ASSISTANT_NODE_WIDTH;
}

export const ASSISTANT_NODE_WIDTH = 170;
export const ASSISTANT_NODE_HEIGHT = 58;
export const ASSISTANT_NETWORK_SIZE = 56;
export const ASSISTANT_PREVIEW_GAP = 240;

/**
 * Where a proposed *new* lab is drawn on the current canvas: beside the lab
 * on screen, never on top of it. An empty canvas gets the origin (0, 0).
 */
export function planOverlayOrigin(
  plan: AssistantPlan,
  currentNodes: OverlayBox[],
  currentNetworks: OverlayBox[]
): { x: number; y: number } {
  // Positions of the open lab are already in the canvas' coordinates.
  if (plan.kind !== 'build') return { x: 0, y: 0 };
  const boxes = [...currentNodes, ...currentNetworks];
  if (!boxes.length) return { x: 0, y: 0 };
  const right = Math.max(...boxes.map((box) => box.left + boxWidth(box)));
  const top = Math.min(...boxes.map((box) => box.top));
  return { x: right + ASSISTANT_PREVIEW_GAP, y: Math.min(0, top) };
}

export type OverlayItemKind = 'node' | 'network';

/** What an edit plan does to the thing drawn. */
export type OverlayTone = 'add' | 'remove' | 'rename';

/** One ghost on the canvas: a proposed object at the position it would have. */
export type OverlayItem = {
  key: string;
  kind: OverlayItemKind;
  x: number;
  y: number;
  title: string;
  detail: string;
  tone?: OverlayTone;
};

export type OverlayLink = {
  id: string;
  label: string;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  tone?: OverlayTone;
};

/** A move: from where the object is to where the plan puts it. */
export type OverlayTrail = { id: string; label: string; x1: number; y1: number; x2: number; y2: number };

export type OverlayGeometry = {
  title: string;
  items: OverlayItem[];
  links: OverlayLink[];
  trails: OverlayTrail[];
  bounds: { x: number; y: number; width: number; height: number };
};

function size(kind: OverlayItemKind): { width: number; height: number } {
  return kind === 'node'
    ? { width: ASSISTANT_NODE_WIDTH, height: ASSISTANT_NODE_HEIGHT }
    : { width: ASSISTANT_NETWORK_SIZE, height: ASSISTANT_NETWORK_SIZE };
}

function centre(kind: OverlayItemKind, x: number, y: number): { x: number; y: number } {
  const box = size(kind);
  return { x: x + box.width / 2, y: y + box.height / 2 };
}

function boundsOf(boxes: { kind: OverlayItemKind; x: number; y: number }[]): OverlayGeometry['bounds'] {
  const x = Math.min(...boxes.map((box) => box.x));
  const y = Math.min(...boxes.map((box) => box.y));
  return {
    x,
    y,
    width: Math.max(...boxes.map((box) => box.x + size(box.kind).width)) - x,
    height: Math.max(...boxes.map((box) => box.y + size(box.kind).height)) - y,
  };
}

/**
 * The connections to draw. A node-to-node connection being removed is two
 * records through a hidden bridge the canvas does not show: draw it once,
 * between the two nodes.
 */
function editLines(links: AssistantEditLink[], tone: OverlayTone): OverlayLink[] {
  const hidden = new Map<number, { link: AssistantEditLink; end: AssistantEditEnd }[]>();
  const lines: OverlayLink[] = [];
  const line = (id: string, label: string, from: AssistantEditEnd, to: AssistantEditEnd) => {
    const start = centre(from.kind, from.left, from.top);
    const end = centre(to.kind, to.left, to.top);
    lines.push({ id: `${tone}-${id}`, label, x1: start.x, y1: start.y, x2: end.x, y2: end.y, tone });
  };
  const verb = tone === 'remove' ? 'Remove' : 'Add';
  for (const link of links) {
    const ends = [link.from, link.to];
    const bridge = ends.find((end) => end.implicit);
    if (!bridge) {
      line(link.id, `${verb} ${link.label}`, link.from, link.to);
      continue;
    }
    const other = ends.find((end) => end !== bridge) ?? bridge;
    hidden.set(bridge.id, [...(hidden.get(bridge.id) ?? []), { link, end: other }]);
  }
  for (const halves of hidden.values()) {
    if (halves.length !== 2) continue;
    const [first, second] = halves;
    line(first.link.id, `${verb} ${first.end.label} ↔ ${second.end.label}`, first.end, second.end);
  }
  return lines;
}

function editGeometry(plan: AssistantEditPlan): OverlayGeometry {
  const { added, removed, renamed } = plan.preview.diff;
  const objects = (tone: 'add' | 'remove', source: AssistantEditObjects): OverlayItem[] => {
    const word = tone === 'add' ? '+ add' : '− remove';
    return [
      ...source.nodes.map((node) => ({
        key: `${tone}-node-${node.id}`, kind: 'node' as const, x: node.left, y: node.top, title: node.name,
        detail: `${word} · ${node.image}`, tone
      })),
      ...source.networks
        .filter((network) => !network.implicit)
        .map((network) => ({
          key: `${tone}-network-${network.id}`, kind: 'network' as const, x: network.left, y: network.top,
          title: `${tone === 'add' ? '+' : '−'} ${network.name || network.type}`, detail: '', tone
        }))
    ];
  };
  const items: OverlayItem[] = [
    ...objects('remove', removed),
    ...objects('add', added),
    ...renamed.map((change) => ({
      key: `rename-${change.kind}-${change.id}`, kind: change.kind, x: change.left, y: change.top, title: change.to,
      detail: `renamed from ${change.from ?? ''}`, tone: 'rename' as const
    }))
  ];
  const links = [...editLines(removed.links, 'remove'), ...editLines(added.links, 'add')];
  // A plan that only changes connections has no ghost to measure.
  const ends = [...removed.links, ...added.links]
    .flatMap((link) => [link.from, link.to])
    .filter((end) => !end.implicit)
    .map((end) => ({ kind: end.kind, x: end.left, y: end.top }));
  const boxes = [...items, ...ends];
  return {
    title: `Proposed lab changes: ${planLabName(plan)}`,
    items,
    links,
    trails: [],
    bounds: boxes.length ? boundsOf(boxes) : { x: 0, y: 0, width: 0, height: 0 }
  };
}

/** The proposed topology in flow coordinates, shifted by ``origin``. */
export function planOverlayGeometry(plan: AssistantPlan, origin: { x: number; y: number }): OverlayGeometry {
  if (plan.kind === 'edit') return editGeometry(plan);
  if (plan.kind === 'layout') {
    // Each moved object: a ghost where it goes, a trail from where it is.
    const moved = (kind: OverlayItemKind, moves: AssistantMove[]) =>
      moves.map((move) => {
        const start = centre(kind, move.from.left, move.from.top);
        const end = centre(kind, move.to.left, move.to.top);
        return {
          item: {
            key: `${kind}-${move.id}`, kind, x: move.to.left, y: move.to.top, title: move.name,
            detail: `from ${move.from.left},${move.from.top}`
          },
          trail: {
            id: `${kind}-${move.id}`,
            label: `${move.name}: ${move.from.left},${move.from.top} → ${move.to.left},${move.to.top}`,
            x1: start.x, y1: start.y, x2: end.x, y2: end.y
          },
          boxes: [{ kind, x: move.from.left, y: move.from.top }, { kind, x: move.to.left, y: move.to.top }]
        };
      });
    const entries = [...moved('node', plan.preview.moves.nodes), ...moved('network', plan.preview.moves.networks)];
    return {
      title: `Proposed layout changes: ${planLabName(plan)}`,
      items: entries.map((entry) => entry.item),
      links: [],
      trails: entries.map((entry) => entry.trail),
      bounds: boundsOf(entries.flatMap((entry) => entry.boxes))
    };
  }
  const nodes: OverlayItem[] = plan.preview.topology.nodes.map((node) => ({
    key: `node-${node.id}`,
    kind: 'node' as const,
    x: node.left + origin.x,
    y: node.top + origin.y,
    title: node.name,
    detail: `${node.type} · ${node.image}`
  }));
  const networks: OverlayItem[] = plan.preview.topology.networks
    .filter((network) => !network.implicit)
    .map((network) => ({
      key: `network-${network.id}`,
      kind: 'network' as const,
      x: network.left + origin.x,
      y: network.top + origin.y,
      title: network.name || network.type,
      detail: ''
    }));
  const centreOf = (id: number, kind: OverlayItemKind, items: OverlayItem[]) => {
    const item = items.find((entry) => entry.key === `${kind}-${id}`);
    return item ? centre(kind, item.x, item.y) : { x: origin.x, y: origin.y };
  };
  const links = plan.preview.topology.links.map((link) => {
    const anchors = [link.from, link.to].map((endpoint) =>
      endpoint.node_id !== undefined
        ? centreOf(endpoint.node_id, 'node', nodes)
        : centreOf(endpoint.network_id ?? 0, 'network', networks)
    );
    return { id: link.id, label: link.label, x1: anchors[0].x, y1: anchors[0].y, x2: anchors[1].x, y2: anchors[1].y };
  });
  return {
    title: `Proposed new lab: ${plan.preview.lab.name}`,
    items: [...nodes, ...networks],
    links,
    trails: [],
    bounds: boundsOf([...nodes, ...networks])
  };
}
/** Per-conversation key so a reload finds the same conversation for the same lab. */
export function conversationStorageKey(labId: string | null): string {
  return `lab-assistant:conversation:${labId ?? ''}`;
}

export function readStoredConversation(storage: Storage | null | undefined, labId: string | null): string | null {
  try {
    return storage?.getItem(conversationStorageKey(labId)) ?? null;
  } catch {
    return null;
  }
}

export function storeConversation(storage: Storage | null | undefined, labId: string | null, id: string | null): void {
  try {
    if (id) storage?.setItem(conversationStorageKey(labId), id);
    else storage?.removeItem(conversationStorageKey(labId));
  } catch {
    // Private-mode storage failures are non-fatal.
  }
}

export const ASSISTANT_ENTER_TO_SEND_KEY = 'nova-ve:assistant-shift-enter';

/** Per-browser chat submit preference (#671): false keeps Enter as newline. */
export function readEnterToSendPreference(storage: Storage | null | undefined): boolean {
  try {
    return storage?.getItem(ASSISTANT_ENTER_TO_SEND_KEY) === '1';
  } catch {
    return false;
  }
}

export function storeEnterToSendPreference(storage: Storage | null | undefined, enabled: boolean): void {
  try {
    if (!storage) return;
    if (enabled) storage.setItem(ASSISTANT_ENTER_TO_SEND_KEY, '1');
    else storage.removeItem(ASSISTANT_ENTER_TO_SEND_KEY);
  } catch {
    // Private-mode storage failures are non-fatal.
  }
}

const APPLY_REFUSALS: Record<string, string> = {
  busy: 'This plan is already being applied.',
  confirm_required: 'This plan deletes data. Confirm it a second time to apply it.',
  plan_changed: 'This request changed since you reviewed it. Review it again.',
  plan_expired: 'This plan expired. Ask again to review a fresh one.',
  plan_stale: 'The server changed since this plan was reviewed.',
  plan_unavailable: 'This plan was already applied or discarded.'
};

/** The refusal an apply endpoint returned: the server's words, with the way forward. */
export function describeApplyError(error: unknown): string {
  if (error instanceof ApiError) {
    const known = error.reason ? APPLY_REFUSALS[error.reason] : undefined;
    if (!known) return error.message || 'The plan could not be applied.';
    // The server names what changed (for a layout plan, the revisions); keep that.
    const message = error.message || known;
    if (error.reason !== 'plan_stale') return message;
    return message.includes('Check it again') ? message : `${message} Check it again before applying.`;
  }
  return error instanceof Error && error.message ? error.message : 'The plan could not be applied.';
}

// ---------------------------------------------------------------------------
// Autonomous mode (#563)
// ---------------------------------------------------------------------------

/**
 * Why a plan stayed a card, after "Needs your confirmation: ". The kind of change (removal, wipe, external
 * network, new lab, console), a check before the automatic apply that failed, or the apply's own refusal.
 */
export const AUTONOMY_REASON_TEXT: Record<string, string> = {
  node_removal: 'removes a node',
  wipe: 'wipes disks',
  other_lab: 'creates a new lab',
  snapshot_failed: 'the configuration snapshot of the node could not be taken, so nothing was typed',
  not_eligible: 'this kind of change is not applied automatically',
  tasks_need_review: 'a new task list is never applied automatically',
  lab_changed: 'the lab changed since Autonomous mode was turned on',
  grant_expired: 'Autonomous mode has ended',
  grant_ended: 'Autonomous mode has ended',
  grant_missing: 'Autonomous mode has ended',
  grant_stopped: 'you stopped Autonomous mode',
  autonomy_stopped: 'you stopped Autonomous mode before it was applied',
  autonomy_disabled: 'an administrator turned Autonomous mode off',
  account_changed: 'your account changed',
  role_not_allowed: 'your role may no longer use Autonomous mode',
  console_disabled: 'console access is off for the assistant',
  budget_exhausted: 'the change budget was used up',
  halted: 'automatic changes stopped earlier in this answer',
  apply_uncertain: 'the change ended without an answer; it may or may not have been made',
  apply_interrupted: 'a change did not finish normally, so automatic changes stopped',
  busy: 'the lab was busy, so it was not applied automatically',
  plan_stale: 'the lab changed before it could be applied'
};

/** Why a plan stayed a card, in the words the card shows. */
export function describeAutonomyReason(
  reason: string | null | undefined,
  external: { name: string }[] = []
): string {
  if (!reason) return '';
  if (reason === 'external_attach') {
    const names = external.map((net) => net.name).filter(Boolean).join(', ');
    return `Needs your confirmation: connects to external network${names ? ` ${names}` : 's'}`;
  }
  const text = AUTONOMY_REASON_TEXT[reason];
  return text ? `Needs your confirmation: ${text}` : 'Needs your confirmation';
}

/** The server applied this plan without asking (or is applying it): the only time the automatic badges show. */
export function autoApplied(plan: { applied_by?: string | null; status?: string } | null | undefined): boolean {
  return !!plan && plan.applied_by === 'autonomy' && (plan.status === 'applied' || plan.status === 'applying');
}

/** Halt notices of an autonomous answer: the grant may have ended, so the banner reads it again. */
export function isAutonomyHaltReason(reason: string): boolean {
  return reason in AUTONOMY_REASON_TEXT && reason !== 'node_removal' && reason !== 'wipe' &&
    reason !== 'other_lab' && reason !== 'not_eligible' && reason !== 'tasks_need_review';
}

/** The mm:ss of a countdown from whole seconds (never negative). */
export function formatMmSs(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  return `${String(Math.floor(total / 60)).padStart(2, '0')}:${String(total % 60).padStart(2, '0')}`;
}

export const AUTONOMY_END_TEXT: Record<string, string> = {
  expired: 'The time limit was reached.',
  stopped: 'You stopped it.',
  exhausted: 'The change budget was used up.',
  autonomy_disabled: 'An administrator turned Autonomous mode off.',
  role_not_allowed: 'Your role is no longer allowed to use Autonomous mode.',
  account_changed: 'Your account changed.',
  lab_changed: 'The lab changed or is no longer available.',
  conversation_gone: 'The conversation is gone.',
  server_restarted: 'The server restarted, so the session was lost.'
};

/** The words for why a grant ended; a revoked grant names its reason. */
export function describeAutonomyEnd(grant: Pick<AutonomyGrant, 'state' | 'end_reason'> | null): string {
  if (!grant) return AUTONOMY_END_TEXT.server_restarted;
  const key = grant.state === 'revoked' ? grant.end_reason ?? 'revoked' : grant.state;
  return AUTONOMY_END_TEXT[key] ?? (grant.end_reason ? `Ended: ${grant.end_reason}` : 'It ended.');
}
