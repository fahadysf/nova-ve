// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Wire-shaped fixtures of the lab assistant API (#438), shared by the panel,
 * overlay and service tests. The plan mirrors what the server returns for a
 * two-router design: a transit link stored as two halves through a hidden
 * bridge, and one uplink to a visible network.
 */

import type {
  AssistantBuildResult,
  AssistantEditApplyResult,
  AssistantEditEnd,
  AssistantEditPlan,
  AssistantLayoutApplyResult,
  AssistantLayoutPlan,
  AssistantLifecyclePlan,
  AssistantLinkPlan,
  AssistantConsoleConfigPlan,
  AssistantConsoleRestorePlan,
  AutonomySummaryNode,
  AssistantNodeRemovePlan,
  AssistantPlan,
  AssistantTasksPlan,
  AssistantStatus,
  AssistantStep,
  AssistantTurn,
  AssistantUsage,
  AutonomyGrant,
  AutonomySummary
} from '$lib/services/labAssistant';

export const PLAN_ID = 'a'.repeat(32);
export const CONVERSATION_ID = 'c'.repeat(32);
export const TURN_ID = '1f'.repeat(16);
export const LAB = 'team/existing.json';

export function usage(overrides: Partial<AssistantUsage> = {}): AssistantUsage {
  return { limit: 100_000, used: 1_234, reserved: 0, remaining: 98_766, unlimited: false, ...overrides };
}

export function status(overrides: Partial<AssistantStatus> = {}): AssistantStatus {
  return {
    enabled: true,
    configured: true,
    provider: { url: 'http://model.test:11434/v1', model: 'test-model' },
    usage: usage(),
    active_requests: 0,
    limits: { max_request_chars: 4000, max_turns_per_conversation: 20, max_active_per_user: 1 },
    can_send: true,
    blocked_reason: null,
    target: { kind: 'lab', path: '/' + LAB, name: 'Existing', revision: 3 },
    ...overrides
  };
}

export function step(overrides: Partial<AssistantStep> = {}): AssistantStep {
  return {
    id: 'step-1',
    tool: 'get_node',
    label: 'Read node R1',
    status: 'running',
    summary: null,
    detail: { args: { lab: LAB, node_id: 1 }, result_preview: null },
    ...overrides
  };
}

