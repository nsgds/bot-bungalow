/* ChatView and a reply that proposed file changes instead of making them,
 * against a scripted ./api module.
 *
 * Pinned here: the reply's proposals are a callout at its top, above its
 * fold, a line each with Apply, and with two or more open one Apply all;
 * the fold counts them as proposed, never failed, and their chips carry
 * the same lines; applying one lists it in the files callout at once, as
 * the reply's own changes are, with the reply's Undo, and the refetch
 * keeps it there; an Apply in the callout shows on the chip too; Apply all
 * lists them first and reports where it stopped; while the reply still
 * runs its Apply waits, and its landing frees it. While it streams, a
 * write kept as a proposal (its event's `proposal`) reads as one, never
 * dashed as a failure, and so does one proposed already
 * (`proposal_duplicate`), whatever the summary says. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount, unmount } from "svelte";
import { ApiError, type Availability, type ConversationDetail, type Message, type ProposalRef, type StreamEvent, type ToolChange } from "./api";

interface Gate {
  promise: Promise<void>;
  release: () => void;
}

const state = vi.hoisted(() => ({
  details: [] as ConversationDetail[],
  getCalls: 0,
  getGate: null as Promise<void> | null,
  script: [] as Array<StreamEvent | { promise: Promise<void>; release: () => void }>,
  calls: [] as Array<{ kind: string; id: string; body: Record<string, unknown> }>,
  applies: [] as unknown[],
  applyAlls: [] as unknown[],
  gets: {} as Record<string, unknown>,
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
  const answer = async (queue: unknown[]) => {
    const next = queue.shift();
    if (next instanceof Error) throw next;
    if (next === undefined) throw new Error("nothing scripted");
    return structuredClone(next);
  };
  return {
    ...actual,
    api: {
      ...actual.api,
      conversations: {
        ...actual.api.conversations,
        get: async (): Promise<ConversationDetail> => {
          const index = Math.min(state.getCalls, state.details.length - 1);
          state.getCalls += 1;
          const value = structuredClone(state.details[index]);
          if (state.getCalls > 1 && state.getGate !== null) await state.getGate;
          return value;
        },
        meta: async () => ({ id: "c1" }),
        availability: async (): Promise<Availability> => ({ available: true, reason: null }),
        fileChanges: async () => ({ files: [] }),
        getToolResult: async (_id: string, messageId: string) => ({ id: messageId, content: "full" }),
      },
      proposals: {
        get: async (_c: string, id: string) => {
          state.calls.push({ kind: "get", id, body: {} });
          const next = state.gets[id];
          if (next === undefined) throw new Error("nothing scripted");
          return structuredClone(next);
        },
        apply: async (_c: string, id: string, opts: Record<string, unknown> = {}) => {
          state.calls.push({ kind: "apply", id, body: { ...opts } });
          return answer(state.applies);
        },
        applyAll: async (_c: string, turnId: string, opts: Record<string, unknown> = {}) => {
          state.calls.push({ kind: "applyAll", id: turnId, body: { ...opts } });
          return answer(state.applyAlls);
        },
      },
    },
    reattachStream: () => scripted(),
    sendMessage: (() => scripted()) as unknown as typeof actual.sendMessage,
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
import { deliverFeedEvent } from "./projectFeed.svelte";

function gate(): Gate {
  let release: () => void = () => {};
  const promise = new Promise<void>((resolve) => (release = resolve));
  return { promise, release };
}

function tool(name: string) {
  return { type: "function" as const, function: { name, description: "d", parameters: {} } };
}

function detail(overrides: Partial<ConversationDetail>): ConversationDetail {
  return {
    id: "c1",
    endpoint_id: "e1",
    model: "test-model",
    title: "Planner",
    system_prompt_name: null,
    project_id: "p1",
    project_number: 1,
    created_at: "2026-10-02T00:00:00Z",
    updated_at: "2026-10-02T00:00:00Z",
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
    tools: [tool("read_file"), tool("write_file"), tool("edit_file")],
    tools_changed: null,
    relayed_context: true,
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
    created_at: "2026-10-02T00:00:00Z",
    ...overrides,
  };
}

function ref(id: string, path: string, applied: ProposalRef["applied"] = null): ProposalRef {
  return { id, path, action: "edit", file_id: `f-${id}`, new_file: false, applied };
}

function change(id: string, path: string, number: number): ToolChange {
  return {
    file_id: `f-${id}`,
    path,
    version_id: `v-${id}-${number}`,
    number,
    parent_version_id: `v-${id}-${number - 1}`,
    turn_base_version_id: `v-${id}-${number - 1}`,
    action: "edited",
    latest_number: number,
    gone: false,
    version_gone: false,
    undone: false,
  };
}

/* A reply whose two edits were kept as proposals, then its answer; `a`
 * as applied when given. */
