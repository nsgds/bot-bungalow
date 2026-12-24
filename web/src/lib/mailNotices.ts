/* What a chat says about messages from and to other chats around the
 * composer: the line for those waiting to go with the next message, the
 * questions waiting to be answered here and the answers that arrived for
 * one this chat is answering, the sentences Stop's and Undo's questions add
 * for the messages a reply sent or carried, and a Recent notes row's first
 * line. Titles only, with a chat's number beside a title two chats share
 * (mail.ts's nameText). */

import type { AnsweringRequest, MailPiece, Message, UndoMail } from "./api";
import { nameText, partyName, possessive } from "./mail";
import type { MentionChat } from "./mentions";
import { groupTranscript } from "./turns";

type Kinded = Pick<MailPiece, "kind">;

/* The noun for a set of messages: notes, questions, answers, or messages
 * when they are mixed or of another kind. */
export function mailNoun(pieces: readonly Kinded[]): { one: string; many: string } {
  const kinds = new Set(pieces.map((piece) => piece.kind));
  if (kinds.size !== 1) return { one: "message", many: "messages" };
  switch ([...kinds][0]) {
    case "note":
      return { one: "note", many: "notes" };
    case "request":
      return { one: "question", many: "questions" };
    case "answer":
      return { one: "answer", many: "answers" };
    default:
      return { one: "message", many: "messages" };
  }
}

/* Names, each once: "Researcher", "Researcher and Critic", "Researcher,
 * Critic and Scribe"; past three, "4 chats". */
export function namesList(names: readonly string[]): string {
  const unique = [...new Set(names)];
  if (unique.length > 3) return `${unique.length} chats`;
  if (unique.length <= 1) return unique[0] ?? "";
  return `${unique.slice(0, -1).join(", ")} and ${unique[unique.length - 1]}`;
}

function distinct(names: readonly string[]): number {
  return new Set(names).size;
}

/* "1 note from another chat will go with your next message"; answers
 * name who answered ("Researcher answered; the answer goes with your next
 * message"), and the app's notices are updates about this chat's
 * questions. */
export function waitingLine(
  pieces: readonly (Kinded & Partial<Pick<MailPiece, "from">>)[],
  chats: readonly MentionChat[] | null = null,
): string {
  const kinds = new Set(pieces.map((piece) => piece.kind));
  if (kinds.size === 1 && kinds.has("answer")) {
    const names = pieces.map((piece) => nameText(partyName(piece.from ?? null, chats)));
    const who = namesList(names);
    if (pieces.length === 1) return `${who} answered; the answer goes with your next message`;
    return distinct(names) === 1
      ? `${who} answered ${pieces.length} questions; the answers go with your next message`
      : `${who} answered; their answers go with your next message`;
  }
  if (kinds.size === 1 && kinds.has("notice")) {
    return pieces.length === 1
      ? "1 update about this chat's questions will go with your next message"
      : `${pieces.length} updates about this chat's questions will go with your next message`;
  }
  const noun = mailNoun(pieces);
  if (kinds.has("notice")) return `${pieces.length} ${noun.many} will go with your next message`;
  return pieces.length === 1
    ? `1 ${noun.one} from another chat will go with your next message`
    : `${pieces.length} ${noun.many} from other chats will go with your next message`;
}

export const WAITING_HINT = "Send with nothing typed to pass them on as they are.";

/* Replies in a chat holding another chat's words propose file changes
 * instead of making them: said once above the composer, of the chat as it
 * is, or of what waits to go with the next message, with the way out. */
const RELAYED_WAY_OUT = "To have a chat change files directly, start a new chat; Compact doesn't change this.";
export const RELAYED_CONTEXT_HINT = `Replies in this chat propose file changes for you to apply, because it holds messages from other chats. ${RELAYED_WAY_OUT}`;
/* The hint's one line; the full one opens under "Why?". */
export const RELAYED_SHORT_HINT = "Replies here will propose file changes for you to apply.";
export const RELAYED_SOON_HINT = `Once these go, replies in this chat propose file changes for you to apply. ${RELAYED_WAY_OUT}`;

/* The reason for an end the refused writes brought about: the server's
 * words (toolloop.relayed_end_reason). */
export function relayedEndReason(refusals: number): string {
  return refusals === 1
    ? "it tried to change a file, which replies in this chat can only propose"
    : "it kept trying to change files, which replies in this chat can only propose";
}

