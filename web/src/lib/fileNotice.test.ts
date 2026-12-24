/* What taking a reply back did, or will do, to its files, in words: the
 * notice after (each sentence, changed and created files apart, "the
 * reply's", names linked save a deleted file's), the shortest path that
 * tells two equal base names apart, at most three names then "and K more",
 * a chat's title clipped, Undo's future-tense sentences and Stop's question
 * from the live counts. */
import { describe, expect, it } from "vitest";
import type { FileChangeOutcome, RevertReport } from "./api";
import {
  appliedKeptText,
  CHANGES_LIMIT_NOTICE,
  keptEndText,
  displayNames,
  EARLIER_REPLY_UNDONE,
  earlierIn,
  earlierReplyNotice,
  FILES_PENDING,
  fileNotice,
  hasFileReport,
  joinNotice,
  noticeOf,
  noticeText,
  partsText,
  revertedChips,
  stopQuestion,
  turnNoticeTexts,
  undoFileSentences,
  type NoticePart,
} from "./fileNotice";

const file = (id: string, path: string) => ({ file_id: id, path });

function text(parts: NoticePart[]): string {
  return partsText(parts);
}

function links(parts: NoticePart[]): Array<[string, string]> {
  return parts.filter((part) => part.file !== undefined).map((part) => [part.text, part.file as string]);
}

