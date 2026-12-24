/* Automatic replies between a project's chats, as a chat words them: the
 * bubble that starts one, who holds the chat while one runs and why Send
 * waits, Stop's question and what a stopped, failed or finished one says,
 * and the line saying one waits its turn (the activity bar's words are in
 * activityWords.ts, with the bar's lazy chunk). Titles only (mail.ts's
 * nameText); never "inbox", "chain" or "take the chat". Stop gives up on
 * the question: the chat that asked is told at once, and the question waits
 * here for the user to answer. */

import type { AutoFor, MailPiece, WaitCause } from "./api";
import { failureReason, nameText, partyName, possessive } from "./mail";
import { namesList, relayedEndReason } from "./mailNotices";
import type { MentionChat } from "./mentions";
import { holderText } from "./projectFeed.svelte";

type Chats = readonly MentionChat[] | null;

function senderNames(pieces: readonly Pick<MailPiece, "from">[], chats: Chats): string[] {
  return [...new Set(pieces.map((piece) => nameText(partyName(piece.from, chats))))];
}

function lowerFirst(text: string): string {
  return text === "" ? text : text[0].toLowerCase() + text.slice(1);
}

/* An automatic reply's starting row, by what it carried: the question it
 * answers, or the answers it reads. */
export function autoBubbleLabel(mail: readonly MailPiece[] | undefined, chats: Chats): string {
  const pieces = mail ?? [];
  const askers = senderNames(
    pieces.filter((piece) => piece.kind === "request"),
    chats,
  );
  if (askers.length === 1) return `Automatic · answering ${possessive(askers[0])} question`;
  if (askers.length > 1) return `Automatic · answering questions from ${namesList(askers)}`;
  const answers = pieces.filter((piece) => piece.kind === "answer");
  const answerers = senderNames(answers, chats);
  if (answerers.length === 1) {
    return `Automatic · reading ${possessive(answerers[0])} ${answers.length === 1 ? "answer" : "answers"}`;
  }
  if (answerers.length > 1) return `Automatic · reading answers from ${namesList(answerers)}`;
  if (pieces.some((piece) => piece.kind === "notice")) return "Automatic · reading an update about this chat's questions";
  return "Automatic";
}

/* The starting row's meta line part: "automatic · question from Planner". */
export function autoMeta(mail: readonly MailPiece[] | undefined, chats: Chats): string {
  const pieces = mail ?? [];
  const request = pieces.find((piece) => piece.kind === "request");
  if (request !== undefined) return `automatic · question from ${nameText(partyName(request.from, chats))}`;
  const answer = pieces.find((piece) => piece.kind === "answer");
  if (answer !== undefined) return `automatic · answer from ${nameText(partyName(answer.from, chats))}`;
  return "automatic";
}

/* Beside the greyed Send while an automatic reply holds the chat. */
export function holdHint(target: AutoFor | null, chats: Chats = null): string {
  return `${holderText(target, chats)} — Stop it to send your message.`;
}

/* A send, Compact or Undo refused because an automatic reply began first
 * (409 automatic_busy): nothing was sent or undone. `returns`: the send's
 * text or attachments went back to the composer. */
export function busyRefusal(
  target: AutoFor | null,
  chats: Chats,
  action: "send" | "compact" | "undo",
  returns = true,
): string {
  const doing = lowerFirst(holderText(target, chats));
  if (action === "undo") return `Nothing was undone — this chat began ${doing}.`;
  const holding = `this chat is ${doing}`;
  if (action === "compact") return `Not compacted — ${holding}. Compact once that reply is done, or Stop it first.`;
  return returns
    ? `Not sent — ${holding}. Your message is back in the composer: send it once that reply is done, or Stop it first.`
    : `Nothing was sent — ${holding}. Try again once that reply is done, or Stop it first.`;
}

/* Who an automatic reply works for, from its starting row: the chats whose
 * questions it answers (`askers`; closing pieces count for the question
 * they close), and the chats whose answers it reads. */
export interface AutoParties {
  /* This chat, as its title (or "this chat"). */
  self: string;
  askers: readonly string[];
  readFrom: readonly string[];
}

function toldSentence(parties: AutoParties, tense: "will" | "was"): string {
  const who = namesList(parties.askers);
  const many = parties.askers.length > 1;
  const told = tense === "will" ? "will be told" : many ? "were told" : "was told";
  const stays =
    tense === "will"
      ? many
        ? "the questions stay"
        : "the question stays"
      : many
        ? "the questions wait"
        : "the question waits";
  return `${who} ${told} ${parties.self} couldn't answer, and ${stays} here for you to answer.`;
}

function readSentence(parties: AutoParties): string {
  return parties.readFrom.length === 1
    ? `${possessive(parties.readFrom[0])} answer waits here again.`
    : `The answers from ${namesList(parties.readFrom)} wait here again.`;
}

/* What Stop undoes in files, counted from the live events. */
function fileSentence(counts: { changed: number; created: number }): string {
  const clauses: string[] = [];
  if (counts.changed > 0) {
    clauses.push(counts.changed === 1 ? "its change to 1 file undone" : `its changes to ${counts.changed} files undone`);
  }
  if (counts.created > 0) {
    clauses.push(counts.created === 1 ? "the 1 file it created deleted" : `the ${counts.created} files it created deleted`);
  }
  if (clauses.length === 0) return "";
  return `It will be discarded, ${clauses.join(" and ")}.`;
}

