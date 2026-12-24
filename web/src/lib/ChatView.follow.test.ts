/* ChatView following replies it did not start, and reporting itself seen,
 * against a scripted ./api module and the activity feed's store.
 *
 * Pinned here: a reply the feed says started in this open, idle chat is
 * followed live (the detail read, its stream attached with the chat's own
 * Streaming preference), and the indicator says who holds the chat; a
 * start in another chat does nothing; one while the page is loading is
 * followed once it has loaded; one while this page's own send runs is its
 * own (the user's) or the next one (an automatic one, followed after); a
 * snapshot saying the chat is busy (the feed was away) is followed; a reply
 * that ended before the detail was read shows what it left; Stop names the
 * generation followed, and a `stale` answer waits for its terminal; a
 * followed automatic reply's error never writes the draft. Seen: the open,
 * visible chat reports it on open, after each landing, when
 * messages arrive (the waiting line read again) and on a return to the
 * tab, once what it missed is on screen — never while hidden. */
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import { mount, unmount } from "svelte";
import {
  ApiError,
  saveDraft,
  type Availability,
  type ConversationDetail,
  type FeedEvent,
  type Message,
  type StreamEvent,
} from "./api";

interface Gate {
  promise: Promise<void>;
  release: () => void;
}

const state = vi.hoisted(() => ({
  details: [] as ConversationDetail[],
  getCalls: 0,
  looks: 0,
  lookFailure: null as Error | null,
  /* How many details further the server already is. */
  ahead: 0,
  getGates: [] as Array<Promise<void> | null>,
  script: [] as Array<StreamEvent | { promise: Promise<void>; release: () => void }>,
  sendScript: [] as Array<StreamEvent | { promise: Promise<void>; release: () => void }>,
  sendCalls: [] as string[],
  sendIds: [] as Array<string | undefined>,
  reattaches: 0,
  cancels: [] as Array<string | null>,
  cancelSends: [] as Array<string | null>,
  cancelFailure: null as Error | null,
  seen: [] as string[],
  availability: { available: true, reason: null } as Availability,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  const run = (items: typeof state.script): AsyncGenerator<StreamEvent, void, void> =>
    (async function* () {
      for (const item of items) {
        if ("release" in item) await item.promise;
        else yield item;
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
          const answer = structuredClone(state.details[index]);
          const held = state.getGates.shift() ?? null;
          if (held !== null) await held;
          return answer;
        },
        meta: async () => ({ id: "c1" }),
        draft: async () => {
          state.looks += 1;
          if (state.lookFailure !== null) throw state.lookFailure;
          const now = state.details[Math.min(Math.max(state.getCalls - 1 + state.ahead, 0), state.details.length - 1)];
          return { draft: now.draft, latest: now.messages.at(-1)?.id ?? null };
        },
        availability: async (): Promise<Availability> => structuredClone(state.availability),
        cancel: async (_id: string, generationId: string | null = null, sendId: string | null = null) => {
          state.cancels.push(generationId);
          state.cancelSends.push(sendId);
          if (state.cancelFailure !== null) throw state.cancelFailure;
          return { cancelled: true };
        },
        seen: async (id: string) => {
          state.seen.push(id);
        },
      },
    },
    reattachStream: () => {
      state.reattaches += 1;
      return run(state.script);
    },
    sendMessage: ((_id: string, content: string, opts: { send_id?: string }) => {
      state.sendCalls.push(content);
      state.sendIds.push(opts.send_id);
      return run(state.sendScript);
    }) as unknown as typeof actual.sendMessage,
    saveDraft: vi.fn(async () => undefined),
  };
});

vi.mock("./toggles", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./toggles")>();
  return {
    ...actual,
    loadToggles: () => ({ ...actual.DEFAULT_TOGGLES }),
    loadStoredToggles: async () => ({ ...actual.DEFAULT_TOGGLES }),
    saveToggles: () => {},
    readScopedItem: async () => null,
    writeScopedItem: async () => {},
  };
});

import ChatView from "./ChatView.svelte";
import { activity, clearActivity, deliverFeedEvent, setViewing, viewing } from "./projectFeed.svelte";

function gate(): Gate {
  let release: () => void = () => {};
  const promise = new Promise<void>((resolve) => (release = resolve));
  return { promise, release };
}

