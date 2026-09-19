<script lang="ts">
  import { untrack } from "svelte";
  import { api, attachmentUrl, type ReasoningConfig, type UploadResult } from "./api";
  import {
    acceptList,
    describeUploadError,
    filesFrom,
    formatSize,
    formatTokens,
    pageCount,
    isLargeForContext,
    MAX_ATTACHMENTS,
    slotsLeft,
    type UploadTarget,
  } from "./attachments";
  import {
    controlFor,
    resolveLevel,
    switchChecked,
    switchLevel,
  } from "./reasoningControl";
  import { loadToggles, saveToggles, type Toggles } from "./toggles";
  import Icon from "./Icon.svelte";

  let {
    value = $bindable(""),
    /* Bindable so ChatView can restore per-conversation composer_prefs (and
     * read the state at send time) and NewChat can swap in the account
     * defaults once loadStoredToggles resolves; the synchronous loadToggles()
     * seed here is only the pre-uid first paint (the mirror, else the hard
     * defaults). One boolean (Streaming) — the reasoning control is the
     * separate pair below. */
    toggles = $bindable(loadToggles()),
    /* The pinned (or picked) model's reasoning config — decides which
     * control renders: `switch` a checkbox, `dial` a select over the levels,
     * `none` or null (row gone) nothing at all. */
    reasoning = null,
    /* The level the next send carries; bindable so the parent seeds it (the
     * model's default, the conversation's effective level) and reads it at
     * send. Unlike the toggles it is per-model state: never mirrored to
     * localStorage nor PUT to /api/settings. */
    reasoningLevel = $bindable(null),
    /* Uploaded-and-ready attachments, bindable so the parent reads the
     * ids at send time and clears them after. In-flight and failed uploads
     * are internal state and are not sendable. */
    attachments = $bindable([]),
    /* Where picks upload to — the model the message will go to; the server
     * validates each file against this row. null disables attaching. */
    uploadTarget = null,
    /* The target model's vision flag: widens the picker's accept list to
     * images. A hint, not a filter — the server sniffs the bytes and 422s an
     * image for a non-vision model, and that message lands on the chip. */
    vision = false,
    /* Ids the parent will send alongside `attachments` but which are not
     * chips here (ChatView's carried stubs): they count against the
     * per-message cap, so picks beyond it are refused at pick, not at send. */
    reservedSlots = 0,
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
    reasoning?: ReasoningConfig | null;
    reasoningLevel?: string | null;
    attachments?: UploadResult[];
    uploadTarget?: UploadTarget | null;
    vision?: boolean;
    reservedSlots?: number;
    disabled?: boolean;
    busy?: boolean;
    cancelling?: boolean;
    placeholder?: string;
    onsend: () => void;
    oncancel?: (() => void) | undefined;
  } = $props();

  let textarea = $state<HTMLTextAreaElement | undefined>(undefined);
  let fileInput = $state<HTMLInputElement | undefined>(undefined);

  /* One chip per pick until it settles: in flight (error null) or failed
   * (error = the message shown inline). Success moves it into
   * `attachments`; abort removes it silently. */
  interface PendingUpload {
    key: number;
    filename: string;
    size: number;
    controller: AbortController;
    error: string | null;
  }
  let pending = $state<PendingUpload[]>([]);
  let nextKey = 0;
  let dropping = $state(false);

  /* A USER flip persists the toggle as the account default: toggles.ts
   * mirrors it to the uid-scoped localStorage key at once and PUTs
   * /api/settings debounced. Deliberately not an $effect: a programmatic
   * restore of another conversation's prefs must not clobber the default. */
  function persistDefaults() {
    saveToggles({ stream: toggles.stream });
  }

  /* What the reasoning control shows: the bound level when the row has it,
   * else the row's default — so a parent that has not seeded yet, or a
   * level from a since-reclassified row, still renders a valid state. A
   * user change writes the level back; nothing here writes on its own. */
  const control = $derived(controlFor(reasoning));
  const shownLevel = $derived(resolveLevel(reasoning, reasoningLevel));

  function onSwitch(event: Event) {
    reasoningLevel = switchLevel((event.currentTarget as HTMLInputElement).checked);
  }

  function onDial(event: Event) {
    reasoningLevel = (event.currentTarget as HTMLSelectElement).value;
  }

  const locked = $derived(disabled || busy);
  const canAttach = $derived(!locked && uploadTarget !== null);
  const inFlight = $derived(pending.some((entry) => entry.error === null));
  const largeFiles = $derived(attachments.filter(isLargeForContext));
  const largeNote = $derived(
    largeFiles.length === 0
      ? null
      : `${largeFiles.map((attachment) => attachment.filename).join(", ")} ${
          largeFiles.length === 1 ? "is" : "are"
        } large for this model's context.`,
  );

  /* Autosize; the CSS max-height caps growth, after which it scrolls. */
  $effect(() => {
    void value;
    if (!textarea) return;
    textarea.style.height = "auto";
    textarea.style.height = `${textarea.scrollHeight + 2}px`;
  });

  /* An in-flight upload was validated against the model it was picked
   * under; when the target changes (NewChat's picker) abort it rather than
   * land a file the new model may not take. Keyed on a string so a parent
   * re-rendering the same target as a fresh object does not trigger it. */
  const targetKey = $derived(
    uploadTarget === null ? "" : `${uploadTarget.endpoint_id}::${uploadTarget.model}`,
  );
  $effect(() => {
    void targetKey;
    untrack(() => {
      for (const entry of pending) if (entry.error === null) entry.controller.abort();
    });
  });

  const sendable = $derived(
    !locked && (value.trim() !== "" || attachments.length > 0) && !inFlight,
  );

  /* Enter inserts a newline; Ctrl/Cmd+Enter sends. On a phone the on-screen
   * keyboard's Enter therefore never sends — the button is the way. */
  function onkeydown(event: KeyboardEvent) {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.isComposing) {
      event.preventDefault();
      if (sendable) onsend();
    }
  }

  function addFiles(files: File[]) {
    if (!canAttach || uploadTarget === null) return;
    const target = uploadTarget;
    for (const file of files) {
      const entry: PendingUpload = {
        key: nextKey++,
        filename: file.name === "" ? "file" : file.name,
        size: file.size,
        controller: new AbortController(),
        error: null,
      };
      const inFlightCount = pending.filter((p) => p.error === null).length;
      if (slotsLeft(attachments.length, inFlightCount, reservedSlots) === 0) {
        entry.error = `At most ${MAX_ATTACHMENTS} attachments per message.`;
        pending = [...pending, entry];
        continue;
      }
      pending = [...pending, entry];
      void upload(file, entry, target);
    }
  }

  async function upload(file: File, entry: PendingUpload, target: UploadTarget) {
    try {
      const result = await api.attachments.upload(
        file,
        target.endpoint_id,
        target.model,
        entry.controller.signal,
      );
      pending = pending.filter((p) => p.key !== entry.key);
      attachments = [...attachments, result];
    } catch (cause) {
      if (entry.controller.signal.aborted) {
        pending = pending.filter((p) => p.key !== entry.key);
        return;
      }
      const message = describeUploadError(cause);
      pending = pending.map((p) => (p.key === entry.key ? { ...p, error: message } : p));
    }
  }

  /* A PDF's chip says its page count where a file says its size. */
  function sizeLabel(attachment: UploadResult): string {
    return attachment.kind === "document"
      ? pageCount(attachment.pages?.length ?? 0)
      : formatSize(attachment.size);
  }

  /* Removing a ready chip only forgets the id client-side; the unlinked
   * upload is the server janitor's to delete (24h). */
  function remove(id: string) {
    attachments = attachments.filter((attachment) => attachment.id !== id);
  }

  function dismiss(key: number) {
    pending = pending.filter((entry) => entry.key !== key);
  }

  function onpick(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    addFiles(filesFrom(input));
    /* Reset so picking the same file again fires change. */
    input.value = "";
  }

  function onpaste(event: ClipboardEvent) {
    const files = filesFrom(event.clipboardData);
    if (files.length === 0 || !canAttach) return;
    event.preventDefault();
    addFiles(files);
  }

  function ondragover(event: DragEvent) {
    if (!canAttach) return;
    event.preventDefault();
    dropping = true;
  }

  function ondragleave() {
    dropping = false;
  }

  function ondrop(event: DragEvent) {
    dropping = false;
    if (!canAttach) return;
    event.preventDefault();
    addFiles(filesFrom(event.dataTransfer));
  }
