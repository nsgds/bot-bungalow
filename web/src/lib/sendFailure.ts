import {
  ApiError,
  isContextOverflow,
  isImagesOverBudget,
  type AvailabilityReason,
  type ContextOverflowDetail,
  type DroppedAttachment,
  type ImagesOverBudgetDetail,
  type Notice,
  type RevertReport,
} from "./api";
import { baseName, formatSize } from "./attachments";
import { formatK } from "./contextMeter";
import { earlierIn, FILES_PENDING, fileNotice, hasFileReport, joinNotice, partsText, type NoticePart } from "./fileNotice";
import { MAIL_UNAVAILABLE_NOTICE, mailDoesNotFit, relayedEndReason, REQUEST_UNAVAILABLE_NOTICE } from "./mailNotices";

/* The send route's upstream-failure shape — the 502 body and the stream's
 * `error` frame carry the same fields: `error` names the failure class,
 * `status` the upstream HTTP status of an `upstream_rejected`, and
 * `code` the router's error code from that body when it had one
 * ("model_not_running", "upstream_timeout", "upstream_error"), else null. */
interface UpstreamFailure {
  error?: string;
  status?: number | null;
  code?: string | null;
}

const DEFINITIVE_REASONS: ReadonlySet<string> = new Set<AvailabilityReason>([
  "endpoint_unreachable",
  "model_not_listed",
  "model_disabled",
  "endpoint_removed",
]);

/* The notice for a model that was REACHED but did not answer in time — a 504
 * or 502 from the router, or a read timeout on our side. An established
 * connection is proof the model is running, so "start it" would be the wrong
 * advice, and no banner flips on it. */
export const REACHED_BUT_SLOW = "the model was reached but did not answer in time — try again";

/* The availability rule, M4 (mirroring the router's down-vs-slow split): a
 * DEFINITIVE failure flips the banner — a connect error
 * (`upstream_unreachable`), a 404, a 503 (with the router's
 * `model_not_running` code it means "never connected": the model is not
 * started, so `model_not_listed`; without the code the endpoint itself is
 * the suspect) — while a 504, a 502 or a read timeout (`upstream_timeout`)
 * says nothing about availability, and neither does any other status (a
 * 400, a 500). */
function reasonFromUpstreamFailure(failure: UpstreamFailure): AvailabilityReason | null {
  switch (failure.error) {
    case "upstream_unreachable":
      return "endpoint_unreachable";
    case "upstream_rejected":
      if (failure.status === 404) return "endpoint_unreachable";
      if (failure.status === 503) {
        return failure.code === "model_not_running" ? "model_not_listed" : "endpoint_unreachable";
      }
      return null;
    default:
      /* `upstream_timeout`, and whatever a later server adds. */
      return null;
  }
}

function reachedButSlow(failure: UpstreamFailure): boolean {
  return (
    failure.error === "upstream_timeout" ||
    (failure.error === "upstream_rejected" && (failure.status === 504 || failure.status === 502))
  );
}

/* Returns the banner reason a failed send proves, or null when the failure
 * says nothing about availability (a 400, a 504, a timeout after connecting). */
export function unavailableReasonFromSendError(cause: unknown): AvailabilityReason | null {
  if (!(cause instanceof ApiError)) return null;
  if (cause.status === 409) {
    const detail = cause.detail as { error?: string; reason?: string } | null;
    if (typeof detail === "object" && detail !== null && detail.error === "model_unavailable") {
      /* The pre-send refusal is raised on a DEFINITIVE answer only, so the
       * reason is one of the three; anything else reads as the endpoint. */
      return DEFINITIVE_REASONS.has(detail.reason ?? "")
        ? (detail.reason as AvailabilityReason)
        : "endpoint_unreachable";
    }
    return null;
  }
  if (cause.status === 502) {
    return reasonFromUpstreamFailure((cause.body ?? {}) as UpstreamFailure);
  }
  return null;
}

/* The streaming twin of the 502 mapping above: an `error` frame carries the
 * same error/status/code fields, arriving mid-stream instead of as an HTTP
 * status. */
