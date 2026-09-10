<script lang="ts">
  /* The shared NON-modal panel: a native <dialog> opened with show(),
   * not showModal() — no backdrop, no focus trap, no background inertness,
   * so the page stays usable behind a run that takes minutes (the wizard,
   * the context probe). Centred and fixed on screen on desktop; a
   * full-screen sheet at the 760 px drawer breakpoint, like Dialog. Escape
   * and the Close button HIDE the panel — the parent keeps the run going
   * and shows the state on the row (a hidden run never re-opens on its own).
   * Focus moves into the panel on open (a user-initiated opening) and the
   * parent returns it to the opener on `onclose`. One panel is shown at a
   * time; the parent decides which. `name` becomes a class and prefixes the
   * title's id, like Dialog's. */
  import type { Snippet } from "svelte";
  import Icon from "./Icon.svelte";

  let {
    name,
    title,
    onclose,
    children,
  }: {
    name: string;
    title: string;
    onclose: () => void;
    children: Snippet;
  } = $props();

  let dialog = $state<HTMLDialogElement | undefined>(undefined);
  let closeButton = $state<HTMLButtonElement | undefined>(undefined);

  /* show() is the platform path; a DOM without it (jsdom) gets the `open`
   * attribute so the content still renders. */
  $effect(() => {
    const el = dialog;
    if (el === undefined || el.open) return;
    if (typeof el.show === "function") el.show();
    else el.setAttribute("open", "");
  });

  /* Focus lands on Hide when the panel opens AND when its content is
   * swapped for another model's under the same open element (the title
   * changes; the parent did not remount the shell). */
  $effect(() => {
    void title;
    closeButton?.focus({ preventScroll: true });
  });

  function close(): void {
    onclose();
  }

  /* Escape reaches a non-modal dialog as a keydown, not a cancel event. */
  function onKey(event: KeyboardEvent): void {
    if (event.key === "Escape") {
      event.stopPropagation();
      close();
    }
  }
</script>

<dialog
  class="panel {name}"
  bind:this={dialog}
  aria-labelledby="{name}-title"
  onkeydown={onKey}
  oncancel={(event) => {
    event.preventDefault();
    close();
  }}
>
  <div class="sheet">
    <header>
      <h2 id="{name}-title">{title}</h2>
      <button
        type="button"
        class="close"
        aria-label="Hide"
        title="Hide (a run keeps going)"
        bind:this={closeButton}
        onclick={close}
      >
        <Icon name="close" />
      </button>
    </header>
    <div class="body">
      {@render children()}
    </div>
  </div>
</dialog>

<style>
  /* A non-modal dialog is not in the top layer: position it ourselves,
   * above the page, centred, fixed against scrolling. */
  .panel {
    position: fixed;
    inset: 0;
    margin: auto;
    z-index: 40;
    width: min(44rem, calc(100vw - 2rem));
    max-height: calc(100dvh - 2rem);
    padding: 0;
    border: 1px solid var(--border);
    border-radius: 12px;
    background: var(--bg-elev);
    color: var(--fg);
    box-shadow: 0 8px 32px rgb(0 0 0 / 25%);
  }

  .sheet {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
    padding: 0.9rem 1rem 1rem;
    max-height: inherit;
    box-sizing: border-box;
  }

  header {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    min-width: 0;
  }

  h2 {
    flex: 1;
    min-width: 0;
    margin: 0;
    font-size: 1rem;
    font-weight: 600;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .close {
    display: inline-flex;
    align-items: center;
    background: none;
    border: 0;
    color: var(--fg-dim);
    font: inherit;
    font-size: 1.1rem;
    line-height: 1;
    padding: 0.25rem 0.35rem;
    border-radius: 6px;
    cursor: pointer;
  }

  .close:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }

  /* The scrolling part: the report's tables can be long. */
  .body {
    flex: 1;
    min-height: 0;
    overflow: auto;
  }

  /* The drawer breakpoint: a full-screen sheet on phones. */
  @media (max-width: 760px) {
    .panel {
      width: 100vw;
      max-width: 100vw;
      height: 100dvh;
      max-height: 100dvh;
      margin: 0;
      border: 0;
      border-radius: 0;
    }

    .sheet {
      height: 100%;
    }
  }
</style>
