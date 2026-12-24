/* ChatView and messages between a project's chats, against a scripted
 * ./api module.
 *
 * Pinned here: a user turn draws what it carried from other chats first,
 * then its attachments and its text, whose mentions are links in a project
 * chat and plain text in a Simple one; the notes waiting for the next
 * message are one line above the composer (not while a send runs), with
 * Don't send, and Send goes with nothing typed while they wait — the
 * pending bubble drawing them; Undo asks the server about the turn's
 * messages as it does its files, names them in the question and the
 * notice, sends the digest back and says so when they moved meanwhile;
 * Stop's question names the notes the reply sent (the calls that stored
 * one) and carried (a number only when it is the server's, less those it
 * said didn't fit), and for a send of waiting notes alone neither it nor
 * the notice after says the message goes back; the meter draws what the
 * waiting notes add, fetched afresh after a Don't send; such a send's
 * refusals (its first note doesn't fit, its notes went meanwhile) are
 * worded as themselves; the live send chip reads the message it stored;
 * the tools-changed notice says when the change is the message tools; the
 * composer's @ picker lists the shell's chats and asks for them afresh;
 * the fold's send chips tell apart two chats of one title. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount, unmount } from "svelte";
import {
  ApiError,
  type Availability,
  type Conversation,
  type ConversationDetail,
  type FileChanges,
  type MailPiece,
  type Message,
  type StreamEvent,
  type UndoResult,
} from "./api";
import source from "./ChatView.svelte?raw";

interface Gate {
  promise: Promise<void>;
  release: () => void;
}

const state = vi.hoisted(() => ({
  details: [] as ConversationDetail[],
  getCalls: 0,
  script: [] as Array<StreamEvent | { promise: Promise<void>; release: () => void }>,
  sendCalls: [] as Array<{ content: string; opts: Record<string, unknown> }>,
  undoBodies: [] as unknown[],
  undoResult: { draft: null, attachment_ids: [], attachments: [] } as UndoResult,
  undoFailure: null as Error | null,
  fileChangesCalls: 0,
  fileChangesAnswer: { files: [] } as FileChanges | Error,
  dismissed: [] as string[],
  dismissFailure: null as Error | null,
  cancelCalls: 0,
  sendFailure: null as Error | null,
  /* Held answers: each GET takes the next (null answers at once); the
   * answer is the server's state when it was asked. */
  getGates: [] as Array<Promise<void> | null>,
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
          const gate = state.getGates.shift() ?? null;
          if (gate !== null) await gate;
          return answer;
        },
        meta: async () => ({ id: "c1" }),
        availability: async (): Promise<Availability> => ({ available: true, reason: null }),
        cancel: async () => {
          state.cancelCalls += 1;
          return { cancelled: true };
        },
        undoLast: async (_id: string, expected: unknown) => {
          state.undoBodies.push(structuredClone(expected));
          if (state.undoFailure !== null) throw state.undoFailure;
          return structuredClone(state.undoResult);
        },
        fileChanges: async () => {
          state.fileChangesCalls += 1;
          if (state.fileChangesAnswer instanceof Error) throw state.fileChangesAnswer;
          return structuredClone(state.fileChangesAnswer);
        },
      },
      mail: {
        ...actual.api.mail,
        dismiss: async (mailId: string) => {
          state.dismissed.push(mailId);
          if (state.dismissFailure !== null) throw state.dismissFailure;
          return { id: mailId, state: "dismissed" };
        },
      },
    },
    reattachStream: () => scripted(),
    sendMessage: ((_id: string, content: string, opts: { stream: boolean }) => {
      state.sendCalls.push({ content, opts: { ...opts } });
      const failure = state.sendFailure;
      if (failure !== null) {
        /* Refused before any event: the buffered promise, or the stream's
         * first read. */
        if (opts.stream === false) return Promise.reject(failure);
        return (async function* () {
          throw failure;
        })();
      }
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

/* Each renderUserMarkdown call's source, to count re-renders. */
const userRenders = vi.hoisted(() => ({ sources: [] as string[] }));
vi.mock("./markdown", async (importOriginal) => {
  const real = await importOriginal<typeof import("./markdown")>();
  return {
    ...real,
    renderUserMarkdown: (...args: Parameters<typeof real.renderUserMarkdown>) => {
      userRenders.sources.push(args[0]);
      return real.renderUserMarkdown(...args);
    },
  };
});

import ChatView from "./ChatView.svelte";
import { reactive } from "./reactiveForTests.svelte";

const RELOAD = "Your next reply will take longer: the model re-reads the whole conversation once.";

function gate(): Gate {
  let release: () => void = () => {};
  const promise = new Promise<void>((resolve) => (release = resolve));
  return { promise, release };
}

function tool(name: string) {
  return { type: "function" as const, function: { name, description: "d", parameters: {} } };
}

const WRITE_TOOLS = [tool("read_file"), tool("write_file"), tool("list_chats"), tool("send_message")];

function detail(overrides: Partial<ConversationDetail> = {}): ConversationDetail {
  return {
    id: "c1",
    endpoint_id: "e1",
    model: "test-model",
    title: "Planner",
    system_prompt_name: null,
    project_id: "p1",
    project_number: 2,
    created_at: "2026-09-29T00:00:00Z",
    updated_at: "2026-09-29T00:00:00Z",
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
    tools: WRITE_TOOLS,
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
    created_at: "2026-09-29T00:00:00Z",
    ...overrides,
  };
}

function piece(overrides: Partial<MailPiece> = {}): MailPiece {
  return {
    id: "m1",
    number: 12,
    kind: "note",
    state: "queued",
    hold: null,
    from: { id: "c3", number: 3, title: "Researcher" },
    to: { id: "c1", number: 2, title: "Planner" },
    request_number: null,
    text: "The plumber comes Tuesday.",
    text_chars: 26,
    created_at: "2026-09-29T10:00:00Z",
    ...overrides,
  };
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
    created_at: "2026-09-29T00:00:00Z",
    updated_at: "2026-09-29T00:00:00Z",
  };
}

const CHATS: Conversation[] = [
  conversation("c4", 4, "Critic"),
  conversation("c3", 3, "Researcher"),
  conversation("c1", 2, "Planner"),
];

function done(): StreamEvent {
  return {
    type: "done",
    content: "Noted.",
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

function quietNotice(): string {
  return text(document.querySelector(".notice.quiet"));
}

let component: Record<string, unknown> | null = null;

function mountView(props: Record<string, unknown> = {}): void {
  component = mount(ChatView, {
    target: document.body,
    props: { id: "c1", onupdated: () => {}, chats: CHATS, ...props },
  });
}

function remount(): void {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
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
  state.undoFailure = null;
  state.fileChangesCalls = 0;
  state.fileChangesAnswer = { files: [] };
  state.dismissed = [];
  state.dismissFailure = null;
  state.cancelCalls = 0;
  state.sendFailure = null;
  state.getGates = [];
  asked = [];
  globalThis.confirm = (question?: string) => {
    asked.push(question ?? "");
    return true;
  };
});

afterEach(() => {
  remount();
  globalThis.confirm = realConfirm;
});

/* A turn that carried two notes, with the user's text mentioning a chat. */
function carryingTurn(content = "Thanks @[#4 Critic], see above."): Message[] {
  return [
    message({
      id: "u1",
      role: "user",
      content,
      turn_id: "u1",
      mail: [
        piece({ state: "read" }),
        piece({ id: "m2", number: 13, state: "read", from: { id: "c4", number: 4, title: "Critic" }, text: "Second." }),
      ],
    }),
    message({ id: "a1", role: "assistant", content: "Got both.", turn_id: "u1" }),
  ];
}

describe("mail in the transcript", () => {
  it("a user turn draws what it carried first, as the model read it, then its text with mentions as links", async () => {
    state.details = [detail({ messages: carryingTurn() })];
    const routes: unknown[] = [];
    mountView({ onnavigate: (route: unknown) => routes.push(route) });
    await until(() => document.querySelector(".user-msg") !== null, "the bubble");
    const bubble = document.querySelector(".user-msg")!;
    expect([...bubble.children].map((node) => node.className.split(" ")[0])).toEqual([
      "mail-block",
      "mail-block",
      "user-md",
    ]);
    expect([...bubble.querySelectorAll(".mail-label")].map(text)).toEqual(["Note from Researcher", "Note from Critic"]);
    expect([...bubble.querySelectorAll(".mail-body")].map(text)).toEqual(["The plumber comes Tuesday.", "Second."]);
    const mention = bubble.querySelector<HTMLAnchorElement>(".user-md a.mention")!;
    expect(text(mention)).toBe("@Critic");
    expect(mention.getAttribute("href")).toBe("/c/c4");
    expect(text(bubble.querySelector(".user-md"))).toBe("Thanks @Critic, see above.");
    mention.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(routes).toEqual([{ kind: "chat", id: "c4" }]);
    /* The sender's name opens its chat too. */
    expect(bubble.querySelector(".mail-from")?.getAttribute("href")).toBe("/c/c3");
  });

  it("a mention opens its chat on a plain click only; a mention-shaped link in a reply opens nothing", async () => {
    const forged = '<a class="mention" data-chat-id="c4" href="/c/c4">Critic</a> [Critic](/c/c4)';
    state.details = [
      detail({
        messages: [
          message({ id: "u1", role: "user", content: "ask @[#4 Critic]", turn_id: "u1" }),
          message({ id: "a1", role: "assistant", content: forged, turn_id: "u1" }),
        ],
      }),
    ];
    const routes: unknown[] = [];
    mountView({ onnavigate: (route: unknown) => routes.push(route) });
    await until(() => document.querySelector(".user-md a.mention") !== null, "the mention");
    /* Whether the view took the click; then jsdom is kept from navigating. */
    const click = (node: Element, init: MouseEventInit = {}) => {
      let taken = false;
      const stop = (event: Event) => {
        taken = event.defaultPrevented;
        event.preventDefault();
      };
      window.addEventListener("click", stop);
      node.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...init }));
      window.removeEventListener("click", stop);
      return taken;
    };
    const mention = document.querySelector(".user-md a.mention")!;
    expect(click(mention, { ctrlKey: true })).toBe(false);
    expect(routes).toEqual([]);
    expect(click(mention.querySelector("bdi")!)).toBe(true);
    expect(routes).toEqual([{ kind: "chat", id: "c4" }]);
    const reply = document.querySelector(".assistant-msg")!;
    expect(reply.querySelector("[data-chat-id], a.mention")).toBeNull();
    for (const link of reply.querySelectorAll("a")) expect(click(link)).toBe(false);
    expect(routes).toEqual([{ kind: "chat", id: "c4" }]);
  });

  it("Copy on a user message gives a mention as the name shown (M15)", async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    state.details = [
      detail({
        messages: [
          message({ id: "u1", role: "user", content: "ask @[#4 Critic] and @[#9 Gone]", turn_id: "u1" }),
          message({ id: "a1", role: "assistant", content: "ok", turn_id: "u1" }),
        ],
      }),
    ];
    mountView();
    await until(() => document.querySelector('.user-tools button[aria-label="Copy message"]') !== null, "the button");
    document.querySelector<HTMLButtonElement>('.user-tools button[aria-label="Copy message"]')!.click();
    await until(() => writeText.mock.calls.length === 1, "the copy");
    expect(writeText).toHaveBeenCalledWith("ask @Critic and @Gone");
  });

  it("a change to the chat list re-renders only the user text holding a mention (M15)", async () => {
    const settle = () => new Promise((resolve) => setTimeout(resolve, 25));
    state.details = [
      detail({
        messages: [
          message({ id: "u1", role: "user", content: "ask @[#4 Critic]", turn_id: "u1" }),
          message({ id: "a1", role: "assistant", content: "ok", turn_id: "u1" }),
          message({ id: "u2", role: "user", content: "no mention here", turn_id: "u2" }),
          message({ id: "a2", role: "assistant", content: "ok", turn_id: "u2" }),
        ],
      }),
    ];
    const props = reactive({ id: "c1", onupdated: () => {}, chats: [...CHATS] });
    component = mount(ChatView, { target: document.body, props });
    await until(() => document.querySelectorAll(".user-md").length === 2, "both bubbles");
    await settle();
    userRenders.sources = [];
    props.chats = CHATS.map((chat) => (chat.id === "c4" ? { ...chat, title: "Critic two" } : chat));
    await until(() => text(document.querySelector(".user-md a.mention")) === "@Critic two", "the new title");
    await settle();
    expect(userRenders.sources).toEqual(["ask @[#4 Critic]"]);
  });

  it("a Simple chat's text is drawn as typed, token and all", async () => {
    state.details = [
      detail({
        project_id: null,
        project_number: null,
        tools: null,
        messages: [message({ id: "u1", role: "user", content: "see @[#4 Critic]", turn_id: "u1" })],
      }),
    ];
    mountView({ chats: null });
    await until(() => document.querySelector(".user-md") !== null, "the bubble");
    expect(text(document.querySelector(".user-md"))).toBe("see @[#4 Critic]");
    expect(document.querySelector(".user-md a")).toBeNull();
    expect(document.querySelector(".waiting-mail")).toBeNull();
  });

  it("the source keeps what a turn carried out of the user's text (mail is never the composer's)", () => {
    expect(source).toMatch(/\{#each message\.mail \?\? \[\] as piece \(piece\.id\)\}\s*<MailBlock/);
    expect(source).not.toMatch(/draft[^\n]*\.mail/);
  });
});

