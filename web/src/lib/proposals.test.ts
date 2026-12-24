/* A reply's proposed file changes in words: a proposal's verb, why it was
 * proposed (each reason), why one can't be applied and what to do (every
 * why-not, worded as the file is now: a proposal may never have fitted
 * it), an apply's refusal (gone, the server's message, the limits, the
 * path rules, busy, anything else, the network), the changed-since
 * question, Apply all's label, its list's sizes and button, and its
 * report: all applied, or how far it got, where it stopped and why, and
 * what can still be applied. A proposal is read off a turn's tool rows
 * only when well-formed; a write proposed already by its flag alone. */
import { describe, expect, it } from "vitest";
import type { Message } from "./api";
import {
  applyAllLabel,
  applyAllReportText,
  applyChosenLabel,
  changedSinceNote,
  goneSince,
  changedSinceQuestion,
  isFinal,
  isProposal,
  isRepeatedProposal,
  proposalReasonText,
  proposalVerb,
  proposedTitle,
  refusalText,
  statText,
  turnProposals,
  unappliedLine,
  unshownText,
  whyNotText,
} from "./proposals";

const PATH = "notes/plan.md";

describe("a proposal's words", () => {
  it("its verb: a write where no file was is Create, else Rewrite; an edit edits, an append adds", () => {
    expect(proposalVerb({ action: "write", new_file: true })).toBe("Create");
    expect(proposalVerb({ action: "write", new_file: false })).toBe("Rewrite");
    expect(proposalVerb({ action: "edit", new_file: false })).toBe("Edit");
    expect(proposalVerb({ action: "append", new_file: false })).toBe("Add to");
    expect(proposalVerb({ action: "append", new_file: true })).toBe("Add to");
  });

  it("why it was proposed: the reply carried other chats' messages, or the chat has received them; none said for an older row", () => {
    expect(proposalReasonText("carried")).toBe("This reply carried messages from other chats.");
    expect(proposalReasonText("context")).toBe("This chat has received messages from other chats.");
    expect(proposalReasonText(null)).toBeNull();
    expect(proposalReasonText(undefined)).toBeNull();
    expect(proposalReasonText("later")).toBeNull();
  });

  it("every why-not is said with what to do, as the file is now (never 'no longer' or 'any more'); applied and none say nothing here", () => {
    expect(whyNotText("edit_no_match", PATH)).toBe(
      "Can't be applied: the text this edit replaces isn't in notes/plan.md as it is now, or is there more than once. Ask for the change again if you still want it.",
    );
    expect(whyNotText("turn_running", PATH)).toBe("This reply is still running. Apply once it has finished.");
    expect(whyNotText("gone", PATH)).toBe(
      "Can't be applied: there's no notes/plan.md in the project. Ask for the change again if you still want it.",
    );
    expect(whyNotText("not_text", PATH)).toBe(
      "Can't be applied: notes/plan.md isn't a text file. Ask for the change again if you still want it.",
    );
    expect(whyNotText("path", PATH)).toBe(
      "Can't be applied: notes/plan.md can't be written there. Ask for the change again if you still want it.",
    );
    expect(whyNotText("too_large", PATH)).toBe(
      "Can't be applied: notes/plan.md is, or would become, larger than models may change. Ask for a smaller change.",
    );
    expect(whyNotText("no_change", PATH)).toBe("Nothing to apply: notes/plan.md already reads as this change would leave it.");
    expect(whyNotText("something_new", PATH)).toBe("Can't be applied now. Ask for the change again if you still want it.");
    expect(whyNotText("applied", PATH)).toBeNull();
    expect(whyNotText(null, PATH)).toBeNull();
    expect(whyNotText(undefined, PATH)).toBeNull();
    for (const why of ["edit_no_match", "gone", "not_text", "path", "too_large", "no_change"]) {
      expect(whyNotText(why, PATH), why).not.toMatch(/no longer|any more/);
    }
    expect(unshownText(PATH)).toBe(
      "This change can't be shown against notes/plan.md as it is now, so it isn't offered here. Ask for the change again if you still want it.",
    );
  });

  it("only a why-not no retry gets past while the files stay as they are is final: the reply still running is not", () => {
    expect(["edit_no_match", "bad_arguments", "gone", "not_text", "path", "too_large", "no_change"].every(isFinal)).toBe(true);
    expect([null, undefined, "applied", "turn_running", "quota", "busy"].some(isFinal)).toBe(false);
  });

  it("the changed-since question and note name the file", () => {
    expect(changedSinceQuestion(PATH)).toBe("notes/plan.md has changed since this was proposed. Apply anyway?");
    expect(changedSinceNote(PATH)).toBe(
      "notes/plan.md has changed since this was proposed: this shows the change against it as it is now.",
    );
    expect(changedSinceQuestion(PATH, true)).toBe(
      "notes/plan.md has been moved or deleted since this was proposed. Apply anyway, as a new file?",
    );
    expect(changedSinceNote(PATH, true)).toBe(
      "notes/plan.md has been moved or deleted since this was proposed: applying it makes a new file there.",
    );
  });

  it("moved or deleted since: changed since, a file there when proposed, none now", () => {
    expect(goneSince({ changed_since: true, new_file: false, current: null })).toBe(true);
    expect(goneSince({ changed_since: true, new_file: false, current: {} })).toBe(false);
    expect(goneSince({ changed_since: false, new_file: true, current: null })).toBe(false);
    expect(goneSince({ changed_since: false, new_file: false, current: null })).toBe(false);
  });
});