function message(overrides: Partial<Message> & Pick<Message, "id" | "role">): Message {
  return {
    content: "",
    reasoning: null,
    reasoning_enabled: false,
    reasoning_level: null,
    streamed: true,
    long_response: false,
    attachments: [],
    prompt_tokens: null,
    created_at: "2026-09-30T00:00:00Z",
    ...overrides,
  };
}

const PLANNER = { id: "c2", number: 2, title: "Planner" };

function detail(overrides: Partial<ConversationDetail> = {}): ConversationDetail {
  return {
    id: "c1",
    endpoint_id: "e1",
    model: "test-model",
    title: "Researcher",
    system_prompt_name: null,
    project_id: "p1",
    project_number: 1,
    created_at: "2026-09-30T00:00:00Z",
    updated_at: "2026-09-30T00:00:00Z",
    messages: [message({ id: "u1", role: "user", content: "hello", turn_id: "u1" }), message({ id: "a1", role: "assistant", content: "hi", turn_id: "u1" })],
    draft: null,
    composer_prefs: { streaming: true },
    generating: false,
    vision: false,
    system_prompt: null,
    reasoning: null,
    reasoning_level: null,
    reasoning_level_stale: false,
    context: null,
    summary: null,
    compact: { kept_exchanges: null, cutoff_id: null, blocked: "too_short" },
    tools: null,
    tools_changed: null,
    ...overrides,
  };
}

/* The chat while an automatic reply answers Planner's question. */
function answering(overrides: Partial<ConversationDetail> = {}): ConversationDetail {
  return detail({
    generating: true,
    generating_kind: "automatic",
    generating_since: "2026-09-30T01:00:00Z",
    generating_for: { ...PLANNER, kind: "answering" },
    generation_id: "g1",
    messages: [...detail().messages, message({ id: "u2", role: "user", content: "", turn_id: "u2" })],
    ...overrides,
  });
}

/* What that reply left. */
function answered(): ConversationDetail {
  return detail({
    messages: [
      ...detail().messages,
      message({ id: "u2", role: "user", content: "", turn_id: "u2" }),
      message({ id: "a2", role: "assistant", content: "The plumber is Tuesday.", turn_id: "u2" }),
    ],
  });
}

function done(content = "The plumber is Tuesday."): StreamEvent {
  return { type: "done", content, reasoning: null, finish_reason: "stop", prompt_tokens: null, turn_id: "u2", steps: 0 };
}

function startedHere(overrides: Record<string, unknown> = {}): FeedEvent {
  return {
    type: "turn_started",
    project: "p1",
    chat: "c1",
    origin: "auto",
    for: { ...PLANNER, kind: "answering" },
    generation_id: "g1",
    ...overrides,
  } as FeedEvent;
}

async function until(cond: () => boolean, what: string, timeoutMs = 2000): Promise<void> {
  for (let i = 0; i < timeoutMs / 5; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

function text(node: Element | null | undefined): string {
  return node?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

function stopButton(): HTMLButtonElement | null {
  return document.querySelector<HTMLButtonElement>("button.send.cancel");
}

function textarea(): HTMLTextAreaElement {
  return document.querySelector<HTMLTextAreaElement>(".composer textarea")!;
}

function sendButton(): HTMLButtonElement {
  return document.querySelector<HTMLButtonElement>("button.send")!;
}

function type(value: string): void {
  textarea().value = value;
  textarea().dispatchEvent(new Event("input", { bubbles: true }));
}

function setVisibility(value: "visible" | "hidden"): void {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => value });
  document.dispatchEvent(new Event("visibilitychange"));
}

let component: Record<string, unknown> | null = null;
let updates = 0;

function mountView(props: Record<string, unknown> = {}): void {
  component = mount(ChatView, {
    target: document.body,
    props: { id: "c1", onupdated: () => (updates += 1), chats: null, ...props },
  });
}

async function loaded(): Promise<void> {
  await until(() => textarea() !== null && state.getCalls >= 1, "the chat to load");
  await new Promise((resolve) => setTimeout(resolve, 10));
}

const realConfirm = globalThis.confirm;

beforeEach(() => {
  document.body.innerHTML = "";
  state.details = [];
  state.getCalls = 0;
  state.getGates = [];
  state.script = [];
  state.sendScript = [];
  state.sendCalls = [];
  state.sendIds = [];
  state.reattaches = 0;
  state.cancels = [];
  state.cancelSends = [];
  state.cancelFailure = null;
  state.seen = [];
  state.looks = 0;
  state.lookFailure = null;
  state.ahead = 0;
  state.availability = { available: true, reason: null };
  updates = 0;
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "visible" });
  viewing.visible = true;
  clearActivity();
  globalThis.confirm = () => true;
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  globalThis.confirm = realConfirm;
  clearActivity();
  setViewing(null);
});

