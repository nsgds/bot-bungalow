/* Messages between the chats of a project as the client words them: a
 * message's kind and sender, where one a reply sent stands now (its fold
 * chip, the project's Recent notes), a question waiting to be answered and
 * what became of one a reply answered, the app's notices, and a
 * send_message call's arguments. Titles only; a chat's number goes beside
 * its title where two chats share it, and a question's number only where
 * two questions from one chat wait. */

import type { AnsweringRequest, MailParty, MailPiece, ToolCall } from "./api";
import { sharedTitles, titleShared, type MentionChat } from "./mentions";
import { looseStringField } from "./writeCalls";

/* A note sent asking for an answer before answers existed: it went as a
 * note, and nothing can answer it. */
export const ASKED_NOTE = "asked for an answer before answers existed, so it can't be answered; ask again for one";

export function wasAsked(piece: Pick<MailPiece, "asked">): boolean {
  return Boolean(piece.asked);
}

/* The wire cut `text`: `text_chars` (code points) is longer than what came. */
export function mailClipped(piece: Pick<MailPiece, "text" | "text_chars">): boolean {
  return typeof piece.text_chars === "number" && piece.text_chars > [...piece.text].length;
}

/* A chat as a message names it: its title then (the snapshot), its number
 * where the project has two chats of that title, and whether it was deleted. */
export interface PartyName {
  title: string;
  number: number | null;
  clash: boolean;
  id: string | null;
  deleted: boolean;
}

export function partyName(party: MailParty | null, chats: readonly MentionChat[] | null): PartyName {
  const title = party?.title?.trim() || (party?.number != null ? `#${party.number}` : "another chat");
  const shared = chats === null ? new Set<string>() : sharedTitles(chats);
  return {
    title,
    number: party?.number ?? null,
    clash: party?.number != null && titleShared(shared, title),
    id: party?.id ?? null,
    deleted: party !== null && party.id === null,
  };
}

export function nameText(name: PartyName): string {
  return name.clash && name.number !== null ? `${name.title} #${name.number}` : name.title;
}

/* "Planner's", for a name that owns something. */
export function possessive(name: string): string {
  return `${name}'s`;
}

/* A carried message's label, before its sender's name ("Note from"). */
export function kindLabel(kind: string): string {
  switch (kind) {
    case "note":
      return "Note from";
    case "request":
      return "Question from";
    case "answer":
      return "Answer from";
    default:
      return "Message from";
  }
}

/* A question's label before its asker's name, with its number where two
 * questions from that chat wait ("Question 7 from"). */
export function questionLabel(piece: Pick<MailPiece, "number">, numbered: boolean): string {
  return numbered ? `Question ${piece.number} from` : "Question from";
}

/* Who asked, as one key per chat (a deleted chat by its number). */
function askerKey(piece: Pick<MailPiece, "from">): string {
  const from = piece.from;
  if (from === null) return "";
  return from.id ?? `#${from.number ?? ""}:${from.title ?? ""}`;
}

/* The questions of `pieces` that need their number: two or more from one
 * chat still waiting. */
export function numberedQuestions(pieces: readonly Pick<MailPiece, "id" | "from" | "state">[]): Set<string> {
  const byAsker = new Map<string, string[]>();
  for (const piece of pieces) {
    if (piece.state !== "queued") continue;
    const key = askerKey(piece);
    byAsker.set(key, [...(byAsker.get(key) ?? []), piece.id]);
  }
  return new Set([...byAsker.values()].filter((ids) => ids.length > 1).flat());
}

/* A question the user can still answer or dismiss. */
export function answerable(piece: Pick<MailPiece, "kind" | "state" | "asked">): boolean {
  return piece.kind === "request" && piece.state === "queued" && !wasAsked(piece);
}

/* The questions this chat answers whose answers have arrived, or that have
 * nothing left to wait for: each gets a line above the composer. */
export function answersArrived(answering: readonly AnsweringRequest[]): AnsweringRequest[] {
  return answering.filter((entry) => (entry.closing ?? []).length > 0 || (entry.open ?? []).length === 0);
}

/* Why an automatic reply failed, by its code, in the third person. */
const FAILURES: Record<string, string> = {
  model_unavailable: "its model was unavailable",
  upstream_timeout: "its model didn't respond in time",
  upstream_unreachable: "its model couldn't be reached",
  upstream_rejected: "its model refused the request",
  upstream_failed: "its model stopped with an error partway through its reply",
  step_limit: "it reached its step limit",
  loop_guard: "it repeated the same call",
  out_of_room: "it ran out of room",
  tool_call_cut_off: "its reply was cut off",
  images_over_budget: "its pictures were over what one send may carry",
  attachment_unavailable: "an attachment it needed was gone",
  internal: "something went wrong",
  stopped: "it was stopped",
  /* A step-limit end put down to its refused writes: the server's words
   * (mail.FAILURE_SENTENCES). */
  relayed_read_only: "it kept trying to change files, which an automatic reply can only propose",
};

