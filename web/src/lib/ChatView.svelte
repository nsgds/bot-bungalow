<script lang="ts">
  import { onDestroy, onMount } from "svelte";
  import {
    api,
    ApiError,
    isContextOverflow,
    isImagesOverBudget,
    isSendCancelled,
    reattachStream,
    saveDraft,
    sendMessage,
    type Availability,
    type ContextInfo,
    type ConversationDetail,
    type CompactPlan,
    type ConversationSummary,
    type Message,
    type ReasoningConfig,
    type SendCancelled,
    type SendResult,
    type StreamEvent,
    type UploadResult,
  } from "./api";
  import AttachmentList from "./AttachmentList.svelte";
  import { advanceSegments, openFenceTail } from "./blocks";
  import Composer from "./Composer.svelte";
  import ContextMeter from "./ContextMeter.svelte";
  import { compactConfirmText, compactDisabledReason } from "./contextMeter";
  import { MAX_ATTACHMENTS } from "./attachments";
  import Markdown from "./Markdown.svelte";
  import Reasoning from "./Reasoning.svelte";
  import {
    reasoningMetaLabel,
    reclassifiedNotice,
    resolveLevel,
    staleLevelNotice,
  } from "./reasoningControl";
  import {
    describeImagesOverBudget,
    describeSendError,
    describeStreamError,
    formatTokenCount,
    isReasoningLevelRejection,
    unavailableReasonFromSendError,
    unavailableReasonFromStreamError,
  } from "./sendFailure";
  import StreamCode from "./StreamCode.svelte";
  import { COPIED_MS, COPY_LABEL, copyText, type CopyOutcome } from "./copy";
  import Icon from "./Icon.svelte";
  import SummaryDialog from "./SummaryDialog.svelte";
  import SystemPromptViewer, { systemPromptLabel } from "./SystemPromptViewer.svelte";
  import TextAttachmentViewer from "./TextAttachmentViewer.svelte";
  import {
    isSameLocalDay,
    localTimeLabel,
    parseTimestamp,
    separatorLabel,
    serverNow,
  } from "./time";
  import {
    loadStoredToggles,
    loadToggles,
    prefsToToggles,
    togglesToPrefs,
    type Toggles,
  } from "./toggles";

  let {
    id,
    pendingSend,
    pendingAttachments = [],
    pendingReasoningLevel = null,
    onupdated,
  }: {
    id: string;
    /* First message of a just-created conversation; sent on mount. */
    pendingSend?: string;
    /* Its attachments, as ids only: the new-chat composer uploaded them
     * (unlinked rows server-side) and hands over nothing else, so until the
     * post-send refetch the pending bubble shows them as generic chips — and
     * a rollback keeps them as `carriedStubs` for the next send. */
    pendingAttachments?: string[];
    /* The reasoning level the new-chat composer showed, handed over
     * explicitly because the fresh row has no composer_prefs for the seed
     * below to find. null = the row's default. */
    pendingReasoningLevel?: string | null;
    onupdated: () => void;
  } = $props();

  /* The in-progress assistant turn. `closed` blocks are FROZEN — rendered via
   * a keyed each and never mutated after being pushed, so selection in
   * finished text survives chunks; only `tail` re-renders. */
  interface Live {
    reasoning: string;
    reasoningLive: boolean;
    reasoningStarted: number | null;
    /* Streaming OFF (M2 two-chunk) buffers reasoning and withholds the strip
     * until the first content event; ON shows it from the first delta.
     * Sticky within a generation: once true it is not set back to false — a
     * reasoning event arriving after the reveal (interleaved reasoning, a
     * late summary) appends to the visible strip instead of tearing it down. */
    reasoningShown: boolean;
    /* Per-turn advisories from the relay's `notice` events (details only),
     * shown above the reply; moved to `turnNotices` when the turn persists. */
    notices: string[];
    /* The wait line (`queued` at the send gate, `model_pending` at the
     * model — each its own sentence, M8.14): true only while the wait
     * lasts, so it is its own field, cleared by the first reply event and
     * never filed with the turn (it stayed on screen for the session
     * before). The code drives the indicator too: while queued nothing has
     * been sent, so it must not say "Generating…". */
    waiting: { code: string; detail: string } | null;
    content: string;
    closed: string[];
    tail: string;
  }

  type Outcome = "done" | "error" | "cancelled" | "closed";

  const CANCELLED_NOTICE = "Cancelled — your message is back in the composer.";
  const UNDONE_NOTICE = "Undone — your message is back in the composer.";
  const UNDO_STALE_NOTICE =
    "The conversation changed on another device — nothing was undone.";
  const UNDO_BUSY_NOTICE = "Undo refused — a reply is generating.";
  /* A cancelled compaction writes nothing, so there is no draft to mention. */
  const COMPACTION_CANCELLED_NOTICE = "Compaction cancelled — nothing was changed.";
  const NOTHING_TO_COMPACT_NOTICE = "Nothing to compact right now.";

  let messages = $state<Message[]>([]);
  let model = $state("");
  let endpointId = $state("");
  /* The conversation model's vision flag (false once its row is gone): gates
   * the composer's image button; the server re-checks at upload and send. */
  let vision = $state(false);
  /* The system prompt pinned at creation (text + name), from the detail
   * — the header's button opens it in a dialog, showing exactly what is
   * sent upstream; the dialog sits outside the transcript's scroll
   * container, so viewing it cannot move the reader. */
  let systemPrompt = $state<string | null>(null);
  let systemPromptName = $state<string | null>(null);
  let promptOpen = $state(false);
  /* The id-only stub whose viewer is open (kind unknown until the
   * refetch — the viewer refuses an image itself). */
  let stubViewing = $state<string | null>(null);
  /* M3 tap-to-reveal: the one message whose meta line is shown beneath it. */
  let revealedId = $state<string | null>(null);
  let lastPointerTouch = false;
  /* M3 whole-message copy: the one button showing an outcome, for COPIED_MS. */
  let copyStatus = $state<{ id: string; outcome: CopyOutcome } | null>(null);
  let copyTimer: ReturnType<typeof setTimeout> | null = null;
  let loaded = $state(false);
  let loadError = $state<string | null>(null);
  let draft = $state("");
  /* Composer toggle state: provisionally the synchronous uid-scoped defaults
   * (hard defaults until the uid is known), re-seeded
   * authoritatively in init() where composer_prefs (M1.5 per-conversation
   * memory) win over the awaited stored defaults. Bound into the Composer,
   * which stays hidden until init() finishes. */
  let toggles = $state<Toggles>(loadToggles());
  /* The pinned row's reasoning config (null once the row is gone) and
   * the level the next send carries — seeded in init() from the detail's
   * EFFECTIVE `reasoning_level` (the server has already replaced a stored
   * level the row no longer has by the default), or from the new chat's
   * explicit pick; a user change rides composer_prefs like the toggles. */
  let reasoning = $state<ReasoningConfig | null>(null);
  let reasoningLevel = $state<string | null>(null);
  /* The one-time notice when the stored level was stale on open. */
  let staleNotice = $state<string | null>(null);
  let pendingUser = $state<string | null>(null);
  /* Attachments travel like the draft text: out of the composer into the
   * pending bubble at send, back into the composer on a rollback. The
   * composer's uploads carry full metadata (real thumbnails/chips in the
   * bubble); a new chat's first send arrives as ids only (`pendingStubs`). */
  let attachments = $state<UploadResult[]>([]);
  let pendingShown = $state<UploadResult[]>([]);
  let pendingStubs = $state<string[]>([]);
  /* Ids-only stubs a rollback handed back: still unlinked and re-sendable
   * server-side, but the Composer cannot render them (no metadata), so they
   * sit beside it as generic chips and ride the next send from here. */
  let carriedStubs = $state<string[]>([]);
  let generating = $state(false);
  let cancelling = $state(false);
  let sendError = $state<string | null>(null);
  /* The user's Cancel landed: neutral notice, NOT an error. */
  let cancelNotice = $state<string | null>(null);
  let availability = $state<Availability | null>(null);
  /* The availability probe in flight — Retry reads "Checking…" meanwhile. */
  let checking = $state(false);
  /* The last probe REQUEST failed (our API, not the LLM endpoint): nothing
   * was observed, so the banner does not move — but the poll must still
   * retry, including when no answer has ever landed. */
  let probeInconclusive = $state(false);
  /* The context meter's inputs and the compaction summary, both from
   * the detail (null: row gone / not compacted yet), and what the in-flight
   * generation IS, so the indicator can read "Compacting…". */
  let context = $state<ContextInfo | null>(null);
  let summary = $state<ConversationSummary | null>(null);
  /* The server's compaction plan (which rung, or why blocked). */
  let compactPlan = $state<CompactPlan | null>(null);
  let generatingKind = $state<"send" | "compaction">("send");
  let summaryOpen = $state(false);
  /* The fit-check 422 in words, shown with a Compact action instead of a
   * raw error; the draft is already back in the composer by then. */
  let overflowNotice = $state<string | null>(null);
  /* The quiet outcome of a Compact the server found nothing for (422). */
  let compactNotice = $state<string | null>(null);
  let scroller = $state<HTMLElement | undefined>(undefined);
  let messagesColumn = $state<HTMLElement | undefined>(undefined);
  let atBottom = $state(true);
  /* The reasoning strip's open state: the live reply's while it streams,
   * handed to the persisted row's id when it lands, so landing does not
   * close a strip the reader opened. Per message, never persisted. */
  let liveReasoningOpen = $state(false);
  let reasoningOpen = $state<Record<string, boolean>>({});

  /* Landing, on any path (done, a missed terminal's refetch, the local
   * fallback): the live strip's state goes to the row that replaces it,
   * then resets so the next reply's strip starts collapsed. */
  function carryReasoningOpen(rows: ReadonlyArray<{ id: string; role: string }>): void {
    if (!liveReasoningOpen) return;
    for (let i = rows.length - 1; i >= 0; i--) {
      if (rows[i].role === "assistant") {
        reasoningOpen[rows[i].id] = true;
        break;
      }
    }
    liveReasoningOpen = false;
  }
  let live = $state<Live | null>(null);
  /* Elapsed-timer anchor (epoch ms, on the SERVER's clock):
   * the server's generating_since on open/reattach, serverNow() for a fresh
   * send; the ticking side uses serverNow() too, so the client's clock skew
   * cancels out of the arithmetic and a late-attaching device still shows
   * true elapsed time. */
  let generatingSince = $state<number | null>(null);
  let nowTick = $state(serverNow());
  /* finish_reason is not part of the stored Message shape — it arrives with
   * the send result / done event, so the truncation footer is session-local. */
  let finishReasons = $state<Record<string, string>>({});
  /* Notice details per assistant message id (the `notice` events of the turn
   * that produced it, or the buffered SendResult's `notices`) — session-local
   * like finishReasons, dismissible per line. */
  let turnNotices = $state<Record<string, string[]>>({});

  /* What a send carries besides the text: the reasoning level and the
   * streaming toggle as the composer showed them at that moment. */
  interface SendSnapshot extends Toggles {
    reasoning_level: string | null;
  }

  let lastSavedDraft = "";
  let lastSavedPrefs = "";
  let lastSendSnapshot: SendSnapshot | null = null;
  let disposed = false;
  let activeGen: AsyncGenerator<StreamEvent, void, void> | null = null;
  /* Aborts the active stream's fetch. Load-bearing next to gen.return(): a
   * return queued while the generator awaits reader.read() on an idle
   * connection (a non-streaming reattach emits nothing for minutes) cannot
   * run until the next chunk — only the abort closes the socket promptly, so
   * view switches must not park connections until the browser's per-origin
   * cap hangs every API call. */
  let activeAbort: AbortController | null = null;
  /* Whether the current consume() saw at least one event — a transport error
   * before any event is a send failure; after one, the server is mid-
   * generation and we must follow it, not roll back. */
  let sawStreamEvent = false;

  onMount(() => {
    document.addEventListener("visibilitychange", onHidden);
    document.addEventListener("keydown", onNavKey);
    void init();
  });

  onDestroy(() => {
    document.removeEventListener("visibilitychange", onHidden);
    document.removeEventListener("keydown", onNavKey);
    disposed = true;
    if (copyTimer !== null) clearTimeout(copyTimer);
    /* A pending debounced draft save dies with the component; the keystrokes
     * from the last second must not. */
    flushDraft();
    /* Detaches this viewer only — the server-side generation runs on and
     * persists regardless; stopping it is the explicit Cancel button, never
     * a disconnect. */
    activeAbort?.abort();
    if (activeGen !== null) void activeGen.return(undefined);
  });

  function freshLive(): Live {
    return {
      reasoning: "",
      reasoningLive: false,
      reasoningStarted: null,
      reasoningShown: false,
      notices: [],
      waiting: null,
      content: "",
      closed: [],
      tail: "",
    };
  }

  function sleep(ms: number): Promise<void> {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  /* Every refetch of the detail lands through here — init, done, the
   * cancelled/error resync, the reattach miss — so a flag like `vision`
   * cannot go stale on one path (an admin flipping it mid-conversation used
   * to show only after reopen). */
  function applyDetail(detail: ConversationDetail): void {
    messages = detail.messages;
    model = detail.model;
    endpointId = detail.endpoint_id;
    vision = detail.vision;
    systemPrompt = detail.system_prompt ?? null;
    systemPromptName = detail.system_prompt_name ?? null;
    reasoning = detail.reasoning ?? null;
    context = detail.context ?? null;
    summary = detail.summary ?? null;
    compactPlan = detail.compact ?? null;
    generatingKind = detail.generating_kind === "compaction" ? "compaction" : "send";
    /* A refetch after init: the composer's level stays unless the row was
     * reclassified underneath it (an admin edit, a wizard run) and no longer
     * has it — then the default, as the server would resolve it. Init seeds
     * from the detail itself (below), so this cannot revert a fresh pick. */
    if (loaded) reasoningLevel = resolveLevel(reasoning, reasoningLevel);
  }

  async function init() {
    /* The uid-scoped defaults arrive async; fetch them in
     * parallel with the conversation. */
    const seedPromise = loadStoredToggles();
    let detail;
    try {
      detail = await api.conversations.get(id);
    } catch (cause) {
      loadError =
        cause instanceof ApiError
          ? `Could not load this conversation (HTTP ${cause.status}).`
          : "Could not load this conversation: network error.";
      return;
    }
    applyDetail(detail);
    /* Per-conversation toggle memory: composer_prefs (when ever saved) wins
     * over the uid-scoped localStorage seed. Marked saved either way so
     * merely opening a conversation never writes prefs — only a user change
     * does. The reasoning level seeds from the detail's effective level
     * (never from composer_prefs directly), or from the new chat's explicit
     * pick, which counts as a user change: the "saved" mark is the detail's
     * level, so the pick reaches composer_prefs with the next debounced PUT. */
    const storedLevel = detail.reasoning_level ?? null;
    reasoningLevel = resolveLevel(reasoning, pendingReasoningLevel ?? storedLevel);
    toggles = prefsToToggles(detail.composer_prefs ?? null, await seedPromise);
    lastSavedPrefs = JSON.stringify(togglesToPrefs(toggles, storedLevel));
    if (detail.reasoning_level_stale === true && storedLevel !== null) {
      staleNotice = staleLevelNotice(storedLevel);
    }
    if (detail.draft !== null && pendingSend === undefined && pendingAttachments.length === 0) {
      draft = detail.draft;
      lastSavedDraft = detail.draft;
    }
    loaded = true;
    void check();
    if (detail.generating) {
      /* In flight (possibly started on another device): reattach — buffered
       * events replay from the start, then live ones follow. The elapsed
       * timer anchors to the server's generating_since, not our attach time. */
      const anchor =
        detail.generating_since === undefined
          ? NaN
          : parseTimestamp(detail.generating_since).getTime();
      generatingSince = Number.isNaN(anchor) ? serverNow() : anchor;
      generating = true;
      try {
        await watchLive(null, generatingKind === "compaction" ? true : toggles.stream);
      } finally {
        generating = false;
        cancelling = false;
      }
    } else if (pendingSend !== undefined || pendingAttachments.length > 0) {
      await sendContent(pendingSend ?? "", [], pendingAttachments);
    }
  }

  /* M4 tri-state: a DEFINITIVE answer alone changes what is on screen. An
   * inconclusive probe (available null — our probe timed out, or a router
   * answered 504/502) keeps the banner and the composer as they are; the
   * next tick, Retry or the send itself settles it. One probe at a time, so
   * Retry can read "Checking…" without stacking requests. */
  async function check() {
    if (checking) return;
    checking = true;
    try {
      const result = await api.conversations.availability(id);
      if (result.available !== null) availability = result;
      probeInconclusive = result.available === null;
    } catch {
      /* A failure of OUR API — an offline phone, a proxy 502, a 500 from
       * our own route — observed nothing about the LLM endpoint, so it is
       * inconclusive like `available: null`: the banner and the composer
       * stay as they are, and the poll retries. */
      probeInconclusive = true;
    } finally {
      checking = false;
    }
  }

  /* Re-check every 30s while unavailable, but only when the tab is visible;
   * returning to the tab checks immediately. Recovery clears the banner. An
   * INCONCLUSIVE probe polls too — a failed request or a null answer — since
   * nothing is on screen to retry and the model may since have settled. */
  $effect(() => {
    if (!probeInconclusive && (availability === null || availability.available !== false)) return;
    const tick = () => {
      if (document.visibilityState === "visible") void check();
    };
    const timer = setInterval(tick, 30_000);
    document.addEventListener("visibilitychange", tick);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  });

  const composerDisabled = $derived(availability !== null && availability.available === false);

  /* M8.2 Undo: the latest exchange — the last user message and its reply
   * when there is one — offered only when nothing is in flight, the model is
   * available, and the exchange sits after the compaction seam (removing a
   * summarised message would make the summary stop applying; the server
   * refuses the same way). One level, never history editing. */
  const undoTarget = $derived.by((): { userId: string; replyId: string | null } | null => {
    /* Not gated on the model being available: the server needs no model,
     * and rephrasing while it is down is a fair thing to want. */
    if (generating || live !== null || pendingUser !== null) return null;
    if (messages.length === 0) return null;
    const last = messages[messages.length - 1];
    const userIndex = last.role === "assistant" ? messages.length - 2 : messages.length - 1;
    const user = messages[userIndex];
    if (user === undefined || user.role !== "user") return null;
    if (summary !== null) {
      const cutoffIndex = messages.findIndex((m) => m.id === summary.upto_message_id);
      if (cutoffIndex >= userIndex) return null;
    }
    return { userId: user.id, replyId: last.role === "assistant" ? last.id : null };
  });

  async function undoLast(): Promise<void> {
    const target = undoTarget;
    if (target === null) return;
    const what =
      target.replyId === null
        ? "Return your message to the composer?"
        : "Remove this reply and return your message to the composer?";
    const question =
      draft.trim() === "" ? what : `${what} It will be placed above the draft you have typed.`;
    if (!confirm(question)) return;
    const user = messages.find((m) => m.id === target.userId);
    let result: Awaited<ReturnType<typeof api.conversations.undoLast>>;
    try {
      result = await api.conversations.undoLast(id, { user_id: target.userId, reply_id: target.replyId });
    } catch (cause) {
      const code =
        cause instanceof ApiError && typeof cause.detail === "object" && cause.detail !== null
          ? (cause.detail as { error?: string }).error
          : undefined;
      if (code === "stale") {
        /* What the dialog described is no longer the latest exchange (another
         * device sent meanwhile): nothing was removed; show what is there. */
        cancelNotice = UNDO_STALE_NOTICE;
        await resyncMessages();
        return;
      }
      sendError =
        code === "already_generating"
          ? UNDO_BUSY_NOTICE
          : cause instanceof ApiError
            ? `Undo failed (HTTP ${cause.status}).`
            : "Undo failed: network error.";
      return;
    }
    /* The same refill a cancel gets: the text merges above a typed draft, the
     * attachments come back as chips in the upload's own shape (the server
     * sends it, accounting included) — as many as the composer's cap allows;
     * the rest stay on the server, unlinked, and the notice says so. */
    const back = result.attachments.filter((item) => !attachments.some((kept) => kept.id === item.id));
    const room = Math.max(0, MAX_ATTACHMENTS - attachments.length);
    const kept = back.slice(0, room);
    if (kept.length > 0) attachments = [...kept, ...attachments];
    if (user !== undefined && user.content !== "") {
      draft = draft.trim() === "" ? user.content : `${user.content}\n${draft}`;
    }
    sendError = null;
    cancelNotice =
      back.length > kept.length
        ? `${UNDONE_NOTICE} ${back.length - kept.length} of its attachments did not fit beside the ones you had attached.`
        : UNDONE_NOTICE;
    await resyncMessages();
    onupdated();
  }
  /* The meter shows from the first reply on; before that nothing is counted. */
  const hasReply = $derived(messages.some((message) => message.role === "assistant"));
  /* M8.10: the detail already says the conversation's images exceed what
   * one send may carry — the send would be refused, so say so first. */
  const imagesOverBudget = $derived(
    context !== null && context.image_bytes > context.max_image_bytes,
  );
  /* Why Compact is disabled right now (null = offered): the local states
   * plus the server's plan from the detail (M5.3 — the cutoff ladder is
   * sized server-side), so the menu says why before any request. */
  /* Held at the send gate: nothing has left yet, so the indicator and the
   * composer say "Waiting to send…" rather than "Generating…" (M8.14). */
  const queuedAtGate = $derived(live !== null && live.waiting?.code === "queued");
  const compactBlocked = $derived(
    compactDisabledReason({
      generating,
      compacting: generatingKind === "compaction",
      unavailable: composerDisabled,
      plan: compactPlan,
    }),
  );
  /* Uploads waiting in the composer count toward the meter like the draft. */
  const attachmentTokens = $derived(
    attachments.reduce((sum, item) => sum + (item.token_estimate ?? 0), 0),
  );
  /* Where the composer uploads to: the conversation's pinned model row. */
  const uploadTarget = $derived(loaded ? { endpoint_id: endpointId, model } : null);

  /* Server-synced draft + composer prefs, one debounced ~1s PUT (M1.5: the
   * toggles ride the same request) so keystrokes never map 1:1 to requests.
   * Save failures are silent; the next edit retries. Paused while generating:
   * the send owns the draft column then, and a stale PUT could race — and
   * wipe — a rollback's draft write-back; the pause ending re-runs this and
   * saves any pending diff (e.g. a toggle flipped just before send). */
  $effect(() => {
    const value = draft;
    const prefsObj = togglesToPrefs(toggles, reasoningLevel);
    const prefs = JSON.stringify(prefsObj);
    if (!loaded || generating) return;
    if (value === lastSavedDraft && prefs === lastSavedPrefs) return;
    const timer = setTimeout(() => {
      if (value === lastSavedDraft && prefs === lastSavedPrefs) return; // a flush beat the timer
      void saveDraft(id, value, { prefs: prefsObj })
        .then(() => {
          lastSavedDraft = value;
          lastSavedPrefs = prefs;
        })
        .catch(() => {});
    }, 1000);
    return () => clearTimeout(timer);
  });

  /* Flush a not-yet-debounced draft save. NOT in the $effect teardown — that
   * runs on every keystroke and would defeat the debounce; only unmount and
   * tab-hide call this. lastSaved* update optimistically so a racing
   * debounce timer does not duplicate the PUT; the fetch itself survives
   * unmount. */
  function flushDraft(keepalive = false): void {
    if (!loaded || generating) return;
    const value = draft;
    const prefsObj = togglesToPrefs(toggles, reasoningLevel);
    const prefs = JSON.stringify(prefsObj);
    if (value === lastSavedDraft && prefs === lastSavedPrefs) return;
    lastSavedDraft = value;
    lastSavedPrefs = prefs;
    void saveDraft(id, value, { keepalive, prefs: prefsObj }).catch(() => {});
  }

  /* Tab close / phone lock don't unmount the component; keepalive lets the
   * flush outlive the page. */
  function onHidden(): void {
    if (document.visibilityState === "hidden") flushDraft(true);
  }

  function send() {
    void sendContent(draft, attachments, carriedStubs);
  }

  /* `attached`: the composer's uploads riding this send; `stubIds`: ids
   * without metadata — the new-chat composer's uploads on the first send,
   * `carriedStubs` after a rollback. Empty content is allowed only with
   * something attached — the server enforces the same rule. */
  async function sendContent(
    content: string,
    attached: UploadResult[] = [],
    stubIds: string[] = [],
  ) {
    content = content.trim();
    const attachmentIds = [...attached.map((item) => item.id), ...stubIds];
    if ((content === "" && attachmentIds.length === 0) || generating) return;
    /* Snapshot the bound composer state: what THIS send used, whatever the
     * composer does afterwards. `stream` is presentation-only since M1.5 but
     * still travels in the body — it is the snapshot on the message rows.
     * The level goes as shown (null = the row's default); a level the row
     * lacks is the server's 422, never a silent substitution here. */
    const snapshot: SendSnapshot = {
      reasoning_level: reasoningLevel,
      stream: toggles.stream,
    };
    lastSendSnapshot = snapshot;
    draft = "";
    /* The send clears the server-side draft itself; without this the unmount
     * flush would PUT a stale "" that can race — and wipe — the rollback's
     * draft write-back. */
    lastSavedDraft = "";
    const sent = [...attached];
    attachments = attachments.filter((item) => !sent.some((s) => s.id === item.id));
    pendingShown = sent;
    pendingStubs = [...stubIds];
    carriedStubs = carriedStubs.filter((stubId) => !stubIds.includes(stubId));
    sendError = null;
    cancelNotice = null;
    overflowNotice = null;
    compactNotice = null;
    pendingUser = content;
    liveReasoningOpen = false; // a new reply's strip starts collapsed
    generatingSince = serverNow();
    generatingKind = "send";
    generating = true;
    try {
      if (snapshot.stream) {
        live = freshLive();
        let outcome: Outcome;
        try {
          const controller = new AbortController();
          activeAbort = controller;
          outcome = await consume(
            sendMessage(
              id,
              content,
              {
                reasoning_level: snapshot.reasoning_level,
                stream: true,
                attachment_ids: attachmentIds,
              },
              controller.signal,
            ),
            content,
          );
        } catch (cause) {
          /* Before any event: a real send failure (pre-stream ApiError or
           * unreachable server) — rollback UX below. After one: the transport
           * died but the generation lives on server-side. */
          if (!sawStreamEvent) throw cause;
          outcome = "closed";
        }
        /* Closed without a terminal event = connection dropped mid-generation;
         * the server keeps going, so follow it rather than trusting the
         * partial. */
        if (outcome === "closed") await watchLive(content);
      } else {
        await sendBuffered(content, attachmentIds, snapshot);
      }
    } catch (cause) {
      /* Pre-stream and buffered-send failures: nothing (or nothing lasting)
       * persisted server-side; the draft returns to the composer (in front of
       * anything typed meanwhile). */
      pendingUser = null;
      live = null;
      draft = draft.trim() === "" ? content : `${content}\n${draft}`;
      if (cause instanceof ApiError && cause.status === 404 && attachmentIds.length > 0) {
        /* The server no longer has an upload this send named (janitor-
         * expired, or a concurrent send claimed it): restoring the chip
         * would loop the user into resending a dead id. The text still
         * returns above; the notice carries the server's detail. */
        dropPendingAttachments();
      } else {
        restoreAttachments();
      }
      if (
        cause instanceof ApiError &&
        cause.status === 409 &&
        !(
          typeof cause.detail === "object" &&
          cause.detail !== null &&
          (cause.detail as { error?: string }).error === "model_unavailable"
        )
      ) {
        /* 409 that is not the availability shape = a generation is already in
         * flight (raced from another device): attach to it instead of erroring. */
        await watchLive(null, generatingKind === "compaction" ? true : toggles.stream);
        return;
      }
      if (cancelling) {
        /* A cancel raced the settlement into an unshaped failure; the server
         * rolled back to draft either way — report a cancel, not an error. */
        cancelNotice = cancelledNotice();
        return;
      }
      if (isContextOverflow(cause) || isImagesOverBudget(cause)) {
        /* The fit check (or, M8.10, the send budget) refused before
         * anything persisted: the numbers as a notice with the Compact
         * action instead of a raw error. It says nothing about
         * availability, so no probe. */
        overflowNotice = describeSendError(cause);
        return;
      }
      sendError = describeSendError(cause);
      if (isReasoningLevelRejection(cause)) {
        /* An admin reclassified the model while this conversation was open,
         * so the level the composer was showing no longer exists on the row
         * and the server refused it (never a silent substitution). Only a
         * refetch of the detail re-renders the control on the NEW shape —
         * without it every retry repeats this 422 until a reload. Nothing was
         * persisted by the refused send, so replacing the messages is safe. */
        await resyncMessages();
        staleNotice = reclassifiedNotice(reasoningLevel);
        return;
      }
      const reason = unavailableReasonFromSendError(cause);
      if (reason !== null) {
        /* A connect-error / 404 / 503 send failure IS unavailability, even
         * while /v1/models still lists the model — set the banner directly
         * (an immediate re-probe could clear it); the 30s re-check and the
         * manual Retry own recovery. */
        availability = { available: false, reason };
      } else {
        void check();
      }
    } finally {
      generating = false;
      cancelling = false;
    }
  }

  /* The Streaming-toggle-OFF send (M1.5, presentation-only toggle): the HTTP
   * response is buffered JSON, but the generation streams server-side either
   * way — so ONE reattach connection follows it. Since M2 it delivers the
   * reply in two chunks: the whole reasoning the moment reasoning ENDS (the
   * first content frame), the text at done — content frames are deliberately
   * NOT rendered, that is what the toggle means — plus a cancelled/error
   * terminal that can beat the JSON response. Whichever side reaches a
   * terminal first settles the UI; the other side's result is discarded. */
  async function sendBuffered(
    content: string,
    attachmentIds: string[],
    snapshot: SendSnapshot,
  ): Promise<void> {
    let streamOutcome: Outcome | null = null;
    let followerSawEvent = false;
    let stopFollower = false;
    /* Initialized to a no-op (not null): tsc cannot see the assignment inside
     * the promise executor, and resolving a settled promise is harmless. */
    let wake: () => void = () => {};
    const nap = (ms: number) =>
      new Promise<void>((resolve) => {
        wake = resolve;
        setTimeout(resolve, ms);
      });

    const follower = (async () => {
      for (let attempt = 0; !disposed && !stopFollower; attempt++) {
        try {
          live = freshLive(); // reattach replays from the start — reset, don't double
          const controller = new AbortController();
          activeAbort = controller;
          const outcome = await consume(reattachStream(id, controller.signal), content, false);
          followerSawEvent ||= sawStreamEvent;
          if (outcome !== "closed") {
            streamOutcome = outcome;
            return;
          }
        } catch {
          /* 404 while the generation is still registering (or after it
           * settled), or a transport drop: retry; if we never attach, the
           * JSON response owns the terminal. */
          followerSawEvent ||= sawStreamEvent;
        }
        if (disposed || stopFollower) return;
        await nap(attempt < 4 ? 500 : 2500);
      }
    })();

    let result: SendResult | SendCancelled | null = null;
    let failure: unknown = null;
    try {
      result = await sendMessage(id, content, {
        reasoning_level: snapshot.reasoning_level,
        stream: false,
        attachment_ids: attachmentIds,
      });
    } catch (cause) {
      failure = cause;
    }
    /* The JSON side settled: wind the follower down deterministically, then
     * let whichever terminal landed first win. */
    stopFollower = true;
    wake();
    activeAbort?.abort();
    await follower;
    if (disposed) return;
    if (streamOutcome !== null) return; // the follower already settled the UI
    live = null;
    if (failure !== null) {
      if (!(failure instanceof ApiError) && followerSawEvent) {
        /* The JSON connection died but we saw the generation running — follow
         * it to its end instead of rolling back a send that is still alive
         * (still buffered: the toggle is off). */
        await watchLive(content, false);
        return;
      }
      throw failure;
    }
    const settled = result as SendResult | SendCancelled;
    if (isSendCancelled(settled)) {
      /* The buffered twin of the cancelled event. */
      await applyCancelled(settled.draft, content);
      return;
    }
    messages.push(settled.user_message, settled.assistant_message);
    if (settled.assistant_message.finish_reason !== null) {
      finishReasons[settled.assistant_message.id] = settled.assistant_message.finish_reason;
    }
    const lasting = settled.notices.filter(
      (notice) => notice.code !== "queued" && notice.code !== "model_pending",
    );
    if (lasting.length > 0) {
      turnNotices[settled.assistant_message.id] = lasting.map((notice) => notice.detail);
    }
    pendingUser = null;
    dropPendingAttachments();
    /* A completed send is proof of availability. */
    if (composerDisabled) availability = { available: true, reason: null };
    onupdated();
  }

  /* POST …/cancel: abort the in-flight generation (M1.5 — Cancel reverses the
   * M1 no-Stop decision). Success here is only the REQUEST landing; the
   * settlement is the distinct `cancelled` terminal event (or the buffered
   * response's cancelled shape) — until then the button stays "Cancelling…". */
  async function cancel() {
    if (!generating || cancelling) return;
    cancelling = true;
    try {
      await api.conversations.cancel(id);
    } catch {
      /* 409 nothing_to_cancel (already finished, persistence begun, or not
       * yet registered) or a network failure: re-arm the button — if the
       * generation really ended, it disappears with the indicator anyway. */
      cancelling = false;
    }
  }

  /* POST …/compact: the request returns as soon as the server has
   * registered the generation; the stream is then followed like a send's —
   * the `compacted` terminal refetches the detail, `error`/`cancelled` land
   * in the same notices (nothing was written). 409 already_generating means
   * another device beat us to the slot: attach to whatever is running. */
  /* The overflow notice's Compact: the same second step the meter's menu
   * gives a lower rung, as a native confirm — this notice is exactly
   * where a lower rung is likeliest, so it must not skip the question. */
  async function compactFromNotice() {
    const question = compactConfirmText(compactPlan);
    if (question !== null && !confirm(`${question} Compact anyway?`)) return;
    await compact();
  }

  async function compact() {
    if (generating || compactBlocked !== null) return;
    sendError = null;
    cancelNotice = null;
    overflowNotice = null;
    compactNotice = null;
    generatingSince = serverNow();
    generatingKind = "compaction";
    generating = true;
    try {
      try {
        await api.conversations.compact(id);
      } catch (cause) {
        if (cause instanceof ApiError && cause.status === 409) {
          const detail = cause.detail as { error?: string } | null;
          if (typeof detail === "object" && detail !== null && detail.error === "already_generating") {
            await anchorToInFlight();
            await watchLive(null, generatingKind === "compaction" ? true : toggles.stream);
            return;
          }
          const reason = unavailableReasonFromSendError(cause);
          if (reason !== null) availability = { available: false, reason };
          sendError = "Compaction failed — the model is unavailable.";
          return;
        }
        if (isContextOverflow(cause)) {
          /* No rung of the ladder leaves room for a summary — under
           * a window an admin lowered, or a single exchange larger than the
           * room. A plain notice: Compact IS the action here, so offering it
           * again would be a loop. */
          sendError =
            `Compaction failed — even summarizing everything would need about ` +
            `${formatTokenCount(cause.detail.estimate)} tokens of prompt, but the model has room for ` +
            `${formatTokenCount(cause.detail.room)}.`;
          return;
        }
        if (cause instanceof ApiError && cause.status === 422) {
          /* The cutoff rule found nothing (a race with another device's
           * compaction, or a mirror that disagreed): quiet, and resync. */
          compactNotice = NOTHING_TO_COMPACT_NOTICE;
          await resyncMessages();
          return;
        }
        sendError =
          cause instanceof ApiError
            ? `Compaction failed (HTTP ${cause.status}).`
            : "Compaction failed: network error.";
        return;
      }
      await watchLive(null);
    } finally {
      generating = false;
      cancelling = false;
    }
  }

  /* Another device's generation holds the slot: take its kind and its start
   * from the detail so the indicator and timer describe IT. */
  async function anchorToInFlight(): Promise<void> {
    try {
      const detail = await api.conversations.get(id);
      applyDetail(detail);
      if (detail.generating_since !== undefined) {
        const anchor = parseTimestamp(detail.generating_since).getTime();
        if (!Number.isNaN(anchor)) generatingSince = anchor;
      }
    } catch {
      /* follow it anyway; the refetch on its terminal settles the state */
    }
  }

  /* The compaction's terminal: summary, cutoff and the meter's fresh figures
   * are all in the detail — refetch it. A completed compaction is proof of
   * availability like a completed send. */
  async function finalizeCompacted(): Promise<void> {
    live = null;
    await resyncMessages();
    if (composerDisabled) availability = { available: true, reason: null };
    onupdated();
  }

  /* Drive one stream (fresh send or reattach) into the live view until it
   * terminates. done/error/cancelled settle all state; "closed" means the
   * transport dropped before any — the caller decides how to resume.
   * renderContent=false is the Streaming-toggle-OFF two-chunk presentation
   *: reasoning is buffered and shown whole at the first content frame,
   * content frames are withheld until done. */
  async function consume(
    gen: AsyncGenerator<StreamEvent, void, void>,
    sentContent: string | null,
    renderContent = true,
  ): Promise<Outcome> {
    activeGen = gen;
    sawStreamEvent = false;
    try {
      for await (const event of gen) {
        sawStreamEvent = true;
        if (disposed) return "closed";
        if (event.type === "reasoning") {
          if (live !== null) {
            live.waiting = null;
            if (live.reasoningStarted === null) live.reasoningStarted = Date.now();
            live.reasoning += event.text;
            /* OFF buffers: the M1.5 strip streamed token by token here, which
             * made OFF feel half-streamed. The generating indicator is the
             * liveness signal until the first content frame. Only ever SET
             * here: assigning `renderContent` would reset an OFF reveal to
             * false when reasoning arrives after content. */
            live.reasoningLive = renderContent;
            if (renderContent) live.reasoningShown = true;
          }
        } else if (event.type === "notice") {
          if (live !== null) {
            if (event.code === "queued" || event.code === "model_pending") {
              live.waiting = { code: event.code, detail: event.detail };
            } else {
              live.notices = [...live.notices, event.detail];
            }
          }
        } else if (event.type === "content") {
          if (live !== null) {
            live.waiting = null;
            /* Reasoning ended: OFF now shows all of it at once, collapsed,
             * with no timer or shimmer (live=false). */
            live.reasoningLive = false;
            live.reasoningShown = true;
            if (renderContent) {
              live.content += event.text;
              const next = advanceSegments({ closed: live.closed, tail: live.tail }, live.content);
              for (let i = live.closed.length; i < next.closed.length; i++) {
                live.closed.push(next.closed[i]);
              }
              live.tail = next.tail;
            }
          }
        } else if (event.type === "done") {
          await finalizeDone(event);
          return "done";
        } else if (event.type === "compacted") {
          await finalizeCompacted();
          return "done";
        } else if (event.type === "cancelled") {
          await applyCancelled(event.draft ?? null, sentContent);
          return "cancelled";
        } else {
          await handleErrorEvent(event, sentContent);
          return "error";
        }
      }
      return "closed";
    } catch (cause) {
      /* Unmount teardown aborts the fetch; the resulting AbortError is not a
       * transport drop and must not trigger rollback or reattach handling. */
      if (disposed) return "closed";
      throw cause;
    } finally {
      activeGen = null;
      activeAbort?.abort();
      activeAbort = null;
      void gen.return(undefined);
    }
  }

  /* Follow an in-flight generation via GET .../stream, reattaching after
   * drops, until it ends. 404 = nothing generating anymore: refetch instead. */
  async function watchLive(sentContent: string | null, renderContent = true): Promise<void> {
    while (!disposed) {
      live = freshLive();
      let outcome: Outcome;
      try {
        const controller = new AbortController();
        activeAbort = controller;
        outcome = await consume(reattachStream(id, controller.signal), sentContent, renderContent);
      } catch (cause) {
        live = null;
        if (cause instanceof ApiError) {
          /* 404: it finished between requests. Anything else the server said:
           * refetching settles the true state either way. */
          await refreshAfterMiss();
          return;
        }
        await sleep(2500);
        continue;
      }
      if (outcome !== "closed") return;
      live = null;
      await sleep(1000);
    }
  }

  /* The generation ended while we were not attached (reattach 404'd): the
   * outcome — persisted message or rolled-back draft — is in the DB. */
  async function refreshAfterMiss(): Promise<void> {
    try {
      const detail = await api.conversations.get(id);
      applyDetail(detail);
      carryReasoningOpen(detail.messages);
      const rolledBack = detail.draft !== null;
      if (detail.draft !== null && draft.trim() === "") {
        draft = detail.draft;
        lastSavedDraft = detail.draft;
      }
      /* We asked for the cancel but missed its event: the write-back draft is
       * the evidence it landed. */
      if (cancelling && rolledBack) cancelNotice = cancelledNotice();
      if (rolledBack) restoreAttachments();
      else dropPendingAttachments();
      pendingUser = null;
      live = null;
      onupdated();
    } catch {
      /* leave current state; the user can reload */
    }
  }

  /* After a cancelled or error terminal the message list
   * must equal the server's, exactly as finalizeDone's refetch guarantees for
   * done — a client that loaded mid-generation holds the in-flight user
   * message as a sent row, and the rollback just deleted it server-side.
   * Hand-patching pendingUser/live alone left that row as a phantom. */
  async function resyncMessages(): Promise<void> {
    try {
      const detail = await api.conversations.get(id);
      applyDetail(detail);
    } catch {
      /* Refetch failed (network blip): stale rows can linger until a reload
       * or the next completed send. */
    }
  }

  /* The user's Cancel landed (event, buffered response, or inferred): the
   * partial vanishes, the composer refills from the rolled-back draft — same
   * shape as an error rollback, but the notice is neutral, not an error. */
  async function applyCancelled(refill: string | null, sentContent: string | null): Promise<void> {
    pendingUser = null;
    live = null;
    restoreAttachments();
    const value = refill ?? sentContent ?? "";
    if (value !== "") {
      draft = draft.trim() === "" ? value : `${value}\n${draft}`;
    }
    cancelNotice = cancelledNotice();
    await resyncMessages();
    onupdated();
  }

  function cancelledNotice(): string {
    return generatingKind === "compaction" ? COMPACTION_CANCELLED_NOTICE : CANCELLED_NOTICE;
  }

  async function finalizeDone(event: Extract<StreamEvent, { type: "done" }>): Promise<void> {
    const notices = live === null ? [] : [...live.notices];
    try {
      const detail = await api.conversations.get(id);
      applyDetail(detail);
      carryReasoningOpen(detail.messages);
      for (let i = detail.messages.length - 1; i >= 0; i--) {
        if (detail.messages[i].role === "assistant") {
          finishReasons[detail.messages[i].id] = event.finish_reason;
          if (notices.length > 0) turnNotices[detail.messages[i].id] = notices;
          break;
        }
      }
    } catch {
      /* Refetch failed right after a finished stream: keep the result visible
       * with local rows; real ids arrive on the next reload. */
      const now = new Date().toISOString();
      /* The level as the row would store it: the sent one resolved against
       * the row (a null send means the default). */
      const level = resolveLevel(reasoning, lastSendSnapshot?.reasoning_level);
      if (pendingUser !== null) {
        messages.push({
          id: `local-user-${Date.now()}`,
          role: "user",
          content: pendingUser,
          reasoning: null,
          reasoning_enabled: false,
          reasoning_level: level,
          streamed: lastSendSnapshot?.stream ?? true,
          long_response: false,
          attachments: pendingShown,
          created_at: now,
        });
      }
      const localId = `local-assistant-${Date.now()}`;
      messages.push({
        id: localId,
        role: "assistant",
        content: event.content,
        reasoning: event.reasoning,
        /* Written server-side as "a trace was received" since M3.5. */
        reasoning_enabled: event.reasoning !== null && event.reasoning !== "",
        reasoning_level: level,
        streamed: lastSendSnapshot?.stream ?? true,
        long_response: false,
        attachments: [],
        created_at: now,
      });
      finishReasons[localId] = event.finish_reason;
      if (notices.length > 0) turnNotices[localId] = notices;
      carryReasoningOpen(messages);
    }
    pendingUser = null;
    dropPendingAttachments();
    live = null;
    if (composerDisabled) availability = { available: true, reason: null };
    onupdated();
  }

  /* Error frame: the server already rolled back and persisted the draft —
   * the partial vanishes, the composer refills, the notice names the error,
   * and the message list resyncs (the rolled-back user message
   * may be sitting in it as a sent row). */
  async function handleErrorEvent(
    event: Extract<StreamEvent, { type: "error" }>,
    sentContent: string | null,
  ): Promise<void> {
    pendingUser = null;
    live = null;
    if (event.error === "attachment_unavailable") {
      /* The in-task claim lost a race to a concurrent send: dead ids, same
       * treatment as the pre-stream 404 in sendContent. */
      dropPendingAttachments();
    } else {
      restoreAttachments();
    }
    const refill = event.draft ?? sentContent ?? "";
    if (refill !== "") {
      draft = draft.trim() === "" ? refill : `${refill}\n${draft}`;
    }
    /* Same vocabulary as a send failure, named for what actually failed. */
    sendError =
      generatingKind === "compaction"
        ? describeStreamError(event).replace(/^Send failed/, "Compaction failed")
        : describeStreamError(event);
    const reason = unavailableReasonFromStreamError(event);
    if (reason !== null) {
      availability = { available: false, reason };
    } else {
      void check();
    }
    await resyncMessages();
  }

  /* A rolled-back send (cancelled, error, pre-stream failure) returns its
   * attachments along with the text: the server unlinked them (message_id
   * back to NULL) but kept the files, so the same ids are valid to re-send
   * until the 24h janitor runs. Uploads with metadata go back into the
   * composer; ids-only stubs (a new chat's first send) become
   * `carriedStubs`, shown beside the composer and sent with the next
   * message. The one exception — a refusal naming a dead id — drops instead
   * (see sendContent / handleErrorEvent). */
  function restoreAttachments(): void {
    const back = pendingShown.filter((item) => !attachments.some((kept) => kept.id === item.id));
    if (back.length > 0) attachments = [...back, ...attachments];
    const stubs = pendingStubs.filter((stubId) => !carriedStubs.includes(stubId));
    if (stubs.length > 0) carriedStubs = [...stubs, ...carriedStubs];
    pendingShown = [];
    pendingStubs = [];
  }

  /* The send landed: the attachments now belong to a persisted message. */
  function dropPendingAttachments(): void {
    pendingShown = [];
    pendingStubs = [];
  }

  function dismissLiveNotice(index: number): void {
    if (live !== null) live.notices = live.notices.filter((_, i) => i !== index);
  }

  function dismissTurnNotice(messageId: string, index: number): void {
    turnNotices[messageId] = (turnNotices[messageId] ?? []).filter((_, i) => i !== index);
  }

  function messageMeta(message: Message): string {
    const parts = [localTimeLabel(message.created_at)];
    /* A PDF's pages count with their document, not beside it (M8.6). */
    const count = message.attachments.filter((a) => a.source_id === null).length;
    if (count > 0) parts.push(count === 1 ? "1 attachment" : `${count} attachments`);
    if (message.role === "assistant") {
      parts.push(message.streamed ? "streamed" : "non-streaming");
      /* The level for switch/dial rows, nothing for a `none` row, the
       * M1 boolean for a pre-M3.5 row (reasoningControl.ts). */
      const level = reasoningMetaLabel(message, reasoning);
      if (level !== null) parts.push(level);
      if (message.long_response) parts.push("longer responses allowed");
    }
    return parts.join(" · ");
  }

  /* Date separators: above the first message, and above each message
   * that begins a new LOCAL day relative to the one before it. */
  function startsNewDay(index: number): boolean {
    if (index === 0) return true;
    return !isSameLocalDay(messages[index - 1].created_at, messages[index].created_at);
  }

  /* Tap-to-reveal: hover shows a message's meta via `title`, which
   * touch cannot reach, so a TAP on a bubble toggles the same line beneath
   * it. Gated on the pointer type of the last pointerdown: a mouse click
   * keeps its meaning (selecting, following a link) and never toggles. A
   * tap that lands on a control, or that ends with text selected, is left
   * alone as well. Delegated from the column — one handler, the bubbles
   * carry data-message-id. */
  function onPointerDown(event: PointerEvent): void {
    lastPointerTouch = event.pointerType === "touch" || event.pointerType === "pen";
  }

  function onTranscriptClick(event: MouseEvent): void {
    if (!lastPointerTouch) return;
    const target = event.target as Element | null;
    if (target === null) return;
    if (target.closest("a, button, input, select, textarea, summary") !== null) return;
    const bubble = target.closest<HTMLElement>("[data-message-id]");
    if (bubble === null) return;
    if ((window.getSelection?.()?.toString() ?? "") !== "") return;
    const id = bubble.dataset.messageId ?? null;
    revealedId = revealedId === id ? null : id;
  }

  /* Whole-message copy: the RAW markdown as stored, not the rendered
   * text — pasting it elsewhere keeps the formatting. */
  async function copyMessage(message: Message): Promise<void> {
    const outcome = await copyText(message.content);
    if (disposed) return;
    copyStatus = { id: message.id, outcome };
    if (copyTimer !== null) clearTimeout(copyTimer);
    copyTimer = setTimeout(() => {
      copyStatus = null;
      copyTimer = null;
    }, COPIED_MS);
  }

  function copyLabel(id: string): string {
    return copyStatus !== null && copyStatus.id === id
      ? COPY_LABEL[copyStatus.outcome]
      : COPY_LABEL.idle;
  }

  /* Pinned-bottom follow, the M8.1 model. "Pinned" changes only on the
   * READER's gestures: an upward wheel or touch move detaches at once
   * (whatever the distance — on a phone a small gesture used to lose to
   * the next chunk, which pulled the view back within the 48 px band), and
   * a scroll that lands within PIN_PX of the bottom re-attaches — but only
   * when the content's height did not change in the same event, so a
   * clamp caused by content shrinking (the live reply's node leaving at
   * landing, thousands of px tall) never reads as the reader arriving at
   * the bottom. Following itself happens on visible growth (the resize
   * observer below), never on hidden state. */
  const PIN_PX = 48;
  let lastScrollTop = 0;
  let lastScrollHeight = 0;
  let lastClientHeight = 0;
  let touchY: number | null = null;

  function noteScroll(el: HTMLElement) {
    lastScrollTop = el.scrollTop;
    lastScrollHeight = el.scrollHeight;
    lastClientHeight = el.clientHeight;
  }

  function gap(el: HTMLElement): number {
    return el.scrollHeight - el.scrollTop - el.clientHeight;
  }

  /* Nothing to scroll away from: a transcript that does not overflow is
   * "at the bottom" whatever gestures it received (a gesture on it can
   * never produce the scroll event that would re-attach). */
  function canScroll(el: HTMLElement): boolean {
    return el.scrollHeight - el.clientHeight > PIN_PX;
  }

  function onScroll() {
    const el = scroller;
    if (!el) return;
    /* Only a position change with the geometry otherwise unchanged is the
     * reader's: a content shrink (the live reply's node leaving at landing)
     * or a viewport change (a notice dismissed, the composer autosizing, a
     * phone keyboard closing) clamps scrollTop without any gesture, so
     * those events decide nothing. Growth of the content is fine — it never
     * moves scrollTop. An upward move that still ends at the bottom
     * (overscroll settling back) is not a detach either. */
    if (el.scrollHeight >= lastScrollHeight && el.clientHeight === lastClientHeight) {
      if (el.scrollTop < lastScrollTop - 1 && gap(el) > 1) {
        atBottom = false;
      } else if (gap(el) < PIN_PX) {
        atBottom = true;
      }
    }
    noteScroll(el);
  }

  function onWheel(event: WheelEvent) {
    if (event.ctrlKey) return; // pinch/ctrl-wheel is zoom, not scrolling
    const el = scroller;
    if (event.deltaY < 0 && el && canScroll(el)) atBottom = false;
  }

  function onTouchStart(event: TouchEvent) {
    touchY = event.touches.length === 1 ? (event.touches[0]?.clientY ?? null) : null;
  }

  function onTouchMove(event: TouchEvent) {
    if (event.touches.length !== 1) {
      touchY = null; // a second finger is a pinch, not a scroll
      return;
    }
    const y = event.touches[0]?.clientY;
    const el = scroller;
    if (touchY !== null && y !== undefined && y > touchY + 4 && el && canScroll(el)) {
      atBottom = false;
    }
    if (y !== undefined) touchY = y;
  }

  function onTouchEnd() {
    touchY = null;
  }

  /* On every resize of the column, whether or not we follow: a short
   * transcript re-attaches, and the geometry baseline is refreshed so a
   * shrink that needed no clamp (hence fired no scroll event) does not
   * make the reader's next scroll event read as one. */
  function onColumnResize() {
    const el = scroller;
    if (!el) return;
    if (!canScroll(el)) atBottom = true;
    follow();
    noteScroll(el);
  }

  function follow() {
    const el = scroller;
    if (!el || !atBottom) return;
    el.scrollTop = el.scrollHeight;
    noteScroll(el);
  }

  function jumpToLatest() {
    const el = scroller;
    if (!el) return;
    atBottom = true;
    el.scrollTop = el.scrollHeight;
    noteScroll(el);
  }

  /* Turn navigation: smooth-scroll between USER-message boundaries —
   * each user message starts a turn. The optimistic pending bubble counts
   * (same class), so mid-generation navigation works too. */
  function jumpTurn(direction: -1 | 1): void {
    const el = scroller;
    if (!el) return;
    const origin = el.getBoundingClientRect().top;
    const tops = Array.from(el.querySelectorAll<HTMLElement>(".user-msg")).map(
      (node) => node.getBoundingClientRect().top - origin + el.scrollTop,
    );
    const margin = 12; // breathing room above the boundary; also the "already here" tolerance
    let target: number | undefined;
    if (direction === -1) {
      target = tops.reverse().find((top) => top < el.scrollTop + margin - 1);
      atBottom = false; // a deliberate leave: a chunk landing mid-animation must not yank back
      el.scrollTo({ top: Math.max(0, (target ?? 0) - margin), behavior: "smooth" });
    } else {
      target = tops.find((top) => top > el.scrollTop + margin + 1);
      if (target === undefined) {
        jumpToLatest();
      } else {
        atBottom = false;
        el.scrollTo({ top: target - margin, behavior: "smooth" });
      }
    }
  }

  /* Alt+↑/↓ mirror the ▲/▼ buttons while the chat pane has focus — never
   * inside the composer textarea (or any editable), whose own key handling
   * must stay untouched. */
  function onNavKey(event: KeyboardEvent): void {
    if (!event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
    const target = event.target as Element | null;
    if (target !== null && target.closest("textarea, input, select, [contenteditable]") !== null) {
      return;
    }
    event.preventDefault();
    jumpTurn(event.key === "ArrowUp" ? -1 : 1);
  }

  /* mm:ss elapsed on the generating indicator, ticking once a second.
   * serverNow() so the tick side shares the anchor's clock. */
  $effect(() => {
    if (!generating) return;
    nowTick = serverNow();
    const timer = setInterval(() => (nowTick = serverNow()), 1000);
    return () => clearInterval(timer);
  });

  const elapsedLabel = $derived.by(() => {
    if (!generating || generatingSince === null) return null;
    const total = Math.max(0, Math.floor((nowTick - generatingSince) / 1000));
    return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
  });

  /* The open-code-fence tail streams through StreamCode (append-only DOM —
   * horizontal scroll survives); any other tail renders through Markdown's
   * live mode, which patches the sanitized HTML into the existing DOM
   * (morph.ts) instead of swapping it, so a <pre> or table nested in a list
   * item or blockquote keeps its node — and with it the user's horizontal
   * scroll and an in-progress drag/wheel/touch gesture — across chunks.
   * The M1.5 scrollLeft save/restore that stood here only put the position
   * back on a replacement node, which killed the gesture. */
  const tailFence = $derived(live === null ? null : openFenceTail(live.tail));

  /* Follow visible growth of the message column while pinned: a resize
   * observer fires after layout, so a chunk that adds a line, a landed
   * reply, a notice, all scroll the bottom into view — and hidden growth
   * (reasoning buffered while Streaming is off) does nothing, since nothing
   * on screen resized. Without ResizeObserver (jsdom) there is no follow. */
  $effect(() => {
    const column = messagesColumn;
    if (!column || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => onColumnResize());
    observer.observe(column);
    return () => observer.disconnect();
  });
</script>

{#snippet turnNotice(text: string, dismiss: () => void)}
  <!-- A per-turn advisory (the model could not be sent this turn's images,
       for instance): quiet, above the reply it applies to. -->
  <div class="turn-notice" role="status">
    <span>{text}</span>
    <button class="dismiss" aria-label="Dismiss notice" onclick={dismiss}>×</button>
  </div>
{/snippet}

<div class="chat">
  {#if loadError}
    <p class="hint error">{loadError}</p>
  {:else if !loaded}
    <p class="hint">Loading…</p>
  {:else}
    {#if systemPrompt !== null}
      <!-- M4: the pinned prompt opens in a dialog from here, above the
           transcript's scroll container — the M3 strip expanded in place
           and scrolled the reader to the top. -->
      <div class="column chat-head">
        <button
          type="button"
          class="sys-prompt"
          title="View the system prompt"
          onclick={() => (promptOpen = true)}
        >
          {systemPromptLabel(systemPromptName)}
        </button>
      </div>
    {/if}
    <div class="scroll-wrap">
      <!-- svelte-ignore a11y_no_static_element_interactions -->
      <div
        class="scroll"
        bind:this={scroller}
        onscroll={onScroll}
        onwheel={onWheel}
        ontouchstart={onTouchStart}
        ontouchmove={onTouchMove}
        ontouchend={onTouchEnd}
        ontouchcancel={onTouchEnd}
      >
        <!-- The click/pointerdown pair is the touch-only tap-to-reveal
             (onTranscriptClick); it adds nothing a keyboard user lacks — the
             same meta is the bubbles' title, and every control inside keeps
             its own semantics. -->
        <!-- svelte-ignore a11y_no_static_element_interactions, a11y_click_events_have_key_events -->
        <div
          class="column messages"
          bind:this={messagesColumn}
          onpointerdown={onPointerDown}
          onclick={onTranscriptClick}
        >
          {#each messages as message, index (message.id)}
            {#if startsNewDay(index)}
              <div class="day-sep" role="separator">
                <span>{separatorLabel(message.created_at)}</span>
              </div>
            {/if}
            {#if message.role === "user"}
              <div class="user-msg" data-message-id={message.id} title={messageMeta(message)}>
                {#if message.attachments.length > 0}
                  <AttachmentList attachments={message.attachments} />
                {/if}
                {#if message.content !== ""}
                  <div class="user-text">{message.content}</div>
                {/if}
                {#if revealedId === message.id}
                  <div class="stamp">{messageMeta(message)}</div>
                {/if}
              </div>
              {#if undoTarget !== null && undoTarget.replyId === null && undoTarget.userId === message.id}
                <!-- Beside the bubble, not in it: the bubble is the message. -->
                <div class="msg-tools user-tools">
                  <button type="button" class="tool undo" onclick={() => void undoLast()}>Undo</button>
                </div>
              {/if}
            {:else}
              <div class="assistant-msg" data-message-id={message.id} title={messageMeta(message)}>
                {#each turnNotices[message.id] ?? [] as text, index (index)}
                  {@render turnNotice(text, () => dismissTurnNotice(message.id, index))}
                {/each}
                {#if message.reasoning != null && message.reasoning !== ""}
                  <Reasoning
                    text={message.reasoning}
                    open={reasoningOpen[message.id] ?? false}
                    ontoggle={(next) => (reasoningOpen[message.id] = next)}
                  />
                {/if}
                <Markdown source={message.content} />
                {#if finishReasons[message.id] === "length"}
                  <!-- One cap since M5.2, reserved whole by the gate, so the cut really
                       was at the model's configured maximum — nothing to suggest. -->
                  <div class="truncated">Cut off at the maximum response length — ask to continue.</div>
                {/if}
                {#if message.content !== "" || revealedId === message.id || undoTarget?.replyId === message.id}
                  <div class="msg-tools">
                    {#if message.content !== ""}
                      <button
                        type="button"
                        class="tool"
                        class:done={copyStatus !== null && copyStatus.id === message.id}
                        aria-label="Copy message"
                        onclick={() => void copyMessage(message)}
                      >
                        {copyLabel(message.id)}
                      </button>
                    {/if}
                    {#if undoTarget?.replyId === message.id}
                      <button type="button" class="tool undo" onclick={() => void undoLast()}>
                        Undo
                      </button>
                    {/if}
                    {#if revealedId === message.id}
                      <span class="stamp">{messageMeta(message)}</span>
                    {/if}
                  </div>
                {/if}
              </div>
            {/if}
            {#if summary !== null && message.id === summary.upto_message_id}
              <!-- M4: the compaction seam — everything above goes upstream as
                   the summary block, everything below verbatim. -->
              <div class="seam" role="separator" aria-label="Compacted here">
                <span class="seam-label">✂ compacted here</span>
                <button type="button" class="view-summary" onclick={() => (summaryOpen = true)}>
                  ▸ view summary
                </button>
              </div>
            {/if}
          {/each}
          {#if pendingUser !== null}
            <div class="user-msg">
              {#if pendingShown.length > 0}
                <AttachmentList attachments={pendingShown} />
              {/if}
              {#if pendingStubs.length > 0}
                <!-- Ids only (a new chat's first send): kind and name arrive
                     with the refetch on done. -->
                <div class="stubs">
                  {#each pendingStubs as stubId (stubId)}
                    <span class="stub">
                      <button type="button" class="open" onclick={() => (stubViewing = stubId)}>
                        <Icon name="paperclip" /> Attachment
                      </button>
                    </span>
                  {/each}
                </div>
              {/if}
              {#if pendingUser !== ""}
                <div class="user-text">{pendingUser}</div>
              {/if}
            </div>
          {/if}
          {#if live !== null && (live.waiting !== null || live.notices.length > 0 || (live.reasoningShown && live.reasoning !== "") || live.content !== "")}
            <div class="assistant-msg">
              {#if live.waiting !== null}
                <div class="turn-notice waiting" role="status"><span>{live.waiting.detail}</span></div>
              {/if}
              {#each live.notices as text, index (index)}
                {@render turnNotice(text, () => dismissLiveNotice(index))}
              {/each}
              {#if live.reasoningShown && live.reasoning !== ""}
                <Reasoning
                  text={live.reasoning}
                  live={live.reasoningLive}
                  startedAt={live.reasoningStarted}
                  open={liveReasoningOpen}
                  ontoggle={(next) => (liveReasoningOpen = next)}
                />
              {/if}
              {#if live.closed.length > 0 || live.tail.trim() !== ""}
                <div class="stream-blocks">
                  {#each live.closed as block, index (index)}
                    {#if block.trim() !== ""}
                      <div class="stream-block"><Markdown source={block} /></div>
                    {/if}
                  {/each}
                  {#if live.tail.trim() !== ""}
                    {#if tailFence !== null}
                      <!-- Open fence: append-only <code> node; horizontal
                           scroll survives every chunk. -->
                      <div class="stream-block">
                        <StreamCode code={tailFence.code} lang={tailFence.lang} />
                      </div>
                    {:else}
                      <!-- Non-fence tail (paragraph, list, table…): patched
                           in place, so nested scrollables keep their node. -->
                      <div class="stream-block">
                        <Markdown source={live.tail} live />
                      </div>
                    {/if}
                  {/if}
                </div>
              {/if}
            </div>
          {/if}
          {#if generating}
            <!-- M4: a compaction takes the same slot and shows on the same
                 indicator and timer, named so nobody waits for a reply. -->
            <div
              class="generating"
              role="status"
              aria-label={generatingKind === "compaction"
                ? "Compacting older messages"
                : queuedAtGate
                  ? "Waiting to send"
                  : "Generating response"}
            >
              <span class="spinner"></span>
              {#if generatingKind === "compaction"}
                <span class="compacting">Compacting…</span>
              {:else if queuedAtGate}
                <span class="compacting">Waiting to send…</span>
              {/if}
              {#if elapsedLabel !== null}
                <span class="elapsed">{elapsedLabel}</span>
              {/if}
            </div>
          {/if}
        </div>
      </div>
      {#if !atBottom}
        <!-- Scroll-away-only turn-navigation cluster: the M1 jump pill
             grown into prev/next user-message boundaries + jump to latest.
             Alt+↑/↓ mirror the arrows. -->
        <div class="turn-nav">
          <button
            class="turn"
            aria-label="Previous user message"
            title="Previous user message (Alt+↑)"
            onclick={() => jumpTurn(-1)}
          >
            ▲
          </button>
          <button
            class="turn"
            aria-label="Next user message"
            title="Next user message (Alt+↓)"
            onclick={() => jumpTurn(1)}
          >
            ▼
          </button>
          <button class="turn" aria-label="Jump to latest" title="Jump to latest" onclick={jumpToLatest}>
            ⤓
          </button>
        </div>
      {/if}
    </div>
    <div class="column bottom">
      {#if sendError}
        <div class="notice" role="alert">
          <span>{sendError}</span>
          <button class="dismiss" aria-label="Dismiss" onclick={() => (sendError = null)}>
            ×
          </button>
        </div>
      {/if}
      {#if cancelNotice}
        <!-- A cancel is a user action, not a failure — quiet styling. -->
        <div class="notice quiet" role="status">
          <span>{cancelNotice}</span>
          <button class="dismiss" aria-label="Dismiss" onclick={() => (cancelNotice = null)}>
            ×
          </button>
        </div>
      {/if}
      {#if staleNotice}
        <!-- M3.5: the stored level no longer exists on the row; the composer
             shows the default. Once per open, until dismissed. -->
        <div class="notice quiet stale" role="status">
          <span>{staleNotice}</span>
          <button class="dismiss" aria-label="Dismiss" onclick={() => (staleNotice = null)}>
            ×
          </button>
        </div>
      {/if}
      {#if overflowNotice}
        <!-- M4: the fit check refused the send; Compact is the remedy, so it
             sits on the notice (disabled with the meter's reason). -->
        <div class="notice overflow" role="alert">
          <span>{overflowNotice}</span>
          <button
            class="act"
            disabled={compactBlocked !== null}
            title={compactBlocked ?? "Compact older messages"}
            onclick={() => void compactFromNotice()}
          >
            Compact
          </button>
          <button class="dismiss" aria-label="Dismiss" onclick={() => (overflowNotice = null)}>
            ×
          </button>
        </div>
      {:else if imagesOverBudget && context !== null && !generating}
        <!-- M8.10: over the send budget on arrival — the same notice, the
             same remedy, standing until Compact (or a new chat) clears it. -->
        <div class="notice overflow" role="alert">
          <span>
            {describeImagesOverBudget({
              error: "images_over_budget",
              image_bytes: context.image_bytes,
              max_image_bytes: context.max_image_bytes,
            })} Compact, or start a new chat.
          </span>
          <button
            class="act"
            disabled={compactBlocked !== null}
            title={compactBlocked ?? "Compact older messages"}
            onclick={() => void compactFromNotice()}
          >
            Compact
          </button>
        </div>
      {/if}
      {#if compactNotice}
        <div class="notice quiet compact" role="status">
          <span>{compactNotice}</span>
          <button class="dismiss" aria-label="Dismiss" onclick={() => (compactNotice = null)}>
            ×
          </button>
        </div>
      {/if}
      {#if composerDisabled}
        <!-- M4: the two actionable reasons read differently (a model that
             is not listed is the one case the user may have to start),
             Retry gives feedback while the probe runs, and is HIDDEN for a
             disabled model — a re-probe provably cannot help there. -->
        <div class="banner" role="status">
          <span>
            {#if availability?.reason === "model_disabled"}
              <strong>{model}</strong> was disabled by an admin.
            {:else if availability?.reason === "model_not_listed"}
              <strong>{model}</strong> is currently unavailable: it is not listed on its endpoint —
              it may need to be started.
            {:else}
              <strong>{model}</strong> is currently unavailable: its endpoint is unreachable.
            {/if}
          </span>
          {#if availability?.reason !== "model_disabled"}
            <button class="retry" disabled={checking} onclick={() => void check()}>
              {checking ? "Checking…" : "Retry"}
            </button>
          {/if}
        </div>
      {/if}
      {#if carriedStubs.length > 0}
        <!-- Handed back by a rollback with no metadata (a new chat's first
             send): still unlinked server-side, sent with the next message. -->
        <div class="stubs carried" role="group" aria-label="Attachments from your last send">
          {#each carriedStubs as stubId (stubId)}
            <span class="stub">
              <button type="button" class="open" onclick={() => (stubViewing = stubId)}>
                <Icon name="paperclip" /> Attachment
              </button>
              <button
                type="button"
                class="x"
                aria-label="Remove attachment"
                disabled={generating}
                onclick={() => (carriedStubs = carriedStubs.filter((kept) => kept !== stubId))}
                >×</button
              >
            </span>
          {/each}
          <span class="stub-note">go with your next message</span>
        </div>
      {/if}
      {#if context !== null && hasReply}
        <!-- M4: from the first reply on (before it nothing is counted and
             nothing can be compacted); gone again with the model row. -->
        <ContextMeter
          {context}
          draftChars={draft.length}
          {attachmentTokens}
          disabledReason={compactBlocked}
          plan={compactPlan}
          onCompact={() => void compact()}
        />
      {/if}
      <Composer
        bind:value={draft}
        bind:toggles
        bind:attachments
        {reasoning}
        bind:reasoningLevel
        {uploadTarget}
        {vision}
        reservedSlots={carriedStubs.length}
        disabled={composerDisabled}
        busy={generating}
        {cancelling}
        placeholder={generating
          ? generatingKind === "compaction"
            ? "Compacting…"
            : queuedAtGate
              ? "Waiting to send…"
              : "Generating…"
          : "Message"}
        onsend={send}
        oncancel={cancel}
      />
    </div>
    {#if summaryOpen && summary !== null}
      <SummaryDialog {summary} onclose={() => (summaryOpen = false)} />
    {/if}
    {#if promptOpen && systemPrompt !== null}
      <SystemPromptViewer
        name={systemPromptName}
        body={systemPrompt}
        onclose={() => (promptOpen = false)}
      />
    {/if}
    {#if stubViewing !== null}
      <TextAttachmentViewer id={stubViewing} onclose={() => (stubViewing = null)} />
    {/if}
  {/if}
</div>

<style>
  .chat {
    flex: 1;
    display: flex;
    flex-direction: column;
    min-height: 0;
  }

  .scroll-wrap {
    flex: 1;
    position: relative;
    display: flex;
    flex-direction: column;
    min-height: 0;
  }

  .scroll {
    flex: 1;
    overflow-y: auto;
  }

  .column {
    max-width: 45rem;
    width: 100%;
    margin: 0 auto;
    padding: 0 1rem;
    box-sizing: border-box;
  }

  .messages {
    display: flex;
    flex-direction: column;
    gap: 1rem;
    padding-top: 1rem;
    padding-bottom: 1rem;
  }

  /* The header row above the transcript, holding the system-prompt
   * button; it does not scroll with the messages. */
  .chat-head {
    display: flex;
    padding-top: 0.6rem;
  }

  .sys-prompt {
    display: inline-block;
    max-width: 100%;
    min-width: 0;
    background: var(--accent-tint);
    color: var(--accent-text);
    border: 1px solid transparent;
    border-radius: 999px;
    padding: 0.15rem 0.65rem;
    font: inherit;
    font-size: 0.8rem;
    cursor: pointer;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .sys-prompt:hover {
    border-color: var(--accent);
  }

  /* A column so attachments stack above the text; pre-wrap lives on the
   * text child only, so template whitespace between the two cannot render. */
  .user-msg {
    align-self: flex-end;
    display: flex;
    flex-direction: column;
    gap: 0.45rem;
    max-width: 85%;
    background: var(--accent-tint);
    border-radius: 14px 14px 4px 14px;
    padding: 0.55rem 0.85rem;
    overflow-wrap: break-word;
  }

  .user-text {
    white-space: pre-wrap;
  }

  .stubs {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
  }

  .stub {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    padding: 0.25rem 0.6rem;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--bg-elev);
    color: var(--fg-dim);
    font-size: 0.8rem;
  }

  .stubs.carried {
    align-items: center;
    margin-bottom: 0.6rem;
  }

  /* The stub's label is the viewer's opener. */
  .stub .open {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    background: none;
    border: 0;
    color: inherit;
    font: inherit;
    padding: 0;
    cursor: pointer;
  }

  .stub .open:hover {
    color: var(--fg);
  }

  .stub .x {
    background: none;
    border: 0;
    color: inherit;
    font: inherit;
    font-size: 0.95rem;
    line-height: 1;
    padding: 0 0 0 0.15rem;
    cursor: pointer;
  }

  .stub-note {
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .assistant-msg {
    align-self: stretch;
    min-width: 0;
  }

  .day-sep {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    color: var(--fg-dim);
    font-size: 0.75rem;
    user-select: none;
  }

  .day-sep::before,
  .day-sep::after {
    content: "";
    flex: 1;
    border-top: 1px solid var(--border);
  }

  .stamp {
    font-size: 0.75rem;
    color: var(--fg-dim);
  }

  .user-msg .stamp {
    align-self: flex-end;
  }

  .user-tools {
    justify-content: flex-end;
  }

  .msg-tools {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.6rem;
    margin-top: 0.4rem;
  }

  .tool {
    background: none;
    color: var(--fg-dim);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 0.15rem 0.5rem;
    font: inherit;
    font-size: 0.75rem;
    line-height: 1.3;
    cursor: pointer;
  }

  .tool:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .tool.done {
    color: var(--accent-text);
    border-color: var(--accent);
  }

  /* Hover devices: the copy button appears with the message; touch has no
   * hover, so it stays visible there. */
  @media (hover: hover) {
    .tool {
      opacity: 0;
      transition: opacity 0.15s ease;
    }

    .assistant-msg:hover .tool,
    .tool:focus-visible,
    .tool.done {
      opacity: 1;
    }
  }

  /* Approximates paragraph rhythm between independently rendered blocks;
   * the final re-render on done restores exact spacing. */
  .stream-blocks {
    display: flex;
    flex-direction: column;
    gap: 0.9rem;
  }

  .truncated {
    margin-top: 0.35rem;
    font-size: 0.8rem;
    font-style: italic;
    color: var(--fg-dim);
  }

  .generating {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    padding: 0.25rem 0;
  }

  .elapsed {
    font-size: 0.8rem;
    color: var(--fg-dim);
    font-variant-numeric: tabular-nums;
  }

  .spinner {
    display: inline-block;
    width: 1.1rem;
    height: 1.1rem;
    border: 2px solid var(--border);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: spin 0.8s linear infinite;
  }

  @keyframes spin {
    to {
      transform: rotate(360deg);
    }
  }

  .turn-nav {
    position: absolute;
    bottom: 0.75rem;
    right: 0.75rem;
    display: flex;
    flex-direction: column;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--bg-elev);
    box-shadow: 0 2px 8px rgb(0 0 0 / 18%);
    overflow: hidden;
  }

  .turn {
    background: none;
    color: var(--fg);
    border: 0;
    padding: 0.4rem 0.55rem;
    font: inherit;
    font-size: 0.8rem;
    line-height: 1;
    cursor: pointer;
  }

  .turn + .turn {
    border-top: 1px solid var(--border);
  }

  .turn:hover {
    background: var(--bg-hover);
  }

  .bottom {
    padding-bottom: 1rem;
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

  .notice.quiet {
    background: var(--bg-elev);
    color: var(--fg-dim);
    border-color: var(--border);
  }

  .turn-notice {
    display: flex;
    align-items: baseline;
    gap: 0.5rem;
    background: var(--bg-elev);
    color: var(--fg-dim);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.35rem 0.6rem;
    margin-bottom: 0.6rem;
    font-size: 0.85rem;
  }

  .turn-notice span {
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

  .banner {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.5rem 0.75rem;
    margin-bottom: 0.6rem;
    font-size: 0.9rem;
  }

  .banner span {
    flex: 1;
    overflow-wrap: anywhere;
  }

  .retry {
    background: var(--accent-tint);
    color: var(--accent-text);
    border: 1px solid var(--accent);
    border-radius: 8px;
    padding: 0.3rem 0.8rem;
    font: inherit;
    font-size: 0.85rem;
    font-weight: 600;
    cursor: pointer;
  }

  .retry:disabled {
    cursor: default;
    opacity: 0.6;
  }

  /* The overflow notice's action, in the notice's own colours. */
  .notice .act {
    background: none;
    color: inherit;
    border: 1px solid currentcolor;
    border-radius: 6px;
    padding: 0.15rem 0.6rem;
    font: inherit;
    font-size: 0.85rem;
    font-weight: 600;
    cursor: pointer;
  }

  .notice .act:disabled {
    cursor: default;
    opacity: 0.6;
  }

  .compacting {
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  /* The compaction seam: ruled like the day separators, dashed to read
   * as a cut, with the summary viewer's opener inline. */
  .seam {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    color: var(--fg-dim);
    font-size: 0.75rem;
    user-select: none;
  }

  .seam::before,
  .seam::after {
    content: "";
    flex: 1;
    border-top: 1px dashed var(--border);
  }

  .view-summary {
    background: none;
    border: 0;
    color: var(--accent-text);
    font: inherit;
    font-size: 0.75rem;
    padding: 0;
    cursor: pointer;
  }

  .view-summary:hover {
    text-decoration: underline;
  }

  .hint {
    margin: 2rem auto;
    color: var(--fg-dim);
    text-align: center;
  }

  .error {
    color: var(--danger);
  }

  /* Phones: tighter gutters, wider bubbles, the nav cluster off the thumb. */
  @media (max-width: 760px) {
    .column {
      padding: 0 0.75rem;
    }

    .messages {
      gap: 0.85rem;
    }

    .user-msg {
      max-width: 92%;
    }

    .turn-nav {
      bottom: 0.5rem;
      right: 0.5rem;
    }
  }
</style>