describe("an apply's refusal", () => {
  it("a call that can't be read back, or a file that kept changing after a yes, says what to do, never only to try again", () => {
    expect(refusalText({ status: 422, error: "bad_arguments", message: null }, PATH)).toBe(
      "Not applied: this change to notes/plan.md couldn't be read back. Ask for the change again if you still want it.",
    );
    expect(refusalText({ status: 409, error: "changed_since", message: null }, PATH)).toBe(
      "Not applied: notes/plan.md kept changing while this was being applied. Look at it as it is now, then apply again if you still want this.",
    );
    expect(whyNotText("bad_arguments", PATH)).toBe(
      "Can't be applied: this change to notes/plan.md couldn't be read back. Ask for the change again if you still want it.",
    );
  });

  it("is never a dead end: gone, the server's own message, a limit, a path rule, anything else, the network", () => {
    expect(refusalText({ status: 404, error: null, message: null }, PATH)).toBe(
      "This proposed change is gone: its reply was taken back.",
    );
    expect(refusalText({ status: 422, error: "quota", message: "Your storage is full (20 MB of 20 MB)." }, PATH)).toBe(
      "Not applied. Your storage is full (20 MB of 20 MB).",
    );
    expect(refusalText({ status: 422, error: "quota", message: null }, PATH)).toBe(
      "Not applied: your storage is full. Free some space in Files, then apply it again.",
    );
    expect(refusalText({ status: 422, error: "low_disk", message: null }, PATH)).toBe(
      "Not applied: the server is low on disk space. Try again later.",
    );
    expect(refusalText({ status: 422, error: "too_large", message: null }, PATH)).toMatch(/Ask for a smaller change\.$/);
    expect(refusalText({ status: 422, error: "too_many_versions", message: null }, PATH)).toMatch(/then apply it again\.$/);
    for (const code of ["path", "invalid_name", "too_deep", "is_folder"]) {
      expect(refusalText({ status: 422, error: code, message: null }, PATH)).toBe(
        "Not applied: notes/plan.md can't be written there. Ask for the change again if you still want it.",
      );
    }
    /* A missing file is the board's to word as gone, never a path. */
    expect(refusalText({ status: 422, error: "not_found", message: null }, PATH)).toBe(
      "Couldn't apply this change (HTTP 422). Try again.",
    );
    expect(refusalText({ status: 503, error: "busy", message: null }, PATH)).toBe(
      "Not applied: the server was busy. Try again in a moment.",
    );
    expect(refusalText({ status: 409, error: "later_code", message: null }, PATH)).toBe(
      "Couldn't apply this change (HTTP 409). Try again.",
    );
    expect(refusalText(null, PATH)).toBe("Couldn't apply this change: network error. Try again.");
  });
});

