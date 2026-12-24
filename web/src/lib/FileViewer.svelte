<script lang="ts">
  /* One file of the project's store, in place of the list in the Files
   * panel. Non-modal, because it has Restore and Delete (showModal is kept
   * for read-only viewers). Loaded as its own chunk on first open.
   *
   * The body follows the reader: text (TextBody), a server-made image, a
   * PDF's first pages, or a card for a file stored as it is. History lists
   * the versions and can delete every older one at once; viewing an old
   * one is local state, never the URL, so one Back still closes the
   * viewer, and Download follows the version shown.
   * FileBrowser owns the history entry and the listing: it hears about a
   * change through `onchanged` and about the file's delete through
   * `ondeleted`, and tells the viewer that the project's files changed
   * (`revision`: an upload landed, or a chat's reply wrote or took back a
   * change), which may have changed this file; so does coming back to the
   * tab. A newer version found that way never replaces the one being read:
   * a banner offers it, and its changes. A version a chat's reply wrote
   * names that chat (a link to it), in History and the facts line. A web
   * page or drawing opens as its static preview; a text version with one
   * before it can show the changes between them. */
  import { onDestroy, onMount, tick, untrack } from "svelte";
  import {
    api,
    ApiError,
    fileDownloadUrl,
    fileImageUrl,
    filePageUrl,
    type FileEntry,
    type FileVersion,
    type PagesPreview,
    type PathStep,
    type TextPreview,
  } from "./api";
  import { formatSize, isMarkdownName } from "./attachments";
  import {
    changedSinceParts,
    count,
    deleteQuestion,
    kindLabel,
    type LinePart,
    lineText,
    NAME_TAKEN,
    newerVersionParts,
    olderVersionsDone,
    olderVersionsQuestion,
    readerNoteText,
    TEXT_PREVIEW_BYTES,
    versionDeleteQuestion,
    versionParts,
    writtenByParts,
  } from "./fileWords";
  import ChangesDialog from "./ChangesDialog.svelte";
  import { describeApiError, detailMessage, isPlainObject } from "./format";
  import Icon from "./Icon.svelte";
  import { previewOf } from "./preview";
  import { build, plainLeftClick, type Route } from "./router";
  import TextBody from "./TextBody.svelte";
  import { clearLeaveGuard, leaveAccepted, setLeaveGuard, type LeaveGuard } from "./leaveGuard";
  import { holdEdit, takeEdit } from "./unsentMemory";
  import { relativeTime } from "./time";

  let {
    projectId,
    fileId,
    focusOnMount = false,
    revision = 0,
    holdEdits = false,
    onclose,
    onopenfolder = () => {},
    onchanged = () => {},
    ondeleted = () => {},
    onnavigate = undefined,
  }: {
    projectId: string;
    fileId: string;
    focusOnMount?: boolean;
    /* The project's files revision (uploads, a chat's changes): a change
     * reloads the entry and History. */
    revision?: number;
    /* An encrypted project's: an edit its lock takes away is held in memory. */
    holdEdits?: boolean;
    onclose: () => void;
    /* A breadcrumb step: the folder's id, null for the top. */
    onopenfolder?: (folderId: string | null) => void;
    /* A rename, restore or version delete: the listing and usage are stale. */
    onchanged?: () => void;
    ondeleted?: (fileId: string) => void;
    /* A plain click on a chat's name (a modified one is the browser's). */
    onnavigate?: ((route: Route) => void) | undefined;
  } = $props();

  const GONE = "This file doesn't exist, or isn't yours.";
  const PREVIEW_FAILED = "The preview couldn't be made. Download the file to open it.";
  const NO_OLDER = "There are no older versions any more.";

  let entry = $state<FileEntry | null>(null);
  let path = $state<PathStep[]>([]);
  let error = $state<string | null>(null);
  let root = $state<HTMLElement | null>(null);
  let heading = $state<HTMLElement | null>(null);
  let banner = $state<HTMLElement | null>(null);
  let historyHeading = $state<HTMLElement | null>(null);
  let actionError = $state<string | null>(null);
  let done = $state("");
  /* Every action button is aria-disabled while busy, not disabled: a
   * browser drops focus from a control the moment it is disabled. */
  let busy = $state(false);
  let renaming = $state<{ value: string; error: string | null; busy: boolean } | null>(null);
  let destroyed = false;
  onDestroy(() => {
    destroyed = true;
  });

  /* The version on show: null = the current one. */
  let viewing = $state<FileVersion | null>(null);
  /* The version being read when a newer one arrived (a refresh never
   * swaps the body under the reader); null once they take the newer one. */
  let held = $state<FileVersion | null>(null);
  const shown = $derived(viewing ?? held ?? entry?.latest ?? null);
  const newer = $derived(viewing === null && held !== null && entry !== null && held.id !== entry.latest.id);
  /* The banner's Show changes: the version held against the newer one. */
  let comparing = $state<{ from: FileVersion; to: FileVersion } | null>(null);
  /* Versions whose PDF preview came back no_preview (the server has made
   * them stored-only; an old version's row here predates that). */
  let noPreview = $state<string[]>([]);
  const shownId = $derived(shown?.id ?? null);
  const shownReader = $derived(
    shown === null ? null : noPreview.includes(shown.id) ? "stored" : shown.reader,
  );

  type Body =
    | { id: string; kind: "text"; preview: TextPreview }
    | { id: string; kind: "pages"; preview: PagesPreview }
    | { id: string; kind: "failed"; message: string };
  let loaded = $state<Body | null>(null);
  const body = $derived(loaded !== null && loaded.id === shownId ? loaded : null);
  let brokenImage = $state<string | null>(null);
  /* A PDF page that fails to load (the cache may have let its set go) asks
   * for …/pages once more, which renders the set again, and then reloads
   * the pages that failed; a failure after that ends the preview. */
  let pageRetry = $state<{ id: string; asked: boolean; failed: number[] } | null>(null);

  let historyOpen = $state(false);
  let versions = $state<FileVersion[] | null>(null);
  let more = $state(false);
  let historyError = $state<string | null>(null);
  let loadingOlder = $state(false);
  let historyAsked = 0;

  /* The heading takes focus once it names the file (a heading already
   * focused is not read again when its text changes), unless focus has
   * gone somewhere shown meanwhile. */
  onMount(() => {
    void load().then(async () => {
      if (!focusOnMount || destroyed) return;
      await tick();
      const active = document.activeElement;
      if (active === null || active === document.body || active.closest("[hidden]") !== null) heading?.focus();
    });
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  });

  /* Back on this tab: a chat in another may have changed the file. */
  function onVisible(): void {
    if (document.visibilityState === "visible" && entry !== null) void refresh();
  }

  let seenRevision = untrack(() => revision);
  $effect(() => {
    const next = revision;
    if (next === seenRevision) return;
    seenRevision = next;
    untrack(() => void refresh());
  });

  async function load(): Promise<void> {
    try {
      const found = await api.files.get(projectId, fileId);
      if (destroyed) return;
      ({ entry, path } = found);
      resumeEdit();
    } catch (cause) {
      if (destroyed) return;
      error =
        cause instanceof ApiError && cause.status === 404
          ? GONE
          : describeApiError(cause, "Could not load this file");
    }
  }

  function errorCode(cause: unknown): unknown {
    return cause instanceof ApiError && isPlainObject(cause.detail) ? cause.detail.error : null;
  }

  /* The body's fetch, keyed on the version and its reader: an answer for a
   * version no longer shown is dropped. */
  $effect(() => {
    const id = shownId;
    const reader = shownReader;
    if (id === null || (reader !== "text" && reader !== "pdf")) return;
    pageRetry = null;
    let stale = false;
    void loadBody(id, reader, () => stale);
    return () => {
      stale = true;
    };
  });

  async function loadBody(id: string, reader: "text" | "pdf", stale: () => boolean): Promise<void> {
    try {
      if (reader === "text") {
        const preview = await api.files.text(projectId, fileId, id);
        if (!stale()) loaded = { id, kind: "text", preview };
      } else {
        const preview = await api.files.pages(projectId, fileId, id);
        if (!stale()) loaded = { id, kind: "pages", preview };
      }
    } catch (cause) {
      if (stale() || destroyed) return;
      if (errorCode(cause) === "no_preview") {
        noPreview = [...noPreview, id];
        void refresh();
        return;
      }
      loaded = { id, kind: "failed", message: bodyError(cause, reader) };
    }
  }

  function bodyError(cause: unknown, reader: "text" | "pdf"): string {
    if (cause instanceof ApiError && cause.status === 404) return "This version doesn't exist any more.";
    if (errorCode(cause) === "preview_failed") {
      return detailMessage((cause as ApiError).detail) ?? PREVIEW_FAILED;
    }
    return describeApiError(cause, reader === "text" ? "Could not load the text" : "Could not render the pages");
  }

  function pageFailed(id: string, page: number): void {
    if (pageRetry?.id !== id) {
      pageRetry = { id, asked: false, failed: [page] };
      void loadBody(id, "pdf", () => shownId !== id).then(() => {
        if (pageRetry?.id === id) pageRetry.asked = true;
      });
    } else if (!pageRetry.asked) {
      pageRetry.failed.push(page);
    } else {
      loaded = { id, kind: "failed", message: PREVIEW_FAILED };
    }
  }

  /* The entry again (and History as far as it was paged, if it is open):
   * after a change here, an upload, a chat's change, or a PDF the server
   * has just found unreadable. A newer latest leaves the version on screen
   * where it is. */
  async function refresh(): Promise<void> {
    try {
      const found = await api.files.get(projectId, fileId);
      if (destroyed) return;
      const reading = entry?.latest ?? null;
      if (viewing === null && held === null && reading !== null && found.entry.latest.id !== reading.id) {
        held = reading;
        done = lineText(newerVersionParts(found.entry.latest));
      } else if (held !== null && found.entry.latest.id === held.id) {
        held = null;
      }
      ({ entry, path } = found);
    } catch (cause) {
      /* While editing, the text stays until Save answers or they leave. */
      if (!destroyed && cause instanceof ApiError && cause.status === 404 && editing === null) error = GONE;
      return;
    }
    if (versions !== null) await loadHistory(versions.length);
  }

  const ENCODINGS: Record<string, string> = {
    "utf-8-bom": "UTF-8 with BOM",
    "utf-16": "UTF-16",
    "utf-32": "UTF-32",
  };

  /* "PNG · 1.2 MB · 1920 × 1080 · v3, 3 days ago". */
  function facts(version: FileVersion, name: string): string {
    const parts = [kindLabel(name, version.format), formatSize(version.size)];
    if (version.reader === "image" && version.image_width !== null && version.image_height !== null) {
      parts.push(`${version.image_width} × ${version.image_height}`);
    }
    if (version.reader === "pdf" && version.pdf_pages !== null) {
      parts.push(count(version.pdf_pages, "page", "pages"));
    }
    const encoding = ENCODINGS[version.text_encoding ?? ""];
    if (encoding !== undefined) parts.push(encoding);
    parts.push(`v${version.number}, ${relativeTime(version.created_at)}`);
    return parts.join(" · ");
  }

  /* ---- hand edit ---------------------------------------------------------------- */

  /* The version being edited, the textarea's value, and its value as the
   * browser first normalised it (`seed`: dirty means a difference from
   * that, never from the preview string, whose CRLFs the textarea drops). */
  type Editing = {
    base: FileVersion;
    value: string;
    seed: string | null;
    saving: boolean;
    error: string | null;
    conflict: FileEntry | null;
  };
  let editing = $state<Editing | null>(null);
  let editor = $state<HTMLTextAreaElement | null>(null);
  const BARE_CR = /\r(?!\n)/;

  const editable = $derived(
    editing === null &&
      viewing === null &&
      !newer &&
      shownReader === "text" &&
      body?.kind === "text" &&
      !body.preview.truncated &&
      !BARE_CR.test(body.preview.text),
  );

  function dirty(): boolean {
    return editing !== null && editing.seed !== null && editing.value !== editing.seed;
  }

  const guard: LeaveGuard = {
    dirty,
    message: () => `Discard your changes to ${entry?.name ?? "this file"}?`,
    state: () => editing?.value,
  };

  function onBeforeUnload(event: BeforeUnloadEvent): void {
    if (!dirty()) return;
    event.preventDefault();
    event.returnValue = "";
  }

  function stopGuarding(): void {
    clearLeaveGuard(guard);
    window.removeEventListener("beforeunload", onBeforeUnload);
  }
  onDestroy(() => {
    /* Not left by the person: the unlock ran out under it. */
    if (holdEdits && editing !== null && editing.seed !== null && dirty() && !leaveAccepted()) {
      holdEdit(projectId, { fileId, base: $state.snapshot(editing.base), value: editing.value, seed: editing.seed });
    }
    stopGuarding();
  });

  function resumeEdit(): void {
    const kept = takeEdit(projectId, fileId);
    if (kept === null) return;
    editing = { ...kept, saving: false, error: null, conflict: null };
    setLeaveGuard(guard);
    window.addEventListener("beforeunload", onBeforeUnload);
  }

  async function startEdit(): Promise<void> {
    if (!editable || shown === null || body?.kind !== "text") return;
    actionError = null;
    editing = { base: shown, value: body.preview.text, seed: null, saving: false, error: null, conflict: null };
    setLeaveGuard(guard);
    window.addEventListener("beforeunload", onBeforeUnload);
    await tick();
    if (editing === null || editor === null) return;
    editing.seed = editor.value;
    editing.value = editor.value;
    editor.focus();
  }

  function endEdit(): void {
    stopGuarding();
    editing = null;
  }

  function cancelEdit(): void {
    if (dirty() && !confirm(guard.message())) return;
    endEdit();
    void tick().then(() => heading?.focus());
  }

  async function saveEdit(base: string): Promise<void> {
    const current = editing;
    if (current === null || current.saving) return;
    current.saving = true;
    current.error = null;
    try {
      const saved = await api.files.editText(projectId, fileId, current.value, base);
      if (destroyed || editing !== current) return;
      endEdit();
      held = null;
      entry = saved.entry;
      done = saved.outcome === "edited" ? `Saved as version ${saved.entry.latest.number}.` : "No changes to save.";
      if (saved.outcome === "edited") onchanged();
      if (versions !== null) void loadHistory(versions.length);
      void tick().then(() => heading?.focus());
    } catch (cause) {
      if (destroyed || editing !== current) return;
      const detail = cause instanceof ApiError && isPlainObject(cause.detail) ? cause.detail : null;
      if (cause instanceof ApiError && cause.status === 409 && detail?.error === "changed_since") {
        current.conflict = detail.entry as FileEntry;
      } else {
        current.error = describeApiError(cause, "Could not save the file");
      }
    } finally {
      if (editing === current) current.saving = false;
    }
  }

  function overwrite(): void {
    const latest = editing?.conflict?.latest;
    if (latest === undefined) return;
    const question =
      `Save your text as the newest version, over version ${latest.number}? ` +
      `Version ${latest.number} stays in History.`;
    if (!confirm(question)) return;
    void saveEdit(latest.id);
  }

  /* ---- rename ------------------------------------------------------------------ */

  async function startRename(): Promise<void> {
    if (entry === null) return;
    actionError = null;
    renaming = { value: entry.name, error: null, busy: false };
    await tick();
    const input = root?.querySelector<HTMLInputElement>(".rename input");
    input?.focus();
    input?.select();
  }

  function stopRename(): void {
    renaming = null;
    void tick().then(() => heading?.focus());
  }

  async function saveRename(): Promise<void> {
    if (renaming === null || renaming.busy || entry === null) return;
    const name = renaming.value.trim();
    if (name === "" || name === entry.name) {
      stopRename();
      return;
    }
    renaming.busy = true;
    try {
      const renamed = await api.files.rename(projectId, fileId, name);
      if (destroyed) return;
      if (renamed.kind === "file") entry = renamed;
      renaming = null;
      onchanged();
      await tick();
      heading?.focus();
    } catch (cause) {
      if (renaming === null || destroyed) return;
      renaming.busy = false;
      renaming.error =
        cause instanceof ApiError && cause.status === 409
          ? NAME_TAKEN
          : describeApiError(cause, "Could not rename it");
    }
  }

  function onRenameKey(event: KeyboardEvent): void {
    if (event.key === "Enter") {
      event.preventDefault();
      void saveRename();
    } else if (event.key === "Escape") {
      event.preventDefault();
      stopRename();
    }
  }

  /* ---- delete ------------------------------------------------------------------ */

  async function removeFile(): Promise<void> {
    if (entry === null || busy) return;
    const target = entry;
    actionError = null;
    busy = true;
    try {
      const summary = await api.files.deleteSummary(projectId, fileId);
      if (destroyed || !confirm(deleteQuestion(target, summary))) return;
      await api.files.remove(projectId, fileId);
      if (!destroyed) ondeleted(fileId);
    } catch (cause) {
      if (!destroyed) actionError = describeApiError(cause, `Could not delete ${target.name}`);
    } finally {
      busy = false;
    }
  }

  /* ---- history ----------------------------------------------------------------- */

  async function toggleHistory(): Promise<void> {
    historyOpen = !historyOpen;
    if (historyOpen && versions === null) await loadHistory();
  }

  /* The first page, then older ones until `keep` rows are loaded (a
   * refresh keeps the rows the user paged to). */
  async function loadHistory(keep = 0): Promise<void> {
    const asked = ++historyAsked;
    try {
      let page = await api.files.versions(projectId, fileId);
      if (destroyed || asked !== historyAsked) return;
      let rows = page.versions;
      while (page.more && rows.length < keep && rows.length > 0) {
        page = await api.files.versions(projectId, fileId, rows[rows.length - 1].number);
        if (destroyed || asked !== historyAsked) return;
        rows = [...rows, ...page.versions];
      }
      versions = rows;
      more = page.more;
      historyError = null;
      const held = viewing;
      if (held !== null) viewing = rows.find((version) => version.id === held.id) ?? held;
    } catch (cause) {
      if (destroyed || asked !== historyAsked) return;
      historyError = describeApiError(cause, "Could not load the history");
    }
  }

  async function showOlder(): Promise<void> {
    const rows = versions;
    if (rows === null || rows.length === 0 || loadingOlder) return;
    const asked = historyAsked;
    loadingOlder = true;
    try {
      const page = await api.files.versions(projectId, fileId, rows[rows.length - 1].number);
      if (destroyed || asked !== historyAsked) return;
      versions = [...rows, ...page.versions];
      more = page.more;
      await tick();
      if (page.versions.length > 0) versionActions(page.versions[0].id)?.focus();
    } catch (cause) {
      if (!destroyed) historyError = describeApiError(cause, "Could not load older versions");
    } finally {
      loadingOlder = false;
    }
  }

  function versionActions(id: string): HTMLElement | null {
    const row = [...(root?.querySelectorAll<HTMLElement>("[data-version]") ?? [])].find(
      (element) => element.dataset.version === id,
    );
    return row?.querySelector<HTMLElement>("button, a") ?? null;
  }

  async function view(version: FileVersion): Promise<void> {
    viewing = version.id === entry?.latest.id ? null : version;
    if (viewing === null) held = null;
    await tick();
    (viewing === null ? heading : banner)?.focus();
  }

  async function backToCurrent(): Promise<void> {
    viewing = null;
    held = null;
    await tick();
    heading?.focus();
  }

  /* The newer version, in place of the one held. */
  async function showNewer(): Promise<void> {
    held = null;
    await tick();
    heading?.focus();
  }

  function follow(event: MouseEvent, route: Route): void {
    if (onnavigate === undefined || !plainLeftClick(event)) return;
    event.preventDefault();
    onnavigate(route);
  }

  async function restore(version: FileVersion): Promise<void> {
    if (busy) return;
    actionError = null;
    done = "";
    busy = true;
    try {
      const { entry: restored } = await api.files.restore(projectId, fileId, version.id);
      if (destroyed) return;
      entry = restored;
      viewing = null;
      held = null;
      done = `Restored version ${version.number} as version ${restored.latest.number}.`;
      onchanged();
      if (versions !== null) void loadHistory();
      await tick();
      heading?.focus();
    } catch (cause) {
      if (!destroyed) actionError = describeApiError(cause, `Could not restore version ${version.number}`);
    } finally {
      busy = false;
    }
  }

  async function removeVersion(version: FileVersion): Promise<void> {
    if (busy || !confirm(versionDeleteQuestion(version))) return;
    actionError = null;
    done = "";
    busy = true;
    const rows = versions ?? [];
    const at = rows.findIndex((row) => row.id === version.id);
    const next = rows[at + 1] ?? rows[at - 1] ?? null;
    try {
      await api.files.removeVersion(projectId, fileId, version.id);
      if (destroyed) return;
      versions = rows.filter((row) => row.id !== version.id);
      if (viewing?.id === version.id) viewing = null;
      if (held?.id === version.id) held = null;
      done = `Deleted version ${version.number}.`;
      onchanged();
      /* Other rows' frees_bytes may have changed with it. */
      await refresh();
      await tick();
      ((next === null ? null : versionActions(next.id)) ?? historyHeading)?.focus();
    } catch (cause) {
      if (!destroyed) actionError = describeApiError(cause, `Could not delete version ${version.number}`);
    } finally {
      busy = false;
    }
  }

  /* Everything below the version shown as current, so an upload landing
   * after the question can't take what the user saw as current. Versions
   * deleted elsewhere meanwhile (before the question: nothing is asked)
   * leave nothing to delete, which is said instead. */
  async function removeOlder(): Promise<void> {
    if (entry === null || busy) return;
    const { name, latest } = entry;
    actionError = null;
    done = "";
    busy = true;
    try {
      const summary = await api.files.olderVersionsSummary(projectId, fileId, latest.id);
      if (destroyed) return;
      if (summary.versions > 0 && !confirm(olderVersionsQuestion(name, summary))) return;
      const removed =
        summary.versions === 0 ? 0 : (await api.files.removeOlderVersions(projectId, fileId, latest.id)).removed;
      if (destroyed) return;
      viewing = null;
      held = null;
      done = removed === 0 ? NO_OLDER : olderVersionsDone(removed);
      if (removed > 0) onchanged();
      await refresh();
      await tick();
      historyHeading?.focus();
    } catch (cause) {
      if (!destroyed) actionError = describeApiError(cause, "Could not delete the older versions");
    } finally {
      busy = false;
    }
  }

  const pageNumbers = (pages: number) => Array.from({ length: pages }, (_, index) => index + 1);
  const latestId = $derived(entry?.latest.id ?? null);
  const markdown = $derived(isMarkdownName(entry?.name));
  const preview = $derived(
    entry === null || shown === null || shownReader !== "text" ? null : previewOf(projectId, fileId, entry.name, shown),
  );
  const changes = $derived(
    shown === null || shownReader !== "text" || typeof shown.previous_id !== "string"
      ? null
      : { projectId, fileId, fromVersionId: shown.previous_id, toVersionId: shown.id },
  );