export function plan(overrides: Partial<AssistantPlan> = {}): AssistantPlan {
  const expires = Date.now() + 600_000;
  return {
    id: PLAN_ID,
    kind: 'build',
    conversation_id: CONVERSATION_ID,
    status: 'proposed',
    stale: false,
    errors: [],
    valid: true,
    created_at: new Date(expires - 600_000).toISOString(),
    expires_at: new Date(expires).toISOString(),
    expires_in: 600,
    design: {
      lab: { name: 'Routing exercise', path: 'team' },
      nodes: [
        { ref: 'r1', name: 'Router A', type: 'qemu', template: 'router', image: 'router-1.0', left: 48, top: 96 },
        { ref: 'r2', name: 'Router B', type: 'qemu', template: 'router', image: 'router-1.0', left: 240, top: 96 }
      ],
      networks: [{ ref: 'lan', name: 'Student LAN', type: 'linux_bridge', left: 180, top: 220 }],
      links: [
        { ref: 'transit', from: { node: 'r1', interface_index: 0 }, to: { node: 'r2', interface_index: 0 } },
        { ref: 'access', from: { node: 'r1', interface_index: 1 }, to: { network: 'lan' } }
      ]
    },
    preview: {
      kind: 'build',
      target: { kind: 'new_lab', path: '/team/Routing-exercise.json', filename: 'team/Routing-exercise.json', name: 'Routing exercise' },
      lab: { name: 'Routing exercise', description: 'A practice topology', body: 'Verify connectivity.' },
      topology: {
        nodes: [
          { id: 1, ref: 'r1', name: 'Router A', type: 'qemu', template: 'router', image: 'router-1.0', cpu: 2, ram: 256,
            left: 48, top: 96, interface_count: 2, interfaces: [{ index: 0, name: 'eth0' }, { index: 1, name: 'eth1' }] },
          { id: 2, ref: 'r2', name: 'Router B', type: 'qemu', template: 'router', image: 'router-1.0', cpu: 2, ram: 256,
            left: 240, top: 96, interface_count: 2, interfaces: [{ index: 0, name: 'eth0' }, { index: 1, name: 'eth1' }] }
        ],
        networks: [
          { id: 3, ref: 'lan', name: 'Student LAN', type: 'linux_bridge', left: 180, top: 220, implicit: false },
          { id: 4, ref: null, name: '', type: 'linux_bridge', left: 0, top: 0, implicit: true }
        ],
        links: [
          { id: 'lnk_001', ids: ['lnk_001', 'lnk_002'], ref: 'transit', from: { node_id: 1, interface_index: 0 },
            to: { node_id: 2, interface_index: 0 }, via: 4, label: 'Router A eth0 ↔ Router B eth0' },
          { id: 'lnk_003', ids: ['lnk_003'], ref: 'access', from: { node_id: 1, interface_index: 1 },
            to: { network_id: 3 }, label: 'Router A eth1 ↔ "Student LAN"' }
        ]
      },
      diff: {
        adds: {
          nodes: [
            { id: 1, ref: 'r1', name: 'Router A', type: 'qemu', template: 'router', image: 'router-1.0' },
            { id: 2, ref: 'r2', name: 'Router B', type: 'qemu', template: 'router', image: 'router-1.0' }
          ],
          networks: [{ id: 3, ref: 'lan', name: 'Student LAN', type: 'linux_bridge' }],
          links: [
            { id: 'lnk_001', ids: ['lnk_001', 'lnk_002'], ref: 'transit', label: 'Router A eth0 ↔ Router B eth0' },
            { id: 'lnk_003', ids: ['lnk_003'], ref: 'access', label: 'Router A eth1 ↔ "Student LAN"' }
          ]
        },
        removes: { nodes: [], networks: [], links: [] },
        changes: []
      },
      resources: { cpu: 4, ram_mb: 512 },
      text: [
        '+ lab "Routing exercise" → /team/Routing-exercise.json',
        '+ node Router A (qemu router / router-1.0, 2 vCPU, 256 MB, 2 interfaces) at 48,96',
        '+ node Router B (qemu router / router-1.0, 2 vCPU, 256 MB, 2 interfaces) at 240,96',
        '+ network "Student LAN" (linux_bridge) at 180,220',
        '+ link Router A eth0 ↔ Router B eth0',
        '+ link Router A eth1 ↔ "Student LAN"',
        '  total: 2 nodes, 1 networks, 2 links — 4 vCPU, 512 MB'
      ].join('\n')
    },
    ...overrides
  };
}

export const LAYOUT_PLAN_ID = 'b'.repeat(32);
export const EXISTING_LAB = 'team/existing.json';
export const EXISTING_LAB_ID = '11111111-1111-1111-1111-111111111111';

export function layoutPlan(overrides: Partial<AssistantLayoutPlan> = {}): AssistantLayoutPlan {
  const expires = Date.now() + 600_000;
  const target = { kind: 'lab' as const, path: '/' + EXISTING_LAB, name: 'Existing', lab_id: EXISTING_LAB_ID, revision: 4 };
  const nodes = [
    { id: 1, name: 'R1', from: { left: 10, top: 10 }, to: { left: 240, top: 120 } }
  ];
  const networks = [
    { id: 3, name: 'LAN', from: { left: 150, top: 200 }, to: { left: 400, top: 400 } }
  ];
  return {
    id: LAYOUT_PLAN_ID,
    kind: 'layout',
    conversation_id: CONVERSATION_ID,
    status: 'proposed',
    stale: false,
    errors: [],
    valid: true,
    created_at: new Date(expires - 600_000).toISOString(),
    expires_at: new Date(expires).toISOString(),
    expires_in: 600,
    design: null,
    positions: {
      nodes: [{ id: 1, left: 240, top: 120 }],
      networks: [{ id: 3, left: 400, top: 400 }]
    },
    lab: { path: '/' + EXISTING_LAB, name: 'Existing', lab_id: EXISTING_LAB_ID, revision: 4 },
    preview: {
      kind: 'layout',
      target,
      moves: { nodes, networks },
      unchanged: [{ kind: 'node', id: 2, name: 'R2' }],
      text: [
        '  lab "Existing" (team/existing.json) at revision 4 — positions only',
        '- node R1 (id 1) at 10,10',
        '+ node R1 (id 1) at 240,120',
        '- network "LAN" (id 3) at 150,200',
        '+ network "LAN" (id 3) at 400,400',
        '  already in place: R2',
        '  1 node and 1 network moved · nothing added, removed, renamed or connected'
      ].join('\n')
    },
    ...overrides
  };
}

