/* The callout at the top of a reply that proposed file changes, against a
 * scripted ./api module and a real board.
 *
 * Pinned here: a labelled group naming how many it proposed (and, while
 * any is unapplied, that nothing changed yet), a line per
 * proposal (three, then "and N more", which opens the fold); with two or
 * more still open, one Apply all worded with the count, never with one.
 * Apply all first lists the open ones in a dialog, fetched: why they were
 * proposed, each path with its lines added and removed, and the ones that
 * can't be applied saying why; nothing is sent until its button, which
 * names the ones it applies and applies exactly those, in order, each line
 * then reading applied; when it stops the report says how far it got,
 * where and why, the lines after keeping their Apply. A closed one before
 * the open ones is never applied or stopped at. It is aria-disabled and
 * does nothing while anything of the reply is applying or the reply runs;
 * focus that Apply all took with it lands on the report, and closing the
 * list puts it back on Apply all. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import { ApiError, type Message, type Proposal, type ProposalRef, type ToolChange } from "./api";

const state = vi.hoisted(() => ({
  calls: [] as Array<{ kind: string; id: string; body: Record<string, unknown> }>,
  applyAlls: [] as unknown[],
  applies: [] as unknown[],
  gets: {} as Record<string, unknown>,
  gate: null as Promise<void> | null,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  const answer = async (queue: unknown[]) => {
    if (state.gate !== null) await state.gate;
    const next = queue.shift();
    if (next instanceof Error) throw next;
    if (next === undefined) throw new Error("nothing scripted");
    return structuredClone(next);
  };
  return {
    ...actual,
    api: {
      ...actual.api,
      proposals: {
        get: async (_c: string, id: string) => {
          state.calls.push({ kind: "get", id, body: {} });
          const next = state.gets[id];
          if (next instanceof Error) throw next;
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
  };
});

import { ProposalBoard } from "./proposalBoard.svelte";
import ProposedChanges from "./ProposedChanges.svelte";

function item(id: string, overrides: Partial<ProposalRef> = {}): { row: Message; proposal: ProposalRef } {
  const proposal: ProposalRef = {
    id,
    path: `notes/${id}.md`,
    action: "edit",
    file_id: `f-${id}`,
    new_file: false,
    applied: null,
    ...overrides,
  };
  return {
    proposal,
    row: {
      id,
      role: "tool",
      content: "",
      attachments: [],
      reasoning: null,
      reasoning_level: null,
      reasoning_enabled: false,
      streamed: true,
      long_response: false,
      prompt_tokens: null,
      created_at: "2026-10-02T00:00:00Z",
      turn_id: "u1",
      tool_status: "error",
      proposal,
    },
  };
}

function fetched(id: string, overrides: Partial<Proposal> = {}): Proposal {
  return {
    ...item(id).proposal,
    reason: "context",
    current: { version_id: `v-${id}-1`, number: 1, text: "one\ntwo\nthree\n" },
    proposed: { text: "one\nTWO\nthree\nfour\n" },
    can_apply: true,
    why_not: null,
    changed_since: false,
    ...overrides,
  };
}

const applied = (id: string, number: number) => ({
  proposal: fetched(id, { applied: { version_id: `v-${id}-${number}`, number }, can_apply: false, why_not: "applied" }),
  change: change(id, number),
});

function change(id: string, number: number): ToolChange {
  return {
    file_id: `f-${id}`,
    path: `notes/${id}.md`,
    version_id: `v-${id}-${number}`,
    number,
    parent_version_id: null,
    turn_base_version_id: null,
    action: "edited",
    latest_number: number,
    gone: false,
    version_gone: false,
    undone: false,
  };
}

let component: Record<string, unknown> | null = null;
let board: ProposalBoard;
let opened = 0;

function show(items: Array<{ row: Message; proposal: ProposalRef }>, extra: Record<string, unknown> = {}): void {
  component = mount(ProposedChanges, {
    target: document.body,
    props: {
      conversationId: "c1",
      projectId: "p1",
      turnId: "u1",
      items,
      board,
      onmore: () => (opened += 1),
      ...extra,
    },
  });
  flushSync();
}

const callout = () => document.querySelector<HTMLElement>(".proposed-changes")!;
const applyAll = () => document.querySelector<HTMLButtonElement>("button.apply-all");
const report = () => document.querySelector(".apply-report")?.textContent?.trim() ?? "";
const listDialog = () => document.querySelector<HTMLDialogElement>("dialog.apply-all");
const listButton = () => listDialog()?.querySelector<HTMLButtonElement>("header button.proposal-apply") ?? null;
const listed = () =>
  [...(listDialog()?.querySelectorAll(".apply-all-list > li") ?? [])].map((node) => {
    const clone = node.cloneNode(true) as HTMLElement;
    clone.querySelectorAll(".sr-only").forEach((hidden) => hidden.remove());
    return clone.textContent?.replace(/\s+/g, " ").trim() ?? "";
  });
const listNotes = () =>
  [...(listDialog()?.querySelectorAll(".apply-all-body > .proposal-note") ?? [])].map((node) => node.textContent?.trim());

/* Apply all, then its list, fetched and counted. */
async function openList(): Promise<void> {
  applyAll()!.click();
  flushSync();
  await until(
    () => listDialog() !== null && !(listDialog()!.textContent ?? "").includes("Comparing…"),
    "the list, fetched",
  );
}
function lines(): string[] {
  return [...document.querySelectorAll(".proposal-list > li")].map((node) => {
    const clone = node.cloneNode(true) as HTMLElement;
    clone.querySelectorAll(".sr-only, .proposal-said").forEach((hidden) => hidden.remove());
    return clone.textContent?.replace(/\s+/g, " ").trim() ?? "";
  });
}