describe("fileNotice", () => {
  it("one changed file: named, linked, and where the reply's version is", () => {
    const parts = fileNotice({ undone: [file("f1", "notes/plan.md")] });
    expect(text(parts)).toBe(
      "The reply's change to “plan.md” was undone; the file's History keeps what the reply wrote.",
    );
    expect(links(parts)).toEqual([["plan.md", "f1"]]);
  });

  it("several changed files: each named and linked; past three, and K more", () => {
    expect(text(fileNotice({ undone: [file("f1", "a.md"), file("f2", "b.md")] }))).toBe(
      "The reply's changes to “a.md” and “b.md” were undone; each file's History keeps what the reply wrote.",
    );
    const five = fileNotice({ undone: ["a", "b", "c", "d", "e"].map((name, i) => file(`f${i}`, `${name}.md`)) });
    expect(text(five)).toBe(
      "The reply's changes to “a.md”, “b.md”, “c.md” and 2 more were undone; each file's History keeps what the reply wrote.",
    );
    expect(links(five).map(([, id]) => id)).toEqual(["f0", "f1", "f2"]);
  });

  it("files the reply created were deleted: named, never linked (there is nothing to open)", () => {
    const one = fileNotice({ removed: [file("f9", "ideas.md")] });
    expect(text(one)).toBe("“ideas.md”, which the reply created, was deleted.");
    expect(links(one)).toEqual([]);
    expect(text(fileNotice({ removed: [file("f8", "c.md"), file("f9", "d.md")] }))).toBe(
      "“c.md” and “d.md”, which the reply created, were deleted.",
    );
    /* Never the old marker's word. */
    expect(text(one)).not.toMatch(/undone|Undone/);
  });

  it("changed and created counted apart, in one notice, in the order: undone, deleted, put back, kept, lost", () => {
    const report: RevertReport = {
      lost: [{ ...file("f5", "e.md"), why: "base_deleted" }],
      kept: [{ ...file("f4", "d.md"), why: "changed", by: { kind: "you" } }],
      to_later: [{ ...file("f3", "c.md"), to_number: 3, by: { kind: "you" } }],
      removed: [file("f2", "b.md")],
      undone: [file("f1", "a.md")],
    };
    expect(text(fileNotice(report))).toBe(
      "The reply's change to “a.md” was undone; the file's History keeps what the reply wrote. " +
        "“b.md”, which the reply created, was deleted. " +
        "“c.md” went back to your change (version 3). " +
        "“d.md” was left as it is: you changed it since. " +
        "“e.md” couldn't be put back: its earlier version was deleted.",
    );
    expect(links(fileNotice(report)).map(([, id]) => id)).toEqual(["f1", "f3", "f4", "f5"]);
  });

  it("a later change put back: yours, another chat's by its title (clipped), a deleted chat's", () => {
    const later = (by: unknown) =>
      text(fileNotice({ to_later: [{ ...file("f1", "a.md"), to_number: 3, by: by as never }] }));
    expect(later({ kind: "you" })).toBe("“a.md” went back to your change (version 3).");
    expect(later({ kind: "chat", conversation_id: "c2", title: "Planner" })).toBe(
      "“a.md” went back to “Planner”'s change (version 3).",
    );
    expect(later({ kind: "chat", conversation_id: null, title: null })).toBe(
      "“a.md” went back to a deleted chat's change (version 3).",
    );
    expect(later({ kind: "chat", conversation_id: "c2", title: "A very long title for a chat indeed" })).toBe(
      "“a.md” went back to “A very long title for a…”'s change (version 3).",
    );
  });

  it("past three files put back to a later change: three named, the rest counted, never named", () => {
    const later = ["a", "b", "c", "d", "e"].map((name, index) => ({
      ...file(`f${index}`, `${name}.md`),
      to_number: index + 2,
      by: { kind: "you" as const },
    }));
    expect(text(fileNotice({ to_later: later.slice(0, 4) }))).toBe(
      "“a.md” went back to your change (version 2). “b.md” went back to your change (version 3). " +
        "“c.md” went back to your change (version 4). 1 more went back to a later change.",
    );
    expect(text(fileNotice({ to_later: later }))).toMatch(/ 2 more went back to a later change\.$/);
    expect(text(fileNotice({ to_later: later }))).not.toContain("d.md");
    expect(undoFileSentences(later.map((item) => ({ ...item, created: false, outcome: "to_later" as const })))).toMatch(
      / 2 more will go back to a later change\.$/,
    );
  });

  it("kept: who changed it when one; 'they were changed since' when several; renamed or moved apart", () => {
    const kept = (items: RevertReport["kept"]) => text(fileNotice({ kept: items }));
    expect(kept([{ ...file("f1", "a.md"), why: "changed", by: { kind: "chat", conversation_id: "c2", title: "Planner" } }])).toBe(
      "“a.md” was left as it is: “Planner” changed it since.",
    );
    expect(
      kept([
        { ...file("f1", "a.md"), why: "changed", by: { kind: "you" } },
        { ...file("f2", "b.md"), why: "changed", by: { kind: "chat", conversation_id: "c2", title: "X" } },
      ]),
    ).toBe("“a.md” and “b.md” were left as they are: they were changed since.");
    expect(kept([{ ...file("f1", "a.md"), why: "moved" }])).toBe("“a.md” was left as it is: you renamed or moved it since.");
    expect(
      kept([
        { ...file("f1", "a.md"), why: "moved" },
        { ...file("f2", "b.md"), why: "moved" },
      ]),
    ).toBe("“a.md” and “b.md” were left as they are: you renamed or moved them since.");
  });

  it("lost: its earlier version, or theirs", () => {
    expect(
      text(
        fileNotice({
          lost: [
            { ...file("f1", "a.md"), why: "base_deleted" },
            { ...file("f2", "b.md"), why: "base_deleted" },
          ],
        }),
      ),
    ).toBe("“a.md” and “b.md” couldn't be put back: their earlier versions were deleted.");
  });

  it("two files with one base name are told apart by the shortest path that does it", () => {
    const parts = fileNotice({ undone: [file("f1", "notes/plan.md"), file("f2", "old/plan.md"), file("f3", "x.md")] });
    expect(text(parts)).toBe(
      "The reply's changes to “notes/plan.md”, “old/plan.md” and “x.md” were undone; each file's History keeps what the reply wrote.",
    );
  });

  it("nothing changed, nothing said; a report of empty lists is none", () => {
    expect(fileNotice(undefined)).toEqual([]);
    expect(fileNotice(null)).toEqual([]);
    expect(fileNotice({ undone: [], removed: [] })).toEqual([]);
    expect(hasFileReport({ undone: [], kept: [] })).toBe(false);
    expect(hasFileReport({ removed: [file("f1", "a.md")] })).toBe(true);
    /* Unsent chips taken out of a composer are named at their send, not here. */
    expect(hasFileReport({ dropped: [{ id: "a1", filename: "a.md" }] })).toBe(false);
    expect(fileNotice({ dropped: [{ id: "a1", filename: "a.md" }] })).toEqual([]);
  });

  it("an earlier unfinished reply taken back first leads with that", () => {
    expect(text(earlierReplyNotice({ undone: [file("f1", "a.md")] }))).toBe(
      `${EARLIER_REPLY_UNDONE} The reply's change to “a.md” was undone; the file's History keeps what the reply wrote.`,
    );
    expect(text(earlierReplyNotice(undefined))).toBe(EARLIER_REPLY_UNDONE);
    /* A report naming no file: only the earlier message's text came back. */
    expect(text(earlierReplyNotice([]))).toBe("Your earlier unfinished message was put back in the composer.");
  });

  it("the pending sentence says the reply is still here and Undo retries", () => {
    expect(FILES_PENDING).toBe(
      "The reply couldn't be taken back just now, so it and its file changes are still here. Press Undo to try again.",
    );
  });
});

