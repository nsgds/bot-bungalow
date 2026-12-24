/* ChatView and automatic replies, against a scripted ./api module and the
 * activity feed's store.
 *
 * Pinned here: an automatic reply's starting row is its own neutral bubble,
 * labelled with whose question it answers (and its meta line); while one
 * holds the chat the box stays open (and what is typed is saved), Send is
 * greyed saying "Stop it to send your message", Stop beside it; a send or
 * Compact that lost the race (409 automatic_busy) is said, never a silent
 * watch, the message back and the reply followed; Stop gives up on the
 * question — its question says the asker will be told and the question
 * stays here, with the files it undoes, and what it says after never puts
 * anything in the composer; a failure is named for the question, never
 * "Send failed"; an answer that finished before Stop points at Undo; Undo
 * of an automatic answer asks in its own words; the third wait line says a
 * question waits for another automatic reply, in the project or elsewhere
 * on the server, or while the server holds every one, and not while it is
 * held back; while the server holds them, a question here is still answered
 * by hand and what waits for the next message still goes with it. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount, unmount } from "svelte";
import {
  ApiError,
  type Availability,
  type ConversationDetail,
  type FeedEvent,
  type FileChanges,
  type MailPiece,
  type Message,
  type StreamEvent,
  type UndoResult,
} from "./api";

interface Gate {
  promise: Promise<void>;
  release: () => void;
}

type Item = StreamEvent | Gate | { throws: Error };

const state = vi.hoisted(() => ({
  details: [] as ConversationDetail[],
  getCalls: 0,
  script: [] as Array<unknown>,
  sendScript: [] as Array<unknown>,
  sendCalls: [] as string[],
  sendOpts: [] as Array<Record<string, unknown>>,
  reattaches: 0,
  cancels: [] as Array<string | null>,
  compactFailure: null as Error | null,
  compactCalls: 0,
  saved: [] as string[],
  fileChanges: null as unknown,
  fileChangesGate: null as Promise<void> | null,
  undoResult: null as unknown,
  undoFailure: null as Error | null,
  undoBodies: [] as unknown[],
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  const run = (items: Array<unknown>): AsyncGenerator<StreamEvent, void, void> =>
    (async function* () {
      for (const item of items as Item[]) {
        if ("release" in item) await item.promise;
        else if ("throws" in item) throw item.throws;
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
          return structuredClone(state.details[index]);
        },
        meta: async () => ({ id: "c1" }),
        availability: async (): Promise<Availability> => ({ available: true, reason: null }),
        cancel: async (_id: string, generationId: string | null = null) => {
          state.cancels.push(generationId);
          return { cancelled: true };
        },
        seen: async () => undefined,
        compact: async () => {
          state.compactCalls += 1;
          if (state.compactFailure !== null) throw state.compactFailure;
          return { ok: true };
        },
        fileChanges: async () => {
          if (state.fileChangesGate !== null) await state.fileChangesGate;
          return structuredClone(state.fileChanges);
        },
        undoLast: async (_id: string, expected: unknown) => {
          state.undoBodies.push(structuredClone(expected));
          if (state.undoFailure !== null) throw state.undoFailure;
          return structuredClone(state.undoResult);
        },
      },
    },
    reattachStream: () => {
      state.reattaches += 1;
      return run(state.script);
    },
    sendMessage: ((_id: string, content: string, opts: Record<string, unknown> = {}) => {
      state.sendCalls.push(content);
      state.sendOpts.push({ ...opts });
      return run(state.sendScript);
    }) as unknown as typeof actual.sendMessage,
    saveDraft: vi.fn(async (_id: string, value: string) => {
      state.saved.push(value);
    }),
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
import { clearActivity, deliverFeedEvent, setViewing, viewing } from "./projectFeed.svelte";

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
const CRITIC = { id: "c4", number: 4, title: "Critic" };
const SELF = { id: "c1", number: 1, title: "Researcher" };

function piece(overrides: Partial<MailPiece> = {}): MailPiece {
  return {
    id: "r7",
    number: 7,
    kind: "request",
    state: "delivered",
    hold: null,
    from: PLANNER,
    to: SELF,
    request_number: null,
    chain_id: "k1",
    text: "When is the plumber coming?",
    text_chars: 27,
    created_at: "2026-09-30T00:00:00Z",
    ...overrides,
  };
}

const EARLIER = [
  message({ id: "u1", role: "user", content: "hello", turn_id: "u1" }),
  message({ id: "a1", role: "assistant", content: "hi", turn_id: "u1" }),
];

/* The automatic start row, carrying Planner's question (or `mail`),
 * written just after its generation began. */
