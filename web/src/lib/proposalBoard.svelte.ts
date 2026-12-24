/* One chat's proposed file changes in flight, shared by every place a
 * proposal is drawn (its chip, the callout at the top of its reply, its
 * change's view), so an Apply anywhere shows everywhere: which are being
 * applied, what each is known to be since the transcript was read (applied,
 * or why it can't be, until a fetch or an apply changes that), and Apply
 * all's report per reply. Applying asks before a write over a file changed
 * since it was proposed, or an append whose file is gone, then sends it
 * again with confirm_changed. Apply all applies exactly the ones the person
 * chose from its list, one at a time in order, asking the same at each,
 * passes over one applied elsewhere meanwhile or one that would change
 * nothing, and stops at the first that can't apply. A refusal is kept as
 * words that say what to do. */

import {
  api,
  isProjectModeOff,
  proposalRefusalOf,
  type Proposal,
  type ProposalRef,
  type ProposalRefusal,
  type ProposalWhyNot,
  type ToolChange,
} from "./api";
import {
  applyAllReportText,
  changedSinceQuestion,
  isFinal,
  refusalText,
  whyNotText,
  type ApplyAllReport,
} from "./proposals";

/* A proposal applied: its version, and the file it is of. */
export interface AppliedRef {
  version_id: string;
  number: number;
  file_id: string | null;
}

/* What is known of a proposal beyond its row: why it can't be applied
 * (final, or the reply still running), or an apply's refusal. */
export type ProposalNote = { kind: "why_not"; why: ProposalWhyNot; text: string } | { kind: "error"; text: string };

export interface ProposalHooks {
  conversationId: () => string;
  /* Applied: the row is patched at once (`change` null when the answer had
   * none). */
  onapplied: (rowId: string, applied: AppliedRef, change: ToolChange | null) => void;
  /* Read the transcript again: after applying, or when it no longer
   * matches (taken back, applied elsewhere, the reply still running). */
  onrefresh: () => void;
  /* The question asked before a write over a changed file, or an append
   * over a gone one. */
  ask?: (question: string) => boolean;
}

export type ApplyOutcome = "applied" | "declined" | "refused" | "busy" | "off";

const WHY_NOTS: ReadonlySet<string> = new Set([
  "edit_no_match",
  "turn_running",
  "bad_arguments",
  "gone",
  "not_text",
  "path",
  "too_large",
  "no_change",
]);
/* An apply's refusal code as the GET words it. */
const AS_WHY_NOT: Readonly<Record<string, ProposalWhyNot>> = { not_found: "gone", is_folder: "path" };

function whyNotOf(error: string | null): ProposalWhyNot | null {
  if (error === null) return null;
  return AS_WHY_NOT[error] ?? (WHY_NOTS.has(error) ? (error as ProposalWhyNot) : null);
}

/* A refusal as the code Apply all's report words. */
function stopCode(refusal: ProposalRefusal | null): string {
  if (refusal === null) return "network";
  if (refusal.status === 404) return "missing";
  return whyNotOf(refusal.error) ?? refusal.error ?? "refused";
}

export class ProposalBoard {
  busy = $state<Record<string, true>>({});
  /* The reply whose proposals Apply all is applying. */
  applyingAll = $state<string | null>(null);
  notes = $state<Record<string, ProposalNote>>({});
  applied = $state<Record<string, AppliedRef>>({});
  reports = $state<Record<string, string>>({});
  #hooks: ProposalHooks;
  /* The last refusal an apply met, by proposal, for Apply all's report. */
  #refused = new Map<string, ProposalRefusal | null>();
  /* Proposals read by `check` since what was known of them last changed,
   * and those being read. */
  #checked = new Set<string>();
  #checking = new Set<string>();

  constructor(hooks: ProposalHooks) {
    this.#hooks = hooks;
  }

  #ask(question: string): boolean {
    return (this.#hooks.ask ?? ((text: string) => confirm(text)))(question);
  }

  isBusy(id: string): boolean {
    return this.busy[id] === true;
  }

  /* The proposal's applied version: its row's, else one applied here. */
  appliedOf(ref: ProposalRef, change: ToolChange | null = null): AppliedRef | null {
    if (ref.applied !== null && ref.applied !== undefined) {
      return { ...ref.applied, file_id: change?.file_id ?? this.applied[ref.id]?.file_id ?? ref.file_id };
    }
    return this.applied[ref.id] ?? null;
  }

  /* Apply can't succeed: applied, or a final why-not. */
  closed(ref: ProposalRef, change: ToolChange | null = null): boolean {
    if (this.appliedOf(ref, change) !== null) return true;
    const note = this.notes[ref.id];
    return note?.kind === "why_not" && isFinal(note.why);
  }

  /* What a fetched proposal says, kept for every place it is drawn: a
   * why-not learnt earlier goes once the file no longer bears it out. */
  learn(proposal: Proposal): void {
    if (proposal.applied !== null && proposal.applied !== undefined) {
      this.applied[proposal.id] = { ...proposal.applied, file_id: proposal.file_id };
      delete this.notes[proposal.id];
    } else if (isFinal(proposal.why_not)) {
      this.#whyNot(proposal.id, proposal.why_not as ProposalWhyNot, proposal.path);
    } else if (this.notes[proposal.id]?.kind === "why_not") {
      delete this.notes[proposal.id];
    }
  }

