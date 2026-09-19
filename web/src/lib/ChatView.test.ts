/* Component-mount tests for ChatView against a scripted ./api module.
 *
 * Pins the M1.9 client-resync contract : a `cancelled` or
 * `error` terminal must refetch the message list, exactly as `done` does.
 * The audit's scenario: a client that loaded mid-generation holds the
 * in-flight user message as a sent row; the server-side rollback then
 * deletes that row — pre-fix the client only hand-patched pendingUser/live,
 * so the DOM kept showing a bubble the server had no record of, next to the
 * same text refilled into the composer.
 *
 * Also: the two-chunk Streaming-OFF presentation, the truncation footer
 * (one variant: there is a single output cap), attachments in the
 * transcript and the send path, and the
 * rollback paths the M2 review found: id-only stubs surviving a rollback, a
 * dead-id 404 dropping (not restoring) its chip, `vision` refreshed by every
 * refetch.
 *
 * M3 (the M2 audit fix set) adds: the OFF reveal being sticky (a reasoning
 * event after the first content event appends to the visible strip instead
 * of tearing it down), per-turn `notice` lines on both the streaming and
 * the buffered path, and carried stubs counting toward the composer's cap.
 *
 * M3 chat polish adds: the system-prompt strip (M4b: a header button
 * opening a dialog instead — the strip scrolled the reader to the top),
 * the whole-message copy button (raw markdown), date separators between
 * local days, and the touch-only tap-to-reveal of a message's meta line.
 *
 * M3.5 adds the per-model reasoning level: the composer seeds from the
 * detail's effective `reasoning_level` (a new chat's explicit pick wins for
 * the first send), a send carries `reasoning_level` and no M1 boolean, a
 * stale stored level shows the default with a one-time notice, and the meta
 * line follows the row's shape.
 *
 * M4 drives the REAL availability path (the M3 review found the stub here
 * hardcoded "available"): the banner text per reason, Retry's disabled
 * "Checking…" state and its absence for a disabled model, an inconclusive
 * (null) answer changing nothing, and the 30 s poll. Plus the context meter
 * (hidden before the first reply), Compact's disabled reasons, the
 * compaction generation ("Compacting…", the `compacted` terminal, the seam,
 * the summary dialog), and the context_overflow 422 as a notice with a
 * Compact action. M4b: text chips open the attachment viewer (download
 * link inside), the system-prompt viewer leaves the transcript's scroll
 * position alone, and the stub chips open the viewer by id. */
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import {
  ApiError,
  saveDraft,
  type Availability,
  type ContextInfo,
  type ConversationDetail,
  type Message,
  type ReasoningConfig,
  type SendResult,
  type StreamEvent,
  type UploadResult,
} from "./api";
import { COMPACT_BLOCKED } from "./contextMeter";

/* A point in a scripted stream where the generator suspends until the test
 * releases it, so the mid-generation DOM can be observed. */
interface Gate {
  promise: Promise<void>;
  release: () => void;
}

const state = vi.hoisted(() => ({
  /* Consumed one per api.conversations.get call; the last one repeats. */
  details: [] as ConversationDetail[],
  getCalls: 0,
  /* One scripted stream per test, shared by reattachStream and a streaming
   * sendMessage: events yield in order, gates suspend until released. */
  script: [] as Array<StreamEvent | { promise: Promise<void>; release: () => void }>,
  yielded: 0,
  /* What a buffered (stream: false) sendMessage resolves with. */
  sendPromise: new Promise<unknown>(() => {}),
  sendCalls: [] as Array<{ content: string; opts: Record<string, unknown> }>,
  /* What the composer's api.attachments.upload resolves with. */
  uploadResult: null as UploadResult | null,
  uploadCalls: 0,
  /* Scripted availability answers, consumed one per probe (the last one
   * repeats); an optional gate holds a probe so "Checking…" is observable.
   * "reject" scripts a failed REQUEST — our own API, not the endpoint. */
  availabilityResults: [] as Array<Availability | "reject">,
  availabilityCalls: 0,
  availabilityGate: null as { promise: Promise<void> } | null,
  /* POST …/compact — counted; rejects with `compactFailure` when set. */
  compactCalls: 0,
  undoCalls: 0,
  undoBodies: [] as unknown[],
  undoFailure: null as Error | null,
  undoResult: { draft: null, attachment_ids: [], attachments: [] } as {
    draft: string | null;
    attachment_ids: string[];
    attachments: UploadResult[];
  },
  compactFailure: null as unknown,
  /* M4b: the attachment viewer's GET — ids asked for, the text it gets. */
  textCalls: [] as string[],
  textResult: "the file's text",
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  const scripted = (): AsyncGenerator<StreamEvent, void, void> =>
    (async function* () {
      for (const item of state.script) {
        if ("release" in item) {
          await item.promise;
        } else {
          state.yielded += 1;
          yield item;
        }
      }
    })();
  return {
    ...actual,
    api: {
      ...actual.api,
      conversations: {
        ...actual.api.conversations,
        get: async (): Promise<ConversationDetail> => {
          const index = Math.min(state.getCalls, state.details.length - 1);
          state.getCalls += 1;
          return structuredClone(state.details[index]);
        },
        availability: async (): Promise<Availability> => {
          state.availabilityCalls += 1;
          if (state.availabilityGate !== null) await state.availabilityGate.promise;
          const index = Math.min(state.availabilityCalls - 1, state.availabilityResults.length - 1);
          const scripted = state.availabilityResults[index];
          if (scripted === "reject") throw new TypeError("network error");
          return structuredClone(scripted);
        },
        cancel: async () => ({ cancelled: true }),
        undoLast: async (_id: string, expected: unknown) => {
          state.undoCalls += 1;
          state.undoBodies.push(structuredClone(expected));
          if (state.undoFailure !== null) throw state.undoFailure;
          return structuredClone(state.undoResult);
        },
        compact: async (): Promise<{ ok: true }> => {
          state.compactCalls += 1;
          if (state.compactFailure !== null) throw state.compactFailure;
          return { ok: true };
        },
      },
      attachments: {
        /* Settles at once with the scripted result; the composer's chip
         * lifecycle itself is attachments.test.ts's suite. */
        upload: async (): Promise<UploadResult> => {
          if (state.uploadResult === null) throw new Error("no scripted upload result");
          const result = structuredClone(state.uploadResult);
          /* Later calls get distinct ids: the chips are keyed on them. */
          if (state.uploadCalls > 0) result.id = `${result.id}-${state.uploadCalls}`;
          state.uploadCalls += 1;
          return result;
        },
        text: async (id: string): Promise<string> => {
          state.textCalls.push(id);
          return state.textResult;
        },
      },
    },
    reattachStream: scripted,
    sendMessage: ((_id: string, content: string, opts: { stream: boolean }) => {
      state.sendCalls.push({ content, opts });
      return opts.stream ? scripted() : state.sendPromise;
    }) as typeof actual.sendMessage,
    saveDraft: vi.fn(async () => ({ draft: null, composer_prefs: null })),
  };
});

vi.mock("./toggles", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./toggles")>();
  return {
    ...actual,
    /* Keep the loaders synchronous-deterministic: no /api/me, no storage. */
    loadToggles: () => ({ ...actual.DEFAULT_TOGGLES }),
    loadStoredToggles: async () => ({ ...actual.DEFAULT_TOGGLES }),
    saveToggles: () => {},
  };
});

import ChatView from "./ChatView.svelte";

const PROBE = "phantom probe text";

function gate(): Gate {
  let release: () => void = () => {};
  const promise = new Promise<void>((resolve) => (release = resolve));
  return { promise, release };
}

/* The fake server's compaction plan: the normal rung by the old
 * cutoff rule — three user turns → the message before U[-2], too_short
 * below that, unchanged when the summary already ends there. Tests that
 * exercise the lower rungs pass an explicit `compact`. */
function planFor(
  messages: ReadonlyArray<{ id: string; role: string }>,
  summary: { upto_message_id: string | null } | null,
): ConversationDetail["compact"] {
  const users = messages.map((m, i) => (m.role === "user" ? i : -1)).filter((i) => i >= 0);
  if (users.length < 3) return { kept_exchanges: null, cutoff_id: null, blocked: "too_short" };
  const cutoff = messages[users[users.length - 2] - 1]?.id ?? null;
  if (cutoff === null) return { kept_exchanges: null, cutoff_id: null, blocked: "too_short" };
  if (summary !== null && summary.upto_message_id === cutoff) {
    return { kept_exchanges: null, cutoff_id: null, blocked: "unchanged" };
  }
  return { kept_exchanges: 2, cutoff_id: cutoff, blocked: null };
}

function detail(overrides: Partial<ConversationDetail>): ConversationDetail {
  const merged = {
    id: "c1",
    endpoint_id: "e1",
    model: "test-model",
    title: "t",
    created_at: "2026-08-29T00:00:00Z",
    updated_at: "2026-08-29T00:00:00Z",
    messages: [],
    draft: null,
    composer_prefs: null,
    generating: false,
    vision: false,
    system_prompt: null,
    system_prompt_name: null,
    reasoning: null,
    reasoning_level: null,
    reasoning_level_stale: false,
    context: null,
    summary: null,
    ...overrides,
  };
  return {
    ...merged,
    compact: "compact" in overrides ? (overrides.compact ?? null) : planFor(merged.messages, merged.summary),
  } as ConversationDetail;
}

function message(overrides: Partial<Message> & Pick<Message, "id" | "role" | "content">): Message {
  return {
    reasoning: null,
    reasoning_enabled: false,
    reasoning_level: null,
    streamed: true,
    long_response: false, // history since M5.2: the wire still carries it
    attachments: [],
    prompt_tokens: null,
    created_at: "2026-08-29T00:00:00Z",
    ...overrides,
  };
}

/* Loaded mid-generation: the in-flight user message is a SENT row. */
function midGenerationDetail(): ConversationDetail {
  return detail({
    generating: true,
    generating_since: "2026-08-29T00:00:00Z",
    messages: [message({ id: "m1", role: "user", content: PROBE })],
  });
}

/* After the rollback: the row is gone; the text is the server draft. */
function rolledBackDetail(): ConversationDetail {
  return detail({ messages: [], draft: PROBE });
}

async function until(cond: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < 400; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

/* Let pending microtasks and Svelte's DOM flush run after a state change. */
async function settle(): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, 25));
}

function userBubbles(): string[] {
  return Array.from(document.querySelectorAll(".user-msg")).map(
    (node) => node.textContent?.trim() ?? "",
  );
}

function bodyText(): string {
  return document.body.textContent ?? "";
}

function filePicker(): HTMLInputElement | null {
  return document.querySelector<HTMLInputElement>('input[type="file"]');
}

/* jsdom's input.files is read-only; a defined array stands in for the
 * FileList the picker would populate. */
function pickFile(...files: File[]): void {
  const input = filePicker();
  if (input === null) throw new Error("no file input");
  Object.defineProperty(input, "files", { value: files, configurable: true });
  input.dispatchEvent(new Event("change", { bubbles: true }));
}

function typeText(text: string): void {
  const textarea = document.querySelector("textarea");
  if (textarea === null) throw new Error("no textarea");
  textarea.value = text;
  textarea.dispatchEvent(new Event("input", { bubbles: true }));
}

let component: Record<string, unknown> | null = null;
let release: () => void = () => {};

/* The text-attachment viewer's Close, then its unmount. */
async function closeAttachmentViewer(): Promise<void> {
  const close = document.querySelector<HTMLButtonElement>(
    'dialog.attachment button[aria-label="Close"]',
  );
  if (close === null) throw new Error("no viewer Close button");
  close.click();
  await until(() => document.querySelector("dialog.attachment") === null, "the viewer to unmount");
}

function mountView(
  props: {
    pendingSend?: string;
    pendingAttachments?: string[];
    pendingReasoningLevel?: string | null;
  } = {},
): void {
  component = mount(ChatView, {
    target: document.body,
    props: { id: "c1", onupdated: () => {}, ...props },
  });
}

async function mountMidGeneration(terminal: StreamEvent): Promise<void> {
  state.details = [midGenerationDetail(), rolledBackDetail()];
  const held = gate();
  release = held.release;
  state.script = [{ type: "content", text: "partial answer " }, held, terminal];
  mountView();
  /* Mid-generation state on screen: the user row rendered from the fetch. */
  await until(() => userBubbles().includes(PROBE), "the in-flight user row to render");
  expect(state.getCalls).toBe(1);
}

beforeEach(() => {
  document.body.innerHTML = "";
  state.details = [];
  state.getCalls = 0;
  state.script = [];
  state.yielded = 0;
  state.sendPromise = new Promise<unknown>(() => {});
  state.sendCalls = [];
  state.uploadResult = null;
  state.uploadCalls = 0;
  state.availabilityResults = [{ available: true, reason: null }];
  state.availabilityCalls = 0;
  state.availabilityGate = null;
  state.compactCalls = 0;
  state.undoCalls = 0;
  state.undoBodies = [];
  state.undoFailure = null;
  state.undoResult = { draft: null, attachment_ids: [], attachments: [] };
  state.compactFailure = null;
  state.textCalls = [];
  state.textResult = "the file's text";
  (saveDraft as unknown as Mock).mockClear();
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
});

describe("terminal-event resync", () => {
  it("cancelled: the rolled-back user row vanishes and the composer refills", async () => {
    await mountMidGeneration({ type: "cancelled", draft: PROBE });
    release();
    await until(() => !userBubbles().includes(PROBE), "the phantom row to disappear");
    /* The resync refetched (init + post-terminal), not a hand-patch. */
    expect(state.getCalls).toBe(2);
    /* The text lives ONLY in the composer now. */
    const textarea = document.querySelector("textarea");
    expect(textarea?.value).toBe(PROBE);
    expect(bodyText()).toContain("Cancelled — your message is back");
  });

  it("error: the rolled-back user row vanishes and the composer refills", async () => {
    await mountMidGeneration({
      type: "error",
      error: "upstream_rejected",
      status: 500,
      code: null,
      detail: "upstream rejected the request",
      draft: PROBE,
    });
    release();
    await until(() => !userBubbles().includes(PROBE), "the phantom row to disappear");
    expect(state.getCalls).toBe(2);
    const textarea = document.querySelector("textarea");
    expect(textarea?.value).toBe(PROBE);
  });

  it("control: a done terminal still refetches (the pre-existing contract)", async () => {
    state.details = [midGenerationDetail(), rolledBackDetail()];
    state.script = [
      {
        type: "done",
        content: "partial answer done",
        reasoning: null,
        finish_reason: "stop",
        prompt_tokens: null,
      },
    ];
    mountView();
    await until(() => state.getCalls >= 2, "finalizeDone's refetch");
  });
});

