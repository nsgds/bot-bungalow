// @vitest-environment node
/* Turns in a transcript: which row starts one, how a tool turn's rows group
 * into steps and an answer, the last turn Undo takes, the fold's label and
 * the transcript as drawn. */

import { describe, expect, it } from "vitest";
import type { Message } from "./api";
import {
  foldKey,
  foldLabel,
  groupTranscript,
  landedTurn,
  lastTurn,
  pairCalls,
  replyKey,
  slashParts,
  startsTurn,
  stepProgress,
  transcriptItems,
  turnFiles,
} from "./turns";

function row(overrides: Partial<Message> & Pick<Message, "id" | "role">): Message {
  return {
    content: "",
    attachments: [],
    reasoning: null,
    reasoning_level: null,
    reasoning_enabled: false,
    streamed: true,
    long_response: false,
    prompt_tokens: null,
    created_at: "2026-09-28T00:00:00Z",
    ...overrides,
  };
}

function call(id: string, name = "read_file", args = '{"path": "notes/a.md"}') {
  return { id, name, arguments: args };
}

function toolRow(id: string, callId: string, name: string, status: "ok" | "error" | "deferred" = "ok"): Message {
  return row({
    id,
    role: "tool",
    turn_id: "u1",
    tool_call_id: callId,
    tool_name: name,
    tool_status: status,
    tool_summary: `${name} ${status}`,
    content: "result",
  });
}

/* A user row, a step of two calls, a step of one, and the answer. */
function toolTurn(): Message[] {
  return [
    row({ id: "u1", role: "user", turn_id: "u1", content: "what's in my notes?" }),
    row({ id: "s1", role: "assistant", turn_id: "u1", tool_calls: [call("c1"), call("c2", "search_files")] }),
    toolRow("t2", "c2", "search_files"),
    toolRow("t1", "c1", "read_file"),
    row({ id: "s2", role: "assistant", turn_id: "u1", content: "one more", tool_calls: [call("c3")] }),
    toolRow("t3", "c3", "read_file"),
    row({ id: "f1", role: "assistant", turn_id: "u1", content: "the answer" }),
  ];
}

/* A reply kept at its file change limit: it ends on its last step's tool
 * rows, with no answer. */
function keptTurn(): Message[] {
  return toolTurn().slice(0, -1);
}

describe("startsTurn", () => {
  it("a row whose turn id is its own; a legacy user row with none; nothing else", () => {
    expect(startsTurn(row({ id: "u1", role: "user", turn_id: "u1" }))).toBe(true);
    expect(startsTurn(row({ id: "u1", role: "user", turn_id: null }))).toBe(true);
    expect(startsTurn(row({ id: "u1", role: "user" }))).toBe(true);
    expect(startsTurn(row({ id: "a1", role: "assistant", turn_id: null }))).toBe(false);
    expect(startsTurn(row({ id: "a1", role: "assistant", turn_id: "u1" }))).toBe(false);
    expect(startsTurn(row({ id: "t1", role: "tool", turn_id: "u1" }))).toBe(false);
  });
});

describe("groupTranscript", () => {
  it("a tool turn: the user row, its steps with their results matched by call id, the answer", () => {
    const [turn] = groupTranscript(toolTurn());
    expect(turn.user?.id).toBe("u1");
    expect(turn.steps.map((step) => step.row?.id)).toEqual(["s1", "s2"]);
    expect(turn.steps[0].results.map((result) => result.id)).toEqual(["t2", "t1"]);
    expect(turn.steps[1].results.map((result) => result.id)).toEqual(["t3"]);
    expect(turn.final?.id).toBe("f1");
    expect(turn.rows).toHaveLength(7);
  });

  it("legacy rows without turn ids pair positionally; rows before any user row form their own group", () => {
    const turns = groupTranscript([
      row({ id: "o1", role: "assistant", content: "an orphan" }),
      row({ id: "u1", role: "user" }),
      row({ id: "a1", role: "assistant" }),
      row({ id: "u2", role: "user" }),
    ]);
    expect(turns.map((turn) => [turn.user?.id ?? null, turn.rows.map((item) => item.id)])).toEqual([
      [null, ["o1"]],
      ["u1", ["u1", "a1"]],
      ["u2", ["u2"]],
    ]);
    expect(turns[1].final?.id).toBe("a1");
    expect(turns[2].final).toBeNull();
  });

  it("a tool row whose step row is missing still gets a step of its own", () => {
    const [turn] = groupTranscript([row({ id: "u1", role: "user", turn_id: "u1" }), toolRow("t1", "c9", "read_file")]);
    expect(turn.steps).toHaveLength(1);
    expect(turn.steps[0].row).toBeNull();
    expect(pairCalls(turn.steps[0])).toEqual([{ call: null, result: turn.steps[0].results[0] }]);
  });
});