/* Stop's question for an automatic reply: Stop gives up on the question,
 * so the chat that asked is told at once and the question waits here for
 * a hand answer; nothing pauses. */
export function automaticStopQuestion(parties: AutoParties, counts: { changed: number; created: number }): string {
  const files = fileSentence(counts);
  const parts: string[] = [];
  if (parties.askers.length > 0) {
    parts.push("Stop this answer?", toldSentence(parties, "will"));
  } else if (parties.readFrom.length > 0) {
    parts.push("Stop this reply?", readSentence(parties));
  } else {
    parts.push("Stop this automatic reply?");
  }
  if (files !== "") parts.push(files);
  return parts.join(" ");
}

/* A person's own message went ahead of it: what it was for isn't lost. */
function wentFirstText(parties: AutoParties): string {
  if (parties.askers.length > 0) {
    const questions = parties.askers.length > 1 ? "the questions" : "the question";
    return `Your message went first; ${questions} will be answered after it.`;
  }
  if (parties.readFrom.length > 0) {
    const answers =
      parties.readFrom.length === 1
        ? `${possessive(parties.readFrom[0])} answer still reaches`
        : `the answers from ${namesList(parties.readFrom)} still reach`;
    return `Your message went first; ${answers} this chat.`;
  }
  return "Your message went first.";
}

/* What a stopped automatic reply says: by why it stopped (the terminal's
 * `reason`, the generation's cancel reason), else by what became of its
 * mail (its `outcome`); a Stop when neither says. "" when there is nothing
 * to say (it ended before it wrote anything). The caller adds what
 * happened to files. */
export function automaticStoppedText(
  parties: AutoParties,
  reason: string | null | undefined = null,
  outcome: string | null | undefined = null,
): string {
  const told =
    parties.askers.length > 0 ? toldSentence(parties, "was") : parties.readFrom.length > 0 ? readSentence(parties) : "";
  const withTold = (lead: string) => (told === "" ? `${lead}.` : `${lead} — ${told}`);
  switch (reason) {
    case "stop":
      return withTold("Stopped");
    case "project_stop":
      return withTold("Stopped with this project's automatic replies");
    case "preempted":
      return wentFirstText(parties);
    case "request_withdrawn":
    case "withdrawn":
      return parties.askers.length > 0
        ? `Stopped: ${namesList(parties.askers)} took the question back.`
        : "Stopped: the question was taken back.";
    case "drain":
      return "Stopped by a restart. Automatic replies wait until you resume them.";
    case "mode_off":
    case "project_mode_off":
      return "Stopped: Project Mode was turned off.";
    case "key":
      return "Stopped: the project's key left the server. Automatic replies wait until you resume them.";
  }
  switch (outcome) {
    case "requeued": {
      if (parties.askers.length > 0) {
        const waits = parties.askers.length > 1 ? "the questions wait" : "the question waits";
        return `Set aside — ${waits} here to be answered again.`;
      }
      return parties.readFrom.length > 0 ? `Set aside — ${readSentence(parties)}` : "Set aside.";
    }
    case "paused":
      return "Paused — automatic replies here wait until you resume them.";
    case "aborted":
      return "";
    default:
      return withTold("Stopped");
  }
}

/* An automatic reply that failed: why, in the third person, and what
 * became of the question it answered or the answer it read. `relayed`:
 * the writes kept as proposals the server puts a step-limit end down to;
 * never a loop-guard end's cause. */
export function automaticFailedText(parties: AutoParties, code: string | null | undefined, relayed = 0): string {
  const why =
    relayed > 0 && code === "step_limit" ? relayedEndReason(relayed) : (failureReason(code) ?? "something went wrong");
  if (parties.askers.length > 0) {
    const who = namesList(parties.askers);
    const one = parties.askers.length === 1;
    const question = one ? `${possessive(who)} question` : `the questions from ${who}`;
    const waits = one ? "was told, and the question waits" : "were told, and the questions wait";
    return `${parties.self} couldn't answer ${question}: ${why}. ${who} ${waits} here for you to answer.`;
  }
  if (parties.readFrom.length > 0) {
    const one = parties.readFrom.length === 1;
    const whose = one ? `${possessive(parties.readFrom[0])} answer` : `the answers from ${namesList(parties.readFrom)}`;
    const waits = one ? "It waits here and goes" : "They wait here and go";
    return `${parties.self} couldn't continue on ${whose}: ${why}. ${waits} with your next message.`;
  }
  return `${parties.self} couldn't reply automatically: ${why}.`;
}

export const AUTO_FINISHED_BEFORE_STOP = "The answer finished before you stopped it. Use Undo to take it back.";

/* The third wait line: an automatic reply for this chat waits for another
 * to finish, in its project or elsewhere on the server, or while the
 * server holds every one. */
export function autoWaitLine(subject: string | null, cause: WaitCause): string {
  const what = subject ?? "An automatic reply here";
  switch (cause) {
    case "held":
      return `${what}: waiting, as automatic replies are on hold on this server.`;
    case "project":
      return `${what}: waiting for another automatic reply in this project.`;
    case "server":
      return `${what}: waiting for another automatic reply elsewhere on this server.`;
  }
}