export function failureReason(code: string | null | undefined): string | null {
  return code == null ? null : (FAILURES[code] ?? null);
}

/* A waiting question's tag: why it waits as it does, or what became of it
 * (it then offers nothing); null for a plain waiting one. */
export function questionTag(
  piece: Pick<MailPiece, "state" | "hold" | "from" | "reason">,
  chats: readonly MentionChat[] | null,
): string | null {
  const asker = nameText(partyName(piece.from, chats));
  const askerGone = piece.from !== null && piece.from.id === null;
  switch (piece.state) {
    case "queued": {
      if (askerGone) return `${asker} was deleted`;
      if (piece.hold === "returned") return "Waiting again: the reply answering it was stopped or undone";
      /* Stop gave up on it: the asker was told, and it waits for a hand answer. */
      if (piece.hold === "failed:stopped") return `Its automatic answer was stopped, and ${asker} was told`;
      if (piece.hold?.startsWith("failed:")) {
        const why = failureReason(piece.hold.slice("failed:".length));
        return why === null ? "Couldn't be answered automatically" : `Couldn't be answered automatically: ${why}`;
      }
      return null;
    }
    case "dismissed":
      return `Dismissed: ${asker} is told no answer will come`;
    case "withdrawn":
      return askerGone || piece.reason === "sender_deleted"
        ? `${asker} was deleted, so it needs no answer`
        : `${asker} took it back`;
    case "answered":
      return "Answered";
    case "delivered":
    case "read":
      return "Being answered";
    default:
      return null;
  }
}

/* The app's notice: the label before its body, and the sentence it says.
 * `about` names the other chat (its id while it exists, so it links; null
 * once it is deleted); a server may put that chat in `from` instead. A
 * reason this client doesn't know leaves the notice's own text to speak. */
export function noticeAbout(piece: Pick<MailPiece, "about" | "from">): MailParty | null {
  return piece.about ?? piece.from ?? null;
}

/* A message's label around the chat it names: `before`, the chat
 * (`party`, null for none), `after`. */
export interface LabelParts {
  before: string;
  party: MailParty | null;
  after: string;
}

export function labelParts(
  piece: Pick<MailPiece, "kind" | "number" | "from" | "about" | "reason">,
  numbered = false,
): LabelParts {
  if (piece.kind === "notice") {
    const about = noticeAbout(piece);
    if (about === null) return { before: "From the app", party: null, after: "" };
    return piece.reason === "reminder"
      ? { before: "Reminder: the question from ", party: about, after: " still waits for this chat's answer" }
      : { before: "About this chat's question to ", party: about, after: "" };
  }
  const before = piece.kind === "request" ? questionLabel(piece, numbered) : kindLabel(piece.kind);
  return { before: `${before} `, party: piece.from, after: "" };
}

export function noticeLabel(
  piece: Pick<MailPiece, "about" | "from" | "reason">,
  chats: readonly MentionChat[] | null,
): string {
  const parts = labelParts({ ...piece, kind: "notice", number: 0 });
  return parts.party === null ? parts.before : `${parts.before}${nameText(partyName(parts.party, chats))}${parts.after}`;
}

export function noticeSentence(
  piece: Pick<MailPiece, "about" | "from" | "reason"> & Partial<Pick<MailPiece, "text_chars">>,
  chats: readonly MentionChat[] | null,
): string | null {
  const about = noticeAbout(piece);
  const name = about === null ? "The other chat" : nameText(partyName(about, chats));
  switch (piece.reason) {
    case "dismissed":
      return "It was dismissed there, so no answer will come.";
    case "recipient_deleted":
      return `${name} was deleted before answering.`;
    case "taken_back":
      return `${possessive(name)} answer was taken back; what this chat did with it stands.`;
    case "reminder":
      /* A pointer reminder has no text: its label says it all. */
      return (piece.text_chars ?? 0) > 0 ? "Its text, from before this chat was summarized:" : null;
    default: {
      const code = piece.reason?.startsWith("failed:") ? piece.reason.slice("failed:".length) : piece.reason;
      const why = failureReason(code);
      return why === null ? null : `${name} couldn't answer: ${why}.`;
    }
  }
}

/* Where a message a reply sent stands, as its sender sees it; null for a
 * state this client doesn't know. A question reads by where its answer is:
 * one waiting is answered automatically, unless something held it back
 * for the user (`hold`). */