export function unavailableReasonFromStreamError(
  event: UpstreamFailure & { error: string },
): AvailabilityReason | null {
  return reasonFromUpstreamFailure(event);
}

/* The ends a tool turn can come to besides an upstream failure: each
 * removes the whole turn and returns the message to the composer. */
const TURN_END_CODES: ReadonlySet<string> = new Set([
  "step_limit",
  "loop_guard",
  "out_of_room",
  "tool_call_cut_off",
]);

export function isTurnEnd(code: string | undefined): boolean {
  return code !== undefined && TURN_END_CODES.has(code);
}

/* " after 3 steps", " after 1 step", or nothing before the first step. */
export function afterSteps(steps: number | null | undefined): string {
  if (typeof steps !== "number" || steps <= 0) return "";
  return steps === 1 ? " after 1 step" : ` after ${steps} steps`;
}

const BACK = "Nothing was kept — your message is back in the composer.";
/* BACK once the reply's file changes were reverted: they stay in History,
 * so "nothing was kept" would be untrue. */
const BACK_FILES = "Your message is back in the composer.";

/* Which limit a reply's pictures ran out on: the most one reply may show,
 * or the room one send has for pictures. */
export type PicturesExhausted = "reply_limit" | "byte_room";

/* The server's `pictures_exhausted`; a bare true (an older server) is the
 * send's room. Null when absent or not one of these. */
export function picturesExhaustedOf(value: unknown): PicturesExhausted | null {
  if (value === "reply_limit" || value === "byte_room") return value;
  return value === true ? "byte_room" : null;
}

const PICTURES_ENDED: Record<PicturesExhausted, string> = {
  reply_limit: "this reply had shown the most pictures one reply may",
  byte_room: "this reply had shown as many as one send can carry",
};

export type Repeated = "file_call" | "message" | "list_chats";

/* The server's `relayed_refusals`: the writes kept as proposals; 0 when
 * absent or not a count. */
export function relayedRefusalsOf(value: unknown): number {
  return typeof value === "number" && Number.isInteger(value) && value > 0 ? value : 0;
}

const REPEATED_WORDS: Record<string, string> = {
  file_call: "repeated the same file call",
  message: "repeated the same message",
  list_chats: "listed the chats",
};

export interface TurnEnd {
  error: string;
  steps?: number | null;
  limit?: number | null;
  detail?: string;
  pictures_exhausted?: PicturesExhausted | boolean | null;
  pictures_viewed?: boolean | null;
  only_wrote?: boolean | null;
  /* The loop guard's repeated call: a file call, a message or listing the chats. */
  repeated?: Repeated | null;
  /* Writes kept as proposals. */
  relayed_refusals?: number | null;
  files?: RevertReport | null;
  files_pending?: boolean | null;
}

/* A tool turn's early end, worded as what happened (no "Send failed"), in
 * parts so the files it names can link. `compact`: Compact could run now,
 * so the room notice suggests it. `pictures_exhausted`: the reply had run
 * out of pictures before it ended (the loop guard or the step limit), so
 * the end is worded by that, never as a repeated call. A step-limit end
 * the server puts down to writes kept as proposals (`relayed_refusals`)
 * names that rule, with no advice; a loop-guard end never does, as those
 * writes aren't counted. When the reply's
 * file changes were reverted, the message sentence drops "Nothing was
 * kept" and what happened to the files follows it, before the advice; when
 * they couldn't be (`files_pending`), the reply is still there and nothing
 * went back to the composer, so that is all it says after what happened. */