describe("notes waiting for the next message", () => {
  it("one line above the composer; Send goes with nothing typed, the pending bubble draws them, the line waits out the send", async () => {
    const g = gate();
    state.details = [
      detail({ messages: carryingTurn(), waiting_mail: [piece({ id: "w1", text: "New plan." })] }),
      detail({ messages: carryingTurn(), waiting_mail: [] }),
    ];
    state.script = [{ type: "content", text: "Noted." }, g, done()];
    mountView();
    await until(() => document.querySelector(".waiting-line") !== null, "the waiting line");
    expect(text(document.querySelector(".waiting-line"))).toBe(
      "1 note from another chat will go with your next message Show Send now",
    );
    /* It sits in the bottom column, above the composer. */
    const bottom = document.querySelector(".column.bottom")!;
    expect(bottom.contains(document.querySelector(".waiting-mail"))).toBe(true);
    expect(textarea().value).toBe("");
    expect(sendButton().disabled).toBe(false);
    sendButton().click();
    await until(() => state.sendCalls.length === 1, "the send");
    expect(state.sendCalls[0].content).toBe("");
    await until(() => document.querySelectorAll(".user-msg").length === 2, "the pending bubble");
    const pending = document.querySelectorAll(".user-msg")[1];
    expect([...pending.querySelectorAll(".mail-body")].map(text)).toEqual(["New plan."]);
    expect(pending.querySelector(".user-text")).toBeNull();
    /* While the send runs it has them: the line goes. */
    expect(document.querySelector(".waiting-line")).toBeNull();
    g.release();
    await until(() => state.getCalls >= 2, "the refetch");
    await until(() => document.querySelectorAll(".user-msg").length === 1, "the stored turn");
    expect(document.querySelector(".waiting-line")).toBeNull();
  });

  it("control: nothing waiting, nothing typed — Send is not offered", async () => {
    state.details = [detail({ messages: carryingTurn() })];
    mountView();
    await until(() => document.querySelector(".user-msg") !== null, "the bubble");
    expect(document.querySelector(".waiting-line")).toBeNull();
    expect(sendButton().disabled).toBe(true);
  });

  it("Don't send takes the last one away and hands focus to the composer", async () => {
    state.details = [
      detail({ messages: carryingTurn(), waiting_mail: [piece({ id: "w1" })] }),
      detail({ messages: carryingTurn(), waiting_mail: [] }),
    ];
    mountView();
    await until(() => document.querySelector(".waiting-toggle") !== null, "the line");
    document.querySelector<HTMLButtonElement>(".waiting-toggle")!.click();
    await until(() => document.querySelector(".dont-send") !== null, "Don't send");
    const button = document.querySelector<HTMLButtonElement>(".dont-send")!;
    button.focus();
    button.click();
    await until(() => document.querySelector(".waiting-line") === null, "gone");
    expect(state.dismissed).toEqual(["w1"]);
    await until(() => document.activeElement === textarea(), "focus in the composer");
    expect(sendButton().disabled).toBe(true);
  });

  it("a note that no longer waited: the page refetches what waits", async () => {
    state.dismissFailure = new ApiError(409, { error: "not_waiting", state: "delivered" });
    state.details = [
      detail({ messages: carryingTurn(), waiting_mail: [piece({ id: "w1" })] }),
      detail({ messages: carryingTurn(), waiting_mail: [] }),
    ];
    mountView();
    await until(() => document.querySelector(".waiting-toggle") !== null, "the line");
    document.querySelector<HTMLButtonElement>(".waiting-toggle")!.click();
    await until(() => document.querySelector(".dont-send") !== null, "Don't send");
    document.querySelector<HTMLButtonElement>(".dont-send")!.click();
    await until(() => state.getCalls === 2, "the refetch");
    await until(() => document.querySelector(".waiting-line") === null, "the line gone");
  });
});

