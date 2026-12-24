/* A write refused as a proposal, on its chip, against a scripted ./api
 * module and a real board.
 *
 * Pinned here: the chip is not a failure, and under its head, opened or
 * not, its line says what it would do and where, with Show change and
 * Apply; Apply sends it once, then the line reads "Applied · v4" with Open
 * (focus moving there, and voiced); a file changed since asks first,
 * naming it, and only a yes sends it again with confirm_changed; an edit
 * that no longer matches says why and what to do, with no Apply; Apply
 * waits, aria-disabled, while it is applying and while its reply still
 * runs. Show change says why it was proposed, opens the file as it is
 * against it applied (a new file all added), says a file changed since,
 * and offers Apply only while it can apply and there is a change to show —
 * otherwise why not, said once; it is fetched again when its reply lands;
 * Apply there shows on the chip too, and focus on it moves to what is said
 * instead. Past what can be compared (the file read only in part, or too
 * many changes) it shows the text applying it would leave. A write
 * proposed already is told by its flag; a row with neither is the refused
 * write it always was. Classes only. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import { ApiError, type Message, type Proposal, type ProposalRef, type ToolCall, type ToolChange } from "./api";

const state = vi.hoisted(() => ({
  calls: [] as Array<{ kind: string; id: string; body: Record<string, unknown> }>,
  applies: [] as unknown[],
  gets: [] as unknown[],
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
          return answer(state.gets);
        },
        apply: async (_c: string, id: string, opts: Record<string, unknown> = {}) => {
          state.calls.push({ kind: "apply", id, body: { ...opts } });
          return answer(state.applies);
        },
        applyAll: async () => {
          throw new Error("not here");
        },
      },
    },
  };
});

import { ProposalBoard } from "./proposalBoard.svelte";
import ToolChip from "./ToolChip.svelte";

const SUMMARY = "Proposed: not changed until you apply it";
const CALL: ToolCall = { id: "c1", name: "write_file", arguments: '{"path":"notes/plan.md","content":"new\\n"}' };

function proposalRef(overrides: Partial<ProposalRef> = {}): ProposalRef {
  return { id: "t1", path: "notes/plan.md", action: "write", file_id: "f1", new_file: false, applied: null, ...overrides };
}

function row(overrides: Partial<Message> = {}): Message {
  return {
    id: "t1",
    role: "tool",
    content: "Kept as a proposal.",
    attachments: [],
    reasoning: null,
    reasoning_level: null,
    reasoning_enabled: false,
    streamed: true,
    long_response: false,
    prompt_tokens: null,
    created_at: "2026-10-02T00:00:00Z",
    turn_id: "u1",
    tool_call_id: "c1",
    tool_name: "write_file",
    tool_status: "error",
    tool_summary: SUMMARY,
    content_chars: 19,
    change: null,
    proposal: proposalRef(),
    ...overrides,
  };
}

function change(number: number): ToolChange {
  return {
    file_id: "f1",
    path: "notes/plan.md",
    version_id: `v${number}`,
    number,
    parent_version_id: "v3",
    turn_base_version_id: "v3",
    action: "written",
    latest_number: number,
    gone: false,
    version_gone: false,
    undone: false,
  };
}

function proposal(overrides: Partial<Proposal> = {}): Proposal {
  return {
    ...proposalRef(),
    current: { version_id: "v3", number: 3, text: "one\ntwo\n" },
    proposed: { text: "one\nTWO\n" },
    can_apply: true,
    why_not: null,
    changed_since: false,
    ...overrides,
  };
}

const appliedAnswer = (number: number) => ({
  proposal: proposal({ applied: { version_id: `v${number}`, number }, can_apply: false, why_not: "applied" }),
  change: change(number),
});

let component: Record<string, unknown> | null = null;
let board: ProposalBoard;
let navigated: unknown[] = [];
let refreshes = 0;

function show(result: Message, extra: Record<string, unknown> = {}): void {
  component = mount(ToolChip, {
    target: document.body,
    props: {
      conversationId: "c1",
      projectId: "p1",
      stepId: "s1",
      call: CALL,
      result,
      board,
      onnavigate: (route: unknown) => navigated.push(route),
      ...extra,
    },
  });
  flushSync();
}

/* The line as read, its hidden words left out. */
function line(): string {
  const node = document.querySelector(".proposal-line");
  if (node === null) return "";
  const clone = node.cloneNode(true) as HTMLElement;
  clone.querySelectorAll(".sr-only, .proposal-said").forEach((hidden) => hidden.remove());
  return clone.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

const said = () => document.querySelector(".proposal-said")?.textContent?.trim() ?? null;
const applyButton = () => document.querySelector<HTMLButtonElement>(".proposal-line button.proposal-apply");
const showButton = () =>
  [...document.querySelectorAll<HTMLButtonElement>(".proposal-line button")].find((node) =>
    node.textContent?.startsWith("Show change"),
  );

async function settle(): Promise<void> {
  for (let i = 0; i < 3; i++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }
}

async function until(cond: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < 200; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
    flushSync();
  }
  throw new Error(`timed out waiting for: ${what}`);
}