/* What a set of messages is, as Stop's and Undo's sentences name it: the
 * app's notices are updates; and who sent them, the app for its notices. */
function carriedNoun(pieces: readonly Kinded[]): { one: string; many: string } {
  return pieces.length > 0 && pieces.every((piece) => piece.kind === "notice")
    ? { one: "update", many: "updates" }
    : mailNoun(pieces);
}

function senders(pieces: readonly MailPiece[], chats: readonly MentionChat[] | null): string {
  return namesList(
    pieces.map((piece) =>
      piece.kind === "notice" || piece.from === null ? "the app" : nameText(partyName(piece.from, chats)),
    ),
  );
}

/* A carried message that closed a question this chat is answering: it
 * goes back to wait with that question (`question`, null when this page
 * doesn't know it), never for the next message. */
export interface ClosingPiece {
  piece: MailPiece;
  question: MailPiece | null;
}

/* "The answer from Critic that came with your message will wait with
 * Scribe's question again", one sentence per question. */
export function closingSentences(
  closing: readonly ClosingPiece[],
  chats: readonly MentionChat[] | null,
  done = false,
): string {
  const byQuestion = new Map<string, { question: MailPiece | null; pieces: MailPiece[] }>();
  for (const { piece, question } of closing) {
    const key = question?.id ?? "";
    const group = byQuestion.get(key) ?? { question, pieces: [] };
    group.pieces.push(piece);
    byQuestion.set(key, group);
  }
  return [...byQuestion.values()]
    .map(({ question, pieces }) => {
      const noun = carriedNoun(pieces);
      const what = pieces.length === 1 ? `The ${noun.one}` : `The ${pieces.length} ${noun.many}`;
      const wait = done ? (pieces.length === 1 ? "waits" : "wait") : "will wait";
      const target =
        question === null ? "the question this chat is answering" : `${possessive(askerOf(question, chats))} question`;
      return `${what} from ${senders(pieces, chats)} that came with your message ${wait} with ${target} again.`;
    })
    .join(" ");
}

/* Stop's question, for a reply that sent messages (counted from its calls
 * as they ran; `sentNoun`: what they are) or carried waiting ones
 * (`carriedKinds`: what they are). `counted`: `carried` is the server's own
 * count (the turn's starting row); otherwise it is what waited when the
 * send went, less what the server said didn't fit, and another device may
 * have changed that meanwhile, so no number is given. */
export function stopMailSentences(
  sent: number,
  carried: number,
  counted = true,
  carriedKinds: readonly Kinded[] = [{ kind: "note" }],
  sentNoun: { one: string; many: string } = { one: "note", many: "notes" },
): string {
  const parts: string[] = [];
  if (sent === 1) parts.push(`The ${sentNoun.one} it sent to another chat won't be sent.`);
  else if (sent > 1) parts.push(`The ${sentNoun.many} it sent to other chats won't be sent.`);
  const noun = carriedNoun(carriedKinds);
  const updates = noun.one === "update";
  const mixed = !updates && carriedKinds.some((piece) => piece.kind === "notice");
  const tail = "that came with your message will wait for your next message again.";
  if (carried === 1) {
    parts.push(
      updates
        ? `The update about this chat's questions ${tail}`
        : mixed
          ? `The ${noun.one} ${tail}`
          : `The ${noun.one} from another chat ${tail}`,
    );
  } else if (carried > 1) {
    const what = `${counted ? `${carried} ` : ""}${noun.many}`;
    parts.push(
      updates
        ? `The ${what} about this chat's questions ${tail}`
        : mixed
          ? `The ${what} ${tail}`
          : `The ${what} from other chats ${tail}`,
    );
  }
  return parts.join(" ");
}

/* Stop's sentence for the questions a running reply was answering: they
 * wait here again, to answer or dismiss. */
export function stopQuestionSentence(names: readonly string[]): string {
  if (names.length === 0) return "";
  const unique = [...new Set(names)];
  return names.length === 1
    ? `${possessive(unique[0])} question will wait here again.`
    : `The questions from ${namesList(unique)} will wait here again.`;
}

/* A question named by its sender. */
function askerOf(piece: Pick<MailPiece, "from">, chats: readonly MentionChat[] | null): string {
  return nameText(partyName(piece.from, chats));
}

