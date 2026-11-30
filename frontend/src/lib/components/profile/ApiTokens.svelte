<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Personal access tokens (#438): named tokens for the MCP endpoint.

  The section shows the endpoint and the instance's MCP switch, lists the
  account's tokens with lifetime, last use and revoke/replace controls, and
  offers the client-neutral connection example from the quick start plus a
  connection check: the backend's identity and capabilities request made with
  a newly created or pasted token alone, without the browser session. The
  read scope is the locked default; every other grant is an explicit opt-in.

  A new token's secret is shown once, in component memory only: it never
  reaches browser storage, the copyable examples (they carry a placeholder)
  or the console, and it is dropped the moment the reveal is dismissed. A
  pasted secret is cleared from its field as soon as the test starts.
-->
<script lang="ts">
  import { onDestroy, onMount, tick } from 'svelte';
  import { browser } from '$app/environment';
  import { Check, ChevronRight, Copy, Plug, Plus, ShieldAlert, ShieldCheck, ShieldOff } from 'lucide-svelte';
  import DeleteConfirmDialog from '$lib/components/DeleteConfirmDialog.svelte';
  import { ApiError } from '$lib/api';
  import {
    ADMIN_SCOPE,
    DEFAULT_EXPIRY_DAYS,
    MAX_TOKEN_NAME_LENGTH,
    READ_SCOPE,
    TOKEN_PLACEHOLDER,
    checkApiTokenConnection,
    clientConfigExample,
    copyText,
    createApiToken,
    describeScope,
    describeTokenLifetimes,
    displayLabPrefix,
    expiryLabel,
    expiryOptions,
    firstCallExample,
    formatTokenDate,
    listApiTokens,
    mcpEndpointUrl,
    mcpSettings,
    mergeMcpSettings,
    readSystemMcpSettings,
    revokeApiToken,
    scopeCatalog,
    sortTokens,
    testApiTokenConnection,
    tokenStatus,
    validateTokenDraft,
    type ApiTokenEntry,
    type ConnectionResult,
    type McpEndpointSettings,
    type TokenDraft,
    type TokenDraftErrors,
    type TokenStatus
  } from '$lib/services/apiTokens';
  import { authStore } from '$lib/stores/session';
  import { toastStore } from '$lib/stores/toasts';

  // Buttons are flex rows so an icon sits beside its label: Tailwind's preflight
  // makes <svg> a block box, which would stack the icon over the label.
  const primaryButton =
    'inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg bg-[var(--primary-action)] px-4 py-2 text-[12px] font-medium text-[var(--fg-on-accent)] transition hover:bg-[var(--primary-action-hover)] disabled:opacity-50';
  const actionButton =
    'inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-[var(--border-default)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--fg-2)] transition-colors hover:border-[var(--border-focus)] hover:text-[var(--fg-1)] disabled:opacity-40';
  const dangerButton =
    'inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-red-500/50 px-2.5 py-1.5 text-[11px] font-medium text-red-400 transition-colors hover:bg-red-500/10 hover:text-red-300 disabled:opacity-40';
  const inputBaseClass =
    'mt-1 w-full rounded-lg border bg-gray-950 px-3 py-2 text-sm text-gray-100 placeholder-gray-600 focus:border-blue-500 focus:outline-none disabled:opacity-60';
  const codeClass = 'min-w-0 overflow-x-auto rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 font-mono text-[11px] text-gray-200';
  const fieldErrorClass = 'mt-1 text-[11px] text-red-300';
  const helpClass = 'mt-1 text-[10px] leading-relaxed text-gray-500';
  const checkboxClass = 'h-4 w-4 rounded border-gray-700 bg-gray-950';
  const badgeClass = 'rounded-full border px-2 py-0.5 text-[10px] font-medium uppercase tracking-[0.05em]';

  const STATE_CLASS: Record<ConnectionResult['state'], string> = {
    ok: 'border-emerald-500/40 bg-emerald-500/10 text-emerald-200',
    disabled: 'border-amber-500/40 bg-amber-500/10 text-amber-200',
    unauthorized: 'border-red-500/40 bg-red-500/10 text-red-200',
    role: 'border-red-500/40 bg-red-500/10 text-red-200',
    scope: 'border-amber-500/40 bg-amber-500/10 text-amber-200',
    forbidden: 'border-red-500/40 bg-red-500/10 text-red-200',
    throttled: 'border-amber-500/40 bg-amber-500/10 text-amber-200',
    unavailable: 'border-amber-500/40 bg-amber-500/10 text-amber-200',
    failed: 'border-[var(--border-default)] bg-[var(--surface-1)] text-[var(--fg-2)]'
  };

  const STATUS_CLASS: Record<TokenStatus, string> = {
    active: 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300',
    expired: 'border-amber-500/40 bg-amber-500/10 text-amber-300',
    revoked: 'border-[var(--border-strong)] bg-[var(--surface-1)] text-gray-400'
  };

  /** Text input styling; the border turns red only when the field has an error. */
  function inputClass(hasError: boolean, extra = ''): string {
    return `${inputBaseClass} ${hasError ? 'border-red-500/70' : 'border-gray-700'} ${extra}`;
  }

  /** Move focus back to the control that opened something, or to a stand-in that still exists. */
  function restoreFocus(target: HTMLElement | null, fallback: HTMLElement | null) {
    if (target?.isConnected) target.focus();
    else if (fallback?.isConnected) fallback.focus();
  }

  /** The focused control, ignoring a bare <body> (nothing is focused then). */
  function focusedElement(): HTMLElement | null {
    return typeof document !== 'undefined' &&
      document.activeElement instanceof HTMLElement &&
      document.activeElement !== document.body
      ? document.activeElement
      : null;
  }

  type EndpointState = 'enabled' | 'disabled' | 'unknown';

  /**
   * Server refusals name a field (pydantic 422 `loc`) or a reason; either
   * maps onto the form control to flag and focus.
   */
  const FIELD_BY_NAME: Record<string, keyof TokenDraftErrors> = {
    name: 'name',
    scopes: 'scopes',
    expires_in_days: 'expiry',
    expiry: 'expiry',
    lab_prefix: 'lab_prefix'
  };
  const FIELD_BY_REASON: Record<string, keyof TokenDraftErrors> = {
    invalid_name: 'name',
    invalid_expiry: 'expiry',
    invalid_lab_prefix: 'lab_prefix',
    lab_prefix_outside_folders: 'lab_prefix',
    unknown_scope: 'scopes',
    admin_scope_requires_admin_role: 'scopes'
  };

  // ── Overview ──────────────────────────────────────────────────────────────
  let newTokenButton: HTMLButtonElement | null = null;
  let loading = true;
  let loadError = '';
  /** The backend predates the route (404): say so instead of erroring. */
  let unsupported = false;
  let tokens: ApiTokenEntry[] = [];
  let settings: McpEndpointSettings | null = null;
  let now = Date.now();
  let clock: ReturnType<typeof setInterval> | undefined;

  // ── Create / replace form ─────────────────────────────────────────────────
  type FormMode = 'create' | 'replace';
  let formMode: FormMode = 'create';
  let formOpen = false;
  let replaceTarget: ApiTokenEntry | null = null;
  let revokeAfterReplace = true;
  let draft: TokenDraft = { name: '', scopes: [], expiresInDays: DEFAULT_EXPIRY_DAYS, labPrefix: '' };
  /** Select value: one of the expiry presets, as a string. */
  let expiryChoice = String(DEFAULT_EXPIRY_DAYS);
  let draftErrors: TokenDraftErrors = {};
  let submitting = false;
  let submitError = '';
  let nameInput: HTMLInputElement | null = null;
  let expiryInput: HTMLSelectElement | null = null;
  let prefixInput: HTMLInputElement | null = null;
  let scopeFieldset: HTMLFieldSetElement | null = null;
  let formTrigger: HTMLElement | null = null;

  // ── Secret reveal ─────────────────────────────────────────────────────────
  let created: ApiTokenEntry | null = null;
  let createdPanel: HTMLElement | null = null;
  let createdTrigger: HTMLElement | null = null;
  let secretCopied = false;
  let secretCopyFailed = false;

  // ── Revoke ────────────────────────────────────────────────────────────────
  let revoking: ApiTokenEntry | null = null;
  let revokeBusy = false;
  let revokeTrigger: HTMLElement | null = null;

  // ── Examples and connection check ─────────────────────────────────────────
  type CopyKind = 'endpoint' | 'config' | 'call';
  let copied: CopyKind | null = null;
  let copyFailedFor: CopyKind | null = null;
  let checking = false;
  let connection: ConnectionResult | null = null;
  /** A secret pasted to be tested; held only until the test starts. */
  let pastedToken = '';
  let endpointState: EndpointState = 'unknown';

  $: catalog = scopeCatalog(settings);
  $: endpointState = settings?.enabled === true ? 'enabled' : settings?.enabled === false ? 'disabled' : 'unknown';
  $: endpointUrl = mcpEndpointUrl(settings?.endpoint, browser ? window.location.origin : '');
  $: expiries = expiryOptions({ minExpiryDays: settings?.minExpiryDays, maxExpiryDays: settings?.maxExpiryDays });
  $: configExample = clientConfigExample(endpointUrl);
  $: callExample = firstCallExample(endpointUrl);
  $: isAdmin = $authStore.user?.role === 'admin';
  $: ownRole = $authStore.user?.role ?? null;
  /** The pasted secret wins; otherwise the one just created. */
  $: testableToken = pastedToken.trim() || created?.token || '';

  /** The backend marks a scope unavailable to the account's role; mirror that before it reports. */
  function scopeUnavailable(scope: { id: string; available: boolean | null }): boolean {
    return scope.available === false || (scope.id === ADMIN_SCOPE && !isAdmin);
  }

  function defaultExpiry(): string {
    const options = expiryOptions({
      minExpiryDays: settings?.minExpiryDays,
      maxExpiryDays: settings?.maxExpiryDays ?? settings?.defaultExpiryDays
    });
    if (settings?.defaultExpiryDays && options.includes(settings.defaultExpiryDays)) return String(settings.defaultExpiryDays);
    if (options.includes(DEFAULT_EXPIRY_DAYS)) return String(DEFAULT_EXPIRY_DAYS);
    return options[0] !== undefined ? String(options[0]) : String(DEFAULT_EXPIRY_DAYS);
  }

  /** The token policy in one sentence, as far as the backend has reported it. */
  function limitsNote(): string | null {
    const min = settings?.minExpiryDays;
    const max = settings?.maxExpiryDays;
    const expiry =
      min != null && max != null
        ? min === max
          ? `tokens here expire after ${expiryLabel(min)}`
          : `tokens expire after ${min} to ${max} days, never without an expiry`
        : null;
    const account: string[] = [];
    if (settings?.maxActiveTokens != null) account.push(`hold ${settings.maxActiveTokens} active tokens`);
    if (settings?.maxCreationsPerWindow != null && settings?.windowSeconds != null) {
      const seconds = settings.windowSeconds;
      const window = seconds === 3600 ? 'hour' : seconds % 3600 === 0 ? `${seconds / 3600} hours` : `${Math.max(1, Math.round(seconds / 60))} minutes`;
      account.push(`create ${settings.maxCreationsPerWindow} per ${window}`);
    }
    const clauses = [expiry, account.length > 0 ? `this account may ${account.join(' and ')}` : null].filter(
      (clause): clause is string => clause !== null
    );
    if (clauses.length === 0) return null;
    const sentence = clauses.join('; ');
    return `${sentence.charAt(0).toUpperCase()}${sentence.slice(1)}.`;
  }

  /**
   * Load the list and, in parallel, learn the endpoint state: the identity
   * and capabilities request reports the running switch, the scope catalog
   * and the token policy; system settings add the configured (possibly
   * restart-pending) switch. Each part fails on its own.
   */
  async function load() {
    loading = true;
    loadError = '';
    unsupported = false;
    const [list, probe, system] = await Promise.allSettled([listApiTokens(), checkApiTokenConnection(), readSystemMcpSettings()]);
    if (list.status === 'fulfilled') {
      tokens = list.value;
    } else if (list.reason instanceof ApiError && list.reason.statusCode === 404) {
      unsupported = true;
    } else {
      loadError = list.reason instanceof Error ? list.reason.message : 'The tokens could not be loaded.';
    }
    const systemSettings = system.status === 'fulfilled' ? system.value : null;
    const probed = probe.status === 'fulfilled' ? probe.value : null;
    settings = mergeMcpSettings(systemSettings, probed?.settings ?? null);
    if (probed?.state === 'disabled' && settings?.enabled !== false) settings = mergeMcpSettings(settings, mcpSettings({ enabled: false }));
    loading = false;
  }

  /** Reconcile with the server after a revoke; the local row already reflects it. */
  async function refreshTokens() {
    try {
      tokens = await listApiTokens();
    } catch {
      /* the optimistic row stands */
    }
  }

  function markRevoked(id: string, revokedAt: string | null) {
    // An earlier test result may describe the token that just ended.
    connection = null;
    tokens = sortTokens(tokens.map((token) => (token.id === id ? { ...token, revoked_at: revokedAt ?? new Date().toISOString() } : token)), now);
  }

  // ── Create / replace ──────────────────────────────────────────────────────

  function resetForm() {
    formOpen = false;
    replaceTarget = null;
    draftErrors = {};
    submitError = '';
    draft = { name: '', scopes: [], expiresInDays: DEFAULT_EXPIRY_DAYS, labPrefix: '' };
    expiryChoice = defaultExpiry();
  }

  /**
   * Open the form. `trigger` is the control that opened it (a browser may not
   * focus a button on click, so the caller passes it explicitly); focus
   * returns there when the form closes.
   */
  async function openForm(mode: FormMode, token: ApiTokenEntry | null, trigger: HTMLElement | null) {
    formTrigger = trigger ?? focusedElement();
    formMode = mode;
    replaceTarget = token;
    revokeAfterReplace = true;
    draft = token
      ? {
          name: token.name,
          scopes: token.scopes.filter((scope) => scope !== READ_SCOPE),
          expiresInDays: DEFAULT_EXPIRY_DAYS,
          labPrefix: displayLabPrefix(token.lab_prefix) ?? ''
        }
      : { name: '', scopes: [], expiresInDays: DEFAULT_EXPIRY_DAYS, labPrefix: '' };
    expiryChoice = defaultExpiry();
    draftErrors = {};
    submitError = '';
    formOpen = true;
    await tick();
    nameInput?.focus();
  }

  function closeForm() {
    resetForm();
    restoreFocus(formTrigger, newTokenButton);
    formTrigger = null;
  }

  function setScope(id: string, granted: boolean) {
    const others = draft.scopes.filter((scope) => scope !== id);
    draft.scopes = granted ? [...others, id] : others;
  }

  function fieldFor(error: unknown): keyof TokenDraftErrors | null {
    if (!(error instanceof ApiError)) return null;
    const byName = error.field ? FIELD_BY_NAME[error.field.split('.').pop() ?? error.field] : undefined;
    if (byName) return byName;
    return error.reason ? (FIELD_BY_REASON[error.reason.toLowerCase()] ?? null) : null;
  }

  async function focusInvalidField() {
    await tick();
    if (draftErrors.name) nameInput?.focus();
    else if (draftErrors.lab_prefix) prefixInput?.focus();
    else if (draftErrors.expiry) expiryInput?.focus();
    else if (draftErrors.scopes) {
      // The first scope the account can actually grant.
      Array.from(scopeFieldset?.querySelectorAll<HTMLInputElement>('input[type="checkbox"]') ?? []).find((input) => !input.disabled)?.focus();
    }
  }

  async function submit() {
    const expiresInDays = Number(expiryChoice);
    const { errors, body } = validateTokenDraft(
      { ...draft, expiresInDays },
      { minExpiryDays: settings?.minExpiryDays ?? null, maxExpiryDays: settings?.maxExpiryDays ?? null }
    );
    draftErrors = errors;
    submitError = '';
    if (!body) {
      await focusInvalidField();
      return;
    }
    const target = formMode === 'replace' ? replaceTarget : null;
    const shouldRevokeOld = target !== null && revokeAfterReplace;
    const trigger = formTrigger;
    formTrigger = null;
    submitting = true;
    try {
      const entry = await createApiToken(body);
      if (!entry) throw new Error('The backend did not return the new token.');
      // The list never carries secrets; only the reveal panel does.
      tokens = sortTokens([...tokens.filter((token) => token.id !== entry.id), { ...entry, token: undefined }], now);
      resetForm();
      await showCreated(entry, trigger);
      if (shouldRevokeOld && target) await revokeReplaced(target);
    } catch (error) {
      // Re-enable the controls first: a disabled input cannot take focus.
      submitting = false;
      submitError = error instanceof Error ? error.message : 'The token could not be created.';
      const key = fieldFor(error);
      if (key) draftErrors = { ...draftErrors, [key]: submitError };
      await focusInvalidField();
    } finally {
      submitting = false;
    }
  }

  async function revokeReplaced(token: ApiTokenEntry) {
    try {
      const revoked = await revokeApiToken(token.id);
      markRevoked(token.id, revoked?.revoked_at ?? null);
      toastStore.push(`Revoked the replaced token “${token.name}”.`, 'success');
      await refreshTokens();
    } catch (error) {
      toastStore.push(`The replacement was created, but “${token.name}” could not be revoked: ${error instanceof Error ? error.message : 'unknown error'}`, 'error');
    }
  }

  // ── Secret reveal ─────────────────────────────────────────────────────────

  async function showCreated(entry: ApiTokenEntry, trigger: HTMLElement | null) {
    createdTrigger = trigger;
    created = entry;
    secretCopied = false;
    secretCopyFailed = false;
    await tick();
    createdPanel?.focus();
  }

  function dismissCreated() {
    // The secret leaves memory with the panel.
    created = null;
    secretCopied = false;
    secretCopyFailed = false;
    restoreFocus(createdTrigger, newTokenButton);
    createdTrigger = null;
  }

  async function copySecret() {
    if (!created?.token) return;
    const ok = await copyText(created.token);
    secretCopied = ok;
    secretCopyFailed = !ok;
  }

  // ── Revoke ────────────────────────────────────────────────────────────────

  function openRevoke(token: ApiTokenEntry, trigger: HTMLElement | null) {
    revokeTrigger = trigger ?? focusedElement();
    revoking = token;
  }

  function cancelRevoke() {
    revoking = null;
    restoreFocus(revokeTrigger, newTokenButton);
    revokeTrigger = null;
  }

  async function confirmRevoke() {
    if (!revoking) return;
    const target = revoking;
    revokeBusy = true;
    try {
      const revoked = await revokeApiToken(target.id);
      revoking = null;
      markRevoked(target.id, revoked?.revoked_at ?? null);
      toastStore.push(`Revoked “${target.name}”. Its next call is rejected.`, 'success');
      await tick();
      // The row's controls went with the revoke; land on New token.
      revokeTrigger = null;
      restoreFocus(null, newTokenButton);
      await refreshTokens();
    } catch (error) {
      revoking = null;
      toastStore.push(error instanceof Error ? error.message : 'The token could not be revoked.', 'error');
      restoreFocus(revokeTrigger, newTokenButton);
      revokeTrigger = null;
    } finally {
      revokeBusy = false;
    }
  }

  // ── Connection check ──────────────────────────────────────────────────────

  async function runCheck() {
    const secret = testableToken;
    if (!secret || checking) return;
    pastedToken = '';
    connection = null;
    checking = true;
    try {
      const result = await testApiTokenConnection(secret);
      connection = result;
      applyConnectionEvidence(result);
    } finally {
      checking = false;
    }
  }

  /** The check observed the running endpoint; let it override stale or missing settings. */
  function applyConnectionEvidence(result: ConnectionResult) {
    if (result.settings) settings = mergeMcpSettings(settings, result.settings);
    if (result.state === 'disabled' && settings?.enabled !== false) {
      settings = mergeMcpSettings(settings, mcpSettings({ enabled: false }));
    }
  }

  async function copy(kind: CopyKind, value: string) {
    const ok = await copyText(value);
    copied = ok ? kind : null;
    copyFailedFor = ok ? null : kind;
  }

  onMount(() => {
    void load();
    clock = setInterval(() => {
      now = Date.now();
    }, 60_000);
  });

  onDestroy(() => {
    if (clock !== undefined) clearInterval(clock);
  });
</script>

<section
  data-testid="api-tokens-section"
  aria-labelledby="api-tokens-title"
  class="rounded-2xl border border-gray-800 bg-gray-900/95 p-5"
>
  <div class="flex flex-wrap items-start justify-between gap-3">
    <div class="min-w-0">
      <h2 id="api-tokens-title" class="text-lg font-semibold tracking-tight text-gray-100">Personal access tokens</h2>
      <p class="mt-1 text-[12px] text-gray-500">
        Named tokens let an MCP client or script act as you on this nova-ve instance, with only the permissions you grant.
      </p>
    </div>
    <button
      type="button"
      class={primaryButton}
      on:click={(event) => void openForm('create', null, event.currentTarget)}
      disabled={loading || unsupported}
      bind:this={newTokenButton}
      data-testid="api-token-new"
    >
      <Plus class="h-3.5 w-3.5" aria-hidden="true" />
      New token
    </button>
  </div>

  <!-- Endpoint and the instance's MCP switch. -->
  <div class="mt-4 rounded-xl border border-gray-800 bg-gray-950/60 px-4 py-3" data-testid="mcp-endpoint" data-state={endpointState}>
    <div class="flex flex-wrap items-center gap-x-3 gap-y-2">
      <span class="text-[10px] uppercase tracking-[0.05em] text-gray-500">MCP endpoint</span>
      <code class="min-w-0 flex-1 truncate font-mono text-[12px] text-gray-200" title={endpointUrl} data-testid="mcp-endpoint-url">{endpointUrl}</code>
      <button
        type="button"
        class={actionButton}
        on:click={() => void copy('endpoint', endpointUrl)}
        aria-label="Copy the MCP endpoint URL"
        data-testid="mcp-endpoint-copy"
      >
        {#if copied === 'endpoint'}
          <Check class="h-3 w-3" aria-hidden="true" />
          Copied
        {:else}
          <Copy class="h-3 w-3" aria-hidden="true" />
          Copy
        {/if}
      </button>
      <span
        class="{badgeClass} {endpointState === 'enabled'
          ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300'
          : endpointState === 'disabled'
            ? 'border-amber-500/40 bg-amber-500/10 text-amber-300'
            : 'border-[var(--border-strong)] bg-[var(--surface-1)] text-gray-400'}"
        role="status"
        data-testid="mcp-endpoint-state"
      >
        {#if endpointState === 'enabled'}
          <ShieldCheck class="h-3 w-3" aria-hidden="true" />
          Enabled
        {:else if endpointState === 'disabled'}
          <ShieldOff class="h-3 w-3" aria-hidden="true" />
          Disabled
        {:else}
          <ShieldAlert class="h-3 w-3" aria-hidden="true" />
          State unknown
        {/if}
      </span>
    </div>
    {#if endpointState === 'disabled'}
      <p class="mt-2 text-[11px] text-amber-200" data-testid="mcp-endpoint-disabled-note">
        The MCP endpoint is turned off on this instance. You can prepare tokens, but no client can connect until an administrator enables it under System → Settings.
      </p>
    {:else if endpointState === 'unknown'}
      <p class="mt-2 text-[11px] text-gray-500" data-testid="mcp-endpoint-unknown-note">
        This backend did not report whether the MCP endpoint is enabled. Test the connection with a token to find out.
      </p>
    {/if}
    {#if settings?.allowedRoles}
      <p class="mt-1 text-[11px] text-gray-500" data-testid="mcp-allowed-roles">
        {settings.allowedRoles.length > 0 ? `Roles allowed to connect: ${settings.allowedRoles.join(', ')}.` : 'No account role is allowed to connect.'}
        {#if ownRole && settings.allowedRoles.length > 0 && !settings.allowedRoles.includes(ownRole)}
          <span class="text-amber-300">Your role ({ownRole}) is not one of them.</span>
        {/if}
      </p>
    {/if}
    {#if settings?.configuredEnabled != null && settings.configuredEnabled !== settings.enabled}
      <p class="mt-1 text-[11px] text-amber-300" data-testid="mcp-endpoint-restart-note">
        {settings.configuredEnabled
          ? 'An administrator turned the endpoint on; the change applies after the backend restarts.'
          : 'An administrator turned the endpoint off; the change applies after the backend restarts.'}
      </p>
    {/if}
    {#if settings?.assistantEnabled === true || settings?.assistantEnabled === false}
      <p class="mt-1 text-[11px] text-gray-500" data-testid="mcp-assistant-state">
        Lab assistant: {settings.assistantEnabled ? 'enabled' : 'disabled'} — configured separately from the endpoint.
      </p>
    {/if}
  </div>

  <div class="mt-4 grid grid-cols-1 items-start gap-4 lg:grid-cols-2">
    <div class="min-w-0 space-y-4">
      {#if created}
        <!-- The one-time secret reveal. -->
        <div
          class="rounded-xl border border-emerald-500/40 bg-emerald-500/10 px-4 py-3"
          role="region"
          aria-labelledby="api-token-created-title"
          aria-describedby="api-token-created-help"
          tabindex="-1"
          bind:this={createdPanel}
          data-testid="api-token-created"
          data-token-id={created.id}
        >
          <h3 id="api-token-created-title" class="text-sm font-semibold text-emerald-200">
            Token “{created.name}” created — copy the secret now
          </h3>
          <p id="api-token-created-help" class="mt-1 text-[12px] text-emerald-100/80">
            The secret is shown only this once and is not kept by this browser. Store it in the client's configuration or a password manager before continuing.
          </p>
          <div class="mt-2 flex items-start gap-2">
            <code class="{codeClass} flex-1 select-all" data-testid="api-token-secret">{created.token}</code>
            <button
              type="button"
              class={actionButton}
              on:click={() => void copySecret()}
              aria-label="Copy the token secret"
              data-testid="api-token-secret-copy"
            >
              {#if secretCopied}
                <Check class="h-3 w-3" aria-hidden="true" />
                Copied
              {:else}
                <Copy class="h-3 w-3" aria-hidden="true" />
                Copy secret
              {/if}
            </button>
          </div>
          {#if secretCopyFailed}
            <p role="alert" class="mt-1 text-[11px] text-amber-300" data-testid="api-token-secret-copy-failed">
              Copy failed — select the secret and copy it manually.
            </p>
          {/if}
          <div class="mt-3 flex justify-end">
            <button type="button" class={primaryButton} on:click={dismissCreated} data-testid="api-token-created-dismiss">
              Done — I've stored it
            </button>
          </div>
        </div>
      {/if}

      {#if loading}
        <p class="text-[12px] text-gray-500" data-testid="api-token-loading">Loading tokens…</p>
      {:else if unsupported}
        <p class="text-[12px] text-gray-500" role="status" data-testid="api-token-unsupported">
          This backend does not offer personal access tokens yet. They appear here after the account token endpoint is deployed.
        </p>
      {:else if loadError}
        <div role="alert" class="rounded-xl border border-[var(--toast-error-bd)] bg-[var(--toast-error-bg)] px-4 py-3 text-[12px] text-[var(--toast-error-fg)]" data-testid="api-token-load-error">
          <p>{loadError}</p>
          <button type="button" class={`${actionButton} mt-2`} on:click={() => void load()} data-testid="api-token-retry">Retry</button>
        </div>
      {:else}
        <div>
          <div class="text-[11px] uppercase tracking-[0.05em] text-gray-500">Your tokens</div>
          <ul class="mt-2 space-y-2" role="list" aria-label="Your personal access tokens" data-testid="api-token-list">
            {#each tokens as token (token.id)}
              {@const status = tokenStatus(token, now)}
              {@const lifetimes = describeTokenLifetimes(token, now)}
              <li
                class="rounded-lg border px-3 py-2.5 {status === 'revoked'
                  ? 'border-gray-800 bg-gray-950/40 opacity-70'
                  : 'border-gray-800 bg-gray-950'}"
                data-testid="api-token-row-{token.id}"
                data-status={status}
              >
                <div class="flex flex-wrap items-start justify-between gap-3">
                  <div class="min-w-0">
                    <div class="flex flex-wrap items-center gap-2">
                      <span class="truncate text-[13px] font-medium text-gray-100">{token.name}</span>
                      {#if token.prefix}
                        <span class="font-mono text-[11px] text-gray-500" title="Public prefix of the secret">{token.prefix}…</span>
                      {/if}
                      <span class="{badgeClass} {STATUS_CLASS[status]}" data-testid="api-token-status-{token.id}">
                        {#if status === 'revoked'}
                          Revoked {formatTokenDate(token.revoked_at)}
                        {:else if status === 'expired'}
                          Expired
                        {:else}
                          Active
                        {/if}
                      </span>
                    </div>
                    <ul class="mt-1.5 flex flex-wrap gap-1.5" aria-label="Permissions">
                      {#each token.scopes as scope (scope)}
                        {@const info = describeScope(scope, settings)}
                        <li
                          class="rounded-md border border-gray-800 bg-gray-900 px-1.5 py-0.5 text-[10px] text-gray-300"
                          title={info.description}
                          data-testid="api-token-scope-chip-{token.id}-{scope}"
                        >
                          {info.label}
                        </li>
                      {/each}
                    </ul>
                    <p class="mt-1.5 text-[11px] text-gray-500" data-testid="api-token-lifetimes-{token.id}">
                      {token.lab_prefix ? `Restricted to ${displayLabPrefix(token.lab_prefix)}` : 'All labs you can open'}
                      · {lifetimes.expiry}
                      · {lifetimes.lastUse}
                    </p>
                  </div>
                  {#if status !== 'revoked'}
                    <span class="flex shrink-0 gap-1.5">
                      <button
                        type="button"
                        class={actionButton}
                        on:click={(event) => void openForm('replace', token, event.currentTarget)}
                        data-testid="api-token-replace-{token.id}"
                      >
                        Replace
                      </button>
                      <button
                        type="button"
                        class={dangerButton}
                        on:click={(event) => openRevoke(token, event.currentTarget)}
                        data-testid="api-token-revoke-{token.id}"
                      >
                        Revoke
                      </button>
                    </span>
                  {/if}
                </div>
              </li>
            {:else}
              <li
                class="rounded-lg border border-dashed border-gray-800 px-3 py-4 text-[12px] text-gray-500"
                data-testid="api-token-empty"
              >
                No tokens yet. Create one to connect an MCP client; it gets a name, an expiry and only the permissions you choose.
              </li>
            {/each}
          </ul>
        </div>
      {/if}

      {#if formOpen}
        <form
          class="space-y-4 rounded-xl border border-[var(--border-focus)] bg-gray-950/70 p-4"
          on:submit|preventDefault={() => void submit()}
          aria-labelledby="api-token-form-title"
          data-testid="api-token-form"
        >
          <div class="flex items-start justify-between gap-3">
            <div class="min-w-0">
              <h3 id="api-token-form-title" class="text-sm font-semibold text-gray-100" data-testid="api-token-form-title">
                {formMode === 'replace' ? 'Replace token' : 'New token'}
              </h3>
              {#if formMode === 'replace' && replaceTarget}
                <p class="mt-0.5 text-[12px] text-gray-500">
                  Starts from the permissions of “{replaceTarget.name}”. Copy the new secret into the client before retiring the old token.
                </p>
              {/if}
            </div>
            <button type="button" class={actionButton} on:click={closeForm} disabled={submitting} data-testid="api-token-form-cancel">
              Cancel
            </button>
          </div>

          {#if submitError}
            <p
              role="alert"
              class="rounded-lg border border-[var(--toast-error-bd)] bg-[var(--toast-error-bg)] px-3 py-2 text-[12px] text-[var(--toast-error-fg)]"
              data-testid="api-token-form-error"
            >
              {submitError}
            </p>
          {/if}

          <div>
            <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500" for="api-token-name">
              Name
              <input
                id="api-token-name"
                type="text"
                bind:this={nameInput}
                bind:value={draft.name}
                class={inputClass(Boolean(draftErrors.name))}
                placeholder="laptop-mcp-client"
                maxlength={MAX_TOKEN_NAME_LENGTH}
                autocomplete="off"
                aria-invalid={draftErrors.name ? 'true' : undefined}
                aria-describedby="api-token-name-help {draftErrors.name ? 'api-token-name-error' : ''}"
                disabled={submitting}
                data-testid="api-token-name"
              />
            </label>
            <p id="api-token-name-help" class={helpClass}>
              Something you will recognize in this list, for example the client or device that will use it.
            </p>
            {#if draftErrors.name}
              <p id="api-token-name-error" class={fieldErrorClass} data-testid="api-token-name-error">{draftErrors.name}</p>
            {/if}
          </div>

          <fieldset bind:this={scopeFieldset} data-testid="api-token-scopes">
            <legend class="text-[11px] uppercase tracking-[0.05em] text-gray-500">Permissions</legend>
            <div class="mt-2 space-y-2">
              {#each catalog as scope (scope.id)}
                {@const locked = scope.id === READ_SCOPE}
                {@const unavailable = scopeUnavailable(scope)}
                <label
                  class="flex items-start gap-2.5 text-[12px] text-gray-200 {locked || unavailable ? 'cursor-not-allowed' : 'cursor-pointer'} {unavailable ? 'opacity-60' : ''}"
                  data-testid="api-token-scope-{scope.id}"
                >
                  <input
                    type="checkbox"
                    class="{checkboxClass} mt-0.5"
                    checked={locked || draft.scopes.includes(scope.id)}
                    disabled={locked || unavailable || submitting}
                    on:change={(event) => setScope(scope.id, event.currentTarget.checked)}
                    aria-describedby="api-token-scope-help-{scope.id}"
                    data-testid="api-token-scope-input-{scope.id}"
                  />
                  <span>
                    <span class="block">
                      {scope.label}
                      <code class="ml-1 text-[10px] text-gray-500">{scope.id}</code>
                    </span>
                    <span id="api-token-scope-help-{scope.id}" class="block text-[11px] text-gray-500">
                      {scope.description}
                      {#if locked}
                        Included in every token.
                      {:else if unavailable}
                        Needs an administrator account.
                      {:else if scope.implies.includes(READ_SCOPE)}
                        Includes read access.
                      {/if}
                    </span>
                  </span>
                </label>
              {/each}
            </div>
            {#if draftErrors.scopes}
              <p role="alert" class={fieldErrorClass} data-testid="api-token-scopes-error">{draftErrors.scopes}</p>
            {/if}
          </fieldset>

          <div>
            <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500" for="api-token-expiry">
              Expires after
              <select
                id="api-token-expiry"
                bind:this={expiryInput}
                bind:value={expiryChoice}
                class={inputClass(Boolean(draftErrors.expiry))}
                aria-invalid={draftErrors.expiry ? 'true' : undefined}
                aria-describedby="api-token-expiry-help {draftErrors.expiry ? 'api-token-expiry-error' : ''}"
                disabled={submitting}
                data-testid="api-token-expiry"
              >
                {#each expiries as days (days)}
                  <option value={String(days)}>{expiryLabel(days)}</option>
                {/each}
              </select>
            </label>
            <p id="api-token-expiry-help" class={helpClass} data-testid="api-token-expiry-help">
              {#if limitsNote()}
                {limitsNote()}
              {:else}
                Shorter is safer: create a new token when it runs out, or replace this one.
              {/if}
            </p>
            {#if draftErrors.expiry}
              <p id="api-token-expiry-error" class={fieldErrorClass} data-testid="api-token-expiry-error">{draftErrors.expiry}</p>
            {/if}
          </div>

          <div>
            <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500" for="api-token-lab-prefix">
              Restrict to folder or lab (optional)
              <input
                id="api-token-lab-prefix"
                type="text"
                bind:this={prefixInput}
                bind:value={draft.labPrefix}
                class={inputClass(Boolean(draftErrors.lab_prefix), 'font-mono')}
                placeholder="/training"
                autocomplete="off"
                spellcheck="false"
                aria-invalid={draftErrors.lab_prefix ? 'true' : undefined}
                aria-describedby="api-token-lab-prefix-help {draftErrors.lab_prefix ? 'api-token-lab-prefix-error' : ''}"
                disabled={submitting}
                data-testid="api-token-lab-prefix"
              />
            </label>
            <p id="api-token-lab-prefix-help" class={helpClass}>
              A folder such as <code class="text-[10px]">/training</code> covers everything beneath it; a file such as
              <code class="text-[10px]">/training/routing.json</code> names one lab. Leave empty for every lab you can open.
            </p>
            {#if draftErrors.lab_prefix}
              <p id="api-token-lab-prefix-error" class={fieldErrorClass} data-testid="api-token-lab-prefix-error">{draftErrors.lab_prefix}</p>
            {/if}
          </div>

          {#if formMode === 'replace' && replaceTarget}
            <label class="flex cursor-pointer items-center gap-2 text-[12px] text-gray-200" data-testid="api-token-revoke-old">
              <input type="checkbox" class={checkboxClass} bind:checked={revokeAfterReplace} disabled={submitting} />
              Revoke “{replaceTarget.name}” once the replacement is created
            </label>
          {/if}

          <div class="flex flex-wrap items-center justify-between gap-3">
            <p class="text-[11px] text-gray-500">The secret is shown once, right after creation.</p>
            <button type="submit" class={primaryButton} disabled={submitting} data-testid="api-token-submit">
              {submitting ? 'Creating…' : formMode === 'replace' ? 'Create replacement' : 'Create token'}
            </button>
          </div>
        </form>
      {/if}
    </div>

    <!-- Connection example and check. -->
    <div class="min-w-0 rounded-xl border border-gray-800 bg-gray-950/60 p-4" aria-labelledby="api-token-connect-title">
      <h3 id="api-token-connect-title" class="text-sm font-semibold text-gray-100">Connect a client</h3>
      <p class="mt-1 text-[12px] text-gray-500">
        Both examples carry the placeholder <code class="font-mono text-[11px] text-gray-300">{TOKEN_PLACEHOLDER}</code> —
        replace it with a token's secret and keep that secret in the client's secret store.
      </p>

      <div class="mt-3">
        <div class="flex items-center justify-between gap-2">
          <span class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Client configuration (JSON)</span>
          <button
            type="button"
            class={actionButton}
            on:click={() => void copy('config', configExample)}
            aria-label="Copy the client configuration example"
            data-testid="api-token-config-copy"
          >
            {#if copied === 'config'}
              <Check class="h-3 w-3" aria-hidden="true" />
              Copied
            {:else}
              <Copy class="h-3 w-3" aria-hidden="true" />
              Copy
            {/if}
          </button>
        </div>
        <pre class="{codeClass} mt-1 whitespace-pre" data-testid="api-token-config-example"><code>{configExample}</code></pre>
      </div>

      <!-- Collapsed until asked for (#470). The copy button sits outside the
           summary so copying never toggles the disclosure. -->
      <div class="mt-3 flex items-start gap-2" data-testid="api-token-call">
        <details class="group min-w-0 flex-1" data-testid="api-token-call-disclosure">
          <summary class="flex cursor-pointer list-none items-center gap-1.5 rounded-lg py-1 text-[10px] uppercase tracking-[0.05em] text-gray-500 transition-colors hover:text-gray-300">
            <ChevronRight class="h-3 w-3 shrink-0 transition-transform group-open:rotate-90" aria-hidden="true" />
            First read-only calls (initialize, then whoami)
          </summary>
          <pre class="{codeClass} mt-1 whitespace-pre" data-testid="api-token-call-example"><code>{callExample}</code></pre>
        </details>
        <button
          type="button"
          class={actionButton}
          on:click={() => void copy('call', callExample)}
          aria-label="Copy the first read-only calls"
          data-testid="api-token-call-copy"
        >
          {#if copied === 'call'}
            <Check class="h-3 w-3" aria-hidden="true" />
            Copied
          {:else}
            <Copy class="h-3 w-3" aria-hidden="true" />
            Copy
          {/if}
        </button>
      </div>
      {#if copyFailedFor}
        <p role="alert" class="mt-2 text-[11px] text-amber-300" data-testid="api-token-copy-failed">
          Copy failed — select the example text and copy it manually.
        </p>
      {/if}

      <div class="mt-4 border-t border-gray-800 pt-3">
        <label class="block text-[10px] uppercase tracking-[0.05em] text-gray-500" for="api-token-test-secret">
          Token to test
          <!-- Outside any form, so the browser is not invited to save it. -->
          <input
            id="api-token-test-secret"
            type="password"
            bind:value={pastedToken}
            on:keydown={(event) => {
              if (event.key === 'Enter') void runCheck();
            }}
            class={inputClass(false, 'font-mono normal-case')}
            placeholder={created?.token ? 'The new token above, or paste another' : 'Paste a token secret'}
            autocomplete="off"
            spellcheck="false"
            disabled={checking}
            data-testid="api-token-test-secret"
          />
        </label>
        <div class="mt-2 flex flex-wrap items-center gap-2">
          <button
            type="button"
            class={actionButton}
            on:click={() => void runCheck()}
            disabled={checking || !testableToken}
            aria-describedby="api-token-check-help"
            data-testid="api-token-check-connection"
          >
            <Plug class="h-3 w-3" aria-hidden="true" />
            {checking ? 'Checking…' : 'Test connection'}
          </button>
          <span class="min-w-0 flex-1 text-[11px] text-gray-500" id="api-token-check-help">
            Asks the REST API about that token alone, without your session. It sends no lab data and does not test the
            <code class="text-[10px]">/mcp</code> transport.
          </span>
        </div>
        {#if connection}
          <div
            role="status"
            aria-live="polite"
            class="mt-2 rounded-xl border px-4 py-3 text-[12px] {STATE_CLASS[connection.state]}"
            data-testid="api-token-connection-result"
            data-state={connection.state}
          >
            <p class="font-medium" data-testid="api-token-connection-title">{connection.title}</p>
            <p class="mt-1">{connection.explanation}</p>
            {#if connection.identity}
              <p class="mt-1" data-testid="api-token-connection-identity">
                Verified the token as {connection.identity.username ?? 'unknown'}{connection.identity.role ? ` (role: ${connection.identity.role})` : ''}
                {#if connection.token?.name}
                  — “{connection.token.name}”
                {/if}
                {#if connection.identity.scopes?.length}
                  · scopes: {connection.identity.scopes.join(', ')}
                {/if}
              </p>
            {/if}
            {#if connection.endpoint}
              <p class="mt-1" data-testid="api-token-connection-endpoint">
                Endpoint {connection.endpoint}:
                {#if connection.endpointEnabled === true}
                  enabled
                {:else if connection.endpointEnabled === false}
                  disabled
                {:else}
                  switch not reported
                {/if}
              </p>
            {/if}
            {#if connection.detail && connection.state !== 'ok'}
              <p class="mt-1 font-mono text-[11px] opacity-80" data-testid="api-token-connection-detail">{connection.detail}</p>
            {/if}
            <p class="mt-1 text-[10px] opacity-70">Checked {formatTokenDate(connection.checkedAt)}</p>
          </div>
        {/if}
      </div>
    </div>
  </div>
</section>

{#if revoking}
  <!-- DeleteConfirmDialog derives `{testId}-dialog/-cancel/-confirm`; the
       wrapper carries the bare id callers look up. -->
  <div data-testid="api-token-revoke-confirm">
    <DeleteConfirmDialog
      title="Revoke token"
      message={`“${revoking.name}” stops working immediately. Its next call is rejected; give any client using it a new token.`}
      confirmLabel="Revoke"
      busy={revokeBusy}
      testId="api-token-revoke-confirm"
      on:confirm={() => void confirmRevoke()}
      on:cancel={cancelRevoke}
    />
  </div>
{/if}