export function turnEndParts(end: TurnEnd, compact = false): NoticePart[] {
  const pending = end.files_pending === true;
  const files = fileNotice(pending ? null : end.files);
  const tail = (what: string, advice = "", back = files.length > 0 ? BACK_FILES : BACK): NoticePart[] =>
    pending ? joinNotice(what, FILES_PENDING) : joinNotice(what, back, files, advice);
  const pictures = picturesExhaustedOf(end.pictures_exhausted);
  if (pictures !== null && (end.error === "loop_guard" || end.error === "step_limit")) {
    return tail(
      `Stopped${afterSteps(end.steps)}: the model kept asking to see pictures after ${PICTURES_ENDED[pictures]}.`,
      "Ask about fewer pages at once.",
    );
  }
  const relayed = relayedRefusalsOf(end.relayed_refusals);
  switch (end.error) {
    case "step_limit": {
      const limit = end.limit ?? end.steps;
      const most =
        typeof limit === "number" ? ` after ${limit} steps, the most allowed` : ", the most steps allowed";
      if (relayed > 0) return tail(`Stopped: the reply was still using tools${most}; ${relayedEndReason(relayed)}.`);
      return tail(`Stopped: the reply was still using tools${most}.`, "Try asking for less at once.");
    }
    case "loop_guard": {
      const what = `Stopped: the model ${REPEATED_WORDS[end.repeated ?? "file_call"] ?? REPEATED_WORDS.file_call} 3 times.`;
      return files.length > 0 || pending
        ? tail(what, "Try rephrasing.")
        : joinNotice(what, "Nothing was kept — your message is back in the composer; try rephrasing.");
    }
    case "out_of_room": {
      if (end.only_wrote === true) {
        return tail(`Ran out of room${afterSteps(end.steps)}: what it wrote didn't fit in this chat.`, "Ask for less at once.");
      }
      const read = end.pictures_viewed === true ? "what it read and the pictures it viewed" : "what it read";
      const ask = end.pictures_viewed === true ? "Ask about fewer pages, or a smaller part" : "Ask about a smaller part";
      return tail(
        `Ran out of room${afterSteps(end.steps)}: ${read} didn't fit in this chat.`,
        `${ask} (one folder, or part of a file)${compact ? ", or Compact and send again" : ""}.`,
      );
    }
    case "tool_call_cut_off":
      return tail(`Stopped: a tool call was cut off at the output cap${afterSteps(end.steps)}.`);
    case "project_mode_off":
      return tail(`Stopped${afterSteps(end.steps)}: Project Mode was turned off.`);
    default:
      /* The server's own words already say what happened to the files. */
      if (end.detail !== undefined && end.detail !== "") {
        return pending ? joinNotice(end.detail, FILES_PENDING) : joinNotice(end.detail);
      }
      return tail("Stopped.");
  }
}

export function describeTurnEnd(end: TurnEnd, compact = false): string {
  return partsText(turnEndParts(end, compact));
}

/* The Stop notice, naming the tool steps a stopped reply had taken.
 * `returns`: false for a send that gave the composer nothing back (waiting
 * notes alone, nothing typed or attached). */
export function stoppedNotice(steps: number | null | undefined, returns = true): string {
  return returns ? `Stopped${afterSteps(steps)} — your message is back in the composer.` : `Stopped${afterSteps(steps)}.`;
}

/* The Stop notice with what taking the reply back did to its files; when
 * that couldn't be done the message is still in the transcript, not the
 * composer, and the notice says so instead. */
export function stoppedParts(
  steps: number | null | undefined,
  files: RevertReport | null | undefined,
  pending: boolean | null | undefined,
  returns = true,
): NoticePart[] {
  if (pending === true) return joinNotice(`Stopped${afterSteps(steps)}.`, FILES_PENDING);
  return joinNotice(stoppedNotice(steps, returns), fileNotice(files));
}

/* Any other ending's sentence, then what happened to the reply's files. */
export function withFileParts(
  text: string,
  files: RevertReport | null | undefined,
  pending: boolean | null | undefined,
): NoticePart[] {
  return joinNotice(text, pending === true ? FILES_PENDING : fileNotice(files));
}

/* One sentence per attachment a rollback dropped because its file, or the
 * version it was sent with, was deleted meanwhile. */
export function droppedNotice(dropped: ReadonlyArray<DroppedAttachment> | null | undefined): string {
  return (dropped ?? [])
    .map((item) => {
      const name = `“${baseName(item.filename)}”`;
      return item.why === "version_deleted"
        ? `The version of ${name} you attached was deleted, so it's no longer attached. ` +
            "Attach the current one from project files."
        : `${name} was deleted from the project, so it's no longer attached.`;
    })
    .join(" ");
}

