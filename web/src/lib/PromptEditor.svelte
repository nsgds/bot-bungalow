<script lang="ts">
  /* Create/edit form for one prompt — own customs on the Settings page,
   * shared presets on the admin page. `prompt` null = create. The limits
   * mirror the server's 422 rules (name 1–80 chars after strip, body
   * 1–32000 chars), so a valid form does not round-trip to be refused.
   * `onsave` may be async: the form waits on it and shows a rejection
   * inline, staying open. The preview is the EXACT text — a system prompt
   * goes upstream verbatim, never rendered as markdown, so it is shown the
   * same way. */
  import { untrack } from "svelte";
  import { describeApiError } from "./format";

  const NAME_MAX = 80;
  const BODY_MAX = 32000;

  let {
    prompt,
    onsave,
    oncancel,
  }: {
    prompt: { name: string; body: string } | null;
    onsave: (name: string, body: string) => void | Promise<void>;
    oncancel: () => void;
  } = $props();

  /* Seeded once at mount (untracked on purpose); the parent keys the
   * editor on what it edits, so a different prompt is a fresh mount. */
  const initial = untrack(() => prompt);
  let name = $state(initial?.name ?? "");
  let body = $state(initial?.body ?? "");
  let saving = $state(false);
  let error = $state<string | null>(null);

  const trimmedName = $derived(name.trim());
  const problem = $derived(
    trimmedName.length === 0
      ? "A name is required."
      : trimmedName.length > NAME_MAX
        ? `The name is at most ${NAME_MAX} characters.`
        : body.length === 0
          ? "The prompt text is required."
          : body.length > BODY_MAX
            ? `The prompt is at most ${BODY_MAX.toLocaleString()} characters.`
            : null,
  );
  const valid = $derived(problem === null);
  const touched = $derived(name !== "" || body !== "");

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (!valid || saving) return;
    saving = true;
    error = null;
    try {
      await onsave(trimmedName, body);
    } catch (cause) {
      error = describeApiError(cause, "Save failed");
    } finally {
      saving = false;
    }
  }
</script>

<form
  class="editor forms"
  onsubmit={submit}
  aria-label={prompt === null ? "New prompt" : "Edit prompt"}
>
  <label class="field">
    <span>Name</span>
    <input
      type="text"
      bind:value={name}
      maxlength={NAME_MAX}
      placeholder="e.g. Terse assistant"
      disabled={saving}
    />
  </label>
  <label class="field">
    <span>Prompt</span>
    <textarea bind:value={body} rows="6" placeholder="You are…" disabled={saving}></textarea>
  </label>
  <p class="count" class:over={body.length > BODY_MAX}>
    {body.length.toLocaleString()} / {BODY_MAX.toLocaleString()} characters
  </p>
  <div class="preview">
    <span class="label">Preview — sent exactly as shown</span>
    {#if body === ""}
      <p class="empty">Nothing yet.</p>
    {:else}
      <pre>{body}</pre>
    {/if}
  </div>
  {#if error !== null}
    <p class="error" role="alert">{error}</p>
  {/if}
  <div class="actions">
    <button type="submit" class="primary" disabled={!valid || saving}>
      {saving ? "Saving…" : "Save"}
    </button>
    <button type="button" class="secondary" onclick={oncancel} disabled={saving}>Cancel</button>
    {#if problem !== null && touched}
      <span class="hint">{problem}</span>
    {/if}
  </div>
</form>

<style>
  .editor {
    display: flex;
    flex-direction: column;
    gap: 0.6rem;
    padding: 0.85rem;
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 10px;
  }

  /* Buttons, inputs, labels and the .hint/.error colours come from
   * styles/forms.css (the form carries `forms`). */
  .field {
    gap: 0.3rem;
  }

  .label {
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--fg-dim);
  }

  input,
  textarea {
    line-height: 1.4;
  }

  textarea {
    resize: vertical;
    min-height: 6rem;
  }

  .count {
    margin: -0.3rem 0 0;
    font-size: 0.75rem;
    color: var(--fg-dim);
    text-align: right;
  }

  .count.over {
    color: var(--danger);
  }

  .preview {
    display: flex;
    flex-direction: column;
    gap: 0.3rem;
  }

  /* Verbatim: pre-wrap keeps every space and newline while still wrapping
   * long lines on a phone. */
  pre {
    margin: 0;
    max-height: 16rem;
    overflow: auto;
    padding: 0.6rem 0.7rem;
    background: var(--bg);
    border: 1px dashed var(--border);
    border-radius: 8px;
    font: inherit;
    font-size: 0.9rem;
    line-height: 1.45;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }

  .empty {
    margin: 0;
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  .error {
    margin: 0;
    font-size: 0.85rem;
  }

  .actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem;
  }
</style>
