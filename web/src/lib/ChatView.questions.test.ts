/* ChatView and questions between a project's chats, against a scripted
 * ./api module.
 *
 * Pinned here: a question waiting here is a block above the composer, in
 * the bottom column, numbered only where two from one chat wait; Answer
 * sends a reply with nothing typed that carries it (what is typed stays
 * and is saved again), the block waiting out the send and the pending
 * bubble drawing the question; Answer with a note… raises a strip over the
 * composer and moves focus there, the typed message then carrying the
 * question, Cancel taking the strip down; a send answering with a note that
 * is taken back returns its text and its strip while the question waits
 * again, and Stop's question says the question will; Dismiss asks naming
 * the asker and the question stays marked; while a reply runs Answer does
 * nothing; a send answering a question that no longer waited says so in
 * its own words, never attaching to a reply elsewhere; the "answers have
 * arrived" line's Send now carries the question it continues; answers
 * waiting go with Send now and nothing typed; the line under a reply says
 * where its answer went; Open and answer sends the Answer on open; Undo
 * says the question will wait here again; a buffered answer lands without
 * the question coming back; a plain Send never carries a question. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, tick, unmount } from "svelte";
import {
  ApiError,
  saveDraft,
  type AnsweringRequest,
  type Availability,
  type Conversation,
  type ConversationDetail,
  type FileChanges,
  type MailPiece,
  type Message,
  type SendResult,
  type StreamEvent,
  type UndoResult,
} from "./api";

interface Gate {
  promise: Promise<void>;
  release: () => void;
}

const state = vi.hoisted(() => ({
  details: [] as ConversationDetail[],
  getCalls: 0,
  script: [] as Array<StreamEvent | { promise: Promise<void>; release: () => void }>,
  sendCalls: [] as Array<{ id: string; content: string; opts: Record<string, unknown> }>,
  undoBodies: [] as unknown[],
  undoResult: { draft: null, attachment_ids: [], attachments: [] } as UndoResult,
  fileChangesAnswer: { files: [] } as FileChanges,
  dismissed: [] as string[],
  cancelCalls: 0,
  sendFailure: null as Error | null,
  buffered: null as SendResult | null,
  reattaches: 0,
  /* Held answers: each GET takes the next (null answers at once). */
  getGates: [] as Array<Promise<void> | null>,
  availability: { available: true, reason: null } as Availability,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  const scripted = (): AsyncGenerator<StreamEvent, void, void> =>
    (async function* () {
      for (const item of state.script) {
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
        availability: async (): Promise<Availability> => structuredClone(state.availability),
        cancel: async () => {
          state.cancelCalls += 1;
          return { cancelled: true };
        },
        undoLast: async (_id: string, expected: unknown) => {
          state.undoBodies.push(structuredClone(expected));
          return structuredClone(state.undoResult);
        },
        fileChanges: async () => structuredClone(state.fileChangesAnswer),
      },
      mail: {
        ...actual.api.mail,
        dismiss: async (mailId: string) => {
          state.dismissed.push(mailId);
          return { id: mailId, state: "dismissed" };
        },
      },
    },
    reattachStream: () => {
      state.reattaches += 1;
      return state.buffered !== null ? (async function* () {})() : scripted();
    },
    sendMessage: ((id: string, content: string, opts: { stream: boolean }) => {
      state.sendCalls.push({ id, content, opts: { ...opts } });
      const failure = state.sendFailure;
      if (failure !== null) {
        if (opts.stream === false) return Promise.reject(failure);
        return (async function* () {
          throw failure;
        })();
      }
      if (opts.stream === false && state.buffered !== null) return Promise.resolve(structuredClone(state.buffered));
      return scripted();
    }) as unknown as typeof actual.sendMessage,
    saveDraft: vi.fn(async () => ({ draft: null, composer_prefs: null })),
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
import { reactive } from "./reactiveForTests.svelte";

function gate(): Gate {
  let release: () => void = () => {};
  const promise = new Promise<void>((resolve) => (release = resolve));
  return { promise, release };
}

function tool(name: string) {
  return { type: "function" as const, function: { name, description: "d", parameters: {} } };
}

function detail(overrides: Partial<ConversationDetail> = {}): ConversationDetail {
  return {
    id: "c1",
    endpoint_id: "e1",
    model: "test-model",
    title: "Planner",
    system_prompt_name: null,
    project_id: "p1",
    project_number: 2,
    created_at: "2026-09-30T00:00:00Z",
    updated_at: "2026-09-30T00:00:00Z",
    messages: [],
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
    tools: [tool("read_file"), tool("write_file"), tool("list_chats"), tool("send_message")],
    tools_changed: null,
    ...overrides,
  };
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

const RESEARCHER = { id: "c3", number: 3, title: "Researcher" };
const CRITIC = { id: "c4", number: 4, title: "Critic" };
const SCRIBE = { id: "c5", number: 5, title: "Scribe" };
const HERE = { id: "c1", number: 2, title: "Planner" };

/* A question from Researcher waiting here. */
function question(overrides: Partial<MailPiece> = {}): MailPiece {
  return {
    id: "q1",
    number: 12,
    kind: "request",
    state: "queued",
    hold: null,
    from: RESEARCHER,
    to: HERE,
    request_number: null,
    text: "Which plumber did we pick?",
    text_chars: 26,
    created_at: "2026-09-30T10:00:00Z",
    queued_at: "2026-09-30T10:00:01Z",
    ...overrides,
  };
}

/* This chat's answer to it, on its way back to Researcher. */
function answerTo(overrides: Partial<MailPiece> = {}): MailPiece {
  return question({
    id: "ans",
    number: 20,
    kind: "answer",
    from: HERE,
    to: RESEARCHER,
    request_number: 12,
    text: "Tuesday.",
    text_chars: 8,
    ...overrides,
  });
}

function conversation(id: string, number: number, title: string): Conversation {
  return {
    id,
    endpoint_id: "e1",
    model: "test-model",
    title,
    system_prompt_name: null,
    project_id: "p1",
    project_number: number,
    created_at: "2026-09-30T00:00:00Z",
    updated_at: "2026-09-30T00:00:00Z",
  };
}

const CHATS: Conversation[] = [
  conversation("c5", 5, "Scribe"),
  conversation("c4", 4, "Critic"),
  conversation("c3", 3, "Researcher"),
  conversation("c1", 2, "Planner"),
];

/* The stored turn a send answering q1 lands as. */
function answeredTurn(): Message[] {
  return [
    message({ id: "u2", role: "user", turn_id: "u2", mail: [question({ state: "answered" })], answers: [answerTo()] }),
    message({ id: "a2", role: "assistant", content: "Tuesday.", turn_id: "u2" }),
  ];
}

function done(): StreamEvent {
  return {
    type: "done",
    content: "Tuesday.",
    reasoning: null,
    finish_reason: "stop",
    prompt_tokens: null,
    turn_id: "u2",
    steps: 0,
  };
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

function sendButton(): HTMLButtonElement {
  return document.querySelector<HTMLButtonElement>("button.send")!;
}

function textarea(): HTMLTextAreaElement {
  return document.querySelector<HTMLTextAreaElement>(".composer textarea")!;
}

function type(value: string): void {
  textarea().value = value;
  textarea().dispatchEvent(new Event("input", { bubbles: true }));
}

function quietNotice(): string {
  return text(document.querySelector(".notice.quiet"));
}

function strip(): string {
  return text(document.querySelector(".answer-strip"));
}

function click(selector: string): void {
  document.querySelector<HTMLButtonElement>(selector)!.click();
}

let component: Record<string, unknown> | null = null;

function mountView(props: Record<string, unknown> = {}): void {
  component = mount(ChatView, {
    target: document.body,
    props: { id: "c1", onupdated: () => {}, chats: CHATS, ...props },
  });
}

const realConfirm = globalThis.confirm;
let asked: string[] = [];

beforeEach(() => {
  document.body.innerHTML = "";
  state.details = [];
  state.getCalls = 0;
  state.script = [];
  state.sendCalls = [];
  state.undoBodies = [];
  state.undoResult = { draft: null, attachment_ids: [], attachments: [] };
  state.fileChangesAnswer = { files: [] };
  state.dismissed = [];
  state.cancelCalls = 0;
  state.sendFailure = null;
  state.buffered = null;
  state.reattaches = 0;
  state.getGates = [];
  state.availability = { available: true, reason: null };
  vi.mocked(saveDraft).mockClear();
  asked = [];
  globalThis.confirm = (question?: string) => {
    asked.push(question ?? "");
    return true;
  };
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  globalThis.confirm = realConfirm;
});

describe("a question waiting here", () => {
  it("is a block above the composer, in the bottom column, before the waiting line; no number when alone", async () => {
    state.details = [detail({ inbox: [question()], waiting_mail: [question({ id: "w1", kind: "note" })] })];
    mountView();
    await until(() => document.querySelector(".inbox-item") !== null, "the block");
    const bottom = document.querySelector(".column.bottom")!;
    const block = document.querySelector(".inbox-item")!;
    expect(bottom.contains(block)).toBe(true);
    expect(block.compareDocumentPosition(document.querySelector(".waiting-mail")!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(text(block.querySelector(".mail-label"))).toBe("Question from Researcher");
    expect(text(block.querySelector(".mail-body"))).toBe("Which plumber did we pick?");
    expect([...block.querySelectorAll(".inbox-actions button")].map((el) => el.textContent)).toEqual([
      "Answer",
      "Answer with a note…",
      "Dismiss",
    ]);
    /* Titles only: no chat number, no question number. */
    expect(text(document.querySelector(".waiting-questions"))).not.toMatch(/#|12/);
  });

  it("where the model may change files, one sentence under what waits says replies will propose changes once these go, and describes every answering button; a model that can't says nothing", async () => {
    const HINT = "Once these go, replies in this chat propose file changes for you to apply. To have a chat change files directly, start a new chat; Compact doesn't change this.";
    const arrivedEntry = {
      request: question({ id: "r1", number: 9, state: "read", from: SCRIBE }),
      closing: [question({ id: "a1", number: 30, kind: "answer", from: CRITIC, to: HERE, request_number: 21 })],
      open: [],
    };
    const waiting = {
      inbox: [question(), question({ id: "q2", number: 13 }), question({ id: "q3", number: 14, from: CRITIC })],
      answering: [arrivedEntry],
      waiting_mail: [question({ id: "w1", kind: "note" }), question({ id: "w2", kind: "note", from: CRITIC })],
    };
    state.details = [detail(waiting)];
    mountView();
    await until(() => document.querySelectorAll(".inbox-item").length === 3, "the blocks");
    const said = [...document.querySelectorAll("p")].filter((node) => text(node) === HINT);
    expect(said).toHaveLength(1);
    const hint = said[0];
    expect(hint.closest(".questions-list, .waiting-mail")).toBeNull();
    const answering = [...document.querySelectorAll(".inbox-answer, .inbox-note, .arrived-send, .arrived-note, .waiting-send")];
    expect(answering).toHaveLength(9);
    expect(answering.every((node) => node.getAttribute("aria-describedby") === hint.id)).toBe(true);
    expect([...document.querySelectorAll(".inbox-dismiss, .dont-send")].some((node) => node.hasAttribute("aria-describedby"))).toBe(false);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    /* An answers-arrived line alone says it too; a dismissed question alone doesn't. */
    const alone: Array<[Partial<ConversationDetail>, number]> = [
      [{ answering: [arrivedEntry] }, 1],
      [{ inbox: [question({ state: "dismissed" })] }, 0],
    ];
    for (const [extra, count] of alone) {
      state.getCalls = 0;
      state.details = [detail(extra)];
      mountView();
      await until(() => document.querySelector(".arrived, .inbox-item") !== null, "the waiting area");
      expect([...document.querySelectorAll("p")].filter((node) => text(node) === HINT)).toHaveLength(count);
      unmount(component!);
      component = null;
      document.body.innerHTML = "";
    }
    /* Control: a model that can't change files. */
    state.getCalls = 0;
    state.details = [detail({ ...waiting, tools: [tool("read_file"), tool("list_chats")] })];
    mountView();
    await until(() => document.querySelector(".inbox-item") !== null, "the block");
    expect(document.querySelector(".relayed-hint")).toBeNull();
    expect(document.querySelector(".inbox-answer")?.hasAttribute("aria-describedby")).toBe(false);
  });

  it("a chat holding another chat's words says so once, with or without anything waiting; without them and with nothing waiting, nothing is said", async () => {
    const CONTEXT = "Replies in this chat propose file changes for you to apply, because it holds messages from other chats. To have a chat change files directly, start a new chat; Compact doesn't change this.";
    const SOON = "Once these go, replies in this chat propose file changes for you to apply. To have a chat change files directly, start a new chat; Compact doesn't change this.";
    const SHORT = "Replies here will propose file changes for you to apply.";
    /* One line, and the whole hint under its "Why?". */
    const hints = () =>
      [...document.querySelectorAll(".relayed-hint")].map((node) => {
        expect(text(node.querySelector(".hint-line"))).toBe(SHORT);
        expect(text(node.querySelector("details summary"))).toBe("Why?");
        return text(node.querySelector("details p"));
      });
    const cases: Array<[Partial<ConversationDetail>, string[]]> = [
      [{ relayed_context: true }, [CONTEXT]],
      [{ relayed_context: true, waiting_mail: [question({ id: "w1", kind: "note" })] }, [CONTEXT]],
      [{ relayed_context: false, waiting_mail: [question({ id: "w1", kind: "note" })] }, [SOON]],
      [{ relayed_context: false }, []],
      [{}, []],
      /* A model that can't change files: never. */
      [{ relayed_context: true, tools: [tool("read_file"), tool("list_chats")] }, []],
    ];
    for (const [extra, expected] of cases) {
      state.getCalls = 0;
      state.details = [detail(extra)];
      mountView();
      await until(() => textarea() !== null && state.getCalls > 0, "the chat");
      /* The same wait for every case: the ones that say it are the control. */
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(hints(), JSON.stringify(extra)).toEqual(expected);
      if (expected.length > 0 && (extra.waiting_mail ?? []).length > 0) {
        const hint = document.querySelector(".relayed-hint details p")!;
        expect(document.querySelector(".waiting-send")?.getAttribute("aria-describedby")).toBe(hint.id);
      }
      unmount(component!);
      component = null;
      document.body.innerHTML = "";
    }
  });

  it("the questions, the waiting messages and the hint scroll together in one stack above the composer", async () => {
    state.details = [
      detail({
        relayed_context: true,
        inbox: [question()],
        waiting_mail: [question({ id: "w1", kind: "note" })],
      }),
    ];
    mountView();
    await until(() => document.querySelector(".inbox-item") !== null && document.querySelector(".waiting-mail") !== null, "what waits");
    const stacks = document.querySelectorAll(".waiting-stack");
    expect(stacks).toHaveLength(1);
    for (const selector of [".waiting-questions", ".waiting-mail", ".relayed-hint"]) {
      expect(document.querySelector(selector)?.parentElement, selector).toBe(stacks[0]);
    }
    expect(stacks[0].closest(".scroll-wrap")).toBeNull();
  });

  it("two questions from one chat are numbered; one from another chat is not", async () => {
    state.details = [
      detail({
        inbox: [
          question(),
          question({ id: "q2", number: 14, queued_at: "2026-09-30T10:00:02Z" }),
          question({ id: "q3", number: 15, from: CRITIC, queued_at: "2026-09-30T10:00:03Z" }),
        ],
      }),
    ];
    mountView();
    await until(() => document.querySelectorAll(".inbox-item").length === 3, "the blocks");
    expect([...document.querySelectorAll(".inbox-item .mail-label")].map(text)).toEqual([
      "Question 12 from Researcher",
      "Question 14 from Researcher",
      "Question from Critic",
    ]);
  });

  it("Answer: nothing typed goes, carrying it; what is typed stays and is saved again; the answer's line after", async () => {
    const g = gate();
    state.details = [
      detail({ inbox: [question()], draft: "My own words" }),
      detail({ messages: answeredTurn(), inbox: [], draft: null }),
    ];
    state.script = [{ type: "content", text: "Tuesday." }, g, done()];
    const routes: unknown[] = [];
    mountView({ onnavigate: (route: unknown) => routes.push(route) });
    await until(() => document.querySelector(".inbox-answer") !== null, "the block");
    expect(textarea().value).toBe("My own words");
    click(".inbox-answer");
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0].content).toBe("");
    expect(state.sendCalls[0].opts.carry).toEqual(["q1"]);
    expect(state.sendCalls[0].opts.attachment_ids).toEqual([]);
    /* The composer keeps its text; the block waits out the send; the
     * pending bubble draws the question it carries. */
    expect(textarea().value).toBe("My own words");
    await until(() => document.querySelectorAll(".user-msg").length === 1, "the pending bubble");
    expect(document.querySelector(".inbox-item")).toBeNull();
    const pending = document.querySelector(".user-msg")!;
    expect(text(pending.querySelector(".mail-label"))).toBe("Question from Researcher");
    expect(pending.querySelector(".user-text")).toBeNull();
    g.release();
    await until(() => document.querySelector(".answered-line") !== null, "the line under the answer");
    expect(text(document.querySelector(".answered-line"))).toBe("Sent to Researcher as its answer · Open Researcher");
    const open = document.querySelector<HTMLAnchorElement>(".answered-open")!;
    expect(open.getAttribute("href")).toBe("/c/c3");
    open.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(routes).toEqual([{ kind: "chat", id: "c3" }]);
    expect(document.querySelector(".inbox-item")).toBeNull();
    expect(textarea().value).toBe("My own words");
    /* The server is told to leave its copy alone. */
    expect(state.sendCalls[0].opts.keep_draft).toBe(true);
    expect(state.sendCalls[0].opts).not.toHaveProperty("draft_seen");
  });

  it("Answer: what is typed while the reply runs is saved at once on leaving, never lost with the page", async () => {
    const g = gate();
    state.details = [detail({ inbox: [question()], draft: "My own words" })];
    state.script = [{ type: "content", text: "Tuesday." }, g, done()];
    mountView();
    await until(() => document.querySelector(".inbox-answer") !== null, "the block");
    click(".inbox-answer");
    await until(() => state.sendCalls.length === 1, "the send");
    vi.mocked(saveDraft).mockClear();
    type("My own words, and more");
    await tick();
    unmount(component!);
    component = null;
    expect(vi.mocked(saveDraft).mock.calls.map((call) => call[1])).toEqual(["My own words, and more"]);
    g.release();
  });

  it("control: a plain Send clears the server's draft itself, and leaving saves nothing over it", async () => {
    const g = gate();
    state.details = [detail({ draft: "hello" })];
    state.script = [{ type: "content", text: "Hi." }, g, done()];
    mountView();
    await until(() => document.querySelector("textarea") !== null && !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0].opts).not.toHaveProperty("keep_draft");
    expect(state.sendCalls[0].opts.draft_seen).toBe("hello");
    vi.mocked(saveDraft).mockClear();
    unmount(component!);
    component = null;
    expect(saveDraft).not.toHaveBeenCalled();
    g.release();
  });

  it("a send waiting on the draft's save goes to the chat it was written in, whatever is opened meanwhile", async () => {
    state.details = [detail({})];
    state.script = [done()];
    const props = reactive({ id: "c1", onupdated: () => {}, chats: CHATS });
    component = mount(ChatView, { target: document.body, props });
    await until(() => document.querySelector("textarea") !== null, "the composer");
    let landed: () => void = () => {};
    vi.mocked(saveDraft).mockImplementationOnce(() => new Promise<void>((resolve) => (landed = resolve)) as never);
    type("a secret");
    await until(() => vi.mocked(saveDraft).mock.calls.some((call) => call[1] === "a secret"), "the save", 3000);
    sendButton().click();
    await tick();
    expect(state.sendCalls.length).toBe(0);
    props.id = "c2";
    flushSync();
    landed();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0].id).toBe("c1");
  });

  it("control: a plain Send never carries a question waiting here, and the block stays (its choices held)", async () => {
    const g = gate();
    state.details = [detail({ inbox: [question()] })];
    state.script = [{ type: "content", text: "Hi." }, g, done()];
    mountView();
    await until(() => document.querySelector(".inbox-item") !== null, "the block");
    type("hello");
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0].opts.carry ?? []).toEqual([]);
    expect(document.querySelector(".inbox-item")).not.toBeNull();
    expect(document.querySelector(".inbox-answer")?.getAttribute("aria-disabled")).toBe("true");
    click(".inbox-answer");
    click(".inbox-note");
    expect(state.sendCalls).toHaveLength(1);
    expect(document.querySelector(".answer-strip")).toBeNull();
    g.release();
  });

  it("Answer with a note…: a strip over the composer, focus there; the typed message carries it; Cancel undoes the strip", async () => {
    const g = gate();
    state.details = [detail({ inbox: [question()] }), detail({ messages: answeredTurn(), inbox: [] })];
    state.script = [{ type: "content", text: "Tuesday." }, g, done()];
    mountView();
    await until(() => document.querySelector(".inbox-note") !== null, "the block");
    click(".inbox-note");
    await until(() => strip() !== "", "the strip");
    expect(strip()).toBe("Your next message answers Researcher's question Cancel");
    await until(() => document.activeElement === textarea(), "focus in the composer");
    /* The strip sits right over the composer; it is not a second one. */
    expect(document.querySelectorAll(".composer textarea")).toHaveLength(1);
    expect(document.querySelector(".answer-strip textarea, .answer-strip input")).toBeNull();
    /* With the strip up, Send goes even with nothing typed. */
    expect(sendButton().disabled).toBe(false);
    type("Tuesday works, the one with the van.");
    sendButton().click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0].content).toBe("Tuesday works, the one with the van.");
    expect(state.sendCalls[0].opts.carry).toEqual(["q1"]);
    expect(document.querySelector(".answer-strip")).toBeNull();
    g.release();
    await until(() => document.querySelector(".answered-line") !== null, "landed");
    expect(document.querySelector(".answer-strip")).toBeNull();
  });

  it("Send now on what waits leaves a strip for a question alone, and the text under it", async () => {
    const g = gate();
    state.details = [
      detail({ inbox: [question()], waiting_mail: [question({ id: "w1", kind: "note", from: CRITIC })] }),
      detail({ inbox: [question()], waiting_mail: [] }),
    ];
    state.script = [{ type: "content", text: "Noted." }, g, done()];
    mountView();
    await until(() => document.querySelector(".inbox-note") !== null, "the block");
    click(".inbox-note");
    await until(() => strip() !== "", "the strip");
    type("My note");
    click(".waiting-send");
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]).toMatchObject({ content: "", opts: { carry: [] } });
    expect(strip()).toBe("Your next message answers Researcher's question Cancel");
    g.release();
    await until(() => state.getCalls >= 2, "landed");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(strip()).toBe("Your next message answers Researcher's question Cancel");
    expect(textarea().value).toBe("My note");
  });

  it("after Answer's reply, focus dropped with its button goes to the composer; focus moved elsewhere stays", async () => {
    const g = gate();
    state.details = [detail({ inbox: [question()] }), detail({ messages: answeredTurn(), inbox: [] })];
    state.script = [{ type: "content", text: "Tuesday." }, g, done()];
    mountView();
    await until(() => document.querySelector(".inbox-answer") !== null, "the block");
    click(".inbox-answer");
    await until(() => state.sendCalls.length === 1, "the send");
    g.release();
    await until(() => document.querySelector(".answered-line") !== null, "landed");
    await until(() => document.activeElement === textarea(), "focus in the composer");
    /* Control: the reader moved on meanwhile. */
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    const g2 = gate();
    state.getCalls = 0;
    state.sendCalls = [];
    state.script = [{ type: "content", text: "Tuesday." }, g2, done()];
    const outside = document.createElement("button");
    mountView();
    await until(() => document.querySelector(".inbox-answer") !== null, "the block");
    document.body.append(outside);
    click(".inbox-answer");
    await until(() => state.sendCalls.length === 1, "the send");
    outside.focus();
    g2.release();
    await until(() => document.querySelector(".answered-line") !== null, "landed");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.activeElement).toBe(outside);
  });

  it("control: Cancel takes the strip down, and the next send carries nothing", async () => {
    state.details = [detail({ inbox: [question()] })];
    state.script = [done()];
    mountView();
    await until(() => document.querySelector(".inbox-note") !== null, "the block");
    click(".inbox-note");
    await until(() => strip() !== "", "the strip");
    click(".answer-cancel");
    await until(() => document.querySelector(".answer-strip") === null, "the strip gone");
    await until(() => document.activeElement === textarea(), "focus in the composer");
    expect(sendButton().disabled).toBe(true);
    type("hello");
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0].opts.carry ?? []).toEqual([]);
  });

  it("an answer with a note taken back: Stop says the question waits again; its text and its strip come back", async () => {
    const g = gate();
    state.details = [detail({ inbox: [question()] }), detail({ inbox: [question({ hold: "returned" })] })];
    state.script = [
      { type: "content", text: "Working" },
      g,
      { type: "cancelled", draft: "Tuesday works", steps: 0 },
    ];
    mountView();
    await until(() => document.querySelector(".inbox-note") !== null, "the block");
    click(".inbox-note");
    await until(() => strip() !== "", "the strip");
    type("Tuesday works");
    sendButton().click();
    await until(() => document.querySelector("button.send.cancel") !== null, "Stop");
    click("button.send.cancel");
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe(
      "Stop this reply? It will be discarded and your message returned to the composer. Researcher's question will wait here again.",
    );
    await until(() => state.cancelCalls === 1, "the stop");
    g.release();
    await until(() => strip() !== "", "the strip back");
    expect(strip()).toBe("Your next message answers Researcher's question Cancel");
    expect(textarea().value).toBe("Tuesday works");
    expect(text(document.querySelector(".inbox-tag"))).toBe(
      "Waiting again: the reply answering it was stopped or undone",
    );
  });

  it("Answer's Stop: nothing typed goes back, and the question waits again", async () => {
    const g = gate();
    state.details = [detail({ inbox: [question()] }), detail({ inbox: [question({ hold: "returned" })] })];
    state.script = [{ type: "content", text: "Working" }, g, { type: "cancelled", draft: "", steps: 0 }];
    mountView();
    await until(() => document.querySelector(".inbox-answer") !== null, "the block");
    click(".inbox-answer");
    await until(() => document.querySelector("button.send.cancel") !== null, "Stop");
    click("button.send.cancel");
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe("Stop this reply? It will be discarded. Researcher's question will wait here again.");
    g.release();
    await until(() => document.querySelector(".inbox-tag") !== null, "back, marked");
    expect(document.querySelector(".answer-strip")).toBeNull();
    expect(textarea().value).toBe("");
  });

  it("Dismiss asks, naming the asker; the question stays marked, even when a refetch no longer serves it", async () => {
    state.details = [
      detail({ inbox: [question()], waiting_mail: [question({ id: "w1", kind: "note", from: CRITIC })] }),
      detail({ inbox: [], waiting_mail: [] }),
    ];
    mountView();
    await until(() => document.querySelector(".inbox-dismiss") !== null, "the block");
    click(".inbox-dismiss");
    await until(() => state.dismissed.length === 1, "dismissed");
    expect(asked).toEqual(["Dismiss Researcher's question? Researcher will be told no answer will come."]);
    expect(state.dismissed).toEqual(["q1"]);
    await until(() => document.querySelector(".inbox-tag") !== null, "marked");
    expect(text(document.querySelector(".inbox-tag"))).toBe("Dismissed: Researcher is told no answer will come");
    expect(document.querySelector(".inbox-actions")).toBeNull();
    /* A Don't send refetches what waits; the server no longer lists it. */
    click(".waiting-toggle");
    await until(() => document.querySelector(".dont-send") !== null, "the list");
    click(".dont-send");
    await until(() => state.getCalls >= 2, "the refetch");
    await until(() => document.querySelector(".waiting-line") === null, "the note gone");
    expect(text(document.querySelector(".inbox-item .mail-label"))).toBe("Question from Researcher");
    expect(text(document.querySelector(".inbox-tag"))).toBe("Dismissed: Researcher is told no answer will come");
  });

  it("a question that no longer waited: its own words, the typed note back; no strip for it", async () => {
    state.details = [detail({ inbox: [question()] }), detail({ inbox: [] })];
    state.script = [
      {
        type: "error",
        error: "request_unavailable",
        status: null,
        code: null,
        detail: "the question it answers no longer waits",
        draft: "Tuesday works",
        steps: 0,
      },
    ];
    mountView();
    await until(() => document.querySelector(".inbox-note") !== null, "the block");
    click(".inbox-note");
    await until(() => strip() !== "", "the strip");
    type("Tuesday works");
    sendButton().click();
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe("That question was withdrawn or already answered. ×");
    expect(textarea().value).toBe("Tuesday works");
    await until(() => document.querySelector(".inbox-item") === null, "the refetch");
    expect(document.querySelector(".answer-strip")).toBeNull();
    expect(document.querySelector(".notice:not(.quiet)")).toBeNull();
  });

  it("the buffered twin (409 request_unavailable): said the same way, never taken for a reply running elsewhere", async () => {
    state.details = [
      detail({ inbox: [question()], composer_prefs: { streaming: false } }),
      detail({ inbox: [], composer_prefs: { streaming: false } }),
    ];
    state.sendFailure = new ApiError(409, { error: "request_unavailable" }, { detail: { error: "request_unavailable" } });
    mountView();
    await until(() => document.querySelector(".inbox-answer") !== null, "the block");
    click(".inbox-answer");
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe("That question was withdrawn or already answered. ×");
    await until(() => document.querySelector(".inbox-item") === null, "the refetch");
    const reattachesThen = state.reattaches;
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(state.reattaches).toBe(reattachesThen);
    expect(document.querySelector(".generating")).toBeNull();
  });

  it("a buffered answer lands without the question coming back; what waits is asked afresh", async () => {
    const [user, reply] = answeredTurn();
    state.details = [
      detail({ inbox: [question()], composer_prefs: { streaming: false } }),
      detail({ messages: answeredTurn(), inbox: [], composer_prefs: { streaming: false } }),
    ];
    state.buffered = {
      user_message: user,
      assistant_message: { ...reply, finish_reason: "stop" },
      notices: [],
      turn_id: "u2",
    };
    const refetch = gate();
    state.getGates = [null, refetch.promise];
    mountView();
    await until(() => document.querySelector(".inbox-answer") !== null, "the block");
    click(".inbox-answer");
    await until(() => document.querySelector(".answered-line") !== null, "landed");
    /* The refetch is held: the question it answered is not offered meanwhile. */
    await until(() => state.getCalls >= 2, "asked afresh");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector(".inbox-item")).toBeNull();
    refetch.release();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector(".inbox-item")).toBeNull();
    expect(text(document.querySelector(".answered-line"))).toBe("Sent to Researcher as its answer · Open Researcher");
  });

  it("Open and answer: a chat opened with a question to answer sends the Answer; one no longer waiting says so", async () => {
    state.details = [detail({ inbox: [question()] })];
    state.script = [done()];
    mountView({ pendingAnswer: "q1" });
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0].content).toBe("");
    expect(state.sendCalls[0].opts.carry).toEqual(["q1"]);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.sendCalls = [];
    state.getCalls = 0;
    state.details = [detail({ inbox: [] })];
    mountView({ pendingAnswer: "q9" });
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe("That question was withdrawn or already answered. ×");
    expect(state.sendCalls).toEqual([]);
  });
});

