export interface ApiResponse<T> {
  code: number;
  status: 'success' | 'fail' | 'error' | 'unauthorized';
  message: string;
  data: T;
  /** #245: post-write concurrency revision on guarded PUT responses. */
  revision?: number;
  access_token?: string;
  token_type?: string;
  eve_uid?: string;
  eve_expire?: string;
}

export type UserRole = 'admin' | 'editor' | 'user';

export interface UserRead {
  username: string;
  email?: string | null;
  name?: string | null;
  role: UserRole;
  html5?: boolean;
  extauth?: string | null;
  online?: number | boolean;
  /** Source address of the most recent successful sign-in (#297). */
  ip?: string | null;
  lab?: string | null;
  /** Quotas (#261): -1 = unlimited. RAM in MB. */
  cpu?: number;
  ram?: number;
  sat?: number;
  /** Account lifecycle epoch seconds; -1 = unset. */
  expiration?: number;
  datestart?: number;
  diskusage?: number;
  /** Tenant folder root (#261): non-admins are scoped to this lab root. */
  folder?: string | null;
  /** Tenant (pod) id. */
  pod?: number;
  /** Epoch seconds of the last successful sign-in (#297); absent or null = never. */
  last_login?: number | null;
}

// A type alias (not an interface) so it satisfies Record<string, unknown>
// for apiRequest bodies without call-site spreads.
export type UserWritePayload = {
  email?: string;
  name?: string;
  role?: UserRole;
  html5?: boolean;
  password?: string;
  cpu?: number;
  ram?: number;
  sat?: number;
  expiration?: number;
  datestart?: number;
  folder?: string;
  pod?: number;
};

export type AuthLoginResponse = UserRead;

// --- Image & template library (#264) --------------------------------------

export interface LibraryImageRef {
  lab: string;
  lab_path: string;
  lab_name: string;
  node: string;
  template: string;
}

export interface LibraryImage {
  name: string;
  filename: string;
  type: string;
  path: string;
  files: string[];
  size: number | null;
  mtime: number | null;
  mtime_iso: string | null;
  sha256: string | null;
  state: string;
  referenced_by: LibraryImageRef[];
  templates: { type: string; key: string; name: string }[];
}

export interface LibraryTemplateImage {
  name: string;
  filename: string;
  state: string;
  size: number | null;
}

export type TemplateInterfaceNaming = { format: string; ports_per_bay?: number } | { explicit: string[] };
export type LibraryTemplateType = 'qemu' | 'docker' | 'iol' | 'dynamips';
export type LibraryDiskType = Exclude<LibraryTemplateType, 'docker'>;

export interface LibraryDiskUpload {
  type: LibraryDiskType;
  imageName: string;
  file: File;
}

// --- Icon library (#422) ---------------------------------------------------

export interface LibraryIconRef {
  type: string;
  key: string;
  name: string;
}

export interface LibraryIcon {
  /** Stable reference stored in a template's ``icon`` field. */
  filename: string;
  media_type: string;
  size: number;
  width: number | null;
  height: number | null;
  mtime_iso: string | null;
  used_by: LibraryIconRef[];
}

export interface LibraryIconCategory {
  icon_type: string;
  filename: string;
}

export interface LibraryIconsResponse {
  icons: LibraryIcon[];
  categories: LibraryIconCategory[];
  limits: { max_bytes: number; max_dimension: number; formats: string[] };
}

export interface LibraryTemplate {
  type: string;
  key: string;
  source: 'builtin' | 'user' | 'override';
  name: string;
  description: string;
  /** #731 — optional longer setup/wiring guidance; plain text, line breaks preserved. */
  setup_notes?: string;
  icon_type: string;
  /** Icon the template resolves to: its assigned icon, else the category default. */
  icon?: string;
  /** Assigned library icon, or null when the template uses its category default. */
  custom_icon?: string | null;
  cpu: number;
  ram: number;
  ethernet: number;
  console_type: string;
  second_console?: string | null;
  cpulimit: number;
  image_aliases: string[];
  interface_naming?: TemplateInterfaceNaming | null;
  capabilities?: TemplateCapabilities;
  extras?: Record<string, unknown>;
  extras_schema?: NodeCatalogExtraField[];
  paired_parent?: string | null;
  images: LibraryTemplateImage[];
}

export type LibraryTemplateEdit = {
  name?: string;
  description?: string;
  /** #731 — plain-text setup guidance; "" clears it. */
  setup_notes?: string;
  icon_type?: string;
  /** Assigned library icon; null clears it so the template uses its category default (#422). */
  icon?: string | null;
  cpu?: number;
  ram?: number;
  ethernet?: number;
  cpulimit?: number;
  console_type?: string;
  second_console?: string | null;
  image_aliases?: string[];
  interface_naming?: TemplateInterfaceNaming | null;
  capabilities?: Partial<TemplateCapabilities>;
  extras?: Record<string, unknown>;
};

// --- Console snippets (#429) ----------------------------------------------

/** Console session a snippet runs on. `second` matches the API's `console=second`. */
export type SnippetConsoleRole = 'primary' | 'second';

export type SnippetVariableType = 'integer' | 'float' | 'string';