export function layoutResult(revision = 5): AssistantLayoutApplyResult {
  return {
    plan_id: LAYOUT_PLAN_ID,
    kind: 'layout',
    replayed: false,
    layout: { revision, node_ids: [1], network_ids: [3] }
  };
}

export function turn(overrides: Partial<AssistantTurn> = {}): AssistantTurn {
  return {
    id: TURN_ID,
    conversation_id: CONVERSATION_ID,
    status: 'running',
    reason: null,
    message: null,
    reply: null,
    plan_id: null,
    design_error: null,
    usage: null,
    created_at: '2026-11-29T10:00:00Z',
    finished_at: null,
    ...overrides
  };
}

export function buildResult(overrides: Partial<AssistantBuildResult> = {}): AssistantBuildResult {
  return {
    mode: 'apply',
    lab: { id: '11111111-1111-1111-1111-111111111111', filename: 'team/Routing-exercise.json', path: '/team/Routing-exercise.json' },
    revision: 1,
    refs: { nodes: { r1: 1, r2: 2 }, networks: { lan: 3 }, links: { transit: ['lnk_001', 'lnk_002'], access: ['lnk_003'] } },
    resources: { cpu: 4, ram_mb: 512 },
    provisioning: 'deferred',
    replayed: false,
    ...overrides
  };
}

export const EDIT_PLAN_ID = 'd'.repeat(32);

function end(overrides: Partial<AssistantEditEnd> & Pick<AssistantEditEnd, 'kind' | 'id' | 'name'>): AssistantEditEnd {
  return { new: false, left: 0, top: 0, interface_index: null, label: overrides.name, implicit: false, ...overrides };
}

