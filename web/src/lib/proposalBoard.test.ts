/* The chat's proposed changes in flight, against a scripted ./api module.
 *
 * Pinned here: Apply sends the proposal once and patches its row with the
 * version made; a write over a file changed since it was proposed asks
 * first, naming the file, and only a yes sends it again with
 * confirm_changed (a no sends nothing more); an edit that no longer
 * matches, a file gone (an edit's missing file too) or not text, closes
 * the proposal with its reason until a fetch or an apply says otherwise;
 * the reply still running says so and reads the transcript again without
 * closing it; one applied elsewhere is fetched for its version; a missing
 * proposal and every other refusal are words that say what to do; Project
 * Mode off is left to the shell. Apply all applies exactly the ones it is
 * given, one at a time in their order, never the server's whole reply, so
 * a closed one is neither applied nor stopped at; it stops at the first
 * that can't apply and sends nothing after, asks at a changed file (an
 * append's only when gone), passes over one that would change nothing by
 * now, and reports how far it got. Nothing runs twice at once. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type Proposal, type ProposalRef, type ToolChange } from "./api";

type Answer = unknown | Error;

const state = vi.hoisted(() => ({
  calls: [] as Array<{ kind: string; id: string; body: Record<string, unknown> }>,
  applies: [] as Array<unknown>,
  applyAlls: [] as Array<unknown>,
  gets: [] as Array<unknown>,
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
        applyAll: async (_c: string, turnId: string, opts: Record<string, unknown> = {}) => {
          state.calls.push({ kind: "applyAll", id: turnId, body: { ...opts } });
          return answer(state.applyAlls);
        },
      },
    },
  };
});

import { ProposalBoard, type AppliedRef } from "./proposalBoard.svelte";

function ref(id: string, overrides: Partial<ProposalRef> = {}): ProposalRef {
  return { id, path: `notes/${id}.md`, action: "write", file_id: `f-${id}`, new_file: false, applied: null, ...overrides };
}

function change(id: string, number: number): ToolChange {
  return {
    file_id: `f-${id}`,
    path: `notes/${id}.md`,
    version_id: `v-${id}-${number}`,
    number,
    parent_version_id: null,
    turn_base_version_id: `v-${id}-1`,
    action: "written",
    latest_number: number,
    gone: false,
    version_gone: false,
    undone: false,
  };
}

function proposal(id: string, overrides: Partial<Proposal> = {}): Proposal {
  return {
    ...ref(id),
    current: { version_id: `v-${id}-1`, number: 1, text: "old\n" },
    proposed: { text: "new\n" },
    can_apply: true,
    why_not: null,
    changed_since: false,
    ...overrides,
  };
}

const applied = (id: string, number: number) => ({
  proposal: proposal(id, { applied: { version_id: `v-${id}-${number}`, number }, can_apply: false, why_not: "applied" }),
  change: change(id, number),
});

const refused = (status: number, error: string, message?: string) =>
  new ApiError(status, { error, ...(message !== undefined ? { message } : {}) }, { detail: { error } });

let asked: string[] = [];
let answers: boolean[] = [];
let patched: Array<[string, AppliedRef, ToolChange | null]> = [];
let refreshes = 0;

function board(): ProposalBoard {
  return new ProposalBoard({
    conversationId: () => "c1",
    onapplied: (rowId, version, made) => patched.push([rowId, version, made]),
    onrefresh: () => (refreshes += 1),
    ask: (question) => {
      asked.push(question);
      return answers.shift() ?? false;
    },
  });
}

beforeEach(() => {
  state.calls = [];
  state.applies = [];
  state.applyAlls = [];
  state.gets = [];
  state.gate = null;
  asked = [];
  answers = [];
  patched = [];
  refreshes = 0;
});

describe("Apply", () => {
  it("sends it once, patches its row with the version made, and reads the transcript again", async () => {
    const b = board();
    state.applies = [applied("a", 4)];
    await expect(b.apply(ref("a"))).resolves.toBe("applied");
    expect(state.calls).toEqual([{ kind: "apply", id: "a", body: {} }]);
    expect(patched).toEqual([["a", { version_id: "v-a-4", number: 4, file_id: "f-a" }, change("a", 4)]]);
    expect(b.appliedOf(ref("a"))).toEqual({ version_id: "v-a-4", number: 4, file_id: "f-a" });
    expect(b.closed(ref("a"))).toBe(true);
    expect(refreshes).toBe(1);
    expect(asked).toEqual([]);
  });

  it("over a file changed since: asks, naming it, and a yes sends it again with confirm_changed", async () => {
    const b = board();
    state.applies = [refused(409, "changed_since"), applied("a", 5)];
    answers = [true];
    await expect(b.apply(ref("a"))).resolves.toBe("applied");
    expect(asked).toEqual(["notes/a.md has changed since this was proposed. Apply anyway?"]);
    expect(state.calls.map((call) => call.body)).toEqual([{}, { confirm_changed: true }]);
    expect(b.appliedOf(ref("a"))?.number).toBe(5);
  });

  it("the question writes a path's hidden characters as markers", async () => {
    const b = board();
    state.applies = [refused(409, "changed_since")];
    await b.apply(ref("a", { path: "notes/a\u202Egpj.md" }));
    expect(asked).toEqual(["notes/a⟨U+202E⟩gpj.md has changed since this was proposed. Apply anyway?"]);
  });

  it("a call that can't be read back closes it with its reason; a file that kept changing after a yes says so", async () => {
    const b = board();
    state.applies = [refused(422, "bad_arguments")];
    await b.apply(ref("a"));
    expect(b.notes.a).toEqual({
      kind: "why_not",
      why: "bad_arguments",
      text: "Can't be applied: this change to notes/a.md couldn't be read back. Ask for the change again if you still want it.",
    });
    expect(b.closed(ref("a"))).toBe(true);
    state.applies = [refused(409, "changed_since"), refused(409, "changed_since")];
    answers = [true];
    await b.apply(ref("b"));
    expect(b.notes.b).toEqual({
      kind: "error",
      text: "Not applied: notes/b.md kept changing while this was being applied. Look at it as it is now, then apply again if you still want this.",
    });
    expect(b.closed(ref("b"))).toBe(false);
  });

  it("a no sends nothing more, leaves it open and says nothing", async () => {
    const b = board();
    state.applies = [refused(409, "changed_since")];
    answers = [false];
    await expect(b.apply(ref("a"))).resolves.toBe("declined");
    expect(state.calls).toHaveLength(1);
    expect(b.notes.a).toBeUndefined();
    expect(b.closed(ref("a"))).toBe(false);
    expect(patched).toEqual([]);
  });

  it("an edit that no longer matches closes it with its reason", async () => {
    const b = board();
    state.applies = [refused(409, "edit_no_match")];
    await expect(b.apply(ref("a", { action: "edit" }))).resolves.toBe("refused");
    expect(b.notes.a).toEqual({
      kind: "why_not",
      why: "edit_no_match",
      text: "Can't be applied: the text this edit replaces isn't in notes/a.md as it is now, or is there more than once. Ask for the change again if you still want it.",
    });
    expect(b.closed(ref("a"))).toBe(true);
    expect(asked).toEqual([]);
  });

  it("an edit whose file is missing (the write's not_found) is gone, worded so and closed, never a path", async () => {
    const b = board();
    state.applies = [refused(422, "not_found", "Couldn't edit notes/a.md: not found")];
    await expect(b.apply(ref("a", { action: "edit" }))).resolves.toBe("refused");
    expect(b.notes.a).toEqual({
      kind: "why_not",
      why: "gone",
      text: "Can't be applied: there's no notes/a.md in the project. Ask for the change again if you still want it.",
    });
    expect(b.closed(ref("a"))).toBe(true);
  });

  it("a why-not learnt earlier goes when a fetch no longer bears it out, or once another apply changed a file", async () => {
    const b = board();
    b.learn(proposal("a", { can_apply: false, why_not: "gone", proposed: null }));
    expect(b.closed(ref("a"))).toBe(true);
    b.learn(proposal("a"));
    expect(b.closed(ref("a"))).toBe(false);
    b.learn(proposal("a", { can_apply: false, why_not: "edit_no_match", proposed: null }));
    b.notes.c = { kind: "error", text: "Not applied: the server is low on disk space. Try again later." };
    state.applies = [applied("b", 2)];
    await b.apply(ref("b"));
    expect(b.closed(ref("a"))).toBe(false);
    /* A refusal a retry may get past is kept. */
    expect(b.notes.c?.kind).toBe("error");
  });

  it("the reply still running: said, not closed, and the transcript read again; its landing clears it", async () => {
    const b = board();
    state.applies = [refused(409, "turn_running")];
    await b.apply(ref("a"));
    expect(b.notes.a?.text).toBe("This reply is still running. Apply once it has finished.");
    expect(b.closed(ref("a"))).toBe(false);
    expect(refreshes).toBe(1);
    b.landed();
    expect(b.notes.a).toBeUndefined();
  });

  it("applied elsewhere meanwhile: its version is fetched and shown", async () => {
    const b = board();
    state.applies = [refused(409, "applied")];
    state.gets = [proposal("a", { applied: { version_id: "v-a-7", number: 7 }, can_apply: false, why_not: "applied" })];
    await b.apply(ref("a"));
    expect(state.calls.map((call) => call.kind)).toEqual(["apply", "get"]);
    expect(b.appliedOf(ref("a"))?.number).toBe(7);
    expect(patched.map(([id, version]) => [id, version.number])).toEqual([["a", 7]]);
  });

  it("gone, the write's own refusals and the network: words that say what to do, and Apply stays", async () => {
    const b = board();
    state.applies = [
      new ApiError(404, "not found", { detail: "not found" }),
      refused(422, "quota", "Your storage is full."),
      refused(422, "low_disk"),
      new TypeError("network"),
    ];
    const texts: string[] = [];
    for (let i = 0; i < 4; i++) {
      await b.apply(ref("a"));
      texts.push(b.notes.a?.text ?? "");
      expect(b.closed(ref("a"))).toBe(false);
    }
    expect(texts).toEqual([
      "This proposed change is gone: its reply was taken back.",
      "Not applied. Your storage is full.",
      "Not applied: the server is low on disk space. Try again later.",
      "Couldn't apply this change: network error. Try again.",
    ]);
  });

  it("Project Mode off is the shell's to say", async () => {
    const b = board();
    state.applies = [new ApiError(403, { error: "project_mode_off" })];
    await expect(b.apply(ref("a"))).resolves.toBe("off");
    expect(b.notes.a).toBeUndefined();
  });

  it("a second press while one is in flight does nothing", async () => {
    const b = board();
    let release: () => void = () => {};
    state.gate = new Promise<void>((resolve) => (release = resolve));
    state.applies = [applied("a", 4)];
    const first = b.apply(ref("a"));
    expect(b.isBusy("a")).toBe(true);
    await expect(b.apply(ref("a"))).resolves.toBe("busy");
    release();
    await first;
    expect(state.calls).toHaveLength(1);
    expect(b.isBusy("a")).toBe(false);
  });
});