/** Typed variable schema the eligible-snippets API returns; drives the runner form. */
export interface SnippetVariable {
  name: string;
  type: SnippetVariableType;
  description: string | null;
  /** Value used when the operator leaves the field alone; null when the field is required. */
  default: string | number | null;
  required: boolean;
  min: number | null;
  max: number | null;
  min_length: number | null;
  max_length: number | null;
  /** Additional anchored pattern a string value must fully match. */
  pattern: string | null;
}

export interface SnippetLimits {
  /** Seconds a single step may take before its prompt must reappear. */
  step_timeout: number;
  /** Seconds the whole run may take. */
  run_timeout: number;
  /** Per-step response cap in bytes. */
  max_output_bytes: number;
  /** Bounded post-prompt read: seconds of silence that validate a prompt. */
  settle_seconds: number;
}

/** Image mismatch, or a legacy template restriction recorded in older runs. */
export type SnippetScopeIssue = 'template' | 'image';

/** A definition the node may run, with its revision and typed variable schema. */
export interface SnippetSummary {
  id: string;
  name: string;
  description: string | null;
  /** Content revision; preview and start must echo it. */
  revision: string;
  console: SnippetConsoleRole;
  images: string[] | null;
  /** Names of the capture steps, in order. */
  captures: string[];
  variables: SnippetVariable[];
  limits: SnippetLimits;
  /** Image mismatch for the target node or lab. */
  out_of_scope?: SnippetScopeIssue[];
}

export interface LabSnippetSummary extends SnippetSummary {
  matching_node_ids: number[];
}

export interface LabSnippets {
  snippets: LabSnippetSummary[];
  reason: 'feature_disabled' | null;
}

export type SnippetUnavailableReason =
  | 'feature_disabled'
  | 'node_stopped'
  | 'console_not_telnet'
  | 'console_unavailable'
  | 'no_snippets';

/** GET /api/labs/{lab}/nodes/{node}/snippets — what the caller's console may run. */
export interface EligibleSnippets {
  /** Instance-wide feature switch. */
  enabled: boolean;
  running: boolean;
  /** Protocol of the requested console role (`telnet`, `vnc`, `rdp`) or null. */
  console_type: string | null;
  /** Id of the caller's attached relay session for this node/console, or null. */
  console_session: string | null;
  console_attached: boolean;
  /** Another snippet owns this console right now. */
  console_busy: boolean;
  /** Node runtime generation a start request must echo. */
  runtime_generation: string | null;
  /** Why nothing can run; null when snippets are listed. */
  reason: SnippetUnavailableReason | null;
  snippets: SnippetSummary[];
}

/** One step of a rendered plan: `command` or a bounded `wait`. */
export interface SnippetRunStep {
  /** 0-based position in the plan. */
  index: number;
  kind: 'command' | 'wait';
  /** Resolved command text (variables substituted); null for waits. */
  command: string | null;
  /** Pause length in seconds; null for commands. */
  seconds: number | null;
  capture: string | null;
  when_mode: string | null;
}

/** POST …/snippets/{id}/preview — the plan exactly as a start would send it. */
export interface SnippetPreview {
  id: string;
  revision: string;
  steps: SnippetRunStep[];
  /** Restore commands run after the plan, in order. */
  restore: string[];
  out_of_scope?: SnippetScopeIssue[];
}

export type SnippetRunStatus = 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted';

/**
 * How far a dispatched command got. `done` and `failed` are confirmed by a
 * validated prompt. `pending` is recorded before the command leaves and lasts
 * until it is confirmed (the step in flight). `unknown` means it was dispatched
 * but the run ended (cancel, disconnect, restart) before anyone confirmed it.
 */
export type SnippetDispatchStatus = 'done' | 'failed' | 'pending' | 'unknown';

/** A planned step the run dispatched. */
export interface SnippetSentStep {
  index: number;
  status: SnippetDispatchStatus;
}

/**
 * A restore step as resolved, with how far its dispatch got. `not_sent` means
 * the run never got to it (it failed, was cancelled, or has not reached it).
 */
export interface SnippetRestoreDispatch {
  index: number;
  /** Resolved restore command text. */
  command: string;
  label: string | null;
  status: SnippetDispatchStatus | 'not_sent';
}

/** A completed capture published as one downloadable text file. */
export interface SnippetRunArtifact {
  /** Capture step name; also the URL segment for download and content. */
  name: string;
  filename: string;
  size: number;
}