describe("the meter and the notes waiting", () => {
  const CONTEXT = {
    context_length: 131072,
    max_output_tokens: 4096,
    reserved: 4352,
    measured: 12000,
    added_estimate: 400,
    source: "usage" as const,
    image_bytes: 0,
    max_image_bytes: 1_000_000,
  };

  function meterTitle(): string {
    return document.querySelector(".meter")?.getAttribute("title") ?? "";
  }

  it("draws what the waiting notes add as their own part, and a Don't send refetches the figures", async () => {
    state.details = [
      detail({
        messages: carryingTurn(),
        waiting_mail: [piece({ id: "w1" })],
        context: { ...CONTEXT, waiting_mail_estimate: 800 },
      }),
      detail({ messages: carryingTurn(), waiting_mail: [], context: { ...CONTEXT, waiting_mail_estimate: 0 } }),
    ];
    mountView();
    await until(() => document.querySelector(".meter") !== null, "the meter");
    expect(meterTitle()).toBe(
      "12,000 tokens based on the model's count at its last response, plus an estimated 400 for that response and 800 for the messages from other chats waiting here. Roughly 13,200 of 126,720.",
    );
    expect(text(document.querySelector(".meter .nums"))).toBe("13.2k / 127k tokens");
    document.querySelector<HTMLButtonElement>(".waiting-toggle")!.click();
    await until(() => document.querySelector(".dont-send") !== null, "Don't send");
    document.querySelector<HTMLButtonElement>(".dont-send")!.click();
    await until(() => state.getCalls === 2, "the figures refetched");
    await until(() => !meterTitle().includes("waiting here"), "the part gone");
    expect(meterTitle()).toBe(
      "12,000 tokens based on the model's count at its last response, plus an estimated 400 for that response. Roughly 12,400 of 126,720.",
    );
  });

  it("a Don't send's refetch answering after a send began and ended is dropped: it never brings back what the send took", async () => {
    const g = gate();
    state.details = [
      detail({ messages: carryingTurn(), waiting_mail: [piece({ id: "w1" }), piece({ id: "w2" })] }),
      /* What the Don't send's refetch finds: one still waiting. */
      detail({ messages: carryingTurn(), waiting_mail: [piece({ id: "w2" })] }),
      /* The send took it. */
      detail({ messages: carryingTurn(), waiting_mail: [] }),
    ];
    state.script = [{ type: "content", text: "Noted." }, done()];
    mountView();
    await until(() => document.querySelector(".waiting-toggle") !== null, "the line");
    document.querySelector<HTMLButtonElement>(".waiting-toggle")!.click();
    await until(() => document.querySelectorAll(".dont-send").length === 2, "Don't send");
    state.getGates.push(g.promise);
    document.querySelector<HTMLButtonElement>(".dont-send")!.click();
    await until(() => state.getCalls === 2, "the refetch out");
    textarea().value = "go";
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => state.getCalls === 3 && sendButton().textContent === "Send", "the send done");
    await until(() => document.querySelector(".waiting-line") === null, "nothing waits");
    g.release();
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(document.querySelector(".waiting-line")).toBeNull();
  });

  it("control: nothing waiting, no part", async () => {
    state.details = [detail({ messages: carryingTurn(), context: { ...CONTEXT } })];
    mountView();
    await until(() => document.querySelector(".meter") !== null, "the meter");
    expect(meterTitle()).not.toContain("waiting here");
  });
});