/* A buffered send's refusal that ended a tool turn: the body carries the
 * code (top level, or in an object `detail`) beside `steps`, `limit`,
 * `draft` and `dropped_attachments`. Null for any other failure. */
export interface TurnEndBody {
  error: string;
  steps: number | null;
  limit: number | null;
  draft: string | null;
  dropped_attachments: DroppedAttachment[];
  /* Present when the reply had run out of pictures: on which limit. */
  pictures_exhausted?: PicturesExhausted;
  /* A loop-guard end: what the model repeated. */
  repeated?: Repeated;
  /* Writes kept as proposals. */
  relayed_refusals?: number;
  /* An out_of_room end after the reply's steps had shown pictures. */
  pictures_viewed?: true;
  only_wrote?: true;
  /* What taking the reply back did to its files; absent when nothing. */
  files?: RevertReport;
  /* They couldn't be taken back: the reply stays, the message with it. */
  files_pending?: true;
}

/* A key of the body's top level, else of an object `detail`. */
function picker(cause: ApiError): (key: string) => unknown {
  const asRecord = (value: unknown): Record<string, unknown> =>
    typeof value === "object" && value !== null ? (value as Record<string, unknown>) : {};
  const body = asRecord(cause.body);
  const detail = asRecord(cause.detail);
  return (key) => body[key] ?? detail[key];
}

export function turnEndOf(cause: unknown): TurnEndBody | null {
  if (!(cause instanceof ApiError)) return null;
  const pick = picker(cause);
  const error = pick("error");
  if (typeof error !== "string" || !(isTurnEnd(error) || error === "project_mode_off")) return null;
  const number = (value: unknown): number | null => (typeof value === "number" ? value : null);
  const draft = pick("draft");
  const pictures = picturesExhaustedOf(pick("pictures_exhausted"));
  const relayed = relayedRefusalsOf(pick("relayed_refusals"));
  return {
    error,
    steps: number(pick("steps")),
    limit: number(pick("limit")),
    draft: typeof draft === "string" ? draft : null,
    dropped_attachments: droppedOf(cause),
    ...(pictures === null ? {} : { pictures_exhausted: pictures }),
    ...(pick("pictures_viewed") === true ? { pictures_viewed: true as const } : {}),
    ...(pick("only_wrote") === true ? { only_wrote: true as const } : {}),
    ...(typeof pick("repeated") === "string" ? { repeated: pick("repeated") as Repeated } : {}),
    ...(relayed > 0 ? { relayed_refusals: relayed } : {}),
    ...(filesOf(cause) === null ? {} : { files: filesOf(cause) as RevertReport }),
    ...(filesPendingOf(cause) ? { files_pending: true as const } : {}),
  };
}

/* Dropped attachments a buffered refusal names, whatever its code. */
export function droppedOf(cause: unknown): DroppedAttachment[] {
  if (!(cause instanceof ApiError)) return [];
  const dropped = picker(cause)("dropped_attachments");
  return Array.isArray(dropped) ? (dropped as DroppedAttachment[]) : [];
}

/* What a buffered refusal's rollback did to the reply's files, whatever
 * its code; null when it names none. */
export function filesOf(cause: unknown): RevertReport | null {
  if (!(cause instanceof ApiError)) return null;
  const files = picker(cause)("files");
  return typeof files === "object" && files !== null && hasFileReport(files as RevertReport)
    ? (files as RevertReport)
    : null;
}

/* The refusal's rollback couldn't take the reply's file changes back: the
 * reply and its message are still stored. */
export function filesPendingOf(cause: unknown): boolean {
  return cause instanceof ApiError && picker(cause)("files_pending") === true;
}

/* A refusal after the pre-flight took back an earlier unfinished reply
 * carries that notice in its body's `notices`; null otherwise. */
export function earlierOf(cause: unknown): Notice | null {
  return cause instanceof ApiError ? earlierIn(picker(cause)("notices")) : null;
}

/* 503 {error: "busy"}: the send's pre-flight couldn't take back an earlier
 * unfinished reply just now (or Undo couldn't lock the files). */
export function isBusy(cause: unknown): boolean {
  return cause instanceof ApiError && cause.status === 503 && picker(cause)("error") === "busy";
}