describe("an answer's notices and a revert's dropped chips", () => {
  it("the earlier-reply notice is found among an answer's notices, whatever else is there", () => {
    const earlier = { code: "earlier_reply_undone", detail: "", files: { undone: [file("f1", "a.md")] } };
    expect(earlierIn([{ code: "queued", detail: "d" }, earlier])).toEqual(earlier);
    expect(earlierIn([{ code: "queued", detail: "d" }])).toBeNull();
    expect(earlierIn(undefined)).toBeNull();
    expect(earlierIn([null, "x"])).toBeNull();
  });

  it("the chips a revert deleted read as dropped with their file, for droppedNotice", () => {
    expect(revertedChips({ removed: [file("f2", "b.md")], dropped: [{ id: "a1", filename: "b.md" }] })).toEqual([
      { id: "a1", filename: "b.md", why: "file_deleted" },
    ]);
    expect(revertedChips({ removed: [file("f2", "b.md")] })).toEqual([]);
    expect(revertedChips(null)).toEqual([]);
  });
});

describe("displayNames", () => {
  it("base names, lengthened a folder at a time only where two collide", () => {
    const names = displayNames(["a/b/plan.md", "c/b/plan.md", "d/notes.md", "plan.md"]);
    expect(names.get("a/b/plan.md")).toBe("a/b/plan.md");
    expect(names.get("c/b/plan.md")).toBe("c/b/plan.md");
    expect(names.get("plan.md")).toBe("plan.md");
    expect(names.get("d/notes.md")).toBe("notes.md");
  });

  it("a path that is another's tail stays as short as it can", () => {
    const names = displayNames(["notes/plan.md", "plan.md"]);
    expect(names.get("notes/plan.md")).toBe("notes/plan.md");
    expect(names.get("plan.md")).toBe("plan.md");
  });
});

describe("undoFileSentences", () => {
  const change = (overrides: Partial<FileChangeOutcome> & Pick<FileChangeOutcome, "file_id" | "path" | "outcome">) => ({
    created: false,
    ...overrides,
  });

  it("each outcome in the future tense, plain text", () => {
    expect(
      undoFileSentences([
        change({ file_id: "f1", path: "plan.md", outcome: "undo" }),
        change({ file_id: "f2", path: "ideas.md", outcome: "remove", created: true }),
        change({ file_id: "f3", path: "a.md", outcome: "keep", why: "changed", by: { kind: "you" } }),
        change({ file_id: "f4", path: "c.md", outcome: "to_later", to_number: 3, by: { kind: "chat", conversation_id: "c2", title: "Planner" } }),
        change({ file_id: "f5", path: "b.md", outcome: "lost", why: "base_deleted" }),
      ]),
    ).toBe(
      "The reply's change to “plan.md” will be undone. " +
        "“ideas.md”, which the reply created, will be deleted. " +
        "“c.md” will go back to “Planner”'s change (version 3). " +
        "“a.md” will stay as it is: you changed it since. " +
        "“b.md” can't be put back: its earlier version was deleted.",
    );
  });

  it("several of a kind; none at all says nothing", () => {
    expect(
      undoFileSentences([
        change({ file_id: "f1", path: "a.md", outcome: "undo" }),
        change({ file_id: "f2", path: "b.md", outcome: "undo" }),
        change({ file_id: "f3", path: "c.md", outcome: "keep", why: "changed", by: { kind: "you" } }),
        change({ file_id: "f4", path: "d.md", outcome: "keep", why: "changed", by: { kind: "you" } }),
      ]),
    ).toBe("The reply's changes to “a.md” and “b.md” will be undone. “c.md” and “d.md” will stay as they are: they were changed since.");
    expect(undoFileSentences([])).toBe("");
    expect(undoFileSentences(undefined)).toBe("");
  });
});

describe("stopQuestion", () => {
  it("unchanged with no live change; changed and created counted apart; created files are deleted", () => {
    expect(stopQuestion({ changed: 0, created: 0 })).toBe(
      "Stop this reply? It will be discarded and your message returned to the composer.",
    );
    expect(stopQuestion({ changed: 1, created: 0 })).toBe(
      "Stop this reply? It will be discarded, your message returned to the composer, and its change to 1 file undone.",
    );
    expect(stopQuestion({ changed: 3, created: 0 })).toBe(
      "Stop this reply? It will be discarded, your message returned to the composer, and its changes to 3 files undone.",
    );
    expect(stopQuestion({ changed: 0, created: 2 })).toBe(
      "Stop this reply? It will be discarded, your message returned to the composer, and the 2 files it created deleted.",
    );
    expect(stopQuestion({ changed: 2, created: 1 })).toBe(
      "Stop this reply? It will be discarded, your message returned to the composer, its changes to 2 files undone, and the 1 file it created deleted.",
    );
  });

  it("a send that gave the composer nothing (waiting notes alone) never says the message goes back", () => {
    expect(stopQuestion({ changed: 0, created: 0 }, false)).toBe("Stop this reply? It will be discarded.");
    expect(stopQuestion({ changed: 1, created: 0 }, false)).toBe(
      "Stop this reply? It will be discarded and its change to 1 file undone.",
    );
    expect(stopQuestion({ changed: 2, created: 1 }, false)).toBe(
      "Stop this reply? It will be discarded, its changes to 2 files undone, and the 1 file it created deleted.",
    );
    for (const counts of [
      { changed: 0, created: 0 },
      { changed: 3, created: 2 },
    ]) {
      expect(stopQuestion(counts, false)).not.toContain("composer");
    }
  });
});