const realConfirm = globalThis.confirm;
let asked: string[] = [];
let answers: boolean[] = [];

beforeEach(() => {
  document.body.innerHTML = "";
  state.calls = [];
  state.applies = [];
  state.gets = [];
  state.gate = null;
  navigated = [];
  refreshes = 0;
  asked = [];
  answers = [];
  globalThis.confirm = (question?: string) => {
    asked.push(question ?? "");
    return answers.shift() ?? false;
  };
  board = new ProposalBoard({
    conversationId: () => "c1",
    onapplied: () => {},
    onrefresh: () => (refreshes += 1),
  });
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  globalThis.confirm = realConfirm;
});

describe("a proposal on its chip", () => {
  it("is not a failure: under the server's words, unopened, what it would do and where, Show change and Apply", () => {
    show(row());
    const chip = document.querySelector(".tool-chip")!;
    expect(chip.classList.contains("error")).toBe(false);
    expect(chip.classList.contains("proposal")).toBe(true);
    expect(chip.querySelector(".chip-head bdi")?.textContent).toBe(SUMMARY);
    expect(chip.querySelector(".chip-body")).toBeNull();
    expect(line()).toBe("Rewrite notes/plan.md · Show change · Apply");
    expect(chip.querySelector(".chip-proposal")?.closest("button")).toBeNull();
    expect(applyButton()!.textContent).toBe("Apply the change to notes/plan.md");
    expect(showButton()!.textContent).toBe("Show change to notes/plan.md");
    expect(document.querySelector(".tool-chip [style], .tool-chip[style]")).toBeNull();
  });

  it("an edit, an append and a new file say so", () => {
    for (const [extra, words] of [
      [{ action: "edit" }, "Edit notes/plan.md"],
      [{ action: "append" }, "Add to notes/plan.md"],
      [{ action: "write", file_id: null, new_file: true }, "Create notes/plan.md"],
    ] as Array<[Partial<ProposalRef>, string]>) {
      show(row({ proposal: proposalRef(extra) }));
      expect(line().startsWith(words), words).toBe(true);
      unmount(component!);
      component = null;
    }
  });

  it("Apply sends it once; then 'Applied · v4' with Open to the file, focus there, and voiced", async () => {
    show(row());
    state.applies = [appliedAnswer(4)];
    applyButton()!.focus();
    applyButton()!.click();
    await until(() => line().includes("Applied"), "applied");
    expect(state.calls).toEqual([{ kind: "apply", id: "t1", body: {} }]);
    expect(line()).toBe("Rewrite notes/plan.md · Applied · v4 · Open");
    expect(applyButton()).toBeNull();
    const open = document.querySelector<HTMLAnchorElement>(".proposal-line a")!;
    expect(open.getAttribute("href")).toBe("/p/p1/files/f1");
    expect(document.activeElement).toBe(open);
    expect(document.querySelector(".proposal-line [aria-live]")?.textContent).toBe(
      "Applied notes/plan.md as version 4.",
    );
    open.click();
    expect(navigated).toEqual([{ kind: "project", id: "p1", file: "f1" }]);
    expect(refreshes).toBe(1);
  });

  it("a row already applied reads so from the start, its Open from the row's change", () => {
    show(row({ proposal: proposalRef({ applied: { version_id: "v4", number: 4 } }), change: change(4) }));
    expect(line()).toBe("Rewrite notes/plan.md · Applied · v4 · Open");
    expect([...document.querySelectorAll(".proposal-line .sr-only")].map((node) => node.textContent)).toContain(
      "version 4",
    );
  });

  it("a new file applied still reads Create, though its row now names the file it made", () => {
    const made = { ...change(1), action: "created" as const, parent_version_id: null, turn_base_version_id: null };
    show(row({ proposal: proposalRef({ new_file: true, applied: { version_id: "v1", number: 1 } }), change: made }));
    expect(line()).toBe("Create notes/plan.md · Applied · v1 · Open");
  });

  it("a file changed since: asks, naming it; a yes sends it again with confirm_changed", async () => {
    show(row());
    state.applies = [new ApiError(409, { error: "changed_since" }), appliedAnswer(5)];
    answers = [true];
    applyButton()!.click();
    await until(() => line().includes("Applied"), "applied");
    expect(asked).toEqual(["notes/plan.md has changed since this was proposed. Apply anyway?"]);
    expect(state.calls.map((call) => call.body)).toEqual([{}, { confirm_changed: true }]);
    expect(line()).toBe("Rewrite notes/plan.md · Applied · v5 · Open");
  });

  it("a file changed since: a no sends nothing more and leaves Apply", async () => {
    show(row());
    state.applies = [new ApiError(409, { error: "changed_since" })];
    answers = [false];
    applyButton()!.click();
    await settle();
    expect(asked).toHaveLength(1);
    expect(state.calls).toHaveLength(1);
    expect(line()).toBe("Rewrite notes/plan.md · Show change · Apply");
    expect(said()).toBeNull();
  });

  it("an edit that no longer matches: why, and what to do, with no Apply; Show change stays", async () => {
    show(row({ proposal: proposalRef({ action: "edit" }) }));
    state.applies = [new ApiError(409, { error: "edit_no_match" })];
    applyButton()!.focus();
    applyButton()!.click();
    await until(() => said() !== null, "the reason");
    expect(said()).toBe(
      "Can't be applied: the text this edit replaces isn't in notes/plan.md as it is now, or is there more than once. Ask for the change again if you still want it.",
    );
    expect(applyButton()).toBeNull();
    expect(line()).toBe("Edit notes/plan.md · Show change");
    expect(document.activeElement).toBe(showButton());
  });

  it("a refusal that a retry may get past: said, in the danger colour's class, and Apply stays", async () => {
    show(row());
    state.applies = [new ApiError(422, { error: "quota", message: "Your storage is full." })];
    applyButton()!.click();
    await until(() => said() !== null, "the refusal");
    expect(said()).toBe("Not applied. Your storage is full.");
    expect(document.querySelector(".proposal-said")!.classList.contains("error")).toBe(true);
    expect(applyButton()).not.toBeNull();
  });

  it("Apply is aria-disabled and does nothing while it is applying", async () => {
    show(row());
    let release: () => void = () => {};
    state.gate = new Promise<void>((resolve) => (release = resolve));
    state.applies = [appliedAnswer(4)];
    applyButton()!.click();
    flushSync();
    expect(applyButton()!.getAttribute("aria-disabled")).toBe("true");
    expect(applyButton()!.textContent).toMatch(/^Applying…/);
    applyButton()!.click();
    release();
    await until(() => line().includes("Applied"), "applied");
    expect(state.calls).toHaveLength(1);
  });

  it("while its reply still runs: aria-disabled, says to wait, and sends nothing", async () => {
    show(row(), { running: true });
    expect(applyButton()!.getAttribute("aria-disabled")).toBe("true");
    expect(said()).toBe("This reply is still running. Apply once it has finished.");
    applyButton()!.click();
    await settle();
    expect(state.calls).toEqual([]);
  });

  it("a write proposed already (its flag) is no failure either, with no line of its own; the summary's words alone, or no flag, are the refused write it always was (control)", () => {
    show(row({ proposal: null, proposal_duplicate: true, tool_summary: "Some later wording" }));
    expect(document.querySelector(".tool-chip")!.classList.contains("error")).toBe(false);
    expect(document.querySelector(".proposal-line")).toBeNull();
    for (const summary of ["Already proposed: not changed", "Couldn't rewrite notes/plan.md: storage is full"]) {
      unmount(component!);
      component = null;
      show(row({ proposal: null, tool_summary: summary }));
      expect(document.querySelector(".tool-chip")!.classList.contains("error"), summary).toBe(true);
      expect(document.querySelector(".proposal-line")).toBeNull();
    }
  });
});