describe("a send of waiting notes alone, refused", () => {
  it("its first note doesn't fit (422 mail_does_not_fit): the overflow notice in its own words, with Compact", async () => {
    state.details = [
      detail({
        messages: carryingTurn(),
        waiting_mail: [piece({ id: "w1" })],
        compact: { kept_exchanges: 2, cutoff_id: "u1", blocked: null },
      }),
    ];
    state.sendFailure = new ApiError(422, { error: "mail_does_not_fit", waiting: 1 }, { detail: { error: "mail_does_not_fit", waiting: 1 } });
    mountView();
    await until(() => document.querySelector(".waiting-line") !== null, "the waiting line");
    sendButton().click();
    await until(() => document.querySelector(".notice.overflow") !== null, "the notice");
    expect(text(document.querySelector(".notice.overflow span"))).toBe(
      "The message from another chat waiting here doesn't fit in this chat's window, so nothing was sent. Compact to make room, or use Don't send.",
    );
    expect(text(document.querySelector(".notice.overflow button.act"))).toBe("Compact");
    expect(document.querySelectorAll('.notice[role="alert"]')).toHaveLength(1);
    expect(document.body.textContent).not.toContain("HTTP 422");
    /* The notes wait on, and the line is back. */
    await until(() => document.querySelector(".waiting-line") !== null, "the line back");
  });

  it("its notes went meanwhile (the stream's mail_unavailable): said quietly, what waits refetched", async () => {
    state.details = [
      detail({ messages: carryingTurn(), waiting_mail: [piece({ id: "w1" })] }),
      detail({ messages: carryingTurn(), waiting_mail: [] }),
    ];
    state.script = [
      {
        type: "error",
        error: "mail_unavailable",
        status: null,
        detail: "the notes it was to carry are no longer waiting",
        draft: "",
        steps: 0,
      } as StreamEvent,
    ];
    mountView();
    await until(() => document.querySelector(".waiting-line") !== null, "the waiting line");
    sendButton().click();
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe("The messages from other chats waiting here went meanwhile — nothing was sent. ×");
    expect(document.querySelector('.notice[role="alert"]')).toBeNull();
    expect(document.body.textContent).not.toContain("Send failed");
    await until(() => state.getCalls >= 2, "the refetch");
    await until(() => document.querySelector(".waiting-line") === null, "the line gone");
    expect(textarea().value).toBe("");
  });

  it("the buffered twin (409 mail_unavailable): said the same way, never taken for a reply running elsewhere", async () => {
    state.details = [
      detail({ messages: carryingTurn(), waiting_mail: [piece({ id: "w1" })], composer_prefs: { streaming: false } }),
      detail({ messages: carryingTurn(), waiting_mail: [], composer_prefs: { streaming: false } }),
    ];
    state.sendFailure = new ApiError(409, "Conflict", { error: "mail_unavailable", draft: "" });
    mountView();
    await until(() => document.querySelector(".waiting-line") !== null, "the waiting line");
    sendButton().click();
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe("The messages from other chats waiting here went meanwhile — nothing was sent. ×");
    expect(document.querySelector('.notice[role="alert"]')).toBeNull();
    await until(() => document.querySelector(".waiting-line") === null, "the line gone");
    expect(sendButton().classList.contains("cancel")).toBe(false);
  });
});