/** A snippet run, as list/detail/start/cancel return it. */
export interface SnippetRun {
  /** Server-generated id (32 hex characters). */
  id: string;
  /** Stable lab identity — never a filesystem path. */
  lab_id: string;
  node_id: number;
  /** Node name as it was when the run started. */
  node_name: string;
  actor: string;
  snippet_id: string;
  snippet_name: string;
  snippet_revision: string;
  /** Set when the run overrode normal applicability; absent on older runs. */
  out_of_scope?: SnippetScopeIssue[];
  console: SnippetConsoleRole;
  status: SnippetRunStatus;
  /** Stable machine code, null on success. */
  reason: string | null;
  /** Sanitized, actionable text; never console output. */
  message: string | null;
  started_at: string;
  finished_at: string | null;
  /** 1-based step being executed; null when the run is not running. */
  current_step: number | null;
  step_count: number;
  /** The rendered plan — what the run intended to send. */
  plan: SnippetRunStep[];
  /** What actually reached the console; shorter than the plan when a run ended early. */
  sent: SnippetSentStep[];
  /** Restore steps with their dispatch state; absent on records from older backends. */
  restore?: SnippetRestoreDispatch[];
  /** Resolved input values. */
  variables: Record<string, string | number>;
  /** Completed captures available for download. */
  artifacts: SnippetRunArtifact[];
  /** Capture that was in progress when the run ended without publishing it. */
  pending_capture: string | null;
  /** Settings the recipe could not restore, as labels. */
  unresolved_settings: string[];
}

export type SnippetRunFilter = {
  node_id?: number | null;
  snippet_id?: string | null;
  status?: SnippetRunStatus | null;
};

export interface SnippetFileContent {
  name: string;
  text: string;
  truncated: boolean;
}

export interface SnippetLibraryEntry {
  id: string;
  name: string;
  description: string | null;
  console: SnippetConsoleRole;
  images: string[] | null;
  /** `builtin` definitions are read-only. */
  source: 'builtin' | 'custom';
  revision: string;
  variables: SnippetVariable[];
  captures: string[];
  step_count: number;
  read_only: boolean;
  /** Modification time of the definition file, ISO UTC; null when unknown. */
  updated_iso: string | null;
}

export interface SnippetLibraryInvalid {
  filename: string;
  source: 'builtin' | 'custom';
  reason: string;
}

export interface SnippetLibraryLimits {
  max_file_bytes: number;
  max_definitions: number;
  max_import_documents: number;
}

export interface SnippetLibrary {
  snippets: SnippetLibraryEntry[];
  /** Definition files that failed validation; they stay unavailable. */
  invalid: SnippetLibraryInvalid[];
  limits: SnippetLibraryLimits;
  schema_version: number;
}

export interface SnippetLibraryDetail extends SnippetLibraryEntry {
  /** The definition's YAML source. */
  yaml: string;
}

export interface SnippetImportResult {
  imported: string[];
}

export type LibraryTemplateCreate = LibraryTemplateEdit & {
  key: string;
  type: LibraryTemplateType;
  name: string;
};

export interface FolderEntry {
  name: string;
  path: string;
  mtime?: string;
  umtime?: number;
  spy?: number;
  lock?: boolean;
  shared?: number;
  /** Username, '*' (all users) or 'system' (#322). */
  owner?: string;
}

export interface LabListItem {
  file: string;
  path: string;
  mtime: string;
  umtime?: number;
  spy?: number;
  lock?: boolean;
  shared?: number;
  owner?: string;
  /** Live nodes in this lab, from the runtime registry (#365). */
  nodes_running?: number;
  /** #477 — cpu/ram/disk summed over the lab's running nodes (%, bytes, bytes). */
  resources?: { cpu_usage: number; ram_usage: number; disk_usage: number };
}

export interface FolderListing {
  folders: FolderEntry[];
  labs: LabListItem[];
}

// --- Cluster (#436) --------------------------------------------------------
//
// Mirrors the controller contract draft (worktree controller-contract.md):
// /api/cluster/hosts (admin), /api/cluster/placement + /api/cluster/status
// (authenticated). Every field except ids is optional at runtime — the UI
// renders with fallbacks instead of assumptions while the contract settles.

/** Managed host lifecycle state (controller contract). */
export type ClusterHostStatus = 'pending' | 'ready' | 'degraded' | 'draining' | 'unreachable';

/** Runtimes the host can serve, keyed by runtime name. */
export interface ClusterHostCapabilities {
  runtimes?: Record<string, boolean> | null;
  kvm?: boolean | null;
  overlay?: boolean | null;
  capture?: boolean | null;
}

/** Measured + reserved host capacity (controller contract field names). */
export interface ClusterHostResources {
  cpu_count?: number | null;
  cpu_capacity?: number | null;
  cpu_reserved?: number | null;
  cpu_percent?: number | null;
  ram_total_mb?: number | null;
  ram_capacity_mb?: number | null;
  ram_reserved_mb?: number | null;
  ram_used_mb?: number | null;
  disk_total_mb?: number | null;
  disk_free_mb?: number | null;
  running_nodes?: number | null;
}

/**
 * One enrollment / readiness check: `id` is one of `identity`, `runtime`,
 * `overlay`, `ready`; `state` is `ok`, `pending`, or `failed`. Label/name
 * and detail/message aliases are tolerated for older drafts.
 */
export interface ClusterHostCheck {
  id?: string | null;
  label?: string | null;
  name?: string | null;
  state?: string | null;
  message?: string | null;
  detail?: string | null;
}

/**
 * Enrolled host, as returned by `GET /api/cluster/hosts` (admin) and
 * `GET /api/cluster/hosts/{id}`.
 */