describe("a question this chat is answering, and answers waiting", () => {
  function answering(overrides: Partial<AnsweringRequest> = {}): AnsweringRequest {
    return {
      request: question({ id: "r1", number: 9, state: "read", from: SCRIBE }),
      closing: [question({ id: "a1", number: 30, kind: "answer", from: CRITIC, to: HERE, request_number: 21, text: "Use Tuesday." })],
      open: [],
      ...overrides,
    };
  }

  it("the answers have arrived: Send now carries the question it continues, with nothing typed", async () => {
    const g = gate();
    state.details = [detail({ answering: [answering()], draft: "Mine" }), detail({})];
    state.script = [{ type: "content", text: "Done." }, g, done()];
    mountView();
    await until(() => document.querySelector(".arrived") !== null, "the line");
    expect(text(document.querySelector(".arrived-line"))).toBe(
      "The answer this chat asked for has arrived. The reply you send with it goes to Scribe as its answer.",
    );
    click(".arrived-send");
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0].content).toBe("");
    expect(state.sendCalls[0].opts.carry).toEqual(["r1"]);
    expect(textarea().value).toBe("Mine");
    await until(() => document.querySelectorAll(".user-msg").length === 1, "the pending bubble");
    expect(text(document.querySelector(".user-msg .mail-label"))).toBe("Answer from Critic");
    expect(document.querySelector(".arrived")).toBeNull();
    g.release();
  });

  it("Answer with a note… on that line raises the strip; the typed message carries the question", async () => {
    state.details = [detail({ answering: [answering()] })];
    state.script = [done()];
    mountView();
    await until(() => document.querySelector(".arrived-note") !== null, "the line");
    click(".arrived-note");
    await until(() => strip() !== "", "the strip");
    expect(strip()).toBe("Your next message answers Scribe's question Cancel");
    type("Go with Tuesday.");
    sendButton().click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0]).toMatchObject({ content: "Go with Tuesday.", opts: { carry: ["r1"] } });
  });

  it("answers waiting here name who answered; Send now sends what waits with nothing typed and no question", async () => {
    const g = gate();
    const answer = question({ id: "w1", number: 22, kind: "answer", from: RESEARCHER, to: HERE, request_number: 7 });
    state.details = [detail({ waiting_mail: [answer], draft: "Mine" }), detail({})];
    state.script = [{ type: "content", text: "Thanks." }, g, done()];
    mountView();
    await until(() => document.querySelector(".waiting-line") !== null, "the line");
    expect(text(document.querySelector(".waiting-line"))).toBe(
      "Researcher answered; the answer goes with your next message Show Send now",
    );
    /* A second press as the first goes out does nothing. */
    const button = document.querySelector<HTMLButtonElement>(".waiting-send")!;
    button.click();
    button.click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0].content).toBe("");
    expect(state.sendCalls[0].opts.carry ?? []).toEqual([]);
    expect(textarea().value).toBe("Mine");
    /* The line waits out the send. */
    expect(document.querySelector(".waiting-line")).toBeNull();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(state.sendCalls).toHaveLength(1);
    g.release();
  });
});

