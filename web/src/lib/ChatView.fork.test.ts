/* M18: Fork from here. The ⋯ menu on a person's message and on a reply,
 * the dialog (the dry run on open and on each model, the notices, Fork
 * waiting for "Leave out the oldest part" when too long), the new chat
 * opened; a fork's seam line and its "copied up to here" divider; Undo
 * hidden on a copied turn; "Continue with another model" in the banner. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, tick, unmount } from "svelte";
import type { Availability, ConversationDetail, ForkCheck, ForkRequest, MailPiece, Message, ModelOption } from "./api";

const state = vi.hoisted(() => ({
  detail: null as unknown as ConversationDetail,
  availability: { available: true, reason: null } as Availability,
  checks: [] as ForkRequest[],
  forks: [] as ForkRequest[],
  check: null as unknown as ForkCheck,
  models: [] as ModelOption[],
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      models: async () => structuredClone(state.models),
      conversations: {
        ...actual.api.conversations,
        get: async () => structuredClone(state.detail),
        meta: async () => ({ id: "c1" }),
        availability: async () => structuredClone(state.availability),
        forkCheck: async (_id: string, body: ForkRequest) => {
          state.checks.push(body);
          return structuredClone(state.check);
        },
        fork: async (_id: string, body: ForkRequest) => {
          state.forks.push(body);
          return { id: "c2" };
        },
      },
    },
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

let component: ReturnType<typeof mount> | null = null;
let navigated: unknown[] = [];

function message(overrides: Partial<Message> & Pick<Message, "id" | "role" | "content">): Message {
  return {
    reasoning: null,
    reasoning_enabled: false,
    reasoning_level: null,
    streamed: true,
    long_response: false,
    attachments: [],
    prompt_tokens: null,
    created_at: "2026-12-20T00:00:00Z",
    ...overrides,
  } as Message;
}

function detail(overrides: Partial<ConversationDetail> = {}): ConversationDetail {
  return {
    id: "c1",
    endpoint_id: "e1",
    model: "test-model",
    title: "Notes",
    created_at: "2026-12-20T00:00:00Z",
    updated_at: "2026-12-20T00:00:00Z",
    messages: [
      message({ id: "u1", role: "user", content: "question", turn_id: "u1" }),
      message({ id: "a1", role: "assistant", content: "answer", turn_id: "u1" }),
    ],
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
    compact: null,
    ...overrides,
  } as ConversationDetail;
}

const FITS: ForkCheck = {
  fits: true,
  estimate: 100,
  room: 1000,
  context_length: 2000,
  reserved: 1000,
  leave_out: null,
  copied_turns: 1,
  draft_attachments: 0,
  other_endpoint: null,
  replays_reasoning: false,
};

async function until(cond: () => boolean, what: string): Promise<void> {
  const deadline = Date.now() + 2000;
  while (!cond()) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}`);
    await new Promise((r) => setTimeout(r, 5));
    flushSync();
  }
}

async function mountView(): Promise<void> {
  component = mount(ChatView, {
    target: document.body,
    props: { id: "c1", onupdated: () => {}, onnavigate: (route: unknown) => navigated.push(route) },
  });
  await until(() => document.querySelector(".assistant-msg") !== null || document.querySelector(".banner") !== null, "load");
}

function moreButtons(): HTMLButtonElement[] {
  return [...document.querySelectorAll<HTMLButtonElement>("button.more")];
}

function button(text: string): HTMLButtonElement | undefined {
  return [...document.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.trim() === text);
}

beforeEach(() => {
  state.detail = detail();
  state.availability = { available: true, reason: null };
  state.checks = [];
  state.forks = [];
  state.check = structuredClone(FITS);
  state.models = [
    { endpoint_id: "e1", endpoint_name: "Local", model: "test-model", display_name: "Test", vision: false },
    { endpoint_id: "e2", endpoint_name: "Other box", model: "big", display_name: "Big", vision: false },
  ] as ModelOption[];
  navigated = [];
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("Fork from here", () => {
  it("is in a ⋯ menu on a person's message and on a reply, closed by Escape", async () => {
    await mountView();
    expect(moreButtons()).toHaveLength(2);
    moreButtons()[1].click();
    await tick();
    await tick();
    flushSync();
    expect(button("Fork from here")).toBeDefined();
    expect(moreButtons()[1].getAttribute("aria-expanded")).toBe("true");
    expect(document.activeElement).toBe(button("Fork from here"));
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    flushSync();
    expect(button("Fork from here")).toBeUndefined();
    expect(document.activeElement).toBe(moreButtons()[1]);
  });

  it("opens upward when the chat has no room for it below (control: room, downward)", async () => {
    await mountView();
    const rect = (bottom: number) => ({ bottom, top: bottom - 20, left: 0, right: 0, width: 0, height: 20, x: 0, y: 0, toJSON: () => ({}) }) as DOMRect;
    const scroller = moreButtons()[1].closest(".scroll") as HTMLElement;
    scroller.getBoundingClientRect = () => rect(600);
    const opened = async (buttonBottom: number) => {
      moreButtons()[1].getBoundingClientRect = () => rect(buttonBottom);
      moreButtons()[1].click();
      await tick();
      flushSync();
      const up = document.querySelector(".more-menu")!.classList.contains("up");
      moreButtons()[1].click();
      await tick();
      flushSync();
      return up;
    };
    expect(await opened(300)).toBe(false);
    expect(await opened(580)).toBe(true);
  });

  it("checks the fork on open and on another model, then forks and opens the new chat", async () => {
    await mountView();
    moreButtons()[1].click();
    flushSync();
    button("Fork from here")!.click();
    await until(() => state.checks.length === 1, "the dry run");
    expect(state.checks[0]).toMatchObject({ at_message_id: "a1", endpoint_id: "e1", model: "test-model" });
    const title = document.querySelector<HTMLInputElement>("dialog.fork input[type=text]")!;
    expect(title.value).toBe("Notes (fork)");
    state.check = { ...FITS, other_endpoint: { id: "e2", name: "Other box" } };
    const select = document.querySelector<HTMLSelectElement>("dialog.fork select")!;
    select.value = select.options[0].value.startsWith("e2") ? select.options[0].value : select.options[1].value;
    select.dispatchEvent(new Event("change"));
    await until(() => state.checks.length === 2, "the second dry run");
    expect(state.checks[1]).toMatchObject({ endpoint_id: "e2", model: "big" });
    await until(() => document.body.textContent!.includes("will be sent to Other box"), "the endpoint notice");
    button("Fork")!.click();
    await until(() => navigated.length === 1, "the new chat");
    expect(state.forks[0]).toMatchObject({ at_message_id: "a1", endpoint_id: "e2", leave_out_oldest: false });
    expect(navigated[0]).toEqual({ kind: "chat", id: "c2" });
  });

  it("lists only live models, grouped by endpoint like the new-chat picker, starting on the first live one", async () => {
    state.models = [
      { endpoint_id: "e1", endpoint_name: "Local", model: "test-model", display_name: "Test", vision: false, live: false },
      { endpoint_id: "e1", endpoint_name: "Local", model: "small", display_name: "Small", vision: false, live: true },
      { endpoint_id: "e2", endpoint_name: "Other box", model: "big", display_name: "Big", vision: false, live: null },
      { endpoint_id: "e2", endpoint_name: "Other box", model: "gone", display_name: "Gone", vision: false, live: false },
    ] as ModelOption[];
    await mountView();
    moreButtons()[1].click();
    flushSync();
    button("Fork from here")!.click();
    await until(() => state.checks.length === 1, "the dry run");
    const select = document.querySelector<HTMLSelectElement>("dialog.fork select")!;
    expect([...select.querySelectorAll("optgroup")].map((g) => [g.label, [...g.querySelectorAll("option")].map((o) => o.textContent)])).toEqual([
      ["Local", ["Small"]],
      ["Other box", ["Big"]],
    ]);
    expect(state.checks[0]).toMatchObject({ endpoint_id: "e1", model: "small" });
  });

  it("with no live model, says so and offers no Fork", async () => {
    state.models = [
      { endpoint_id: "e1", endpoint_name: "Local", model: "test-model", display_name: "Test", vision: false, live: false },
    ] as ModelOption[];
    await mountView();
    moreButtons()[1].click();
    flushSync();
    button("Fork from here")!.click();
    await until(() => document.body.textContent!.includes("All models are currently unavailable."), "the note");
    expect(state.checks).toHaveLength(0);
    expect(button("Fork")!.getAttribute("aria-disabled")).toBe("true");
  });

  it("on a person's message says it becomes the draft and what isn't copied", async () => {
    state.check = { ...FITS, copied_turns: 0, draft_attachments: 2 };
    await mountView();
    moreButtons()[0].click();
    flushSync();
    button("Fork from here")!.click();
    await until(() => state.checks.length === 1, "the dry run");
    await until(() => document.body.textContent!.includes("becomes the new chat's draft"), "the draft note");
    expect(state.checks[0].at_message_id).toBe("u1");
    expect(document.body.textContent).toContain("Its 2 attachments aren't copied");
  });

  it("too long: Fork waits until Leave out the oldest part is ticked (unticked by default)", async () => {
    state.check = { ...FITS, fits: false, estimate: 5000, leave_out: { left_out: 3, kept: 1, estimate: 900 } };
    await mountView();
    moreButtons()[1].click();
    flushSync();
    button("Fork from here")!.click();
    await until(() => document.querySelector("dialog.fork .leave-out input") !== null, "the leave-out box");
    const box = document.querySelector<HTMLInputElement>("dialog.fork .leave-out input")!;
    expect(box.checked).toBe(false);
    expect(button("Fork")!.getAttribute("aria-disabled")).toBe("true");
    button("Fork")!.click();
    await new Promise((r) => setTimeout(r, 20));
    expect(state.forks).toHaveLength(0);
    expect(document.body.textContent).toContain("About 5,000 tokens");
    box.click();
    flushSync();
    expect(button("Fork")!.getAttribute("aria-disabled")).toBeNull();
    button("Fork")!.click();
    await until(() => state.forks.length === 1, "the fork");
    expect(state.forks[0].leave_out_oldest).toBe(true);
  });

  it("too long with nothing to leave out: only an earlier message helps", async () => {
    state.check = { ...FITS, fits: false, estimate: 5000, leave_out: null };
    await mountView();
    moreButtons()[1].click();
    flushSync();
    button("Fork from here")!.click();
    await until(() => document.body.textContent!.includes("Fork from an earlier message instead"), "the refusal");
    expect(document.querySelector("dialog.fork .leave-out")).toBeNull();
    expect(button("Fork")!.getAttribute("aria-disabled")).toBe("true");
  });
});

describe("a fork's own page", () => {
  const forked = (id: string | null) =>
    detail({
      forked_from: { id, number: 3, title: "Source", at: "2026-12-20T00:00:00Z" },
      messages: [
        message({ id: "u1", role: "user", content: "question", turn_id: "u1", copied: true }),
        message({ id: "a1", role: "assistant", content: "answer", turn_id: "u1", copied: true }),
      ],
    });

  it("a frozen request it carried offers no Answer, no Dismiss and no link to its sender (control: a live one links)", async () => {
    const frozen = (fromId: string | null): MailPiece => ({
      id: "k1",
      number: 7,
      kind: "request",
      state: "read",
      hold: null,
      from: { id: fromId, number: 4, title: "Critic" },
      to: { id: null, number: 3, title: "Source" },
      request_number: null,
      text: "Can you check this?",
      text_chars: 19,
      created_at: "2026-12-20T00:00:00Z",
    });
    const carrying = (fromId: string | null) =>
      detail({
        forked_from: { id: "c0", number: 3, title: "Source", at: "2026-12-20T00:00:00Z" },
        messages: [
          message({ id: "u1", role: "user", content: "", turn_id: "u1", copied: true, mail: [frozen(fromId)] }),
          message({ id: "a1", role: "assistant", content: "Checked.", turn_id: "u1", copied: true }),
        ],
      });
    state.detail = carrying(null);
    await mountView();
    const block = document.querySelector(".mail-block")!;
    expect(block.textContent).toContain("Critic");
    expect(block.querySelector("a.mail-from")).toBeNull();
    const words = [...document.querySelectorAll("button")].map((b) => b.textContent?.trim() ?? "");
    expect(words.filter((w) => /^(Answer|Dismiss)/.test(w))).toEqual([]);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.detail = carrying("c4");
    await mountView();
    expect(document.querySelector(".mail-block a.mail-from")).not.toBeNull();
  });

  it("labels a copied reply with the model that wrote it, only when that differs from the chat's", async () => {
    state.detail = detail({
      model: "test-model",
      forked_from: { id: "c0", number: 3, title: "Source", at: "2026-12-20T00:00:00Z" },
      messages: [
        message({ id: "u1", role: "user", content: "q1", turn_id: "u1", copied: true }),
        message({ id: "a1", role: "assistant", content: "from old", turn_id: "u1", copied: true, copied_model: "old-model" }),
        message({ id: "u2", role: "user", content: "q2", turn_id: "u2", copied: true }),
        message({ id: "a2", role: "assistant", content: "same", turn_id: "u2", copied: true, copied_model: "test-model" }),
        message({ id: "u3", role: "user", content: "q3", turn_id: "u3" }),
        message({ id: "a3", role: "assistant", content: "new", turn_id: "u3" }),
      ],
    });
    await mountView();
    const labels = [...document.querySelectorAll(".copied-model")].map((l) => l.textContent);
    expect(labels).toEqual(["Written by old-model"]);
    expect(document.querySelector(".copied-model")!.getAttribute("title")).toBe("Written by old-model");
  });

  it("names its source with a link, and marks where the copy ends", async () => {
    state.detail = forked("c0");
    await mountView();
    const link = document.querySelector<HTMLAnchorElement>(".forked-from a")!;
    expect(link.textContent).toContain("Copied from chat #3 “Source”");
    link.click();
    expect(navigated).toEqual([{ kind: "chat", id: "c0" }]);
    expect(document.querySelectorAll(".copied-seam")).toHaveLength(1);
    expect(document.querySelector(".copied-mail")).toBeNull();
  });

  it("says where mail sent before the copy stays, when a copied reply sent some (control above: none sent, no line)", async () => {
    state.detail = detail({
      forked_from: { id: null, number: 3, title: "Source", at: "2026-12-20T00:00:00Z" },
      messages: [
        message({ id: "u1", role: "user", content: "tell #4", turn_id: "u1", copied: true }),
        message({ id: "s1", role: "assistant", content: "", turn_id: "u1", copied: true, tool_calls: [{ id: "k", name: "send_message", arguments: "{}" }] }),
        message({ id: "t1", role: "tool", content: "Sent.", turn_id: "u1", copied: true, tool_name: "send_message", tool_call_id: "k", tool_status: "ok" }),
        message({ id: "a1", role: "assistant", content: "Told them.", turn_id: "u1", copied: true }),
      ],
    });
    await mountView();
    expect(document.querySelector(".copied-mail")?.textContent).toBe("Mail sent before this point stays with chat #3.");
  });

  it("a deleted source is named without a link (control: same words)", async () => {
    state.detail = forked(null);
    await mountView();
    expect(document.querySelector(".forked-from a")).toBeNull();
    expect(document.querySelector(".forked-from")!.textContent).toContain("Copied from chat #3 “Source”");
  });

  it("offers no Undo on a copied turn (control: an own turn has it)", async () => {
    state.detail = forked("c0");
    await mountView();
    expect(button("Undo")).toBeUndefined();
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.detail = detail();
    await mountView();
    expect(button("Undo")).toBeDefined();
  });
});

describe("a chat whose model is gone", () => {
  it("offers Continue with another model, forking at the last reply", async () => {
    state.availability = { available: false, reason: "endpoint_removed" };
    await mountView();
    await until(() => button("Continue with another model") !== undefined, "the banner action");
    button("Continue with another model")!.click();
    await until(() => state.checks.length === 1, "the dry run");
    expect(state.checks[0].at_message_id).toBe("a1");
  });
});