/** Adds R3 to the LAN, renames R2 and removes the R1–R4 connection with R4. */
export function editPlan(overrides: Partial<AssistantEditPlan> = {}): AssistantEditPlan {
  const expires = Date.now() + 600_000;
  const target = { kind: 'lab' as const, path: '/' + EXISTING_LAB, name: 'Existing', lab_id: EXISTING_LAB_ID, revision: 4 };
  const card = { type: 'qemu', template: 'router', image: 'router-1.0', cpu: 1, ram: 128, interface_count: 2 };
  const r1 = end({ kind: 'node', id: 1, name: 'R1', left: 10, top: 10, interface_index: 0, label: 'R1 eth0' });
  const r4 = end({ kind: 'node', id: 4, name: 'R4', left: 600, top: 10, interface_index: 0, label: 'R4 eth0' });
  const bridge = end({ kind: 'network', id: 5, name: 'hidden bridge 5', implicit: true });
  return {
    id: EDIT_PLAN_ID,
    kind: 'edit',
    conversation_id: CONVERSATION_ID,
    status: 'proposed',
    stale: false,
    errors: [],
    valid: true,
    recovery: false,
    created_at: new Date(expires - 600_000).toISOString(),
    expires_at: new Date(expires).toISOString(),
    expires_in: 600,
    design: { expected_revision: 4, expected_lab_id: EXISTING_LAB_ID },
    positions: null,
    lab: { path: '/' + EXISTING_LAB, name: 'Existing', lab_id: EXISTING_LAB_ID, revision: 4 },
    preview: {
      kind: 'edit',
      target,
      destructive: true,
      diff: {
        added: {
          nodes: [{ id: 6, ref: 'r3', name: 'R3', ...card, left: 240, top: 300 }],
          networks: [],
          links: [{
            id: 'lnk_009', ids: ['lnk_009'], ref: 'up', label: 'R3 eth0 ↔ "LAN"',
            from: end({ kind: 'node', id: 6, name: 'R3', new: true, left: 240, top: 300, interface_index: 0 }),
            to: end({ kind: 'network', id: 3, name: 'LAN', left: 150, top: 200 })
          }]
        },
        removed: {
          nodes: [{ id: 4, name: 'R4', ...card, left: 600, top: 10 }],
          networks: [{ id: 5, name: '', type: 'linux_bridge', left: 0, top: 0, implicit: true }],
          links: [
            { id: 'lnk_004', from: r1, to: bridge, label: 'R1 eth0 ↔ "hidden bridge 5"' },
            { id: 'lnk_005', from: r4, to: bridge, label: 'R4 eth0 ↔ "hidden bridge 5"' }
          ]
        },
        renamed: [{ kind: 'node', id: 2, from: 'R2', to: 'Edge', left: 300, top: 10 }]
      },
      resources: { cpu: 1, ram_mb: 128 },
      lab_resources: { cpu: 3, ram_mb: 384 },
      text: [
        '  lab "Existing" (team/existing.json) at revision 4',
        '- link R1 eth0 ↔ "hidden bridge 5" (id lnk_004)',
        '- node R4 (id 4, qemu router / router-1.0)',
        '+ node R3 (qemu router / router-1.0, 1 vCPU, 128 MB, 2 interfaces) at 240,300'
      ].join('\n')
    },
    ...overrides
  };
}

export function editResult(replayed = false): AssistantEditApplyResult {
  return { plan_id: EDIT_PLAN_ID, kind: 'edit', replayed, edit: { base_revision: 4, revision: 5 } };
}

// ---------------------------------------------------------------------------
// Review mode (#562): requests awaiting approval, shown as cards under a step.
// ---------------------------------------------------------------------------

export const REVIEW_PLAN_ID = 'e'.repeat(32);

const reviewTarget = { kind: 'lab' as const, path: '/' + EXISTING_LAB, name: 'Existing', lab_id: EXISTING_LAB_ID, revision: 4 };
const reviewLab = { path: '/' + EXISTING_LAB, name: 'Existing', lab_id: EXISTING_LAB_ID, revision: 4 };

function reviewBase(id: string) {
  const expires = Date.now() + 600_000;
  return {
    id,
    conversation_id: CONVERSATION_ID,
    status: 'proposed' as const,
    stale: false,
    errors: [],
    valid: true,
    recovery: false,
    created_at: new Date(expires - 600_000).toISOString(),
    expires_at: new Date(expires).toISOString(),
    expires_in: 600,
    review: true as const,
    destructive: false,
    confirm_required: false,
    result: null,
    positions: null,
    lab: reviewLab
  };
}

/** "Give R1 2 GB of memory and four interfaces": two settings and one interface MAC, with R1 running. */
export function reviewEditPlan(overrides: Partial<AssistantEditPlan> = {}): AssistantEditPlan {
  return {
    ...reviewBase(REVIEW_PLAN_ID),
    kind: 'edit',
    design: { expected_revision: 4, expected_lab_id: EXISTING_LAB_ID },
    preview: {
      kind: 'edit',
      target: reviewTarget,
      destructive: false,
      summary: 'Change R1: 2 settings and 1 interface setting',
      diff: {
        added: { nodes: [], networks: [], links: [] },
        removed: { nodes: [], networks: [], links: [] },
        renamed: [],
        changed: [
          { node_id: 1, node: 'R1', field: 'ram', before: 1024, after: 2048 },
          { node_id: 1, node: 'R1', field: 'ethernet', before: 2, after: 4 }
        ],
        interfaces_changed: [
          { node_id: 1, node: 'R1', index: 0, field: 'planned_mac', before: null, after: '52:54:00:aa:bb:01' }
        ],
        restart_required: [{ node_id: 1, node: 'R1', fields: ['ram'] }]
      },
      resources: { cpu: 0, ram_mb: 1024 },
      lab_resources: { cpu: 3, ram_mb: 2048 },
      text: ['~ R1 ram: 1024 -> 2048', '~ R1 ethernet: 2 -> 4', '~ R1 interface 0 planned_mac: none -> 52:54:00:aa:bb:01'].join('\n')
    },
    ...overrides
  } as AssistantEditPlan;
}

