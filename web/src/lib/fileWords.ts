/* The project file store's wording, shared by FileBrowser, FileViewer,
 * MovePicker, the upload queue and the composer (pure: no DOM, no fetch): a
 * folder's name as the breadcrumb says it, a project card's changed-files
 * line, the delete confirms, a name clash
 * and the "do the same" hint, what a move did, a version's one-line summary
 * and who wrote it, a file's type label, the sentence for each reader note,
 * and why a file can't be attached. */

import {
  ApiError,
  type AttachmentProject,
  type Entry,
  type EntriesDeleteSummary,
  type EntryDeleteSummary,
  type FileVersion,
  type MoveConflictKind,
  type MoveResult,
  type OlderVersionsSummary,
  type WriteAction,
} from "./api";
import { formatSize } from "./attachments";
import { clipTitle } from "./fileNotice";
import { relativeTime } from "./time";

/* filestore.TEXT_PREVIEW_MAX_BYTES on the server: how much of a text
 * version its preview carries. */
export const TEXT_PREVIEW_BYTES = 1024 ** 2;

/* "4,998", as the rest of the app writes counts. */
export const num = (n: number) => n.toLocaleString("en-US");

export const count = (n: number, one: string, many: string) => `${num(n)} ${n === 1 ? one : many}`;

/* A project card's line for the files marked in its Files tab ("2 files
 * changed"); null for none, or from an older server. */
export function changedFilesLine(project: { files_changed_unseen?: number }): string | null {
  const n = project.files_changed_unseen;
  return typeof n === "number" && Number.isInteger(n) && n > 0 ? `${count(n, "file", "files")} changed` : null;
}

/* The top of a project's files, as the breadcrumb names it. */
export const ALL_FILES = "All files";

/* A folder named the way the breadcrumb names it: "All files › docs › sub". */
export function folderLabel(names: readonly string[]): string {
  return [ALL_FILES, ...names].join(" › ");
}

/* A rename or new folder refused with 409. */
export const NAME_TAKEN = "Something with that name is already here.";

/* The delete confirm, from the entry's delete summary: what goes, and the
 * space that comes back (bytes nothing else keeps). */
export function deleteQuestion(entry: Entry, summary: EntryDeleteSummary): string {
  const frees = summary.bytes_freed > 0 ? `frees ${formatSize(summary.bytes_freed)}` : "";
  let question: string;
  if (entry.kind === "folder") {
    const inside =
      summary.files > 0
        ? ` with ${count(summary.files, "file", "files")} and ${count(summary.versions, "version", "versions")}`
        : "";
    question = `Delete ${entry.name}/${inside}${frees === "" ? "" : ` (${frees})`}?`;
  } else {
    const parts = [summary.versions > 1 ? `${summary.versions} versions` : "", frees].filter(
      (part) => part !== "",
    );
    question = `Delete “${entry.name}”${parts.length > 0 ? ` (${parts.join(", ")})` : ""}?`;
  }
  return `${question} This can't be undone.${chatsKeeping(summary.chats_keeping)}`;
}

function chatsKeeping(chats: number): string {
  if (chats === 0) return "";
  return chats === 1
    ? " 1 chat keeps its copy; that space is freed when that chat is deleted."
    : ` ${num(chats)} chats keep their copy; that space is freed when those chats are deleted.`;
}

/* "a, b and c". */
function listed(parts: string[]): string {
  return parts.length < 2 ? (parts[0] ?? "") : `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`;
}

/* Deleting several selected items at once, from their union's summary. */
export function bulkDeleteQuestion(items: number, summary: EntriesDeleteSummary): string {
  const inside = listed(
    [
      summary.files > 0 ? count(summary.files, "file", "files") : "",
      summary.folders > 0 ? count(summary.folders, "folder", "folders") : "",
      summary.versions > 0 ? count(summary.versions, "version", "versions") : "",
    ].filter((part) => part !== ""),
  );
  const frees = summary.bytes_freed > 0 ? ` (frees ${formatSize(summary.bytes_freed)})` : "";
  const what = inside === "" ? "" : ` — ${inside} in all`;
  return `Delete the ${num(items)} selected items${what}${frees}? This can't be undone.${chatsKeeping(summary.chats_keeping)}`;
}

/* The notice after deleting several: `gone` were deleted elsewhere first. */
export function bulkDeleteNotice(deleted: number, gone: number): string {
  const already = gone === 0 ? "" : ` ${num(gone)} ${gone === 1 ? "was" : "were"} already gone.`;
  if (deleted === 0) return `Nothing was deleted.${already}`;
  return `Deleted ${count(deleted, "item", "items")}.${already}`;
}