describe("the line under an answering reply", () => {
  it("where each answer went; a question still waiting on answers says so; a plain reply has none", async () => {
    state.details = [
      detail({
        messages: [
          ...answeredTurn(),
          message({
            id: "u3",
            role: "user",
            turn_id: "u3",
            mail: [question({ id: "q5", number: 25, state: "read", from: CRITIC })],
          }),
          message({ id: "a3", role: "assistant", content: "I asked Scribe first.", turn_id: "u3" }),
          message({ id: "u4", role: "user", content: "Thanks", turn_id: "u4" }),
          message({ id: "a4", role: "assistant", content: "Welcome.", turn_id: "u4" }),
          /* Send now on what arrived for Scribe's question, which asked again. */
          message({
            id: "u5",
            role: "user",
            turn_id: "u5",
            mail: [question({ id: "c9", number: 40, kind: "answer", from: CRITIC, request_number: 33 })],
            left_waiting: [question({ id: "r7", number: 7, state: "read", from: SCRIBE })],
          }),
          message({ id: "a5", role: "assistant", content: "One more thing to check.", turn_id: "u5" }),
        ],
      }),
    ];
    mountView();
    await until(() => document.querySelectorAll(".answered-line").length === 3, "the lines");
    const at = (id: string) => text(document.querySelector(`[data-message-id="${id}"] .answered-lines`));
    expect(at("a2")).toBe("Sent to Researcher as its answer · Open Researcher");
    expect(at("a3")).toBe("Critic's question waits for the answers this reply asked for · Open Critic");
    expect(at("a5")).toBe("Scribe's question waits for the answers this reply asked for · Open Scribe");
    expect(document.querySelector('[data-message-id="a4"] .answered-lines')).toBeNull();
  });
});

