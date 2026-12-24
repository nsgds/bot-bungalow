/* @-mentions. A mention is text in the message: the token `@[#3 Researcher]`,
 * the chat's number and its title when it was picked. As plain text it
 * survives the draft, Undo and Stop refills and other devices, and the model
 * reads it as typed. It is only a pointer: nothing is sent, and the chat's
 * model decides what to do with it. The number is the address, so a title
 * made stale by a rename is harmless; the transcript shows the current one.
 *
 * Here: the token, the mention being typed at the caret, the picker's
 * filter, splicing a picked chat in, splitting text into its mentions, and
 * whether a chat can message others at all. */

import type { Conversation, ModelOption, ToolDefinition } from "./api";

/* What a mention needs of a chat. */
export type MentionChat = Pick<Conversation, "id" | "project_number" | "title">;

/* Whether a chat can message other chats: "on" (it is offered the message
 * tools), "off" (it has tools, but not those: its endpoint reports no
 * usage), or "no_tools". */
export type Messaging = "on" | "off" | "no_tools";

/* What a project composer's picker works from. */
export interface MentionContext {
  /* The project's chats, newest first; null while unknown (loading, or a
   * first load that failed). */
  chats: readonly MentionChat[] | null;
  /* The list's last load failed; opening the picker asks again. */
  failed?: boolean;
  /* The chat being written in, left out of the list; null on the new-chat page. */
  self: string | null;
  messaging: Messaging;
  /* Asks for the list afresh (a chat made on another device); called as the picker opens. */
  refresh?: () => void;
}

export const SEND_MESSAGE = "send_message";
export const LIST_CHATS = "list_chats";

/* A title in a token is clipped to a chat title's length. */
export const MENTION_TITLE_MAX = 60;

/* The picker lists at most this many; typing narrows it. */
export const PICKER_LISTED_MAX = 50;

export const PICKER_HEADER = "This chat's model sees the mention and decides what to send.";

export function cantMessageText(messaging: Messaging): string {
  const why = messaging === "no_tools" ? "its model has no tools" : "its model's tools can't send messages";
  return `This chat can't message other chats (${why}). A mention here is just text.`;
}

export const CHATS_LOADING = "Loading the chats…";
export const CHATS_FAILED = "This project's chats couldn't be loaded; try again in a moment.";

export function matchCount(n: number): string {
  if (n === 0) return "No chat matches.";
  return n === 1 ? "1 chat matches." : `${n} chats match.`;
}

