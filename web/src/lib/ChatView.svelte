<script lang="ts">
  import { onDestroy, onMount } from "svelte";
  import {
    api,
    ApiError,
    isSendCancelled,
    reattachStream,
    saveDraft,
    sendMessage,
    type Availability,
    type Message,
    type SendCancelled,
    type SendResult,
    type StreamEvent,
  } from "./api";
  import { advanceSegments, openFenceTail } from "./blocks";
  import Composer from "./Composer.svelte";
  import Markdown from "./Markdown.svelte";
  import Reasoning from "./Reasoning.svelte";
  import {
    describeSendError,
    describeStreamError,
    unavailableReasonFromSendError,
    unavailableReasonFromStreamError,
  } from "./sendFailure";
  import StreamCode from "./StreamCode.svelte";
  import { localTimeLabel, parseTimestamp, serverNow } from "./time";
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
    onupdated,
  }: {
    id: string;
    /* First message of a just-created conversation; sent on mount. */
    pendingSend?: string;
    onupdated: () => void;
  } = $props();

  /* The in-progress assistant turn. `closed` blocks are FROZEN — rendered via
   * a keyed each and never mutated after being pushed, so selection in
   * finished text survives chunks; only `tail` re-renders. */
  interface Live {
    reasoning: string;
    reasoningLive: boolean;
    reasoningStarted: number | null;
    content: string;
    closed: string[];
    tail: string;
  }

  type Outcome = "done" | "error" | "cancelled" | "closed";

  const CANCELLED_NOTICE = "Cancelled — your message is back in the composer.";

  let messages = $state<Message[]>([]);
  let model = $state("");
  let loaded = $state(false);
  let loadError = $state<string | null>(null);
  let draft = $state("");
  /* Composer toggle state: provisionally the synchronous uid-scoped defaults
   * (hard defaults until the uid is known — M1.9 audit D5), re-seeded
   * authoritatively in init() where composer_prefs (M1.5 per-conversation
   * memory) win over the awaited stored defaults. Bound into the Composer,
   * which stays hidden until init() finishes. */
  let toggles = $state<Toggles>(loadToggles());
  let pendingUser = $state<string | null>(null);
  let generating = $state(false);
  let cancelling = $state(false);
  let sendError = $state<string | null>(null);
  /* The user's Cancel landed: neutral notice, NOT an error. */
  let cancelNotice = $state<string | null>(null);
  let availability = $state<Availability | null>(null);
  let scroller = $state<HTMLElement | undefined>(undefined);
  let atBottom = $state(true);
  let live = $state<Live | null>(null);
  /* Elapsed-timer anchor (epoch ms, on the SERVER's clock — M1.9 audit D9):
   * the server's generating_since on open/reattach, serverNow() for a fresh
   * send; the ticking side uses serverNow() too, so the client's clock skew
   * cancels out of the arithmetic and a late-attaching device still shows
   * true elapsed time. */
  let generatingSince = $state<number | null>(null);
  let nowTick = $state(serverNow());
  /* The Markdown-rendered live tail (non-fence): measured before and restored
   * after each re-render so a horizontally scrolled table keeps its place. */
  let tailEl = $state<HTMLElement | undefined>(undefined);
  /* finish_reason is not part of the stored Message shape — it arrives with
   * the send result / done event, so the truncation footer is session-local. */
  let finishReasons = $state<Record<string, string>>({});

  let lastSavedDraft = "";
  let lastSavedPrefs = "";
  let tailScrollLefts: number[] = [];
  let lastSendToggles: Toggles | null = null;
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
      content: "",
      closed: [],
      tail: "",
    };
  }

  function sleep(ms: number): Promise<void> {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  async function init() {
    /* The uid-scoped defaults (M1.9, audit D5) arrive async; fetch them in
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
    messages = detail.messages;
    model = detail.model;
    /* Per-conversation toggle memory: composer_prefs (when ever saved) wins
     * over the uid-scoped localStorage seed. Marked saved either way so
     * merely opening a conversation never writes prefs — only a user change
     * does. */
    toggles = prefsToToggles(detail.composer_prefs ?? null, await seedPromise);
    lastSavedPrefs = JSON.stringify(togglesToPrefs(toggles));
    if (detail.draft !== null && pendingSend === undefined) {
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
        await watchLive(null);
      } finally {
        generating = false;
        cancelling = false;
      }
    } else if (pendingSend !== undefined) {
      await sendContent(pendingSend);
    }
  }

  async function check() {
    try {
      availability = await api.conversations.availability(id);
    } catch {
      availability = { available: false, reason: "endpoint_unreachable" };
    }
  }

  /* Re-check every 30s while unavailable, but only when the tab is visible;
   * returning to the tab checks immediately. Recovery clears the banner. */
  $effect(() => {
    if (availability === null || availability.available) return;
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

  const composerDisabled = $derived(availability !== null && !availability.available);

  /* Server-synced draft + composer prefs, one debounced ~1s PUT (M1.5: the
   * toggles ride the same request) so keystrokes never map 1:1 to requests.
   * Save failures are silent; the next edit retries. Paused while generating:
   * the send owns the draft column then, and a stale PUT could race — and
   * wipe — a rollback's draft write-back; the pause ending re-runs this and
   * saves any pending diff (e.g. a toggle flipped just before send). */
  $effect(() => {
    const value = draft;
    const prefsObj = togglesToPrefs(toggles);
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
    const prefsObj = togglesToPrefs(toggles);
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
    void sendContent(draft);
  }

  async function sendContent(content: string) {
    content = content.trim();
    if (content === "" || generating) return;
    /* Snapshot the bound toggle state: what THIS send used, whatever the
     * composer does afterwards. `stream` is presentation-only since M1.5 but
     * still travels in the body — it is the snapshot on the message rows. */
    const snapshot: Toggles = {
      reasoning: toggles.reasoning,
      stream: toggles.stream,
      long_response: toggles.long_response,
    };
    lastSendToggles = snapshot;
    draft = "";
    /* The send clears the server-side draft itself; without this the unmount
     * flush would PUT a stale "" that can race — and wipe — the rollback's
     * draft write-back. */
    lastSavedDraft = "";
    sendError = null;
    cancelNotice = null;
    pendingUser = content;
    generatingSince = serverNow();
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
                reasoning: snapshot.reasoning,
                stream: true,
                long_response: snapshot.long_response,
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
        await sendBuffered(content, snapshot);
      }
    } catch (cause) {
      /* Pre-stream and buffered-send failures: nothing (or nothing lasting)
       * persisted server-side; the draft returns to the composer (in front of
       * anything typed meanwhile). */
      pendingUser = null;
      live = null;
      draft = draft.trim() === "" ? content : `${content}\n${draft}`;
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
        await watchLive(null);
        return;
      }
      if (cancelling) {
        /* A cancel raced the settlement into an unshaped failure; the server
         * rolled back to draft either way — report a cancel, not an error. */
        cancelNotice = CANCELLED_NOTICE;
        return;
      }
      sendError = describeSendError(cause);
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
   * way — so ONE reattach connection follows it for liveness. It feeds the
   * reasoning strip the moment reasoning starts (content frames are
   * deliberately NOT rendered — that is what the toggle means; the final text
   * arrives whole) and delivers a cancelled/error terminal that can beat the
   * JSON response. Whichever side reaches a terminal first settles the UI;
   * the other side's result is discarded. */
  async function sendBuffered(content: string, snapshot: Toggles): Promise<void> {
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
        reasoning: snapshot.reasoning,
        stream: false,
        long_response: snapshot.long_response,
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
    pendingUser = null;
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

  /* Drive one stream (fresh send or reattach) into the live view until it
   * terminates. done/error/cancelled settle all state; "closed" means the
   * transport dropped before any — the caller decides how to resume.
   * renderContent=false is the Streaming-toggle-OFF presentation: reasoning
   * still streams into the strip, content frames are withheld until done. */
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
            if (live.reasoningStarted === null) live.reasoningStarted = Date.now();
            live.reasoningLive = true;
            live.reasoning += event.text;
          }
        } else if (event.type === "content") {
          if (live !== null) {
            live.reasoningLive = false;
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
      messages = detail.messages;
      const rolledBack = detail.draft !== null;
      if (detail.draft !== null && draft.trim() === "") {
        draft = detail.draft;
        lastSavedDraft = detail.draft;
      }
      /* We asked for the cancel but missed its event: the write-back draft is
       * the evidence it landed. */
      if (cancelling && rolledBack) cancelNotice = CANCELLED_NOTICE;
      pendingUser = null;
      live = null;
      onupdated();
    } catch {
      /* leave current state; the user can reload */
    }
  }

  /* M1.9 (audit D2/T2): after a cancelled or error terminal the message list
   * must equal the server's, exactly as finalizeDone's refetch guarantees for
   * done — a client that loaded mid-generation holds the in-flight user
   * message as a sent row, and the rollback just deleted it server-side.
   * Hand-patching pendingUser/live alone left that row as a phantom. */
  async function resyncMessages(): Promise<void> {
    try {
      const detail = await api.conversations.get(id);
      messages = detail.messages;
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
    const value = refill ?? sentContent ?? "";
    if (value !== "") {
      draft = draft.trim() === "" ? value : `${value}\n${draft}`;
    }
    cancelNotice = CANCELLED_NOTICE;
    await resyncMessages();
    onupdated();
  }

  async function finalizeDone(event: Extract<StreamEvent, { type: "done" }>): Promise<void> {
    try {
      const detail = await api.conversations.get(id);
      messages = detail.messages;
      for (let i = detail.messages.length - 1; i >= 0; i--) {
        if (detail.messages[i].role === "assistant") {
          finishReasons[detail.messages[i].id] = event.finish_reason;
          break;
        }
      }
    } catch {
      /* Refetch failed right after a finished stream: keep the result visible
       * with local rows; real ids arrive on the next reload. */
      const now = new Date().toISOString();
      if (pendingUser !== null) {
        messages.push({
          id: `local-user-${Date.now()}`,
          role: "user",
          content: pendingUser,
          reasoning: null,
          reasoning_enabled: false,
          streamed: lastSendToggles?.stream ?? true,
          long_response: false,
          created_at: now,
        });
      }
      const localId = `local-assistant-${Date.now()}`;
      messages.push({
        id: localId,
        role: "assistant",
        content: event.content,
        reasoning: event.reasoning,
        reasoning_enabled: lastSendToggles?.reasoning ?? event.reasoning !== null,
        streamed: lastSendToggles?.stream ?? true,
        long_response: lastSendToggles?.long_response ?? false,
        created_at: now,
      });
      finishReasons[localId] = event.finish_reason;
    }
    pendingUser = null;
    live = null;
    if (composerDisabled) availability = { available: true, reason: null };
    onupdated();
  }

  /* Error frame: the server already rolled back and persisted the draft —
   * the partial vanishes, the composer refills, the notice names the error,
   * and the message list resyncs (audit D2 — the rolled-back user message
   * may be sitting in it as a sent row). */
  async function handleErrorEvent(
    event: Extract<StreamEvent, { type: "error" }>,
    sentContent: string | null,
  ): Promise<void> {
    pendingUser = null;
    live = null;
    const refill = event.draft ?? sentContent ?? "";
    if (refill !== "") {
      draft = draft.trim() === "" ? refill : `${refill}\n${draft}`;
    }
    sendError = describeStreamError(event);
    const reason = unavailableReasonFromStreamError(event);
    if (reason !== null) {
      availability = { available: false, reason };
    } else {
      void check();
    }
    await resyncMessages();
  }

  function messageMeta(message: Message): string {
    const parts = [localTimeLabel(message.created_at)];
    if (message.role === "assistant") {
      parts.push(message.streamed ? "streamed" : "non-streaming");
      if (message.reasoning_enabled) parts.push("reasoning on");
      if (message.long_response) parts.push("longer responses allowed");
    }
    return parts.join(" · ");
  }

  function onScroll() {
    const el = scroller;
    if (!el) return;
    atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 48;
  }

  function jumpToLatest() {
    const el = scroller;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
    atBottom = true;
  }

  /* Turn navigation (M1.5): smooth-scroll between USER-message boundaries —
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
      el.scrollTo({ top: Math.max(0, (target ?? 0) - margin), behavior: "smooth" });
    } else {
      target = tops.find((top) => top > el.scrollTop + margin + 1);
      if (target === undefined) jumpToLatest();
      else el.scrollTo({ top: target - margin, behavior: "smooth" });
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
   * serverNow() so the tick side shares the anchor's clock (audit D9). */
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
   * horizontal scroll survives); anything else re-renders as markdown with
   * scrollLeft measured/restored around it. */
  const tailFence = $derived(live === null ? null : openFenceTail(live.tail));

  $effect.pre(() => {
    void live?.tail;
    const el = tailEl;
    tailScrollLefts = el
      ? Array.from(el.querySelectorAll<HTMLElement>("pre, table")).map((node) => node.scrollLeft)
      : [];
  });

  $effect(() => {
    void live?.tail;
    const el = tailEl;
    if (!el) return;
    const nodes = Array.from(el.querySelectorAll<HTMLElement>("pre, table"));
    for (let i = 0; i < nodes.length; i++) {
      const saved = tailScrollLefts[i];
      if (saved !== undefined && saved > 0 && nodes[i].scrollLeft !== saved) {
        nodes[i].scrollLeft = saved;
      }
    }
  });

  /* Pinned-bottom autoscroll: follow growth only while at the bottom; a user
   * scroll-up detaches it (atBottom flips false) until they return or jump. */
  $effect(() => {
    void messages.length;
    void pendingUser;
    void generating;
    void live?.content;
    void live?.reasoning;
    const el = scroller;
    if (el && atBottom) requestAnimationFrame(() => (el.scrollTop = el.scrollHeight));
  });
</script>

<div class="chat">
  {#if loadError}
    <p class="hint error">{loadError}</p>
  {:else if !loaded}
    <p class="hint">Loading…</p>
  {:else}
    <div class="scroll-wrap">
      <div class="scroll" bind:this={scroller} onscroll={onScroll}>
        <div class="column messages">
          {#each messages as message (message.id)}
            {#if message.role === "user"}
              <div class="user-msg" title={messageMeta(message)}>
                {message.content}
              </div>
            {:else}
              <div class="assistant-msg" title={messageMeta(message)}>
                {#if message.reasoning != null && message.reasoning !== ""}
                  <Reasoning text={message.reasoning} />
                {/if}
                <Markdown source={message.content} />
                {#if finishReasons[message.id] === "length"}
                  <div class="truncated">
                    Cut off at the length limit — try <em>Allow longer responses</em> and ask to
                    continue.
                  </div>
                {/if}
              </div>
            {/if}
          {/each}
          {#if pendingUser !== null}
            <div class="user-msg">{pendingUser}</div>
          {/if}
          {#if live !== null && (live.reasoning !== "" || live.content !== "")}
            <div class="assistant-msg">
              {#if live.reasoning !== ""}
                <Reasoning
                  text={live.reasoning}
                  live={live.reasoningLive}
                  startedAt={live.reasoningStarted}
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
                      <div class="stream-block" bind:this={tailEl}>
                        <Markdown source={live.tail} />
                      </div>
                    {/if}
                  {/if}
                </div>
              {/if}
            </div>
          {/if}
          {#if generating}
            <div class="generating" role="status" aria-label="Generating response">
              <span class="spinner"></span>
              {#if elapsedLabel !== null}
                <span class="elapsed">{elapsedLabel}</span>
              {/if}
            </div>
          {/if}
        </div>
      </div>
      {#if !atBottom}
        <!-- Scroll-away-only turn-navigation cluster (M1.5): the M1 jump pill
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
      {#if composerDisabled}
        <div class="banner" role="status">
          <span>
            {#if availability?.reason === "model_disabled"}
              <strong>{model}</strong> was disabled by an admin.
            {:else}
              <strong>{model}</strong> is currently unavailable.
            {/if}
          </span>
          <button class="retry" onclick={() => void check()}>Retry</button>
        </div>
      {/if}
      <Composer
        bind:value={draft}
        bind:toggles
        disabled={composerDisabled}
        busy={generating}
        {cancelling}
        placeholder={generating ? "Generating…" : "Message"}
        onsend={send}
        oncancel={cancel}
      />
    </div>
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

  .user-msg {
    align-self: flex-end;
    max-width: 85%;
    background: var(--accent-tint);
    border-radius: 14px 14px 4px 14px;
    padding: 0.55rem 0.85rem;
    white-space: pre-wrap;
    overflow-wrap: break-word;
  }

  .assistant-msg {
    align-self: stretch;
    min-width: 0;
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

  .hint {
    margin: 2rem auto;
    color: var(--fg-dim);
    text-align: center;
  }

  .error {
    color: var(--danger);
  }
</style>
