/* A reply's proposed file changes as the client words them (pure: no DOM,
 * no fetch): a proposal's line, why it was proposed, why one can't be
 * applied and what to do, an apply's refusal, the changed-since question,
 * Apply all's label, its list and the report of where it stopped. */

import type { Message, ProposalRef, ProposalRefusal, ProposalWhyNot } from "./api";
import { revealedString } from "./invisible";
import type { StepGroup } from "./turns";
import { isWriteTool } from "./writeCalls";

/* What a proposal would do, before its path: "Edit notes/plan.md". A
 * write's word is fixed when it was proposed (`new_file`), so it reads the
 * same once applied. */
export function proposalVerb(proposal: Pick<ProposalRef, "action" | "new_file">): string {
  if (proposal.action === "edit") return "Edit";
  if (proposal.action === "append") return "Add to";
  return proposal.new_file === true ? "Create" : "Rewrite";
}

/* The rows of a turn that proposed changes, in the order made. */
export function turnProposals(steps: readonly StepGroup[]): Array<{ row: Message; proposal: ProposalRef }> {
  const out: Array<{ row: Message; proposal: ProposalRef }> = [];
  for (const step of steps) {
    for (const row of step.results) {
      if (isProposal(row.proposal)) out.push({ row, proposal: row.proposal });
    }
  }
  return out;
}

/* Under a fork's copy of a proposal, which never applies there. */
export const COPIED_TEXT = "Copied from another chat — apply it there.";

/* A well-formed proposal ref, so a malformed one never draws an Apply. */
export function isProposal(value: unknown): value is ProposalRef {
  if (typeof value !== "object" || value === null) return false;
  const ref = value as Record<string, unknown>;
  return typeof ref.id === "string" && typeof ref.path === "string" && typeof ref.action === "string";
}

/* A write the reply had proposed already (the row's `proposal_duplicate`):
 * no second proposal, and not a failure. */
export function isRepeatedProposal(row: Pick<Message, "tool_name" | "proposal" | "proposal_duplicate">): boolean {
  return row.proposal_duplicate === true && !isProposal(row.proposal) && isWriteTool(row.tool_name);
}

/* Why a reply proposed changes instead of making them, by the proposal's
 * `reason`; null for one with none. */
export function proposalReasonText(reason: string | null | undefined): string | null {
  if (reason === "carried") return "This reply carried messages from other chats.";
  if (reason === "context") return "This chat has received messages from other chats.";
  return null;
}

const AGAIN = "Ask for the change again if you still want it.";

/* Why a proposal can't be applied, and what to do; null for one that
 * can. `applied` is said by the line's own state. Worded as the file is
 * now: a proposal may never have fitted it. */
export function whyNotText(why: ProposalWhyNot | string | null | undefined, path: string): string | null {
  switch (why) {
    case null:
    case undefined:
    case "applied":
      return null;
    case "edit_no_match":
      return `Can't be applied: the text this edit replaces isn't in ${path} as it is now, or is there more than once. ${AGAIN}`;
    case "turn_running":
      return "This reply is still running. Apply once it has finished.";
    case "bad_arguments":
      return `Can't be applied: this change to ${path} couldn't be read back. ${AGAIN}`;
    case "gone":
      return `Can't be applied: there's no ${path} in the project. ${AGAIN}`;
    case "not_text":
      return `Can't be applied: ${path} isn't a text file. ${AGAIN}`;
    case "path":
      return `Can't be applied: ${path} can't be written there. ${AGAIN}`;
    case "too_large":
      return `Can't be applied: ${path} is, or would become, larger than models may change. Ask for a smaller change.`;
    case "no_change":
      return `Nothing to apply: ${path} already reads as this change would leave it.`;
    default:
      return `Can't be applied now. ${AGAIN}`;
  }
}

/* A proposal the server can't show against the file as it is now: not
 * offered, since nothing could be inspected. */
export function unshownText(path: string): string {
  return `This change can't be shown against ${path} as it is now, so it isn't offered here. ${AGAIN}`;
}

const FINAL: ReadonlySet<string> = new Set(["edit_no_match", "bad_arguments", "gone", "not_text", "path", "too_large", "no_change"]);

/* A why-not after which Apply can't succeed while the files stay as they are. */
export function isFinal(why: ProposalWhyNot | string | null | undefined): boolean {
  return typeof why === "string" && FINAL.has(why);
}

