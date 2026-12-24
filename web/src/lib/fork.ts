/* M18's words for a fork: the title it suggests, what it copies, and why a
 * model is too small for it. */
import type { ForkCheck } from "./api";

export const TITLE_MAX = 60;
const SUFFIX = " (fork)";

export function forkTitle(title: string): string {
  const room = TITLE_MAX - SUFFIX.length;
  const base = title.length <= room ? title : `${title.slice(0, room - 1).trimEnd()}…`;
  return base + SUFFIX;
}

function exchanges(n: number): string {
  return n === 1 ? "1 exchange" : `${n} exchanges`;
}

export function forkCopyText(turns: number, fromUser: boolean, attachments: number): string {
  const copied = turns === 0 ? "Nothing before it is copied." : `Copies ${exchanges(turns)}.`;
  if (!fromUser) return copied;
  const draft = " Your message becomes the new chat's draft.";
  if (attachments === 0) return copied + draft;
  const noun = attachments === 1 ? "attachment isn't" : `${attachments} attachments aren't`;
  return `${copied}${draft} Its ${noun} copied — attach ${attachments === 1 ? "it" : "them"} again.`;
}

export function forkFitText(check: ForkCheck, model: string): string {
  const said = `About ${check.estimate.toLocaleString("en-US")} tokens; ${model} holds ${check.room.toLocaleString("en-US")}.`;
  return check.leave_out === null ? `${said} Fork from an earlier message instead.` : `${said} Fork from an earlier message, or:`;
}

export function forkLeaveOutText(leave: { left_out: number; kept: number }): string {
  const oldest = leave.left_out === 1 ? "the oldest exchange stays shown but isn't sent" : `the oldest ${leave.left_out} exchanges stay shown but aren't sent`;
  const newest = leave.kept === 1 ? "only the newest is" : `the newest ${leave.kept} are`;
  return `${oldest}; ${newest}.`;
}

export function forkedFromText(number: number | null, title: string): string {
  return number === null ? `Copied from “${title}”` : `Copied from chat #${number} “${title}”`;
}

export function forkMailText(number: number | null): string {
  return number === null
    ? "Mail sent before this point stays with the chat it was copied from."
    : `Mail sent before this point stays with chat #${number}.`;
}