/* History's "Delete all older versions": everything below the current one. */
export function olderVersionsQuestion(name: string, summary: OlderVersionsSummary): string {
  const one = summary.versions === 1;
  const what = one
    ? `Delete the older version of “${name}”?`
    : `Delete all ${num(summary.versions)} older versions of “${name}”?`;
  /* Empty versions free nothing because they hold nothing. */
  const frees =
    summary.bytes_freed > 0
      ? ` This frees ${formatSize(summary.bytes_freed)}.`
      : summary.bytes === 0
        ? ""
        : " The same content is kept elsewhere, so no space is freed.";
  let question = `${what}${frees} The current version stays. This can't be undone.`;
  if (summary.chats_keeping > 0) {
    const of = one ? "it" : "some of them";
    question +=
      summary.chats_keeping === 1
        ? ` 1 chat keeps a copy of ${of}; that space is freed when that chat is deleted.`
        : ` ${num(summary.chats_keeping)} chats keep a copy of ${of}; that space is freed when those chats are deleted.`;
  }
  return question;
}

export function olderVersionsDone(removed: number): string {
  return removed === 1 ? "Deleted 1 older version." : `Deleted ${num(removed)} older versions.`;
}

/* The selection bar's count. */
export function selectedLine(n: number): string {
  return n === 0 ? "Nothing selected" : `${num(n)} selected`;
}

/* ---- name clashes (the upload strip and the move picker) ------------------------ */

/* `where` names the folder the way the breadcrumb does; `existing` is what
 * holds the name. */
export function conflictText(
  kind: MoveConflictKind,
  name: string,
  where: string,
  existing?: Entry | null,
): string {
  if (kind === "dir") return `A file named “${name}” already exists in ${where}.`;
  if (kind === "folder") return `A folder named “${name}” already exists in ${where}.`;
  if (kind === "merge") return `The folder “${name}” already exists in ${where}.`;
  const about =
    existing?.kind === "file" ? ` (${formatSize(existing.size)}, ${relativeTime(existing.updated_at)})` : "";
  return `“${name}” already exists in ${where}${about}.`;
}

export const MERGE_HINT = "Merge moves what's inside into the folder there; a name taken inside is asked about too.";

/* Under "Do the same for the other N" when the choice only one kind has
 * (Replace, Merge) fits just `matching` of the `others`; null when it fits
 * them all. */
export function coverageHint(choice: "Replace" | "Merge", matching: number, others: number): string | null {
  if (matching >= others) return null;
  if (matching === 0) return `${choice} doesn't apply to ${others === 1 ? "it" : "them"}; Keep both and Skip do.`;
  const [noun, target] =
    choice === "Replace" ? [count(matching, "file", "files"), "a file"] : [count(matching, "folder", "folders"), "a folder"];
  return (
    `${choice} applies only to the ${noun} that ${matching === 1 ? "matches" : "match"} ${target}; ` +
    `Keep both and Skip apply to all ${num(others)}.`
  );
}

const CLASH_NOUNS: Record<MoveConflictKind, [string, string, string]> = {
  file: ["file", "files", "a file"],
  folder: ["file", "files", "a folder"],
  dir: ["folder", "folders", "a file"],
  merge: ["folder", "folders", "a folder"],
};

/* Past the answer cap: one question for all the rest of a kind. */
export function restQuestion(kind: MoveConflictKind, n: number): string {
  const [one, many, target] = CLASH_NOUNS[kind];
  return n === 1 ? `The other ${one} that matches ${target}:` : `The other ${num(n)} ${many} that match ${target}:`;
}

const NOT_YET = " Nothing has been moved yet.";

/* A move's first 409: how many of the items clash. */
export function moveClashLead(clashes: number, items: Entry[]): string {
  if (items.length === 1) return `“${items[0].name}” has the same name as something there.${NOT_YET}`;
  if (clashes >= items.length) return `All ${num(items.length)} items have the same name as something there.${NOT_YET}`;
  return `${num(clashes)} of the ${num(items.length)} items ${clashes === 1 ? "has" : "have"} the same name as something there.${NOT_YET}`;
}

/* A later 409: names found inside merged folders (`merging`, the folders
 * they were found in), or taken meanwhile. */
export function moveMoreLead(found: number, merging: string[]): string {
  const names = count(found, "more name", "more names");
  if (merging.length === 1) return `Merging “${merging[0]}” found ${names} already there.${NOT_YET}`;
  if (merging.length > 1) return `Merging ${num(merging.length)} folders found ${names} already there.${NOT_YET}`;
  return `${found === 1 ? "1 more name is" : `${num(found)} more names are`} already there.${NOT_YET}`;
}

