<script lang="ts">
  /* A PDF attachment's pages, one at a time, in the shared Dialog (M8.6):
   * the current page fit to the dialog, previous/next arrows with a
   * "Page n of N" readout (the arrow keys too; the ends disable), opening
   * at `start`. The page itself is a link to its image in a new tab — the
   * thumbnail click of a plain image attachment — so zoom and save are the
   * browser's. "Download PDF" in the header serves the original bytes
   * (Content-Disposition: attachment). No pre-fetch of neighbours: the
   * attachment route is `no-store` (shared browsers), so a warm-up would
   * only download each page twice. This is what the model was sent, page by
   * page — not the browser's rendering of the PDF. For a project PDF the
   * pages are the pictures the server made for the chat and Download PDF
   * the original version, and its version line tops the body. A tool's
   * pages may be only some of the PDF: the readout then gives each page's
   * real number, the arrows walk the pages held, and one line says which
   * pages were shown. */
  import { attachmentUrl, type Attachment } from "./api";
  import { baseName, isCompletePageSet, pageNumbers, pageSetLabel } from "./attachments";
  import Dialog from "./Dialog.svelte";
  import Icon from "./Icon.svelte";
  import type { Route } from "./router";
  import VersionLine from "./VersionLine.svelte";

  let {
    document: doc,
    pages,
    start = 1,
    onclose,
    onnavigate = undefined,
  }: {
    document: Attachment;
    pages: Attachment[];
    /* The real page number to open at. */
    start?: number;
    onclose: () => void;
    onnavigate?: ((route: Route) => void) | undefined;
  } = $props();

  const numbers = $derived(pageNumbers(pages));
  const complete = $derived(isCompletePageSet({ document: doc, pages }));
  const total = $derived(complete ? pages.length : (doc.page_total ?? null));

  /* An index into the pages held: the first at or after `start`, else the
   * last. */
  let index = $state(0);
  $effect.pre(() => {
    const at = numbers.findIndex((n) => n >= start);
    index = at < 0 ? Math.max(0, numbers.length - 1) : at;
  });

  const page = $derived(pages[index] ?? null);
  const readout = $derived(
    total === null
      ? `Page ${numbers[index]}`
      : `Page ${numbers[index]} of ${complete ? total : total.toLocaleString()}`,
  );
  const atFirst = $derived(index <= 0);
  const atLast = $derived(index >= pages.length - 1);

  function go(delta: number): void {
    const next = index + delta;
    if (next < 0 || next >= pages.length) return;
    index = next;
  }

  function onkeydown(event: KeyboardEvent): void {
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      go(-1);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      go(1);
    }
  }

</script>

<svelte:window {onkeydown} />

<Dialog name="pdf" title={doc.filename} {onclose}>
  {#snippet actions()}
    <a class="download" href={attachmentUrl(doc.id)} download={baseName(doc.filename)}>
      <Icon name="download" />
      <span>Download PDF</span>
    </a>
  {/snippet}
  {#if doc.project}
    <VersionLine project={doc.project} label={doc.filename} {onclose} {onnavigate} />
  {/if}
  {#if page === null}
    <p class="state" role="status">This PDF has no pages to show.</p>
  {:else}
    {#if !complete}
      <p class="partial">Shown to the model: {pageSetLabel({ document: doc, pages })}.</p>
    {/if}
    <div class="stage">
      <a
        class="sheet"
        href={attachmentUrl(page.id)}
        target="_blank"
        rel="noopener noreferrer"
        title="Open this page in a new tab"
      >
        <img src={attachmentUrl(page.id)} alt={readout} />
      </a>
    </div>
    <div class="nav">
      <button type="button" class="arrow" aria-label="Previous page" disabled={atFirst} onclick={() => go(-1)}>
        ‹
      </button>
      <span class="readout" aria-live="polite">{readout}</span>
      <button type="button" class="arrow" aria-label="Next page" disabled={atLast} onclick={() => go(1)}>
        ›
      </button>
    </div>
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

  .state,
  .partial {
    margin: 0;
    font-size: 0.9rem;
    color: var(--fg-dim);
  }

  /* The page fills what the dialog leaves after the header and the nav,
   * scrolling only when it is taller than that at full width. */
  .stage {
    flex: 1;
    min-height: 0;
    overflow: auto;
    display: flex;
    justify-content: center;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 8px;
  }

  /* On a wide screen the stage takes a viewport-sized height whatever the
   * page's aspect (M8.13): a landscape page after a portrait one used to
   * shrink the dialog and re-centre it, so the second click at the old
   * "Next" position landed on the backdrop and closed the viewer. */
  @media (min-width: 761px) {
    .stage {
      flex-basis: 78vh;
    }
  }

  .sheet {
    display: block;
    line-height: 0;
    max-width: 100%;
  }

  .sheet img {
    display: block;
    max-width: 100%;
    height: auto;
  }

  .nav {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 0.8rem;
  }

  .arrow {
    min-width: 2.4rem;
    padding: 0.2rem 0.6rem;
    border: 1px solid var(--border);
    border-radius: 6px;
    background: var(--bg-elev);
    color: var(--fg);
    font: inherit;
    font-size: 1.3rem;
    line-height: 1.2;
    cursor: pointer;
  }

  .arrow:hover:not(:disabled) {
    background: var(--bg-hover);
  }

  .arrow:disabled {
    color: var(--fg-dim);
    cursor: default;
    opacity: 0.6;
  }

  .readout {
    font-size: 0.85rem;
    color: var(--fg-dim);
    min-width: 7rem;
    text-align: center;
  }
</style>
