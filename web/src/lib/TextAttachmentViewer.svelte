<script lang="ts">
  /* A text attachment's stored bytes, read-only, in the shared Dialog
   * — a viewer instead of the M2 download. Fetched same-origin through
   * api.attachments.text (the owner gate is the server's) and rendered as
   * TEXT in a <pre>, never as HTML, whatever the file claims to be; the
   * download link lives in here, in the header. `filename` and `size` are
   * null for an id-only stub (a new chat's first send before its refetch,
   * or a carried stub), whose kind is unknown — the fetch refuses an image
   * and that lands as the error state, download still offered. */
  import { onMount } from "svelte";
  import { api, ApiError, attachmentUrl } from "./api";
  import { formatSize } from "./attachments";
  import Dialog from "./Dialog.svelte";
  import Icon from "./Icon.svelte";

  let {
    id,
    filename = null,
    size = null,
    onclose,
  }: {
    id: string;
    filename?: string | null;
    size?: number | null;
    onclose: () => void;
  } = $props();

  let text = $state<string | null>(null);
  let error = $state<string | null>(null);

  function describe(cause: unknown): string {
    if (cause instanceof ApiError) {
      if (cause.status === 404) return "This attachment is no longer available.";
      if (cause.status === 415 && typeof cause.detail === "string") return cause.detail;
      return `Could not load this attachment (HTTP ${cause.status}).`;
    }
    return "Could not load this attachment: network error.";
  }

  /* A close before the fetch lands must not write into an unmounted view. */
  onMount(() => {
    let gone = false;
    api.attachments
      .text(id)
      .then((value) => {
        if (!gone) text = value;
      })
      .catch((cause: unknown) => {
        if (!gone) error = describe(cause);
      });
    return () => {
      gone = true;
    };
  });
</script>

<Dialog name="attachment" title={filename ?? "Attachment"} {onclose}>
  {#snippet actions()}
    <!-- The route serves text with Content-Disposition: attachment, so a
         navigation to the same URL the viewer fetched is the download. -->
    <a class="download" href={attachmentUrl(id)} download={filename ?? undefined}>
      <Icon name="download" />
      <span>Download</span>
    </a>
  {/snippet}
  {#if size !== null}
    <p class="meta">{formatSize(size)}</p>
  {/if}
  {#if error !== null}
    <p class="state error" role="alert">{error}</p>
  {:else if text === null}
    <p class="state" role="status">Loading…</p>
  {:else}
    <pre class="text">{text}</pre>
  {/if}
</Dialog>

<style>
  .download {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    flex-shrink: 0;
    color: var(--accent-text);
    font-size: 0.85rem;
    text-decoration: none;
    padding: 0.2rem 0.5rem;
    border: 1px solid var(--border);
    border-radius: 6px;
  }

  .download:hover {
    background: var(--bg-hover);
  }

  .meta {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .state {
    margin: 0;
    font-size: 0.9rem;
    color: var(--fg-dim);
  }

  .state.error {
    color: var(--danger);
  }

  /* The bytes as stored: a text node, so markup in the file stays literal. */
  .text {
    flex: 1;
    min-height: 0;
    margin: 0;
    overflow: auto;
    padding: 0.6rem 0.7rem;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg);
    font-size: 0.85rem;
    line-height: 1.5;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
</style>