function autoRow(mail: MailPiece[] = [piece()], overrides: Partial<Message> = {}): Message {
  return message({ id: "u2", role: "user", content: "", origin: "auto", turn_id: "u2", mail, created_at: "2026-09-30T01:00:01Z", ...overrides });
}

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
    messages: EARLIER,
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
    messages: [...EARLIER, autoRow()],
    ...overrides,
  });
}

/* What that reply left. */
function answered(mail: MailPiece[] = [piece({ state: "answered" })]): ConversationDetail {
  return detail({
    messages: [...EARLIER, autoRow(mail), message({ id: "a2", role: "assistant", content: "Tuesday.", turn_id: "u2" })],
  });
}

function done(content = "Tuesday."): StreamEvent {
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

async function until(cond: () => boolean, what: string, timeoutMs = 3000): Promise<void> {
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

function greyedSend(): HTMLButtonElement | null {
  return document.querySelector<HTMLButtonElement>('button.send[aria-disabled="true"]');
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

function quietNotice(): string {
  return text(document.querySelector(".notice.quiet span"));
}

function alertNotice(): string {
  return text(document.querySelector('.notice[role="alert"] span'));
}

let component: Record<string, unknown> | null = null;
let asked: string[] = [];
let confirmAnswer = true;

function mountView(props: Record<string, unknown> = {}): void {
  component = mount(ChatView, {
    target: document.body,
    props: { id: "c1", onupdated: () => {}, chats: null, ...props },
  });
}

async function loaded(): Promise<void> {
  await until(() => textarea() !== null && state.getCalls >= 1, "the chat to load");
  await new Promise((resolve) => setTimeout(resolve, 10));
}

/* Opened idle, then an automatic reply starts here and is followed. */
async function followed(script: Item[], details: ConversationDetail[] = [detail(), answering(), answered()]): Promise<void> {
  state.details = details;
  state.script = script;
  mountView();
  await loaded();
  deliverFeedEvent(startedHere());
  await until(() => state.reattaches === 1, "the automatic reply followed");
}

async function followedHeld(script: Item[], details?: ConversationDetail[]): Promise<void> {
  await followed(script, details);
  await until(() => stopButton() !== null, "its Stop");
}

const realConfirm = globalThis.confirm;

beforeEach(() => {
  document.body.innerHTML = "";
  state.details = [];
  state.getCalls = 0;
  state.script = [];
  state.sendScript = [];
  state.sendCalls = [];
  state.sendOpts = [];
  state.reattaches = 0;
  state.cancels = [];
  state.compactFailure = null;
  state.compactCalls = 0;
  state.saved = [];
  state.fileChanges = null;
  state.fileChangesGate = null;
  state.undoResult = null;
  state.undoFailure = null;
  state.undoBodies = [];
  asked = [];
  confirmAnswer = true;
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "visible" });
  viewing.visible = true;
  clearActivity();
  globalThis.confirm = (question?: string) => {
    asked.push(question ?? "");
    return confirmAnswer;
  };
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  globalThis.confirm = realConfirm;
  clearActivity();
  setViewing(null);
});

describe("the automatic bubble", () => {
  it("its own neutral bubble, labelled with whose question it answers; its meta line says so", async () => {
    state.details = [answered()];
    mountView();
    await loaded();
    const bubbles = [...document.querySelectorAll<HTMLElement>(".user-msg")];
    expect(bubbles).toHaveLength(2);
    /* Control: the user's own message is the plain bubble. */
    expect(bubbles[0].classList.contains("auto")).toBe(false);
    expect(bubbles[0].querySelector(".auto-label")).toBeNull();
    expect(bubbles[1].classList.contains("auto")).toBe(true);
    expect(text(bubbles[1].querySelector(".auto-label"))).toBe("Automatic · answering Planner's question");
    expect(bubbles[1].getAttribute("title")).toMatch(/ · automatic · question from Planner$/);
    /* The question it carried is drawn in it, as the model read it. */
    expect(bubbles[1].querySelector(".mail-block")).not.toBeNull();
  });

  it("a reply reading an answer says whose", async () => {
    state.details = [answered([piece({ id: "x1", kind: "answer", from: CRITIC, state: "read" })])];
    mountView();
    await loaded();
    expect(text(document.querySelector(".user-msg.auto .auto-label"))).toBe("Automatic · reading Critic's answer");
  });
});

describe("while an automatic reply holds the chat", () => {
  it("the box stays open, Send is greyed saying why, Stop is beside it; what is typed is saved", async () => {
    const held = gate();
    await followedHeld([{ type: "content", text: "Tuesday" }, held, done()]);
    expect(textarea().disabled).toBe(false);
    const send = greyedSend()!;
    expect(send).not.toBeNull();
    expect(text(document.getElementById(send.getAttribute("aria-describedby")!))).toBe(
      "Answering Planner's question — Stop it to send your message.",
    );
    type("Also ask about the boiler");
    send.click();
    expect(state.sendCalls).toEqual([]);
    /* The draft syncs as usual: an automatic reply never touches it. */
    await until(() => state.saved.includes("Also ask about the boiler"), "the draft saved", 2500);
    held.release();
    await until(() => stopButton() === null, "the reply to land");
    expect(greyedSend()).toBeNull();
    expect(textarea().value).toBe("Also ask about the boiler");
    expect(sendButton().disabled).toBe(false);
  });

  it("a send that lost the race (409 automatic_busy) is said, the message back, and the reply followed with its Stop", async () => {
    const held = gate();
    state.details = [
      detail(),
      /* A detail that doesn't say whose the reply is: the refusal named it. */
      answering({ generating_kind: "send", generating_for: undefined, generation_id: undefined }),
      answered(),
    ];
    state.sendScript = [
      { throws: new ApiError(409, { error: "automatic_busy", generation_id: "g5", for: { ...PLANNER, kind: "answering" } }) },
    ];
    state.script = [{ type: "content", text: "Tuesday" }, held, done()];
    mountView();
    await loaded();
    type("What about Friday?");
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe(
      "Not sent — this chat is answering Planner's question. Your message is back in the composer: send it once that reply is done, or Stop it first.",
    );
    expect(textarea().value).toBe("What about Friday?");
    await until(() => state.reattaches === 1, "the reply followed");
    await until(() => stopButton() !== null, "its Stop");
    expect(greyedSend()).not.toBeNull();
    expect(text(document.querySelector(".generating .holder"))).toBe("Answering Planner's question…");
    stopButton()!.click();
    await until(() => state.cancels.length === 1, "the cancel");
    expect(state.cancels).toEqual(["g5"]);
    expect(asked[0]).toMatch(/^Stop this answer\? Planner will be told/);
    held.release();
    await until(() => stopButton() === null, "the end");
  });

  it("Compact refused the same way is said too, and the reply followed", async () => {
    const messages = [
      message({ id: "u1", role: "user", content: "q1", turn_id: "u1" }),
      message({ id: "a1", role: "assistant", content: "a1", turn_id: "u1" }),
      message({ id: "u3", role: "user", content: "q2", turn_id: "u3" }),
      message({ id: "a3", role: "assistant", content: "a2", turn_id: "u3" }),
      message({ id: "u4", role: "user", content: "q3", turn_id: "u4" }),
      message({ id: "a4", role: "assistant", content: "a3", turn_id: "u4" }),
    ];
    const context = {
      context_length: 131072,
      max_output_tokens: 4096,
      reserved: 4352,
      measured: 12000,
      added_estimate: 400,
      source: "usage" as const,
      image_bytes: 0,
      max_image_bytes: 452 * 1024 ** 2,
    };
    state.details = [
      detail({ messages, context, compact: { kept_exchanges: 2, cutoff_id: "a1", blocked: null } }),
      answering({ messages: [...messages, autoRow()], context }),
      detail({ messages, context }),
    ];
    state.compactFailure = new ApiError(409, { error: "automatic_busy", generation_id: "g1", for: { ...PLANNER, kind: "answering" } });
    state.script = [done()];
    mountView();
    await loaded();
    (document.querySelector(".meter .more") as HTMLButtonElement).click();
    await until(() => document.querySelector(".meter .item") !== null, "the menu");
    (document.querySelector(".meter .item") as HTMLButtonElement).click();
    await until(() => state.compactCalls === 1, "the compact request");
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe(
      "Not compacted — this chat is answering Planner's question. Compact once that reply is done, or Stop it first.",
    );
    expect(document.body.textContent).not.toContain("Compaction failed");
    await until(() => state.reattaches === 1, "the reply followed");
  });
});

describe("Stop gives up on the question", () => {
  it("asks in those words; what it says after puts nothing in the composer, and a draft typed meanwhile stays as it was", async () => {
    const held = gate();
    await followedHeld(
      [{ type: "content", text: "Tuesday" }, held, { type: "cancelled", reason: "stop", draft: "stray" } as StreamEvent],
      [detail(), answering(), detail({ messages: EARLIER, inbox: [piece({ state: "queued", hold: "failed:stopped" })] })],
    );
    type("my own words");
    stopButton()!.click();
    await until(() => state.cancels.length === 1, "the cancel");
    expect(asked).toEqual([
      "Stop this answer? Planner will be told Researcher couldn't answer, and the question stays here for you to answer.",
    ]);
    expect(state.cancels).toEqual(["g1"]);
    held.release();
    await until(() => stopButton() === null, "the terminal");
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe(
      "Stopped — Planner was told Researcher couldn't answer, and the question waits here for you to answer.",
    );
    expect(textarea().value).toBe("my own words");
    expect(document.body.textContent).not.toContain("back in the composer");
    /* The question waits for a hand answer. */
    await until(() => document.querySelector(".inbox-item") !== null, "the question block");
    expect(text(document.querySelector(".inbox-item"))).toContain("Its automatic answer was stopped, and Planner was told");
  });

  it("names what it undoes in files, counted from the live events", async () => {
    const held = gate();
    await followedHeld([
      { type: "tool_call", step: 1, call_id: "t1", name: "write_file", summary: "notes/a.md" },
      { type: "tool_result", step: 1, call_id: "t1", row_id: "r1", ok: true, summary: "wrote notes/a.md", change: { file_id: "f1", action: "created" } },
      { type: "step", n: 1, limit: 20 },
      held,
      done(),
    ] as Item[]);
    await until(() => document.querySelector(".column.messages")?.textContent?.includes("notes/a.md") ?? false, "the step");
    stopButton()!.click();
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe(
      "Stop this answer? Planner will be told Researcher couldn't answer, and the question stays here for you to answer. It will be discarded, the 1 file it created deleted.",
    );
    held.release();
    await until(() => stopButton() === null, "the end");
  });

  it("a reply reading an answer: the answer waits here again", async () => {
    const held = gate();
    const reading = answering({
      generating_for: { ...CRITIC, kind: "continuing" },
      messages: [...EARLIER, autoRow([piece({ id: "x1", kind: "answer", from: CRITIC })])],
    });
    await followedHeld([held, done()], [detail(), reading, answered()]);
    expect(text(document.querySelector(".generating .holder"))).toBe("Reading Critic's answer…");
    stopButton()!.click();
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe("Stop this reply? Critic's answer waits here again.");
    held.release();
    await until(() => stopButton() === null, "the end");
  });

  it("the project's Stop reached it: said so, the asker told", async () => {
    await followed([{ type: "cancelled", reason: "project_stop" } as StreamEvent], [detail(), answering(), detail()]);
    await until(() => stopButton() === null, "the terminal");
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe(
      "Stopped with this project's automatic replies — Planner was told Researcher couldn't answer, and the question waits here for you to answer.",
    );
  });

  it("an answer that finished before Stop points at Undo", async () => {
    const held = gate();
    await followedHeld([{ type: "content", text: "Tue" }, held, done()]);
    stopButton()!.click();
    await until(() => state.cancels.length === 1, "the cancel");
    held.release();
    await until(() => stopButton() === null, "the landing");
    expect(quietNotice()).toBe("The answer finished before you stopped it. Use Undo to take it back.");
  });

  it("a failure is named for the question it gave up on, never as a failed send, and writes no draft", async () => {
    await followed(
      /* Even a terminal that carried a draft gives the composer nothing: nobody typed this turn. */
      [{ type: "error", error: "step_limit", status: null, detail: "too many steps", steps: 20, limit: 20, draft: "stray" } as StreamEvent],
      [detail(), answering(), detail()],
    );
    await until(() => stopButton() === null, "the error");
    await until(() => alertNotice() !== "", "the alert");
    expect(alertNotice()).toBe(
      "Researcher couldn't answer Planner's question: it reached its step limit. Planner was told, and the question waits here for you to answer.",
    );
    expect(document.body.textContent).not.toContain("Send failed");
    expect(document.body.textContent).not.toContain("back in the composer");
    expect(textarea().value).toBe("");
  });

  it("a step-limit failure of an answer the server puts down to its refused writes names the rule", async () => {
    await followed(
      [{ type: "error", error: "step_limit", status: null, detail: "x", steps: 20, limit: 20, relayed_refusals: 2 } as StreamEvent],
      [detail(), answering(), detail()],
    );
    await until(() => alertNotice() !== "", "the alert");
    expect(alertNotice()).toBe(
      "Researcher couldn't answer Planner's question: it kept trying to change files, which replies in this chat can only propose. Planner was told, and the question waits here for you to answer.",
    );
  });

  it("control: the user's own reply is still worded as today", async () => {
    const held = gate();
    state.details = [detail(), detail()];
    state.sendScript = [{ type: "content", text: "partial " }, held, { type: "cancelled", draft: "Ask Planner" }];
    mountView();
    await loaded();
    type("Ask Planner");
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => stopButton() !== null, "Stop");
    expect(greyedSend()).toBeNull();
    stopButton()!.click();
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe("Stop this reply? It will be discarded and your message returned to the composer.");
    held.release();
    await until(() => stopButton() === null, "the terminal");
    expect(quietNotice()).toBe("Stopped — your message is back in the composer.");
  });
});