describe("Apply all", () => {
  const refs = [ref("a"), ref("b"), ref("c")];

  it("applies the ones given, one at a time in their order, and reports it; the server's whole-reply route is never used", async () => {
    const b = board();
    state.applies = [applied("a", 2), applied("b", 3), applied("c", 4)];
    await b.applyAll("u1", refs);
    expect(state.calls).toEqual([
      { kind: "apply", id: "a", body: {} },
      { kind: "apply", id: "b", body: {} },
      { kind: "apply", id: "c", body: {} },
    ]);
    expect(patched.map(([id, version]) => [id, version.number])).toEqual([
      ["a", 2],
      ["b", 3],
      ["c", 4],
    ]);
    expect(b.reports.u1).toBe("Applied 3 changes.");
    expect(b.applyingAll).toBeNull();
    expect(refreshes).toBe(1);
  });

  it("stops at the first that can't apply, sends nothing after, closes that one and says where and why", async () => {
    const b = board();
    state.applies = [applied("a", 2), refused(409, "edit_no_match")];
    await b.applyAll("u1", refs);
    expect(state.calls.map((call) => call.id)).toEqual(["a", "b"]);
    expect(b.appliedOf(ref("c"))).toBeNull();
    expect(b.closed(ref("b"))).toBe(true);
    expect(b.closed(ref("c"))).toBe(false);
    expect(b.reports.u1).toBe(
      "Applied 1 of 3. Stopped at notes/b.md: the text this edit replaces isn't in the file as it is now, or is there more than once. The one after it can still be applied on its own.",
    );
  });

  it("a closed one before the open ones is never stopped at again: only what it is given is applied, press after press", async () => {
    const b = board();
    b.learn(proposal("a", { action: "edit", can_apply: false, why_not: "edit_no_match", proposed: null }));
    const open = refs.filter((item) => !b.closed(item));
    expect(open.map((item) => item.id)).toEqual(["b", "c"]);
    state.applies = [applied("b", 2), applied("c", 2)];
    await b.applyAll("u1", open);
    expect(state.calls.map((call) => call.id)).toEqual(["b", "c"]);
    expect(b.reports.u1).toBe("Applied 2 changes.");
  });

  it("a closed one left out is never applied, and the count is of the ones applied", async () => {
    const b = board();
    b.learn(proposal("b", { can_apply: false, why_not: "gone", proposed: null }));
    state.applies = [applied("a", 2), applied("c", 2)];
    await b.applyAll("u1", [ref("a"), ref("c")]);
    expect(state.calls.map((call) => call.id)).toEqual(["a", "c"]);
    expect(patched.map(([id]) => id)).toEqual(["a", "c"]);
    expect(b.appliedOf(ref("b"))).toBeNull();
    expect(b.reports.u1).toBe("Applied 2 changes.");
  });

  it("at a changed file: asks; a yes applies it with confirm_changed, then carries on", async () => {
    const b = board();
    state.applies = [applied("a", 2), refused(409, "changed_since"), applied("b", 3), applied("c", 4)];
    answers = [true];
    await b.applyAll("u1", refs);
    expect(asked).toEqual(["notes/b.md has changed since this was proposed. Apply anyway?"]);
    expect(state.calls).toEqual([
      { kind: "apply", id: "a", body: {} },
      { kind: "apply", id: "b", body: {} },
      { kind: "apply", id: "b", body: { confirm_changed: true } },
      { kind: "apply", id: "c", body: {} },
    ]);
    expect(patched.map(([id]) => id)).toEqual(["a", "b", "c"]);
    expect(b.reports.u1).toBe("Applied 3 changes.");
  });

  it("at a changed file, a no stops there and says so", async () => {
    const b = board();
    state.applies = [refused(409, "changed_since")];
    answers = [false];
    await b.applyAll("u1", refs);
    expect(state.calls).toHaveLength(1);
    expect(b.reports.u1).toBe(
      "Nothing was applied. Stopped at notes/a.md: it has changed since this was proposed, and you chose not to apply over it. The 2 after it can still be applied one at a time.",
    );
  });

  it("a limit it stopped at is said on that line too, and Apply stays there", async () => {
    const b = board();
    state.applies = [refused(422, "quota", "Couldn't rewrite notes/a.md: storage is full")];
    await b.applyAll("u1", refs);
    expect(b.notes.a?.text).toBe("Not applied. Couldn't rewrite notes/a.md: storage is full");
    expect(b.closed(ref("a"))).toBe(false);
    expect(b.reports.u1).toBe(
      "Nothing was applied. Stopped at notes/a.md: your storage is full. Free some space in Files, then apply it again. The 2 after it can still be applied one at a time.",
    );
  });

  it("the reply still running, an edit's missing file, or the network, is reported", async () => {
    const b = board();
    state.applies = [refused(409, "turn_running")];
    await b.applyAll("u1", refs);
    expect(b.reports.u1).toBe(
      "Nothing was applied. Stopped at notes/a.md: the reply is still running. Apply once it has finished. The 2 after it can still be applied one at a time.",
    );
    state.applies = [refused(422, "not_found", "Couldn't edit notes/a.md: not found")];
    await b.applyAll("u1", [ref("a", { action: "edit" })]);
    expect(b.reports.u1).toBe("Nothing was applied. Stopped at notes/a.md: there's no such file in the project.");
    state.applies = [new TypeError("network")];
    await b.applyAll("u1", [ref("c")]);
    expect(b.reports.u1).toMatch(/^Nothing was applied\. Stopped at notes\/c\.md: a network error stopped it\. Try again\./);
  });

  it("passes over one applied elsewhere meanwhile, takes its version, carries on and says so", async () => {
    const b = board();
    state.applies = [applied("a", 2), refused(409, "applied"), applied("c", 4)];
    state.gets = [proposal("b", { applied: { version_id: "v-b-3", number: 3 }, can_apply: false, why_not: "applied" })];
    await b.applyAll("u1", refs);
    expect(state.calls.map((call) => `${call.kind} ${call.id}`)).toEqual(["apply a", "apply b", "get b", "apply c"]);
    expect(b.appliedOf(ref("b"))).toEqual({ version_id: "v-b-3", number: 3, file_id: "f-b" });
    expect(b.reports.u1).toBe("Applied 2 changes. 1 was applied already.");
    state.calls = [];
    state.applies = [refused(409, "applied"), refused(409, "edit_no_match")];
    state.gets = [proposal("x", { applied: { version_id: "v-x-2", number: 2 }, can_apply: false, why_not: "applied" })];
    await b.applyAll("u2", [ref("x"), ref("y", { action: "edit" }), ref("z")]);
    expect(b.reports.u2).toBe(
      "Nothing was applied. 1 was applied already. Stopped at notes/y.md: the text this edit replaces isn't in the file as it is now, or is there more than once. The one after it can still be applied on its own.",
    );
    state.applies = [refused(409, "applied")];
    state.gets = [proposal("z", { applied: { version_id: "v-z-2", number: 2 }, can_apply: false, why_not: "applied" })];
    await b.applyAll("u3", [ref("z")]);
    expect(b.reports.u3).toBe("Nothing more to apply: it was applied already.");
  });

  it("at a file moved or deleted since: asks as a new file, and a no says so", async () => {
    const b = board();
    const gone = () => new ApiError(409, { error: "changed_since", gone: true }, { detail: { error: "changed_since", gone: true } });
    state.applies = [gone(), applied("a", 1)];
    answers = [true];
    await b.applyAll("u1", [ref("a")]);
    expect(asked).toEqual(["notes/a.md has been moved or deleted since this was proposed. Apply anyway, as a new file?"]);
    expect(state.calls.map((call) => call.body)).toEqual([{}, { confirm_changed: true }]);
    asked = [];
    state.applies = [gone()];
    answers = [false];
    await b.applyAll("u2", [ref("b"), ref("c")]);
    expect(b.reports.u2).toBe(
      "Nothing was applied. Stopped at notes/b.md: it has been moved or deleted since this was proposed, and you chose not to make it again. The one after it can still be applied on its own.",
    );
  });

  it("an append whose file is gone asks as a new file too, and a yes sends it with confirm_changed", async () => {
    const b = board();
    const gone = new ApiError(409, { error: "changed_since", gone: true }, { detail: { error: "changed_since", gone: true } });
    state.applies = [gone, applied("a", 1), applied("b", 3)];
    answers = [true];
    await b.applyAll("u1", [ref("a", { action: "append" }), ref("b", { action: "append" })]);
    expect(asked).toEqual(["notes/a.md has been moved or deleted since this was proposed. Apply anyway, as a new file?"]);
    expect(state.calls.map((call) => [call.id, call.body])).toEqual([
      ["a", {}],
      ["a", { confirm_changed: true }],
      ["b", {}],
    ]);
    expect(b.reports.u1).toBe("Applied 2 changes.");
  });

  it("passes over one that would change nothing by now, carries on and says so", async () => {
    const b = board();
    state.applies = [applied("a", 2), refused(422, "no_change", "notes/b.md already reads so"), applied("c", 4)];
    await b.applyAll("u1", refs);
    expect(state.calls.map((call) => call.id)).toEqual(["a", "b", "c"]);
    expect(b.appliedOf(ref("b"))).toBeNull();
    expect(b.reports.u1).toBe("Applied 2 changes. 1 would change nothing.");
    state.applies = [refused(422, "no_change"), refused(409, "edit_no_match")];
    await b.applyAll("u2", [ref("x"), ref("y", { action: "edit" }), ref("z")]);
    expect(b.reports.u2).toBe(
      "Nothing was applied. 1 would change nothing. Stopped at notes/y.md: the text this edit replaces isn't in the file as it is now, or is there more than once. The one after it can still be applied on its own.",
    );
    state.applies = [refused(422, "no_change")];
    await b.applyAll("u3", [ref("z")]);
    expect(b.reports.u3).toBe("Nothing to apply: it would change nothing.");
  });

  it("leaves out the ones already applied, and does nothing with none left", async () => {
    const b = board();
    state.applies = [applied("c", 2)];
    await b.applyAll("u1", [ref("a", { applied: { version_id: "v", number: 2 } }), ref("c")]);
    expect(state.calls.map((call) => call.id)).toEqual(["c"]);
    expect(b.reports.u1).toBe("Applied 1 change.");
    state.calls = [];
    await b.applyAll("u1", [ref("a", { applied: { version_id: "v", number: 2 } })]);
    expect(state.calls).toEqual([]);
  });
});

