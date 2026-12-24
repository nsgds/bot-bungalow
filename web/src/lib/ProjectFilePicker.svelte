<script lang="ts">
  /* "From project files": the project's folders in a panel inside the
   * composer (not a dialog), one folder at a time under a breadcrumb.
   * Files are picked with checkboxes across folders, up to the slots the
   * message has left; a file this model can't take is shown disabled with
   * the reason as text. Only the reader and vision are judged here: fit,
   * size and the page limit come back from the server on the file's chip.
   * Focus starts on the heading; the composer moves it after Attach and
   * Cancel. */
  import { onMount, tick } from "svelte";
  import { api, ApiError, type FileEntry, type FolderListing, type PathStep } from "./api";
  import { formatSize, formatTokens, MAX_ATTACHMENTS, pageCount, PICTURE_TOKENS_FLOOR } from "./attachments";
  import { ALL_FILES, cantAttachReason, count, kindLabel } from "./fileWords";
  import Icon from "./Icon.svelte";

  let {
    projectId,
    vision,
    slots,
    pictureTokens = PICTURE_TOKENS_FLOOR,
    onattach,
    oncancel,
  }: {
    projectId: string;
    vision: boolean;
    /* How many more the message can take. */
    slots: number;
    /* What one picture (an image, a PDF page) counts for on this model. */
    pictureTokens?: number;
    onattach: (entries: FileEntry[]) => void;
    oncancel: () => void;
  } = $props();

  const id = `picker-${++pickerCount}`;

  let listing = $state<FolderListing | null>(null);
  let failed = $state(false);
  let retrying = $state(false);
  let notice = $state<string | null>(null);
  let chosen = $state<FileEntry[]>([]);
  let heading = $state<HTMLElement | null>(null);
  let currentCrumb = $state<HTMLElement | null>(null);
  let removeList = $state<HTMLElement | null>(null);
  let attachButton = $state<HTMLButtonElement | null>(null);
  let wanted: string | null = null;
  let asked = 0;

  onMount(() => {
    heading?.focus();
    void open(null);
  });

  async function open(folderId: string | null): Promise<boolean> {
    const ask = ++asked;
    wanted = folderId;
    try {
      const next = await api.files.list(projectId, folderId);
      if (ask !== asked) return false;
      listing = next;
      failed = false;
      return true;
    } catch (cause) {
      if (ask !== asked) return false;
      if (folderId !== null && cause instanceof ApiError && cause.status === 404 && cause.detail === "folder not found") {
        notice = "That folder is no longer there.";
        return open(null);
      }
      failed = true;
      return false;
    }
  }

  /* A folder opened from its row or the breadcrumb: focus goes to its name
   * there, as the control pressed is gone. */
  async function go(folderId: string | null): Promise<void> {
    notice = null;
    if (await open(folderId)) {
      await tick();
      currentCrumb?.focus();
    }
  }

  async function retry(): Promise<void> {
    if (retrying) return;
    retrying = true;
    await open(wanted);
    retrying = false;
  }

  const crumbs = $derived.by((): PathStep[] => {
    if (listing === null || listing.folder.id === null) return [];
    const { id: folderId, name, path } = listing.folder;
    return [...path.filter((step) => step.id !== folderId), { id: folderId, name: name ?? "" }];
  });
  const files = $derived(
    (listing?.entries ?? []).filter((entry): entry is FileEntry => entry.kind === "file"),
  );
  const blocked = $derived(files.filter((entry) => cantAttachReason(entry.latest, vision) !== null).length);
  const full = $derived(chosen.length >= slots);
  /* The message took more meanwhile (a drop, a paste, a Retry). */
  const over = $derived(chosen.length > slots);
  const capShown = $derived(
    over || (full && files.some((entry) => !isChosen(entry.id) && cantAttachReason(entry.latest, vision) === null)),
  );
  const EMPTY_PROJECT =
    "No files in this project yet. Drop files on the message box, or upload them on the project's Files tab.";
  const EMPTY_FOLDER = "This folder is empty.";
  const CAP_LINE = `At most ${MAX_ATTACHMENTS} attachments per message.`;

  /* What the listing holds, for the status region. */
  const contents = $derived.by((): string => {
    if (listing === null) return failed ? "" : "Loading files…";
    if (listing.entries.length === 0) return listing.folder.id === null ? EMPTY_PROJECT : EMPTY_FOLDER;
    const folders = listing.entries.length - files.length;
    const parts = [folders > 0 ? count(folders, "folder", "folders") : "", files.length > 0 ? count(files.length, "file", "files") : ""];
    return `${parts.filter((part) => part !== "").join(", ")}.`;
  });

  function isChosen(entryId: string): boolean {
    return chosen.some((entry) => entry.id === entryId);
  }

  function toggle(entry: FileEntry): void {
    if (isChosen(entry.id)) chosen = chosen.filter((row) => row.id !== entry.id);
    else if (!full) chosen = [...chosen, entry];
  }

  /* The next Remove takes a removed name's place, else the one before;
   * with none left, Attach. */
  async function unchoose(event: Event, entryId: string): Promise<void> {
    const buttons = [...(removeList?.querySelectorAll<HTMLElement>("button") ?? [])];
    const at = buttons.indexOf(event.currentTarget as HTMLElement);
    chosen = chosen.filter((row) => row.id !== entryId);
    await tick();
    const left = [...(removeList?.querySelectorAll<HTMLElement>("button") ?? [])];
    (left[at] ?? left[at - 1] ?? attachButton)?.focus();
  }

  function attach(): void {
    if (chosen.length === 0 || over) return;
    onattach([...chosen]);
  }

  /* "Text · 12 KB · ~3,100 tokens": text by the server's estimate, pictures
   * at the model's own cost. */
  function costLine(entry: FileEntry): string {
    const version = entry.latest;
    switch (version.reader) {
      case "text":
        return version.text_chars === null
          ? `Text · ${formatSize(version.size)}`
          : `Text · ${formatSize(version.size)} · ${formatTokens(Math.ceil(version.text_chars / 4))}`;
      case "image": {
        const size =
          version.image_width !== null && version.image_height !== null
            ? `${version.image_width} × ${version.image_height}`
            : formatSize(version.size);
        return `Image · ${size} · ${formatTokens(pictureTokens)}`;
      }
      case "pdf":
        return version.pdf_pages === null
          ? `PDF · ${formatSize(version.size)}`
          : `PDF · ${pageCount(version.pdf_pages)} · ${formatTokens(version.pdf_pages * pictureTokens)}`;
      default:
        return `${kindLabel(entry.name, version.format)} · ${formatSize(version.size)}`;
    }
  }

  function onkeydown(event: KeyboardEvent): void {
    if (event.key !== "Escape") return;
    event.preventDefault();
    event.stopPropagation();
    oncancel();
  }
