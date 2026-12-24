/* What waits between a project's chats as its page words it: the Questions
 * waiting, Answers waiting and Waiting on other chats sections, and the
 * Chats tab's count. Titles only; a chat's number beside a title two chats
 * share, and a question's number only where two from one chat wait in the
 * same chat. Loaded with the page. */

import type { AnsweringRequest, MailPiece, MailWaitingList } from "./api";
import { answerable, failureReason, nameText, noticeAbout, partyName, possessive } from "./mail";
import { namesList } from "./mailNotices";
import type { MentionChat } from "./mentions";

/* What waits across the project, each list whatever the server sent (a
 * missing one reads as empty). An answer that closes a question a chat is
 * answering is not an ordinary waiting answer: it goes only with a message
 * answering that question, so it shows with the question, never twice. */
export interface ProjectWaitingView {
  questions: MailPiece[];
  answers: MailPiece[];
  answering: AnsweringRequest[];
}

function pieces(value: unknown): MailPiece[] {
  return Array.isArray(value) ? (value as MailPiece[]) : [];
}

export function waitingView(found: Partial<MailWaitingList> | null | undefined): ProjectWaitingView {
  const answering = (Array.isArray(found?.answering) ? found.answering : []).filter(
    (entry): entry is AnsweringRequest => typeof entry === "object" && entry !== null && entry.request != null,
  );
  const closing = new Set(answering.flatMap((entry) => pieces(entry.closing).map((piece) => piece.id)));
  return {
    questions: pieces(found?.questions).filter((piece) => piece.kind === "request"),
    answers: pieces(found?.answers).filter((piece) => !closing.has(piece.id) && piece.reason !== "reminder"),
    answering,
  };
}

/* A question a chat took up whose answers are in (or that waits on
 * nothing): a reply sent there for it goes back as the answer. */
export function answeringReady(entry: AnsweringRequest): boolean {
  return pieces(entry.open).length === 0;
}

/* The Chats tab's count: the clicks waiting — questions to answer, answers
 * to pass on, and questions whose answers have arrived. One waiting on
 * another chat is that chat's question, counted there. */
export function waitingCount(view: ProjectWaitingView): number {
  return (
    view.questions.filter(answerable).length +
    view.answers.length +
    view.answering.filter(answeringReady).length
  );
}

function chatKey(party: MailPiece["from"]): string {
  if (party === null) return "";
  return party.id ?? `#${party.number ?? ""}:${party.title ?? ""}`;
}

/* The questions that need their number: two or more from one chat waiting
 * in the same chat. */
export function numberedPairs(questions: readonly MailPiece[]): Set<string> {
  const byPair = new Map<string, string[]>();
  for (const piece of questions) {
    if (!answerable(piece)) continue;
    const key = `${chatKey(piece.from)}→${chatKey(piece.to)}`;
    byPair.set(key, [...(byPair.get(key) ?? []), piece.id]);
  }
  return new Set([...byPair.values()].filter((ids) => ids.length > 1).flat());
}

function name(party: MailPiece["from"], chats: readonly MentionChat[] | null): string {
  return nameText(partyName(party, chats));
}

/* An answer or the app's notice waiting in the chat that asked (`to`):
 * what it says, from the project's side. */
export function answerSentence(piece: MailPiece, chats: readonly MentionChat[] | null): string {
  const asker = name(piece.to, chats);
  if (piece.kind === "answer") return `${name(piece.from, chats)} answered ${possessive(asker)} question`;
  const aboutParty = noticeAbout(piece);
  const about = aboutParty === null ? null : name(aboutParty, chats);
  switch (piece.reason) {
    case "dismissed":
      return about === null
        ? `${possessive(asker)} question was dismissed`
        : `${possessive(asker)} question to ${about} was dismissed`;
    case "recipient_deleted":
      return `${about ?? "The chat it asked"} was deleted before answering ${possessive(asker)} question`;
    case "taken_back":
      return `${possessive(about ?? "Another chat")} answer to ${possessive(asker)} question was taken back`;
    default: {
      const code = piece.reason?.startsWith("failed:") ? piece.reason.slice("failed:".length) : piece.reason;
      const why = failureReason(code);
      if (why !== null) return `${about ?? "The chat it asked"} couldn't answer ${possessive(asker)} question: ${why}`;
      return about === null ? `An update about ${possessive(asker)} question` : `An update about ${possessive(asker)} question to ${about}`;
    }
  }
}

/* Where a waiting answer goes. */
export function answerWhere(piece: MailPiece, chats: readonly MentionChat[] | null): string {
  return `Goes with ${possessive(name(piece.to, chats))} next message`;
}

/* A question a chat took up and hasn't answered: who is answering whom,
 * then what it waits on, or that it can be answered now. */
export function answeringSentence(entry: AnsweringRequest, chats: readonly MentionChat[] | null): string {
  const answerer = name(entry.request.to, chats);
  const asker = name(entry.request.from, chats);
  const lead = `${answerer} is answering ${possessive(asker)} question`;
  const open = pieces(entry.open);
  if (open.length > 0) return `${lead} — waiting on ${namesList(open.map((sub) => name(sub.to, chats)))}`;
  const arrived = pieces(entry.closing);
  if (arrived.length === 0) return `${lead} — nothing it asked for is still open`;
  return arrived.some((piece) => piece.kind === "answer")
    ? `${lead} — the answers it asked for have arrived`
    : `${lead} — the questions it asked closed without an answer`;
}

/* The chats a row opens: the one answering, once its answers are in;
 * otherwise each it waits on (at most three), where the next click is. */
export function answeringOpens(
  entry: AnsweringRequest,
  chats: readonly MentionChat[] | null,
): Array<{ id: string; name: string }> {
  const parties = answeringReady(entry) ? [entry.request.to] : pieces(entry.open).map((sub) => sub.to);
  const out: Array<{ id: string; name: string }> = [];
  for (const party of parties) {
    if (party?.id == null || out.some((seen) => seen.id === party.id)) continue;
    out.push({ id: party.id, name: name(party, chats) });
  }
  return out.slice(0, 3);
}