</script>

{#snippet line(parts: LinePart[])}{#each parts as part, index (index)}{#if part.chat !== undefined}{@const route = { kind: "chat" as const, id: part.chat.id }}<a
        class="chat-link"
        href={build(route)}
        title={part.chat.title}
        onclick={(event) => follow(event, route)}>{part.text}</a
      >{:else}{part.text}{/if}{/each}{/snippet}

<div class="file-viewer" bind:this={root}>
  <div class="viewer-head">
    <button type="button" class="close secondary small" onclick={onclose}
      ><span aria-hidden="true">←</span> Close</button
    >
    {#if renaming !== null}
      <div class="rename">
        <input
          type="text"
          aria-label="New name for {entry?.name ?? 'the file'}"
          aria-invalid={renaming.error !== null}
          aria-describedby={renaming.error !== null ? "file-rename-error" : undefined}
          bind:value={renaming.value}
          disabled={renaming.busy}
          onkeydown={onRenameKey}
        />
        <button type="button" class="primary small" disabled={renaming.busy} onclick={() => void saveRename()}
          >Save</button
        >
        <button type="button" class="secondary small" disabled={renaming.busy} onclick={stopRename}
          >Cancel</button
        >
        {#if renaming.error !== null}
          <p class="error" id="file-rename-error" role="alert">{renaming.error}</p>
        {/if}
      </div>
    {:else}
      <h3 class="viewer-heading" tabindex="-1" bind:this={heading}>
        {entry?.name ?? (error === null ? "Loading…" : "File")}
      </h3>
      {#if entry !== null && editing === null}
        <button type="button" class="icon-button" aria-label="Rename" onclick={() => void startRename()}
          ><Icon name="pencil" /></button
        >
      {/if}
    {/if}
  </div>
  {#if entry !== null}
    <nav class="crumbs" aria-label="Folder">
      <button type="button" class="crumb" onclick={() => onopenfolder(null)}>All files</button>
      {#each path as step (step.id)}
        <span aria-hidden="true">›</span>
        <button type="button" class="crumb" onclick={() => onopenfolder(step.id)}>{step.name}</button>
      {/each}
    </nav>
  {/if}

  {#if error !== null}
    <p class="error" role="alert">{error}</p>
  {:else if entry !== null && shown !== null}
    <p class="hint facts">{facts(shown, entry.name)}{@render line(writtenByParts(shown) ?? [])}</p>
    <div class="actions" hidden={editing !== null}>
      {#if editable}
        <button type="button" class="secondary small" onclick={() => void startEdit()}
          ><Icon name="pencil" /> Edit</button
        >
      {/if}
      <a class="secondary small download" href={fileDownloadUrl(projectId, fileId, shown.id)} download
        ><Icon name="download" />
        {viewing === null ? "Download" : `Download version ${viewing.number}`}</a
      >
      <button
        type="button"
        class="secondary small"
        aria-expanded={historyOpen}
        aria-controls="file-history"
        onclick={() => void toggleHistory()}><Icon name="history" /> History</button
      >
      <button
        type="button"
        class="danger small"
        aria-disabled={busy ? "true" : undefined}
        onclick={() => void removeFile()}><Icon name="trash" /> Delete file</button
      >
    </div>
    {#if actionError !== null}
      <p class="error" role="alert">{actionError}</p>
    {/if}
    <p class="sr-only" aria-live="polite">{done}</p>

    {#if historyOpen}
      <section id="file-history" class="history" aria-labelledby="file-history-title">
        <div class="history-head">
          <h4 id="file-history-title" tabindex="-1" bind:this={historyHeading}>History</h4>
          {#if entry.version_count > 1}
            <button
              type="button"
              class="danger small"
              aria-disabled={busy ? "true" : undefined}
              onclick={() => void removeOlder()}>Delete all older versions</button
            >
          {/if}
        </div>
        {#if historyError !== null}
          <p class="error" role="alert">{historyError}</p>
        {/if}
        {#if versions === null}
          {#if historyError === null}
            <p class="hint">Loading…</p>
          {/if}
        {:else}
          <ul class="versions">
            {#each versions as version (version.id)}
              {@const current = version.id === latestId}
              <li
                class="version"
                class:shown={version.id === shown.id}
                aria-current={version.id === shown.id ? "true" : undefined}
                data-version={version.id}
              >
                <span class="line"
                  >{@render line(versionParts(version))}{#if current}{" "}<span class="badge current">current</span
                    >{/if}</span
                >
                <span class="version-actions">
                  {#if version.id !== shown.id}
                    <button
                      type="button"
                      class="secondary small"
                      aria-label="View version {version.number}"
                      onclick={() => void view(version)}>View</button
                    >
                  {/if}
                  <a
                    class="secondary small"
                    href={fileDownloadUrl(projectId, fileId, version.id)}
                    download
                    aria-label="Download version {version.number}">Download</a
                  >
                  {#if !current && !version.same_as_current}
                    <button
                      type="button"
                      class="secondary small"
                      aria-disabled={busy ? "true" : undefined}
                      aria-label="Restore version {version.number}"
                      onclick={() => void restore(version)}>Restore</button
                    >
                  {/if}
                  {#if !current}
                    <button
                      type="button"
                      class="danger small"
                      aria-disabled={busy ? "true" : undefined}
                      aria-label="Delete version {version.number}"
                      onclick={() => void removeVersion(version)}>Delete</button
                    >
                  {/if}
                </span>
              </li>
            {/each}
          </ul>
          {#if more}
            <button
              type="button"
              class="secondary small older"
              disabled={loadingOlder}
              onclick={() => void showOlder()}>{loadingOlder ? "Loading…" : "Show older"}</button
            >
          {/if}
        {/if}
      </section>
    {/if}

    {#if newer && held !== null && entry !== null}
      {@const from = held}
      {@const to = entry.latest}
      <div class="banner newer">
        <p>{@render line(newerVersionParts(to))}</p>
        <button type="button" class="secondary small" onclick={() => void showNewer()}>Show it</button>
        {#if from.reader === "text" && to.reader === "text"}
          <button type="button" class="secondary small" onclick={() => (comparing = { from, to })}>Show changes</button>
        {/if}
      </div>
    {/if}

    {#if viewing !== null}
      <div class="banner">
        <p tabindex="-1" bind:this={banner}>Viewing version {viewing.number}.</p>
        <button type="button" class="secondary small" onclick={() => void backToCurrent()}
          >Back to current</button
        >
        {#if !viewing.same_as_current}
          {@const old = viewing}
          <button
            type="button"
            class="secondary small"
            aria-disabled={busy ? "true" : undefined}
            onclick={() => void restore(old)}
            >Restore</button
          >
        {/if}
      </div>
    {/if}

    <div class="body">
      {#if editing !== null}
        {@const edit = editing}
        {#if edit.conflict !== null}
          {@const to = edit.conflict.latest}
          <div class="banner conflict" role="alert">
            <p>{@render line(changedSinceParts(to))}</p>
            {#if to.reader === "text"}
              <button
                type="button"
                class="secondary small"
                onclick={() => (comparing = { from: edit.base, to })}>Show changes</button
              >
            {/if}
            <button type="button" class="secondary small" disabled={edit.saving} onclick={overwrite}
              >Overwrite</button
            >
          </div>
        {/if}
        <textarea
          class="edit-text"
          aria-label="Text of {entry.name}"
          bind:this={editor}
          bind:value={edit.value}
          spellcheck="false"
          autocomplete="off"
          autocapitalize="off"
          {...{ autocorrect: "off" }}
          wrap="off"
          readonly={edit.saving}
        ></textarea>
        {#if edit.error !== null}
          <p class="error" role="alert">{edit.error}</p>
        {/if}
        <div class="edit-actions">
          <button
            type="button"
            class="primary small"
            disabled={edit.saving || edit.seed === null || edit.value === edit.seed}
            onclick={() => void saveEdit(edit.base.id)}>{edit.saving ? "Saving…" : "Save"}</button
          >
          <button type="button" class="secondary small" disabled={edit.saving} onclick={cancelEdit}
            >Cancel</button
          >
        </div>
      {:else if shownReader === "text"}
        {#if body?.kind === "text" && body.preview.truncated}
          <p class="hint truncated">
            Showing the first {formatSize(TEXT_PREVIEW_BYTES)} of {formatSize(shown.size)}. Download
            for the whole file.
          </p>
        {/if}
        {#key shown.id}
          <TextBody
            text={body?.kind === "text" ? body.preview.text : null}
            error={body?.kind === "failed" ? body.message : null}
            {markdown}
            {preview}
            {changes}
          />
        {/key}
      {:else if shownReader === "image"}
        {#if brokenImage === shown.id}
          <p class="state error" role="alert">The preview couldn't be made. Download the file to view it.</p>
        {:else}
          {@const image = shown}
          <img
            class="image"
            src={fileImageUrl(projectId, fileId, image.id)}
            alt={entry.name}
            width={image.image_width ?? undefined}
            height={image.image_height ?? undefined}
            onerror={() => (brokenImage = image.id)}
          />
        {/if}
      {:else if shownReader === "pdf"}
        {#if body === null}
          <p class="state" role="status">Rendering pages…</p>
        {:else if body.kind === "failed"}
          <p class="state error" role="alert">{body.message}</p>
        {:else if body.kind === "pages"}
          {@const version = body.id}
          {#if body.preview.limited}
            <p class="hint limited">
              Showing {body.preview.pages} of {body.preview.total} pages. Download for the whole file.
            </p>
          {/if}
          <div class="pages">
            {#each pageNumbers(body.preview.pages) as page (page)}
              {#key pageRetry?.id === version && pageRetry.asked && pageRetry.failed.includes(page)}
                <img
                  loading="lazy"
                  src={filePageUrl(projectId, fileId, version, page)}
                  alt="Page {page}"
                  onerror={() => pageFailed(version, page)}
                />
              {/key}
            {/each}
          </div>
        {/if}
      {:else}
        <div class="stored-card">
          <Icon name="file" />
          <div class="card-text">
            <p class="card-kind">{kindLabel(entry.name, shown.format)} · {formatSize(shown.size)}</p>
            <p class="hint reason">
              {shown.reader === "stored"
                ? readerNoteText(shown.reader_note)
                : "This PDF can't be previewed. Download it to open it."}
            </p>
          </div>
          <a class="secondary small download" href={fileDownloadUrl(projectId, fileId, shown.id)} download
            ><Icon name="download" /> Download</a
          >
        </div>
      {/if}
    </div>
  {/if}
</div>
{#if comparing !== null && entry !== null}
  <ChangesDialog
    {projectId}
    {fileId}
    fromVersionId={comparing.from.id}
    toVersionId={comparing.to.id}
    title={`Changes in ${entry.name}, version ${comparing.from.number} to ${comparing.to.number}`}
    onclose={() => (comparing = null)}
  />
{/if}

<style>
  .file-viewer {
    display: flex;
    flex-direction: column;
    gap: 0.6rem;
    min-width: 0;
  }

  .viewer-head {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    min-width: 0;
  }

  .viewer-heading {
    margin: 0;
    min-width: 0;
    font-size: 1rem;
    overflow-wrap: anywhere;
  }

  .viewer-heading:focus,
  .history h4:focus,
  .banner p:focus {
    outline: none;
  }

  .icon-button {
    flex-shrink: 0;
    border: 0;
    background: none;
    color: var(--fg-dim);
    padding: 0.25rem 0.4rem;
    border-radius: 6px;
    font: inherit;
    cursor: pointer;
  }

  .icon-button:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .rename {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.3rem 0.4rem;
  }

  .rename input {
    flex: 1;
    min-width: 8rem;
  }

  .rename .error {
    flex-basis: 100%;
  }

  .hint,
  .error,
  .state {
    margin: 0;
  }

  .facts {
    font-size: 0.82rem;
  }

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  .crumbs {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.3rem;
    font-size: 0.85rem;
    color: var(--fg-dim);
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

  .crumb:hover {
    background: var(--bg-hover);
  }

  .actions,
  .version-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
  }

  :is(.danger, .secondary)[aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }

  .download,
  .version-actions a {
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
    text-decoration: none;
  }

  .history {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }

  .history-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem 0.8rem;
  }

  .history h4 {
    margin: 0;
    font-size: 0.9rem;
  }

  .versions {
    list-style: none;
    margin: 0;
    padding: 0;
    border: 1px solid var(--border);
    border-radius: 10px;
  }

  .version {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.4rem 0.8rem;
    padding: 0.45rem 0.7rem;
    font-size: 0.88rem;
  }

  .version + .version {
    border-top: 1px solid var(--border);
  }

  .version.shown {
    background: var(--accent-tint);
  }

  .line {
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .badge.current {
    margin-left: 0.25rem;
    padding: 0.05rem 0.45rem;
    border: 1px solid var(--accent);
    border-radius: 999px;
    color: var(--accent-text);
    font-size: 0.75rem;
  }

  .older {
    align-self: flex-start;
  }

  .banner {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem 0.8rem;
    padding: 0.5rem 0.7rem;
    border: 1px solid var(--accent);
    border-radius: 8px;
    background: var(--accent-tint);
  }

  .banner p {
    margin: 0;
    flex: 1;
    min-width: 10rem;
    font-weight: 600;
  }

  .chat-link {
    color: var(--accent-text);
  }

  .edit-text {
    width: 100%;
    min-height: 24rem;
    resize: vertical;
    font-family: var(--font-mono);
    font-size: 0.85rem;
    line-height: 1.45;
    white-space: pre;
    overflow: auto;
    box-sizing: border-box;
  }

  .edit-actions {
    display: flex;
    gap: 0.5rem;
  }

  .body {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
    min-width: 0;
  }

  .state {
    font-size: 0.9rem;
    color: var(--fg-dim);
  }

  .state.error {
    color: var(--danger);
  }

  .image,
  .pages img {
    display: block;
    max-width: 100%;
    height: auto;
    border: 1px solid var(--border);
    border-radius: 6px;
    background: var(--bg);
  }

  .image {
    align-self: flex-start;
  }

  .pages {
    display: flex;
    flex-direction: column;
    gap: 0.6rem;
  }

  .stored-card {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.6rem 0.9rem;
    padding: 0.8rem 1rem;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--bg-elev);
  }

  .stored-card > :global(.icon) {
    font-size: 1.4rem;
    color: var(--fg-dim);
  }

  .card-text {
    flex: 1;
    min-width: 12rem;
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
  }

  .card-kind {
    margin: 0;
    font-weight: 600;
  }
</style>