describe("pairCalls", () => {
  it("calls in the order made, each with its result; a result for no call comes last", () => {
    const [turn] = groupTranscript([...toolTurn().slice(0, 4), toolRow("tx", "c-other", "list_files")]);
    const pairs = pairCalls(turn.steps[0]);
    expect(pairs.map((pair) => [pair.call?.id ?? null, pair.result?.id ?? null])).toEqual([
      ["c1", "t1"],
      ["c2", "t2"],
      [null, "tx"],
    ]);
  });
});

describe("lastTurn", () => {
  it("after a tool turn: its user row and its answer, the last row", () => {
    const rows = [row({ id: "u0", role: "user", turn_id: "u0" }), row({ id: "a0", role: "assistant", turn_id: "u0" }), ...toolTurn()];
    const turn = lastTurn(rows);
    expect(turn?.start.id).toBe("u1");
    expect(turn?.startIndex).toBe(2);
    expect(turn?.last.id).toBe("f1");
  });

  it("a message without a reply is its own last row; no turn start, no turn", () => {
    const alone = lastTurn([row({ id: "u1", role: "user" })]);
    expect(alone?.start.id).toBe("u1");
    expect(alone?.last.id).toBe("u1");
    expect(lastTurn([row({ id: "o1", role: "assistant" })])).toBeNull();
    expect(lastTurn([])).toBeNull();
  });
});