export const LIFECYCLE_PLAN_ID = '1a'.repeat(16);

export function lifecyclePlan(operation: 'start' | 'stop' | 'wipe' = 'start', overrides: Record<string, unknown> = {}): AssistantLifecyclePlan {
  const wipe = operation === 'wipe';
  return {
    ...reviewBase(LIFECYCLE_PLAN_ID),
    kind: 'lifecycle',
    design: { operation, node_ids: [1, 2] },
    destructive: wipe,
    confirm_required: wipe,
    preview: {
      kind: 'lifecycle',
      target: reviewTarget,
      destructive: wipe,
      operation,
      summary: `${operation[0].toUpperCase()}${operation.slice(1)} R1, R2`,
      diff: [
        { node_id: 1, node: 'R1', from_state: 'stopped', to_state: operation === 'start' ? 'running' : 'stopped' },
        { node_id: 2, node: 'R2', from_state: 'stopped', to_state: operation === 'start' ? 'running' : 'stopped' }
      ],
      text: `${operation} R1: stopped -> ${operation === 'start' ? 'running' : 'stopped'}\n${operation} R2: stopped -> ${operation === 'start' ? 'running' : 'stopped'}`
    },
    ...overrides
  } as AssistantLifecyclePlan;
}

export const LINK_PLAN_ID = '2b'.repeat(16);

export function linkPlan(overrides: Record<string, unknown> = {}): AssistantLinkPlan {
  return {
    ...reviewBase(LINK_PLAN_ID),
    kind: 'link',
    design: { request: { delay_ms: 80, up: false } },
    preview: {
      kind: 'link',
      target: reviewTarget,
      destructive: false,
      summary: 'Change link lnk_001: R1 eth0',
      diff: {
        link_id: 'lnk_001',
        interface: { node_id: 1, interface_index: 0, label: 'R1 eth0' },
        before: { up: true, delay_ms: 0, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 },
        after: { up: false, delay_ms: 80, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 }
      },
      text: '~ link lnk_001 (R1 eth0) state: up -> down\n~ link lnk_001 (R1 eth0) delay: 0 ms -> 80 ms'
    },
    ...overrides
  } as AssistantLinkPlan;
}

export const REMOVE_PLAN_ID = '3c'.repeat(16);

export function nodeRemovePlan(overrides: Record<string, unknown> = {}): AssistantNodeRemovePlan {
  return {
    ...reviewBase(REMOVE_PLAN_ID),
    kind: 'node_remove',
    design: { node_id: 2 },
    destructive: true,
    confirm_required: true,
    preview: {
      kind: 'node_remove',
      target: reviewTarget,
      destructive: true,
      summary: 'Remove R2',
      diff: {
        node: { id: 2, name: 'R2', type: 'qemu', template: 'vyos', image: 'vyos-1.4', cpu: 1, ram: 1024, left: 300, top: 10, interface_count: 3 },
        links: [{ id: 'lnk_004', label: 'R1 eth0 ↔ R2 eth0' }],
        disk_state_deleted: true
      },
      text: '- node R2 (id 2, qemu vyos / vyos-1.4)\n- link R1 eth0 ↔ R2 eth0 (id lnk_004)\n! deletes the node disk state'
    },
    ...overrides
  } as AssistantNodeRemovePlan;
}


export const CONFIG_PLAN_ID = '4d'.repeat(16);

const IOS_LINES = ['interface Ethernet0/1', ' ip address 10.0.0.1 255.255.255.0', ' no shutdown'];