function proposedTurn(applied: { a?: number } = {}): Message[] {
  const refused = (id: string, callId: string, path: string, number?: number) =>
    message({
      id,
      role: "tool",
      content: "Kept as a proposal.",
      turn_id: "u1",
      tool_call_id: callId,
      tool_name: "edit_file",
      tool_status: "error",
      tool_summary: "Proposed: not changed until you apply it",
      content_chars: 19,
      change: number === undefined ? null : change(id, path, number),
      proposal: ref(id, path, number === undefined ? null : { version_id: `v-${id}-${number}`, number }),
    });
  return [
    message({ id: "u1", role: "user", content: "tidy the notes", turn_id: "u1" }),
    message({
      id: "s1",
      role: "assistant",
      turn_id: "u1",
      tool_calls: [
        { id: "c1", name: "edit_file", arguments: '{"path":"notes/a.md","old_text":"x","new_text":"y"}' },
        { id: "c2", name: "edit_file", arguments: '{"path":"notes/b.md","old_text":"x","new_text":"y"}' },
      ],
    }),
    refused("t1", "c1", "notes/a.md", applied.a),
    refused("t2", "c2", "notes/b.md"),
    message({ id: "f1", role: "assistant", content: "I proposed two edits.", turn_id: "u1" }),
  ];
}

