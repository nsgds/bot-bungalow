<script lang="ts">
  /* The shared modal shell: a native <dialog> opened with showModal(),
   * so the top layer, ::backdrop, Escape, focus trapping and background
   * inertness come from the platform — there is no framework here to
   * provide a trap. For short read-only viewers only: no URL (Back closes
   * the page, accepted for an ephemeral viewer), a full-screen sheet at the
   * 760 px drawer breakpoint. The parent mounts it to open and unmounts it
   * on `onclose`. `name` becomes a class on the element and prefixes the
   * title's id ("dialog.summary", "#summary-title"), so each viewer stays
   * addressable. `actions` renders in the header before Close. */
  import type { Snippet } from "svelte";
  import Icon from "./Icon.svelte";

  let {
    name,
    title,
    onclose,
    children,
    actions,
  }: {
    name: string;
    title: string;
    onclose: () => void;
    children: Snippet;
    actions?: Snippet;
  } = $props();

  let dialog = $state<HTMLDialogElement | undefined>(undefined);

  /* showModal is the platform path; a DOM without it (jsdom) gets the
   * `open` attribute so the content still renders. */
  $effect(() => {
    const el = dialog;
    if (el === undefined || el.open) return;
    if (typeof el.showModal === "function") el.showModal();
    else el.setAttribute("open", "");
  });

  function close(): void {
    const el = dialog;
    if (el === undefined) return;
    if (typeof el.close === "function") {
      el.close();
    } else {
      el.removeAttribute("open");
      onclose();
    }
  }

  /* A click on the dialog element itself (not its content) is the backdrop. */
  function onBackdrop(event: MouseEvent): void {
    if (event.target === dialog) close();
  }
</script>

<!-- `cancel` is Escape; closing here as well as by default is harmless and
     covers a DOM that fires cancel without a default action. -->
<dialog
  class="dialog {name}"
  bind:this={dialog}
  aria-labelledby="{name}-title"
  onclose={() => onclose()}
  oncancel={close}
  onclick={onBackdrop}
>
  <div class="sheet">
    <header>
      <h2 id="{name}-title">{title}</h2>
      <div class="tools">
        {#if actions !== undefined}
          {@render actions()}
        {/if}
        <button type="button" class="close" aria-label="Close" onclick={close}>
          <Icon name="close" />
        </button>
      </div>
    </header>
    {@render children()}
  </div>
</dialog>

<style>
  .dialog {
    width: min(40rem, calc(100vw - 2rem));
    max-height: calc(100dvh - 2rem);
    padding: 0;
    border: 1px solid var(--border);
    border-radius: 12px;
    background: var(--bg-elev);
    color: var(--fg);
    box-shadow: 0 8px 32px rgb(0 0 0 / 25%);
  }

  .dialog::backdrop {
    background: rgb(0 0 0 / 40%);
  }

  /* A column whose scrolling child (the viewer's body) gets flex: 1 and
   * min-height: 0 in its own component's styles. */
  .sheet {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
    padding: 0.9rem 1rem 1rem;
    max-height: inherit;
    box-sizing: border-box;
  }

  /* The actions and Close wrap under the title as one group (M8.13): at
   * 320 px and the largest text size, "Download PDF" and Close left the
   * title "p2…", and wrapping them singly stranded Close on its own row. */
  header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.6rem;
    min-width: 0;
  }

  h2 {
    flex: 1 1 12ch;
    min-width: 0;
    margin: 0;
    font-size: 1rem;
    font-weight: 600;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .tools {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    margin-left: auto;
    flex-shrink: 0;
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

  /* The drawer breakpoint: a full-screen sheet on phones. */
  @media (max-width: 760px) {
    .dialog {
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