/* A fresh send from this view: init fetches an idle conversation, then the
 * pendingSend goes out with the saved composer_prefs (`streaming` picks the
 * ON/OFF path). The scripted stream is reasoning → gate → content → gate →
 * done; the refetch after done returns the persisted pair. */
const REASONING = "let me think about this carefully";
const ANSWER = "forty-two is the answer";

function answered(overrides: Partial<Message> = {}): ConversationDetail {
  return detail({
    messages: [
      message({ id: "m1", role: "user", content: "hi" }),
      message({
        id: "m2",
        role: "assistant",
        content: ANSWER,
        reasoning: REASONING,
        reasoning_enabled: true,
        ...overrides,
      }),
    ],
  });
}

function doneEvent(finish_reason = "stop"): StreamEvent {
  return { type: "done", content: ANSWER, reasoning: REASONING, finish_reason, prompt_tokens: null };
}

async function mountFreshSend(streaming: boolean, terminal: StreamEvent = doneEvent()) {
  const afterReasoning = gate();
  const afterContent = gate();
  state.details = [
    detail({ composer_prefs: { streaming } }),
    answered({ streamed: streaming }),
  ];
  state.script = [
    { type: "reasoning", text: "let me think " },
    { type: "reasoning", text: "about this carefully" },
    afterReasoning,
    { type: "content", text: ANSWER },
    afterContent,
    terminal,
  ];
  mountView({ pendingSend: "hi" });
  await until(() => state.yielded === 2, "both reasoning events to be consumed");
  await settle();
  return { afterReasoning, afterContent };
}

describe("M8.1: reattach honours the conversation's Streaming preference", () => {
  it("stream OFF on a reattach: content is withheld until done, like a send", async () => {
    state.details = [
      { ...midGenerationDetail(), composer_prefs: { streaming: false } },
      answered({ streamed: false }),
    ];
    const held = gate();
    release = held.release;
    state.script = [{ type: "content", text: "partial answer " }, held, doneEvent()];
    mountView();
    await until(() => userBubbles().includes(PROBE), "the in-flight user row");
    await until(() => state.yielded === 1, "the content event consumed");
    await settle();
    /* Consumed, but not shown: the two-chunk contract on a reattach. */
    expect(bodyText()).not.toContain("partial answer");
    held.release();
    await until(() => bodyText().includes(ANSWER), "the landed answer");
    expect(bodyText()).not.toContain("partial answer");
  });

  it("control — stream ON on a reattach renders the content as it arrives", async () => {
    await mountMidGeneration(doneEvent());
    await until(() => bodyText().includes("partial answer"), "the live content");
    release();
  });
});

describe("M8.1: the scroll model", () => {
  /* jsdom has no layout and no ResizeObserver: the observer is stubbed so a
   * test can fire "the column grew", and the scroller's geometry is faked. */
  const observers: Array<() => void> = [];
  const hadObserver = "ResizeObserver" in globalThis;
  const previousObserver = (globalThis as { ResizeObserver?: unknown }).ResizeObserver;
  beforeEach(() => {
    observers.length = 0;
    (globalThis as { ResizeObserver?: unknown }).ResizeObserver = class {
      private cb: () => void;
      constructor(cb: () => void) {
        this.cb = cb;
      }
      observe() {
        observers.push(this.cb);
      }
      disconnect() {}
    };
  });
  afterEach(() => {
    /* Only this global, put back exactly as found — never every stub. */
    if (hadObserver) (globalThis as { ResizeObserver?: unknown }).ResizeObserver = previousObserver;
    else delete (globalThis as { ResizeObserver?: unknown }).ResizeObserver;
  });

  function eightMessages(): Message[] {
    const rows: Message[] = [];
    for (let i = 0; i < 8; i++) {
      rows.push(message({ id: `u${i}`, role: "user", content: `question ${i}` }));
      rows.push(message({ id: `a${i}`, role: "assistant", content: `answer ${i}` }));
    }
    return rows;
  }

  async function scrollerWithGeometry(): Promise<{
    el: HTMLElement;
    writes: ReturnType<typeof vi.fn>;
    geo: { top: number; height: number; client: number };
    grow: () => void;
    scrollEvent: () => void;
  }> {
    state.details = [detail({ messages: eightMessages() })];
    mountView();
    await until(() => userBubbles().length === 8, "the messages");
    await settle();
    const el = document.querySelector<HTMLElement>(".scroll")!;
    const geo = { top: 1400, height: 2000, client: 600 };
    const writes = vi.fn();
    Object.defineProperty(el, "scrollTop", {
      configurable: true,
      get: () => geo.top,
      set: (value: number) => {
        writes(value);
        geo.top = Math.min(value, geo.height - geo.client);
      },
    });
    Object.defineProperty(el, "scrollHeight", { configurable: true, get: () => geo.height });
    Object.defineProperty(el, "clientHeight", { configurable: true, get: () => geo.client });
    const grow = () => {
      for (const cb of observers) cb();
    };
    const scrollEvent = () => el.dispatchEvent(new Event("scroll"));
    /* Establish the baseline the model compares against. */
    scrollEvent();
    writes.mockClear();
    return { el, writes, geo, grow, scrollEvent };
  }

  it("follows visible growth while pinned; a wheel up detaches BEFORE any scroll event; scrolling back re-attaches", async () => {
    const { el, writes, geo, grow, scrollEvent } = await scrollerWithGeometry();
    geo.height = 2100;
    grow();
    expect(writes).toHaveBeenLastCalledWith(2100);
    writes.mockClear();
    /* The race the milestone fixes: the gesture, then a chunk lands and the
     * column grows before the browser has dispatched the scroll event. Only
     * the wheel handler can have detached by then. */
    el.dispatchEvent(new WheelEvent("wheel", { deltaY: -10, bubbles: true }));
    geo.top -= 10;
    geo.height = 2200;
    grow();
    expect(writes).not.toHaveBeenCalled();
    scrollEvent();
    /* The reader scrolls back down to within the band: pinned again. */
    geo.top = geo.height - geo.client - 20;
    scrollEvent();
    geo.height = 2300;
    grow();
    expect(writes).toHaveBeenLastCalledWith(2300);
  });

  it("a touch flick detaches BEFORE any scroll event; a shrink's clamp never re-pins; a real scroll into the band does", async () => {
    const { el, writes, geo, grow, scrollEvent } = await scrollerWithGeometry();
    el.dispatchEvent(new TouchEvent("touchstart", { touches: [{ clientY: 300 } as Touch], bubbles: true }));
    el.dispatchEvent(new TouchEvent("touchmove", { touches: [{ clientY: 320 } as Touch], bubbles: true }));
    el.dispatchEvent(new TouchEvent("touchend", { touches: [], bubbles: true }));
    geo.top -= 200;
    geo.height = 2100;
    grow();
    expect(writes).not.toHaveBeenCalled();
    scrollEvent();
    /* Landing: the live node leaves, the content shrinks below the reader's
     * position and the browser clamps scrollTop to the new bottom (gap 0)
     * in the same event. Not the reader's doing: still detached. */
    geo.height = 1200;
    geo.top = 600;
    scrollEvent();
    geo.height = 2400;
    grow();
    expect(writes).not.toHaveBeenCalled();
    /* Positive control: the follow machinery was live all along — a genuine
     * scroll into the band (geometry unchanged since the last resize) re-pins. */
    geo.top = geo.height - geo.client - 10;
    scrollEvent();
    geo.height = 2500;
    grow();
    expect(writes).toHaveBeenLastCalledWith(2500);
  });

  it("a viewport change's clamp (composer shrinking, keyboard closing) does not detach", async () => {
    const { writes, geo, grow, scrollEvent } = await scrollerWithGeometry();
    geo.height = 2100;
    grow();
    writes.mockClear();
    /* The scroller grew by 40 px: max scrollTop dropped and the browser
     * clamped scrollTop down, firing a scroll event with the content height
     * unchanged and scrollTop lower — not a gesture. */
    geo.client = 640;
    geo.top = geo.height - geo.client;
    scrollEvent();
    geo.height = 2200;
    grow();
    expect(writes).toHaveBeenLastCalledWith(2200);
  });

  it("a gesture on a transcript that does not overflow never detaches", async () => {
    const { el, writes, geo, grow } = await scrollerWithGeometry();
    geo.height = 620; // within the band of the 600 px viewport: nothing to scroll away from
    geo.top = 0;
    grow();
    writes.mockClear();
    el.dispatchEvent(new WheelEvent("wheel", { deltaY: -10, bubbles: true }));
    el.dispatchEvent(new TouchEvent("touchstart", { touches: [{ clientY: 300 } as Touch], bubbles: true }));
    el.dispatchEvent(new TouchEvent("touchmove", { touches: [{ clientY: 340 } as Touch], bubbles: true }));
    geo.height = 2000;
    grow();
    expect(writes).toHaveBeenLastCalledWith(2000);
  });
});

describe("M8.1: the reasoning strip survives landing", () => {
  it("opened during the stream, it is open on the persisted row after done", async () => {
    const { afterReasoning, afterContent } = await mountFreshSend(true);
    const head = () => document.querySelector<HTMLButtonElement>(".reasoning .head");
    await until(() => head() !== null, "the live strip");
    head()!.click();
    await settle();
    expect(document.querySelector(".reasoning .body")).not.toBeNull();
    afterReasoning.release();
    afterContent.release();
    await until(() => document.querySelector('[data-message-id="m2"]') !== null, "the persisted row");
    await settle();
    expect(document.querySelector('[data-message-id="m2"] .reasoning .body')).not.toBeNull();
    expect(head()?.getAttribute("aria-expanded")).toBe("true");
    /* The next reply's strip starts collapsed; the landed one stays open. */
    state.script = [{ type: "reasoning", text: "thinking again " }, gate()];
    typeText("again");
    await until(() => !document.querySelector<HTMLButtonElement>("button.send")!.disabled, "Send enabled");
    document.querySelector<HTMLButtonElement>("button.send")!.click();
    await until(() => state.sendCalls.length === 2, "the second send call");
    await until(() => document.querySelectorAll(".reasoning").length === 2, "the second strip");
    await settle();
    const strips = [...document.querySelectorAll(".reasoning")];
    expect(strips[0].querySelector(".body")).not.toBeNull();
    expect(strips[1].querySelector(".body")).toBeNull();
  });

  it("control — left closed, it lands closed", async () => {
    const { afterReasoning, afterContent } = await mountFreshSend(true);
    await until(() => document.querySelector(".reasoning .head") !== null, "the live strip");
    afterReasoning.release();
    afterContent.release();
    await until(() => document.querySelector('[data-message-id="m2"]') !== null, "the persisted row");
    await settle();
    expect(document.querySelector('[data-message-id="m2"] .reasoning .body')).toBeNull();
  });
});