describe("Undo with mail", () => {
  it("a turn that only carried notes asks the server, names them, sends the digest, and says what it did", async () => {
    state.details = [detail({ messages: carryingTurn() }), detail({ waiting_mail: [piece({ state: "queued" })] })];
    state.fileChangesAnswer = {
      files: [],
      digest: "files-d",
      mail: { withdrawn: [], kept: [], returned: [piece({ state: "read" })] },
      mail_digest: "mail-d",
    };
    state.undoResult = { draft: "Thanks", attachment_ids: [], attachments: [] };
    mountView();
    await until(() => document.querySelector("button.tool.undo") !== null, "Undo");
    document.querySelector<HTMLButtonElement>("button.tool.undo")!.click();
    await until(() => state.undoBodies.length === 1, "the undo");
    expect(state.fileChangesCalls).toBe(1);
    expect(asked).toEqual([
      "Remove this reply and return your message to the composer? The note from Researcher that came with your message will wait for your next message again.",
    ]);
    expect(state.undoBodies[0]).toEqual({ user_id: "u1", reply_id: "a1", files: "files-d", mail: "mail-d" });
    await until(() => quietNotice().startsWith("Undone"), "the notice");
    expect(quietNotice()).toBe(
      "Undone — your message is back in the composer. The note from Researcher that came with your message waits for your next message again. ×",
    );
  });

  it("a turn that sent notes: those still waiting won't be sent, those read stay", async () => {
    const turn = [
      message({ id: "u1", role: "user", content: "Tell the others.", turn_id: "u1" }),
      message({
        id: "s1",
        role: "assistant",
        turn_id: "u1",
        tool_calls: [
          { id: "k1", name: "send_message", arguments: '{"to":"#3","text":"Hi"}' },
          { id: "k2", name: "send_message", arguments: '{"to":"#4","text":"Hi"}' },
        ],
      }),
      message({ id: "t1", role: "tool", content: "ok", turn_id: "u1", tool_call_id: "k1", tool_name: "send_message", tool_status: "ok" }),
      message({ id: "t2", role: "tool", content: "ok", turn_id: "u1", tool_call_id: "k2", tool_name: "send_message", tool_status: "ok" }),
      message({ id: "a1", role: "assistant", content: "Told them.", turn_id: "u1" }),
    ];
    state.details = [detail({ messages: turn })];
    state.fileChangesAnswer = {
      files: [],
      mail: {
        withdrawn: [piece({ from: { id: "c1", number: 2, title: "Planner" }, to: { id: "c3", number: 3, title: "Researcher" } })],
        kept: [piece({ id: "m2", state: "read", to: { id: "c4", number: 4, title: "Critic" } })],
        returned: [],
      },
      mail_digest: "mail-d",
    };
    mountView();
    await until(() => document.querySelector("button.tool.undo") !== null, "Undo");
    document.querySelector<HTMLButtonElement>("button.tool.undo")!.click();
    await until(() => state.undoBodies.length === 1, "the undo");
    expect(asked[0]).toBe(
      "Remove this reply and return your message to the composer? Its note to Researcher won't be sent. Critic already has its note, so it stays.",
    );
    expect(state.undoBodies[0]).toEqual({ user_id: "u1", reply_id: "a1", mail: "mail-d" });
  });

  it("control: a turn with no files and no mail asks nothing first", async () => {
    state.details = [
      detail({
        messages: [
          message({ id: "u1", role: "user", content: "hi", turn_id: "u1" }),
          message({ id: "a1", role: "assistant", content: "hello", turn_id: "u1" }),
        ],
      }),
    ];
    mountView();
    await until(() => document.querySelector("button.tool.undo") !== null, "Undo");
    document.querySelector<HTMLButtonElement>("button.tool.undo")!.click();
    await until(() => state.undoBodies.length === 1, "the undo");
    expect(state.fileChangesCalls).toBe(0);
    expect(asked).toEqual(["Remove this reply and return your message to the composer?"]);
    expect(state.undoBodies[0]).toEqual({ user_id: "u1", reply_id: "a1" });
  });

  it("the messages moved after the question (409 mail_changed): nothing undone, said so, and the page resyncs", async () => {
    state.details = [detail({ messages: carryingTurn() })];
    state.fileChangesAnswer = {
      files: [],
      mail: { withdrawn: [], kept: [], returned: [piece({ state: "read" })] },
      mail_digest: "mail-d",
    };
    state.undoFailure = new ApiError(409, { error: "mail_changed" });
    mountView();
    await until(() => document.querySelector("button.tool.undo") !== null, "Undo");
    const before = state.getCalls;
    document.querySelector<HTMLButtonElement>("button.tool.undo")!.click();
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe(
      "A message this reply sent or carried changed meanwhile, so nothing was undone. Press Undo again to see what it will do now. ×",
    );
    await until(() => state.getCalls > before, "the resync");
    expect(document.querySelector('.notice[role="alert"]')).toBeNull();
  });

  it("the check failing for a turn with notes but no file changes says it is the notes it couldn't check", async () => {
    state.details = [detail({ messages: carryingTurn() })];
    state.fileChangesAnswer = new ApiError(500, "boom");
    mountView();
    await until(() => document.querySelector("button.tool.undo") !== null, "Undo");
    document.querySelector<HTMLButtonElement>("button.tool.undo")!.click();
    await until(() => document.querySelector('.notice[role="alert"]') !== null, "the alert");
    expect(text(document.querySelector('.notice[role="alert"] span'))).toBe(
      "Undo couldn't check what it would do to the messages this reply sent or carried; try again.",
    );
    expect(asked).toEqual([]);
    expect(state.undoBodies).toEqual([]);
  });

  it("a send of waiting notes alone: nothing goes back to the composer, and the words say so", async () => {
    state.details = [detail({ messages: carryingTurn("") })];
    state.fileChangesAnswer = {
      files: [],
      mail: { withdrawn: [], kept: [], returned: [piece({ state: "read" })] },
      mail_digest: "mail-d",
    };
    state.undoResult = { draft: null, attachment_ids: [], attachments: [] };
    mountView();
    await until(() => document.querySelector("button.tool.undo") !== null, "Undo");
    textarea().value = "typed meanwhile";
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    document.querySelector<HTMLButtonElement>("button.tool.undo")!.click();
    await until(() => state.undoBodies.length === 1, "the undo");
    expect(asked[0]).toBe(
      "Remove this reply? The note from Researcher that came with your message will wait for your next message again.",
    );
    await until(() => quietNotice().startsWith("Undone"), "the notice");
    expect(quietNotice()).toBe(
      "Undone. The note from Researcher that came with your message waits for your next message again. ×",
    );
    expect(textarea().value).toBe("typed meanwhile");
  });
});

