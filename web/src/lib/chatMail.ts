/* A project chat's messages between chats where the shell shows the chat
 * itself: its row's static waiting count (the sidebar and the project's
 * Chats list) and what deleting it does to its messages (the delete
 * confirm). Titles only; a chat's number beside a title two chats share. */

import type { Conversation, MailPiece, MailSummary } from "./api";
import { nameText, partyName, possessive } from "./mail";
import { mailNoun, namesList } from "./mailNotices";
import type { MentionChat } from "./mentions";

function pieces(value: unknown): MailPiece[] {
  return Array.isArray(value) ? (value as MailPiece[]) : [];
}

function name(party: MailPiece["from"], chats: readonly MentionChat[] | null): string {
  return nameText(partyName(party, chats));
}

function count(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? Math.floor(value) : 0;
}

/* A chat row's static waiting count, from the project's chat list; null
 * when nothing waits (or the server sent no count). */
export function rowWaiting(
  row: Pick<Conversation, "waiting_requests" | "waiting_answers">,
): { total: number; parts: string[] } | null {
  const requests = count(row.waiting_requests);
  const answers = count(row.waiting_answers);
  if (requests + answers === 0) return null;
  const parts: string[] = [];
  if (requests > 0) parts.push(requests === 1 ? "1 question to answer" : `${requests} questions to answer`);
  if (answers > 0) parts.push(answers === 1 ? "1 answer waiting" : `${answers} answers waiting`);
  return { total: requests + answers, parts };
}

export const DELETE_CHAT_QUESTION = "Delete this conversation?";

/* The summary couldn't be read: the plain question, saying so. */
export const DELETE_CHAT_UNCHECKED = `${DELETE_CHAT_QUESTION} What it would do to messages between this project's chats couldn't be checked.`;

/* The delete confirm for a project chat: what deleting it does to messages
 * between chats (the server's summary). Nothing to name keeps the plain
 * question. */
export function deleteChatQuestion(
  title: string,
  summary: Partial<MailSummary> | null | undefined,
  chats: readonly MentionChat[] | null,
): string {
  const questions = pieces(summary?.questions);
  const asked = pieces(summary?.asked);
  const unsent = pieces(summary?.unsent);
  const waiting = pieces(summary?.waiting);
  if (questions.length + asked.length + unsent.length + waiting.length === 0) return DELETE_CHAT_QUESTION;
  const parts = [`Delete “${title}”?`];
  if (questions.length > 0) {
    const askers = [...new Set(questions.map((piece) => name(piece.from, chats)))];
    const who = namesList(askers);
    if (askers.length > 1) {
      parts.push(`The questions from ${who} to it won't be answered; those chats will be told.`);
    } else if (questions.length === 1) {
      parts.push(`${possessive(who)} question to it won't be answered; ${who} will be told.`);
    } else {
      parts.push(`${possessive(who)} ${questions.length} questions to it won't be answered; ${who} will be told.`);
    }
  }
  if (asked.length > 0) {
    const answerers = [...new Set(asked.map((piece) => name(piece.to, chats)))];
    const who = namesList(answerers);
    if (answerers.length > 1) {
      parts.push(`Its questions to ${who} are taken back, though those chats have started answering them.`);
    } else if (asked.length === 1) {
      parts.push(`Its question to ${who} is taken back, though ${who} has started answering it.`);
    } else {
      parts.push(`Its ${asked.length} questions to ${who} are taken back, though ${who} has started answering them.`);
    }
  }
  if (unsent.length > 0) {
    const noun = mailNoun(unsent);
    const to = namesList(unsent.map((piece) => name(piece.to, chats)));
    parts.push(unsent.length === 1 ? `Its ${noun.one} to ${to} won't arrive.` : `Its ${unsent.length} ${noun.many} to ${to} won't arrive.`);
  }
  if (waiting.length > 0) {
    const noun = mailNoun(waiting);
    const senders = waiting.every((piece) => piece.from !== null)
      ? ` from ${namesList(waiting.map((piece) => name(piece.from, chats)))}`
      : "";
    parts.push(
      waiting.length === 1
        ? `The ${noun.one}${senders} waiting for it won't be read.`
        : `The ${waiting.length} ${noun.many}${senders} waiting for it won't be read.`,
    );
  }
  return parts.join(" ");
}