describe("while the running turn's starting row isn't written yet", () => {
  /* Researcher answered Critic automatically before; Planner's question
   * then started a new automatic answer, whose row isn't in the page. */
  const earlierAnswer = [
    ...EARLIER,
    autoRow([piece({ id: "r3", number: 3, from: CRITIC, state: "answered" })], { id: "u1b", turn_id: "u1b", created_at: "2026-09-30T00:30:00Z" }),
    message({ id: "a1b", role: "assistant", content: "Soon.", turn_id: "u1b", created_at: "2026-09-30T00:31:00Z" }),
  ];
  const before = detail({ messages: earlierAnswer });
  const running = answering({ messages: earlierAnswer });
  const written = answering({ messages: [...earlierAnswer, autoRow()] });

  it("Stop's question and what it says after name whom the running turn answers, never the earlier one's asker", async () => {
    const held = gate();
    await followedHeld(
      [held, { type: "cancelled", reason: "stop", outcome: "gave_up", steps: 0 } as StreamEvent],
      [before, running, detail({ messages: earlierAnswer })],
    );
    expect(text(document.querySelector(".generating .holder"))).toBe("Answering Planner's question…");
    stopButton()!.click();
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe(
      "Stop this answer? Planner will be told Researcher couldn't answer, and the question stays here for you to answer.",
    );
    held.release();
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe(
      "Stopped — Planner was told Researcher couldn't answer, and the question waits here for you to answer.",
    );
  });

  it("a failure names the running turn's asker too", async () => {
    await followed(
      [{ type: "error", error: "upstream_timeout", status: null, code: null, detail: "slow", steps: 0 } as StreamEvent],
      [before, running, detail({ messages: earlierAnswer })],
    );
    await until(() => alertNotice() !== "", "the alert");
    expect(alertNotice()).toMatch(/^Researcher couldn't answer Planner's question: /);
  });

  it("its first output reads the rows again: the new bubble shows, and Stop's words come from it", async () => {
    const held = gate();
    await followedHeld([{ type: "content", text: "Tue" }, held, done()], [before, running, written, answered()]);
    await until(() => document.querySelectorAll(".user-msg.auto").length === 2, "the new bubble");
    const labels = [...document.querySelectorAll(".user-msg.auto .auto-label")].map(text);
    expect(labels).toEqual(["Automatic · answering Critic's question", "Automatic · answering Planner's question"]);
    expect(state.getCalls).toBe(3);
    stopButton()!.click();
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toMatch(/^Stop this answer\? Planner will be told/);
    held.release();
    await until(() => stopButton() === null, "the end");
  });
});