describe("M8.2: Undo the latest exchange", () => {
  const undoButton = (): HTMLButtonElement | null =>
    document.querySelector<HTMLButtonElement>("button.tool.undo");
  let confirmAnswer = true;
  const confirmCalls: string[] = [];
  const realConfirm = globalThis.confirm;
  beforeEach(() => {
    confirmAnswer = true;
    confirmCalls.length = 0;
    globalThis.confirm = (message?: string) => {
      confirmCalls.push(message ?? "");
      return confirmAnswer;
    };
  });
  afterEach(() => {
    globalThis.confirm = realConfirm;
  });

  it("is offered on the last reply only, and under a reply-less last user message", async () => {
    state.details = [
      detail({
        messages: [
          message({ id: "m1", role: "user", content: "one" }),
          message({ id: "m2", role: "assistant", content: "first answer" }),
          message({ id: "m3", role: "user", content: "two" }),
          message({ id: "m4", role: "assistant", content: "second answer" }),
        ],
      }),
    ];
    mountView();
    await until(() => userBubbles().length === 2, "the messages");
    await settle();
    const buttons = [...document.querySelectorAll("button.tool.undo")];
    expect(buttons).toHaveLength(1);
    expect(buttons[0].closest("[data-message-id]")?.getAttribute("data-message-id")).toBe("m4");
    /* Reply-less: the button sits beside the user message, outside its bubble. */
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.details = [detail({ messages: [message({ id: "m1", role: "user", content: "alone" })] })];
    mountView();
    await until(() => userBubbles().length === 1, "the message");
    await settle();
    expect(undoButton()).not.toBeNull();
    expect(undoButton()!.closest(".user-msg")).toBeNull();
    expect(userBubbles()[0]).toBe("alone");
  });

  it("is hidden while generating, and behind the compaction seam", async () => {
    state.details = [midGenerationDetail(), answered()];
    const held = gate();
    state.script = [{ type: "content", text: "partial answer " }, held, doneEvent()];
    mountView();
    await until(() => userBubbles().includes(PROBE), "the in-flight user row");
    await until(() => bodyText().includes("partial answer"), "the live content");
    expect(undoButton()).toBeNull();
    held.release();
    await until(() => document.querySelector('[data-message-id="m2"]') !== null, "the landing");
    await settle();
    expect(undoButton()).not.toBeNull();
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    /* The ladder's lowest rung: the seam is the last reply — nothing to undo
     * without pulling the summary apart. */
    const rows = [
      message({ id: "m1", role: "user", content: "one" }),
      message({ id: "m2", role: "assistant", content: "first answer" }),
    ];
    state.details = [
      detail({
        messages: rows,
        summary: { text: "a summary", upto_message_id: "m2", created_at: "2026-09-17T00:00:00Z" },
      }),
    ];
    mountView();
    await until(() => userBubbles().length === 1, "the messages");
    await settle();
    expect(undoButton()).toBeNull();
  });

  it("asks once in a dialog, sends nothing on No; on Yes it POSTs, refills the composer with the text and chips, and says so", async () => {
    const withAttachment = answered();
    withAttachment.messages[0] = message({
      id: "m1",
      role: "user",
      content: "hi",
      attachments: [{ id: "att-1", kind: "text", filename: "note.txt", mime: "text/plain", size: 6, source_id: null, page: null }],
    });
    state.details = [withAttachment, detail({ messages: [] })];
    state.undoResult = {
      draft: "hi",
      attachment_ids: ["att-1"],
      attachments: [
        { id: "att-1", kind: "text", filename: "note.txt", mime: "text/plain", size: 6, source_id: null, page: null, token_estimate: 2, context_length: 131072 },
      ],
    };
    mountView();
    await until(() => undoButton() !== null, "the Undo button");
    confirmAnswer = false;
    undoButton()!.click();
    await settle();
    expect(confirmCalls).toEqual(["Remove this reply and return your message to the composer?"]);
    expect(state.undoCalls).toBe(0);
    expect(userBubbles()).toHaveLength(1);
    /* With a draft typed, the dialog says where the message goes. */
    typeText("half-typed");
    confirmAnswer = true;
    undoButton()!.click();
    await until(() => state.undoCalls === 1, "the undo call");
    /* The request names the exchange the dialog described. */
    expect(state.undoBodies).toEqual([{ user_id: "m1", reply_id: "m2" }]);
    expect(confirmCalls[1]).toBe(
      "Remove this reply and return your message to the composer? It will be placed above the draft you have typed.",
    );
    await until(() => userBubbles().length === 0, "the exchange gone");
    await settle();
    const textarea = document.querySelector<HTMLTextAreaElement>("textarea")!;
    expect(textarea.value).toBe("hi\nhalf-typed");
    const chip = [...document.querySelectorAll(".composer .chip, .attachments .chip")].find((c) =>
      c.textContent?.includes("note.txt"),
    );
    expect(chip).not.toBeUndefined();
    /* The upload's own shape came back: the chip keeps its token meta. */
    expect(chip?.textContent).toContain("2");
    expect(bodyText()).toContain("Undone — your message is back in the composer.");
    expect(undoButton()).toBeNull();
  });

  it("a reply-less last message asks the shorter question; an attachment-only message leaves a typed draft alone", async () => {
    state.details = [
      detail({
        messages: [
          message({
            id: "m1",
            role: "user",
            content: "",
            attachments: [{ id: "att-1", kind: "image", filename: "cat.png", mime: "image/png", size: 9, source_id: null, page: null }],
          }),
        ],
      }),
      detail({ messages: [] }),
    ];
    state.undoResult = {
      draft: "typing",
      attachment_ids: ["att-1"],
      attachments: [{ id: "att-1", kind: "image", filename: "cat.png", mime: "image/png", size: 9, source_id: null, page: null, token_estimate: 1024, context_length: 131072 }],
    };
    mountView();
    await until(() => undoButton() !== null, "the Undo button");
    typeText("typing");
    undoButton()!.click();
    await until(() => state.undoCalls === 1, "the undo call");
    expect(confirmCalls).toEqual([
      "Return your message to the composer? It will be placed above the draft you have typed.",
    ]);
    expect(state.undoBodies).toEqual([{ user_id: "m1", reply_id: null }]);
    await until(() => userBubbles().length === 0, "the message gone");
    await settle();
    expect(document.querySelector<HTMLTextAreaElement>("textarea")!.value).toBe("typing");
    expect([...document.querySelectorAll(".composer .chip")].some((c) => c.textContent?.includes("cat.png"))).toBe(true);
  });

  it("a stale exchange (another device sent meanwhile) undoes nothing and refreshes; other refusals say why", async () => {
    state.details = [answered(), detail({ messages: [...answered().messages, message({ id: "m3", role: "user", content: "from the phone" }), message({ id: "m4", role: "assistant", content: "its answer" })] })];
    state.undoFailure = new ApiError(409, { error: "stale" });
    mountView();
    await until(() => undoButton() !== null, "the Undo button");
    undoButton()!.click();
    await until(() => bodyText().includes("nothing was undone"), "the stale notice");
    await until(() => userBubbles().length === 2, "the refreshed transcript");
    expect(document.querySelector<HTMLTextAreaElement>("textarea")!.value).toBe("");
    /* A generation holding the conversation reads as such, not as an HTTP code. */
    state.undoFailure = new ApiError(409, { error: "already_generating" });
    undoButton()!.click();
    await until(() => bodyText().includes("Undo refused — a reply is generating."), "the busy notice");
    /* A network failure. */
    state.undoFailure = new TypeError("network error");
    undoButton()!.click();
    await until(() => bodyText().includes("Undo failed: network error."), "the network notice");
  });

  it("a refusal shows as a notice and changes nothing", async () => {
    state.details = [answered()];
    state.undoFailure = new ApiError(500, "boom");
    mountView();
    await until(() => undoButton() !== null, "the Undo button");
    undoButton()!.click();
    await until(() => bodyText().includes("Undo failed (HTTP 500)."), "the notice");
    expect(userBubbles()).toHaveLength(1);
    expect(document.querySelector<HTMLTextAreaElement>("textarea")!.value).toBe("");
  });
});

describe("two-chunk non-streaming", () => {
  it("stream OFF: reasoning is withheld, appears whole at the first content event, text at done", async () => {
    const buffered = { resolve: (_value: SendResult) => {} };
    state.sendPromise = new Promise<SendResult>((resolve) => (buffered.resolve = resolve));
    const { afterReasoning, afterContent } = await mountFreshSend(false);
    expect(state.sendCalls[0]?.opts.stream).toBe(false);
    /* Control before the negative: we ARE mid-generation on screen. */
    expect(document.querySelector(".generating")).not.toBeNull();
    expect(document.querySelector(".reasoning")).toBeNull();

    afterReasoning.release();
    await until(() => document.querySelector(".reasoning") !== null, "the collapsed strip");
    expect(document.querySelector(".reasoning .timer")).toBeNull();
    expect(document.querySelector(".reasoning .head.live")).toBeNull();
    (document.querySelector(".reasoning .head") as HTMLButtonElement).click();
    await until(() => document.querySelector(".reasoning .body") !== null, "the expanded body");
    expect(document.querySelector(".reasoning .body")?.textContent).toContain(REASONING);
    /* Content stays withheld until done. */
    expect(document.querySelector(".stream-blocks")).toBeNull();
    expect(bodyText()).not.toContain(ANSWER);

    afterContent.release();
    await until(() => bodyText().includes(ANSWER), "the persisted answer after done");
    const persisted = answered({ streamed: false }).messages[1];
    buffered.resolve({
      user_message: answered().messages[0],
      assistant_message: { ...persisted, finish_reason: "stop" },
      notices: [],
    });
    await until(() => document.querySelector(".generating") === null, "the indicator to clear");
  });

  /* Reasoning after content: interleaved reasoning, a late summary, or a
   * mis-routing reasoning parser. The strip, once revealed, must stay. */
  it("stream OFF: the reveal is sticky — a reasoning event after content appends, never hides", async () => {
    const buffered = { resolve: (_value: SendResult) => {} };
    state.sendPromise = new Promise<SendResult>((resolve) => (buffered.resolve = resolve));
    const g1 = gate();
    const g2 = gate();
    const g3 = gate();
    const g4 = gate();
    state.details = [
      detail({ composer_prefs: { streaming: false } }),
      answered({ streamed: false }),
    ];
    state.script = [
      { type: "reasoning", text: "let me think" },
      g1,
      { type: "content", text: "forty" },
      g2,
      { type: "reasoning", text: " and more" },
      g3,
      { type: "content", text: "-two" },
      g4,
      doneEvent(),
    ];
    mountView({ pendingSend: "hi" });
    await until(() => state.yielded === 1, "the first reasoning event");
    await settle();
    /* Control: withheld before the first content event. */
    expect(document.querySelector(".reasoning")).toBeNull();

    g1.release();
    await until(() => document.querySelector(".reasoning") !== null, "the reveal at first content");
    (document.querySelector(".reasoning .head") as HTMLButtonElement).click();
    await until(() => document.querySelector(".reasoning .body") !== null, "the expanded body");
    expect(document.querySelector(".reasoning .body")?.textContent).toContain("let me think");

    g2.release();
    await until(() => state.yielded === 3, "the reasoning event after content");
    await settle();
    /* Still there — and still the same expanded strip, its text grown. */
    expect(document.querySelector(".reasoning")).not.toBeNull();
    expect(document.querySelector(".reasoning .body")?.textContent).toContain("and more");
    expect(document.querySelector(".reasoning .head.live")).toBeNull();

    g3.release();
    await until(() => state.yielded === 4, "the second content event");
    await settle();
    expect(document.querySelector(".reasoning")).not.toBeNull();

    g4.release();
    await until(() => bodyText().includes(ANSWER), "the persisted answer after done");
    const persisted = answered({ streamed: false }).messages[1];
    buffered.resolve({
      user_message: answered().messages[0],
      assistant_message: { ...persisted, finish_reason: "stop" },
      notices: [],
    });
    await until(() => document.querySelector(".generating") === null, "the indicator to clear");
  });

  it("stream ON (control): the strip is live from the first reasoning delta", async () => {
    const { afterReasoning, afterContent } = await mountFreshSend(true);
    expect(state.sendCalls[0]?.opts.stream).toBe(true);
    expect(document.querySelector(".reasoning")).not.toBeNull();
    expect(document.querySelector(".reasoning .head.live")).not.toBeNull();
    expect(document.querySelector(".reasoning .timer")).not.toBeNull();
    afterReasoning.release();
    await until(() => document.querySelector(".stream-blocks") !== null, "live content");
    afterContent.release();
    await until(() => document.querySelector(".generating") === null, "done");
  });
});

describe("truncation footer (M2; one variant since M5.2)", () => {
  async function truncated(long_response: boolean): Promise<string> {
    state.details = [midGenerationDetail(), answered({ long_response })];
    state.script = [doneEvent("length")];
    mountView();
    await until(() => document.querySelector(".truncated") !== null, "the footer");
    return document.querySelector(".truncated")?.textContent?.replace(/\s+/g, " ").trim() ?? "";
  }

  /* Whatever the historical flag on the row says (old rows carry both values). */
  it("never suggests a toggle — there is one cap and the gate reserved it whole", async () => {
    const text = await truncated(false);
    expect(text).toBe("Cut off at the maximum response length — ask to continue.");
    expect(text).not.toContain("Longer responses");
  });

  it("…and the same on a row whose historical flag was set", async () => {
    const text = await truncated(true);
    expect(text).toBe("Cut off at the maximum response length — ask to continue.");
  });
});