describe("following a reply this page did not start", () => {
  it("follows a start the feed reports here, live, and says whose question it answers", async () => {
    const held = gate();
    state.details = [detail(), answering(), answered()];
    state.script = [{ type: "content", text: "The plumber " }, held, done()];
    mountView();
    await loaded();
    expect(viewing.chat).toBe("c1");
    deliverFeedEvent(startedHere());
    await until(() => state.reattaches === 1, "the attach");
    await until(() => document.querySelector(".generating") !== null, "the indicator");
    const indicator = document.querySelector(".generating")!;
    expect(indicator.getAttribute("aria-label")).toBe("Answering Planner's question");
    expect(text(indicator.querySelector(".holder"))).toBe("Answering Planner's question…");
    await until(() => text(document.querySelector(".column.messages")).includes("The plumber"), "the text as it streams");
    expect(stopButton()).not.toBeNull();
    held.release();
    await until(() => stopButton() === null, "the reply to land");
    await until(() => text(document.body).includes("The plumber is Tuesday."), "the stored reply");
    expect(document.querySelector(".generating")).toBeNull();
    /* Seen on open, and again after the landing. */
    expect(state.seen).toEqual(["c1", "c1"]);
    expect(updates).toBeGreaterThan(0);
  });

  it("a detail that doesn't say whose the reply is: the feed's word names the holder, and Stop its generation", async () => {
    const held = gate();
    state.details = [
      detail(),
      answering({ generating_kind: "send", generating_for: undefined, generation_id: undefined }),
      answered(),
    ];
    state.script = [{ type: "content", text: "The plumber " }, held, done()];
    mountView();
    await loaded();
    deliverFeedEvent(startedHere({ for: PLANNER, work: "continuing", generation_id: "g7" }));
    await until(() => document.querySelector(".generating .holder") !== null, "the holder line");
    expect(text(document.querySelector(".generating .holder"))).toBe("Reading Planner's answer…");
    stopButton()!.click();
    await until(() => state.cancels.length === 1, "the cancel request");
    expect(state.cancels).toEqual(["g7"]);
    held.release();
    await until(() => stopButton() === null, "the reply to land");
  });

  it("a start in another chat does nothing here", async () => {
    state.details = [detail()];
    mountView();
    await loaded();
    deliverFeedEvent(startedHere({ chat: "c9" }));
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(state.getCalls).toBe(1);
    expect(state.reattaches).toBe(0);
  });

  it("a start while the page loads is followed once it has loaded", async () => {
    const first = gate();
    state.getGates = [first.promise];
    state.details = [detail(), answering(), answered()];
    state.script = [done()];
    mountView();
    await until(() => state.getCalls === 1, "the first read");
    deliverFeedEvent(startedHere());
    first.release();
    await until(() => state.reattaches === 1, "the attach after loading");
    await until(() => text(document.body).includes("The plumber is Tuesday."), "the stored reply");
  });

  it("while this page's own send runs, the user's start is its own; an automatic one is followed after", async () => {
    const own = gate();
    state.details = [detail(), answered(), answering({ generation_id: "g2" }), answered()];
    state.sendScript = [own, done("Sure.")];
    state.script = [done()];
    mountView();
    await loaded();
    type("Ask Planner");
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => state.sendCalls.length === 1, "the send");
    deliverFeedEvent(startedHere({ origin: "user", for: null, generation_id: "g-own", send_id: state.sendIds[0] }));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(state.getCalls).toBe(1);
    deliverFeedEvent(startedHere({ generation_id: "g2" }));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(state.reattaches).toBe(0);
    own.release();
    await until(() => state.reattaches === 1, "the automatic reply followed after");
    await until(() => stopButton() === null, "both to end");
  });

  it("an automatic start reported while this page's own send runs is never taken for it: Stop names nothing, and it is followed after", async () => {
    const own = gate();
    state.details = [detail(), answered(), answering({ generation_id: "g2" }), answered()];
    state.sendScript = [{ type: "content", text: "partial " }, own, done("Sure.")];
    state.script = [done()];
    mountView();
    await loaded();
    type("Ask Planner");
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => stopButton() !== null, "the Stop button");
    deliverFeedEvent(startedHere({ generation_id: "g2" }));
    await until(() => text(document.querySelector(".column.messages")).includes("partial"), "the text");
    stopButton()!.click();
    await until(() => state.cancels.length === 1, "the cancel request");
    expect(state.cancels).toEqual([null]);
    own.release();
    await until(() => state.reattaches === 1, "the automatic reply followed after");
    await until(() => stopButton() === null, "both to end");
  });

  it("a snapshot saying the chat is busy (the feed was away) is followed", async () => {
    state.details = [detail(), answering(), answered()];
    state.script = [done()];
    mountView();
    await loaded();
    deliverFeedEvent({
      type: "snapshot",
      projects: {},
      chats: { c1: { project: "p1", busy: "auto", for: { ...PLANNER, kind: "answering" }, unread: false, waiting_requests: 0, waiting_answers: 0 } },
    });
    expect(activity.chats.c1?.busy).toBe("auto");
    await until(() => state.reattaches === 1, "the attach");
  });

  it("a reply that ended before the detail was read: what it left shows, nothing is attached", async () => {
    state.details = [detail(), answered()];
    mountView();
    await loaded();
    const before = updates;
    deliverFeedEvent(startedHere());
    await until(() => text(document.body).includes("The plumber is Tuesday."), "the stored reply");
    expect(state.reattaches).toBe(0);
    expect(updates).toBe(before + 1);
    expect(state.seen).toEqual(["c1", "c1"]);
  });

  it("Stop names the generation it follows; a stale answer waits for that one's terminal", async () => {
    const held = gate();
    state.details = [detail(), answering(), answered()];
    state.script = [{ type: "content", text: "partial " }, held, done()];
    state.cancelFailure = new ApiError(409, { error: "stale" });
    mountView();
    await loaded();
    deliverFeedEvent(startedHere());
    await until(() => stopButton() !== null, "the Stop button");
    await until(() => text(document.querySelector(".column.messages")).includes("partial"), "the text");
    stopButton()!.click();
    await until(() => state.cancels.length === 1, "the cancel request");
    expect(state.cancels).toEqual(["g1"]);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(stopButton()?.textContent?.trim()).toBe("Stopping…");
    held.release();
    await until(() => stopButton() === null, "the terminal");
  });

  it("control: this page's own send names no generation on Stop", async () => {
    const held = gate();
    state.details = [detail(), detail()];
    state.sendScript = [{ type: "content", text: "partial " }, held, { type: "cancelled", draft: "Ask Planner" }];
    mountView();
    await loaded();
    type("Ask Planner");
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => stopButton() !== null, "the Stop button");
    await until(() => text(document.querySelector(".column.messages")).includes("partial"), "the text");
    stopButton()!.click();
    await until(() => state.cancels.length === 1, "the cancel request");
    expect(state.cancels).toEqual([null]);
    expect(state.cancelSends).toEqual([state.sendIds[0]]);
    held.release();
    await until(() => stopButton() === null, "the terminal");
  });

  it("another device's send starting while this page's is pending is never taken for it: Stop names this page's send", async () => {
    const held = gate();
    state.details = [detail(), detail(), answered()];
    state.sendScript = [held, { type: "cancelled", draft: "Ask Planner" }];
    state.script = [done()];
    mountView();
    await loaded();
    type("Ask Planner");
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => stopButton() !== null, "the Stop button");
    deliverFeedEvent(startedHere({ origin: "user", for: null, generation_id: "g-other", send_id: "other" }));
    await new Promise((resolve) => setTimeout(resolve, 20));
    stopButton()!.click();
    await until(() => state.cancels.length === 1, "the cancel request");
    expect(state.cancels).toEqual([null]);
    expect(state.cancelSends).toEqual([state.sendIds[0]]);
    expect(state.cancelSends).not.toContain("other");
    held.release();
    await until(() => stopButton() === null, "the terminal");
  });

  it("a Stop that could name neither a generation nor a send, refused as stale, says another device is sending", async () => {
    const held = gate();
    state.details = [detail(), answering({ generating_kind: "send", generating_for: undefined, generation_id: undefined }), answered()];
    state.script = [{ type: "content", text: "partial " }, held, done()];
    state.cancelFailure = new ApiError(409, { error: "stale" });
    mountView();
    await loaded();
    deliverFeedEvent({
      type: "snapshot",
      projects: {},
      chats: { c1: { project: "p1", busy: "user", for: null, unread: false, waiting_requests: 0, waiting_answers: 0 } },
    });
    await until(() => stopButton() !== null, "the Stop button");
    await until(() => text(document.querySelector(".column.messages")).includes("partial"), "the text");
    stopButton()!.click();
    await until(() => state.cancels.length === 1, "the cancel request");
    expect([state.cancels, state.cancelSends]).toEqual([[null], [null]]);
    await until(
      () =>
        text(document.body).includes(
          "Another of your devices is also sending here. Stop it from that device, or try again in a moment.",
        ),
      "the notice",
    );
    expect(stopButton()?.textContent?.trim()).toBe("Stop");
    held.release();
    await until(() => stopButton() === null, "the terminal");
  });

  it("a Stop that named nothing, refused as stale naming the automatic reply that holds the chat, waits for the terminal and says nothing of another device", async () => {
    const held = gate();
    state.details = [detail(), answering({ generating_kind: "send", generating_for: undefined, generation_id: undefined }), answered()];
    state.script = [{ type: "content", text: "partial " }, held, done()];
    state.cancelFailure = new ApiError(409, { error: "stale", generation_id: "g9", for: { ...PLANNER, kind: "answering" } });
    mountView();
    await loaded();
    deliverFeedEvent({
      type: "snapshot",
      projects: {},
      chats: { c1: { project: "p1", busy: "user", for: null, unread: false, waiting_requests: 0, waiting_answers: 0 } },
    });
    await until(() => stopButton() !== null, "the Stop button");
    await until(() => text(document.querySelector(".column.messages")).includes("partial"), "the text");
    stopButton()!.click();
    await until(() => state.cancels.length === 1, "the cancel request");
    expect([state.cancels, state.cancelSends]).toEqual([[null], [null]]);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(text(document.body)).not.toContain("Another of your devices");
    expect(stopButton()?.textContent?.trim()).toBe("Stopping…");
    held.release();
    await until(() => stopButton() === null, "the terminal");
  });

  it("this page's own send, once the feed reported its start: Stop names it, so it never reaches an automatic reply begun since", async () => {
    const held = gate();
    state.details = [detail(), detail()];
    state.sendScript = [{ type: "content", text: "partial " }, held, { type: "cancelled", draft: "Ask Planner" }];
    mountView();
    await loaded();
    type("Ask Planner");
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => stopButton() !== null, "the Stop button");
    expect(state.sendIds[0]).toMatch(/^[0-9a-f-]{32,36}$/);
    deliverFeedEvent(startedHere({ origin: "user", for: null, generation_id: "g-own", send_id: state.sendIds[0] }));
    await until(() => text(document.querySelector(".column.messages")).includes("partial"), "the text");
    stopButton()!.click();
    await until(() => state.cancels.length === 1, "the cancel request");
    expect(state.cancels).toEqual(["g-own"]);
    held.release();
    await until(() => stopButton() === null, "the terminal");
  });

  it("a followed automatic reply's error never writes the draft", async () => {
    state.details = [detail(), answering(), detail()];
    state.script = [{ type: "error", error: "upstream_error", status: 500, detail: "boom" } as StreamEvent];
    mountView();
    await loaded();
    deliverFeedEvent(startedHere());
    await until(() => state.reattaches === 1, "the attach");
    await until(() => stopButton() === null, "the error");
    expect(textarea().value).toBe("");
  });
});

