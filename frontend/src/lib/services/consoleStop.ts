// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { apiRequest } from '$lib/api';

export type ConsoleRole = 'primary' | 'second';

export async function stopConsoleRun(
  labId: string, nodeId: number, consoleRole: ConsoleRole, leaseId: string
): Promise<void> {
  const lab = labId.split('/').filter(Boolean).map(encodeURIComponent).join('/');
  const query = new URLSearchParams({ console: consoleRole, lease_id: leaseId });
  await apiRequest(`/labs/${lab}/nodes/${nodeId}/console/stop?${query}`, {
    method: 'POST',
    suppressToast: true
  });
}
