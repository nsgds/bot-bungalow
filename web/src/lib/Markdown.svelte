<script lang="ts">
  import { renderMarkdown } from "./markdown";

  let { source }: { source: string } = $props();
</script>

<div class="md">{@html renderMarkdown(source)}</div>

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

  .md :global(pre) {
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.7rem 0.8rem;
    overflow-x: auto;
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