export function sentState(
  piece: Pick<MailPiece, "state" | "to" | "reason"> & Partial<Pick<MailPiece, "hold">> & { kind?: string },
): string | null {
  if (piece.kind === "request") {
    switch (piece.state) {
      case "pending":
        return "sent when this reply finishes";
      case "queued":
        return piece.hold != null ? "waiting for you to answer there" : "waiting to be answered";
      case "delivered":
      case "read":
        return "being answered";
      case "answered":
        return "answered";
      case "dismissed":
        return "not answered (you dismissed it there)";
      case "withdrawn":
        return piece.reason === "recipient_deleted" || piece.to.id === null
          ? "not answered (chat deleted)"
          : "withdrawn";
      default:
        return null;
    }
  }
  switch (piece.state) {
    case "pending":
      return "sent when this reply finishes";
    case "queued":
    case "delivered":
      return "waiting";
    case "read":
      return "read";
    case "answered":
      return "answered";
    case "dismissed":
      return "not delivered (you chose Don't send)";
    case "withdrawn":
      return piece.reason === "recipient_deleted" || piece.to.id === null
        ? "not delivered (chat deleted)"
        : "withdrawn";
    default:
      return null;
  }
}

/* A send_message chip's line: "Sent to Researcher · waiting", with the
 * asked wording when it asked for an answer before requests existed; a
 * question reads "Asked Researcher · waiting to be answered". */
export function sentLabel(piece: MailPiece, chats: readonly MentionChat[] | null): string {
  const to = nameText(partyName(piece.to, chats));
  const state = sentState(piece);
  const tail = state === null ? "" : ` · ${state}`;
  if (piece.kind === "request" && !wasAsked(piece)) return `Asked ${to}${tail}`;
  const asked = wasAsked(piece) ? ` (${ASKED_NOTE})` : "";
  return `Sent to ${to}${asked}${tail}`;
}

/* Under a reply that answered questions: one line per question, either
 * where its answer went ("Sent to Planner as its answer", with the chat to
 * open) or why no answer went. `answers`: the start row's; `carried`: the
 * questions it carried; `leftWaiting`: the start row's questions left
 * waiting on the answers this reply asked for (without it, the carried
 * ones still waiting). A question a later reply answered says nothing
 * here. */
export interface AnsweredLine {
  key: string;
  text: string;
  /* The chat that asked, to open; null once it is deleted. */
  open: { id: string; name: string } | null;
}

export function answeredLines(
  answers: readonly MailPiece[],
  carried: readonly MailPiece[],
  chats: readonly MentionChat[] | null,
  leftWaiting: readonly MailPiece[] | null = null,
): AnsweredLine[] {
  const lines: AnsweredLine[] = [];
  for (const answer of answers) {
    const asker = partyName(answer.to, chats);
    const name = nameText(asker);
    if (asker.deleted) {
      lines.push({ key: answer.id, text: `${name} was deleted before its answer arrived`, open: null });
    } else if (answer.state === "withdrawn") {
      lines.push({
        key: answer.id,
        text: `${possessive(name)} question was taken back, so the answer wasn't sent`,
        open: asker.id === null ? null : { id: asker.id, name },
      });
    } else {
      lines.push({
        key: answer.id,
        text: `Sent to ${name} as its answer`,
        open: asker.id === null ? null : { id: asker.id, name },
      });
    }
  }
  const answered = new Set(answers.map((answer) => answer.request_number));
  const said = new Set<string>();
  const waiting = leftWaiting ?? carried.filter((question) => question.state === "read");
  for (const question of waiting) {
    if (question.kind !== "request" || question.state !== "read" || answered.has(question.number)) continue;
    const asker = partyName(question.from, chats);
    const name = nameText(asker);
    said.add(question.id);
    lines.push({
      key: question.id,
      text: `${possessive(name)} question waits for the answers this reply asked for`,
      open: asker.id === null ? null : { id: asker.id, name },
    });
  }
  for (const question of carried) {
    if (question.kind !== "request" || answered.has(question.number) || said.has(question.id)) continue;
    const asker = partyName(question.from, chats);
    const name = nameText(asker);
    const open = asker.id === null ? null : { id: asker.id, name };
    if (question.state === "withdrawn") {
      lines.push({
        key: question.id,
        text: asker.deleted
          ? `${name} was deleted, so this reply wasn't sent as its answer`
          : `${possessive(name)} question was taken back, so this reply wasn't sent as its answer`,
        open,
      });
    }
  }
  return lines;
}

/* What a send_message call asked for. Its arguments may be cut off (the
 * detail clips a long message), so what doesn't parse is read member by
 * member. */
export interface MessageArguments {
  to: string | null;
  text: string | null;
  wantsReply: boolean;
}

export function messageArguments(call: ToolCall): MessageArguments {
  let parsed: Record<string, unknown> | null = null;
  try {
    const value: unknown = JSON.parse(call.arguments);
    if (typeof value === "object" && value !== null && !Array.isArray(value)) parsed = value as Record<string, unknown>;
  } catch {
    /* cut off: read below */
  }
  const field = (key: string): string | null => {
    if (parsed !== null) return typeof parsed[key] === "string" ? (parsed[key] as string) : null;
    return looseStringField(call.arguments, key);
  };
  const wantsReply =
    parsed !== null
      ? parsed.wants_reply === true || parsed.wants_reply === "true"
      : /"wants_reply"\s*:\s*(true|"true")/.test(call.arguments);
  return { to: field("to"), text: field("text"), wantsReply };
}
