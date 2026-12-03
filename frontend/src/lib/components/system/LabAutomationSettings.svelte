<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  MCP & AI Lab Assistant backend configuration (#507).
  Provides readymade AI provider presets with customizable endpoint/parameters,
  encrypted account-bound API key storage, and live-apply MCP settings.
-->
<script context="module" lang="ts">
  export interface AssistantProviderPreset {
    id: string;
    label: string;
    description: string;
    base_url: string;
    default_model: string;
    suggested_models: string[];
    models_with_managed_temperature?: string[];
    manages_temperature?: boolean;
    supported_protocols?: Array<'openai_compat' | 'anthropic'>;
    default_temperature?: number | null;
    protocol: 'openai_compat' | 'anthropic';
    requires_api_key: boolean;
    api_key_placeholder: string;
  }

  export interface VaultStatus {
    encrypted: boolean;
    algorithm: string;
    account: string;
    uid: number;
    vault_initialized: boolean;
    permissions_ok: boolean;
  }

  export interface LabAutomationData {
    mcp_enabled: boolean;
    mcp_effective: boolean;
    assistant_enabled: boolean;
    assistant_effective: boolean;
    assistant_configured: boolean;
    mcp_allowed_roles?: string[];
    mcp_allowed_origins?: string[];
    mcp_status?: { active_requests: number; active_subscriptions: number; failed_requests: number };
    token_policy?: { max_active_tokens: number; max_expiry_days: number };
    assistant_provider?: string;
    assistant_protocol?: 'openai_compat' | 'anthropic';
    assistant_base_url?: string;
    assistant_model?: string;
    assistant_temperature?: number;
    assistant_max_tokens?: number;
    assistant_daily_limit?: number;
    assistant_tools_enabled?: boolean;
    assistant_console_enabled?: boolean;
    assistant_review_roles?: string[];
    assistant_autonomous_enabled?: boolean;
    assistant_autonomous_roles?: string[];
    assistant_autonomous_max_minutes?: number;
    assistant_autonomous_max_plans?: number;
    assistant_autonomous_max_config_lines?: number;
    assistant_max_tool_calls?: number;
    assistant_api_key_configured?: boolean;
    assistant_api_key_source?: 'vault' | 'env' | 'none';
    assistant_api_key_hint?: string;
    assistant_providers?: AssistantProviderPreset[];
    vault?: VaultStatus;
  }
</script>

<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import { apiRequest } from '$lib/api';
  import { toastStore } from '$lib/stores/toasts';

  interface TestResult {
    ok: boolean;
    status: number | null;
    latency_ms: number;
    message: string;
    provider_url: string;
    model: string;
    /** Whether the model accepts tool calls; null when the probe could not tell. */
    supports_tools?: boolean | null;
  }

  const MIN_TOOL_CALLS = 1;
  const MAX_TOOL_CALLS = 100;

  export let data: LabAutomationData;

  const dispatch = createEventDispatcher<{ saved: void }>();
  const ALL_ROLES = ['admin', 'editor', 'user'] as const;

  let initializedFor: LabAutomationData | null = null;
  let mcpEnabled = false;
  let mcpRoles: string[] = ['admin', 'editor', 'user'];
  let mcpOriginsText = '';

  let assistantEnabled = false;
  let providerId = 'openrouter';
  let protocol: 'openai_compat' | 'anthropic' = 'openai_compat';
  let baseUrl = '';
  let model = '';
  let temperature = 0.2;
  let maxTokens = 6144;
  let dailyLimit = 100000;
  let toolsEnabled = true;
  let consoleEnabled = false;
  let reviewRoles: string[] = ['admin', 'editor', 'user'];
  let maxToolCalls: number | string = 24;
  let autonomousEnabled = false;
  let autonomousRoles: string[] = ['admin'];
  let autonomousMinutes: number | string = 30;
  let autonomousPlans: number | string = 20;
  let autonomousLines: number | string = 200;
  let apiKeyInput = '';
  let showApiKey = false;
  let saving = false;
  let clearingKey = false;
  let testing = false;
  let testResult: TestResult | null = null;

  $: presets = data.assistant_providers ?? [];
  $: activePreset = presets.find((p) => p.id === providerId) ?? null;
  $: endpointBase = baseUrl.trim().toLowerCase().replace(/\/+$/, '')
    .replace(/\/(?:chat\/completions|messages)$/, '');
  $: endpointPreset = presets.find((preset) =>
    preset.base_url && endpointBase === preset.base_url.toLowerCase()
  );
  $: supportedProtocols = endpointPreset?.supported_protocols ?? ['openai_compat', 'anthropic'];
  $: temperatureManaged = endpointPreset?.manages_temperature ||
    endpointPreset?.models_with_managed_temperature?.includes(model.trim());
  $: maxToolCallsValid =
    Number.isInteger(Number(maxToolCalls)) &&
    String(maxToolCalls).trim() !== '' &&
    Number(maxToolCalls) >= MIN_TOOL_CALLS &&
    Number(maxToolCalls) <= MAX_TOOL_CALLS;
  $: autonomousMinutesValid = isWhole(autonomousMinutes, 5, 60);
  $: autonomousPlansValid = isWhole(autonomousPlans, 1, 50);
  $: autonomousLinesValid = isWhole(autonomousLines, 0, 1000);
  $: autonomousValid = autonomousMinutesValid && autonomousPlansValid && autonomousLinesValid;
  $: toolSupport =
    testResult?.supports_tools === true
      ? 'supported'
      : testResult?.supports_tools === false
        ? 'not supported'
        : 'unknown';
  $: maxTemperature = protocol === 'anthropic' ? 1 : 2;

  $: if (data && data !== initializedFor) {
    initializedFor = data;
    const list = data.assistant_providers ?? [];
    const nextProviderId = data.assistant_provider || (list[0]?.id ?? 'openrouter');
    const matchedPreset = list.find((p) => p.id === nextProviderId) ?? null;
    mcpEnabled = data.mcp_enabled ?? false;
    mcpRoles = [...(data.mcp_allowed_roles ?? ['admin', 'editor', 'user'])];
    mcpOriginsText = (data.mcp_allowed_origins ?? []).join(', ');
    assistantEnabled = data.assistant_enabled ?? false;
    providerId = nextProviderId;
    protocol = data.assistant_protocol ?? matchedPreset?.protocol ?? 'openai_compat';
    baseUrl = data.assistant_base_url ?? '';
    model = data.assistant_model ?? '';
    temperature = data.assistant_temperature ?? 0.2;
    maxTokens = data.assistant_max_tokens ?? 6144;
    dailyLimit = data.assistant_daily_limit ?? 100000;
    toolsEnabled = data.assistant_tools_enabled ?? true;
    consoleEnabled = data.assistant_console_enabled ?? false;
    reviewRoles = [...(data.assistant_review_roles ?? ['admin', 'editor', 'user'])];
    maxToolCalls = data.assistant_max_tool_calls ?? 24;
    autonomousEnabled = data.assistant_autonomous_enabled ?? false;
    autonomousRoles = [...(data.assistant_autonomous_roles ?? ['admin'])];
    autonomousMinutes = data.assistant_autonomous_max_minutes ?? 30;
    autonomousPlans = data.assistant_autonomous_max_plans ?? 20;
    autonomousLines = data.assistant_autonomous_max_config_lines ?? 200;
  }

  function isWhole(value: number | string, min: number, max: number): boolean {
    const text = String(value).trim();
    const n = Number(text);
    return text !== '' && Number.isInteger(n) && n >= min && n <= max;
  }

  function toggleAutonomousRole(role: string) {
    autonomousRoles = autonomousRoles.includes(role)
      ? autonomousRoles.filter((r) => r !== role)
      : [...autonomousRoles, role];
  }

  function endpointOrigin(url: string) {
    try {
      return new URL(url.trim()).origin;
    } catch {
      return '';
    }
  }

  function selectPreset(preset: AssistantProviderPreset) {
    providerId = preset.id;
    protocol = preset.protocol;
    if (preset.id !== 'custom') {
      if (endpointOrigin(baseUrl) !== endpointOrigin(preset.base_url)) {
        apiKeyInput = '';
        showApiKey = false;
      }
      baseUrl = preset.base_url;
      model = preset.default_model;
      temperature = preset.default_temperature ?? 0.2;
    }
    testResult = null;
  }

  function toggleRole(role: string) {
    if (mcpRoles.includes(role)) {
      mcpRoles = mcpRoles.filter((r) => r !== role);
    } else {
      mcpRoles = [...mcpRoles, role];
    }
  }

  function toggleReviewRole(role: string) {
    reviewRoles = reviewRoles.includes(role) ? reviewRoles.filter((r) => r !== role) : [...reviewRoles, role];
  }

  function parseOrigins(raw: string): string[] {
    return raw
      .split(/[\n,]+/)
      .map((item) => item.trim())
      .filter(Boolean);
  }

  async function save() {
    if (!maxToolCallsValid || !autonomousValid) return;
    saving = true;
    testResult = null;
    try {
      const body: Record<string, unknown> = {
        mcp_enabled: mcpEnabled,
        mcp_allowed_roles: mcpRoles,
        mcp_allowed_origins: parseOrigins(mcpOriginsText),
        assistant_enabled: assistantEnabled,
        assistant_provider: providerId,
        assistant_protocol: protocol,
        assistant_base_url: baseUrl.trim(),
        assistant_model: model.trim(),
        ...(!temperatureManaged && {
          assistant_temperature: Math.min(Number(temperature), maxTemperature)
        }),
        assistant_max_tokens: Number(maxTokens),
        assistant_daily_limit: Number(dailyLimit),
        assistant_tools_enabled: toolsEnabled,
        assistant_console_enabled: consoleEnabled,
        assistant_review_roles: reviewRoles,
        assistant_max_tool_calls: Number(maxToolCalls),
        assistant_autonomous_enabled: autonomousEnabled,
        assistant_autonomous_roles: autonomousRoles,
        assistant_autonomous_max_minutes: Number(autonomousMinutes),
        assistant_autonomous_max_plans: Number(autonomousPlans),
        assistant_autonomous_max_config_lines: Number(autonomousLines)
      };
      if (apiKeyInput.trim()) {
        body.assistant_api_key = apiKeyInput.trim();
      }
      await apiRequest('/system/settings/lab-automation', {
        method: 'PUT',
        body
      });
      apiKeyInput = '';
      showApiKey = false;
      toastStore.push('MCP & AI Lab Assistant settings saved and applied.', 'success');
      dispatch('saved');
    } catch {
      /* toasted */
    } finally {
      saving = false;
    }
  }

  async function clearStoredKey() {
    clearingKey = true;
    testResult = null;
    try {
      await apiRequest('/system/settings/lab-automation', {
        method: 'PUT',
        body: { clear_api_key: true }
      });
      toastStore.push('Stored API key removed from encrypted vault.', 'success');
      dispatch('saved');
    } catch {
      /* toasted */
    } finally {
      clearingKey = false;
    }
  }

  async function testConnection() {
    testing = true;
    testResult = null;
    try {
      const res = await apiRequest<TestResult>('/system/settings/lab-automation/test', {
        method: 'POST',
        body: {
          assistant_provider: providerId,
          assistant_protocol: protocol,
          assistant_base_url: baseUrl.trim(),
          assistant_model: model.trim(),
          ...(apiKeyInput.trim() ? { assistant_api_key: apiKeyInput.trim() } : {})
        }
      });
      testResult = res.data;
    } catch {
      /* toasted */
    } finally {
      testing = false;
    }
  }
</script>

<section
  class="rounded-2xl border border-gray-800 bg-gray-900/95 p-5"
  data-testid="lab-automation-settings"
>
  <div class="flex flex-wrap items-center justify-between gap-2 border-b border-gray-800 pb-3">
    <div>
      <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">
        Lab Automation — applies immediately
      </div>
      <h2 class="mt-0.5 text-base font-semibold text-gray-100">MCP &amp; AI Lab Assistant</h2>
    </div>
    <div class="flex flex-wrap items-center gap-2 text-[11px]">
      <span
        class="rounded-full border px-2.5 py-0.5 font-medium {data.mcp_effective
          ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300'
          : 'border-gray-700 bg-gray-950 text-gray-400'}"
        data-testid="mcp-status-badge"
      >
        MCP: {data.mcp_effective ? 'Enabled' : 'Disabled'}
      </span>
      <span
        class="rounded-full border px-2.5 py-0.5 font-medium {data.assistant_effective && data.assistant_configured
          ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300'
          : 'border-gray-700 bg-gray-950 text-gray-400'}"
        data-testid="assistant-status-badge"
      >
        Assistant: {data.assistant_effective
          ? data.assistant_configured
            ? 'Ready'
            : 'Needs provider'
          : 'Disabled'}
      </span>
    </div>
  </div>

  <form class="mt-4 space-y-6" on:submit|preventDefault={save}>
    <!-- MCP Server Configuration -->
    <div class="space-y-3">
      <div class="text-[11px] font-medium uppercase tracking-[0.05em] text-gray-400">
        MCP Server (<code class="font-mono text-gray-300">/mcp</code>)
      </div>

      <label class="flex items-center gap-2 text-sm text-gray-200">
        <input type="checkbox" bind:checked={mcpEnabled} data-testid="mcp-enabled-toggle" />
        Enable remote MCP access
      </label>

      <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
        <div>
          <div class="text-[11px] uppercase tracking-[0.05em] text-gray-500">Allowed roles</div>
          <div class="mt-1.5 flex flex-wrap gap-3">
            {#each ALL_ROLES as role (role)}
              <label class="flex items-center gap-1.5 text-sm text-gray-200">
                <input
                  type="checkbox"
                  checked={mcpRoles.includes(role)}
                  on:change={() => toggleRole(role)}
                  data-testid={`mcp-role-${role}`}
                />
                <span class="capitalize">{role}</span>
              </label>
            {/each}
          </div>
          {#if data.token_policy}
            <p class="mt-1.5 text-[11px] text-gray-500">
              Token policy: up to {data.token_policy.max_active_tokens} active tokens per account,
              expiring within {data.token_policy.max_expiry_days} days.
            </p>
          {/if}
        </div>

        <div>
          <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500">
            Allowed browser origins (comma-separated, optional)
            <input
              type="text"
              class="mt-1 w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 font-mono text-xs text-gray-100 focus:border-blue-500 focus:outline-none"
              placeholder="https://client.example.com"
              bind:value={mcpOriginsText}
              data-testid="mcp-allowed-origins"
            />
          </label>
          {#if data.mcp_status}
            <dl class="mt-1.5 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-gray-500">
              <div><dt class="inline">Active requests:</dt> <dd class="inline font-mono text-gray-300">{data.mcp_status.active_requests}</dd></div>
              <div><dt class="inline">Subscriptions:</dt> <dd class="inline font-mono text-gray-300">{data.mcp_status.active_subscriptions}</dd></div>
              <div><dt class="inline">Failed:</dt> <dd class="inline font-mono text-gray-300">{data.mcp_status.failed_requests}</dd></div>
            </dl>
          {/if}
        </div>
      </div>
    </div>

    <!-- AI Lab Assistant Configuration -->
    <div class="space-y-4 border-t border-gray-800 pt-5">
      <div class="text-[11px] font-medium uppercase tracking-[0.05em] text-gray-400">
        AI Lab Assistant Provider
      </div>

      <label class="flex items-center gap-2 text-sm text-gray-200">
        <input type="checkbox" bind:checked={assistantEnabled} data-testid="assistant-enabled-toggle" />
        Enable the canvas AI Lab Assistant
      </label>

      {#if presets.length > 0}
        <div>
          <div class="text-[11px] uppercase tracking-[0.05em] text-gray-500">
            Provider preset (auto-fills defaults — all fields remain customizable)
          </div>
          <div
            class="mt-2 grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-4"
            role="group"
            aria-label="AI provider preset"
          >
            {#each presets as preset (preset.id)}
              <button
                type="button"
                aria-pressed={providerId === preset.id}
                on:click={() => selectPreset(preset)}
                data-testid={`provider-preset-${preset.id}`}
                class="rounded-xl border px-3 py-2 text-left transition {providerId === preset.id
                  ? 'border-blue-500 bg-blue-500/10 text-gray-100'
                  : 'border-gray-800 bg-gray-950/70 text-gray-300 hover:border-gray-700'}"
              >
                <div class="text-xs font-medium">{preset.label}</div>
                <div class="mt-0.5 truncate font-mono text-[10px] text-gray-500">
                  {preset.default_model || 'Custom URL & model'}
                </div>
              </button>
            {/each}
          </div>
          {#if activePreset}
            <p class="mt-1.5 text-xs text-gray-400">{activePreset.description}</p>
          {/if}
        </div>
      {/if}

      <!-- API Key + Vault Status -->
      <div class="rounded-xl border border-gray-800 bg-gray-950/60 p-4 space-y-2.5">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <label for="assistant-api-key" class="text-[11px] uppercase tracking-[0.05em] text-gray-400">
            API Key {activePreset && !activePreset.requires_api_key ? '(optional)' : ''}
          </label>
          <div class="flex items-center gap-2 text-[11px]">
            {#if data.assistant_api_key_source === 'vault'}
              <span
                class="rounded-full border border-emerald-500/40 bg-emerald-500/10 px-2 py-0.5 font-mono text-emerald-300"
                data-testid="api-key-status"
              >
                Encrypted vault ({data.assistant_api_key_hint})
              </span>
              <button
                type="button"
                disabled={clearingKey}
                on:click={clearStoredKey}
                class="rounded-md border border-red-500/40 px-2 py-0.5 text-[11px] text-red-300 transition hover:bg-red-500/10 disabled:opacity-50"
                data-testid="api-key-clear"
              >
                {clearingKey ? 'Clearing…' : 'Clear key'}
              </button>
            {:else if data.assistant_api_key_source === 'env'}
              <span
                class="rounded-full border border-blue-500/40 bg-blue-500/10 px-2 py-0.5 font-mono text-blue-300"
                data-testid="api-key-status"
              >
                Backend env ({data.assistant_api_key_hint})
              </span>
            {:else}
              <span
                class="rounded-full border border-gray-700 bg-gray-900 px-2 py-0.5 text-gray-400"
                data-testid="api-key-status"
              >
                Not configured
              </span>
            {/if}
          </div>
        </div>

        <div class="flex gap-2">
          {#if showApiKey}
            <input
              id="assistant-api-key"
              type="text"
              autocomplete="off"
              spellcheck="false"
              placeholder={data.assistant_api_key_configured
                ? 'Leave blank to keep stored key, or paste a new key to replace'
                : activePreset?.api_key_placeholder ?? 'sk-...'}
              class="w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 font-mono text-sm text-gray-100 focus:border-blue-500 focus:outline-none"
              bind:value={apiKeyInput}
              data-testid="assistant-api-key-input"
            />
          {:else}
            <input
              id="assistant-api-key"
              type="password"
              autocomplete="new-password"
              spellcheck="false"
              placeholder={data.assistant_api_key_configured
                ? 'Leave blank to keep stored key, or paste a new key to replace'
                : activePreset?.api_key_placeholder ?? 'sk-...'}
              class="w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 font-mono text-sm text-gray-100 focus:border-blue-500 focus:outline-none"
              bind:value={apiKeyInput}
              data-testid="assistant-api-key-input"
            />
          {/if}
          <button
            type="button"
            aria-pressed={showApiKey}
            aria-label={showApiKey ? 'Hide API key' : 'Show API key'}
            on:click={() => (showApiKey = !showApiKey)}
            class="shrink-0 rounded-lg border border-gray-700 bg-gray-900 px-3 py-2 text-xs text-gray-300 transition hover:border-gray-600"
            data-testid="assistant-api-key-toggle"
          >
            {showApiKey ? 'Hide' : 'Show'}
          </button>
        </div>

        {#if data.vault}
          <p class="text-[11px] leading-relaxed text-gray-500" data-testid="vault-security-note">
            Keys are stored encrypted at rest (<span class="font-mono text-gray-400">{data.vault.algorithm}</span>),
            bound to the <span class="font-mono text-gray-400">{data.vault.account}</span> service account
            with <span class="font-mono text-gray-400">0700/0600</span> permissions — inaccessible to other
            non-root host users and never written to settings files or logs.
          </p>
        {/if}
      </div>

      <!-- Endpoint URL & Model -->
      <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
        <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500">
          Endpoint Base URL
          <input
            type="url"
            class="mt-1 w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 font-mono text-sm text-gray-100 focus:border-blue-500 focus:outline-none"
            placeholder="https://openrouter.ai/api/v1"
            bind:value={baseUrl}
            data-testid="assistant-base-url"
          />
        </label>

        <div>
          <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500">
            Model
            <input
              type="text"
              class="mt-1 w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 font-mono text-sm text-gray-100 focus:border-blue-500 focus:outline-none"
              placeholder={activePreset?.default_model || 'model-name'}
              bind:value={model}
              data-testid="assistant-model"
            />
          </label>
          {#if activePreset && activePreset.suggested_models.length > 0}
            <div class="mt-1.5 flex flex-wrap gap-1.5">
              {#each activePreset.suggested_models as suggestion (suggestion)}
                <button
                  type="button"
                  on:click={() => (model = suggestion)}
                  class="rounded-md border px-2 py-0.5 font-mono text-[10px] transition {model === suggestion
                    ? 'border-blue-500/60 bg-blue-500/15 text-blue-300'
                    : 'border-gray-800 bg-gray-950 text-gray-400 hover:border-gray-700'}"
                >
                  {suggestion}
                </button>
              {/each}
            </div>
          {/if}
        </div>
      </div>

      <!-- Tool use -->
      <div class="space-y-2 rounded-xl border border-gray-800 bg-gray-950/40 px-4 py-3">
        <label class="flex items-center gap-2 text-sm text-gray-200">
          <input
            type="checkbox"
            role="switch"
            bind:checked={toolsEnabled}
            aria-describedby="assistant-tools-help"
            data-testid="assistant-tools-enabled"
          />
          Let the assistant use tools
        </label>
        <p id="assistant-tools-help" class="text-[11px] leading-relaxed text-gray-500">
          The assistant reads the lab, its nodes and logs before it answers. Review mode asks for approval
          before making changes. Autonomous mode applies eligible changes without asking. With tools off,
          the assistant answers from a lab summary.
          If the model refuses tool calls, users see a banner. Choose a model that supports tool
          calling in the provider settings.
        </p>
        <label class="flex items-center gap-2 text-sm text-gray-200">
          <input
            type="checkbox"
            role="switch"
            bind:checked={consoleEnabled}
            disabled={!toolsEnabled}
            aria-describedby="assistant-console-help"
            data-testid="assistant-console-enabled"
          />
          Let the assistant read node consoles
        </label>
        <p id="assistant-console-help" class="text-[11px] leading-relaxed text-gray-500">
          The assistant can run read-only and diagnostic commands (for example show and ping) on
          running nodes and read consoles you have open. Device output is sent to the model provider.
          This also enables console configuration in Review and Autonomous modes.
        </p>
        <fieldset class="space-y-1.5" disabled={!toolsEnabled} aria-describedby="assistant-review-roles-help">
          <legend class="text-[11px] uppercase tracking-[0.05em] text-gray-500">Review mode roles</legend>
          <div class="flex flex-wrap gap-3">
            {#each ALL_ROLES as role (role)}
              <label class="flex items-center gap-1.5 text-sm text-gray-200">
                <input
                  type="checkbox"
                  checked={reviewRoles.includes(role)}
                  on:change={() => toggleReviewRole(role)}
                  data-testid={`assistant-review-role-${role}`}
                />
                <span class="capitalize">{role}</span>
              </label>
            {/each}
          </div>
          <p id="assistant-review-roles-help" class="text-[11px] leading-relaxed text-gray-500">
            Roles that may let the assistant request changes for approval.
          </p>
        </fieldset>
        <div>
          <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500" for="assistant-max-tool-calls">
            Maximum tool calls per answer ({MIN_TOOL_CALLS}–{MAX_TOOL_CALLS})
          </label>
          <input
            id="assistant-max-tool-calls"
            type="number"
            min={MIN_TOOL_CALLS}
            max={MAX_TOOL_CALLS}
            step="1"
            disabled={!toolsEnabled}
            aria-invalid={!maxToolCallsValid}
            aria-describedby={maxToolCallsValid ? undefined : 'assistant-max-tool-calls-error'}
            class="mt-1 w-full max-w-[10rem] rounded-lg border bg-gray-950 px-3 py-2 text-sm text-gray-100 focus:border-blue-500 focus:outline-none disabled:opacity-50 {maxToolCallsValid
              ? 'border-gray-700'
              : 'border-red-500/60'}"
            bind:value={maxToolCalls}
            data-testid="assistant-max-tool-calls"
          />
          {#if !maxToolCallsValid}
            <p id="assistant-max-tool-calls-error" role="alert" class="mt-1 text-[11px] text-red-300" data-testid="assistant-max-tool-calls-error">
              Enter a whole number from {MIN_TOOL_CALLS} to {MAX_TOOL_CALLS}.
            </p>
          {/if}
        </div>
        <label class="flex items-center gap-2 text-sm text-gray-200">
          <input
            type="checkbox"
            role="switch"
            bind:checked={autonomousEnabled}
            disabled={!toolsEnabled}
            aria-describedby="assistant-autonomous-help"
            data-testid="assistant-autonomous-enabled"
          />
          Allow Autonomous mode
        </label>
        <p id="assistant-autonomous-help" class="text-[11px] leading-relaxed text-gray-500">
          In Autonomous mode the assistant applies lab changes without asking, within the session limits.
          Automatic console changes require console access to be on and permission to use HTML5 consoles,
          both at session start and when the change is made. The assistant types configuration lines and
          saves up to the Maximum console lines limit. A save counts as one line. If the console profile
          defines a snapshot, the assistant takes it before the first console change to that node.
          If the snapshot fails, the change waits for approval and automatic changes stop for the rest of
          that answer. Removing or wiping nodes, connecting to external networks, creating labs, restoring
          configurations and replacing task lists still require approval.
        </p>
        <fieldset class="space-y-1.5" disabled={!toolsEnabled || !autonomousEnabled} aria-describedby="assistant-autonomous-roles-help">
          <legend class="text-[11px] uppercase tracking-[0.05em] text-gray-500">Autonomous mode roles</legend>
          <div class="flex flex-wrap gap-3">
            {#each ALL_ROLES as role (role)}
              <label class="flex items-center gap-1.5 text-sm text-gray-200">
                <input
                  type="checkbox"
                  checked={autonomousRoles.includes(role)}
                  on:change={() => toggleAutonomousRole(role)}
                  data-testid={`assistant-autonomous-role-${role}`}
                />
                <span class="capitalize">{role}</span>
              </label>
            {/each}
          </div>
          <p id="assistant-autonomous-roles-help" class="text-[11px] leading-relaxed text-gray-500">
            Roles that may turn it on. They also need Review mode.
          </p>
        </fieldset>
        <div class="grid grid-cols-1 gap-3 sm:grid-cols-3">
          <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500" for="assistant-autonomous-minutes">
            Maximum minutes (5–60)
            <input id="assistant-autonomous-minutes" type="number" min="5" max="60" step="1" disabled={!toolsEnabled || !autonomousEnabled}
              aria-invalid={!autonomousMinutesValid} bind:value={autonomousMinutes} data-testid="assistant-autonomous-minutes"
              class="mt-1 w-full rounded-lg border bg-gray-950 px-3 py-2 text-sm normal-case text-gray-100 focus:border-blue-500 focus:outline-none disabled:opacity-50 {autonomousMinutesValid ? 'border-gray-700' : 'border-red-500/60'}" />
          </label>
          <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500" for="assistant-autonomous-plans">
            Maximum changes (1–50)
            <input id="assistant-autonomous-plans" type="number" min="1" max="50" step="1" disabled={!toolsEnabled || !autonomousEnabled}
              aria-invalid={!autonomousPlansValid} bind:value={autonomousPlans} data-testid="assistant-autonomous-plans"
              class="mt-1 w-full rounded-lg border bg-gray-950 px-3 py-2 text-sm normal-case text-gray-100 focus:border-blue-500 focus:outline-none disabled:opacity-50 {autonomousPlansValid ? 'border-gray-700' : 'border-red-500/60'}" />
          </label>
          <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500" for="assistant-autonomous-lines">
            Maximum console lines (0–1000)
            <input id="assistant-autonomous-lines" type="number" min="0" max="1000" step="1" disabled={!toolsEnabled || !autonomousEnabled}
              aria-invalid={!autonomousLinesValid} bind:value={autonomousLines} data-testid="assistant-autonomous-lines"
              class="mt-1 w-full rounded-lg border bg-gray-950 px-3 py-2 text-sm normal-case text-gray-100 focus:border-blue-500 focus:outline-none disabled:opacity-50 {autonomousLinesValid ? 'border-gray-700' : 'border-red-500/60'}" />
          </label>
        </div>
        {#if !autonomousValid}
          <p role="alert" class="text-[11px] text-red-300" data-testid="assistant-autonomous-error">
            Enter whole numbers within the limits shown.
          </p>
        {/if}
      </div>

      <!-- Advanced Parameters -->
      <details class="rounded-xl border border-gray-800 bg-gray-950/40 px-4 py-3">
        <summary class="cursor-pointer select-none text-xs font-medium text-gray-300">
          Advanced parameters (protocol, temperature, token limits)
        </summary>
        <div class="mt-3 grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
          <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500">
            API Protocol
            <select
              class="mt-1 w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 text-xs text-gray-100 focus:border-blue-500 focus:outline-none"
              bind:value={protocol}
              on:change={(event) => {
                if (event.currentTarget.value === 'anthropic' && temperature > 1) temperature = 1;
              }}
              data-testid="assistant-protocol"
            >
              <option value="openai_compat" disabled={!supportedProtocols.includes('openai_compat')}>OpenAI-compatible (/chat/completions)</option>
              <option value="anthropic" disabled={!supportedProtocols.includes('anthropic')}>Anthropic Messages (/messages)</option>
            </select>
          </label>

          <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500">
            Temperature {temperatureManaged ? '(provider-managed)' : `(0.0–${maxTemperature}.0)`}
            <input
              type="number"
              min="0"
              max={maxTemperature}
              step="0.1"
              disabled={temperatureManaged}
              class="mt-1 w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 text-sm text-gray-100 focus:border-blue-500 focus:outline-none"
              bind:value={temperature}
              data-testid="assistant-temperature"
            />
          </label>

          <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500">
            Max output tokens
            <input
              type="number"
              min="256"
              max="32768"
              step="1"
              class="mt-1 w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 text-sm text-gray-100 focus:border-blue-500 focus:outline-none"
              bind:value={maxTokens}
              data-testid="assistant-max-tokens"
            />
          </label>

          <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500">
            Daily limit / user (-1 unlimited)
            <input
              type="number"
              min="-1"
              max="10000000"
              step="1"
              class="mt-1 w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 text-sm text-gray-100 focus:border-blue-500 focus:outline-none"
              bind:value={dailyLimit}
              data-testid="assistant-daily-limit"
            />
          </label>
        </div>
      </details>

      {#if testResult}
        <div
          class="rounded-xl border px-3.5 py-2.5 text-xs {testResult.ok
            ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-200'
            : 'border-red-500/40 bg-red-500/10 text-red-200'}"
          role="status"
          data-testid="assistant-test-result"
        >
          {testResult.message}
          {#if testResult.ok}
            <p class="mt-1" data-testid="assistant-tool-support" data-support={toolSupport}>
              Tool calling: {toolSupport}
            </p>
            {#if testResult.supports_tools === false}
              <p class="mt-0.5 text-[11px] opacity-90" data-testid="assistant-tool-support-help">
                This model will answer from lab data only.
              </p>
            {/if}
          {/if}
        </div>
      {/if}

      <div class="flex flex-wrap items-center justify-end gap-2 pt-1">
        <button
          type="button"
          disabled={testing || !baseUrl.trim() || !model.trim()}
          on:click={testConnection}
          class="rounded-lg border border-gray-700 bg-gray-950 px-4 py-2 text-[12px] font-medium text-gray-200 transition hover:border-gray-600 disabled:opacity-50"
          data-testid="assistant-test-btn"
        >
          {testing ? 'Testing…' : 'Test connection'}
        </button>
        <button
          type="submit"
          disabled={saving || !maxToolCallsValid || !autonomousValid}
          class="rounded-lg bg-[var(--primary-action)] px-4 py-2 text-[12px] font-medium text-white transition hover:bg-[var(--primary-action-hover)] disabled:opacity-50"
          data-testid="lab-automation-save"
        >
          {saving ? 'Saving…' : 'Save MCP & Assistant settings'}
        </button>
      </div>
    </div>
  </form>
</section>
