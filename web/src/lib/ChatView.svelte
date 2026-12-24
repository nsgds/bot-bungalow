<script lang="ts">
  import { onDestroy, onMount, tick, untrack } from "svelte";
  import {
    api,
    ApiError,
    BACKGROUND,
    isAlreadySent,
    isContextOverflow,
    isImagesOverBudget,
    isOwnAnswer,
    draftChangedTo,
    isProjectModeOff,
    isSendCancelled,
    noteProjectModeOff,
    reattachStream,
    saveDraft,
    sendMessage,
    type AnsweringRequest,
    type AutoFor,
    type AutomaticBusy,
    type AutomaticWait,
    type Availability,
    type ContextInfo,
    type Conversation,
    type ComposerPrefs,
    type ConversationDetail,
    type CompactPlan,
    type ConversationSummary,
    type DroppedAttachment,
    type ForkedFrom,
    type FeedEvent,
    type MailParty,
    type MailPiece,
    type Message,
    type Notice,
    type ProposalRef,
    type ReasoningConfig,
    type RevertReport,
    type SendCancelled,
    type SendResult,
    type StreamEvent,
    type ToolChange,
    type ToolDefinition,
    type UndoMail,
    type RegenerateTarget,
    type UploadResult,
    type WaitCause,
    automaticBusyOf,
  } from "./api";
  import { frameId } from "./sse";
  import AnsweredLine from "./AnsweredLine.svelte";
  import {
    AUTO_FINISHED_BEFORE_STOP,
    autoBubbleLabel,
    autoMeta,
    automaticFailedText,
    automaticStoppedText,
    automaticStopQuestion,
    autoWaitLine,
    busyRefusal,
    holdHint,
    type AutoParties,
  } from "./automatic";
  import AttachmentList from "./AttachmentList.svelte";
  import { advanceSegments, openFenceTail } from "./blocks";
  import ChangedFiles from "./ChangedFiles.svelte";
  import Composer from "./Composer.svelte";
  import ContextMeter from "./ContextMeter.svelte";
  import { compactConfirmText, compactDisabledReason } from "./contextMeter";
  import { baseName, MAX_ATTACHMENTS, PICTURE_TOKENS_FLOOR, type ProjectAttach } from "./attachments";
  import MailBlock from "./MailBlock.svelte";
  import { answerable, answersArrived, nameText, partyName, possessive, sentLabel } from "./mail";
  import {
    answerLaterNotice,
    answerStripText,
    askedFor,
    closingSentences,
    hasUndoMail,
    MAIL_UNAVAILABLE_NOTICE,
    mailDoesNotFit,
    mailNoun,
    RELAYED_CONTEXT_HINT,
    RELAYED_SHORT_HINT,
    RELAYED_SOON_HINT,
    REQUEST_UNAVAILABLE_NOTICE,
    stopMailSentences,
    stopQuestionSentence,
    undoMailSentences,
    type ClosingPiece,
    type NoteTarget,
  } from "./mailNotices";
  import Markdown from "./Markdown.svelte";
  import { mentionParts, messagingOf, SEND_MESSAGE, type MentionContext } from "./mentions";
  import MentionText from "./MentionText.svelte";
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
    droppedNotice,
    droppedOf,
    EARLIER_REPLY_BUSY,
    earlierOf,
    filesOf,
    filesPendingOf,
    formatTokenCount,
    isBusy,
    isMailUnavailable,
    isReasoningLevelRejection,
    isRequestUnavailable,
    isTurnEnd,
    mailDoesNotFitAnswering,
    mailDoesNotFitOf,
    relayedRefusalsOf,
    stoppedNotice,
    stoppedParts,
    turnEndOf,
    turnEndParts,
    unavailableReasonFromSendError,
    unavailableReasonFromStreamError,
    withFileParts,
    type TurnEnd,
  } from "./sendFailure";
  import {
    earlierIn,
    earlierReplyNotice,
    earlierTextOnly,
    REGENERATED,
    regeneratedNotice,
    hasFileReport,
    joinNotice,
    appliedKeptText,
    keptEndText,
    noticeOf,
    noticeText,
    revertedChips,
    stopQuestion,
    turnNoticeTexts,
    undoFileSentences,
    type NoticeText,
  } from "./fileNotice";
  import StreamCode from "./StreamCode.svelte";
  import ToolChip from "./ToolChip.svelte";
  import {
    foldKey,
    foldLabel,
    groupTranscript,
    landedTurn,
    lastTurn,
    pairCalls,
    replyKey,
    slashParts,
    stepProgress,
    transcriptItems,
    turnFiles,
    type TranscriptItem,
    type TurnFile,
  } from "./turns";
  import { filesChanged } from "./uploads.svelte";
  import { activity, holderText, markSeen, normalizeSnapshot, onFeedEvent, setViewing, viewing, waitCause } from "./projectFeed.svelte";
  import { ProposalBoard, type AppliedRef } from "./proposalBoard.svelte";
  import ProposedChanges from "./ProposedChanges.svelte";
  import { isProposal, proposalVerb, turnProposals, unappliedLine } from "./proposals";
  import RevealedText from "./RevealedText.svelte";
  import WaitingMail from "./WaitingMail.svelte";
  import WaitingQuestions from "./WaitingQuestions.svelte";
  import { changeOf, isWriteTool, liveFileCounts, liveFileLines, type LiveChange } from "./writeCalls";
  import { COPIED_MS, COPY_LABEL, copyText, type CopyOutcome } from "./copy";
  import Icon from "./Icon.svelte";
  import { build, plainLeftClick, type Route } from "./router";
  import SummaryDialog from "./SummaryDialog.svelte";
  import ForkDialog from "./ForkDialog.svelte";
  import { forkMailText, forkedFromText } from "./fork";
  import { RETURN_SILENT_MS, watchSilence, type Silence } from "./silence";
  import { holdsLines, keptTooLong, longerThan, mergeDrafts, parseKept, type KeptDraft } from "./keptDraft";
  import { holdUnsent, readUnsent } from "./unsentMemory";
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
    readScopedItem,
    togglesToPrefs,
    writeScopedItem,
    type Toggles,
  } from "./toggles";

  let {
    id: routeId,
    encrypted = false,
    pendingSend,
    pendingAttachments = [],
    pendingReasoningLevel = null,
    pendingAnswer = undefined,
    onupdated,
    onnavigate = undefined,
    isAdmin = false,
    chats = null,
    chatsFailed = false,
    onrefreshchats = undefined,
  }: {
    id: string;
    /* The chat's project is encrypted; null: not known yet. */
    encrypted?: boolean | null;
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
    /* A question waiting here to answer as soon as the chat opens (the
     * project page's Open and answer): its mail id. */
    pendingAnswer?: string | undefined;
    onupdated: () => void;
    /* In-app navigation (the shell's), for links into the project's files. */
    onnavigate?: ((route: Route) => void) | undefined;
    /* Admins get a link to the step limit when a reply is stopped at it. */
    isAdmin?: boolean;
    /* A project chat's project's chats, newest first (the shell's list):
     * the @ picker lists them, and mentions and messages name them by
     * their current titles. null while unknown, and for a Simple chat. */
    chats?: readonly Conversation[] | null;
    /* That list's last load failed (then `chats` is null if none ever came). */
    chatsFailed?: boolean;
    /* Asks the shell for that list afresh (the picker opening). */
    onrefreshchats?: (() => void) | undefined;
  } = $props();

  /* This page is one chat for its whole life (the shell keys it): read once,
   * so nothing after an await can address the chat opened next. */
  const id = untrack(() => routeId);
  /* The first send of a new chat is this mount's too, read before any await. */
  const first = untrack(() => ({
    send: pendingSend,
    attachments: pendingAttachments,
    level: pendingReasoningLevel,
    answer: pendingAnswer,
  }));

  /* Every read of the chat but the first follows a request the person made,
   * or the feed: it says nothing of their still being here. */
  const reread = (): Promise<ConversationDetail> => api.conversations.get(id, BACKGROUND);

  /* One call of a live tool step: plain text, the call's summary until its
   * result is stored, then the result's (a message a send stored reads as
   * its stored chip will). `name`, `change` (the file a write changed, and
   * how) and `sent` are what Stop's question counts from. A deferred result
   * was not run, and a write kept as a proposal (or proposed already) was
   * not made: muted, never a failure. */
  interface LiveCall {
    callId: string;
    name: string;
    summary: string;
    change: LiveChange | null;
    /* `sent`: the message a send_message call stored (absent from an older
     * server; null when it stored none). */
    result: {
      ok: boolean;
      summary: string;
      rowId: string;
      deferred: boolean;
      sent?: MailPiece | null;
      proposal: ProposalRef | null;
      duplicate: boolean;
    } | null;
  }

  /* One model request of the in-progress turn: a tool step, or the answer
   * (the last one, until a `tool_call` makes it a step). `closed` blocks are
   * FROZEN — rendered via a keyed each and never mutated after being pushed,
   * so selection in finished text survives chunks; only `tail` re-renders. */
  interface LiveStep {
    reasoning: string;
    reasoningLive: boolean;
    reasoningStarted: number | null;
    /* Streaming OFF (M2 two-chunk) buffers reasoning and withholds the strip
     * until the first content event (or the step's results); ON shows it
     * from the first delta. Sticky within a step: once true it is not set
     * back to false — a reasoning event arriving after the reveal
     * (interleaved reasoning, a late summary) appends to the visible strip
     * instead of tearing it down. */
    reasoningShown: boolean;
    content: string;
    closed: string[];
    tail: string;
    calls: LiveCall[];
    /* Whether the step's text and chips are drawn: from the start with
     * Streaming on; with it off, when the step's results are stored (the
     * answer's text waits for done). */
    revealed: boolean;
  }

  interface Live {
    /* Never empty; the current request is the last. */
    steps: LiveStep[];
    /* From the `step` events: tool steps stored, and the most allowed. */
    stepCount: number | null;
    limit: number | null;
    /* Per-turn advisories from the relay's `notice` events (their words),
     * shown above the reply; moved to `turnNotices` when the turn persists.
     * `noticeCodes`: every code those events had, so a terminal's own
     * `notices` adds only the rest. */
    notices: string[];
    noticeCodes: string[];
    /* The wait line (`queued` at the send gate, `model_pending` at the
     * model — each its own sentence, M8.14): true only while the wait
     * lasts, so it is its own field, cleared by the first reply or tool
     * event and never filed with the turn (it stayed on screen for the
     * session before); it may return before each later step. The code drives
     * the indicator too: while queued nothing has been sent, so it must not
     * say "Generating…". */
    waiting: { code: string; detail: string; step: number | null } | null;
    /* The `mail_left_waiting` notice's count: notes that waited but didn't
     * fit this send. */
    mailLeft: number;
  }

  type Outcome = "done" | "error" | "cancelled" | "closed";

  const CANCELLED_NOTICE = "Stopped — your message is back in the composer.";
  const UNDONE_NOTICE = "Undone — your message is back in the composer.";
  /* A send of waiting notes alone: nothing goes back to the composer. */
  const UNDONE_BARE_NOTICE = "Undone.";
  const UNDO_STALE_NOTICE =
    "The conversation changed on another device — nothing was undone.";
  const UNDO_BUSY_NOTICE = "Undo refused — a reply is generating.";
  /* The reply's files changed after the question was worded: nothing was
   * undone, and the conversation is as it was, so nothing resyncs. */
  const UNDO_FILES_CHANGED_NOTICE =
    "One of the files this reply changed was changed again meanwhile, so nothing was undone. Press Undo again to see what it will do now.";
  const UNDO_LOCKED_NOTICE = "Undo couldn't run just now; try again.";
  /* M20 Regenerate: what a refusal before its take-back says (the reply
   * is still there), and the stop that came first. */
  const REGENERATE_KEPT_NOTICE = "Stopped — the reply was kept.";
  const REGENERATE_STALE_NOTICE =
    "The conversation changed on another device — nothing was regenerated.";
  const REGENERATE_FILES_CHANGED_NOTICE =
    "One of the files this reply changed was changed again meanwhile, so nothing was regenerated. Press Regenerate again to see what it will do now.";
  const REGENERATE_MAIL_CHANGED_NOTICE =
    "A message this reply sent or carried changed meanwhile, so nothing was regenerated. Press Regenerate again to see what it will do now.";
  const NOT_REGENERABLE_NOTICE = "This reply can't be regenerated: there is nothing to send again.";
  const REGENERATE_BEHIND_SUMMARY_NOTICE = "This reply is part of the summary now, so it can't be regenerated.";
  const REGENERATE_ATTACHMENT_GONE_NOTICE =
    "A file this message attached has been deleted since, so it can't be sent again. Use Undo to edit the message.";
  const REGENERATE_BUSY_NOTICE = "Regenerate refused — a reply is generating.";
  const REGENERATE_LOCKED_NOTICE = "Regenerate couldn't run just now; try again.";
  const REGENERATE_KEPT_ANSWER = "The chat that asked keeps the answer it already has; the new reply goes to no one.";
  const UNDO_CHECK_FAILED_NOTICE = "Undo couldn't check what it would do to the reply's files; try again.";
  const UNDO_MAIL_CHECK_FAILED_NOTICE =
    "Undo couldn't check what it would do to the messages this reply sent or carried; try again.";
  /* A message the turn sent or carried moved on after the question was
   * worded (read, or taken by another reply): nothing was undone. */
  const UNDO_MAIL_CHANGED_NOTICE =
    "A message this reply sent or carried changed meanwhile, so nothing was undone. Press Undo again to see what it will do now.";
  /* A stopped compaction writes nothing, so there is no draft to mention. */
  const COMPACTION_CANCELLED_NOTICE = "Compaction stopped — nothing was changed.";
  /* Stop was confirmed, but the outcome had already landed. Undo cannot
   * reach a compaction, so only the reply's notice points at it. */
  const FINISHED_BEFORE_STOP_NOTICE = "The reply finished before you stopped it. Use Undo to remove it.";
  const COMPACTION_FINISHED_BEFORE_STOP_NOTICE = "Compaction finished before you stopped it.";
  /* Both stay true after the reply ends, so neither needs clearing. */
  const STOP_UNREACHED_NOTICE =
    "Stop may not have reached the server — press Stop again if the reply is still going.";
  const COMPACTION_STOP_UNREACHED_NOTICE =
    "Stop may not have reached the server — press Stop again if compaction is still running.";
  const STOP_AMBIGUOUS_NOTICE =
    "Another of your devices is also sending here. Stop it from that device, or try again in a moment.";
  const STOP_TOO_EARLY_NOTICE =
    "The reply hadn't started yet, so nothing was stopped — press Stop again if it's still going.";
  const COMPACTION_STOP_TOO_EARLY_NOTICE =
    "Compaction hadn't started yet, so nothing was stopped — press Stop again if it's still running.";
  const NOTHING_TO_COMPACT_NOTICE = "Nothing to compact right now.";
  /* How many of the latest replies with proposals have theirs read, and
   * how many proposals at most. */
  const PROPOSALS_CHECKED_REPLIES = 3;
  const PROPOSALS_CHECKED_MAX = 24;
  /* The wait line once a reply is continuing after a tool step: the same
   * causes as before the first request, worded for a reply under way. */
  const CONTINUE_WAIT: Record<string, string> = {
    queued: "Waiting to continue — another large message is going out first.",
    model_pending:
      "Waiting for the model to continue. This can take a while on a long conversation, or when it's handling other requests.",
  };
  const RELOAD = "Your next reply will take longer: the model re-reads the whole conversation once.";
  const TOOLS_CHANGED_NOTICE: Record<string, string> = {
    gained: `This chat can now read the project's files. ${RELOAD}`,
    lost: `This chat's model can no longer read the project's files; what it read before is sent to it as text. ${RELOAD}`,
    changed: `This chat's tools changed (an update or a setting). ${RELOAD}`,
    messaging: `This chat can now send notes and questions to other chats in this project. ${RELOAD}`,
  };
  const TOOLS_GAINED_WRITES_NOTICE = `This chat can now read and change the project's files. ${RELOAD}`;
  const TOOLS_GAINED_MESSAGING_NOTICE = `This chat can now read and change the project's files, and send notes and questions to other chats in this project. ${RELOAD}`;
  const LIMIT_LINK_TEXT = "An admin can raise the limit in Admin › Project chats.";

  let messages = $state<Message[]>([]);
  let model = $state("");
  let endpointId = $state("");
  /* The project a project chat belongs to; null for a Simple chat. */
  let projectId = $state<string | null>(null);
  /* This chat's title and number as the detail last gave them (the
   * project's list may know a newer title): automatic replies' words name it. */
  let chatTitle = $state<string | null>(null);
  let chatNumber = $state<number | null>(null);
  /* The conversation model's vision flag (false once its row is gone): gates
   * the composer's image button; the server re-checks at upload and send. */
  let vision = $state(false);
  /* What one picture counts for on it, for the project picker's prices. */
  let pictureTokens = $state(PICTURE_TOKENS_FLOOR);
  /* The system prompt pinned at creation (text + name), from the detail
   * — the header's button opens it in a dialog, showing exactly what is
   * sent upstream; the dialog sits outside the transcript's scroll
   * container, so viewing it cannot move the reader. */
  let systemPrompt = $state<string | null>(null);
  let systemPromptName = $state<string | null>(null);
  /* The tool definitions the next request carries (null without tools); a
   * project chat's viewer shows them under the prompt. */
  let chatTools = $state<ToolDefinition[] | null>(null);
  /* Whether they let the model change the project's files. */
  const chatWrites = $derived((chatTools ?? []).some((tool) => isWriteTool(tool.function.name)));
  /* The chat holds another chat's words: its replies propose file changes. */
  let relayedContext = $state(false);
  /* M18: the chat this one was forked from, and where Fork from here was
   * asked (`fromUser`: a person's message, which becomes the draft). */
  let forkedFrom = $state<ForkedFrom | null>(null);
  let forkAt = $state<{ id: string; fromUser: boolean } | null>(null);
  let menuOpen = $state<string | null>(null);
  let menuUp = $state(false);
  const MENU_ROOM_PX = 64;
  async function toggleMenu(event: MouseEvent, messageId: string): Promise<void> {
    if (menuOpen === messageId) {
      menuOpen = null;
      return;
    }
    const button = event.currentTarget as HTMLElement;
    const bottom = button.closest(".scroll")?.getBoundingClientRect().bottom ?? window.innerHeight;
    menuUp = bottom - button.getBoundingClientRect().bottom < MENU_ROOM_PX;
    menuOpen = messageId;
    await tick();
    button.parentElement?.querySelector<HTMLElement>('[role="menuitem"]')?.focus();
  }
  function lastWhere(test: (m: Message) => boolean): string | null {
    for (let i = messages.length - 1; i >= 0; i--) if (test(messages[i])) return messages[i].id;
    return null;
  }
  const lastCopiedId = $derived(lastWhere((m) => m.copied === true));
  const copiedSentMail = $derived(
    messages.some((m) => m.copied === true && m.role === "tool" && m.tool_name === "send_message"),
  );
  /* Where "Continue with another model" forks: the last finished row. */
  const lastFinishedId = $derived(
    lastWhere((m) => (m.role === "assistant" && (m.tool_calls?.length ?? 0) === 0) || m.turn_end != null),
  );

  $effect(() => {
    if (menuOpen === null) return;
    const close = (event: Event): void => {
      if (event instanceof KeyboardEvent) {
        if (event.key !== "Escape") return;
        const wrap = document.activeElement?.closest(".more-wrap");
        menuOpen = null;
        wrap?.querySelector<HTMLElement>("button.more")?.focus();
      } else if (!(event.target as Element)?.closest?.(".more-wrap")) menuOpen = null;
    };
    document.addEventListener("pointerdown", close);
    document.addEventListener("keydown", close);
    return () => {
      document.removeEventListener("pointerdown", close);
      document.removeEventListener("keydown", close);
    };
  });
  /* Its replies' proposed changes in flight, shared by their chips and callouts. */
  const proposals = new ProposalBoard({
    conversationId: () => id,
    onapplied: proposalApplied,
    onrefresh: () => void resyncMessages(),
  });
  let promptOpen = $state(false);
  let plainText = $state(false);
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
  /* The one-time notice when a message kept while Project Mode was off
   * comes back without the files it had attached. */
  let keptNotice = $state<string | null>(null);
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
  /* Messages from other chats waiting for this chat's next message (the
   * detail's), and the ones that were waiting when this page's send went:
   * the pending bubble draws them, as the server carries every one that
   * fits, until the refetch draws the turn as stored. */
  let waitingMail = $state<MailPiece[]>([]);
  let pendingMail = $state<MailPiece[]>([]);
  /* Questions from other chats waiting here (the detail's `inbox`), the
   * ones this page dismissed (they stay, marked, until a message of this
   * chat's lands), and the questions this chat is answering that wait on
   * other chats (`answering`). */
  let inbox = $state<MailPiece[]>([]);
  let dismissedHere = $state<MailPiece[]>([]);
  let answering = $state<AnsweringRequest[]>([]);
  /* The detail's word on an automatic reply queued for this chat (absent
   * from a server that doesn't say: the feed and what waits here tell). */
  let autoWaiting = $state<AutomaticWait | null | undefined>(undefined);
  /* The question the composer's next message answers: its strip is up. */
  let noteTarget = $state<NoteTarget | null>(null);
  const stripSaid = $derived(noteTarget === null ? "" : answerStripText(noteTarget.asker, noteTarget.answers));
  const stripId = `answer-strip-${++stripCount}`;
  const relayedHintId = `relayed-hint-${stripCount}`;
  /* The questions this page's send in flight answers (hidden meanwhile),
   * their askers for Stop's question, and what of `pendingMail` was waiting
   * for any message rather than coming with them. */
  let carryOut = $state<string[]>([]);
  let carryNames: string[] = [];
  let ridingMail: MailPiece[] = [];
  /* This page's send landed (as a reply, not taken back); it landed with
   * no refetch (buffered) after carrying messages, so what waits is stale. */
  let sendLanded = false;
  let refetchWaiting = false;
  let generating = $state(false);
  let cancelling = $state(false);
  /* Stop was confirmed for the generation in flight. Set before the cancel
   * request goes out: the terminal can be processed before that request's
   * answer arrives, and it is the terminal that words the outcome. */
  let stopRequested = false;
  /* The stream delivered this generation's terminal; a Stop from here on
   * could only reach whatever generation holds the conversation next. */
  let terminalSeen = false;
  /* The cancel request for this generation came back 200. */
  let stopLanded = false;
  /* Its request failed in transit: the server may or may not have acted, so
   * a missed terminal is worded from what landed. */
  let stopUncertain = false;
  /* This generation is known to be registered server-side: an event arrived,
   * the compaction's POST answered, or the page attached to one in flight. */
  let registered = false;
  /* A stop refused before any event: whatever lands next words it. */
  let stopRefused = false;
  /* Bumped when a generation ends: a cancel answer that arrives after its
   * generation ended must not touch the next one. */
  let generationSeq = 0;
  let sendError = $state<NoticeText | null>(null);
  /* The Regenerate this send is, if it is one. */
  let regenerating: RegenerateTarget | null = null;
  /* This page's POST has no answer yet. */
  let posting = false;
  /* The connection failed under a send: whether it arrived is being asked. */
  let sentWaiting = $state(false);
  /* The reply's connection is down and hasn't come back at once. */
  let connectionLost = $state(false);
  /* This page's own send leaves the composer's draft alone. */
  let draftKept = $state(false);
  /* The step-limit notice this admin link belongs to; shown while that
   * notice is the one in the alert slot. */
  let limitLinkFor = $state<NoticeText | null>(null);
  /* Which way the chat's tools changed since its latest reply (the
   * detail's), and the direction a dismiss hid. */
  let toolsChanged = $state<string | null>(null);
  let toolsNoticeDismissed = $state<string | null>(null);
  /* Each tool turn's fold line, open or not, by the fold's key: collapsed
   * on open; a landing sets it by where the reader was. */
  let foldOpen = $state<Record<string, boolean>>({});
  let root = $state<HTMLElement | undefined>(undefined);
  let liveTurn = $state<HTMLElement | undefined>(undefined);
  /* A buffered send's rollback cleared the live turn while it held focus;
   * the catch that words the failure hands focus on. */
  let removalHadFocus = false;
  /* Neutral outcome notices (Stop, Undo), never errors. */
  let cancelNotice = $state<NoticeText | null>(null);
  /* A send took back this chat's earlier, unfinished reply first. */
  let earlierNotice = $state<NoticeText | null>(null);
  /* Undo is asking (its file check, the question, the request): a second
   * press is ignored. */
  let undoBusy = $state(false);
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
  /* An automatic reply holds the chat: whom it is for (the indicator names
   * them); null for the user's own replies and Compact. */
  let automaticHold = $state<{ for: AutoFor | null } | null>(null);
  /* The running generation's id when this page knows it (a reply it
   * follows, or its own once the feed reported it): Stop names it. */
  let generationId: string | null = null;
  /* This page's own send or Compact in flight: the id its request named,
   * which the feed's start echoes; null while following another's. */
  let sendId: string | null = null;
  /* A send's pre-flight put the earlier message's text back into the
   * server's draft: the next read of the detail brings it to the composer. */
  let earlierTextBack = false;
  /* A reply started in this chat while the page was busy (loading, its own
   * reply ending, an Undo asking): followed once that is over. */
  let startedMeanwhile = false;
  /* The project's files changed (another device's Apply, another chat's
   * reply, an Undo): the rows are read again once the page is free, so the
   * proposals and the replies' changed files show it. */
  let filesStale = false;
  let filesTimer: ReturnType<typeof setTimeout> | null = null;
  const FILES_RESYNC_MS = 250;
  /* The followed automatic turn's starting row was asked for (see
   * readStartRow). */
  let startRowAsked = false;
  let followingFeed = false;
  /* The waiting counts the feed last gave this chat: what waits here is
   * read again only when they move. */
  let feedWaiting: string | null = null;
  let summaryOpen = $state(false);
  /* The fit-check 422 in words, shown with a Compact action instead of a
   * raw error; the draft is already back in the composer by then. */
  let overflowNotice = $state<NoticeText | null>(null);
  /* The quiet outcome of a Compact the server found nothing for (422). */
  let compactNotice = $state<string | null>(null);
  let scroller = $state<HTMLElement | undefined>(undefined);
  let messagesColumn = $state<HTMLElement | undefined>(undefined);
  let atBottom = $state(true);
  /* The reasoning strips' open state: the live steps' while they stream (by
   * step), handed to the persisted rows' ids when they land, so landing
   * does not close a strip the reader opened. Per message, never persisted. */
  let liveReasoningOpen = $state<boolean[]>([]);
  let reasoningOpen = $state<Record<string, boolean>>({});

  /* Landing, on any path (done, a missed terminal's refetch, the local
   * fallback): each live strip's state goes to the row that replaces it —
   * a step's to its step row, the last one's to the answer — then resets so
   * the next reply's strips start collapsed. */
  function carryReasoningOpen(rows: readonly Message[]): void {
    const open = liveReasoningOpen;
    liveReasoningOpen = [];
    if (!open.some(Boolean)) return;
    const turn = groupTranscript(rows).at(-1);
    if (turn === undefined) return;
    turn.steps.forEach((step, i) => {
      if (step.row !== null && open[i]) reasoningOpen[step.row.id] = true;
    });
    if (turn.final !== null && open[turn.steps.length]) reasoningOpen[turn.final.id] = true;
  }

  function liveHasFocus(): boolean {
    return liveTurn?.contains(document.activeElement) ?? false;
  }

  /* The turn just removed held focus: the composer, which now holds the
   * message, takes it — once the generation has ended and unlocked it. */
  let refocusComposer = $state(false);

  function focusComposer(hadFocus: boolean): void {
    if (hadFocus) refocusComposer = true;
  }

  $effect(() => {
    if (!refocusComposer || generating) return;
    refocusComposer = false;
    void tick().then(() => root?.querySelector<HTMLTextAreaElement>(".composer textarea")?.focus());
  });

  /* Answer and Send now take their button away as the send goes: focus it
   * held goes to Stop while the reply runs (the composer is locked), and
   * once the reply ends, focus dropped with Stop goes to the composer —
   * never taken from wherever the reader moved it meanwhile. */
  let refocusIfDropped = $state(false);

  function focusInWaiting(): boolean {
    const active = document.activeElement;
    if (active === null || root === undefined) return false;
    return [...root.querySelectorAll(".waiting-questions, .waiting-mail")].some((list) => list.contains(active));
  }

  function answeringStarted(hadFocus: boolean): void {
    refocusIfDropped = true;
    if (!hadFocus) return;
    void tick().then(() => {
      const active = document.activeElement;
      if (!generating || (active !== null && active !== document.body && active.isConnected)) return;
      root?.querySelector<HTMLButtonElement>(".composer button.send.cancel")?.focus();
    });
  }

  $effect(() => {
    if (!refocusIfDropped || generating) return;
    refocusIfDropped = false;
    void tick().then(() => {
      const active = document.activeElement;
      if (active === null || active === document.body) {
        root?.querySelector<HTMLTextAreaElement>(".composer textarea")?.focus();
      }
    });
  });

  /* Where the reader was when a reply lands: a tool turn's fold collapses
   * only for a reader following the reply with focus outside it; otherwise
   * it lands open, and focus that was in the live turn goes to the fold's
   * button (the control it was on is gone with the live view). */
  interface Landing {
    following: boolean;
    focusInLive: boolean;
  }

  function landingState(): Landing {
    return { following: atBottom, focusInLive: liveHasFocus() };
  }

  function landFold(rows: readonly Message[], landing: Landing, turnId?: string): void {
    const turn = landedTurn(rows, turnId);
    if (turn === undefined || turn.steps.length === 0) return;
    const key = foldKey(turn);
    foldOpen[key] = !(landing.following && !landing.focusInLive);
    if (!landing.focusInLive) return;
    void tick().then(() => {
      const fold = [...(root?.querySelectorAll<HTMLElement>("[data-fold]") ?? [])].find(
        (node) => node.dataset.fold === key,
      );
      fold?.querySelector<HTMLElement>(".fold-toggle")?.focus({ preventScroll: true });
    });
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
  /* Notice words per reply, by its `replyKey` (the `notice` events of the
   * turn that produced it and its `done`'s `notices`, or the buffered
   * SendResult's) — session-local like finishReasons, dismissible per line. */
  let turnNotices = $state<Record<string, string[]>>({});
  /* The fold of the turn this send's pre-flight took back (a reply that
   * never finished): its files line goes at once, the turn with the
   * refetch. */
  let sweptFold = $state<string | null>(null);

  /* What a send carries besides the text: the reasoning level and the
   * streaming toggle as the composer showed them at that moment. */
  interface SendSnapshot extends Toggles {
    reasoning_level: string | null;
  }

  /* The draft as the server last had it from this page. */
  let lastSavedDraft = $state("");
  let lastSavedPrefs = "";
  /* A draft PUT on its way: its text, the saved draft before it, and
   * whether it landed. A send waits for it, so it can never land after the
   * send and put the sent text back, and names what the server then holds. */
  let draftPut: { value: string; prefs: string; before: string; landed: Promise<boolean> } | null = null;
  /* Bumped to have the autosave look again: a PUT settled, a retry is due. */
  let draftTick = $state(0);
  let draftRetryTimer: ReturnType<typeof setTimeout> | null = null;
  let draftRetryMs = 0;
  /* A save that hangs would hold up every later one. */
  const DRAFT_PUT_LIMIT_MS = 20_000;
  /* The texts of the last saves that got no answer: one may have landed all
   * the same, and is then this page's own, not another device's. */
  let unheardDrafts: string[] = [];
  let draftMax = Infinity;
  /* This browser holds a copy of the draft that the server doesn't. */
  let keptHere = false;
  /* Kept because Project Mode went off, with its files' names: for the next
   * open, whatever the server holds of the text. */
  let keptForOff = false;
  let tooLongNotice = $state<string | null>(null);
  /* Bumped by each send: a PUT that settles after one no longer says what
   * the server holds. */
  let draftEpoch = 0;
  const DRAFT_PUT_WAIT_MS = 2000;
  const LATE = Symbol("late");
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

  let silence: Silence | null = null;
  function heard(ping: boolean): void {
    silence?.heard(ping);
    connectionLost = false;
  }

  let stopFeedEvents: () => void = () => {};

  onMount(() => {
    document.addEventListener("visibilitychange", onHidden);
    window.addEventListener("online", saveAgain);
    document.addEventListener("keydown", onNavKey);
    setViewing(id);
    stopFeedEvents = onFeedEvent(onFeed);
    void init();
  });

  onDestroy(() => {
    document.removeEventListener("visibilitychange", onHidden);
    window.removeEventListener("online", saveAgain);
    if (draftRetryTimer !== null) clearTimeout(draftRetryTimer);
    document.removeEventListener("keydown", onNavKey);
    stopFeedEvents();
    if (viewing.chat === id) setViewing(null);
    disposed = true;
    if (copyTimer !== null) clearTimeout(copyTimer);
    if (sendingTimer !== null) clearTimeout(sendingTimer);
    if (filesTimer !== null) clearTimeout(filesTimer);
    /* A pending debounced draft save dies with the component; the keystrokes
     * from the last second must not. A save's refusal says whether Project
     * Mode went off; with nothing to save, a project chat left with chips
     * asks with a read instead, so the chips' names are kept too. */
    if (flushDraft() && projectId !== null && attachments.length > 0) {
      const value = draft;
      void api.conversations.meta(id).catch((cause) => keepUnsent(cause, value));
    }
    /* Detaches this viewer only — the server-side generation runs on and
     * persists regardless; stopping it is the explicit Cancel button, never
     * a disconnect. */
    if (posting) return; // a send on its way: it lets go at its first event
    activeAbort?.abort();
    if (activeGen !== null) void activeGen.return(undefined);
  });

  /* `render`: Streaming on — a step's text and chips show as they come. */
  function freshStep(render: boolean): LiveStep {
    return {
      reasoning: "",
      reasoningLive: false,
      reasoningStarted: null,
      reasoningShown: false,
      content: "",
      closed: [],
      tail: "",
      calls: [],
      revealed: render,
    };
  }

  /* The frame id of the last stream event applied to `live`: a reattach after
   * a drop names it and the view goes on from there, instead of blanking and
   * replaying (which collapsed the page under a reader scrolled up). */
  let lastFrameId: string | null = null;

  /* Whether a reattach's first frame continues what is shown: the same
   * generation, the index after the last one applied. */
  function continuesFrom(after: string, next: string | null): boolean {
    if (next === null) return false;
    const [generation, index] = after.split(":");
    const [nextGeneration, nextIndex] = next.split(":");
    return generation === nextGeneration && Number(nextIndex) === Number(index) + 1;
  }

  function freshLive(render = true): Live {
    return {
      steps: [freshStep(render)],
      stepCount: null,
      limit: null,
      notices: [],
      noticeCodes: [],
      waiting: null,
      mailLeft: 0,
    };
  }

  function currentStep(state: Live): LiveStep {
    return state.steps[state.steps.length - 1];
  }

  /* Streaming off: a tool step shows whole once its results are stored. */
  function revealStep(step: LiveStep): void {
    if (step.revealed) return;
    step.revealed = true;
    step.reasoningLive = false;
    step.reasoningShown = true;
    const next = advanceSegments({ closed: [], tail: "" }, step.content);
    step.closed = next.closed;
    step.tail = next.tail;
  }

  function stepVisible(step: LiveStep): boolean {
    return (
      (step.reasoningShown && step.reasoning !== "") ||
      (step.revealed && (step.closed.length > 0 || step.tail.trim() !== "" || step.calls.length > 0))
    );
  }

  /* A send's own id; a page served without a secure context has no
   * randomUUID. */
  function newSendId(): string {
    if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
    return [...crypto.getRandomValues(new Uint8Array(16))].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  function sleep(ms: number): Promise<void> {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  /* Whether an automatic reply holds the chat, and for whom: the detail's
   * word, else the feed's, else what this page already knew of this
   * generation (a refused send named it). */
  function holdOf(detail: ConversationDetail): { for: AutoFor | null } | null {
    if (!detail.generating || detail.generating_kind === "compaction") return null;
    const entry = activity.chats[id];
    if (detail.generating_kind === "automatic") {
      return { for: detail.generating_for ?? (entry?.busy === "auto" ? entry.for : null) };
    }
    if (entry?.busy === "auto") return { for: entry.for };
    if (automaticHold !== null && (detail.generation_id == null || detail.generation_id === generationId)) {
      return automaticHold;
    }
    return null;
  }

  /* Every refetch of the detail lands through here — init, done, the
   * cancelled/error resync, the reattach miss — so a flag like `vision`
   * cannot go stale on one path (an admin flipping it mid-conversation used
   * to show only after reopen). */
  function applyDetail(detail: ConversationDetail): void {
    messages = detail.messages;
    sweptFold = null;
    model = detail.model;
    endpointId = detail.endpoint_id;
    projectId = detail.project_id ?? null;
    chatTitle = detail.title ?? null;
    chatNumber = detail.project_number ?? null;
    vision = detail.vision;
    pictureTokens = detail.picture_tokens ?? PICTURE_TOKENS_FLOOR;
    systemPrompt = detail.system_prompt ?? null;
    systemPromptName = detail.system_prompt_name ?? null;
    chatTools = detail.tools ?? null;
    reasoning = detail.reasoning ?? null;
    context = detail.context ?? null;
    summary = detail.summary ?? null;
    compactPlan = detail.compact ?? null;
    toolsChanged = detail.tools_changed ?? null;
    relayedContext = detail.relayed_context === true;
    forkedFrom = detail.forked_from ?? null;
    if (!detail.generating) proposals.landed();
    if (detail.sending === true && sendId === null) awaitSending();
    applyWaiting(detail);
    generatingKind = detail.generating_kind === "compaction" ? "compaction" : "send";
    automaticHold = holdOf(detail);
    generationId = detail.generating ? (detail.generation_id ?? activity.chats[id]?.generation_id ?? generationId) : null;
    /* A refetch after init: the composer's level stays unless the row was
     * reclassified underneath it (an admin edit, a wizard run) and no longer
     * has it — then the default, as the server would resolve it. Init seeds
     * from the detail itself (below), so this cannot revert a fresh pick. */
    if (loaded) reasoningLevel = resolveLevel(reasoning, reasoningLevel);
    seedEnds(detail.messages);
    if (loaded && earlierTextBack) {
      /* Once read, whatever the draft: one cleared meanwhile has nothing to
       * bring, and a later draft is not that text. */
      earlierTextBack = false;
      if (detail.draft !== null) takeServerDraft(detail.draft);
      else reconcileDraft(detail);
    } else if (loaded) {
      reconcileDraft(detail);
    }
  }

  /* A send of this chat's, from a page left or another device, hasn't started
   * its reply yet: asked again until it has, and then followed. */
  let sendingTimer: ReturnType<typeof setTimeout> | null = null;
  function awaitSending(): void {
    if (sendingTimer !== null) return;
    sendingTimer = setTimeout(() => {
      sendingTimer = null;
      if (!disposed && loaded && !generating) void followFromFeed();
    }, 1000);
  }

  /* The earlier message's text a send's pre-flight put back is in the
   * server's draft: an unchanged composer, or one whose text the draft
   * holds, takes it; any other gets it above. */
  function takeServerDraft(serverDraft: string): void {
    if (draft === lastSavedDraft || holdsLines(serverDraft, draft)) {
      draft = serverDraft;
    } else if (!holdsLines(draft, serverDraft)) {
      draft = `${serverDraft}\n${draft}`;
    }
    lastSavedDraft = serverDraft;
  }

  /* What the rows say of how replies ended, for a page that didn't see
   * them land: an answer's finish reason (its footer), and a kept end's
   * words, unless this page already filed notices for that reply. */
  function seedEnds(rows: readonly Message[]): void {
    for (const row of rows) {
      if (row.role === "assistant" && row.finish_reason != null && !(row.id in finishReasons)) {
        finishReasons[row.id] = row.finish_reason;
      }
    }
    for (const turn of groupTranscript(rows)) {
      const end = turn.rows.at(-1)?.turn_end;
      const key = replyKey(turn);
      if (end == null || key in turnNotices) continue;
      turnNotices[key] = [
        keptEndText(end, { automatic: turn.user?.origin === "auto", proposed: turnProposals(turn.steps).length > 0 }),
      ];
    }
  }

  /* The server holds no draft while this composer still shows the one it
   * last saved (this page's own send settles its draft itself). The server
   * clears a draft only when the sender saw it or sent text it begins, so
   * the person's latest message beginning with it means it was sent from
   * another device, and it goes here too; otherwise it was cleared on
   * purpose elsewhere, and is left as it is. */
  function reconcileDraft(detail: ConversationDetail): void {
    if (detail.draft !== null || pendingUser !== null || sendId !== null) return;
    if (draft.trim() === "" || draft !== lastSavedDraft) return;
    const latest = [...detail.messages].reverse().find((row) => row.role === "user" && row.origin !== "auto");
    if (latest !== undefined && latest.content.trim().startsWith(draft.trim())) {
      draft = "";
      lastSavedDraft = "";
    }
  }

  function restoreKept(kept: KeptDraft, detail: ConversationDetail): void {
    keptHere = true;
    const latest = [...detail.messages].reverse().find((row) => row.role === "user" && row.origin !== "auto");
    /* Sent after all, by a page that never heard. */
    const sent =
      kept.at !== undefined &&
      latest !== undefined &&
      latest.content.trim() === kept.text.trim() &&
      parseTimestamp(latest.created_at).getTime() >= kept.at;
    if (sent || keptTooLong(kept, serverNow())) {
      forgetKept();
      return;
    }
    if (kept.seen !== undefined) draft = mergeDrafts(kept.sent?.includes(draft) ? draft : kept.seen, draft, kept.text);
    else if (!draft.includes(kept.text)) draft = draft.trim() === "" ? kept.text : `${kept.text}\n${draft}`;
    if (kept.files.length > 0) {
      keptNotice =
        `Your message came back without its attachments (${kept.files.join(", ")}). ` +
        "Attach them again from the project's files.";
    }
    if (draft === lastSavedDraft) forgetKept();
  }

  function retryLoad(): void {
    loadError = null;
    void init();
  }

  async function init() {
    /* The uid-scoped defaults arrive async; fetch them in
     * parallel with the conversation. */
    const seedPromise = loadStoredToggles();
    const unsentPromise = readUnsent(unsentKey()) ?? readScopedItem(unsentKey()).catch(() => null);
    const plainPromise = readScopedItem(plainKey()).catch(() => null);
    let detail;
    try {
      detail = await api.conversations.get(id);
    } catch (cause) {
      /* A project chat with Project Mode off: the shell is about to show its
       * off page, so no error in the meantime. */
      if (isProjectModeOff(cause)) return;
      loadError =
        cause instanceof ApiError
          ? `Could not load this conversation (HTTP ${cause.status}).`
          : "Could not load this conversation: network error.";
      return;
    }
    /* Read alongside the conversation, so a Plain chat's first paint is plain. */
    plainText = (await plainPromise) === "1";
    applyDetail(detail);
    draftMax = detail.draft_max_chars ?? Infinity;
    /* Per-conversation toggle memory: composer_prefs (when ever saved) wins
     * over the uid-scoped localStorage seed. Marked saved either way so
     * merely opening a conversation never writes prefs — only a user change
     * does. The reasoning level seeds from the detail's effective level
     * (never from composer_prefs directly), or from the new chat's explicit
     * pick, which counts as a user change: the "saved" mark is the detail's
     * level, so the pick reaches composer_prefs with the next debounced PUT. */
    const storedLevel = detail.reasoning_level ?? null;
    reasoningLevel = resolveLevel(reasoning, first.level ?? storedLevel);
    toggles = prefsToToggles(detail.composer_prefs ?? null, await seedPromise);
    lastSavedPrefs = JSON.stringify(togglesToPrefs(toggles, storedLevel));
    if (detail.reasoning_level_stale === true && storedLevel !== null) {
      staleNotice = staleLevelNotice(storedLevel);
    }
    if (detail.draft !== null && first.send === undefined && first.attachments.length === 0) {
      draft = detail.draft;
      lastSavedDraft = detail.draft;
    }
    /* Text a save couldn't store comes back, brought together with what the
     * server has had since; the next save that lands forgets the copy. The
     * files it had attached are named, to be attached again. */
    const stored = await unsentPromise;
    if (stored !== null && first.send === undefined) restoreKept(parseKept(stored), detail);
    loaded = true;
    reportSeen();
    void check();
    if (detail.generating) {
      /* In flight (possibly started on another device, or an automatic
       * reply): followed from the start. */
      if (first.answer !== undefined) {
        /* Open and answer onto a chat already replying: nothing is sent; the
         * question waits here to be answered once this reply ends. */
        const target = inbox.find((piece) => piece.id === first.answer && answerable(piece));
        cancelNotice =
          target === undefined ? REQUEST_UNAVAILABLE_NOTICE : answerLaterNotice(nameText(partyName(target.from, chats)));
      }
      await followIdle(detail);
    } else if (startedMeanwhile && first.send === undefined && first.attachments.length === 0 && first.answer === undefined) {
      /* A reply started here after the detail was read. */
      startedMeanwhile = false;
      await followFromFeed();
    } else if (first.send !== undefined || first.attachments.length > 0) {
      /* The server holds the text as the chat's draft; the send names it. */
      lastSavedDraft = detail.draft ?? "";
      await sendContent(first.send ?? "", [], first.attachments);
    } else if (first.answer !== undefined) {
      /* Open and answer: the answer is written here, where it can be watched. */
      const target = inbox.find((piece) => piece.id === first.answer && answerable(piece));
      if (target === undefined) cancelNotice = REQUEST_UNAVAILABLE_NOTICE;
      else await sendContent("", [], [], { carry: [target.id], keepDraft: true });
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

  /* M8.2 Undo: the latest exchange — the last turn: the message that
   * started it and every row of its reply, tool steps included — offered
   * only when nothing is in flight, the exchange is not a fork's copy, and it
   * sits after the compaction seam (removing a summarised message would make
   * the summary stop applying; the server refuses the same way). The request
   * names the turn's start and its last row. One level, never history
   * editing. */
  const undoTarget = $derived.by((): { userId: string; replyId: string | null } | null => {
    /* Not gated on the model being available: the server needs no model,
     * and rephrasing while it is down is a fair thing to want. */
    if (generating || live !== null || pendingUser !== null) return null;
    const turn = lastTurn(messages);
    if (turn === null) return null;
    /* A fork's copied turn is undone in the chat it came from. */
    if (turn.start.copied === true) return null;
    if (summary !== null) {
      const cutoffIndex = messages.findIndex((m) => m.id === summary.upto_message_id);
      if (cutoffIndex >= turn.startIndex) return null;
    }
    return { userId: turn.start.id, replyId: turn.last.id === turn.start.id ? null : turn.last.id };
  });

  /* Regenerate rides on the latest reply when Undo would, unless no one
   * typed its message (an automatic reply). */
  function regenerable(replyId: string): boolean {
    const target = undoTarget;
    if (target === null || target.replyId !== replyId) return false;
    return messages.find((m) => m.id === target.userId)?.origin !== "auto";
  }

  /* Whether the turn Undo would take changed files: its tool rows' refs. */
  function turnChangedFiles(userId: string): boolean {
    const turn = groupTranscript(messages).find((item) => item.user?.id === userId);
    return turn !== undefined && turnFiles(turn.steps).length > 0;
  }

  /* Whether it carried messages from other chats (its starting row's) or
   * called send_message (whatever came of the call). */
  function turnHasMail(userId: string): boolean {
    const turn = groupTranscript(messages).find((item) => item.user?.id === userId);
    if (turn === undefined) return false;
    if ((turn.user?.mail?.length ?? 0) > 0 || (turn.user?.answers?.length ?? 0) > 0) return true;
    return turn.steps.some((step) => step.row?.tool_calls?.some((call) => call.name === SEND_MESSAGE) ?? false);
  }

  /* When the reply changed files, what Undo will do to them is asked from
   * the server first (who changed what since is its knowledge), and the
   * digest of that answer goes with the request: if the files changed
   * after the question was worded, nothing is undone (409 files_changed).
   * `undoBusy` is set before any wait, so a second press meanwhile is
   * ignored. */
  /* M20: the latest reply again — asked first only when Undo would ask
   * (it changed files, or the turn sent or carried mail), then the old turn
   * leaves the page and its message goes again as a send does. */
  async function regenerateLast(): Promise<void> {
    const target = undoTarget;
    if (target === null || target.replyId === null || undoBusy || generating) return;
    const user = messages.find((m) => m.id === target.userId);
    if (user === undefined || user.origin === "auto") return;
    const ask: RegenerateTarget = { user_id: target.userId, reply_id: target.replyId };
    undoBusy = true;
    try {
      const withFiles = turnChangedFiles(target.userId);
      const withMail = projectId !== null && turnHasMail(target.userId);
      if (withFiles || withMail) {
        let changes: Awaited<ReturnType<typeof api.conversations.fileChanges>>;
        try {
          changes = await api.conversations.fileChanges(id);
        } catch (cause) {
          if (disposed || isProjectModeOff(cause)) return;
          sendError = withFiles ? UNDO_CHECK_FAILED_NOTICE : UNDO_MAIL_CHECK_FAILED_NOTICE;
          return;
        }
        const now = undoTarget;
        if (disposed || now === null || now.userId !== target.userId || now.replyId !== target.replyId) return;
        const undoMail = hasUndoMail(changes.mail) ? (changes.mail ?? null) : null;
        const keptAnswer = (changes.mail?.kept ?? []).some((piece) => piece.kind === "answer");
        const question = [
          "Regenerate this reply?",
          undoFileSentences(changes.files),
          undoMailSentences(undoMail, chats, false, knownMail(), false),
          keptAnswer ? REGENERATE_KEPT_ANSWER : "",
        ]
          .filter((part) => part !== "")
          .join(" ");
        if (!confirm(question)) return;
        if (typeof changes.digest === "string") ask.files = changes.digest;
        if (typeof changes.mail_digest === "string") ask.mail = changes.mail_digest;
      }
    } finally {
      undoBusy = false;
    }
    const start = messages.findIndex((m) => m.id === target.userId);
    if (start < 0 || generating) return;
    const chips = regenerateChips(user);
    messages = messages.slice(0, start);
    await sendContent(user.content, chips, [], { keepDraft: true, regenerate: ask });
  }

  /* The message's own uploads as chips, to come back to the composer if the
   * re-send fails after the take-back (the server's refusal sends their
   * full shapes instead). */
  function regenerateChips(user: Message): UploadResult[] {
    const all = user.attachments ?? [];
    return all
      .filter((item) => item.source_id === null && item.origin == null)
      .map((item) => ({
        ...item,
        token_estimate: null,
        context_length: context?.context_length ?? 0,
        ...(item.kind === "document"
          ? { pages: all.filter((page) => page.source_id === item.id).map((page) => ({ id: page.id, page: page.page ?? 0 })) }
          : {}),
      }));
  }

  /* A Regenerate refused before its take-back: nothing changed. */
  function regenerateRefused(cause: unknown): void {
    const code =
      cause instanceof ApiError && typeof cause.detail === "object" && cause.detail !== null
        ? (cause.detail as { error?: string }).error
        : undefined;
    const said: Record<string, [string, "cancel" | "error"]> = {
      stale: [REGENERATE_STALE_NOTICE, "cancel"],
      files_changed: [REGENERATE_FILES_CHANGED_NOTICE, "cancel"],
      mail_changed: [REGENERATE_MAIL_CHANGED_NOTICE, "cancel"],
      not_regenerable: [NOT_REGENERABLE_NOTICE, "error"],
      behind_summary: [REGENERATE_BEHIND_SUMMARY_NOTICE, "error"],
      attachment_gone: [REGENERATE_ATTACHMENT_GONE_NOTICE, "error"],
      already_generating: [REGENERATE_BUSY_NOTICE, "error"],
    };
    const known = code !== undefined ? said[code] : undefined;
    if (known !== undefined) {
      if (known[1] === "cancel") cancelNotice = known[0];
      else sendError = known[0];
      return;
    }
    const busy = automaticBusyOf(cause);
    if (busy !== null) {
      holdFromRefusal(busy);
      cancelNotice = busyRefusal(automaticHold?.for ?? null, chats, "undo");
      startedMeanwhile = true;
      return;
    }
    sendError = isBusy(cause) ? REGENERATE_LOCKED_NOTICE : describeSendError(cause);
    const reason = unavailableReasonFromSendError(cause);
    if (reason !== null) availability = { available: false, reason };
  }

  async function undoLast(): Promise<void> {
    const target = undoTarget;
    if (target === null || undoBusy) return;
    undoBusy = true;
    try {
      await undoTurn(target);
    } finally {
      undoBusy = false;
      followLater();
    }
  }

  /* The turn's messages are asked about the same way, in the same answer:
   * the ones it sent that will be withdrawn and the ones that stay, and
   * the ones it carried, which wait again (409 mail_changed if they moved
   * after the question was worded). */
  async function undoTurn(target: { userId: string; replyId: string | null }): Promise<void> {
    let digest: string | null = null;
    let mailDigest: string | null = null;
    let undoMail: UndoMail | null = null;
    let files = "";
    const withFiles = target.replyId !== null && turnChangedFiles(target.userId);
    const withMail = projectId !== null && turnHasMail(target.userId);
    if (withFiles || withMail) {
      try {
        const changes = await api.conversations.fileChanges(id);
        digest = typeof changes.digest === "string" ? changes.digest : null;
        files = undoFileSentences(changes.files);
        undoMail = hasUndoMail(changes.mail) ? (changes.mail ?? null) : null;
        mailDigest = typeof changes.mail_digest === "string" ? changes.mail_digest : null;
      } catch (cause) {
        if (disposed || isProjectModeOff(cause)) return;
        sendError = withFiles ? UNDO_CHECK_FAILED_NOTICE : UNDO_MAIL_CHECK_FAILED_NOTICE;
        return;
      }
      /* Something moved while it was asked (another device sent): what
       * the question would describe is gone. */
      const now = undoTarget;
      if (disposed || now === null || now.userId !== target.userId || now.replyId !== target.replyId) return;
    }
    const user = messages.find((m) => m.id === target.userId);
    /* An automatic reply was typed by nobody: nothing goes to the composer. */
    const automatic = user?.origin === "auto";
    /* A send of waiting notes alone gives the composer nothing back. */
    const returns = !automatic && (user === undefined || user.content !== "" || user.attachments.length > 0);
    const what = automatic
      ? (user?.mail ?? []).some((piece) => piece.kind === "request")
        ? "Take back this automatic answer?"
        : "Take back this automatic reply?"
      : returns
        ? target.replyId === null
          ? "Return your message to the composer?"
          : "Remove this reply and return your message to the composer?"
        : target.replyId === null
          ? "Remove this message?"
          : "Remove this reply?";
    const question = [
      what,
      files,
      undoMailSentences(undoMail, chats, false, knownMail(), automatic),
      returns && draft.trim() !== "" ? "It will be placed above the draft you have typed." : "",
    ]
      .filter((part) => part !== "")
      .join(" ");
    if (!confirm(question)) return;
    let result: Awaited<ReturnType<typeof api.conversations.undoLast>>;
    try {
      result = await api.conversations.undoLast(id, {
        user_id: target.userId,
        reply_id: target.replyId,
        ...(digest !== null ? { files: digest } : {}),
        ...(mailDigest !== null ? { mail: mailDigest } : {}),
      });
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
      if (code === "files_changed") {
        cancelNotice = UNDO_FILES_CHANGED_NOTICE;
        return;
      }
      if (code === "mail_changed") {
        cancelNotice = UNDO_MAIL_CHANGED_NOTICE;
        await resyncMessages();
        return;
      }
      const busy = automaticBusyOf(cause);
      if (busy !== null) {
        /* An automatic reply began here while the question was open:
         * nothing was undone; it is followed once Undo is over. */
        holdFromRefusal(busy);
        cancelNotice = busyRefusal(automaticHold?.for ?? null, chats, "undo");
        startedMeanwhile = true;
        return;
      }
      sendError =
        code === "already_generating"
          ? UNDO_BUSY_NOTICE
          : isBusy(cause)
            ? UNDO_LOCKED_NOTICE
            : cause instanceof ApiError
              ? `Undo failed (HTTP ${cause.status}).`
              : "Undo failed: network error.";
      return;
    }
    /* The same refill a cancel gets: the text merges above a typed draft, the
     * attachments come back as chips in the upload's own shape (the server
     * sends it, accounting included) — as many as the composer's cap allows;
     * the rest stay on the server, unlinked, and the notice says so. */
    const dropped = [...(result.dropped ?? []), ...dropRevertedChips(result.files)];
    const back = result.attachments.filter(
      (item) =>
        !attachments.some((kept) => kept.id === item.id) && !dropped.some((gone) => gone.id === item.id),
    );
    const room = Math.max(0, MAX_ATTACHMENTS - attachments.length);
    const kept = back.slice(0, room);
    if (kept.length > 0) attachments = [...kept, ...attachments];
    if (user !== undefined && user.content !== "" && !automatic) {
      draft = draft.trim() === "" ? user.content : `${user.content}\n${draft}`;
    }
    sendError = null;
    const base = returns ? UNDONE_NOTICE : UNDONE_BARE_NOTICE;
    const undone =
      back.length > kept.length
        ? `${base} ${back.length - kept.length} of its attachments did not fit beside the ones you had attached.`
        : base;
    const mailDone = undoMailSentences(undoMail, chats, true, knownMail(), automatic);
    const undoneParts = noticeOf(withFileParts(undone, result.files, false));
    cancelNotice = withDropped(
      mailDone === "" ? undoneParts : noticeOf(joinNotice(undoneParts, mailDone)),
      dropped,
    );
    noteFiles(result.files);
    await resyncMessages();
    /* The Undo button went with the turn; the message is in the composer. */
    focusComposer(true);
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
  /* Past a tool step, a wait is the reply continuing: the wait line and the
   * indicator say so. */
  const continuing = $derived(
    live !== null && (live.stepCount !== null || (live.waiting?.step ?? 0) >= 2),
  );
  const waitLine = $derived.by((): string | null => {
    if (live === null || live.waiting === null) return null;
    return (continuing ? CONTINUE_WAIT[live.waiting.code] : undefined) ?? live.waiting.detail;
  });
  const waitShort = $derived(continuing ? "Waiting to continue…" : "Waiting to send…");
  /* Once a chip is on screen the wait line is drawn under the steps, above
   * the indicator, where it can be seen; before, at the reply's top. */
  const waitBelow = $derived(
    live !== null && live.steps.some((step) => step.revealed && step.calls.length > 0),
  );
  const liveShown = $derived(
    live !== null && (live.waiting !== null || live.notices.length > 0 || live.steps.some(stepVisible)),
  );
  /* Rows the live view is replaying (a detail read mid-turn can hold a
   * stored step the stream replays too) are drawn once, live. Call ids are
   * unique only within a turn, so they match the running turn's rows alone:
   * a fresh send's turn has none here (its message is the pending bubble);
   * one attached to is the last turn. */
  const replaying = $derived.by((): Set<string> => {
    const ids = new Set<string>();
    if (live === null) return ids;
    const callIds = new Set<string>();
    for (const step of live.steps) {
      for (const call of step.calls) {
        callIds.add(call.callId);
        if (call.result !== null) ids.add(call.result.rowId);
      }
    }
    const turn = pendingUser === null ? lastTurn(messages) : null;
    if (turn === null) return ids;
    for (const row of messages.slice(turn.startIndex + 1)) {
      if (row.role === "tool" && callIds.has(row.tool_call_id ?? "")) ids.add(row.id);
      if (row.tool_calls?.some((call) => callIds.has(call.id))) ids.add(row.id);
    }
    return ids;
  });
  const visible = $derived(messages.filter((row) => !replaying.has(row.id)));
  const items = $derived(transcriptItems(visible));
  /* The files each stored turn changed, for the callout at the top of its
   * reply (above its fold), by the fold's key; `last` is the turn's last
   * row, which Undo names when it would take the turn back. */
  type ChangedEntry = { files: TurnFile[]; fold: string; last: string };
  const changedFiles = $derived.by((): Map<string, ChangedEntry> => {
    const byFold = new Map<string, ChangedEntry>();
    for (const turn of groupTranscript(visible)) {
      const files = turnFiles(turn.steps);
      const last = turn.rows.at(-1);
      if (files.length === 0 || last === undefined) continue;
      byFold.set(foldKey(turn), { files, fold: foldKey(turn), last: last.id });
    }
    return byFold;
  });
  /* The changes each stored turn proposed, for the callout at the top of
   * its reply, by its fold's key, with the turn Apply all names. */
  type ProposedEntry = { turnId: string; items: ReturnType<typeof turnProposals> };
  const proposedAt = $derived.by((): Map<string, ProposedEntry> => {
    const byFold = new Map<string, ProposedEntry>();
    for (const turn of groupTranscript(visible)) {
      const items = turnProposals(turn.steps);
      const turnId = items[0]?.row.turn_id ?? turn.user?.id ?? null;
      if (items.length > 0 && turnId !== null) byFold.set(foldKey(turn), { turnId, items });
    }
    return byFold;
  });
  /* The open proposals of the latest replies that proposed any are read,
   * so one that can't apply is never counted as waiting (the transcript
   * says only whether each was applied). */
  $effect(() => {
    if (!loaded || projectId === null || generating) return;
    const refs = [...proposedAt.values()]
      .slice(-PROPOSALS_CHECKED_REPLIES)
      .flatMap((entry) => entry.items)
      .filter((item) => !proposals.closed(item.proposal, item.row.change ?? null))
      .slice(-PROPOSALS_CHECKED_MAX)
      .map((item) => item.proposal);
    if (refs.length > 0) void proposals.check(refs);
  });
  /* The line under each stored reply with proposals still open, by where
   * its reply is drawn. */
  const unappliedAt = $derived.by((): Map<string, string> => {
    const byReply = new Map<string, string>();
    if (projectId === null) return byReply;
    for (const turn of groupTranscript(visible)) {
      const items = turnProposals(turn.steps);
      if (items.length === 0 || sweptFold === foldKey(turn)) continue;
      const applied = items.filter((item) => proposals.appliedOf(item.proposal, item.row.change ?? null) !== null).length;
      const open = items.filter((item) => !proposals.closed(item.proposal, item.row.change ?? null)).length;
      const line = unappliedLine(items.length, applied, open);
      if (line !== "") byReply.set(replyKey(turn), line);
    }
    return byReply;
  });
  /* The replies whose every proposal has been applied: their kept end no
   * longer says the changes are kept for you to apply. */
  const allAppliedAt = $derived.by((): Set<string> => {
    const keys = new Set<string>();
    for (const turn of groupTranscript(visible)) {
      const items = turnProposals(turn.steps);
      if (items.length > 0 && items.every((item) => proposals.appliedOf(item.proposal, item.row.change ?? null) !== null)) {
        keys.add(replyKey(turn));
      }
    }
    return keys;
  });
  /* The turn still running here, whose proposals wait for it to land. */
  const runningTurn = $derived(
    generating && generatingKind === "send" && pendingUser === null ? (lastTurn(messages)?.start.id ?? null) : null,
  );
  /* The running reply's files so far, for its callout. */
  const liveFiles = $derived(
    live === null ? [] : liveFileLines(live.steps.filter((step) => step.revealed).flatMap((step) => step.calls)),
  );
  /* What each stored turn did with the questions it answered, for the
   * line under its reply: by its answer's id, or its fold's key. */
  type Answered = { answers: MailPiece[]; carried: MailPiece[]; leftWaiting: MailPiece[] | null };
  const answeredAt = $derived.by((): Map<string, Answered> => {
    const byRow = new Map<string, Answered>();
    if (projectId === null) return byRow;
    for (const turn of groupTranscript(visible)) {
      const start = turn.user;
      if (start === null || (turn.final === null && turn.steps.length === 0)) continue;
      const answers = Array.isArray(start.answers) ? start.answers : [];
      const carried = (start.mail ?? []).filter((piece) => piece.kind === "request");
      const leftWaiting = Array.isArray(start.left_waiting) ? start.left_waiting : null;
      if (answers.length === 0 && carried.length === 0 && (leftWaiting?.length ?? 0) === 0) continue;
      byRow.set(replyKey(turn), { answers, carried, leftWaiting });
    }
    return byRow;
  });
  const lastLiveIndex = $derived(live === null ? -1 : live.steps.length - 1);
  const toolsNotice = $derived.by((): string | null => {
    if (toolsChanged === null || toolsChanged === toolsNoticeDismissed) return null;
    if (toolsChanged === "gained") {
      const names = (chatTools ?? []).map((tool) => tool.function.name);
      if (names.includes(SEND_MESSAGE)) return TOOLS_GAINED_MESSAGING_NOTICE;
      if (names.some((name) => isWriteTool(name))) return TOOLS_GAINED_WRITES_NOTICE;
    }
    return TOOLS_CHANGED_NOTICE[toolsChanged] ?? null;
  });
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
  /* A project chat saves files into its project and attaches them here. */
  const projectAttach = $derived<ProjectAttach | null>(
    loaded && projectId !== null ? { projectId, target: { conversation_id: id } } : null,
  );
  /* A project chat's @ picker: the project's chats, less this one, and
   * whether this chat's tools can message them at all. */
  const mentionContext = $derived<MentionContext | null>(
    projectId === null
      ? null
      : { chats, failed: chatsFailed, self: id, messaging: messagingOf(chatTools), refresh: onrefreshchats },
  );
  /* What waits for the next message; not shown while a send runs (it took
   * them, and the refetch at its end says what is left). */
  const waitingShown = $derived(generating && generatingKind === "send" ? [] : waitingMail);
  /* The questions to answer here, a dismissed one kept marked, less what
   * this page's send in flight answers. */
  const inboxShown = $derived.by((): MailPiece[] => {
    const local = new Map(dismissedHere.map((piece) => [piece.id, piece]));
    const served = inbox.map((piece) => local.get(piece.id) ?? piece);
    const kept = dismissedHere.filter((piece) => !inbox.some((item) => item.id === piece.id));
    const all = byArrival([...served, ...kept]);
    return generating && generatingKind === "send" ? all.filter((piece) => !carryOut.includes(piece.id)) : all;
  });
  const answeringShown = $derived(
    generating && generatingKind === "send"
      ? answering.filter((entry) => !carryOut.includes(entry.request.id))
      : answering,
  );
  /* Answering can't start now: a reply runs, or the model is down. */
  const answerBusy = $derived(!loaded || generating || composerDisabled);
  /* Said once under what waits, where the model could otherwise change
   * files: of the chat, when it holds another chat's words, else when they
   * wait to go with the next message. */
  const relayedSoon = $derived(
    waitingShown.length > 0 || inboxShown.some(answerable) || answersArrived(answeringShown).length > 0,
  );
  const relayedHint = $derived(
    !chatWrites ? null : relayedContext ? RELAYED_CONTEXT_HINT : relayedSoon ? RELAYED_SOON_HINT : null,
  );

  /* What waits here, from a detail: messages for the next message, the
   * questions to answer, and the ones this chat is answering. A strip for a
   * question no longer offered goes. */
  function applyWaiting(detail: ConversationDetail): void {
    waitingMail = Array.isArray(detail.waiting_mail) ? detail.waiting_mail : [];
    inbox = Array.isArray(detail.inbox) ? detail.inbox : [];
    answering = Array.isArray(detail.answering) ? detail.answering : [];
    autoWaiting = detail.automatic;
    if (noteTarget !== null && !offered(noteTarget.id)) noteTarget = null;
  }

  /* The third wait line: an automatic reply for this chat waits for another
   * to finish, in the project or elsewhere on the server, or while the
   * server holds every one. Live from the feed (the project has replies
   * queued and why), naming what waits here to start it: a question with
   * nothing holding it back, else an answer to one of this chat's; the
   * detail's word when the feed has none. */
  const autoWait = $derived.by((): string | null => {
    if (projectId === null || generating || autoWaiting === null) return null;
    const project = activity.projects[projectId];
    const cause = activity.ready
      ? project !== undefined && project.queued > 0 && project.auto_paused === null && project.running?.chat !== id
        ? project.cause
        : null
      : waitCause(autoWaiting?.cause);
    if (cause === null) return null;
    const next = autoWaiting?.next ?? null;
    if (next?.from != null) {
      return autoWaitSubject(next.from, next.kind === "answer" ? "answer" : "question", cause);
    }
    const paused = new Set((project?.paused ?? []).map((chain) => chain.chain));
    const free = (piece: MailPiece) => piece.hold == null && (piece.chain_id == null || !paused.has(piece.chain_id));
    const question = inbox.find((piece) => answerable(piece) && free(piece));
    if (question !== undefined) return autoWaitSubject(question.from, "question", cause);
    const answer = waitingMail.find((piece) => piece.kind === "answer" && free(piece));
    if (answer !== undefined) return autoWaitSubject(answer.from, "answer", cause);
    return null;
  });

  function autoWaitSubject(from: MailParty | null, what: "question" | "answer", cause: WaitCause): string {
    return autoWaitLine(`${possessive(nameText(partyName(from, chats)))} ${what}`, cause);
  }

  /* A question the next message can still answer: waiting here, or one
   * this chat is answering. */
  function offered(mailId: string): boolean {
    return (
      inbox.some((piece) => piece.id === mailId && answerable(piece)) ||
      answering.some((entry) => entry.request.id === mailId)
    );
  }

  /* What a send answering `mailId` carries, for the pending bubble: the
   * question, or what arrived for one this chat is answering. */
  function carriedFor(mailId: string): MailPiece[] {
    const piece = inbox.find((item) => item.id === mailId);
    if (piece !== undefined) return [piece];
    return answering.find((entry) => entry.request.id === mailId)?.closing ?? [];
  }

  function askerName(mailId: string): string[] {
    const piece =
      inbox.find((item) => item.id === mailId) ?? answering.find((entry) => entry.request.id === mailId)?.request;
    return piece === undefined ? [] : [nameText(partyName(piece.from, chats))];
  }

  /* What Undo's sentences may name from this page: a question it knows by
   * id, and the question a carried answer closed (a question this chat
   * sent for one it is answering). */
  function knownMail(): {
    questionOf: (mailId: string) => MailPiece | undefined;
    closingOf: (piece: MailPiece) => MailPiece | undefined;
  } {
    const asked = askedFor(messages);
    return {
      questionOf: (mailId) =>
        answering.find((entry) => entry.request.id === mailId)?.request ??
        inbox.find((piece) => piece.id === mailId) ??
        [...asked.values()].find((question) => question.id === mailId),
      closingOf: (piece) => (piece.request_id == null ? undefined : asked.get(piece.request_id)),
    };
  }

  /* A refused send's words when what its question needs doesn't fit: whose
   * question, and whether it carried what arrived for one being answered. */
  function answeringFit(carry: readonly string[]): { asker: string | null; arrived: boolean | null } {
    if (carry.length !== 1) return { asker: null, arrived: null };
    const arrived = answering.some((entry) => entry.request.id === carry[0])
      ? true
      : inbox.some((piece) => piece.id === carry[0])
        ? false
        : null;
    return { asker: askerName(carry[0])[0] ?? null, arrived };
  }

  /* Oldest first, as the server carries them. */
  function byArrival(pieces: MailPiece[]): MailPiece[] {
    const at = (piece: MailPiece) => piece.queued_at ?? piece.created_at;
    return [...pieces].sort((a, b) => (at(a) < at(b) ? -1 : at(a) > at(b) ? 1 : a.number - b.number));
  }

  /* Answer: a reply with nothing typed carries the question and goes back
   * as its answer; what is in the composer stays there. */
  function answerNow(piece: MailPiece): void {
    if (answerBusy) return;
    const hadFocus = focusInWaiting();
    void sendContent("", [], [], { carry: [piece.id], keepDraft: true });
    answeringStarted(hadFocus);
  }

  /* Send now on the "answers have arrived" line. */
  function sendArrived(entry: AnsweringRequest): void {
    if (answerBusy) return;
    const hadFocus = focusInWaiting();
    void sendContent("", [], [], { carry: [entry.request.id], keepDraft: true });
    answeringStarted(hadFocus);
  }

  /* Send now on the waiting line: what waits, with nothing typed. */
  function sendWaitingNow(): void {
    if (answerBusy) return;
    const hadFocus = focusInWaiting();
    void sendContent("", [], [], { keepDraft: true });
    answeringStarted(hadFocus);
  }

  /* Answer with a note…: the composer's next message answers it. */
  function answerWithNote(target: NoteTarget): void {
    noteTarget = target;
    focusComposer(true);
  }

  function cancelNote(): void {
    noteTarget = null;
    focusComposer(true);
  }

  /* Dismiss landed: the question stays, marked, until a message lands. */
  function questionDismissed(piece: MailPiece): void {
    dismissedHere = [...dismissedHere.filter((item) => item.id !== piece.id), piece];
    inbox = inbox.map((item) => (item.id === piece.id ? piece : item));
    if (noteTarget?.id === piece.id) noteTarget = null;
    onupdated();
  }

  /* Don't send landed: it waits no more, and the meter and Compact's plan
   * no longer count it (the detail's figures, fetched afresh). */
  function mailDismissed(piece: MailPiece): void {
    waitingMail = waitingMail.filter((item) => item.id !== piece.id);
    void refreshWaiting();
  }

  /* What waits and what it weighs, from a fresh detail; never over a
   * generation begun or ended meanwhile (its own refetch says). */
  async function refreshWaiting(): Promise<boolean> {
    const seq = generationSeq;
    try {
      const detail = await reread();
      if (disposed || generating || seq !== generationSeq) return true;
      applyWaiting(detail);
      context = detail.context ?? null;
      compactPlan = detail.compact ?? null;
      return true;
    } catch {
      /* the figures stay as they were until the next refetch */
      return false;
    }
  }

  /* The feed's marks of this chat: the waiting line read again when its
   * counts changed, then what arrived. */
  async function caughtUp(marks: { unread: boolean; waiting_requests: number; waiting_answers: number }): Promise<void> {
    const counts = `${marks.waiting_requests}/${marks.waiting_answers}`;
    if (feedWaiting === null && counts === "0/0" && waitingMail.length === 0 && inbox.length === 0) {
      feedWaiting = counts; // as the page shows it
    }
    if (counts !== feedWaiting) {
      const before = feedWaiting;
      feedWaiting = counts;
      if (loaded && !generating && !(await refreshWaiting())) {
        if (feedWaiting === counts) feedWaiting = before;
        return;
      }
    }
    if (marks.unread) await lookAgain();
  }

  /* Server-synced draft + composer prefs, one debounced ~1s PUT (M1.5: the
   * toggles ride the same request) so keystrokes never map 1:1 to requests.
   * A save that fails is tried again, the text kept in this browser until
   * one lands. Paused while generating: the send owns the draft column then,
   * and a stale PUT could race — and wipe — a rollback's draft write-back;
   * the pause ending re-runs this and saves any pending diff (e.g. a toggle
   * flipped just before send). One PUT at a time: each names the draft the
   * one before it left (`seen`). */
  $effect(() => {
    void draftTick;
    const value = draft;
    const prefs = JSON.stringify(togglesToPrefs(toggles, reasoningLevel));
    if (!loaded || (generating && automaticHold === null && !draftKept)) return;
    if (value === lastSavedDraft && prefs === lastSavedPrefs) {
      if (keptHere && !keptForOff) forgetKept();
      return;
    }
    const timer = setTimeout(() => {
      if (value === lastSavedDraft && prefs === lastSavedPrefs) return; // a flush beat the timer
      if (draftPut !== null) return; // looked at again once it settles
      if (longerThan(value, draftMax)) keepTooLong(value);
      else void putDraft(value, false, lastSavedDraft);
    }, 1000);
    return () => clearTimeout(timer);
  });

  function saveAgain(): void {
    draftTick += 1;
  }

  /* The browser drops a keepalive request whose body is over 64 KiB. */
  const KEEPALIVE_MAX_BYTES = 60_000;

  /* Flush a not-yet-debounced draft save. NOT in the $effect teardown — that
   * runs on every keystroke and would defeat the debounce; only unmount and
   * tab-hide call this; the fetch itself survives unmount. True when there
   * was nothing to save: an unchanged draft is never PUT, so it cannot
   * overwrite one saved from another device. */
  function flushDraft(hiding = false): boolean {
    if (!loaded || (generating && automaticHold === null && sendId !== null && !draftKept)) return false;
    const value = draft;
    const prefsObj = togglesToPrefs(toggles, reasoningLevel);
    const prefs = JSON.stringify(prefsObj);
    if (value === lastSavedDraft && prefs === lastSavedPrefs) return true;
    if (longerThan(value, draftMax)) {
      keepTooLong(value);
      return false;
    }
    const before = draftPut;
    if (!hiding) {
      if (before === null) void putDraft(value, false, lastSavedDraft);
      else if (before.value !== value || before.prefs !== prefs) {
        void before.landed.then((ok) => putDraft(value, false, ok ? before.value : before.before));
      }
      return false;
    }
    /* The page may be gone before anything answers. Which of two PUTs on
     * their way lands first isn't known, and `seen` as long as the draft
     * may take the body past what the browser sends on: the last writer
     * wins then. */
    const bytes = (seen: string | undefined): number =>
      new TextEncoder().encode(JSON.stringify({ draft: value, composer_prefs: prefsObj, seen })).length;
    let seen = before === null ? lastSavedDraft : undefined;
    if (seen !== undefined && bytes(seen) > KEEPALIVE_MAX_BYTES) seen = undefined;
    const fits = bytes(seen) <= KEEPALIVE_MAX_BYTES;
    if (!fits || !navigator.onLine || before !== null) void keepHere(value, lastSavedDraft);
    void putDraft(value, fits, seen);
    return false;
  }

  function putDraft(value: string, keepalive: boolean, seen: string | undefined): Promise<void> {
    const prefsObj = togglesToPrefs(toggles, reasoningLevel);
    const prefs = JSON.stringify(prefsObj);
    const epoch = draftEpoch;
    const before = lastSavedDraft;
    const limit = new AbortController();
    const limitTimer = setTimeout(() => limit.abort(), DRAFT_PUT_LIMIT_MS);
    const request = saveDraft(id, value, {
      keepalive,
      prefs: prefsObj,
      signal: limit.signal,
      ...(seen === undefined ? {} : { seen }),
    }).finally(() => clearTimeout(limitTimer));
    const entry = { value, prefs, before, landed: request.then(() => true, () => false) };
    draftPut = entry;
    return request.then(
      () => {
        if (draftPut === entry) draftPut = null;
        if (epoch !== draftEpoch) return;
        lastSavedDraft = value;
        lastSavedPrefs = prefs;
        unheardDrafts = [];
        draftRetryMs = 0;
        if (draftRetryTimer !== null) clearTimeout(draftRetryTimer);
        draftRetryTimer = null;
        if (keptHere && draft === value) forgetKept();
        saveAgain();
      },
      (cause: unknown) => {
        if (draftPut === entry) draftPut = null;
        draftRefused(cause, value, seen ?? before, epoch === draftEpoch);
      },
    );
  }

  /* `current`: no send has taken the draft over since. */
  function draftRefused(cause: unknown, value: string, seen: string, current: boolean): void {
    const theirs = draftChangedTo(cause);
    if (theirs !== null) {
      if (!current) return;
      if (unheardDrafts.includes(theirs)) seen = theirs;
      if (disposed) {
        const merged = mergeDrafts(seen, theirs, value);
        void saveDraft(id, merged, { seen: theirs }).catch(() => void keepHere(merged, theirs));
        return;
      }
      draft = mergeDrafts(seen, theirs, draft);
      lastSavedDraft = theirs;
      saveAgain();
      return;
    }
    if (isProjectModeOff(cause)) {
      keepUnsent(cause, value);
      return;
    }
    if (!current) return;
    const status = cause instanceof ApiError ? cause.status : null;
    if (status === null || status >= 500) unheardDrafts = [...unheardDrafts, value].slice(-5);
    if (status === 404) forgetKept(); // the chat is gone
    if (status === 404 || status === 423) return; // locked: its text goes with the key
    if (status === 413) {
      keepTooLong(value);
      return;
    }
    void keepHere(value, seen);
    if (disposed || (status !== null && status !== 429 && status < 500)) return;
    draftRetryMs = Math.min(Math.max(draftRetryMs * 2, 2000), 60_000);
    if (draftRetryTimer !== null) clearTimeout(draftRetryTimer);
    draftRetryTimer = setTimeout(saveAgain, draftRetryMs);
  }

  /* Back on the tab, or told that something arrived: what another device or
   * an automatic reply did meanwhile is read first, and only then is the
   * chat reported seen, so nothing counts as seen that isn't shown. */
  let looking = false;
  let lookOnceMore = false;
  async function lookAgain(): Promise<void> {
    if (disposed || !loaded || document.visibilityState === "hidden") return;
    if (generating || undoBusy) {
      reportSeen();
      return;
    }
    if (looking) {
      lookOnceMore = true;
      return;
    }
    looking = true;
    const [epoch, seen] = [draftEpoch, lastSavedDraft];
    try {
      const { draft: theirs, latest } = await api.conversations.draft(id);
      if (disposed) return;
      if (!generating) {
        if (epoch === draftEpoch && draftPut === null && lastSavedDraft === seen) takeNewerDraft(theirs);
        if (latest !== undefined && latest !== (messages.at(-1)?.id ?? null)) {
          if ((await followFromFeed()) !== "read") return; // reported there, or not read
        }
      }
      reportSeen();
    } catch {
      /* not seen: asked again at the next return or event */
    } finally {
      looking = false;
      if (lookOnceMore) {
        lookOnceMore = false;
        void lookAgain();
      }
    }
  }

  /* Another device may have gone on with the draft while this one shows it
   * unchanged. Cleared there, on purpose or sent: what shows here stays. An
   * edit here is brought together with theirs by its own save. */
  function takeNewerDraft(theirs: string | null): void {
    if (theirs === null || theirs === lastSavedDraft || draft !== lastSavedDraft) return;
    draft = theirs;
    lastSavedDraft = theirs;
  }

  /* What the server holds of this page's draft once a PUT on its way has
   * settled; waited for at most DRAFT_PUT_WAIT_MS, so a stalled one never
   * holds Send. Past that, LATE: the send names the last save that landed. */
  async function draftSeenBy(put: NonNullable<typeof draftPut>): Promise<string | typeof LATE> {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const late = new Promise<typeof LATE>((resolve) => {
      timer = setTimeout(() => resolve(LATE), DRAFT_PUT_WAIT_MS);
    });
    const landed = await Promise.race([put.landed, late]);
    clearTimeout(timer);
    if (landed === LATE) return LATE;
    return landed ? put.value : put.before;
  }

  /* A PUT the send didn't wait for may land on either side of it, and the
   * server then holds its text, which the send's clear didn't match: once it
   * lands it counts as saved, so the composer is saved over it when the
   * reply ends, and a rollback's merge is not taken verbatim. */
  function lateDraftPut(put: NonNullable<typeof draftPut>): void {
    const epoch = draftEpoch;
    void put.landed.then((ok) => {
      if (ok && epoch === draftEpoch) lastSavedDraft = put.value;
    });
  }

  /* Project Mode turned off under a project chat: the server refuses the
   * draft too, and the page is about to become the off page. The text is
   * kept in this browser (uid-scoped) with the names of the files it had
   * attached (the chips themselves are not kept), and put back when the
   * chat opens again. */
  function plainKey(): string {
    return `bungalow.plain.${id}`;
  }

  /* The message at the reading line keeps its place across the switch. */
  async function togglePlain(): Promise<void> {
    const el = scroller;
    let keep: { node: HTMLElement; top: number } | null = null;
    if (el !== undefined && !atBottom) {
      const line = el.getBoundingClientRect().top + Math.min(40, el.clientHeight / 4);
      const node = [...el.querySelectorAll<HTMLElement>("[data-message-id]")].find(
        (candidate) => candidate.getBoundingClientRect().bottom > line,
      );
      if (node !== undefined) keep = { node, top: viewTop(el, node) };
    }
    plainText = !plainText;
    void writeScopedItem(plainKey(), plainText ? "1" : null);
    await tick();
    if (el !== undefined && keep !== null && keep.node.isConnected) {
      el.scrollTop += viewTop(el, keep.node) - keep.top;
      noteScroll(el);
    }
  }

  function unsentKey(): string {
    return `bungalow.unsent.${id}`;
  }

  function keepUnsent(cause: unknown, value: string): void {
    if (!isProjectModeOff(cause)) return;
    keptForOff = true;
    void keepHere(value, lastSavedDraft);
  }

  /* The draft in this browser, with the saved one it was typed on. False
   * when that is this tab's memory alone: an encrypted project's text never
   * reaches the browser's storage, and storage may be full or off. */
  async function keepHere(value: string, seen: string): Promise<boolean> {
    const files = attachments.map((attachment) => baseName(attachment.filename));
    if (value.trim() === "" && files.length === 0) {
      forgetKept();
      return true;
    }
    keptHere = true;
    const kept: KeptDraft = {
      text: value,
      files,
      seen,
      ...(unheardDrafts.length > 0 ? { sent: unheardDrafts } : {}),
      at: serverNow(),
      project: projectId,
    };
    const text = JSON.stringify(kept);
    if (encrypted === false && (await writeScopedItem(unsentKey(), text))) return true;
    holdUnsent(unsentKey(), projectId ?? "", text);
    return false;
  }

  function forgetKept(): void {
    keptHere = false;
    keptForOff = false;
    tooLongNotice = null;
    holdUnsent(unsentKey(), projectId ?? "", null);
    void writeScopedItem(unsentKey(), null);
  }

  async function keepTooLong(value: string): Promise<void> {
    const stored = await keepHere(value, lastSavedDraft);
    if (!keptHere) return;
    const most = Number.isFinite(draftMax) ? ` (${draftMax.toLocaleString("en-US")} characters)` : "";
    tooLongNotice =
      `Too long to save as a draft${most}. ` +
      (stored ? "It is kept in this browser only." : "It is kept only until you reload or close this page.");
  }

  /* Tab close / phone lock don't unmount the component; keepalive lets the
   * flush outlive the page. */
  function onHidden(): void {
    if (document.visibilityState === "hidden") flushDraft(true);
    else if (loaded) {
      saveAgain();
      void lookAgain();
      if (generating) setTimeout(() => silence?.endIfSilent(RETURN_SILENT_MS), 1500);
    }
  }

  /* The composer's Send; with a strip up, the message answers its question. */
  function send() {
    void sendContent(draft, attachments, carriedStubs, noteTarget === null ? {} : { note: noteTarget });
  }

  /* `attached`: the composer's uploads riding this send; `stubIds`: ids
   * without metadata — the new-chat composer's uploads on the first send,
   * `carriedStubs` after a rollback. Empty content is allowed only with
   * something attached, messages from other chats waiting to go with it, or
   * a question it answers — the server enforces the same rule. `carry`:
   * the questions it answers; `note`: the strip it was sent under (the send
   * answers that question, and a send taken back puts the strip back while
   * the question still waits); `keepDraft`: Answer and Send now leave what
   * is typed in the composer. */
  async function sendContent(
    content: string,
    attached: UploadResult[] = [],
    stubIds: string[] = [],
    options: { carry?: string[]; note?: NoteTarget; keepDraft?: boolean; regenerate?: RegenerateTarget } = {},
  ) {
    content = content.trim();
    const note = options.note ?? null;
    const regenerate = options.regenerate ?? null;
    const carry = note !== null ? [note.id] : (options.carry ?? []);
    const attachmentIds = [...attached.map((item) => item.id), ...stubIds];
    if (
      (regenerate === null &&
        content === "" &&
        attachmentIds.length === 0 &&
        waitingMail.length === 0 &&
        carry.length === 0) ||
      generating
    ) {
      return;
    }
    regenerating = regenerate;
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
    /* Answer and Send now take nothing from the composer: its draft goes on
     * being saved while the reply runs, and the server leaves it alone. */
    draftKept = options.keepDraft === true && regenerate === null;
    const savedBefore = lastSavedDraft;
    const putBefore = draftKept ? null : draftPut;
    if (!options.keepDraft) draft = "";
    if (!draftKept) {
      draftPut = null;
      draftEpoch += 1;
      /* The send clears the server-side draft itself; without this the unmount
       * flush would PUT a stale "" that can race — and wipe — the rollback's
       * draft write-back. A Regenerate's composer text is saved again once
       * the reply ends. */
      lastSavedDraft = "";
    }
    const sent = [...attached];
    attachments = attachments.filter((item) => !sent.some((s) => s.id === item.id));
    pendingShown = sent;
    pendingStubs = [...stubIds];
    const carried = carry.flatMap((mailId) => carriedFor(mailId));
    pendingMail = regenerate !== null ? [] : byArrival([...carried, ...waitingMail]);
    ridingMail = regenerate !== null ? [] : [...waitingMail];
    carryNames = carry.flatMap((mailId) => askerName(mailId));
    carryOut = carry;
    /* A send from under the strip answers its question; Answer and Send now
     * leave a strip for another question (and the text under it) alone. */
    if (note !== null || (noteTarget !== null && carry.includes(noteTarget.id))) noteTarget = null;
    sendLanded = false;
    carriedStubs = carriedStubs.filter((stubId) => !stubIds.includes(stubId));
    sendError = null;
    cancelNotice = null;
    earlierNotice = null;
    overflowNotice = null;
    compactNotice = null;
    pendingUser = content;
    liveReasoningOpen = []; // a new reply's strips start collapsed
    generatingSince = serverNow();
    generatingKind = "send";
    generating = true;
    sendId = newSendId();
    lastFrameId = null;
    let draftSeen = savedBefore;
    if (putBefore !== null) {
      const waited = await draftSeenBy(putBefore);
      if (waited === LATE) lateDraftPut(putBefore);
      draftSeen = waited === LATE ? putBefore.before : waited;
    }
    /* Its take-back and its send leave what the server holds as it was. */
    if (regenerate !== null) lastSavedDraft = draftSeen;
    posting = true;
    try {
      if (snapshot.stream) {
        live = freshLive(true);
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
                carry,
                ...(sendId !== null ? { send_id: sendId } : {}),
                ...(draftKept ? { keep_draft: true } : { draft_seen: draftSeen }),
                ...(regenerating !== null ? { regenerate: regenerating } : {}),
              },
              controller.signal,
              heard,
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
        await sendBuffered(content, attachmentIds, snapshot, carry, draftSeen);
      }
    } catch (failure) {
      posting = false;
      let cause = failure;
      if (disposed) {
        await keepOrphan(cause, content, regenerate !== null);
        return;
      }
      if (saysNothing(cause)) {
        const state = await askAfter(sendId);
        if (state !== "back") {
          /* It is there, or was: followed to its end, whatever that is. */
          if (state === "running") sentWaiting = false;
          await watchLive(content, snapshot.stream);
          return;
        }
        if (disposed) {
          await keepOrphan(cause, content, regenerate !== null);
          return;
        }
        if (regenerate !== null || (await draftHolds(content))) {
          await refreshAfterMiss();
          sendError = describeSendError(cause);
          return;
        }
        if (isAlreadySent(cause)) cause = new TypeError("network error");
      }
      if (regenerate !== null && earlierOf(cause) === null) {
        /* Refused before its take-back: the reply is still there. */
        pendingUser = null;
        live = null;
        dropPendingAttachments();
        await resyncMessages();
        regenerateRefused(cause);
        return;
      }
      /* Pre-stream and buffered-send failures: nothing (or nothing lasting)
       * persisted server-side; the draft returns to the composer (in front of
       * anything typed meanwhile). */
      if (tooEarlyShown()) cancelNotice = null;
      const hadFocus = removalHadFocus || liveHasFocus();
      removalHadFocus = false;
      pendingUser = null;
      live = null;
      if (!draftKept) lastSavedDraft = draftSeen;
      /* A buffered refusal whose rollback couldn't take the reply's file
       * changes back: the message is still stored, attachments and all. */
      const pending = filesPendingOf(cause);
      if (!pending && content !== "") draft = draft.trim() === "" ? content : `${content}\n${draft}`;
      /* The pre-flight took back an earlier unfinished reply before this
       * refusal: said on its own, with the chips its deleted files took. */
      const earlier = earlierOf(cause);
      const earlierChips = earlier === null ? [] : showEarlier(earlier);
      const dropped = [...droppedOf(cause), ...dropRevertedChips(filesOf(cause))];
      noteFiles(filesOf(cause));
      if (pending) {
        dropPendingAttachments();
      } else if (
        cause instanceof ApiError &&
        cause.status === 404 &&
        attachmentIds.length > 0 &&
        !earlierChips.some((chip) => attachmentIds.includes(chip.id))
      ) {
        /* The server no longer has an upload this send named (janitor-
         * expired, or a concurrent send claimed it): restoring the chip
         * would loop the user into resending a dead id. The text still
         * returns above; the notice carries the server's detail. When the
         * dead chip is one the earlier reply's revert deleted, only it goes. */
        dropPendingAttachments();
      } else {
        restoreAttachments(dropped);
      }
      focusComposer(hadFocus);
      if (isProjectModeOff(cause)) {
        /* The page is turning into the off page: the message is kept in
         * this browser, as the draft would be. */
        keepUnsent(cause, draft);
        if (disposed) return;
      }
      if (earlier !== null) await resyncMessages();
      if (isMailUnavailable(cause)) {
        /* The notes it was to carry went meanwhile, and it had nothing
         * else: nothing was written. What waits now is refetched. */
        cancelNotice = MAIL_UNAVAILABLE_NOTICE;
        await resyncMessages();
        return;
      }
      if (isRequestUnavailable(cause)) {
        /* The question it answered no longer waited: nothing was written. */
        cancelNotice = REQUEST_UNAVAILABLE_NOTICE;
        await resyncMessages();
        return;
      }
      const busy = automaticBusyOf(cause);
      if (busy !== null) {
        /* An automatic reply began here first: nothing was sent and the
         * message is back. Said, never a silent watch: the reply is followed
         * with its Stop, and Send waits greyed until it ends. */
        holdFromRefusal(busy);
        cancelNotice = busyRefusal(automaticHold?.for ?? null, chats, "send", content !== "" || attachmentIds.length > 0);
        await followRunning("fetch");
        return;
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
        await followRunning();
        return;
      }
      if (stopLanded && !(cause instanceof ApiError)) {
        /* A landed stop raced the settlement into a dropped connection; the
         * server rolled back to draft either way — report a stop, not an
         * error. A shaped refusal (overflow, unavailable) is still reported
         * as itself: it may have queued behind the confirm, and a landed stop
         * never arrives as an HTTP error. */
        cancelNotice = cancelledNotice(generatingKind, content !== "" || attachmentIds.length > 0);
        return;
      }
      const end = turnEndOf(cause);
      if (end !== null && isTurnEnd(end.error)) {
        await showTurnEnd(end, dropped);
        return;
      }
      if (isContextOverflow(cause) || isImagesOverBudget(cause) || mailDoesNotFitOf(cause) !== null) {
        /* The fit check (or, M8.10, the send budget) refused before
         * anything persisted: the numbers as a notice with the Compact
         * action instead of a raw error. It says nothing about
         * availability, so no probe. A send of waiting notes alone whose
         * first note doesn't fit is refused the same way. */
        const waiting = mailDoesNotFitOf(cause);
        overflowNotice = withDropped(
          waiting !== null && mailDoesNotFitAnswering(cause)
            ? mailDoesNotFit(waiting, answeringFit(carry))
            : describeSendError(cause),
          dropped,
        );
        return;
      }
      sendError = withDropped(noticeOf(withFileParts(describeSendError(cause), filesOf(cause), pending)), dropped);
      if (pending) await resyncMessages();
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
      posting = false;
      regenerating = null;
      generationEnded();
      carryOut = [];
      carryNames = [];
      ridingMail = [];
      if (sendLanded) {
        dismissedHere = [];
      } else if (note !== null && noteTarget === null && offered(note.id)) {
        /* Taken back, and the question still waits: the strip comes back
         * over the text it returned. */
        noteTarget = note;
      }
      if (refetchWaiting) {
        refetchWaiting = false;
        void refreshWaiting();
      }
      followLater();
    }
  }

  /* A failure that says nothing of the send: no answer, a proxy's own error,
   * or the browser's repeat of a POST that did arrive. */
  function saysNothing(cause: unknown): boolean {
    if (!(cause instanceof ApiError)) return true;
    if (isAlreadySent(cause)) return true;
    return [502, 503, 504].includes(cause.status) && !isOwnAnswer(cause);
  }

  /* The page was left while its send was on the way, and it came to nothing:
   * the message goes to the chat's draft, once it is known not to be in the
   * chat. A Regenerate's is in the draft already. */
  async function keepOrphan(cause: unknown, content: string, regenerated: boolean): Promise<void> {
    if (content === "" || regenerated) return;
    if (isProjectModeOff(cause)) {
      restoreAttachments();
      keepUnsent(cause, draft.trim() === "" ? content : `${content}\n${draft}`);
      return;
    }
    if (saysNothing(cause) && (await askAfter(sendId)) !== "back") return;
    try {
      const { draft: stored, composer_prefs } = await reread();
      if (stored !== null && holdsLines(stored, content)) return;
      const merged = stored === null || stored.trim() === "" ? content : `${content}\n${stored}`;
      try {
        await saveDraft(id, merged, { seen: stored ?? "", ...(composer_prefs != null ? { prefs: composer_prefs } : {}) });
      } catch (refusal) {
        if (!(refusal instanceof ApiError && [404, 423].includes(refusal.status))) await keepHere(merged, stored ?? "");
      }
    } catch {
      /* the chat is gone, or can't be read: there is nowhere to put it */
    }
  }

  /* What became of it, asked until the server answers: `back` (nothing of it
   * is in the chat), else it is running or has landed. Rows this page didn't
   * hold decide when the server no longer knows (it restarted): never the
   * text, which may have been sent before. */
  async function askAfter(asked: string | null): Promise<"running" | "landed" | "back"> {
    const known = new Set(messages.map((row) => row.id));
    for (let pause = 1000; ; pause = Math.min(pause * 2, 15_000)) {
      try {
        const state = asked === null ? "unknown" : await api.conversations.sendState(id, asked);
        sentWaiting = false;
        if (state !== "unknown") return state;
        const rows = (await reread()).messages;
        return rows.some((row) => row.role === "user" && row.origin !== "auto" && !known.has(row.id)) ? "landed" : "back";
      } catch (cause) {
        /* Gone, or Project Mode off: nothing of it can be there. Any other
         * refusal (signed out, locked, busy) says nothing of the send. */
        if (cause instanceof ApiError && [403, 404].includes(cause.status)) {
          sentWaiting = false;
          return "back";
        }
      }
      sentWaiting = true;
      await sleep(pause);
    }
  }

  /* The server put the message back in its draft already. */
  async function draftHolds(content: string): Promise<boolean> {
    try {
      const stored = (await reread()).draft;
      return content !== "" && stored !== null && holdsLines(stored, content);
    } catch {
      return false;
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
    carry: string[] = [],
    draftSeen = "",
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
          const after = live !== null ? lastFrameId : null;
          if (after === null) live = freshLive(false);
          const controller = new AbortController();
          activeAbort = controller;
          const outcome = await consume(reattachStream(id, controller.signal, after, heard), content, false, after, true);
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
        carry,
        ...(sendId !== null ? { send_id: sendId } : {}),
        ...(draftKept ? { keep_draft: true } : { draft_seen: draftSeen }),
        ...(regenerating !== null ? { regenerate: regenerating } : {}),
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
    if (disposed && failure === null) return;
    if (streamOutcome !== null) return; // the follower already settled the UI
    const landing = landingState();
    live = null;
    if (failure !== null) {
      if (!(failure instanceof ApiError) && followerSawEvent) {
        /* The JSON connection died but we saw the generation running — follow
         * it to its end instead of rolling back a send that is still alive
         * (still buffered: the toggle is off). */
        await watchLive(content, false);
        return;
      }
      removalHadFocus = landing.focusInLive;
      throw failure;
    }
    if (!draftKept && regenerating === null && keptHere) forgetKept();
    const settled = result as SendResult | SendCancelled;
    if (isSendCancelled(settled)) {
      /* The buffered twin of the cancelled event. */
      await applyCancelled(settled.draft, content, settled, landing.focusInLive);
      return;
    }
    if (stopRequested || stopRefused) cancelNotice = FINISHED_BEFORE_STOP_NOTICE;
    /* The whole turn: the message, its tool steps' rows, the answer (none
     * for a reply kept at its file change limit: it ends on its steps). */
    const answer = settled.assistant_message ?? null;
    messages.push(settled.user_message, ...(settled.step_messages ?? []), ...(answer === null ? [] : [answer]));
    sendLanded = true;
    if (pendingMail.length > 0 || carry.length > 0) {
      /* What it carried waits no more; the refetch after says what does. */
      const gone = new Set(pendingMail.map((piece) => piece.id));
      waitingMail = waitingMail.filter((piece) => !gone.has(piece.id));
      inbox = inbox.filter((piece) => !carry.includes(piece.id));
      answering = answering.filter((entry) => !carry.includes(entry.request.id));
      refetchWaiting = true;
    }
    landFold(messages, landing, settled.turn_id);
    if (answer !== null && answer.finish_reason !== null) finishReasons[answer.id] = answer.finish_reason;
    const earlier = earlierIn(settled.notices);
    if (earlier !== null) showEarlier(earlier);
    if (earlierTextBack) void resyncMessages();
    const lasting = turnNoticeTexts(settled.notices);
    const turn = lasting.length > 0 ? landedTurn(messages, settled.turn_id) : undefined;
    if (turn !== undefined) turnNotices[replyKey(turn)] = lasting;
    pendingUser = null;
    dropPendingAttachments();
    /* A completed send is proof of availability. */
    if (composerDisabled) availability = { available: true, reason: null };
    reportSeen();
    onupdated();
  }

  /* Stop, after a native confirm: POST …/cancel aborts the in-flight
   * generation. Success here is only the REQUEST landing; the settlement is
   * the distinct `cancelled` terminal event (or the buffered response's
   * cancelled shape) — until then the button stays "Stopping…". confirm()
   * blocks the page while the stream keeps arriving, so a terminal queued
   * meanwhile is handled before this request's answer: whichever terminal
   * lands reads `stopRequested` and words the outcome. */
  async function cancel() {
    if (!generating || cancelling || terminalSeen) return;
    if (!confirm(stopConfirmText())) return;
    if (!generating || terminalSeen) return;
    stopRequested = true;
    cancelling = true;
    /* Let what queued behind the dialog run first: an outcome that already
     * reached this page is worded without a POST that would otherwise cancel
     * whatever generation holds the conversation now. */
    await new Promise((resolve) => setTimeout(resolve, 100));
    /* stopRequested cleared meanwhile: an attach to another device's
     * generation voided this Stop, and a POST would reach that one. */
    if (terminalSeen || !generating || !stopRequested) return;
    const seq = generationSeq;
    const named = generationId;
    try {
      /* While its generation's id is unknown, this page's own send is named
       * by its send id, so the Stop never reaches another device's. */
      await api.conversations.cancel(id, named, named === null ? sendId : null);
      if (seq === generationSeq) stopLanded = true;
    } catch (cause) {
      if (seq !== generationSeq || terminalSeen || !generating) return;
      /* A 409 once the generation is known to be registered (persistence
       * begun, a failure's rollback, another device's stop) means a terminal
       * is on its way and words the outcome: the button stays "Stopping…".
       * The server answers a stop during the pre-flight with 200, so a 409
       * before registration means the stop overtook the request itself (a
       * slow upload, or simply a separate connection arriving first). */
      const refusal =
        cause instanceof ApiError && cause.status === 409 && typeof cause.detail === "object" && cause.detail !== null
          ? (cause.detail as { error?: string })
          : null;
      const code = refusal?.error;
      const refused = code === "nothing_to_cancel";
      /* `stale` for a named generation: it already ended (another began),
       * and its terminal is on its way, as for a refusal after
       * registration; so, too, for one naming the automatic reply that
       * holds the chat. Only a bare one answering a Stop that named no
       * generation means more than one send of the person's was starting
       * here, so nothing was stopped. */
      const ambiguous =
        refusal !== null && code === "stale" && named === null && !("generation_id" in refusal || "for" in refusal);
      if ((refused && registered) || (code === "stale" && !ambiguous)) return;
      stopRequested = false;
      cancelling = false;
      if (ambiguous) {
        cancelNotice = STOP_AMBIGUOUS_NOTICE;
      } else if (refused) {
        stopRefused = true;
        cancelNotice =
          generatingKind === "compaction" ? COMPACTION_STOP_TOO_EARLY_NOTICE : STOP_TOO_EARLY_NOTICE;
      } else {
        /* Lost in transit, or a proxy or server failure: it may have acted. */
        stopUncertain = true;
        cancelNotice =
          generatingKind === "compaction" ? COMPACTION_STOP_UNREACHED_NOTICE : STOP_UNREACHED_NOTICE;
      }
    }
  }

  function tooEarlyShown(): boolean {
    return cancelNotice === STOP_TOO_EARLY_NOTICE || cancelNotice === COMPACTION_STOP_TOO_EARLY_NOTICE;
  }

  /* From the live events only, never a fetch: nothing may wait before the
   * dialog, or a second press would start a second Stop. The notes it sent
   * are its send_message calls that stored one. The ones it carried: for
   * this page's send, those waiting as it went less those the server said
   * didn't fit (uncounted: another device may have changed what waited);
   * otherwise those the last starting row holds while they are still being
   * read (a landed turn's are read). The questions it was answering wait
   * here again: for this page's send, the ones it was sent for; otherwise
   * the questions that row carries. A send of waiting notes alone gave the
   * composer nothing, so nothing goes back to it. */
  function stopConfirmText(): string {
    if (generatingKind === "compaction") return "Stop compacting? Nothing will be changed.";
    const calls = live?.steps.flatMap((step) => step.calls) ?? [];
    /* Stop gives up on the question: its asker is told at once. */
    if (automaticHold !== null) return automaticStopQuestion(autoParties(), liveFileCounts(calls.map((call) => call.change)));
    const sent = calls.filter((call) => call.name === SEND_MESSAGE && sentMessage(call));
    const sentNoun = mailNoun(sent.map((call) => ({ kind: call.result?.sent?.kind ?? "note" })));
    const own = pendingUser !== null;
    const start = own ? undefined : lastTurn(messages)?.start;
    const delivered = (start?.mail ?? []).filter((piece) => piece.state === "delivered");
    /* A reminder is withdrawn, never put back; an answer that closed a
     * question this chat is answering waits with that question. */
    const asked = own ? new Map<string, MailPiece>() : askedFor(messages);
    const closing: ClosingPiece[] = [];
    const others: MailPiece[] = [];
    for (const piece of delivered) {
      if (piece.kind === "request" || (piece.kind === "notice" && piece.reason === "reminder")) continue;
      const question = piece.request_id == null ? undefined : asked.get(piece.request_id);
      if (question !== undefined) closing.push({ piece, question });
      else others.push(piece);
    }
    const riding = own ? ridingMail : others;
    const carried = own ? Math.max(0, riding.length - (live?.mailLeft ?? 0)) : riding.length;
    const questions = own
      ? carryNames
      : delivered.filter((piece) => piece.kind === "request").map((piece) => nameText(partyName(piece.from, chats)));
    const returns = own ? sendReturns() : start === undefined || start.content !== "" || start.attachments.length > 0;
    return [
      stopQuestion(liveFileCounts(calls.map((call) => call.change)), returns),
      stopQuestionSentence(questions),
      stopMailSentences(sent.length, carried, !own, riding, sentNoun),
      closingSentences(closing, chats),
    ]
      .filter((part) => part !== "")
      .join(" ");
  }

  /* A live call stored a message: its result's `sent`, or (an older server)
   * any send that succeeded. */
  function sentMessage(call: LiveCall): boolean {
    const result = call.result;
    if (result === null || !result.ok || result.deferred) return false;
    return result.sent === undefined || result.sent !== null;
  }

  /* This page's send gives the composer something back on a rollback:
   * text or attachments (not waiting notes alone). */
  function sendReturns(): boolean {
    return pendingUser === null || pendingUser !== "" || pendingShown.length > 0 || pendingStubs.length > 0;
  }

  /* This chat as other chats name it: the project list's current title,
   * else the detail's. */
  function selfName(): string {
    const listed = chats?.find((chat) => chat.id === id);
    const title = listed?.title ?? chatTitle;
    if (title === null || title.trim() === "") return "This chat";
    return nameText(partyName({ id, number: listed?.project_number ?? chatNumber, title }, chats));
  }

  /* The running automatic turn's starting row, once this page holds it:
   * the last turn's, when it is automatic and was written after the
   * running generation began (it is written after the feed says the turn
   * started) — an earlier automatic answer's row never speaks for it. */
  function runningStart(): Message | null {
    const start = lastTurn(messages)?.start;
    if (start == null || start.origin !== "auto" || generatingSince === null) return null;
    const written = parseTimestamp(start.created_at).getTime();
    return !Number.isNaN(written) && written >= generatingSince ? start : null;
  }

  /* Whom the automatic reply holding the chat works for, from its
   * starting row (held before any dialog, never fetched): the chats whose
   * questions it answers — a closing piece counts for the question it
   * closes — and those whose answers it reads; else the holder's word. */
  function autoParties(): AutoParties {
    const mail = runningStart()?.mail ?? [];
    const asked = askedFor(messages);
    const askers: string[] = [];
    const readFrom: string[] = [];
    for (const piece of mail) {
      if (piece.kind === "request") {
        askers.push(nameText(partyName(piece.from, chats)));
        continue;
      }
      const question = piece.request_id == null ? undefined : asked.get(piece.request_id);
      if (question !== undefined) askers.push(nameText(partyName(question.from, chats)));
      if (piece.kind === "answer") readFrom.push(nameText(partyName(piece.from, chats)));
    }
    const target = automaticHold?.for ?? null;
    if (askers.length === 0 && readFrom.length === 0 && target !== null && (target.title !== null || target.number !== null)) {
      const name = nameText(partyName(target, chats));
      if (target.kind === "continuing") readFrom.push(name);
      else askers.push(name);
    }
    return { self: selfName(), askers: [...new Set(askers)], readFrom: [...new Set(readFrom)] };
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
    earlierNotice = null;
    overflowNotice = null;
    compactNotice = null;
    generatingSince = serverNow();
    generatingKind = "compaction";
    generating = true;
    sendId = newSendId();
    try {
      try {
        const started = await api.conversations.compact(id, sendId);
        if ("cancelled" in started) {
          cancelNotice = cancelledNotice("compaction");
          const earlier = earlierIn(started.notices);
          if (earlier !== null) {
            showEarlier(earlier);
            await resyncMessages();
          }
          return;
        }
        registered = true;
      } catch (cause) {
        if (tooEarlyShown()) cancelNotice = null;
        const earlier = earlierOf(cause);
        if (earlier !== null) {
          /* Its pre-flight took back an earlier unfinished reply first. */
          showEarlier(earlier);
          await resyncMessages();
        }
        if (cause instanceof ApiError && cause.status === 409) {
          const detail = cause.detail as { error?: string } | null;
          const busy = automaticBusyOf(cause);
          if (busy !== null) {
            holdFromRefusal(busy);
            generatingKind = "send";
            cancelNotice = busyRefusal(automaticHold?.for ?? null, chats, "compact");
            await followRunning("fetch");
            return;
          }
          if (typeof detail === "object" && detail !== null && detail.error === "already_generating") {
            await followRunning("fetch");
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
        if (isBusy(cause)) {
          sendError = EARLIER_REPLY_BUSY;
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
      generationEnded();
      followLater();
    }
  }

  /* Another device's generation holds the slot: take its kind and its start
   * from the detail so the indicator and timer describe IT. */
  async function anchorToInFlight(): Promise<void> {
    try {
      const detail = await reread();
      applyDetail(detail);
      anchorSince(detail);
    } catch {
      /* follow it anyway; the refetch on its terminal settles the state */
    }
  }

  /* The elapsed timer anchors to the server's generating_since, not the
   * moment this page attached. */
  function anchorSince(detail: ConversationDetail): void {
    const anchor =
      detail.generating_since === undefined ? NaN : parseTimestamp(detail.generating_since).getTime();
    if (!Number.isNaN(anchor)) generatingSince = anchor;
  }

  /* A send or Compact was refused because an automatic reply holds the
   * chat: whom it answers and its id, from the refusal, else the feed. */
  function holdFromRefusal(busy: AutomaticBusy): void {
    const entry = activity.chats[id];
    automaticHold = { for: busy.for ?? (entry?.busy === "auto" ? entry.for : null) };
    generationId = busy.generation_id ?? entry?.generation_id ?? null;
  }

  /* A generation's end, whoever started it: its flags go. */
  function generationEnded(): void {
    generating = false;
    cancelling = false;
    stopRequested = false;
    terminalSeen = false;
    stopLanded = false;
    stopUncertain = false;
    registered = false;
    stopRefused = false;
    automaticHold = null;
    generationId = null;
    sendId = null;
    draftKept = false;
    connectionLost = false;
    sentWaiting = false;
    startRowAsked = false;
    generationSeq += 1;
  }

  /* A followed automatic turn writes its starting row once it passes the
   * send gate, after the feed said it started: at its first output the
   * rows are read again, so its bubble shows and Stop's words come from
   * that row. Only the rows: the rest is its terminal's to settle. */
  async function readStartRow(): Promise<void> {
    const seq = generationSeq;
    let detail: ConversationDetail;
    try {
      detail = await reread();
    } catch {
      return;
    }
    if (disposed || seq !== generationSeq || !generating || terminalSeen || !detail.generating) return;
    messages = detail.messages;
  }

  /* Attach to a generation this page did not start — another device's
   * send or Compact, or an automatic reply — and follow it to its end with
   * the chat's own Streaming preference (a compaction always streams). The
   * indicator and timer describe it: from a detail already read, one read
   * now ("fetch"), or as they are. A Stop pressed for this page's own
   * request, which never started, is void; a start the feed reported
   * before now is this one. */
  async function followRunning(from: ConversationDetail | "fetch" | null = null): Promise<void> {
    sendId = null;
    startedMeanwhile = false;
    stopRequested = false;
    stopRefused = false;
    cancelling = false;
    registered = true;
    if (from === "fetch") await anchorToInFlight();
    else if (from !== null) anchorSince(from);
    await watchLive(null, generatingKind === "compaction" ? true : toggles.stream);
  }

  /* The page was idle (just opened, or the feed said a reply started
   * here): the generation holds the page until it ends. Whom an automatic
   * reply is for, and its id, come from the detail, else from the feed. */
  async function followIdle(detail: ConversationDetail): Promise<void> {
    const entry = activity.chats[id];
    if (automaticHold === null && entry?.busy === "auto") automaticHold = { for: entry.for };
    if (generationId === null && entry?.busy != null) generationId = entry.generation_id ?? null;
    generatingSince = serverNow();
    generating = true;
    try {
      await followRunning(detail);
    } finally {
      generationEnded();
      followLater();
    }
  }

  /* The feed: a reply started in this chat (from another device, or an
   * automatic one); messages arrived here; a new snapshot. */
  function onFeed(event: FeedEvent): void {
    if (disposed) return;
    if (event.type === "turn_started" && event.chat === id) {
      if (!loaded || undoBusy || followingFeed) {
        startedMeanwhile = true;
      } else if (generating) {
        /* One generation at a time: a start while this page's reply runs
         * is its own only when it echoes this page's send id (Stop names it
         * from then on); any other start is the next one, followed after. */
        if (sendId !== null && event.send_id === sendId && generationId === null) {
          generationId = event.generation_id;
        } else if (event.generation_id !== generationId) {
          startedMeanwhile = true;
        }
      } else {
        void followFromFeed();
      }
    } else if (event.type === "chat" && event.chat === id) {
      void caughtUp(event);
    } else if (event.type === "files" && projectId !== null && event.project === projectId) {
      filesStale = true;
      resyncFilesSoon();
    } else if (event.type === "snapshot") {
      /* Deltas may have been missed while the feed was away. */
      if (activity.chats[id]?.busy != null) {
        if (loaded && !generating && !undoBusy) void followFromFeed();
        else startedMeanwhile = true;
      } else if (loaded) {
        /* A chat with nothing to say isn't in it. */
        const marks = normalizeSnapshot({ ...event }).chats[id];
        if (marks !== undefined || feedWaiting !== null) {
          void caughtUp(marks ?? { unread: false, waiting_requests: 0, waiting_answers: 0 });
        }
      }
    }
  }

  /* Whatever kept the page from following a reply that started here is
   * over. */
  function followLater(): void {
    if (disposed || generating || undoBusy || !loaded) return;
    resyncFilesSoon();
    if (!startedMeanwhile) return;
    startedMeanwhile = false;
    void followFromFeed();
  }

  /* Files changed: the rows again, once a burst of changes is over and
   * the page is free (else followLater asks again). */
  function resyncFilesSoon(): void {
    if (!filesStale || disposed || filesTimer !== null) return;
    filesTimer = setTimeout(() => {
      filesTimer = null;
      if (disposed || !loaded || generating || undoBusy || followingFeed) return;
      filesStale = false;
      void resyncMessages();
    }, FILES_RESYNC_MS);
  }

  /* Read the detail: still running → follow it; already ended → what it
   * left is shown, as a refetch would. */
  async function followFromFeed(): Promise<"unread" | "read" | "reported"> {
    if (followingFeed || disposed || !loaded || generating) return "unread";
    followingFeed = true;
    const knownIds = new Set(messages.map((row) => row.id));
    let detail: ConversationDetail;
    try {
      detail = await reread();
    } catch {
      return "unread";
    } finally {
      followingFeed = false;
    }
    if (disposed || generating) return "read";
    applyDetail(detail);
    carryReasoningOpen(detail.messages);
    if (detail.generating) {
      await followIdle(detail);
      return "read";
    }
    const arrived = detail.messages.some((row) => !knownIds.has(row.id));
    if (arrived) {
      reportSeen();
      onupdated();
    }
    followLater();
    return arrived ? "reported" : "read";
  }

  /* The open, visible chat was seen (on open, after each landing here,
   * when messages arrive, and on a return to the tab): its activity stops
   * reading as new. Never interaction. */
  function reportSeen(): void {
    if (disposed || document.visibilityState === "hidden") return;
    markSeen(id);
    void api.conversations.seen(id).catch(() => {
      /* the dot stays until the next report */
    });
  }

  /* The compaction's terminal: summary, cutoff and the meter's fresh figures
   * are all in the detail — refetch it. A completed compaction is proof of
   * availability like a completed send. */
  async function finalizeCompacted(): Promise<void> {
    if (stopRequested || stopRefused) cancelNotice = COMPACTION_FINISHED_BEFORE_STOP_NOTICE;
    /* What the summary was written without outlasts the live view. */
    const lasting = live?.notices ?? [];
    live = null;
    if (lasting.length > 0) compactNotice = lasting.join(" ");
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
    resumeAfter: string | null = null,
    attaching = false,
  ): Promise<Outcome> {
    activeGen = gen;
    sawStreamEvent = false;
    const watched = watchSilence(() => activeAbort?.abort(), attaching);
    silence = watched;
    try {
      for await (const event of gen) {
        /* A resumed reattach that starts over after all (another generation,
         * or one the server could not resume) rebuilds the view from its
         * first frame — never earlier, so a drop never shows a blank. */
        if (!sawStreamEvent && resumeAfter !== null && live !== null && !continuesFrom(resumeAfter, frameId(event))) {
          live = freshLive(renderContent);
        }
        sawStreamEvent = true;
        registered = true;
        if (posting && !draftKept && regenerating === null && keptHere) forgetKept();
        posting = false;
        if (disposed) return "closed";
        if (
          automaticHold !== null &&
          !startRowAsked &&
          (event.type === "reasoning" || event.type === "content" || event.type === "tool_call") &&
          runningStart() === null
        ) {
          startRowAsked = true;
          void readStartRow();
        }
        if (event.type === "reasoning") {
          if (live !== null) {
            const step = currentStep(live);
            live.waiting = null;
            if (step.reasoningStarted === null) step.reasoningStarted = Date.now();
            step.reasoning += event.text;
            /* OFF buffers: the M1.5 strip streamed token by token here, which
             * made OFF feel half-streamed. The generating indicator is the
             * liveness signal until the first content frame. Only ever SET
             * here: assigning `renderContent` would reset an OFF reveal to
             * false when reasoning arrives after content. */
            step.reasoningLive = renderContent;
            if (renderContent) step.reasoningShown = true;
          }
        } else if (event.type === "notice") {
          if (event.code === REGENERATED) {
            showEarlier(event);
          } else if (event.code === "earlier_reply_undone") {
            /* The send took back the chat's earlier, unfinished reply first:
             * on this page's own send, the last turn drawn. */
            showEarlier(event);
            const swept = pendingUser === null ? undefined : groupTranscript(messages).at(-1);
            if (swept !== undefined) sweptFold = foldKey(swept);
          } else if (live !== null) {
            if (event.code === "queued" || event.code === "model_pending") {
              live.waiting = { code: event.code, detail: event.detail, step: event.step ?? null };
            } else {
              live.notices = [...live.notices, noticeText(event)];
              live.noticeCodes = [...live.noticeCodes, event.code];
              if (event.code === "mail_left_waiting" && typeof event.count === "number") live.mailLeft = event.count;
            }
          }
        } else if (event.type === "content") {
          if (live !== null) {
            const step = currentStep(live);
            live.waiting = null;
            /* Reasoning ended: OFF now shows all of it at once, collapsed,
             * with no timer or shimmer (live=false). */
            step.reasoningLive = false;
            step.reasoningShown = true;
            step.content += event.text;
            if (renderContent) {
              const next = advanceSegments({ closed: step.closed, tail: step.tail }, step.content);
              for (let i = step.closed.length; i < next.closed.length; i++) {
                step.closed.push(next.closed[i]);
              }
              step.tail = next.tail;
            }
          }
        } else if (event.type === "tool_call") {
          /* The request's text so far becomes its step's in-between text,
           * and the call's chip joins it (shown now with Streaming on). */
          if (live !== null) {
            const step = live.steps[event.step - 1] ?? currentStep(live);
            live.waiting = null;
            step.reasoningLive = false;
            step.calls.push({ callId: event.call_id, name: event.name, summary: event.summary, change: null, result: null });
          }
        } else if (event.type === "tool_result") {
          /* A write's `change`: counted for Stop's question, and the
           * project's open file views catch up. */
          const change = changeOf(event.change);
          if (change !== null && projectId !== null) filesChanged(projectId);
          if (live !== null) {
            live.waiting = null;
            const step =
              live.steps.find((item) => item.calls.some((call) => call.callId === event.call_id)) ??
              live.steps[event.step - 1];
            const call = step?.calls.find((item) => item.callId === event.call_id);
            const result = {
              ok: event.ok,
              summary: event.summary,
              rowId: event.row_id,
              deferred: event.deferred === true,
              ...(event.sent !== undefined ? { sent: event.sent } : {}),
              proposal: isProposal(event.proposal) ? event.proposal : null,
              duplicate: event.proposal_duplicate === true,
            };
            if (call !== undefined) {
              call.result = result;
              call.change = change;
            } else if (step !== undefined) {
              step.calls.push({ callId: event.call_id, name: "", summary: event.summary, change, result });
            }
            if (step !== undefined) revealStep(step);
          }
        } else if (event.type === "step") {
          /* `n` tool steps are stored; the next request begins. */
          if (live !== null) {
            live.waiting = null;
            live.stepCount = event.n;
            live.limit = event.limit;
            live.steps.push(freshStep(renderContent));
          }
        } else if (event.type === "done") {
          terminalSeen = true;
          await finalizeDone(event);
          return "done";
        } else if (event.type === "compacted") {
          terminalSeen = true;
          await finalizeCompacted();
          return "done";
        } else if (event.type === "cancelled") {
          terminalSeen = true;
          await applyCancelled(event.draft ?? null, sentContent, event);
          return "cancelled";
        } else if (event.type === "error") {
          terminalSeen = true;
          await handleErrorEvent(event, sentContent);
          return "error";
        }
        /* Anything else is no terminal: only the four above end a stream.
         * Advanced once applied, so a reattach re-sends what wasn't. */
        lastFrameId = frameId(event) ?? lastFrameId;
      }
      return "closed";
    } catch (cause) {
      /* Unmount teardown aborts the fetch; the resulting AbortError is not a
       * transport drop and must not trigger rollback or reattach handling.
       * Project Mode off unmounts the page as it refuses the send: that
       * refusal goes on, so the message is kept, and so does the failure of
       * a send the page left on its way (nothing aborted it). */
      if (disposed && !posting && !isProjectModeOff(cause)) return "closed";
      throw cause;
    } finally {
      watched.stop();
      activeGen = null;
      activeAbort?.abort();
      activeAbort = null;
      void gen.return(undefined);
    }
  }

  /* Follow an in-flight generation via GET .../stream, reattaching after
   * drops, until it ends. 404 = nothing generating anymore: refetch instead. */
  async function watchLive(sentContent: string | null, renderContent = true): Promise<void> {
    let failed = 0;
    while (!disposed) {
      /* What is shown stays up while reconnecting: resumed after its last
       * frame, or rebuilt only once the replay's first frame arrives. */
      const after = live !== null ? lastFrameId : null;
      if (after === null) live = freshLive(renderContent);
      let outcome: Outcome;
      try {
        const controller = new AbortController();
        activeAbort = controller;
        outcome = await consume(
          reattachStream(id, controller.signal, after, heard),
          sentContent,
          renderContent,
          after,
          true,
        );
      } catch (cause) {
        if (disposed) return;
        if (cause instanceof ApiError) {
          /* 404: it finished between requests. Anything else the server said:
           * refetching settles the true state either way. A failed refetch
           * keeps the reply up and tries again. */
          if (await refreshAfterMiss()) return;
          connectionLost = ++failed > 1;
          await sleep(2500);
          continue;
        }
        if (silence?.ended) {
          silence = null;
          continue; // closed here, for its silence: a new one at once
        }
        connectionLost = ++failed > 1;
        await sleep(2500);
        continue;
      }
      if (outcome !== "closed") return;
      failed = 0;
      await sleep(1000);
    }
  }

  /* The generation ended while we were not attached (reattach 404'd): the
   * outcome — persisted message or rolled-back draft — is in the DB. */
  async function refreshAfterMiss(): Promise<boolean> {
    /* Captured before applyDetail: an idle detail resets the kind, and the
     * outcome is judged by what landed — a draft is no evidence (a
     * compaction writes none, an attachment-only rollback leaves none). */
    const kind = generatingKind;
    const auto = automaticHold !== null ? autoParties() : null;
    const knownIds = new Set(messages.map((row) => row.id));
    const priorSummary = summary?.created_at ?? null;
    try {
      const detail = await reread();
      applyDetail(detail);
      carryReasoningOpen(detail.messages);
      /* A reply lands as a new last row other than a user row: its answer,
       * or the tool row a reply kept at its file change limit ends on. */
      const last = detail.messages[detail.messages.length - 1];
      const landed =
        kind === "compaction"
          ? (detail.summary?.created_at ?? null) !== priorSummary
          : last !== undefined && last.role !== "user" && !knownIds.has(last.id);
      if (detail.draft !== null && draft.trim() === "") {
        draft = detail.draft;
        lastSavedDraft = detail.draft;
      } else if (detail.draft !== null && !landed && !draftKept) {
        /* The message came back while this page was away, under text typed
         * since: both are kept, or the next save would write over it. */
        takeServerDraft(detail.draft);
      }
      if (stopRequested || stopUncertain || stopRefused) {
        cancelNotice =
          auto !== null
            ? landed
              ? AUTO_FINISHED_BEFORE_STOP
              : automaticStoppedText(auto)
            : landed
              ? finishedNotice(kind)
              : cancelledNotice(kind, sendReturns());
      }
      if (landed) {
        sendLanded = true;
        landFold(detail.messages, { following: atBottom, focusInLive: false });
        dropPendingAttachments();
        reportSeen();
      } else {
        restoreAttachments();
      }
      pendingUser = null;
      live = null;
      onupdated();
      return true;
    } catch {
      return false;
    }
  }

  /* After a cancelled or error terminal the message list
   * must equal the server's, exactly as finalizeDone's refetch guarantees for
   * done — a client that loaded mid-generation holds the in-flight user
   * message as a sent row, and the rollback just deleted it server-side.
   * Hand-patching pendingUser/live alone left that row as a phantom. */
  async function resyncMessages(): Promise<void> {
    try {
      const detail = await reread();
      applyDetail(detail);
    } catch {
      /* Refetch failed (network blip): stale rows can linger until a reload
       * or the next completed send. */
    }
  }

  /* A proposal applied: its row says so at once, with the version it made,
   * so the reply's callout lists it before the refetch lands. */
  function proposalApplied(rowId: string, applied: AppliedRef, change: ToolChange | null): void {
    messages = messages.map((row) =>
      row.id === rowId && row.proposal !== null && row.proposal !== undefined
        ? {
            ...row,
            proposal: { ...row.proposal, applied: { version_id: applied.version_id, number: applied.number } },
            ...(change !== null ? { change } : {}),
          }
        : row,
    );
    if (projectId !== null) filesChanged(projectId);
  }

  /* The user's Stop landed (event, buffered response, or inferred): the
   * partial vanishes, the composer refills from the rolled-back draft — same
   * shape as an error rollback, but the notice is neutral, not an error. */
  async function applyCancelled(
    refill: string | null,
    sentContent: string | null,
    end: {
      steps?: number;
      attachments?: UploadResult[];
      dropped_attachments?: DroppedAttachment[];
      files?: RevertReport;
      files_pending?: boolean;
      notices?: Notice[];
      reason?: string;
      outcome?: string;
      kept?: boolean;
    } = {},
    hadFocus = liveHasFocus(),
  ): Promise<void> {
    if (end.kept === true) {
      /* A Regenerate stopped before its take-back: nothing changed. */
      pendingUser = null;
      live = null;
      dropPendingAttachments();
      cancelNotice = REGENERATE_KEPT_NOTICE;
      await resyncMessages();
      onupdated();
      return;
    }
    /* An automatic reply has no message of the user's to give back. */
    const auto = automaticHold !== null ? autoParties() : null;
    pendingUser = null;
    live = null;
    const earlier = earlierIn(end.notices);
    if (earlier !== null) showEarlier(earlier);
    const dropped = [...(end.dropped_attachments ?? []), ...dropRevertedChips(end.files)];
    /* The reply's file changes couldn't be taken back: it is still stored,
     * its message and attachments with it, so nothing goes to the composer. */
    const pending = end.files_pending === true;
    const value = auto !== null ? "" : (sentContent ?? refill ?? "");
    /* Waiting notes alone, nothing typed or attached: nothing goes back. */
    const returns =
      value !== "" || pendingShown.length > 0 || pendingStubs.length > 0 || (end.attachments ?? []).length > 0;
    if (pending) dropPendingAttachments();
    else restoreAttachments(dropped, end.attachments);
    if (!pending && auto === null) mergeReturned(value, refill, sentContent === null);
    focusComposer(hadFocus);
    /* An automatic reply's words go by why it was cancelled, else by what
     * became of its mail (one that wrote nothing may say nothing). */
    cancelNotice = withDropped(
      generatingKind === "compaction"
        ? COMPACTION_CANCELLED_NOTICE
        : auto !== null
          ? noticeOf(withFileParts(automaticStoppedText(auto, end.reason, end.outcome), end.files, pending))
          : noticeOf(stoppedParts(end.steps, end.files, pending, returns)),
      dropped,
    );
    noteFiles(end.files);
    await resyncMessages();
    onupdated();
  }

  function cancelledNotice(kind = generatingKind, returns = true): string {
    if (kind === "compaction") return COMPACTION_CANCELLED_NOTICE;
    return returns ? CANCELLED_NOTICE : stoppedNotice(0, false);
  }

  function finishedNotice(kind = generatingKind): string {
    return kind === "compaction" ? COMPACTION_FINISHED_BEFORE_STOP_NOTICE : FINISHED_BEFORE_STOP_NOTICE;
  }

  /* A reply kept at its file change limit lands here too, as a success:
   * `content` "", its `changes_limit` notice in `notices`, and a stored
   * turn that ends on its steps (the fold and the files line are its
   * reply). */
  async function finalizeDone(event: Extract<StreamEvent, { type: "done" }>): Promise<void> {
    sendLanded = true;
    if (stopRequested || stopRefused) {
      cancelNotice = automaticHold !== null ? AUTO_FINISHED_BEFORE_STOP : FINISHED_BEFORE_STOP_NOTICE;
    }
    const notices = [...(live?.notices ?? []), ...turnNoticeTexts(event.notices, live?.noticeCodes)];
    try {
      const detail = await reread();
      const landing = landingState();
      applyDetail(detail);
      carryReasoningOpen(detail.messages);
      landFold(detail.messages, landing, event.turn_id);
      const turn = landedTurn(detail.messages, event.turn_id);
      if (turn !== undefined) {
        if (turn.final !== null) finishReasons[turn.final.id] = event.finish_reason;
        if (notices.length > 0) turnNotices[replyKey(turn)] = notices;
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
    reportSeen();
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
    if (tooEarlyShown()) cancelNotice = null; // the error says what happened
    const hadFocus = liveHasFocus();
    const auto = automaticHold !== null && event.error !== "project_mode_off" ? autoParties() : null;
    pendingUser = null;
    live = null;
    const earlier = earlierIn(event.notices);
    if (earlier !== null) showEarlier(earlier);
    const dropped = [...(event.dropped_attachments ?? []), ...dropRevertedChips(event.files)];
    /* The reply's file changes couldn't be taken back: it is still stored,
     * with its message and attachments, so the composer gets nothing. */
    const pending = event.files_pending === true;
    if (event.error === "attachment_unavailable" || pending) {
      /* The in-task claim lost a race to a concurrent send: dead ids, same
       * treatment as the pre-stream 404 in sendContent. */
      dropPendingAttachments();
    } else {
      restoreAttachments(dropped, event.attachments);
    }
    if (automaticHold === null && !pending) {
      /* Not stored: the text is this page's alone, to be saved or kept here. */
      const stored = event.draft_unsaved === true ? null : (event.draft ?? null);
      mergeReturned(sentContent ?? event.draft ?? "", stored, sentContent === null);
    }
    focusComposer(hadFocus);
    noteFiles(event.files);
    if (auto !== null) {
      /* Named for the question it gave up on, never "Send failed". */
      const failed = automaticFailedText(auto, event.error, relayedRefusalsOf(event.relayed_refusals));
      sendError = withDropped(noticeOf(withFileParts(failed, event.files, pending)), dropped);
      const reason = unavailableReasonFromStreamError(event);
      if (reason !== null) availability = { available: false, reason };
      await resyncMessages();
      return;
    }
    if (event.error === "project_mode_off") {
      /* Project Mode went off under a tool turn: the turn ended like a Stop
       * and the message is the server's draft. The same path as a refused
       * request: kept in this browser, and the page becomes the off page. */
      keepUnsent(new ApiError(403, { error: "project_mode_off" }), draft);
      noteProjectModeOff();
      if (!disposed) sendError = withDropped(noticeOf(turnEndParts(event)), dropped);
      return;
    }
    if (isTurnEnd(event.error)) {
      await showTurnEnd(event, dropped);
      return;
    }
    if (event.error === "mail_unavailable") {
      /* A send of waiting notes alone found none still waiting: nothing
       * was written, and the model was never asked, so nothing is probed. */
      cancelNotice = MAIL_UNAVAILABLE_NOTICE;
      await resyncMessages();
      return;
    }
    if (event.error === "request_unavailable") {
      /* The question it answered no longer waited: nothing was written. */
      cancelNotice = REQUEST_UNAVAILABLE_NOTICE;
      await resyncMessages();
      return;
    }
    /* Same vocabulary as a send failure, named for what actually failed. */
    sendError = withDropped(
      noticeOf(
        withFileParts(
          generatingKind === "compaction"
            ? describeStreamError(event).replace(/^Send failed/, "Compaction failed")
            : describeStreamError(event),
          event.files,
          pending,
        ),
      ),
      dropped,
    );
    const reason = unavailableReasonFromStreamError(event);
    if (reason !== null) {
      availability = { available: false, reason };
    } else {
      void check();
    }
    await resyncMessages();
  }

  /* A rolled-back message back into the composer: `value` is what went
   * back, `serverDraft` the draft the server wrote (the message merged with
   * what it held). A composer unchanged since its last save takes the
   * server's draft as it is; one that already holds the message keeps what
   * it has; anything else gets the message above it. A page that only
   * followed the send (`following`) takes the server's draft only when its
   * composer is unchanged and empty or held by that draft, and otherwise
   * leaves its composer alone: the message is the sender's. */
  function mergeReturned(value: string, serverDraft: string | null, following = false): void {
    if (following) {
      if (serverDraft === null || draft !== lastSavedDraft) return;
      if (draft.trim() !== "" && !holdsLines(serverDraft, draft)) return;
      draft = serverDraft;
      lastSavedDraft = serverDraft;
      return;
    }
    if (serverDraft !== null && draft === lastSavedDraft) {
      draft = serverDraft;
      lastSavedDraft = serverDraft;
      return;
    }
    if (serverDraft !== null) lastSavedDraft = serverDraft;
    if (value === "" || holdsLines(draft, value)) return;
    draft = draft.trim() === "" ? value : `${value}\n${draft}`;
  }

  /* A rolled-back send (cancelled, error, pre-stream failure) returns its
   * attachments along with the text: the server unlinked them (message_id
   * back to NULL) but kept the files, so the same ids are valid to re-send
   * until the 24h janitor runs. Uploads with metadata go back into the
   * composer; ids-only stubs (a new chat's first send) become
   * `carriedStubs`, shown beside the composer and sent with the next
   * message. The one exception — a refusal naming a dead id — drops instead
   * (see sendContent / handleErrorEvent). */
  function restoreAttachments(dropped: readonly DroppedAttachment[] = [], returned: readonly UploadResult[] = []): void {
    /* From the terminal, for a page that didn't send them (reloaded since). */
    const missing = returned.filter(
      (item) =>
        !attachments.some((kept) => kept.id === item.id) &&
        !pendingShown.some((shown) => shown.id === item.id) &&
        !dropped.some((gone) => gone.id === item.id),
    );
    pendingStubs = pendingStubs.filter((stubId) => !missing.some((item) => item.id === stubId));
    if (missing.length > 0) attachments = [...missing, ...attachments];
    const gone = (itemId: string) => dropped.some((item) => item.id === itemId);
    const back = pendingShown.filter(
      (item) => !attachments.some((kept) => kept.id === item.id) && !gone(item.id),
    );
    if (back.length > 0) attachments = [...back, ...attachments];
    const stubs = pendingStubs.filter((stubId) => !carriedStubs.includes(stubId) && !gone(stubId));
    if (stubs.length > 0) carriedStubs = [...stubs, ...carriedStubs];
    pendingShown = [];
    pendingStubs = [];
    pendingMail = [];
  }

  /* A rollback's notice, then a sentence for each attachment it could not
   * return because its file or version was deleted meanwhile. */
  function withDropped(notice: NoticeText, dropped: readonly DroppedAttachment[]): NoticeText {
    const extra = droppedNotice(dropped);
    if (extra === "") return notice;
    return typeof notice === "string" ? `${notice} ${extra}` : joinNotice(notice, extra);
  }

  /* A reply's file changes were taken back: the project's open file views
   * catch up. */
  function noteFiles(report: RevertReport | null | undefined): void {
    if (projectId !== null && hasFileReport(report)) filesChanged(projectId);
  }

  /* A revert deleted the files the reply created, and with them the unsent
   * chips on them (its report's `dropped`): gone from the server, so they
   * leave the composer and a send's pending ones (a rollback can't bring
   * them back). The ones that were here, for the notice to name. */
  function dropRevertedChips(report: RevertReport | null | undefined): DroppedAttachment[] {
    const gone = revertedChips(report);
    const isGone = (chipId: string) => gone.some((chip) => chip.id === chipId);
    const here = gone.filter(
      (chip, index) =>
        gone.findIndex((other) => other.id === chip.id) === index &&
        (attachments.some((item) => item.id === chip.id) ||
          pendingShown.some((item) => item.id === chip.id) ||
          carriedStubs.includes(chip.id) ||
          pendingStubs.includes(chip.id)),
    );
    if (here.length === 0) return [];
    attachments = attachments.filter((item) => !isGone(item.id));
    pendingShown = pendingShown.filter((item) => !isGone(item.id));
    carriedStubs = carriedStubs.filter((chipId) => !isGone(chipId));
    pendingStubs = pendingStubs.filter((chipId) => !isGone(chipId));
    return here;
  }

  /* A pre-flight took back this chat's earlier, unfinished reply: its own
   * notice, naming the chips that went with the files it deleted (those
   * are returned); the file views catch up. */
  function showEarlier(notice: Notice): DroppedAttachment[] {
    if (notice.code === REGENERATED) {
      const report = notice.files as RevertReport | [] | undefined;
      const said = regeneratedNotice(report);
      if (said === null) return [];
      const files = report as RevertReport;
      const chips = dropRevertedChips(files);
      earlierNotice = withDropped(noticeOf(said), chips);
      noteFiles(files);
      return chips;
    }
    if (earlierTextOnly(notice.files)) {
      earlierNotice = noticeOf(earlierReplyNotice(notice.files));
      earlierTextBack = true;
      return [];
    }
    const files = notice.files as RevertReport | undefined;
    const chips = dropRevertedChips(files);
    earlierNotice = withDropped(noticeOf(earlierReplyNotice(files)), chips);
    noteFiles(files);
    return chips;
  }

  /* A tool turn's early end (the step limit, the loop guard, no room, a
   * cut-off call): nothing was kept and the message is back. The model is
   * fine, so nothing is probed. Unasked, so it is the alert — or, for room,
   * the overflow notice with its Compact action, suggesting Compact only
   * when the refetched plan allows it. */
  async function showTurnEnd(end: TurnEnd, dropped: readonly DroppedAttachment[]): Promise<void> {
    if (end.error !== "out_of_room") {
      const text = withDropped(noticeOf(turnEndParts(end)), dropped);
      sendError = text;
      limitLinkFor = end.error === "step_limit" && isAdmin ? text : null;
    }
    await resyncMessages();
    if (end.error === "out_of_room") {
      const compactable = compactPlan !== null && compactPlan.blocked === null;
      overflowNotice = withDropped(noticeOf(turnEndParts(end, compactable)), dropped);
    }
  }

  /* The send landed: the attachments now belong to a persisted message. */
  function dropPendingAttachments(): void {
    pendingShown = [];
    pendingStubs = [];
    pendingMail = [];
  }

  /* "and N more" under a reply: its fold opens, with focus on its line. */
  function openFold(key: string): void {
    foldOpen[key] = true;
    void tick().then(() => {
      const fold = [...(root?.querySelectorAll<HTMLElement>("[data-fold]") ?? [])].find(
        (node) => node.dataset.fold === key,
      );
      fold?.querySelector<HTMLElement>(".fold-toggle")?.focus();
    });
  }

  function fileRoute(fileId: string): Route {
    return { kind: "project", id: projectId ?? "", file: fileId };
  }

  function openFile(event: MouseEvent, fileId: string): void {
    if (onnavigate === undefined || !plainLeftClick(event)) return;
    event.preventDefault();
    onnavigate(fileRoute(fileId));
  }

  function newChatRoute(): Route {
    return projectId !== null ? { kind: "project-new", id: projectId } : { kind: "new" };
  }

  function openNewChat(event: MouseEvent): void {
    if (onnavigate === undefined || !plainLeftClick(event)) return;
    event.preventDefault();
    onnavigate(newChatRoute());
  }

  function openAdmin(event: MouseEvent): void {
    if (onnavigate === undefined || !plainLeftClick(event)) return;
    event.preventDefault();
    onnavigate({ kind: "admin" });
  }

  function dismissLiveNotice(index: number): void {
    if (live !== null) live.notices = live.notices.filter((_, i) => i !== index);
  }

  function dismissTurnNotice(messageId: string, index: number): void {
    turnNotices[messageId] = (turnNotices[messageId] ?? []).filter((_, i) => i !== index);
  }

  function messageMeta(message: Message): string {
    const parts = [localTimeLabel(message.created_at)];
    if (message.origin === "auto") parts.push(autoMeta(message.mail, chats));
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

  /* Date separators: above the first drawn item, and above each one whose
   * first row begins a new LOCAL day relative to the first row of the item
   * drawn before it — a fold stands where its first step does. */
  function firstRow(item: TranscriptItem): Message | undefined {
    return item.kind === "fold" ? item.turn.rows.find((row) => row.id === item.ids[0]) : item.message;
  }

  /* The bubble of a message still sending: it gets the separator its stored
   * row will get, so the landing adds none (a 15 px shift above the reply). */
  function pendingStartsNewDay(): boolean {
    const last = items.length === 0 ? undefined : firstRow(items[items.length - 1]);
    return last === undefined || !isSameLocalDay(last.created_at, new Date(serverNow()).toISOString());
  }

  function startsNewDay(itemIndex: number): boolean {
    const row = firstRow(items[itemIndex]);
    const before = itemIndex === 0 ? undefined : firstRow(items[itemIndex - 1]);
    return row !== undefined && (before === undefined || !isSameLocalDay(before.created_at, row.created_at));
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

  /* A mention in the user's formatted text: only the user path keeps
   * data-chat-id, and only inside a user bubble is it honoured. */
  function followMention(event: MouseEvent, target: Element): boolean {
    if (onnavigate === undefined || !plainLeftClick(event)) return false;
    const link = target.closest<HTMLAnchorElement>(".user-md a.mention[data-chat-id]");
    if (link === null || link.closest(".user-msg") === null) return false;
    const chatId = link.dataset.chatId ?? "";
    if (!(chats ?? []).some((chat) => chat.id === chatId)) return false;
    event.preventDefault();
    onnavigate({ kind: "chat", id: chatId });
    return true;
  }

  function onTranscriptClick(event: MouseEvent): void {
    const target = event.target as Element | null;
    if (target === null) return;
    if (followMention(event, target)) return;
    if (!lastPointerTouch) return;
    if (target.closest("a, button, input, select, textarea, summary") !== null) return;
    const bubble = target.closest<HTMLElement>("[data-message-id]");
    if (bubble === null) return;
    if ((window.getSelection?.()?.toString() ?? "") !== "") return;
    const id = bubble.dataset.messageId ?? null;
    revealedId = revealedId === id ? null : id;
  }

  /* Whole-message copy: the RAW markdown as stored, not the rendered
   * text — pasting it elsewhere keeps the formatting. A user message's
   * mention tokens copy as the names shown. */
  async function copyMessage(message: Message): Promise<void> {
    const outcome = await copyText(message.role === "user" ? userCopyText(message.content) : message.content);
    if (disposed) return;
    copyStatus = { id: message.id, outcome };
    if (copyTimer !== null) clearTimeout(copyTimer);
    copyTimer = setTimeout(() => {
      copyStatus = null;
      copyTimer = null;
    }, COPIED_MS);
  }

  /* Formatted only when the user typed it: origin "user" (or null, rows
   * from before origins), never an automatic row or any later origin. */
  function typedByUser(message: Message): boolean {
    return message.origin == null || message.origin === "user";
  }

  /* The chat list only where it is read, so a list change re-renders only
   * the bubbles holding a mention. */
  function mentionList(content: string): typeof chats {
    return projectId !== null && content.includes("@[#") ? chats : null;
  }

  function userCopyText(content: string): string {
    if (projectId === null) return content;
    return mentionParts(content, chats)
      .map((part) => (part.kind === "text" ? part.text : `@${part.title}${part.clash ? ` #${part.number}` : ""}`))
      .join("");
  }

  function copyLabel(id: string): string {
    return copyStatus !== null && copyStatus.id === id
      ? COPY_LABEL[copyStatus.outcome]
      : COPY_LABEL.idle;
  }

  /* Pinned-bottom follow, the M8.1 model. "Pinned" changes only on the
   * READER's gestures: an upward wheel or touch move detaches at once
   * (whatever the distance — on a phone a small gesture used to lose to
   * the next chunk, which pulled the view back within the 48 px band), a
   * downward wheel or touch move already within PIN_PX re-attaches (a
   * reader left at the bottom by a clamp has no scroll left to make), and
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
  let gestures = 0;

  /* The live reply leaving: a reader scrolled up keeps their place. The
   * swap to the stored row can lay out a moment with neither in place, and
   * the browser's clamp plus scroll anchoring then leaves the reader at the
   * bottom (seen on Android Chrome). Captured before the DOM changes, put
   * back after it, and checked again a frame later unless the reader has
   * gestured since. The stored turn can lay out taller above the reader
   * (a tool turn's fold), so the place is the text being read, not a
   * scroll offset. */
  $effect.pre(() => {
    if (live !== null) return;
    untrack(holdReading);
  });

  function holdReading(): void {
    const el = scroller;
    const turn = liveTurn;
    if (!el || !turn?.isConnected || atBottom) return;
    const hold = { top: el.scrollTop, turnTop: turn.offsetTop, gestures, users: userRows(el).length, anchor: readingAnchor(el, turn) };
    void tick().then(() => {
      const place = readingPlace(hold);
      if (place === null) return;
      restoreReading(place.target);
      requestAnimationFrame(() => {
        if (gestures !== hold.gestures) return;
        const node = place.node?.isConnected && place.node.getClientRects().length > 0 ? place.node : null;
        const top = node && hold.anchor ? anchorTop(el, node, hold.anchor) : null;
        restoreReading(top !== null && hold.anchor ? el.scrollTop + top - hold.anchor.top : place.target);
      });
    });
  }

  function userRows(el: HTMLElement): NodeListOf<HTMLElement> {
    return el.querySelectorAll<HTMLElement>(".column > .user-msg");
  }

  /* Only a landed reply has a place to keep: on a Stop, an error or a
   * rollback the message went back to the composer (one user row fewer)
   * and the browser's clamp stands. The anchor block goes back to where it
   * was on screen; without one, the old position, shifted by the turn's
   * start for a reader inside the turn (an implausible shift is dropped). */
  function readingPlace(hold: Hold): { target: number; node: HTMLElement | null } | null {
    const el = scroller;
    if (!el || atBottom) return null;
    const users = userRows(el);
    if (users.length !== hold.users) return null;
    const anchor = hold.anchor;
    const node = anchor === null ? null : anchor.node.isConnected ? anchor.node : storedBlock(users[users.length - 1], anchor);
    const top = anchor !== null && node !== null && node.getClientRects().length > 0 ? anchorTop(el, node, anchor) : null;
    if (anchor !== null && top !== null) return { target: el.scrollTop + top - anchor.top, node };
    if (hold.top < hold.turnTop) return { target: hold.top, node: null };
    const start = users[users.length - 1]?.nextElementSibling;
    const shift = start instanceof HTMLElement ? start.offsetTop - hold.turnTop : 0;
    return { target: hold.top + (Math.abs(shift) <= 200 ? shift : 0), node: null };
  }

  /* The reader's place, as the first block at or below the reading line:
   * kept by node when it survives the swap, else found again in the stored
   * turn's markdown as the same-numbered copy of its text, and only when
   * both turns hold the same number of copies. Text is compared in memory
   * only. Plain text has no blocks: there the place is the start of the
   * line being read, a character offset into the same-numbered plain view,
   * kept when the stored view's text starts the same way. Not anchored
   * (the fallback): a reader on tool output or a step line, and a block
   * that landed inside a closed fold. */
  type Anchor = { node: HTMLElement; top: number; text: string | null; rank: number; copies: number; offset: number | null };
  type Hold = { top: number; turnTop: number; users: number; anchor: Anchor | null };
  const READING_BLOCKS = "p, li, h1, h2, h3, h4, h5, h6, tr, pre";
  const PLAIN_VIEW = ".plain-view";

  function viewTop(el: HTMLElement, node: HTMLElement): number {
    return node.getBoundingClientRect().top - el.getBoundingClientRect().top;
  }

  function blockText(node: Element): string {
    const source = node.tagName === "PRE" ? (node.querySelector(":scope > code") ?? node) : node;
    return (source.textContent ?? "").replace(/\s+/g, " ").trim();
  }

  function copiesOf(bodies: Iterable<Element>, text: string): HTMLElement[] {
    const found: HTMLElement[] = [];
    for (const md of bodies) {
      for (const node of md.querySelectorAll<HTMLElement>(READING_BLOCKS)) {
        if (blockText(node) === text) found.push(node);
      }
    }
    return found;
  }

  function readingAnchor(el: HTMLElement, turn: HTMLElement): Anchor | null {
    if (typeof document.elementFromPoint !== "function") return null;
    const box = el.getBoundingClientRect();
    const x = box.left + box.width / 2;
    for (let dy = Math.min(40, el.clientHeight / 4); dy <= el.clientHeight / 2; dy += 12) {
      const hit = document.elementFromPoint(x, box.top + dy);
      const plain = hit?.closest<HTMLElement>(PLAIN_VIEW) ?? null;
      if (plain && turn.contains(plain)) {
        const found = plainAnchor(el, turn, plain, x, box.top + dy);
        if (found !== null) return found;
        continue;
      }
      const node = hit?.closest<HTMLElement>(READING_BLOCKS) ?? null;
      if (!node || !el.contains(node)) continue;
      if (!turn.contains(node)) return { node, top: viewTop(el, node), text: null, rank: 0, copies: 0, offset: null };
      if (node.closest(".md") === null) continue;
      const text = blockText(node);
      if (text === "") continue;
      const copies = copiesOf(turn.querySelectorAll(".md"), text);
      return { node, top: viewTop(el, node), text, rank: copies.indexOf(node), copies: copies.length, offset: null };
    }
    return null;
  }

  function plainViews(rows: Iterable<Element>): HTMLElement[] {
    const views: HTMLElement[] = [];
    for (const row of rows) {
      for (const view of row.querySelectorAll<HTMLElement>(PLAIN_VIEW)) {
        if (view.closest(".user-msg") === null) views.push(view);
      }
    }
    return views;
  }

  type CaretDocument = Document & {
    caretPositionFromPoint?: (x: number, y: number) => { offsetNode: Node; offset: number } | null;
    caretRangeFromPoint?: (x: number, y: number) => Range | null;
  };

  function caretAt(x: number, y: number): { node: Node; offset: number } | null {
    const doc = document as CaretDocument;
    if (typeof doc.caretPositionFromPoint === "function") {
      const at = doc.caretPositionFromPoint(x, y);
      return at ? { node: at.offsetNode, offset: at.offset } : null;
    }
    if (typeof doc.caretRangeFromPoint === "function") {
      const range = doc.caretRangeFromPoint(x, y);
      return range ? { node: range.startContainer, offset: range.startOffset } : null;
    }
    return null;
  }

  function plainNode(view: HTMLElement): Text | null {
    const text = view.firstChild;
    return text instanceof Text && view.childNodes.length === 1 ? text : null;
  }

  function lineTop(el: HTMLElement, view: HTMLElement, offset: number): number | null {
    const text = plainNode(view);
    if (text === null || offset >= text.length) return null;
    const range = document.createRange();
    range.setStart(text, offset);
    range.setEnd(text, offset + 1);
    const rect = range.getClientRects()[0];
    return rect === undefined ? null : rect.top - el.getBoundingClientRect().top;
  }

  function plainAnchor(el: HTMLElement, turn: HTMLElement, view: HTMLElement, x: number, y: number): Anchor | null {
    const text = plainNode(view);
    const caret = caretAt(x, y);
    if (text === null || caret === null || caret.node !== text) return null;
    const data = text.data;
    let start = data.lastIndexOf("\n", caret.offset - 1) + 1;
    while (start < data.length && data[start] === "\n") start++;
    const top = lineTop(el, view, start);
    if (top === null) return null;
    const views = plainViews([turn]);
    return { node: view, top, text: data.slice(0, start + 1), rank: views.indexOf(view), copies: views.length, offset: start };
  }

  function anchorTop(el: HTMLElement, node: HTMLElement, anchor: Anchor): number | null {
    return anchor.offset === null ? viewTop(el, node) : lineTop(el, node, anchor.offset);
  }

  function storedBlock(user: HTMLElement | undefined, anchor: Anchor): HTMLElement | null {
    if (!user || anchor.text === null || anchor.rank < 0) return null;
    const rows: HTMLElement[] = [];
    for (let row = user.nextElementSibling; row && !row.classList.contains("user-msg"); row = row.nextElementSibling) {
      if (row instanceof HTMLElement) rows.push(row);
    }
    if (anchor.offset !== null) {
      const views = plainViews(rows);
      const view = views.length === anchor.copies ? views[anchor.rank] : undefined;
      return view !== undefined && plainNode(view)?.data.startsWith(anchor.text) ? view : null;
    }
    const copies = copiesOf(rows.flatMap((row) => [...row.querySelectorAll<HTMLElement>(".md")]), anchor.text);
    return copies.length === anchor.copies ? (copies[anchor.rank] ?? null) : null;
  }

  function restoreReading(target: number): void {
    const el = scroller;
    if (!el || atBottom || Math.abs(el.scrollTop - target) <= 1) return;
    el.scrollTop = target;
    noteScroll(el);
  }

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
     * (overscroll settling back) is not a detach either. Re-attaching takes
     * a downward move: a shrink's clamp the resize observer already noted
     * arrives as a scroll event with no movement and the geometry
     * unchanged, and must not read as the reader reaching the bottom. */
    if (el.scrollHeight >= lastScrollHeight && el.clientHeight === lastClientHeight) {
      if (el.scrollTop < lastScrollTop - 1 && gap(el) > 1) {
        atBottom = false;
      } else if (gap(el) < PIN_PX && el.scrollTop > lastScrollTop) {
        atBottom = true;
      }
    }
    noteScroll(el);
  }

  function onWheel(event: WheelEvent) {
    gestures++;
    if (event.ctrlKey) return; // pinch/ctrl-wheel is zoom, not scrolling
    const el = scroller;
    if (event.deltaY < 0 && el && canScroll(el)) atBottom = false;
    else if (event.deltaY > 0 && el && gap(el) < PIN_PX) atBottom = true;
  }

  function onTouchStart(event: TouchEvent) {
    touchY = event.touches.length === 1 ? (event.touches[0]?.clientY ?? null) : null;
  }

  function onTouchMove(event: TouchEvent) {
    gestures++;
    if (event.touches.length !== 1) {
      touchY = null; // a second finger is a pinch, not a scroll
      return;
    }
    const y = event.touches[0]?.clientY;
    const el = scroller;
    if (touchY !== null && y !== undefined && y > touchY + 4 && el && canScroll(el)) {
      atBottom = false;
    } else if (touchY !== null && y !== undefined && y < touchY - 4 && el && gap(el) < PIN_PX) {
      atBottom = true;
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
    if (!el || atBottom) return;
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

  /* Alt+↑/↓ mirror the up/down buttons while the chat pane has focus — never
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

  const stepLine = $derived(
    generatingKind !== "compaction" && live !== null && live.stepCount !== null && live.limit !== null
      ? stepProgress(live.stepCount, live.limit)
      : "",
  );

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
  const tailFence = $derived(live === null ? null : openFenceTail(currentStep(live).tail));

  /* Follow visible growth of the message column while pinned: a resize
   * observer fires after layout, so a chunk that adds a line, a landed
   * reply, a notice, all scroll the bottom into view — and hidden growth
   * (reasoning buffered while Streaming is off) does nothing, since nothing
   * on screen resized. Without ResizeObserver (jsdom) there is no follow. */
  /* The scroller too: a banner or notice arriving below it shrinks the
   * view without moving scrollTop, so no scroll event says we left the
   * bottom. */
  $effect(() => {
    const column = messagesColumn;
    const el = scroller;
    if (!column || !el || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => onColumnResize());
    observer.observe(column);
    observer.observe(el);
    return () => observer.disconnect();
  });
</script>

<script module lang="ts">
  let stripCount = 0;
</script>

{#snippet forkMenu(messageId: string, fromUser: boolean)}
  <span class="more-wrap">
    <button
      type="button"
      class="tool more"
      aria-label="More actions"
      aria-haspopup="menu"
      aria-expanded={menuOpen === messageId}
      onclick={(event) => void toggleMenu(event, messageId)}>⋯</button
    >
    {#if menuOpen === messageId}
      <span class="more-menu" class:up={menuUp} role="menu">
        <button
          type="button"
          role="menuitem"
          onclick={() => {
            menuOpen = null;
            forkAt = { id: messageId, fromUser };
          }}>Fork from here</button
        >
        {#if !fromUser && regenerable(messageId)}
          {@render regenerateItem()}
        {/if}
      </span>
    {/if}
  </span>
{/snippet}

{#snippet regenerateItem()}
  <button
    type="button"
    role="menuitem"
    aria-disabled={undoBusy ? "true" : undefined}
    onclick={() => {
      menuOpen = null;
      void regenerateLast();
    }}>Regenerate</button
  >
{/snippet}

{#snippet regenerateMenu(messageId: string)}
  <span class="more-wrap">
    <button
      type="button"
      class="tool more"
      aria-label="More actions"
      aria-haspopup="menu"
      aria-expanded={menuOpen === messageId}
      onclick={(event) => void toggleMenu(event, messageId)}>⋯</button
    >
    {#if menuOpen === messageId}
      <span class="more-menu" class:up={menuUp} role="menu">
        {@render regenerateItem()}
      </span>
    {/if}
  </span>
{/snippet}

{#snippet copiedSeam()}
  <div class="seam copied-seam" role="separator" aria-label="Copied up to here">
    <span class="seam-label">copied up to here</span>
  </div>
  {#if copiedSentMail}
    <p class="copied-mail">{forkMailText(forkedFrom?.number ?? null)}</p>
  {/if}
{/snippet}

{#snippet seam()}
  <!-- M4: the compaction seam — everything above goes upstream as the
       summary block, everything below verbatim. -->
  <div class="seam" role="separator" aria-label="Compacted here">
    <span class="seam-label">✂ compacted here</span>
    <button type="button" class="view-summary" onclick={() => (summaryOpen = true)}>
      ▸ view summary
    </button>
  </div>
{/snippet}

{#snippet noticeBody(value: NoticeText)}{#if typeof value === "string"}{value}{:else}{#each value as part, index (index)}{#if part.file !== undefined && projectId !== null}{@const file = part.file}<a class="file-link" href={build(fileRoute(file))} onclick={(event) => openFile(event, file)}>{part.text}</a>{:else}{part.text}{/if}{/each}{/if}{/snippet}

{#snippet changedCallout(entry: ChangedEntry)}
  {#if projectId !== null}
    <ChangedFiles
      {projectId}
      files={entry.files}
      onmore={() => openFold(entry.fold)}
      {onnavigate}
      onundo={undoTarget !== null && undoTarget.replyId === entry.last ? () => void undoLast() : null}
      {undoBusy}
    />
  {/if}
{/snippet}

{#snippet turnNotice(text: string, dismiss: () => void)}
  <!-- A per-turn advisory (the model could not be sent this turn's images,
       for instance): quiet, above the reply it applies to. -->
  <div class="turn-notice" role="status">
    <span>{text}</span>
    <button class="dismiss" aria-label="Dismiss notice" onclick={dismiss}>×</button>
  </div>
{/snippet}

<div class="chat" bind:this={root}>
  {#if loadError}
    <p class="hint error">{loadError}</p>
    <p class="hint">
      <button type="button" class="secondary retry-load" onclick={retryLoad}>Try again</button>
    </p>
  {:else if !loaded}
    <p class="hint">Loading…</p>
  {:else}
    <div class="column chat-head">
      {#if systemPrompt !== null || projectId !== null}
        <!-- M4: the pinned prompt opens in a dialog from here, above the
             transcript's scroll container — the M3 strip expanded in place
             and scrolled the reader to the top. A project chat always has it:
             the viewer says whether its model can read the files. -->
        <button
          type="button"
          class="sys-prompt"
          title={projectId !== null ? "View the system prompt and tools" : "View the system prompt"}
          onclick={() => (promptOpen = true)}
        >
          {systemPromptLabel(systemPromptName, projectId !== null)}
        </button>
      {/if}
      <!-- M15: formatted by default; plain shows the text exactly as stored.
           Remembered per chat in this browser. -->
      <button type="button" class="format-toggle" aria-pressed={plainText} onclick={togglePlain}>
        {plainText ? "Show formatted" : "Show plain text"}
      </button>
    </div>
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
          {#if forkedFrom !== null}
            {@const source = forkedFrom}
            <p class="forked-from">
              {#if source.id !== null}{@const sourceId = source.id}<a
                  href={build({ kind: "chat", id: sourceId })}
                  onclick={(event) => {
                    if (!plainLeftClick(event)) return;
                    event.preventDefault();
                    onnavigate?.({ kind: "chat", id: sourceId });
                  }}><RevealedText text={forkedFromText(source.number, source.title)} /></a
                >{:else}<RevealedText text={forkedFromText(source.number, source.title)} />{/if}
              on {separatorLabel(source.at)}
            </p>
          {/if}
          {#each items as item, itemIndex (item.kind === "fold" ? item.key : item.message.id)}
            {#if startsNewDay(itemIndex)}
              <div class="day-sep" role="separator">
                <span>{separatorLabel(firstRow(item)?.created_at ?? "")}</span>
              </div>
            {/if}
            {#if item.kind === "fold"}
              {@const open = foldOpen[item.key] ?? false}
              {#if projectId !== null && sweptFold !== item.key && proposedAt.has(item.key)}
                <!-- What the reply proposed instead of changing, at its top. -->
                {@const proposed = proposedAt.get(item.key)!}
                <ProposedChanges
                  conversationId={id}
                  {projectId}
                  turnId={proposed.turnId}
                  items={proposed.items}
                  board={proposals}
                  running={runningTurn !== null && runningTurn === proposed.turnId}
                  onmore={() => openFold(item.key)}
                  {onnavigate}
                />
              {/if}
              {#if sweptFold !== item.key && changedFiles.has(item.key)}
                <!-- What the reply changed, at its top, outside the fold. -->
                {@render changedCallout(changedFiles.get(item.key)!)}
              {/if}
              <!-- A tool turn's steps, folded into one line that says what
                   happened. No data-message-id here or below: a tap inside a
                   result reveals no row's meta. -->
              <div class="tool-fold" data-fold={item.key}>
                <button
                  type="button"
                  class="fold-toggle"
                  aria-expanded={open}
                  onclick={() => (foldOpen[item.key] = !open)}
                >
                  <span class="arrow" aria-hidden="true">{open ? "▾" : "▸"}</span>
                  <span>{foldLabel(item.turn.steps)}</span>
                </button>
                {#if open}
                  <div class="fold-steps">
                    {#each item.turn.steps as step, stepIndex (stepIndex)}
                      <div class="fold-step">
                        {#if step.row !== null && step.row.reasoning != null && step.row.reasoning !== ""}
                          {@const rowId = step.row.id}
                          <Reasoning
                            text={step.row.reasoning}
                            open={reasoningOpen[rowId] ?? false}
                            ontoggle={(next) => (reasoningOpen[rowId] = next)}
                            plain={plainText}
                          />
                        {/if}
                        {#if step.row !== null && step.row.content.trim() !== ""}
                          <div class="step-text">{#if plainText}<div class="plain-view">{step.row.content}</div>{:else}<Markdown source={step.row.content} />{/if}</div>
                        {/if}
                        <ul class="chips">
                          {#each pairCalls(step) as pair, pairIndex (pairIndex)}
                            <li>
                              <ToolChip
                                conversationId={id}
                                {projectId}
                                stepId={step.row?.id ?? null}
                                call={pair.call}
                                result={pair.result}
                                {chats}
                                board={proposals}
                                running={runningTurn !== null && item.turn.user?.id === runningTurn}
                                {onnavigate}
                              />
                            </li>
                          {/each}
                        </ul>
                      </div>
                    {/each}
                  </div>
                {/if}
              </div>
              {#if item.turn.final === null}
                <!-- A turn with no answer — kept at its file change limit, or
                     its file changes not taken back yet: its notices, under
                     its steps. -->
                {#each turnNotices[item.key] ?? [] as text, index (index)}
                  {@render turnNotice(allAppliedAt.has(item.key) ? appliedKeptText(text) : text, () => dismissTurnNotice(item.key, index))}
                {/each}
                {#if unappliedAt.has(item.key)}
                  <p class="unapplied-line">{unappliedAt.get(item.key)}</p>
                {/if}
                {#if answeredAt.has(item.key)}
                  {@const answered = answeredAt.get(item.key)!}
                  <AnsweredLine
                      answers={answered.answers}
                      carried={answered.carried}
                      leftWaiting={answered.leftWaiting}
                      {chats}
                      {onnavigate}
                    />
                {/if}
              {/if}
              {#if undoTarget !== null && undoTarget.replyId !== null && item.ids.includes(undoTarget.replyId)}
                <!-- A turn that ended on a step (kept at the change limit, or its
                     answer never landed). -->
                <div class="msg-tools">
                  <button
                    type="button"
                    class="tool undo"
                    aria-disabled={undoBusy ? "true" : undefined}
                    onclick={() => void undoLast()}>Undo</button
                  >
                  {#if undoTarget?.replyId != null && regenerable(undoTarget.replyId)}
                    {@render regenerateMenu(undoTarget.replyId)}
                  {/if}
                </div>
              {/if}
              {#if summary !== null && item.ids.includes(summary.upto_message_id)}
                {@render seam()}
              {/if}
              {#if lastCopiedId !== null && item.ids.includes(lastCopiedId)}
                {@render copiedSeam()}
              {/if}
            {:else}
              {@const message = item.message}
              {#if message.role === "user"}
                <div
                  class="user-msg"
                  class:auto={message.origin === "auto"}
                  data-message-id={message.id}
                  title={messageMeta(message)}
                >
                  {#if message.origin === "auto"}
                    <!-- Started by the app, not typed: what it answers or reads. -->
                    <div class="auto-label">{autoBubbleLabel(message.mail, chats)}</div>
                  {/if}
                  <!-- What the turn carried from other chats comes first, as the model read it. -->
                  {#each message.mail ?? [] as piece (piece.id)}
                    <MailBlock {piece} {chats} {onnavigate} />
                  {/each}
                  {#if message.attachments.length > 0}
                    <AttachmentList attachments={message.attachments} {onnavigate} />
                  {/if}
                  {#if message.content !== "" && !plainText && typedByUser(message)}
                    <div class="user-md"><Markdown source={message.content} user chats={mentionList(message.content)} mentions={projectId !== null} /></div>
                  {:else if message.content !== ""}
                    <div class="user-text">{#if projectId !== null}<MentionText
                          text={message.content}
                          {chats}
                          {onnavigate}
                        />{:else}{message.content}{/if}</div>
                  {/if}
                  {#if revealedId === message.id}
                    <div class="stamp">{messageMeta(message)}</div>
                  {/if}
                </div>
                {@const userUndo = undoTarget !== null && undoTarget.replyId === null && undoTarget.userId === message.id}
                {#if message.content !== "" || userUndo}
                  <!-- Beside the bubble, not in it: the bubble is the message. -->
                  <div class="msg-tools user-tools">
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
                    {#if userUndo}
                      <button
                        type="button"
                        class="tool undo"
                        aria-disabled={undoBusy ? "true" : undefined}
                        onclick={() => void undoLast()}>Undo</button
                      >
                    {/if}
                    {#if message.content !== ""}
                      {@render forkMenu(message.id, true)}
                    {/if}
                  </div>
                {/if}
              {:else}
                <div class="assistant-msg" data-message-id={message.id} title={messageMeta(message)}>
                  {#each turnNotices[message.id] ?? [] as text, index (index)}
                    {@render turnNotice(allAppliedAt.has(message.id) ? appliedKeptText(text) : text, () => dismissTurnNotice(message.id, index))}
                  {/each}
                  {#if message.reasoning != null && message.reasoning !== ""}
                    <Reasoning
                      text={message.reasoning}
                      open={reasoningOpen[message.id] ?? false}
                      ontoggle={(next) => (reasoningOpen[message.id] = next)}
                      plain={plainText}
                    />
                  {/if}
                  {#if plainText}
                    <div class="plain-view">{message.content}</div>
                  {:else}
                    <Markdown source={message.content} />
                  {/if}
                  {#if finishReasons[message.id] === "length"}
                    <!-- One cap since M5.2, reserved whole by the gate, so the cut really
                         was at the model's configured maximum — nothing to suggest. -->
                    <div class="truncated">Cut off at the maximum response length — ask to continue.</div>
                  {:else if finishReasons[message.id] === "content_filter"}
                    <div class="truncated">Cut off here by the model's content filter.</div>
                  {:else if finishReasons[message.id] === "cut"}
                    <div class="truncated">
                      The connection to the model ended early, so this reply may be incomplete — ask to continue, or
                      Regenerate.
                    </div>
                  {/if}
                  {#if unappliedAt.has(message.id)}
                    <!-- Where the reader finishes, after anything the reply claimed. -->
                    <p class="unapplied-line">{unappliedAt.get(message.id)}</p>
                  {/if}
                  {#if answeredAt.has(message.id)}
                    {@const answered = answeredAt.get(message.id)!}
                    <AnsweredLine
                      answers={answered.answers}
                      carried={answered.carried}
                      leftWaiting={answered.leftWaiting}
                      {chats}
                      {onnavigate}
                    />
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
                        <button
                          type="button"
                          class="tool undo"
                          aria-disabled={undoBusy ? "true" : undefined}
                          onclick={() => void undoLast()}
                        >
                          Undo
                        </button>
                      {/if}
                      {#if message.content === "" && regenerable(message.id)}
                        {@render regenerateMenu(message.id)}
                      {/if}
                      {#if message.content !== ""}
                        {@render forkMenu(message.id, false)}
                        {#if message.copied_model != null && message.copied_model !== model}
                          <span class="copied-model" title={`Written by ${message.copied_model}`}
                            ><span class="sr-only">{"Written by "}</span>{message.copied_model}</span
                          >
                        {/if}
                      {/if}
                      {#if revealedId === message.id}
                        <span class="stamp">{messageMeta(message)}</span>
                      {/if}
                    </div>
                  {/if}
                </div>
              {/if}
              {#if summary !== null && message.id === summary.upto_message_id}
                {@render seam()}
              {/if}
              {#if message.id === lastCopiedId}
                {@render copiedSeam()}
              {/if}
            {/if}
          {/each}
          {#if pendingUser !== null && pendingStartsNewDay()}
            <div class="day-sep" role="separator"><span>{separatorLabel(new Date(serverNow()).toISOString())}</span></div>
          {/if}
          {#if pendingUser !== null}
            <div class="user-msg">
              {#each pendingMail as piece (piece.id)}
                <MailBlock {piece} {chats} {onnavigate} />
              {/each}
              {#if pendingShown.length > 0}
                <AttachmentList attachments={pendingShown} {onnavigate} />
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
              {#if pendingUser !== "" && !plainText}
                <div class="user-md"><Markdown source={pendingUser} user chats={mentionList(pendingUser)} mentions={projectId !== null} /></div>
              {:else if pendingUser !== ""}
                <div class="user-text">{#if projectId !== null}<MentionText
                      text={pendingUser}
                      {chats}
                      {onnavigate}
                    />{:else}{pendingUser}{/if}</div>
              {/if}
            </div>
            {#if pendingUser !== ""}
              <!-- The stored row's Copy row, reserved, so the landing adds no
                   height above the reply. -->
              <div class="msg-tools user-tools reserve" aria-hidden="true">
                <button type="button" class="tool" tabindex="-1">Copy</button>
              </div>
            {/if}
          {/if}
          {#if live !== null && liveShown}
            <div class="assistant-msg live-turn" bind:this={liveTurn}>
              {#if projectId !== null && liveFiles.length > 0}
                <ChangedFiles {projectId} live={liveFiles} />
              {/if}
              {#if waitLine !== null && !waitBelow}
                <div class="turn-notice waiting" role="status"><span>{waitLine}</span></div>
              {/if}
              {#each live.notices as text, index (index)}
                {@render turnNotice(text, () => dismissLiveNotice(index))}
              {/each}
              {#each live.steps as step, stepIndex (stepIndex)}
                {#if stepVisible(step)}
                  {@const current = stepIndex === lastLiveIndex}
                  <div class="live-step">
                    {#if step.reasoningShown && step.reasoning !== ""}
                      <Reasoning
                        text={step.reasoning}
                        live={step.reasoningLive}
                        startedAt={step.reasoningStarted}
                        open={liveReasoningOpen[stepIndex] ?? false}
                        ontoggle={(next) => (liveReasoningOpen[stepIndex] = next)}
                        plain={plainText}
                      />
                    {/if}
                    {#if step.revealed && plainText && step.content.trim() !== ""}
                      <div class="plain-view">{step.content}</div>
                    {:else if step.revealed && (step.closed.length > 0 || step.tail.trim() !== "")}
                      <div class="stream-blocks">
                        {#each step.closed as block, index (index)}
                          {#if block.trim() !== ""}
                            <div class="stream-block"><Markdown source={block} /></div>
                          {/if}
                        {/each}
                        {#if step.tail.trim() !== ""}
                          {#if current && tailFence !== null}
                            <!-- Open fence: append-only <code> node; horizontal
                                 scroll survives every chunk. -->
                            <div class="stream-block">
                              <StreamCode code={tailFence.code} lang={tailFence.lang} />
                            </div>
                          {:else}
                            <!-- Non-fence tail (paragraph, list, table…): patched
                                 in place, so nested scrollables keep their node. -->
                            <div class="stream-block">
                              <Markdown source={step.tail} live={current} />
                            </div>
                          {/if}
                        {/if}
                      </div>
                    {/if}
                    {#if step.revealed && step.calls.length > 0}
                      <!-- Plain lines while the reply runs: the events carry no
                           arguments or results, so there is nothing to open. -->
                      <ul class="live-chips">
                        {#each step.calls as call, callIndex (callIndex)}
                          {@const kept = call.result !== null && (call.result.proposal !== null || call.result.duplicate)}
                          <li
                            class="live-chip"
                            class:error={call.result !== null && !call.result.ok && !call.result.deferred && !kept}
                            class:deferred={call.result?.deferred === true}
                          >
                            {#if call.result?.ok && call.result.sent}
                              <bdi><RevealedText text={sentLabel(call.result.sent, chats)} /></bdi>
                            {:else}
                              <bdi
                                >{#each slashParts(call.result?.summary ?? call.summary) as part, index (index)}{#if index > 0}<wbr
                                    />{/if}<RevealedText text={part} />{/each}</bdi
                              >
                            {/if}
                            {#if call.result?.proposal}
                              {@const what = `${proposalVerb(call.result.proposal)} ${call.result.proposal.path}`}
                              <span class="live-proposal"
                                >{" · "}<bdi
                                  >{#each slashParts(what) as part, index (index)}{#if index > 0}<wbr />{/if}<RevealedText
                                      text={part}
                                    />{/each}</bdi
                                ></span
                              >
                            {/if}
                            {#if call.result === null}<span class="pending" aria-hidden="true">…</span>{/if}
                          </li>
                        {/each}
                      </ul>
                    {/if}
                  </div>
                {/if}
              {/each}
              {#if waitLine !== null && waitBelow}
                <div class="turn-notice waiting below" role="status"><span>{waitLine}</span></div>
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
                : connectionLost
                  ? "Connection lost, trying again"
                : sentWaiting
                  ? "Checking whether your message was sent"
                : queuedAtGate
                  ? waitShort.replace("…", "")
                  : automaticHold !== null
                    ? holderText(automaticHold.for, chats)
                    : "Generating response"}
            >
              <span class="spinner"></span>
              {#if generatingKind === "compaction"}
                <span class="compacting">Compacting…</span>
              {:else if connectionLost}
                <span class="compacting">Connection lost — trying again…</span>
              {:else if sentWaiting}
                <span class="compacting">Checking whether your message was sent…</span>
              {:else if queuedAtGate}
                <span class="compacting">{waitShort}</span>
              {:else if automaticHold !== null}
                <span class="compacting holder">{holderText(automaticHold.for, chats)}…</span>
              {/if}
              {#if stepLine !== ""}
                <span class="steps" aria-hidden="true">{stepLine}</span>
              {/if}
              {#if elapsedLabel !== null}
                <!-- Ticks every second: out of the status voice. -->
                <span class="elapsed" aria-hidden="true">{elapsedLabel}</span>
              {/if}
            </div>
            <!-- The step count's own voice, there from the start of the reply
                 and changed only by a step. -->
            <span class="sr-only step-status" role="status">{stepLine}</span>
          {/if}
        </div>
      </div>
      <!-- The turn-navigation cluster, always shown in the margin kept for it:
           prev/next user-message boundaries + jump to latest (greyed at the
           bottom). Alt+↑/↓ mirror the arrows. -->
      <div class="turn-nav">
        <button
          class="turn"
          aria-label="Previous user message"
          title="Previous user message (Alt+↑)"
          onclick={() => jumpTurn(-1)}
        >
          <Icon name="chevron-up" />
        </button>
        <button
          class="turn"
          aria-label="Next user message"
          title="Next user message (Alt+↓)"
          onclick={() => jumpTurn(1)}
        >
          <Icon name="chevron-down" />
        </button>
        <button
          class="turn"
          aria-label="Jump to latest"
          title="Jump to latest"
          aria-disabled={atBottom ? "true" : undefined}
          onclick={jumpToLatest}
        >
          <Icon name="to-bottom" />
        </button>
      </div>
    </div>
    <div class="column bottom">
      {#if sendError}
        <div class="notice" role="alert">
          <span>
            {@render noticeBody(sendError)}
            {#if limitLinkFor === sendError}
              <a
                class="limit-link"
                href="/admin"
                onclick={openAdmin}>{LIMIT_LINK_TEXT}</a
              >
            {/if}
          </span>
          <button class="dismiss" aria-label="Dismiss" onclick={() => (sendError = null)}>
            ×
          </button>
        </div>
      {/if}
      {#if toolsNotice !== null}
        <!-- The tools the next reply is sent with differ from the last
             reply's: said once above the composer until a reply lands. -->
        <div class="notice quiet tools-changed" role="status">
          <span>{toolsNotice}</span>
          <button class="dismiss" aria-label="Dismiss" onclick={() => (toolsNoticeDismissed = toolsChanged)}>
            ×
          </button>
        </div>
      {/if}
      {#if cancelNotice}
        <!-- A cancel is a user action, not a failure — quiet styling. -->
        <div class="notice quiet" role="status">
          <span>{@render noticeBody(cancelNotice)}</span>
          <button class="dismiss" aria-label="Dismiss" onclick={() => (cancelNotice = null)}>
            ×
          </button>
        </div>
      {/if}
      {#if earlierNotice}
        <div class="notice quiet earlier" role="status">
          <span>{@render noticeBody(earlierNotice)}</span>
          <button class="dismiss" aria-label="Dismiss" onclick={() => (earlierNotice = null)}>
            ×
          </button>
        </div>
      {/if}
      {#if keptNotice}
        <div class="notice quiet kept" role="status">
          <span>{keptNotice}</span>
          <button class="dismiss" aria-label="Dismiss" onclick={() => (keptNotice = null)}>
            ×
          </button>
        </div>
      {/if}
      {#if tooLongNotice}
        <div class="notice quiet too-long" role="status">
          <span>{tooLongNotice}</span>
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
          <span>{@render noticeBody(overflowNotice)}</span>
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
            {#if availability?.reason === "endpoint_removed"}
              This model's endpoint was removed.
              {#if lastFinishedId !== null}{@const at = lastFinishedId}<button
                  type="button"
                  class="new-chat-link"
                  onclick={() => (forkAt = { id: at, fromUser: false })}>Continue with another model</button
                >{" or "}{/if}<a class="new-chat-link" href={build(newChatRoute())} onclick={openNewChat}
                >{lastFinishedId !== null ? "start a new chat" : "Start a new chat"}</a
              >
            {:else if availability?.reason === "model_disabled"}
              <strong>{model}</strong> was disabled by an admin.
            {:else if availability?.reason === "model_not_listed"}
              <strong>{model}</strong> is currently unavailable: it is not listed on its endpoint —
              it may need to be started.
            {:else}
              <strong>{model}</strong> is currently unavailable: its endpoint is unreachable.
            {/if}
          </span>
          {#if availability?.reason !== "model_disabled" && availability?.reason !== "endpoint_removed"}
            <button class="retry" disabled={checking} onclick={() => void check()}>
              {checking ? "Checking…" : "Retry"}
            </button>
          {/if}
          {#if availability?.reason !== "endpoint_removed" && lastFinishedId !== null}
            {@const at = lastFinishedId}
            <button class="retry" onclick={() => (forkAt = { id: at, fromUser: false })}>Continue with another model</button>
          {/if}
        </div>
      {/if}
      {#if autoWait !== null}
        <p class="auto-wait" role="status">{autoWait}</p>
      {/if}
      {#if projectId !== null}
        <!-- What waits here scrolls as one, so on a phone it never squeezes
             the transcript out. -->
        <div class="waiting-stack">
          <WaitingQuestions
            pieces={inboxShown}
            answering={answeringShown}
            {chats}
            busy={answerBusy}
            notingId={noteTarget?.id ?? null}
            onanswer={answerNow}
            onsendnow={sendArrived}
            onnote={answerWithNote}
            ondismissed={questionDismissed}
            onchanged={() => resyncMessages()}
            onemptied={() => focusComposer(true)}
            {onnavigate}
            hint={relayedHint !== null ? relayedHintId : null}
          />
          <WaitingMail
            pieces={waitingShown}
            {chats}
            {onnavigate}
            ondismissed={mailDismissed}
            onchanged={() => resyncMessages()}
            onemptied={() => focusComposer(true)}
            sendBusy={answerBusy}
            onsendnow={sendWaitingNow}
            hint={relayedHint !== null ? relayedHintId : null}
          />
          {#if relayedHint !== null}
            <div class="relayed-hint">
              <p class="hint-line">{RELAYED_SHORT_HINT}</p>
              <details class="hint-why">
                <summary>Why?</summary>
                <p id={relayedHintId}>{relayedHint}</p>
              </details>
            </div>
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
          mailTokens={waitingShown.length > 0 ? (context.waiting_mail_estimate ?? 0) : 0}
          disabledReason={compactBlocked}
          plan={compactPlan}
          onCompact={() => void compact()}
        />
      {/if}
      <!-- Always here, so the strip's sentence is voiced as it goes up. -->
      <p class="sr-only" aria-live="polite">{stripSaid}</p>
      {#if noteTarget !== null}
        <!-- Answer with a note…: the chat's own next message is the answer;
             the composer is described by the strip while it is up. -->
        <div class="answer-strip">
          <Icon name="mail" />
          <span id={stripId}>{stripSaid}</span>
          <button
            type="button"
            class="answer-cancel"
            aria-label={`Cancel answering ${possessive(noteTarget.asker)} question`}
            onclick={cancelNote}>Cancel</button
          >
        </div>
      {/if}
      <Composer
        bind:value={draft}
        bind:toggles
        bind:attachments
        {reasoning}
        bind:reasoningLevel
        {uploadTarget}
        project={projectAttach}
        {vision}
        {pictureTokens}
        reservedSlots={carriedStubs.length}
        mentions={mentionContext}
        carrying={waitingShown.length > 0 || noteTarget !== null}
        describedby={noteTarget !== null ? stripId : undefined}
        disabled={composerDisabled}
        busy={generating}
        automatic={generating && automaticHold !== null ? holdHint(automaticHold.for, chats) : null}
        {cancelling}
        placeholder={generating && automaticHold === null
          ? generatingKind === "compaction"
            ? "Compacting…"
            : queuedAtGate
              ? waitShort
              : "Generating…"
          : "Message"}
        onsend={send}
        oncancel={cancel}
      />
    </div>
    {#if summaryOpen && summary !== null}
      <SummaryDialog {summary} onclose={() => (summaryOpen = false)} />
    {/if}
    {#if forkAt !== null}
      <ForkDialog
        conversationId={id}
        atMessageId={forkAt.id}
        sourceTitle={chatTitle ?? ""}
        {endpointId}
        {model}
        fromUser={forkAt.fromUser}
        onforked={(made) => {
          forkAt = null;
          onnavigate?.({ kind: "chat", id: made.id });
        }}
        onclose={() => (forkAt = null)}
      />
    {/if}
    {#if promptOpen && (systemPrompt !== null || projectId !== null)}
      <SystemPromptViewer
        name={systemPromptName}
        body={systemPrompt}
        tools={chatTools}
        project={projectId !== null}
        hadTools={messages.some((row) => row.role === "tool")}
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
    min-height: min(30dvh, 14rem);
  }

  .scroll {
    flex: 1;
    overflow-y: auto;
    /* The containing block for the transcript's screen-reader-only text:
       without it that text escapes the scroller and stretches the page. */
    position: relative;
    container-type: inline-size;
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

  .format-toggle {
    margin-left: auto;
    flex: none;
    background: none;
    color: var(--fg-dim);
    border: 1px solid var(--border);
    border-radius: 999px;
    padding: 0.15rem 0.65rem;
    font: inherit;
    font-size: 0.8rem;
    cursor: pointer;
  }

  .format-toggle:hover {
    color: var(--fg);
  }

  .chat-head {
    gap: 0.5rem;
  }

  .plain-view {
    white-space: pre-wrap;
    overflow-wrap: break-word;
  }

  .user-md :global(.md > :first-child) {
    margin-top: 0;
  }

  .user-md :global(.md > :last-child) {
    margin-bottom: 0;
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

  /* An automatic reply's starting row is the app's, not the user's words:
   * a neutral surface instead of the user's tint, labelled. */
  .user-msg.auto {
    background: var(--bg-elev);
    border: 1px solid var(--border);
  }

  .auto-label {
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--fg-dim);
  }

  /* The third wait line, where what waits here is listed. */
  .auto-wait {
    margin: 0 0 0.5rem;
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  .relayed-hint {
    margin: 0 0 0.6rem;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .relayed-hint p {
    margin: 0;
  }

  .hint-why summary {
    cursor: pointer;
    width: fit-content;
  }

  .hint-why p {
    margin-top: 0.25rem;
  }

  /* Positioned: it scrolls, and holds the lists' hidden text. A floor under
     the transcript and a cap here keep both on screen, at every width: the
     lists inside have no cap of their own. */
  .bottom > .waiting-stack {
    position: relative;
    flex-shrink: 1;
    min-height: 0;
    max-height: min(30dvh, 20rem);
    overflow-y: auto;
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

  /* The composer's next message answers a question. */
  .answer-strip {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem;
    margin-bottom: 0.5rem;
    padding: 0.35rem 0.6rem;
    border: 1px solid var(--accent);
    border-radius: 8px;
    font-size: 0.85rem;
    overflow-wrap: anywhere;
  }

  .answer-cancel {
    background: none;
    border: 0;
    padding: 0;
    font: inherit;
    color: var(--accent-text);
    text-decoration: underline;
    cursor: pointer;
  }

  .assistant-msg {
    align-self: stretch;
    min-width: 0;
  }

  /* One text width for a reply: a live step, a stored answer and a folded
   * step (whose rail is 0.75rem + 2px) all start their text this far in, so
   * nothing re-wraps when a reply lands. Notices and the files callout stay
   * at the column's edge, live and stored alike. */
  .live-step,
  .assistant-msg:not(.live-turn) > :global(:not(.turn-notice)) {
    margin-left: calc(0.75rem + 2px);
  }

  /* The running reply's files callout, above its steps. */
  .live-turn > :global(.changed-files) {
    margin-bottom: 0.6rem;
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

  /* A copied reply written by another model than the chat's: one line,
     clipped, so the row keeps its height. */
  .copied-model {
    flex: 1 1 0;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-size: 0.75rem;
    color: var(--fg-dim);
  }

  .user-msg .stamp {
    align-self: flex-end;
  }

  .user-tools {
    justify-content: flex-end;
  }

  .user-tools.reserve {
    visibility: hidden;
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
   * hover, so it stays visible there. A tools row of its own (beside a user
   * bubble, or after a fold) appears with the element before it and with
   * itself. */
  @media (hover: hover) {
    .tool {
      opacity: 0;
      transition: opacity 0.15s ease;
    }

    .assistant-msg:hover .tool,
    :global(*):hover + .msg-tools .tool,
    .msg-tools:hover .tool,
    .msg-tools:focus-within .tool,
    .tool:focus-visible,
    .tool.done {
      opacity: 1;
    }
  }

  /* The stored render's rhythm between independently rendered blocks: there
   * paragraphs, lists, code and tables are 1em apart (collapsed margins, in
   * the text's own size, so the gap is in em too), so the landing moves nothing (two blockquotes in a row sit 0.5rem apart
   * stored, the one case that still differs). */
  .stream-blocks {
    display: flex;
    flex-direction: column;
    gap: 1em;
  }

  /* A live turn's steps: each request's strip, text and chips in order. */
  .live-step + .live-step {
    margin-top: 0.8rem;
  }

  .live-chips,
  .chips {
    list-style: none;
    margin: 0.5rem 0 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
  }

  /* As tall as the stored chip it becomes (ToolChip's 1.75rem head inside a
   * 1px border), so a step keeps its height when the reply lands. */
  .live-chip {
    font-size: 0.85rem;
    color: var(--fg-dim);
    padding-left: 0.6rem;
    border-left: 2px solid var(--border);
    overflow-wrap: anywhere;
    box-sizing: border-box;
    min-height: calc(1.75rem + 2px);
    display: flex;
    align-items: center;
  }

  .live-chip.error {
    border-left-style: dashed;
  }

  /* Not run yet: muted like every live chip, never dashed as a failure. */
  .live-chip.deferred {
    font-style: italic;
  }

  /* A file named in a notice: its link, in the notice's own colour. */
  .file-link {
    color: inherit;
    font-weight: 600;
  }

  .tool.undo[aria-disabled="true"] {
    cursor: default;
  }

  .turn-notice.below {
    margin: 0.6rem 0 0;
  }

  /* Under a fold with no answer the column's gap spaces it. */
  .messages > .turn-notice {
    margin-bottom: 0;
  }

  /* A stored tool turn's steps, folded to one line above its answer. */
  .tool-fold {
    align-self: stretch;
    min-width: 0;
  }

  .fold-toggle {
    display: inline-flex;
    align-items: baseline;
    gap: 0.4rem;
    min-height: 1.75rem;
    max-width: 100%;
    background: none;
    border: 1px solid var(--border);
    border-radius: 6px;
    color: var(--fg-dim);
    font: inherit;
    font-size: 0.85rem;
    padding: 0.2rem 0.6rem;
    cursor: pointer;
    text-align: left;
  }

  .fold-toggle:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .fold-toggle .arrow {
    font-size: 0.75rem;
  }

  .fold-steps {
    display: flex;
    flex-direction: column;
    gap: 0.8rem;
    margin-top: 0.6rem;
    padding-left: 0.75rem;
    border-left: 2px solid var(--border);
  }

  .steps {
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  .limit-link {
    color: inherit;
    font-weight: 600;
  }

  .truncated {
    margin-top: 0.35rem;
    font-size: 0.8rem;
    font-style: italic;
    color: var(--fg-dim);
  }

  /* Under a reply whose proposals wait: what it changed, plainly. */
  .unapplied-line {
    margin: 0.4rem 0 0;
    font-size: 0.85rem;
    color: var(--accent-text);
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

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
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

  /* The turn nav's margin, kept whether or not it shows, so nothing
     re-wraps on scrolling up: the room it takes from the pane's right edge
     (offset, 42 px, a gap) less what the centred column already leaves. */
  .column.messages {
    --nav-room: 60px;
    padding-right: max(1rem, calc(var(--nav-room) - max(0px, (100cqw - 45rem) / 2)));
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

  /* M15: icons, each target at least 40 px square. */
  .turn {
    display: flex;
    align-items: center;
    justify-content: center;
    min-width: 40px;
    min-height: 40px;
    background: none;
    color: var(--fg);
    border: 0;
    padding: 0;
    font: inherit;
    font-size: 1.1rem;
    line-height: 1;
    cursor: pointer;
  }

  .turn + .turn {
    border-top: 1px solid var(--border);
  }

  .turn:hover {
    background: var(--bg-hover);
  }

  .turn[aria-disabled="true"] {
    color: var(--fg-dim);
    opacity: 0.5;
    cursor: default;
  }

  .turn[aria-disabled="true"]:hover {
    background: none;
  }

  /* A column that gives way only in what waits: on a short screen the
     transcript keeps its floor, the composer and the notices their height,
     and the waiting stack takes what room the activity bar above leaves. */
  .bottom {
    display: flex;
    flex-direction: column;
    min-height: 0;
    padding-bottom: 1rem;
  }

  .bottom > :global(*) {
    flex-shrink: 0;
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
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem;
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.5rem 0.75rem;
    margin-bottom: 0.6rem;
    font-size: 0.9rem;
  }

  /* The words keep a readable width; the actions wrap below them. */
  .banner span {
    flex: 1 1 16rem;
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .banner .retry {
    flex: none;
  }

  .new-chat-link {
    color: var(--accent-text);
    font-weight: 600;
  }

  button.new-chat-link {
    background: none;
    border: 0;
    padding: 0;
    font: inherit;
    font-weight: 600;
    cursor: pointer;
    text-decoration: underline;
  }

  .forked-from {
    margin: 0 0 0.75rem;
    font-size: 0.8rem;
    color: var(--fg-dim);
    text-align: center;
  }

  .copied-mail {
    margin: 0.25rem 0 0.75rem;
    font-size: 0.75rem;
    color: var(--fg-dim);
    text-align: center;
  }

  .forked-from a {
    color: var(--accent-text);
  }

  .more-wrap {
    position: relative;
    display: inline-flex;
  }

  .more-menu {
    position: absolute;
    top: 100%;
    left: 0;
    z-index: 5;
    display: flex;
    flex-direction: column;
    min-width: 10rem;
    padding: 0.25rem;
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 8px;
    box-shadow: 0 4px 16px rgb(0 0 0 / 20%);
  }

  .user-tools .more-menu {
    left: auto;
    right: 0;
  }

  .more-menu.up {
    top: auto;
    bottom: 100%;
  }

  .more-menu button {
    background: none;
    border: 0;
    text-align: left;
    font: inherit;
    font-size: 0.85rem;
    color: var(--fg);
    padding: 0.5rem 0.6rem;
    border-radius: 6px;
    cursor: pointer;
    min-height: 2.25rem;
  }

  .more-menu button:hover,
  .more-menu button:focus-visible {
    background: var(--bg-hover);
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

    .column.messages {
      --nav-room: 56px;
      padding-right: max(0.75rem, calc(var(--nav-room) - max(0px, (100cqw - 45rem) / 2)));
    }
  }
</style>