describe("Stop's question", () => {
  it("names the notes the reply sent and those its send carried", async () => {
    const g = gate();
    state.details = [detail({ waiting_mail: [piece({ id: "w1" }), piece({ id: "w2" })] })];
    state.script = [
      { type: "tool_call", step: 1, index: 0, call_id: "k1", name: "send_message", summary: "Sending to #3" },
      { type: "tool_result", step: 1, call_id: "k1", row_id: "t1", ok: true, summary: "Note 12 to #3" },
      { type: "tool_call", step: 1, index: 1, call_id: "k2", name: "send_message", summary: "Sending to #9" },
      { type: "tool_result", step: 1, call_id: "k2", row_id: "t2", ok: false, summary: "No chat is called #9" },
      g,
      done(),
    ];
    mountView();
    await until(() => document.querySelector(".waiting-line") !== null, "the waiting line");
    textarea().value = "go";
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => document.querySelectorAll(".live-chip").length === 2, "the calls");
    document.querySelector<HTMLButtonElement>("button.send.cancel")!.click();
    await until(() => asked.length === 1, "the question");
    /* What waited as the send went is this page's count, not the server's:
     * no number. */
    expect(asked[0]).toBe(
      "Stop this reply? It will be discarded and your message returned to the composer. The note it sent to another chat won't be sent. The notes from other chats that came with your message will wait for your next message again.",
    );
    g.release();
  });
});