/* The native confirm before Dismiss: the question's number where two
 * from one chat wait, and on the project page the chat it waits in. */
export function dismissQuestion(asker: string, which: { number?: number | null; to?: string | null } = {}): string {
  const to = which.to ? ` to ${which.to}` : "";
  const question =
    which.number != null ? `question ${which.number} from ${asker}${to}` : `${possessive(asker)} question${to}`;
  return `Dismiss ${question}? ${asker} will be told no answer will come.`;
}

/* A send answering a question that no longer waited (withdrawn, dismissed
 * on another device, or answered): nothing was written. */
export const REQUEST_UNAVAILABLE_NOTICE = "That question was withdrawn or already answered.";

/* Open and answer found the chat already replying: nothing was sent. */
export function answerLaterNotice(asker: string): string {
  return `This chat was already replying, so ${possessive(asker)} question wasn't answered. Answer it here once the reply ends.`;
}

/* The question this chat is answering that each question it sent was
 * asked for, from the transcript: a turn that left a question waiting on
 * the answers it asked for asked every question it sent for it. Known
 * only while that question still waits. */
export function askedFor(rows: readonly Message[]): Map<string, MailPiece> {
  const found = new Map<string, MailPiece>();
  for (const turn of groupTranscript(rows)) {
    const waiting = (turn.user?.left_waiting ?? []).find((question) => question.kind === "request");
    if (waiting === undefined) continue;
    for (const row of turn.rows) if (row.sent?.kind === "request") found.set(row.sent.id, waiting);
  }
  return found;
}

/* The question the composer's next message answers, as its strip says:
 * `answers`, a reply sent with it goes back as the answer (nothing left to
 * wait for). */
export interface NoteTarget {
  id: string;
  asker: string;
  answers: boolean;
}

/* The strip over the composer while the next message answers a question. */
export function answerStripText(asker: string, answers: boolean): string {
  return answers
    ? `Your next message answers ${possessive(asker)} question`
    : `Your next message goes with the answers that arrived for ${possessive(asker)} question`;
}

/* What has come back for a question this chat is answering: the line's
 * sentence, and whether a reply sent with it now goes back as the answer
 * (nothing it waits on is left). */
export function arrivedLine(
  entry: AnsweringRequest,
  chats: readonly MentionChat[] | null,
): { text: string; answers: boolean } {
  const asker = askerOf(entry.request, chats);
  const waitingOn = (entry.open ?? []).map((sub) => nameText(partyName(sub.to, chats)));
  const arrived = entry.closing ?? [];
  const got = arrived.filter((piece) => piece.kind === "answer").length;
  const came =
    arrived.length === 0
      ? ""
      : got === 0
        ? arrived.length === 1
          ? "The question this chat asked closed without an answer."
          : "The questions this chat asked closed without an answer."
        : got === 1 && waitingOn.length > 0
          ? "An answer this chat asked for has arrived."
          : got === 1 && arrived.length === 1
            ? "The answer this chat asked for has arrived."
            : "The answers this chat asked for have arrived.";
  if (waitingOn.length > 0) {
    return { text: `${came} ${possessive(asker)} question still waits for ${namesList(waitingOn)}.`.trim(), answers: false };
  }
  const reply =
    got === 0 ? "The reply you send now" : arrived.length === 1 ? "The reply you send with it" : "The reply you send with them";
  return { text: `${came} ${reply} goes to ${asker} as its answer.`.trim(), answers: true };
}

/* A send refused because what it had to carry doesn't fit this chat's
 * window (422 mail_does_not_fit), nothing sent. `answering` null: a send of
 * waiting messages alone, whose first doesn't fit (they go in order, so
 * none went). Otherwise it answered a question (`answering: true`): its
 * asker when known, and whether it carried what arrived for one this chat
 * is answering (`arrived`; null when not known). */
export function mailDoesNotFit(
  waiting: number,
  answering: { asker: string | null; arrived: boolean | null } | null = null,
): string {
  if (answering !== null) {
    const question = answering.asker === null ? "the question this message answers" : `${possessive(answering.asker)} question`;
    const what =
      answering.arrived === true
        ? `What arrived for ${question} doesn't`
        : answering.arrived === false
          ? `${question[0].toUpperCase()}${question.slice(1)} doesn't`
          : `${question[0].toUpperCase()}${question.slice(1)}, or what arrived for it, doesn't`;
    return `${what} fit in this chat's window, so nothing was sent. Compact to make room.`;
  }
  const what =
    waiting === 1
      ? "The message from another chat waiting here doesn't fit in this chat's window"
      : "The messages from other chats waiting here don't fit in this chat's window";
  return `${what}, so nothing was sent. Compact to make room, or use Don't send.`;
}