describe("foldLabel", () => {
  it("steps, then what they did by tool name, never a path", () => {
    const [turn] = groupTranscript(toolTurn());
    expect(foldLabel(turn.steps)).toBe("2 steps · read 2 files, 1 search");
  });

  it("singulars, listings, and failures counted apart", () => {
    const rows = [
      row({ id: "u1", role: "user", turn_id: "u1" }),
      row({ id: "s1", role: "assistant", turn_id: "u1", tool_calls: [call("c1", "list_files"), call("c2"), call("c3", "nope")] }),
      toolRow("t1", "c1", "list_files"),
      toolRow("t2", "c2", "read_file"),
      toolRow("t3", "c3", "nope", "error"),
    ];
    const [turn] = groupTranscript(rows);
    expect(foldLabel(turn.steps)).toBe("1 step · read 1 file, 1 listing, 1 failed");
    expect(foldLabel([{ row: rows[1], results: [] }])).toBe("1 step");
  });

  it("files viewed as pictures are counted after reads; a failed view is a failure", () => {
    const rows = [
      row({ id: "u1", role: "user", turn_id: "u1" }),
      row({
        id: "s1",
        role: "assistant",
        turn_id: "u1",
        tool_calls: [call("c1"), call("c2", "view_file"), call("c3", "view_file"), call("c4", "search_files")],
      }),
      toolRow("t1", "c1", "read_file"),
      toolRow("t2", "c2", "view_file"),
      toolRow("t3", "c3", "view_file"),
      toolRow("t4", "c4", "search_files"),
      row({ id: "s2", role: "assistant", turn_id: "u1", tool_calls: [call("c5", "view_file")] }),
      toolRow("t5", "c5", "view_file", "error"),
    ];
    const [turn] = groupTranscript(rows);
    expect(foldLabel(turn.steps)).toBe("2 steps · read 1 file, viewed 2 files, 1 search, 1 failed");
    const [one] = groupTranscript([
      row({ id: "u2", role: "user", turn_id: "u2" }),
      row({ id: "s3", role: "assistant", turn_id: "u2", tool_calls: [call("c6", "view_file")] }),
      { ...toolRow("t6", "c6", "view_file"), turn_id: "u2" },
    ]);
    expect(foldLabel(one.steps)).toBe("1 step · viewed 1 file");
  });

  it("writes kept as proposals are proposed changes, never failures, nor is one proposed already; a refused write with no proposal is a failure", () => {
    const proposal = (id: string) => ({ id, path: `${id}.md`, action: "edit" as const, file_id: "f", new_file: false, applied: null });
    const rows = [
      row({ id: "u1", role: "user", turn_id: "u1" }),
      row({
        id: "s1",
        role: "assistant",
        turn_id: "u1",
        tool_calls: [call("c1", "edit_file"), call("c2", "write_file"), call("c3", "write_file"), call("c4"), call("c5", "write_file")],
      }),
      { ...toolRow("t1", "c1", "edit_file", "error"), proposal: proposal("t1") },
      { ...toolRow("t2", "c2", "write_file", "error"), proposal: proposal("t2") },
      { ...toolRow("t3", "c3", "write_file", "error"), proposal: null },
      toolRow("t4", "c4", "read_file"),
      { ...toolRow("t5", "c5", "write_file", "error"), proposal: null, proposal_duplicate: true, tool_summary: "Already proposed: not changed" },
    ];
    const [turn] = groupTranscript(rows);
    expect(foldLabel(turn.steps)).toBe("1 step · proposed 2 changes · read 1 file, 1 failed");
    const [one] = groupTranscript(rows.slice(0, 3));
    expect(foldLabel(one.steps)).toBe("1 step · proposed 1 change");
  });

  it("an applied proposal is its file's change alone, never also a proposed one; the others stay proposed", () => {
    const applied = (id: string) => ({
      id,
      path: `notes/${id}.md`,
      action: "edit" as const,
      file_id: id,
      new_file: false,
      applied: { version_id: `${id}-v2`, number: 2 },
    });
    const rows = [
      row({ id: "u1", role: "user", turn_id: "u1" }),
      row({ id: "s1", role: "assistant", turn_id: "u1", tool_calls: [call("c1", "edit_file"), call("c2", "edit_file")] }),
      { ...writeRow("t1", "c1", "edit_file", "a", "edited", 2), tool_status: "error" as const, proposal: applied("a") },
      { ...toolRow("t2", "c2", "edit_file", "error"), proposal: { id: "t2", path: "notes/b.md", action: "edit" as const, file_id: "b", new_file: false, applied: null } },
    ];
    const [turn] = groupTranscript(rows);
    expect(foldLabel(turn.steps)).toBe("1 step · changed 1 file, proposed 1 change");
    const [one] = groupTranscript(rows.slice(0, 3));
    expect(foldLabel(one.steps)).toBe("1 step · changed 1 file");
  });
});

/* A write's tool row: the version it wrote to one file. */
function writeRow(
  id: string,
  callId: string,
  name: string,
  fileId: string,
  action: "created" | "written" | "edited" | "appended",
  number: number,
  extra: { base?: string | null; path?: string; gone?: boolean } = {},
): Message {
  return {
    ...toolRow(id, callId, name),
    change: {
      file_id: fileId,
      path: extra.path ?? `notes/${fileId}.md`,
      version_id: `${fileId}-v${number}`,
      number,
      parent_version_id: action === "created" ? null : `${fileId}-v${number - 1}`,
      turn_base_version_id: action === "created" ? null : (extra.base ?? `${fileId}-base`),
      action,
      latest_number: number,
      gone: extra.gone ?? false,
      version_gone: false,
      undone: false,
    },
  };
}

