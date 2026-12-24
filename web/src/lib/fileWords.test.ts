/* The file store's wording: a folder as the breadcrumb names it, a
 * version's delete confirm from what it frees, its one-line summary, a
 * file's type label and the reader notes; M9.4's deleting several and all
 * older versions, the selection count, the clash lines shared by the
 * upload strip and the move picker (the upload's pinned again in
 * UploadQueue.test.ts), the picker's lead lines and the move notice. The
 * entry delete confirm is pinned in FileBrowser.test.ts. A chat attachment's
 * version line and whether its file has moved since. */
import { describe, expect, it } from "vitest";
import { ApiError, type Entry, type FileVersion, type MoveResult } from "./api";
import {
  attachRefusal,
  bulkDeleteNotice,
  bulkDeleteQuestion,
  cantAttachReason,
  changedFilesLine,
  changedSinceParts,
  conflictText,
  coverageHint,
  folderLabel,
  kindLabel,
  MERGE_HINT,
  moveClashLead,
  moveMoreLead,
  moveNotice,
  notAttached,
  olderVersionsDone,
  olderVersionsQuestion,
  readerNoteText,
  readerRefusal,
  restQuestion,
  pathChanged,
  selectedLine,
  sentVersionLine,
  versionDeleteQuestion,
  versionLine,
  versionParts,
  newerVersionParts,
  writtenByParts,
  lineText,
} from "./fileWords";
import { relativeTime } from "./time";

function version(extra: Partial<FileVersion> = {}): FileVersion {
  return {
    id: "v2",
    number: 2,
    size: 1258291,
    action: "replaced",
    restored_from: null,
    created_at: "2026-09-20T11:55:00Z",
    reader: "text",
    reader_note: null,
    format: "Text",
    text_encoding: "utf-8",
    text_chars: 10,
    pdf_pages: null,
    image_width: null,
    image_height: null,
    same_as_current: false,
    frees_bytes: 0,
    ...extra,
  };
}