/* 422 {error: "mail_does_not_fit", waiting}: a send of waiting messages
 * alone whose first doesn't fit, or (`answering: true`) one whose
 * question needs more room than there is. The count waiting, or null for
 * any other failure. */
export function mailDoesNotFitOf(cause: unknown): number | null {
  if (!(cause instanceof ApiError) || cause.status !== 422) return null;
  const pick = picker(cause);
  if (pick("error") !== "mail_does_not_fit") return null;
  const waiting = pick("waiting");
  return typeof waiting === "number" && waiting > 0 ? waiting : 1;
}

/* That refusal was for what a question the send answered needs. */
export function mailDoesNotFitAnswering(cause: unknown): boolean {
  return mailDoesNotFitOf(cause) !== null && picker(cause as ApiError)("answering") === true;
}

/* 409 {error: "mail_unavailable"}: the buffered twin of the stream's
 * error — the notes such a send was to carry went meanwhile. */
export function isMailUnavailable(cause: unknown): boolean {
  return cause instanceof ApiError && cause.status === 409 && picker(cause)("error") === "mail_unavailable";
}

/* 409 {error: "request_unavailable"}: a send answering a question that no
 * longer waited — refused before anything was written (the stream's error
 * has the same code). */
export function isRequestUnavailable(cause: unknown): boolean {
  return cause instanceof ApiError && cause.status === 409 && picker(cause)("error") === "request_unavailable";
}

/* The model's server reported an error partway through the reply: the reply
 * was removed like any failed send. When its file changes couldn't be taken
 * back (`files_pending`) the reply and the message stay, so the notice says
 * only what happened and the files' sentence follows. */
export const UPSTREAM_FAILED = "Send failed: the model stopped with an error partway through its reply.";
export const UPSTREAM_FAILED_NOTICE = `${UPSTREAM_FAILED} ${BACK_FILES}`;

function upstreamFailed(pending: boolean): string {
  return pending ? UPSTREAM_FAILED : UPSTREAM_FAILED_NOTICE;
}

export const EARLIER_REPLY_BUSY =
  "This chat's last reply couldn't be taken back just now; try again in a moment.";

export function describeStreamError(
  event: UpstreamFailure & {
    detail: string;
    image_bytes?: number;
    max_image_bytes?: number;
    steps?: number;
    limit?: number;
    pictures_exhausted?: PicturesExhausted | boolean;
    repeated?: Repeated;
    relayed_refusals?: number;
    files_pending?: boolean | null;
  },
): string {
  if (isTurnEnd(event.error)) return describeTurnEnd({ ...event, error: event.error as string });
  if (event.error === "mail_unavailable") return MAIL_UNAVAILABLE_NOTICE;
  if (event.error === "request_unavailable") return REQUEST_UNAVAILABLE_NOTICE;
  if (event.error === "upstream_failed") return upstreamFailed(event.files_pending === true);
  if (event.error === "disk_full") return DISK_FULL;
  const failed = `Send failed${afterSteps(event.steps)}`;
  if (reachedButSlow(event)) return `${failed} — ${REACHED_BUT_SLOW}.`;
  /* M8.10: the budget shrank under a queued send — the route's refusal as
   * a stream event, with the sizes. */
  if (
    event.error === "images_over_budget" &&
    typeof event.image_bytes === "number" &&
    typeof event.max_image_bytes === "number"
  ) {
    return describeImagesOverBudget({
      error: "images_over_budget",
      image_bytes: event.image_bytes,
      max_image_bytes: event.max_image_bytes,
    });
  }
  /* detail is a generic server-side reason; upstream bodies are never relayed. */
  return `${failed} — ${event.detail}.`;
}

/* Token counts as the meter writes them ("8.2k", "12.4k", "128k", "1.5M"):
 * the meter's own formatter, so the notice and the bar cannot disagree. */
export const formatTokenCount = formatK;

/* The send budget's 422 (see ImagesOverBudgetDetail, M8.10) in words: the
 * conversation's stored image bytes against the most one send may carry.
 * Paired with the Compact action like the overflow; never a raw error. */