async function until(cond: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < 200; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
    flushSync();
  }
  throw new Error(`timed out waiting for: ${what}`);
}

const refused = (status: number, error: string) => new ApiError(status, { error }, { detail: { error } });

const realConfirm = globalThis.confirm;

beforeEach(() => {
  document.body.innerHTML = "";
  state.calls = [];
  state.applyAlls = [];
  state.applies = [];
  state.gets = {};
  state.gate = null;
  opened = 0;
  globalThis.confirm = () => false;
  board = new ProposalBoard({ conversationId: () => "c1", onapplied: () => {}, onrefresh: () => {} });
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  globalThis.confirm = realConfirm;
});

describe("the proposals callout", () => {
  it("a labelled group naming the count, a line each; one proposal has no Apply all", () => {
    show([item("a")]);
    expect([callout().tagName, callout().getAttribute("role")]).toEqual(["DIV", "group"]);
    expect(document.getElementById(callout().getAttribute("aria-labelledby")!)?.textContent?.trim()).toBe(
      "Not changed yet: this reply proposed a file change",
    );
    expect(lines()).toEqual(["Edit notes/a.md · Show change · Apply"]);
    expect(applyAll()).toBeNull();
  });

  it("a copied proposal says where to apply it, has no Apply, and isn't counted for Apply all", () => {
    show([item("a"), item("b", { copied: true }), item("c")]);
    expect(lines()[1]).toBe("Edit notes/b.md · Show change");
    expect(document.querySelectorAll(".proposal-list > li")[1].querySelector(".proposal-said")?.textContent?.trim()).toBe(
      "Copied from another chat — apply it there.",
    );
    expect(applyAll()!.textContent).toBe("Apply all 2 changes");
  });

  it("two or more open: one Apply all, worded with the count of the open ones", () => {
    show([item("a"), item("b"), item("c", { applied: { version_id: "v", number: 2 } })]);
    expect(document.getElementById(callout().getAttribute("aria-labelledby")!)?.textContent?.trim()).toBe(
      "This reply proposed 3 file changes · 2 not applied yet",
    );
    expect(document.querySelectorAll("button.apply-all")).toHaveLength(1);
    expect(applyAll()!.textContent).toBe("Apply all 2 changes");
    expect(lines()[2]).toBe("Edit notes/c.md · Applied · v2 · Open");
  });

  it("the title counts only the open ones: one that can never apply is not waiting, and a duplicate of an applied one isn't either", () => {
    const title = () => document.getElementById(callout().getAttribute("aria-labelledby")!)?.textContent?.trim();
    /* A final why-not: closed, and nothing applied. */
    board.learn(fetched("b", { can_apply: false, why_not: "edit_no_match" }));
    show([item("a"), item("b")]);
    expect(title()).toBe("Not changed yet: this reply proposed 2 file changes");
    unmount(component!);
    /* Both closed. */
    board.learn(fetched("a", { can_apply: false, why_not: "bad_arguments" }));
    show([item("a"), item("b")]);
    expect(title()).toBe("This reply proposed 2 file changes");
    unmount(component!);
    /* The same change twice: one applied, the other would change nothing. */
    board.learn(fetched("d", { can_apply: false, why_not: "no_change" }));
    show([item("c", { applied: { version_id: "v", number: 2 } }), item("d")]);
    expect(title()).toBe("This reply proposed 2 file changes");
  });

  it("once every proposal is applied, the title no longer says nothing changed", () => {
    const applied = { applied: { version_id: "v", number: 2 } };
    show([item("a", applied), item("b", applied)]);
    expect(document.getElementById(callout().getAttribute("aria-labelledby")!)?.textContent?.trim()).toBe(
      "This reply proposed 2 file changes",
    );
  });

  it("past three, 'and N more' opens the fold", () => {
    show([item("a"), item("b"), item("c"), item("d"), item("e")]);
    expect(lines()).toHaveLength(4);
    expect(lines()[3]).toBe("and 2 more");
    [...document.querySelectorAll<HTMLButtonElement>(".proposal-list button")].at(-1)!.click();
    expect(opened).toBe(1);
  });

  it("Apply all lists them first, fetched: why, each path with its lines added and removed; nothing is applied until its button", async () => {
    show([item("a"), item("b"), item("c")]);
    state.gets = { a: fetched("a"), b: fetched("b", { changed_since: true }), c: fetched("c", { reason: "carried" }) };
    await openList();
    expect(listDialog()!.querySelector("h2")?.textContent).toBe("Apply all proposed changes");
    expect(listNotes()).toEqual([
      "This chat has received messages from other chats.",
      "This reply carried messages from other chats.",
      "They are applied in this order, stopping at the first that can't be.",
    ]);
    expect(listed()).toEqual([
      "Edit notes/a.md · +2 −1",
      "Edit notes/b.md · +2 −1 · changed since it was proposed",
      "Edit notes/c.md · +2 −1",
    ]);
    expect(listDialog()!.querySelector(".apply-all-list .sr-only")?.textContent).toBe("2 lines added, 1 removed");
    expect(listButton()!.textContent).toBe("Apply 3 changes");
    expect(state.calls.map((call) => call.kind)).toEqual(["get", "get", "get"]);
  });

  it("a rewrite whose file was moved or deleted since says so; a path's hidden characters in a note are markers", async () => {
    show([item("a", { action: "write" }), item("b", { path: "notes/b\u202E.md" })]);
    state.gets = {
      a: fetched("a", { action: "write", file_id: null, current: null, changed_since: true }),
      b: fetched("b", { path: "notes/b\u202E.md", proposed: null, can_apply: false, why_not: "edit_no_match" }),
    };
    await openList();
    expect(listed()[0]).toBe("Rewrite notes/a.md · +4 −0 · moved or deleted since it was proposed");
    const note = listDialog()!.querySelector(".apply-all-list li:nth-child(2) .proposal-note")!;
    expect([...note.querySelectorAll(".hidden-mark")].map((mark) => mark.textContent)).toEqual(["⟨U+202E⟩"]);
    expect(note.textContent).toContain("isn't in notes/b⟨U+202E⟩.md as it is now");
  });

  it("its button applies the ones listed, in order: every line reads applied, the report says so, focus on the report", async () => {
    show([item("a"), item("b"), item("c")]);
    state.gets = { a: fetched("a"), b: fetched("b"), c: fetched("c") };
    state.applies = [applied("a", 2), applied("b", 5), applied("c", 3)];
    applyAll()!.focus();
    await openList();
    listButton()!.click();
    await until(() => report() !== "", "the report");
    expect(listDialog()).toBeNull();
    expect(state.calls.filter((call) => call.kind !== "get")).toEqual([
      { kind: "apply", id: "a", body: {} },
      { kind: "apply", id: "b", body: {} },
      { kind: "apply", id: "c", body: {} },
    ]);
    expect(lines()).toEqual([
      "Edit notes/a.md · Applied · v2 · Open",
      "Edit notes/b.md · Applied · v5 · Open",
      "Edit notes/c.md · Applied · v3 · Open",
    ]);
    expect(report()).toBe("Applied 3 changes.");
    expect(applyAll()).toBeNull();
    expect(document.activeElement).toBe(document.querySelector(".apply-report"));
  });

  it("the ones that can't be applied say why truthfully and are left out; with none that can, there is no button", async () => {
    show([item("a"), item("b"), item("c")]);
    state.gets = {
      a: fetched("a", { proposed: null, can_apply: false, why_not: "edit_no_match" }),
      b: fetched("b"),
      c: fetched("c", { proposed: null, can_apply: true }),
    };
    state.applies = [applied("b", 2)];
    await openList();
    expect(listed()).toEqual([
      "Edit notes/a.md Can't be applied: the text this edit replaces isn't in notes/a.md as it is now, or is there more than once. Ask for the change again if you still want it.",
      "Edit notes/b.md · +2 −1",
      "Edit notes/c.md This change can't be shown against notes/c.md as it is now, so it isn't offered here. Ask for the change again if you still want it.",
    ]);
    expect(listButton()!.textContent).toBe("Apply 1 change");
    listButton()!.click();
    await until(() => report() !== "", "the report");
    expect(state.calls.filter((call) => call.kind === "apply").map((call) => call.id)).toEqual(["b"]);
    expect(report()).toBe("Applied 1 change.");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    board = new ProposalBoard({ conversationId: () => "c1", onapplied: () => {}, onrefresh: () => {} });
    show([item("a"), item("b")]);
    state.gets = { a: fetched("a", { proposed: null, can_apply: false, why_not: "gone" }), b: fetched("b", { can_apply: false, why_not: "not_text" }) };
    await openList();
    expect(listButton()).toBeNull();
    expect(listNotes()).toContain("None of these can be applied now.");
  });

  it("a closed one before the open ones is never applied or stopped at: press after press, only the open ones are listed and applied", async () => {
    show([item("e"), item("b"), item("c")]);
    board.learn(fetched("e", { proposed: null, can_apply: false, why_not: "edit_no_match" }));
    flushSync();
    expect(applyAll()!.textContent).toBe("Apply all 2 changes");
    state.gets = { b: fetched("b"), c: fetched("c") };
    state.applies = [refused(422, "quota"), applied("c", 2)];
    await openList();
    expect(listed().map((text) => text.split(" · ")[0])).toEqual(["Edit notes/b.md", "Edit notes/c.md"]);
    listButton()!.click();
    await until(() => report() !== "", "the report");
    expect(report()).toBe(
      "Nothing was applied. Stopped at notes/b.md: your storage is full. Free some space in Files, then apply it again. The one after it can still be applied on its own.",
    );
    /* Again: the stop is where the person can act, never at the closed one. */
    state.applies = [applied("b", 2), applied("c", 2)];
    await openList();
    listButton()!.click();
    await until(() => report() === "Applied 2 changes.", "the second report");
    expect(state.calls.filter((call) => call.kind === "apply").map((call) => call.id)).toEqual(["b", "b", "c"]);
  });

  it("closing the list sends nothing and puts focus back on Apply all", async () => {
    show([item("a"), item("b")]);
    state.gets = { a: fetched("a"), b: fetched("b") };
    applyAll()!.focus();
    await openList();
    listDialog()!.querySelector<HTMLButtonElement>("button.close")!.click();
    await until(() => listDialog() === null, "closed");
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(state.calls.every((call) => call.kind === "get")).toBe(true);
    expect(document.activeElement).toBe(applyAll());
  });

  it("where it stopped: how far it got, where and why; the one stopped at and those after keep or lose Apply truthfully", async () => {
    show([item("a"), item("b"), item("c")]);
    state.gets = { a: fetched("a"), b: fetched("b"), c: fetched("c") };
    state.applies = [applied("a", 2), refused(409, "edit_no_match")];
    applyAll()!.focus();
    await openList();
    listButton()!.click();
    await until(() => report() !== "", "the report");
    expect(state.calls.filter((call) => call.kind === "apply").map((call) => call.id)).toEqual(["a", "b"]);
    expect(report()).toBe(
      "Applied 1 of 3. Stopped at notes/b.md: the text this edit replaces isn't in the file as it is now, or is there more than once. The one after it can still be applied on its own.",
    );
    expect(lines()).toEqual([
      "Edit notes/a.md · Applied · v2 · Open",
      "Edit notes/b.md · Show change",
      "Edit notes/c.md · Show change · Apply",
    ]);
    /* One left open: no Apply all, and the focus it held is on the report. */
    expect(applyAll()).toBeNull();
    expect(document.activeElement).toBe(document.querySelector(".apply-report"));
    expect(document.querySelector(".apply-report")!.getAttribute("role")).toBe("status");
  });

  it("aria-disabled and inert while it runs, while a line applies, and while the reply runs", async () => {
    show([item("a"), item("b")]);
    state.gets = { a: fetched("a"), b: fetched("b") };
    await openList();
    let release: () => void = () => {};
    state.gate = new Promise<void>((resolve) => (release = resolve));
    state.applies = [applied("a", 2), applied("b", 2)];
    listButton()!.click();
    await until(() => applyAll()?.textContent === "Applying…", "applying");
    expect(applyAll()!.getAttribute("aria-disabled")).toBe("true");
    /* The lines wait too. */
    expect(
      [...document.querySelectorAll(".proposal-apply")].every((node) => node.getAttribute("aria-disabled") === "true"),
    ).toBe(true);
    applyAll()!.click();
    flushSync();
    expect(listDialog()).toBeNull();
    release();
    await until(() => report() !== "", "the report");
    expect(state.calls.filter((call) => call.kind === "apply")).toHaveLength(2);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    board = new ProposalBoard({ conversationId: () => "c1", onapplied: () => {}, onrefresh: () => {} });
    state.calls = [];
    show([item("a"), item("b")], { running: true });
    expect(applyAll()!.getAttribute("aria-disabled")).toBe("true");
    applyAll()!.click();
    await new Promise((resolve) => setTimeout(resolve, 10));
    flushSync();
    expect(listDialog()).toBeNull();
    expect(state.calls).toEqual([]);
  });
});