describe("a cancelled automatic reply, worded by why", () => {
  it("set aside for the user's own message: nothing alarming, the question answered after it", async () => {
    await followed([{ type: "cancelled", reason: "preempted", outcome: "requeued", steps: 0 } as StreamEvent], [detail(), answering(), detail()]);
    await until(() => stopButton() === null, "the terminal");
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe("Your message went first; the question will be answered after it.");
    expect(document.body.textContent).not.toContain("couldn't answer");
  });

  it("no reason it knows: by what became of the question", async () => {
    await followed([{ type: "cancelled", reason: "delete", outcome: "requeued", steps: 0 } as StreamEvent], [detail(), answering(), detail()]);
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe("Set aside — the question waits here to be answered again.");
  });

  it("ended before writing anything: nothing to say", async () => {
    await followed([{ type: "cancelled", outcome: "aborted", steps: 0 } as StreamEvent], [detail(), answering(), detail()]);
    await until(() => stopButton() === null, "the terminal");
    await until(() => state.getCalls >= 3, "the resync");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector(".notice.quiet")).toBeNull();
  });
});

describe("an automatic reply beginning during Undo", () => {
  it("Undo refused because one began (409 automatic_busy): said in its own words, and the reply followed", async () => {
    const held = gate();
    state.details = [answered(), answering(), answered()];
    state.fileChanges = { files: [], digest: "d1", mail: { withdrawn: [], kept: [], returned: [], answered: [] }, mail_digest: "m1" } satisfies FileChanges;
    state.undoFailure = new ApiError(409, { error: "automatic_busy", generation_id: "g1", for: { ...PLANNER, kind: "answering" } });
    state.script = [held, done()];
    mountView();
    await loaded();
    document.querySelector<HTMLButtonElement>("button.tool.undo")!.click();
    await until(() => state.undoBodies.length === 1, "the undo");
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe("Nothing was undone — this chat began answering Planner's question.");
    expect(document.body.textContent).not.toContain("HTTP 409");
    await until(() => state.reattaches === 1, "the reply followed");
    await until(() => stopButton() !== null, "its Stop");
    expect(greyedSend()).not.toBeNull();
    held.release();
    await until(() => stopButton() === null, "the end");
  });

  it("one the feed reported while Undo asked is followed once Undo is over (here, its question cancelled)", async () => {
    const held = gate();
    const fileGate = gate();
    state.details = [answered(), answering(), answered()];
    state.fileChanges = { files: [], digest: "d1", mail: { withdrawn: [], kept: [], returned: [], answered: [] }, mail_digest: "m1" } satisfies FileChanges;
    state.fileChangesGate = fileGate.promise;
    state.script = [held, done()];
    mountView();
    await loaded();
    confirmAnswer = false;
    document.querySelector<HTMLButtonElement>("button.tool.undo")!.click();
    await new Promise((resolve) => setTimeout(resolve, 10));
    deliverFeedEvent(startedHere());
    await new Promise((resolve) => setTimeout(resolve, 20));
    /* Undo is still asking: nothing is followed yet. */
    expect(state.reattaches).toBe(0);
    fileGate.release();
    await until(() => asked.length === 1, "the question");
    await until(() => state.reattaches === 1, "the reply followed");
    await until(() => stopButton() !== null, "its Stop");
    expect(greyedSend()).not.toBeNull();
    expect(text(document.querySelector(".generating .holder"))).toBe("Answering Planner's question…");
    expect(state.undoBodies).toEqual([]);
    held.release();
    await until(() => stopButton() === null, "the end");
  });
});