/** Three configuration lines typed on R1 with a save; `lines: []` and `save: true` make it a save-only request. */
export function consoleConfigPlan(overrides: Record<string, unknown> = {}, lines: string[] = IOS_LINES, save = true): AssistantConsoleConfigPlan {
  const saveOnly = lines.length === 0;
  return {
    ...reviewBase(CONFIG_PLAN_ID),
    kind: 'console_config',
    design: { node_id: 1, lines, save },
    preview: {
      kind: 'console_config',
      target: reviewTarget,
      destructive: false,
      changes_device: true,
      summary: saveOnly ? "save R1's configuration" : `${lines.length} configuration lines on R1${save ? ' and save' : ''}`,
      text: lines.map((line, index) => `+ ${index + 1}  ${line}`).join('\n'),
      diff: {
        node: { node_id: 1, name: 'R1' },
        profile: { id: 'ios', name: 'Cisco IOS family' },
        lines: lines.map((line, index) => ({ index, line })),
        save,
        apply_mode: 'line_by_line',
        note: saveOnly
          ? 'Saves the running configuration; nothing else is typed.'
          : 'Typed on the device console in configuration mode, applied line by line as typed; on an error the run stops, and lines already typed stay applied (no rollback).',
        prompt: 'R1#'
      }
    },
    ...overrides
  } as AssistantConsoleConfigPlan;
}

/** The plan once it ran: lines kept as their first word, the device's answers redacted. */
export function consoleConfigRunResult(overrides: Record<string, unknown> = {}) {
  return {
    status: 'applied',
    reason: null,
    message: 'Typed 3 lines on R1 and saved.',
    committed: null,
    saved: true,
    rolled_back: false,
    discarded: null,
    run_id: 'r1',
    via: 'shared',
    prompt: 'R1#',
    unresolved_settings: [],
    lines: [
      { index: 0, line: 'interface [redacted]', status: 'ok', output: 'R1(config-if)#' },
      { index: 1, line: 'ip [redacted]', status: 'ok', output: '' },
      { index: 2, line: 'no [redacted]', status: 'ok', output: '*Dec  2 10:00:00: %LINK-3-UPDOWN: [redacted]' }
    ],
    counts: { lines: 3, ok: 3, error: 0, unknown: 0, not_sent: 0 },
    ...overrides
  };
}

// ---------------------------------------------------------------------------
// Autonomous mode (#563), built from the contract's shapes
// ---------------------------------------------------------------------------

export const GRANT_ID = '9'.repeat(32);

export function autonomyStatus(overrides: Record<string, unknown> = {}): AssistantStatus {
  return status({
    tools: {
      enabled: true,
      modes: ['observe', 'review', 'autonomous'],
      max_tool_calls: 24,
      autonomy: { enabled: true, max_minutes: 30, max_plans: 20, max_config_lines: 200, console_config: false, ...overrides }
    }
  });
}

export function grant(overrides: Partial<AutonomyGrant> = {}, budgets: Partial<AutonomyGrant['budgets']> = {}): AutonomyGrant {
  return {
    id: GRANT_ID,
    conversation_id: CONVERSATION_ID,
    lab: { path: '/' + LAB, lab_id: '11111111-1111-1111-1111-111111111111' },
    state: 'active',
    end_reason: null,
    created_at: 1_700_000_000,
    expires_at: 1_700_001_800,
    expires_in: 1800,
    budgets: { max_plans: 20, plans_applied: 3, max_config_lines: 200, lines_used: 0, ...budgets },
    console_config: false,
    ...overrides
  };
}

export function autonomySummary(overrides: Partial<AutonomySummary> = {}): AutonomySummary {
  return {
    grant: grant(),
    generated_at: 1_700_000_100,
    counts: { plans_applied: 2, lines_used: 0, fallbacks: 1 },
    plans: [
      { plan_id: 'p1', kind: 'edit', summary: 'Add router R3', applied_by: 'autonomy', outcome: 'applied', reason: null, at: 1_700_000_050 },
      { plan_id: 'p2', kind: 'node_remove', summary: 'Remove R1', applied_by: null, outcome: 'awaiting_approval', reason: 'node_removal', at: 1_700_000_060 }
    ],
    topology: [
      { change: 'node_added', subject: 'R3 <b>x</b>', before: null, after: { name: 'R3' }, plan_id: 'p1', revert_hint: 'Remove node R3' }
    ],
    nodes: [],
    ...overrides
  };
}

