/* M20: Regenerate in the ⋯ menu of the latest reply — never an earlier one,
 * a person's message or an automatic reply; it names the turn, leaves the
 * composer alone, asks first only when Undo would (here: the turn carried
 * mail), and a refusal before its take-back or a Stop that came first keeps
 * the reply. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, tick, unmount } from "svelte";
import type { Availability, ConversationDetail, MailPiece, Message, StreamEvent } from "./api";

const state = vi.hoisted(() => ({
  detail: null as unknown as ConversationDetail,
  availability: { available: true, reason: null } as Availability,
  sends: [] as Array<{ content: string; opts: Record<string, unknown> }>,
  events: [] as StreamEvent[],
  refusal: null as unknown,
  gets: 0,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      models: async () => [],
      conversations: {
        ...actual.api.conversations,
        get: async () => {
          state.gets += 1;
          return structuredClone(state.detail);
        },
        meta: async () => ({ id: "c1" }),
        availability: async () => structuredClone(state.availability),
        fileChanges: async () => ({
          turn_id: "u2",
          running: false,
          files: [],
          digest: "fd",
          mail: { withdrawn: [], kept: [], returned: [], answered: [], replies: [] },
          mail_digest: "md",
        }),
      },
    },
    sendMessage: ((_id: string, content: string, opts: Record<string, unknown>) => {
      state.sends.push({ content, opts });
      return (async function* () {
        if (state.refusal !== null) throw state.refusal;
        for (const event of state.events) yield event;
      })();
    }) as typeof actual.sendMessage,
    saveDraft: vi.fn(async () => ({ draft: null, composer_prefs: null })),
  };
});

vi.mock("./toggles", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./toggles")>();
  return {
    ...actual,
    loadToggles: () => ({ ...actual.DEFAULT_TOGGLES, stream: true }),
    loadStoredToggles: async () => ({ ...actual.DEFAULT_TOGGLES, stream: true }),
    saveToggles: () => {},
    readScopedItem: async () => null,
    writeScopedItem: async () => {},
  };
});

import { ApiError } from "./api";
import ChatView from "./ChatView.svelte";

let component: ReturnType<typeof mount> | null = null;

function message(overrides: Partial<Message> & Pick<Message, "id" | "role" | "content">): Message {
  return {
    reasoning: null,
    reasoning_enabled: false,
    reasoning_level: null,
    streamed: true,
    long_response: false,
    attachments: [],
    prompt_tokens: null,
    created_at: "2026-12-23T00:00:00Z",
    ...overrides,
  } as Message;
}

function detail(overrides: Partial<ConversationDetail> = {}): ConversationDetail {
  return {
    id: "c1",
    endpoint_id: "e1",
    model: "test-model",
    title: "Notes",
    created_at: "2026-12-23T00:00:00Z",
    updated_at: "2026-12-23T00:00:00Z",
    messages: [
      message({ id: "u1", role: "user", content: "first", turn_id: "u1" }),
      message({ id: "a1", role: "assistant", content: "one", turn_id: "u1" }),
      message({ id: "u2", role: "user", content: "Write a haiku about rain", turn_id: "u2" }),
      message({ id: "a2", role: "assistant", content: "two", turn_id: "u2" }),
    ],
    draft: "Write a haiku about",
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
    compact: null,
    ...overrides,
  } as ConversationDetail;
}

async function until(cond: () => boolean, what: string): Promise<void> {
  const deadline = Date.now() + 2000;
  while (!cond()) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}`);
    await new Promise((r) => setTimeout(r, 5));
    flushSync();
  }
}

async function mountView(): Promise<void> {
  component = mount(ChatView, { target: document.body, props: { id: "c1", onupdated: () => {}, onnavigate: () => {} } });
  await until(() => document.querySelector(".assistant-msg") !== null, "load");
}

function button(text: string): HTMLButtonElement | undefined {
  return [...document.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.trim() === text);
}

/* A reply's ⋯ sits inside its row; a person's message's beside it. */
function menuOf(messageId: string): HTMLButtonElement | null {
  const inside = document.querySelector<HTMLButtonElement>(`.assistant-msg[data-message-id="${messageId}"] button.more`);
  if (inside !== null) return inside;
  const row = document.querySelector(`.user-msg[data-message-id="${messageId}"]`);
  return row?.parentElement?.querySelector<HTMLButtonElement>("button.more") ?? null;
}

async function open(messageId: string): Promise<void> {
  menuOf(messageId)!.click();
  await tick();
  flushSync();
}

function composer(): HTMLTextAreaElement {
  return document.querySelector<HTMLTextAreaElement>("textarea")!;
}

const DONE = {
  type: "done",
  content: "three",
  reasoning: null,
  assistant_message: message({ id: "a3", role: "assistant", content: "three", turn_id: "u3" }),
} as unknown as StreamEvent;

beforeEach(() => {
  state.detail = detail();
  state.availability = { available: true, reason: null };
  state.sends = [];
  state.events = [DONE];
  state.refusal = null;
  state.gets = 0;
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  vi.restoreAllMocks();
});