describe("check", () => {
  it("reads each open proposal once, closing one that would change nothing; one still running is read again", async () => {
    const b = board();
    state.gets = [
      proposal("a", { can_apply: false, why_not: "no_change" }),
      proposal("b", { can_apply: false, why_not: "turn_running" }),
      proposal("b"),
    ];
    await b.check([ref("a"), ref("b")]);
    expect(b.closed(ref("a"))).toBe(true);
    expect(b.closed(ref("b"))).toBe(false);
    await b.check([ref("a"), ref("b")]);
    expect(state.calls.map((call) => call.id)).toEqual(["a", "b", "b"]);
    await b.check([ref("a"), ref("b")]);
    expect(state.calls.map((call) => call.id)).toEqual(["a", "b", "b"]);
  });

  it("an apply elsewhere in the chat makes what was read stale: the others are read again", async () => {
    const b = board();
    state.gets = [proposal("b", { can_apply: false, why_not: "no_change" }), proposal("b")];
    await b.check([ref("b")]);
    expect(b.closed(ref("b"))).toBe(true);
    state.applies = [applied("a", 2)];
    await b.apply(ref("a"));
    expect(b.closed(ref("b"))).toBe(false);
    await b.check([ref("b")]);
    expect(state.calls.filter((call) => call.kind === "get").map((call) => call.id)).toEqual(["b", "b"]);
  });
});
