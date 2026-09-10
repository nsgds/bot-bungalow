<script lang="ts">
  /* The compaction summary viewer: the exact text the model is now
   * sent in place of the messages above the seam, read-only, in the shared
   * Dialog shell (native <dialog> + showModal(); the parent mounts it to
   * open and unmounts it on `onclose`). */
  import Dialog from "./Dialog.svelte";
  import { localTimeLabel } from "./time";

  let {
    summary,
    onclose,
  }: {
    summary: { text: string; created_at: string };
    onclose: () => void;
  } = $props();
</script>

<Dialog name="summary" title="Summary" {onclose}>
  <p class="meta">Compacted {localTimeLabel(summary.created_at)}</p>
  <div class="text">{summary.text}</div>
  <p class="caveat">Compaction spent a generation; images above the seam are no longer sent.</p>
</Dialog>

<style>
  .meta {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  /* Plain prose as stored: no markdown, byte-for-byte what is sent. */
  .text {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    font-size: 0.95rem;
    line-height: 1.5;
    padding: 0.6rem 0.7rem;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg);
  }

  .caveat {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }
</style>