</script>

<!-- role: the drop handlers make this a static element with interactions
     in a11y terms; "group" names it without claiming it is a control. -->
<div
  class="composer"
  class:dropping
  role="group"
  aria-label="Message composer"
  {ondragover}
  {ondragleave}
  {ondrop}
>
  {#if attachments.length > 0 || pending.length > 0}
    <ul class="chips" aria-label="Attachments">
      {#each attachments as attachment (attachment.id)}
        <li class="chip">
          {#if attachment.kind === "image"}
            <img class="thumb" src={attachmentUrl(attachment.id)} alt="" />
          {:else if attachment.kind === "document" && attachment.pages?.[0] !== undefined}
            <!-- M8.6: a PDF's first page stands for it; the chip is the whole document. -->
            <img class="thumb" src={attachmentUrl(attachment.pages[0].id)} alt="" />
          {/if}
          <span class="name" title={attachment.filename}>{attachment.filename}</span>
          <span class="meta">
            {sizeLabel(attachment)}{#if attachment.token_estimate !== null}{" · "}{formatTokens(
                attachment.token_estimate,
              )}{/if}
          </span>
          <button
            type="button"
            class="x"
            aria-label={`Remove ${attachment.filename}`}
            disabled={locked}
            onclick={() => remove(attachment.id)}>×</button
          >
        </li>
      {/each}
      {#each pending as entry (entry.key)}
        <li class="chip" class:pending={entry.error === null} class:failed={entry.error !== null}>
          <span class="name" title={entry.filename}>{entry.filename}</span>
          {#if entry.error === null}
            <span class="meta">{formatSize(entry.size)} · Uploading…</span>
            <button
              type="button"
              class="x"
              aria-label={`Cancel upload of ${entry.filename}`}
              onclick={() => entry.controller.abort()}>×</button
            >
          {:else}
            <span class="meta error" role="alert">{entry.error}</span>
            <button type="button" class="x" aria-label="Dismiss" onclick={() => dismiss(entry.key)}
              >×</button
            >
          {/if}
        </li>
      {/each}
    </ul>
  {/if}
  {#if largeNote !== null}
    <p class="warn" role="status">{largeNote}</p>
  {/if}
  <div class="row">
    <input
      bind:this={fileInput}
      type="file"
      multiple
      accept={acceptList(vision)}
      hidden
      onchange={onpick}
    />
    <button
      type="button"
      class="attach"
      aria-label="Attach files"
      title="Attach files"
      disabled={!canAttach}
      onclick={() => fileInput?.click()}><Icon name="paperclip" /></button
    >
    <textarea
      bind:this={textarea}
      bind:value
      rows="1"
      {placeholder}
      disabled={locked}
      {onkeydown}
      {onpaste}
    ></textarea>
    {#if busy && oncancel !== undefined}
      <button class="send cancel" disabled={cancelling} onclick={() => oncancel?.()}>
        {cancelling ? "Cancelling…" : "Cancel"}
      </button>
    {:else}
      <button
        class="send"
        disabled={!sendable}
        title="Send (Ctrl+Enter)"
        aria-keyshortcuts="Control+Enter Meta+Enter"
        onclick={() => onsend()}>Send</button
      >
    {/if}
  </div>
  <div class="toggles">
    <!-- M3.5: the control the model's shape dictates. A `none` row gets no
         control (a checkbox that cannot turn reasoning off was the M3 lie). -->
    {#if control === "switch"}
      <label class="toggle">
        <input
          type="checkbox"
          checked={switchChecked(shownLevel)}
          disabled={locked}
          onchange={onSwitch}
        />
        Reasoning
      </label>
    {:else if control === "dial" && reasoning !== null}
      <!-- M4: control THEN label, like the checkboxes — the visible text is
           "Reasoning" and the select's aria-label keeps the fuller name. -->
      <label class="toggle">
        <select
          class="level"
          aria-label="Reasoning effort"
          value={shownLevel}
          disabled={locked}
          onchange={onDial}
        >
          {#each reasoning.levels as level (level)}
            <option value={level}>{level}</option>
          {/each}
        </select>
        Reasoning
      </label>
    {/if}
    <label class="toggle">
      <input
        type="checkbox"
        bind:checked={toggles.stream}
        disabled={locked}
        onchange={persistDefaults}
      />
      Streaming
    </label>
  </div>
</div>

<style>
  .composer {
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
    border-radius: 10px;
  }

  .composer.dropping {
    outline: 2px dashed var(--accent);
    outline-offset: 4px;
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

  /* Matches the textarea's single-row height so the row stays level: the
   * icon sits in a 1.4 line box like the emoji it replaced. */
  .attach {
    flex-shrink: 0;
    background: var(--bg-elev);
    color: var(--fg);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: calc(0.55rem - 1px) 0.6rem;
    font: inherit;
    line-height: 1.4;
    cursor: pointer;
  }

  .attach:hover:not(:disabled) {
    background: var(--bg-hover);
  }

  .attach:focus-visible {
    outline: none;
    border-color: var(--accent);
  }

  .attach:disabled {
    color: var(--fg-dim);
    cursor: default;
    opacity: 0.6;
  }

  .chips {
    display: flex;
    flex-wrap: wrap;
    gap: 0.35rem;
    margin: 0;
    padding: 0;
    list-style: none;
  }

  .chip {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    max-width: 100%;
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.25rem 0.3rem 0.25rem 0.5rem;
    font-size: 0.8rem;
  }

  .chip.pending {
    opacity: 0.7;
  }

  .chip.failed {
    border-color: var(--danger);
    background: var(--danger-tint);
  }

  .thumb {
    width: 28px;
    height: 28px;
    object-fit: cover;
    border-radius: 4px;
    background: var(--bg-hover);
  }

  .name {
    max-width: 12rem;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .meta {
    color: var(--fg-dim);
    white-space: nowrap;
  }

  .meta.error {
    color: var(--danger);
    white-space: normal;
  }

  .x {
    background: none;
    border: 0;
    color: var(--fg-dim);
    font: inherit;
    font-size: 1rem;
    line-height: 1;
    padding: 0.1rem 0.3rem;
    border-radius: 4px;
    cursor: pointer;
  }

  .x:hover:not(:disabled) {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .x:disabled {
    cursor: default;
    opacity: 0.5;
  }

  .warn {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .toggles {
    display: flex;
    flex-wrap: wrap;
    gap: 0.2rem 1rem;
  }
  /* At 390 px the toggle row with a dial open wraps unless the column gap
   * shrinks (measured when the row was one control longer; kept because the
   * dial's select is the wide item and is still there). */
  @media (max-width: 480px) {
    .toggles {
      gap: 0.2rem 0.55rem;
    }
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

  .toggle .level {
    background: var(--bg-elev);
    color: var(--fg);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 0.1rem 0.3rem;
    font: inherit;
    font-size: 0.8rem;
  }

  .toggle .level:focus {
    outline: none;
    border-color: var(--accent);
  }

  .toggle:has(input:disabled),
  .toggle:has(select:disabled) {
    cursor: default;
    opacity: 0.6;
  }
</style>