/* The notice after a move; `items` what was asked to move, `to` the
 * destination as the breadcrumb names it. */
export function moveNotice(result: MoveResult, items: Entry[], to: string): string {
  const went = result.moved + result.merged;
  const gone = result.gone === 0 ? "" : ` ${num(result.gone)} ${result.gone === 1 ? "was" : "were"} already gone.`;
  if (went === 0) return `Nothing was moved.${gone}`;
  const what = items.length === 1 ? `“${items[0].name}”` : count(went, "item", "items");
  const details = [
    result.merged > 0 ? `${num(result.merged)} merged` : "",
    result.kept_both > 0 ? `${num(result.kept_both)} kept both` : "",
    result.skipped > 0 ? `${num(result.skipped)} skipped` : "",
  ].filter((part) => part !== "");
  return `Moved ${what} to ${to}.${details.length > 0 ? ` ${details.join(", ")}.` : ""}${gone}`;
}

/* One old version's delete confirm, from what deleting it frees and the
 * chats that were sent it. Only a copy in the current version is known
 * here; one in another version or project may keep the bytes as well, so
 * deleting the chats is not promised to free them. */
export function versionDeleteQuestion(version: FileVersion): string {
  const what = `Delete version ${version.number}?`;
  const shared = "The same content is kept elsewhere, so no space is freed.";
  if (version.frees_bytes > 0) {
    return `${what} This frees ${formatSize(version.frees_bytes)}. This can't be undone.`;
  }
  if (version.size === 0) return `${what} This can't be undone.`;
  const chats = version.chats_keeping ?? 0;
  if (chats === 0) return `${what} ${shared} This can't be undone.`;
  const keep = chats === 1 ? "1 chat keeps its copy" : `${num(chats)} chats keep their copy`;
  if (version.same_as_current) return `${what} ${shared} This can't be undone. ${keep}.`;
  const those = chats === 1 ? "that chat is" : "those chats are";
  return `${what} This can't be undone. ${keep}; that space is freed when ${those} deleted, unless the same content is kept elsewhere too.`;
}

/* A line in parts: a part with `chat` is drawn as a link to that chat,
 * its full title shown on hover. */
export interface LinePart {
  text: string;
  chat?: { id: string; title: string };
}

export function lineText(parts: readonly LinePart[]): string {
  return parts.map((part) => part.text).join("");
}

/* Adjacent plain parts as one. */
function joined(parts: LinePart[]): LinePart[] {
  const out: LinePart[] = [];
  for (const part of parts) {
    const last = out[out.length - 1];
    if (part.chat === undefined && last !== undefined && last.chat === undefined) last.text += part.text;
    else out.push({ ...part });
  }
  return out;
}

/* The version a reply's tools wrote, as History says it (the chip's verb). */
const WRITTEN: Record<WriteAction, string> = {
  created: "created",
  written: "rewritten",
  edited: "edited",
  appended: "extended",
};

function isWritten(version: FileVersion): boolean {
  return Object.hasOwn(WRITTEN, version.action);
}

/* The chat that wrote a version: its title, clipped and linked, or "a
 * deleted chat" once it is gone. */
function writerParts(writer: NonNullable<FileVersion["writer"]>): LinePart[] {
  if (typeof writer.title === "string" && writer.title !== "" && typeof writer.conversation_id === "string") {
    return [{ text: `“${clipTitle(writer.title)}”`, chat: { id: writer.conversation_id, title: writer.title } }];
  }
  return [{ text: "a deleted chat" }];
}

/* Who made a reply's write: "by “Planner”", or for one the owner applied
 * from its proposal "applied by you, proposed by “Planner”". */
function byParts(version: FileVersion, writer: NonNullable<FileVersion["writer"]>): LinePart[] {
  return [{ text: version.applied === true ? "applied by you, proposed by " : "by " }, ...writerParts(writer)];
}

/* How a version was made, as an event: "uploaded with Replace", "edited by
 * “Planner”", "edited, applied by you, proposed by “Planner”", "put back to
 * v3 (reply undone)" (`short`: without the parenthesis). */