/* The question before a write over a file changed since it was proposed,
 * or (`gone`) whose file is no longer at its path. Plain text for the
 * browser's own dialog, so hidden characters are written as markers. */
export function changedSinceQuestion(path: string, gone = false): string {
  const shown = revealedString(path);
  return gone
    ? `${shown} has been moved or deleted since this was proposed. Apply anyway, as a new file?`
    : `${shown} has changed since this was proposed. Apply anyway?`;
}

/* Said in the change's view: what it compares against. */
export function changedSinceNote(path: string, gone = false): string {
  return gone
    ? `${path} has been moved or deleted since this was proposed: applying it makes a new file there.`
    : `${path} has changed since this was proposed: this shows the change against it as it is now.`;
}

/* A fetched proposal's file was there when proposed and is gone from its
 * path now. */
export function goneSince(proposal: { changed_since: boolean; new_file: boolean; current: unknown }): boolean {
  return proposal.changed_since && !proposal.new_file && proposal.current === null;
}

const LIMIT_WORDS: Record<string, string> = {
  quota: "your storage is full. Free some space in Files, then apply it again.",
  too_many: "the project's files are at their limit. Delete some files or older versions, then apply it again.",
  too_many_entries: "the project's files are at their limit. Delete some files, then apply it again.",
  too_many_versions: "the file has as many versions as it may. Delete some older versions, then apply it again.",
  low_disk: "the server is low on disk space. Try again later.",
  too_large: "the file would be larger than a project file may be. Ask for a smaller change.",
  busy: "the server was busy. Try again in a moment.",
};

const PATH_CODES = new Set(["path", "invalid_name", "too_deep", "is_folder", "through_file", "kind_conflict", "name_taken"]);

/* A refused apply (proposalRefusalOf), in words that say what to do. The
 * why-nots, and changed_since before it is confirmed, are worded by the
 * caller. */
export function refusalText(refusal: Pick<ProposalRefusal, "status" | "error" | "message"> | null, path: string): string {
  if (refusal === null) return "Couldn't apply this change: network error. Try again.";
  if (refusal.status === 404) return "This proposed change is gone: its reply was taken back.";
  const code = refusal.error ?? "";
  if (code === "bad_arguments") return `Not applied: this change to ${path} couldn't be read back. ${AGAIN}`;
  if (code === "changed_since") {
    return `Not applied: ${path} kept changing while this was being applied. Look at it as it is now, then apply again if you still want this.`;
  }
  if (refusal.message !== null) return `Not applied. ${refusal.message}`;
  const limit = LIMIT_WORDS[code];
  if (limit !== undefined) return `Not applied: ${limit}`;
  if (PATH_CODES.has(code)) return `Not applied: ${path} can't be written there. ${AGAIN}`;
  return `Couldn't apply this change (HTTP ${refusal.status}). Try again.`;
}

/* The clause a stop names, after "Stopped at <path>: ". */
function stopClause(error: string, message: string | null): string {
  switch (error) {
    case "edit_no_match":
      return "the text this edit replaces isn't in the file as it is now, or is there more than once.";
    case "gone":
    case "not_found":
      return "there's no such file in the project.";
    case "not_text":
      return "it isn't a text file.";
    case "path":
      return "it can't be written there.";
    case "too_large":
      return "it is, or would become, larger than models may change. Ask for a smaller change.";
    case "no_change":
      return "applying it would leave the file as it is.";
    case "turn_running":
      return "the reply is still running. Apply once it has finished.";
    case "changed_since":
    case "declined":
      return "it has changed since this was proposed, and you chose not to apply over it.";
    case "declined_gone":
      return "it has been moved or deleted since this was proposed, and you chose not to make it again.";
    case "bad_arguments":
      return "this change couldn't be read back.";
    case "network":
      return "a network error stopped it. Try again.";
    case "missing":
      return "it is gone: its reply was taken back.";
    default: {
      const limit = LIMIT_WORDS[error];
      if (limit !== undefined) return limit;
      if (PATH_CODES.has(error)) return "it can't be written there.";
      if (message !== null) return message;
      return "it couldn't be applied.";
    }
  }
}

export interface ApplyAllReport {
  applied: number;
  /* Passed over: applied already, elsewhere. */
  already?: number;
  /* Passed over: would change nothing. */
  unchanged?: number;
  total: number;
  stopped: { path: string; error: string; message: string | null } | null;
}