describe("the draft while another device's send is followed", () => {
  /* This tab shows "gamma" as saved; another device sends it. */
  function sending(overrides: Partial<ConversationDetail> = {}): ConversationDetail {
    return answering({
      generating_kind: "send",
      generating_for: undefined,
      generation_id: "g5",
      draft: "gamma",
      messages: [...detail().messages, message({ id: "u2", role: "user", content: "gamma", turn_id: "u2" })],
      ...overrides,
    });
  }

  async function following(end: StreamEvent): Promise<void> {
    const held = gate();
    state.details = [detail({ draft: "gamma" }), sending(), detail({ draft: "gamma" })];
    state.script = [{ type: "content", text: "partial " }, held, end];
    mountView();
    await loaded();
    expect(textarea().value).toBe("gamma");
    deliverFeedEvent(startedHere({ origin: "user", for: null, generation_id: "g5" }));
    await until(() => stopButton() !== null, "the follow");
    held.release();
    await until(() => stopButton() === null, "the end");
    await new Promise((resolve) => setTimeout(resolve, 20));
  }

  for (const [what, end] of [
    ["a Stop", { type: "cancelled", draft: "gamma" }],
    ["an error", { type: "error", error: "upstream_failed", status: 200, code: null, detail: "upstream failed", draft: "gamma" }],
  ] as Array<[string, StreamEvent]>) {
    it(`${what} from the other device leaves the composer as the server's draft, not doubled, and saves nothing`, async () => {
      await following(end);
      expect(textarea().value).toBe("gamma");
      (saveDraft as unknown as Mock).mockClear();
      unmount(component!);
      component = null;
      await new Promise((resolve) => setTimeout(resolve, 10));
      expect(saveDraft).not.toHaveBeenCalled();
    });
  }

  it("a draft another device's send cleared on purpose is left in this composer, and not saved again while that reply runs", async () => {
    const held = gate();
    state.details = [
      detail({ draft: "a long draft about the garden" }),
      sending({ draft: null, messages: [...detail().messages, message({ id: "u2", role: "user", content: "eta", turn_id: "u2" })] }),
    ];
    state.script = [{ type: "content", text: "partial " }, held, done()];
    mountView();
    await loaded();
    deliverFeedEvent(startedHere({ origin: "user", for: null, generation_id: "g5" }));
    await until(() => stopButton() !== null, "the follow");
    expect(textarea().value).toBe("a long draft about the garden");
    (saveDraft as unknown as Mock).mockClear();
    unmount(component!);
    component = null;
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(saveDraft).not.toHaveBeenCalled();
    held.release();
  });

  function landedWith(sent: string, origin: "user" | "auto" = "user"): ConversationDetail {
    return detail({
      draft: null,
      messages: [
        ...detail().messages,
        message({ id: "u2", role: "user", content: sent, turn_id: "u2", origin }),
        message({ id: "a2", role: "assistant", content: "Noted.", turn_id: "u2" }),
      ],
    });
  }

  async function afterOtherSend(saved: string, landed: ConversationDetail): Promise<void> {
    state.details = [detail({ draft: saved }), landed];
    mountView();
    await loaded();
    (saveDraft as unknown as Mock).mockClear();
    deliverFeedEvent(startedHere({ origin: "user", for: null, generation_id: "g5" }));
    await until(() => text(document.body).includes("Noted."), "what it left");
  }

  async function savesOnLeaving(): Promise<unknown[]> {
    unmount(component!);
    component = null;
    await new Promise((resolve) => setTimeout(resolve, 10));
    return (saveDraft as unknown as Mock).mock.calls.map((call) => call[1]);
  }

  it("another device's send of other text leaves this tab's draft, and saves nothing", async () => {
    await afterOtherSend("a long draft about the garden", landedWith("eta"));
    expect(textarea().value).toBe("a long draft about the garden");
    expect(await savesOnLeaving()).toEqual([]);
  });

  it("control: another device's send of this very text clears it here, and saves nothing", async () => {
    await afterOtherSend("a long draft about the garden", landedWith("a long draft about the garden"));
    expect(textarea().value).toBe("");
    expect(await savesOnLeaving()).toEqual([]);
  });

  it("another device's send that began with this draft (it went on typing there) clears it here, as the server did", async () => {
    await afterOtherSend("hello ", landedWith("hello there"));
    expect(textarea().value).toBe("");
    expect(await savesOnLeaving()).toEqual([]);
  });

  it("an automatic reply's message with this very text is not the person's send: the draft stays", async () => {
    await afterOtherSend("a long draft about the garden", landedWith("a long draft about the garden", "auto"));
    expect(textarea().value).toBe("a long draft about the garden");
    expect(await savesOnLeaving()).toEqual([]);
  });
});

