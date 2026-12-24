<script lang="ts">
  import Markdown from "./Markdown.svelte";

  let {
    text,
    live = false,
    startedAt = null,
    open: openProp = undefined,
    ontoggle = undefined,
    plain = false,
  }: {
    text: string;
    /* True while reasoning tokens are still arriving: shimmer + elapsed timer. */
    live?: boolean;
    startedAt?: number | null;
    /* Collapsed by default — always, including on reload; never persisted.
     * Controlled when the parent passes `open` + `ontoggle`, so it can carry
     * the state across the landing swap (the live reply is replaced by the
     * persisted row, which would otherwise mount a fresh, collapsed strip
     * under the reader's eyes); uncontrolled otherwise. Expandable
     * mid-stream. */
    open?: boolean;
    ontoggle?: (open: boolean) => void;
    /* The chat's "Show plain text": the text as written, unformatted. */
    plain?: boolean;
  } = $props();

  /* Controlled iff `ontoggle` is given; `open` alone is only the initial
   * value of the local state, so a strip stays toggleable either way. */
  let local = $state(openProp ?? false);
  const open = $derived(ontoggle !== undefined ? (openProp ?? false) : local);

  function toggle() {
    const next = !open;
    if (ontoggle !== undefined) ontoggle(next);
    else local = next;
  }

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
    aria-expanded={open}
    onclick={toggle}
  >
    <span class="arrow">{open ? "▾" : "▸"}</span>
    <span class="label" class:shimmer={live}>Reasoning</span>
    {#if elapsed !== null}
      <span class="timer">{elapsed}s</span>
    {/if}
  </button>
  {#if open}
    <div class="body">
      <!-- live: patched in place (morph), so a code block's node — and the
           horizontal scroll bound to it — survives each chunk, as in the reply. -->
      {#if plain}<div class="plain-view">{text}</div>{:else}<Markdown source={text} {live} />{/if}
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

  .plain-view {
    white-space: pre-wrap;
    overflow-wrap: break-word;
  }

  .body {
    border-top: 1px solid var(--border);
    padding: 0.5rem 0.6rem;
    font-size: 0.9rem;
    color: var(--fg-dim);
  }
</style>