describe("foldLabel and messages to other chats", () => {
  function sendRow(id: string, callId: string, kind: "note" | "request", status: "ok" | "error" | "deferred" = "ok"): Message {
    return {
      ...toolRow(id, callId, "send_message", status),
      sent:
        status === "ok"
          ? {
              id: `m-${id}`,
              number: 1,
              kind,
              state: "queued",
              hold: null,
              from: { id: "c2", number: 2, title: "Planner" },
              to: { id: "c3", number: 3, title: "Researcher" },
              request_number: null,
              text: "x",
              text_chars: 1,
              created_at: "2026-09-29T00:00:00Z",
            }
          : null,
    };
  }

  it("the messages sent come after the changes; listing the chats joins the reads; never a title", () => {
    const [turn] = groupTranscript([
      row({ id: "u1", role: "user", turn_id: "u1" }),
      row({
        id: "s1",
        role: "assistant",
        turn_id: "u1",
        tool_calls: [call("c1", "list_chats", "{}"), call("c2"), call("c3", "write_file")],
      }),
      toolRow("t1", "c1", "list_chats"),
      toolRow("t2", "c2", "read_file"),
      writeRow("t3", "c3", "write_file", "x", "created", 1),
      row({ id: "s2", role: "assistant", turn_id: "u1", tool_calls: [call("c4", "send_message"), call("c5", "send_message")] }),
      sendRow("t4", "c4", "note"),
      sendRow("t5", "c5", "note"),
    ]);
    expect(foldLabel(turn.steps)).toBe("2 steps · created 1 file · sent 2 notes · read 1 file, listed chats");
    expect(foldLabel(turn.steps)).not.toContain("Researcher");
  });

  it("one note, a question apart, a failed send a failure, a deferred one nothing", () => {
    const [turn] = groupTranscript([
      row({ id: "u1", role: "user", turn_id: "u1" }),
      row({
        id: "s1",
        role: "assistant",
        turn_id: "u1",
        tool_calls: [call("c1", "send_message"), call("c2", "send_message"), call("c3", "send_message"), call("c4", "send_message")],
      }),
      sendRow("t1", "c1", "note"),
      sendRow("t2", "c2", "request"),
      sendRow("t3", "c3", "note", "error"),
      sendRow("t4", "c4", "note", "deferred"),
    ]);
    expect(foldLabel(turn.steps)).toBe("1 step · sent 1 note, 1 question · 1 failed");
  });

  it("a send an older server stored without its message still counts as a note; chats listed twice read once", () => {
    const [turn] = groupTranscript([
      row({ id: "u1", role: "user", turn_id: "u1" }),
      row({
        id: "s1",
        role: "assistant",
        turn_id: "u1",
        tool_calls: [call("c1", "send_message"), call("c2", "list_chats", "{}"), call("c3", "list_chats", "{}")],
      }),
      toolRow("t1", "c1", "send_message"),
      toolRow("t2", "c2", "list_chats"),
      toolRow("t3", "c3", "list_chats"),
    ]);
    expect(foldLabel(turn.steps)).toBe("1 step · sent 1 note · listed chats");
  });
});

