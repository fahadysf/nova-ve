<!--
  Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
  SPDX-License-Identifier: Apache-2.0

  Test double for LabAssistant in lab-editor page tests: shows the request the
  page wired through, and can report it taken or close like the real panel.
-->
<script lang="ts">
  import type { AssistantRequest } from '$lib/services/labAssistant';

  export let labId: string | null = null;
  export let request: AssistantRequest | null = null;
  export let onRequestTaken: () => void = () => {};
  export let onClose: () => void = () => {};
</script>

<div data-testid="assistant-stub" data-lab-id={labId ?? ''}>
  <span data-testid="assistant-stub-request">{request ? `${request.attachment.label}|${request.text}` : ''}</span>
  <button type="button" data-testid="assistant-stub-take" on:click={onRequestTaken}>take</button>
  <button type="button" data-testid="assistant-stub-close" on:click={onClose}>close</button>
</div>
