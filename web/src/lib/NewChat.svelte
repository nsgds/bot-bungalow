<script lang="ts">
  import { onMount } from "svelte";
  import { api, ApiError, type Conversation, type ModelOption } from "./api";
  import Composer from "./Composer.svelte";
  import {
    loadStoredToggles,
    loadToggles,
    readScopedItem,
    writeScopedItem,
    type Toggles,
  } from "./toggles";

  let {
    models,
    isAdmin,
    oncreated,
  }: {
    models: ModelOption[] | null;
    isAdmin: boolean;
    /* The conversation row now exists; the first send itself happens in ChatView. */
    oncreated: (conversation: Conversation, pendingSend: string) => void;
  } = $props();

  /* Both keys are uid-scoped through toggles.ts's storage helpers (M1.9,
   * audit D5) — a shared browser must not show one user's unsent draft or
   * last-used model to the next. */
  const LAST_MODEL_KEY = "bungalow.lastModel";
  /* No conversation row exists yet, so this draft is localStorage-only —
   * server-synced drafts start once the conversation does (ChatView). */
  const NEW_DRAFT_KEY = "bungalow.newChatDraft";

  let draft = $state("");
  let busy = $state(false);
  let error = $state<string | null>(null);
  let selected = $state("");
  let toggles = $state<Toggles>(loadToggles());
  let lastModel = $state<string | null>(null);
  /* Reads wait on the uid (/api/me); nothing is persisted before the initial
   * restore lands, so the boot-time "" cannot clobber a stored draft. */
  let storageLoaded = $state(false);

  onMount(() => {
    void restore();
  });

  /* Seed draft, last-used model, and toggle defaults from uid-scoped storage.
   * The composer stays hidden until models load — about when the uid lands —
   * so the late seed is rarely visible. */
  async function restore() {
    const [storedDraft, storedModel, storedToggles] = await Promise.all([
      readScopedItem(NEW_DRAFT_KEY),
      readScopedItem(LAST_MODEL_KEY),
      loadStoredToggles(),
    ]);
    if (storedDraft !== null && draft === "") draft = storedDraft;
    lastModel = storedModel;
    toggles = storedToggles;
    storageLoaded = true;
  }

  $effect(() => {
    const value = draft;
    if (!storageLoaded) return;
    const timer = setTimeout(() => {
      void writeScopedItem(NEW_DRAFT_KEY, value === "" ? null : value);
    }, 300);
    return () => clearTimeout(timer);
  });

  function keyOf(option: ModelOption): string {
    /* endpoint_id is uuid hex, so "::" cannot appear in it. */
    return `${option.endpoint_id}::${option.model}`;
  }

  /* Preselect last-used (uid-scoped storage) when it is still live, else the
   * first live model. Runs once models AND the stored choice arrive; never
   * overrides a user's choice. */
  $effect(() => {
    if (!models || !storageLoaded || selected !== "") return;
    const candidate =
      models.find((option) => option.live && keyOf(option) === lastModel) ??
      models.find((option) => option.live);
    if (candidate) selected = keyOf(candidate);
  });

  const selectedModel = $derived(
    models?.find((option) => keyOf(option) === selected && option.live) ?? null,
  );
  const multiEndpoint = $derived(
    new Set((models ?? []).map((option) => option.endpoint_id)).size > 1,
  );

  function label(option: ModelOption): string {
    let text = option.display_name;
    if (multiEndpoint) text += ` — ${option.endpoint_name}`;
    if (!option.live) text += " (unavailable)";
    return text;
  }

  async function send() {
    if (!selectedModel || busy || draft.trim() === "") return;
    const content = draft;
    busy = true;
    error = null;
    try {
      const conversation = await api.conversations.create(
        selectedModel.endpoint_id,
        selectedModel.model,
      );
      void writeScopedItem(LAST_MODEL_KEY, keyOf(selectedModel));
      void writeScopedItem(NEW_DRAFT_KEY, null);
      oncreated(conversation, content);
    } catch (cause) {
      error =
        cause instanceof ApiError
          ? `Could not start the conversation (HTTP ${cause.status}).`
          : "Could not start the conversation: network error.";
      busy = false;
    }
  }
</script>

<div class="newchat">
  <div class="body">
    {#if models === null}
      <p class="hint">Loading models…</p>
    {:else if models.length === 0}
      <p class="hint">
        {isAdmin
          ? "No endpoints yet — configure via the admin API (see README)."
          : "No models available yet — ask your admin."}
      </p>
    {:else}
      <div class="picker">
        <label for="model-select">Model</label>
        <select id="model-select" bind:value={selected}>
          {#each models as option (keyOf(option))}
            <option value={keyOf(option)} disabled={!option.live}>{label(option)}</option>
          {/each}
        </select>
        {#if !models.some((option) => option.live)}
          <p class="hint">All models are currently unavailable.</p>
        {/if}
      </div>
    {/if}
  </div>
  {#if models !== null && models.length > 0}
    <div class="bottom">
      {#if error}
        <div class="notice" role="alert">
          <span>{error}</span>
          <button class="dismiss" aria-label="Dismiss" onclick={() => (error = null)}>×</button>
        </div>
      {/if}
      <!-- toggles bound so the uid-scoped defaults (restored async) show;
           unbound, Composer would freeze its own synchronous seed. -->
      <Composer
        bind:value={draft}
        bind:toggles
        disabled={selectedModel === null}
        {busy}
        placeholder="Send a message to start"
        onsend={send}
      />
    </div>
  {/if}
</div>

<style>
  .newchat {
    flex: 1;
    display: flex;
    flex-direction: column;
    min-height: 0;
  }

  .body {
    flex: 1;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 1rem;
    overflow-y: auto;
  }

  .picker {
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    width: min(22rem, 100%);
  }

  label {
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--fg-dim);
  }

  select {
    background: var(--bg-elev);
    color: var(--fg);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.5rem 0.6rem;
    font: inherit;
  }

  select:focus {
    outline: none;
    border-color: var(--accent);
  }

  .hint {
    color: var(--fg-dim);
    text-align: center;
    max-width: 28rem;
  }

  .bottom {
    max-width: 45rem;
    width: 100%;
    margin: 0 auto;
    padding: 0 1rem 1rem;
    box-sizing: border-box;
  }

  .notice {
    display: flex;
    align-items: baseline;
    gap: 0.5rem;
    background: var(--danger-tint);
    color: var(--danger);
    border: 1px solid var(--danger);
    border-radius: 8px;
    padding: 0.5rem 0.75rem;
    margin-bottom: 0.6rem;
    font-size: 0.9rem;
  }

  .notice span {
    flex: 1;
  }

  .dismiss {
    background: none;
    border: 0;
    color: inherit;
    font: inherit;
    font-size: 1rem;
    cursor: pointer;
    padding: 0 0.2rem;
  }
</style>