describe("Undo of an answering turn", () => {
  it("says its answer won't be sent and the question will wait here again, and sends the digest", async () => {
    state.details = [detail({ messages: answeredTurn() })];
    state.fileChangesAnswer = {
      files: [],
      mail: { withdrawn: [answerTo({ request_id: "q1" })], kept: [], returned: [], answered: [question({ state: "answered" })], replies: [] },
      mail_digest: "m-digest",
    };
    mountView();
    await until(() => document.querySelector("button.undo") !== null, "Undo");
    click("button.undo");
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe("Remove this reply? Its answer to Researcher won't be sent. Researcher's question will wait here again.");
    await until(() => state.undoBodies.length === 1, "the undo");
    expect(state.undoBodies[0]).toMatchObject({ user_id: "u2", reply_id: "a2", mail: "m-digest" });
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toContain("Its answer to Researcher won't be sent. Researcher's question waits here again.");
  });

  it("a Send now's answers wait with the question they came for, not for the next message; its reminder is never named", async () => {
    const scribe = question({ id: "r7", number: 7, state: "answered", from: SCRIBE });
    const reply = (id: string, overrides: Partial<MailPiece> = {}) =>
      question({ id, number: 40, kind: "answer", state: "read", from: CRITIC, to: HERE, request_number: 30, ...overrides });
    state.details = [
      detail({
        messages: [
          message({ id: "u2", role: "user", turn_id: "u2", mail: [reply("c9")], answers: [answerTo({ id: "ans7", to: SCRIBE, request_id: "r7", request_number: 7 })] }),
          message({ id: "a2", role: "assistant", content: "Tuesday.", turn_id: "u2" }),
        ],
      }),
    ];
    state.fileChangesAnswer = {
      files: [],
      mail: {
        withdrawn: [answerTo({ id: "ans7", to: SCRIBE, request_id: "r7", request_number: 7 })],
        kept: [],
        returned: [
          reply("c9", { closing_for: { id: "r7", number: 7, from: SCRIBE } }),
          question({ id: "rem", number: 41, kind: "notice", state: "read", from: null, about: SCRIBE, reason: "reminder" }),
        ],
        answered: [scribe],
        replies: [],
      },
      mail_digest: "m-digest",
    };
    mountView();
    await until(() => document.querySelector("button.undo") !== null, "Undo");
    click("button.undo");
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe(
      "Remove this reply? Its answer to Scribe won't be sent. Scribe's question will wait here again. The answer from Critic that came with your message will wait with Scribe's question again.",
    );
    expect(asked[0]).not.toMatch(/next message|another chat/);
  });

  it("unmarked by the server, answers that closed a question still waiting are known from the transcript, in the question and the notice", async () => {
    const waiting = question({ id: "r7", number: 7, state: "read", from: SCRIBE });
    const call = (id: string) => [{ id, name: "send_message", arguments: '{"to":"#4","text":"And?","wants_reply":true}' }];
    const closingAnswer = question({ id: "c9", number: 40, kind: "answer", state: "read", from: CRITIC, to: HERE, request_id: "s30", request_number: 30 });
    const again = question({ id: "s31", number: 31, state: "queued", from: HERE, to: CRITIC });
    state.details = [
      detail({
        messages: [
          message({ id: "u1", role: "user", turn_id: "u1", mail: [waiting], left_waiting: [waiting] }),
          message({ id: "s1", role: "assistant", turn_id: "u1", tool_calls: call("k1") }),
          message({ id: "t1", role: "tool", turn_id: "u1", tool_call_id: "k1", tool_name: "send_message", sent: question({ id: "s30", number: 30, state: "answered", from: HERE, to: CRITIC }) }),
          message({ id: "a1", role: "assistant", content: "I asked Critic.", turn_id: "u1" }),
          /* Send now on what arrived, which asked Critic again. */
          message({ id: "u3", role: "user", turn_id: "u3", mail: [closingAnswer], left_waiting: [waiting] }),
          message({ id: "s3", role: "assistant", turn_id: "u3", tool_calls: call("k3") }),
          message({ id: "t3", role: "tool", turn_id: "u3", tool_call_id: "k3", tool_name: "send_message", sent: again }),
          message({ id: "a3", role: "assistant", content: "One more thing.", turn_id: "u3" }),
        ],
      }),
    ];
    state.fileChangesAnswer = {
      files: [],
      mail: { withdrawn: [again], kept: [], returned: [closingAnswer], answered: [], replies: [] },
      mail_digest: "m-digest",
    };
    mountView();
    await until(() => document.querySelector("button.undo") !== null, "Undo");
    click("button.undo");
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe(
      "Remove this reply? Its question to Critic won't be sent. The answer from Critic that came with your message will wait with Scribe's question again.",
    );
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toContain("The answer from Critic that came with your message waits with Scribe's question again.");
  });
});

