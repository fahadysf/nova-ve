<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Link inspector (#473): Appearance, Link behavior and Capture for one canvas
  edge. A side panel beside the canvas (a bottom sheet below `sm`) that never
  changes zoom or selection. A collapsed point-to-point edge maps to two link
  records: appearance writes both, behavior addresses the receiving TAP of
  the chosen direction, and capture asks for a named endpoint. A running
  capture is owned by `captureSession`, so closing the panel keeps it going.
-->
<script lang="ts">
  import { onDestroy, onMount, tick } from 'svelte';
  import { get } from 'svelte/store';
  import type { Edge } from '@xyflow/svelte';
  import { X } from 'lucide-svelte';
  import LinkAdvancedImpairment from './LinkAdvancedImpairment.svelte';
  import { labState, type LabEditorState } from '$lib/stores/labState';
  import { hostCaptureStore } from '$lib/services/cluster';
  import {
    CAPTURE_DURATION_CHOICES_S,
    CAPTURE_DURATION_DEFAULT_S,
    captureUnavailableReason,
  } from '$lib/services/interfaceCapture';
  import {
    cancelCapture,
    captureSession,
    downloadLastCapture,
    startCapture,
  } from '$lib/services/captureSession';
  import {
    DEFAULT_CONTROL,
    IMPAIRMENT_FIELDS,
    LINK_SHAPE_LIMITS,
    basicProfilesDiffer,
    capturePointLabel,
    carrierTargets,
    defaultDirection,
    describeProfile,
    describeRuntimeFailure,
    directionOptions,
    edgeEndpoints,
    edgeLinkIds,
    impairmentTargets,
    postLinkRuntime,
    profileOf,
    profilesDiffer,
    readLinkRuntime,
    resetTargets,
    statusFor,
    validateProfile,
    type DirectionId,
    type EndpointStatus,
    type ImpairmentField,
    type LinkEndpointInfo,
    type LinkRuntimeResult,
    type LinkRuntimeSettings,
    type LinkRuntimeTarget,
  } from '$lib/services/linkRuntime';
  import {
    advancedProfilesDiffer,
    toAdvancedInput,
    validateAdvanced,
    type AdvancedErrors,
    type AdvancedInput,
  } from '$lib/services/linkAdvancedImpairment';
  import {
    CANVAS_APPEARANCE_FIELDS, canvasAppearancePreview,
    type CanvasLinkAppearance, type CanvasLinkAppearanceChange, type CanvasPreviewLink, type CanvasRevision,
  } from '$lib/services/canvasHistoryWire';
  import type { Link, LinkControl, LinkStyle } from '$lib/types';

  export let labPath: string;
  export let edge: Pick<Edge, 'id' | 'data'>;
  /** Locked canvas (or any read-only state): edits disabled, capture allowed. */
  export let readOnly = false;
  export let readOnlyReason = 'The canvas is locked. Unlock it to change link settings.';
  export let initialSection: 'appearance' | 'behavior' | 'capture' = 'appearance';
  /** Where focus goes on close; falls back to the element focused at open. */
  export let returnFocusTo: HTMLElement | SVGElement | null = null;
  export let onClose: () => void = () => {};
  /** Ask the page to re-read the lab (Reload and review after a conflict). */
  export let onSnapshotNeeded: () => void = () => {};
  export let onSaveAppearance: (
    changes: CanvasLinkAppearanceChange[],
    expected?: CanvasRevision,
  ) => Promise<number | null>;
  /** Adopt a post-write lab revision; the canvas passes its own guard. */
  export let onRevision: (revision: number) => void = (revision) => {
    const current = get(labState).revision;
    if (current === null || revision > current) labState.setRevision(revision);
  };

  const uid = `link-inspector-${Math.random().toString(36).slice(2, 9)}`;

  $: info = edgeEndpoints(edge, $labState);
  $: options = directionOptions(info);
  let direction: DirectionId = defaultDirection(edgeEndpoints(edge, get(labState)));
  $: selectedOption = options.find((option) => option.id === direction) ?? options[0] ?? null;
  $: targets = selectedOption?.targets ?? [];

  // ── runtime reports ──────────────────────────────────────────────────────
  let runtime: Record<string, LinkRuntimeResult> = {};
  let statuses: Record<string, EndpointStatus> = {};
  let loadingRuntime = false;

  function savedControlFrom(
    reports: Record<string, LinkRuntimeResult>,
    endpoint: LinkEndpointInfo
  ): LinkRuntimeSettings | LinkControl {
    return reports[endpoint.linkId]?.desired ?? endpoint.control ?? DEFAULT_CONTROL;
  }

  function isPersisted(endpoint: LinkEndpointInfo): boolean {
    return !endpoint.linkId.startsWith('tmp_');
  }

  /**
   * The lab revision the saved settings shown here were read at. Applies
   * send it as the expected revision, so a change another session made
   * since is refused as a conflict instead of being overwritten. Reads never
   * move the canvas's own revision forward (that would mask other changes
   * from its guarded writes).
   */
  let baseRevision: number | null = null;
  /** The canvas revision an external change was last handled at. */
  let handledExternalRevision: number | null = null;

  /** Read every endpoint; resolves with the newest revision read, if any. */
  async function loadRuntime(): Promise<number | null> {
    const endpoints = (info?.endpoints ?? []).filter(isPersisted);
    if (endpoints.length === 0) return null;
    loadingRuntime = true;
    const settled = await Promise.allSettled(
      endpoints.map((endpoint) => readLinkRuntime(labPath, endpoint.linkId))
    );
    loadingRuntime = false;
    if (destroyed) return null;
    const nextRuntime = { ...runtime };
    const nextStatuses = { ...statuses };
    let revision: number | null = null;
    settled.forEach((outcome, index) => {
      const linkId = endpoints[index].linkId;
      if (outcome.status === 'fulfilled') {
        nextRuntime[linkId] = outcome.value;
        nextStatuses[linkId] = statusFor(outcome.value);
        revision = Math.max(revision ?? 0, outcome.value.revision);
      } else {
        const reason = outcome.reason instanceof Error ? outcome.reason.message : 'unknown error';
        nextStatuses[linkId] = {
          kind: 'attention',
          label: 'Needs attention',
          detail: `Could not read the runtime state: ${reason}`,
        };
      }
    });
    runtime = nextRuntime;
    statuses = nextStatuses;
    if (revision !== null) baseRevision = revision;
    return revision;
  }

  /** Record apply results and mirror the saved control into the lab state. */
  function adoptResults(results: LinkRuntimeResult[]): void {
    const nextRuntime = { ...runtime };
    const nextStatuses = { ...statuses };
    const byId = new Map<string, LinkRuntimeResult>();
    for (const result of results) {
      nextRuntime[result.link_id] = result;
      nextStatuses[result.link_id] = statusFor(result);
      byId.set(result.link_id, result);
    }
    runtime = nextRuntime;
    statuses = nextStatuses;
    const links = get(labState).links;
    if (!links.some((link) => byId.has(String(link.id)))) return;
    labState.setLinks(
      links.map((link) => {
        const result = byId.get(String(link.id));
        return result ? { ...link, control: { ...result.desired } } : link;
      })
    );
  }

  function expectedRevision(): number {
    if (baseRevision !== null) return baseRevision;
    const current = get(labState).revision;
    if (typeof current === 'number') return current;
    const revisions = Object.values(runtime).map((report) => report.revision);
    return revisions.length ? Math.max(...revisions) : 0;
  }

  /** Whether the canvas's copy of an endpoint's saved settings differs from the one shown here. */
  function labDiffersFromShown(endpoints: LinkEndpointInfo[]): boolean {
    return endpoints.some((endpoint) => {
      const shown = runtime[endpoint.linkId]?.desired;
      if (!shown) return false;
      const lab = endpoint.control ?? DEFAULT_CONTROL;
      return (lab.up !== false) !== (shown.up !== false) || profilesDiffer(lab, shown);
    });
  }

  // Another session changed what this panel shows: re-read it, or, with
  // unsaved edits, ask for a review instead of letting Apply overwrite it.
  $: labRevision = $labState.revision;
  $: if (
    baseRevision !== null && typeof labRevision === 'number' && labRevision > baseRevision &&
    labRevision !== handledExternalRevision && !busy && !loadingRuntime &&
    labDiffersFromShown(info?.endpoints ?? [])
  ) {
    handledExternalRevision = labRevision;
    handleExternalChange();
  }

  function handleExternalChange() {
    if (dirty) {
      conflict = true;
      banner = {
        tone: 'warning',
        message:
          'Another session changed the saved settings of this link. ' +
          'Reload and review them before applying your values.',
      };
      announce(banner.message);
      return;
    }
    void loadRuntime();
  }

  // ── behavior form ────────────────────────────────────────────────────────
  type FormValues = Record<ImpairmentField, string>;
  function toForm(control: Partial<LinkControl> | Partial<LinkRuntimeSettings> | null | undefined): FormValues {
    const profile = profileOf(control);
    return {
      delay_ms: String(profile.delay_ms),
      jitter_ms: String(profile.jitter_ms),
      loss_pct: String(profile.loss_pct),
      bandwidth_kbps: String(profile.bandwidth_kbps),
    };
  }

  let form: FormValues = toForm(DEFAULT_CONTROL);
  let errors: Partial<Record<ImpairmentField, string>> = {};
  let basicDirty = false;
  let advancedForm = toAdvancedInput(null);
  let advancedErrors: AdvancedErrors = {};
  let advancedDirty = false;
  let advancedOpen = false;
  $: dirty = basicDirty || advancedDirty;
  let overwriteConfirmed = false;
  let confirmDown = false;
  let pendingDirection: DirectionId | null = null;
  let keepDirectionButton: HTMLButtonElement | null = null;
  let busy = false;
  let conflict = false;
  let banner: { tone: 'success' | 'warning' | 'error' | 'info'; message: string } | null = null;
  let lastPrefillKey = '';

  // Re-prefill from the saved profile when the direction or the saved
  // values change, unless the operator has unsaved edits (kept on failure
  // and across a reload).
  $: saved = targets.map((endpoint) => savedControlFrom(runtime, endpoint));
  $: prefillKey = JSON.stringify([
    direction,
    targets.map((endpoint) => endpoint.linkId),
    saved.map((control) => [profileOf(control), toAdvancedInput(control.advanced)]),
  ]);
  $: if (prefillKey !== lastPrefillKey) {
    lastPrefillKey = prefillKey;
    overwriteConfirmed = false;
    confirmDown = false;
    if (!basicDirty) {
      form = toForm(saved[0]);
      errors = {};
    }
    if (!advancedDirty) {
      advancedForm = toAdvancedInput(saved[0]?.advanced);
      advancedErrors = {};
    }
  }

  $: paired = direction === 'both' && saved.length === 2;
  $: asymmetricBasic = paired && basicProfilesDiffer(saved[0], saved[1]);
  $: asymmetricAdvanced = paired && advancedProfilesDiffer(saved[0].advanced, saved[1].advanced);
  $: appliesBasic = basicDirty || !advancedDirty;
  $: overwriteNeeded = (appliesBasic && asymmetricBasic) || (advancedDirty && asymmetricAdvanced);
  $: burstSelected = advancedDirty
    ? advancedForm.loss_model === 'burst'
    : saved.some((control) => !!control.advanced?.burst_loss);
  $: unsupportedTargets = targets.filter((endpoint) => runtime[endpoint.linkId]?.supported === false);
  $: creating = targets.some((endpoint) => !isPersisted(endpoint));
  $: behaviorLocked = readOnly || creating || unsupportedTargets.length > 0
    || targets.length === 0 || pendingDirection !== null;
  $: advancedReason = advancedCapabilityReason(runtime, targets, loadingRuntime);
  $: advancedLocked = behaviorLocked || !!advancedReason;
  $: carrierUp = targets.some((endpoint) => savedControlFrom(runtime, endpoint).up !== false);
  $: carrierDown = targets.some((endpoint) => savedControlFrom(runtime, endpoint).up === false);
  $: targetNames = targets.map((endpoint) => endpoint.label).join(' and ');

  function advancedCapabilityReason(
    reports: Record<string, LinkRuntimeResult>,
    endpoints: LinkEndpointInfo[],
    loading: boolean,
  ): string {
    if (loading) return 'Checking advanced impairment support…';
    const unavailable = endpoints.find((endpoint) => reports[endpoint.linkId]?.advanced_impairment_supported !== true);
    if (!unavailable) return '';
    const report = reports[unavailable.linkId];
    if (!report) return 'Endpoint capability could not be read. Reopen Link settings to try again.';
    return report.advanced_impairment_reason || report.reasons?.[0]?.message
      || 'Update the network helper on this host to use advanced impairment.';
  }

  function setField(field: ImpairmentField, value: string) {
    if (!basicDirty && advancedDirty && asymmetricBasic) overwriteConfirmed = false;
    form = { ...form, [field]: value };
    basicDirty = true;
    advancedErrors = {};
    if (errors[field]) {
      const { [field]: _removed, ...rest } = errors;
      errors = rest;
    }
  }

  function setAdvanced<K extends keyof AdvancedInput>(field: K, value: AdvancedInput[K]) {
    if (!advancedDirty) overwriteConfirmed = false;
    advancedForm = { ...advancedForm, [field]: value };
    advancedDirty = true;
    advancedErrors = {};
  }

  function directionInput(): HTMLInputElement | null {
    return panelEl?.querySelector(`#${uid}-direction-${direction}`) ?? null;
  }

  async function selectDirection(id: DirectionId) {
    if (id === direction) return;
    if (!dirty) {
      direction = id;
      return;
    }
    // Keep the native radio group on the current draft's direction until
    // the operator confirms discarding it.
    const currentInput = directionInput();
    if (currentInput) currentInput.checked = true;
    confirmDown = false;
    pendingDirection = id;
    await tick();
    keepDirectionButton?.focus();
  }

  async function finishDirectionChange(discard: boolean) {
    const next = pendingDirection;
    pendingDirection = null;
    if (discard && next !== null) {
      basicDirty = false;
      advancedDirty = false;
      direction = next;
    }
    await tick();
    directionInput()?.focus();
  }

  type Action = 'apply' | 'reset' | 'down' | 'up';

  async function submit(action: Action) {
    if (behaviorLocked || busy) return;
    let requestTargets: LinkRuntimeTarget[];
    if (action === 'apply') {
      if ((advancedDirty && advancedLocked) || (overwriteNeeded && !overwriteConfirmed)) return;
      const validation = appliesBasic ? validateProfile(form) : null;
      if (validation && !validation.values) {
        errors = validation.errors;
        announce('Fix the highlighted link behavior fields before applying.');
        return;
      }
      const basic = validation?.values ?? null;
      let advanced: LinkRuntimeTarget['advanced'];
      for (const [index, control] of saved.entries()) {
        const proposed = validateAdvanced(
          advancedDirty ? advancedForm : toAdvancedInput(control.advanced),
          basic ?? profileOf(control),
        );
        if (!proposed.values) {
          if (advancedDirty || targets.length === 1) advancedErrors = proposed.errors;
          advancedOpen = true;
          const message = `${targets[index].label}: ${Object.values(proposed.errors)[0]}`;
          banner = { tone: 'error', message };
          announce(message);
          return;
        }
        if (advancedDirty) advanced = proposed.values;
      }
      requestTargets = impairmentTargets(targets, basic, advanced);
    } else if (action === 'reset') {
      requestTargets = resetTargets(targets);
    } else {
      requestTargets = carrierTargets(targets, action === 'up');
    }
    busy = true;
    banner = null;
    conflict = false;
    announce(action === 'down' ? `Bringing the link down at ${targetNames}…` : `Applying to ${targetNames}…`);
    try {
      const response = await postLinkRuntime(labPath, {
        expected_revision: expectedRevision(),
        mode: 'apply',
        targets: requestTargets,
      });
      if (destroyed) return;
      if (action === 'apply' || action === 'reset') {
        basicDirty = false;
        advancedDirty = false;
        lastPrefillKey = '';
      }
      confirmDown = false;
      adoptResults(response.data.results);
      baseRevision = response.data.revision;
      onRevision(response.data.revision);
      const summary = response.data.results
        .map((result) => {
          const endpoint = info?.endpoints.find((entry) => entry.linkId === result.link_id);
          return `${endpoint?.label ?? result.link_id}: ${statusFor(result).label}`;
        })
        .join('; ');
      banner = {
        tone: response.status === 'partial' ? 'warning' : 'success',
        message: response.message || summary,
      };
      announce(summary || response.message);
    } catch (error) {
      if (destroyed) return;
      const failure = describeRuntimeFailure(error);
      statuses = { ...statuses, ...failure.statuses };
      conflict = failure.kind === 'conflict';
      banner = { tone: 'error', message: failure.message };
      announce(failure.message);
    } finally {
      busy = false;
      keepFocusInPanel();
    }
  }

  async function reloadAndReview() {
    busy = true;
    try {
      onSnapshotNeeded();
      await loadRuntime();
    } finally {
      busy = false;
    }
    if (destroyed) return;
    conflict = false;
    banner = {
      tone: 'info',
      message: dirty
        ? 'Reloaded the saved settings. Your unsaved values are kept: review them and apply again.'
        : 'Reloaded the saved settings.',
    };
    announce(banner.message);
  }

  let downButton: HTMLButtonElement | null = null;
  let downConfirmButton: HTMLButtonElement | null = null;

  async function askBringDown() {
    confirmDown = true;
    await tick();
    downConfirmButton?.focus();
  }

  async function cancelBringDown() {
    confirmDown = false;
    await tick();
    downButton?.focus();
  }

  function statusTone(kind: EndpointStatus['kind']): string {
    switch (kind) {
      case 'applied': return 'border-emerald-500/40 bg-emerald-500/10 text-emerald-200';
      case 'pending': return 'border-sky-500/40 bg-sky-500/10 text-sky-200';
      case 'unavailable': return 'border-gray-600 bg-gray-800 text-gray-300';
      default: return 'border-amber-500/50 bg-amber-500/10 text-amber-200';
    }
  }

  function bannerTone(tone: string): string {
    switch (tone) {
      case 'success': return 'border-emerald-500/40 bg-emerald-500/10 text-emerald-200';
      case 'warning': return 'border-amber-500/50 bg-amber-500/10 text-amber-200';
      case 'error': return 'border-red-500/40 bg-red-500/10 text-red-200';
      default: return 'border-sky-500/40 bg-sky-500/10 text-sky-200';
    }
  }

  /** Which direction an endpoint's record shapes, for the status list. */
  function endpointScope(endpoint: LinkEndpointInfo): string {
    if (!info) return endpoint.label;
    if (info.kind === 'pair') {
      const peer = info.endpoints.find((entry) => entry.linkId !== endpoint.linkId);
      return peer ? `${peer.label} → ${endpoint.label}` : endpoint.label;
    }
    return `Arriving at ${endpoint.label}`;
  }

  function fieldHint(field: ImpairmentField, burst: boolean): string {
    const limit = LINK_SHAPE_LIMITS[field];
    const range = `${limit.min}–${limit.max.toLocaleString('en-US')} ${limit.unit}`;
    if (field === 'bandwidth_kbps') return `Default ${limit.default} = unlimited · ${range}`;
    if (field === 'jitter_ms') return `Default ${limit.default} · ${range}, at most the delay`;
    if (field === 'loss_pct' && burst) return 'This value applies only where Random loss is selected.';
    return `Default ${limit.default} · ${range}`;
  }

  // ── appearance ───────────────────────────────────────────────────────────
  type Appearance = { label: string; color: string; style_override: LinkStyle | null };
  const edgeData = (edge.data ?? {}) as { label?: string; color?: string; style_override?: LinkStyle | null };
  const openingLabId = get(labState).meta?.id;
  let appearanceGuard: CanvasRevision | undefined;
  let savedLinkAppearances = new Map<string, Appearance>();
  let appearanceOriginal: Appearance = readAppearance(edgeData);
  let linkLabel = appearanceOriginal.label;
  let linkColor = appearanceOriginal.color;
  let routing: '' | LinkStyle = appearanceOriginal.style_override ?? '';
  let appearanceSaving = false;
  let appearanceError = '';
  const FALLBACK_PICKER_COLOR = '#9ca3af';
  let lastCustomColor = /^#[0-9a-f]{6}$/i.test(linkColor) ? linkColor : FALLBACK_PICKER_COLOR;

  $: currentAppearance = { label: linkLabel, color: linkColor, style_override: routing || null } satisfies Appearance;
  $: appearanceChanges = changedAppearance(appearanceOriginal, currentAppearance);
  $: appearanceDirty = Object.keys(appearanceChanges).length > 0;
  $: pickerColor = /^#[0-9a-f]{6}$/i.test(linkColor) ? linkColor : lastCustomColor;
  $: defaultStyle = ((edge.data ?? {}) as { default_style?: LinkStyle }).default_style ?? 'orthogonal';

  const ROUTING_LABELS: Record<LinkStyle, string> = {
    orthogonal: 'Orthogonal',
    bezier: 'Curved',
    straight: 'Straight',
  };

  function readAppearance(values: CanvasLinkAppearance): Appearance {
    return {
      label: values.label ?? '',
      color: values.color ?? '',
      style_override: values.style_override ?? null,
    };
  }

  function changedAppearance(before: Appearance, after: Appearance): Partial<Appearance> {
    return {
      ...(before.label === after.label ? {} : { label: after.label }),
      ...(before.color === after.color ? {} : { color: after.color }),
      ...(before.style_override === after.style_override ? {} : { style_override: after.style_override }),
    };
  }

  function activeAppearanceLab(state: LabEditorState): boolean {
    return state.labId === labPath && state.meta?.id === openingLabId;
  }

  function readSavedAppearance(state: LabEditorState, currentEdge: Pick<Edge, 'id' | 'data'>) {
    if (!activeAppearanceLab(state)) return;
    const ids = new Set(edgeLinkIds(currentEdge));
    const selected = state.links.filter((link) => ids.has(String(link.id)));
    const representative = selected[0];
    if (!representative) return;
    appearanceGuard = openingLabId && state.revision !== null
      ? { labId: openingLabId, revision: state.revision }
      : undefined;
    savedLinkAppearances = new Map(selected.map((link) => [String(link.id), readAppearance(link)]));
    const saved = readAppearance(representative);
    if (CANVAS_APPEARANCE_FIELDS.every((field) => saved[field] === appearanceOriginal[field] && saved[field] === currentAppearance[field])) return;
    appearanceOriginal = saved;
    linkLabel = saved.label;
    linkColor = saved.color;
    if (/^#[0-9a-f]{6}$/i.test(saved.color)) lastCustomColor = saved.color;
    routing = saved.style_override ?? '';
  }

  function withoutAppearancePreview(link: CanvasPreviewLink): Link {
    if (!link[canvasAppearancePreview]) return link;
    const next = { ...link };
    delete next[canvasAppearancePreview];
    return next;
  }

  function previewAppearance(draft: Partial<Appearance>) {
    const state = get(labState);
    if (!activeAppearanceLab(state)) return;
    const ids = new Set(edgeLinkIds(edge));
    const hasDraft = Object.keys(draft).length > 0;
    let updated = false;
    const links = state.links.map((link: CanvasPreviewLink) => {
      const key = String(link.id);
      const previous = link[canvasAppearancePreview];
      if (!previous && (!hasDraft || !ids.has(key))) return link;
      const applied: Partial<Appearance> = ids.has(key) ? draft : {};
      let before: CanvasLinkAppearance = {};
      let next = link;
      for (const field of CANVAS_APPEARANCE_FIELDS) {
        const saved = previous && field in previous.before && link[field] === previous.draft[field]
          ? previous.before[field]
          : link[field];
        const replacement = applied[field] === undefined ? saved : applied[field];
        if (applied[field] !== undefined && replacement !== saved) before = { ...before, [field]: saved };
        if (replacement !== link[field]) next = { ...next, [field]: replacement };
      }
      if (Object.keys(before).length) {
        next = { ...next, [canvasAppearancePreview]: { before, draft: applied } };
      } else {
        next = withoutAppearancePreview(next);
      }
      updated ||= next !== link;
      return next;
    });
    if (updated) labState.setLinks(links);
  }

  let mounted = false;
  $: if (mounted) previewAppearance(appearanceChanges);
  $: if (mounted && !appearanceDirty && !appearanceSaving) readSavedAppearance($labState, edge);

  function setDefaultColor(useDefault: boolean) {
    if (useDefault) {
      if (/^#[0-9a-f]{6}$/i.test(linkColor)) lastCustomColor = linkColor;
      linkColor = '';
    } else {
      linkColor = lastCustomColor;
    }
  }

  function revertAppearance() {
    previewAppearance({});
    readSavedAppearance(get(labState), edge);
    appearanceError = '';
  }

  function guardAppearanceSave(state: LabEditorState, persistedIds: Set<string>, changes: Partial<Appearance>) {
    if (!activeAppearanceLab(state)) throw new Error('A different lab now occupies this path.');
    if (!appearanceGuard || state.revision === null || state.revision === appearanceGuard.revision) return appearanceGuard;
    // A viewport or runtime write can advance the lab while this form is open.
    // Use the newer revision only if each field we are editing still matches.
    const links = state.links.filter((link) => persistedIds.has(String(link.id)));
    const savedFieldsMatch = links.length === persistedIds.size && links.every((link: CanvasPreviewLink) => {
      const key = String(link.id);
      const original = savedLinkAppearances.get(key);
      const preview = link[canvasAppearancePreview];
      if (!original) return false;
      const saved = readAppearance(link);
      const beforePreview = readAppearance(preview?.before ?? {});
      return CANVAS_APPEARANCE_FIELDS.every((field) => {
        if (changes[field] === undefined) return true;
        const actual = preview && field in preview.before && link[field] === preview.draft[field]
          ? beforePreview[field] : saved[field];
        return actual === original[field];
      });
    });
    if (!savedFieldsMatch) throw new Error('The lab changed while you were editing this link. Revert to review the saved appearance.');
    return { labId: appearanceGuard.labId, revision: state.revision };
  }

  async function saveAppearance() {
    if (readOnly || appearanceSaving) return;
    const values = { ...currentAppearance };
    const changes = { ...appearanceChanges };
    const persistedIds = new Set(edgeLinkIds(edge).filter((id) => !id.startsWith('tmp_')));
    const state = get(labState);
    appearanceSaving = true;
    appearanceError = '';
    try {
      const guard = guardAppearanceSave(state, persistedIds, changes);
      const revision = persistedIds.size ? await onSaveAppearance(
        Array.from(persistedIds, (link_id) => ({ link_id, ...changes })),
        guard,
      ) : null;
      if (destroyed) return;
      if (persistedIds.size && revision === null) {
        throw new Error('Could not confirm the saved appearance. Revert to review the latest settings.');
      }
      // This receipt cannot make older runtime settings safe to apply
      // over intervening writes.
      if (revision !== null && baseRevision !== null && guard?.revision === baseRevision && revision === baseRevision + 1) {
        baseRevision = revision;
      }
      const links = get(labState).links;
      const savedLinks = links.map(withoutAppearancePreview);
      if (savedLinks.some((link, index) => link !== links[index])) labState.setLinks(savedLinks);
      appearanceOriginal = values;
      announce('Appearance saved.');
    } catch (error) {
      if (destroyed) return;
      appearanceError = error instanceof Error ? error.message : 'The appearance could not be saved.';
      announce(appearanceError);
    } finally {
      appearanceSaving = false;
      keepFocusInPanel();
    }
  }

  // ── capture ──────────────────────────────────────────────────────────────
  // A spoke has one capturable endpoint; a pair asks the operator to pick.
  const openingInfo = edgeEndpoints(edge, get(labState));
  let captureLinkId: string | null =
    openingInfo?.kind === 'spoke' ? openingInfo.endpoints[0]?.linkId ?? null : null;
  let captureDurationS: number = CAPTURE_DURATION_DEFAULT_S;
  let now = Date.now();

  $: session = $captureSession;
  $: sessionEndpoint = session && session.target.labPath === labPath
    ? info?.endpoints.find(
        (endpoint) =>
          endpoint.nodeId === session.target.nodeId && endpoint.interfaceIndex === session.target.interfaceIndex
      ) ?? null
    : null;
  // A running capture on this edge keeps its endpoint selected.
  $: if (sessionEndpoint && session?.status === 'capturing' && captureLinkId !== sessionEndpoint.linkId) {
    captureLinkId = sessionEndpoint.linkId;
  }
  $: captureEndpoint = info?.endpoints.find((endpoint) => endpoint.linkId === captureLinkId) ?? null;
  $: captureNode = captureEndpoint ? $labState.nodes[String(captureEndpoint.nodeId)] : null;
  $: captureReason = captureEndpoint ? captureUnavailableReason(captureNode, $hostCaptureStore) : '';
  $: captureBusy = session?.status === 'capturing';
  $: ownSession = sessionEndpoint ? session : null;
  $: captureElsewhere = captureBusy && !ownSession;
  $: elapsedS = ownSession ? Math.min(Math.max(0, Math.round((now - ownSession.startedAtMs) / 1000)), ownSession.durationS) : 0;

  const STOP_REASONS: Record<string, string> = {
    duration: 'the duration limit was reached',
    packet_limit: 'the packet limit was reached',
    byte_limit: 'the size limit was reached',
  };

  function stopReasonText(reason: string | null | undefined): string {
    if (!reason) return 'the server did not say why';
    return STOP_REASONS[reason] ?? reason;
  }

  function startEdgeCapture() {
    const endpoint = captureEndpoint;
    if (!endpoint || captureBusy || captureReason) return;
    startCapture(
      { labPath, nodeId: endpoint.nodeId, interfaceIndex: endpoint.interfaceIndex },
      {
        durationS: captureDurationS,
        interfaceName: endpoint.interfaceName,
        nodeName: endpoint.nodeName,
        capturePoint: capturePointLabel(endpoint),
      }
    );
    announce(`Capturing on ${endpoint.label} for ${captureDurationS} seconds.`);
  }

  let lastSessionAnnounce = '';
  $: if (ownSession && ownSession.status !== 'capturing') {
    const key = `${ownSession.startedAtMs}:${ownSession.status}`;
    if (key !== lastSessionAnnounce) {
      lastSessionAnnounce = key;
      const where = sessionEndpoint?.label ?? ownSession.interfaceName;
      if (ownSession.status === 'saved') {
        const packets = ownSession.result?.packets;
        announce(
          packets === 0
            ? `Capture on ${where} finished with no packets.`
            : `Capture on ${where} finished${packets != null ? ` with ${packets} packets` : ''}.`
        );
      } else {
        announce(`Capture on ${where}: ${ownSession.message}`);
      }
    }
  }

  // ── focus, Escape, live region ───────────────────────────────────────────
  let panelEl: HTMLElement | null = null;
  let headingEl: HTMLElement | null = null;
  let behaviorHeadingEl: HTMLElement | null = null;
  let captureHeadingEl: HTMLElement | null = null;
  let fallbackReturnFocus: HTMLElement | SVGElement | null = null;
  let announcement = '';
  let destroyed = false;

  function announce(message: string) {
    announcement = message;
  }

  /**
   * A control that disables itself after use (Save, Apply) drops focus to
   * the document body. Keep it in the panel so Escape and Tab still work.
   */
  async function keepFocusInPanel() {
    await tick();
    if (destroyed || !panelEl) return;
    const active = document.activeElement;
    const disabled = active instanceof HTMLButtonElement && active.disabled;
    if (!active || active === document.body || disabled) panelEl.focus();
  }

  /** Escape while focus has fallen out of the page (body) still closes. */
  function handleWindowKeyDown(event: KeyboardEvent) {
    if (event.key !== 'Escape' || event.defaultPrevented) return;
    const active = document.activeElement;
    if (active && active !== document.body) return;
    handleKeyDown(event);
  }

  export function handleKeyDown(event: KeyboardEvent) {
    if (event.key !== 'Escape' || event.isComposing || event.defaultPrevented) return;
    event.preventDefault();
    event.stopPropagation();
    if (confirmDown) {
      void cancelBringDown();
      return;
    }
    if (pendingDirection !== null) {
      void finishDirectionChange(false);
      return;
    }
    onClose();
  }

  onMount(() => {
    fallbackReturnFocus =
      document.activeElement instanceof HTMLElement || document.activeElement instanceof SVGElement
        ? document.activeElement
        : null;
    mounted = true;
    const ticker = setInterval(() => (now = Date.now()), 1000);
    void tick().then(() => {
      const target = initialSection === 'capture'
        ? captureHeadingEl
        : initialSection === 'behavior'
          ? behaviorHeadingEl
          : headingEl;
      target?.scrollIntoView?.({ block: 'start' });
      target?.focus();
    });
    void loadRuntime();
    return () => clearInterval(ticker);
  });

  onDestroy(() => {
    destroyed = true;
    // An unsaved appearance preview is discarded with the panel.
    if (mounted && appearanceDirty) previewAppearance({});
    const target = returnFocusTo?.isConnected
      ? returnFocusTo
      : fallbackReturnFocus?.isConnected
        ? fallbackReturnFocus
        : null;
    if (target && !panelEl?.contains(target)) target.focus();
  });

  const inputClass =
    'w-full rounded-lg border bg-gray-950 px-2 py-1.5 font-mono text-[12px] text-gray-100 outline-none transition focus:ring-1 disabled:cursor-not-allowed disabled:opacity-60';
  function fieldClass(error: string | undefined): string {
    return error
      ? `${inputClass} border-[color:var(--border-error)] focus:ring-[color:var(--focus-ring-error)]`
      : `${inputClass} border-gray-700 focus:border-[color:var(--focus-border)] focus:ring-[color:var(--focus-ring)]`;
  }
  const buttonClass =
    'rounded-lg border border-gray-600 px-2.5 py-1.5 text-[11px] font-medium text-gray-100 transition hover:border-gray-400 hover:bg-gray-800 focus:outline-none focus-visible:ring-2 focus-visible:ring-[color:var(--accent-ring)] disabled:cursor-not-allowed disabled:opacity-50';
  const primaryButtonClass =
    'rounded-lg border border-transparent bg-[color:var(--primary-action)] px-2.5 py-1.5 text-[11px] font-semibold text-[color:var(--fg-on-accent)] transition hover:bg-[color:var(--primary-action-hover)] focus:outline-none focus-visible:ring-2 focus-visible:ring-[color:var(--accent-ring)] disabled:cursor-not-allowed disabled:opacity-50';
  const dangerButtonClass =
    'rounded-lg border border-red-500/50 px-2.5 py-1.5 text-[11px] font-medium text-red-200 transition hover:bg-red-500/10 focus:outline-none focus-visible:ring-2 focus-visible:ring-red-400/50 disabled:cursor-not-allowed disabled:opacity-50';
  const sectionHeadingClass =
    'text-[10px] font-semibold uppercase tracking-[0.05em] text-gray-400 outline-none focus-visible:ring-2 focus-visible:ring-[color:var(--accent-ring)] rounded';
</script>

<svelte:window on:keydown={handleWindowKeyDown} />

<div
  bind:this={panelEl}
  class="nokey fixed inset-x-0 bottom-0 z-40 flex max-h-[75vh] flex-col rounded-t-2xl border-t border-gray-700 bg-gray-900/95 text-[12px] text-gray-200 shadow-2xl shadow-black/40 backdrop-blur sm:absolute sm:inset-x-auto sm:bottom-16 sm:right-3 sm:top-3 sm:max-h-none sm:w-[360px] sm:rounded-xl sm:border"
  role="dialog"
  tabindex="-1"
  aria-modal="false"
  aria-labelledby={`${uid}-heading`}
  data-testid="link-inspector"
  data-edge-id={edge.id}
  on:keydown={handleKeyDown}
>
  <header class="flex items-start justify-between gap-2 border-b border-gray-800 px-4 py-3">
    <div class="min-w-0">
      <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">
        {info?.kind === 'spoke' ? 'Link to a shared network' : 'Link settings'}
      </div>
      <h2
        id={`${uid}-heading`}
        bind:this={headingEl}
        tabindex="-1"
        class="mt-0.5 break-words font-mono text-[13px] font-semibold text-gray-100 outline-none focus-visible:ring-2 focus-visible:ring-[color:var(--accent-ring)] rounded"
        data-testid="link-inspector-heading"
      >
        {info?.heading ?? 'Link'}
      </h2>
    </div>
    <button
      type="button"
      class="shrink-0 rounded-lg border border-gray-700 p-1.5 text-gray-400 transition hover:border-gray-500 hover:text-gray-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-[color:var(--accent-ring)]"
      aria-label="Close link settings"
      data-testid="link-inspector-close"
      on:click={onClose}
    >
      <X class="h-3.5 w-3.5" aria-hidden="true" />
    </button>
  </header>

  <div class="sr-only" aria-live="polite" role="status" data-testid="link-inspector-live">{announcement}</div>

  <div class="min-h-0 flex-1 space-y-4 overflow-y-auto px-4 pb-16 pt-3 sm:pb-3">
    {#if !info}
      <p class="text-gray-400" data-testid="link-inspector-missing">This link no longer exists.</p>
    {:else}
      {#if readOnly}
        <p
          class="rounded-lg border border-gray-700 bg-gray-800/60 px-3 py-2 text-[11px] text-gray-300"
          data-testid="link-inspector-readonly"
        >
          Read-only: {readOnlyReason} Packet capture is still available.
        </p>
      {/if}

      <!-- Appearance ------------------------------------------------------>
      <section aria-labelledby={`${uid}-appearance`} class="space-y-2" data-testid="link-inspector-appearance">
        <h3 id={`${uid}-appearance`} class={sectionHeadingClass} tabindex="-1">Appearance</h3>
        {#if info.kind === 'pair'}
          <p class="text-[11px] text-gray-500">One appearance for the drawn link; it is saved on both endpoint records.</p>
        {/if}
        <label class="block space-y-1">
          <span class="text-[11px] text-gray-400">Label</span>
          <input
            type="text"
            class={fieldClass(undefined)}
            bind:value={linkLabel}
            placeholder="No label"
            disabled={readOnly || appearanceSaving}
            data-testid="link-appearance-label"
          />
        </label>
        <fieldset class="space-y-1">
          <legend class="text-[11px] text-gray-400">Color</legend>
          <div class="flex items-center gap-3">
            <label class="inline-flex items-center gap-1.5 text-[11px] text-gray-300">
              <input
                type="checkbox"
                checked={linkColor === ''}
                disabled={readOnly || appearanceSaving}
                data-testid="link-appearance-color-default"
                on:change={(event) => setDefaultColor(event.currentTarget.checked)}
              />
              Lab default
            </label>
            <input
              type="color"
              class="h-7 w-10 cursor-pointer rounded border border-gray-700 bg-gray-950 disabled:cursor-not-allowed disabled:opacity-50"
              value={pickerColor}
              disabled={readOnly || appearanceSaving || linkColor === ''}
              aria-label="Link color"
              data-testid="link-appearance-color"
              on:input={(event) => {
                linkColor = event.currentTarget.value;
                lastCustomColor = linkColor;
              }}
            />
          </div>
        </fieldset>
        <label class="block space-y-1">
          <span class="text-[11px] text-gray-400">Line routing</span>
          <select
            class={fieldClass(undefined)}
            bind:value={routing}
            disabled={readOnly || appearanceSaving}
            data-testid="link-appearance-routing"
          >
            <option value="">Lab default ({ROUTING_LABELS[defaultStyle] ?? defaultStyle})</option>
            <option value="orthogonal">Orthogonal</option>
            <option value="bezier">Curved</option>
            <option value="straight">Straight</option>
          </select>
        </label>
        {#if appearanceError}
          <p class="text-[11px] text-red-300" role="alert" data-testid="link-appearance-error">{appearanceError}</p>
        {/if}
        <div class="flex items-center gap-2 pt-1">
          <button
            type="button"
            class={primaryButtonClass}
            disabled={readOnly || !appearanceDirty || appearanceSaving}
            data-testid="link-appearance-save"
            on:click={saveAppearance}
          >
            {appearanceSaving ? 'Saving…' : 'Save appearance'}
          </button>
          <button
            type="button"
            class={buttonClass}
            disabled={readOnly || !appearanceDirty || appearanceSaving}
            data-testid="link-appearance-revert"
            on:click={revertAppearance}
          >
            Revert
          </button>
          {#if appearanceDirty}
            <span class="text-[10px] text-gray-500">Previewing on the canvas</span>
          {/if}
        </div>
      </section>

      <!-- Link behavior --------------------------------------------------->
      <section
        aria-labelledby={`${uid}-behavior`}
        class="space-y-2 border-t border-gray-800 pt-3"
        data-testid="link-inspector-behavior"
      >
        <h3 id={`${uid}-behavior`} bind:this={behaviorHeadingEl} class={sectionHeadingClass} tabindex="-1">
          Link behavior
        </h3>

        <fieldset class="space-y-1" disabled={busy}>
          <legend class="text-[11px] text-gray-400">
            {info.kind === 'pair' ? 'Direction' : 'Scope'}
          </legend>
          {#each options as option (option.id)}
            <label class="flex items-start gap-2 rounded-lg px-1 py-0.5 text-[11px] text-gray-200">
              <input
                id={`${uid}-direction-${option.id}`}
                type="radio"
                name={`${uid}-direction`}
                value={option.id}
                checked={direction === option.id}
                data-testid={`link-direction-${option.id}`}
                on:change={() => selectDirection(option.id)}
                class="mt-0.5"
              />
              <span>
                <span class="font-mono">{option.label}</span>
                <span class="block text-[10px] text-gray-500">{option.description}</span>
              </span>
            </label>
          {/each}
        </fieldset>

        {#if pendingDirection !== null}
          <div
            class="space-y-1.5 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-200"
            role="group"
            aria-labelledby={`${uid}-direction-discard`}
            data-testid="link-direction-confirm"
          >
            <p id={`${uid}-direction-discard`}>
              Discard unsaved link behavior changes and switch to {options.find((option) => option.id === pendingDirection)?.label}?
            </p>
            <div class="flex flex-wrap gap-2">
              <button
                type="button"
                bind:this={keepDirectionButton}
                class={buttonClass}
                on:click={() => finishDirectionChange(false)}
              >
                Keep editing
              </button>
              <button type="button" class={dangerButtonClass} on:click={() => finishDirectionChange(true)}>
                Discard and switch
              </button>
            </div>
          </div>
        {/if}

        <ul class="space-y-1.5" data-testid="link-endpoint-statuses" aria-label="Endpoint status">
          <!-- A pair lists the receiving endpoints in direction order: A → B (held by B) first. -->
          {#each (info.kind === 'pair' ? [...info.endpoints].reverse() : info.endpoints) as endpoint (endpoint.linkId)}
            {@const status = statuses[endpoint.linkId]}
            {@const saved = savedControlFrom(runtime, endpoint)}
            <li
              class="rounded-lg border border-gray-800 bg-gray-950/40 px-2.5 py-1.5"
              data-testid={`link-endpoint-status-${endpoint.linkId}`}
            >
              <div class="flex items-center justify-between gap-2">
                <span class="min-w-0 truncate font-mono text-[11px] text-gray-300">{endpointScope(endpoint)}</span>
                {#if status}
                  <span
                    class={`shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-semibold ${statusTone(status.kind)}`}
                    data-testid="link-status-chip"
                    data-status={status.kind}
                  >{status.label}</span>
                {:else if loadingRuntime}
                  <span class="shrink-0 text-[10px] text-gray-500">Reading…</span>
                {/if}
              </div>
              {#if status}
                <p class="mt-0.5 text-[10px] text-gray-400" data-testid="link-status-detail">{status.detail}</p>
              {/if}
              <p class="mt-0.5 text-[10px] text-gray-500" data-testid="link-status-saved">
                Saved: carrier {saved.up === false ? 'down' : 'up'}, {describeProfile(saved)}
              </p>
            </li>
          {/each}
        </ul>

        {#if creating}
          <p class="text-[11px] text-gray-400">This link is still being created; its behavior can be set once it is saved.</p>
        {:else if unsupportedTargets.length > 0}
          <p
            class="rounded-lg border border-gray-700 bg-gray-800/60 px-3 py-2 text-[11px] text-gray-300"
            data-testid="link-behavior-unavailable"
          >
            Runtime control is unavailable for {unsupportedTargets.map((endpoint) => endpoint.label).join(' and ')}:
            {runtime[unsupportedTargets[0].linkId]?.reasons[0]?.message ?? 'this host cannot control it.'}
            Appearance and capture still work.
          </p>
        {/if}

        {#if asymmetricBasic || asymmetricAdvanced}
          <div
            class="space-y-1 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-200"
            data-testid="link-asymmetric"
          >
            <p>The two directions have different saved profiles:</p>
            <ul class="space-y-0.5 font-mono text-[10px]">
              {#each options.filter((option) => option.id !== 'both') as option (option.id)}
                <li data-testid={`link-asymmetric-${option.id}`}>
                  {option.label}: {describeProfile(savedControlFrom(runtime, option.targets[0]))}
                </li>
              {/each}
            </ul>
            {#if overwriteNeeded}
              <label class="flex items-center gap-1.5 pt-1 text-amber-100">
                <input
                  type="checkbox"
                  bind:checked={overwriteConfirmed}
                  disabled={behaviorLocked || busy}
                  data-testid="link-overwrite-both"
                />
                Replace {appliesBasic && advancedDirty ? 'basic and advanced' : appliesBasic ? 'basic' : 'advanced'} settings in both directions
              </label>
              <p class="text-[10px] text-amber-200/80">Or choose one direction above to edit it on its own.</p>
            {:else}
              <p class="text-[10px] text-amber-200/80">Each direction keeps its settings for fields outside this edit.</p>
            {/if}
          </div>
        {/if}

        <div class="grid grid-cols-2 gap-2">
          {#each IMPAIRMENT_FIELDS as field (field)}
            {@const limit = LINK_SHAPE_LIMITS[field]}
            <label class="block space-y-0.5">
              <span class="text-[11px] text-gray-300">{limit.label} ({limit.unit})</span>
              <input
                type="number"
                inputmode="numeric"
                min={limit.min}
                max={limit.max}
                step="1"
                class={fieldClass(errors[field])}
                value={form[field]}
                disabled={behaviorLocked || busy}
                aria-invalid={errors[field] ? 'true' : undefined}
                aria-describedby={`${uid}-${field}-hint`}
                data-testid={`link-field-${field}`}
                on:input={(event) => setField(field, event.currentTarget.value)}
              />
              <span id={`${uid}-${field}-hint`} class="block text-[10px] text-gray-500">
                {#if errors[field]}
                  <span class="text-red-300" data-testid={`link-field-error-${field}`}>{errors[field]}</span>
                {:else}
                  {fieldHint(field, burstSelected)}
                {/if}
              </span>
            </label>
          {/each}
        </div>

        <LinkAdvancedImpairment
          {uid}
          form={advancedForm}
          errors={advancedErrors}
          bind:open={advancedOpen}
          disabled={advancedLocked || busy}
          reason={advancedReason}
          {fieldClass}
          onChange={setAdvanced}
        />

        {#if banner}
          <div
            class={`rounded-lg border px-3 py-2 text-[11px] ${bannerTone(banner.tone)}`}
            data-testid="link-behavior-banner"
            data-tone={banner.tone}
          >
            <p>{banner.message}</p>
            {#if conflict}
              <button
                type="button"
                class={`${buttonClass} mt-1.5`}
                disabled={busy}
                data-testid="link-reload-review"
                on:click={reloadAndReview}
              >
                Reload and review
              </button>
            {/if}
          </div>
        {/if}

        <div class="flex flex-wrap items-center gap-2">
          <button
            type="button"
            class={primaryButtonClass}
            disabled={behaviorLocked || busy || (advancedDirty && advancedLocked) || (overwriteNeeded && !overwriteConfirmed)}
            title={overwriteNeeded && !overwriteConfirmed ? 'Confirm replacing the settings in both directions first.' : undefined}
            data-testid="link-apply"
            on:click={() => submit('apply')}
          >
            {busy ? 'Working…' : 'Apply'}
          </button>
          <button
            type="button"
            class={buttonClass}
            disabled={behaviorLocked || busy}
            data-testid="link-reset"
            on:click={() => submit('reset')}
          >
            Reset impairment
          </button>
        </div>
        <p class="text-[10px] text-gray-500">
          Reset clears basic and advanced impairment for {targetNames || 'the selected direction'}.
          Apply and Reset keep the saved carrier state.
        </p>

        <div class="space-y-1.5 rounded-lg border border-gray-800 px-3 py-2" data-testid="link-carrier">
          <div class="text-[11px] font-medium text-gray-300">Carrier</div>
          <p class="text-[10px] text-gray-500" data-testid="link-carrier-target">
            Carrier changes at: <span class="font-mono text-gray-300">{targetNames || '—'}</span>
          </p>
          {#if confirmDown}
            <div
              class="space-y-1.5 rounded-lg border border-red-500/40 bg-red-500/10 px-2.5 py-2 text-[11px] text-red-100"
              role="group"
              aria-label="Confirm bringing the link down"
              data-testid="link-carrier-confirm"
            >
              <p>
                Bring the link down at {targetNames}? The device{targets.length > 1 ? 's' : ''} see the interface lose
                link and traffic through it stops in both directions until you bring it up. Saved shaping is kept.
              </p>
              <div class="flex gap-2">
                <button
                  type="button"
                  bind:this={downConfirmButton}
                  class={dangerButtonClass}
                  disabled={busy}
                  data-testid="link-carrier-down-confirm"
                  on:click={() => submit('down')}
                >
                  Bring link down
                </button>
                <button type="button" class={buttonClass} disabled={busy} on:click={cancelBringDown}>
                  Keep link up
                </button>
              </div>
            </div>
          {:else}
            <div class="flex flex-wrap gap-2">
              {#if carrierUp}
                <button
                  type="button"
                  bind:this={downButton}
                  class={dangerButtonClass}
                  disabled={behaviorLocked || busy}
                  data-testid="link-carrier-down"
                  on:click={askBringDown}
                >
                  Bring link down
                </button>
              {/if}
              {#if carrierDown}
                <button
                  type="button"
                  class={buttonClass}
                  disabled={behaviorLocked || busy}
                  data-testid="link-carrier-up"
                  on:click={() => submit('up')}
                >
                  Bring link up
                </button>
              {/if}
            </div>
            <p class="text-[10px] text-gray-500">
              Bringing a link down interrupts traffic through the interface; you confirm before it happens.
            </p>
          {/if}
        </div>
      </section>

      <!-- Capture --------------------------------------------------------->
      <section
        aria-labelledby={`${uid}-capture`}
        class="space-y-2 border-t border-gray-800 pt-3"
        data-testid="link-inspector-capture"
      >
        <h3 id={`${uid}-capture`} bind:this={captureHeadingEl} class={sectionHeadingClass} tabindex="-1">Capture</h3>
        <fieldset class="space-y-1" disabled={captureBusy}>
          <legend class="text-[11px] text-gray-400">
            {info.kind === 'pair' ? 'Pick the endpoint to observe' : 'Endpoint'}
          </legend>
          {#each info.endpoints as endpoint (endpoint.linkId)}
            <label class="flex items-center gap-2 px-1 py-0.5 text-[11px] text-gray-200">
              <input
                type="radio"
                name={`${uid}-capture-endpoint`}
                value={endpoint.linkId}
                checked={captureLinkId === endpoint.linkId}
                data-testid={`link-capture-endpoint-${endpoint.linkId}`}
                on:change={() => (captureLinkId = endpoint.linkId)}
              />
              <span class="font-mono">{endpoint.label}</span>
            </label>
          {/each}
        </fieldset>
        {#if info.kind === 'spoke'}
          <p class="text-[10px] text-gray-500" data-testid="link-capture-network-note">
            The network side ({info.networkName}) cannot be captured directly. Capture on this port, or on another
            device's port on the same network.
          </p>
        {/if}
        <p class="text-[10px] text-gray-500">
          A capture records what this host's interface saw; it cannot prove delivery inside the guest.
        </p>

        {#if ownSession?.status === 'capturing'}
          <div class="space-y-1.5 rounded-lg border border-blue-500/40 bg-blue-500/10 px-3 py-2 text-[11px] text-blue-200" data-testid="link-capture-progress">
            <p>Capturing on {sessionEndpoint?.label} · {elapsedS}s of {ownSession.durationS}s</p>
            <progress class="h-1.5 w-full" max={ownSession.durationS} value={elapsedS} aria-label="Capture progress"></progress>
            <p class="text-[10px] text-blue-200/80">Closing this panel keeps the capture running; the status bar shows it.</p>
            <button type="button" class={dangerButtonClass} data-testid="link-capture-cancel" on:click={cancelCapture}>
              Cancel capture
            </button>
          </div>
        {:else}
          <div class="flex items-end gap-2">
            <label class="block space-y-0.5">
              <span class="text-[11px] text-gray-400">Duration</span>
              <select class={fieldClass(undefined)} bind:value={captureDurationS} data-testid="link-capture-duration">
                {#each CAPTURE_DURATION_CHOICES_S as choice (choice)}
                  <option value={choice}>{choice} s</option>
                {/each}
              </select>
            </label>
            <button
              type="button"
              class={primaryButtonClass}
              disabled={!captureEndpoint || captureElsewhere || captureReason !== ''}
              data-testid="link-capture-start"
              on:click={startEdgeCapture}
            >
              Start capture
            </button>
          </div>
          <div class="text-[11px]" data-testid="link-capture-eligibility">
            {#if !captureEndpoint}
              <p class="text-gray-400">Choose which endpoint to capture on.</p>
            {:else}
              <p class="text-gray-300">
                Selected: <span class="font-mono">{captureEndpoint.label}</span> — {capturePointLabel(captureEndpoint)}
              </p>
              {#if captureElsewhere}
                <p class="text-gray-400">
                  Another capture is running on {session?.interfaceName}{session?.nodeName ? ` on ${session.nodeName}` : ''};
                  cancel it first.
                </p>
              {:else if captureReason}
                <p class="text-gray-400" data-testid="link-capture-unavailable">{captureReason}</p>
              {:else}
                <p class="text-emerald-200">Ready to capture for {captureDurationS} s.</p>
              {/if}
            {/if}
          </div>
        {/if}

        {#if ownSession && ownSession.status !== 'capturing'}
          <div
            class={`space-y-1 rounded-lg border px-3 py-2 text-[11px] ${ownSession.status === 'saved' ? 'border-emerald-500/40 text-emerald-200' : ownSession.status === 'failed' ? 'border-red-500/40 text-red-200' : 'border-gray-700 text-gray-300'}`}
            data-testid="link-capture-result"
            data-status={ownSession.status}
          >
            <p class="font-mono">{sessionEndpoint?.label} · {ownSession.capturePoint ?? 'host TAP'}</p>
            {#if ownSession.status === 'saved' && ownSession.result}
              {#if ownSession.result.packets === 0}
                <p data-testid="link-capture-zero">
                  No packets were captured in {ownSession.durationS} s. The PCAP is valid but empty: the interface saw
                  no traffic during the capture window.
                </p>
              {:else}
                <p data-testid="link-capture-packets">
                  {ownSession.result.packets != null ? `${ownSession.result.packets.toLocaleString()} packets` : 'Packet count not reported'}
                </p>
              {/if}
              <p>Stopped because {stopReasonText(ownSession.result.stopReason)}.</p>
              <p class="break-all text-[10px] text-gray-400">{ownSession.result.filename}</p>
              <button
                type="button"
                class={buttonClass}
                data-testid="link-capture-download"
                on:click={() => downloadLastCapture()}
              >
                Download PCAP
              </button>
            {:else}
              <p>{ownSession.message}</p>
            {/if}
          </div>
        {/if}
      </section>
    {/if}
  </div>
</div>
