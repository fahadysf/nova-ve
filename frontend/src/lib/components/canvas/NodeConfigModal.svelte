<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { createEventDispatcher, onDestroy } from 'svelte';
  import type { ComponentType } from 'svelte';
  import { Container, Cpu, HardDrive, Network } from 'lucide-svelte';
  import type {
    ConsoleMode,
    NodeCatalog,
    NodeCatalogExtraField,
    NodeCatalogPairedTemplate,
    NodeCatalogTemplate,
    NodeData,
    PlacementHost,
    PlacementOptions,
  } from '$lib/types';
  import { apiGetData, apiRequest } from '$lib/api';
  import { clusterEnabledStore, loadPlacementOptions, placementHostIdPayload, placementReasonLines, isClusterUnavailable } from '$lib/services/cluster';
  import { validateInterfaceNamingScheme } from '$lib/services/interfaceNaming';
  import {
    isTruthyMgmt,
    isValidIpv4,
    normalizeMgmtMode,
    normalizeMgmtNicPosition,
    validateOobMgmtConfig,
  } from '$lib/services/oobMgmt';
  import NodeConsoleLogin from './NodeConsoleLogin.svelte';

  export let open = false;
  export let mode: 'create' | 'edit' = 'create';
  export let catalog: NodeCatalog | null = null;
  export let catalogUnavailable = false;
  export let node: NodeData | null = null;
  export let submitting = false;
  export let labPath = '';

  type NodeTypeKey = NodeData['type'];
  type ConsoleModeValue = NodeData['console'];
  type SecondaryConsoleValue = ConsoleMode;
  type ConsoleOption = { value: ConsoleModeValue; label: string };
  type EnvEntry = { key: string; value: string; has_value?: boolean; clear_value?: boolean };
  type PortForwardDraft = {
    id: string;
    protocol: 'tcp' | 'udp';
    host_port: number | string;
    target_port: number | string;
    interface_index: number | string | null;
    target_ip: string;
    console_role: 'primary' | 'second' | null;
  };
  type ExtrasMap = Record<string, unknown>;
  type IourcStatus = {
    installed: boolean;
    directory: string;
    path: string | null;
    filename: string | null;
    size: number | null;
    hostname: string;
    fqdn: string;
    ips: string[];
    host_id: string | null;
  };

  type CreateSubmitPayload = {
    type: NodeTypeKey;
    template: string;
    image: string;
    name_prefix: string;
    count: number;
    placement: 'grid' | 'row';
    icon: string;
    cpu: number;
    ram: number;
    ethernet: number;
    console: NodeData['console'];
    second_console: SecondaryConsoleValue | null;
    delay: number;
    extras: ExtrasMap;
    interface_naming_scheme: string | null;
    /** #436 — null = Automatic placement; undefined = omit (legacy local). */
    placement_host_id?: string | null;
  };

  type CreatePairedSubmitPayload = {
    template_key: string;
    name_overrides: Record<string, string>;
  };

  type EditSubmitPayload = {
    name: string;
    icon: string;
    interface_naming_scheme: string | null;
    image?: string;
    cpu?: number;
    ram?: number;
    ethernet?: number;
    console?: NodeData['console'];
    second_console?: SecondaryConsoleValue | null;
    delay?: number;
    extras?: ExtrasMap;
    /** #436 — null = Automatic placement; undefined = omit (legacy local). */
    placement_host_id?: string | null;
  };

  const dispatch = createEventDispatcher<{
    cancel: void;
    submit:
      | { mode: 'create'; payload: CreateSubmitPayload }
      | { mode: 'create-paired'; payload: CreatePairedSubmitPayload }
      | { mode: 'edit'; nodeId: number; payload: EditSubmitPayload };
  }>();

  const NODE_TYPES: ReadonlyArray<{ key: NodeTypeKey; label: string; icon: ComponentType }> = [
    { key: 'qemu', label: 'QEMU', icon: Cpu },
    { key: 'docker', label: 'Docker', icon: Container },
    { key: 'iol', label: 'IOL', icon: Network },
    { key: 'dynamips', label: 'Dynamips', icon: HardDrive },
  ];
  const SIX_PROTOCOL_OPTIONS: ReadonlyArray<ConsoleOption> = [
    { value: 'telnet', label: 'telnet' },
    { value: 'vnc', label: 'vnc' },
    { value: 'rdp', label: 'rdp' },
    { value: 'ssh', label: 'ssh' },
    { value: 'http', label: 'http' },
    { value: 'https', label: 'https' },
  ];
  const CONSOLE_OPTIONS_BY_TYPE: Record<NodeTypeKey, ReadonlyArray<ConsoleOption>> = {
    qemu: SIX_PROTOCOL_OPTIONS,
    docker: SIX_PROTOCOL_OPTIONS,
    iol: [{ value: 'telnet', label: 'telnet' }],
    iou: [{ value: 'telnet', label: 'telnet' }],
    dynamips: [{ value: 'telnet', label: 'telnet' }],
  };
  const DEFAULT_FORWARD_PORTS: Record<string, number> = {
    rdp: 3389,
    ssh: 22,
    http: 80,
    https: 443,
  };
  const DEDICATED_EXTRAS_KEYS = new Set([
    'mgmt_access',
    'mgmt_nic_position',
    'mgmt_nic_index',
    'mgmt_mode',
    'mgmt_static_cidr',
    'mgmt_host_ip',
    'mgmt_dhcp_target',
    'port_forwards',
  ]);
  const SAVED_SECRET_PLACEHOLDER = '(saved — leave blank to keep)';
  const MAX_PORT_FORWARDS = 32;
  const DEFAULT_INTERFACE_NAMING = '';
  const DOCKER_INTERFACE_NAMING_FIXED = 'eth{n}';

  // #179 — vendor presets for the interface-naming scheme. Each preset
  // value is a comma-separated list (last entry carries the placeholder).
  // Empty value = (template default); 'custom' = whatever the operator
  // typed by hand. Presets just populate the freeform input — the input
  // remains the source of truth and is independently validated.
  type InterfaceNamingPreset = { label: string; value: string };
  const INTERFACE_NAMING_PRESETS: ReadonlyArray<InterfaceNamingPreset> = [
    { label: '(template default)', value: '' },
    { label: 'Linux — eth{n}', value: 'eth{n}' },
    { label: 'Cisco IOS — Gi{port}', value: 'Gi{port}' },
    { label: 'Cisco IOS-XE — Gi0/0/{n}', value: 'Gi0/0/{n}' },
    { label: 'Cisco IOL — e{bay}/{unit}', value: 'e{bay}/{unit}' },
    { label: 'Arista — Et{port}', value: 'Et{port}' },
    { label: 'Linux + mgmt0 — mgmt0,eth{n}', value: 'mgmt0,eth{n}' },
    { label: 'Juniper vMX — fxp0,ge-0/0/{n}', value: 'fxp0,ge-0/0/{n}' },
    { label: 'Arista + Management1 — Ma1,Et{port}', value: 'Ma1,Et{port}' },
    { label: 'Cisco IOSv-L2 — Ma0/0,Gi0/{n}', value: 'Ma0/0,Gi0/{n}' },
  ];
  const INTERFACE_NAMING_CUSTOM = '__custom__';

  let selectedType: NodeTypeKey = 'qemu';
  let selectedTemplateId = '';
  let pairedTemplateKey = '';
  let pairedNameOverrides: Record<string, string> = {};
  let name = '';
  let namePrefix = '';
  let image = '';
  let icon = '';
  let count = 1;
  let placement: 'grid' | 'row' = 'grid';
  let cpu = 1;
  let ram = 1024;
  let ethernet = 1;
  let consoleMode: NodeData['console'] = 'telnet';
  // '' = no secondary console (#268).
  let secondConsoleChoice = '';
  let delay = 0;
  let extras: ExtrasMap = {};
  let interfaceNamingScheme = DEFAULT_INTERFACE_NAMING;
  let dirty: Record<string, boolean> = {};
  let lastSignature = '';
  let lastImageConsoleDefaultsSignature = '';
  let iourcStatus: IourcStatus | null = null;
  let iourcLoading = false;
  let iourcError = '';

  // #436 — cluster placement choices for this node form. `null` while
  // unavailable (no cluster controller / single-host deployment): the host
  // control stays hidden and the payload omits the placement field.
  let placementOptions: PlacementOptions | null = null;
  let computeHostChoice = '';
  // F1 — the three states of the wire field: an absent field (legacy local
  // nodes), `null` (Automatic), and a pinned host id. A sentinel keeps the
  // absent state visible in the select; it never reaches the payload.
  const PLACEMENT_LOCAL_DEFAULT = '__local_default__';
  /** F1 — only a user change to the select ever writes the field. */
  let placementTouched = false;
  /** F11 — transient placement-probe failure; the control stays with a retry. */
  let placementError = '';
  /** The user chose to create with the controller-local default after a failed probe. */
  let placementLocalConfirmed = false;
  /** True once the probe proved there is no cluster controller (hide). */
  let placementUnavailable = false;
  let lastIourcStatusSignature = '';
  let showIourcUpload = false;
  let iourcUploadFile: File | null = null;
  let iourcUploading = false;
  let iourcUploadError = '';
  let displayedCapabilities: NodeCatalogTemplate['capabilities'] | null = null;

  function templateId(template: NodeCatalogTemplate): string {
    return `${template.type}:${template.key}`;
  }

  function templateForId(templateValue: string, source = catalog): NodeCatalogTemplate | undefined {
    return source?.templates.find((template) => templateId(template) === templateValue);
  }

  function templatesForType(type: NodeTypeKey): NodeCatalogTemplate[] {
    // #206 — exclude synthetic paired-child entries (paired_parent set). They
    // exist in the catalog so node.template lookups in edit mode + capability
    // gates can resolve them, but they must not surface as standalone choices
    // in the create-flow type tabs (operators reach paired children only via
    // the paired-template panel).
    return (catalog?.templates ?? [])
      .filter((template) => template.type === type && !template.paired_parent)
      .sort((a, b) =>
        a.name.localeCompare(b.name, undefined, { sensitivity: 'base' })
        || a.key.localeCompare(b.key, undefined, { sensitivity: 'base' })
      );
  }

  function consoleOptionsForType(type: NodeTypeKey, current: ConsoleModeValue): ConsoleOption[] {
    const options = [...CONSOLE_OPTIONS_BY_TYPE[type]];
    if (current === 'serial' && !options.some((option) => option.value === 'serial')) {
      options.push({ value: 'serial', label: 'serial (paired-template)' });
    }
    return options;
  }

  function fallbackConsoleModeForType(type: NodeTypeKey, requested: ConsoleModeValue): ConsoleModeValue {
    if (requested === 'serial') return requested;
    return CONSOLE_OPTIONS_BY_TYPE[type].some((option) => option.value === requested)
      ? requested
      : CONSOLE_OPTIONS_BY_TYPE[type][0].value;
  }

  // #268 — secondary console options: every mode the node type supports
  // except the chosen primary, plus an explicit "none". A paired-template
  // serial primary allows any standard mode as its secondary.
  const SECONDARY_NONE_VALUE = '';
  const ALL_SECONDARY_MODES: ReadonlyArray<ConsoleOption> = SIX_PROTOCOL_OPTIONS;

  function secondConsoleOptionsFor(type: NodeTypeKey, primary: ConsoleModeValue): Array<{ value: string; label: string }> {
    const supported = primary === 'serial'
      ? [...ALL_SECONDARY_MODES]
      : ALL_SECONDARY_MODES.filter((mode) =>
          CONSOLE_OPTIONS_BY_TYPE[type].some((candidate) => candidate.value === mode.value)
        );
    const options = supported.filter((mode) => mode.value !== primary);
    return [{ value: SECONDARY_NONE_VALUE, label: 'none' }, ...options];
  }

  function supportsPortForwards(type: NodeTypeKey): boolean {
    return type === 'qemu' || type === 'docker';
  }

  function isPlatformDesktopTemplate(): boolean {
    const key = (mode === 'edit' && node ? node.template : selectedTemplate?.key) ?? '';
    const type = mode === 'edit' && node ? node.type : selectedTemplate?.type ?? selectedType;
    return type === 'docker' && (key === 'desktop' || key === 'browser');
  }

  function portForwardsList(source: ExtrasMap = extras): PortForwardDraft[] {
    const raw = source.port_forwards;
    if (!Array.isArray(raw)) return [];
    const seenIds = new Set<string>();
    return raw
      .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === 'object')
      .map((entry, idx) => {
        let id = String(entry.id ?? '').trim() || `rule-${idx}`;
        while (seenIds.has(id)) {
          id = `${id}-${idx}`;
        }
        seenIds.add(id);
        return {
          id,
          protocol: entry.protocol === 'udp' ? 'udp' : 'tcp',
          host_port: entry.host_port === undefined || entry.host_port === null ? 0 : (entry.host_port as number | string),
          target_port: entry.target_port === undefined || entry.target_port === null ? '' : (entry.target_port as number | string),
          interface_index:
            entry.interface_index === undefined || entry.interface_index === null || entry.interface_index === ''
              ? null
              : (entry.interface_index as number | string),
          target_ip: String(entry.target_ip ?? ''),
          console_role:
            entry.console_role === 'primary' || entry.console_role === 'second'
              ? entry.console_role
              : null,
        };
      });
  }

  function consoleRuleTargetPort(role: 'primary' | 'second', source: ExtrasMap = extras): string {
    const match = portForwardsList(source).find((rule) => rule.console_role === role);
    if (!match || match.target_port === '' || match.target_port === null || match.target_port === undefined) {
      return '';
    }
    return String(match.target_port);
  }
  function syncConsolePortForward(
    role: 'primary' | 'second',
    nextMode: string,
    explicitPort?: string,
    options: { markDirty?: boolean } = {},
  ) {
    const activeType = mode === 'edit' && node ? node.type : selectedTemplate?.type ?? selectedType;
    if (!supportsPortForwards(activeType)) return;
    const shouldMarkDirty = options.markDirty !== false;
    const writeForwards = (nextRules: PortForwardDraft[]) => {
      if (shouldMarkDirty) {
        setExtra('port_forwards', nextRules);
      } else {
        extras = { ...extras, port_forwards: nextRules };
      }
    };

    const current = portForwardsList();
    const withoutRole = current.filter((rule) => rule.console_role !== role);
    const existing = current.find((rule) => rule.console_role === role);
    const normalizedMode = String(nextMode || '').trim().toLowerCase();
    if (!normalizedMode || normalizedMode === 'serial') {
      if (existing) {
        writeForwards(withoutRole);
      }
      return;
    }

    const trimmedPort = explicitPort !== undefined ? explicitPort.trim() : undefined;
    if (normalizedMode === 'telnet' || normalizedMode === 'vnc') {
      if (trimmedPort === undefined || trimmedPort === '') {
        if (existing) {
          writeForwards(withoutRole);
        }
        return;
      }
      const parsed = /^-?\d+$/.test(trimmedPort) ? Number(trimmedPort) : Number.NaN;
      const targetPort: number | string = Number.isSafeInteger(parsed) ? parsed : trimmedPort;
      const updatedRule: PortForwardDraft = existing
        ? { ...existing, protocol: 'tcp', target_port: targetPort }
        : {
            id: `console-${role}`,
            protocol: 'tcp',
            host_port: 0,
            target_port: targetPort,
            interface_index: null,
            target_ip: '',
            console_role: role,
          };
      writeForwards([...withoutRole, updatedRule]);
      return;
    }

    if (normalizedMode === 'rdp' && isPlatformDesktopTemplate() && (trimmedPort === undefined || trimmedPort === '')) {
      if (existing) {
        writeForwards(withoutRole);
      }
      return;
    }

    const fallbackPort = DEFAULT_FORWARD_PORTS[normalizedMode];
    if (!fallbackPort) return;
    let targetPort: number | string = fallbackPort;
    if (trimmedPort !== undefined && trimmedPort !== '') {
      const parsed = /^-?\d+$/.test(trimmedPort) ? Number(trimmedPort) : Number.NaN;
      targetPort = Number.isSafeInteger(parsed) ? parsed : trimmedPort;
    }
    const updatedRule: PortForwardDraft = existing
      ? { ...existing, protocol: 'tcp', target_port: targetPort }
      : {
          id: `console-${role}`,
          protocol: 'tcp',
          host_port: 0,
          target_port: targetPort,
          interface_index: null,
          target_ip: '',
          console_role: role,
        };
    writeForwards([...withoutRole, updatedRule]);
  }

  let nextForwardSeq = 0;
  function nextForwardRuleId(existing: ReadonlyArray<{ id: string }>): string {
    const used = new Set(existing.map((rule) => rule.id));
    let candidate = '';
    do {
      nextForwardSeq += 1;
      candidate = `fwd-${nextForwardSeq}`;
    } while (used.has(candidate));
    return candidate;
  }

  function addPortForwardRule() {
    const current = portForwardsList();
    if (current.length >= MAX_PORT_FORWARDS) return;
    setExtra('port_forwards', [
      ...current,
      {
        id: nextForwardRuleId(current),
        protocol: 'tcp',
        host_port: 0,
        target_port: 8080,
        interface_index: null,
        target_ip: '',
        console_role: null,
      },
    ]);
  }

  function updatePortForwardRule(index: number, patch: Partial<PortForwardDraft>) {
    const current = portForwardsList();
    const target = current[index];
    if (!target) return;
    const next = current.slice();
    next[index] = {
      ...target,
      ...patch,
      protocol: target.console_role ? 'tcp' : (patch.protocol ?? target.protocol),
    };
    setExtra('port_forwards', next);
  }
  function removePortForwardRule(index: number) {
    const current = portForwardsList();
    if (!current[index]) return;
    const next = current.slice();
    next.splice(index, 1);
    setExtra('port_forwards', next);
  }

  function mgmtValidationError(
    nodeType: NodeTypeKey,
    ethCount: number,
    source: ExtrasMap,
  ): string | null {
    return validateOobMgmtConfig({
      nodeType,
      ethernet: ethCount,
      mgmtEnabled: isTruthyMgmt(source.mgmt_access),
      mgmtPosition: normalizeMgmtNicPosition(source.mgmt_nic_position),
      mgmtIndex: source.mgmt_nic_index,
      mgmtMode: nodeType === 'qemu' ? (source.mgmt_mode ?? 'dhcp_client') : 'dhcp_client',
      mgmtStaticCidr: source.mgmt_static_cidr,
      mgmtHostIp: source.mgmt_host_ip,
      mgmtDhcpTarget: source.mgmt_dhcp_target,
    });
  }

  function parseStrictInt(raw: unknown): number | null {
    if (typeof raw === 'number') {
      return Number.isSafeInteger(raw) ? raw : null;
    }
    if (typeof raw === 'string') {
      const trimmed = raw.trim();
      if (!/^-?\d+$/.test(trimmed)) return null;
      const parsed = Number(trimmed);
      return Number.isSafeInteger(parsed) ? parsed : null;
    }
    return null;
  }

  function portForwardsValidationError(
    nodeType: NodeTypeKey,
    source: ExtrasMap,
  ): string | null {
    if (!supportsPortForwards(nodeType)) return null;
    const rules = portForwardsList(source);
    if (rules.length > MAX_PORT_FORWARDS) {
      return `At most ${MAX_PORT_FORWARDS} port forward rules are allowed per node.`;
    }
    const seenRoles = new Set<string>();
    const seenHostBindings = new Set<string>();
    for (let i = 0; i < rules.length; i += 1) {
      const rule = rules[i];
      const label = `Port forward #${i + 1}`;
      if (rule.console_role) {
        if (rule.protocol !== 'tcp') {
          return `${label}: console-bound rules must use tcp.`;
        }
        if (seenRoles.has(rule.console_role)) {
          return `Duplicate port_forwards console_role: ${rule.console_role}.`;
        }
        seenRoles.add(rule.console_role);
      }
      const tp = parseStrictInt(rule.target_port);
      if (tp === null || tp < 1 || tp > 65535) {
        return `${label}: target port must be an integer between 1 and 65535.`;
      }
      const hp = parseStrictInt(rule.host_port);
      if (hp === null || (hp !== 0 && (hp < 1024 || hp > 65535))) {
        return `${label}: host port must be 0 (auto) or an integer between 1024 and 65535.`;
      }
      if (hp > 0) {
        const key = `${rule.protocol}:${hp}`;
        if (seenHostBindings.has(key)) {
          return `Duplicate port forward host binding: ${rule.protocol}/${hp}.`;
        }
        seenHostBindings.add(key);
      }
      if (rule.interface_index !== null && rule.interface_index !== undefined && rule.interface_index !== '') {
        const ifaceIdx = parseStrictInt(rule.interface_index);
        if (ifaceIdx === null || ifaceIdx < 0) {
          return `${label}: interface index must be a non-negative integer.`;
        }
      }
      const ip = rule.target_ip.trim();
      if (ip !== '') {
        if (!isValidIpv4(ip)) {
          return `${label}: target IP must be a valid IPv4 address.`;
        }
        if (nodeType !== 'docker' && ip.startsWith('127.')) {
          return `${label}: target IP cannot be 127.0.0.0/8 for non-Docker nodes.`;
        }
      }
    }
    return null;
  }

  function setMgmtAccess(value: string) {
    setExtra('mgmt_access', value);
    if (value === 'true' && !extras.mgmt_nic_position) {
      setExtra('mgmt_nic_position', 'last');
    }
  }

  function setMgmtNicPosition(value: string) {
    setExtra('mgmt_nic_position', value);
    if (value === 'manual' && (extras.mgmt_nic_index === undefined || extras.mgmt_nic_index === null || extras.mgmt_nic_index === '')) {
      setExtra('mgmt_nic_index', 0);
    }
  }

  function setMgmtMode(value: string) {
    const nextMode = normalizeMgmtMode(currentConsoleType, value);
    setExtra('mgmt_mode', nextMode);
  }

  function activeCredentialProtocols(
    primary: string,
    secondary: string,
  ): Array<{ proto: 'rdp' | 'vnc' | 'ssh' | 'telnet'; label: string }> {
    const chosen = new Set<string>([primary, secondary].filter(Boolean));
    const defs: Array<{ proto: 'rdp' | 'vnc' | 'ssh' | 'telnet'; label: string }> = [
      { proto: 'rdp', label: 'RDP' },
      { proto: 'vnc', label: 'VNC' },
      { proto: 'ssh', label: 'SSH' },
      { proto: 'telnet', label: 'Telnet' },
    ];
    return defs.filter((item) => chosen.has(item.proto));
  }

  function isCredentialSaved(proto: 'rdp' | 'vnc' | 'ssh' | 'telnet'): boolean {
    return Boolean(extras[`has_${proto}_password`]);
  }

  function toggleClearPassword(proto: 'rdp' | 'vnc' | 'ssh' | 'telnet', checked: boolean) {
    const clearKey = `clear_${proto}_password`;
    const next: ExtrasMap = { ...extras };
    if (checked) {
      next[clearKey] = true;
      next[`${proto}_password`] = '';
      extras = next;
      markDirty(`extras.${clearKey}`);
    } else {
      delete next[clearKey];
      extras = next;
      const nextDirty = { ...dirty };
      delete nextDirty[`extras.${clearKey}`];
      dirty = nextDirty;
    }
  }

  function displayedCapabilitiesFor(template: NodeCatalogTemplate | undefined) {
    return template?.capabilities ?? null;
  }

  function pairedTemplates(): NodeCatalogPairedTemplate[] {
    return [...(catalog?.paired_templates ?? [])].sort((a, b) =>
      a.name.localeCompare(b.name, undefined, { sensitivity: 'base' })
      || a.key.localeCompare(b.key, undefined, { sensitivity: 'base' })
    );
  }

  function pairedTemplateForKey(key: string): NodeCatalogPairedTemplate | undefined {
    return pairedTemplates().find((entry) => entry.key === key);
  }

  function setPairedNameOverride(childId: string, value: string) {
    pairedNameOverrides = { ...pairedNameOverrides, [childId]: value };
  }

  function firstAvailableType(): NodeTypeKey {
    for (const entry of NODE_TYPES) {
      if (templatesForType(entry.key).length > 0) {
        return entry.key;
      }
    }
    return 'qemu';
  }

  function firstTemplateIdOfType(type: NodeTypeKey): string {
    const candidates = templatesForType(type);
    const withImage = candidates.find((template) => template.images.length > 0);
    const chosen = withImage ?? candidates[0];
    return chosen ? templateId(chosen) : '';
  }

  function extrasSchemaFor(
    template: NodeCatalogTemplate | undefined,
    platform?: unknown,
  ): NodeCatalogExtraField[] {
    const fields = template?.extras_schema ?? [];
    if (template?.type !== 'dynamips') return fields;
    const profile = typeof platform === 'string' ? catalog?.dynamips_profiles?.[platform] : undefined;
    return (profile ?? fields).map((field) => field.key === 'platform' ? { ...field, type: 'readonly' } : field);
  }

  function selectValue(field: NodeCatalogExtraField, values: ExtrasMap): string {
    if (field.key === 'slot0' && !values.slot0 && field.options?.some((option) => option.ethernetPorts !== undefined)) {
      return String(field.default ?? '');
    }
    return String(values[field.key] ?? '');
  }

  function dynamipsEthernetCount(fields: NodeCatalogExtraField[], values: ExtrasMap): number {
    return fields.reduce((total, field) => {
      const selected = selectValue(field, values);
      return total + (field.options?.find((option) => option.value === selected)?.ethernetPorts ?? 0);
    }, 0);
  }

  /**
   * Options for a schema-driven select, with the current value guaranteed
   * present. #278: the qemu_version dropdown options are computed from the
   * host's installed versions at catalog time — a node/template pinned to a
   * version that was later uninstalled must still render (and save) its
   * stored value instead of silently snapping to the first option.
   */
  function selectOptionsFor(
    field: NodeCatalogExtraField,
    currentValue: string
  ): { value: string; label?: string }[] {
    const options = (field.options ?? []).map((option) => ({ ...option }));
    if (currentValue !== '' && !options.some((option) => option.value === currentValue)) {
      options.push({ value: currentValue, label: `${currentValue} (not installed)` });
    }
    return options;
  }

  function imageOptionFor(template: NodeCatalogTemplate | undefined, imageName: string) {
    return template?.images.find((entry) => entry.image === imageName);
  }

  function interfaceNamingErrorFor(value: string, type: NodeTypeKey): string | null {
    const trimmed = value.trim();
    if (type === 'docker') {
      if (trimmed === '' || trimmed === DOCKER_INTERFACE_NAMING_FIXED) return null;
      return `Docker uses ${DOCKER_INTERFACE_NAMING_FIXED}; the field is system-fixed.`;
    }
    return validateInterfaceNamingScheme(value);
  }

  function normalizedInterfaceNamingScheme(): string | null {
    const trimmed = interfaceNamingScheme.trim();
    return trimmed || null;
  }

  function presetValueFor(scheme: string): string {
    const trimmed = scheme.trim();
    const match = INTERFACE_NAMING_PRESETS.find((preset) => preset.value === trimmed);
    return match ? match.value : INTERFACE_NAMING_CUSTOM;
  }

  function applyInterfaceNamingPreset(presetValue: string) {
    if (presetValue === INTERFACE_NAMING_CUSTOM) {
      return;
    }
    interfaceNamingScheme = presetValue;
    markDirty('interfaceNamingScheme');
  }

  function normalizeIolConfig(type: NodeTypeKey | undefined, values: ExtrasMap): ExtrasMap {
    if ((type === 'iol' || type === 'iou') && values.config === 'Exported') {
      return { ...values, config: 'Unconfigured' };
    }
    return values;
  }

  function defaultExtrasFromTemplate(template: NodeCatalogTemplate | undefined): ExtrasMap {
    const result: ExtrasMap = {};
    for (const field of extrasSchemaFor(template)) {
      result[field.key] = field.default ?? (field.type === 'env' ? [] : '');
    }
    const declared = (template?.defaults?.extras ?? {}) as ExtrasMap;
    for (const [key, value] of Object.entries(declared)) {
      result[key] = value;
    }
    return normalizeIolConfig(template?.type, result);
  }

  function resetDirty() {
    dirty = {};
  }

  function markDirty(field: string) {
    dirty = { ...dirty, [field]: true };
  }

  function initializeForm() {
    if (!catalog) {
      return;
    }

    if (mode === 'edit' && node) {
      const matchingTemplate = catalog.templates.find(
        (template) => template.type === node.type && template.key === node.template
      ) ?? (node.type === 'iou' ? catalog.templates.find(
        (template) => template.type === 'iol' && template.key === node.template
      ) : undefined);
      selectedType = node.type;
      selectedTemplateId = matchingTemplate ? templateId(matchingTemplate) : firstTemplateIdOfType(node.type);
      name = node.name;
      namePrefix = node.name;
      image = node.image;
      icon = node.icon ?? '';
      count = 1;
      placement = 'grid';
      cpu = node.cpu;
      ram = node.ram;
      ethernet = node.ethernet;
      consoleMode = fallbackConsoleModeForType(node.type, node.console);
      secondConsoleChoice = node.secondConsole ?? '';
      delay = node.delay ?? 0;
      interfaceNamingScheme = node.interface_naming_scheme ?? DEFAULT_INTERFACE_NAMING;
      // #436 F1 — requested placement host: null reads as Automatic; an
      // absent field stays the legacy local default (its own select entry,
      // never written back unless the user changes it).
      computeHostChoice = node.placement_host_id === undefined
        ? PLACEMENT_LOCAL_DEFAULT
        : (node.placement_host_id ?? '');
      placementTouched = false;
      const baseExtras = defaultExtrasFromTemplate(matchingTemplate);
      const persistedExtras = ((node as unknown as { extras?: ExtrasMap }).extras ?? {}) as ExtrasMap;
      extras = normalizeIolConfig(node.type, { ...baseExtras, ...persistedExtras });
      resetDirty();
      applyImageConsoleDefaults(matchingTemplate, {
        overrideExisting: !Object.prototype.hasOwnProperty.call(persistedExtras, 'vnc_port'),
      });
      return;
    }

    selectedType = firstAvailableType();
    const templateValue = firstTemplateIdOfType(selectedType);
    selectedTemplateId = templateValue;
    pairedTemplateKey = '';
    pairedNameOverrides = {};
    name = '';
    count = 1;
    placement = 'grid';
    interfaceNamingScheme = DEFAULT_INTERFACE_NAMING;
    computeHostChoice = '';
    placementTouched = false;
    placementLocalConfirmed = false;
    resetDirty();
    applyTemplateDefaults(templateForId(templateValue), { force: true });
  }

  function applyTemplateDefaults(
    template: NodeCatalogTemplate | undefined,
    options: { force?: boolean } = {}
  ) {
    const force = options.force === true;
    if (force) icon = '';
    const setIfClean = <T>(field: string, current: T, next: T): T => {
      if (force || !dirty[field]) {
        return next;
      }
      return current;
    };

    if (!template) {
      image = setIfClean('image', image, '');
      cpu = setIfClean('cpu', cpu, 1);
      ram = setIfClean('ram', ram, 1024);
      ethernet = setIfClean('ethernet', ethernet, 1);
      consoleMode = setIfClean('consoleMode', consoleMode, fallbackConsoleModeForType(selectedType, 'telnet'));
      secondConsoleChoice = setIfClean('secondConsoleChoice', secondConsoleChoice, '');
      delay = setIfClean('delay', delay, 0);
      namePrefix = setIfClean('namePrefix', namePrefix, 'Node');
      extras = force ? {} : extras;
      return;
    }

    image = setIfClean('image', image, template.defaults.image);
    cpu = setIfClean('cpu', cpu, template.defaults.cpu);
    ram = setIfClean('ram', ram, template.defaults.ram);
    ethernet = setIfClean('ethernet', ethernet, template.defaults.ethernet);
    consoleMode = setIfClean(
      'consoleMode',
      consoleMode,
      fallbackConsoleModeForType(template.type, template.defaults.console_type),
    );
    secondConsoleChoice = setIfClean(
      'secondConsoleChoice',
      secondConsoleChoice,
      template.defaults.second_console ?? '',
    );
    delay = setIfClean('delay', delay, template.defaults.delay);
    namePrefix = setIfClean('namePrefix', namePrefix, template.name);

    const templateExtras = defaultExtrasFromTemplate(template);
    const nextExtras: ExtrasMap = {};
    for (const [key, value] of Object.entries(templateExtras)) {
      const dirtyKey = `extras.${key}`;
      if (!force && dirty[dirtyKey] && key in extras) {
        nextExtras[key] = extras[key];
      } else {
        nextExtras[key] = value;
      }
    }
    extras = nextExtras;
    applyImageConsoleDefaults(template, { overrideExisting: true });
    if ((force || !dirty.consoleMode) && !portForwardsList(nextExtras).some((r) => r.console_role === 'primary')) {
      syncConsolePortForward('primary', consoleMode, undefined, { markDirty: false });
    }
    if ((force || !dirty.secondConsoleChoice) && !portForwardsList(nextExtras).some((r) => r.console_role === 'second')) {
      syncConsolePortForward('second', secondConsoleChoice, undefined, { markDirty: false });
    }
  }

  function isStoppedOnly(field: string): boolean {
    return mode === 'edit' && node?.status === 2 && (catalog?.runtime_editability.stopped_only ?? []).includes(field);
  }

  function isExtraDisabled(field: NodeCatalogExtraField): boolean {
    return mode === 'edit' && node?.status === 2 && Boolean(field.stoppedOnly);
  }

  function setExtra(key: string, value: unknown) {
    extras = { ...extras, [key]: value };
    markDirty(`extras.${key}`);
  }

  function applyImageConsoleDefaults(
    template: NodeCatalogTemplate | undefined = selectedTemplate,
    options: { overrideExisting?: boolean } = {}
  ) {
    if (template?.type !== 'docker') return;
    if (!options.overrideExisting && extras.vnc_port !== undefined && extras.vnc_port !== null && extras.vnc_port !== '') {
      return;
    }
    const imageOption = imageOptionFor(template, image);
    const vncPort = imageOption?.vnc_port;
    if (typeof vncPort !== 'number' || !Number.isFinite(vncPort)) return;
    if (dirty['extras.vnc_port']) return;
    extras = { ...extras, vnc_port: vncPort };
  }

  function envEntries(value: unknown): EnvEntry[] {
    if (Array.isArray(value)) {
      return value.map((entry) => {
        if (entry && typeof entry === 'object') {
          const obj = entry as Partial<EnvEntry>;
          return {
            key: String(obj.key ?? ''),
            value: String(obj.value ?? ''),
            ...(obj.has_value ? { has_value: true } : {}),
            ...(obj.clear_value ? { clear_value: true } : {}),
          };
        }
        return { key: '', value: '' };
      });
    }
    return [];
  }

  function envSet(key: string, entries: EnvEntry[]) {
    setExtra(key, entries);
  }

  function envAdd(key: string) {
    envSet(key, [...envEntries(extras[key]), { key: '', value: '' }]);
  }

  function envRemove(key: string, index: number) {
    const next = envEntries(extras[key]).slice();
    next.splice(index, 1);
    envSet(key, next);
  }

  function envUpdate(key: string, index: number, field: 'key' | 'value', value: string) {
    const next = envEntries(extras[key]).slice();
    if (!next[index]) {
      return;
    }
    const updated: EnvEntry = { ...next[index], [field]: value };
    if (field === 'key' && updated.has_value && updated.value === '') {
      delete updated.has_value;
      delete updated.clear_value;
    }
    if (field === 'value' && value !== '') {
      delete updated.clear_value;
    }
    next[index] = updated;
    envSet(key, next);
  }

  function envToggleClear(key: string, index: number, checked: boolean) {
    const next = envEntries(extras[key]).slice();
    if (!next[index]) return;
    const updated: EnvEntry = { ...next[index] };
    if (checked) {
      updated.clear_value = true;
      updated.value = '';
    } else {
      delete updated.clear_value;
    }
    next[index] = updated;
    envSet(key, next);
  }
  function selectType(type: NodeTypeKey) {
    if (mode === 'edit' || type === selectedType) {
      return;
    }
    if (templatesForType(type).length === 0) {
      return;
    }
    selectedType = type;
    selectedTemplateId = firstTemplateIdOfType(type);
    applyTemplateDefaults(templateForId(selectedTemplateId), { force: true });
    resetDirty();
  }

  function secondaryConsoleValue(): SecondaryConsoleValue | null {
    return secondConsoleChoice === SECONDARY_NONE_VALUE
      ? null
      : (secondConsoleChoice as SecondaryConsoleValue);
  }

  /** #436 — display label for a placement host choice. */
  function placementHostLabel(host: PlacementHost): string {
    const name = host.name?.trim() || host.id;
    return host.is_local === true ? `${name} (local)` : name;
  }

  /** Resolve a host id using the loaded choices; the raw id is the fallback.
   * F13 — for the node's assigned host, the controller-resolved name wins. */
  function resolveHostName(hostId: string): string {
    if (mode === 'edit' && node && node.assigned_host_id === hostId && node.assigned_host_name?.trim()) {
      return node.assigned_host_name.trim();
    }
    return placementHosts.find((host) => host.id === hostId)?.name?.trim() || hostId;
  }

  /**
   * #436 F1 — normalize the host choice into the wire field, preserving the
   * three states. In edit mode an *unchanged* field is echoed exactly: a
   * legacy node without the field keeps it absent (a rename must not turn
   * it into Automatic placement), a pin stays a pin, null stays null. Only
   * when the user changes the select is a new value written: Automatic
   * (`null`) or a host id.
   *
   * When placement options never loaded (single-host / no controller) the
   * field is omitted so legacy labs stay legacy; an edit of an already
   * pinned node echoes the existing pin back rather than silently clearing
   * it (F11).
   */
  function placementFieldForSubmit(): string | null | undefined {
    // "Local (default)" — chosen or untouched — keeps the field absent.
    if (computeHostChoice === PLACEMENT_LOCAL_DEFAULT) return undefined;
    if (mode === 'edit' && node && !placementTouched) {
      return node.placement_host_id;
    }
    const normalized = placementHostIdPayload(computeHostChoice, placementOptions);
    if (normalized !== undefined) return normalized;
    if (mode === 'edit' && node && node.placement_host_id !== undefined) return node.placement_host_id;
    return undefined;
  }

  function submitForm() {
    // #208c — interfaceNamingError gates only the single-node form. The
    // paired-template path doesn't surface the freeform interface-naming
    // input, so a stale validation error there must NOT block submission.
    if (!pairedActive && (interfaceNamingError || mgmtConfigError || portForwardsError)) return;
    if (placementCreateBlocked) return;
    if (mode === 'edit' && node) {
      // #639 — While running, only send fields editable at runtime so echoed
      // stopped-only fields (such as extras merged with newer template defaults)
      // never trigger a false-positive "Stop the node before changing: ..." error.
      if (node.status === 2) {
        dispatch('submit', {
          mode: 'edit',
          nodeId: node.id,
          payload: {
            name,
            icon,
            interface_naming_scheme: normalizedInterfaceNamingScheme(),
            placement_host_id: placementFieldForSubmit(),
          },
        });
        return;
      }
      const changedExtras = Object.fromEntries(Object.entries(extras).filter(([key]) => dirty[`extras.${key}`]));
      const editExtras = node.type === 'dynamips'
        ? (Object.keys(changedExtras).length ? changedExtras : undefined)
        : extras;
      dispatch('submit', {
        mode: 'edit',
        nodeId: node.id,
        payload: {
          name,
          image,
          icon,
          cpu,
          ram,
          ethernet,
          console: fallbackConsoleModeForType(node.type, consoleMode),
          second_console: secondaryConsoleValue(),
          delay,
          extras: editExtras,
          interface_naming_scheme: normalizedInterfaceNamingScheme(),
          placement_host_id: placementFieldForSubmit(),
        },
      });
      return;
    }

    if (pairedTemplateKey) {
      const paired = pairedTemplateForKey(pairedTemplateKey);
      if (!paired || paired.valid === false) return;
      const sanitizedOverrides: Record<string, string> = {};
      for (const child of paired.children) {
        const trimmed = pairedNameOverrides[child.id]?.trim();
        if (trimmed) {
          sanitizedOverrides[child.id] = trimmed;
        }
      }
      dispatch('submit', {
        mode: 'create-paired',
        payload: {
          template_key: pairedTemplateKey,
          name_overrides: sanitizedOverrides,
        },
      });
      return;
    }

    const template = templateForId(selectedTemplateId);
    if (!template) {
      return;
    }

    dispatch('submit', {
      mode: 'create',
      payload: {
        type: template.type,
        template: template.key,
        image,
        name_prefix: namePrefix,
        count,
        placement,
        icon,
        cpu,
        ram,
        ethernet,
        console: fallbackConsoleModeForType(template.type, consoleMode),
        second_console: secondaryConsoleValue(),
        delay,
        extras,
        interface_naming_scheme: normalizedInterfaceNamingScheme(),
        placement_host_id: placementFieldForSubmit(),
      },
    });
  }

  function onTemplateChange(event: Event) {
    const next = templateForId((event.currentTarget as HTMLSelectElement).value);
    if (next?.type === 'dynamips' && next.key !== selectedTemplate?.key) {
      dirty = Object.fromEntries(Object.entries(dirty).filter(([key]) =>
        key !== 'image' && !/^extras\.(platform|slot\d+|npe|midplane)$/.test(key)
      ));
    }
    applyTemplateDefaults(next);
  }

  // A catalog update changes the available choices, not the editing session.
  $: signature = `${mode}:${node?.id ?? 'create'}:${node?.status ?? 0}`;
  $: if (!open) {
    lastSignature = '';
  } else if (catalog && signature !== lastSignature) {
    lastSignature = signature;
    lastImageConsoleDefaultsSignature = '';
    initializeForm();
  }
  $: selectedTemplate = templateForId(selectedTemplateId, catalog);
  $: activeExtrasSchema = extrasSchemaFor(selectedTemplate, extras.platform);
  $: dynamipsPorts = dynamipsEthernetCount(activeExtrasSchema, extras);
  $: dynamipsMissingIoCard = activeExtrasSchema.find((field) => field.key === 'slot0')?.options
    ?.some((option) => option.value === extras.slot0 && option.ethernetPorts === 0) ?? false;
  $: defaultIcon = mode === 'edit' && selectedTemplate?.key !== node?.template
    ? undefined
    : selectedTemplate?.defaults.icon;
  $: iconAssets = catalog?.icon_assets ?? [];
  $: displayedCapabilities = displayedCapabilitiesFor(selectedTemplate);
  $: selectedImageOption = imageOptionFor(selectedTemplate, image);
  $: currentConsoleType = mode === 'edit' && node ? node.type : selectedTemplate?.type ?? selectedType;
  $: consoleOptions = consoleOptionsForType(currentConsoleType, consoleMode);
  $: secondConsoleOptions = secondConsoleOptionsFor(currentConsoleType, consoleMode);
  $: genericExtrasSchema = activeExtrasSchema.filter((field) => !DEDICATED_EXTRAS_KEYS.has(field.key));
  $: primaryTargetPortValue = consoleRuleTargetPort('primary', extras);
  $: secondTargetPortValue = consoleRuleTargetPort('second', extras);
  $: credentialProtocols = activeCredentialProtocols(consoleMode, secondConsoleChoice);
  $: mgmtEnabled = isTruthyMgmt(extras.mgmt_access);
  $: mgmtPosition = normalizeMgmtNicPosition(extras.mgmt_nic_position);
  $: mgmtMode = normalizeMgmtMode(currentConsoleType, extras.mgmt_mode);
  $: mgmtConfigError = mgmtValidationError(currentConsoleType, ethernet, extras);
  $: portForwardRows = portForwardsList(extras);
  $: portForwardsError = portForwardsValidationError(currentConsoleType, extras);
  // A secondary equal to the (possibly changed) primary is meaningless —
  // reset the choice instead of submitting an invalid pair.
  $: if (secondConsoleChoice !== SECONDARY_NONE_VALUE && secondConsoleChoice === consoleMode) {
    secondConsoleChoice = SECONDARY_NONE_VALUE;
    syncConsolePortForward('second', '');
  }
  $: if (
    supportsPortForwards(currentConsoleType) &&
    !(mode === 'edit' && node?.status === 2) &&
    !isStoppedOnly('extras') &&
    mgmtEnabled &&
    Number(ethernet) === 0 &&
    mgmtPosition === 'first'
  ) {
    setExtra('mgmt_nic_position', 'last');
  }
  $: visibleTemplates = catalog ? templatesForType(selectedType) : [];
  $: visiblePairedTemplates = catalog ? pairedTemplates() : [];
  $: selectedPairedTemplate = visiblePairedTemplates.find((entry) => entry.key === pairedTemplateKey);
  $: pairedActive = mode === 'create' && Boolean(pairedTemplateKey);
  $: iourcRelevant = !pairedActive && selectedTemplate?.type === 'iol';
  $: interfaceNamingError = interfaceNamingErrorFor(interfaceNamingScheme, selectedType);
  $: selectedInterfaceNamingPreset = presetValueFor(interfaceNamingScheme);
  $: iourcStatusSignature = `${open}:${iourcRelevant}:${selectedTemplate?.key ?? ''}`;
  $: if (iourcStatusSignature !== lastIourcStatusSignature) {
    lastIourcStatusSignature = iourcStatusSignature;
    if (open && iourcRelevant) {
      void fetchIourcStatus();
    } else {
      iourcStatus = null;
      iourcLoading = false;
      iourcError = '';
      showIourcUpload = false;
    }
  }

  // #436 — placement choices reload when the node being configured changes
  // (type / template / image / sizing) so the server can explain per-choice
  // eligibility. Debounced: cpu/ram are typed, not clicked.
  $: placementSignature = `${open}:${pairedActive}:${selectedType}:${selectedTemplate?.key ?? ''}:${image}:${cpu}:${ram}`;
  let lastPlacementSignature = '';
  let placementTimer: ReturnType<typeof setTimeout> | null = null;
  let placementRequestId = 0;
  $: if (placementSignature !== lastPlacementSignature) {
    lastPlacementSignature = placementSignature;
    if (placementTimer) clearTimeout(placementTimer);
    if (open && !pairedActive) {
      placementTimer = setTimeout(() => void fetchPlacementChoices(), 300);
    } else {
      placementOptions = null;
    }
  }

  async function fetchPlacementChoices() {
    const current = ++placementRequestId;
    try {
      const options = await loadPlacementOptions(
        {
          type: selectedType,
          template: selectedTemplate?.key,
          image: image || undefined,
          cpu: Number.isFinite(cpu) ? cpu : undefined,
          ram: Number.isFinite(ram) ? ram : undefined
        },
        { suppressToast: true }
      );
      if (current === placementRequestId) {
        placementOptions = options;
        placementError = '';
        placementUnavailable = false;
        placementLocalConfirmed = false;
      }
    } catch (error) {
      if (current !== placementRequestId) return;
      if (isClusterUnavailable(error)) {
        // No cluster controller / single-host backend: keep the control
        // hidden and the field omitted.
        placementOptions = null;
        placementError = '';
        placementUnavailable = true;
        return;
      }
      // F11 — a transient failure (backend briefly down, 5xx, network):
      // keep the last choices so an in-progress pin or Automatic choice
      // survives, and offer an explicit retry instead of hiding the control.
      placementError = error instanceof Error ? error.message : 'Could not load placement choices.';
    }
  }

  /** Host choices shown in the select: Automatic + named hosts. */
  $: placementHosts = placementOptions?.hosts ?? [];
  $: placementControlVisible = (placementOptions?.cluster_enabled ?? false) && placementHosts.length > 0 && !pairedActive;
  /** F11 — keep the box (error + retry) when a loaded control fails to refresh. */
  $: placementBoxVisible = placementControlVisible
    || (placementError !== '' && !placementUnavailable && !pairedActive);
  /**
   * A create whose very first placement probe failed would silently produce
   * a controller-local node on a clustered install. Block it until the probe
   * succeeds or the user explicitly continues with the local default. A
   * known standalone install (`cluster_enabled === false`) is never blocked.
   */
  $: placementCreateBlocked = mode === 'create' && !pairedActive
    && placementError !== '' && placementOptions === null && !placementUnavailable
    && !placementLocalConfirmed && $clusterEnabledStore !== false;
  /** F11 — the select is locked while the node's data pins its host. */
  $: placementLockedByDataHost = mode === 'edit' && node?.data_host_id != null;

  /** Edit mode: keep a pinned host whose record no longer appears (host
   * drained or removed) visible instead of silently dropping the value. */
  $: pinnedHostMissing = mode === 'edit' && node?.placement_host_id != null
    && !placementHosts.some((host) => host.id === node?.placement_host_id)
    ? node.placement_host_id
    : null;
  $: ineligibleHosts = placementControlVisible
    ? placementHosts.filter((host) => host.eligible === false)
    : [];

  /**
   * F11 — the placement query counts the node's own reservation, so the
   * node's current host can read "unavailable" purely because of it. In
   * edit mode that host stays selectable when capacity is the only reason.
   */
  function hostOptionDisabled(host: PlacementHost): boolean {
    if (host.eligible !== false) return false;
    if (mode === 'edit' && node && host.id === node.assigned_host_id) {
      const reasons = (host.reasons ?? []).map((reason) =>
        typeof reason === 'string' ? reason : reason.reason
      );
      return !(reasons.length > 0
        && reasons.every((reason) => reason === 'insufficient_cpu' || reason === 'insufficient_ram'));
    }
    return true;
  }

  function onPlacementHostChange() {
    placementTouched = true;
    placementError = '';
  }
  $: imageConsoleDefaultsSignature = `${open}:${selectedTemplate?.type ?? ''}:${selectedTemplate?.key ?? ''}:${image}:${selectedImageOption?.vnc_port ?? ''}`;
  $: if (open && catalog && imageConsoleDefaultsSignature !== lastImageConsoleDefaultsSignature) {
    lastImageConsoleDefaultsSignature = imageConsoleDefaultsSignature;
    applyImageConsoleDefaults(undefined, { overrideExisting: mode === 'create' || dirty.image === true });
  }

  // ── QEMU computed command preview ────────────────────────────────────────
  type PreviewToken = { token: string; source: 'default' | 'user' | 'actual' };
  let previewTokens: PreviewToken[] = [];
  let previewLoading = false;
  let previewRunning = false;
  let previewError = false;
  let previewTimer: ReturnType<typeof setTimeout> | null = null;

  onDestroy(() => {
    if (previewTimer) clearTimeout(previewTimer);
    if (placementTimer) clearTimeout(placementTimer);
  });

  async function doFetchPreview() {
    if (!labPath || !node || mode !== 'edit' || selectedTemplate?.type !== 'qemu') {
      previewLoading = false;
      return;
    }
    previewError = false;
    try {
      const data = await apiGetData<{ tokens: PreviewToken[]; running: boolean }>(
        `/labs/${labPath}/nodes/${node.id}/qemu-preview`,
        { suppressToast: true }
      );
      previewTokens = data.tokens;
      previewRunning = data.running;
    } catch {
      previewTokens = [];
      previewError = true;
    } finally {
      previewLoading = false;
    }
  }

  async function fetchIourcStatus() {
    iourcLoading = true;
    iourcError = '';
    try {
      iourcStatus = await apiGetData<IourcStatus>('/system/iourc', { suppressToast: true });
    } catch {
      iourcStatus = null;
      iourcError = 'IOURC status unavailable.';
    } finally {
      iourcLoading = false;
    }
  }

  function openIourcUpload() {
    iourcUploadFile = null;
    iourcUploadError = '';
    showIourcUpload = true;
  }

  function onIourcFileChange(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    iourcUploadFile = input.files?.[0] ?? null;
    iourcUploadError = '';
  }

  async function uploadIourc() {
    if (!iourcUploadFile) {
      iourcUploadError = 'Select an IOURC license file first.';
      return;
    }
    const body = new FormData();
    body.append('file', iourcUploadFile);
    iourcUploading = true;
    iourcUploadError = '';
    try {
      const response = await apiRequest<IourcStatus>('/system/iourc', {
        method: 'POST',
        body,
        suppressToast: true,
      });
      iourcStatus = response.data;
      showIourcUpload = false;
    } catch (error) {
      iourcUploadError = error instanceof Error ? error.message : 'Upload failed.';
    } finally {
      iourcUploading = false;
    }
  }

  // Only fetch on modal open — preview reflects last-saved config, not in-flight edits.
  $: if (open && mode === 'edit' && selectedTemplate?.type === 'qemu' && node) {
    previewLoading = true;
    if (previewTimer) clearTimeout(previewTimer);
    previewTimer = setTimeout(doFetchPreview, 400);
  } else if (!open) {
    previewTokens = [];
    previewLoading = false;
    previewError = false;
    previewRunning = false;
  }
