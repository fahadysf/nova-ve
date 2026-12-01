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
});
