<script lang="ts">
  import { attachCodeCopyButtons } from "./copy";
  import { renderMarkdown } from "./markdown";
  import { morph } from "./morph";

  /* `live` (M2, nested-fence fix): the streaming tail's render path. {@html}
   * swaps every node when its expression changes, which kills an in-progress
   * scroll gesture on a <pre> or <table> nested inside a list item or
   * blockquote — the scrollable tails openFenceTail cannot route to
   * StreamCode. Live mode patches the same sanitized HTML into the DOM in
   * place (morph.ts), so those nodes keep their identity across chunks.
   * Both paths share this component's styles — the reason it is a prop and
   * not a second component. live=false is the unchanged {@html} render,
   * plus a copy button appended inside each rendered <pre>; the live
   * tail gets none — it is re-rendered on done as a static block anyway. */
  let { source, live = false }: { source: string; live?: boolean } = $props();

  let el = $state<HTMLElement | undefined>(undefined);

  $effect(() => {
    const target = el;
    if (!target) return;
    if (live) {
      morph(target, renderMarkdown(source));
      return;
    }
    /* Static path: by the time a user effect runs, {@html} has replaced the
     * children for this `source` (render effects flush first), so the <pre>s
     * found here are the fresh ones. Reading `source` is what re-runs this. */
    void source;
    attachCodeCopyButtons(target);
  });
</script>

{#if live}
  <div class="md" bind:this={el}></div>
{:else}
  <div class="md" bind:this={el}>{@html renderMarkdown(source)}</div>
{/if}

<style>
  .md {
    line-height: 1.55;
    overflow-wrap: break-word;
    min-width: 0;
  }

  .md :global(> :first-child) {
    margin-top: 0;
  }

  .md :global(> :last-child) {
    margin-bottom: 0;
  }

  .md :global(h1),
  .md :global(h2),
  .md :global(h3),
  .md :global(h4) {
    font-size: 1.05rem;
    margin: 1rem 0 0.4rem;
  }

  .md :global(h1) {
    font-size: 1.2rem;
  }

  .md :global(h2) {
    font-size: 1.1rem;
  }

  /* The <code> child is the horizontal scroller, not the <pre>: the copy
   * button is positioned against the <pre>, so it stays put while wide code
   * scrolls underneath it (an absolutely positioned child of a scroll
   * container would scroll away with the content). */
  .md :global(pre) {
    position: relative;
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.7rem 0.8rem;
  }

  .md :global(pre > code) {
    display: block;
    overflow-x: auto;
  }

  /* The label is generated content: the button holds no text node, so the
   * <pre>'s textContent and a drag-selection across the block stay code
   * only (the button is inside the <pre>; see copy.ts for why). */
  .md :global(.copy-code) {
    position: absolute;
    top: 0.35rem;
    right: 0.35rem;
    background: var(--bg-elev);
    color: var(--fg-dim);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 0.15rem 0.5rem;
    font: inherit;
    font-size: 0.75rem;
    line-height: 1.3;
    cursor: pointer;
    user-select: none;
  }

  .md :global(.copy-code::after) {
    content: "Copy";
  }

  .md :global(.copy-code[data-state="copied"]::after) {
    content: "Copied";
  }

  .md :global(.copy-code[data-state="unavailable"]::after) {
    content: "Copy unavailable";
  }

  .md :global(.copy-code:hover) {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .md :global(.copy-code[data-state="copied"]) {
    color: var(--accent-text);
    border-color: var(--accent);
  }

  /* Hover devices: the button appears with the block; touch has no hover,
   * so it stays visible there. */
  @media (hover: hover) {
    .md :global(.copy-code) {
      opacity: 0;
      transition: opacity 0.15s ease;
    }

    .md :global(pre:hover > .copy-code),
    .md :global(.copy-code:focus-visible),
    .md :global(.copy-code[data-state]) {
      opacity: 1;
    }
  }

  .md :global(code) {
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 4px;
    padding: 0.05rem 0.3rem;
    font-size: 0.9em;
  }

  .md :global(pre code) {
    background: none;
    border: 0;
    padding: 0;
  }

  .md :global(a) {
    color: var(--accent-text);
  }

  .md :global(blockquote) {
    border-left: 3px solid var(--accent);
    margin: 0.5rem 0;
    padding: 0.1rem 0.9rem;
    color: var(--fg-dim);
  }

  .md :global(table) {
    border-collapse: collapse;
    display: block;
    overflow-x: auto;
  }

  .md :global(th),
  .md :global(td) {
    border: 1px solid var(--border);
    padding: 0.3rem 0.6rem;
  }

  .md :global(img) {
    max-width: 100%;
  }

  .md :global(hr) {
    border: 0;
    border-top: 1px solid var(--border);
  }
</style>