function madeParts(version: FileVersion, short = false): LinePart[] {
  const from = version.restored_from;
  switch (version.action) {
    case "uploaded":
      return [{ text: "uploaded" }];
    case "replaced":
      return [{ text: "uploaded with Replace" }];
    case "hand_edited":
      return [{ text: "edited by you" }];
    case "restored":
      return [{ text: from !== null ? `restored from v${from}` : "restored" }];
    case "reverted":
      return [{ text: `${from !== null ? `put back to v${from}` : "put back"}${short ? "" : " (reply undone)"}` }];
  }
  if (!isWritten(version)) return [{ text: version.action }];
  const verb = WRITTEN[version.action as WriteAction];
  const writer = version.writer ?? null;
  if (writer === null) return [{ text: verb }];
  return [{ text: version.applied === true ? `${verb}, ` : `${verb} ` }, ...byParts(version, writer)];
}

/* "v4 · edited by “Planner” · 2.1 KB · 3 days ago": how the version was
 * made, worded as an event, so the current one never reads as superseded;
 * a reply's write that was taken back adds "undone". */
export function versionParts(version: FileVersion, now?: Date): LinePart[] {
  return joined([
    { text: `v${version.number} · ` },
    ...madeParts(version),
    { text: version.undone === true && isWritten(version) ? " · undone" : "" },
    { text: ` · ${formatSize(version.size)} · ${relativeTime(version.created_at, now)}` },
  ]);
}

export function versionLine(version: FileVersion, now?: Date): string {
  return lineText(versionParts(version, now));
}

/* The facts line's "· by “Planner”" (or "· applied by you, proposed by
 * “Planner”"), for a version a reply wrote; null for the owner's own. */
export function writtenByParts(version: FileVersion): LinePart[] | null {
  const writer = version.writer ?? null;
  if (writer === null || !isWritten(version)) return null;
  return joined([{ text: " · " }, ...byParts(version, writer)]);
}

/* The viewer's banner when a newer version arrived under the one on screen. */
export function newerVersionParts(latest: FileVersion): LinePart[] {
  return joined([
    { text: `A newer version exists (version ${num(latest.number)}, ` },
    ...madeParts(latest, true),
    { text: ")." },
  ]);
}

/* The editor's banner when Save found a newer version than the one edited. */
export function changedSinceParts(latest: FileVersion): LinePart[] {
  return joined([
    { text: `This file changed since you started editing (version ${num(latest.number)}, ` },
    ...madeParts(latest, true),
    { text: ")." },
  ]);
}

/* The type a row or a card shows: the reader's format, else the name's
 * extension, else "File". */
export function kindLabel(name: string, format: string | null): string {
  if (format !== null) return format;
  const dot = name.lastIndexOf(".");
  return dot > 0 && dot < name.length - 1 ? name.slice(dot + 1).toUpperCase() : "File";
}

const NOTES: Record<string, string> = {
  not_utf8: "Text that isn't UTF-8. Save it as UTF-8 to make it readable.",
  utf16_no_bom:
    "UTF-16 text without a byte-order mark. Save it as UTF-8 to make it readable.",
  archive: "Archive. Stored as it is, never unpacked.",
  office: "Office document. Stored as it is; there's no preview for it yet.",
  image_too_large: "Image too large to preview. Download to view it.",
  heif: "HEIF image, which browsers can't show. Download to view it.",
  pdf_encrypted: "Password-protected PDF. Download to open it.",
  pdf_unreadable: "This PDF couldn't be read. Download to open it.",
  binary: "No preview for this kind of file. Download to open it.",
};

/* Why a version is stored only, in words. */
export function readerNoteText(note: string | null): string {
  return (note !== null ? NOTES[note] : undefined) ?? "No preview for this file. Download to open it.";
}

/* ---- attaching a file to a message ------------------------------------------ */

const CANT_SEE = "This model can't see images.";
const CANT_SEE_PDF = "This model can't see images, so it can't read PDF pages.";

/* Why the picker can't attach a file's latest version with this model;
 * null when it can (fit and the page limit are the server's to judge). */
export function cantAttachReason(latest: FileVersion, vision: boolean): string | null {
  if (latest.reader === "stored") {
    const fixable = latest.reader_note === "not_utf8" || latest.reader_note === "utf16_no_bom";
    return `Stored only — no model can read it.${fixable ? " Save it as UTF-8 to make it readable." : ""}`;
  }
  if (!vision && latest.reader === "image") return CANT_SEE;
  if (!vision && latest.reader === "pdf") return CANT_SEE_PDF;
  return null;
}

/* The same rule as a chip says it, before any request. */
export function readerRefusal(latest: FileVersion, vision: boolean): string | null {
  if (latest.reader === "stored") return "No model can read this kind of file.";
  return cantAttachReason(latest, vision);
}