/* A send of waiting messages alone found none still waiting as it began
 * (another device sent them or chose Don't send, or their chat was
 * deleted): nothing was written. */
export const MAIL_UNAVAILABLE_NOTICE = "The messages from other chats waiting here went meanwhile — nothing was sent.";

/* Undo's sentences for the turn's messages, from the server's answer:
 * `done` words them for the notice after the Undo instead of its question.
 * `questionOf` finds a question this page knows by id (for a returned
 * piece's `closing_for`); `closingOf`, the question a returned piece closed
 * when the server didn't say. A reminder is withdrawn, never returned, so
 * it is never named. */
export function undoMailSentences(
  mail: UndoMail | null | undefined,
  chats: readonly MentionChat[] | null,
  done = false,
  known: {
    questionOf?: (id: string) => MailPiece | undefined;
    closingOf?: (piece: MailPiece) => MailPiece | undefined;
  } = {},
  /* The turn was an automatic answer: an answer the asker already has
   * stays with it, and it is told the answer was taken back. */
  automatic = false,
): string {
  if (mail === null || mail === undefined) return "";
  const parts: string[] = [];
  const sent = [...(mail.withdrawn ?? []), ...(mail.kept ?? [])];
  const answered = (mail.answered ?? []).filter((piece) => piece.kind === "request");
  /* A question another chat carried is taken back, not unsent or kept. */
  const beingAnswered = (piece: MailPiece): boolean =>
    piece.kind === "request" && (piece.state === "delivered" || piece.state === "read");
  const withdrawn = (mail.withdrawn ?? []).filter((piece) => !beingAnswered(piece));
  if (withdrawn.length > 0) {
    const noun = mailNoun(withdrawn);
    const to = namesList(withdrawn.map((piece) => nameText(partyName(piece.to, chats))));
    parts.push(
      withdrawn.length === 1
        ? `Its ${noun.one} to ${to} won't be sent.`
        : `Its ${withdrawn.length} ${noun.many} to ${to} won't be sent.`,
    );
  }
  const takenBack = sent.filter(beingAnswered);
  if (takenBack.length > 0) {
    const to = namesList(takenBack.map((piece) => nameText(partyName(piece.to, chats))));
    const is = done ? "was" : "will be";
    parts.push(
      takenBack.length === 1
        ? `Its question to ${to} ${is} taken back, so no answer will come.`
        : `Its ${takenBack.length} questions to ${to} ${done ? "were" : "will be"} taken back, so no answers will come.`,
    );
  }
  const keptAll = (mail.kept ?? []).filter((piece) => !beingAnswered(piece) && piece.kind !== "request");
  const keptAnswers = automatic ? keptAll.filter((piece) => piece.kind === "answer") : [];
  const kept = keptAll.filter((piece) => !keptAnswers.includes(piece));
  if (keptAnswers.length > 0) {
    const names = keptAnswers.map((piece) => nameText(partyName(piece.to, chats)));
    const who = namesList(names);
    const one = distinct(names) === 1;
    parts.push(
      done
        ? `${who} ${one ? "keeps its answer and was" : "keep their answers and were"} told you took ${one ? "it" : "them"} back.`
        : `${who} already ${one ? "has its answer: it keeps it" : "have their answers: they keep them"} and will be told you took ${one ? "it" : "them"} back.`,
    );
  }
  if (kept.length > 0) {
    const noun = mailNoun(kept);
    const names = kept.map((piece) => nameText(partyName(piece.to, chats)));
    const has = distinct(names) === 1 ? "has" : "have";
    parts.push(
      kept.length === 1
        ? `${namesList(names)} already ${has} its ${noun.one}, so it stays.`
        : `${namesList(names)} already ${has} its ${kept.length} ${noun.many}, so they stay.`,
    );
  }
  const keptAsked = (mail.kept ?? []).filter((piece) => !beingAnswered(piece) && piece.kind === "request");
  if (keptAsked.length > 0) {
    const who = namesList(keptAsked.map((piece) => nameText(partyName(piece.to, chats))));
    parts.push(
      keptAsked.length === 1
        ? `${who} already answered its question.`
        : `${who} already answered its ${keptAsked.length} questions.`,
    );
  }
  const replies = mail.replies ?? [];
  if (replies.length > 0) {
    const answers = replies.every((piece) => piece.kind === "answer");
    const what = answers
      ? replies.length === 1
        ? `The answer from ${senders(replies, chats)} waiting here`
        : `The ${replies.length} answers from ${senders(replies, chats)} waiting here`
      : replies.length === 1
        ? replies[0].kind === "notice"
          ? "The update about its question waiting here"
          : "The message about its question waiting here"
        : `The ${replies.length} ${carriedNoun(replies).many} about its questions waiting here`;
    const go = done ? (replies.length === 1 ? "was" : "were") : "will be";
    parts.push(`${what} ${go} withdrawn too.`);
  }
  /* A question the turn answered waits here again once its answer is
   * withdrawn; one whose answer already reached the asker stays answered. */
  const answerOf = (question: MailPiece) =>
    (mail.withdrawn ?? []).find(
      (piece) =>
        piece.kind === "answer" &&
        (piece.request_id != null
          ? piece.request_id === question.id
          : piece.request_number === question.number && piece.to.id === question.from?.id),
    );
  const returned = (mail.returned ?? []).filter((piece) => !(piece.kind === "notice" && piece.reason === "reminder"));
  const back = [
    ...returned.filter((piece) => piece.kind === "request"),
    ...answered.filter((question) => question.state === "answered" && answerOf(question) !== undefined),
  ].filter((piece, index, all) => all.findIndex((other) => other.id === piece.id) === index);
  if (back.length > 0) {
    const from = namesList(back.map((piece) => askerOf(piece, chats)));
    const wait = done ? (back.length === 1 ? "waits" : "wait") : "will wait";
    parts.push(
      back.length === 1
        ? `${possessive(from)} question ${wait} here again.`
        : `The questions from ${from} ${wait} here again.`,
    );
  }
  const closing: ClosingPiece[] = [];
  const ordinary: MailPiece[] = [];
  for (const piece of returned.filter((item) => item.kind !== "request")) {
    const ref = piece.closing_for;
    if (ref != null) {
      /* The server names the question's asker, for when this page doesn't know it. */
      const named = ref.from ? ({ id: ref.id, number: ref.number, from: ref.from } as MailPiece) : null;
      closing.push({
        piece,
        question: answered.find((question) => question.id === ref.id) ?? known.questionOf?.(ref.id) ?? named,
      });
      continue;
    }
    const question = known.closingOf?.(piece);
    if (question !== undefined) closing.push({ piece, question });
    else ordinary.push(piece);
  }
  const closingText = closingSentences(closing, chats, done);
  if (closingText !== "") parts.push(closingText);
  if (ordinary.length > 0) {
    const noun = carriedNoun(ordinary);
    const from = senders(ordinary, chats);
    const wait = done ? (ordinary.length === 1 ? "waits" : "wait") : "will wait";
    parts.push(
      ordinary.length === 1
        ? `The ${noun.one} from ${from} that came with your message ${wait} for your next message again.`
        : `The ${ordinary.length} ${noun.many} from ${from} that came with your message ${wait} for your next message again.`,
    );
  }
  return parts.join(" ");
}

/* Whether Undo's answer names any message. */
export function hasUndoMail(mail: UndoMail | null | undefined): boolean {
  return (
    mail !== null &&
    mail !== undefined &&
    (mail.withdrawn?.length ?? 0) +
      (mail.kept?.length ?? 0) +
      (mail.returned?.length ?? 0) +
      (mail.answered?.length ?? 0) +
      (mail.replies?.length ?? 0) >
      0
  );
}

export const FIRST_LINE_MAX = 120;

/* A message's first line with text, clipped to FIRST_LINE_MAX code points. */
export function firstLine(text: string): string {
  const line = text.split(/\r?\n/).find((row) => row.trim() !== "")?.trim() ?? "";
  const points = [...line];
  return points.length > FIRST_LINE_MAX ? `${points.slice(0, FIRST_LINE_MAX - 1).join("")}…` : line;
}