describe("Stop with notes", () => {
  /* The question only: the dialog is declined, so nothing is stopped. */
  function decline(): void {
    globalThis.confirm = (question?: string) => {
      asked.push(question ?? "");
      return false;
    };
  }

  async function sendTyped(value: string): Promise<void> {
    if (value !== "") {
      textarea().value = value;
      textarea().dispatchEvent(new Event("input", { bubbles: true }));
    }
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => document.querySelector("button.send.cancel") !== null, "Stop");
  }

  it("a send of waiting notes alone: the question and the notice after never say the message goes back", async () => {
    const g = gate();
    state.details = [
      detail({ messages: carryingTurn(), waiting_mail: [piece({ id: "w1" })] }),
      detail({ messages: carryingTurn(), waiting_mail: [piece({ id: "w1" })] }),
    ];
    state.script = [{ type: "content", text: "Working" }, g, { type: "cancelled", draft: "", steps: 0 }];
    mountView();
    await until(() => document.querySelector(".waiting-line") !== null, "the waiting line");
    await sendTyped("");
    document.querySelector<HTMLButtonElement>("button.send.cancel")!.click();
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe(
      "Stop this reply? It will be discarded. The note from another chat that came with your message will wait for your next message again.",
    );
    await until(() => state.cancelCalls === 1, "the stop");
    g.release();
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe("Stopped. ×");
    expect(textarea().value).toBe("");
  });

  it("control: a typed send's Stop says the message goes back, before and after", async () => {
    const g = gate();
    state.details = [detail({ messages: carryingTurn() })];
    state.script = [{ type: "content", text: "Working" }, g, { type: "cancelled", draft: "go", steps: 0 }];
    mountView();
    await until(() => document.querySelector(".user-msg") !== null, "loaded");
    await sendTyped("go");
    document.querySelector<HTMLButtonElement>("button.send.cancel")!.click();
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe("Stop this reply? It will be discarded and your message returned to the composer.");
    await until(() => state.cancelCalls === 1, "the stop");
    g.release();
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe("Stopped — your message is back in the composer. ×");
    expect(textarea().value).toBe("go");
  });

  it("notes the server said didn't fit are not among those put back; all of them left, none are", async () => {
    const ask = async (left: number): Promise<string> => {
      remount();
      asked = [];
      decline();
      state.getCalls = 0;
      const g = gate();
      state.details = [detail({ messages: carryingTurn(), waiting_mail: [piece({ id: "w1" }), piece({ id: "w2" })] })];
      state.script = [
        { type: "notice", code: "mail_left_waiting", detail: "It didn't fit.", count: left },
        { type: "content", text: "Working" },
        g,
        done(),
      ];
      mountView();
      await until(() => document.querySelector(".waiting-line") !== null, "the waiting line");
      await sendTyped("go");
      /* The notice comes before the reply's first words. */
      await until(() => document.body.textContent?.includes("Working") ?? false, "the reply begun");
      document.querySelector<HTMLButtonElement>("button.send.cancel")!.click();
      await until(() => asked.length === 1, "the question");
      g.release();
      return asked[0];
    };
    expect(await ask(1)).toBe(
      "Stop this reply? It will be discarded and your message returned to the composer. The note from another chat that came with your message will wait for your next message again.",
    );
    expect(await ask(2)).toBe("Stop this reply? It will be discarded and your message returned to the composer.");
  });

  it("a page that joined a running send counts what its starting row carried, the server's count", async () => {
    decline();
    const g = gate();
    const start = message({
      id: "u2",
      role: "user",
      content: "",
      turn_id: "u2",
      mail: [piece({ id: "w1", state: "delivered" }), piece({ id: "w2", state: "delivered" })],
    });
    state.details = [detail({ messages: [...carryingTurn(), start], generating: true })];
    state.script = [{ type: "content", text: "Working" }, g, done()];
    mountView();
    await until(() => document.querySelector("button.send.cancel") !== null, "Stop");
    document.querySelector<HTMLButtonElement>("button.send.cancel")!.click();
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe(
      "Stop this reply? It will be discarded. The 2 notes from other chats that came with your message will wait for your next message again.",
    );
    g.release();
  });

  it("the notes it sent: counted from the calls that stored one", async () => {
    decline();
    const g = gate();
    state.details = [detail({ messages: carryingTurn() })];
    const stored = piece({ id: "m9", state: "pending", to: { id: "c3", number: 3, title: "Researcher" } });
    state.script = [
      { type: "tool_call", step: 1, index: 0, call_id: "k1", name: "send_message", summary: "Sending to #3" },
      { type: "tool_result", step: 1, call_id: "k1", row_id: "t1", ok: true, summary: "Note to Researcher", sent: stored },
      { type: "tool_call", step: 1, index: 1, call_id: "k2", name: "send_message", summary: "Sending to #4" },
      { type: "tool_result", step: 1, call_id: "k2", row_id: "t2", ok: true, summary: "Not sent: the window is full", sent: null },
      g,
      done(),
    ];
    mountView();
    await until(() => document.querySelector(".user-msg") !== null, "loaded");
    await sendTyped("go");
    await until(() => document.querySelectorAll(".live-chip").length === 2, "the calls");
    document.querySelector<HTMLButtonElement>("button.send.cancel")!.click();
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toBe(
      "Stop this reply? It will be discarded and your message returned to the composer. The note it sent to another chat won't be sent.",
    );
    g.release();
  });
});

