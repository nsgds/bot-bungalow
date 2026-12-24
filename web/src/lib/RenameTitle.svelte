<script lang="ts">
  /* Inline rename of the conversation title in the header. Click the
   * title or the pencil → an input; Enter and blur save, Escape cancels, an
   * empty or unchanged title cancels. The save itself (PUT + list update)
   * is the parent's `onsave`; a rejection shows a short error here. */
  import { onDestroy, tick } from "svelte";

  let {
    id,
    title,
    onsave,
    kind = "conversation",
  }: {
    /* What the title is of: an edit is saved to what it was started on,
     * whatever the header shows by then. */
    id: string;
    title: string;
    onsave: (id: string, title: string) => Promise<void>;
    /* What is being renamed, for the controls' names. */
    kind?: "conversation" | "project";
  } = $props();

  let editing = $state(false);
  let draft = $state("");
  let input = $state<HTMLInputElement | null>(null);
  let titleButton = $state<HTMLButtonElement | null>(null);
  let error = $state<string | null>(null);

  let target = { id: "", title: "" };

  async function start() {
    target = { id, title };
    draft = title;
    error = null;
    editing = true;
    await tick();
    input?.focus();
    input?.select();
  }

  /* Ending the edit unmounts the focused input, which would drop focus to
   * <body>; an edit ended from the keyboard (Enter, Escape) puts it back on
   * the title button, so a keyboard user is not sent to the top of the
   * page. A blur — the pointer went elsewhere — leaves focus where it went. */
  async function refocus() {
    await tick();
    titleButton?.focus();
  }

  function cancel() {
    editing = false;
    void refocus();
  }

  /* Enter, then the input unmounts, which fires blur: `editing` is cleared
   * first so the second call is a no-op and nothing saves twice. */
  async function commit(fromKeyboard: boolean) {
    if (!editing) return;
    editing = false;
    if (fromKeyboard) void refocus();
    const next = draft.trim();
    if (next === "" || next === target.title) return;
    try {
      await onsave(target.id, next);
    } catch {
      error = "Rename failed";
    }
  }

  /* Left with the edit open (Back): saved, as by clicking away. */
  onDestroy(() => void commit(false));

  function onkeydown(event: KeyboardEvent) {
    if (event.key === "Enter") {
      event.preventDefault();
      void commit(true);
    } else if (event.key === "Escape") {
      event.preventDefault();
      cancel();
    }
  }
</script>

{#if editing}
  <input
    class="rename"
    bind:this={input}
    bind:value={draft}
    aria-label={kind === "project" ? "Project name" : "Conversation title"}
    onkeydown={onkeydown}
    onblur={() => commit(false)}
  />
{:else}
  <h1>
    <button class="title" type="button" title="Rename" bind:this={titleButton} onclick={start}>
      {title}
    </button>
  </h1>
  <button
    class="pencil"
    type="button"
    aria-label={kind === "project" ? "Rename project" : "Rename conversation"}
    onclick={start}
  >
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
      <path
        d="M11.3 2.3a1 1 0 0 1 1.4 0l1 1a1 1 0 0 1 0 1.4L6 12.4l-3 .6.6-3z"
        fill="none"
        stroke="currentColor"
        stroke-width="1.3"
        stroke-linejoin="round"
      />
    </svg>
  </button>
  {#if error !== null}
    <span class="error" role="alert">{error}</span>
  {/if}
{/if}

<style>
  /* The button's padding is offset on the heading: negative margins on the
   * button left the heading too narrow for it and cut every title short. */
  h1 {
    margin: 0 0 0 -0.3rem;
    min-width: 0;
    font-size: 1rem;
    font-weight: 600;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .title {
    max-width: 100%;
    background: none;
    border: 0;
    padding: 0.1rem 0.3rem;
    margin: 0;
    border-radius: 6px;
    color: inherit;
    font: inherit;
    text-align: left;
    cursor: text;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .title:hover {
    background: var(--bg-hover);
  }

  .pencil {
    flex-shrink: 0;
    display: inline-flex;
    background: none;
    border: 0;
    color: var(--fg-dim);
    padding: 0.3rem;
    border-radius: 6px;
    cursor: pointer;
  }

  .pencil:hover {
    color: var(--fg);
    background: var(--bg-hover);
  }

  .rename {
    flex: 1;
    min-width: 0;
    font: inherit;
    font-size: 1rem;
    font-weight: 600;
    color: var(--fg);
    background: var(--bg-elev);
    border: 1px solid var(--accent);
    border-radius: 6px;
    padding: 0.1rem 0.3rem;
  }

  .error {
    flex-shrink: 0;
    font-size: 0.8rem;
    color: var(--danger);
  }
</style>