describe("attachments", () => {
  it("a persisted user message renders its image and text attachments", async () => {
    state.details = [
      detail({
        messages: [
          message({
            id: "m1",
            role: "user",
            content: "what is this?",
            attachments: [
              { id: "att-img", kind: "image", filename: "cat.png", mime: "image/png", size: 4096, source_id: null, page: null },
              { id: "att-txt", kind: "text", filename: "notes.txt", mime: "text/plain", size: 20, source_id: null, page: null },
            ],
          }),
        ],
      }),
    ];
    mountView();
    await until(() => userBubbles().length === 1, "the user row");
    const img = document.querySelector<HTMLImageElement>(".user-msg img");
    expect(img?.getAttribute("src")).toBe("/api/attachments/att-img");
    expect(img?.getAttribute("alt")).toBe("cat.png");
    expect(img?.closest("a")?.getAttribute("rel")).toContain("noopener");
    /* The text chip is a button (inline SVG icon, no emoji) that opens
     * the viewer; the download link lives inside the viewer, not on it. */
    const chip = document.querySelector<HTMLButtonElement>(".user-msg button.chip");
    expect(chip?.textContent).toContain("notes.txt");
    expect(chip?.querySelector("svg")).not.toBeNull();
    expect(document.querySelector(".user-msg a.chip")).toBeNull();
    expect(document.querySelector(".user-msg a[download]")).toBeNull();
    /* Attachments above the text, and the hover meta counts them. */
    expect(userBubbles()[0]?.endsWith("what is this?")).toBe(true);
    expect(document.querySelector(".user-msg")?.getAttribute("title")).toContain("2 attachments");
    chip!.click();
    await until(() => document.querySelector("dialog.attachment") !== null, "the viewer");
    expect(state.textCalls).toEqual(["att-txt"]);
    expect(document.getElementById("attachment-title")?.textContent).toBe("notes.txt");
    await until(() => document.querySelector("dialog.attachment pre.text") !== null, "the text");
    expect(document.querySelector("dialog.attachment pre.text")?.textContent).toBe(
      "the file's text",
    );
    const link = document.querySelector<HTMLAnchorElement>("dialog.attachment a.download");
    expect(link?.getAttribute("href")).toBe("/api/attachments/att-txt");
    expect(link?.getAttribute("download")).toBe("notes.txt");
    await closeAttachmentViewer();
  });

  it("a PDF counts once in the message tooltip, its pages with it (M8.6)", async () => {
    const withPdf = answered();
    withPdf.messages[0] = message({
      id: "m1",
      role: "user",
      content: "read this",
      attachments: [
        { id: "d1", kind: "document", filename: "deck.pdf", mime: "application/pdf", size: 9, source_id: null, page: null },
        { id: "p1", kind: "image", filename: "deck p1.png", mime: "image/png", size: 1, source_id: "d1", page: 1 },
        { id: "p2", kind: "image", filename: "deck p2.png", mime: "image/png", size: 1, source_id: "d1", page: 2 },
      ],
    });
    state.details = [withPdf];
    mountView();
    await until(() => userBubbles().length === 1, "the user row");
    expect(document.querySelector(".user-msg")?.getAttribute("title")).toContain("1 attachment");
    expect(document.querySelector(".user-msg")?.getAttribute("title")).not.toContain("3 attachments");
  });

  it("a new chat's first send carries pendingAttachments ids and shows stub chips until done", async () => {
    const held = gate();
    state.details = [
      detail({ composer_prefs: { streaming: true } }),
      detail({
        messages: [
          message({
            id: "m1",
            role: "user",
            content: "look",
            attachments: [
              { id: "a1", kind: "image", filename: "pic.jpg", mime: "image/jpeg", size: 10, source_id: null, page: null },
            ],
          }),
          message({ id: "m2", role: "assistant", content: ANSWER }),
        ],
      }),
    ];
    state.script = [{ type: "content", text: "forty" }, held, doneEvent()];
    mountView({ pendingSend: "look", pendingAttachments: ["a1"] });
    await until(() => state.yielded === 1, "the send to start streaming");
    expect(state.sendCalls[0]?.content).toBe("look");
    expect(state.sendCalls[0]?.opts.attachment_ids).toEqual(["a1"]);
    await until(() => document.querySelector(".user-msg .stub") !== null, "the stub chip");
    /* The paperclip is an inline SVG, and the stub opens the viewer for
     * its id (the viewer itself refuses an image once the bytes answer). */
    const stub = document.querySelector(".user-msg .stub")!;
    expect(stub.querySelector("svg")).not.toBeNull();
    expect(stub.textContent).not.toContain("📎");
    (stub.querySelector("button.open") as HTMLButtonElement).click();
    await until(() => document.querySelector("dialog.attachment") !== null, "the viewer");
    expect(state.textCalls).toEqual(["a1"]);
    expect(document.getElementById("attachment-title")?.textContent).toBe("Attachment");
    await closeAttachmentViewer();
    held.release();
    await until(() => document.querySelector(".user-msg img") !== null, "the real thumbnail");
    expect(document.querySelector(".user-msg .stub")).toBeNull();
  });

  /* The composer path end to end (the builders' file split left it untested):
   * a chip uploaded in THIS view's composer leaves with the send as
   * attachment_ids, shows in the pending bubble with its real metadata, and
   * is gone from the composer once the send lands. */
  it("the composer's uploads ride a send as attachment_ids and move into the pending bubble", async () => {
    const held = gate();
    const uploaded = {
      id: "up1",
      kind: "text" as const,
      filename: "notes.txt",
      mime: "text/plain",
      size: 3,
      source_id: null,
      page: null,
    };
    state.uploadResult = { ...uploaded, token_estimate: 1, context_length: 8192 };
    state.details = [
      detail({
        vision: true,
        composer_prefs: { streaming: true },
      }),
      detail({
        vision: true,
        messages: [
          message({ id: "m1", role: "user", content: "look", attachments: [uploaded] }),
          message({ id: "m2", role: "assistant", content: ANSWER }),
        ],
      }),
    ];
    state.script = [{ type: "content", text: "forty" }, held, doneEvent()];
    mountView();
    await until(() => filePicker() !== null, "the composer");
    pickFile(new File(["abc"], "notes.txt", { type: "text/plain" }));
    await until(() => document.querySelector("li.chip:not(.pending)") !== null, "the ready chip");
    typeText("look");
    await settle();
    (document.querySelector("button.send") as HTMLButtonElement).click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]?.content).toBe("look");
    expect(state.sendCalls[0]?.opts.attachment_ids).toEqual(["up1"]);
    /* Out of the composer, into the pending bubble — real chip, not a stub. */
    await until(() => document.querySelector(".user-msg button.chip") !== null, "the pending chip");
    expect(document.querySelector("li.chip")).toBeNull();
    expect(document.querySelector(".user-msg .stub")).toBeNull();
    expect(document.querySelector(".user-msg button.chip")?.textContent).toContain("notes.txt");
    held.release();
    await until(() => document.querySelector(".generating") === null, "done");
    /* The refetched row carries it; the composer stays empty. */
    expect(document.querySelector(".user-msg button.chip")?.getAttribute("title")).toBe(
      "notes.txt",
    );
    expect(document.querySelector("li.chip")).toBeNull();
  });

  it("the detail's vision flag reaches the composer's picker", async () => {
    state.details = [detail({ vision: true })];
    mountView();
    await until(() => filePicker() !== null, "the composer");
    expect(filePicker()?.accept).toContain("image/*");
    const attach = document.querySelector<HTMLButtonElement>('button[aria-label="Attach files"]');
    expect(attach?.disabled).toBe(false);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.details = [detail({ vision: false })];
    mountView();
    await until(() => filePicker() !== null, "the composer again");
    /* Control for the negative: text types are still offered. */
    expect(filePicker()?.accept).toContain("text/*");
    expect(filePicker()?.accept).not.toContain("image/");
  });
});

describe("attachment rollback paths (M2 review)", () => {
  it("a rolled-back first send keeps its id-only attachments as carried stubs that ride the next send", async () => {
    state.details = [
      detail({ composer_prefs: { streaming: true } }),
      detail({ draft: "look" }),
    ];
    /* upstream_rejected 500 says nothing about availability, so the composer
     * stays enabled for the re-send (an unreachable endpoint would disable it). */
    state.script = [
      {
        type: "error",
        error: "upstream_rejected",
        status: 500,
        code: null,
        detail: "upstream rejected (500)",
        draft: "look",
      },
    ];
    mountView({ pendingSend: "look", pendingAttachments: ["a1"] });
    await until(() => state.sendCalls.length === 1, "the first send");
    expect(state.sendCalls[0]?.opts.attachment_ids).toEqual(["a1"]);
    await until(() => document.querySelector(".carried .stub") !== null, "the carried stub chip");
    /* Out of the pending bubble; the text is back in the composer; the notice names the error. */
    expect(document.querySelector(".user-msg .stub")).toBeNull();
    expect(document.querySelector("textarea")?.value).toBe("look");
    expect(bodyText()).toContain("upstream rejected (500)");

    (document.querySelector("button.send") as HTMLButtonElement).click();
    await until(() => state.sendCalls.length === 2, "the second send");
    expect(state.sendCalls[1]?.content).toBe("look");
    expect(state.sendCalls[1]?.opts.attachment_ids).toEqual(["a1"]);
    /* It rolls back again (same script); the × forgets the stub client-side. */
    await until(() => document.querySelector(".carried .stub") !== null, "the stub carried again");
    /* The carried stub opens the viewer for its id too. */
    expect(document.querySelector(".carried .stub svg")).not.toBeNull();
    (document.querySelector(".carried .stub button.open") as HTMLButtonElement).click();
    await until(() => document.querySelector("dialog.attachment") !== null, "the viewer");
    expect(state.textCalls).toEqual(["a1"]);
    await closeAttachmentViewer();
    (document.querySelector(".carried .x") as HTMLButtonElement).click();
    await until(() => document.querySelector(".carried") === null, "the stub row to go");
  });

  /* The composer path against a buffered (stream OFF) send whose HTTP
   * response fails: what happens to the chip the send carried. */
  async function sendFromComposerAndFail(failure: ApiError): Promise<void> {
    const uploaded = {
      id: "up1",
      kind: "text" as const,
      filename: "notes.txt",
      mime: "text/plain",
      size: 3,
      source_id: null,
      page: null,
    };
    state.uploadResult = { ...uploaded, token_estimate: 1, context_length: 8192 };
    state.details = [
      detail({
        vision: true,
        composer_prefs: { streaming: false },
      }),
    ];
    const rejected = Promise.reject(failure);
    /* Handled when sendBuffered awaits it; this only keeps Node's unhandled-
     * rejection tracking quiet in between. */
    rejected.catch(() => {});
    state.sendPromise = rejected;
    mountView();
    await until(() => filePicker() !== null, "the composer");
    pickFile(new File(["abc"], "notes.txt", { type: "text/plain" }));
    await until(() => document.querySelector("li.chip:not(.pending)") !== null, "the ready chip");
    typeText("look");
    await settle();
    (document.querySelector("button.send") as HTMLButtonElement).click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]?.opts.attachment_ids).toEqual(["up1"]);
    await until(() => document.querySelector(".notice") !== null, "the failure notice");
    await settle();
  }

  it("a 404 naming a dead attachment drops its chip instead of restoring it", async () => {
    await sendFromComposerAndFail(
      new ApiError(404, "attachment not found", { detail: "attachment not found" }),
    );
    expect(bodyText()).toContain("Send failed — attachment not found.");
    expect(document.querySelector("li.chip")).toBeNull();
    expect(document.querySelector(".user-msg")).toBeNull();
    /* The text still comes back. */
    expect(document.querySelector("textarea")?.value).toBe("look");
  });

  it("control: a 502 restores the chip to the composer", async () => {
    await sendFromComposerAndFail(
      new ApiError(502, "upstream rejected (500)", {
        error: "upstream_rejected",
        status: 500,
        detail: "upstream rejected (500)",
        draft: "look",
      }),
    );
    expect(bodyText()).toContain("Send failed — upstream rejected (500).");
    expect(document.querySelector("li.chip")?.textContent).toContain("notes.txt");
    expect(document.querySelector("textarea")?.value).toBe("look");
  });

  it("vision follows every refetch of the detail, not just the first load", async () => {
    const held = gate();
    state.details = [
      detail({
        vision: true,
        composer_prefs: { streaming: true },
      }),
      detail({ vision: false, messages: answered().messages }),
    ];
    state.script = [held, doneEvent()];
    mountView({ pendingSend: "hi" });
    await until(() => filePicker() !== null, "the composer");
    /* Control: the initial detail's flag reached the picker. */
    expect(filePicker()?.accept).toContain("image/*");
    held.release();
    await until(() => state.getCalls === 2, "the post-done refetch");
    await until(() => !(filePicker()?.accept ?? "").includes("image/"), "the picker to narrow");
    expect(filePicker()?.accept).toContain("text/*");
  });
});

/* Per-turn notices (M3 audit fix set): the relay's `notice` event and the
 * buffered SendResult's `notices` both surface as a dismissible line above
 * the reply of the turn they belong to — during the stream and after the
 * post-done refetch replaces the live view with the persisted row. */
const OMITTED = "Images in this conversation were not sent: this model can't see images.";

function noticeLines(): string[] {
  return Array.from(document.querySelectorAll(".turn-notice")).map(
    (node) => node.querySelector("span")?.textContent ?? "",
  );
}

describe("per-turn notices", () => {
  it("the wait line: queued then model_pending, each its own sentence, cleared at the first reply event", async () => {
    const held = gate();
    state.details = [
      detail({ composer_prefs: { streaming: true } }),
      detail({
        messages: [
          message({ id: "m1", role: "user", content: "hi" }),
          message({ id: "m2", role: "assistant", content: ANSWER }),
        ],
      }),
    ];
    const QUEUED = "Waiting to send — another large message is going out first.";
    const PENDING = "Waiting for the model to start. This can take a while on a long conversation, or when it's handling other requests.";
    const sent = gate();
    const admitted = gate();
    state.script = [
      { type: "notice", code: "queued", detail: QUEUED },
      sent,
      { type: "notice", code: "model_pending", detail: PENDING },
      held,
      { type: "content", text: "forty" },
      admitted,
      doneEvent(),
    ];
    mountView({ pendingSend: "hi" });
    await until(() => document.querySelector(".turn-notice.waiting") !== null, "the wait line");
    expect(document.querySelector(".turn-notice.waiting")?.textContent).toContain(QUEUED);
    expect(document.querySelector(".turn-notice.waiting .dismiss")).toBeNull();
    /* Nothing has left yet: the indicator and the composer say so, not "Generating…". */
    expect(document.querySelector(".generating")?.textContent).toContain("Waiting to send…");
    expect((document.querySelector("textarea") as HTMLTextAreaElement).placeholder).toBe("Waiting to send…");
    sent.release();
    await until(() => document.querySelector(".turn-notice.waiting")?.textContent?.includes(PENDING) === true, "the model line");
    expect(document.querySelectorAll(".turn-notice.waiting").length).toBe(1);
    expect(document.querySelector(".generating")?.textContent).not.toContain("Waiting to send…");
    expect((document.querySelector("textarea") as HTMLTextAreaElement).placeholder).toBe("Generating…");
    held.release();
    await until(() => document.querySelector(".stream-blocks") !== null, "the first content");
    /* Admitted: the wait line is gone the moment the reply starts... */
    expect(document.querySelector(".turn-notice.waiting")).toBeNull();
    admitted.release();
    await until(() => document.querySelector(".generating") === null, "done");
    /* ...and it is never filed with the persisted turn. */
    expect(noticeLines()).toEqual([]);
    expect(document.querySelector(".turn-notice")).toBeNull();
  });

  it("buffered: the queued notice in the 201 body is not filed with the turn either", async () => {
    state.details = [
      detail({ composer_prefs: { streaming: false } }),
      detail({
        messages: [
          message({ id: "m1", role: "user", content: "hi" }),
          message({ id: "m2", role: "assistant", content: ANSWER }),
        ],
      }),
    ];
    state.sendPromise = Promise.resolve({
      user_message: message({ id: "m1", role: "user", content: "hi" }),
      assistant_message: message({ id: "m2", role: "assistant", content: ANSWER }),
      notices: [
        { code: "queued", detail: "Waiting to send — another large message is going out first." },
        { code: "model_pending", detail: "Waiting for the model to start. This can take a while on a long conversation, or when it's handling other requests." },
        { code: "images_omitted", detail: OMITTED },
      ],
    });
    mountView({ pendingSend: "hi" });
    await until(() => document.querySelector(".generating") === null, "done");
    await until(() => noticeLines().length > 0, "the lasting notice on the turn");
    expect(noticeLines()).toEqual([OMITTED]);
  });

  it("streaming: the notice event shows above the live reply, survives done's refetch, dismisses", async () => {
    const held = gate();
    state.details = [
      detail({ composer_prefs: { streaming: true } }),
      detail({
        messages: [
          message({ id: "m1", role: "user", content: "hi" }),
          message({ id: "m2", role: "assistant", content: ANSWER }),
        ],
      }),
    ];
    state.script = [
      { type: "notice", code: "images_omitted", detail: OMITTED },
      { type: "content", text: "forty" },
      held,
      doneEvent(),
    ];
    mountView({ pendingSend: "hi" });
    await until(() => noticeLines().length === 1, "the notice line mid-stream");
    expect(noticeLines()[0]).toBe(OMITTED);
    /* Above the reply: inside the live assistant block, before the content. */
    const liveBlock = document.querySelector(".turn-notice")?.closest(".assistant-msg");
    expect(liveBlock).not.toBeNull();
    expect(liveBlock?.firstElementChild?.classList.contains("turn-notice")).toBe(true);
    expect(liveBlock?.querySelector(".stream-blocks")).not.toBeNull();

    held.release();
    await until(() => state.getCalls === 2, "the post-done refetch");
    await until(() => document.querySelector(".generating") === null, "done");
    /* The live view is gone; the notice now sits on the persisted reply. */
    expect(noticeLines()).toEqual([OMITTED]);
    const turn = document.querySelector(".turn-notice")?.closest(".assistant-msg");
    expect(turn?.textContent).toContain(ANSWER);
    expect(turn?.firstElementChild?.classList.contains("turn-notice")).toBe(true);

    (document.querySelector(".turn-notice .dismiss") as HTMLButtonElement).click();
    await until(() => noticeLines().length === 0, "the notice to dismiss");
    expect(bodyText()).toContain(ANSWER);
  });

  it("buffered: SendResult.notices render above that turn's reply and dismiss", async () => {
    const buffered = { resolve: (_value: SendResult) => {} };
    state.sendPromise = new Promise<SendResult>((resolve) => (buffered.resolve = resolve));
    state.details = [
      detail({ composer_prefs: { streaming: false } }),
    ];
    /* The follower attaches to nothing: the JSON side owns the terminal. */
    state.script = [];
    mountView({ pendingSend: "hi" });
    await until(() => state.sendCalls.length === 1, "the buffered send");
    expect(state.sendCalls[0]?.opts.stream).toBe(false);
    const persisted = answered({ streamed: false, reasoning: null }).messages;
    buffered.resolve({
      user_message: persisted[0],
      assistant_message: { ...persisted[1], finish_reason: "stop" },
      notices: [{ code: "images_omitted", detail: OMITTED }],
    });
    await until(() => noticeLines().length === 1, "the notice line on the buffered reply");
    const turn = document.querySelector(".turn-notice")?.closest(".assistant-msg");
    expect(turn?.textContent).toContain(ANSWER);
    expect(turn?.firstElementChild?.classList.contains("turn-notice")).toBe(true);
    expect(noticeLines()).toEqual([OMITTED]);
    (document.querySelector(".turn-notice .dismiss") as HTMLButtonElement).click();
    await until(() => noticeLines().length === 0, "the notice to dismiss");
    expect(bodyText()).toContain(ANSWER);
  });
});