describe("fileWords", () => {
  it("names a folder the way the breadcrumb does", () => {
    expect(folderLabel([])).toBe("All files");
    expect(folderLabel(["docs", "sub"])).toBe("All files › docs › sub");
  });

  it("words a version's delete from what it frees", () => {
    expect(versionDeleteQuestion(version({ frees_bytes: 1258291 }))).toBe(
      "Delete version 2? This frees 1.2 MB. This can't be undone.",
    );
    expect(versionDeleteQuestion(version())).toBe(
      /* The copy may be another file's, in any project, so it isn't placed. */
      "Delete version 2? The same content is kept elsewhere, so no space is freed. This can't be undone.",
    );
    /* An empty version frees nothing because it holds nothing. */
    expect(versionDeleteQuestion(version({ size: 0 }))).toBe("Delete version 2? This can't be undone.");
  });

  it("sums a version up in one line, as the event that made it, naming what a restore copied", () => {
    const now = new Date("2026-09-20T12:00:00Z");
    /* Never "replaced": beside the current mark it would read as superseded. */
    expect(versionLine(version(), now)).toBe("v2 · uploaded with Replace · 1.2 MB · 5 min ago");
    expect(versionLine(version({ number: 4, action: "restored", restored_from: 1 }), now)).toBe(
      "v4 · restored from v1 · 1.2 MB · 5 min ago",
    );
    expect(versionLine(version({ number: 1, action: "uploaded", size: 10 }), now)).toBe(
      "v1 · uploaded · 10 B · 5 min ago",
    );
  });

  it("a version a chat's reply wrote: the chip's verb in History, by the chat, linked, its title clipped; undone when taken back", () => {
    const now = new Date("2026-09-20T12:00:00Z");
    const planner = { conversation_id: "c7", title: "Planner", number: 3 };
    const line = (extra: Partial<FileVersion>) => versionLine(version({ writer: planner, ...extra }), now);
    expect(line({ number: 1, action: "created" })).toBe("v1 · created by “Planner” · 1.2 MB · 5 min ago");
    expect(line({ number: 4, action: "written" })).toBe("v4 · rewritten by “Planner” · 1.2 MB · 5 min ago");
    expect(line({ number: 5, action: "edited" })).toBe("v5 · edited by “Planner” · 1.2 MB · 5 min ago");
    expect(line({ number: 6, action: "appended" })).toBe("v6 · extended by “Planner” · 1.2 MB · 5 min ago");
    /* Taken back by Undo or Stop: still in History, marked. */
    expect(line({ number: 5, action: "edited", undone: true })).toBe(
      "v5 · edited by “Planner” · undone · 1.2 MB · 5 min ago",
    );
    /* What a revert made: the version it copied. */
    expect(line({ number: 7, action: "reverted", restored_from: 3 })).toBe(
      "v7 · put back to v3 (reply undone) · 1.2 MB · 5 min ago",
    );
    /* The title is a link to the chat, the full title beside it. */
    const parts = versionParts(version({ number: 5, action: "edited", writer: planner }), now);
    expect(parts.filter((part) => part.chat !== undefined)).toEqual([
      { text: "“Planner”", chat: { id: "c7", title: "Planner" } },
    ]);
    /* A long title is clipped at 24 characters; the link keeps it whole. */
    const long = { conversation_id: "c8", title: "A very long chat title that goes on", number: 4 };
    const clipped = versionParts(version({ number: 2, action: "written", writer: long }), now);
    expect(lineText(clipped)).toBe("v2 · rewritten by “A very long chat title t…” · 1.2 MB · 5 min ago");
    expect(clipped.find((part) => part.chat !== undefined)?.chat?.title).toBe("A very long chat title that goes on");
    /* The chat deleted since: named as such, not linked. */
    const gone = versionParts(version({ number: 2, action: "edited", writer: { conversation_id: null, title: null } }), now);
    expect(lineText(gone)).toBe("v2 · edited by a deleted chat · 1.2 MB · 5 min ago");
    expect(gone.some((part) => part.chat !== undefined)).toBe(false);
    /* The owner's own versions carry no writer and read as before. */
    expect(versionLine(version({ undone: false, writer: null }), now)).toBe("v2 · uploaded with Replace · 1.2 MB · 5 min ago");
  });

  it("the facts line names the chat that wrote the version shown, and nobody for the owner's own", () => {
    const planner = { conversation_id: "c7", title: "Planner", number: 3 };
    expect(writtenByParts(version({ action: "edited", writer: planner }))).toEqual([
      { text: " · by " },
      { text: "“Planner”", chat: { id: "c7", title: "Planner" } },
    ]);
    expect(lineText(writtenByParts(version({ action: "created", writer: { conversation_id: null, title: null } }))!)).toBe(
      " · by a deleted chat",
    );
    expect(writtenByParts(version({ action: "replaced", writer: null }))).toBeNull();
    /* A put-back copies an earlier version: not the chat's writing. */
    expect(writtenByParts(version({ action: "reverted", restored_from: 2, writer: planner }))).toBeNull();
  });

  it("a version the owner applied from a reply's proposal: applied by you, proposed by the chat, in History, the facts line and the banner", () => {
    const now = new Date("2026-09-20T12:00:00Z");
    const writer = { conversation_id: "c7", title: "Writer", number: 3 };
    const applied = (extra: Partial<FileVersion>) => version({ writer, applied: true, ...extra });
    expect(versionLine(applied({ number: 1, action: "created" }), now)).toBe(
      "v1 · created, applied by you, proposed by “Writer” · 1.2 MB · 5 min ago",
    );
    expect(versionLine(applied({ number: 3, action: "edited", undone: true }), now)).toBe(
      "v3 · edited, applied by you, proposed by “Writer” · undone · 1.2 MB · 5 min ago",
    );
    expect(versionParts(applied({ number: 2, action: "written" }), now).filter((part) => part.chat !== undefined)).toEqual([
      { text: "“Writer”", chat: { id: "c7", title: "Writer" } },
    ]);
    expect(writtenByParts(applied({ action: "appended" }))).toEqual([
      { text: " · applied by you, proposed by " },
      { text: "“Writer”", chat: { id: "c7", title: "Writer" } },
    ]);
    expect(lineText(writtenByParts(applied({ action: "edited", writer: { conversation_id: null, title: null } }))!)).toBe(
      " · applied by you, proposed by a deleted chat",
    );
    expect(lineText(newerVersionParts(applied({ number: 6, action: "edited" })))).toBe(
      "A newer version exists (version 6, edited, applied by you, proposed by “Writer”).",
    );
    /* The model's own write (applied false) reads as before. */
    expect(versionLine(version({ writer, applied: false, number: 2, action: "edited" }), now)).toBe(
      "v2 · edited by “Writer” · 1.2 MB · 5 min ago",
    );
  });

  it("the newer-version banner says which version and how it was made", () => {
    const planner = { conversation_id: "c7", title: "Planner", number: 3 };
    expect(lineText(newerVersionParts(version({ number: 6, action: "edited", writer: planner })))).toBe(
      "A newer version exists (version 6, edited by “Planner”).",
    );
    expect(lineText(newerVersionParts(version({ number: 6 })))).toBe("A newer version exists (version 6, uploaded with Replace).");
    expect(lineText(newerVersionParts(version({ number: 8, action: "reverted", restored_from: 3, writer: planner })))).toBe(
      "A newer version exists (version 8, put back to v3).",
    );
  });

  it("M17: a hand edit reads as the person's own, and the editor's banner names the newer version", () => {
    const now = new Date("2026-09-20T12:00:00Z");
    expect(versionLine(version({ action: "hand_edited", writer: null }), now)).toBe(
      "v2 · edited by you · 1.2 MB · 5 min ago",
    );
    const planner = { conversation_id: "c7", title: "Planner", number: 3 };
    expect(lineText(changedSinceParts(version({ number: 6, action: "edited", writer: planner })))).toBe(
      "This file changed since you started editing (version 6, edited by “Planner”).",
    );
  });

  it("labels a file by its format, else its extension, else File", () => {
    expect(kindLabel("scan.png", "PNG")).toBe("PNG");
    expect(kindLabel("archive.tar.xz", null)).toBe("XZ");
    expect(kindLabel(".env", null)).toBe("File");
    expect(kindLabel("trailing.", null)).toBe("File");
    expect(kindLabel("Makefile", null)).toBe("File");
  });

  it("says why a file is stored only, with a fallback for a note it doesn't know", () => {
    expect(readerNoteText("not_utf8")).toBe("Text that isn't UTF-8. Save it as UTF-8 to make it readable.");
    expect(readerNoteText("archive")).toBe("Archive. Stored as it is, never unpacked.");
    expect(readerNoteText("image_too_large")).toBe("Image too large to preview. Download to view it.");
    for (const note of ["utf16_no_bom", "office", "heif", "pdf_encrypted", "pdf_unreadable", "binary"]) {
      expect(readerNoteText(note)).not.toBe(readerNoteText(null));
    }
    expect(readerNoteText("from_a_newer_server")).toBe("No preview for this file. Download to open it.");
    expect(readerNoteText(null)).toBe("No preview for this file. Download to open it.");
  });

  it("words deleting several from their union, with what chats keep, and what happened", () => {
    const summary = { files: 17, folders: 2, versions: 31, bytes_freed: 12 * 1024 ** 2, chats_keeping: 0, gone: 0 };
    expect(bulkDeleteQuestion(5, summary)).toBe(
      "Delete the 5 selected items — 17 files, 2 folders and 31 versions in all (frees 12 MB)? This can't be undone.",
    );
    expect(bulkDeleteQuestion(2, { ...summary, folders: 0, versions: 2, files: 2, bytes_freed: 0, chats_keeping: 2 })).toBe(
      "Delete the 2 selected items — 2 files and 2 versions in all? This can't be undone. 2 chats keep their copy; that space is freed when those chats are deleted.",
    );
    expect(bulkDeleteQuestion(2, { ...summary, files: 0, versions: 0, folders: 2, bytes_freed: 0 })).toBe(
      "Delete the 2 selected items — 2 folders in all? This can't be undone.",
    );
    expect(bulkDeleteQuestion(3, { ...summary, files: 1, folders: 0, versions: 1, bytes_freed: 10, chats_keeping: 1 })).toBe(
      "Delete the 3 selected items — 1 file and 1 version in all (frees 10 B)? This can't be undone. 1 chat keeps its copy; that space is freed when that chat is deleted.",
    );
    expect(bulkDeleteNotice(5, 0)).toBe("Deleted 5 items.");
    expect(bulkDeleteNotice(3, 2)).toBe("Deleted 3 items. 2 were already gone.");
    expect(bulkDeleteNotice(1, 1)).toBe("Deleted 1 item. 1 was already gone.");
    expect(bulkDeleteNotice(0, 2)).toBe("Nothing was deleted. 2 were already gone.");
  });

  it("words deleting all older versions: what it frees, or why nothing, and what chats keep", () => {
    const summary = { versions: 12, bytes: 60 * 1024 ** 2, bytes_freed: 40 * 1024 ** 2, chats_keeping: 0 };
    expect(olderVersionsQuestion("notes.md", summary)).toBe(
      "Delete all 12 older versions of “notes.md”? This frees 40 MB. The current version stays. This can't be undone.",
    );
    expect(olderVersionsQuestion("notes.md", { ...summary, bytes_freed: 0 })).toBe(
      "Delete all 12 older versions of “notes.md”? The same content is kept elsewhere, so no space is freed. The current version stays. This can't be undone.",
    );
    expect(olderVersionsQuestion("notes.md", { ...summary, chats_keeping: 2 })).toBe(
      "Delete all 12 older versions of “notes.md”? This frees 40 MB. The current version stays. This can't be undone. 2 chats keep a copy of some of them; that space is freed when those chats are deleted.",
    );
    expect(olderVersionsQuestion("a.md", { versions: 1, bytes: 10, bytes_freed: 10, chats_keeping: 1 })).toBe(
      "Delete the older version of “a.md”? This frees 10 B. The current version stays. This can't be undone. 1 chat keeps a copy of it; that space is freed when that chat is deleted.",
    );
    /* Empty versions free nothing because they hold nothing: nothing is kept elsewhere either. */
    expect(olderVersionsQuestion("draft.md", { versions: 1, bytes: 0, bytes_freed: 0, chats_keeping: 0 })).toBe(
      "Delete the older version of “draft.md”? The current version stays. This can't be undone.",
    );
    expect(olderVersionsDone(12)).toBe("Deleted 12 older versions.");
    expect(olderVersionsDone(1)).toBe("Deleted 1 older version.");
  });

  it("counts the selection", () => {
    expect(selectedLine(3)).toBe("3 selected");
    expect(selectedLine(1)).toBe("1 selected");
    /* Counts read as the rest of the app writes them (a select-all can be thousands). */
    expect(selectedLine(4998)).toBe("4,998 selected");
    expect(bulkDeleteNotice(4998, 1200)).toBe("Deleted 4,998 items. 1,200 were already gone.");
    expect(selectedLine(0)).toBe("Nothing selected");
  });

  it("words each kind of name clash, the upload's three unchanged, and the merge", () => {
    const when = "2026-09-17T12:00:00Z";
    const file: Entry = {
      id: "e",
      kind: "file",
      name: "a.md",
      parent_id: null,
      created_at: when,
      updated_at: when,
      size: 2150,
      version_count: 1,
      latest: version(),
    };
    expect(conflictText("file", "a.md", "All files", file)).toBe(
      `“a.md” already exists in All files (2.1 KB, ${relativeTime(when)}).`,
    );
    expect(conflictText("file", "a.md", "All files › docs")).toBe("“a.md” already exists in All files › docs.");
    expect(conflictText("dir", "docs", "All files")).toBe("A file named “docs” already exists in All files.");
    expect(conflictText("folder", "notes", "All files")).toBe("A folder named “notes” already exists in All files.");
    expect(conflictText("merge", "docs", "All files › x")).toBe("The folder “docs” already exists in All files › x.");
    expect(MERGE_HINT).toBe("Merge moves what's inside into the folder there; a name taken inside is asked about too.");
  });

  it("says what a one-kind choice covers when the others are mixed, and nothing when it covers all", () => {
    expect(coverageHint("Replace", 1, 2)).toBe(
      "Replace applies only to the 1 file that matches a file; Keep both and Skip apply to all 2.",
    );
    expect(coverageHint("Replace", 0, 1)).toBe("Replace doesn't apply to it; Keep both and Skip do.");
    expect(coverageHint("Replace", 3, 3)).toBeNull();
    expect(coverageHint("Merge", 2, 5)).toBe(
      "Merge applies only to the 2 folders that match a folder; Keep both and Skip apply to all 5.",
    );
    expect(coverageHint("Merge", 1, 4)).toBe(
      "Merge applies only to the 1 folder that matches a folder; Keep both and Skip apply to all 4.",
    );
    expect(coverageHint("Merge", 0, 3)).toBe("Merge doesn't apply to them; Keep both and Skip do.");
  });

  it("asks about the rest of a kind at once, past the answer cap", () => {
    expect(restQuestion("file", 812)).toBe("The other 812 files that match a file:");
    expect(restQuestion("folder", 3)).toBe("The other 3 files that match a folder:");
    expect(restQuestion("dir", 2)).toBe("The other 2 folders that match a file:");
    expect(restQuestion("merge", 4)).toBe("The other 4 folders that match a folder:");
    expect(restQuestion("merge", 1)).toBe("The other folder that matches a folder:");
  });

  it("leads a move's clashes: how many of the items, then what a merge found or what appeared", () => {
    const item = (name: string) => ({ name }) as Entry;
    const three = [item("a"), item("b"), item("c")];
    expect(moveClashLead(2, three)).toBe(
      "2 of the 3 items have the same name as something there. Nothing has been moved yet.",
    );
    expect(moveClashLead(1, three)).toBe(
      "1 of the 3 items has the same name as something there. Nothing has been moved yet.",
    );
    expect(moveClashLead(3, three)).toBe("All 3 items have the same name as something there. Nothing has been moved yet.");
    expect(moveClashLead(1, [item("notes.md")])).toBe(
      "“notes.md” has the same name as something there. Nothing has been moved yet.",
    );
    expect(moveMoreLead(3, ["docs"])).toBe("Merging “docs” found 3 more names already there. Nothing has been moved yet.");
    expect(moveMoreLead(1, ["docs"])).toBe("Merging “docs” found 1 more name already there. Nothing has been moved yet.");
    expect(moveMoreLead(4, ["docs", "src"])).toBe(
      "Merging 2 folders found 4 more names already there. Nothing has been moved yet.",
    );
    expect(moveMoreLead(1, [])).toBe("1 more name is already there. Nothing has been moved yet.");
    expect(moveMoreLead(2, [])).toBe("2 more names are already there. Nothing has been moved yet.");
  });

  it("words what a move did, with no Replace anywhere", () => {
    const item = (name: string) => ({ name }) as Entry;
    const result = (extra: Partial<MoveResult>): MoveResult => ({
      moved: 0,
      merged: 0,
      unchanged: 0,
      gone: 0,
      kept_both: 0,
      skipped: 0,
      ...extra,
    });
    const to = "All files › docs";
    expect(moveNotice(result({ moved: 3 }), [item("a"), item("b"), item("c")], to)).toBe(
      "Moved 3 items to All files › docs.",
    );
    expect(moveNotice(result({ moved: 1 }), [item("notes.md")], to)).toBe("Moved “notes.md” to All files › docs.");
    expect(
      moveNotice(result({ moved: 2, merged: 1, kept_both: 1, skipped: 2, gone: 1 }), [1, 2, 3, 4].map(String).map(item), to),
    ).toBe("Moved 3 items to All files › docs. 1 merged, 1 kept both, 2 skipped. 1 was already gone.");
    expect(moveNotice(result({ moved: 1, gone: 2 }), [item("a"), item("b"), item("c")], to)).toBe(
      "Moved 1 item to All files › docs. 2 were already gone.",
    );
    expect(moveNotice(result({ skipped: 3 }), [item("a"), item("b"), item("c")], to)).toBe("Nothing was moved.");
    /* A merge whose every clash inside was skipped moved nothing: the server counts no merge. */
    expect(moveNotice(result({ skipped: 1 }), [item("docs")], to)).toBe("Nothing was moved.");
    expect(moveNotice(result({ gone: 1 }), [item("a")], to)).toBe("Nothing was moved. 1 was already gone.");
  });
});