describe("another tab's longer draft when a send it followed is stopped or fails", () => {
  /* Tab B typed "going on…" and it saved; tab A sends "go" and it ends.
   * The server stores "go" above B's text and the terminal says so. */
  const OTHER = "going on…";
  const MERGED = `go\n${OTHER}`;

  function sendingGo(): ConversationDetail {
    return answering({
      generating_kind: "send",
      generating_for: undefined,
      generation_id: "g5",
      draft: OTHER,
      messages: [...detail().messages, message({ id: "u2", role: "user", content: "go", turn_id: "u2" })],
    });
  }

  async function follow(end: StreamEvent, meanwhile = ""): Promise<void> {
    const held = gate();
    state.details = [detail({ draft: OTHER }), sendingGo(), detail({ draft: MERGED })];
    state.script = [{ type: "content", text: "partial " }, held, end];
    mountView();
    await loaded();
    deliverFeedEvent(startedHere({ origin: "user", for: null, generation_id: "g5" }));
    await until(() => stopButton() !== null, "the follow");
    if (meanwhile !== "") type(meanwhile);
    held.release();
    await until(() => stopButton() === null, "the end");
    await new Promise((resolve) => setTimeout(resolve, 20));
  }

  async function savedOnLeaving(): Promise<unknown[]> {
    (saveDraft as unknown as Mock).mockClear();
    unmount(component!);
    component = null;
    await new Promise((resolve) => setTimeout(resolve, 10));
    return (saveDraft as unknown as Mock).mock.calls.map((call) => call[1]);
  }

  const ends = (draft: string): Array<[string, StreamEvent]> => [
    ["a Stop", { type: "cancelled", draft }],
    ["an error", { type: "error", error: "upstream_failed", status: 200, code: null, detail: "upstream failed", draft }],
  ];

  for (const [what, end] of ends(MERGED)) {
    it(`${what}: the unchanged composer takes the server's merged draft, and the next keystroke keeps B's text`, async () => {
      await follow(end);
      expect(textarea().value).toBe(MERGED);
      type(`${MERGED} x`);
      await new Promise((resolve) => setTimeout(resolve, 10));
      expect(await savedOnLeaving()).toEqual([`${MERGED} x`]);
    });

    it(`${what}: a composer typed in while it ran is left as it is`, async () => {
      await follow(end, `${OTHER} more`);
      expect(textarea().value).toBe(`${OTHER} more`);
    });
  }

  for (const [what, end] of ends("go")) {
    it(`${what} naming only the sent text never replaces this tab's draft with it`, async () => {
      await follow(end);
      expect(textarea().value).toBe(OTHER);
      expect(await savedOnLeaving()).toEqual([]);
    });
  }

  it("the sending tab, its composer unchanged, takes the server's merged draft", async () => {
    const held = gate();
    state.details = [detail({ draft: OTHER }), detail({ draft: MERGED })];
    state.sendScript = [{ type: "content", text: "partial " }, held, { type: "cancelled", draft: MERGED }];
    mountView();
    await loaded();
    type("go");
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => stopButton() !== null, "the Stop button");
    stopButton()!.click();
    held.release();
    await until(() => stopButton() === null, "the end");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(textarea().value).toBe(MERGED);
  });
});