async function until(cond: () => boolean, what: string, timeoutMs = 2000): Promise<void> {
  for (let i = 0; i < timeoutMs / 5; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

function readable(node: Element | null): string {
  if (node === null) return "";
  const clone = node.cloneNode(true) as HTMLElement;
  clone.querySelectorAll(".sr-only, .proposal-said").forEach((hidden) => hidden.remove());
  return clone.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

const proposed = () => document.querySelector(".messages .proposed-changes");
const proposedLines = () => [...(proposed()?.querySelectorAll(".proposal-list > li") ?? [])].map(readable);
const changedLines = () => [...document.querySelectorAll(".changed-files .callout-files > li")].map(readable);
const foldButton = () => document.querySelector<HTMLButtonElement>(".fold-toggle");

let component: Record<string, unknown> | null = null;

function mountView(): void {
  component = mount(ChatView, { target: document.body, props: { id: "c1", onupdated: () => {} } });
}

const realConfirm = globalThis.confirm;

beforeEach(() => {
  document.body.innerHTML = "";
  state.details = [];
  state.getCalls = 0;
  state.getGate = null;
  state.script = [];
  state.calls = [];
  state.applies = [];
  state.applyAlls = [];
  state.gets = {};
  globalThis.confirm = () => false;
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  globalThis.confirm = realConfirm;
});

describe("a reply that proposed file changes", () => {
  it("a callout at its top, above its fold: a line each, one Apply all; the fold says proposed, never failed; the chips carry the lines", async () => {
    state.details = [detail({ messages: proposedTurn() })];
    mountView();
    await until(() => proposed() !== null, "the callout");
    const callout = proposed()!;
    expect(callout.previousElementSibling?.classList.contains("user-tools")).toBe(true);
    expect(callout.previousElementSibling?.previousElementSibling?.classList.contains("user-msg")).toBe(true);
    expect(callout.nextElementSibling).toBe(document.querySelector(".tool-fold"));
    expect(proposedLines()).toEqual(["Edit notes/a.md · Show change · Apply", "Edit notes/b.md · Show change · Apply"]);
    expect(callout.querySelector("button.apply-all")?.textContent).toBe("Apply all 2 changes");
    expect(document.querySelector(".changed-files")).toBeNull();
    expect(foldButton()!.textContent?.replace(/\s+/g, " ").trim()).toBe("▸ 1 step · proposed 2 changes");
    foldButton()!.click();
    await until(() => document.querySelectorAll(".tool-chip .proposal-line").length === 2, "the chips' lines");
    expect([...document.querySelectorAll(".tool-chip")].some((chip) => chip.classList.contains("error"))).toBe(false);
  });

  it("applying one lists it in the files callout at once, with the reply's Undo, and the refetch keeps it; the chip shows it too", async () => {
    const held = gate();
    state.details = [detail({ messages: proposedTurn() }), detail({ messages: proposedTurn({ a: 4 }) })];
    state.getGate = held.promise;
    state.applies = [
      {
        proposal: { ...ref("t1", "notes/a.md", { version_id: "v-t1-4", number: 4 }), current: null, proposed: null, can_apply: false, why_not: "applied", changed_since: false },
        change: change("t1", "notes/a.md", 4),
      },
    ];
    mountView();
    await until(() => proposed() !== null, "the callout");
    foldButton()!.click();
    await until(() => document.querySelectorAll(".tool-chip .proposal-line").length === 2, "the chips");
    proposed()!.querySelector<HTMLButtonElement>(".proposal-apply")!.click();
    await until(() => changedLines().length === 1, "the files callout, before the refetch");
    expect(state.getCalls).toBe(2);
    expect(changedLines()).toEqual(["Changed notes/a.md v4 · Show changes · Open"]);
    expect(document.querySelector(".changed-files button.callout-undo")).not.toBeNull();
    expect(proposedLines()[0]).toBe("Edit notes/a.md · Applied · v4 · Open");
    expect(readable(document.querySelector(".tool-chip .proposal-line"))).toBe("Edit notes/a.md · Applied · v4 · Open");
    /* One open now: no Apply all. */
    expect(proposed()!.querySelector("button.apply-all")).toBeNull();
    held.release();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(changedLines()).toEqual(["Changed notes/a.md v4 · Show changes · Open"]);
    expect(proposedLines()[0]).toBe("Edit notes/a.md · Applied · v4 · Open");
    expect(state.calls.filter((call) => call.kind !== "get")).toEqual([{ kind: "apply", id: "t1", body: {} }]);
  });

  it("an Apply made elsewhere reaches the open chat when the feed says its project's files changed; another project's doesn't", async () => {
    state.details = [detail({ messages: proposedTurn() }), detail({ messages: proposedTurn({ a: 4 }) })];
    mountView();
    await until(() => proposed() !== null, "the callout");
    expect(changedLines()).toEqual([]);
    deliverFeedEvent({ type: "files", project: "p2" });
    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(state.getCalls).toBe(1);
    deliverFeedEvent({ type: "files", project: "p1" });
    deliverFeedEvent({ type: "files", project: "p1" });
    await until(() => changedLines().length === 1, "the files callout");
    expect(changedLines()).toEqual(["Changed notes/a.md v4 · Show changes · Open"]);
    expect(proposedLines()[0]).toBe("Edit notes/a.md · Applied · v4 · Open");
    expect(proposed()!.querySelector("button.apply-all")).toBeNull();
    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(state.getCalls).toBe(2);
    expect(state.calls.filter((call) => call.kind !== "get")).toEqual([]);
  });

  it("Apply all lists them first, with why, then reports where it stopped", async () => {
    state.details = [detail({ messages: proposedTurn() })];
    const fetched = (id: string, path: string) => ({
      ...ref(id, path),
      reason: "context",
      current: { version_id: `v-${id}-1`, number: 1, text: "x\n" },
      proposed: { text: "y\n" },
      can_apply: true,
      why_not: null,
      changed_since: false,
    });
    state.gets = { t1: fetched("t1", "notes/a.md"), t2: fetched("t2", "notes/b.md") };
    state.applies = [new ApiError(422, { error: "not_found", message: "Couldn't edit notes/a.md: not found" }, { detail: { error: "not_found", message: "Couldn't edit notes/a.md: not found" } })];
    mountView();
    await until(() => proposed() !== null, "the callout");
    proposed()!.querySelector<HTMLButtonElement>("button.apply-all")!.click();
    const list = () => document.querySelector("dialog.apply-all");
    await until(() => list()?.querySelector("header button.proposal-apply") != null, "the list");
    expect(readable(list()!.querySelector(".apply-all-body > .proposal-note"))).toBe(
      "This chat has received messages from other chats.",
    );
    expect([...list()!.querySelectorAll(".apply-all-list > li")].map(readable)).toEqual([
      "Edit notes/a.md · +1 −1",
      "Edit notes/b.md · +1 −1",
    ]);
    list()!.querySelector<HTMLButtonElement>("header button.proposal-apply")!.click();
    await until(() => readable(proposed()!.querySelector(".apply-report")) !== "", "the report");
    expect(state.calls.filter((call) => call.kind !== "get")).toEqual([{ kind: "apply", id: "t1", body: {} }]);
    expect(readable(proposed()!.querySelector(".apply-report"))).toBe(
      "Nothing was applied. Stopped at notes/a.md: there's no such file in the project. The one after it can still be applied on its own.",
    );
  });

  it("live: a write kept as a proposal reads as one, never dashed, and so does one proposed already; a real failure is dashed (control); hidden characters are markers", async () => {
    const held = gate();
    state.details = [
      detail({ messages: [message({ id: "u1", role: "user", content: "tidy", turn_id: "u1" })], generating: true, generation_id: "g1" }),
      detail({ messages: proposedTurn() }),
    ];
    state.script = [
      { type: "tool_call", step: 1, index: 0, call_id: "c1", name: "edit_file", summary: "Editing notes/a.md" },
      { type: "tool_call", step: 1, index: 1, call_id: "c2", name: "edit_file", summary: "Editing notes/a.md" },
      { type: "tool_call", step: 1, index: 2, call_id: "c3", name: "read_file", summary: "Reading notes/c.md" },
      {
        type: "tool_result",
        step: 1,
        call_id: "c1",
        row_id: "t1",
        ok: false,
        summary: "Proposed: not changed until you apply it",
        proposal: { ...ref("t1", "notes/a\u3164.md"), action: "write", new_file: true, reason: "carried" },
      },
      { type: "tool_result", step: 1, call_id: "c2", row_id: "t2", ok: false, summary: "Some later wording", proposal: null, proposal_duplicate: true },
      { type: "tool_result", step: 1, call_id: "c3", row_id: "t3", ok: false, summary: "Couldn't read notes/c\u200B.md: not found" },
      held,
      { type: "done", content: "I proposed an edit.", reasoning: null, finish_reason: "stop", prompt_tokens: null, turn_id: "u1", steps: 1 },
    ];
    mountView();
    const chips = () => [...document.querySelectorAll(".live-chip")];
    await until(() => chips().length === 3 && chips().every((chip) => !chip.querySelector(".pending")), "the live chips");
    expect(chips().map((chip) => chip.textContent?.replace(/\s+/g, " ").trim())).toEqual([
      "Proposed: not changed until you apply it · Create notes/a⟨U+3164⟩.md",
      "Some later wording",
      "Couldn't read notes/c⟨U+200B⟩.md: not found",
    ]);
    expect(chips().map((chip) => chip.classList.contains("error"))).toEqual([false, false, true]);
    /* Apply comes with the stored chip, once the reply lands. */
    expect(document.querySelector(".live-chip button")).toBeNull();
    held.release();
    await until(() => document.querySelector(".live-chip") === null && proposed() !== null, "landed");
    expect(proposed()!.querySelector<HTMLButtonElement>(".proposal-apply")!.getAttribute("aria-disabled")).toBeNull();
  });

  it("while the reply still runs, its Apply waits; its landing frees it", async () => {
    const held = gate();
    const landed = proposedTurn();
    state.details = [detail({ messages: landed, generating: true, generation_id: "g1" }), detail({ messages: landed })];
    state.script = [held, { type: "done", content: "I proposed two edits.", reasoning: null, finish_reason: "stop", prompt_tokens: null, turn_id: "u1", steps: 1 }];
    mountView();
    await until(() => proposed() !== null, "the callout");
    const apply = () => proposed()!.querySelector<HTMLButtonElement>(".proposal-apply")!;
    expect(apply().getAttribute("aria-disabled")).toBe("true");
    expect(proposed()!.querySelector("button.apply-all")!.getAttribute("aria-disabled")).toBe("true");
    expect(proposed()!.querySelector(".proposal-said")?.textContent).toBe(
      "This reply is still running. Apply once it has finished.",
    );
    apply().click();
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(state.calls).toEqual([]);
    held.release();
    await until(() => proposed() !== null && apply().getAttribute("aria-disabled") === null, "landed");
    expect(proposed()!.querySelector(".proposal-said")).toBeNull();
  });

  it("a change's view opened while the reply runs says so once; when it lands it is fetched again and offers Apply", async () => {
    const held = gate();
    const landed = proposedTurn();
    const fetched = (whyNot: "turn_running" | null) => ({
      ...ref("t1", "notes/a.md"),
      current: { version_id: "v-t1-1", number: 1, text: "x\n" },
      proposed: { text: "y\n" },
      can_apply: whyNot === null,
      why_not: whyNot,
      changed_since: false,
    });
    state.details = [detail({ messages: landed, generating: true, generation_id: "g1" }), detail({ messages: landed })];
    state.script = [held, { type: "done", content: "I proposed two edits.", reasoning: null, finish_reason: "stop", prompt_tokens: null, turn_id: "u1", steps: 1 }];
    state.gets = { t1: fetched("turn_running") };
    mountView();
    await until(() => proposed() !== null, "the callout");
    [...proposed()!.querySelectorAll<HTMLButtonElement>(".proposal-line button")].find((node) => node.textContent?.startsWith("Show change"))!.click();
    const dialog = () => document.querySelector("dialog.proposal");
    const running = () =>
      [...(dialog()?.querySelectorAll(".proposal-note") ?? [])].filter(
        (node) => node.textContent === "This reply is still running. Apply once it has finished.",
      ).length;
    await until(() => dialog()?.querySelector(".diff") != null, "the change");
    expect(running()).toBe(1);
    expect(dialog()!.querySelector("button.proposal-apply")).toBeNull();
    state.gets = { t1: fetched(null) };
    held.release();
    await until(() => dialog()?.querySelector("button.proposal-apply") != null, "Apply once landed");
    expect(running()).toBe(0);
    /* The view's two reads, and the landed reply's open proposals read once. */
    expect(state.calls.filter((call) => call.kind === "get" && call.id === "t1")).toHaveLength(3);
  });
});

describe("proposals that can't apply, read on opening the chat", () => {
  const read = (id: string, path: string, whyNot: "no_change" | null) => ({
    ...ref(id, path),
    current: { version_id: `v-${id}-1`, number: 1, text: "y\n" },
    proposed: { text: "y\n" },
    can_apply: whyNot === null,
    why_not: whyNot,
    changed_since: false,
  });
  const line = () => [...document.querySelectorAll(".unapplied-line")].map(readable);
  const title = () => readable(proposed()?.querySelector(".callout-title") ?? null);

  async function opened(): Promise<void> {
    mountView();
    await until(() => proposed() !== null, "the callout");
    await until(() => state.calls.filter((call) => call.kind === "get").length >= 2, "the reads");
    await new Promise((resolve) => setTimeout(resolve, 20));
  }

  it("ones that would change nothing are not counted by the title, the line or Apply all, and again after a reload", async () => {
    state.details = [detail({ messages: proposedTurn() })];
    state.gets = { t1: read("t1", "notes/a.md", "no_change"), t2: read("t2", "notes/b.md", "no_change") };
    for (let load = 0; load < 2; load++) {
      state.calls = [];
      await opened();
      expect(title()).toBe("This reply proposed 2 file changes");
      expect(line()).toEqual([]);
      expect(proposed()!.querySelector("button.apply-all")).toBeNull();
      unmount(component!);
      component = null;
    }
    expect(state.calls.every((call) => call.kind === "get")).toBe(true);
  });

  it("one closed and one open: the open one alone is counted", async () => {
    state.details = [detail({ messages: proposedTurn() })];
    state.gets = { t1: read("t1", "notes/a.md", null), t2: read("t2", "notes/b.md", "no_change") };
    await opened();
    expect(title()).toBe("Not changed yet: this reply proposed 2 file changes");
    expect(line()).toEqual(["Nothing was changed by this reply. 1 of its proposed changes is above, waiting for you to apply it."]);
    expect(proposed()!.querySelector("button.apply-all")).toBeNull();
  });

  it("only the latest replies' proposals are read, each once", async () => {
    const older = (n: number): Message[] =>
      proposedTurn().map((row) => ({
        ...row,
        id: `${row.id}-${n}`,
        turn_id: `u1-${n}`,
        ...(row.proposal ? { proposal: { ...row.proposal, id: `${row.proposal.id}-${n}` } } : {}),
      }));
    state.details = [detail({ messages: [...older(1), ...older(2), ...older(3), ...older(4)] })];
    mountView();
    await until(() => proposed() !== null, "the callout");
    await new Promise((resolve) => setTimeout(resolve, 60));
    const ids = state.calls.filter((call) => call.kind === "get").map((call) => call.id);
    expect(ids.sort()).toEqual(["t1-2", "t1-3", "t1-4", "t2-2", "t2-3", "t2-4"]);
  });
});

describe("the line under a reply whose proposals wait", () => {
  const ALL = "Nothing was changed by this reply. Its proposed changes are above, waiting for you to apply them.";
  const line = () => [...document.querySelectorAll(".unapplied-line")].map(readable);

  it("under the reply's text while none is applied; a mix counts those still waiting, and no longer says nothing changed; none once all are", async () => {
    const cases: Array<[Message[], string[]]> = [
      [proposedTurn(), [ALL]],
      [proposedTurn({ a: 4 }), ["1 of its proposed changes is above, waiting for you to apply it."]],
      [
        proposedTurn({ a: 4 }).map((row) =>
          row.id === "t2"
            ? { ...row, change: change("t2", "notes/b.md", 2), proposal: ref("t2", "notes/b.md", { version_id: "v-t2-2", number: 2 }) }
            : row,
        ),
        [],
      ],
    ];
    for (const [messages, expected] of cases) {
      state.getCalls = 0;
      state.details = [detail({ messages })];
      mountView();
      await until(() => proposed() !== null, "the callout");
      expect(line()).toEqual(expected);
      if (expected.length > 0) {
        /* After the reply's text, in its bubble. */
        const node = document.querySelector(".unapplied-line")!;
        expect(node.closest(".assistant-msg")?.getAttribute("data-message-id")).toBe("f1");
        expect(node.previousElementSibling?.textContent).toContain("I proposed two edits.");
      }
      unmount(component!);
      component = null;
      document.body.innerHTML = "";
    }
  });

  it("a proposal that can never apply is not waiting: with the rest applied, the line goes", async () => {
    state.details = [detail({ messages: proposedTurn({ a: 4 }) })];
    state.applies = [new ApiError(422, { error: "no_change" }, { detail: { error: "no_change" } })];
    mountView();
    await until(() => proposed() !== null, "the callout");
    expect(line()).toEqual(["1 of its proposed changes is above, waiting for you to apply it."]);
    const open = [...document.querySelectorAll<HTMLButtonElement>(".proposed-changes button.proposal-apply")];
    expect(open).toHaveLength(1);
    open[0].click();
    await until(() => line().length === 0, "the line gone");
    expect(proposed()?.querySelector(".callout-title")?.textContent?.trim()).toBe("This reply proposed 2 file changes");
  });

  it("a reply with no proposals has none, whatever else its turn did", async () => {
    state.details = [
      detail({
        messages: [
          message({ id: "u1", role: "user", content: "hello", turn_id: "u1" }),
          message({ id: "a1", role: "assistant", content: "hi", turn_id: "u1" }),
        ],
      }),
    ];
    mountView();
    await until(() => document.querySelector(".assistant-msg") !== null, "the reply");
    expect(line()).toEqual([]);
  });

  it("a reply kept at an end with no answer has it under its steps", async () => {
    const rows = proposedTurn().slice(0, -1);
    rows[rows.length - 1] = { ...rows[rows.length - 1], turn_end: "proposal_repeated" };
    state.details = [detail({ messages: rows })];
    mountView();
    await until(() => proposed() !== null, "the callout");
    expect(line()).toEqual([ALL]);
  });
});

describe("how a stored reply ended, after a reload", () => {
  const notices = () => [...document.querySelectorAll(".turn-notice span")].map(readable);

  function keptAt(end: string, origin: "user" | "auto" = "user", proposing = true): Message[] {
    const rows = proposedTurn().slice(0, -1).map((row) => (row.id === "u1" ? { ...row, origin } : row));
    if (!proposing) {
      for (const row of rows) {
        if (row.role === "tool") Object.assign(row, { proposal: null, tool_status: "ok", tool_summary: "Edited" });
      }
    }
    rows[rows.length - 1] = { ...rows[rows.length - 1], turn_end: end };
    return rows;
  }

  it("a kept end's words come from the row's turn_end, by its code, with no number", async () => {
    const cases: Array<[Message[], string]> = [
      [keptAt("changes_limit", "user", false), "This reply stopped at its file change limit. The files it changed are kept; ask for the rest in your next message."],
      [keptAt("changes_limit"), "This reply stopped at its file change limit. The changes it proposed are kept for you to apply; ask for the rest in your next message."],
      [keptAt("proposal_repeated"), "This reply stopped: it proposed the same change again. The changes it proposed are kept for you to apply."],
      [keptAt("step_limit"), "This reply stopped after the most steps allowed. The changes it proposed are kept for you to apply."],
      [keptAt("messages_limit", "user", false), "This reply stopped: it tried to send more messages than one reply may. The messages it sent were delivered."],
      [keptAt("proposal_repeated", "auto"), "This automatic reply stopped: it proposed the same change again. The changes it proposed are kept for you to apply."],
    ];
    for (const [messages, expected] of cases) {
      state.getCalls = 0;
      state.details = [detail({ messages })];
      mountView();
      await until(() => foldButton() !== null, "the turn");
      expect(notices(), messages.at(-1)?.turn_end ?? "").toEqual([expected]);
      unmount(component!);
      component = null;
      document.body.innerHTML = "";
    }
    /* Control: a turn with no kept end says nothing. */
    state.getCalls = 0;
    state.details = [detail({ messages: proposedTurn() })];
    mountView();
    await until(() => foldButton() !== null, "the turn");
    expect(notices()).toEqual([]);
  });

  /* keptAt("step_limit") with t1 (and t2) applied. */
  function keptApplied(both: boolean): Message[] {
    return keptAt("step_limit").map((row) => {
      if (row.id === "t1" || (both && row.id === "t2")) {
        const path = row.id === "t1" ? "notes/a.md" : "notes/b.md";
        return { ...row, change: change(row.id, path, 4), proposal: ref(row.id, path, { version_id: `v-${row.id}-4`, number: 4 }) };
      }
      return row;
    });
  }
  const KEPT = "This reply stopped after the most steps allowed. The changes it proposed are kept for you to apply.";
  const APPLIED = "This reply stopped after the most steps allowed. The changes it proposed have been applied.";

  it("once every change it proposed is applied, a kept end says so after a reload; one still open keeps the words", async () => {
    for (const [messages, expected] of [
      [keptApplied(true), APPLIED],
      [keptApplied(false), KEPT],
    ] as Array<[Message[], string]>) {
      state.getCalls = 0;
      state.details = [detail({ messages })];
      mountView();
      await until(() => foldButton() !== null, "the turn");
      expect(notices()).toEqual([expected]);
      unmount(component!);
      component = null;
      document.body.innerHTML = "";
    }
  });

  it("applying the last of them changes the words at once", async () => {
    const appliedAnswer = (id: string, path: string) => ({
      proposal: { ...ref(id, path, { version_id: `v-${id}-4`, number: 4 }), current: null, proposed: null, can_apply: false, why_not: "applied", changed_since: false },
      change: change(id, path, 4),
    });
    const held = gate();
    state.details = [detail({ messages: keptAt("step_limit") }), detail({ messages: keptApplied(false) })];
    state.getGate = held.promise;
    state.applies = [appliedAnswer("t1", "notes/a.md"), appliedAnswer("t2", "notes/b.md")];
    mountView();
    await until(() => proposed() !== null, "the callout");
    expect(notices()).toEqual([KEPT]);
    const apply = () => proposed()!.querySelector<HTMLButtonElement>(".proposal-apply")!;
    apply().click();
    await until(() => state.calls.filter((call) => call.kind === "apply").length === 1, "the first apply");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(notices()).toEqual([KEPT]);
    apply().click();
    await until(() => notices()[0] === APPLIED, "the words once both are applied");
    held.release();
  });

  it("an answer cut off at the length cap, or by the model's content filter, says so with no stream", async () => {
    const cut = (finish: string | null) =>
      detail({
        relayed_context: false,
        messages: [
          message({ id: "u1", role: "user", content: "write a lot", turn_id: "u1" }),
          message({ id: "a1", role: "assistant", content: "Part one", turn_id: "u1", finish_reason: finish }),
        ],
      });
    const cases: Array<[string | null, string[]]> = [
      ["length", ["Cut off at the maximum response length — ask to continue."]],
      ["content_filter", ["Cut off here by the model's content filter."]],
      [null, []],
    ];
    for (const [finish, expected] of cases) {
      state.getCalls = 0;
      state.details = [cut(finish)];
      mountView();
      await until(() => document.querySelector(".assistant-msg") !== null, "the reply");
      expect([...document.querySelectorAll(".truncated")].map(readable), String(finish)).toEqual(expected);
      unmount(component!);
      component = null;
      document.body.innerHTML = "";
    }
  });
});