describe("foldLabel and the file changes", () => {
  /* Two files changed (one of them twice), one created then extended, a read. */
  function writeTurn(): Message[] {
    return [
      row({ id: "u1", role: "user", turn_id: "u1" }),
      row({ id: "s1", role: "assistant", turn_id: "u1", tool_calls: [call("c1"), call("c2", "edit_file")] }),
      toolRow("t1", "c1", "read_file"),
      writeRow("t2", "c2", "edit_file", "a", "edited", 4),
      row({ id: "s2", role: "assistant", turn_id: "u1", tool_calls: [call("c3", "write_file"), call("c4", "edit_file")] }),
      writeRow("t3", "c3", "write_file", "n", "created", 1),
      writeRow("t4", "c4", "edit_file", "a", "edited", 5),
      row({ id: "s3", role: "assistant", turn_id: "u1", tool_calls: [call("c5", "append_file"), call("c6", "write_file")] }),
      writeRow("t5", "c5", "append_file", "n", "appended", 2),
      writeRow("t6", "c6", "write_file", "b", "written", 7),
    ];
  }

  it("the changes come first, each file once, a created file not also changed", () => {
    const [turn] = groupTranscript(writeTurn());
    expect(foldLabel(turn.steps)).toBe("3 steps · changed 2 files, created 1 · read 1 file");
  });

  it("created alone names its files; nothing but writes has no third part", () => {
    const [turn] = groupTranscript([
      row({ id: "u1", role: "user", turn_id: "u1" }),
      row({ id: "s1", role: "assistant", turn_id: "u1", tool_calls: [call("c1", "write_file"), call("c2", "write_file")] }),
      writeRow("t1", "c1", "write_file", "x", "created", 1),
      writeRow("t2", "c2", "write_file", "y", "created", 1),
    ]);
    expect(foldLabel(turn.steps)).toBe("1 step · created 2 files");
  });

  it("a deferred call is neither counted nor a failure", () => {
    const [turn] = groupTranscript([
      row({ id: "u1", role: "user", turn_id: "u1" }),
      row({ id: "s1", role: "assistant", turn_id: "u1", tool_calls: [call("c1", "edit_file"), call("c2"), call("c3", "search_files")] }),
      writeRow("t1", "c1", "edit_file", "a", "edited", 2),
      toolRow("t2", "c2", "read_file", "deferred"),
      toolRow("t3", "c3", "search_files", "deferred"),
    ]);
    expect(foldLabel(turn.steps)).toBe("1 step · changed 1 file");
    expect(foldLabel(turn.steps)).not.toContain("failed");
  });

  it("turnFiles: each file once, in the order first changed; the net change runs from the base to the turn's last version", () => {
    const [turn] = groupTranscript(writeTurn());
    expect(turnFiles(turn.steps)).toEqual([
      { key: "a", fileId: "a", path: "notes/a.md", created: false, gone: false, baseVersionId: "a-base", versionId: "a-v5", number: 5 },
      { key: "n", fileId: "n", path: "notes/n.md", created: true, gone: false, baseVersionId: null, versionId: "n-v2", number: 2 },
      { key: "b", fileId: "b", path: "notes/b.md", created: false, gone: false, baseVersionId: "b-base", versionId: "b-v7", number: 7 },
    ]);
  });

  it("turnFiles: a file deleted since says so; the path is where it is now", () => {
    const [turn] = groupTranscript([
      row({ id: "u1", role: "user", turn_id: "u1" }),
      row({ id: "s1", role: "assistant", turn_id: "u1", tool_calls: [call("c1", "edit_file"), call("c2", "edit_file")] }),
      writeRow("t1", "c1", "edit_file", "a", "edited", 2, { path: "old/a.md" }),
      writeRow("t2", "c2", "edit_file", "a", "edited", 3, { path: "moved/a.md", gone: true }),
    ]);
    expect(turnFiles(turn.steps)).toEqual([
      { key: "a", fileId: "a", path: "moved/a.md", created: false, gone: true, baseVersionId: "a-base", versionId: "a-v3", number: 3 },
    ]);
    expect(turnFiles(groupTranscript(toolTurn())[0].steps)).toEqual([]);
  });

  /* A later write of a file the turn created, once the first version was
   * deleted: its null base still says the turn created it. */
  function createdThenEdited(base: string | null | undefined): Message[] {
    const edit = writeRow("t2", "c2", "edit_file", "n", "edited", 2);
    const change = { ...edit.change!, turn_base_version_id: base as string | null };
    if (base === undefined) delete (change as Partial<typeof change>).turn_base_version_id;
    return [
      row({ id: "u1", role: "user", turn_id: "u1" }),
      row({ id: "s1", role: "assistant", turn_id: "u1", tool_calls: [call("c1", "write_file"), call("c2", "edit_file")] }),
      /* The creating write's version is gone, so its row has no change. */
      toolRow("t1", "c1", "write_file"),
      { ...edit, change },
    ];
  }

  it("turnFiles: a file the turn created is still created once its first version is deleted", () => {
    const [turn] = groupTranscript(createdThenEdited(null));
    expect(turnFiles(turn.steps)).toEqual([
      { key: "n", fileId: "n", path: "notes/n.md", created: true, gone: false, baseVersionId: null, versionId: "n-v2", number: 2 },
    ]);
    expect(foldLabel(turn.steps)).toBe("1 step · created 1 file");
  });

  it("turnFiles: an older server's change without a base runs from the version it was made from", () => {
    const [turn] = groupTranscript(createdThenEdited(undefined));
    expect(turnFiles(turn.steps)[0]).toMatchObject({ created: false, baseVersionId: "n-v1" });
  });

  it("turnFiles: two deleted files whose ids are gone are two files, keyed by their versions", () => {
    const gone = (id: string, callId: string, fileId: string, path: string): Message => {
      const written = writeRow(id, callId, "write_file", fileId, "written", 3, { path, gone: true });
      return { ...written, change: { ...written.change!, file_id: null, version_gone: true } };
    };
    const [turn] = groupTranscript([
      row({ id: "u1", role: "user", turn_id: "u1" }),
      row({ id: "s1", role: "assistant", turn_id: "u1", tool_calls: [call("c1", "write_file"), call("c2", "write_file")] }),
      gone("t1", "c1", "x", "old/x.md"),
      gone("t2", "c2", "y", "old/y.md"),
    ]);
    expect(turnFiles(turn.steps)).toEqual([
      { key: "v:x-v3", fileId: null, path: "old/x.md", created: false, gone: true, baseVersionId: "x-base", versionId: "x-v3", number: 3 },
      { key: "v:y-v3", fileId: null, path: "old/y.md", created: false, gone: true, baseVersionId: "y-base", versionId: "y-v3", number: 3 },
    ]);
    expect(foldLabel(turn.steps)).toBe("1 step · changed 2 files");
  });
});

