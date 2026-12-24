<script lang="ts">
  /* The project's files: the folder listing with its breadcrumb, uploads
   * (pickers, and the whole panel as a drop zone), new folders, rename,
   * download and delete, selecting rows to move or delete several, and the
   * open file's viewer or the move picker in place of the list.
   *
   * The open file is in the URL (/p/<id>/files/<fid>), so Back closes the
   * viewer; the folder is not, but lives in the page's history entry
   * (history.state.folder), so Back from a chat or a reload returns to it
   * without adding entries. The selection belongs to the folder shown and
   * is never saved: another folder clears it, a refresh prunes it, and it
   * stays while a file is open or the other tab is shown.
   *
   * A row a chat's reply changed since the owner last looked carries a
   * mark (`changed_unseen`). Each time the panel is shown a visit starts:
   * its listing lands first, then the tab is marked seen, and every later
   * listing of the visit (another folder, a refresh) is marked against the
   * stamp that replaced, so the marks last the visit and the next one
   * clears them. */
  import { mayLeave } from "./leaveGuard";
  import { onDestroy, onMount, tick, untrack } from "svelte";
  import {
    api,
    ApiError,
    fileDownloadUrl,
    type EntriesDeleteSummary,
    type Entry,
    type EntryDeleteSummary,
    type FileEntry,
    type FolderListing,
    type MoveResult,
    type PathStep,
    type Storage,
  } from "./api";
  import { formatSize, isFileDrag } from "./attachments";
  import {
    ALL_FILES,
    bulkDeleteNotice,
    bulkDeleteQuestion,
    count,
    deleteQuestion,
    folderLabel as labelOf,
    kindLabel,
    moveNotice,
    NAME_TAKEN,
    num,
    selectedLine,
  } from "./fileWords";
  import { collectDrop, dropFallback, picked, walk, type WalkResult } from "./folderWalk";
  import { describeApiError } from "./format";
  import Icon from "./Icon.svelte";
  import MovePicker from "./MovePicker.svelte";
  import { build, plainLeftClick, type Route } from "./router";
  import { relativeTime } from "./time";
  import { enqueueBatch, uploadRevision } from "./uploads.svelte";

  let {
    projectId,
    file = null,
    navigate,
    heading = null,
    shown = true,
    holdEdits = false,
  }: {
    projectId: string;
    /* The open file's id (from the URL), or null. */
    file?: string | null;
    navigate: (path: string, mode?: "push" | "replace") => void;
    /* Where focus lands when no row can take it (the page's Files tab). */
    heading?: HTMLElement | null;
    /* The panel is on screen (the page's Files tab is shown). */
    shown?: boolean;
    /* As the viewer's. */
    holdEdits?: boolean;
  } = $props();

  const loadViewer = () => import("./FileViewer.svelte");
  const folderPicking =
    typeof HTMLInputElement !== "undefined" && "webkitdirectory" in HTMLInputElement.prototype;
  const projectPath = untrack(() => build({ kind: "project", id: projectId }));

  let root = $state<HTMLElement | null>(null);
  let filesInput = $state<HTMLInputElement | null>(null);
  let folderInput = $state<HTMLInputElement | null>(null);
  let folderId = $state<string | null>(null);
  let listing = $state<FolderListing | null>(null);
  /* A listing that failed, and what Retry asks for again. */
  let listError = $state<{ message: string; id: string | null; remember: boolean } | null>(null);
  let retrying = $state(false);
  let reading = $state(false);
  let error = $state<string | null>(null);
  let notice = $state<string | null>(null);
  let storage = $state<Storage | null>(null);
  let dragging = $state(false);
  let menuFor = $state<string | null>(null);
  let menus = $state<Record<string, HTMLElement | null>>({});
  let renaming = $state<{ id: string; value: string; error: string | null; busy: boolean } | null>(
    null,
  );
  let naming = $state<{ value: string; error: string | null; busy: boolean } | null>(null);
  let newFolderButton = $state<HTMLButtonElement | null>(null);
  let selected = $state<ReadonlySet<string>>(new Set());
  /* Where a Shift range starts: the row last ticked or unticked. */
  let anchor: string | null = null;
  let selectAllBox = $state<HTMLInputElement | null>(null);
  let bar = $state<HTMLElement | null>(null);
  let barHeight = $state(0);
  let announcement = $state("");
  let deleting = $state(false);
  /* The move picker, in place of the list; `opener` takes focus back. */
  let currentCrumb = $state<HTMLElement | null>(null);
  let moving = $state<{
    items: Entry[];
    from: { id: string | null; path: PathStep[] };
    opener: HTMLElement | null;
    /* The bar's Move…: the selection it moved is done with. A row's own
     * Move to… leaves the rest of the selection alone. */
    ofSelection: boolean;
  } | null>(null);

  /* The viewer follows the URL, except that a close hides it at once
   * rather than when Back lands (a Back never tells the viewer). */
  let localFile = $state<string | null>(untrack(() => file));
  let syncedFile: string | null = untrack(() => file);
  /* The file this page pushed: closing it goes Back, leaving no stop. */
  let pushedFile: string | null = null;
  let focusViewer = $state(false);
  let savedScroll: number | null = null;
  let listAsked = 0;
  /* What the latest openFolder asked for. A refresh re-asks it, so one that
   * lands while a navigation is in flight never supersedes it. */
  let wanted: { id: string | null; remember: boolean } = { id: null, remember: false };
  let destroyed = false;
  onDestroy(() => {
    destroyed = true;
  });
  /* This visit's seen mark is still to send; once sent, the stamp it
   * replaced, which the visit's later listings are marked against. */
  let seenPending = false;
  /* Never looked before this visit: every chat's change counts. */
  const NEVER_SEEN = "1970-01-01T00:00:00+00:00";
  let visitSince: Promise<string | null> | null = null;
  let wasShown = false;

  const crumbs = $derived.by((): PathStep[] => {
    if (listing === null || listing.folder.id === null) return [];
    const { id, name, path } = listing.folder;
    const above = path.filter((step) => step.id !== id);
    return [...above, { id, name: name ?? "" }];
  });
  const folderLabel = $derived(labelOf(crumbs.map((step) => step.name)));
  const rows = $derived(listing?.entries ?? []);
  const chosen = $derived(rows.filter((row) => selected.has(row.id)));
  const allSelected = $derived(rows.length > 0 && chosen.length === rows.length);

  onMount(() => {
    const opened = file;
    if (opened === null) {
      void openFolder(rememberedFolder(), { remember: false });
    } else {
      /* A deep link: the list behind the viewer is the file's folder. */
      void api.files
        .get(projectId, opened)
        .then(({ entry }) => entry.parent_id)
        .catch(() => rememberedFolder())
        .then((parent) => openFolder(parent, { remember: false }));
    }
    void loadStorage();
    window.addEventListener("popstate", onPopState);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.removeEventListener("popstate", onPopState);
      document.removeEventListener("visibilitychange", onVisible);
    };
  });

  /* Back on this tab: a chat in another may have changed files meanwhile. */
  function onVisible(): void {
    if (document.visibilityState !== "visible") return;
    refreshListing();
    void loadStorage();
  }

  function rememberedFolder(): string | null {
    const remembered = (history.state as { folder?: unknown } | null)?.folder;
    return typeof remembered === "string" ? remembered : null;
  }

  /* Only on the page's own entry: a file's entry never carries it. */
  function rememberFolder(): void {
    if (location.pathname !== projectPath) return;
    history.replaceState({ ...(history.state ?? {}), folder: folderId }, "");
  }

  function onPopState(): void {
    if (location.pathname !== projectPath) return;
    const target = rememberedFolder();
    if (target !== wanted.id) void openFolder(target, { remember: false });
  }

  /* A folder gone (deleted elsewhere, or a stale history entry) falls
   * back to the top quietly. Any other failure keeps the listing shown,
   * with the error and a Retry above it, until a navigation lands or a
   * refresh lists the folder it was about. */
  async function openFolder(
    id: string | null,
    options: { remember?: boolean; refresh?: boolean } = {},
  ): Promise<boolean> {
    const asked = ++listAsked;
    const remember = options.remember ?? true;
    wanted = { id, remember };
    try {
      const since = visitSince === null ? null : await visitSince;
      const found = await api.files.list(projectId, id, since);
      if (destroyed || asked !== listAsked) return false;
      const answered = !options.refresh || id !== folderId || listError?.id === id;
      if (id === folderId) forget(found.entries, true);
      else clearSelection();
      listing = found;
      folderId = id;
      if (answered) clearListError();
      if (remember) rememberFolder();
      markSeen(found);
      return true;
    } catch (cause) {
      if (destroyed || asked !== listAsked) return false;
      if (id !== null && cause instanceof ApiError && cause.status === 404) {
        return openFolder(null, { remember: true });
      }
      wanted = { id: folderId, remember: false };
      const what = id === folderId ? "Could not load this folder" : "Could not open that folder";
      listError = { message: describeApiError(cause, what), id, remember };
      return false;
    }
  }

  /* Its Retry going while focused would drop focus to <body>. */
  function clearListError(): void {
    const focused = root?.querySelector(".list-error")?.contains(document.activeElement) ?? false;
    listError = null;
    if (focused) void tick().then(() => heading?.focus());
  }

  function refreshListing(): void {
    void openFolder(wanted.id, { remember: wanted.remember, refresh: true });
  }

  /* ---- the marks: rows a chat changed since the owner last looked -------- */

  $effect(() => {
    const showing = shown;
    untrack(() => {
      if (showing === wasShown) return;
      wasShown = showing;
      seenPending = showing;
      visitSince = null;
      /* The first load is the visit's own listing; later ones list afresh. */
      if (showing && (listing !== null || listError !== null)) refreshListing();
    });
  });

  /* A listing of the visit landed: the first marks the tab seen, up to
   * what it covered. A listing asked meanwhile waits for the stamp: the one
   * replaced, or the floor when the owner had never looked; with no word
   * (the mark failed, or an older server) the owner's stands and it goes
   * without. A tab in the background marks nothing: its return lists
   * afresh and marks then. */
  function markSeen(found: FolderListing): void {
    if (!shown || !seenPending || document.visibilityState === "hidden") return;
    seenPending = false;
    visitSince = api.projects.filesSeen(projectId, found.seen_upto).then(
      (seen) => (typeof seen.previous === "string" ? seen.previous : seen.previous === null ? NEVER_SEEN : null),
      () => null,
    );
  }

  async function retryListing(): Promise<void> {
    if (listError === null || retrying) return;
    const { id, remember } = listError;
    retrying = true;
    let opened: boolean;
    try {
      opened = await openFolder(id, { remember });
    } finally {
      retrying = false;
    }
    if (!opened) return;
    await tick();
    heading?.focus();
  }

  async function loadStorage(): Promise<void> {
    try {
      const found = await api.storage();
      if (!destroyed) storage = found;
    } catch {
      /* the usage line waits for the next refresh */
    }
  }

  /* Uploads landed, or a chat's reply changed files: the listing and the
   * usage line catch up. */
  let seenRevision = untrack(() => uploadRevision(projectId));
  $effect(() => {
    const revision = uploadRevision(projectId);
    if (revision === seenRevision) return;
    seenRevision = revision;
    untrack(() => {
      refreshListing();
      void loadStorage();
    });
  });

  /* ---- the viewer ------------------------------------------------------- */

  function scroller(): HTMLElement | null {
    return root?.closest<HTMLElement>(".project") ?? null;
  }

  function rowOf(id: string): HTMLElement | null {
    return (
      [...(root?.querySelectorAll<HTMLElement>("[data-entry]") ?? [])].find(
        (element) => element.dataset.entry === id,
      ) ?? null
    );
  }

  function rowLink(id: string): HTMLElement | null {
    return rowOf(id)?.querySelector<HTMLElement>(".name-link") ?? null;
  }

  function openFile(event: MouseEvent, entry: FileEntry): void {
    if (!plainLeftClick(event)) return;
    event.preventDefault();
    if (!mayLeave()) return;
    menuFor = null;
    savedScroll = scroller()?.scrollTop ?? null;
    localFile = entry.id;
    syncedFile = entry.id;
    pushedFile = entry.id;
    focusViewer = true;
    navigate(build({ kind: "project", id: projectId, file: entry.id }), "push");
  }

  /* Back and Forward (and a deep link) reach here through the prop. */
  $effect(() => {
    const incoming = file;
    if (incoming === syncedFile) return;
    syncedFile = incoming;
    const closed = untrack(() => localFile);
    if (incoming !== null && closed === null) savedScroll = scroller()?.scrollTop ?? null;
    localFile = incoming;
    focusViewer = false;
    pushedFile = null;
    if (incoming !== null) moving = null;
    if (incoming === null && closed !== null) void afterClose(closed, true);
  });

  /* Close: Back when this page pushed the entry and the URL still shows
   * it, else the page's own URL in its place. Resolves once the URL is the
   * page's again (the project delete waits on it). */
  /* `force`: the project is gone, so unsaved edits go with it. */
  export function closeViewer(options: { focus?: boolean; force?: boolean } = {}): Promise<void> {
    const closed = localFile;
    if (closed === null || destroyed) return Promise.resolve();
    if (options.force !== true && !mayLeave()) return Promise.resolve();
    localFile = null;
    syncedFile = null;
    const shown = build({ kind: "project", id: projectId, file: closed });
    let landed: Promise<void>;
    if (pushedFile === closed && location.pathname === shown) {
      landed = new Promise((done) => window.addEventListener("popstate", () => done(), { once: true }));
      history.back();
    } else {
      navigate(projectPath, "replace");
      landed = Promise.resolve();
    }
    pushedFile = null;
    return landed.then(() => afterClose(closed, options.focus ?? true));
  }

  /* The viewer's breadcrumb: back to the list, in that folder. */
  async function leaveFor(id: string | null): Promise<void> {
    if (!mayLeave()) return;
    await closeViewer({ focus: false });
    await openFolder(id);
    await tick();
    (currentCrumb ?? heading)?.focus();
  }

  /* A folder opened from a row or the breadcrumb: the control pressed goes
   * with the old listing, so focus goes to the folder's name at the top —
   * scrolled to, since a long listing can keep the page scrolled past it. */
  async function goTo(id: string | null): Promise<void> {
    if (!(await openFolder(id))) return;
    await tick();
    currentCrumb?.focus();
  }

  /* The viewer renamed, restored or deleted a version. */
  function refreshAll(): void {
    refreshListing();
    void loadStorage();
  }

  /* The viewer deleted its file: the row goes at once, not when the
   * refresh lands, and focus moves to the next row, or the heading. */
  async function viewerDeleted(id: string): Promise<void> {
    const rows = listing?.entries ?? [];
    const at = rows.findIndex((row) => row.id === id);
    const next = at < 0 ? null : (rows[at + 1] ?? null);
    if (listing !== null && at >= 0) listing.entries = rows.filter((row) => row.id !== id);
    forget([id]);
    await closeViewer({ focus: false });
    if (destroyed) return;
    ((next === null ? null : rowLink(next.id)) ?? heading)?.focus({ preventScroll: true });
    refreshAll();
  }

  async function afterClose(closed: string, focus: boolean): Promise<void> {
    await tick();
    if (destroyed) return;
    rememberFolder();
    const box = scroller();
    if (box !== null && savedScroll !== null) box.scrollTop = savedScroll;
    savedScroll = null;
    if (focus) (rowLink(closed) ?? heading)?.focus({ preventScroll: true });
  }

  /* ---- the "⋯" menus: disclosures, like the sidebar's mode menu ------- */

  function toggleMenu(id: string): void {
    menuFor = menuFor === id ? null : id;
  }

  function closeMenu(refocus: boolean): void {
    const id = menuFor;
    menuFor = null;
    if (refocus && id !== null) menus[id]?.querySelector<HTMLElement>(".more")?.focus();
  }

  $effect(() => {
    const id = menuFor;
    if (id === null) return;
    const inside = (target: EventTarget | null) =>
      target instanceof Node && (menus[id]?.contains(target) ?? false);
    const onPointer = (event: PointerEvent) => {
      if (!inside(event.target)) closeMenu(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      closeMenu(inside(document.activeElement));
    };
    const onFocus = (event: FocusEvent) => {
      if (!inside(event.target)) closeMenu(false);
    };
    window.addEventListener("pointerdown", onPointer);
    document.addEventListener("keydown", onKey);
    document.addEventListener("focusin", onFocus);
    return () => {
      window.removeEventListener("pointerdown", onPointer);
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("focusin", onFocus);
    };
  });

  /* ---- new folder, rename, delete ------------------------------------------ */

  async function startNaming(): Promise<void> {
    naming = { value: "", error: null, busy: false };
    await tick();
    root?.querySelector<HTMLInputElement>(".new-folder input")?.focus();
  }

  function stopNaming(): void {
    naming = null;
    void tick().then(() => newFolderButton?.focus());
  }

  async function createFolder(): Promise<void> {
    if (naming === null || naming.busy) return;
    const name = naming.value.trim();
    if (name === "") {
      stopNaming();
      return;
    }
    naming.busy = true;
    try {
      const folder = await api.files.mkdir(projectId, folderId, name);
      naming = null;
      await openFolder(folderId, { remember: false, refresh: true });
      await tick();
      rowLink(folder.id)?.focus();
    } catch (cause) {
      if (naming === null) return;
      naming.busy = false;
      naming.error =
        cause instanceof ApiError && cause.status === 409
          ? NAME_TAKEN
          : describeApiError(cause, "Could not create the folder");
    }
  }

  function onNameKey(event: KeyboardEvent): void {
    if (event.key === "Enter") {
      event.preventDefault();
      void createFolder();
    } else if (event.key === "Escape") {
      event.preventDefault();
      stopNaming();
    }
  }

  async function startRename(entry: Entry): Promise<void> {
    menuFor = null;
    renaming = { id: entry.id, value: entry.name, error: null, busy: false };
    await tick();
    const input = root?.querySelector<HTMLInputElement>(".rename input");
    input?.focus();
    input?.select();
  }

  function stopRename(): void {
    const id = renaming?.id ?? null;
    renaming = null;
    if (id !== null) void tick().then(() => rowLink(id)?.focus());
  }

  async function saveRename(entry: Entry): Promise<void> {
    if (renaming === null || renaming.busy) return;
    const name = renaming.value.trim();
    if (name === "" || name === entry.name) {
      stopRename();
      return;
    }
    renaming.busy = true;
    try {
      await api.files.rename(projectId, entry.id, name);
      renaming = null;
      await openFolder(folderId, { remember: false, refresh: true });
      await tick();
      rowLink(entry.id)?.focus();
    } catch (cause) {
      if (renaming === null) return;
      renaming.busy = false;
      renaming.error =
        cause instanceof ApiError && cause.status === 409
          ? NAME_TAKEN
          : describeApiError(cause, "Could not rename it");
    }
  }

  function onRenameKey(event: KeyboardEvent, entry: Entry): void {
    if (event.key === "Enter") {
      event.preventDefault();
      void saveRename(entry);
    } else if (event.key === "Escape") {
      event.preventDefault();
      stopRename();
    }
  }

  /* The menu closes onto its toggle, which keeps focus unless the delete
   * goes through (then the next row, or the heading, takes it). */
  async function remove(entry: Entry): Promise<void> {
    closeMenu(true);
    error = null;
    let summary: EntryDeleteSummary;
    try {
      summary = await api.files.deleteSummary(projectId, entry.id);
    } catch (cause) {
      if (!destroyed) error = describeApiError(cause, `Could not delete ${entry.name}`);
      return;
    }
    if (destroyed || !confirm(deleteQuestion(entry, summary))) return;
    try {
      await api.files.remove(projectId, entry.id);
    } catch (cause) {
      if (!destroyed) error = describeApiError(cause, `Could not delete ${entry.name}`);
      return;
    }
    if (destroyed) return;
    await dropRows([entry.id]);
    void loadStorage();
  }

  /* Rows deleted here go at once, and focus moves to the first row left
   * after the first of them, else the heading. */
  async function dropRows(ids: readonly string[]): Promise<void> {
    if (listing === null) return;
    const dropped = new Set(ids);
    const before = listing.entries;
    const first = before.findIndex((row) => dropped.has(row.id));
    const next = first < 0 ? null : (before.slice(first + 1).find((row) => !dropped.has(row.id)) ?? null);
    listing.entries = before.filter((row) => !dropped.has(row.id));
    forget(ids);
    await tick();
    ((next === null ? null : rowLink(next.id)) ?? heading)?.focus();
  }

  /* ---- the selection -------------------------------------------------------------- */

  /* Drops `ids` from the selection, or with `keep`, everything but them.
   * The live region is emptied with a changed selection: a stale count
   * would silence the next one that reads the same. */
  function forget(ids: Iterable<string | { id: string }>, keep = false): void {
    const named = new Set([...ids].map((item) => (typeof item === "string" ? item : item.id)));
    const left = [...selected].filter((id) => named.has(id) === keep);
    if (left.length !== selected.size) {
      selected = new Set(left);
      announcement = "";
    }
    if (anchor !== null && named.has(anchor) !== keep) anchor = null;
  }

  function clearSelection(): void {
    if (selected.size > 0) {
      selected = new Set();
      announcement = "";
    }
    anchor = null;
  }

  /* One change, however many rows: one announcement. */
  function setRows(ids: readonly string[], on: boolean): void {
    const next = new Set(selected);
    for (const id of ids) {
      if (on) next.add(id);
      else next.delete(id);
    }
    selected = next;
    announcement = selectedLine(rows.filter((row) => next.has(row.id)).length);
  }

  /* From the anchor to `entry`, in listing order, all to `on`; the anchor
   * moves to `entry` (Gmail's rule). No anchor in the list: just `entry`. */
  function pickRange(entry: Entry, on: boolean, range: boolean): void {
    const appearing = chosen.length === 0;
    const from = anchor === null ? -1 : rows.findIndex((row) => row.id === anchor);
    const to = rows.findIndex((row) => row.id === entry.id);
    if (range && from >= 0 && to >= 0) {
      setRows(rows.slice(Math.min(from, to), Math.max(from, to) + 1).map((row) => row.id), on);
    } else {
      setRows([entry.id], on);
    }
    anchor = entry.id;
    if (appearing && on) void keepClear(entry.id);
  }

  /* The sticky bar lies over the rows: each row and its controls keep a
   * scroll margin of its height (wrapped, on a phone), so focus never
   * lands under it. */
  $effect(() => {
    const element = bar;
    if (element === null) {
      barHeight = 0;
      return;
    }
    const measure = () => (barHeight = element.offsetHeight);
    measure();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    observer?.observe(element);
    return () => observer?.disconnect();
  });

  /* As the bar appears above the rows, scroll anchoring holds the row just
   * ticked in place: under the bar, once it sticks. (jsdom has no
   * scrollIntoView.) */
  async function keepClear(id: string): Promise<void> {
    await tick();
    rowOf(id)?.scrollIntoView?.({ block: "nearest" });
  }

  /* The box has already toggled when the click arrives. */
  function onPick(event: MouseEvent, entry: Entry): void {
    const box = event.currentTarget as HTMLInputElement;
    pickRange(entry, box.checked, event.shiftKey);
    if (event.shiftKey) box.focus();
  }

  /* Shift+Space on keydown: browsers disagree on whether the keyup's click
   * carries Shift, so that click is cancelled. */
  function onPickKey(event: KeyboardEvent, entry: Entry): void {
    if (event.key !== " " || !event.shiftKey) return;
    event.preventDefault();
    if (event.type === "keydown" && !event.repeat) pickRange(entry, !selected.has(entry.id), true);
  }

  /* A Shift press would start a text selection across the rows. */
  function onPickDown(event: MouseEvent): void {
    if (event.shiftKey) event.preventDefault();
  }

  $effect(() => {
    if (selectAllBox !== null) selectAllBox.indeterminate = chosen.length > 0 && !allSelected;
  });

  function toggleAll(): void {
    setRows(rows.map((row) => row.id), !allSelected);
  }

  async function clearFromBar(): Promise<void> {
    clearSelection();
    announcement = selectedLine(0);
    await tick();
    selectAllBox?.focus();
  }

  function onBarKey(event: KeyboardEvent): void {
    if (event.key !== "Escape") return;
    event.preventDefault();
    void clearFromBar();
  }

  const selectionLabel = (verb: string, n: number) =>
    n === 1 ? `${verb} the selected item` : `${verb} the ${num(n)} selected items`;

  /* One item asks the row's question; more ask about their union. One at
   * a time: a second press would ask again, and its request would find the
   * items "already gone". */
  async function removeSelected(): Promise<void> {
    const targets = chosen;
    if (targets.length === 0 || deleting) return;
    deleting = true;
    try {
      if (targets.length === 1) {
        await remove(targets[0]);
        return;
      }
      error = null;
      const ids = targets.map((row) => row.id);
      const what = `Could not delete the ${num(targets.length)} items`;
      let summary: EntriesDeleteSummary;
      try {
        summary = await api.files.deleteSummaryMany(projectId, ids);
      } catch (cause) {
        if (!destroyed) error = describeApiError(cause, what);
        return;
      }
      if (destroyed || !confirm(bulkDeleteQuestion(targets.length, summary))) return;
      let result: { deleted: number; gone: number };
      try {
        result = await api.files.removeMany(projectId, ids);
      } catch (cause) {
        if (!destroyed) error = describeApiError(cause, what);
        return;
      }
      if (destroyed) return;
      const said = bulkDeleteNotice(result.deleted, result.gone);
      notice = said;
      await dropRows(ids);
      announcement = said;
      void loadStorage();
    } finally {
      deleting = false;
    }
  }

  /* ---- moving ------------------------------------------------------------------------ */

  function startMove(items: Entry[], opener: HTMLElement | null, ofSelection = false): void {
    if (items.length === 0) return;
    menuFor = null;
    error = null;
    /* So the move's notice is heard even when it reads as the last one did. */
    announcement = "";
    moving = { items: [...items], from: { id: folderId, path: crumbs }, opener, ofSelection };
  }

  async function cancelMove(): Promise<void> {
    const opener = moving?.opener ?? null;
    moving = null;
    await tick();
    (opener?.isConnected ? opener : heading)?.focus();
  }

  /* Focus goes as after a delete: to the first row left after the first
   * item that went, else the heading; nothing went, to the first item; a
   * list that could not be refreshed, to the heading. */
  async function moved(result: MoveResult, destination: string): Promise<void> {
    if (moving === null) return;
    const { items, ofSelection } = moving;
    const before = rows.map((row) => row.id);
    if (ofSelection) clearSelection();
    else forget(items);
    void loadStorage();
    /* The picker says Moving… until the list behind it is fresh. A refresh
     * another overtook (an upload landing) is asked again: the list still
     * holds the moved rows. A failure stops, shown with its Retry. */
    let fresh = false;
    while (!fresh && !destroyed) {
      const failed = listError;
      fresh = await openFolder(wanted.id, { remember: wanted.remember, refresh: true });
      if (listError !== failed) break;
    }
    if (destroyed) return;
    moving = null;
    notice = announcement = moveNotice(result, items, destination);
    await tick();
    if (!fresh) {
      heading?.focus();
      return;
    }
    const left = new Set(rows.map((row) => row.id));
    const asked = new Set(items.map((item) => item.id));
    const first = before.findIndex((id) => asked.has(id) && !left.has(id));
    const next =
      first < 0 ? items[0].id : (before.slice(first + 1).find((id) => left.has(id)) ?? null);
    ((next === null ? null : rowLink(next)) ?? heading)?.focus();
  }

  /* ---- uploads --------------------------------------------------------------- */

  /* `target`: the folder shown when the files were chosen or dropped. */
  function start(
    result: WalkResult,
    target: { folderId: string | null; folderLabel: string } = { folderId, folderLabel },
  ): void {
    notice = null;
    const max = storage?.project_entries_max ?? 5000;
    if (result.truncated) {
      notice = `That's more than ${max.toLocaleString("en-US")} items; a project holds at most ${max.toLocaleString("en-US")}.`;
      return;
    }
    if (result.dirs.length + result.files.length + result.refused.length === 0) return;
    void enqueueBatch({ projectId, ...target, source: result });
  }

  function onFilesPicked(): void {
    const files = Array.from(filesInput?.files ?? []);
    if (filesInput !== null) filesInput.value = "";
    if (files.length > 0) start(picked(files, false));
  }

  function onFolderPicked(): void {
    const files = Array.from(folderInput?.files ?? []);
    if (folderInput !== null) folderInput.value = "";
    if (files.length === 0) {
      notice =
        "That folder is empty. Folders picked this way can't be created empty; drag the folder in instead.";
      return;
    }
    start(picked(files, true));
  }

  /* Every file drag over the panel is taken here: an uncancelled dragover
   * or drop would reach the shell's guard, which refuses it. */
  function onDragOver(event: DragEvent): void {
    if (!isFileDrag(event.dataTransfer) || moving !== null) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
    dragging = true;
  }

  function onDragLeave(event: DragEvent): void {
    if (event.relatedTarget instanceof Node && root?.contains(event.relatedTarget)) return;
    dragging = false;
  }

  /* The drop goes where the overlay said, even if the folder shown
   * changes while a big one is read. */
  async function onDrop(event: DragEvent): Promise<void> {
    if (!isFileDrag(event.dataTransfer) || event.dataTransfer === null || moving !== null) return;
    event.preventDefault();
    dragging = false;
    const target = { folderId, folderLabel };
    const drop = collectDrop(event.dataTransfer);
    notice = null;
    reading = true;
    let result: WalkResult;
    try {
      result =
        drop.entries.length > 0
          ? await walk(drop.entries, {
              maxDepth: storage?.depth_max ?? 16,
              maxEntries: storage?.project_entries_max ?? 5000,
            })
          : await dropFallback(drop.files);
    } catch {
      if (!destroyed) notice = "That drop couldn't be read.";
      return;
    } finally {
      reading = false;
    }
    if (!destroyed) start(result, target);
  }

</script>

{#snippet mark(kind: "file" | "folder")}<span class="changed-mark" aria-hidden="true"></span><span class="sr-only"
    >{kind === "file"
      ? ", changed by a chat since you last looked"
      : ", something in it changed by a chat since you last looked"}</span
  >{/snippet}

<!-- svelte-ignore a11y_no_static_element_interactions -->
<div
  class="file-browser"
  class:dragging
  bind:this={root}
  ondragover={onDragOver}
  ondragleave={onDragLeave}
  ondrop={(event) => void onDrop(event)}
>
  {#if localFile !== null}
    {#await loadViewer()}
      <p class="hint">Loading…</p>
    {:then viewer}
      {#key localFile}
        <viewer.default
          {projectId}
          fileId={localFile}
          focusOnMount={focusViewer}
          revision={uploadRevision(projectId)}
          {holdEdits}
          onclose={() => void closeViewer()}
          onopenfolder={(id: string | null) => void leaveFor(id)}
          onchanged={refreshAll}
          ondeleted={(id: string) => void viewerDeleted(id)}
          onnavigate={(route: Route) => navigate(build(route), "push")}
        />
      {/key}
    {:catch}
      <p class="error">This part of the app couldn't load. Reload the page.</p>
    {/await}
  {/if}

  {#if moving !== null && localFile === null}
    <MovePicker
      {projectId}
      items={moving.items}
      from={moving.from}
      batchMax={storage?.batch_max ?? 500}
      revision={uploadRevision(projectId)}
      onmoved={(result: MoveResult, destination: string) => void moved(result, destination)}
      oncancel={() => void cancelMove()}
    />
  {/if}

  <!-- Outside the listing, which is hidden while the picker is open. -->
  <p class="sr-only" aria-live="polite">{announcement}</p>

  <div class="listing" hidden={localFile !== null || moving !== null}>
    <!-- Where you are, always, above everything the folder offers. -->
    <nav class="crumbs" aria-label="Folder">
      <Icon name="folder" />
      {#if crumbs.length === 0}
        <span class="crumb current" aria-current="location" tabindex="-1" bind:this={currentCrumb}
          >{ALL_FILES}</span
        >
      {:else}
        <button type="button" class="crumb" onclick={() => void goTo(null)}>{ALL_FILES}</button>
        {#each crumbs as step, index (step.id)}
          <span class="sep" aria-hidden="true">›</span>
          {#if index === crumbs.length - 1}
            <span class="crumb current" aria-current="location" tabindex="-1" bind:this={currentCrumb}
              >{step.name}</span
            >
          {:else}
            <button type="button" class="crumb" onclick={() => void goTo(step.id)}
              >{step.name}</button
            >
          {/if}
        {/each}
      {/if}
    </nav>
    <div class="tools">
      <button type="button" class="secondary small" onclick={() => filesInput?.click()}
        ><Icon name="upload" /> Upload files</button
      >
      {#if folderPicking}
        <button type="button" class="secondary small" onclick={() => folderInput?.click()}
          ><Icon name="upload" /> Upload folder</button
        >
      {/if}
      <button
        type="button"
        class="secondary small"
        bind:this={newFolderButton}
        onclick={() => void startNaming()}><Icon name="new-folder" /> New folder</button
      >
      <input
        class="picker"
        type="file"
        multiple
        hidden
        bind:this={filesInput}
        onchange={onFilesPicked}
      />
      {#if folderPicking}
        <input
          class="picker"
          type="file"
          webkitdirectory
          hidden
          bind:this={folderInput}
          onchange={onFolderPicked}
        />
      {/if}
    </div>

    {#if storage !== null}
      <p class="hint usage">
        Across all your projects: {formatSize(storage.used_bytes)} of {formatSize(storage.quota_bytes)} used
      </p>
    {/if}
    {#if reading}
      <p class="hint reading">Reading what was dropped…</p>
    {/if}
    {#if notice !== null}
      <p class="hint notice">{notice}</p>
    {/if}
    {#if error !== null}
      <p class="error" role="alert">{error}</p>
    {/if}

    {#if naming !== null}
      <form class="new-folder" onsubmit={(event) => event.preventDefault()}>
        <Icon name="folder" />
        <input
          type="text"
          aria-label="New folder name"
          aria-invalid={naming.error !== null}
          aria-describedby={naming.error !== null ? "new-folder-error" : undefined}
          placeholder="Folder name"
          bind:value={naming.value}
          disabled={naming.busy}
          onkeydown={onNameKey}
        />
        <button type="button" class="primary small" disabled={naming.busy} onclick={() => void createFolder()}
          >Create</button
        >
        <button type="button" class="secondary small" disabled={naming.busy} onclick={stopNaming}
          >Cancel</button
        >
        {#if naming.error !== null}
          <p class="error" id="new-folder-error" role="alert">{naming.error}</p>
        {/if}
      </form>
    {/if}

    {#if listError !== null}
      <div class="list-error">
        <!-- A new node per failure, so a Retry failing again is heard again. -->
        {#key listError}
          <p class="error" role="alert">{listError.message}</p>
        {/key}
        <button
          type="button"
          class="secondary small"
          aria-disabled={retrying ? "true" : undefined}
          onclick={() => void retryListing()}>{retrying ? "Retrying…" : "Retry"}</button
        >
      </div>
    {/if}
    {#if listing === null}
      {#if listError === null}
        <p class="hint">Loading…</p>
      {/if}
    {:else if listing.entries.length === 0}
      <p class="hint empty">No files yet. Drop files or folders here, or use Upload.</p>
    {:else}
      <label class="check select-all">
        <span class="box"
          ><input type="checkbox" bind:this={selectAllBox} checked={allSelected} onchange={toggleAll} /></span
        >
        Select all
      </label>
      {#if chosen.length > 0}
        <!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
        <div class="selection-bar" role="group" aria-label="Selection" bind:this={bar} onkeydown={onBarKey}>
          <span class="selected-count">{selectedLine(chosen.length)}</span>
          <!-- aria-disabled while deleting: `disabled` would blur the pressed one. -->
          <button
            type="button"
            class="secondary small"
            aria-label={selectionLabel("Move", chosen.length)}
            aria-disabled={deleting ? "true" : undefined}
            onclick={(event) => {
              if (!deleting) startMove(chosen, event.currentTarget, true);
            }}><Icon name="move" /> Move…</button
          >
          <button
            type="button"
            class="danger small"
            aria-label={selectionLabel("Delete", chosen.length)}
            aria-disabled={deleting ? "true" : undefined}
            onclick={() => void removeSelected()}><Icon name="trash" /> Delete</button
          >
          <button
            type="button"
            class="secondary small"
            aria-label="Clear the selection"
            onclick={() => void clearFromBar()}>Clear</button
          >
        </div>
      {/if}
      <ul class="entries" class:under-bar={barHeight > 0} style:--bar-h="{barHeight}px">
        {#each listing.entries as entry (entry.id)}
          <li
            class="entry"
            class:folder={entry.kind === "folder"}
            class:selected={selected.has(entry.id)}
            data-entry={entry.id}
          >
            <!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
            <label class="pick" onmousedown={onPickDown}>
              <input
                type="checkbox"
                aria-label="Select {entry.name}"
                checked={selected.has(entry.id)}
                onclick={(event) => onPick(event, entry)}
                onkeydown={(event) => onPickKey(event, entry)}
                onkeyup={(event) => onPickKey(event, entry)}
              />
            </label>
            {#if renaming?.id === entry.id}
              <div class="rename">
                <div class="rename-row">
                  <input
                    type="text"
                    aria-label="New name for {entry.name}"
                    aria-invalid={renaming.error !== null}
                    aria-describedby={renaming.error !== null ? "rename-error" : undefined}
                    bind:value={renaming.value}
                    disabled={renaming.busy}
                    onkeydown={(event) => onRenameKey(event, entry)}
                  />
                  <button
                    type="button"
                    class="primary small"
                    disabled={renaming.busy}
                    onclick={() => void saveRename(entry)}>Save</button
                  >
                  <button type="button" class="secondary small" disabled={renaming.busy} onclick={stopRename}
                    >Cancel</button
                  >
                </div>
                {#if renaming.error !== null}
                  <p class="error" id="rename-error" role="alert">{renaming.error}</p>
                {/if}
              </div>
            {:else if entry.kind === "folder"}
              <button type="button" class="name-link" onclick={() => void goTo(entry.id)}
                ><Icon name="folder" /><span class="name">{entry.name}</span>{#if entry.changed_unseen === true}{@render mark(
                    "folder",
                  )}{/if}</button
              >
              <span class="details">
                <span class="hint meta">{count(entry.child_count, "item", "items")}</span>
              </span>
            {:else}
              {@const fileEntry = entry}
              <a
                class="name-link"
                href={build({ kind: "project", id: projectId, file: entry.id })}
                onclick={(event) => openFile(event, fileEntry)}
                ><Icon name="file" /><span class="name">{entry.name}</span>{#if entry.changed_unseen === true}{@render mark(
                    "file",
                  )}{/if}</a
              >
              <span class="details">
                <span
                  class="badge"
                  class:stored={entry.latest.reader === "stored"}
                  title={entry.latest.reader === "stored" ? "Stored only, no preview" : undefined}
                  >{kindLabel(entry.name, entry.latest.format)}</span
                >
                <span class="hint meta">{formatSize(entry.size)} · {relativeTime(entry.updated_at)}</span>
              </span>
            {/if}
            <div class="menu-wrap" bind:this={menus[entry.id]}>
              <button
                type="button"
                class="more"
                aria-label="Actions for {entry.name}"
                aria-expanded={menuFor === entry.id}
                onclick={() => toggleMenu(entry.id)}>⋯</button
              >
              {#if menuFor === entry.id}
                <div class="entry-menu">
                  <button type="button" onclick={() => void startRename(entry)}
                    ><Icon name="pencil" /> Rename</button
                  >
                  <button
                    type="button"
                    onclick={() => startMove([entry], menus[entry.id]?.querySelector<HTMLElement>(".more") ?? null)}
                    ><Icon name="move" /> Move to…</button
                  >
                  {#if entry.kind === "file"}
                    <a
                      href={fileDownloadUrl(projectId, entry.id, entry.latest.id)}
                      download
                      onclick={() => closeMenu(true)}><Icon name="download" /> Download</a
                    >
                  {/if}
                  <button type="button" class="danger-item" onclick={() => void remove(entry)}
                    ><Icon name="trash" /> Delete</button
                  >
                </div>
              {/if}
            </div>
          </li>
        {/each}
      </ul>
    {/if}
  </div>

  {#if dragging}
    <div class="drop-overlay" aria-hidden="true">Drop to upload into {folderLabel}</div>
  {/if}
</div>

<style>
  /* The rows follow the panel's own width (see the query at the end). */
  .file-browser {
    position: relative;
    display: flex;
    flex-direction: column;
    gap: 0.6rem;
    min-height: 8rem;
    container: file-browser / inline-size;
  }

  .listing {
    display: flex;
    flex-direction: column;
    gap: 0.6rem;
  }

  .listing[hidden] {
    display: none;
  }

  .tools {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
  }

  .hint,
  .error {
    margin: 0;
  }

  .usage {
    font-size: 0.82rem;
  }

  /* The folder shown reads as the panel's title: larger than the rows,
   * the current step bold. */
  .crumbs {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.2rem 0.3rem;
    padding-bottom: 0.5rem;
    border-bottom: 1px solid var(--border);
    font-size: 1.1rem;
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

  .new-folder {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem;
  }

  .new-folder input {
    flex: 1;
    min-width: 10rem;
  }

  .new-folder .error {
    flex-basis: 100%;
  }

  .list-error {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem 0.8rem;
  }

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  /* Its box lines up with the rows' (the list's border, a row's padding). */
  .select-all {
    align-self: flex-start;
    gap: 0.35rem;
    padding-left: calc(0.2rem + 1px);
  }

  .box,
  .pick {
    flex-shrink: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    width: 1.75rem;
  }

  .pick {
    align-self: stretch;
    min-height: 1.75rem;
    cursor: pointer;
  }

  .pick input,
  .box input {
    margin: 0;
    accent-color: var(--accent);
  }

  /* Sticky, not fixed: the container query makes this box the containing
   * block of anything fixed inside it. */
  .selection-bar {
    position: sticky;
    top: 0;
    z-index: 4;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem 0.6rem;
    padding: 0.4rem 0.6rem;
    border: 1px solid var(--accent);
    border-radius: 8px;
    background: var(--bg-elev);
  }

  .selection-bar [aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }


  .selected-count {
    margin-right: auto;
    font-size: 0.88rem;
    font-weight: 600;
  }

  .entries {
    list-style: none;
    margin: 0;
    padding: 0;
    border: 1px solid var(--border);
    border-radius: 10px;
  }

  .entry {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    padding: 0.35rem 0.4rem 0.35rem 0.2rem;
  }

  .entry + .entry {
    border-top: 1px solid var(--border);
  }

  .under-bar .entry,
  .under-bar .entry :is(input, a, button) {
    scroll-margin-top: calc(var(--bar-h) + 0.5rem);
  }

  .entry.selected {
    background: var(--accent-tint);
  }

  .entry:first-child {
    border-top-left-radius: 9px;
    border-top-right-radius: 9px;
  }

  .entry:last-child {
    border-bottom-left-radius: 9px;
    border-bottom-right-radius: 9px;
  }

  .name-link {
    flex: 1;
    min-width: 0;
    display: flex;
    align-items: center;
    gap: 0.5rem;
    padding: 0.3rem 0.6rem;
    border: 0;
    border-radius: 6px;
    background: none;
    color: var(--fg);
    font: inherit;
    text-align: left;
    text-decoration: none;
    cursor: pointer;
  }

  .name-link:hover {
    background: var(--bg-hover);
  }

  .name-link:focus-visible {
    outline-offset: -2px;
  }

  .folder .name-link :global(.icon) {
    color: var(--accent-text);
  }

  .name {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  /* Changed by a chat since the owner last looked. */
  .changed-mark {
    flex-shrink: 0;
    width: 0.5rem;
    height: 0.5rem;
    border-radius: 50%;
    background: var(--accent-text);
  }

  .details {
    flex-shrink: 0;
    display: flex;
    align-items: center;
    gap: 0.6rem;
  }

  .meta {
    font-size: 0.8rem;
  }

  .badge {
    flex-shrink: 0;
    font-size: 0.72rem;
    padding: 0.05rem 0.4rem;
    border-radius: 999px;
    border: 1px solid var(--border);
    color: var(--fg-dim);
  }

  .badge.stored {
    border-style: dashed;
  }

  .rename {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 0.3rem;
    padding: 0.1rem 0.4rem;
  }

  .rename-row {
    display: flex;
    align-items: center;
    gap: 0.4rem;
  }

  .rename-row input {
    flex: 1;
    min-width: 0;
  }

  .menu-wrap {
    position: relative;
    flex-shrink: 0;
  }

  .more {
    border: 0;
    background: none;
    color: var(--fg-dim);
    padding: 0.2rem 0.5rem;
    border-radius: 6px;
    font: inherit;
    cursor: pointer;
  }

  .more:hover,
  .more[aria-expanded="true"] {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .entry-menu {
    position: absolute;
    right: 0;
    top: 100%;
    z-index: 5;
    display: flex;
    flex-direction: column;
    min-width: 9rem;
    padding: 0.3rem;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg-elev);
    box-shadow: 0 2px 8px rgb(0 0 0 / 18%);
  }

  .entry-menu button,
  .entry-menu a {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    padding: 0.35rem 0.55rem;
    border: 0;
    border-radius: 6px;
    background: none;
    color: var(--fg);
    font: inherit;
    font-size: 0.88rem;
    text-align: left;
    text-decoration: none;
    cursor: pointer;
  }

  .entry-menu button:hover,
  .entry-menu a:hover {
    background: var(--bg-hover);
  }

  .entry-menu .danger-item {
    color: var(--danger);
  }

  .drop-overlay {
    position: absolute;
    inset: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    border: 2px dashed var(--accent);
    border-radius: 10px;
    background: var(--accent-tint);
    color: var(--accent-text);
    font-weight: 600;
    pointer-events: none;
  }

  /* A narrow panel (a phone): the type, size and time go under the name,
   * which keeps the row's width; the checkbox stays at the left and the ⋯
   * at the right, the box's target padded towards 44 px. */
  @container file-browser (width < 30rem) {
    .entry {
      display: grid;
      grid-template-columns: auto minmax(0, 1fr) auto;
      column-gap: 0.2rem;
    }

    .pick {
      grid-column: 1;
      grid-row: 1 / 3;
      width: 2.75rem;
      min-height: 2.75rem;
    }

    .box {
      width: 2.75rem;
    }

    .select-all {
      padding-left: 1px;
    }

    .name-link,
    .details {
      grid-column: 2;
    }

    /* Under the name's text: the link's padding, its icon and gap. */
    .details {
      padding: 0 0.6rem 0.2rem calc(0.6rem + 1em + 0.5rem);
    }

    .rename {
      grid-column: 2;
      grid-row: 1 / 3;
    }

    .menu-wrap {
      grid-column: 3;
      grid-row: 1 / 3;
      align-self: center;
    }
  }
</style>