function idleSnapshot(marks: Record<string, unknown>): FeedEvent {
  const idle = { project: "p1", busy: null, for: null, unread: false, waiting_requests: 0, waiting_answers: 0 };
  return { type: "snapshot", projects: {}, chats: { c1: { ...idle, ...marks } } } as unknown as FeedEvent;
}

describe("seen", () => {
  it("reported on open, for a project chat and a Simple one alike", async () => {
    state.details = [detail()];
    mountView();
    await loaded();
    expect(state.seen).toEqual(["c1"]);
    unmount(component!);
    component = null;
    state.getCalls = 0;
    state.seen = [];
    state.details = [detail({ project_id: null, project_number: null })];
    mountView();
    await loaded();
    expect(state.seen).toEqual(["c1"]);
  });

  it("a chat's marks whole: unseen here is reported seen; what waits is read again only when it moves", async () => {
    state.details = [detail()];
    mountView();
    await loaded();
    const reads = state.getCalls;
    deliverFeedEvent({ type: "chat", project: "p1", chat: "c1", unread: true, waiting_requests: 0, waiting_answers: 1 });
    await until(() => state.getCalls === reads + 1, "what waits read again");
    await until(() => state.seen.length === 2, "then the report");
    /* The server's echo of the seen mark: nothing moved, nothing read. */
    deliverFeedEvent({ type: "chat", project: "p1", chat: "c1", unread: false, waiting_requests: 0, waiting_answers: 1 });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(state.getCalls).toBe(reads + 1);
    expect(state.seen).toEqual(["c1", "c1"]);
    expect(activity.chats.c1?.unread ?? false).toBe(false);
  });

  it("never while hidden; on the return to the tab", async () => {
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "hidden" });
    state.details = [detail()];
    mountView();
    await loaded();
    expect(state.seen).toEqual([]);
    setVisibility("visible");
    await until(() => state.seen.length === 1, "the report");
  });

  it("a reply that landed while the feed was away is shown before it counts as seen", async () => {
    state.details = [detail(), answered()];
    mountView();
    await loaded();
    state.ahead = 1;
    /* The feed is back: idle, and the server counts the chat unseen. */
    deliverFeedEvent(idleSnapshot({ unread: true }));
    await until(() => document.body.textContent?.includes("The plumber is Tuesday.") === true, "the reply");
    await until(() => state.seen.length === 2, "the report");
    expect(state.getCalls).toBe(2);
  });

  it("back on the tab, the same, whatever the feed says", async () => {
    state.details = [detail(), answered()];
    mountView();
    await loaded();
    setVisibility("hidden");
    state.ahead = 1;
    setVisibility("visible");
    await until(() => document.body.textContent?.includes("The plumber is Tuesday.") === true, "the reply");
    await until(() => state.seen.length === 2, "the report");
  });

  it("what can't be read isn't reported; nothing new costs one small read", async () => {
    state.details = [detail()];
    mountView();
    await loaded();
    state.lookFailure = new TypeError("network error");
    setVisibility("hidden");
    setVisibility("visible");
    await until(() => state.looks === 1, "the look");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(state.seen).toEqual(["c1"]);
    state.lookFailure = null;
    deliverFeedEvent(idleSnapshot({ unread: true }));
    await until(() => state.seen.length === 2, "the report");
    expect(state.getCalls).toBe(1);
  });

  it("a question that arrived while the feed was away is read, and one gone too; an unchanged snapshot reads nothing", async () => {
    state.details = [detail()];
    mountView();
    await loaded();
    deliverFeedEvent(idleSnapshot({ waiting_requests: 1 }));
    await until(() => state.getCalls === 2, "the waiting line read");
    deliverFeedEvent(idleSnapshot({ waiting_requests: 1 }));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(state.getCalls).toBe(2);
    deliverFeedEvent({ type: "snapshot", projects: {}, chats: {} } as unknown as FeedEvent);
    await until(() => state.getCalls === 3, "read again");
  });

  it("messages arriving here: reported, and what waits is read again", async () => {
    state.details = [
      detail(),
      detail({
        waiting_mail: [
          {
            id: "n1",
            number: 3,
            kind: "note",
            state: "queued",
            hold: null,
            from: PLANNER,
            to: { id: "c1", number: 1, title: "Researcher" },
            request_number: null,
            text: "Beds first.",
            text_chars: 11,
            created_at: "2026-09-30T02:00:00Z",
          },
        ],
      }),
    ];
    mountView();
    await loaded();
    deliverFeedEvent({ type: "chat", project: "p1", chat: "c1", unread: true, waiting_requests: 0, waiting_answers: 1 });
    await until(() => document.querySelector(".waiting-mail") !== null, "the waiting line");
    await until(() => state.seen.length === 2, "the report");
    expect(activity.chats.c1?.unread ?? false).toBe(false);
    /* Another chat's messages: nothing here. */
    deliverFeedEvent({ type: "chat", project: "p1", chat: "c9", unread: true, waiting_requests: 1, waiting_answers: 0 });
    expect(state.seen).toEqual(["c1", "c1"]);
    /* The design's `mail` event is not the feed's: nothing moves. */
    const reads = state.getCalls;
    deliverFeedEvent({ type: "mail", project: "p1", chat: "c1", waiting_requests: 2, waiting_messages: 3 } as unknown as FeedEvent);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(state.getCalls).toBe(reads);
    expect(state.seen).toEqual(["c1", "c1"]);
  });

  it("leaving the chat stops it being the one looked at", async () => {
    state.details = [detail()];
    mountView();
    await loaded();
    expect(viewing.chat).toBe("c1");
    unmount(component!);
    component = null;
    expect(viewing.chat).toBeNull();
  });
});
