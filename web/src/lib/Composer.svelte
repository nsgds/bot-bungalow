<script lang="ts">
  import { loadToggles, saveToggles, type Toggles } from "./toggles";

  let {
    value = $bindable(""),
    /* Bindable so ChatView can restore per-conversation composer_prefs and
     * read the state at send time; unbound (NewChat) it seeds from the
     * localStorage defaults. */
    toggles = $bindable(loadToggles()),
    disabled = false,
    /* While generating the textarea and toggles wait it out, but the send
     * button morphs into Cancel (when oncancel is provided — M1.5). */
    busy = false,
    cancelling = false,
    placeholder = "Message",
    onsend,
    oncancel = undefined,
  }: {
    value?: string;
    toggles?: Toggles;
    disabled?: boolean;
    busy?: boolean;
    cancelling?: boolean;
    placeholder?: string;
    onsend: () => void;
    oncancel?: (() => void) | undefined;
  } = $props();

  let textarea = $state<HTMLTextAreaElement | undefined>(undefined);

  /* A USER flip persists the toggle as the global default (localStorage;
   * user_settings is M3). Deliberately not an $effect: a programmatic
   * restore of another conversation's prefs must not clobber the default. */
  function persistDefaults() {
    saveToggles({
      reasoning: toggles.reasoning,
      stream: toggles.stream,
      long_response: toggles.long_response,
    });
  }

  const locked = $derived(disabled || busy);

  /* Autosize; the CSS max-height caps growth, after which it scrolls. */
  $effect(() => {
    void value;
    if (!textarea) return;
    textarea.style.height = "auto";
    textarea.style.height = `${textarea.scrollHeight + 2}px`;
  });

  const sendable = $derived(!locked && value.trim() !== "");

  function onkeydown(event: KeyboardEvent) {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      if (sendable) onsend();
    }
  }
</script>

<div class="composer">
  <div class="row">
    <textarea
      bind:this={textarea}
      bind:value
      rows="1"
      {placeholder}
      disabled={locked}
      {onkeydown}
    ></textarea>
    {#if busy && oncancel !== undefined}
      <button class="send cancel" disabled={cancelling} onclick={() => oncancel?.()}>
        {cancelling ? "Cancelling…" : "Cancel"}
      </button>
    {:else}
      <button class="send" disabled={!sendable} onclick={() => onsend()}>Send</button>
    {/if}
  </div>
  <div class="toggles">
    <label class="toggle">
      <input
        type="checkbox"
        bind:checked={toggles.reasoning}
        disabled={locked}
        onchange={persistDefaults}
      />
      Reasoning
    </label>
    <label class="toggle">
      <input
        type="checkbox"
        bind:checked={toggles.stream}
        disabled={locked}
        onchange={persistDefaults}
      />
      Streaming
    </label>
    <label class="toggle">
      <input
        type="checkbox"
        bind:checked={toggles.long_response}
        disabled={locked}
        onchange={persistDefaults}
      />
      Allow longer responses
    </label>
  </div>
</div>

<style>
  .composer {
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
  }

  .row {
    display: flex;
    align-items: flex-end;
    gap: 0.5rem;
  }

  textarea {
    flex: 1;
    min-width: 0;
    max-height: 11rem;
    resize: none;
    overflow-y: auto;
    background: var(--bg-elev);
    color: var(--fg);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 0.55rem 0.75rem;
    font: inherit;
    line-height: 1.4;
  }

  textarea:focus {
    outline: none;
    border-color: var(--accent);
  }

  textarea:disabled {
    background: var(--bg-hover);
    color: var(--fg-dim);
  }

  .send {
    background: var(--accent);
    color: var(--on-accent);
    border: 0;
    border-radius: 10px;
    padding: 0.55rem 1rem;
    font: inherit;
    font-weight: 600;
    cursor: pointer;
  }

  .send:disabled {
    background: var(--bg-hover);
    color: var(--fg-dim);
    cursor: default;
  }

  /* Cancel is deliberate but not alarming — a neutral morph of Send, not a
   * danger button. */
  .send.cancel {
    background: var(--bg-elev);
    color: var(--fg);
    border: 1px solid var(--border);
    padding: calc(0.55rem - 1px) calc(1rem - 1px);
  }

  .send.cancel:hover:not(:disabled) {
    background: var(--bg-hover);
  }

  .toggles {
    display: flex;
    flex-wrap: wrap;
    gap: 0.2rem 1rem;
  }

  .toggle {
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
    font-size: 0.8rem;
    color: var(--fg-dim);
    cursor: pointer;
    user-select: none;
  }

  .toggle input {
    accent-color: var(--accent);
    margin: 0;
  }

  .toggle:has(input:disabled) {
    cursor: default;
    opacity: 0.6;
  }
</style>