describe("Undo of an automatic answer", () => {
  it("asks in its own words: the asker keeps what it has and is told; nothing goes to the composer", async () => {
    const answer = piece({ id: "ans1", kind: "answer", from: SELF, to: PLANNER, state: "read", request_number: 7, request_id: "r7" });
    state.details = [answered(), detail({ inbox: [piece({ state: "queued", hold: "returned" })] })];
    state.fileChanges = {
      files: [],
      digest: "d1",
      mail: { withdrawn: [], kept: [answer], returned: [piece({ state: "queued", hold: "returned" })], answered: [piece({ state: "answered" })] },
      mail_digest: "m1",
    } satisfies FileChanges;
    state.undoResult = { draft: null, attachment_ids: [], attachments: [] } satisfies UndoResult;
    mountView();
    await loaded();
    const undo = document.querySelector<HTMLButtonElement>("button.tool.undo")!;
    undo.click();
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe(
      "Take back this automatic answer? Planner already has its answer: it keeps it and will be told you took it back. Planner's question will wait here again.",
    );
    await until(() => state.undoBodies.length === 1, "the undo");
    expect(state.undoBodies[0]).toEqual({ user_id: "u2", reply_id: "a2", files: "d1", mail: "m1" });
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe("Undone. Planner keeps its answer and was told you took it back. Planner's question waits here again.");
    expect(textarea().value).toBe("");
  });
});

