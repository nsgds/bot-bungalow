import { ApiError, type AvailabilityReason } from "./api";

interface SendFailure502 {
  error?: string;
  status?: number | null;
}

/* PLAN's availability rule: a send failing with a connection error / 404 /
 * 503 marks the pinned model unavailable — even when /v1/models would still
 * list it. Returns the banner reason, or null when the failure says nothing
 * about availability (e.g. an upstream 400). */
export function unavailableReasonFromSendError(cause: unknown): AvailabilityReason | null {
  if (!(cause instanceof ApiError)) return null;
  if (cause.status === 409) {
    const detail = cause.detail as { error?: string; reason?: AvailabilityReason } | null;
    if (typeof detail === "object" && detail !== null && detail.error === "model_unavailable") {
      return detail.reason ?? "endpoint_unreachable";
    }
    return null;
  }
  if (cause.status === 502) {
    const body = (cause.body ?? {}) as SendFailure502;
    if (body.error === "upstream_unreachable") return "endpoint_unreachable";
    if (body.error === "upstream_rejected" && (body.status === 404 || body.status === 503)) {
      return "endpoint_unreachable";
    }
  }
  return null;
}

/* The streaming twin of the 502 mapping above: an `error` frame carries the
 * same error/status pair, arriving mid-stream instead of as an HTTP status. */
export function unavailableReasonFromStreamError(event: {
  error: string;
  status: number | null;
}): AvailabilityReason | null {
  if (event.error === "upstream_unreachable") return "endpoint_unreachable";
  if (event.error === "upstream_rejected" && (event.status === 404 || event.status === 503)) {
    return "endpoint_unreachable";
  }
  return null;
}

export function describeStreamError(event: { detail: string }): string {
  /* detail is a generic server-side reason; upstream bodies are never relayed. */
  return `Send failed — ${event.detail}.`;
}

export function describeSendError(cause: unknown): string {
  if (cause instanceof ApiError) {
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
    /* 502 bodies carry a generic top-level detail string ("upstream rejected
     * (503)" / "endpoint unreachable"); upstream bodies are never relayed. */
    if (cause.status === 502 && typeof detail === "string") {
      return `Send failed — ${detail}.`;
    }
    return `Send failed (HTTP ${cause.status}).`;
  }
  return "Send failed: network error.";
}
