<script lang="ts">
  /* The context meter: a thin bar and a "used / room" figure above the
   * composer, from the first reply on (the parent gates the mount — a reply
   * without a usage count still gets a meter, marked as an estimate).
   * The colour nudges — neutral, amber past 80 %, red when the next turn
   * would not fit (M5.3: red also SAYS so, in the title and the menu, and
   * names Compact as the remedy — or, when only the notes from other chats
   * waiting here would not fit, says that); Compact is offered from the "…" menu at
   * every level and disabled with the reason shown rather than hidden. A
   * non-default rung (M5.3: the server's plan keeps fewer than two
   * exchanges verbatim) asks once more inside the menu before running. The
   * exact figures and their source live in the title AND as the menu's
   * first line, so touch reaches them too. */
  import {
    compactConfirmText,
    meterBand,
    meterFigures,
    redAdvice,
    type MeterCompactPlan,
    meterLabel,
    meterTitle,
    type MeterContext,
  } from "./contextMeter";

  let {
    context,
    draftChars,
    disabledReason,
    plan = null,
    onCompact,
    attachmentTokens = 0,
    mailTokens = 0,
  }: {
    context: MeterContext;
    /* The composer draft's length: charged at ceil(chars/4) like the server. */
    draftChars: number;
    /* Why Compact cannot run right now; null enables the item. */
    disabledReason: string | null;
    /* The server's plan: which rung Compact would run at. */
    plan?: MeterCompactPlan | null;
    onCompact: () => void;
    /* Token estimates of uploads waiting in the composer, charged as added. */
    attachmentTokens?: number;
    /* What the messages from other chats waiting here add to the next message. */
    mailTokens?: number;
  } = $props();

  const figures = $derived(meterFigures(context, draftChars, attachmentTokens, mailTokens));
  const band = $derived(meterBand(figures.used, figures.room));
  const percent = $derived(
    figures.room > 0 ? Math.min(100, Math.max(0, Math.round((100 * figures.used) / figures.room))) : 100,
  );
  const title = $derived(band === "red" ? `${meterTitle(figures)} ${redAdvice(figures)}` : meterTitle(figures));
  const confirmText = $derived(compactConfirmText(plan));

  let menuOpen = $state(false);
  /* The non-default rung's second step: the first click on the item shows
   * the text and turns the item into "Compact anyway". Disarmed whenever
   * the plan changes under an open menu (a refetch), so the question shown
   * is always the one for the rung that would run. */
  let armed = $state(false);
  $effect(() => {
    void plan;
    armed = false;
  });
  let root = $state<HTMLElement | undefined>(undefined);

  /* A light-dismiss menu: a pointer down outside, or Escape, closes it. */
  $effect(() => {
    if (!menuOpen) return;
    const onPointerDown = (event: PointerEvent) => {
      if (root !== undefined && !root.contains(event.target as Node)) menuOpen = false;
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") menuOpen = false;
    };
    armed = false;
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKey);
    };
  });

  function compact(): void {
    if (confirmText !== null && !armed) {
      armed = true;
      return;
    }
    menuOpen = false;
    armed = false;
    onCompact();
  }
</script>

<div class="meter {band}" bind:this={root} {title} role="group" aria-label="Context used">
  <div
    class="bar"
    role="progressbar"
    aria-label="Context used"
    aria-valuemin="0"
    aria-valuemax={Math.max(0, figures.room)}
    aria-valuenow={figures.used}
  >
    <div class="fill" style:width="{percent}%"></div>
  </div>
  <span class="nums">{meterLabel(figures)}</span>
  <div class="menu-wrap">
    <button
      type="button"
      class="more"
      aria-label="Context menu"
      aria-haspopup="menu"
      aria-expanded={menuOpen}
      onclick={() => (menuOpen = !menuOpen)}>…</button
    >
    {#if menuOpen}
      <div class="menu" role="menu">
        <p class="detail">{title}</p>
        {#if armed && confirmText !== null}
          <p class="why confirm">{confirmText}</p>
        {/if}
        <button
          type="button"
          role="menuitem"
          class="item"
          disabled={disabledReason !== null}
          onclick={compact}
        >
          {armed ? "Compact anyway" : "Compact older messages"}
        </button>
        {#if disabledReason !== null}
          <p class="why">{disabledReason}</p>
        {/if}
      </div>
    {/if}
  </div>
</div>

<style>
  .meter {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    margin-bottom: 0.35rem;
    font-size: 0.75rem;
    color: var(--fg-dim);
    --meter-fill: var(--fg-dim);
  }

  /* Amber is a fixed mid-tone rather than a scheme token: it is a bar fill,
   * not text, and a mid-tone survives every light and dark background. */
  .meter.amber {
    --meter-fill: #d08a1e;
  }

  .meter.red {
    --meter-fill: var(--danger);
  }

  .bar {
    flex: 1;
    height: 4px;
    border-radius: 2px;
    background: var(--border);
    overflow: hidden;
  }

  .fill {
    height: 100%;
    background: var(--meter-fill);
    border-radius: 2px;
    transition: width 0.2s ease;
  }

  .nums {
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }

  .meter.red .nums {
    color: var(--danger);
  }

  .menu-wrap {
    position: relative;
  }

  .more {
    background: none;
    border: 1px solid transparent;
    border-radius: 6px;
    color: var(--fg-dim);
    font: inherit;
    font-size: 0.9rem;
    line-height: 1;
    padding: 0.1rem 0.4rem;
    cursor: pointer;
  }

  .more:hover,
  .more[aria-expanded="true"] {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .more:focus-visible {
    outline: none;
    border-color: var(--accent);
  }

  .menu {
    position: absolute;
    right: 0;
    bottom: calc(100% + 0.25rem);
    min-width: 14rem;
    max-width: min(22rem, calc(100vw - 2rem));
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 8px;
    box-shadow: 0 2px 8px rgb(0 0 0 / 18%);
    padding: 0.35rem;
    z-index: 2;
  }

  .detail {
    margin: 0 0 0.35rem;
    padding: 0.25rem 0.5rem;
    font-size: 0.75rem;
    color: var(--fg-dim);
  }

  .item {
    display: block;
    width: 100%;
    text-align: left;
    background: none;
    border: 0;
    border-radius: 6px;
    color: var(--fg);
    font: inherit;
    font-size: 0.85rem;
    padding: 0.4rem 0.5rem;
    cursor: pointer;
  }

  .item:hover:not(:disabled) {
    background: var(--bg-hover);
  }

  .item:disabled {
    color: var(--fg-dim);
    cursor: default;
    opacity: 0.7;
  }

  .why {
    margin: 0;
    padding: 0.1rem 0.5rem 0.25rem;
    font-size: 0.75rem;
    color: var(--fg-dim);
  }
  .why.confirm {
    color: var(--fg);
    max-width: 22rem;
  }
</style>