  /* Read the open proposals among `refs` that haven't been read since what
   * was known of them changed, one at a time, so one that can't apply (one
   * that would change nothing, say) isn't counted as waiting until it is
   * clicked. A reply still running is read again once it has landed. */
  async check(refs: readonly ProposalRef[]): Promise<void> {
    for (const ref of refs) {
      if (this.#checked.has(ref.id) || this.#checking.has(ref.id) || this.closed(ref)) continue;
      this.#checking.add(ref.id);
      try {
        const found = await api.proposals.get(this.#hooks.conversationId(), ref.id);
        if (found.why_not !== "turn_running") this.#checked.add(ref.id);
        if (!this.isBusy(ref.id)) this.learn(found);
      } catch {
        this.#checked.add(ref.id);
      } finally {
        this.#checking.delete(ref.id);
      }
    }
  }

  /* The reply has landed: its running notes go. */
  landed(): void {
    for (const [id, note] of Object.entries(this.notes)) {
      if (note.kind === "why_not" && note.why === "turn_running") delete this.notes[id];
    }
  }

  #whyNot(id: string, why: ProposalWhyNot, path: string): void {
    this.notes[id] = { kind: "why_not", why, text: whyNotText(why, path) ?? "" };
  }

  #done(ref: ProposalRef, change: ToolChange | null, proposal: Proposal | null): boolean {
    const version =
      proposal?.applied ?? (change === null ? null : { version_id: change.version_id, number: change.number });
    if (version === null || version === undefined) return false;
    const applied = { version_id: version.version_id, number: version.number, file_id: change?.file_id ?? proposal?.file_id ?? ref.file_id };
    this.applied[ref.id] = applied;
    /* A file changed: what was known of the others may no longer hold. */
    for (const [id, note] of Object.entries(this.notes)) {
      if (id === ref.id || (note.kind === "why_not" && isFinal(note.why))) delete this.notes[id];
    }
    this.#checked.clear();
    this.#hooks.onapplied(ref.id, applied, change);
    return true;
  }

  /* Applied elsewhere meanwhile: its version from the server. */
  async #alreadyApplied(ref: ProposalRef): Promise<void> {
    try {
      const proposal = await api.proposals.get(this.#hooks.conversationId(), ref.id);
      if (!this.#done(ref, null, proposal)) this.learn(proposal);
    } catch {
      this.notes[ref.id] = { kind: "error", text: "Already applied." };
    }
  }

  /* One proposal. */
  async apply(ref: ProposalRef): Promise<ApplyOutcome> {
    if (this.isBusy(ref.id) || this.applyingAll !== null) return "busy";
    this.busy[ref.id] = true;
    let outcome: ApplyOutcome;
    try {
      outcome = await this.#applyOne(ref, false);
    } finally {
      delete this.busy[ref.id];
    }
    if (outcome === "applied" || outcome === "refused") this.#hooks.onrefresh();
    return outcome;
  }

  async #applyOne(ref: ProposalRef, confirmed: boolean): Promise<ApplyOutcome> {
    let confirm = confirmed;
    this.#refused.delete(ref.id);
    if (!this.closed(ref)) delete this.notes[ref.id];
    for (;;) {
      try {
        const result = await api.proposals.apply(
          this.#hooks.conversationId(),
          ref.id,
          confirm ? { confirm_changed: true } : {},
        );
        this.#done(ref, result.change ?? null, result.proposal ?? null);
        return "applied";
      } catch (cause) {
        if (isProjectModeOff(cause)) return "off";
        const refusal = proposalRefusalOf(cause);
        this.#refused.set(ref.id, refusal);
        const error = refusal !== null && refusal.status !== 404 ? refusal.error : null;
        if (error === "changed_since" && !confirm) {
          if (!this.#ask(changedSinceQuestion(ref.path, refusal?.gone === true))) return "declined";
          confirm = true;
          continue;
        }
        const why = whyNotOf(error);
        if (error === "applied") {
          await this.#alreadyApplied(ref);
        } else if (why !== null) {
          this.#whyNot(ref.id, why, ref.path);
        } else {
          this.notes[ref.id] = { kind: "error", text: refusalText(refusal, ref.path) };
        }
        return "refused";
      }
    }
  }

  /* The proposals the person chose from Apply all's list (`refs`, in
   * order), one at a time, until one can't apply. */
  async applyAll(turnId: string, refs: readonly ProposalRef[]): Promise<void> {
    if (this.applyingAll !== null || refs.some((ref) => this.isBusy(ref.id))) return;
    const chosen = refs.filter((ref) => this.appliedOf(ref) === null);
    if (chosen.length === 0) return;
    this.applyingAll = turnId;
    delete this.reports[turnId];
    let applied = 0;
    let already = 0;
    let unchanged = 0;
    let stopped: ApplyAllReport["stopped"] = null;
    try {
      for (const ref of chosen) {
        this.busy[ref.id] = true;
        let outcome: ApplyOutcome;
        try {
          outcome = await this.#applyOne(ref, false);
        } finally {
          delete this.busy[ref.id];
        }
        if (outcome === "off") return;
        if (outcome === "applied") {
          applied += 1;
          continue;
        }
        const refusal = this.#refused.get(ref.id) ?? null;
        if (outcome === "refused" && refusal?.status === 409 && refusal.error === "applied") {
          already += 1;
          continue;
        }
        if (outcome === "refused" && refusal?.status === 422 && refusal.error === "no_change") {
          unchanged += 1;
          continue;
        }
        stopped =
          outcome === "declined"
            ? { path: ref.path, error: refusal?.gone === true ? "declined_gone" : "declined", message: null }
            : { path: ref.path, error: stopCode(refusal), message: refusal?.message ?? null };
        break;
      }
      this.reports[turnId] = applyAllReportText({ applied, already, unchanged, total: chosen.length, stopped });
    } finally {
      this.applyingAll = null;
      this.#hooks.onrefresh();
    }
  }
}