describe("carried stubs count toward the composer cap", () => {
  it("seven carried stubs leave one slot: of two picks, one uploads and one is refused", async () => {
    const stubs = Array.from({ length: 7 }, (_, i) => `a${i + 1}`);
    state.uploadResult = {
      id: "up1",
      kind: "text",
      filename: "notes.txt",
      mime: "text/plain",
      size: 3,
      source_id: null,
      page: null,
      token_estimate: 1,
      context_length: 8192,
    };
    state.details = [
      detail({ composer_prefs: { streaming: true } }),
      detail({ draft: "look" }),
    ];
    state.script = [
      {
        type: "error",
        error: "upstream_rejected",
        status: 500,
        code: null,
        detail: "upstream rejected (500)",
        draft: "look",
      },
    ];
    mountView({ pendingSend: "look", pendingAttachments: stubs });
    await until(() => document.querySelectorAll(".carried .stub").length === 7, "the carried stubs");
    await until(() => document.querySelector(".generating") === null, "the rollback to settle");
    pickFile(
      new File(["a"], "a.txt", { type: "text/plain" }),
      new File(["b"], "b.txt", { type: "text/plain" }),
    );
    await until(() => document.querySelector("li.chip.failed") !== null, "the refused chip");
    await settle();
    expect(state.uploadCalls).toBe(1);
    expect(document.querySelectorAll("li.chip.failed")).toHaveLength(1);
    expect(document.querySelector("li.chip.failed")?.textContent).toContain(
      "At most 8 attachments",
    );
    expect(document.querySelectorAll("li.chip:not(.failed)")).toHaveLength(1);
  });
});

/* M3 chat polish; the strip became a header button + dialog in M4b. */
describe("system-prompt viewer", () => {
  const PROMPT = "You are terse.\n\n  Keep indentation.";

  function manyMessages(): Message[] {
    const out: Message[] = [];
    for (let i = 1; i <= 8; i++) {
      out.push(message({ id: `u${i}`, role: "user", content: `question ${i}` }));
      out.push(message({ id: `a${i}`, role: "assistant", content: `answer ${i}` }));
    }
    return out;
  }

  function headerButton(): HTMLButtonElement | null {
    return document.querySelector<HTMLButtonElement>(".chat-head button.sys-prompt");
  }

  function viewer(): HTMLDialogElement | null {
    return document.querySelector<HTMLDialogElement>("dialog.system-prompt");
  }

  it("the header names the prompt as a button; the transcript carries no strip", async () => {
    state.details = [
      detail({
        system_prompt: PROMPT,
        system_prompt_name: "Terse",
        messages: [message({ id: "m1", role: "user", content: "hi" })],
      }),
    ];
    mountView();
    await until(() => headerButton() !== null, "the header button");
    expect(headerButton()?.textContent?.replace(/\s+/g, " ").trim()).toBe("System prompt — Terse");
    /* Outside the scroll container, above it. */
    expect(headerButton()?.closest(".scroll")).toBeNull();
    const head = headerButton()!.closest(".chat-head")!;
    expect(head.nextElementSibling?.classList.contains("scroll-wrap")).toBe(true);
    /* No strip, no prompt text in the transcript: the day separator leads. */
    expect(document.querySelector(".sys-prompt-strip, .messages .sys-prompt")).toBeNull();
    const first = document.querySelector(".messages")?.firstElementChild;
    expect(first?.classList.contains("day-sep")).toBe(true);
    expect(document.querySelector(".scroll")?.textContent).not.toContain("Keep indentation");
    expect(viewer()).toBeNull();
  });

  it("opens the exact snapshot in a dialog, leaving the transcript's scroll position alone", async () => {
    state.details = [
      detail({ system_prompt: PROMPT, system_prompt_name: "Terse", messages: manyMessages() }),
    ];
    mountView();
    await until(() => headerButton() !== null, "the header button");
    await until(() => userBubbles().length === 8, "the messages");
    await settle();
    const scroller = document.querySelector<HTMLElement>(".scroll")!;
    /* jsdom persists scrollTop writes; park the reader mid-transcript. */
    scroller.scrollTop = 120;
    expect(scroller.scrollTop).toBe(120);
    /* Then intercept every further write to it. */
    const writes = vi.fn();
    let position = 120;
    Object.defineProperty(scroller, "scrollTop", {
      configurable: true,
      get: () => position,
      set: (value: number) => {
        writes(value);
        position = value;
      },
    });
    /* Control for the negative below: the interception sees a write. */
    scroller.scrollTop = 121;
    expect(writes).toHaveBeenCalledTimes(1);
    scroller.scrollTop = 120;
    writes.mockClear();

    headerButton()!.click();
    await until(() => viewer() !== null, "the viewer");
    await settle();
    expect(viewer()?.hasAttribute("open")).toBe(true);
    expect(viewer()?.getAttribute("aria-labelledby")).toBe("system-prompt-title");
    expect(document.getElementById("system-prompt-title")?.textContent).toBe(
      "System prompt — Terse",
    );
    expect(viewer()?.querySelector("pre.body")?.textContent).toBe(PROMPT);
    /* The dialog is not inside the scroll container. */
    expect(scroller.contains(viewer())).toBe(false);
    expect(writes).not.toHaveBeenCalled();
    expect(scroller.scrollTop).toBe(120);
    expect(userBubbles()).toHaveLength(8);

    (viewer()?.querySelector('button[aria-label="Close"]') as HTMLButtonElement).click();
    await until(() => viewer() === null, "the viewer to unmount");
    await settle();
    expect(writes).not.toHaveBeenCalled();
    expect(scroller.scrollTop).toBe(120);
    /* The button is still there for the next look. */
    expect(headerButton()).not.toBeNull();
  });

  it("an unnamed prompt reads System prompt on the button and the title", async () => {
    state.details = [
      detail({
        system_prompt: PROMPT,
        system_prompt_name: null,
        messages: [message({ id: "m1", role: "user", content: "hi" })],
      }),
    ];
    mountView();
    await until(() => headerButton() !== null, "the header button");
    expect(headerButton()?.textContent?.trim()).toBe("System prompt");
    headerButton()!.click();
    await until(() => viewer() !== null, "the viewer");
    expect(document.getElementById("system-prompt-title")?.textContent).toBe("System prompt");
  });

  it("control: no header button and no viewer without a system prompt", async () => {
    state.details = [detail({ messages: [message({ id: "m1", role: "user", content: "hi" })] })];
    mountView();
    await until(() => userBubbles().length === 1, "the message");
    expect(headerButton()).toBeNull();
    expect(document.querySelector(".chat-head")).toBeNull();
    expect(viewer()).toBeNull();
  });
});

describe("copy buttons", () => {
  const RAW = "**bold** and `code`\n\n- item";

  async function mountAnswered(): Promise<HTMLButtonElement> {
    state.details = [
      detail({
        messages: [
          message({ id: "m1", role: "user", content: "hi" }),
          message({ id: "m2", role: "assistant", content: RAW }),
        ],
      }),
    ];
    mountView();
    await until(
      () => document.querySelector('button[aria-label="Copy message"]') !== null,
      "the copy button",
    );
    return document.querySelector<HTMLButtonElement>('button[aria-label="Copy message"]')!;
  }

  it("the whole-message button writes the RAW markdown and flips to Copied", async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    const button = await mountAnswered();
    expect(button.textContent?.trim()).toBe("Copy");
    /* Control: only the assistant message has one. */
    expect(document.querySelectorAll('button[aria-label="Copy message"]')).toHaveLength(1);
    button.click();
    await until(() => button.textContent?.trim() === "Copied", "the Copied state");
    expect(writeText).toHaveBeenCalledTimes(1);
    expect(writeText).toHaveBeenCalledWith(RAW);
    expect(button.classList.contains("done")).toBe(true);
  });

  it("without a clipboard the button says so instead of failing silently", async () => {
    const button = await mountAnswered();
    button.click();
    await until(() => button.textContent?.trim() === "Copy unavailable", "the fallback label");
  });

  it("each rendered code block gets its own copy button", async () => {
    state.details = [
      detail({
        messages: [
          message({ id: "m1", role: "user", content: "hi" }),
          message({ id: "m2", role: "assistant", content: "```js\nlet a = 1;\n```\n\ntext" }),
        ],
      }),
    ];
    mountView();
    await until(() => document.querySelector("pre > button.copy-code") !== null, "the code button");
    expect(document.querySelectorAll("pre > button.copy-code")).toHaveLength(1);
  });
});

describe("date separators", () => {
  const now = new Date();
  const at = (dayOffset: number, hour: number) =>
    new Date(now.getFullYear(), now.getMonth(), now.getDate() + dayOffset, hour).toISOString();

  function separators(): string[] {
    return Array.from(document.querySelectorAll(".day-sep")).map(
      (node) => node.textContent?.trim() ?? "",
    );
  }

  it("one separator per local-day boundary, placed above that day's first message", async () => {
    state.details = [
      detail({
        messages: [
          message({ id: "m1", role: "user", content: "a", created_at: at(-1, 9) }),
          message({ id: "m2", role: "assistant", content: "b", created_at: at(-1, 10) }),
          message({ id: "m3", role: "user", content: "c", created_at: at(0, 1) }),
          message({ id: "m4", role: "assistant", content: "d", created_at: at(0, 2) }),
        ],
      }),
    ];
    mountView();
    await until(() => document.querySelectorAll(".day-sep").length === 2, "two separators");
    expect(separators()).toEqual(["Yesterday", "Today"]);
    const seps = document.querySelectorAll(".day-sep");
    expect(seps[0].nextElementSibling?.getAttribute("data-message-id")).toBe("m1");
    expect(seps[1].nextElementSibling?.getAttribute("data-message-id")).toBe("m3");
  });

  it("control: a single-day conversation gets exactly one (leading) separator", async () => {
    state.details = [
      detail({
        messages: [
          message({ id: "m1", role: "user", content: "a", created_at: at(0, 1) }),
          message({ id: "m2", role: "assistant", content: "b", created_at: at(0, 2) }),
          message({ id: "m3", role: "user", content: "c", created_at: at(0, 3) }),
        ],
      }),
    ];
    mountView();
    await until(() => userBubbles().length === 2, "the messages");
    expect(separators()).toEqual(["Today"]);
  });
});

/* The per-model reasoning level. */
const DIAL: ReasoningConfig = { shape: "dial", levels: ["low", "medium", "high"], default: "medium" };
const SWITCH: ReasoningConfig = { shape: "switch", levels: ["off", "on"], default: "off" };
const ALWAYS_ON: ReasoningConfig = { shape: "none", levels: ["on"], default: "on" };

function effortSelect(): HTMLSelectElement | null {
  return document.querySelector<HTMLSelectElement>('select[aria-label="Reasoning effort"]');
}

function reasoningCheckbox(): HTMLInputElement | null {
  for (const input of document.querySelectorAll<HTMLInputElement>('.toggles input[type="checkbox"]')) {
    if (input.closest("label")?.textContent?.trim() === "Reasoning") return input;
  }
  return null;
}

function staleNotices(): string[] {
  return Array.from(document.querySelectorAll(".notice.stale span")).map(
    (node) => node.textContent ?? "",
  );
}

/* The prefs each saveDraft call carried (the mock records the arguments). */
function savedPrefs(): unknown[] {
  return (saveDraft as unknown as Mock).mock.calls.map(
    (call) => (call[2] as { prefs?: unknown } | undefined)?.prefs,
  );
}