export function describeImagesOverBudget(detail: ImagesOverBudgetDetail): string {
  return (
    `This conversation carries ${formatSize(detail.image_bytes)} of images, ` +
    `but one send can carry at most ${formatSize(detail.max_image_bytes)}.`
  );
}

/* The fit-check 422 (see ContextOverflowDetail) in words: the would-be
 * prompt against what is left of the window after the output reserve. The
 * caller pairs it with the Compact action; it is never a raw error. */
export function describeContextOverflow(detail: ContextOverflowDetail): string {
  const about = formatTokenCount(detail.estimate);
  const room = formatTokenCount(detail.room);
  return (
    `This conversation is about ${about} tokens with this message, ` +
    `but the model has room for ${room}.`
  );
}

/* The send named a reasoning level the pinned row no longer has —
 * an admin edit or a wizard re-run reclassified the model while this
 * conversation was open. The server refuses rather than substituting
 * silently, so the client must refetch the row's config before the retry can
 * work; nothing was persisted by the refused send. The server's detail is
 * `reasoning_level must be one of: ...`. */
export function isReasoningLevelRejection(cause: unknown): boolean {
  return (
    cause instanceof ApiError &&
    cause.status === 422 &&
    typeof cause.detail === "string" &&
    cause.detail.startsWith("reasoning_level")
  );
}

const DISK_FULL =
  "Send failed: the server's disk is full, so nothing was saved. Your message is back in the composer. Tell the admin.";

export function describeSendError(cause: unknown): string {
  if (cause instanceof ApiError) {
    const end = turnEndOf(cause);
    if (end !== null && isTurnEnd(end.error)) return describeTurnEnd(end);
    if (isBusy(cause)) return EARLIER_REPLY_BUSY;
    const waiting = mailDoesNotFitOf(cause);
    if (waiting !== null) {
      return mailDoesNotFit(waiting, mailDoesNotFitAnswering(cause) ? { asker: null, arrived: null } : null);
    }
    if (isMailUnavailable(cause)) return MAIL_UNAVAILABLE_NOTICE;
    if (isRequestUnavailable(cause)) return REQUEST_UNAVAILABLE_NOTICE;
    if (picker(cause)("error") === "upstream_failed") return upstreamFailed(filesPendingOf(cause));
    if (isContextOverflow(cause)) return describeContextOverflow(cause.detail);
    if (isImagesOverBudget(cause)) return describeImagesOverBudget(cause.detail);
    if (cause.status === 507 && picker(cause)("error") === "disk_full") return DISK_FULL;
    const detail = cause.detail as
      | { error?: string; reason?: AvailabilityReason }
      | string
      | null;
    if (typeof detail === "object" && detail !== null && detail.error === "model_unavailable") {
      switch (detail.reason) {
        case "model_disabled":
          return "Send failed — this model was disabled by an admin.";
        case "endpoint_removed":
          return "Send failed — this model's endpoint was removed.";
        case "model_not_listed":
          return "Send failed — the model is no longer listed on its endpoint.";
        default:
          return "Send failed — the endpoint is unreachable.";
      }
    }
    /* A 502 whose body says the model was reached but slow gets the retry
     * wording, whatever the server's detail line says. */
    const failed = `Send failed${afterSteps((cause.body as { steps?: number } | null)?.steps)}`;
    if (cause.status === 502 && reachedButSlow((cause.body ?? {}) as UpstreamFailure)) {
      return `${failed} — ${REACHED_BUT_SLOW}.`;
    }
    /* String details are the send route's own, server-authored wording:
     * 502 ("upstream rejected (503)", "endpoint unreachable" — upstream
     * bodies are never relayed), 404 ("attachment not found": an upload the
     * janitor reaped or a concurrent send claimed) and 422 ("This model
     * can't see images"). A body-validation 422 carries an array, not a
     * string, and keeps the generic line. */
    if (
      (cause.status === 502 || cause.status === 404 || cause.status === 422) &&
      typeof detail === "string"
    ) {
      return `${failed} — ${detail}.`;
    }
    return `Send failed (HTTP ${cause.status}).`;
  }
  return "Send failed: network error.";
}