const TOKEN = /@\[#(\d+)([^\]\n]*)\]/g;

/* A title as it goes into a token: controls and separators become spaces,
 * format characters (bidi controls among them), brackets and backticks go,
 * whitespace collapses, and it is clipped to MENTION_TITLE_MAX code points —
 * so a token always parses back. Quotes stay. */
export function mentionTitle(title: string): string {
  const cleaned = title
    .replace(/[\p{Cc}\p{Zl}\p{Zp}]/gu, " ")
    .replace(/[\p{Cf}[\]`]/gu, "")
    .replace(/\s+/g, " ")
    .trim();
  return [...cleaned].slice(0, MENTION_TITLE_MAX).join("").trim();
}

/* The token for a chat, or null for one without a number (not a project chat). */
export function mentionToken(chat: MentionChat): string | null {
  if (typeof chat.project_number !== "number") return null;
  const title = mentionTitle(chat.title);
  return title === "" ? `@[#${chat.project_number}]` : `@[#${chat.project_number} ${title}]`;
}

/* The mention being typed: the @ before the caret (at the start, after
 * whitespace or an opening bracket, so never inside me@x.com) and the text
 * from it to the caret. Null when there is none, when that text starts with
 * whitespace, holds a newline, a bracket or another @, or is longer than a
 * title can be. */
export interface MentionQuery {
  at: number;
  query: string;
}

export function mentionQueryAt(text: string, caret: number): MentionQuery | null {
  const before = text.slice(0, caret);
  const at = before.lastIndexOf("@");
  if (at < 0) return null;
  if (at > 0 && !/[\s([{]/u.test(before[at - 1])) return null;
  const query = before.slice(at + 1);
  if (/^\s/u.test(query) || /[\n[\]@]/.test(query)) return null;
  if ([...query].length > MENTION_TITLE_MAX) return null;
  return { at, query };
}

function fold(text: string): string {
  return text.normalize("NFKC").toLowerCase().trim();
}

/* The chats a query picks from, in the list's order: all but this chat (and
 * any without a number) for an empty query, else those whose title holds it,
 * ignoring case, or whose number starts with its digits (`3`, `#3`). */
export function filterChats(chats: readonly MentionChat[], query: string, self: string | null): MentionChat[] {
  const usable = chats.filter((chat) => chat.id !== self && typeof chat.project_number === "number");
  const needle = fold(query);
  if (needle === "") return usable;
  const digits = /^#?(\d+)$/.exec(needle)?.[1];
  return usable.filter(
    (chat) =>
      fold(chat.title).includes(needle) ||
      (digits !== undefined && String(chat.project_number).startsWith(digits)),
  );
}

/* Titles two or more chats share (folded), where a number goes beside the title. */
export function sharedTitles(chats: readonly MentionChat[]): Set<string> {
  const counts = new Map<string, number>();
  for (const chat of chats) counts.set(fold(chat.title), (counts.get(fold(chat.title)) ?? 0) + 1);
  return new Set([...counts].filter(([, n]) => n > 1).map(([title]) => title));
}

export function titleShared(shared: ReadonlySet<string>, title: string): boolean {
  return shared.has(fold(title));
}

/* A chat's title as the UI shows it; its number when it has none. */
export function chatTitle(chat: MentionChat): string {
  const title = chat.title.trim();
  return title !== "" ? title : `#${chat.project_number ?? ""}`;
}

/* The text with the typed @query replaced by the chat's token and a space
 * (one already after the caret is reused), and the caret after that space.
 * Unchanged for a chat without a number. */
export function spliceMention(
  text: string,
  query: MentionQuery,
  caret: number,
  chat: MentionChat,
): { text: string; caret: number } {
  const token = mentionToken(chat);
  if (token === null) return { text, caret };
  const after = text.slice(caret);
  const space = after.startsWith(" ") ? "" : " ";
  return { text: text.slice(0, query.at) + token + space + after, caret: query.at + token.length + 1 };
}

/* Text split at its mentions. A mention's `title` is the chat's current one
 * when its number is in the list, else the one in the text (`deleted` when
 * the list is known and the number isn't in it); `id` is the chat to open;
 * `clash` when another chat shares the title, so its number goes beside it. */
export type MentionPart =
  | { kind: "text"; text: string }
  | {
      kind: "mention";
      token: string;
      number: number;
      title: string;
      id: string | null;
      deleted: boolean;
      clash: boolean;
    };

export function mentionParts(text: string, chats: readonly MentionChat[] | null): MentionPart[] {
  const parts: MentionPart[] = [];
  const shared = chats === null ? new Set<string>() : sharedTitles(chats);
  let last = 0;
  for (const match of text.matchAll(TOKEN)) {
    const start = match.index;
    if (start > last) parts.push({ kind: "text", text: text.slice(last, start) });
    const number = Number(match[1]);
    const chat = chats?.find((row) => row.project_number === number) ?? null;
    const typed = match[2].trim();
    parts.push({
      kind: "mention",
      token: match[0],
      number,
      title: chat !== null ? chatTitle(chat) : typed !== "" ? typed : `#${number}`,
      id: chat?.id ?? null,
      deleted: chats !== null && chat === null,
      clash: chat !== null && titleShared(shared, chat.title),
    });
    last = start + match[0].length;
  }
  if (last < text.length) parts.push({ kind: "text", text: text.slice(last) });
  return parts;
}

export type Mention = Extract<MentionPart, { kind: "mention" }>;

/* The chats a text mentions, each once, in the order first mentioned. */
export function mentionsIn(text: string, chats: readonly MentionChat[] | null): Mention[] {
  const seen = new Set<number>();
  const found: Mention[] = [];
  for (const part of mentionParts(text, chats)) {
    if (part.kind !== "mention" || seen.has(part.number)) continue;
    seen.add(part.number);
    found.push(part);
  }
  return found;
}

/* How a mention reads outside the token: "@Researcher", "@Planner #3" beside
 * a shared title, "@Researcher (deleted)". */
export function mentionLabel(part: Mention): string {
  return `@${part.title}${part.clash ? ` #${part.number}` : ""}${part.deleted ? " (deleted)" : ""}`;
}

/* An open chat's messaging, from the tools its next request carries. */
export function messagingOf(tools: readonly ToolDefinition[] | null | undefined): Messaging {
  if (tools === null || tools === undefined || tools.length === 0) return "no_tools";
  return tools.some((tool) => tool.function.name === SEND_MESSAGE) ? "on" : "off";
}

/* A new chat's, from the model picked for it: the message tools come where
 * the write tools do. */
export function messagingOfModel(option: Pick<ModelOption, "tools" | "tool_writes"> | null | undefined): Messaging {
  if (option?.tool_writes === true) return "on";
  return option?.tools === true ? "off" : "no_tools";
}