describe("reasoning level", () => {
  it("a send carries the detail's effective level and no M1 boolean; the composer shows it", async () => {
    state.details = [
      detail({ reasoning: DIAL, reasoning_level: "high" }),
      detail({ reasoning: DIAL, reasoning_level: "high", messages: answered().messages }),
    ];
    state.script = [doneEvent()];
    mountView({ pendingSend: "hi" });
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]?.opts.reasoning_level).toBe("high");
    expect(state.sendCalls[0]?.opts).not.toHaveProperty("reasoning");
    await until(() => document.querySelector(".generating") === null, "done");
    expect(effortSelect()?.value).toBe("high");
    expect(reasoningCheckbox()).toBeNull();
    /* Opening and sending alone wrote no prefs: the level was the stored one. */
    await new Promise((resolve) => setTimeout(resolve, 1200));
    expect(savedPrefs()).toEqual([]);
  });

  it("a new chat's explicit pick wins over the detail for the first send, then reaches the prefs", async () => {
    /* The refetch after done still reports the stored (default) level: the
     * prefs PUT has not gone out yet — the pick must survive it. */
    state.details = [
      detail({ reasoning: DIAL, reasoning_level: "medium" }),
      detail({ reasoning: DIAL, reasoning_level: "medium", messages: answered().messages }),
    ];
    state.script = [doneEvent()];
    mountView({ pendingSend: "hi", pendingReasoningLevel: "low" });
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]?.opts.reasoning_level).toBe("low");
    await until(() => document.querySelector(".generating") === null, "done");
    expect(effortSelect()?.value).toBe("low");
    /* The pick is a user change: once the generation is over, the debounced
     * prefs PUT carries it, so the memory holds it on the next open. */
    await until(
      () => savedPrefs().some((prefs) => (prefs as { reasoning_level?: unknown })?.reasoning_level === "low"),
      "the prefs PUT carrying the pick",
    );
    expect(savedPrefs().at(-1)).toEqual({ streaming: true, reasoning_level: "low" });
  });

  it("a stale stored level: the composer shows the default with a one-time notice", async () => {
    state.details = [detail({ reasoning: DIAL, reasoning_level: "medium", reasoning_level_stale: true })];
    mountView();
    await until(() => staleNotices().length === 1, "the stale notice");
    expect(staleNotices()[0]).toContain('reset to "medium"');
    expect(effortSelect()?.value).toBe("medium");
    /* Opening alone writes nothing, stale or not. */
    await new Promise((resolve) => setTimeout(resolve, 1200));
    expect(savedPrefs()).toEqual([]);
    (document.querySelector(".notice.stale .dismiss") as HTMLButtonElement).click();
    await until(() => staleNotices().length === 0, "the notice to dismiss");
  });

  it("control: no notice when the stored level still exists", async () => {
    state.details = [detail({ reasoning: DIAL, reasoning_level: "high", reasoning_level_stale: false })];
    mountView();
    await until(() => effortSelect() !== null, "the composer");
    await settle();
    expect(staleNotices()).toEqual([]);
  });

  it("a level changed in the composer rides the next send and the prefs", async () => {
    state.details = [
      detail({ reasoning: SWITCH, reasoning_level: "off" }),
      detail({ reasoning: SWITCH, reasoning_level: "off", messages: answered().messages }),
    ];
    state.script = [doneEvent()];
    mountView();
    await until(() => reasoningCheckbox() !== null, "the Reasoning checkbox");
    expect(reasoningCheckbox()?.checked).toBe(false);
    reasoningCheckbox()!.click();
    flushSync();
    typeText("hi");
    await settle();
    (document.querySelector("button.send") as HTMLButtonElement).click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]?.opts.reasoning_level).toBe("on");
    await until(() => document.querySelector(".generating") === null, "done");
    /* The flip survives done's refetch (the row still has "on"). */
    expect(reasoningCheckbox()?.checked).toBe(true);
    await until(
      () => savedPrefs().some((prefs) => (prefs as { reasoning_level?: unknown })?.reasoning_level === "on"),
      "the prefs PUT carrying the flip",
    );
  });

  it("a row reclassified under an open conversation: done's refetch resolves the level to the new default", async () => {
    /* The composer showed "high" on a dial; by the time the turn lands an
     * admin has made the row a switch — "high" no longer exists. */
    state.details = [
      detail({ reasoning: DIAL, reasoning_level: "high" }),
      detail({ reasoning: SWITCH, reasoning_level: "off", messages: answered().messages }),
    ];
    state.script = [doneEvent()];
    mountView({ pendingSend: "hi" });
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]?.opts.reasoning_level).toBe("high");
    await until(() => document.querySelector(".generating") === null, "done");
    expect(effortSelect()).toBeNull();
    expect(reasoningCheckbox()?.checked).toBe(false);
  });

  it("a reasoning_level 422 refetches the detail and re-renders the new shape", async () => {
    /* An admin turned the dial into a switch while this conversation was
     * open. The send names "high", the server refuses it (never a silent
     * substitution) — and only a refetch makes the composer offer the new
     * control, so without one every retry repeats the same 422. */
    state.details = [
      detail({
        reasoning: DIAL,
        reasoning_level: "high",
        composer_prefs: { streaming: false },
      }),
      detail({ reasoning: SWITCH, reasoning_level: "off" }),
    ];
    const rejected = Promise.reject(
      new ApiError(422, "reasoning_level must be one of: off, on", {
        detail: "reasoning_level must be one of: off, on",
      }),
    );
    rejected.catch(() => {});
    state.sendPromise = rejected;
    mountView();
    await until(() => effortSelect() !== null, "the dial");
    typeText("hi");
    await settle();
    (document.querySelector("button.send") as HTMLButtonElement).click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]?.opts.reasoning_level).toBe("high");
    await until(() => reasoningCheckbox() !== null, "the switch the refetch brought");
    expect(effortSelect()).toBeNull();
    expect(reasoningCheckbox()?.checked).toBe(false);
    expect(staleNotices()[0]).toContain("changed while you were here");
    /* The draft came back, and the retry carries a level the row has. */
    expect(document.querySelector("textarea")?.value).toBe("hi");
    (document.querySelector("button.send") as HTMLButtonElement).click();
    await until(() => state.sendCalls.length === 2, "the retry");
    expect(state.sendCalls[1]?.opts.reasoning_level).toBe("off");
  });

  it("control: a 422 that is not about the level does not refetch", async () => {
    state.details = [
      detail({
        reasoning: DIAL,
        reasoning_level: "high",
        composer_prefs: { streaming: false },
      }),
      detail({ reasoning: SWITCH, reasoning_level: "off" }),
    ];
    const rejected = Promise.reject(
      new ApiError(422, "This model can't see images", { detail: "This model can't see images" }),
    );
    rejected.catch(() => {});
    state.sendPromise = rejected;
    mountView();
    await until(() => effortSelect() !== null, "the dial");
    typeText("hi");
    await settle();
    (document.querySelector("button.send") as HTMLButtonElement).click();
    await until(() => document.querySelector(".notice") !== null, "the failure notice");
    await settle();
    expect(effortSelect()?.value).toBe("high");
    expect(staleNotices()).toEqual([]);
  });

  it("a gone row (reasoning null): no control, and the send carries a null level", async () => {
    state.details = [detail({ reasoning: null, reasoning_level: null }), answered()];
    state.script = [doneEvent()];
    mountView({ pendingSend: "hi" });
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]?.opts.reasoning_level).toBeNull();
    await until(() => document.querySelector(".generating") === null, "done");
    expect(effortSelect()).toBeNull();
    expect(reasoningCheckbox()).toBeNull();
  });

  it("the meta line: the level for switch/dial rows, nothing for none rows, the M1 boolean for NULL", async () => {
    async function metaOf(config: ReasoningConfig | null, row: Partial<Message>): Promise<string> {
      if (component !== null) unmount(component);
      component = null;
      document.body.innerHTML = "";
      state.getCalls = 0;
      state.details = [
        detail({
          reasoning: config,
          reasoning_level: config?.default ?? null,
          messages: [
            message({ id: "m1", role: "user", content: "hi" }),
            message({ id: "m2", role: "assistant", content: ANSWER, ...row }),
          ],
        }),
      ];
      mountView();
      await until(() => document.querySelector(".assistant-msg") !== null, "the reply");
      return document.querySelector(".assistant-msg")?.getAttribute("title") ?? "";
    }
    expect(await metaOf(DIAL, { reasoning_level: "high", reasoning_enabled: true })).toContain(
      "reasoning: high",
    );
    expect(await metaOf(SWITCH, { reasoning_level: "off", reasoning_enabled: false })).toContain(
      "reasoning: off",
    );
    /* A none row: no control existed, the trace speaks for itself. */
    const none = await metaOf(ALWAYS_ON, { reasoning_level: "on", reasoning_enabled: true });
    expect(none).not.toContain("reasoning");
    /* Pre-M3.5 rows: the M1 boolean. */
    expect(await metaOf(DIAL, { reasoning_level: null, reasoning_enabled: true })).toContain(
      "reasoning on",
    );
    expect(await metaOf(DIAL, { reasoning_level: null, reasoning_enabled: false })).not.toContain(
      "reasoning",
    );
  });
});

describe("tap-to-reveal", () => {
  function pointerDown(target: Element, pointerType: string): void {
    const event = new Event("pointerdown", { bubbles: true });
    Object.defineProperty(event, "pointerType", { value: pointerType });
    target.dispatchEvent(event);
  }

  it("a touch tap toggles the meta line under the bubble; a mouse click does not", async () => {
    state.details = [detail({ messages: [message({ id: "m1", role: "user", content: "hi" })] })];
    mountView();
    await until(() => document.querySelector(".user-msg") !== null, "the bubble");
    const bubble = document.querySelector<HTMLElement>(".user-msg")!;
    pointerDown(bubble, "mouse");
    bubble.click();
    await settle();
    expect(document.querySelector(".stamp")).toBeNull();

    pointerDown(bubble, "touch");
    bubble.click();
    await until(() => document.querySelector(".stamp") !== null, "the revealed meta");
    /* The same line hover shows via the title. */
    expect(document.querySelector(".stamp")?.textContent).toBe(bubble.getAttribute("title"));
    expect(bubble.contains(document.querySelector(".stamp"))).toBe(true);

    pointerDown(bubble, "touch");
    bubble.click();
    await until(() => document.querySelector(".stamp") === null, "toggled back off");
  });
});

/* ---- M4 ------------------------------------------------------------------ */

const UNREACHABLE: Availability = { available: false, reason: "endpoint_unreachable" };
const NOT_LISTED: Availability = { available: false, reason: "model_not_listed" };
const DISABLED: Availability = { available: false, reason: "model_disabled" };
const LIVE: Availability = { available: true, reason: null };
const INCONCLUSIVE: Availability = { available: null, reason: "probe_timeout" };

function banner(): HTMLElement | null {
  return document.querySelector<HTMLElement>(".banner");
}

function bannerText(): string {
  return banner()?.querySelector("span")?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

function retryButton(): HTMLButtonElement | null {
  return document.querySelector<HTMLButtonElement>(".banner .retry");
}

function composerLocked(): boolean {
  return document.querySelector<HTMLTextAreaElement>(".composer textarea")?.disabled ?? true;
}

/* The poll and the visibility hook read document.visibilityState; jsdom's is
 * a prototype getter, so tests shadow it with an own property. */
function setVisibility(value: "visible" | "hidden"): void {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => value });
}

function resetVisibility(): void {
  delete (document as { visibilityState?: unknown }).visibilityState;
}

