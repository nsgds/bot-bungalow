<script lang="ts">
  /* A text attachment's stored bytes, read-only, in the shared Dialog
   * — a viewer instead of the M2 download. Fetched same-origin through
   * api.attachments.text (the owner gate is the server's). Shown as TEXT in
   * a <pre>, never as HTML, whatever the file claims to be — except a file
   * named .md/.markdown, which opens rendered through the transcript's
   * Markdown component (the same sanitizer profile a reply gets) with a
   * Rendered/Source switch above the body; Source is the same <pre>. The
   * choice lasts for one open; past MARKDOWN_RENDER_MAX_CHARS the file
   * opens as Source and Rendered is the user's press. The download link lives in the header.
   * `filename` and `size` are null for an id-only stub (a new chat's first
   * send before its refetch, or a carried stub), whose kind is unknown — the
   * fetch refuses an image and that lands as the error state, download
   * still offered; no switch, since the name is unknown. */
  import { onMount } from "svelte";
  import { api, ApiError, attachmentUrl } from "./api";
  import { formatSize, isMarkdownName, MARKDOWN_RENDER_MAX_CHARS } from "./attachments";
  import Dialog from "./Dialog.svelte";
  import Icon from "./Icon.svelte";
  import Markdown from "./Markdown.svelte";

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

  const markdown = $derived(isMarkdownName(filename));
  let chosen = $state<"rendered" | "source" | null>(null);
  const view = $derived(
    chosen ??
      (markdown && (text?.length ?? 0) <= MARKDOWN_RENDER_MAX_CHARS ? "rendered" : "source"),
  );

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
  {#if size !== null || markdown}
    <div class="bar">
      {#if size !== null}
        <p class="meta">{formatSize(size)}</p>
      {/if}
      {#if markdown}
        <div class="view" role="group" aria-label="View as">
          <button
            type="button"
            class="chip"
            aria-pressed={view === "rendered"}
            onclick={() => (chosen = "rendered")}
          >
            Rendered
          </button>
          <button
            type="button"
            class="chip"
            aria-pressed={view === "source"}
            onclick={() => (chosen = "source")}
          >
            Source
          </button>
        </div>
      {/if}
    </div>
  {/if}
  {#if error !== null}
    <p class="state error" role="alert">{error}</p>
  {:else if text === null}
    <p class="state" role="status">Loading…</p>
  {:else if markdown && view === "rendered"}
    <div class="rendered">
      <Markdown source={text} />
    </div>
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

  .bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.6rem;
    min-height: 1.4rem;
  }

  .meta {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .view {
    display: inline-flex;
    gap: 0.35rem;
    margin-left: auto;
  }

  /* Sized for touch on the phone sheet: 24 px tall at the base size. */
  .chip {
    font: inherit;
    font-size: 0.75rem;
    line-height: 1.4;
    padding: 0.25rem 0.7rem;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--bg-elev);
    color: var(--fg-dim);
    cursor: pointer;
  }

  .chip:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .chip[aria-pressed="true"] {
    color: var(--accent-text);
    border-color: var(--accent);
    background: var(--accent-tint);
  }

  .state {
    margin: 0;
    font-size: 0.9rem;
    color: var(--fg-dim);
  }

  .state.error {
    color: var(--danger);
  }

  .text,
  .rendered {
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
    overflow-wrap: anywhere;
  }

  /* The bytes as stored: a text node, so markup in the file stays literal. */
  .text {
    white-space: pre-wrap;
  }
</style>
