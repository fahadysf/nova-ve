// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * The activity row of a console configuration step (#562): the lines to type belong
 * to the approval card (and are redacted once it ends), so the row shows only how
 * many there are and whether the configuration is saved.
 */

import { fireEvent, render, screen } from '@testing-library/svelte';
import { describe, expect, it } from 'vitest';
import AssistantActivity from '$lib/components/labs/AssistantActivity.svelte';
import type { AssistantStep } from '$lib/services/labAssistant';
import { consoleConfigPlan } from './labAssistantFixtures';

function consoleStep(args: Record<string, unknown>, preview: string | null = null): AssistantStep {
  return {
    id: 's1', tool: 'apply_console_config', label: 'Type 2 configuration lines on R1: awaiting approval', status: 'ok',
    summary: 'Waiting for your approval', plan_id: 'a'.repeat(32), plan_kind: 'console_config',
    detail: { args, result_preview: preview }
  };
}

describe('activity row of a console configuration step', () => {
  it('renders gracefully with only a line count and the save choice', async () => {
    render(AssistantActivity, { props: { steps: [consoleStep({ node_id: 1, line_count: 2, save: true })] } });
    await fireEvent.click(screen.getByRole('button', { name: /Type 2 configuration lines/ }));
    const args = screen.getByTestId('assistant-step-args');
    expect(JSON.parse(args.textContent ?? '')).toEqual({ node_id: 1, line_count: 2, save: true });
  });

  it('never renders a lines array, even when the server still sends one, nor a result that quotes it', async () => {
    render(AssistantActivity, {
      props: {
        steps: [consoleStep({ node_id: 1, lines: ['username admin secret hunter2', 'exit'], save: false }, '+ 1  username admin secret hunter2')]
      }
    });
    await fireEvent.click(screen.getByRole('button', { name: /Type 2 configuration lines/ }));
    const args = screen.getByTestId('assistant-step-args');
    expect(JSON.parse(args.textContent ?? '')).toEqual({ node_id: 1, save: false, line_count: 2 });
    expect(document.body.textContent).not.toContain('hunter2');
    expect(screen.queryByTestId('assistant-step-result')).toBeNull();
  });

  it('keeps the arguments as the server sends them when the lines are already a count in words', async () => {
    render(AssistantActivity, { props: { steps: [consoleStep({ node_id: 1, lines: '3 lines', save: true })] } });
    await fireEvent.click(screen.getByRole('button', { name: /Type 2 configuration lines/ }));
    expect(JSON.parse(screen.getByTestId('assistant-step-args').textContent ?? '')).toEqual({ node_id: 1, lines: '3 lines', save: true });
  });

  it('leaves the arguments of other steps as they are', async () => {
    const step: AssistantStep = {
      id: 's2', tool: 'get_node', label: 'Read node R1', status: 'ok', summary: null,
      detail: { args: { node_id: 1, lines: ['kept'] }, result_preview: 'R1 is stopped' }
    };
    render(AssistantActivity, { props: { steps: [step] } });
    await fireEvent.click(screen.getByRole('button', { name: /Read node R1/ }));
    expect(JSON.parse(screen.getByTestId('assistant-step-args').textContent ?? '')).toEqual({ node_id: 1, lines: ['kept'] });
    expect(screen.getByTestId('assistant-step-result')).toHaveTextContent('R1 is stopped');
  });

  it('tells the approval card of a console request that its turn is still running', async () => {
    const plan = consoleConfigPlan();
    const step = { ...consoleStep({ node_id: 1, line_count: 3, save: true }), plan_id: plan.id };
    const { rerender } = render(AssistantActivity, { props: { steps: [step], plans: { [plan.id]: plan }, turnRunning: true } });
    expect((screen.getByTestId('approval-approve') as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByTestId('approval-wait-turn')).toBeTruthy();
    await rerender({ steps: [step], plans: { [plan.id]: plan }, turnRunning: false });
    expect((screen.getByTestId('approval-approve') as HTMLButtonElement).disabled).toBe(false);
  });
});
