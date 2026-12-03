// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/** "Summarize with the assistant" on a recording (#564): it names the recording, and only when the page offers it. */

import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import RecordingsPanel from '$lib/components/canvas/RecordingsPanel.svelte';

const apiGetData = vi.fn();

vi.mock('$lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/api')>();
  return { ...actual, apiGetData: (...args: unknown[]) => apiGetData(...args) };
});

vi.mock('$lib/components/canvas/RecordingPlayback.svelte', async () => {
  const stub = await import('./RecordingPlaybackStub.svelte');
  return { default: stub.default };
});

const entry = (overrides: Record<string, unknown> = {}) => ({
  id: '3--r1-20261122T120000Z-aaaa1111-1.cast',
  node_id: 3,
  node_name: 'R1',
  console: 'primary',
  filename: 'r1-20261122T120000Z-aaaa1111-1.cast',
  title: 'Lab / R1',
  started_at: '2026-11-22T12:00:00Z',
  stopped_at: '2026-11-22T12:05:00Z',
  duration: 300,
  cast_size: 2048,
  log_size: 1024,
  in_progress: false,
  ...overrides
});

beforeEach(() => {
  vi.resetAllMocks();
});

async function select(props: Record<string, unknown>) {
  render(RecordingsPanel, { props: { labId: '/lab.json', labName: 'Lab', onClose: () => {}, ...props } });
  await waitFor(() => expect(apiGetData).toHaveBeenCalled());
  await fireEvent.click(await screen.findByTestId('recording-entry'));
}

describe('Summarize with the assistant', () => {
  it('hands the recording id and title to the page', async () => {
    apiGetData.mockResolvedValue([entry()]);
    const onSummarize = vi.fn();
    await select({ onSummarize });
    await fireEvent.click(await screen.findByTestId('summarize-recording'));
    expect(onSummarize).toHaveBeenCalledWith({ id: '3--r1-20261122T120000Z-aaaa1111-1.cast', title: 'Lab / R1' });
  });

  it('is disabled with a visible reason when the assistant cannot read recordings', async () => {
    apiGetData.mockResolvedValue([entry()]);
    const onSummarize = vi.fn();
    await select({ onSummarize, summarizeBlockedReason: 'The assistant\u2019s tools are off, so it cannot read a recording.' });
    const button = (await screen.findByTestId('summarize-recording')) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    expect(screen.getByTestId('summarize-recording-reason').textContent).toContain('tools are off');
    await fireEvent.click(button);
    expect(onSummarize).not.toHaveBeenCalled();
  });

  it('is absent when the assistant is not offered', async () => {
    apiGetData.mockResolvedValue([entry()]);
    await select({});
    await screen.findByTestId('download-cast');
    expect(screen.queryByTestId('summarize-recording')).toBeNull();
  });

  it('is disabled for a recording with no text', async () => {
    apiGetData.mockResolvedValue([entry({ log_size: 0 })]);
    await select({ onSummarize: vi.fn() });
    expect(((await screen.findByTestId('summarize-recording')) as HTMLButtonElement).disabled).toBe(true);
  });
});