</script>

{#if open}
  <div class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/70 p-4 backdrop-blur-sm">
    <div
      role="dialog"
      tabindex="-1"
      aria-modal="true"
      aria-label={mode === 'edit' ? 'Edit node' : 'Add node'}
      class="flex max-h-[calc(100dvh-2rem)] w-full max-w-3xl flex-col overflow-hidden rounded-[1.4rem] border border-slate-700 bg-slate-950/95 shadow-2xl shadow-black/40"
    >
      <div class="flex items-center justify-between border-b border-slate-800 px-5 py-4">
        <div>
          <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">
            {mode === 'edit' ? 'Edit node' : 'Add node'}
          </div>
          <div class="mt-1 text-sm font-semibold text-slate-100">
            {#if mode === 'edit'}
              {node?.name ?? 'Node'}
            {:else}
              Configure node properties
            {/if}
          </div>
        </div>
        <button
          type="button"
          class="inline-flex h-8 w-8 items-center justify-center rounded-full border border-slate-800 bg-slate-900 text-slate-300 transition hover:border-blue-500/40 hover:text-white"
          aria-label="Close node configuration modal"
          on:click={() => dispatch('cancel')}
        >
          ×
        </button>
      </div>

      {#if !catalog}
        <div role="status" class="px-5 py-10 text-sm text-slate-400">
          {catalogUnavailable ? 'Node catalog temporarily unavailable. Retrying…' : 'Loading node catalog…'}
        </div>
      {:else}
        <form class="flex flex-1 flex-col overflow-hidden" on:submit|preventDefault={submitForm}>
          <div class="flex-1 space-y-5 overflow-y-auto px-5 py-5">
            <div class="grid grid-cols-2 gap-2 sm:grid-cols-4">
              {#each NODE_TYPES as entry}
                {@const available = templatesForType(entry.key).length > 0}
                {@const active = entry.key === selectedType}
                <button
                  type="button"
                  class="flex flex-col items-center gap-1.5 rounded-2xl border px-3 py-3 transition
                    {active
                      ? 'border-blue-500/60 bg-blue-500/15 text-blue-100'
                      : 'border-slate-800 bg-slate-900/60 text-slate-300 hover:border-slate-600 hover:text-white'}
                    {!available || mode === 'edit' || pairedActive ? 'cursor-not-allowed opacity-50' : ''}"
                  disabled={!available || mode === 'edit' || pairedActive}
                  aria-pressed={active}
                  on:click={() => selectType(entry.key)}
                >
                  <svelte:component this={entry.icon} size={22} strokeWidth={1.6} />
                  <span class="text-[11px] font-medium uppercase tracking-[0.06em]">{entry.label}</span>
                </button>
              {/each}
            </div>

            {#if mode === 'create' && (visiblePairedTemplates.length > 0 || pairedActive)}
              <div class="rounded-2xl border border-purple-500/30 bg-purple-500/5 p-4">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <div class="text-[10px] uppercase tracking-[0.06em] text-purple-300">Multi-node templates</div>
                    <div class="mt-0.5 text-xs text-slate-400">Templates that instantiate multiple nodes plus auto-links as a single group.</div>
                  </div>
                  <label class="flex items-center gap-2 text-xs text-slate-300">
                    <select
                      bind:value={pairedTemplateKey}
                      class="rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100"
                    >
                      <option value="">— Single node —</option>
                      {#if pairedActive && !selectedPairedTemplate}
                        <option value={pairedTemplateKey} disabled>Selected paired template is unavailable</option>
                      {/if}
                      {#each visiblePairedTemplates as paired}
                        {@const invalid = paired.valid === false}
                        <option value={paired.key} disabled={invalid}>
                          {paired.name} [{paired.child_count} nodes / {paired.link_count} link{paired.link_count === 1 ? '' : 's'}]{invalid ? ' — invalid (needs re-import)' : ''}
                        </option>
                      {/each}
                    </select>
                  </label>
                </div>

                {#if selectedPairedTemplate}
                  <div class="mt-4 space-y-3">
                    {#if selectedPairedTemplate.valid === false}
                      <div class="rounded-xl border border-red-500/40 bg-red-500/10 p-3">
                        <div class="text-[10px] uppercase tracking-[0.06em] text-red-300">Template invalid — cannot instantiate</div>
                        <div class="mt-1 text-xs text-red-200">{selectedPairedTemplate.invalid_reason ?? 'Template failed pre-flight validation; re-import the source.'}</div>
                      </div>
                    {/if}
                    <div class="rounded-xl border border-slate-800 bg-slate-950/60 p-3">
                      <div class="text-[10px] uppercase tracking-[0.06em] text-slate-500">Will create</div>
                      <ul class="mt-2 space-y-1.5 text-xs text-slate-200">
                        {#each selectedPairedTemplate.children as child}
                          <li class="flex flex-wrap items-center gap-2">
                            <span class="rounded-md border border-slate-700 bg-slate-900 px-2 py-0.5 font-mono text-[10px] uppercase tracking-wide text-slate-300">{child.kind}</span>
                            <span class="font-medium text-slate-100">{child.name}</span>
                            <span class="text-slate-500">·</span>
                            <span>{child.cpu} vCPU · {child.ram} MB · {child.ethernet} eth</span>
                          </li>
                        {/each}
                      </ul>
                    </div>

                    {#if selectedPairedTemplate.links.length > 0}
                      <div class="rounded-xl border border-slate-800 bg-slate-950/60 p-3">
                        <div class="text-[10px] uppercase tracking-[0.06em] text-slate-500">Auto-links</div>
                        <ul class="mt-2 space-y-1 text-xs text-slate-300">
                          {#each selectedPairedTemplate.links as link}
                            <li class="font-mono">
                              {link.from_node}.{link.from_iface} ↔ {link.to_node}.{link.to_iface}
                            </li>
                          {/each}
                        </ul>
                      </div>
                    {/if}

                    <div class="grid gap-2 sm:grid-cols-2">
                      {#each selectedPairedTemplate.children as child}
                        <label class="block">
                          <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Name · {child.id}</div>
                          <input
                            value={pairedNameOverrides[child.id] ?? ''}
                            on:input={(e) => setPairedNameOverride(child.id, (e.currentTarget as HTMLInputElement).value)}
                            placeholder={child.name}
                            class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100"
                          />
                        </label>
                      {/each}
                    </div>
                  </div>
                {/if}
              </div>
            {/if}

            {#if !pairedActive}
            <div class="grid gap-4 md:grid-cols-3">
              {#if mode === 'create'}
                <label class="block">
                  <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Template</div>
                  <select
                    bind:value={selectedTemplateId}
                    class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100"
                    on:change={onTemplateChange}
                  >
                    {#if !selectedTemplate}
                      <option value={selectedTemplateId} disabled>Select an available template</option>
                    {/if}
                    {#each visibleTemplates as template}
                      <option value={templateId(template)}>{template.name}</option>
                    {/each}
                  </select>
                </label>
                <label class="block">
                  <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Name prefix</div>
                  <input
                    bind:value={namePrefix}
                    on:input={() => markDirty('namePrefix')}
                    class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100"
                  />
                </label>
                <label class="block">
                  <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Nodes to add</div>
                  <input
                    bind:value={count}
                    type="number"
                    min="1"
                    max="24"
                    class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100"
                  />
                </label>
              {:else}
                <label class="block">
                  <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Template</div>
                  <input
                    value={selectedTemplate ? `${selectedTemplate.name} (${selectedTemplate.type})` : `${node?.template ?? ''}`}
                    disabled
                    class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-400"
                  />
                </label>
                <label class="block md:col-span-2">
                  <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Name</div>
                  <input
                    bind:value={name}
                    on:input={() => markDirty('name')}
                    class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100"
                  />
                </label>
              {/if}
            </div>

            <div class="grid gap-4 md:grid-cols-2 lg:grid-cols-4">
              <label class="block">
                <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Image</div>
                <select
                  bind:value={image}
                  on:change={() => markDirty('image')}
                  disabled={isStoppedOnly('image')}
                  class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                >
                  {#each selectedTemplate?.images ?? [] as imageOption}
                    <option value={imageOption.image}>{imageOption.image}</option>
                  {/each}
                </select>
              </label>

              <label class="block">
                <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Icon</div>
                <select
                  bind:value={icon}
                  aria-label="Icon"
                  class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100"
                >
                  <option value="">
                    Use template default{defaultIcon && iconAssets.includes(defaultIcon) ? ` (${defaultIcon})` : ''}
                  </option>
                  {#if icon && !iconAssets.includes(icon)}
                    <option value={icon}>{icon} (unavailable)</option>
                  {/if}
                  {#each iconAssets as iconOption}
                    <option value={iconOption}>{iconOption}</option>
                  {/each}
                </select>
              </label>

              <label class="block">
                <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Console</div>
                <select
                  bind:value={consoleMode}
                  on:change={(event) => {
                    markDirty('consoleMode');
                    syncConsolePortForward('primary', (event.currentTarget as HTMLSelectElement).value);
                  }}
                  disabled={isStoppedOnly('console')}
                  class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                >
                  {#each consoleOptions as option}
                    <option value={option.value}>{option.label}</option>
                  {/each}
                </select>
                {#if supportsPortForwards(currentConsoleType) && consoleMode !== 'serial'}
                  <div class="mt-2">
                    <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Primary guest port</div>
                    <input
                      type="number"
                      min="1"
                      max="65535"
                      data-testid="primary-console-target-port"
                      aria-label="Primary guest port"
                      value={primaryTargetPortValue}
                      placeholder={consoleMode === 'telnet' || consoleMode === 'vnc'
                        ? 'Built-in channel (blank)'
                        : String(DEFAULT_FORWARD_PORTS[consoleMode] ?? '')}
                      disabled={isStoppedOnly('extras')}
                      on:input={(event) =>
                        syncConsolePortForward('primary', consoleMode, (event.currentTarget as HTMLInputElement).value)}
                      class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1 text-xs text-slate-100 disabled:text-slate-500"
                    />
                  </div>
                {/if}
              </label>

              <label class="block">
                <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Second console</div>
                <select
                  bind:value={secondConsoleChoice}
                  on:change={(event) => {
                    markDirty('secondConsoleChoice');
                    syncConsolePortForward('second', (event.currentTarget as HTMLSelectElement).value);
                  }}
                  disabled={isStoppedOnly('second_console')}
                  class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                  data-testid="node-second-console"
                >
                  {#each secondConsoleOptions as option}
                    <option value={option.value}>{option.label}</option>
                  {/each}
                </select>
                {#if supportsPortForwards(currentConsoleType) && secondConsoleChoice}
                  <div class="mt-2">
                    <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">2nd guest port</div>
                    <input
                      type="number"
                      min="1"
                      max="65535"
                      data-testid="second-console-target-port"
                      aria-label="Second guest port"
                      value={secondTargetPortValue}
                      placeholder={secondConsoleChoice === 'telnet' || secondConsoleChoice === 'vnc'
                        ? 'Built-in channel (blank)'
                        : String(DEFAULT_FORWARD_PORTS[secondConsoleChoice] ?? '')}
                      disabled={isStoppedOnly('extras')}
                      on:input={(event) =>
                        syncConsolePortForward('second', secondConsoleChoice, (event.currentTarget as HTMLInputElement).value)}
                      class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1 text-xs text-slate-100 disabled:text-slate-500"
                    />
                  </div>
                {/if}
              </label>
            </div>

            {#if mode === 'edit' && node && labPath && consoleMode === 'telnet'}
              {#key node.id}
                <NodeConsoleLogin labId={labPath} nodeId={node.id} />
              {/key}
            {/if}

            {#if supportsPortForwards(currentConsoleType) && credentialProtocols.length > 0}
              <div class="space-y-3 rounded-2xl border border-slate-800 bg-slate-900/40 p-4" data-testid="console-credentials-panel">
                <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">Console credentials</div>
                <div class="grid gap-4 md:grid-cols-2">
                  {#each credentialProtocols as item (item.proto)}
                    {@const pwKey = `${item.proto}_password`}
                    {@const userKey = `${item.proto}_username`}
                    {@const saved = isCredentialSaved(item.proto)}
                    {@const clearing = Boolean(extras[`clear_${item.proto}_password`])}
                    <div class="space-y-2 rounded-xl border border-slate-800/80 bg-slate-950/60 p-3">
                      <div class="text-xs font-medium text-slate-200">{item.label}</div>
                      <label class="block">
                        <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">{item.label} username</div>
                        <input
                          type="text"
                          value={String(extras[userKey] ?? '')}
                          on:input={(event) => setExtra(userKey, (event.currentTarget as HTMLInputElement).value)}
                          aria-label={`${item.label} username`}
                          disabled={isStoppedOnly('extras')}
                          class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                        />
                      </label>
                      <label class="block">
                        <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">{item.label} password</div>
                        <input
                          type="password"
                          value={String(extras[pwKey] ?? '')}
                          placeholder={saved && !clearing ? SAVED_SECRET_PLACEHOLDER : ''}
                          on:input={(event) => {
                            const val = (event.currentTarget as HTMLInputElement).value;
                            const next: ExtrasMap = { ...extras, [pwKey]: val };
                            delete next[`clear_${item.proto}_password`];
                            extras = next;
                            markDirty(`extras.${pwKey}`);
                          }}
                          aria-label={`${item.label} password`}
                          disabled={isStoppedOnly('extras') || clearing}
                          class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                        />
                      </label>
                      {#if saved}
                        <label class="flex items-center gap-2 text-xs text-slate-300">
                          <input
                            type="checkbox"
                            checked={clearing}
                            data-testid={`clear-${item.proto}-password`}
                            disabled={isStoppedOnly('extras')}
                            on:change={(event) => toggleClearPassword(item.proto, (event.currentTarget as HTMLInputElement).checked)}
                          />
                          Clear password
                        </label>
                      {/if}
                      {#if item.proto === 'rdp'}
                        <div class="grid gap-2 sm:grid-cols-2">
                          <label class="block">
                            <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">RDP security</div>
                            <select
                              value={String(extras.rdp_security ?? 'any')}
                              on:change={(event) => setExtra('rdp_security', (event.currentTarget as HTMLSelectElement).value)}
                              aria-label="RDP security"
                              disabled={isStoppedOnly('extras')}
                              class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                            >
                              <option value="any">any</option>
                              <option value="nla">nla</option>
                              <option value="nla-ext">nla-ext</option>
                              <option value="tls">tls</option>
                              <option value="rdp">rdp</option>
                            </select>
                          </label>
                          <label class="block">
                            <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">RDP domain</div>
                            <input
                              type="text"
                              value={String(extras.rdp_domain ?? '')}
                              on:input={(event) => setExtra('rdp_domain', (event.currentTarget as HTMLInputElement).value)}
                              aria-label="RDP domain"
                              disabled={isStoppedOnly('extras')}
                              class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                            />
                          </label>
                        </div>
                        <label class="flex items-center gap-2 text-xs text-slate-300">
                          <input
                            type="checkbox"
                            checked={String(extras.rdp_ignore_cert ?? 'true') !== 'false'}
                            disabled={isStoppedOnly('extras')}
                            on:change={(event) =>
                              setExtra('rdp_ignore_cert', (event.currentTarget as HTMLInputElement).checked ? 'true' : 'false')}
                          />
                          Ignore RDP certificate
                        </label>
                      {:else if item.proto === 'telnet'}
                        <div class="grid gap-2 sm:grid-cols-2">
                          <label class="block">
                            <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Username prompt regex</div>
                            <input
                              type="text"
                              value={String(extras.telnet_username_regex ?? '')}
                              on:input={(event) => setExtra('telnet_username_regex', (event.currentTarget as HTMLInputElement).value)}
                              aria-label="Telnet username regex"
                              disabled={isStoppedOnly('extras')}
                              class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                            />
                          </label>
                          <label class="block">
                            <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Password prompt regex</div>
                            <input
                              type="text"
                              value={String(extras.telnet_password_regex ?? '')}
                              on:input={(event) => setExtra('telnet_password_regex', (event.currentTarget as HTMLInputElement).value)}
                              aria-label="Telnet password regex"
                              disabled={isStoppedOnly('extras')}
                              class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                            />
                          </label>
                        </div>
                      {/if}
                    </div>
                  {/each}
                </div>
              </div>
            {/if}

            {#if iourcRelevant}
              <div class="rounded-2xl border border-slate-800 bg-slate-900/40 p-4" data-testid="iourc-status-panel">
                <div class="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">IOURC license</div>
                    {#if iourcLoading}
                      <div class="mt-1 text-sm text-slate-400">Checking license status…</div>
                    {:else if iourcError}
                      <div class="mt-1 text-sm text-amber-300">{iourcError}</div>
                    {:else if iourcStatus?.installed}
                      <div class="mt-1 text-sm text-emerald-300">Installed</div>
                      <div class="mt-1 text-xs text-slate-500">
                        {iourcStatus.filename ?? 'iourc'} · {iourcStatus.size ?? 0} bytes
                      </div>
                    {:else}
                      <div class="mt-1 text-sm text-amber-300">Not available</div>
                      <div class="mt-1 text-xs text-slate-500">
                        Upload an IOURC file or place one in {iourcStatus?.directory ?? '/var/lib/nova-ve/iourc'}.
                      </div>
                    {/if}
                  </div>
                  {#if !iourcStatus?.installed}
                    <button
                      type="button"
                      class="rounded-full border border-blue-500/40 bg-blue-500/15 px-3 py-1.5 text-sm text-blue-100 transition hover:bg-blue-500/25"
                      on:click={openIourcUpload}
                    >
                      Upload IOURC
                    </button>
                  {/if}
                </div>
              </div>
            {/if}

            <div class="grid gap-4 md:grid-cols-3">
              <label class="block">
                <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">CPU</div>
                <input
                  bind:value={cpu}
                  on:input={() => markDirty('cpu')}
                  type="number"
                  min="1"
                  disabled={isStoppedOnly('cpu')}
                  class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                />
              </label>
              <label class="block">
                <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">RAM (MB)</div>
                <input
                  bind:value={ram}
                  on:input={() => markDirty('ram')}
                  type="number"
                  min="128"
                  step="128"
                  disabled={isStoppedOnly('ram')}
                  class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                />
              </label>
              {#if selectedTemplate?.type === 'dynamips'}
                <div class="block">
                  <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Ethernet ports</div>
                  <div class="w-full rounded-xl border border-slate-800 bg-slate-900/60 px-3 py-1.5 text-sm text-slate-300">
                    {dynamipsPorts} (derived from slots)
                  </div>
                  {#if dynamipsMissingIoCard}
                    <p class="mt-1 text-xs text-amber-300">Slot 0 is empty. This router has no built-in I/O card.</p>
                  {/if}
                </div>
              {:else}
                <label class="block">
                  <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Ethernets</div>
                  <input
                    bind:value={ethernet}
                    on:input={() => markDirty('ethernet')}
                    type="number"
                    min="0"
                    disabled={isStoppedOnly('ethernet')}
                    class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                  />
                </label>
              {/if}
            </div>

            <div class="grid gap-4 md:grid-cols-3">
              <label class="block">
                <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Delay (s)</div>
                <input
                  bind:value={delay}
                  on:input={() => markDirty('delay')}
                  type="number"
                  min="0"
                  disabled={isStoppedOnly('delay')}
                  class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                />
              </label>
              <label class="block">
                <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Interface naming</div>
                <select
                  value={selectedInterfaceNamingPreset}
                  on:change={(event) => applyInterfaceNamingPreset((event.currentTarget as HTMLSelectElement).value)}
                  class="mb-1 w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100"
                  aria-label="Interface naming preset"
                >
                  {#each INTERFACE_NAMING_PRESETS as preset}
                    <option value={preset.value}>{preset.label}</option>
                  {/each}
                  <option value={INTERFACE_NAMING_CUSTOM}>Custom…</option>
                </select>
                <input
                  bind:value={interfaceNamingScheme}
                  on:input={() => markDirty('interfaceNamingScheme')}
                  type="text"
                  spellcheck="false"
                  autocomplete="off"
                  placeholder={'eth{n}  or  mgmt0,eth{n}'}
                  aria-invalid={interfaceNamingError ? 'true' : 'false'}
                  class="w-full rounded-xl border bg-slate-900 px-3 py-1.5 font-mono text-sm text-slate-100 {interfaceNamingError ? 'border-red-500/60' : 'border-slate-800'}"
                />
                {#if interfaceNamingError}
                  <div class="mt-1 text-[11px] text-red-400">{interfaceNamingError}</div>
                {:else}
                  <div class="mt-1 text-[11px] text-slate-500">
                    Empty keeps template default. Comma-separated list: only the last entry may use {'{n}'}, {'{slot}'}, {'{port}'}, {'{bay}'}, or {'{unit}'} (4 ports per bay).
                  </div>
                {/if}
              </label>
              {#if mode === 'create'}
                <label class="block">
                  <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Placement</div>
                  <select
                    bind:value={placement}
                    class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100"
                  >
                    <option value="grid">grid</option>
                    <option value="row">row</option>
                  </select>
                </label>
              {/if}
            </div>

            {#if supportsPortForwards(currentConsoleType)}
              <div class="space-y-3 rounded-2xl border border-slate-800 bg-slate-900/40 p-4" data-testid="oob-mgmt-panel">
                <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">Out-of-band management</div>
                <div class="grid gap-4 md:grid-cols-3">
                  <label class="block">
                    <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Management access</div>
                    <select
                      value={mgmtEnabled ? 'true' : 'false'}
                      on:change={(event) => setMgmtAccess((event.currentTarget as HTMLSelectElement).value)}
                      aria-label="Management access"
                      disabled={isStoppedOnly('extras')}
                      class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                    >
                      <option value="false">Disabled</option>
                      <option value="true">Enabled</option>
                    </select>
                  </label>
                  <label class="block">
                    <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Management NIC position</div>
                    <select
                      value={mgmtPosition}
                      on:change={(event) => setMgmtNicPosition((event.currentTarget as HTMLSelectElement).value)}
                      aria-label="Management NIC position"
                      disabled={isStoppedOnly('extras') || !mgmtEnabled}
                      class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                    >
                      <option value="last">Last (after business NICs)</option>
                      <option value="first" disabled={Number(ethernet) === 0}>First (NIC 0)</option>
                      <option value="manual">Manual NIC index</option>
                    </select>
                  </label>
                  {#if mgmtPosition === 'manual'}
                    <label class="block">
                      <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Management NIC index</div>
                      <input
                        type="number"
                        min="0"
                        max={ethernet}
                        value={extras.mgmt_nic_index ?? 0}
                        on:input={(event) => {
                          const raw = (event.currentTarget as HTMLInputElement).value;
                          setExtra('mgmt_nic_index', raw === '' ? '' : Number(raw));
                        }}
                        aria-label="Management NIC index"
                        disabled={isStoppedOnly('extras') || !mgmtEnabled}
                        class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                      />
                    </label>
                  {/if}
                </div>
                {#if currentConsoleType === 'qemu' && mgmtEnabled}
                  <div class="grid gap-4 md:grid-cols-3">
                    <label class="block">
                      <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Management mode</div>
                      <select
                        value={mgmtMode}
                        on:change={(event) => setMgmtMode((event.currentTarget as HTMLSelectElement).value)}
                        aria-label="Management mode"
                        disabled={isStoppedOnly('extras')}
                        class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                      >
                        <option value="dhcp_client">Device waits for DHCP (shared OOB bridge)</option>
                        <option value="dhcp_server">Device provides DHCP (isolated per-node)</option>
                        <option value="static">Device uses static address (isolated per-node)</option>
                      </select>
                    </label>
                    {#if mgmtMode === 'static'}
                      <label class="block">
                        <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Device static IP / CIDR</div>
                        <input
                          type="text"
                          value={String(extras.mgmt_static_cidr ?? '')}
                          on:input={(event) => setExtra('mgmt_static_cidr', (event.currentTarget as HTMLInputElement).value)}
                          placeholder="192.168.1.99/24"
                          aria-label="Device static IP / CIDR"
                          disabled={isStoppedOnly('extras')}
                          class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                        />
                      </label>
                      <label class="block">
                        <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Host peer IP (optional)</div>
                        <input
                          type="text"
                          value={String(extras.mgmt_host_ip ?? '')}
                          on:input={(event) => setExtra('mgmt_host_ip', (event.currentTarget as HTMLInputElement).value)}
                          placeholder="Auto (e.g. .1 / .254)"
                          aria-label="Host peer IP (optional)"
                          disabled={isStoppedOnly('extras')}
                          class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                        />
                      </label>
                    {:else if mgmtMode === 'dhcp_server'}
                      <label class="block">
                        <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Device target IP</div>
                        <input
                          type="text"
                          value={String(extras.mgmt_dhcp_target ?? '')}
                          on:input={(event) => setExtra('mgmt_dhcp_target', (event.currentTarget as HTMLInputElement).value)}
                          placeholder="gateway (auto from DHCP router/server)"
                          aria-label="Device target IP"
                          disabled={isStoppedOnly('extras')}
                          class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                        />
                      </label>
                    {/if}
                  </div>
                {/if}
                {#if mgmtConfigError}
                  <div class="text-xs text-red-400" role="alert">{mgmtConfigError}</div>
                {/if}
              </div>

              <div class="space-y-3 rounded-2xl border border-slate-800 bg-slate-900/40 p-4" data-testid="port-forwards-panel">
                <div class="flex items-center justify-between gap-2">
                  <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">Port forwards ({portForwardRows.length}/{MAX_PORT_FORWARDS})</div>
                  <button
                    type="button"
                    class="rounded-lg border border-slate-800 px-3 py-1 text-xs text-slate-300 transition hover:border-blue-500/40 hover:text-white disabled:cursor-not-allowed disabled:opacity-60"
                    on:click={addPortForwardRule}
                    disabled={isStoppedOnly('extras') || portForwardRows.length >= MAX_PORT_FORWARDS}
                  >
                    Add port forward
                  </button>
                </div>
                {#if portForwardRows.length === 0}
                  <div class="text-xs text-slate-500">No explicit port forwards configured.</div>
                {:else}
                  <div class="space-y-2">
                    {#each portForwardRows as rule, index (rule.id)}
                      <div class="grid grid-cols-1 gap-2 rounded-xl border border-slate-800/80 bg-slate-950/60 p-2 sm:grid-cols-[auto_5.5rem_6rem_6rem_5.5rem_1fr_auto] sm:items-center">
                        <div class="text-[11px] font-medium text-slate-300">
                          {#if rule.console_role === 'primary'}
                            <span class="rounded bg-blue-500/20 px-1.5 py-0.5 text-[10px] text-blue-300">[Primary]</span>
                          {:else if rule.console_role === 'second'}
                            <span class="rounded bg-purple-500/20 px-1.5 py-0.5 text-[10px] text-purple-300">[2nd]</span>
                          {:else}
                            <span class="text-[10px] text-slate-500">Custom</span>
                          {/if}
                        </div>
                        <select
                          value={rule.protocol}
                          data-testid={`port-forward-protocol-${index}`}
                          aria-label={`Port forward protocol ${index + 1}`}
                          disabled={isStoppedOnly('extras') || Boolean(rule.console_role)}
                          on:change={(event) =>
                            updatePortForwardRule(index, {
                              protocol: (event.currentTarget as HTMLSelectElement).value === 'udp' ? 'udp' : 'tcp',
                            })}
                          class="rounded-lg border border-slate-800 bg-slate-900 px-2 py-1 text-xs text-slate-100 disabled:text-slate-500"
                        >
                          <option value="tcp">tcp</option>
                          <option value="udp">udp</option>
                        </select>
                        <input
                          type="number"
                          min="0"
                          max="65535"
                          data-testid={`port-forward-host-port-${index}`}
                          aria-label={`Port forward host port ${index + 1}`}
                          value={rule.host_port}
                          placeholder="0=auto"
                          disabled={isStoppedOnly('extras')}
                          on:input={(event) => {
                            const raw = (event.currentTarget as HTMLInputElement).value;
                            updatePortForwardRule(index, {
                              host_port: raw === '' ? '' : Number(raw),
                            });
                          }}
                          class="rounded-lg border border-slate-800 bg-slate-900 px-2 py-1 text-xs text-slate-100 disabled:text-slate-500"
                        />
                        <input
                          type="number"
                          min="1"
                          max="65535"
                          data-testid={`port-forward-target-port-${index}`}
                          aria-label={`Port forward target port ${index + 1}`}
                          value={rule.target_port}
                          disabled={isStoppedOnly('extras')}
                          on:input={(event) => {
                            const raw = (event.currentTarget as HTMLInputElement).value;
                            updatePortForwardRule(index, {
                              target_port: raw === '' ? '' : Number(raw),
                            });
                          }}
                          class="rounded-lg border border-slate-800 bg-slate-900 px-2 py-1 text-xs text-slate-100 disabled:text-slate-500"
                        />
                        <input
                          type="number"
                          min="0"
                          data-testid={`port-forward-iface-${index}`}
                          aria-label={`Port forward interface index ${index + 1}`}
                          value={rule.interface_index ?? ''}
                          placeholder="iface"
                          disabled={isStoppedOnly('extras')}
                          on:input={(event) => {
                            const raw = (event.currentTarget as HTMLInputElement).value;
                            updatePortForwardRule(index, {
                              interface_index: raw === '' ? null : Number(raw),
                            });
                          }}
                          class="rounded-lg border border-slate-800 bg-slate-900 px-2 py-1 text-xs text-slate-100 disabled:text-slate-500"
                        />
                        <input
                          type="text"
                          data-testid={`port-forward-target-ip-${index}`}
                          aria-label={`Port forward target IP ${index + 1}`}
                          value={rule.target_ip ?? ''}
                          placeholder="target IP (optional)"
                          disabled={isStoppedOnly('extras')}
                          on:input={(event) =>
                            updatePortForwardRule(index, {
                              target_ip: (event.currentTarget as HTMLInputElement).value,
                            })}
                          class="rounded-lg border border-slate-800 bg-slate-900 px-2 py-1 text-xs text-slate-100 disabled:text-slate-500"
                        />
                        <button
                          type="button"
                          class="rounded-lg border border-slate-800 px-2 py-1 text-xs text-slate-400 transition hover:border-rose-500/40 hover:text-rose-200 disabled:opacity-50"
                          on:click={() => removePortForwardRule(index)}
                          disabled={isStoppedOnly('extras')}
                          aria-label={`Remove port forward ${index + 1}`}
                        >
                          ×
                        </button>
                      </div>
                    {/each}
                  </div>
                {/if}
                {#if portForwardsError}
                  <div class="text-xs text-red-400" role="alert">{portForwardsError}</div>
                {/if}
              </div>
            {/if}

            {#if placementBoxVisible}
              <!-- #436 — cluster compute host. Three states (F1): an absent
                   field on a legacy node is Local (default) and is never
                   rewritten by an unrelated edit; null is Automatic; a host
                   id pins the node. Ineligible hosts stay listed with their
                   reasons; a transient lookup failure keeps the last choices
                   with an explicit retry (F11). -->
              <div class="space-y-2 rounded-2xl border border-slate-800 bg-slate-900/40 p-4">
                {#if placementControlVisible}
                  <label class="block" for="node-config-host">
                    <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">Compute host</div>
                    <select
                      id="node-config-host"
                      bind:value={computeHostChoice}
                      on:change={onPlacementHostChange}
                      disabled={placementLockedByDataHost}
                      title={placementLockedByDataHost
                        ? `Placement is fixed while the device data lives on ${resolveHostName(node?.data_host_id ?? '')}.`
                        : undefined}
                      class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                      data-testid="node-config-host"
                    >
                      {#if mode === 'edit' && node && node.placement_host_id === undefined}
                        <option value={PLACEMENT_LOCAL_DEFAULT}>Local (default)</option>
                      {/if}
                      <option value="">Automatic</option>
                      {#each placementHosts as host (host.id)}
                        <option
                          value={host.id}
                          disabled={hostOptionDisabled(host)}
                          title={host.eligible === false ? placementReasonLines(host).join(' · ') : undefined}
                        >
                          {placementHostLabel(host)}{host.eligible === false ? ' — unavailable' : ''}
                        </option>
                      {/each}
                      {#if pinnedHostMissing}
                        <option value={pinnedHostMissing}>{pinnedHostMissing} (no longer available)</option>
                      {/if}
                    </select>
                  </label>
                  {#if placementLockedByDataHost}
                    <p class="text-[11px] text-slate-500" data-testid="node-config-placement-locked">
                      Placement is fixed while the device data lives on {resolveHostName(node?.data_host_id ?? '')}.
                    </p>
                  {/if}
                {/if}
                {#if placementError}
                  <p class="text-[11px] text-amber-300" role="alert" data-testid="node-config-placement-error">
                    {placementError}
                    <button
                      type="button"
                      class="ml-1 underline underline-offset-2 hover:text-amber-200"
                      on:click={() => void fetchPlacementChoices()}
                      data-testid="node-config-placement-retry"
                    >Retry</button>
                    {#if placementCreateBlocked}
                      <button
                        type="button"
                        class="ml-2 underline underline-offset-2 hover:text-amber-200"
                        on:click={() => (placementLocalConfirmed = true)}
                        data-testid="node-config-placement-continue-local"
                      >Continue with the local default</button>
                    {/if}
                  </p>
                {/if}
                {#if mode === 'edit' && node?.assigned_host_id}
                  <p class="text-[11px] text-slate-500" data-testid="node-config-assigned-host">
                    {#if node.status === 2}
                      Currently running on {resolveHostName(node.assigned_host_id)}.
                    {:else}
                      Last placed on {resolveHostName(node.assigned_host_id)} (stopped).
                    {/if}
                    {#if node.data_host_id && node.data_host_id !== node.assigned_host_id}
                      Device data is held by {resolveHostName(node.data_host_id)} — starts pin there.
                    {/if}
                  </p>
                {/if}
                {#if placementControlVisible}
                  <p class="text-[11px] leading-relaxed text-slate-500">
                    Automatic balances available CPU, RAM, and image locality across eligible hosts.
                    {#if mode === 'edit' && node && node.placement_host_id === undefined}
                      Local (default) keeps this node on the local host unless you change it.
                    {/if}
                    {#if ineligibleHosts.length > 0}
                      Unavailable: {ineligibleHosts.map((host) => `${placementHostLabel(host)} (${placementReasonLines(host).join('; ') || 'not eligible'})`).join(' · ')}.
                    {/if}
                  </p>
                {/if}
              </div>
            {/if}

            {#if genericExtrasSchema.length > 0}
              <div class="space-y-3 rounded-2xl border border-slate-800 bg-slate-900/40 p-4">
                <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">
                  {selectedTemplate?.type ?? ''} options
                </div>
                <div class="grid gap-4 md:grid-cols-3">
                  {#each genericExtrasSchema as field (field.key)}
                    {#if field.type === 'textarea' || field.type === 'env'}
                      <div class="md:col-span-3">
                        <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">{field.label}</div>
                        {#if field.type === 'textarea'}
                          <textarea
                            value={String(extras[field.key] ?? '')}
                            on:input={(event) => setExtra(field.key, (event.target as HTMLTextAreaElement).value)}
                            placeholder={field.placeholder ?? ''}
                            aria-label={field.label}
                            disabled={isExtraDisabled(field)}
                            rows="3"
                            class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                          ></textarea>
                        {:else}
                          <div class="space-y-2">
                            {#each envEntries(extras[field.key]) as entry, index}
                              <div class="flex items-center gap-2">
                                <input
                                  value={entry.key}
                                  on:input={(event) => envUpdate(field.key, index, 'key', (event.target as HTMLInputElement).value)}
                                  placeholder="KEY"
                                  aria-label={`${field.label} key ${index + 1}`}
                                  disabled={isExtraDisabled(field)}
                                  class="w-1/3 rounded-lg border border-slate-800 bg-slate-900 px-2 py-1.5 text-xs text-slate-100 disabled:text-slate-500"
                                />
                                <input
                                  value={entry.value}
                                  on:input={(event) => envUpdate(field.key, index, 'value', (event.target as HTMLInputElement).value)}
                                  placeholder={entry.has_value && !entry.clear_value ? SAVED_SECRET_PLACEHOLDER : 'value'}
                                  aria-label={`${field.label} value ${index + 1}`}
                                  disabled={isExtraDisabled(field) || Boolean(entry.clear_value)}
                                  class="flex-1 rounded-lg border border-slate-800 bg-slate-900 px-2 py-1.5 text-xs text-slate-100 disabled:text-slate-500"
                                />
                                {#if entry.has_value}
                                  <label class="flex items-center gap-1 text-[11px] text-slate-300">
                                    <input
                                      type="checkbox"
                                      checked={Boolean(entry.clear_value)}
                                      data-testid={`clear-env-value-${index}`}
                                      disabled={isExtraDisabled(field)}
                                      on:change={(event) => envToggleClear(field.key, index, (event.currentTarget as HTMLInputElement).checked)}
                                    />
                                    Clear
                                  </label>
                                {/if}
                                <button
                                  type="button"
                                  class="rounded-lg border border-slate-800 px-2 py-1 text-xs text-slate-400 transition hover:border-rose-500/40 hover:text-rose-200"
                                  on:click={() => envRemove(field.key, index)}
                                  disabled={isExtraDisabled(field)}
                                >
                                  ×
                                </button>
                              </div>
                            {/each}
                            <button
                              type="button"
                              class="rounded-lg border border-slate-800 px-3 py-1.5 text-xs text-slate-300 transition hover:border-blue-500/40 hover:text-white disabled:cursor-not-allowed disabled:opacity-60"
                              on:click={() => envAdd(field.key)}
                              disabled={isExtraDisabled(field)}
                            >
                              Add entry
                            </button>
                          </div>
                        {/if}
                        {#if field.description}
                          <div class="mt-1 text-[11px] text-slate-500">{field.description}</div>
                        {/if}
                      </div>
                    {:else}
                      <label class="block">
                        <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">{field.label}</div>
                        {#if field.type === 'select'}
                          <select
                            value={selectValue(field, extras)}
                            on:change={(event) => setExtra(field.key, (event.target as HTMLSelectElement).value)}
                            aria-label={field.label}
                            disabled={isExtraDisabled(field)}
                            class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                          >
                            {#each selectOptionsFor(field, selectValue(field, extras)) as option}
                              <option value={option.value}>{option.label ?? option.value}</option>
                            {/each}
                          </select>
                        {:else if field.type === 'number'}
                          <input
                            type="number"
                            value={Number(extras[field.key] ?? 0)}
                            on:input={(event) => setExtra(field.key, Number((event.target as HTMLInputElement).value))}
                            aria-label={field.label}
                            disabled={isExtraDisabled(field)}
                            placeholder={field.placeholder ?? ''}
                            class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                          />
                        {:else if field.type === 'readonly'}
                          <input
                            value={String(extras[field.key] ?? '')}
                            disabled
                            aria-label={field.label}
                            class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-400"
                          />
                        {:else}
                          <input
                            value={String(extras[field.key] ?? '')}
                            on:input={(event) => setExtra(field.key, (event.target as HTMLInputElement).value)}
                            aria-label={field.label}
                            disabled={isExtraDisabled(field)}
                            placeholder={field.placeholder ?? ''}
                            class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
                          />
                        {/if}
                        {#if field.description}
                          <div class="mt-1 text-[11px] text-slate-500">{field.description}</div>
                        {/if}
                      </label>
                    {/if}
                  {/each}
                </div>
              </div>
            {/if}

            {#if selectedTemplate?.type === 'qemu' && mode === 'edit' && node}
              <div class="rounded-2xl border border-slate-800 bg-slate-900/40 p-4">
                <div class="mb-2 flex items-center gap-2">
                  <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">Computed command</div>
                  {#if previewRunning}
                    <span class="rounded bg-emerald-500/20 px-1.5 py-0.5 text-[9px] uppercase tracking-wider text-[color:var(--fg-on-success-soft)]">live</span>
                  {/if}
                </div>
                {#if previewLoading}
                  <div class="text-[11px] text-slate-600">Loading…</div>
                {:else if previewError}
                  <div class="text-[11px] text-[color:var(--fg-danger-muted)]">Preview unavailable.</div>
                {:else if previewTokens.length > 0}
                  <pre class="flex flex-wrap gap-x-1 gap-y-0.5 whitespace-pre-wrap break-all font-mono text-[11px] leading-relaxed">{#each previewTokens as tok}<span class={tok.source === 'actual' ? 'text-emerald-400' : tok.source === 'user' ? 'text-slate-200' : 'text-slate-500'}>{tok.token} </span>{/each}</pre>
                {:else}
                  <div class="text-[11px] text-slate-600">Save changes first, then re-open to refresh preview.</div>
                {/if}
              </div>
            {/if}

            {#if displayedCapabilities}
              {@const caps = displayedCapabilities}
              <div class="rounded-2xl border border-slate-700 bg-slate-900/60 p-4" data-testid="capabilities-banner">
                <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">Capabilities</div>
                <div class="mt-2 flex flex-wrap gap-2 text-[11px]">
                  {#if caps.hotplug}
                    <span class="rounded-full border border-emerald-700/50 bg-emerald-900/30 px-2 py-1 text-emerald-300">
                      Hot-plug supported
                    </span>
                  {:else}
                    <span class="rounded-full border border-amber-700/50 bg-amber-900/30 px-2 py-1 text-amber-300">
                      Live link changes: boot NICs only
                    </span>
                  {/if}
                  <span class="rounded-full border border-slate-700 bg-slate-900 px-2 py-1 text-slate-300">
                    max NICs: {caps.max_nics}
                  </span>
                  {#if caps.machine}
                    <span class="rounded-full border border-slate-700 bg-slate-900 px-2 py-1 text-slate-300">
                      machine: {caps.machine}
                    </span>
                  {/if}
                </div>
              </div>
            {/if}

            <div class="rounded-2xl border border-slate-800 bg-slate-950/80 p-4">
              <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">Template summary</div>
              <div class="mt-2 text-sm text-slate-100">{selectedTemplate?.name ?? 'No template selected'}</div>
              {#if selectedTemplate?.description}
                <div class="mt-2 text-xs text-slate-400">{selectedTemplate.description}</div>
              {/if}
              <div class="mt-3 flex flex-wrap gap-2 text-[11px] text-slate-300">
                <span class="rounded-full border border-slate-800 px-2 py-1">{selectedTemplate?.type ?? 'n/a'}</span>
                <span class="rounded-full border border-slate-800 px-2 py-1">{image || 'no image'}</span>
              </div>
            </div>
            {/if}
          </div>

          <div class="flex justify-end gap-3 border-t border-slate-800 bg-slate-950/80 px-5 py-4">
            <button
              type="button"
              class="rounded-full border border-slate-800 px-4 py-2 text-sm text-slate-300 transition hover:border-blue-500/40 hover:text-white"
              on:click={() => dispatch('cancel')}
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={submitting || placementCreateBlocked || (pairedActive
                ? !selectedPairedTemplate || selectedPairedTemplate.valid === false
                : !selectedTemplate || !image || !!interfaceNamingError || !!mgmtConfigError || !!portForwardsError)}
              class="rounded-full border border-blue-500/40 bg-blue-500/15 px-4 py-2 text-sm text-blue-100 transition hover:bg-blue-500/25 disabled:cursor-not-allowed disabled:opacity-60"
            >
              {#if submitting}
                Saving…
              {:else if mode === 'edit'}
                Save node
              {:else if pairedActive && selectedPairedTemplate}
                Add {selectedPairedTemplate.child_count} nodes + {selectedPairedTemplate.link_count} link{selectedPairedTemplate.link_count === 1 ? '' : 's'}
              {:else}
                Add node
              {/if}
            </button>
          </div>
        </form>
      {/if}
    </div>
  </div>
{/if}

{#if showIourcUpload && iourcRelevant}
  <div class="fixed inset-0 z-[60] flex items-center justify-center bg-slate-950/70 p-4 backdrop-blur-sm">
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Upload IOURC license"
      class="w-full max-w-lg rounded-2xl border border-slate-700 bg-slate-950 p-5 shadow-2xl shadow-black/50"
    >
      <div class="flex items-start justify-between gap-4">
        <div>
          <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">IOURC license</div>
          <div class="mt-1 text-base font-semibold text-slate-100">Upload license file</div>
        </div>
        <button
          type="button"
          class="inline-flex h-8 w-8 items-center justify-center rounded-full border border-slate-800 bg-slate-900 text-slate-300 transition hover:border-blue-500/40 hover:text-white"
          aria-label="Close IOURC upload"
          on:click={() => (showIourcUpload = false)}
        >
          ×
        </button>
      </div>

      <div class="mt-4 rounded-xl border border-slate-800 bg-slate-900/60 p-3 text-xs text-slate-300">
        <div class="grid gap-2 sm:grid-cols-2">
          <div>
            <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">Hostname</div>
            <div class="mt-0.5 font-mono text-slate-100">{iourcStatus?.hostname ?? 'unknown'}</div>
          </div>
          <div>
            <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">FQDN</div>
            <div class="mt-0.5 font-mono text-slate-100">{iourcStatus?.fqdn ?? 'unknown'}</div>
          </div>
          <div>
            <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">Host ID</div>
            <div class="mt-0.5 font-mono text-slate-100">{iourcStatus?.host_id ?? 'unavailable'}</div>
          </div>
          <div>
            <div class="text-[10px] uppercase tracking-[0.05em] text-slate-500">IP addresses</div>
            <div class="mt-0.5 font-mono text-slate-100">{iourcStatus?.ips?.length ? iourcStatus.ips.join(', ') : 'unavailable'}</div>
          </div>
        </div>
      </div>

      <label class="mt-4 block">
        <div class="mb-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">License file</div>
        <input
          type="file"
          accept=".iourc,text/plain"
          on:change={onIourcFileChange}
          class="block w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-2 text-sm text-slate-100 file:mr-3 file:rounded-lg file:border-0 file:bg-blue-500/20 file:px-3 file:py-1.5 file:text-sm file:text-blue-100"
        />
      </label>

      {#if iourcUploadError}
        <div class="mt-3 rounded-xl border border-red-500/40 bg-red-500/10 p-3 text-sm text-red-200">
          {iourcUploadError}
        </div>
      {/if}

      <div class="mt-5 flex justify-end gap-3">
        <button
          type="button"
          class="rounded-full border border-slate-800 px-4 py-2 text-sm text-slate-300 transition hover:border-blue-500/40 hover:text-white"
          on:click={() => (showIourcUpload = false)}
        >
          Cancel
        </button>
        <button
          type="button"
          disabled={!iourcUploadFile || iourcUploading}
          class="rounded-full border border-blue-500/40 bg-blue-500/15 px-4 py-2 text-sm text-blue-100 transition hover:bg-blue-500/25 disabled:cursor-not-allowed disabled:opacity-60"
          on:click={uploadIourc}
        >
          {iourcUploading ? 'Uploading…' : 'Upload'}
        </button>
      </div>
    </div>
  </div>
{/if}