describe("the live send chip", () => {
  it("reads the message the call stored as the stored chip does, the number beside a shared title", async () => {
    const g = gate();
    state.details = [detail({ messages: carryingTurn() })];
    const stored = piece({
      id: "m9",
      state: "pending",
      from: { id: "c1", number: 2, title: "Planner" },
      to: { id: "c3", number: 3, title: "Researcher" },
    });
    state.script = [
      { type: "tool_call", step: 1, index: 0, call_id: "k1", name: "send_message", summary: "Sending to #3" },
      { type: "tool_result", step: 1, call_id: "k1", row_id: "t1", ok: true, summary: "Note to Researcher", sent: stored },
      { type: "tool_call", step: 1, index: 1, call_id: "k2", name: "read_file", summary: "notes/a.md" },
      { type: "tool_result", step: 1, call_id: "k2", row_id: "t2", ok: true, summary: "Read notes/a.md" },
      g,
      done(),
    ];
    mountView({ chats: [...CHATS, conversation("c9", 9, "Researcher")] });
    await until(() => document.querySelector(".user-msg") !== null, "loaded");
    textarea().value = "go";
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(
      () => document.querySelectorAll(".live-chip").length === 2 && document.querySelector(".live-chip .pending") === null,
      "the results",
    );
    expect([...document.querySelectorAll(".live-chip")].map(text)).toEqual([
      "Sent to Researcher #3 · sent when this reply finishes",
      "Read notes/a.md",
    ]);
    g.release();
  });

  it("control: an older server's result without `sent` keeps its own summary", async () => {
    const g = gate();
    state.details = [detail({ messages: carryingTurn() })];
    state.script = [
      { type: "tool_call", step: 1, index: 0, call_id: "k1", name: "send_message", summary: "Sending to #3" },
      { type: "tool_result", step: 1, call_id: "k1", row_id: "t1", ok: true, summary: "Note to Researcher" },
      g,
      done(),
    ];
    mountView();
    await until(() => document.querySelector(".user-msg") !== null, "loaded");
    textarea().value = "go";
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    await until(() => !sendButton().disabled, "Send");
    sendButton().click();
    await until(() => document.querySelector(".live-chip") !== null && document.querySelector(".live-chip .pending") === null, "the result");
    expect(text(document.querySelector(".live-chip"))).toBe("Note to Researcher");
    g.release();
  });
});

describe("the tools-changed notice", () => {
  it("says when the change is the message tools, or tools gained with them; any other change is this chat's tools", async () => {
    const shown = async (extra: Partial<ConversationDetail>): Promise<string> => {
      remount();
      state.getCalls = 0;
      state.details = [detail({ messages: carryingTurn(), ...extra })];
      mountView();
      await until(() => document.querySelector(".notice.tools-changed") !== null, "the notice");
      return text(document.querySelector(".notice.tools-changed span"));
    };
    expect(await shown({ tools_changed: "messaging" })).toBe(
      `This chat can now send notes and questions to other chats in this project. ${RELOAD}`,
    );
    expect(await shown({ tools_changed: "gained" })).toBe(
      `This chat can now read and change the project's files, and send notes and questions to other chats in this project. ${RELOAD}`,
    );
    expect(await shown({ tools_changed: "gained", tools: [tool("read_file"), tool("write_file")] })).toBe(
      `This chat can now read and change the project's files. ${RELOAD}`,
    );
    expect(await shown({ tools_changed: "changed" })).toBe(`This chat's tools changed (an update or a setting). ${RELOAD}`);
  });
});

describe("the composer's @ picker and the fold's chips", () => {
  it("lists the shell's chats but this one, asks for them afresh as it opens, and follows the chat's tools", async () => {
    const refresh = vi.fn();
    state.details = [detail({ messages: carryingTurn() })];
    mountView({ onrefreshchats: refresh });
    await until(() => document.querySelector(".user-msg") !== null, "loaded");
    const box = textarea();
    box.focus();
    box.value = "@";
    box.setSelectionRange(1, 1);
    box.dispatchEvent(new Event("input", { bubbles: true }));
    await until(() => document.querySelector('[role="listbox"]') !== null, "the list");
    expect([...document.querySelectorAll('[role="option"]')].map(text)).toEqual(["Critic", "Researcher"]);
    expect(refresh).toHaveBeenCalledTimes(1);
    /* A chat whose model has no tools: the picker explains instead. */
    remount();
    state.getCalls = 0;
    state.details = [detail({ messages: carryingTurn(), tools: null })];
    mountView();
    await until(() => document.querySelector(".user-msg") !== null, "loaded");
    textarea().focus();
    textarea().value = "@";
    textarea().setSelectionRange(1, 1);
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    await until(() => document.querySelector(".mention-picker") !== null, "the picker");
    expect(text(document.querySelector(".mention-head"))).toBe(
      "This chat can't message other chats (its model has no tools). A mention here is just text.",
    );
    expect(document.querySelector('[role="listbox"]')).toBeNull();
  });

  it("a send chip tells apart two chats of one title from the shell's list", async () => {
    const sent = piece({
      from: { id: "c1", number: 2, title: "Planner" },
      to: { id: "c3", number: 3, title: "Researcher" },
      state: "queued",
    });
    state.details = [
      detail({
        messages: [
          message({ id: "u1", role: "user", content: "Tell Researcher.", turn_id: "u1" }),
          message({
            id: "s1",
            role: "assistant",
            turn_id: "u1",
            tool_calls: [{ id: "k1", name: "send_message", arguments: '{"to":"#3","text":"Hi"}' }],
          }),
          message({
            id: "t1",
            role: "tool",
            content: "Note 12 sent.",
            turn_id: "u1",
            tool_call_id: "k1",
            tool_name: "send_message",
            tool_status: "ok",
            tool_summary: "Note 12 to #3",
            sent,
          }),
          message({ id: "a1", role: "assistant", content: "Done.", turn_id: "u1" }),
        ],
      }),
    ];
    mountView({ chats: [...CHATS, conversation("c9", 9, "Researcher")] });
    await until(() => document.querySelector(".tool-fold .fold-toggle") !== null, "the fold");
    document.querySelector<HTMLButtonElement>(".tool-fold .fold-toggle")!.click();
    await until(() => document.querySelector(".tool-chip") !== null, "the chip");
    expect(text(document.querySelector(".tool-chip .chip-head"))).toContain("Sent to Researcher #3 · waiting");
  });
});