describe("availability banner and Retry", () => {
  afterEach(() => {
    vi.useRealTimers();
    resetVisibility();
  });

  async function mountWith(...results: Array<Availability | "reject">): Promise<void> {
    state.availabilityResults = results;
    state.details = [detail({ messages: [message({ id: "m1", role: "user", content: "hi" })] })];
    mountView();
    await until(() => filePicker() !== null, "the composer");
    await until(() => state.availabilityCalls === 1, "the open-time probe");
    await settle();
  }

  it("endpoint_unreachable: names the endpoint, locks the composer, offers Retry", async () => {
    await mountWith(UNREACHABLE);
    expect(bannerText()).toBe("test-model is currently unavailable: its endpoint is unreachable.");
    expect(composerLocked()).toBe(true);
    expect(retryButton()).not.toBeNull();
    expect(retryButton()?.disabled).toBe(false);
    expect(retryButton()?.textContent?.trim()).toBe("Retry");
  });

  it("model_not_listed: says it may need to be started (the user-actionable reason)", async () => {
    await mountWith(NOT_LISTED);
    expect(bannerText()).toBe(
      "test-model is currently unavailable: it is not listed on its endpoint — it may need to be started.",
    );
    expect(bannerText()).not.toContain("unreachable");
    expect(retryButton()).not.toBeNull();
  });

  it("model_disabled: names the admin and HIDES Retry — a re-probe cannot help", async () => {
    await mountWith(DISABLED);
    expect(bannerText()).toBe("test-model was disabled by an admin.");
    expect(composerLocked()).toBe(true);
    expect(retryButton()).toBeNull();
  });

  it("control: a live answer shows no banner and leaves the composer open", async () => {
    await mountWith(LIVE);
    expect(banner()).toBeNull();
    expect(composerLocked()).toBe(false);
  });

  it("an inconclusive answer changes nothing: no banner on open, and an existing banner stays", async () => {
    await mountWith(INCONCLUSIVE);
    expect(banner()).toBeNull();
    expect(composerLocked()).toBe(false);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.getCalls = 0;
    state.availabilityCalls = 0;
    /* Unavailable, then Retry gets a null: the banner keeps its reason. */
    await mountWith(NOT_LISTED, { available: null, reason: "upstream_timeout" });
    expect(bannerText()).toContain("not listed");
    retryButton()!.click();
    await until(() => state.availabilityCalls === 2, "the retry probe");
    await settle();
    expect(bannerText()).toContain("not listed");
    expect(composerLocked()).toBe(true);
  });

  it("a probe REQUEST that fails is inconclusive too: no banner, composer open, and it retries", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    setVisibility("visible");
    /* A dead spot on the way to OUR API observed nothing about the model. */
    await mountWith("reject", LIVE);
    expect(banner()).toBeNull();
    expect(composerLocked()).toBe(false);
    /* And it must still be retried — nothing on screen would prompt one. */
    await vi.advanceTimersByTimeAsync(30_000);
    await until(() => state.availabilityCalls === 2, "the retry after a failed request");
    await settle();
    expect(banner()).toBeNull();
    /* Settled live: the poll stops. */
    await vi.advanceTimersByTimeAsync(60_000);
    await settle();
    expect(state.availabilityCalls).toBe(2);
  });

  it("an inconclusive ANSWER polls too, the same as a failed request, and stops once settled", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    setVisibility("visible");
    /* A router 504 on the probe: nothing on screen, nothing to retry by hand. */
    await mountWith(INCONCLUSIVE, LIVE);
    expect(banner()).toBeNull();
    expect(composerLocked()).toBe(false);
    await vi.advanceTimersByTimeAsync(30_000);
    await until(() => state.availabilityCalls === 2, "the retry after an inconclusive answer");
    await settle();
    expect(banner()).toBeNull();
    /* Settled live: the poll stops. */
    await vi.advanceTimersByTimeAsync(60_000);
    await settle();
    expect(state.availabilityCalls).toBe(2);
  });

  it("an existing banner survives a Retry whose request fails", async () => {
    await mountWith(NOT_LISTED, "reject");
    expect(bannerText()).toContain("not listed");
    retryButton()!.click();
    await until(() => state.availabilityCalls === 2, "the retry probe");
    await settle();
    expect(bannerText()).toContain("not listed");
    expect(bannerText()).not.toContain("unreachable");
    expect(composerLocked()).toBe(true);
  });

  it("Retry is disabled and reads Checking… while the probe runs, then clears the banner on a live answer", async () => {
    await mountWith(UNREACHABLE, LIVE);
    const held = gate();
    state.availabilityGate = held;
    retryButton()!.click();
    await until(() => retryButton()?.disabled === true, "the in-flight state");
    expect(retryButton()?.textContent?.trim()).toBe("Checking…");
    expect(state.availabilityCalls).toBe(2);
    /* A second click while in flight stacks no request. */
    retryButton()!.click();
    await settle();
    expect(state.availabilityCalls).toBe(2);
    held.release();
    await until(() => banner() === null, "the banner to clear");
    expect(composerLocked()).toBe(false);
  });

  it("polls every 30 s while unavailable and visible, skips hidden ticks, probes on return", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    setVisibility("visible");
    await mountWith(UNREACHABLE, UNREACHABLE, LIVE);
    /* Control: just short of a tick, nothing. */
    await vi.advanceTimersByTimeAsync(29_000);
    expect(state.availabilityCalls).toBe(1);
    await vi.advanceTimersByTimeAsync(1_000);
    await until(() => state.availabilityCalls === 2, "the first tick's probe");
    await settle();
    expect(banner()).not.toBeNull();
    /* Hidden: the tick fires but probes nothing. */
    setVisibility("hidden");
    await vi.advanceTimersByTimeAsync(30_000);
    await settle();
    expect(state.availabilityCalls).toBe(2);
    /* Back to the tab: an immediate probe, and this one says live. */
    setVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    await until(() => state.availabilityCalls === 3, "the visibility probe");
    await until(() => banner() === null, "the banner to clear");
    /* Recovered: no more ticks. */
    await vi.advanceTimersByTimeAsync(60_000);
    await settle();
    expect(state.availabilityCalls).toBe(3);
  });
});

const CONTEXT: ContextInfo = {
  context_length: 131072,
  max_output_tokens: 4096,
  reserved: 4096 + 256, // M5.2: the server's reservation — the cap plus the clamp margin
  measured: 12000,
  added_estimate: 400,
  source: "usage",
  image_bytes: 0,
  max_image_bytes: 452 * 1024 ** 2,
};

/* u1 a1 u2 a2 u3 a3 — the cutoff rule's minimum; the cutoff is a1. */
function threeExchanges(): Message[] {
  const out: Message[] = [];
  for (let i = 1; i <= 3; i++) {
    out.push(message({ id: `u${i}`, role: "user", content: `question ${i}` }));
    out.push(message({ id: `a${i}`, role: "assistant", content: `answer ${i}` }));
  }
  return out;
}

const SUMMARY = {
  text: "Questions 1 and 2 were asked and answered.",
  upto_message_id: "a1",
  created_at: "2026-09-05T10:00:00Z",
};

function meter(): HTMLElement | null {
  return document.querySelector<HTMLElement>(".meter");
}

function meterNums(): string {
  return meter()?.querySelector(".nums")?.textContent?.trim() ?? "";
}

async function openMenu(): Promise<HTMLButtonElement> {
  (document.querySelector(".meter .more") as HTMLButtonElement).click();
  await until(() => document.querySelector(".meter .item") !== null, "the menu");
  return document.querySelector<HTMLButtonElement>(".meter .item")!;
}

function menuReason(): string | null {
  return document.querySelector(".meter .why")?.textContent?.trim() ?? null;
}

function seam(): HTMLElement | null {
  return document.querySelector<HTMLElement>(".seam");
}

async function mountDetail(overrides: Partial<ConversationDetail>): Promise<void> {
  state.details = [detail({ context: CONTEXT, ...overrides })];
  mountView();
  await until(() => filePicker() !== null, "the composer");
  await settle();
}

describe("context meter", () => {
  it("is hidden before the first reply and shows from the first counted reply on", async () => {
    await mountDetail({ messages: [message({ id: "u1", role: "user", content: "hi" })] });
    expect(meter()).toBeNull();
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.getCalls = 0;
    await mountDetail({ messages: answered().messages });
    expect(meter()).not.toBeNull();
    expect(meterNums()).toBe("12.4k / 127k tokens");
    expect(meter()?.getAttribute("title")).toContain("12,000 tokens reported by the model");
    expect(meter()?.classList.contains("neutral")).toBe(true);
    /* The draft is charged at ceil(chars/4); the strip's rounding hides 11
     * tokens, the title names them. */
    typeText("a".repeat(41));
    await until(
      () => meter()?.getAttribute("title")?.includes("and 11 for your draft") === true,
      "the draft charged",
    );
    expect(meterNums()).toBe("12.4k / 127k tokens");
  });

  it("no meter without a context (the model row is gone), even with replies", async () => {
    await mountDetail({ context: null, messages: answered().messages });
    expect(meter()).toBeNull();
  });

  it("an estimate-sourced count carries the ~ on the whole figure, and the room is the server's", async () => {
    await mountDetail({
      context: { ...CONTEXT, measured: null, source: "estimate", reserved: 16384 + 256 },
      messages: answered().messages,
      composer_prefs: { streaming: true },
    });
    /* 131072 − 16640: the server's reservation, not a client re-derivation. */
    expect(meterNums()).toBe("400 / 114k tokens");
    expect(meter()?.getAttribute("title")).toContain("Not yet counted by the model");
  });

  it("bands: amber from 80 %, red when the next turn would not fit", async () => {
    await mountDetail({ context: { ...CONTEXT, measured: 110_000 }, messages: answered().messages });
    expect(meter()?.classList.contains("amber")).toBe(true);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.getCalls = 0;
    await mountDetail({ context: { ...CONTEXT, measured: 127_000 }, messages: answered().messages });
    expect(meter()?.classList.contains("red")).toBe(true);
  });

  it("M5.3: a lower rung asks once more inside the menu, and only the second click compacts", async () => {
    const messages = threeExchanges();
    await mountDetail({
      messages,
      compact: { kept_exchanges: 1, cutoff_id: messages[3].id, blocked: null },
    });
    const item = await openMenu();
    expect(item.disabled).toBe(false);
    expect(item.textContent?.trim()).toBe("Compact older messages");
    expect(document.querySelector(".meter .confirm")).toBeNull();
    item.click();
    await until(() => document.querySelector(".meter .confirm") !== null, "the confirmation");
    /* Nothing sent yet; the item now reads as the second step. */
    expect(state.compactCalls).toBe(0);
    expect(document.querySelector(".meter .confirm")?.textContent).toContain(
      "everything but the latest exchange will be summarized",
    );
    expect(document.querySelector(".meter .item")?.textContent?.trim()).toBe("Compact anyway");
    /* Closing the menu disarms it: the next opening starts over. */
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await until(() => document.querySelector(".meter .item") === null, "the menu to close");
    const again = await openMenu();
    expect(again.textContent?.trim()).toBe("Compact older messages");
    again.click();
    await until(() => document.querySelector(".meter .confirm") !== null, "the confirmation again");
    (document.querySelector(".meter .item") as HTMLButtonElement).click();
    await until(() => state.compactCalls === 1, "the compact request");
  });

  it("M5.3: the zero rung's wording, no_room's reason, and the red band's advice", async () => {
    const messages = threeExchanges();
    await mountDetail({
      messages,
      compact: { kept_exchanges: 0, cutoff_id: messages[5].id, blocked: null },
    });
    const item = await openMenu();
    item.click();
    await until(() => document.querySelector(".meter .confirm") !== null, "the confirmation");
    expect(document.querySelector(".meter .confirm")?.textContent).toContain(
      "the latest exchange included, will be summarized",
    );
    expect(state.compactCalls).toBe(0);

    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.getCalls = 0;
    await mountDetail({
      context: { ...CONTEXT, measured: 127_000 },
      messages,
      compact: { kept_exchanges: null, cutoff_id: null, blocked: "no_room" },
    });
    expect(meter()?.classList.contains("red")).toBe(true);
    expect(meter()?.getAttribute("title")).toContain("compact older messages first");
    const blocked = await openMenu();
    expect(blocked.disabled).toBe(true);
    expect(menuReason()).toBe(COMPACT_BLOCKED.noRoom);
    /* The normal rung never asks twice. */
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.getCalls = 0;
    await mountDetail({ messages });
    (await openMenu()).click();
    await until(() => state.compactCalls === 1, "the compact request");
    expect(document.querySelector(".meter .confirm")).toBeNull();
  });

  it("Compact is always offered from the menu and disabled with the reason", async () => {
    /* Two exchanges: too short. */
    await mountDetail({ messages: threeExchanges().slice(0, 4) });
    let item = await openMenu();
    expect(item.disabled).toBe(true);
    expect(menuReason()).toBe(COMPACT_BLOCKED.tooShort);
    /* The menu also carries the exact figures for touch. */
    expect(document.querySelector(".meter .detail")?.textContent).toContain("12,000 tokens reported by the model");
    /* Escape closes it. */
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await until(() => document.querySelector(".meter .item") === null, "the menu to close");

    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.getCalls = 0;
    /* Three exchanges: offered. */
    await mountDetail({ messages: threeExchanges() });
    item = await openMenu();
    expect(item.disabled).toBe(false);
    expect(menuReason()).toBeNull();

    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.getCalls = 0;
    /* Already compacted up to the very cutoff the rule would pick. */
    await mountDetail({ messages: threeExchanges(), summary: SUMMARY });
    item = await openMenu();
    expect(item.disabled).toBe(true);
    expect(menuReason()).toBe(COMPACT_BLOCKED.unchanged);

    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.getCalls = 0;
    state.availabilityCalls = 0;
    /* Unavailable. */
    state.availabilityResults = [NOT_LISTED];
    await mountDetail({ messages: threeExchanges() });
    await until(() => banner() !== null, "the banner");
    item = await openMenu();
    expect(item.disabled).toBe(true);
    expect(menuReason()).toBe(COMPACT_BLOCKED.unavailable);
  });

  it("Compact is disabled while a response is generating", async () => {
    const held = gate();
    state.details = [
      detail({
        context: CONTEXT,
        generating: true,
        generating_since: "2026-08-29T00:00:00Z",
        messages: threeExchanges(),
      }),
    ];
    state.script = [{ type: "content", text: "partial" }, held, doneEvent()];
    mountView();
    await until(() => document.querySelector(".generating") !== null, "the indicator");
    await until(() => meter() !== null, "the meter");
    const item = await openMenu();
    expect(item.disabled).toBe(true);
    expect(menuReason()).toBe(COMPACT_BLOCKED.generating);
    held.release();
    await until(() => document.querySelector(".generating") === null, "done");
  });
});