/* The feed's snapshot: one automatic reply queued in the project, behind
 * another chat's running there unless `project` says otherwise. */
function snapshot(project: Record<string, unknown>): FeedEvent {
  return {
    type: "snapshot",
    projects: {
      p1: { running: { chat: "c9", title: "Scout", for: null, work: null, reply: { n: 1, of: 10 }, since: "2026-09-30T01:00:00Z" }, queued: 1, cause: "project", paused: [], auto_paused: null, needs_you: 0, ...project },
    },
    chats: {},
  } as unknown as FeedEvent;
}

function line(): string {
  return text(document.querySelector(".auto-wait"));
}

const HELD_QUESTION = "Planner's question: waiting, as automatic replies are on hold on this server.";

describe("the third wait line", () => {

  it("a question waiting here, behind another reply in the project or elsewhere on the server", async () => {
    state.details = [detail({ inbox: [piece({ state: "queued" })] })];
    mountView();
    await loaded();
    expect(document.querySelector(".auto-wait")).toBeNull();
    deliverFeedEvent(snapshot({}));
    await until(() => line() !== "", "the line");
    expect(line()).toBe("Planner's question: waiting for another automatic reply in this project.");
    deliverFeedEvent({ type: "queue", project: "p1", queued: 1, cause: "server" });
    await until(() => line().includes("elsewhere"), "the other cause");
    expect(line()).toBe("Planner's question: waiting for another automatic reply elsewhere on this server.");
    /* Nothing queued any more: the line goes. */
    deliverFeedEvent({ type: "queue", project: "p1", queued: 0, cause: null });
    await until(() => document.querySelector(".auto-wait") === null, "the line gone");
  });

  it("not while the question is held back: its run paused, the project stopped, or it failed", async () => {
    state.details = [detail({ inbox: [piece({ state: "queued" })] })];
    mountView();
    await loaded();
    deliverFeedEvent(
      snapshot({ paused: [{ chain: "k1", reason: "budget", first_words: "Plan", used: 10, budget: 10, more: 10 }] }),
    );
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector(".auto-wait")).toBeNull();
    deliverFeedEvent(snapshot({ auto_paused: "stopped" }));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector(".auto-wait")).toBeNull();
    unmount(component!);
    component = null;
    state.getCalls = 0;
    state.details = [detail({ inbox: [piece({ state: "queued", hold: "failed:stopped" })] })];
    mountView();
    await loaded();
    deliverFeedEvent(snapshot({}));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector(".auto-wait")).toBeNull();
  });

  it("not while the reply running in the project is this chat's own", async () => {
    state.details = [detail({ inbox: [piece({ state: "queued" })] })];
    mountView();
    await loaded();
    deliverFeedEvent(snapshot({ running: { chat: "c1", title: "Researcher", for: null, reply: { n: 1, of: 10 }, since: "2026-09-30T01:00:00Z" } }));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector(".auto-wait")).toBeNull();
    /* Control: another chat's. */
    deliverFeedEvent(snapshot({}));
    await until(() => line() !== "", "the line");
  });

  it("an answer to this chat's question waiting to be read", async () => {
    state.details = [detail({ waiting_mail: [piece({ id: "x1", kind: "answer", from: CRITIC, state: "queued" })] })];
    mountView();
    await loaded();
    deliverFeedEvent(snapshot({ cause: "server" }));
    await until(() => line() !== "", "the line");
    expect(line()).toBe("Critic's answer: waiting for another automatic reply elsewhere on this server.");
  });

  it("the detail's word, while the feed has none", async () => {
    state.details = [detail({ automatic: { queued: 1, cause: "server", next: { number: 7, kind: "request", from: PLANNER } } })];
    mountView();
    await loaded();
    expect(line()).toBe("Planner's question: waiting for another automatic reply elsewhere on this server.");
  });

  it("held by the server's setting of 0: said so, even behind the reply still running in the project", async () => {
    state.details = [detail({ inbox: [piece({ state: "queued" })] })];
    mountView();
    await loaded();
    deliverFeedEvent(snapshot({ cause: "held" }));
    await until(() => line() !== "", "the line");
    expect(line()).toBe(HELD_QUESTION);
    /* The running reply finished; nothing starts after it. */
    deliverFeedEvent(snapshot({ running: null, cause: "held" }));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(line()).toBe(HELD_QUESTION);
    /* Raised, and the limit reached elsewhere. */
    deliverFeedEvent({ type: "queue", project: "p1", queued: 1, cause: "server" });
    await until(() => line().includes("elsewhere"), "the other cause");
  });

  it("an answer waiting to be read, held", async () => {
    state.details = [detail({ waiting_mail: [piece({ id: "x1", kind: "answer", from: CRITIC, state: "queued" })] })];
    mountView();
    await loaded();
    deliverFeedEvent(snapshot({ running: null, cause: "held" }));
    await until(() => line() !== "", "the line");
    expect(line()).toBe("Critic's answer: waiting, as automatic replies are on hold on this server.");
  });

  it("the detail's word held; a cause this client doesn't know says nothing", async () => {
    state.details = [detail({ automatic: { queued: 1, cause: "held", next: { number: 7, kind: "request", from: PLANNER } } })];
    mountView();
    await loaded();
    expect(line()).toBe(HELD_QUESTION);
    unmount(component!);
    component = null;
    state.getCalls = 0;
    state.details = [
      detail({ automatic: { queued: 1, cause: "later", next: { number: 7, kind: "request", from: PLANNER } } as never }),
    ];
    mountView();
    await loaded();
    expect(document.querySelector(".auto-wait")).toBeNull();
  });
});