describe("focus, the strip and the model's availability", () => {
  function answeringEntry(): AnsweringRequest {
    return {
      request: question({ id: "r1", number: 9, state: "read", from: SCRIBE }),
      closing: [question({ id: "a1", number: 30, kind: "answer", from: CRITIC, to: HERE, request_number: 21 })],
      open: [],
    };
  }

  function stopButton(): HTMLButtonElement | null {
    return document.querySelector<HTMLButtonElement>("button.send.cancel");
  }

  const pressed: Array<[string, string, Partial<ConversationDetail>]> = [
    ["Answer", ".inbox-answer", { inbox: [question()] }],
    ["Send now on the answers-arrived line", ".arrived-send", { answering: [answeringEntry()] }],
    ["Send now on the waiting line", ".waiting-send", { waiting_mail: [question({ id: "w1", kind: "note", from: CRITIC })] }],
  ];
  for (const [what, selector, extra] of pressed) {
    it(`${what} pressed with focus on it: focus goes to Stop while the reply runs, then to the composer`, async () => {
      const g = gate();
      state.details = [detail(extra), detail({ messages: answeredTurn() })];
      state.script = [{ type: "content", text: "Tuesday." }, g, done()];
      mountView();
      await until(() => document.querySelector(selector) !== null, "the button");
      const button = document.querySelector<HTMLButtonElement>(selector)!;
      button.focus();
      button.click();
      await until(() => state.sendCalls.length === 1, "the send");
      await until(() => stopButton() !== null && document.activeElement === stopButton(), "focus on Stop");
      g.release();
      await until(() => document.activeElement === textarea(), "focus in the composer");
    });
  }

  it("control: focus elsewhere when Answer is pressed stays there while the reply runs", async () => {
    const g = gate();
    state.details = [detail({ inbox: [question()] }), detail({ messages: answeredTurn() })];
    state.script = [{ type: "content", text: "Tuesday." }, g, done()];
    mountView();
    await until(() => document.querySelector(".inbox-answer") !== null, "the block");
    const outside = document.createElement("button");
    document.body.append(outside);
    outside.focus();
    click(".inbox-answer");
    await until(() => stopButton() !== null, "Stop");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.activeElement).toBe(outside);
    g.release();
  });

  it("the strip describes the composer and is voiced by a region already there; its Cancel says what it cancels", async () => {
    state.details = [detail({ inbox: [question()] })];
    mountView();
    await until(() => document.querySelector(".inbox-note") !== null, "the block");
    const live = [...document.querySelectorAll(".column.bottom [aria-live='polite']")].find(
      (node) => !node.closest(".waiting-questions, .waiting-mail"),
    );
    expect(live).toBeDefined();
    expect(text(live)).toBe("");
    expect(textarea().hasAttribute("aria-describedby")).toBe(false);
    click(".inbox-note");
    await until(() => strip() !== "", "the strip");
    /* The same region, now saying it. */
    expect(live!.isConnected).toBe(true);
    expect(text(live)).toBe("Your next message answers Researcher's question");
    expect(document.querySelector(".answer-strip")?.hasAttribute("role")).toBe(false);
    const described = document.getElementById(textarea().getAttribute("aria-describedby") ?? "");
    expect(text(described)).toBe("Your next message answers Researcher's question");
    expect(document.querySelector(".answer-strip")!.contains(described)).toBe(true);
    const cancel = document.querySelector<HTMLButtonElement>(".answer-cancel")!;
    expect(cancel.getAttribute("aria-label")).toBe("Cancel answering Researcher's question");
    expect(cancel.getAttribute("aria-label")!.startsWith(cancel.textContent!.trim())).toBe(true);
    cancel.click();
    await until(() => document.querySelector(".answer-strip") === null, "the strip gone");
    expect(textarea().hasAttribute("aria-describedby")).toBe(false);
    expect(text(live)).toBe("");
  });

  it("the strip goes when its question is dismissed here", async () => {
    state.details = [detail({ inbox: [question()] })];
    mountView();
    await until(() => document.querySelector(".inbox-note") !== null, "the block");
    click(".inbox-note");
    await until(() => strip() !== "", "the strip");
    click(".inbox-dismiss");
    await until(() => state.dismissed.length === 1, "dismissed");
    await until(() => document.querySelector(".inbox-tag") !== null, "marked");
    expect(document.querySelector(".answer-strip")).toBeNull();
    expect(textarea().hasAttribute("aria-describedby")).toBe(false);
  });

  it("the strip goes when a refetch no longer offers its question", async () => {
    state.details = [
      detail({ inbox: [question()], waiting_mail: [question({ id: "w1", kind: "note", from: CRITIC })] }),
      detail({ inbox: [], waiting_mail: [] }),
    ];
    mountView();
    await until(() => document.querySelector(".inbox-note") !== null, "the block");
    click(".inbox-note");
    await until(() => strip() !== "", "the strip");
    click(".waiting-toggle");
    await until(() => document.querySelector(".dont-send") !== null, "the list");
    click(".dont-send");
    await until(() => state.getCalls >= 2, "the refetch");
    await until(() => document.querySelector(".answer-strip") === null, "the strip gone");
    expect(document.querySelector(".inbox-item")).toBeNull();
  });

  it("while the chat's model is unavailable every answering choice is aria-disabled and does nothing", async () => {
    state.availability = { available: false, reason: "model_disabled" };
    state.details = [
      detail({
        inbox: [question()],
        answering: [answeringEntry()],
        waiting_mail: [question({ id: "w1", kind: "note", from: CRITIC })],
      }),
    ];
    mountView();
    await until(() => document.querySelector(".banner") !== null, "the banner");
    for (const selector of [".inbox-answer", ".inbox-note", ".arrived-send", ".arrived-note", ".waiting-send"]) {
      const button = document.querySelector<HTMLButtonElement>(selector)!;
      expect(button.getAttribute("aria-disabled"), selector).toBe("true");
      button.click();
    }
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(state.sendCalls).toEqual([]);
    expect(document.querySelector(".answer-strip")).toBeNull();
    /* Control: Dismiss needs no model. */
    expect(document.querySelector(".inbox-dismiss")?.getAttribute("aria-disabled")).toBeNull();
  });
});