describe("attaching", () => {
  it("a version's confirm names the chats that were sent it; bytes shared only with versions stay 'kept elsewhere'", () => {
    /* Another version or project may hold the bytes too: freeing is hedged. */
    expect(versionDeleteQuestion(version({ chats_keeping: 1 }))).toBe(
      "Delete version 2? This can't be undone. 1 chat keeps its copy; that space is freed when that chat is deleted, unless the same content is kept elsewhere too.",
    );
    expect(versionDeleteQuestion(version({ chats_keeping: 3 }))).toBe(
      "Delete version 2? This can't be undone. 3 chats keep their copy; that space is freed when those chats are deleted, unless the same content is kept elsewhere too.",
    );
    /* The current version holds the same bytes: deleting the chats frees nothing. */
    expect(versionDeleteQuestion(version({ chats_keeping: 1, same_as_current: true }))).toBe(
      "Delete version 2? The same content is kept elsewhere, so no space is freed. This can't be undone. 1 chat keeps its copy.",
    );
    expect(versionDeleteQuestion(version({ chats_keeping: 2, same_as_current: true }))).toBe(
      "Delete version 2? The same content is kept elsewhere, so no space is freed. This can't be undone. 2 chats keep their copy.",
    );
    expect(versionDeleteQuestion(version({ chats_keeping: 0 }))).toBe(
      "Delete version 2? The same content is kept elsewhere, so no space is freed. This can't be undone.",
    );
    expect(versionDeleteQuestion(version({ frees_bytes: 1258291, chats_keeping: 0 }))).toBe(
      "Delete version 2? This frees 1.2 MB. This can't be undone.",
    );
  });

  it("the picker's reasons: stored (with the UTF-8 remedy where it helps), and images and PDFs without vision", () => {
    expect(cantAttachReason(version(), false)).toBeNull();
    expect(cantAttachReason(version({ reader: "stored", reader_note: "archive" }), true)).toBe(
      "Stored only — no model can read it.",
    );
    expect(cantAttachReason(version({ reader: "stored", reader_note: "not_utf8" }), true)).toBe(
      "Stored only — no model can read it. Save it as UTF-8 to make it readable.",
    );
    expect(cantAttachReason(version({ reader: "stored", reader_note: "utf16_no_bom" }), true)).toBe(
      "Stored only — no model can read it. Save it as UTF-8 to make it readable.",
    );
    expect(cantAttachReason(version({ reader: "image" }), false)).toBe("This model can't see images.");
    expect(cantAttachReason(version({ reader: "pdf" }), false)).toBe(
      "This model can't see images, so it can't read PDF pages.",
    );
    expect(cantAttachReason(version({ reader: "image" }), true)).toBeNull();
    expect(cantAttachReason(version({ reader: "pdf" }), true)).toBeNull();
    /* A chip's words for the same rule. */
    expect(readerRefusal(version({ reader: "stored", reader_note: "binary" }), true)).toBe(
      "No model can read this kind of file.",
    );
    expect(readerRefusal(version({ reader: "image" }), false)).toBe("This model can't see images.");
    expect(readerRefusal(version(), false)).toBeNull();
  });

  it("an attach refused, as the chip says it: each structured refusal with its numbers", () => {
    const refused = (detail: Record<string, unknown>, status = 422) =>
      attachRefusal(new ApiError(status, { message: "The server's sentence.", ...detail }, {}));
    expect(
      refused({ error: "too_big_for_model", tokens: 41200, room: 28672, context_length: 32768, reserved: 4096 }),
    ).toBe("Too big for this model: about 41,200 tokens; it has room for 28,672 (a 32,768-token context less 4,096 for the reply).");
    expect(refused({ error: "too_many_pages", pages: 212, max_pages: 64 })).toBe("212 pages; at most 64 can be attached.");
    expect(refused({ error: "images_over_budget", image_bytes: 912 * 1024 ** 2, max_image_bytes: 276 * 1024 ** 2 })).toBe(
      "912 MB as pictures; at most 276 MB can be sent in one message.",
    );
    expect(refused({ error: "too_big_to_attach", size: 300 * 1024 ** 2, max_bytes: 256 * 1024 ** 2 })).toBe(
      "300 MB of text; at most 256 MB can be attached.",
    );
    expect(refused({ error: "too_many_staged", max: 256 })).toBe(
      "You have 256 attachments waiting in messages not sent yet.",
    );
    expect(refused({ error: "not_readable", reader_note: "archive" })).toBe("No model can read this kind of file.");
    expect(refused({ error: "no_vision", message: "This model can't see images, so it can't read PDF pages." })).toBe(
      "This model can't see images, so it can't read PDF pages.",
    );
    expect(refused({ error: "attach_failed" })).toBe("It couldn't be prepared for the model.");
    expect(refused({ error: "low_disk" }, 507)).toBe("The server is low on disk space. Tell the admin.");
    /* Numbers missing: the server's own sentence, never "NaN". */
    expect(refused({ error: "too_many_pages", pages: "lots" })).toBe("The server's sentence.");
    expect(refused({ error: "something_new" })).toBe("The server's sentence.");
  });

  it("the plain not-found answers get words of their own; no answer at all is a network error", () => {
    const gone = (detail: string) => attachRefusal(new ApiError(404, detail, { detail }));
    expect(gone("version not found")).toBe("It's no longer in the project.");
    expect(gone("file not found")).toBe("It's no longer in the project.");
    expect(gone("project not found")).toBe("The project no longer exists.");
    expect(gone("model not found")).toBe("This chat's model is no longer available.");
    expect(gone("conversation not found")).toBe("This chat no longer exists.");
    expect(gone("Not Found")).toBe("It's no longer in the project.");
    expect(attachRefusal(new TypeError("network error"))).toBe("It couldn't be attached: network error.");
    expect(attachRefusal(new ApiError(502, "Bad Gateway", null))).toBe("It couldn't be attached (HTTP 502).");
  });

  it("a chip that attached nothing says where the file went, and under what name when it differs", () => {
    expect(notAttached("This model can't see images.")).toBe("Not attached: this model can't see images.");
    expect(notAttached("No model can read this kind of file.", "Uploads")).toBe(
      "Saved to Uploads — not attached: no model can read this kind of file.",
    );
    expect(notAttached("It's no longer in the project.", "Uploads (2)", "notes (2).md")).toBe(
      "Saved to Uploads (2) as “notes (2).md” — not attached: it's no longer in the project.",
    );
  });
});