describe("slashParts", () => {
  it("cuts after each slash, losing nothing", () => {
    expect(slashParts("Read notes/drafts/plan.md, lines 1-200")).toEqual(["Read notes/", "drafts/", "plan.md, lines 1-200"]);
    expect(slashParts("Listed the whole project")).toEqual(["Listed the whole project"]);
    expect(slashParts("a//b/")).toEqual(["a/", "/", "b/"]);
    expect(slashParts("")).toEqual([""]);
    const text = "Couldn't read Archive/2025/q1/notes.md: not found";
    expect(slashParts(text).join("")).toBe(text);
  });
});

describe("a reply that ended on its steps (kept at the change limit)", () => {
  const earlier = [row({ id: "u0", role: "user", turn_id: "u0" }), row({ id: "a0", role: "assistant", turn_id: "u0" })];

  it("groups as a turn with its steps and no answer", () => {
    const [turn] = groupTranscript(keptTurn());
    expect(turn.user?.id).toBe("u1");
    expect(turn.steps.map((step) => step.row?.id)).toEqual(["s1", "s2"]);
    expect(turn.final).toBeNull();
  });

  it("draws as the user row and its fold, nothing after; Undo's last row is its last tool row", () => {
    const rows = [...earlier, ...keptTurn()];
    expect(transcriptItems(rows).map((item) => (item.kind === "fold" ? item.key : item.message.id))).toEqual([
      "u0",
      "a0",
      "u1",
      "fold:u1",
    ]);
    expect(lastTurn(rows)?.start.id).toBe("u1");
    expect(lastTurn(rows)?.last.id).toBe("t3");
  });

  it("its reply is keyed by its fold; an answered turn's by its answer", () => {
    const [kept] = groupTranscript(keptTurn());
    expect(replyKey(kept)).toBe("fold:u1");
    const [answered] = groupTranscript(toolTurn());
    expect(replyKey(answered)).toBe("f1");
  });
});

describe("landedTurn", () => {
  it("the turn the id starts, else the last", () => {
    const rows = [row({ id: "u0", role: "user", turn_id: "u0" }), row({ id: "a0", role: "assistant", turn_id: "u0" }), ...keptTurn()];
    expect(landedTurn(rows, "u0")?.final?.id).toBe("a0");
    expect(landedTurn(rows, "u1")?.user?.id).toBe("u1");
    expect(landedTurn(rows)?.user?.id).toBe("u1");
    expect(landedTurn(rows, "gone")?.user?.id).toBe("u1");
    expect(landedTurn([])).toBeUndefined();
  });
});

describe("stepProgress", () => {
  it("tool steps stored against the limit", () => {
    expect(stepProgress(3, 20)).toBe("3 of up to 20 steps");
  });
});

describe("transcriptItems", () => {
  it("draws the user row, one fold where the steps stand, then the answer — never a tool row", () => {
    const rows = [row({ id: "u0", role: "user", turn_id: "u0" }), row({ id: "a0", role: "assistant", turn_id: "u0" }), ...toolTurn()];
    const items = transcriptItems(rows);
    expect(items.map((item) => (item.kind === "fold" ? item.key : item.message.id))).toEqual([
      "u0",
      "a0",
      "u1",
      "fold:u1",
      "f1",
    ]);
    const fold = items[3];
    expect(fold.kind === "fold" && fold.ids).toEqual(["s1", "t2", "t1", "s2", "t3"]);
    expect(fold.kind === "fold" && foldKey(fold.turn)).toBe("fold:u1");
  });

  it("a turn without steps draws as before", () => {
    const rows = [row({ id: "u1", role: "user" }), row({ id: "a1", role: "assistant" })];
    expect(transcriptItems(rows).map((item) => item.kind)).toEqual(["row", "row"]);
  });
});