describe("a dismissed question, Open and answer, and what doesn't fit", () => {
  it("a question dismissed here stays marked until this chat's next message lands, then goes", async () => {
    state.details = [
      detail({ inbox: [question()] }),
      detail({
        inbox: [],
        messages: [
          message({ id: "u2", role: "user", content: "hello", turn_id: "u2" }),
          message({ id: "a2", role: "assistant", content: "Tuesday.", turn_id: "u2" }),
        ],
      }),
    ];
    state.script = [done()];
    mountView();
    await until(() => document.querySelector(".inbox-dismiss") !== null, "the block");
    click(".inbox-dismiss");
    await until(() => document.querySelector(".inbox-tag") !== null, "marked");
    type("hello");
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => document.querySelectorAll(".user-msg").length === 1 && state.getCalls >= 2, "landed");
    await until(() => document.querySelector(".inbox-item") === null, "the dismissed question gone");
  });

  it("Open and answer onto a chat already replying sends nothing and says the question waits to be answered", async () => {
    const g = gate();
    state.details = [
      detail({
        inbox: [question()],
        generating: true,
        generating_since: "2026-09-30T10:00:00Z",
        messages: [message({ id: "u2", role: "user", content: "Busy", turn_id: "u2" })],
      }),
      detail({ inbox: [question()] }),
    ];
    state.script = [{ type: "content", text: "Working" }, g, done()];
    mountView({ pendingAnswer: "q1" });
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe(
      "This chat was already replying, so Researcher's question wasn't answered. Answer it here once the reply ends. ×",
    );
    expect(state.sendCalls).toEqual([]);
    g.release();
    await until(() => document.querySelector(".generating") === null && state.getCalls >= 2, "the reply ended");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(state.sendCalls).toEqual([]);
    expect(document.querySelector(".inbox-answer")?.getAttribute("aria-disabled")).toBeNull();
  });

  it("Open and answer on a question no longer answerable (dismissed meanwhile) sends nothing", async () => {
    state.details = [detail({ inbox: [question({ state: "dismissed" })] })];
    mountView({ pendingAnswer: "q1" });
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe("That question was withdrawn or already answered. ×");
    expect(state.sendCalls).toEqual([]);
  });

  it("what a question needs doesn't fit (422 mail_does_not_fit, answering): worded as that question, with Compact", async () => {
    state.details = [
      detail({
        inbox: [question()],
        answering: [
          {
            request: question({ id: "r1", number: 9, state: "read", from: SCRIBE }),
            closing: [question({ id: "a1", number: 30, kind: "answer", from: CRITIC, to: HERE, request_number: 21 })],
            open: [],
          },
        ],
      }),
    ];
    const refusal = { error: "mail_does_not_fit", waiting: 1, answering: true };
    state.sendFailure = new ApiError(422, refusal, { detail: refusal });
    mountView();
    await until(() => document.querySelector(".inbox-answer") !== null, "the block");
    const overflow = () => text(document.querySelector(".notice.overflow span"));
    click(".inbox-answer");
    await until(() => overflow() !== "", "the notice");
    expect(overflow()).toBe("Researcher's question doesn't fit in this chat's window, so nothing was sent. Compact to make room.");
    expect(document.querySelector(".notice.overflow button.act")?.textContent?.trim()).toBe("Compact");
    await until(() => document.querySelector(".arrived-send")?.getAttribute("aria-disabled") !== "true", "settled");
    click(".arrived-send");
    await until(() => overflow().startsWith("What arrived"), "the second notice");
    expect(overflow()).toBe(
      "What arrived for Scribe's question doesn't fit in this chat's window, so nothing was sent. Compact to make room.",
    );
  });

  it("a buffered Send now on the answers-arrived line lands without that line coming back meanwhile", async () => {
    const [user, reply] = answeredTurn();
    const entry: AnsweringRequest = {
      request: question({ id: "r1", number: 9, state: "read", from: SCRIBE }),
      closing: [question({ id: "a1", number: 30, kind: "answer", from: CRITIC, to: HERE, request_number: 21 })],
      open: [],
    };
    state.details = [
      detail({ answering: [entry], composer_prefs: { streaming: false } }),
      detail({ messages: answeredTurn(), answering: [], composer_prefs: { streaming: false } }),
    ];
    state.buffered = { user_message: user, assistant_message: { ...reply, finish_reason: "stop" }, notices: [], turn_id: "u2" };
    const refetch = gate();
    state.getGates = [null, refetch.promise];
    mountView();
    await until(() => document.querySelector(".arrived-send") !== null, "the line");
    click(".arrived-send");
    await until(() => state.getCalls >= 2, "asked afresh");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector(".arrived")).toBeNull();
    refetch.release();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector(".arrived")).toBeNull();
  });
});

