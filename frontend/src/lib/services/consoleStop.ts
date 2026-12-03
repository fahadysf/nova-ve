// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { apiRequest } from '$lib/api';

export type ConsoleRole = 'primary' | 'second';

export async function stopConsoleRun(labId: string, nodeId: number, consoleRole: ConsoleRole): Promise<void> {
  const lab = labId.split('/').filter(Boolean).map(encodeURIComponent).join('/');
  await apiRequest(`/labs/${lab}/nodes/${nodeId}/console/stop?console=${consoleRole}`, {
    method: 'POST',
    suppressToast: true
  });
}