export interface ClusterHost {
  /** Durable host identity (agent ID); the only guaranteed field. */
  id: string;
  /** Operator-facing label; falls back to the id. */
  name?: string | null;
  /** True for the controller's own local compute host. */
  is_local?: boolean | null;
  /** Roles, e.g. `['controller', 'compute']`. */
  roles?: string[] | null;
  status?: string | null;
  /** True while the host is drained and refuses new placements. */
  drained?: boolean | null;
  /** Last successful management contact; epoch seconds or ISO. */
  last_seen?: string | number | null;
  /** When the latest telemetry sample was taken; epoch seconds or ISO. */
  sample_time?: string | number | null;
  /** Server-computed staleness flag for the telemetry sample. */
  stale?: boolean | null;
  version?: string | null;
  capabilities?: ClusterHostCapabilities | null;
  resources?: ClusterHostResources | null;
  checks?: ClusterHostCheck[] | null;
}

/** `GET /api/cluster/hosts` payload (admin). */
export interface ClusterStatus {
  hosts: ClusterHost[];
  /** Enforced release host limit (three in the first release). */
  limit: number;
  cluster_enabled: boolean;
  /**
   * #436 F8 — unused, unexpired enrollment commands (`GET /hosts`).
   * Each one holds a host slot until it is used, expires, or is cancelled.
   */
  pending_enrollments?: ClusterPendingEnrollment[] | null;
}

/** One unused enrollment command holding a slot (F8). */
export interface ClusterPendingEnrollment {
  enrollment_id: string;
  name?: string | null;
  expires_at?: string | number | null;
  created_by?: string | null;
}

/** Dependency lists the controller attaches to host detail / drain and to
 * removal refusals (409 reason `host_has_dependencies`). */
export interface ClusterHostDependencies {
  running_nodes?: Array<{ lab_id: string; node_id: number; state?: string | null }> | null;
  stored_nodes?: Array<{ lab_id: string; node_id: number; state?: string | null }> | null;
  networks?: Array<{ network_uid: string; lab_id: string; network_id: number }> | null;
}

/** `GET /api/cluster/hosts/{id}` payload (admin): the host plus the
 * dependencies that block drain/removal resolution. */
export interface ClusterHostDetail extends ClusterHost {
  dependencies?: ClusterHostDependencies | null;
}

/** `POST /api/cluster/enrollment` payload — a short-lived, single-use
 * enrollment command for the operator to run on the new host. */
export interface ClusterEnrollment {
  /** The full command to paste on the joining host. */
  command: string;
  /** Expiry as epoch seconds (controller contract); ISO tolerated. */
  expires_at?: string | number | null;
  enrollment_id?: string | null;
  /** Controller CA fingerprint the operator can verify out-of-band. */
  ca_fingerprint?: string | null;
}

/** Why a placement choice is ineligible (controller contract). */
export interface PlacementIneligibility {
  reason: string;
  message: string;
}

/** Host entry from `GET /api/cluster/placement` (any signed-in user). */
export interface PlacementHost {
  id: string;
  name?: string | null;
  is_local?: boolean | null;
  status?: string | null;
  /** False when the host cannot take new placements (runtime, image,
   * capacity, or network requirements). */
  eligible?: boolean | null;
  /** Ineligibility explanations; string entries are tolerated. */
  reasons?: Array<PlacementIneligibility | string> | null;
  capabilities?: ClusterHostCapabilities | null;
  resources?: ClusterHostResources | null;
}

export interface PlacementOptions {
  hosts: PlacementHost[];
  /** False on single-host deployments — placement controls stay hidden. */
  cluster_enabled: boolean;
  limit?: number | null;
  /**
   * #436 — the controller's own host id, from the placement response; the
   * default owner for a managed network's services (F2).
   */
  service_host_id?: string | null;
}

/** Host row of `GET /api/cluster/status` (authenticated): a placement
 * choice plus measured usage. */
export interface ClusterSummaryHost extends PlacementHost {
  last_seen?: string | number | null;
  sample_time?: string | number | null;
  stale?: boolean | null;
}

/** `GET /api/cluster/status` payload (authenticated). */
export interface ClusterStatusSummary {
  hosts_total: number;
  hosts_reporting: number;
  totals: {
    running_nodes?: number | null;
    cpu_reserved?: number | null;
    ram_reserved_mb?: number | null;
  } | null;
  hosts: ClusterSummaryHost[];
  cluster_enabled?: boolean | null;
  limit?: number | null;
}

// --- end cluster (#436) ----------------------------------------------------

// --- node disks (#701) -----------------------------------------------------

/**
 * One attached disk of a node, as returned by
 * `GET /api/labs/{lab}/nodes/{nodeId}/disks`.
 *
 * `id` is null on legacy nodes, whose disks are derived from overlay file
 * names instead of being managed by identity.
 */
export interface NodeDiskEntry {
  /** Stable disk identity (`uuid4().hex`); null on legacy-derived disks. */
  id: string | null;
  bus: string;
  /** Slot index 0..25 (letter index; 0 = `a`). */
  slot: number;
  /** Bus + slot letter, e.g. `virtioa`. */
  slot_name: string;
  /** Whether this disk holds the bootindex (the disk the node boots from). */
  boot: boolean;
  /** Images-root-relative backing path (e.g. `qemu/<image>/hda.qcow2`), or null for a blank disk. */
  backing: string | null;
  /** Size in MiB when recorded or probed from the disk file (#827); null when unknown. */
  size_mib: number | null;
  /** Whether the disk's data file exists in the node's work dir (local host only). */
  exists?: boolean;
}

