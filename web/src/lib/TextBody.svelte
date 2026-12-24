<script lang="ts">
  /* A text file's body, shared by the attachment viewer and the project
   * file viewer: TEXT in a <pre>, never HTML, whatever the file claims to
   * be — except a .md/.markdown name, which opens rendered through the
   * transcript's Markdown component (the reply sanitizer profile) with a
   * Rendered/Source switch; Source is the same <pre>. In the project file
   * viewer a web page or drawing opens as a static Preview (Preview/Source;
   * too large to preview, it opens as Source and says so), and a version
   * with one before it has Changes: the before/after view, its own chunk,
   * loaded on first press. The choice lasts for the component's life; past
   * MARKDOWN_RENDER_MAX_CHARS the text opens as Source and Rendered is the
   * user's press. `text` null = still loading; `error` replaces the body,
   * the switch staying. */
  import { MARKDOWN_RENDER_MAX_CHARS } from "./attachments";
  import Markdown from "./Markdown.svelte";
  import PreviewFrame from "./PreviewFrame.svelte";
  import type { PreviewTarget } from "./preview";

  let {
    text,
    markdown,
    error = null,
    meta = null,
    preview = null,
    changes = null,
  }: {
    text: string | null;
    markdown: boolean;
    error?: string | null;
    /* A short line left of the switch (the attachment's size). */
    meta?: string | null;
    /* A web page or drawing's static preview (the project file viewer). */
    preview?: PreviewTarget | null;
    /* The version shown and the one before it (the project file viewer). */
    changes?: { projectId: string; fileId: string; fromVersionId: string; toVersionId: string } | null;
  } = $props();

  type View = "rendered" | "preview" | "source" | "changes";

  const loadDiff = () => import("./DiffView.svelte");

  const previewable = $derived(preview !== null && preview.fits);
  let chosen = $state<View | null>(null);
  const view = $derived<View>(
    chosen ??
      (previewable
        ? "preview"
        : markdown && (text?.length ?? 0) <= MARKDOWN_RENDER_MAX_CHARS
          ? "rendered"
          : "source"),
  );
  const chips = $derived.by((): Array<{ view: View; label: string }> => {
    const out: Array<{ view: View; label: string }> = [];
    if (markdown) out.push({ view: "rendered", label: "Rendered" });
    if (previewable) out.push({ view: "preview", label: "Preview" });
    if (out.length > 0 || preview !== null) out.push({ view: "source", label: "Source" });
    if (changes !== null) {
      if (out.length === 0) out.push({ view: "source", label: "Text" });
      out.push({ view: "changes", label: "Changes" });
    }
    return out.length > 1 ? out : [];
  });
</script>

{#if meta !== null || chips.length > 0}
  <div class="bar">
    {#if meta !== null}
      <p class="meta">{meta}</p>
    {/if}
    {#if chips.length > 0}
      <div class="view" role="group" aria-label="View as">
        {#each chips as chip (chip.view)}
          <button type="button" class="chip" aria-pressed={view === chip.view} onclick={() => (chosen = chip.view)}>
            {chip.label}
          </button>
        {/each}
      </div>
    {/if}
  </div>
{/if}
{#if preview !== null && !preview.fits && view === "source"}
  <p class="state too-large">This file is too large to preview (over 1 MB); this is its source.</p>
{/if}
{#if view === "changes" && changes !== null}
  {#await loadDiff()}
    <p class="state" role="status">Comparing…</p>
  {:then diff}
    <diff.default
      projectId={changes.projectId}
      fileId={changes.fileId}
      fromVersionId={changes.fromVersionId}
      toVersionId={changes.toVersionId}
    />
  {:catch}
    <p class="state error" role="alert">This part of the app couldn't load. Reload the page.</p>
  {/await}
{:else if error !== null}
  <p class="state error" role="alert">{error}</p>
{:else if view === "preview" && preview !== null}
  <PreviewFrame kind={preview.kind} url={preview.url} name={preview.name} source={text} />
{:else if text === null}
  <p class="state" role="status">Loading…</p>
{:else if markdown && view === "rendered"}
  <div class="rendered">
    <Markdown source={text} />
  </div>
{:else}
  <pre class="text">{text}</pre>
{/if}

<style>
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
    flex-wrap: wrap;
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
