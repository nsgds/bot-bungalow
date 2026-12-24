/* The write tools as the client reads them: a live event's `change` taken
 * only when well formed, the live counts Stop's question uses (distinct
 * files, created apart and never also changed), the callout's live lines
 * (each file once, its latest successful write), a write call's arguments as
 * text even when the detail cut them off, and one verb per kind of version. */
import { describe, expect, it } from "vitest";
import {
  changeOf,
  changeVerb,
  isClipped,
  isWriteTool,
  liveFileCounts,
  liveFileLines,
  looseStringField,
  writeArguments,
} from "./writeCalls";

describe("changeOf", () => {
  it("a file id and a write's kind of version; anything else is no change", () => {
    expect(changeOf({ file_id: "f1", action: "edited" })).toEqual({ file_id: "f1", action: "edited" });
    expect(changeOf({ file_id: "f1", action: "reverted" })).toBeNull();
    expect(changeOf({ file_id: 3, action: "edited" })).toBeNull();
    expect(changeOf(undefined)).toBeNull();
    expect(changeOf("f1")).toBeNull();
  });
});

describe("liveFileCounts", () => {
  it("distinct files, a file counted by its first change: created then edited is one created file", () => {
    expect(
      liveFileCounts([
        { file_id: "a", action: "edited" },
        null,
        { file_id: "a", action: "edited" },
        { file_id: "b", action: "created" },
        { file_id: "b", action: "appended" },
        { file_id: "c", action: "written" },
      ]),
    ).toEqual({ changed: 2, created: 1 });
    expect(liveFileCounts([])).toEqual({ changed: 0, created: 0 });
  });
});

describe("liveFileLines", () => {
  it("each file once, first changed first, with its latest successful write's line; failures and calls without a change add nothing", () => {
    const ok = (summary: string) => ({ ok: true, summary });
    expect(
      liveFileLines([
        { change: { file_id: "a", action: "edited" }, result: ok("Edited a.md (+1 −0) → version 2") },
        { change: { file_id: "b", action: "created" }, result: ok("Created b.md") },
        { change: null, result: ok("Read a.md, lines 1-3 of 3") },
        { change: { file_id: "a", action: "edited" }, result: { ok: false, summary: "Proposed: not changed until you apply it" } },
        { change: { file_id: "c", action: "written" }, result: null },
        { change: { file_id: "a", action: "appended" }, result: ok("Extended a.md → version 3") },
      ]),
    ).toEqual([
      { key: "a", text: "Extended a.md → version 3" },
      { key: "b", text: "Created b.md" },
    ]);
    expect(liveFileLines([])).toEqual([]);
  });
});

describe("looseStringField", () => {
  it("decodes a member's escapes up to its closing quote", () => {
    expect(looseStringField('{"path":"a\\/b.md","content":"x\\n\\"y\\" \\u00e9"}', "content")).toBe('x\n"y" é');
    expect(looseStringField('{"path": "notes/a.md"}', "path")).toBe("notes/a.md");
  });

  it("a member cut off mid-string gives what there is; a missing one gives null", () => {
    expect(looseStringField('{"path":"a.md","content":"first part, then the cu', "content")).toBe(
      "first part, then the cu",
    );
    expect(looseStringField('{"content":"abc\\', "content")).toBe("abc");
    expect(looseStringField('{"content":"abc"}', "path")).toBeNull();
  });

  it("a key spelled inside another member's text is not the member", () => {
    const raw = JSON.stringify({ content: 'say "path": "x" here', path: "real.md" });
    expect(looseStringField(raw, "path")).toBe("real.md");
  });
});

describe("writeArguments", () => {
  it("write_file and append_file: the path and what is written", () => {
    expect(writeArguments({ id: "c1", name: "write_file", arguments: '{"path":"a.md","content":"hello"}' })).toEqual({
      path: "a.md",
      text: "hello",
      oldText: null,
      newText: null,
      replaceAll: false,
    });
    expect(writeArguments({ id: "c1", name: "append_file", arguments: '{"path":"log.md","text":"more"}' }).text).toBe("more");
  });

  it("edit_file: the replaced and new text, and replace_all as JSON or a string", () => {
    const args = writeArguments({
      id: "c1",
      name: "edit_file",
      arguments: '{"path":"a.md","old_text":"old","new_text":"new","replace_all":"true"}',
    });
    expect(args).toMatchObject({ path: "a.md", oldText: "old", newText: "new", replaceAll: true, text: null });
    expect(
      writeArguments({ id: "c1", name: "edit_file", arguments: '{"path":"a.md","old_text":"o","new_text":"n"}' }).replaceAll,
    ).toBe(false);
  });

  it("a clipped call is read member by member", () => {
    const args = writeArguments({
      id: "c1",
      name: "write_file",
      arguments: '{"path":"notes/a.md","content":"the first two thousand chara',
      arguments_chars: 9000,
    });
    expect(args.path).toBe("notes/a.md");
    expect(args.text).toBe("the first two thousand chara");
  });

  it("a clipped edit's replace_all is read before the cut, as JSON or a string; after it, it is unknown (false)", () => {
    const cut = (head: string) => writeArguments({ id: "c1", name: "edit_file", arguments: head, arguments_chars: 9000 });
    expect(cut('{"path":"a.md","replace_all":true,"old_text":"the first part').replaceAll).toBe(true);
    expect(cut('{"path":"a.md","replace_all": "true","old_text":"the first part').replaceAll).toBe(true);
    expect(cut('{"path":"a.md","replace_all":false,"old_text":"the first part').replaceAll).toBe(false);
    expect(cut('{"path":"a.md","old_text":"the first part').replaceAll).toBe(false);
  });
});

describe("the rest", () => {
  it("clipped when the full length is longer than what came, in code points", () => {
    expect(isClipped({ id: "c", name: "write_file", arguments: "ab", arguments_chars: 9 })).toBe(true);
    expect(isClipped({ id: "c", name: "write_file", arguments: "😀", arguments_chars: 1 })).toBe(false);
    expect(isClipped({ id: "c", name: "write_file", arguments: "ab" })).toBe(false);
  });

  it("the three write tools, and one verb per kind of version", () => {
    expect(["write_file", "edit_file", "append_file", "read_file", null].map(isWriteTool)).toEqual([
      true,
      true,
      true,
      false,
      false,
    ]);
    expect(["created", "written", "edited", "appended"].map(changeVerb)).toEqual([
      "Created",
      "Rewrote",
      "Edited",
      "Extended",
    ]);
  });
});
