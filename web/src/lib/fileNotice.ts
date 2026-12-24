/* What taking a reply back did, or will do, to the files it changed, in
 * words: the notices after Stop, Undo and every early end (each name a link
 * to its file, save a file the revert deleted), Undo's question and Stop's;
 * and the notices a landed reply files with its turn, the change limit's
 * among them.
 * Names are base names in curly quotes, lengthened to the shortest trailing
 * path that tells two apart; at most three, then "and K more". Changed and
 * created files are counted apart, and it is always "the reply's", never
 * "its" (which would read as the message's). */

import type { DroppedAttachment, FileChangeOutcome, Notice, RevertReport } from "./api";

/* A notice in parts: a part with `file` is drawn as a link to that file. */
export interface NoticePart {
  text: string;
  file?: string;
}

/* What a notice slot holds: plain text, or parts when a name links. */
export type NoticeText = string | NoticePart[];

export function partsText(value: NoticeText): string {
  return typeof value === "string" ? value : value.map((part) => part.text).join("");
}

/* Plain text when no part links, so a notice without files stays a string. */
export function noticeOf(parts: NoticePart[]): NoticeText {
  return parts.some((part) => part.file !== undefined) ? parts : partsText(parts);
}

/* The pieces that have text, a space between each. */
export function joinNotice(...pieces: Array<NoticeText | null | undefined>): NoticePart[] {
  const out: NoticePart[] = [];
  for (const piece of pieces) {
    if (piece === null || piece === undefined || partsText(piece) === "") continue;
    if (out.length > 0) out.push({ text: " " });
    if (typeof piece === "string") out.push({ text: piece });
    else out.push(...piece);
  }
  return out;
}

export const FILES_PENDING =
  "The reply couldn't be taken back just now, so it and its file changes are still here. Press Undo to try again.";

export const EARLIER_REPLY_UNDONE = "Your earlier reply was taken back first.";
export const EARLIER_TEXT_BACK = "Your earlier unfinished message was put back in the composer.";
export const REGENERATED_FILES = "The earlier reply's file changes were taken back first.";
export const REGENERATED = "reply_regenerated";

type Outcome = FileChangeOutcome["outcome"];

interface Author {
  you: boolean;
  /* A chat's title; null when the chat was deleted; undefined when unknown. */
  title?: string | null;
}

interface FileOutcome {
  file_id: string;
  path: string;
  outcome: Outcome;
  why: string | null;
  by: Author | null;
  to_number: number | null;
}

const TITLE_MAX = 24;

/* A chat's title as a notice or History line names it: 24 characters, then "…". */
export function clipTitle(title: string): string {
  const chars = [...title];
  return chars.length > TITLE_MAX ? `${chars.slice(0, TITLE_MAX).join("").trimEnd()}…` : title;
}

/* `by` as the server sends it: {kind: "you"} or {kind: "chat",
 * conversation_id, title} (a bare "you"/"chat" read the same way). */
function authorOf(value: unknown): Author | null {
  if (value === "you") return { you: true };
  if (value === "chat") return { you: false };
  if (typeof value !== "object" || value === null) return null;
  const by = value as { kind?: unknown; title?: unknown; conversation_id?: unknown };
  if (by.kind === "you") return { you: true };
  if (by.kind !== "chat") return null;
  if (typeof by.title === "string" && by.title !== "") return { you: false, title: by.title };
  return { you: false, title: typeof by.conversation_id === "string" ? undefined : null };
}

function subject(author: Author | null): string {
  if (author === null) return "someone";
  if (author.you) return "you";
  if (author.title === null) return "a deleted chat";
  return author.title === undefined ? "another chat" : `“${clipTitle(author.title)}”`;
}

function possessive(author: Author | null): string {
  if (author === null) return "a later";
  if (author.you) return "your";
  return `${subject(author)}'s`;
}

function listed<T>(items: readonly T[] | undefined): T[] {
  return Array.isArray(items) ? [...items] : [];
}

