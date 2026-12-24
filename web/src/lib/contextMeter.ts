/* Pure helpers behind the context meter and the Compact action: token
 * formatting, the used/room arithmetic, the colour band, and the reason the
 * Compact action is disabled right now — the locally known reasons plus
 * the server's own plan (its 422 is still handled). No DOM, no fetch —
 * unit-testable in isolation. The wire
 * shapes are typed structurally here rather than imported, so this module
 * depends on the detail's fields, not on api.ts's names for them. */

/* GET /api/conversations/{id} → `context`. `measured` is the engine's
 * prompt_tokens for the latest assistant reply's request — the count of THAT
 * payload — null when no usage arrived or a compaction since made it stale.
 * `added_estimate` is the server's chars/4 estimate of what the next payload
 * carries beyond `measured` (the latest reply itself when measured is set,
 * else the whole would-be payload). */
export interface MeterContext {
  context_length: number;
  max_output_tokens: number;
  /* What every server gate holds back — the one cap plus the clamp
   * margin. The meter's room is the gate's room, by construction. */
  reserved: number;
  measured: number | null;
  added_estimate: number;
  source: "usage" | "estimate";
}

export type MeterBand = "neutral" | "amber" | "red";

/* The meter turns amber from this fraction of the room; red is "the next
 * turn would not fit" (used above room), independent of the fraction. */
export const AMBER_FRACTION = 0.8;

function trimZero(text: string): string {
  return text.endsWith(".0") ? text.slice(0, -2) : text;
}

/* "12.4k" formatting — sendFailure.ts re-exports it as formatTokenCount, so
 * the meter and the overflow notice share one formatter: plain below a
 * thousand, one decimal in k up to 100k ("12k", "12.4k"), none above it
 * ("118k"), M from a million; "?" for a count that is not a number. */
export function formatK(tokens: number): string {
  if (!Number.isFinite(tokens)) return "?";
  const n = Math.max(0, Math.round(tokens));
  if (n < 1000) return String(n);
  const million = n >= 1_000_000;
  const scaled = million ? n / 1_000_000 : n / 1000;
  return `${trimZero(scaled.toFixed(scaled >= 100 ? 0 : 1))}${million ? "M" : "k"}`;
}

/* ceil(chars / 4), rounded up here; the server floors the whole payload
 * (upstream.est_prompt_tokens), so the meter can read one token high. */
export function draftTokens(chars: number): number {
  return Math.ceil(Math.max(0, chars) / 4);
}

export interface MeterFigures {
  measured: number | null;
  /* Everything estimated on top of `measured`: the server's added_estimate,
   * the draft, any extra the caller charges (composer attachments), and the
   * notes from other chats waiting to go with the next message. */
  added: number;
  /* The parts of `added`, kept apart for the title: the latest reply
   * itself (the server's added_estimate), the draft, the composer's
   * attachments, the waiting notes (the detail's waiting_mail_estimate). */
  replyEstimate: number;
  draftEstimate: number;
  attachmentEstimate: number;
  mailEstimate: number;
  used: number;
  room: number;
  source: "usage" | "estimate";
}

/* used = (measured ?? 0) + added_estimate + ceil(draftChars/4) + extra
 * + mail; room = context_length − reserved — the server's own reservation (M5.2:
 * the one cap plus its clamp margin), the same line the send gate refuses
 * on and the compaction gate fits against. A meter that re-derived the
 * reservation itself once disagreed with the gate by the difference between
 * two caps — several thousand tokens on a typical row. */
export function meterFigures(
  context: MeterContext,
  draftChars: number,
  extraTokens = 0,
  mailTokens = 0,
): MeterFigures {
  const draftEstimate = draftTokens(draftChars);
  const attachmentEstimate = Math.max(0, extraTokens);
  const mailEstimate = Number.isFinite(mailTokens) ? Math.max(0, mailTokens) : 0;
  const added = context.added_estimate + draftEstimate + attachmentEstimate + mailEstimate;
  const measured = context.measured;
  return {
    measured,
    added,
    replyEstimate: context.added_estimate,
    draftEstimate,
    attachmentEstimate,
    mailEstimate,
    used: (measured ?? 0) + added,
    room: Math.max(context.context_length - context.reserved, 0),
    source: context.source,
  };
}

/* `used` already includes the draft, so "above room" is exactly "the next
 * turn would not fit" — since M5.2 the gate's own verdict, not a client
 * guess. A room of 0 survives only when the reservation covers the whole
 * window — a row on which the server refuses every send — so it stays red. */
export function meterBand(used: number, room: number): MeterBand {
  if (room <= 0 || used > room) return "red";
  if (used >= room * AMBER_FRACTION) return "amber";
  return "neutral";
}

/* The visible number: the rounded total in use against the room, unit
 * named ("12.4k / 127k tokens"). The split and its sources are the title's
 * job; the strip stays one glance wide. */
export function meterLabel(figures: MeterFigures): string {
  return `${formatK(figures.used)} / ${formatK(figures.room)} tokens`;
}