describe("Show change", () => {
  const dialog = () => document.querySelector<HTMLDialogElement>("dialog.proposal");
  const dialogApply = () => dialog()?.querySelector<HTMLButtonElement>("button.proposal-apply") ?? null;
  const notes = () => [...(dialog()?.querySelectorAll(".proposal-note") ?? [])].map((node) => node.textContent?.trim());
  const lines = (kind: "add" | "del") =>
    [...(dialog()?.querySelectorAll(`.diff-line.${kind} .code`) ?? [])].map((node) => {
      const clone = node.cloneNode(true) as HTMLElement;
      clone.querySelectorAll(".sr-only").forEach((hidden) => hidden.remove());
      return clone.textContent;
    });

  it("the file as it is against it applied, in the named dialog, with Apply; no download links", async () => {
    show(row());
    state.gets = [proposal()];
    showButton()!.click();
    await until(() => dialog()?.querySelector(".diff") !== null && dialog() !== null, "the diff");
    expect(state.calls).toEqual([{ kind: "get", id: "t1", body: {} }]);
    expect(dialog()!.querySelector("h2")?.textContent).toBe("Proposed change to plan.md");
    expect(lines("del")).toEqual(["two"]);
    expect(lines("add")).toEqual(["TWO"]);
    expect(dialog()!.querySelector(".downloads")).toBeNull();
    expect(dialogApply()).not.toBeNull();
  });

  it("hidden characters in a proposal's path show as markers on its line, in the dialog's title and in what it would do", async () => {
    const path = "notes/pl\u200Ban.md";
    show(row({ proposal: proposalRef({ path }) }));
    expect(line()).toBe("Rewrite notes/pl⟨U+200B⟩an.md · Show change · Apply");
    state.gets = [proposal({ path })];
    showButton()!.click();
    await until(() => dialog()?.querySelector(".diff") !== null && dialog() !== null, "the diff");
    expect(dialog()!.querySelector("h2")?.textContent).toBe("Proposed change to pl⟨U+200B⟩an.md");
    expect(dialog()!.querySelector(".proposal-what")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Rewrite notes/pl⟨U+200B⟩an.md",
    );
    expect(dialog()!.querySelector(".proposal-what .hidden-mark")?.textContent).toBe("⟨U+200B⟩");
  });

  it("a new file is all added", async () => {
    show(row({ proposal: proposalRef({ file_id: null, new_file: true }) }));
    state.gets = [proposal({ file_id: null, new_file: true, current: null, proposed: { text: "a\nb\n" } })];
    showButton()!.click();
    await until(() => (dialog()?.querySelectorAll(".diff-line.add").length ?? 0) === 2, "the added lines");
    expect(lines("del")).toEqual([]);
    expect(dialog()!.querySelector(".diff-summary")?.textContent).toBe("New file: 2 lines.");
  });

  it("can't apply: no Apply, and why not in words; an edit that no longer matches shows no difference", async () => {
    show(row({ proposal: proposalRef({ action: "edit" }) }));
    state.gets = [proposal({ action: "edit", proposed: null, can_apply: false, why_not: "edit_no_match" })];
    showButton()!.click();
    await until(() => notes().some((text) => text?.startsWith("Can't be applied")), "the reason");
    expect(dialogApply()).toBeNull();
    expect(dialog()!.querySelector(".diff")).toBeNull();
    expect(notes()).toContain(
      "Can't be applied: the text this edit replaces isn't in notes/plan.md as it is now, or is there more than once. Ask for the change again if you still want it.",
    );
    /* What the dialog learnt closes the chip's Apply too. */
    expect(applyButton()).toBeNull();
  });

  it("every other why-not is worded, with no Apply", async () => {
    for (const why of ["gone", "not_text", "turn_running"] as const) {
      board = new ProposalBoard({ conversationId: () => "c1", onapplied: () => {}, onrefresh: () => {} });
      show(row());
      state.gets = [proposal({ can_apply: false, why_not: why })];
      showButton()!.click();
      await until(() => notes().some((text) => /^(Can't|This reply)/.test(text ?? "")), why);
      expect(dialogApply(), why).toBeNull();
      unmount(component!);
      component = null;
      document.body.innerHTML = "";
    }
  });

  it("a file changed since is said above the difference", async () => {
    show(row());
    state.gets = [proposal({ changed_since: true })];
    showButton()!.click();
    await until(() => dialog()?.querySelector(".diff") !== null && dialog() !== null, "the diff");
    expect(notes()).toContain(
      "notes/plan.md has changed since this was proposed: this shows the change against it as it is now.",
    );
  });

  it("a file moved or deleted since is said as such, never as changed", async () => {
    show(row());
    state.gets = [proposal({ changed_since: true, current: null, file_id: null })];
    showButton()!.click();
    await until(() => dialog()?.querySelector(".diff") !== null && dialog() !== null, "the diff");
    expect(notes()).toContain(
      "notes/plan.md has been moved or deleted since this was proposed: applying it makes a new file there.",
    );
    expect(notes().some((note) => note.includes("has changed since"))).toBe(false);
  });

  it("Apply there applies it, and the chip's line shows it; closing puts focus back on the line", async () => {
    show(row());
    state.gets = [proposal()];
    state.applies = [appliedAnswer(4)];
    showButton()!.focus();
    showButton()!.click();
    await until(() => dialogApply() !== null, "the dialog's Apply");
    dialogApply()!.click();
    await until(() => notes().includes("Applied as version 4."), "applied in the dialog");
    expect(dialogApply()).toBeNull();
    expect(dialog()!.querySelector(".diff")).toBeNull();
    expect(line()).toBe("Rewrite notes/plan.md · Applied · v4 · Open");
    dialog()!.querySelector<HTMLButtonElement>("button.close")!.click();
    await settle();
    expect(dialog()).toBeNull();
    expect(document.activeElement).toBe(document.querySelector(".proposal-line a"));
  });

  it("says why it was proposed, from the fetched proposal or else its row", async () => {
    show(row({ proposal: proposalRef({ reason: "context" }) }));
    state.gets = [proposal({ reason: "carried" })];
    showButton()!.click();
    await until(() => dialog()?.querySelector(".diff") !== null && dialog() !== null, "the diff");
    expect(dialog()!.querySelector(".proposal-reason")?.textContent).toBe("This reply carried messages from other chats.");
    dialog()!.querySelector<HTMLButtonElement>("button.close")!.click();
    await settle();
    state.gets = [new TypeError("network")];
    showButton()!.click();
    await until(() => notes().includes("The proposed change couldn't be loaded."), "failed");
    expect(dialog()!.querySelector(".proposal-reason")?.textContent).toBe("This chat has received messages from other chats.");
  });

  it("while its reply runs, says so once, with no Apply", async () => {
    show(row(), { running: true });
    state.gets = [proposal({ can_apply: false, why_not: "turn_running" })];
    showButton()!.click();
    await until(() => notes().some((text) => text?.startsWith("This reply")), "running");
    await settle();
    expect(notes().filter((text) => text === "This reply is still running. Apply once it has finished.")).toHaveLength(1);
    expect(dialogApply()).toBeNull();
  });

  it("Apply there, from the keyboard: when it goes, focus moves to what is said instead", async () => {
    show(row());
    state.gets = [proposal()];
    state.applies = [appliedAnswer(4)];
    showButton()!.click();
    await until(() => dialogApply() !== null, "the dialog's Apply");
    dialogApply()!.focus();
    dialogApply()!.click();
    await until(() => notes().includes("Applied as version 4."), "applied");
    await settle();
    expect(document.activeElement).toBe([...dialog()!.querySelectorAll(".proposal-note")].find((node) => node.textContent === "Applied as version 4."));
    expect(document.activeElement?.getAttribute("role")).toBe("status");
  });

  it("a change the server can't show is not offered: why, and no Apply (with nothing to inspect)", async () => {
    show(row());
    state.gets = [proposal({ proposed: null, can_apply: true, why_not: null })];
    showButton()!.click();
    await until(() => notes().some((text) => text?.startsWith("This change can't be shown")), "the reason");
    expect(dialogApply()).toBeNull();
    expect(notes()).toContain(
      "This change can't be shown against notes/plan.md as it is now, so it isn't offered here. Ask for the change again if you still want it.",
    );
  });

  it("the file read only in part: too large to compare, and the text applying it would leave, whole", async () => {
    show(row());
    state.gets = [proposal({ current: { version_id: "v3", number: 3, text: "first part\n", truncated: true }, proposed: { text: "summary\n" } })];
    showButton()!.click();
    await until(() => dialog()?.querySelector(".whole") != null, "the whole text");
    expect(dialog()!.querySelector(".diff")).toBeNull();
    expect(dialog()!.textContent).toContain("Too large to compare here.");
    expect(dialog()!.querySelector(".whole")?.textContent).toBe("summary\n");
    expect(dialogApply()).not.toBeNull();
  });

  it("gone, or unloadable with Try again", async () => {
    show(row());
    state.gets = [new ApiError(404, "not found", { detail: "not found" })];
    showButton()!.click();
    await until(() => notes().includes("This proposed change is gone: its reply was taken back."), "gone");
    dialog()!.querySelector<HTMLButtonElement>("button.close")!.click();
    await settle();
    state.gets = [new TypeError("network"), proposal()];
    showButton()!.click();
    await until(() => notes().includes("The proposed change couldn't be loaded."), "failed");
    dialog()!.querySelector<HTMLButtonElement>("button.retry")!.click();
    await until(() => dialog()?.querySelector(".diff") !== null, "loaded on retry");
  });
});
