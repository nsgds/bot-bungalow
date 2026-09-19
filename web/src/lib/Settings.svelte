<script lang="ts">
  /* The user-level settings page ('/settings', everyone): colour scheme,
   * own prompt library, composer toggle defaults, and the admin link. The
   * row itself lives in toggles.ts (server echo + this session's edits);
   * this page renders it and pushes changes through saveSettings, which
   * applies at once and PUTs the full row. Each PUT is built from the LIVE
   * row (currentSettings) plus the one field changed here — not from this
   * page's copy — so a composer flip made earlier in the session (pending
   * or flushed) rides along instead of being reverted. */
  import { onMount } from "svelte";
  import { api, type Me, type Prompt } from "./api";
  import { describeApiError, promptExcerpt, sortByName } from "./format";
  import PromptEditor from "./PromptEditor.svelte";
  import { plainLeftClick } from "./router";
  import { currentFont, currentTextSize, FONTS, resolveFont, resolveTextSize, TEXT_SIZES } from "./text";
  import { currentScheme, resolveScheme, SCHEME_GROUPS, SCHEMES } from "./theme";
  import { parseTimestamp } from "./time";
  import {
    currentSettings,
    loadSettings,
    loadToggles,
    saveSettings,
    togglesToSettings,
    type UserSettings,
  } from "./toggles";

  let { me, navigate }: { me: Me | null; navigate: (path: string) => void } = $props();

  let settings = $state<UserSettings | null>(null);
  let notice = $state<string | null>(null);
  let saveState = $state<"idle" | "saving" | "saved">("idle");
  let savedTimer: ReturnType<typeof setTimeout> | null = null;

  let prompts = $state<Prompt[] | null>(null);
  let promptsError = $state<string | null>(null);
  /* id null = creating. */
  let editing = $state<{ id: string | null; name: string; body: string } | null>(null);
  let deleting = $state<string | null>(null);

  onMount(() => {
    void loadAll();
    return () => {
      if (savedTimer !== null) clearTimeout(savedTimer);
    };
  });

  async function loadAll() {
    await Promise.all([loadSettings(), loadPrompts()]);
    /* The live row — the server's echo plus this session's edits, a composer
     * flip still waiting for its debounced PUT included. */
    const loaded = currentSettings();
    if (loaded !== null) {
      settings = loaded;
      return;
    }
    /* The server could not be asked: show what this device knows (the
     * scheme on screen, the toggle mirror). A save still tries. */
    settings = togglesToSettings(loadToggles(), {
      color_scheme: currentScheme(),
      font: currentFont(),
      text_size: currentTextSize(),
    });
    notice = "Could not load your settings from the server — showing this device's copy.";
  }

  /* `patch` is the one field this interaction changed; the rest comes from
   * the live row, so a stale page copy cannot revert an earlier flip. */
  async function persist(patch: Partial<UserSettings>) {
    if (settings === null) return;
    saveState = "saving";
    notice = null;
    try {
      settings = await saveSettings({ ...(currentSettings() ?? settings), ...patch });
    } catch (cause) {
      saveState = "idle";
      notice = describeApiError(cause, "Save failed");
      return;
    }
    saveState = "saved";
    if (savedTimer !== null) clearTimeout(savedTimer);
    savedTimer = setTimeout(() => {
      saveState = "idle";
      savedTimer = null;
    }, 1500);
  }

  /* A stored id this build no longer ships reads as the default it paints. */
  const activeScheme = $derived(resolveScheme(settings?.color_scheme ?? currentScheme()));

  function pickScheme(id: string) {
    if (settings === null || settings.color_scheme === id) return;
    settings.color_scheme = id;
    void persist({ color_scheme: id });
  }

  const activeFont = $derived(resolveFont(settings?.font ?? currentFont()));
  const activeSize = $derived(resolveTextSize(settings?.text_size ?? currentTextSize()));

  function pickFont(id: string) {
    if (settings === null || settings.font === id) return;
    settings.font = id;
    void persist({ font: id });
  }

  function pickSize(id: string) {
    if (settings === null || settings.text_size === id) return;
    settings.text_size = id;
    void persist({ text_size: id });
  }

  /* Streaming only: reasoning has no user default since M3.5 — its level
   * starts at the pinned model's own default — and "Longer responses" went
   * with the second output cap in M5.2. */
  function flipDefault(key: "default_streaming") {
    if (settings === null) return;
    void persist({ [key]: settings[key] });
  }

  async function loadPrompts() {
    try {
      prompts = (await api.prompts.list()).mine;
      promptsError = null;
    } catch {
      promptsError = "Could not load your prompts.";
    }
  }

  function startCreate() {
    editing = { id: null, name: "", body: "" };
  }

  function startEdit(prompt: Prompt) {
    editing = { id: prompt.id, name: prompt.name, body: prompt.body };
  }

  /* A rejection propagates to PromptEditor, which shows it inline. */
  async function savePrompt(name: string, body: string): Promise<void> {
    if (editing === null) return;
    const id = editing.id;
    const saved =
      id === null ? await api.prompts.create(name, body) : await api.prompts.update(id, name, body);
    const rest = (prompts ?? []).filter((prompt) => prompt.id !== saved.id);
    prompts = sortByName([...rest, saved]);
    editing = null;
  }

  async function removePrompt(prompt: Prompt) {
    if (!confirm(`Delete "${prompt.name}"? Conversations that used it keep their copy.`)) return;
    deleting = prompt.id;
    try {
      await api.prompts.remove(prompt.id);
      prompts = (prompts ?? []).filter((entry) => entry.id !== prompt.id);
      if (editing?.id === prompt.id) editing = null;
      promptsError = null;
    } catch {
      promptsError = "Delete failed — try again.";
    } finally {
      deleting = null;
    }
  }

  function when(iso: string): string {
    return parseTimestamp(iso).toLocaleDateString();
  }

  /* A real link so modified clicks open a tab; a plain click routes in-app. */
  function adminClick(event: MouseEvent) {
    if (!plainLeftClick(event)) return;
    event.preventDefault();
    navigate("/admin");
  }
