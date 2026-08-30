<script lang="ts">
  /* The open-code-fence streaming tail: ONE long-lived <pre><code> that
   * deltas are appended into as text nodes — the element is never replaced,
   * so a user's horizontal scroll (and any selection inside) survives every
   * chunk. blocks.ts's openFenceTail guarantees the code prop grows by
   * appending while the fence stays open; a non-append change (pathological
   * relex) falls back to one full reset. Plain text into textContent/
   * createTextNode — nothing here is parsed as HTML. */

  let { code, lang = "" }: { code: string; lang?: string } = $props();

  let el = $state<HTMLElement | undefined>(undefined);
  let rendered = "";

  $effect(() => {
    const target = el;
    const next = code;
    if (!target) return;
    if (next.startsWith(rendered)) {
      if (next.length > rendered.length) {
        target.appendChild(document.createTextNode(next.slice(rendered.length)));
      }
    } else {
      target.textContent = next;
    }
    rendered = next;
  });
</script>

<pre><code class={lang === "" ? undefined : `language-${lang}`} bind:this={el}></code></pre>

<style>
  /* Mirrors Markdown.svelte's pre/code styling so the fence does not jump
   * when the final re-render on done takes over. */
  pre {
    margin: 0;
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.7rem 0.8rem;
    overflow-x: auto;
    line-height: 1.55;
  }

  code {
    font-size: 0.9em;
  }
</style>