/* Not-found answers are plain strings on the wire (not yours and gone read
 * the same); worded here. */
const GONE: Record<string, string> = {
  "version not found": "It's no longer in the project.",
  "file not found": "It's no longer in the project.",
  "project not found": "The project no longer exists.",
  "model not found": "This chat's model is no longer available.",
  "conversation not found": "This chat no longer exists.",
};

/* An attach refused, as the file's chip says it (the chip shows the name). */
export function attachRefusal(cause: unknown): string {
  if (!(cause instanceof ApiError)) return "It couldn't be attached: network error.";
  if (typeof cause.detail === "string" && cause.status === 404) {
    return GONE[cause.detail] ?? "It's no longer in the project.";
  }
  const detail = (typeof cause.detail === "object" && cause.detail !== null ? cause.detail : {}) as Record<
    string,
    unknown
  >;
  const n = (key: string): number | null => {
    const value = detail[key];
    return typeof value === "number" && Number.isFinite(value) ? value : null;
  };
  const message = typeof detail.message === "string" && detail.message !== "" ? detail.message : null;
  switch (detail.error) {
    case "too_big_for_model": {
      const [tokens, room, context, reserved] = ["tokens", "room", "context_length", "reserved"].map(n);
      if (tokens !== null && room !== null && context !== null && reserved !== null) {
        return (
          `Too big for this model: about ${num(tokens)} tokens; it has room for ${num(room)} ` +
          `(a ${num(context)}-token context less ${num(reserved)} for the reply).`
        );
      }
      break;
    }
    case "too_many_pages": {
      const [pages, max] = [n("pages"), n("max_pages")];
      if (pages !== null && max !== null) return `${num(pages)} pages; at most ${num(max)} can be attached.`;
      break;
    }
    case "images_over_budget": {
      const [bytes, max] = [n("image_bytes"), n("max_image_bytes")];
      if (bytes !== null && max !== null) {
        return `${formatSize(bytes)} as pictures; at most ${formatSize(max)} can be sent in one message.`;
      }
      break;
    }
    case "too_big_to_attach": {
      const [size, max] = [n("size"), n("max_bytes")];
      if (size !== null && max !== null) return `${formatSize(size)} of text; at most ${formatSize(max)} can be attached.`;
      break;
    }
    case "too_many_staged": {
      const max = n("max");
      if (max !== null) return `You have ${num(max)} attachments waiting in messages not sent yet.`;
      break;
    }
    case "not_readable":
      return "No model can read this kind of file.";
    case "no_vision":
      return message ?? CANT_SEE;
    case "attach_failed":
      return "It couldn't be prepared for the model.";
    case "low_disk":
      return "The server is low on disk space. Tell the admin.";
  }
  return message ?? `It couldn't be attached (HTTP ${cause.status}).`;
}

export function lowerFirst(text: string): string {
  return `${text.charAt(0).toLowerCase()}${text.slice(1)}`;
}

/* A chip that attached nothing. After a drop the file was saved into
 * `folder` anyway, as `storedAs` when that differs from the name dropped. */
export function notAttached(reason: string, folder: string | null = null, storedAs: string | null = null): string {
  const lead =
    folder === null
      ? "Not attached"
      : `Saved to ${folder}${storedAs === null ? "" : ` as “${storedAs}”`} — not attached`;
  return `${lead}: ${lowerFirst(reason)}`;
}

/* ---- a chat's attachment and its file now ----------------------------------- */

/* Where the version a chat was sent stands in its project, as the viewers
 * say it: current, out of date, a later version with the same bytes (a
 * Restore), or the file deleted (the chat keeps its copy). */
export function sentVersionLine(project: AttachmentProject): string {
  if (project.file_id === null || project.latest === null) {
    return "The file has since been deleted from the project; this chat keeps the copy it was sent.";
  }
  if (project.newer) return `A newer version exists (version ${num(project.latest)}).`;
  if (project.latest > project.number) return `The current version (${num(project.latest)}) has the same content.`;
  return `Sent as version ${num(project.number)}, the current version.`;
}

/* Whether a file now at `current` has moved or been renamed since it was
 * attached under `label` (a label shortened at attach keeps only its last
 * segments, after "…/"; a name of 254 or 255 characters in a folder is
 * kept bare, so only the name is compared). */
export function pathChanged(label: string, current: string): boolean {
  if (label.startsWith("…/")) return !current.endsWith(label.slice(1));
  if (!label.includes("/") && label.length >= 254) return current !== label && !current.endsWith(`/${label}`);
  return current !== label;
}
