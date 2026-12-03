// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import LabAutomationSettings, { type LabAutomationData } from './LabAutomationSettings.svelte';

const apiRequestMock = vi.fn();
const toastPushMock = vi.fn();

vi.mock('$lib/api', () => ({
  apiRequest: (...args: unknown[]) => apiRequestMock(...args)
}));

vi.mock('$lib/stores/toasts', () => ({
  toastStore: {
    push: (...args: unknown[]) => toastPushMock(...args)
  }
}));

const baseData: LabAutomationData = {
  mcp_enabled: false,
  mcp_effective: false,
  assistant_enabled: false,
  assistant_effective: false,
  assistant_configured: false,
  mcp_allowed_roles: ['admin', 'editor', 'user'],
  mcp_allowed_origins: [],
  mcp_status: { active_requests: 0, active_subscriptions: 0, failed_requests: 0 },
  token_policy: { max_active_tokens: 10, max_expiry_days: 90 },
  assistant_provider: 'openrouter',
  assistant_protocol: 'openai_compat',
  assistant_base_url: 'https://openrouter.ai/api/v1',
  assistant_model: 'anthropic/claude-sonnet-4',
  assistant_temperature: 0.2,
  assistant_max_tokens: 6144,
  assistant_daily_limit: 100000,
  assistant_api_key_configured: false,
  assistant_api_key_source: 'none',
  assistant_api_key_hint: '',
  assistant_providers: [
    {
      id: 'openrouter',
      label: 'OpenRouter',
      description: 'Unified gateway',
      base_url: 'https://openrouter.ai/api/v1',
      default_model: 'anthropic/claude-sonnet-5.5',
      suggested_models: ['anthropic/claude-sonnet-5.5', 'openai/gpt-6.2-sol'],
      protocol: 'openai_compat',
      requires_api_key: true,
      api_key_placeholder: 'sk-or-v1-...'
    },
    {
      id: 'anthropic',
      label: 'Anthropic (Claude)',
      description: 'Direct Anthropic API',
      base_url: 'https://api.anthropic.com/v1',
      default_model: 'claude-sonnet-5-5',
      suggested_models: ['claude-sonnet-5-5'],
      manages_temperature: true,
      supported_protocols: ['anthropic'],
      protocol: 'anthropic',
      requires_api_key: true,
      api_key_placeholder: 'sk-ant-...'
    }
  ],
  vault: {
    encrypted: true,
    algorithm: 'aes-256-cbc-hmac-sha256',
    account: 'nova-ve',
    uid: 999,
    vault_initialized: false,
    permissions_ok: true
  }
};

