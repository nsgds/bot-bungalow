<script lang="ts">
  import { attachCodeCopyButtons } from "./copy";
  import { plainHtml, renderMarkdown, renderUserMarkdown } from "./markdown";
  import type { MentionChat } from "./mentions";
  import { ensureMath } from "./math";
  import { mathEngine } from "./mathEngine.svelte";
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
  /* `user` (M15): text the signed-in user typed, through renderUserMarkdown
   * (raw HTML as text, single newlines kept, no math; with `mentions`, the
   * mention links from `chats`). Static only. Plain props, so an unchanged
   * value re-renders nothing. */
  let {
    source,
    live = false,
    user = false,
    chats = null,
    mentions = false,
  }: {
    source: string;
    live?: boolean;
    user?: boolean;
    chats?: readonly MentionChat[] | null;
    mentions?: boolean;
  } = $props();

  const LIVE_RENDER_MAX_CHARS = 16_000;
  /* A live render slower than this marks the tail: it is shown as text
   * from then on until it closes (the length cap alone does not bound
   * marked's quadratic shapes — M8.12 review). */
  const LIVE_RENDER_BUDGET_MS = 80;
  let slowTailFrom: number | null = null;

  let el = $state<HTMLElement | undefined>(undefined);

  /* The first source with a math opener (a dollar counts) starts the lazy
   * chunk; the render reads the engine reactively, so nothing waits. */
  $effect(() => {
    if (!user) ensureMath(source);
  });

  $effect(() => {
    const target = el;
    if (!target) return;
    if (live) {
      /* M8.12: the tail is re-parsed on every delta, so one block that
       * never closes costs O(n²) — 30 KB of open math froze the tab for
       * eleven seconds. Past the cap the tail shows as text until it
       * closes and renders once, in a static segment. */
      if (slowTailFrom !== null && source.length < slowTailFrom) slowTailFrom = null;
      if (source.length > LIVE_RENDER_MAX_CHARS || slowTailFrom !== null) {
        morph(target, plainHtml(source));
        return;
      }
      const started = performance.now();
      const html = renderMarkdown(source);
      if (performance.now() - started > LIVE_RENDER_BUDGET_MS) slowTailFrom = source.length;
      morph(target, html);
      return;
    }
    /* Static path: by the time a user effect runs, {@html} has replaced the
     * children for this `source` (render effects flush first), so the <pre>s
     * found here are the fresh ones. Reading `source` — and the math engine,
     * whose landing re-renders the same source — is what re-runs this. */
    void source;
    void mathEngine.render;
    attachCodeCopyButtons(target);
  });
</script>

{#if live}
  <div class="md" bind:this={el}></div>
{:else}
  <div class="md" bind:this={el}>{@html user ? renderUserMarkdown(source, chats, mentions) : renderMarkdown(source)}</div>
{/if}

<style>
  /* overflow-x (M8.12): a wide inline formula — raw MathML or a long
   * $…$ — scrolls inside the message like a display block or a code
   * block does, instead of widening the transcript. */
  .md {
    line-height: 1.55;
    overflow-wrap: break-word;
    min-width: 0;
    overflow-x: auto;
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

  .md :global(pre.plain-text) {
    white-space: pre-wrap;
    background: none;
    border: 0;
    padding: 0;
    font: inherit;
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