describe("notice parts", () => {
  it("join with one space and skip what is empty; plain text stays a string without a link", () => {
    expect(partsText(joinNotice("One.", "", null, [{ text: "Two." }], undefined))).toBe("One. Two.");
    expect(noticeOf([{ text: "a" }, { text: "b" }])).toBe("ab");
    const linked = [{ text: "“" }, { text: "a.md", file: "f1" }, { text: "”" }];
    expect(noticeOf(linked)).toEqual(linked);
  });
});

describe("the notices a landed reply files with its turn", () => {
  const LIMIT = "This reply stopped at its limit of 32 file changes. The files it changed are kept; ask for the rest in your next message.";

  it("the change limit's words are the server's detail; without one, ours", () => {
    expect(noticeText({ code: "changes_limit", detail: LIMIT })).toBe(LIMIT);
    expect(noticeText({ code: "changes_limit", detail: "" })).toBe(CHANGES_LIMIT_NOTICE);
    expect(noticeText({ code: "changes_limit" })).toBe(CHANGES_LIMIT_NOTICE);
    expect(CHANGES_LIMIT_NOTICE).toBe(
      "This reply stopped at its file change limit. The files it changed are kept; ask for the rest in your next message.",
    );
    /* Another code without words has none of ours. */
    expect(noticeText({ code: "images_omitted", detail: "" })).toBe("");
  });

  it("each kept end without words has ours, by its code; an automatic reply's and a proposing one's read so", () => {
    expect(noticeText({ code: "proposal_repeated" })).toBe(
      "This reply stopped: it proposed the same change again. The changes it proposed are kept for you to apply.",
    );
    expect(noticeText({ code: "step_limit", detail: "" })).toBe(
      "This reply stopped after the most steps allowed. The changes it proposed are kept for you to apply.",
    );
    expect(noticeText({ code: "messages_limit" })).toBe(
      "This reply stopped: it tried to send more messages than one reply may. The messages it sent were delivered.",
    );
    expect(keptEndText("changes_limit", { proposed: true })).toBe(
      "This reply stopped at its file change limit. The changes it proposed are kept for you to apply; ask for the rest in your next message.",
    );
    expect(keptEndText("changes_limit", { automatic: true })).toBe(
      "This automatic reply stopped at its file change limit. The files it changed are kept.",
    );
    expect(keptEndText("proposal_repeated", { automatic: true })).toBe(
      "This automatic reply stopped: it proposed the same change again. The changes it proposed are kept for you to apply.",
    );
    expect(keptEndText("messages_limit", { automatic: true })).toBe(
      "This automatic reply stopped: it tried to send more messages than one reply may. The messages it sent were delivered.",
    );
    /* A code this client doesn't know still says the reply ended. */
    expect(keptEndText("later_code")).toBe("This reply stopped without writing an answer.");
  });

  it("every code but the wait line's and the earlier reply's, less those seen, in order", () => {
    const notices = [
      { code: "queued", detail: "waiting" },
      { code: "images_omitted", detail: "pictures left out" },
      { code: "earlier_reply_undone", detail: "", files: {} },
      { code: "model_pending", detail: "the model" },
      { code: "changes_limit", detail: "" },
      { code: "tools_flattened", detail: "" },
    ];
    expect(turnNoticeTexts(notices)).toEqual(["pictures left out", CHANGES_LIMIT_NOTICE]);
    expect(turnNoticeTexts(notices, ["images_omitted"])).toEqual([CHANGES_LIMIT_NOTICE]);
    expect(turnNoticeTexts(undefined)).toEqual([]);
    expect(turnNoticeTexts([null, "x", { detail: "no code" }])).toEqual([]);
  });
});

describe("appliedKeptText", () => {
  it("a kept end's words, the server's included, say the proposed changes were applied; others stay", () => {
    expect(
      appliedKeptText(
        "This reply stopped at its limit of 3 file changes. The changes it proposed are kept for you to apply; ask for the rest in your next message.",
      ),
    ).toBe("This reply stopped at its limit of 3 file changes. The changes it proposed have been applied; ask for the rest in your next message.");
    expect(appliedKeptText("This automatic reply stopped at its limit of 1 file change. The changes it proposed are kept for you to apply.")).toBe(
      "This automatic reply stopped at its limit of 1 file change. The changes it proposed have been applied.",
    );
    expect(appliedKeptText(CHANGES_LIMIT_NOTICE)).toBe(CHANGES_LIMIT_NOTICE);
  });
});