describe("Apply all", () => {
  it("its button is worded with the count", () => {
    expect(applyAllLabel(2)).toBe("Apply all 2 changes");
    expect(applyAllLabel(5)).toBe("Apply all 5 changes");
  });

  it("its list's button names the ones it would apply, and each size is lines added and removed, shown and read out", () => {
    expect(applyChosenLabel(1)).toBe("Apply 1 change");
    expect(applyChosenLabel(3)).toBe("Apply 3 changes");
    expect(statText({ kind: "lines", added: 3, removed: 1 })).toEqual({ shown: "+3 −1", said: "3 lines added, 1 removed" });
    expect(statText({ kind: "lines", added: 1, removed: 0 })).toEqual({ shown: "+1 −0", said: "1 line added, 0 removed" });
    expect(statText({ kind: "lines", added: 1200, removed: 2 }).shown).toBe("+1,200 −2");
    expect(statText({ kind: "same" }).shown).toBe("no change");
    expect(statText({ kind: "line_endings" }).shown).toBe("only line endings");
    expect(statText({ kind: "too_many" }).shown).toBe("too many changes to count");
    expect(statText({ kind: "too_large" }).shown).toBe("too large to compare");
  });

  it("the report: all applied, or how far it got, where it stopped and why, and what is left to apply on its own", () => {
    expect(applyAllReportText({ applied: 3, total: 3, stopped: null })).toBe("Applied 3 changes.");
    expect(applyAllReportText({ applied: 1, total: 1, stopped: null })).toBe("Applied 1 change.");
    expect(
      applyAllReportText({ applied: 1, total: 4, stopped: { path: "notes/b.md", error: "edit_no_match", message: null } }),
    ).toBe(
      "Applied 1 of 4. Stopped at notes/b.md: the text this edit replaces isn't in the file as it is now, or is there more than once. The 2 after it can still be applied one at a time.",
    );
    expect(
      applyAllReportText({ applied: 0, total: 2, stopped: { path: "notes/a.md", error: "declined", message: null } }),
    ).toBe(
      "Nothing was applied. Stopped at notes/a.md: it has changed since this was proposed, and you chose not to apply over it. The one after it can still be applied on its own.",
    );
    expect(applyAllReportText({ applied: 2, total: 3, stopped: { path: "c.md", error: "quota", message: null } })).toBe(
      "Applied 2 of 3. Stopped at c.md: your storage is full. Free some space in Files, then apply it again.",
    );
    expect(applyAllReportText({ applied: 0, total: 2, stopped: { path: "a.md", error: "network", message: null } })).toMatch(
      /Stopped at a\.md: a network error stopped it\. Try again\./,
    );
    expect(applyAllReportText({ applied: 0, total: 2, stopped: { path: "a.md", error: "x", message: "Said by the server." } })).toMatch(
      /Stopped at a\.md: Said by the server\./,
    );
    /* A limit or a path is said in the app's words, the server's message aside. */
    expect(
      applyAllReportText({ applied: 0, total: 1, stopped: { path: "a.md", error: "quota", message: "Couldn't write a.md: storage is full" } }),
    ).toBe("Nothing was applied. Stopped at a.md: your storage is full. Free some space in Files, then apply it again.");
    expect(applyAllReportText({ applied: 0, total: 1, stopped: { path: "a.md", error: "gone", message: null } })).toBe(
      "Nothing was applied. Stopped at a.md: there's no such file in the project.",
    );
    /* Passed over: applied already, or would change nothing. */
    expect(applyAllReportText({ applied: 2, already: 1, unchanged: 2, total: 5, stopped: null })).toBe(
      "Applied 2 changes. 1 was applied already. 2 would change nothing.",
    );
    expect(applyAllReportText({ applied: 0, unchanged: 1, total: 1, stopped: null })).toBe("Nothing to apply: it would change nothing.");
    expect(applyAllReportText({ applied: 0, unchanged: 2, total: 2, stopped: null })).toBe("Nothing to apply: all 2 would change nothing.");
    expect(applyAllReportText({ applied: 0, already: 1, unchanged: 1, total: 2, stopped: null })).toBe(
      "Nothing more to apply. 1 was applied already. 1 would change nothing.",
    );
    expect(
      applyAllReportText({ applied: 1, unchanged: 1, total: 5, stopped: { path: "c.md", error: "edit_no_match", message: null } }),
    ).toBe(
      "Applied 1 of 5. 1 would change nothing. Stopped at c.md: the text this edit replaces isn't in the file as it is now, or is there more than once. The 2 after it can still be applied one at a time.",
    );
    for (const error of ["gone", "not_text", "turn_running", "missing", "path", "too_large", "no_change", "busy", "unknown"]) {
      expect(applyAllReportText({ applied: 0, total: 2, stopped: { path: "a.md", error, message: null } }), error).toMatch(
        /^Nothing was applied\. Stopped at a\.md: \S/,
      );
    }
  });
});