</script>

<div class="settings forms">
  <div class="inner">
    <p class="status" role="status" aria-live="polite">
      {saveState === "saving" ? "Saving…" : saveState === "saved" ? "Saved" : ""}
    </p>
    {#if notice !== null}
      <p class="error" role="alert">{notice}</p>
    {/if}

    <section aria-labelledby="appearance-h">
      <h2 id="appearance-h">Appearance</h2>
      <!-- M6.2: three groups — the colourful light schemes, the colourful
           dark ones, and the monochrome pair as High contrast — each its
           own radiogroup under a heading, so the row of ten reads. -->
      {#each SCHEME_GROUPS as group (group.id)}
        <h3 class="group" id="scheme-group-{group.id}">{group.label}</h3>
        <div class="swatches" role="radiogroup" aria-labelledby="scheme-group-{group.id}">
          {#each SCHEMES.filter((candidate) => candidate.group === group.id) as scheme (scheme.id)}
            <!-- SVG presentation attributes, not inline styles: the CSP allows
                 no style attributes, and these are per-scheme literals. -->
            <button
              type="button"
              class="swatch"
              class:selected={scheme.id === activeScheme}
              role="radio"
              aria-checked={scheme.id === activeScheme}
              disabled={settings === null}
              onclick={() => pickScheme(scheme.id)}
            >
              <svg viewBox="0 0 56 36" width="56" height="36" aria-hidden="true">
                <rect width="56" height="36" rx="7" fill={scheme.swatch.bg} />
                <circle cx="17" cy="18" r="8" fill={scheme.swatch.accent} />
                <rect x="31" y="12" width="16" height="3" rx="1.5" fill={scheme.swatch.fg} />
                <rect
                  x="31"
                  y="20"
                  width="11"
                  height="3"
                  rx="1.5"
                  fill={scheme.swatch.fg}
                  opacity="0.55"
                />
              </svg>
              <span>{scheme.label}</span>
            </button>
            {/each}
        </div>
      {/each}
    </section>

    <section aria-labelledby="text-h">
      <h2 id="text-h">Text</h2>
      <!-- M8.5: the root font size scales every rem in the app; the body
           face is a custom property. Each font sample is drawn in its own
           face through the `.font-<id>` class fonts.css pairs with the
           data-font rule — no inline style (the CSP forbids those). -->
      <h3 class="group" id="size-group">Size</h3>
      <div class="sizes" role="radiogroup" aria-labelledby="size-group">
        {#each TEXT_SIZES as size (size.id)}
          <button
            type="button"
            class="size-step"
            class:selected={size.id === activeSize}
            role="radio"
            aria-checked={size.id === activeSize}
            disabled={settings === null}
            onclick={() => pickSize(size.id)}
          >
            <span class="size-sample size-{size.id}" aria-hidden="true">Aa</span>
            <span>{size.label}</span>
          </button>
        {/each}
      </div>
      <h3 class="group" id="font-group">Font</h3>
      <div class="fonts" role="radiogroup" aria-labelledby="font-group">
        {#each FONTS as font (font.id)}
          <button
            type="button"
            class="font font-{font.id}"
            class:selected={font.id === activeFont}
            role="radio"
            aria-checked={font.id === activeFont}
            disabled={settings === null}
            onclick={() => pickFont(font.id)}
          >
            <span class="font-name">{font.label}</span>
            <span class="font-sample" aria-hidden="true">The quick brown fox jumps over the lazy dog.</span>
          </button>
        {/each}
      </div>
    </section>

    <section aria-labelledby="prompts-h">
      <h2 id="prompts-h">My prompts</h2>
      <p class="hint">
        System prompts of your own, offered in the new-chat picker. A conversation keeps the text
        it started with — editing or deleting here changes nothing already started.
      </p>
      {#if promptsError !== null}
        <p class="error" role="alert">{promptsError}</p>
      {/if}
      {#if prompts === null && promptsError === null}
        <p class="hint">Loading…</p>
      {:else if prompts !== null}
        {#if prompts.length === 0 && editing === null}
          <p class="hint">No prompts yet.</p>
        {/if}
        <ul class="prompts">
          {#each prompts as prompt (prompt.id)}
            <li class="prompt">
              <div class="prompt-main">
                <span class="prompt-name">{prompt.name}</span>
                <span class="prompt-meta" title={prompt.body}>
                  {promptExcerpt(prompt.body)} · updated {when(prompt.updated_at)}
                </span>
              </div>
              <div class="prompt-actions">
                <button
                  type="button"
                  class="secondary small"
                  aria-label={`Edit ${prompt.name}`}
                  disabled={deleting === prompt.id}
                  onclick={() => startEdit(prompt)}>Edit</button
                >
                <button
                  type="button"
                  class="danger small"
                  aria-label={`Delete ${prompt.name}`}
                  disabled={deleting === prompt.id}
                  onclick={() => removePrompt(prompt)}>Delete</button
                >
              </div>
            </li>
          {/each}
        </ul>
      {/if}
      {#if editing !== null}
        {#key editing.id}
          <PromptEditor
            prompt={editing.id === null ? null : { name: editing.name, body: editing.body }}
            onsave={savePrompt}
            oncancel={() => (editing = null)}
          />
        {/key}
      {:else}
        <button type="button" class="primary" disabled={prompts === null} onclick={startCreate}>
          New prompt
        </button>
      {/if}
    </section>

    <section aria-labelledby="defaults-h">
      <h2 id="defaults-h">Defaults</h2>
      <p class="hint">
        How the composer's Streaming toggle starts in a new chat. A conversation remembers its
        own setting once you change it there. Reasoning has no default here: it starts at the
        model's own default level.
      </p>
      {#if settings !== null}
        <div class="checks">
          <label class="check">
            <input
              type="checkbox"
              bind:checked={settings.default_streaming}
              onchange={() => flipDefault("default_streaming")}
            />
            Streaming
          </label>
        </div>
      {:else}
        <p class="hint">Loading…</p>
      {/if}
    </section>

    {#if me?.is_admin}
      <section aria-labelledby="admin-h">
        <h2 id="admin-h">Admin</h2>
        <p class="hint">Endpoints, model settings, and the shared prompt presets.</p>
        <a class="admin" href="/admin" onclick={adminClick}>Admin →</a>
      </section>
    {/if}
  </div>
</div>

<style>
  .settings {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
  }

  .inner {
    max-width: 45rem;
    margin: 0 auto;
    padding: 0.5rem 1rem 2rem;
    box-sizing: border-box;
    display: flex;
    flex-direction: column;
    gap: 1.6rem;
  }

  /* Reserved height so "Saving…"/"Saved" appearing does not shift the page. */
  .status {
    margin: 0;
    min-height: 1.2rem;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  section {
    display: flex;
    flex-direction: column;
    gap: 0.6rem;
  }

  h2 {
    margin: 0;
    font-size: 0.95rem;
    font-weight: 600;
  }

  /* Buttons, inputs, labels and the .hint/.error colours come from
   * styles/forms.css (the root carries `forms`); the flex-gap layout here
   * wants no margins on them. */
  .hint,
  .error {
    margin: 0;
  }

  .error {
    font-size: 0.85rem;
  }

  .swatches {
    display: flex;
    flex-wrap: wrap;
    gap: 0.6rem;
  }

  .group {
    margin: 0.8rem 0 0.4rem;
    font-size: 0.8rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--fg-dim);
  }

  .group:first-of-type {
    margin-top: 0.2rem;
  }

  .swatch {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 0.35rem;
    padding: 0.5rem 0.6rem;
    background: var(--bg-elev);
    color: var(--fg);
    border: 2px solid var(--border);
    border-radius: 10px;
    font: inherit;
    font-size: 0.8rem;
    cursor: pointer;
  }

  .sizes {
    display: flex;
    flex-wrap: wrap;
    gap: 0.6rem;
  }

  /* `size-step`, not `size`: bw.css de-emphasises `.size` (a file-size
   * label elsewhere). */
  .size-step {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: flex-end;
    gap: 0.25rem;
    min-width: 5.2rem;
    padding: 0.5rem 0.6rem;
    background: var(--bg-elev);
    color: var(--fg);
    border: 2px solid var(--border);
    border-radius: 10px;
    font: inherit;
    font-size: 0.8rem;
    cursor: pointer;
  }

  /* The sample shows the step itself: the same ratios fonts.css applies to
   * the root. */
  .size-sample {
    font-size: 1.4rem;
    line-height: 1;
  }

  .size-sample.size-s {
    font-size: 1.225rem;
  }

  .size-sample.size-l {
    font-size: 1.575rem;
  }

  .size-sample.size-xl {
    font-size: 1.75rem;
  }

  .fonts {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(15rem, 1fr));
    gap: 0.6rem;
  }

  .font {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 0.2rem;
    padding: 0.5rem 0.7rem;
    background: var(--bg-elev);
    color: var(--fg);
    border: 2px solid var(--border);
    border-radius: 10px;
    font: inherit;
    text-align: left;
    cursor: pointer;
  }

  /* The name in its own face too, like the sample. */
  .font-name {
    font-family: var(--font-body);
    font-size: 0.8rem;
    font-weight: 600;
  }

  .font-sample {
    font-family: var(--font-body);
    font-size: 1rem;
    line-height: 1.35;
  }

  .size-step.selected,
  .font.selected {
    border-color: var(--accent);
    background: var(--accent-tint);
    color: var(--accent-text);
  }

  .size-step.selected,
  .font.selected .font-name {
    font-weight: 600;
  }

  .size-step:hover:not(:disabled),
  .font:hover:not(:disabled) {
    background: var(--bg-hover);
  }

  .size-step:disabled,
  .font:disabled {
    cursor: default;
  }

  .swatch svg {
    display: block;
    border-radius: 7px;
    outline: 1px solid var(--border);
  }

  .swatch:hover:not(:disabled) {
    background: var(--bg-hover);
  }

  .swatch.selected {
    border-color: var(--accent);
    background: var(--accent-tint);
    color: var(--accent-text);
    font-weight: 600;
  }

  .swatch:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }

  .swatch:disabled {
    cursor: default;
    opacity: 0.6;
  }

  .prompts {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
  }

  .prompt {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem 0.75rem;
    padding: 0.5rem 0.7rem;
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 10px;
  }

  .prompt-main {
    flex: 1;
    min-width: 12rem;
    display: flex;
    flex-direction: column;
    gap: 0.15rem;
  }

  .prompt-name {
    font-weight: 600;
    overflow-wrap: anywhere;
  }

  .prompt-meta {
    font-size: 0.8rem;
    color: var(--fg-dim);
    overflow-wrap: anywhere;
  }

  .prompt-actions {
    display: flex;
    gap: 0.4rem;
  }

  button.primary {
    align-self: flex-start;
  }

  .checks {
    display: flex;
    flex-direction: column;
    gap: 0.45rem;
  }

  .admin {
    align-self: flex-start;
    color: var(--accent-text);
    font-weight: 600;
    text-decoration: none;
  }

  .admin:hover {
    text-decoration: underline;
  }

  /* Touch targets on phones. */
  @media (max-width: 760px) {
    .prompt-actions button,
    button.primary {
      padding: 0.55rem 0.9rem;
    }
  }
</style>