/* The callout's title. `open`: the proposals that can still be applied
 * (not applied, and no final why-not). While none is applied and any is
 * open, that nothing changed yet; once one is applied, how many are still
 * open; with none open, only what it proposed. */
export function proposedTitle(total: number, applied: number, open: number): string {
  const what = total === 1 ? "this reply proposed a file change" : `this reply proposed ${total} file changes`;
  const sentence = `${what.charAt(0).toUpperCase()}${what.slice(1)}`;
  if (open <= 0) return sentence;
  return applied > 0 ? `${sentence} · ${open} not applied yet` : `Not changed yet: ${what}`;
}

/* The line under a reply with proposals still open: while none is applied,
 * that nothing was changed by the reply; and which still wait, counted when
 * not all of them do. Empty once none is open. */
export function unappliedLine(total: number, applied: number, open: number): string {
  if (open <= 0) return "";
  const waiting =
    open >= total
      ? "Its proposed changes are above, waiting for you to apply them."
      : open === 1
        ? "1 of its proposed changes is above, waiting for you to apply it."
        : `${open} of its proposed changes are above, waiting for you to apply them.`;
  return applied > 0 ? waiting : `Nothing was changed by this reply. ${waiting}`;
}

/* Apply all's button, worded with the count. */
export function applyAllLabel(open: number): string {
  return `Apply all ${open} changes`;
}

/* The button under Apply all's list: the ones it would apply. */
export function applyChosenLabel(count: number): string {
  return count === 1 ? "Apply 1 change" : `Apply ${count} changes`;
}

/* A listed change's size in lines (diff.diffStat), or why it wasn't
 * counted. */
export type ProposalStat =
  | { kind: "lines"; added: number; removed: number }
  | { kind: "same" | "line_endings" | "too_many" | "too_large" };

/* A listed change's size: what is shown, and what is read out. */
export function statText(stat: ProposalStat): { shown: string; said: string } {
  switch (stat.kind) {
    case "lines": {
      const lines = stat.added === 1 ? "1 line" : `${stat.added.toLocaleString("en-US")} lines`;
      return {
        shown: `+${stat.added.toLocaleString("en-US")} −${stat.removed.toLocaleString("en-US")}`,
        said: `${lines} added, ${stat.removed.toLocaleString("en-US")} removed`,
      };
    }
    case "same":
      return { shown: "no change", said: "no change" };
    case "line_endings":
      return { shown: "only line endings", said: "only line endings" };
    case "too_many":
      return { shown: "too many changes to count", said: "too many changes to count" };
    case "too_large":
      return { shown: "too large to compare", said: "too large to compare" };
  }
}

/* What Apply all did: all of them, or how far it got, where it stopped
 * and why, and that the ones after can still be applied one at a time.
 * One applied already elsewhere, or one that would change nothing, is
 * passed over and said. */
export function applyAllReportText(report: ApplyAllReport): string {
  const { applied, total, stopped } = report;
  const already = report.already ?? 0;
  const unchanged = report.unchanged ?? 0;
  const passedText =
    (already === 0 ? "" : already === 1 ? " 1 was applied already." : ` ${already} were applied already.`) +
    (unchanged === 0 ? "" : unchanged === 1 ? " 1 would change nothing." : ` ${unchanged} would change nothing.`);
  if (stopped === null) {
    if (applied === 0 && already > 0 && unchanged === 0) {
      return already === 1 ? "Nothing more to apply: it was applied already." : `Nothing more to apply: all ${already} were applied already.`;
    }
    if (applied === 0 && unchanged > 0 && already === 0) {
      return unchanged === 1 ? "Nothing to apply: it would change nothing." : `Nothing to apply: all ${unchanged} would change nothing.`;
    }
    if (applied === 0 && already + unchanged > 0) return `Nothing more to apply.${passedText}`;
    return (applied === 1 ? "Applied 1 change." : `Applied ${applied} changes.`) + passedText;
  }
  const done = (applied === 0 ? "Nothing was applied." : `Applied ${applied} of ${total}.`) + passedText;
  const after = total - applied - already - unchanged - 1;
  const rest =
    after <= 0
      ? ""
      : after === 1
        ? " The one after it can still be applied on its own."
        : ` The ${after} after it can still be applied one at a time.`;
  return `${done} Stopped at ${stopped.path}: ${stopClause(stopped.error, stopped.message)}${rest}`;
}
