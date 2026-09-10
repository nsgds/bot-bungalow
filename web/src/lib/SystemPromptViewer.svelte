<script module lang="ts">
  /* The one label the header button and the dialog title share. */
  export function systemPromptLabel(name: string | null): string {
    return name === null || name === "" ? "System prompt" : `System prompt — ${name}`;
  }
</script>

<script lang="ts">
  /* The conversation's pinned system prompt, read-only, in the shared
   * Dialog — replacing the M3 top-of-transcript strip, whose expansion
   * scrolled the reader to the top of the transcript and lost their place.
   * Plain text in a <pre>, not markdown: what is shown is byte-for-byte
   * what is sent upstream as the system message. */
  import Dialog from "./Dialog.svelte";

  let {
    name,
    body,
    onclose,
  }: {
    name: string | null;
    body: string;
    onclose: () => void;
  } = $props();
</script>

<Dialog name="system-prompt" title={systemPromptLabel(name)} {onclose}>
  <pre class="body">{body}</pre>
</Dialog>

<style>
  .body {
    flex: 1;
    min-height: 0;
    margin: 0;
    overflow-y: auto;
    padding: 0.6rem 0.7rem;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg);
    font: inherit;
    font-size: 0.9rem;
    line-height: 1.5;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
</style>