</script>

<script module lang="ts">
  let pickerCount = 0;
</script>

<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<section class="project-picker forms" aria-labelledby="{id}-title" {onkeydown}>
  <h2 class="title" id="{id}-title" tabindex="-1" bind:this={heading}>Attach from project files</h2>
  <!-- One region, in the page from the start, speaks for the lines below. -->
  <p class="sr-only" role="status">
    {#if notice !== null}<span>{notice}</span>{/if}
    <span>{contents}</span>
    {#if capShown}<span>{CAP_LINE}</span>{/if}
  </p>
  <nav class="crumbs" aria-label="Folder">
    <Icon name="folder" />
    {#if crumbs.length === 0}
      <span class="crumb current" aria-current="location" tabindex="-1" bind:this={currentCrumb}>{ALL_FILES}</span>
    {:else}
      <button type="button" class="crumb" onclick={() => void go(null)}>{ALL_FILES}</button>
      {#each crumbs as step, index (step.id)}
        <span class="sep" aria-hidden="true">›</span>
        {#if index === crumbs.length - 1}
          <span class="crumb current" aria-current="location" tabindex="-1" bind:this={currentCrumb}
            >{step.name}</span
          >
        {:else}
          <button type="button" class="crumb" onclick={() => void go(step.id)}>{step.name}</button>
        {/if}
      {/each}
    {/if}
  </nav>
  <div class="body">
    {#if notice !== null}
      <p class="line">{notice}</p>
    {/if}
    {#if capShown}
      <p class="line" id="{id}-cap">{CAP_LINE}</p>
    {/if}
    {#if failed}
      <div class="line error" role="alert">
        <span>Couldn't load the files.</span>
        <button
          type="button"
          class="secondary small"
          aria-disabled={retrying ? "true" : undefined}
          onclick={() => void retry()}>{retrying ? "Retrying…" : "Retry"}</button
        >
      </div>
    {/if}
    {#if listing === null}
      {#if !failed}
        <p class="line">Loading files…</p>
      {/if}
    {:else if listing.entries.length === 0}
      <p class="line">{listing.folder.id === null ? EMPTY_PROJECT : EMPTY_FOLDER}</p>
    {:else}
      {#if blocked > 0}
        <p class="line">{count(blocked, "file", "files")} here can't be attached with this model.</p>
      {/if}
      <ul class="rows">
        {#each listing.entries as entry (entry.id)}
          {#if entry.kind === "folder"}
            <li>
              <button type="button" class="picker-folder" onclick={() => void go(entry.id)}
                ><Icon name="folder" /> <span class="name">{entry.name}</span></button
              >
            </li>
          {:else}
            {@const reason = cantAttachReason(entry.latest, vision)}
            {@const checked = isChosen(entry.id)}
            {@const capped = reason === null && !checked && full}
            <li class="picker-row" class:blocked={reason !== null}>
              <label>
                <input
                  type="checkbox"
                  {checked}
                  disabled={reason !== null || capped}
                  aria-describedby={[
                    `${id}-cost-${entry.id}`,
                    reason !== null ? `${id}-why-${entry.id}` : "",
                    capped ? `${id}-cap` : "",
                  ]
                    .filter((part) => part !== "")
                    .join(" ")}
                  onchange={() => toggle(entry)}
                />
                <span class="name">{entry.name}</span>
              </label>
              <span class="cost" id="{id}-cost-{entry.id}">{costLine(entry)}</span>
              {#if reason !== null}
                <span class="why" id="{id}-why-{entry.id}">{reason}</span>
              {/if}
            </li>
          {/if}
        {/each}
      </ul>
    {/if}
  </div>
  <div class="actions">
    {#if chosen.length > 0}
      <details class="chosen">
        <summary>{chosen.length} selected</summary>
        <ul bind:this={removeList}>
          {#each chosen as entry (entry.id)}
            <li>
              <span class="name">{entry.name}</span>
              <button
                type="button"
                class="secondary small"
                aria-label="Remove {entry.name}"
                onclick={(event) => void unchoose(event, entry.id)}>Remove</button
              >
            </li>
          {/each}
        </ul>
      </details>
    {/if}
    <div class="buttons">
      <button
        type="button"
        class="primary"
        bind:this={attachButton}
        aria-disabled={chosen.length === 0 || over ? "true" : undefined}
        aria-describedby={over ? `${id}-cap` : undefined}
        onclick={attach}>{chosen.length === 0 ? "Attach" : `Attach ${chosen.length}`}</button
      >
      <button type="button" class="secondary" onclick={oncancel}>Cancel</button>
    </div>
  </div>
</section>

<style>
  .project-picker {
    display: flex;
    flex-direction: column;
    gap: 0.45rem;
    max-height: min(60dvh, 32rem);
    padding: 0.6rem 0.7rem;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--bg-elev);
  }

  .title {
    margin: 0;
    font-size: 0.95rem;
  }

  .title:focus,
  .crumb.current:focus {
    outline: none;
  }

  .crumbs {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.2rem 0.3rem;
    font-size: 0.9rem;
  }

  .crumbs > :global(.icon) {
    color: var(--accent-text);
  }

  .crumb {
    border: 0;
    background: none;
    padding: 0.1rem 0.3rem;
    border-radius: 6px;
    color: var(--accent-text);
    font: inherit;
    cursor: pointer;
    overflow-wrap: anywhere;
  }

  button.crumb:hover {
    background: var(--bg-hover);
  }

  .crumb.current {
    color: var(--fg);
    font-weight: 650;
    cursor: default;
  }

  .sep {
    color: var(--fg-dim);
  }

  /* The list scrolls; the action row stays on screen. */
  .body {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
  }

  .line {
    margin: 0;
    font-size: 0.82rem;
    color: var(--fg-dim);
  }

  .line.error {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem;
    color: var(--danger);
  }

  .rows {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
  }

  .picker-folder {
    display: flex;
    align-items: center;
    gap: 0.45rem;
    width: 100%;
    padding: 0.35rem 0.4rem;
    border: 0;
    border-radius: 6px;
    background: none;
    color: var(--fg);
    font: inherit;
    font-size: 0.9rem;
    text-align: left;
    cursor: pointer;
  }

  .picker-folder:hover {
    background: var(--bg-hover);
  }

  .picker-row {
    display: flex;
    flex-direction: column;
    gap: 0.05rem;
    padding: 0.3rem 0.4rem;
    border-radius: 6px;
  }

  .picker-row label {
    flex-direction: row;
    align-items: center;
    gap: 0.45rem;
    color: var(--fg);
    font-size: 0.9rem;
    font-weight: 500;
    cursor: pointer;
  }

  .picker-row input {
    accent-color: var(--accent);
    margin: 0;
  }

  .picker-row.blocked label {
    cursor: default;
  }

  .name {
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .cost,
  .why {
    padding-left: 1.45rem;
    font-size: 0.78rem;
    color: var(--fg-dim);
  }

  .why {
    color: var(--fg);
  }

  .actions {
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    padding-top: 0.45rem;
    border-top: 1px solid var(--border);
  }

  .chosen {
    font-size: 0.85rem;
  }

  .chosen ul {
    list-style: none;
    margin: 0.3rem 0 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.25rem;
    max-height: 8rem;
    overflow-y: auto;
  }

  .chosen li {
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }

  .chosen li .name {
    flex: 1;
  }

  .buttons {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
  }

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  .buttons .primary[aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }
</style>