describe("while the server holds automatic replies, everything moves on by hand", () => {
  async function heldHere(details: ConversationDetail[]): Promise<void> {
    state.details = details;
    mountView();
    await loaded();
    deliverFeedEvent(snapshot({ running: null, cause: "held" }));
    await until(() => line() !== "", "the held line");
  }

  function button(selector: string): HTMLButtonElement | null {
    return document.querySelector<HTMLButtonElement>(selector);
  }

  it("a question waiting here: Answer is offered and sends, carrying it", async () => {
    const g = gate();
    state.sendScript = [g, done()];
    await heldHere([detail({ inbox: [piece({ state: "queued" })] }), answered()]);
    expect(line()).toBe(HELD_QUESTION);
    expect(text(button(".inbox-answer"))).toBe("Answer");
    expect(button(".inbox-answer")?.getAttribute("aria-disabled")).toBeNull();
    expect(text(button(".inbox-note"))).toBe("Answer with a note…");
    expect(button(".inbox-note")?.getAttribute("aria-disabled")).toBeNull();
    button(".inbox-answer")!.click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]).toBe("");
    expect(state.sendOpts[0].carry).toEqual(["r7"]);
    g.release();
  });

  it("a question waiting here: Answer with a note… raises the strip, and the typed message carries it", async () => {
    const g = gate();
    state.sendScript = [g, done()];
    await heldHere([detail({ inbox: [piece({ state: "queued" })] }), answered()]);
    button(".inbox-note")!.click();
    await until(() => document.querySelector(".answer-strip") !== null, "the strip");
    expect(text(document.querySelector(".answer-strip span"))).toBe("Your next message answers Planner's question");
    type("Tuesday, after lunch.");
    await until(() => greyedSend() === null && !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]).toBe("Tuesday, after lunch.");
    expect(state.sendOpts[0].carry).toEqual(["r7"]);
    g.release();
  });

  it("an answer waiting here goes with Send now, nothing typed", async () => {
    const g = gate();
    state.sendScript = [g, done()];
    const answer = piece({ id: "x1", kind: "answer", from: CRITIC, state: "queued" });
    await heldHere([detail({ waiting_mail: [answer] }), detail()]);
    expect(line()).toBe("Critic's answer: waiting, as automatic replies are on hold on this server.");
    expect(text(button(".waiting-send"))).toBe("Send now");
    expect(button(".waiting-send")?.getAttribute("aria-disabled")).toBeNull();
    button(".waiting-send")!.click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]).toBe("");
    await until(() => document.querySelectorAll(".user-msg").length === 2, "the pending bubble");
    expect(text(document.querySelectorAll(".user-msg")[1].querySelector(".mail-label"))).toBe("Answer from Critic");
    g.release();
  });

  it("an answer waiting here goes with an ordinary message too", async () => {
    const g = gate();
    state.sendScript = [g, done()];
    const answer = piece({ id: "x1", kind: "answer", from: CRITIC, state: "queued" });
    await heldHere([detail({ waiting_mail: [answer] }), detail()]);
    /* Nothing typed, Send already goes: it carries what waits. */
    expect(greyedSend()).toBeNull();
    expect(sendButton().disabled).toBe(false);
    type("Thanks, Critic.");
    sendButton().click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]).toBe("Thanks, Critic.");
    await until(() => document.querySelectorAll(".user-msg").length === 2, "the pending bubble");
    const pending = document.querySelectorAll(".user-msg")[1];
    expect(text(pending.querySelector(".mail-label"))).toBe("Answer from Critic");
    expect(text(pending.querySelector(".user-text"))).toBe("Thanks, Critic.");
    g.release();
  });
});