describe('LabAutomationSettings', () => {
  beforeEach(() => {
    apiRequestMock.mockReset();
    toastPushMock.mockReset();
  });

  it('auto-fills defaults when selecting a provider preset and saves encrypted key', async () => {
    apiRequestMock.mockResolvedValue({ code: 200, status: 'success', data: {} });
    render(LabAutomationSettings, { props: { data: baseData } });

    expect(screen.getByTestId('vault-security-note').textContent).toContain('nova-ve');
    expect((screen.getByTestId('assistant-model') as HTMLInputElement).value).toBe('anthropic/claude-sonnet-4');

    await fireEvent.click(screen.getByTestId('provider-preset-anthropic'));
    expect((screen.getByTestId('assistant-base-url') as HTMLInputElement).value).toBe(
      'https://api.anthropic.com/v1'
    );
    expect((screen.getByTestId('assistant-model') as HTMLInputElement).value).toBe(
      'claude-sonnet-5-5'
    );
    expect((screen.getByTestId('assistant-protocol') as HTMLSelectElement).value).toBe('anthropic');
    expect((screen.getByTestId('assistant-temperature') as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByTestId('assistant-protocol') as HTMLSelectElement).options[0].disabled).toBe(true);

    await fireEvent.click(screen.getByTestId('assistant-enabled-toggle'));
    await fireEvent.input(screen.getByTestId('assistant-api-key-input'), {
      target: { value: 'sk-ant-secret-key-1234' }
    });
    await fireEvent.click(screen.getByTestId('lab-automation-save'));

    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenCalledWith(
        '/system/settings/lab-automation',
        expect.objectContaining({
          method: 'PUT',
          body: expect.objectContaining({
            assistant_enabled: true,
            assistant_provider: 'anthropic',
            assistant_protocol: 'anthropic',
            assistant_base_url: 'https://api.anthropic.com/v1',
            assistant_model: 'claude-sonnet-5-5',
            assistant_api_key: 'sk-ant-secret-key-1234'
          })
        })
      );
    });
    expect(apiRequestMock.mock.calls[0][1].body).not.toHaveProperty('assistant_temperature');
    expect((screen.getByTestId('assistant-api-key-input') as HTMLInputElement).value).toBe('');
  });

  it('supports clearing a stored vault key and testing connection', async () => {
    apiRequestMock
      .mockResolvedValueOnce({
        code: 200,
        status: 'success',
        data: {
          ok: true,
          status: 200,
          latency_ms: 85,
          message: 'Connected to anthropic/claude-sonnet-4 (85 ms).',
          provider_url: 'https://openrouter.ai/api/v1/chat/completions',
          model: 'anthropic/claude-sonnet-4'
        }
      })
      .mockResolvedValueOnce({ code: 200, status: 'success', data: {} });

    render(LabAutomationSettings, {
      props: {
        data: {
          ...baseData,
          assistant_api_key_configured: true,
          assistant_api_key_source: 'vault',
          assistant_api_key_hint: 'sk-o…1234'
        }
      }
    });

    expect(screen.getByTestId('api-key-status').textContent).toContain('sk-o…1234');

    await fireEvent.click(screen.getByTestId('assistant-test-btn'));
    await waitFor(() => {
      expect(screen.getByTestId('assistant-test-result').textContent).toContain('85 ms');
    });

    await fireEvent.click(screen.getByTestId('api-key-clear'));
    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenCalledWith('/system/settings/lab-automation', {
        method: 'PUT',
        body: { clear_api_key: true }
      });
    });
  });

  describe('tool use', () => {
    const okResult = {
      ok: true,
      status: 200,
      latency_ms: 40,
      message: 'Connected.',
      provider_url: 'https://openrouter.ai/api/v1/chat/completions',
      model: 'anthropic/claude-sonnet-4'
    };

    it('saves the tools switch and the call limit with the other assistant settings', async () => {
      apiRequestMock.mockResolvedValue({ code: 200, status: 'success', data: {} });
      render(LabAutomationSettings, {
        props: { data: { ...baseData, assistant_tools_enabled: true, assistant_max_tool_calls: 24 } }
      });

      const toggle = screen.getByLabelText('Let the assistant use tools') as HTMLInputElement;
      expect(toggle.checked).toBe(true);
      expect((screen.getByTestId('assistant-max-tool-calls') as HTMLInputElement).value).toBe('24');

      await fireEvent.click(toggle);
      expect((screen.getByTestId('assistant-max-tool-calls') as HTMLInputElement).disabled).toBe(true);
      await fireEvent.click(toggle);
      await fireEvent.input(screen.getByTestId('assistant-max-tool-calls'), { target: { value: '40' } });
      await fireEvent.click(screen.getByTestId('lab-automation-save'));

      await waitFor(() => {
        expect(apiRequestMock).toHaveBeenCalledWith(
          '/system/settings/lab-automation',
          expect.objectContaining({
            method: 'PUT',
            body: expect.objectContaining({ assistant_tools_enabled: true, assistant_max_tool_calls: 40 })
          })
        );
      });
    });

    it('saves the tools switch off', async () => {
      apiRequestMock.mockResolvedValue({ code: 200, status: 'success', data: {} });
      render(LabAutomationSettings, { props: { data: baseData } });
      // A server that does not report the settings yet means the defaults: on, 24.
      expect((screen.getByTestId('assistant-tools-enabled') as HTMLInputElement).checked).toBe(true);
      expect((screen.getByTestId('assistant-max-tool-calls') as HTMLInputElement).value).toBe('24');
      await fireEvent.click(screen.getByTestId('assistant-tools-enabled'));
      await fireEvent.click(screen.getByTestId('lab-automation-save'));
      await waitFor(() => {
        expect(apiRequestMock.mock.calls[0][1].body).toMatchObject({
          assistant_tools_enabled: false,
          assistant_max_tool_calls: 24
        });
      });
    });

    it('saves the console switch, off by default and disabled without tools', async () => {
      apiRequestMock.mockResolvedValue({ code: 200, status: 'success', data: {} });
      render(LabAutomationSettings, { props: { data: baseData } });
      const consoleToggle = screen.getByLabelText('Let the assistant read node consoles') as HTMLInputElement;
      expect(consoleToggle.checked).toBe(false);
      expect(consoleToggle.disabled).toBe(false);
      expect(screen.getByText(/enables console configuration in Review and Autonomous modes/)).toBeTruthy();
      expect(consoleToggle.getAttribute('aria-describedby')).toBe('assistant-console-help');

      await fireEvent.click(consoleToggle);
      await fireEvent.click(screen.getByTestId('lab-automation-save'));
      await waitFor(() => {
        expect(apiRequestMock.mock.calls[0][1].body).toMatchObject({ assistant_console_enabled: true });
      });

      await fireEvent.click(screen.getByTestId('assistant-tools-enabled'));
      expect(consoleToggle.disabled).toBe(true);
    });

    it('saves the Autonomous switch, roles (admin by default) and caps', async () => {
      apiRequestMock.mockResolvedValue({ code: 200, status: 'success', data: {} });
      render(LabAutomationSettings, { props: { data: baseData } });
      const toggle = screen.getByTestId('assistant-autonomous-enabled') as HTMLInputElement;
      expect(toggle.checked).toBe(false);
      expect((screen.getByTestId('assistant-autonomous-role-admin') as HTMLInputElement).checked).toBe(true);
      expect((screen.getByTestId('assistant-autonomous-role-editor') as HTMLInputElement).checked).toBe(false);
      expect(toggle.getAttribute('aria-describedby')).toBe('assistant-autonomous-help');
      expect(screen.getByText(
        'In Autonomous mode the assistant applies lab changes without asking, within the session limits. ' +
        'Automatic console changes require console access to be on and permission to use HTML5 consoles, ' +
        'both at session start and when the change is made. The assistant types configuration lines and ' +
        'saves up to the Maximum console lines limit. A save counts as one line. If the console profile ' +
        'defines a snapshot, the assistant takes it before the first console change to that node. ' +
        'If the snapshot fails, the change waits for approval and automatic changes stop for the rest of ' +
        'that answer. Removing or wiping nodes, connecting to external networks, creating labs, restoring ' +
        'configurations and replacing task lists still require approval.'
      ).id).toBe('assistant-autonomous-help');
      await fireEvent.click(toggle);
      await fireEvent.click(screen.getByTestId('assistant-autonomous-role-editor'));
      await fireEvent.input(screen.getByTestId('assistant-autonomous-minutes'), { target: { value: '45' } });
      await fireEvent.click(screen.getByTestId('lab-automation-save'));
      await waitFor(() => {
        expect(apiRequestMock.mock.calls[0][1].body).toMatchObject({
          assistant_autonomous_enabled: true,
          assistant_autonomous_roles: ['admin', 'editor'],
          assistant_autonomous_max_minutes: 45,
          assistant_autonomous_max_plans: 20,
          assistant_autonomous_max_config_lines: 200
        });
      });
    });

    it('refuses caps outside the hard limits', async () => {
      render(LabAutomationSettings, { props: { data: baseData } });
      await fireEvent.click(screen.getByTestId('assistant-autonomous-enabled'));
      await fireEvent.input(screen.getByTestId('assistant-autonomous-minutes'), { target: { value: '61' } });
      expect(screen.getByTestId('assistant-autonomous-error')).toBeTruthy();
      expect((screen.getByTestId('lab-automation-save') as HTMLButtonElement).disabled).toBe(true);
    });

    it('shows the stored console switch', () => {
      render(LabAutomationSettings, {
        props: { data: { ...baseData, assistant_tools_enabled: true, assistant_console_enabled: true } }
      });
      expect((screen.getByTestId('assistant-console-enabled') as HTMLInputElement).checked).toBe(true);
    });

    it('shows, changes and saves the roles that may use review mode', async () => {
      apiRequestMock.mockResolvedValue({ code: 200, status: 'success', data: {} });
      render(LabAutomationSettings, {
        props: { data: { ...baseData, assistant_review_roles: ['admin', 'editor'] } }
      });
      expect(screen.getByText('Review mode roles')).toBeTruthy();
      expect(
        screen.getByText('Roles that may let the assistant request changes for approval.')
      ).toBeTruthy();
      expect((screen.getByTestId('assistant-review-role-admin') as HTMLInputElement).checked).toBe(true);
      expect((screen.getByTestId('assistant-review-role-editor') as HTMLInputElement).checked).toBe(true);
      expect((screen.getByTestId('assistant-review-role-user') as HTMLInputElement).checked).toBe(false);

      await fireEvent.click(screen.getByTestId('assistant-review-role-editor'));
      await fireEvent.click(screen.getByTestId('assistant-review-role-user'));
      await fireEvent.click(screen.getByTestId('lab-automation-save'));
      await waitFor(() => {
        expect(apiRequestMock.mock.calls[0][1].body).toMatchObject({ assistant_review_roles: ['admin', 'user'] });
      });
      // The MCP roles are a separate list and are not touched.
      expect(apiRequestMock.mock.calls[0][1].body.mcp_allowed_roles).toEqual(['admin', 'editor', 'user']);
    });

    it('offers every role to review mode when the server reports no list', async () => {
      apiRequestMock.mockResolvedValue({ code: 200, status: 'success', data: {} });
      render(LabAutomationSettings, { props: { data: baseData } });
      for (const role of ['admin', 'editor', 'user']) {
        expect((screen.getByTestId(`assistant-review-role-${role}`) as HTMLInputElement).checked).toBe(true);
      }
      await fireEvent.click(screen.getByTestId('lab-automation-save'));
      await waitFor(() => {
        expect(apiRequestMock.mock.calls[0][1].body).toMatchObject({ assistant_review_roles: ['admin', 'editor', 'user'] });
      });
    });

    it.each(['0', '101', '2.5', ''])('refuses to save %j tool calls', async (value) => {
      render(LabAutomationSettings, { props: { data: baseData } });
      const input = screen.getByTestId('assistant-max-tool-calls');
      await fireEvent.input(input, { target: { value } });

      expect(screen.getByTestId('assistant-max-tool-calls-error').textContent).toContain('1 to 100');
      expect(input.getAttribute('aria-invalid')).toBe('true');
      const save = screen.getByTestId('lab-automation-save') as HTMLButtonElement;
      expect(save.disabled).toBe(true);
      await fireEvent.submit(save.closest('form') as HTMLFormElement);
      expect(apiRequestMock).not.toHaveBeenCalled();
    });

    it.each(['1', '100'])('accepts %s tool calls', async (value) => {
      render(LabAutomationSettings, { props: { data: baseData } });
      await fireEvent.input(screen.getByTestId('assistant-max-tool-calls'), { target: { value } });
      expect(screen.queryByTestId('assistant-max-tool-calls-error')).toBeNull();
      expect((screen.getByTestId('lab-automation-save') as HTMLButtonElement).disabled).toBe(false);
    });

    it.each([
      [true, 'supported'],
      [false, 'not supported'],
      [null, 'unknown'],
      [undefined, 'unknown']
    ])('shows tool calling as %s after a connection test', async (supports, word) => {
      apiRequestMock.mockResolvedValue({
        code: 200,
        status: 'success',
        data: supports === undefined ? okResult : { ...okResult, supports_tools: supports }
      });
      render(LabAutomationSettings, { props: { data: baseData } });
      await fireEvent.click(screen.getByTestId('assistant-test-btn'));

      const line = await screen.findByTestId('assistant-tool-support');
      expect(line.textContent?.trim()).toBe(`Tool calling: ${word}`);
      if (supports === false) {
        expect(screen.getByTestId('assistant-tool-support-help').textContent).toContain(
          'This model will answer from lab data only.'
        );
      } else {
        expect(screen.queryByTestId('assistant-tool-support-help')).toBeNull();
      }
    });
  });
});