describe("a chat's attachment and its file now", () => {
  const project = { project_id: "p1", file_id: "f1", number: 3, latest: 3, newer: false };

  it("where the version a chat was sent stands: current, newer, the same content, deleted", () => {
    expect(sentVersionLine(project)).toBe("Sent as version 3, the current version.");
    expect(sentVersionLine({ ...project, latest: 5, newer: true })).toBe("A newer version exists (version 5).");
    expect(sentVersionLine({ ...project, latest: 1200, newer: true })).toBe("A newer version exists (version 1,200).");
    expect(sentVersionLine({ ...project, latest: 5 })).toBe("The current version (5) has the same content.");
    const deleted = "The file has since been deleted from the project; this chat keeps the copy it was sent.";
    expect(sentVersionLine({ ...project, file_id: null, latest: null })).toBe(deleted);
    /* Deleted wins whatever else the row says. */
    expect(sentVersionLine({ ...project, file_id: null, latest: null, newer: true })).toBe(deleted);
  });

  it("a path changed by a move or a rename; a label shortened at attach compares by its tail", () => {
    expect(pathChanged("notes/a.md", "notes/a.md")).toBe(false);
    expect(pathChanged("notes/a.md", "docs/a.md")).toBe(true);
    expect(pathChanged("notes/a.md", "notes/b.md")).toBe(true);
    expect(pathChanged("a.md", "Uploads/a.md")).toBe(true);
    expect(pathChanged("…/c/d.md", "a/b/c/d.md")).toBe(false);
    expect(pathChanged("…/c/d.md", "a/b/x/d.md")).toBe(true);
    expect(pathChanged("…/c/d.md", "a/bc/d.md")).toBe(true);
  });

  it("a name of 254 or 255 characters in a folder is labelled bare: only the name is compared", () => {
    const n254 = `${"n".repeat(251)}.md`;
    const n255 = `${"n".repeat(252)}.md`;
    expect(pathChanged(n254, `docs/${n254}`)).toBe(false);
    expect(pathChanged(n255, `docs/deeper/${n255}`)).toBe(false);
    expect(pathChanged(n254, n254)).toBe(false);
    expect(pathChanged(n254, "docs/other.md")).toBe(true);
    expect(pathChanged(n254, `docs/x${n254}`)).toBe(true);
    /* Shorter bare labels are whole paths still. */
    const n253 = `${"n".repeat(250)}.md`;
    expect(pathChanged(n253, `docs/${n253}`)).toBe(true);
    expect(pathChanged("a.md", "Uploads/a.md")).toBe(true);
  });
});

describe("changedFilesLine", () => {
  it("counts the marked files; none, or anything but a whole count, says nothing", () => {
    expect(changedFilesLine({ files_changed_unseen: 1 })).toBe("1 file changed");
    expect(changedFilesLine({ files_changed_unseen: 1200 })).toBe("1,200 files changed");
    for (const odd of [0, -2, 1.5, undefined]) expect(changedFilesLine({ files_changed_unseen: odd }), String(odd)).toBeNull();
    expect(changedFilesLine({ files_changed_unseen: "3" as unknown as number })).toBeNull();
    expect(changedFilesLine({})).toBeNull();
  });
});