/** A detached disk: kept by identity, not attached to any slot. */
export interface NodeDetachedDisk {
  id: string;
  backing: string | null;
  size_mib: number | null;
  exists?: boolean;
}

/** Response of `GET /api/labs/{lab}/nodes/{nodeId}/disks` (`data` field). */
export interface NodeDisksResponse {
  /** `managed` when the node carries `extras.disks`; `legacy` when derived from file names. */
  layout: 'legacy' | 'managed';
  /** Pinned single/multi boundary; null when unknown (a legacy node on a remote host). */
  mode: 'single' | 'multi' | null;
  attached: NodeDiskEntry[];
  detached: NodeDetachedDisk[];
  /** Work-dir disk files no plan references. */
  orphans: string[];
  /** `remote` when the node's disks live on another compute host (no local probing then). */
  host: 'local' | 'remote';
  /** Present when the inventory could only be partially derived. */
  note?: string;
}

/**
 * Response envelope of a mutating node-disk operation (#701 Lane 2):
 * the GET inventory plus the lab revision the next If-Match write uses.
 */
export interface NodeDiskOperationResponse {
  code: number;
  status: 'success' | 'fail';
  message: string;
  /** Lab revision after the operation (for the next If-Match write). */
  revision: number;
  data: NodeDisksResponse;
  /** The journal of a crashed operation this request recovered and completed. */
  pending_disks_op?: { op: string; completed: boolean };
  /** Machine-readable refusal cause on failures. */
  reason?: string;
}

// --- v2 schema (US-058) ---------------------------------------------------

export type PortSide = 'top' | 'right' | 'bottom' | 'left';

export interface PortPosition {
  side: PortSide;
  /** 0..1 along the chosen side. */
  offset: number;
}

export interface NodeInterface {
  /** v2 fields. ``index`` and ``name`` are always present on the wire. */
  index?: number;
  name: string;
  planned_mac?: string | null;
  /**
   * Legacy manual placement from the removed ctrl+drag feature (#258).
   * Read for lab-JSON compat only — the canvas never honors it; connection
   * points are auto-positioned (facing side + min-gap spread).
   * @deprecated Auto-positioning is the only source of truth.
   */
  port_position?: PortPosition | null;
  /**
   * Synthesised legacy field — populated by the loader from links[]. Mutations
   * must go through links[]; this is a read-only compat shim retained until
   * the canvas migrates to v2 links.
   * @deprecated Use links[] for the source of truth.
   */
  network_id: number;
}

/**
 * Live-MAC tooltip state (US-072). Mirrors the backend ``read_live_mac`` payload.
 * Keys: ``${nodeId}:${interfaceIndex}`` in the WS-driven liveMacs store.
 */
export type LiveMacState = {
  state: 'confirmed' | 'mismatch' | 'unavailable';
  planned_mac: string;
  live_mac?: string;
  reason?: string;
  runtime_type?: 'qemu' | 'docker' | 'iol' | 'dynamips';
};

export type NetworkType =
  | 'linux_bridge'
  | 'ovs_bridge'
  | 'nat'
  | 'nat_cloud'
  | 'bridge_cloud'
  | 'cloud'
  | 'management'
  | 'pnet0' | 'pnet1' | 'pnet2' | 'pnet3' | 'pnet4'
  | 'pnet5' | 'pnet6' | 'pnet7' | 'pnet8' | 'pnet9'
  | 'internal' | 'internal2' | 'internal3'
  | 'private' | 'private2' | 'private3'
  | 'nat0';

export type LinkStyle = 'orthogonal' | 'bezier' | 'straight';

/**
 * v2 link endpoint. Either ``node_id`` + ``interface_index`` (node-side) or
 * ``network_id`` (network-side). The fields are optional individually so the
 * same shape covers both endpoint kinds; consumers must check which keys are
 * present at runtime (US-082).
 */
export interface LinkEndpoint {
  node_id?: number;
  interface_index?: number;
  network_id?: number;
}

export interface LinkEndpointPosition {
  mode: 'auto' | 'manual';
  position?: PortPosition | null;
}

export interface LinkEndpointPositions {
  from?: LinkEndpointPosition;
  to?: LinkEndpointPosition;
}

export interface LinkMetrics {
  delay_ms?: number;
  loss_pct?: number;
  bandwidth_kbps?: number;
  jitter_ms?: number;
}

/**
 * Runtime control of one link endpoint (#438/#473): the guest-visible carrier
 * and the impairment the receiving TAP applies to traffic travelling toward
 * that node. Saved on the link record by the link-runtime API and replayed
 * on node start; appearance fields never feed into it.
 */
export interface LinkControl {
  up: boolean;
  delay_ms: number;
  jitter_ms: number;
  loss_pct: number;
  /** 0 = unlimited. */
  bandwidth_kbps: number;
  advanced?: LinkAdvancedImpairment | null;
  updated_at?: string;
}