describe("Stop of an answering reply that asked another chat", () => {
  it("names what it sent as a question, and the question it answers waits here again", async () => {
    const g = gate();
    state.details = [detail({ inbox: [question()] })];
    const asking = question({ id: "s30", number: 30, state: "pending", from: HERE, to: CRITIC });
    state.script = [
      { type: "tool_call", step: 1, index: 0, call_id: "k1", name: "send_message", summary: "Asking #4" },
      { type: "tool_result", step: 1, call_id: "k1", row_id: "t1", ok: true, summary: "Asked Critic", sent: asking },
      g,
      done(),
    ];
    globalThis.confirm = (text?: string) => {
      asked.push(text ?? "");
      return false;
    };
    mountView();
    await until(() => document.querySelector(".inbox-answer") !== null, "the block");
    click(".inbox-answer");
    await until(() => document.querySelectorAll(".live-chip").length === 1, "the call");
    click("button.send.cancel");
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe(
      "Stop this reply? It will be discarded. Researcher's question will wait here again. The question it sent to another chat won't be sent.",
    );
    g.release();
  });
});

describe("Stop of a reply this page attached to", () => {
  function attached(messages: Message[]): ConversationDetail {
    return detail({ generating: true, generating_since: "2026-09-30T10:00:00Z", messages });
  }

  it("names the question its starting row carries: it waits here again", async () => {
    const g = gate();
    state.details = [
      attached([message({ id: "u2", role: "user", turn_id: "u2", mail: [question({ state: "delivered" })] })]),
      detail({ inbox: [question({ hold: "returned" })] }),
    ];
    state.script = [{ type: "content", text: "Working" }, g, { type: "cancelled", draft: "", steps: 0 }];
    mountView();
    await until(() => document.querySelector("button.send.cancel") !== null, "Stop");
    click("button.send.cancel");
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe("Stop this reply? It will be discarded. Researcher's question will wait here again.");
    g.release();
  });

  it("a Send now's answers wait with the question they came for; its reminder is never counted", async () => {
    const g = gate();
    const waiting = question({ id: "r7", number: 7, state: "read", from: SCRIBE });
    state.details = [
      attached([
        message({ id: "u1", role: "user", turn_id: "u1", mail: [question({ id: "r7", number: 7, state: "read", from: SCRIBE })], left_waiting: [waiting] }),
        message({
          id: "s1",
          role: "assistant",
          turn_id: "u1",
          tool_calls: [{ id: "k1", name: "send_message", arguments: '{"to":"#4","text":"Which day?","wants_reply":true}' }],
        }),
        message({
          id: "t1",
          role: "tool",
          turn_id: "u1",
          tool_call_id: "k1",
          tool_name: "send_message",
          sent: question({ id: "s30", number: 30, state: "answered", from: HERE, to: CRITIC }),
        }),
        message({ id: "a1", role: "assistant", content: "I asked Critic first.", turn_id: "u1" }),
        message({
          id: "u3",
          role: "user",
          turn_id: "u3",
          mail: [
            question({ id: "rem", number: 41, kind: "notice", state: "delivered", from: null, about: SCRIBE, reason: "reminder" }),
            question({ id: "c9", number: 40, kind: "answer", state: "delivered", from: CRITIC, to: HERE, request_id: "s30", request_number: 30 }),
          ],
        }),
      ]),
      detail({}),
    ];
    state.script = [{ type: "content", text: "Working" }, g, { type: "cancelled", draft: "", steps: 0 }];
    mountView();
    await until(() => document.querySelector("button.send.cancel") !== null, "Stop");
    click("button.send.cancel");
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe(
      "Stop this reply? It will be discarded. The answer from Critic that came with your message will wait with Scribe's question again.",
    );
    g.release();
  });
});