export const TASKS_PLAN_ID = '2b'.repeat(16);

/** "Draft tasks for this lab": one task kept, one added. */
export function tasksPlan(overrides: Partial<AssistantTasksPlan> = {}): AssistantTasksPlan {
  const kept = {
    id: 1, title: 'Bring up OSPF', body: '',
    steps: [{ id: 1, text: 'Check neighbors', checks: [], hints: { nudge: 'Look' } }]
  };
  const added = {
    id: 2, title: 'Add a loopback', body: '',
    steps: [{ id: 1, text: 'Create it', checks: [{ node_id: 1, command: 'show interfaces', expect: [{ pattern: 'lo', present: true }], match: 'all' as const }], hints: {} }]
  };
  return {
    ...reviewBase(TASKS_PLAN_ID),
    kind: 'tasks',
    design: { tasks: [kept, added] },
    preview: {
      kind: 'tasks',
      target: reviewTarget,
      destructive: false,
      summary: 'save 2 tasks (now 1)',
      text: ['  lab "Existing" (team/existing.json) at revision 4', '+ task 2: Add a loopback', '+   step 1: Create it', '+     check 1: R1 runs `show interfaces` (all patterns must agree)', '+       must appear: lo'].join('\n'),
      diff: { before: [kept], after: [kept, added] }
    },
    ...overrides
  } as AssistantTasksPlan;
}

export const RESTORE_PLAN_ID = '5e'.repeat(16);
export const CHECKPOINT_FILE = 'nova-0123456789ab.cfg';
export const RESTORE_STARTUP_NOTE =
  'A restore does not touch the startup configuration. This session saved R1. A reload brings back the last saved configuration, which may be the result of an earlier restore. A save after the restore saves the restored running configuration, which may differ from the original startup configuration, because the snapshot covers only the running configuration.';

/** One node of an Autonomous summary (#563): R1, snapshot taken with a checkpoint, a diff of two added lines. */
export function summaryNode(overrides: Partial<AutonomySummaryNode> = {}): AutonomySummaryNode {
  return {
    node_id: 1,
    name: 'R1',
    profile_id: 'ios',
    snapshot: 'taken',
    reason: null,
    taken_at: 1_700_000_010,
    checkpoint: true,
    checkpoint_file: CHECKPOINT_FILE,
    saved_during_run: false,
    diff: {
      status: 'ok', reason: null, as_of: 1_700_000_090,
      unified: '--- snapshot\n+++ now\n@@ -1,3 +1,5 @@\n hostname R1\n-description old\n+interface Loopback9\n+ ip address 10.9.9.9 255.255.255.255\n end',
      added: 2, removed: 1, truncated: false
    },
    restore: { available: true, reason: null },
    ...overrides
  };
}

/** "Restore R1's configuration": a restore plan from the summary, waiting for its second confirmation. */
export function consoleRestorePlan(overrides: Record<string, unknown> = {}): AssistantConsoleRestorePlan {
  return {
    ...reviewBase(RESTORE_PLAN_ID),
    kind: 'console_restore',
    design: { node_id: 1 },
    destructive: true,
    confirm_required: true,
    preview: {
      kind: 'console_restore',
      target: reviewTarget,
      destructive: true,
      changes_device: true,
      summary: "restore R1's configuration to its snapshot",
      diff: {
        node: { node_id: 1, name: 'R1' },
        profile: { id: 'ios', name: 'Cisco IOS family' },
        taken_at: 1_700_000_010,
        checkpoint_file: CHECKPOINT_FILE,
        save: false,
        startup_note: RESTORE_STARTUP_NOTE
      },
      text: `  restore the configuration of R1 to its snapshot, from the checkpoint file ${CHECKPOINT_FILE} on the device`
    },
    ...overrides
  } as AssistantConsoleRestorePlan;
}