export type LinkJitterDistribution = 'default' | 'uniform' | 'normal' | 'pareto' | 'paretonormal';

export interface LinkBurstLoss {
  enter_pct: number;
  exit_pct: number;
  bad_loss_pct: number;
  good_loss_pct: number;
}

export interface LinkAdvancedImpairment {
  version: 1;
  jitter_distribution: LinkJitterDistribution;
  jitter_correlation_pct: number;
  loss_correlation_pct: number;
  burst_loss: LinkBurstLoss | null;
  duplicate_pct: number;
  corrupt_pct: number;
  reorder_pct: number;
  /** 0 uses the helper's default. */
  queue_limit_packets: number;
}

export interface Link {
  id: string;
  from: LinkEndpoint;
  to: LinkEndpoint;
  style_override?: LinkStyle | null;
  /**
   * Legacy manual placements from the removed ctrl+drag feature (#258).
   * Read for lab-JSON compat only — the canvas ignores them and
   * auto-positions every connection point.
   * @deprecated Auto-positioning is the only source of truth.
   */
  endpoint_positions?: LinkEndpointPositions;
  label?: string;
  color?: string;
  width?: string;
  metrics?: LinkMetrics;
  /** Saved runtime control of this endpoint; absent when never set (#473). */
  control?: LinkControl;
}

/**
 * Reconciliation state for a declared link, surfaced by the backend discovery
 * loop and drawn as a red overlay on the canvas (US-404).  This is
 * observation-only runtime state — it is never persisted to ``links[]`` or
 * ``lab.json``.  Keyed ``'link:<link_id>'``.
 */
export type LinkReconciliationKind = 'divergent';

export interface LinkReconciliation {
  kind: LinkReconciliationKind;
  /** Stable map key. */
  key: string;
  link_id?: string;
  /** ISO 8601 from backend ``link_divergent`` event. */
  last_checked?: string;
  reason?: string;
}

export interface Network {
  id: number;
  name: string;
  type: NetworkType;
  left: number;
  top: number;
  icon: string;
  width: number;
  style: string;
  linkstyle: string;
  color: string;
  label: string;
  visibility: boolean;
  implicit: boolean;
  smart: number;
  config: Record<string, unknown>;
  /** Derived from links[] on read; never persisted. */
  count?: number;
}

export interface NetworkCreateConfig {
  cidr?: string;
  gateway?: string;
  dhcp?: boolean;
  /** linux_bridge only (#325): the host's address on the bridge. */
  dhcp_server?: string;
  dhcp_start?: string;
  dhcp_end?: string;
  egress_interface?: string;
  /** NAT-Cloud only — ID of an existing owner returned by /api/system/clouds. */
  shared_cloud_id?: string;
  /** ID from /api/system/shared-networks — joins another lab's network (#319). */
  shared_network_id?: string;
  /** Bridge-Cloud only — name of the host-owned br-eth* bridge. */
  host_bridge?: string;
  /** #436 — host that owns this managed network's services (DHCP, NAT
   * gateway). Optional; the controller preselects its local compute agent. */
  service_host_id?: string;
}

export interface LabViewport {
  x: number;
  y: number;
  zoom: number;
}

export interface LabDefaults {
  link_style: LinkStyle;
}

export interface LabData {
  schema: 2;
  id: string;
  meta: LabMeta;
  viewport: LabViewport;
  nodes: Record<string, NodeData>;
  networks: Record<string, Network>;
  links: Link[];
  defaults: LabDefaults;
  textobjects?: unknown[];
  lineobjects?: unknown[];
  pictures?: unknown[];
  tasks?: unknown[];
  configsets?: Record<string, unknown>;
}

// --- end v2 schema --------------------------------------------------------

export type ConsoleMode = 'telnet' | 'vnc' | 'rdp' | 'ssh' | 'http' | 'https';
export type NodeConsoleMode = ConsoleMode | 'serial';

/** One entry of a node's ``extras.port_forwards``; ``host_port`` 0 picks a free port at start. */
export type PortForwardRule = {
  id: string;
  protocol: 'tcp' | 'udp';
  host_port: number;
  target_port: number;
  interface_index?: number | null;
  target_ip?: string;
  console_role?: 'primary' | 'second' | null;
};