describe("a turn's proposals", () => {
  const row = (id: string, proposal: unknown): Message =>
    ({ id, role: "tool", content: "", attachments: [], proposal }) as unknown as Message;

  it("are its tool rows' well-formed proposals, in order; null, absent or malformed ones are not", () => {
    const good = (id: string) => ({ id, path: `${id}.md`, action: "edit", file_id: "f", applied: null });
    const steps = [
      { row: null, results: [row("t1", good("t1")), row("t2", null), row("t3", undefined)] },
      { row: null, results: [row("t4", { id: "t4" }), row("t5", good("t5"))] },
    ];
    expect(turnProposals(steps).map((item) => item.proposal.id)).toEqual(["t1", "t5"]);
    expect(isProposal("x")).toBe(false);
    expect(isProposal(good("t9"))).toBe(true);
  });

  it("a write proposed already is told apart by its row's flag, never by the summary's words", () => {
    const repeat = { tool_name: "write_file", proposal: null, proposal_duplicate: true };
    expect(isRepeatedProposal(repeat)).toBe(true);
    expect(isRepeatedProposal({ ...repeat, proposal_duplicate: false })).toBe(false);
    expect(isRepeatedProposal({ tool_name: "write_file", proposal: null })).toBe(false);
    /* The server's words alone, with no flag, are not one. */
    expect(isRepeatedProposal({ tool_name: "write_file", proposal: null, tool_summary: "Already proposed: not changed" } as never)).toBe(false);
    expect(isRepeatedProposal({ ...repeat, tool_name: "read_file" })).toBe(false);
    expect(isRepeatedProposal({ ...repeat, proposal: { id: "t1", path: "a.md", action: "write", file_id: null, new_file: true, applied: null } })).toBe(
      false,
    );
  });
});

/* Q3: the title and the line count only proposals still open (not applied
 * and no final why-not), and never say nothing changed once one is applied. */
describe("what a reply's proposals say of what changed", () => {
  const ALL = "Its proposed changes are above, waiting for you to apply them.";
  const NOTHING = "Nothing was changed by this reply.";
  /* [total, applied, open] → [title, line] */
  const cases: Array<[string, [number, number, number], string, string]> = [
    ["one, open", [1, 0, 1], "Not changed yet: this reply proposed a file change", `${NOTHING} ${ALL}`],
    ["all open", [2, 0, 2], "Not changed yet: this reply proposed 2 file changes", `${NOTHING} ${ALL}`],
    ["all applied", [2, 2, 0], "This reply proposed 2 file changes", ""],
    [
      "partly applied",
      [2, 1, 1],
      "This reply proposed 2 file changes · 1 not applied yet",
      "1 of its proposed changes is above, waiting for you to apply it.",
    ],
    [
      "partly applied, two open",
      [3, 1, 2],
      "This reply proposed 3 file changes · 2 not applied yet",
      "2 of its proposed changes are above, waiting for you to apply them.",
    ],
    ["all closed, none applied (each a final why-not)", [2, 0, 0], "This reply proposed 2 file changes", ""],
    [
      "one closed, one open, none applied",
      [2, 0, 1],
      "Not changed yet: this reply proposed 2 file changes",
      `${NOTHING} 1 of its proposed changes is above, waiting for you to apply it.`,
    ],
    /* The same change proposed twice: applying one leaves the other
     * changing nothing (no_change, final). */
    ["a duplicate, one applied", [2, 1, 0], "This reply proposed 2 file changes", ""],
  ];
  for (const [what, [total, applied, open], title, line] of cases) {
    it(what, () => {
      expect(proposedTitle(total, applied, open)).toBe(title);
      expect(unappliedLine(total, applied, open)).toBe(line);
    });
  }
});