/* The meter's part for what waits to go with the next message. */
const MAIL_PART = "the messages from other chats waiting here";

/* The exact figures and their sources, for the title / the menu's detail
 * line. Leads with the model's own count, then names each estimated part:
 * the latest reply (its tokens are not in its own prompt count, so it is
 * re-estimated from its text — only prompt_tokens is stored, and the
 * engine's completion count includes reasoning tokens a non-replaying row
 * never resends), then the draft and any attachments waiting to go, then
 * the notes from other chats that would go with them. */
export function meterTitle(figures: MeterFigures): string {
  const used = figures.used.toLocaleString();
  const room = figures.room.toLocaleString();
  if (figures.source === "usage" && figures.measured !== null) {
    const pending = figures.draftEstimate + figures.attachmentEstimate;
    const what =
      figures.draftEstimate > 0 && figures.attachmentEstimate > 0
        ? "your draft and attachments"
        : figures.attachmentEstimate > 0
          ? "your attachments"
          : "your draft";
    const parts: string[] = [];
    if (figures.replyEstimate > 0) parts.push(`${figures.replyEstimate.toLocaleString()} for that response`);
    if (pending > 0) parts.push(`${pending.toLocaleString()} for ${what}`);
    if (figures.mailEstimate > 0) parts.push(`${figures.mailEstimate.toLocaleString()} for ${MAIL_PART}`);
    const listed = parts.length > 1 ? `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}` : parts[0];
    const estimated = parts.length > 0 ? `, plus an estimated ${listed}` : "";
    return (
      `${figures.measured.toLocaleString()} tokens based on the model's count at its last response` +
      `${estimated}. Roughly ${used} of ${room}.`
    );
  }
  const mail = figures.mailEstimate > 0 ? `, ${figures.mailEstimate.toLocaleString()} of it for ${MAIL_PART}` : "";
  return `Not yet counted by the model. Roughly ${used} of ${room}, estimated${mail}.`;
}

/* GET /api/conversations/{id} → `compact`: the server's plan. */
export interface MeterCompactPlan {
  kept_exchanges: number | null;
  blocked: "too_short" | "unchanged" | "no_room" | null;
}

export const COMPACT_BLOCKED = {
  compacting: "Already compacting.",
  generating: "Wait for the current response to finish.",
  unavailable: "The model is unavailable.",
  tooShort: "Nothing to compact yet — the last two exchanges stay as they are.",
  unchanged: "Nothing new to compact — everything before the last two exchanges is already summarized.",
  noRoom: "Cannot compact in one pass — no way of splitting this conversation leaves room for a summary in this model's context.",
} as const;

/* Why the Compact item is disabled right now, or null when it may run. The
 * reasons known locally come first; the rest is the server's plan (M5.3:
 * the cutoff ladder lives server-side, where the payload sizes are — the
 * client no longer mirrors the rule). A plan of null (no model row) reads
 * as unavailable. The server re-plans on the request, so a stale plan can
 * still meet its 422 — the caller handles that too. */
export function compactDisabledReason(input: {
  generating: boolean;
  compacting: boolean;
  unavailable: boolean;
  plan: MeterCompactPlan | null;
}): string | null {
  if (input.generating) {
    return input.compacting ? COMPACT_BLOCKED.compacting : COMPACT_BLOCKED.generating;
  }
  if (input.unavailable || input.plan === null) return COMPACT_BLOCKED.unavailable;
  switch (input.plan.blocked) {
    case "too_short":
      return COMPACT_BLOCKED.tooShort;
    case "unchanged":
      return COMPACT_BLOCKED.unchanged;
    case "no_room":
      return COMPACT_BLOCKED.noRoom;
    default:
      return null;
  }
}

/* The confirmation a non-default rung needs: keeping fewer than the
 * last two exchanges verbatim is a bigger loss of recent precision, so the
 * menu says what will happen and asks again. Null for the normal rung. */
export function compactConfirmText(plan: MeterCompactPlan | null): string | null {
  if (plan === null || plan.blocked !== null || plan.kept_exchanges === null) return null;
  if (plan.kept_exchanges >= 2) return null;
  return plan.kept_exchanges === 1
    ? "The conversation is too full to keep the last two exchanges as they are: everything but the latest exchange will be summarized."
    : "The conversation is too full to keep any recent exchange as it is: everything, the latest exchange included, will be summarized.";
}

/* The red band's one line: the meter's colour nudges, and this says
 * what the nudge means — the next turn will be refused, and Compact is the
 * remedy — rather than leaving the user to infer it. */
export const RED_ADVICE = "The next message would not fit — compact older messages first.";

/* Red only because of the waiting messages: the message itself fits (they
 * never block a send; what doesn't fit keeps waiting). */
export const MAIL_RED_ADVICE =
  "The messages from other chats waiting here would not all fit with the next message — compact older messages, or use Don't send.";

/* The red band's line for these figures. */
export function redAdvice(figures: MeterFigures): string {
  return figures.used - figures.mailEstimate <= figures.room && figures.room > 0 ? MAIL_RED_ADVICE : RED_ADVICE;
}
