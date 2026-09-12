<script lang="ts">
  import Markdown from "./Markdown.svelte";

  let {
    text,
    live = false,
    startedAt = null,
  }: {
    text: string;
    /* True while reasoning tokens are still arriving: shimmer + elapsed timer. */
    live?: boolean;
    startedAt?: number | null;
  } = $props();

  /* Collapsed by default — always, including on reload; expansion is
   * per-mount, never persisted. Expandable mid-stream. */
  let expanded = $state(false);

  let now = $state(Date.now());
  $effect(() => {
    if (!live) return;
    const timer = setInterval(() => (now = Date.now()), 1000);
    return () => clearInterval(timer);
  });
  const elapsed = $derived(
    live && startedAt !== null ? Math.max(0, Math.floor((now - startedAt) / 1000)) : null,
  );
</script>

<div class="reasoning">
  <button
    class="head"
    class:live
    aria-expanded={expanded}
    onclick={() => (expanded = !expanded)}
  >
    <span class="arrow">{expanded ? "▾" : "▸"}</span>
    <span class="label" class:shimmer={live}>Reasoning</span>
    {#if elapsed !== null}
      <span class="timer">{elapsed}s</span>
    {/if}
  </button>
  {#if expanded}
    <div class="body">
      <!-- live: patched in place (morph), so a code block's node — and the
           horizontal scroll bound to it — survives each chunk, as in the reply. -->
      <Markdown source={text} {live} />
    </div>
  {/if}
</div>

<style>
  .reasoning {
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg-elev);
    margin-bottom: 0.6rem;
  }

  .head {
    display: flex;
    align-items: baseline;
    gap: 0.4rem;
    width: 100%;
    background: none;
    border: 0;
    color: var(--fg-dim);
    font: inherit;
    font-size: 0.85rem;
    padding: 0.4rem 0.6rem;
    cursor: pointer;
    text-align: left;
  }

  .arrow {
    font-size: 0.75rem;
  }

  .shimmer {
    background: linear-gradient(
      90deg,
      var(--fg-dim) 20%,
      var(--accent) 50%,
      var(--fg-dim) 80%
    );
    background-size: 200% 100%;
    -webkit-background-clip: text;
    background-clip: text;
    color: transparent;
    animation: shimmer 1.6s linear infinite;
  }

  @keyframes shimmer {
    from {
      background-position: 200% 0;
    }

    to {
      background-position: 0% 0;
    }
  }

  .timer {
    font-variant-numeric: tabular-nums;
    font-size: 0.8rem;
  }

  .body {
    border-top: 1px solid var(--border);
    padding: 0.5rem 0.6rem;
    font-size: 0.9rem;
    color: var(--fg-dim);
  }
</style>