export interface NodeData {
  id: number;
  name: string;
  type: 'qemu' | 'docker' | 'iol' | 'iou' | 'dynamips';
  template: string;
  image: string;
  console: NodeConsoleMode;
  /** Optional second console mode declared on the template (#268). */
  secondConsole?: ConsoleMode | null;
  status: 0 | 2;
  transientStatus?: 'starting' | 'stopping';
  delay: number;
  cpu: number;
  ram: number;
  ethernet: number;
  left: number;
  top: number;
  icon: string;
  interfaces: NodeInterface[];
  width?: string;
  uuid?: string;
  firstmac?: string;
  cpulimit?: number;
  url?: string;
  cpu_usage?: number;
  ram_usage?: number;
  /** The QEMU guest agent responded to a runtime probe. */
  qemu_guest_agent_running?: boolean;
  /** #477 — whole-node footprint in bytes, from the poller's disk scan. */
  disk_usage?: number;
  extras?: Record<string, unknown>;
  /** Optional runtime/template capabilities echoed by newer backend responses. */
  capabilities?: TemplateCapabilities;
  /** #693 — declared startup-config axes of the node's current template. */
  config_capabilities?: ConfigCapabilities;
  interface_naming_scheme?: string | null;
  /**
   * #436 — requested compute host. `null` means Automatic placement; the
   * field being absent entirely marks a legacy/local lab written before
   * clustering existed (no cluster field is sent back for those).
   */
  placement_host_id?: string | null;
  /**
   * #436 — host the controller actually placed the node on, echoed by node
   * reads once cluster placement has assigned one. Absent on local/legacy
   * nodes.
   */
  assigned_host_id?: string | null;
  /**
   * #436 — display name of `assigned_host_id` as resolved by the controller
   * (it owns the host inventory). Preferred over the placement host-name
   * cache (F13); falls back to the raw id.
   */
  assigned_host_name?: string | null;
  /**
   * #436 — controller-owned observed runtime state: `running`, `stopped`,
   * `unknown`, `reserved`, or `failed`. `status` keeps its 0|2 meaning
   * (2 while unknown/reserved = last known) — this field tells the truth.
   */
  runtime_state?: string | null;
  /** #436 — controller-reported failure detail behind `runtime_state`. */
  runtime_error?: string | null;
  /** #436 — host holding this node's mutable disks/config; starts are pinned
   * to it and reassignment is disabled. */
  data_host_id?: string | null;
}

export interface NodeCatalogImage {
  image: string;
  files?: string[];
  path?: string;
  source?: string;
  vnc_port?: number;
}

export interface NodeCatalogDefaults {
  type: 'qemu' | 'docker' | 'iol' | 'dynamips';
  template: string;
  image: string;
  icon_type: string;
  icon: string;
  cpu: number;
  ram: number;
  ethernet: number;
  console_type: NodeConsoleMode;
  second_console?: string | null;
  delay: number;
  cpulimit: number;
  extras?: Record<string, unknown>;
}

export interface NodeCatalogExtraFieldOption {
  value: string;
  label?: string;
  ethernetPorts?: number;
}

export interface NodeCatalogExtraField {
  key: string;
  label: string;
  type: 'text' | 'number' | 'select' | 'textarea' | 'env' | 'readonly';
  default?: unknown;
  options?: NodeCatalogExtraFieldOption[];
  placeholder?: string;
  description?: string;
  stoppedOnly?: boolean;
  runtime?: boolean;
}

export interface TemplateCapabilities {
  hotplug: boolean;
  max_nics: number;
  /** QEMU machine type (q35 or pc). null for non-QEMU templates. */
  machine: 'q35' | 'pc' | null;
}

/** #693 — declared startup-config and recovery axes on a template. */
export interface ConfigCapabilities {
  save: 'console' | 'native-nvram' | 'container' | 'none';
  snapshot: 'nvram' | 'disk' | 'container' | 'none';
  checkpoint: 'disk' | 'none';
}

export interface NodeCatalogTemplate {
  key: string;
  /** Keys saved on nodes that resolve to this template. */
  key_aliases?: string[];
  type: 'qemu' | 'docker' | 'iol' | 'dynamips';
  name: string;
  description: string;
  /** #731 — optional setup/wiring guidance shown before creation. */
  setup_notes?: string;
  defaults: NodeCatalogDefaults;
  images: NodeCatalogImage[];
  icon_options: string[];
  extras_schema?: NodeCatalogExtraField[];
  capabilities?: TemplateCapabilities;
  config?: ConfigCapabilities;
  /**
   * #206 — when set, this template entry was synthesized from a paired
   * template's child block (key shape ``<paired_parent>__<child_id>``).
   * Frontends should hide these from the standalone create-flow type-tab
   * picker but still resolve them by key for edit-mode + capability lookups.
   */
  paired_parent?: string | null;
}

export interface NodeCatalogPairedChild {
  id: string;
  name: string;
  kind: string;
  image: string;
  cpu: number;
  ram: number;
  ethernet: number;
  /** #206 — synthetic template key (`<paired_parent>__<child_id>`) the child
   *  node carries on its `template` field once instantiated. Lets callers
   *  cross-reference the matching catalog entry for capabilities / extras. */
  template_key?: string;
  /** #731 — the child's own setup guidance, else the paired template's. */
  setup_notes?: string;
}

export interface NodeCatalogPairedLink {
  from_node: string;
  from_iface: string;
  to_node: string;
  to_iface: string;
}

export interface NodeCatalogPairedTemplate {
  key: string;
  name: string;
  vendor: string;
  /** #731 — setup/wiring guidance for the whole paired group. */
  setup_notes?: string;
  child_count: number;
  link_count: number;
  children: NodeCatalogPairedChild[];
  links: NodeCatalogPairedLink[];
  /** #207 — false when the template fails pre-flight (link references an
   *  interface name no child will expose, e.g. pre-#202 imports without
   *  ``interface_naming.explicit``). Endpoint returns 422 in that case. */
  valid?: boolean;
  /** #207 — human-readable reason when valid is false. */
  invalid_reason?: string | null;
}