describe("compaction", () => {
  function compactedDetail(): ConversationDetail {
    return detail({
      context: { ...CONTEXT, measured: null, source: "estimate" },
      messages: threeExchanges(),
      summary: SUMMARY,
    });
  }

  async function startCompaction(): Promise<void> {
    await mountDetail({ messages: threeExchanges() });
    const item = await openMenu();
    item.click();
    await until(() => state.compactCalls === 1, "the compact request");
  }

  it("runs as a generation: Compacting… on the indicator and the composer, Cancel offered, sends blocked", async () => {
    const held = gate();
    state.details = [detail({ context: CONTEXT, messages: threeExchanges() }), compactedDetail()];
    state.script = [held, { type: "compacted", upto_message_id: "a1", created_at: SUMMARY.created_at }];
    mountView();
    await until(() => meter() !== null, "the meter");
    (await openMenu()).click();
    await until(() => state.compactCalls === 1, "the compact request");
    await until(() => document.querySelector(".generating") !== null, "the indicator");
    expect(document.querySelector(".generating")?.textContent).toContain("Compacting…");
    expect(document.querySelector(".generating")?.getAttribute("aria-label")).toBe(
      "Compacting older messages",
    );
    expect(document.querySelector("textarea")?.placeholder).toBe("Compacting…");
    expect(document.querySelector("button.send.cancel")).not.toBeNull();
    /* No live bubble: a compaction streams no reasoning or content. */
    expect(document.querySelector(".stream-blocks")).toBeNull();
    expect(document.querySelector(".user-msg:not([data-message-id])")).toBeNull();
    /* The menu item says why it is disabled now. */
    expect((await openMenu()).disabled).toBe(true);
    expect(menuReason()).toBe(COMPACT_BLOCKED.compacting);

    held.release();
    await until(() => seam() !== null, "the seam after the refetch");
    expect(state.getCalls).toBe(2);
    expect(document.querySelector(".generating")).toBeNull();
    /* Right after the cutoff message, before the next one. */
    expect(seam()?.previousElementSibling?.getAttribute("data-message-id")).toBe("a1");
    expect(seam()?.nextElementSibling?.getAttribute("data-message-id")).toBe("u2");
    expect(seam()?.textContent?.replace(/\s+/g, " ").trim()).toBe("✂ compacted here ▸ view summary");
    /* The meter went back to an estimate: the measured count is stale. */
    expect(meterNums()).toBe("400 / 127k tokens");
    /* Nothing was rolled back into the composer. */
    expect(document.querySelector("textarea")?.value).toBe("");
    expect(document.querySelector(".notice")).toBeNull();
  });

  it("view summary opens the dialog with the exact text; Close dismisses it", async () => {
    await mountDetail({ messages: threeExchanges(), summary: SUMMARY });
    expect(document.querySelector("dialog.summary")).toBeNull();
    (seam()?.querySelector(".view-summary") as HTMLButtonElement).click();
    await until(() => document.querySelector("dialog.summary") !== null, "the dialog");
    expect(document.querySelector("dialog.summary .text")?.textContent).toBe(SUMMARY.text);
    expect(document.querySelector("dialog.summary")?.hasAttribute("open")).toBe(true);
    (document.querySelector('dialog.summary button[aria-label="Close"]') as HTMLButtonElement).click();
    await until(() => document.querySelector("dialog.summary") === null, "the dialog to unmount");
  });

  it("control: no seam when no message carries the cutoff id, and none without a summary", async () => {
    await mountDetail({ messages: threeExchanges(), summary: { ...SUMMARY, upto_message_id: "gone" } });
    expect(seam()).toBeNull();
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.getCalls = 0;
    await mountDetail({ messages: threeExchanges() });
    expect(seam()).toBeNull();
  });

  it("a 422 nothing_to_compact is a quiet notice and a resync, not an error", async () => {
    state.compactFailure = new ApiError(
      422,
      { error: "nothing_to_compact" },
      { detail: { error: "nothing_to_compact" } },
    );
    await startCompaction();
    await until(() => document.querySelector(".notice.compact") !== null, "the quiet notice");
    expect(document.querySelector(".notice.compact")?.textContent).toContain("Nothing to compact");
    expect(document.querySelector(".notice[role='alert']")).toBeNull();
    expect(state.getCalls).toBe(2);
    expect(document.querySelector(".generating")).toBeNull();
  });

  it("a 422 context_overflow on the compaction itself is a plain notice, with no Compact action", async () => {
    /* An admin lowered context_length under a grown conversation: the
     * summarization payload — everything but the last two exchanges — does
     * not fit either. Offering Compact as the remedy for a compaction would
     * be a loop, so this one states the numbers and stops. */
    const detailBody = {
      error: "context_overflow",
      estimate: 98000,
      room: 28672,
      context_length: 32768,
      reserved: 4096,
    };
    state.compactFailure = new ApiError(422, detailBody, { detail: detailBody });
    await startCompaction();
    await until(() => document.querySelector(".notice[role='alert']") !== null, "the notice");
    const text = document.querySelector(".notice[role='alert']")?.textContent ?? "";
    expect(text).toContain("Compaction failed");
    expect(text).toContain("98k");
    expect(text).toContain("28.7k");
    expect(text).not.toContain("Nothing to compact");
    /* The plain notice, not the overflow one: dismiss only, no Compact. */
    expect(document.querySelector(".notice.overflow")).toBeNull();
    expect(document.querySelector(".notice[role='alert'] button.act")).toBeNull();
    expect(seam()).toBeNull();
    expect(document.querySelector(".generating")).toBeNull();
  });

  it("a 409 model_unavailable flips the banner and reports a compaction failure", async () => {
    state.compactFailure = new ApiError(
      409,
      { error: "model_unavailable", reason: "model_not_listed" },
      { detail: { error: "model_unavailable", reason: "model_not_listed" } },
    );
    await startCompaction();
    await until(() => banner() !== null, "the banner");
    expect(bannerText()).toContain("not listed");
    expect(document.querySelector(".notice[role='alert']")?.textContent).toContain(
      "Compaction failed — the model is unavailable.",
    );
    expect(document.querySelector(".generating")).toBeNull();
  });

  it("an error terminal reports a compaction failure; nothing is written and the draft is untouched", async () => {
    state.script = [
      {
        type: "error",
        error: "upstream_rejected",
        status: 500,
        code: null,
        detail: "upstream rejected (500)",
      },
    ];
    await startCompaction();
    await until(() => document.querySelector(".notice[role='alert']") !== null, "the notice");
    expect(document.querySelector(".notice[role='alert']")?.textContent).toContain(
      "Compaction failed — upstream rejected (500).",
    );
    expect(document.body.textContent).not.toContain("Send failed");
    expect(seam()).toBeNull();
    expect(document.querySelector("textarea")?.value).toBe("");
    expect(document.querySelector(".generating")).toBeNull();
  });

  it("cancelled mid-compaction: the compaction-specific notice, nothing changed", async () => {
    const held = gate();
    state.script = [held, { type: "cancelled" }];
    await startCompaction();
    await until(() => document.querySelector("button.send.cancel") !== null, "the Cancel button");
    (document.querySelector("button.send.cancel") as HTMLButtonElement).click();
    await until(
      () => document.querySelector("button.send.cancel")?.textContent?.trim() === "Cancelling…",
      "the cancelling state",
    );
    held.release();
    await until(() => document.querySelector(".notice.quiet") !== null, "the cancel notice");
    expect(document.querySelector(".notice.quiet")?.textContent).toContain(
      "Compaction cancelled — nothing was changed.",
    );
    expect(document.body.textContent).not.toContain("back in the composer");
    expect(seam()).toBeNull();
    expect(document.querySelector(".generating")).toBeNull();
  });

  it("409 already_generating: attaches to the generation another device started", async () => {
    state.compactFailure = new ApiError(
      409,
      { error: "already_generating" },
      { detail: { error: "already_generating" } },
    );
    const held = gate();
    state.details = [
      detail({ context: CONTEXT, messages: threeExchanges() }),
      detail({
        context: CONTEXT,
        messages: threeExchanges(),
        generating: true,
        generating_kind: "compaction",
        generating_since: "2026-08-29T00:00:00Z",
      }),
      compactedDetail(),
    ];
    state.script = [held, { type: "compacted", upto_message_id: "a1", created_at: SUMMARY.created_at }];
    mountView();
    await until(() => meter() !== null, "the meter");
    (await openMenu()).click();
    await until(() => state.compactCalls === 1, "the compact request");
    await until(() => document.querySelector(".generating") !== null, "the indicator");
    await until(() => state.getCalls === 2, "the resync that names the running kind");
    await until(
      () => document.querySelector(".generating")?.textContent?.includes("Compacting…") === true,
      "the indicator to read Compacting…",
    );
    held.release();
    await until(() => seam() !== null, "the seam");
    expect(document.querySelector(".notice")).toBeNull();
  });
});

describe("context overflow", () => {
  const OVERFLOW = {
    error: "context_overflow" as const,
    estimate: 130_000,
    room: 126_976,
    context_length: 131_072,
    reserved: 4_096,
  };

  it("M8.10: a 422 images_over_budget on a send is the overflow notice with Compact", async () => {
    const messages = threeExchanges();
    state.details = [detail({ context: CONTEXT, messages, composer_prefs: { streaming: false } })];
    const over = { error: "images_over_budget" as const, image_bytes: 500 * 1024 ** 2, max_image_bytes: 452 * 1024 ** 2 };
    const rejected = Promise.reject(new ApiError(422, over, { detail: over }));
    rejected.catch(() => {});
    state.sendPromise = rejected;
    mountView();
    await until(() => filePicker() !== null, "the composer");
    typeText("one more question");
    await settle();
    (document.querySelector("button.send") as HTMLButtonElement).click();
    await until(() => document.querySelector(".notice.overflow") !== null, "the overflow notice");
    const text = document.querySelector(".notice.overflow")?.textContent ?? "";
    expect(text).toContain("500 MB of images");
    expect(text).toContain("at most 452 MB");
    expect(document.querySelector(".notice.overflow button.act")?.textContent?.trim()).toBe("Compact");
    /* Refused before anything persisted: the draft stays in the composer. */
    expect((document.querySelector("textarea") as HTMLTextAreaElement).value).toBe("one more question");
  });

  it("M8.10: a conversation already over the send budget shows the notice on arrival", async () => {
    const messages = threeExchanges();
    state.details = [
      detail({
        context: { ...CONTEXT, image_bytes: 600 * 1024 ** 2, max_image_bytes: 452 * 1024 ** 2 },
        messages,
        composer_prefs: { streaming: false },
      }),
    ];
    mountView();
    await until(() => document.querySelector(".notice.overflow") !== null, "the standing notice");
    const text = document.querySelector(".notice.overflow")?.textContent ?? "";
    expect(text).toContain("600 MB of images");
    expect(text).toContain("Compact, or start a new chat.");
    expect(document.querySelector(".notice.overflow button.act")).not.toBeNull();
    expect(document.querySelector(".notice.overflow button.dismiss")).toBeNull();
  });

  it("M8.10: the standing over-budget notice hides while a reply is generating, and returns after", async () => {
    const held = gate();
    state.details = [
      detail({
        context: { ...CONTEXT, image_bytes: 600 * 1024 ** 2, max_image_bytes: 452 * 1024 ** 2 },
        generating: true,
        generating_since: "2026-08-29T00:00:00Z",
        messages: threeExchanges(),
      }),
    ];
    state.script = [{ type: "content", text: "partial" }, held, doneEvent()];
    mountView();
    await until(() => document.querySelector(".generating") !== null, "the indicator");
    await settle();
    expect(document.querySelector(".notice.overflow")).toBeNull();
    held.release();
    await until(() => document.querySelector(".generating") === null, "done");
    await until(() => document.querySelector(".notice.overflow") !== null, "the standing notice back");
  });

  it("M5.3: the notice's Compact asks the lower rung's question too, as a native confirm", async () => {
    const messages = threeExchanges();
    state.details = [
      detail({
        context: CONTEXT,
        messages,
        composer_prefs: { streaming: false },
        compact: { kept_exchanges: 0, cutoff_id: messages[5].id, blocked: null },
      }),
    ];
    const rejected = Promise.reject(new ApiError(422, OVERFLOW, { detail: OVERFLOW }));
    rejected.catch(() => {});
    state.sendPromise = rejected;
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    try {
      mountView();
      await until(() => filePicker() !== null, "the composer");
      typeText("one more question");
      await settle();
      (document.querySelector("button.send") as HTMLButtonElement).click();
      await until(() => document.querySelector(".notice.overflow") !== null, "the overflow notice");
      const act = document.querySelector<HTMLButtonElement>(".notice.overflow button.act")!;
      act.click();
      await settle();
      /* Declined: asked once, nothing sent. */
      expect(confirmSpy).toHaveBeenCalledTimes(1);
      expect(String(confirmSpy.mock.calls[0][0])).toMatch(/the latest exchange included, will be summarized/);
      expect(String(confirmSpy.mock.calls[0][0])).toMatch(/Compact anyway\?$/);
      expect(state.compactCalls).toBe(0);
      /* Accepted: the request goes out. */
      confirmSpy.mockReturnValue(true);
      act.click();
      await until(() => state.compactCalls === 1, "the compact request");
      expect(confirmSpy).toHaveBeenCalledTimes(2);
    } finally {
      confirmSpy.mockRestore();
    }
  });

  it("the fit-check 422 renders as a notice with a Compact action, never a raw error", async () => {
    state.details = [
      detail({
        context: CONTEXT,
        messages: threeExchanges(),
        composer_prefs: { streaming: false },
      }),
    ];
    const rejected = Promise.reject(new ApiError(422, OVERFLOW, { detail: OVERFLOW }));
    rejected.catch(() => {});
    state.sendPromise = rejected;
    mountView();
    await until(() => filePicker() !== null, "the composer");
    typeText("one more question");
    await settle();
    (document.querySelector("button.send") as HTMLButtonElement).click();
    await until(() => document.querySelector(".notice.overflow") !== null, "the overflow notice");
    const notice = document.querySelector(".notice.overflow")!;
    expect(notice.querySelector("span")?.textContent).toBe(
      "This conversation is about 130k tokens with this message, but the model has room for 127k.",
    );
    expect(document.body.textContent).not.toContain("Send failed");
    expect(document.body.textContent).not.toContain("HTTP 422");
    /* The draft came back; availability was not touched. */
    expect(document.querySelector("textarea")?.value).toBe("one more question");
    expect(banner()).toBeNull();
    expect(state.availabilityCalls).toBe(1);
    /* The action is the meter's Compact, with the same gating. */
    const act = notice.querySelector<HTMLButtonElement>("button.act")!;
    expect(act.textContent?.trim()).toBe("Compact");
    expect(act.disabled).toBe(false);
    state.details.push(
      detail({
        context: { ...CONTEXT, measured: null, source: "estimate" },
        messages: threeExchanges(),
        summary: SUMMARY,
        draft: "one more question",
      }),
    );
    state.script = [{ type: "compacted", upto_message_id: "a1", created_at: SUMMARY.created_at }];
    act.click();
    await until(() => state.compactCalls === 1, "the compact request");
    await until(() => seam() !== null, "the seam");
    expect(document.querySelector(".notice.overflow")).toBeNull();
    /* The draft is still there for the retry. */
    expect(document.querySelector("textarea")?.value).toBe("one more question");
  });

  it("with too few exchanges the Compact action is disabled with the meter's reason", async () => {
    state.details = [
      detail({
        context: CONTEXT,
        messages: answered().messages,
        composer_prefs: { streaming: false },
      }),
    ];
    const rejected = Promise.reject(new ApiError(422, OVERFLOW, { detail: OVERFLOW }));
    rejected.catch(() => {});
    state.sendPromise = rejected;
    mountView();
    await until(() => filePicker() !== null, "the composer");
    typeText("hi");
    await settle();
    (document.querySelector("button.send") as HTMLButtonElement).click();
    await until(() => document.querySelector(".notice.overflow") !== null, "the overflow notice");
    const act = document.querySelector<HTMLButtonElement>(".notice.overflow button.act")!;
    expect(act.disabled).toBe(true);
    expect(act.getAttribute("title")).toBe(COMPACT_BLOCKED.tooShort);
    (document.querySelector(".notice.overflow .dismiss") as HTMLButtonElement).click();
    await until(() => document.querySelector(".notice.overflow") === null, "dismissed");
  });
});
