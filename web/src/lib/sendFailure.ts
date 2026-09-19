import {
  ApiError,
  isContextOverflow,
  isImagesOverBudget,
  type AvailabilityReason,
  type ContextOverflowDetail,
  type ImagesOverBudgetDetail,
} from "./api";
import { formatSize } from "./attachments";
import { formatK } from "./contextMeter";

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

export function describeStreamError(
  event: UpstreamFailure & { detail: string; image_bytes?: number; max_image_bytes?: number },
): string {
  if (reachedButSlow(event)) return `Send failed — ${REACHED_BUT_SLOW}.`;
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
  return `Send failed — ${event.detail}.`;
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

export function describeSendError(cause: unknown): string {
  if (cause instanceof ApiError) {
    if (isContextOverflow(cause)) return describeContextOverflow(cause.detail);
    if (isImagesOverBudget(cause)) return describeImagesOverBudget(cause.detail);
    const detail = cause.detail as
      | { error?: string; reason?: AvailabilityReason }
      | string
      | null;
    if (typeof detail === "object" && detail !== null && detail.error === "model_unavailable") {
      switch (detail.reason) {
        case "model_disabled":
          return "Send failed — this model was disabled by an admin.";
        case "model_not_listed":
          return "Send failed — the model is no longer listed on its endpoint.";
        default:
          return "Send failed — the endpoint is unreachable.";
      }
    }
    /* A 502 whose body says the model was reached but slow gets the retry
     * wording, whatever the server's detail line says. */
    if (cause.status === 502 && reachedButSlow((cause.body ?? {}) as UpstreamFailure)) {
      return `Send failed — ${REACHED_BUT_SLOW}.`;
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
      return `Send failed — ${detail}.`;
    }
    return `Send failed (HTTP ${cause.status}).`;
  }
  return "Send failed: network error.";
}