describe("Regenerate", () => {
  it("is in the latest reply's ⋯ menu only (controls: the earlier reply, a person's message)", async () => {
    await mountView();
    await open("a2");
    expect(button("Regenerate")).toBeDefined();
    await open("a2");
    await open("a1");
    expect(button("Fork from here")).toBeDefined();
    expect(button("Regenerate")).toBeUndefined();
    await open("a1");
    await open("u2");
    expect(button("Regenerate")).toBeUndefined();
  });

  it("names the turn, asks nothing without files or mail, and leaves the composer's text", async () => {
    const confirm = vi.spyOn(window, "confirm");
    await mountView();
    await until(() => composer().value === "Write a haiku about", "the draft");
    await open("a2");
    button("Regenerate")!.click();
    await until(() => state.sends.length === 1, "the send");
    expect(confirm).not.toHaveBeenCalled();
    expect(state.sends[0].opts.regenerate).toEqual({ user_id: "u2", reply_id: "a2" });
    expect(composer().value).toBe("Write a haiku about");
  });

  it("asks first when the turn carried mail; cancelled, nothing is sent; confirmed, the digests go", async () => {
    const piece: MailPiece = {
      id: "m1",
      number: 1,
      kind: "note",
      state: "read",
      hold: null,
      from: { id: "c9", number: 2, title: "Planner" },
      to: { id: "c1", number: 1, title: "Notes" },
      request_number: null,
      text: "the plan",
      text_chars: 8,
      created_at: "2026-12-23T00:00:00Z",
    };
    state.detail = detail({ project_id: "p1" } as Partial<ConversationDetail>);
    state.detail.messages[2] = message({
      id: "u2",
      role: "user",
      content: "Write a haiku about rain",
      turn_id: "u2",
      mail: [piece],
    } as Partial<Message> & Pick<Message, "id" | "role" | "content">);
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    await mountView();
    await open("a2");
    button("Regenerate")!.click();
    await until(() => confirm.mock.calls.length === 1, "the question");
    expect(String(confirm.mock.calls[0][0])).toMatch(/^Regenerate this reply\?/);
    await tick();
    expect(state.sends).toHaveLength(0);
    confirm.mockReturnValue(true);
    await open("a2");
    button("Regenerate")!.click();
    await until(() => state.sends.length === 1, "the send");
    expect(state.sends[0].opts.regenerate).toEqual({ user_id: "u2", reply_id: "a2", files: "fd", mail: "md" });
  });

  it("is not offered on an automatic reply (control: the same turn typed by the person)", async () => {
    state.detail.messages[2] = message({
      id: "u2",
      role: "user",
      content: "",
      turn_id: "u2",
      origin: "auto",
    } as Partial<Message> & Pick<Message, "id" | "role" | "content">);
    await mountView();
    await open("a2");
    expect(button("Fork from here")).toBeDefined();
    expect(button("Regenerate")).toBeUndefined();
  });

  it("refused before its take-back (409 stale): the reply is back, the composer untouched, said so", async () => {
    state.refusal = new ApiError(409, { error: "stale" });
    await mountView();
    await until(() => composer().value === "Write a haiku about", "the draft");
    await open("a2");
    button("Regenerate")!.click();
    await until(() => document.body.textContent!.includes("nothing was regenerated"), "the notice");
    await until(() => document.querySelector('[data-message-id="a2"]') !== null, "the reply back");
    expect(composer().value).toBe("Write a haiku about");
  });

  it("refused for the write lock before its take-back: said as Regenerate's, the reply back", async () => {
    state.refusal = new ApiError(503, { error: "busy" });
    await mountView();
    await until(() => composer().value === "Write a haiku about", "the draft");
    await open("a2");
    button("Regenerate")!.click();
    await until(() => document.body.textContent!.includes("Regenerate couldn't run just now"), "the notice");
    await until(() => document.querySelector('[data-message-id="a2"]') !== null, "the reply back");
    expect(composer().value).toBe("Write a haiku about");
  });

  it("failed after its take-back: the server's draft is the composer's, the reply gone", async () => {
    const draft = "Write a haiku about rain\nWrite a haiku about";
    state.refusal = new ApiError(
      500,
      { error: "regenerate_failed" },
      {
        detail: { error: "regenerate_failed" },
        draft,
        attachment_ids: [],
        attachments: [],
        notices: [
          { code: "reply_regenerated", detail: "The earlier reply was removed.", files: null, mail: { withdrawn: [], returned: [] } },
        ],
      },
    );
    await mountView();
    await until(() => composer().value === "Write a haiku about", "the draft");
    await open("a2");
    state.detail = { ...state.detail, messages: [], draft };
    button("Regenerate")!.click();
    await until(() => composer().value === draft, "the text back");
    expect(document.querySelector('[data-message-id="a2"]')).toBeNull();
  });

  it("a Stop that came before the take-back keeps the reply", async () => {
    state.events = [{ type: "cancelled", kept: true } as unknown as StreamEvent];
    await mountView();
    await open("a2");
    button("Regenerate")!.click();
    await until(() => document.body.textContent!.includes("Stopped — the reply was kept."), "the notice");
    await until(() => document.querySelector('[data-message-id="a2"]') !== null, "the reply back");
    expect(composer().value).toBe("Write a haiku about");
  });
});
