<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  // #731 — a template's optional setup/wiring guidance, shown in the
  // library and before node creation. Plain text: line breaks are
  // preserved and nothing renders when the template declares no notes.
  export let notes: string | null | undefined = undefined;
  $: text = (notes ?? '').trim();
</script>

{#if text}
  <div class="rounded-xl border border-slate-800 bg-slate-950/60 p-3" data-testid="template-setup-notes">
    <div class="text-[10px] uppercase tracking-[0.06em] text-slate-500">Setup notes</div>
    <div class="mt-1.5 max-h-56 overflow-y-auto whitespace-pre-line pr-1 text-xs leading-relaxed text-slate-300">{text}</div>
  </div>
{/if}