function numberOr(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function reportOutcomes(report: RevertReport | null | undefined): FileOutcome[] {
  if (report === null || report === undefined || typeof report !== "object") return [];
  const base = (file: { file_id: string; path: string }, outcome: Outcome): FileOutcome => ({
    file_id: file.file_id,
    path: file.path,
    outcome,
    why: null,
    by: null,
    to_number: null,
  });
  return [
    ...listed(report.undone).map((file) => base(file, "undo")),
    ...listed(report.removed).map((file) => base(file, "remove")),
    ...listed(report.to_later).map((file) => ({
      ...base(file, "to_later"),
      by: authorOf(file.by),
      to_number: numberOr(file.to_number),
    })),
    ...listed(report.kept).map((file) => ({ ...base(file, "keep"), why: file.why ?? null, by: authorOf(file.by) })),
    ...listed(report.lost).map((file) => ({ ...base(file, "lost"), why: file.why ?? null })),
  ];
}

const OUTCOMES: ReadonlySet<string> = new Set(["undo", "to_later", "remove", "keep", "lost"]);

function changeOutcomes(files: readonly FileChangeOutcome[] | null | undefined): FileOutcome[] {
  return listed(files ?? undefined)
    .filter((file) => OUTCOMES.has(file.outcome))
    .map((file) => ({
      file_id: file.file_id,
      path: file.path,
      outcome: file.outcome,
      why: file.why ?? null,
      by: authorOf(file.by),
      to_number: numberOr(file.to_number),
    }));
}

export function hasFileReport(report: RevertReport | null | undefined): boolean {
  return reportOutcomes(report).length > 0;
}

/* Each path's shortest trailing part that no other path shown with it
 * shares: base names, lengthened a folder at a time where two collide. */
export function displayNames(paths: readonly string[]): Map<string, string> {
  const unique = [...new Set(paths)];
  const segments = new Map(unique.map((path) => [path, path.split("/").filter((part) => part !== "")]));
  const depth = new Map(unique.map((path) => [path, 1]));
  const label = (path: string) => {
    const parts = segments.get(path) ?? [];
    return parts.length === 0 ? path : parts.slice(-(depth.get(path) ?? 1)).join("/");
  };
  for (;;) {
    const byLabel = new Map<string, string[]>();
    for (const path of unique) byLabel.set(label(path), [...(byLabel.get(label(path)) ?? []), path]);
    let grew = false;
    for (const group of byLabel.values()) {
      if (group.length < 2) continue;
      for (const path of group) {
        if ((depth.get(path) ?? 1) < (segments.get(path)?.length ?? 0)) {
          depth.set(path, (depth.get(path) ?? 1) + 1);
          grew = true;
        }
      }
    }
    if (!grew) break;
  }
  return new Map(unique.map((path) => [path, label(path)]));
}

type Tense = "past" | "future";

/* “a”, “a” and “b”, “a”, “b” and “c”, or “a”, “b”, “c” and K more. */
function names(files: readonly FileOutcome[], labels: Map<string, string>, link: boolean): NoticePart[] {
  const shown = files.slice(0, 3);
  const more = files.length - shown.length;
  const parts: NoticePart[] = [];
  shown.forEach((file, index) => {
    if (index > 0) parts.push({ text: more === 0 && index === shown.length - 1 ? " and " : ", " });
    const text = labels.get(file.path) ?? file.path;
    parts.push({ text: "“" }, link ? { text, file: file.file_id } : { text }, { text: "”" });
  });
  if (more > 0) parts.push({ text: ` and ${more} more` });
  return parts;
}

function sentence(...pieces: Array<string | NoticePart[]>): NoticePart[] {
  return pieces.flatMap((piece) => (typeof piece === "string" ? [{ text: piece }] : piece));
}

function sentences(files: readonly FileOutcome[], tense: Tense, link: boolean): NoticePart[] {
  if (files.length === 0) return [];
  const labels = displayNames(files.map((file) => file.path));
  const of = (outcome: Outcome) => files.filter((file) => file.outcome === outcome);
  const past = tense === "past";
  const out: NoticePart[][] = [];

  const undone = of("undo");
  if (undone.length === 1) {
    out.push(
      sentence(
        "The reply's change to ",
        names(undone, labels, link),
        past ? " was undone; the file's History keeps what the reply wrote." : " will be undone.",
      ),
    );
  } else if (undone.length > 1) {
    out.push(
      sentence(
        "The reply's changes to ",
        names(undone, labels, link),
        past ? " were undone; each file's History keeps what the reply wrote." : " will be undone.",
      ),
    );
  }

  const removed = of("remove");
  if (removed.length > 0) {
    const one = removed.length === 1;
    /* Deleted: nothing to link to. */
    out.push(
      sentence(
        names(removed, labels, false),
        ", which the reply created, ",
        past ? (one ? "was deleted." : "were deleted.") : "will be deleted.",
      ),
    );
  }

  const later = of("to_later");
  for (const file of later.slice(0, 3)) {
    const version = file.to_number === null ? "" : ` (version ${file.to_number})`;
    out.push(
      sentence(
        names([file], labels, link),
        past ? " went back to " : " will go back to ",
        `${possessive(file.by)} change${version}.`,
      ),
    );
  }
  if (later.length > 3) {
    out.push(sentence(`${later.length - 3} more ${past ? "went" : "will go"} back to a later change.`));
  }

  const kept = of("keep");
  const moved = kept.filter((file) => file.why === "moved");
  const changed = kept.filter((file) => file.why !== "moved");
  const stays = (one: boolean) =>
    past ? (one ? " was left as it is: " : " were left as they are: ") : one ? " will stay as it is: " : " will stay as they are: ";
  if (changed.length === 1) {
    out.push(sentence(names(changed, labels, link), stays(true), `${subject(changed[0].by)} changed it since.`));
  } else if (changed.length > 1) {
    out.push(sentence(names(changed, labels, link), stays(false), "they were changed since."));
  }
  if (moved.length > 0) {
    const one = moved.length === 1;
    out.push(sentence(names(moved, labels, link), stays(one), `you renamed or moved ${one ? "it" : "them"} since.`));
  }

  const lost = of("lost");
  const baseGone = lost.filter((file) => file.why === "base_deleted" || file.why === null);
  const otherLost = lost.filter((file) => !(file.why === "base_deleted" || file.why === null));
  const cannot = past ? " couldn't be put back" : " can't be put back";
  if (baseGone.length > 0) {
    const one = baseGone.length === 1;
    out.push(
      sentence(
        names(baseGone, labels, link),
        cannot,
        one ? ": its earlier version was deleted." : ": their earlier versions were deleted.",
      ),
    );
  }
  if (otherLost.length > 0) out.push(sentence(names(otherLost, labels, link), `${cannot}.`));

  return joinNotice(...out);
}

/* The notice after a reply was taken back: what happened to each file it
 * changed, names linked. Empty when it changed none. */
export function fileNotice(report: RevertReport | null | undefined): NoticePart[] {
  return sentences(reportOutcomes(report), "past", true);
}

/* A send's first event said it took back the chat's earlier, unfinished
 * reply first. With a report naming no file (`files: []`), only the
 * earlier message's text came back. */
export function earlierReplyNotice(report: RevertReport | null | undefined | []): NoticePart[] {
  if (earlierTextOnly(report)) return joinNotice(EARLIER_TEXT_BACK);
  return joinNotice(EARLIER_REPLY_UNDONE, fileNotice(Array.isArray(report) ? null : report));
}

/* The earlier reply's notice came with a report and it names no file: what
 * came back is the text, now in the server's draft. */
export function earlierTextOnly(report: RevertReport | null | undefined | []): boolean {
  if (report === null || report === undefined) return false;
  return Array.isArray(report) || !hasFileReport(report);
}

/* What a Regenerate's take-back did to the files, said only when it did
 * something to one (the reply leaving is what was asked for). */
export function regeneratedNotice(report: RevertReport | null | undefined | []): NoticePart[] | null {
  if (report === null || report === undefined || Array.isArray(report) || !hasFileReport(report)) return null;
  return joinNotice(REGENERATED_FILES, fileNotice(report));
}

/* The `earlier_reply_undone` notice among an answer's `notices` (or a
 * Regenerate's `reply_regenerated`), or null. */
export function earlierIn(notices: unknown): Notice | null {
  if (!Array.isArray(notices)) return null;
  const found: unknown = notices.find((notice: unknown) => {
    const code = typeof notice === "object" && notice !== null ? (notice as { code?: unknown }).code : null;
    return code === "earlier_reply_undone" || code === REGENERATED;
  });
  return found === undefined ? null : (found as Notice);
}

const KEPT_TO_APPLY = "The changes it proposed are kept for you to apply";

/* How a reply that ended kept, without an answer, says why: by its
 * `turn_end` code (a `done` notice's code when it came without words, or
 * the stored row's after a reload, which has no number to give).
 * `automatic`: the app started it; `proposed`: its changes were proposals. */
export function keptEndText(code: string, options: { automatic?: boolean; proposed?: boolean } = {}): string {
  const automatic = options.automatic === true;
  const reply = automatic ? "This automatic reply" : "This reply";
  const kept = options.proposed === true ? KEPT_TO_APPLY : "The files it changed are kept";
  switch (code) {
    case "changes_limit":
      return automatic
        ? `${reply} stopped at its file change limit. ${kept}.`
        : `${reply} stopped at its file change limit. ${kept}; ask for the rest in your next message.`;
    case "proposal_repeated":
      return `${reply} stopped: it proposed the same change again. ${KEPT_TO_APPLY}.`;
    case "step_limit":
      return `${reply} stopped after the most steps allowed. ${KEPT_TO_APPLY}.`;
    case "messages_limit":
      return `${reply} stopped: it tried to send more messages than one reply may. The messages it sent were delivered.`;
    default:
      return `${reply} stopped without writing an answer.`;
  }
}

export const CHANGES_LIMIT_NOTICE = keptEndText("changes_limit");

/* A kept end's words once every change its reply proposed has been applied:
 * no longer kept for you to apply. Any other words stay as they are. */
export function appliedKeptText(text: string): string {
  return text.replace(KEPT_TO_APPLY, "The changes it proposed have been applied");
}

const KEPT_ENDS: ReadonlySet<string> = new Set(["changes_limit", "proposal_repeated", "step_limit", "messages_limit"]);

/* The wait line's codes and the earlier reply's notice have places of their
 * own; every other notice is filed with the turn it came with. */
const UNFILED = new Set(["queued", "model_pending", "earlier_reply_undone"]);

/* A notice's words: the server's detail, or for a kept end without one,
 * ours. */
export function noticeText(notice: { code?: unknown; detail?: unknown }): string {
  if (typeof notice.detail === "string" && notice.detail.trim() !== "") return notice.detail;
  return typeof notice.code === "string" && KEPT_ENDS.has(notice.code) ? keptEndText(notice.code) : "";
}

/* The words of the notices an answer files with its turn, less the codes
 * already `seen` (a `notice` event before the terminal carrying it too). */
export function turnNoticeTexts(notices: unknown, seen: readonly string[] = []): string[] {
  if (!Array.isArray(notices)) return [];
  const texts: string[] = [];
  for (const notice of notices as unknown[]) {
    if (typeof notice !== "object" || notice === null) continue;
    const code = (notice as { code?: unknown }).code;
    if (typeof code !== "string" || UNFILED.has(code) || seen.includes(code)) continue;
    const text = noticeText(notice);
    if (text !== "") texts.push(text);
  }
  return texts;
}

/* The unsent chips a revert deleted with a file the reply created, as a
 * rollback's dropped attachments (so droppedNotice names them). */
export function revertedChips(report: RevertReport | null | undefined): DroppedAttachment[] {
  if (report === null || report === undefined || typeof report !== "object") return [];
  return listed(report.dropped)
    .filter((chip) => typeof chip?.id === "string" && typeof chip.filename === "string")
    .map((chip) => ({ id: chip.id, filename: chip.filename, why: "file_deleted" as const }));
}

/* What Undo will do to the files, for its question (plain text: a native
 * dialog). Empty when the reply changed none. */
export function undoFileSentences(files: readonly FileChangeOutcome[] | null | undefined): string {
  return partsText(sentences(changeOutcomes(files), "future", false));
}

/* Stop's question, from what the live events showed: the files the reply
 * changed and those it created, counted apart. Best-effort by design (a
 * step committing as Stop lands may be missing); the notice after is
 * authoritative. */
export function stopQuestion(counts: { changed: number; created: number }, returns = true): string {
  const clauses: string[] = [];
  if (counts.changed > 0) {
    clauses.push(counts.changed === 1 ? "its change to 1 file undone" : `its changes to ${counts.changed} files undone`);
  }
  if (counts.created > 0) {
    clauses.push(
      counts.created === 1 ? "the 1 file it created deleted" : `the ${counts.created} files it created deleted`,
    );
  }
  const start = "Stop this reply? It will be discarded";
  /* Waiting notes alone, nothing typed or attached: nothing goes back. */
  if (!returns) {
    if (clauses.length === 0) return `${start}.`;
    if (clauses.length === 1) return `${start} and ${clauses[0]}.`;
    return `${start}, ${clauses.slice(0, -1).map((clause) => `${clause}, `).join("")}and ${clauses[clauses.length - 1]}.`;
  }
  if (clauses.length === 0) return `${start} and your message returned to the composer.`;
  return `${start}, your message returned to the composer, ${clauses.slice(0, -1).map((clause) => `${clause}, `).join("")}and ${clauses[clauses.length - 1]}.`;
}
