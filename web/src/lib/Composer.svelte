<script lang="ts">
  import { onDestroy, tick, untrack } from "svelte";
  import { api, attachmentUrl, type FileEntry, type ReasoningConfig, type UploadResult } from "./api";
  import {
    acceptList,
    baseName,
    CAP_REFUSAL,
    describeUploadError,
    droppedItems,
    filesFrom,
    pastesAsText,
    formatSize,
    formatTokens,
    pageCount,
    isLargeForContext,
    isProjectAttachment,
    MAX_ATTACHMENTS,
    PICTURE_TOKENS_FLOOR,
    planDrop,
    slotsLeft,
    type ProjectAttach,
    type UploadTarget,
  } from "./attachments";
  import { conflictText, lowerFirst, notAttached } from "./fileWords";
  import {
    controlFor,
    resolveLevel,
    switchChecked,
    switchLevel,
  } from "./reasoningControl";
  import { loadToggles, saveToggles, type Toggles } from "./toggles";
  import Icon from "./Icon.svelte";
  import {
    cantMessageText,
    CHATS_FAILED,
    CHATS_LOADING,
    chatTitle,
    filterChats,
    matchCount,
    mentionLabel,
    mentionQueryAt,
    mentionsIn,
    PICKER_HEADER,
    PICKER_LISTED_MAX,
    sharedTitles,
    spliceMention,
    titleShared,
    type MentionChat,
    type MentionContext,
    type MentionQuery,
  } from "./mentions";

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
    /* A project chat: files are saved into the project (drops, pastes and
     * device picks into `Uploads/`, through the Files page's upload queue)
     * and attached from there, and the paperclip is a menu with "From
     * project files". null = the Simple composer. */
    project = null,
    /* The target model's vision flag: widens the picker's accept list to
     * images. A hint, not a filter — the server sniffs the bytes and 422s an
     * image for a non-vision model, and that message lands on the chip. */
    vision = false,
    /* What one picture counts for on the target model: the project picker
     * prices images and PDF pages with it. */
    pictureTokens = PICTURE_TOKENS_FLOOR,
    /* Ids the parent will send alongside `attachments` but which are not
     * chips here (ChatView's carried stubs): they count against the
     * per-message cap, so picks beyond it are refused at pick, not at send. */
    reservedSlots = 0,
    disabled = false,
    /* Written in, not sent: the model isn't chosen yet. */
    waiting = false,
    /* While generating the textarea and toggles wait it out, but the send
     * button morphs into Stop (when oncancel is provided). */
    busy = false,
    cancelling = false,
    placeholder = "Message",
    /* A project chat's @-mentions: typing @ opens a picker of the project's
     * chats, and a pick puts that chat's token in the text. null = none. */
    mentions = null,
    /* Something goes with a send even with nothing typed or attached
     * (messages from other chats waiting here), so Send is offered. */
    carrying = false,
    /* The id of what describes the message box just now (the strip saying
     * the next message answers a question), or undefined. */
    describedby = undefined,
    /* While `busy`, an automatic reply holds the chat: the words for why
     * Send waits. The box stays open for typing; Send stays, greyed, with
     * Stop beside it. null otherwise. */
    automatic = null,
    onsend,
    oncancel = undefined,
  }: {
    value?: string;
    toggles?: Toggles;
    reasoning?: ReasoningConfig | null;
    reasoningLevel?: string | null;
    attachments?: UploadResult[];
    uploadTarget?: UploadTarget | null;
    project?: ProjectAttach | null;
    vision?: boolean;
    pictureTokens?: number;
    reservedSlots?: number;
    disabled?: boolean;
    waiting?: boolean;
    busy?: boolean;
    cancelling?: boolean;
    placeholder?: string;
    mentions?: MentionContext | null;
    carrying?: boolean;
    describedby?: string | undefined;
    automatic?: string | null;
    onsend: () => void;
    oncancel?: (() => void) | undefined;
  } = $props();

  let root = $state<HTMLElement | undefined>(undefined);
  let textarea = $state<HTMLTextAreaElement | undefined>(undefined);
  let fileInput = $state<HTMLInputElement | undefined>(undefined);
  let attachButton = $state<HTMLButtonElement | undefined>(undefined);
  let chipList = $state<HTMLElement | undefined>(undefined);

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

  /* ---- project chats ------------------------------------------------------ */

  type Queue = typeof import("./projectAttach");
  type QueueItem = import("./projectAttach").UploadItem;
  type Choice = import("./projectAttach").ConflictChoice;

  /* The queue and the attach helpers, loaded once a project composer
   * mounts, so Simple users never fetch them. */
  let queue = $state.raw<Queue | null>(null);
  let queueLoading: Promise<Queue> | null = null;
  function loadQueue(): Promise<Queue> {
    queueLoading ??= import("./projectAttach").then((module) => (queue = module));
    return queueLoading;
  }
  const loadPicker = () => import("./ProjectFilePicker.svelte");
  $effect(() => {
    if (project !== null) void loadQueue();
  });

  /* A file on its way into the project and this message. `upload`: its
   * queue item (matched by the File itself) says where it is; `attaching`:
   * stored, the attach request out; `note`: nothing attached, and nothing
   * went wrong; `failed`: it did. */
  interface ProjectChip {
    key: number;
    name: string;
    size: number;
    file: File | null;
    batchId: string | null;
    phase: "upload" | "attaching" | "note" | "failed";
    message: string;
    /* A failed upload the queue can send again. */
    retryKey: string | null;
    /* Forgotten with × before the queue had an item for it. */
    hidden: boolean;
  }
  let chips = $state<ProjectChip[]>([]);
  /* This composer's batches, oldest first. */
  let batchOrder = $state<string[]>([]);
  let doSame = $state<Record<string, boolean>>({});
  let announcement = $state("");
  let menuOpen = $state(false);
  let menuRoot = $state<HTMLElement | undefined>(undefined);
  let pickerOpen = $state(false);
  let destroyed = false;
  const menuId = `attach-menu-${++menuCount}`;

  interface ChipView {
    chip: ProjectChip;
    tone: "busy" | "note" | "failed";
    status: string;
    percent: number | null;
    cancellable: boolean;
  }

  function itemOf(chip: ProjectChip): QueueItem | undefined {
    if (queue === null || chip.batchId === null || chip.file === null) return undefined;
    return queue.uploads.items.find(
      (item) => item.batchId === chip.batchId && item.kind === "file" && item.file === chip.file,
    );
  }

  /* A dropped folder in conflict with a file named Uploads: the drop's
   * files wait inside it until Keep both or Skip. */
  function folderItemOf(chip: ProjectChip): QueueItem | undefined {
    if (queue === null || chip.batchId === null) return undefined;
    return queue.uploads.items.find((item) => item.batchId === chip.batchId && item.kind === "dir");
  }

  function percentOf(item: QueueItem): number {
    if (item.size === 0) return item.state === "finishing" ? 100 : 0;
    return Math.min(100, Math.round((item.loaded / item.size) * 100));
  }

  /* Where a chip in the `upload` phase is: a busy state, a failure, or
   * null once skipped or cancelled (it goes). */
  function uploadView(chip: ProjectChip): ChipView | null {
    const busyView = (status: string, cancellable = true, percent: number | null = null): ChipView => ({
      chip,
      tone: "busy",
      status,
      percent,
      cancellable,
    });
    const item = itemOf(chip);
    if (item !== undefined) {
      switch (item.state) {
        case "queued":
          return busyView("Queued");
        case "uploading":
          return busyView("", true, percentOf(item));
        case "finishing":
          return busyView("Finishing…", false);
        case "waiting":
          return busyView("Waiting for your other upload…");
        case "conflict":
          return busyView("Already in Uploads");
        case "done":
          return item.entry === undefined
            ? { chip, tone: "failed", status: "It couldn't be uploaded.", percent: null, cancellable: false }
            : busyView("Attaching…");
        case "failed":
          return { chip, tone: "failed", status: item.error ?? "It couldn't be uploaded.", percent: null, cancellable: false };
        default:
          return null;
      }
    }
    if (chip.batchId === null) return busyView("Preparing…");
    const batch = queue?.uploads.batches.find((row) => row.id === chip.batchId);
    /* Dismissed from the Files tab meanwhile: nothing more to follow. */
    if (batch === undefined) return null;
    const folder = folderItemOf(chip);
    if (folder?.state === "conflict") return busyView("Waiting for your choice");
    if (folder?.state === "skipped" || folder?.state === "cancelled") return null;
    if (folder?.state === "failed") {
      return { chip, tone: "failed", status: folder.error ?? "It couldn't be uploaded.", percent: null, cancellable: false };
    }
    if (batch.planning || folder?.state === "uploading") return busyView("Preparing…");
    const refusal = batch.refused.find((row) => row.path.endsWith(` › ${chip.name}`));
    return {
      chip,
      tone: "failed",
      status: refusal?.reason ?? batch.notice ?? "It couldn't be uploaded.",
      percent: null,
      cancellable: false,
    };
  }

  function viewOf(chip: ProjectChip): ChipView | null {
    if (chip.hidden) return null;
    switch (chip.phase) {
      case "attaching":
        return { chip, tone: "busy", status: "Attaching…", percent: null, cancellable: true };
      case "note":
        return { chip, tone: "note", status: chip.message, percent: null, cancellable: false };
      case "failed":
        return { chip, tone: "failed", status: chip.message, percent: null, cancellable: false };
      default:
        return uploadView(chip);
    }
  }

  const views = $derived(chips.map(viewOf).filter((view): view is ChipView => view !== null));
  const projectBusy = $derived(views.filter((view) => view.tone === "busy").length);

  /* The first of this composer's batches with a name clash waiting. */
  const clash = $derived.by(() => {
    if (queue === null) return null;
    for (const batchId of batchOrder) {
      const rows = queue.uploads.items.filter((item) => item.batchId === batchId && item.state === "conflict");
      if (rows.length > 0) return { batchId, rows };
    }
    return null;
  });

  /* Skip keeps its Files-page meaning here: nothing is uploaded, so nothing
   * is attached. */
  function clashHint(item: QueueItem): string {
    if (item.conflictKind !== "file") return "Skip attaches nothing.";
    const folder = item.folderLabel.split(" › ").pop() ?? "Uploads";
    return `Skip attaches nothing. To attach the “${item.name}” already in ${folder}, use From project files.`;
  }

  /* The queue's answers move chips on: a stored file is attached, a
   * failure or a refusal stays on its chip, a skipped or cancelled one
   * goes. The live region hears events, never progress. */
  const heard = new Map<number, string>();
  /* Batches whose clash with a file named Uploads was announced. */
  const heardClash = new Set<string>();
  $effect(() => {
    if (queue === null) return;
    const messages: string[] = [];
    for (const chip of [...chips]) {
      if (chip.phase !== "upload") continue;
      const item = itemOf(chip);
      if (chip.hidden) {
        if (item !== undefined) {
          queue.cancel(item.key);
          if (item.state !== "finishing") drop(chip.key);
        } else if (uploadView(chip) === null || uploadView(chip)?.tone === "failed") {
          drop(chip.key);
        }
        continue;
      }
      const view = uploadView(chip);
      if (view === null) {
        drop(chip.key);
        continue;
      }
      const folder = folderItemOf(chip);
      if (folder?.state === "conflict" && !heardClash.has(folder.batchId)) {
        heardClash.add(folder.batchId);
        messages.push(conflictText("dir", folder.name, folder.folderLabel));
      }
      if (item?.state === "uploading" && heard.get(chip.key) !== "uploading") {
        heard.set(chip.key, "uploading");
        messages.push(`Uploading ${chip.name} to Uploads.`);
      } else if (item?.state === "conflict" && heard.get(chip.key) !== "conflict") {
        heard.set(chip.key, "conflict");
        messages.push(`“${chip.name}” already exists in Uploads.`);
      }
      if (item?.state === "done" && item.entry !== undefined) {
        const folder = item.folderLabel.split(" › ").pop() ?? "Uploads";
        const entry = item.entry;
        const storedAs = entry.name === chip.name ? null : entry.name;
        chip.phase = "attaching";
        untrack(() => void runAttach(chip.key, entry, { folder, storedAs }));
      } else if (view.tone === "failed") {
        chip.phase = "failed";
        chip.message = view.status;
        chip.retryKey = item !== undefined && item.retryable !== false ? item.key : null;
        messages.push(`${chip.name} couldn't be uploaded: ${lowerFirst(view.status)}`);
      }
    }
    if (messages.length > 0) announcement = messages.join(" ");
  });

  /* A batch leaves the queue once everything in it is settled and this
   * composer is done with it (a failure it can still retry keeps it), so
   * the Files tab never lists it as finished. */
  $effect(() => {
    if (queue === null) return;
    for (const batchId of batchOrder) {
      const batch = queue.uploads.batches.find((row) => row.id === batchId);
      if (batch === undefined) {
        batchOrder = batchOrder.filter((id) => id !== batchId);
        continue;
      }
      if (queue.batchBusy(batch)) continue;
      const holding = chips.some(
        (chip) =>
          chip.batchId === batchId &&
          (chip.phase === "upload" || chip.phase === "attaching" || (chip.phase === "failed" && chip.retryKey !== null)),
      );
      if (!holding) queue.dismiss(batchId);
    }
  });

  /* Leaving the chat: finished batches go; one still uploading carries on
   * into Uploads/ (the Files tab and the sidebar show it), unattached. */
  onDestroy(() => {
    destroyed = true;
    if (queue === null) return;
    for (const batchId of batchOrder) {
      const batch = queue.uploads.batches.find((row) => row.id === batchId);
      if (batch !== undefined && !queue.batchBusy(batch)) queue.dismiss(batchId);
    }
  });

  function drop(key: number): void {
    const at = chips.findIndex((chip) => chip.key === key);
    if (at >= 0) chips.splice(at, 1);
    heard.delete(key);
  }

  function announce(text: string): void {
    announcement = text;
  }

  function targetOf(context: ProjectAttach | null): string {
    if (context === null) return "";
    const target = context.target;
    return "conversation_id" in target
      ? `${context.projectId}/${target.conversation_id}`
      : `${context.projectId}/${target.endpoint_id}::${target.model}`;
  }

  /* A stored file (a drop's, with `saved` saying where it went) or a
   * picked one, attached for the target in force now; a model switched
   * while it ran has it attached again for the new one. */
  async function runAttach(
    key: number,
    entry: FileEntry,
    saved: { folder: string; storedAs: string | null } | null,
  ): Promise<void> {
    const context = project;
    const sees = vision;
    const module = queue ?? (await loadQueue());
    const outcome =
      context === null
        ? ({ kind: "refused", reason: "No model is picked for this message." } as const)
        : await module.attachVersion(context.projectId, entry, context.target, sees);
    const chip = chips.find((row) => row.key === key);
    if (destroyed || chip === undefined || chip.hidden) {
      if (chip !== undefined) drop(key);
      return;
    }
    if (targetOf(project) !== targetOf(context) || vision !== sees) {
      void runAttach(key, entry, saved);
      return;
    }
    if (outcome.kind === "ready") {
      landed.set(key, outcome.result.id);
      drop(key);
      attachments = [...attachments, outcome.result];
      announce(`${baseName(outcome.result.filename)} attached.`);
    } else if (outcome.kind === "refused" || saved !== null) {
      chip.phase = "note";
      chip.message = notAttached(outcome.reason, saved?.folder ?? null, saved?.storedAs ?? null);
      announce(
        saved === null
          ? `${chip.name} not attached: ${lowerFirst(outcome.reason)}`
          : `${chip.name} saved to ${saved.folder}, not attached: ${lowerFirst(outcome.reason)}`,
      );
    } else {
      chip.phase = "failed";
      chip.message = outcome.reason;
      announce(`${chip.name} not attached: ${lowerFirst(outcome.reason)}`);
    }
  }

  /* Files for the project: refused here past the cap or as folders, the
   * rest planned into Uploads/ as one batch of the queue. Their chips show
   * at once, the queue's module loading or not. */
  function addProjectFiles(files: File[], folders: string[], pasted: boolean): void {
    const context = project;
    if (context === null || (files.length === 0 && folders.length === 0)) return;
    const plan = planDrop({ files, folders, slots: slotsNow(), pasted, now: new Date() });
    const messages: string[] = [];
    for (const refusal of plan.refused) {
      chips.push({
        key: nextKey++,
        name: refusal.name,
        size: refusal.size,
        file: null,
        batchId: null,
        phase: "failed",
        message: refusal.reason,
        retryKey: null,
        hidden: false,
      });
      messages.push(`${refusal.name} couldn't be uploaded: ${lowerFirst(refusal.reason)}`);
    }
    if (messages.length > 0) announce(messages.join(" "));
    if (plan.accepted.length === 0) return;
    const keys = new Set<number>();
    for (const { file, name } of plan.accepted) {
      const key = nextKey++;
      keys.add(key);
      chips.push({
        key,
        name,
        size: file.size,
        file,
        batchId: null,
        phase: "upload",
        message: "",
        retryKey: null,
        hidden: false,
      });
    }
    void loadQueue().then((module) => {
      void module.dropIntoUploads(context.projectId, plan.accepted, (batch) => {
        batchOrder = [...batchOrder, batch.id];
        for (const chip of chips) if (keys.has(chip.key)) chip.batchId = batch.id;
      });
    });
  }

  /* Picks past the slots left now (chips added while the picker was open)
   * are refused on their chips. */
  function attachPicked(entries: FileEntry[]): void {
    const room = slotsNow();
    const refused: string[] = [];
    for (const [index, entry] of entries.entries()) {
      const key = nextKey++;
      const fits = index < room;
      chips.push({
        key,
        name: entry.name,
        size: entry.size,
        file: null,
        batchId: null,
        phase: fits ? "attaching" : "failed",
        message: fits ? "" : CAP_REFUSAL,
        retryKey: null,
        hidden: false,
      });
      if (fits) void runAttach(key, entry, null);
      else refused.push(`${entry.name} not attached: ${lowerFirst(CAP_REFUSAL)}`);
    }
    if (refused.length > 0) announce(refused.join(" "));
  }

  /* Retry goes with the failure: focus moves to the chip's ×. With no slot
   * left it waits, Retry still there, until one is freed. */
  async function retryChip(chip: ProjectChip): Promise<void> {
    if (queue === null || chip.retryKey === null) return;
    if (slotsNow() === 0) {
      chip.message = CAP_REFUSAL;
      announce(`${chip.name} can't be retried yet: ${lowerFirst(CAP_REFUSAL)}`);
      return;
    }
    queue.retry(chip.retryKey);
    chip.phase = "upload";
    chip.retryKey = null;
    heard.delete(chip.key);
    await tick();
    (chipList?.querySelector<HTMLElement>(`[data-chip="${chip.key}"] .x`) ?? attachButton)?.focus();
  }

  /* After a choice focus goes to the next question, else the message. */
  async function chooseClash(batchId: string, item: QueueItem, choice: Choice): Promise<void> {
    if (queue === null) return;
    const waiting = () => queue?.uploads.items.filter((row) => row.batchId === batchId && row.state === "conflict") ?? [];
    const applyToAll = waiting().length > 1 && doSame[batchId] === true;
    queue.resolve(item.key, choice, applyToAll);
    if (waiting().length <= 1) delete doSame[batchId];
    await tick();
    (root?.querySelector<HTMLElement>(".attach-strip p") ?? textarea)?.focus();
  }

  /* ---- the attach menu (a disclosure, never a <select>) --------------------- */

  function closeMenu(refocus: boolean): void {
    menuOpen = false;
    if (refocus) attachButton?.focus();
  }

  /* On the document: Safari never focuses a clicked button, so a
   * mouse-opened menu may hold no focus. */
  $effect(() => {
    if (!menuOpen) return;
    const onPointer = (event: PointerEvent) => {
      if (!menuRoot?.contains(event.target as Node)) closeMenu(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      closeMenu(menuRoot?.contains(document.activeElement) ?? false);
    };
    const onFocus = (event: FocusEvent) => {
      if (!menuRoot?.contains(event.target as Node)) closeMenu(false);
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

  function fromDevice(): void {
    closeMenu(true);
    fileInput?.click();
  }

  function fromProject(): void {
    menuOpen = false;
    pickerOpen = true;
  }

  async function picked(entries: FileEntry[]): Promise<void> {
    pickerOpen = false;
    attachPicked(entries);
    await tick();
    textarea?.focus();
  }

  async function pickCancelled(): Promise<void> {
    pickerOpen = false;
    await tick();
    attachButton?.focus();
  }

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

  /* An automatic reply holds the chat: the box, the toggles and attaching
   * stay open; only sending waits. */
  const holding = $derived(busy && automatic !== null);
  const locked = $derived(disabled || (busy && !holding));
  const holdId = `composer-hold-${++holdCount}`;
  const canAttach = $derived(!locked && (project !== null || uploadTarget !== null));
  const simpleInFlight = $derived(pending.filter((entry) => entry.error === null).length);
  /* Preparing, uploading, waiting, asking or attaching: not sendable yet. */
  const inFlight = $derived(simpleInFlight > 0 || projectBusy > 0);
  const largeFiles = $derived(attachments.filter(isLargeForContext));
  const largeNote = $derived(
    largeFiles.length === 0
      ? null
      : `${largeFiles.map((attachment) => baseName(attachment.filename)).join(", ")} ${
          largeFiles.length === 1 ? "is" : "are"
        } large for this model's context.`,
  );

  function slotsNow(): number {
    return slotsLeft(attachments.length, simpleInFlight + projectBusy, reservedSlots);
  }

  $effect(() => {
    if (!canAttach) {
      menuOpen = false;
      pickerOpen = false;
    }
  });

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
   * re-rendering the same target as a fresh object does not trigger it. A
   * project upload is a project file whatever the model, so it carries on. */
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
    !locked && !waiting && !holding && (value.trim() !== "" || attachments.length > 0 || carrying) && !inFlight,
  );

  /* ---- @-mentions: the message box and a lazy listbox ----------------------- */

  /* The box keeps focus and owns the keys; the picker (loaded on the first
   * @) draws the rows. `mention` is the @ being typed and the text after it
   * up to the caret; Escape closes it until another @ is typed, or that @
   * is gone (deleted, or sent). */
  const loadMentionPicker = () => import("./MentionPicker.svelte");
  const mentionListId = `mention-list-${++mentionCount}`;
  let mention = $state<MentionQuery | null>(null);
  let mentionActive = $state(0);
  let mentionDismissed: number | null = null;

  const mentionMatches = $derived(
    mention === null || mentions === null || mentions.messaging !== "on"
      ? []
      : filterChats(mentions.chats ?? [], mention.query, mentions.self),
  );
  const mentionShared = $derived(sharedTitles(mentions?.chats ?? []));
  const mentionRows = $derived(
    mentionMatches.slice(0, PICKER_LISTED_MAX).map((chat) => ({ chat, clash: titleShared(mentionShared, chat.title) })),
  );
  const mentionListed = $derived(mention !== null && mentionRows.length > 0);
  const mentionEcho = $derived(mentions === null ? [] : mentionsIn(value, mentions.chats));

  function mentionOptionId(index: number): string {
    return `${mentionListId}-${index}`;
  }

  function closeMention(): void {
    mention = null;
    mentionActive = 0;
  }

  /* After typing, a click or a caret key: the @ before the caret, if any,
   * opens (or narrows) the picker. A query with a space that matches
   * nothing is taken as plain text. */
  function syncMention(event?: Event): void {
    const box = textarea;
    if (event instanceof InputEvent && event.data?.includes("@")) mentionDismissed = null;
    if (mentions === null || box === undefined || locked || box.selectionStart !== box.selectionEnd) {
      closeMention();
      return;
    }
    if (mentionDismissed !== null && box.value.charAt(mentionDismissed) !== "@") mentionDismissed = null;
    const found = mentionQueryAt(box.value, box.selectionStart);
    if (found === null || found.at === mentionDismissed) {
      closeMention();
      return;
    }
    mentionDismissed = null;
    const on = mentions.messaging === "on";
    const count = on ? filterChats(mentions.chats ?? [], found.query, mentions.self).length : 0;
    if (/\s/.test(found.query) && count === 0) {
      closeMention();
      return;
    }
    const opening = mention === null;
    if (!opening && mention !== null && mention.at === found.at && mention.query === found.query) return;
    mention = found;
    mentionActive = 0;
    if (opening) mentions.refresh?.();
    /* The header is voiced as it opens: focus stays in the box, so the
     * list's description would never be read. */
    const status =
      mentions.chats !== null ? matchCount(count) : mentions.failed === true ? CHATS_FAILED : CHATS_LOADING;
    if (!on) announce(cantMessageText(mentions.messaging));
    else announce(opening ? `${PICKER_HEADER} ${status}` : status);
  }

  async function pickMention(chat: MentionChat): Promise<void> {
    const open = mention;
    const box = textarea;
    if (open === null || box === undefined) return;
    const next = spliceMention(box.value, open, open.at + 1 + open.query.length, chat);
    closeMention();
    value = next.text;
    announce(`Mentioned ${chatTitle(chat)}.`);
    await tick();
    box.focus();
    box.setSelectionRange(next.caret, next.caret);
  }

  /* The text changed under the picker (sent, restored, locked): it goes.
   * An @ closed with Escape stays closed only while it is there. */
  $effect(() => {
    if (mentionDismissed !== null && value.charAt(mentionDismissed) !== "@") mentionDismissed = null;
    const open = mention;
    if (open === null) return;
    if (locked || mentions === null || value.slice(open.at, open.at + 1 + open.query.length) !== `@${open.query}`) {
      closeMention();
    }
  });

  /* Focus stays in the box, so the browser never scrolls the list to the
   * active row: brought into view here. */
  $effect(() => {
    if (!mentionListed) return;
    const id = mentionOptionId(Math.min(mentionActive, mentionRows.length - 1));
    void tick().then(() => document.getElementById(id)?.scrollIntoView?.({ block: "nearest" }));
  });

  function onmentionblur(event: FocusEvent): void {
    const to = event.relatedTarget;
    if (to instanceof Element && to.closest(".mention-picker") !== null) return;
    closeMention();
  }

  function onkeyup(event: KeyboardEvent): void {
    if (["ArrowLeft", "ArrowRight", "Home", "End", "PageUp", "PageDown"].includes(event.key)) syncMention();
    else if (mention === null && (event.key === "ArrowUp" || event.key === "ArrowDown")) syncMention();
  }

  /* Enter inserts a newline; Ctrl/Cmd+Enter sends. On a phone the on-screen
   * keyboard's Enter therefore never sends — the button is the way. While
   * the picker lists chats, the arrows move, Tab and Enter pick and Escape
   * closes it, keeping what was typed; Ctrl/Cmd+Enter closes it and sends. */
  function onkeydown(event: KeyboardEvent) {
    if (event.isComposing) return;
    const sending = event.key === "Enter" && (event.ctrlKey || event.metaKey);
    if (mention !== null && !sending) {
      if (event.key === "Escape") {
        event.preventDefault();
        mentionDismissed = mention.at;
        closeMention();
        return;
      }
      const rows = mentionRows.length;
      if (rows > 0 && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
        event.preventDefault();
        mentionActive = (mentionActive + (event.key === "ArrowDown" ? 1 : -1) + rows) % rows;
        return;
      }
      const plain = !event.shiftKey && !event.altKey && !event.ctrlKey && !event.metaKey;
      if (rows > 0 && plain && (event.key === "Enter" || event.key === "Tab")) {
        event.preventDefault();
        void pickMention(mentionRows[Math.min(mentionActive, rows - 1)].chat);
        return;
      }
    }
    if (sending) {
      closeMention();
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

  /* A chip that goes hands focus to the × that takes its place, else to
   * the attach button, so it never drops to the page. */
  async function removed(pressed: EventTarget | null, change: () => void): Promise<void> {
    const before = [...(chipList?.querySelectorAll<HTMLElement>(".x") ?? [])];
    const at = before.indexOf(pressed as HTMLElement);
    removing += 1;
    change();
    await tick();
    removing -= 1;
    const after = [...(chipList?.querySelectorAll<HTMLElement>(".x") ?? [])];
    (after[at] ?? attachButton)?.focus();
  }

  /* A chip can change under focus on its own: it lands among the ready
   * ones, or turns into a failure or a note, and the control that held
   * focus goes. Which chip held it is noted before the DOM changes; after,
   * focus goes to that chip's × as it stands now, else the attach button. */
  const landed = new Map<number, string>();
  let focusedChip: number | null = null;
  let removing = 0;
  $effect.pre(() => {
    void views;
    const holder = document.activeElement?.closest("[data-chip]") ?? null;
    focusedChip = holder !== null && chipList?.contains(holder) ? Number(holder.getAttribute("data-chip")) : null;
  });
  $effect(() => {
    void views;
    const key = focusedChip;
    if (key === null || removing > 0) return;
    const active = document.activeElement;
    if (active !== null && active !== document.body) return;
    const id = landed.get(key);
    const holder =
      id === undefined
        ? chipList?.querySelector(`[data-chip="${key}"]`)
        : [...(chipList?.querySelectorAll<HTMLElement>("[data-id]") ?? [])].find((row) => row.dataset.id === id);
    (holder?.querySelector<HTMLElement>(".x") ?? attachButton)?.focus();
  });

  /* Removing a ready chip only forgets the id client-side; the unlinked
   * row is the server janitor's to delete (24h). A project file stays in
   * the project. */
  function remove(event: Event, id: string) {
    void removed(event.currentTarget, () => {
      attachments = attachments.filter((attachment) => attachment.id !== id);
    });
  }

  function dismiss(event: Event, key: number) {
    void removed(event.currentTarget, () => {
      pending = pending.filter((entry) => entry.key !== key);
    });
  }

  function cancelUpload(event: Event, entry: PendingUpload) {
    void removed(event.currentTarget, () => {
      entry.controller.abort();
      pending = pending.filter((p) => p.key !== entry.key);
    });
  }

  /* A busy chip past cancelling (finishing) keeps its ×, disabled. */
  function forget(event: Event, view: ChipView) {
    if (view.tone === "busy" && !view.cancellable) return;
    const chip = view.chip;
    void removed(event.currentTarget, () => {
      if (chip.phase === "upload") chip.hidden = true;
      else drop(chip.key);
    });
  }

  function projectLabel(attachment: UploadResult): string {
    return `Remove ${baseName(attachment.filename)} from this message; the file stays in the project`;
  }

  function onpick(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    if (project !== null) addProjectFiles(filesFrom(input), [], false);
    else addFiles(filesFrom(input));
    /* Reset so picking the same file again fires change. */
    input.value = "";
  }

  function onpaste(event: ClipboardEvent) {
    const files = filesFrom(event.clipboardData);
    if (files.length === 0 || !canAttach || pastesAsText(event.clipboardData, files)) return;
    event.preventDefault();
    if (project !== null) addProjectFiles(files, [], true);
    else addFiles(files);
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
    if (project !== null) {
      const { files, folders } = droppedItems(event.dataTransfer);
      addProjectFiles(files, folders, false);
    } else {
      addFiles(filesFrom(event.dataTransfer));
    }
  }
</script>

<script module lang="ts">
  let menuCount = 0;
  let mentionCount = 0;
  let holdCount = 0;
</script>

<!-- role: the drop handlers make this a static element with interactions
     in a11y terms; "group" names it without claiming it is a control. -->
<div
  class="composer"
  class:dropping
  role="group"
  aria-label="Message composer"
  bind:this={root}
  {ondragover}
  {ondragleave}
  {ondrop}
>
  {#if project !== null || mentions !== null}
    <!-- Outside the chips, so it is in the page before the first one speaks. -->
    <p class="sr-only" aria-live="polite">{announcement}</p>
  {/if}
  {#if pickerOpen && project !== null}
    {#await loadPicker() then picker}
      <picker.default
        projectId={project.projectId}
        {vision}
        {pictureTokens}
        slots={slotsNow()}
        onattach={(entries: FileEntry[]) => void picked(entries)}
        oncancel={() => void pickCancelled()}
      />
    {/await}
  {/if}
  {#if attachments.length > 0 || pending.length > 0 || views.length > 0}
    <ul class="chips" aria-label="Attachments" bind:this={chipList}>
      {#each attachments as attachment (attachment.id)}
        {@const fromProject = isProjectAttachment(attachment)}
        <li class="chip" data-id={attachment.id}>
          {#if attachment.kind === "image"}
            <img class="thumb" src={attachmentUrl(attachment.id)} alt="" />
          {:else if attachment.kind === "document" && attachment.pages?.[0] !== undefined}
            <!-- M8.6: a PDF's first page stands for it; the chip is the whole document. -->
            <img class="thumb" src={attachmentUrl(attachment.pages[0].id)} alt="" />
          {/if}
          {#if fromProject}
            <Icon name="folder" /><span class="sr-only">From project files</span>
          {/if}
          <span class="name" title={attachment.filename}>{baseName(attachment.filename)}</span>
          <span class="meta">
            {sizeLabel(attachment)}{#if attachment.token_estimate !== null}{" · "}{formatTokens(
                attachment.token_estimate,
              )}{/if}{#if attachment.project && attachment.project.number > 1}{` · version ${attachment.project.number}`}{/if}{#if attachment.project?.newer}<span
                class="newer"
                title="Version {attachment.project.number} will be sent; version {attachment.project.latest} is in Files."
                >{" · a newer version exists"}</span
              >{/if}
          </span>
          <button
            type="button"
            class="x"
            aria-label={fromProject ? projectLabel(attachment) : `Remove ${attachment.filename}`}
            title={fromProject ? projectLabel(attachment) : undefined}
            disabled={locked}
            onclick={(event) => remove(event, attachment.id)}>×</button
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
              onclick={(event) => cancelUpload(event, entry)}>×</button
            >
          {:else}
            <span class="meta error" role="alert">{entry.error}</span>
            <button
              type="button"
              class="x"
              aria-label={`Dismiss ${entry.filename}`}
              onclick={(event) => dismiss(event, entry.key)}>×</button
            >
          {/if}
        </li>
      {/each}
      {#each views as view (view.chip.key)}
        {@const chip = view.chip}
        <li
          data-chip={chip.key}
          class="chip project-chip"
          class:pending={view.tone === "busy"}
          class:failed={view.tone === "failed"}
          class:chip-saved={view.tone === "note"}
        >
          {#if view.tone === "note"}
            <Icon name="folder" />
          {/if}
          <span class="name" title={chip.name}>{chip.name}</span>
          {#if view.tone === "busy"}
            {#if view.percent !== null}
              <span
                class="bar"
                role="progressbar"
                aria-label="Uploading {chip.name}"
                aria-valuemin="0"
                aria-valuemax="100"
                aria-valuenow={view.percent}><span class="fill" style:width="{view.percent}%"></span></span
              >
              <span class="meta">{view.percent}%</span>
            {:else}
              <span class="meta">{view.status}</span>
            {/if}
            <button
              type="button"
              class="x"
              aria-label={chip.phase === "attaching"
                ? `Remove ${chip.name} from this message; the file stays in the project`
                : `Cancel upload of ${chip.name}`}
              aria-disabled={view.cancellable ? undefined : "true"}
              onclick={(event) => forget(event, view)}>×</button
            >
          {:else if view.tone === "note"}
            <span class="meta note">{view.status}</span>
            <button type="button" class="x" aria-label="Dismiss {chip.name}" onclick={(event) => forget(event, view)}
              >×</button
            >
          {:else}
            <span class="meta error">{view.status}</span>
            {#if chip.phase === "failed" && chip.retryKey !== null}
              <button type="button" class="retry" aria-label="Retry {chip.name}" onclick={() => void retryChip(chip)}
                >Retry</button
              >
            {/if}
            <button type="button" class="x" aria-label="Dismiss {chip.name}" onclick={(event) => forget(event, view)}
              >×</button
            >
          {/if}
        </li>
      {/each}
    </ul>
  {/if}
  {#if clash !== null && queue !== null}
    {@const Strip = queue.ConflictStrip}
    {@const current = clash}
    <Strip
      class="attach-strip"
      conflicts={current.rows}
      bind:doSame={doSame[current.batchId]}
      hint={clashHint(current.rows[0])}
      onchoose={(item: QueueItem, choice: Choice) => void chooseClash(current.batchId, item, choice)}
    />
  {/if}
  {#if largeNote !== null}
    <p class="warn" role="status">{largeNote}</p>
  {/if}
  <div class="row">
    <input
      bind:this={fileInput}
      type="file"
      multiple
      accept={project === null ? acceptList(vision) : undefined}
      hidden
      onchange={onpick}
    />
    {#if project === null}
      <button
        type="button"
        class="attach"
        aria-label="Attach files"
        title="Attach files"
        bind:this={attachButton}
        disabled={!canAttach}
        onclick={() => fileInput?.click()}><Icon name="paperclip" /></button
      >
    {:else}
      <div class="attach-menu" bind:this={menuRoot}>
        <button
          type="button"
          class="attach"
          aria-label="Attach files"
          title="Attach files"
          aria-expanded={menuOpen}
          aria-controls={menuId}
          bind:this={attachButton}
          disabled={!canAttach}
          onclick={() => (menuOpen = !menuOpen)}><Icon name="paperclip" /></button
        >
        {#if menuOpen}
          <ul class="menu" id={menuId}>
            <li>
              <button
                type="button"
                class="item"
                aria-describedby={vision ? undefined : `${menuId}-hint`}
                onclick={fromDevice}><Icon name="upload" /> From this device</button
              >
              {#if !vision}
                <p class="item-hint" id="{menuId}-hint">Images and PDFs can't be attached with this model.</p>
              {/if}
            </li>
            <li>
              <button type="button" class="item" onclick={fromProject}
                ><Icon name="folder" /> From project files</button
              >
            </li>
          </ul>
        {/if}
      </div>
    {/if}
    <textarea
      bind:this={textarea}
      bind:value
      rows="1"
      {placeholder}
      disabled={locked}
      aria-describedby={describedby}
      aria-autocomplete={mentions?.messaging === "on" ? "list" : undefined}
      aria-controls={mentionListed ? mentionListId : undefined}
      aria-activedescendant={mentionListed ? mentionOptionId(Math.min(mentionActive, mentionRows.length - 1)) : undefined}
      {onkeydown}
      {onkeyup}
      {onpaste}
      oninput={syncMention}
      onclick={syncMention}
      onblur={onmentionblur}
    ></textarea>
    {#if mention !== null && mentions !== null}
      {@const context = mentions}
      {#await loadMentionPicker() then picker}
        <picker.default
          listId={mentionListId}
          optionId={mentionOptionId}
          items={mentionRows}
          total={mentionMatches.length}
          active={Math.min(mentionActive, Math.max(mentionRows.length - 1, 0))}
          messaging={context.messaging}
          loading={context.chats === null}
          failed={context.chats === null && context.failed === true}
          hasOthers={filterChats(context.chats ?? [], "", context.self).length > 0}
          onpick={(chat: MentionChat) => void pickMention(chat)}
          onactive={(index: number) => (mentionActive = index)}
        />
      {/await}
    {/if}
    {#if holding}
      <!-- Greyed but focusable, so its reason is read with it; the guard is sendable. -->
      <button
        class="send"
        aria-disabled="true"
        aria-describedby={holdId}
        title="Send (Ctrl+Enter)"
        aria-keyshortcuts="Control+Enter Meta+Enter"
        onclick={() => {
          if (sendable) onsend();
        }}>Send</button
      >
      {#if oncancel !== undefined}
        <button class="send cancel" disabled={cancelling} onclick={() => oncancel?.()}>
          {cancelling ? "Stopping…" : "Stop"}
        </button>
      {/if}
    {:else if busy && oncancel !== undefined}
      <button class="send cancel" disabled={cancelling} onclick={() => oncancel?.()}>
        {cancelling ? "Stopping…" : "Stop"}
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
  {#if holding}
    <p class="hold-hint" id={holdId}>{automatic}</p>
  {/if}
  {#if mentionEcho.length > 0}
    <!-- The tokens in the text, read as names. -->
    <p class="mention-echo">
      Mentions:{#each mentionEcho as part (part.number)}{" "}<bdi class="mention-chip">{mentionLabel(part)}</bdi>{/each}
    </p>
  {/if}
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

  /* Positioned: the mention picker opens above it. */
  .row {
    position: relative;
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

  .send:disabled,
  .send[aria-disabled="true"] {
    background: var(--bg-hover);
    color: var(--fg-dim);
    cursor: default;
  }

  /* Why Send waits while an automatic reply holds the chat. */
  .hold-hint {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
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
    max-width: min(12rem, 45vw);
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

  .x:hover:not(:disabled, [aria-disabled="true"]) {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .x:disabled,
  .x[aria-disabled="true"] {
    cursor: default;
    opacity: 0.5;
  }

  .warn {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .mention-echo {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 0.3rem;
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .mention-chip {
    max-width: min(16rem, 60vw);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    padding: 0.05rem 0.45rem;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--bg-elev);
    color: var(--fg);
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
  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  /* The project composer's paperclip opens a small menu above it. */
  .attach-menu {
    position: relative;
    flex-shrink: 0;
  }

  .menu {
    position: absolute;
    bottom: calc(100% + 0.35rem);
    left: 0;
    z-index: 5;
    width: max-content;
    max-width: min(18rem, 80vw);
    margin: 0;
    padding: 0.3rem;
    list-style: none;
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 10px;
    box-shadow: 0 0.25rem 1rem rgb(0 0 0 / 0.18);
  }

  .item {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    width: 100%;
    background: none;
    border: 0;
    border-radius: 6px;
    color: var(--fg);
    font: inherit;
    font-size: 0.9rem;
    padding: 0.45rem 0.6rem;
    text-align: left;
    cursor: pointer;
  }

  .item:hover,
  .item:focus-visible {
    background: var(--bg-hover);
    outline: none;
  }

  .item-hint {
    margin: 0 0.6rem 0.3rem;
    font-size: 0.78rem;
    color: var(--fg-dim);
  }

  /* Nothing attached and nothing wrong: neutral, and room for the reason. */
  .project-chip.failed,
  .chip-saved {
    flex-basis: 100%;
  }

  .meta.note {
    color: var(--fg);
    white-space: normal;
  }

  .newer {
    color: var(--accent-text);
  }

  .bar {
    flex: 0 0 4rem;
    height: 0.35rem;
    border-radius: 999px;
    background: var(--bg-hover);
    overflow: hidden;
  }

  .fill {
    display: block;
    height: 100%;
    background: var(--accent);
  }

  .retry {
    flex-shrink: 0;
    background: none;
    border: 1px solid var(--border);
    border-radius: 6px;
    color: var(--fg);
    font: inherit;
    font-size: 0.75rem;
    padding: 0.05rem 0.45rem;
    cursor: pointer;
  }

  .retry:hover {
    background: var(--bg-hover);
  }
</style>