export interface NodeCatalog {
  pending?: boolean;
  templates: NodeCatalogTemplate[];
  paired_templates?: NodeCatalogPairedTemplate[];
  dynamips_profiles?: Record<string, NodeCatalogExtraField[]>;
  icon_options: string[];
  icon_assets?: string[];
  create_fields: string[];
  edit_fields: string[];
  runtime_editability: {
    always: string[];
    stopped_only: string[];
    immutable: string[];
  };
}

export interface NodeBatchCreateResult {
  nodes: NodeData[];
}

/**
 * @deprecated v1 alias retained for the existing canvas implementation. Use
 * {@link Network} for the v2 schema. Will be removed once the canvas migrates
 * to links[].
 */
export interface NetworkData {
  id: number;
  name: string;
  type: string;
  left: number;
  top: number;
  icon: string;
  visibility: boolean | number;
  count?: number;
  style?: string;
  linkstyle?: string;
  color?: string;
  label?: string;
  smart?: number;
  width?: number;
  implicit?: boolean;
  /** Offered to other labs (#319). */
  shared?: boolean;
  config?: Record<string, unknown>;
  runtime?: Record<string, unknown>;
}

/** GET /system/shared-networks entry (#319). */
export interface SharedNetwork {
  id: string;
  type: NetworkType;
  name: string;
  lab_id: string;
  lab_name: string;
  cidr: string | null;
}

/** GET /labs/{path}/networks/{id}/info (#318). */
export interface NetworkInfo {
  id: number;
  name: string;
  type: string;
  type_label: string;
  visible: boolean;
  created_at: string | null;
  bridge: {
    name: string | null;
    driver: string | null;
    exists: boolean;
    admin_up: boolean | null;
    oper_state: string | null;
    mac: string | null;
    mtu: number | null;
    ports: number | null;
  };
  host_bridge: string | null;
  ip: {
    cidr: string;
    gateway: string | null;
    egress_interface: string | null;
    nat: boolean;
    static_start: string | null;
    static_end: string | null;
    used_ips: string[];
    dhcp: {
      enabled: boolean;
      /** Address the DHCP server answers from; bridges only (#325). */
      server?: string | null;
      start: string | null;
      end: string | null;
      size: number | null;
      lease_time: string | null;
      running: boolean;
      pid: number | null;
      lease_count: number;
      leases: Array<{
        ip: string;
        mac: string;
        hostname: string | null;
        node_name: string | null;
        expires_at: string | null;
      }>;
    } | null;
  } | null;
  endpoints: Array<{
    lab_name: string;
    current_lab: boolean;
    node_id: number;
    node_name: string;
    interface: string;
    mac: string | null;
  }>;
  mac_conflicts: Array<{ mac: string; endpoints: string[] }>;
  sharing: {
    role: 'none' | 'owner' | 'member';
    shareable: boolean;
    reason: string | null;
    owner_lab: string | null;
    owner_missing: boolean;
    labs: Array<{
      lab_name: string;
      lab_path: string | null;
      network_name: string;
      role: 'owner' | 'member';
      current_lab: boolean;
      connections: number;
    }>;
  };
}

/**
 * @deprecated v1 ``topology[]`` shape. The v2 source of truth is {@link Link};
 * this interface is retained only as a read-side compat shim while the canvas
 * still consumes ``/api/labs/{path}/topology``. Wave 1 will retire it.
 */
export interface TopologyLink {
  type: 'ethernet';
  source: string;
  source_node_name?: string;
  source_type: 'node' | 'network';
  source_label: string;
  source_interfaceId: number;
  source_suspend?: number;
  destination: string;
  destination_type: 'node' | 'network';
  destination_node_name?: string;
  destination_label: string;
  destination_interfaceId: number | string;
  destination_suspend?: number;
  network_id: number;
  style?: string;
  linkstyle?: string;
  label?: string;
  labelpos?: string;
  width?: string;
  color?: string;
  stub?: string;
  curviness?: string;
  beziercurviness?: string;
  round?: string;
  midpoint?: string;
  srcpos?: string;
  dstpos?: string;
  source_delay?: number;
  source_loss?: number;
  source_bandwidth?: number;
  source_jitter?: number;
  destination_delay?: number;
  destination_loss?: number;
  destination_bandwidth?: number;
  destination_jitter?: number;
}

/** #438: a plain-text canvas note, as the lab read returns it. */
export interface LabAnnotation {
  id: number;
  text: string;
  left: number;
  top: number;
}

export interface LabMeta {
  annotations?: LabAnnotation[];
  id: string;
  name: string;
  filename: string;
  path: string;
  owner: string;
  author: string;
  description: string;
  version: string;
  /**
   * #245: machine-owned optimistic-concurrency revision, bumped by the
   * backend on every lab.json write. Send as If-Match on PUT /layout and
   * PUT /topology; distinct from the user-authored `version` field.
   */
  revision?: number;
  defaults?: Partial<LabDefaults>;
  viewport?: LabViewport | null;
  viewport_authored?: boolean;
  grid: boolean;
  lock: boolean;
  sat?: string | null;
  shared?: string[];
}
