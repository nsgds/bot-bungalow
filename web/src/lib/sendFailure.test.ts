/* Pins the availability rule as implemented client-side. M4 mirrors the
 * router's down-vs-slow split: a send failing with a connection error / 404
 * / 503 marks the model unavailable even when /v1/models still lists it
 * (the 502 body carries the upstream status and, since M4, the router's
 * `code`), while a 504, a 502 or a read timeout after connecting flips
 * NOTHING — the model was reached, so it is running. Also: which
 * pre-stream refusals reach the user in the server's words, the one
 * 422 the client must ACT on, and the context_overflow 422 rendered
 * as a sentence with k-formatted numbers. */

import { describe, expect, it } from "vitest";
import { ApiError } from "./api";
import {
  describeContextOverflow,
  describeSendError,
  describeStreamError,
  formatTokenCount,
  isReasoningLevelRejection,
  REACHED_BUT_SLOW,
  unavailableReasonFromSendError,
  unavailableReasonFromStreamError,
} from "./sendFailure";

function send502(error: string, status: number | null, code: string | null = null): ApiError {
  const body = { error, status, code, detail: "x", draft: "d" };
  return new ApiError(502, body.detail, body);
}

function streamError(error: string, status: number | null, code: string | null = null) {
  return { type: "error" as const, error, status, code, detail: "x" };
}

/* Every 502-body row of the mapping, shared by the HTTP and stream twins:
 * [error, upstream status, router code] → banner reason. */
const UPSTREAM_ROWS: Array<[string, number | null, string | null, string | null]> = [
  ["upstream_unreachable", null, null, "endpoint_unreachable"],
  ["upstream_timeout", null, null, null],
  ["upstream_rejected", 404, null, "endpoint_unreachable"],
  ["upstream_rejected", 503, null, "endpoint_unreachable"],
  ["upstream_rejected", 503, "model_not_running", "model_not_listed"],
  ["upstream_rejected", 503, "upstream_error", "endpoint_unreachable"],
  ["upstream_rejected", 504, "upstream_timeout", null],
  ["upstream_rejected", 504, null, null],
  ["upstream_rejected", 502, "upstream_error", null],
  ["upstream_rejected", 502, null, null],
  ["upstream_rejected", 400, null, null],
  ["upstream_rejected", 500, null, null],
];

describe("unavailableReasonFromSendError", () => {
  it.each(UPSTREAM_ROWS)("502 body %s / %s / %s → %s", (error, status, code, reason) => {
    expect(unavailableReasonFromSendError(send502(error, status, code))).toBe(reason);
  });

  it("a 503 without the router's code still reads as the endpoint (a plain engine's 503)", () => {
    expect(unavailableReasonFromSendError(send502("upstream_rejected", 503))).toBe(
      "endpoint_unreachable",
    );
  });

  it("a timeout after connecting flips nothing, however it is spelled", () => {
    /* Our own read timeout (connect=False server-side) and the router's 504
     * are the same fact: the host answered, the model is running. */
    expect(unavailableReasonFromSendError(send502("upstream_timeout", null))).toBeNull();
    expect(
      unavailableReasonFromSendError(send502("upstream_rejected", 504, "upstream_timeout")),
    ).toBeNull();
  });

  it("passes through the pre-send 409's definitive reason, and only those", () => {
    for (const reason of ["model_disabled", "model_not_listed", "endpoint_unreachable"]) {
      const detail = { error: "model_unavailable", reason };
      expect(unavailableReasonFromSendError(new ApiError(409, detail, { detail }))).toBe(reason);
    }
    /* No reason, or one that is not definitive: the endpoint is the suspect. */
    const bare = { error: "model_unavailable" };
    expect(unavailableReasonFromSendError(new ApiError(409, bare, { detail: bare }))).toBe(
      "endpoint_unreachable",
    );
    const odd = { error: "model_unavailable", reason: "probe_timeout" };
    expect(unavailableReasonFromSendError(new ApiError(409, odd, { detail: odd }))).toBe(
      "endpoint_unreachable",
    );
  });

  it("the other 409 shapes say nothing about availability", () => {
    for (const error of ["already_generating", "nothing_to_cancel"]) {
      const detail = { error };
      expect(unavailableReasonFromSendError(new ApiError(409, detail, { detail }))).toBeNull();
    }
    expect(unavailableReasonFromSendError(new ApiError(409, "busy", { detail: "busy" }))).toBeNull();
  });

  it("returns null for other statuses and non-API failures", () => {
    expect(unavailableReasonFromSendError(new ApiError(422, "x", { detail: "x" }))).toBeNull();
    expect(unavailableReasonFromSendError(new ApiError(500, "x", { detail: "x" }))).toBeNull();
    expect(unavailableReasonFromSendError(new ApiError(502, "x", null))).toBeNull();
    expect(unavailableReasonFromSendError(new TypeError("fetch failed"))).toBeNull();
  });
});

describe("unavailableReasonFromStreamError", () => {
  it.each(UPSTREAM_ROWS)("error frame %s / %s / %s → %s", (error, status, code, reason) => {
    expect(unavailableReasonFromStreamError(streamError(error, status, code))).toBe(reason);
  });

  it("tolerates a frame without `code` (a pre-M4 relay)", () => {
    expect(unavailableReasonFromStreamError({ error: "upstream_rejected", status: 503 })).toBe(
      "endpoint_unreachable",
    );
    expect(unavailableReasonFromStreamError({ error: "upstream_rejected", status: 504 })).toBeNull();
  });
});

describe("describeStreamError", () => {
  it("M8.10: an images_over_budget stream event reads as the refusal sentence, never 'Send failed'", () => {
    const event = {
      error: "images_over_budget",
      status: null,
      code: null,
      detail: "the conversation's images exceed what one send can carry",
      image_bytes: 300 * 1024 ** 2,
      max_image_bytes: 150 * 1024 ** 2,
    } as Parameters<typeof describeStreamError>[0];
    expect(describeStreamError(event)).toBe(
      "This conversation carries 300 MB of images, but one send can carry at most 150 MB.",
    );
    /* Without the sizes it is the generic line with the server's detail. */
    const bare = { ...event, image_bytes: undefined, max_image_bytes: undefined };
    expect(describeStreamError(bare)).toMatch(/^Send failed — the conversation's images/);
  });
  it("reads 'reached but slow' for upstream_timeout and for a 504 / 502 rejection", () => {
    const slow = `Send failed — ${REACHED_BUT_SLOW}.`;
    expect(describeStreamError(streamError("upstream_timeout", null))).toBe(slow);
    expect(describeStreamError(streamError("upstream_rejected", 504, "upstream_timeout"))).toBe(slow);
    expect(describeStreamError(streamError("upstream_rejected", 502, "upstream_error"))).toBe(slow);
    expect(slow).toContain("try again");
    expect(slow).not.toMatch(/start/);
  });

  it("otherwise relays the server's own detail line", () => {
    expect(describeStreamError(streamError("upstream_rejected", 503, "model_not_running"))).toBe(
      "Send failed — x.",
    );
    expect(describeStreamError(streamError("upstream_unreachable", null))).toBe("Send failed — x.");
    expect(describeStreamError({ detail: "generation failed" })).toBe(
      "Send failed — generation failed.",
    );
  });
});

describe("describeSendError", () => {
  it("surfaces the send route's own string details for 404 and 422", () => {
    const gone = new ApiError(404, "attachment not found", { detail: "attachment not found" });
    expect(describeSendError(gone)).toBe("Send failed — attachment not found.");
    const blind = new ApiError(422, "This model can't see images", {
      detail: "This model can't see images",
    });
    expect(describeSendError(blind)).toBe("Send failed — This model can't see images.");
  });

  it("keeps the generic line for non-string details and other statuses", () => {
    const validation = [{ loc: ["body", "content"], msg: "field required" }];
    expect(describeSendError(new ApiError(422, validation, { detail: validation }))).toBe(
      "Send failed (HTTP 422).",
    );
    const crash = new ApiError(500, "generation failed", { detail: "generation failed" });
    expect(describeSendError(crash)).toBe("Send failed (HTTP 500).");
    expect(describeSendError(new Error("offline"))).toBe("Send failed: network error.");
  });

  it("still names the 502 reason for definitive failures (the pre-existing contract)", () => {
    expect(describeSendError(send502("upstream_unreachable", null))).toBe("Send failed — x.");
    expect(describeSendError(send502("upstream_rejected", 503, "model_not_running"))).toBe(
      "Send failed — x.",
    );
    expect(describeSendError(send502("upstream_rejected", 404))).toBe("Send failed — x.");
  });

  it("reads 'reached but slow' for a 502 whose body is a timeout / 504 / 502", () => {
    const slow = `Send failed — ${REACHED_BUT_SLOW}.`;
    expect(describeSendError(send502("upstream_timeout", null))).toBe(slow);
    expect(describeSendError(send502("upstream_rejected", 504, "upstream_timeout"))).toBe(slow);
    expect(describeSendError(send502("upstream_rejected", 502, "upstream_error"))).toBe(slow);
    expect(describeSendError(send502("upstream_rejected", 502))).toBe(slow);
  });

  it("words the pre-send 409 per reason", () => {
    const of = (reason?: string) => {
      const detail = { error: "model_unavailable", ...(reason === undefined ? {} : { reason }) };
      return describeSendError(new ApiError(409, detail, { detail }));
    };
    expect(of("model_disabled")).toBe("Send failed — this model was disabled by an admin.");
    expect(of("model_not_listed")).toBe(
      "Send failed — the model is no longer listed on its endpoint.",
    );
    expect(of("endpoint_unreachable")).toBe("Send failed — the endpoint is unreachable.");
    expect(of()).toBe("Send failed — the endpoint is unreachable.");
  });

  it("renders the context_overflow 422 as the sentence with k-formatted numbers", () => {
    const detail = {
      error: "context_overflow",
      estimate: 12400,
      room: 8192,
      context_length: 12288,
      reserved: 4096,
    };
    expect(describeSendError(new ApiError(422, detail, { detail }))).toBe(
      "This conversation is about 12.4k tokens with this message, but the model has room for 8.2k.",
    );
    /* Not prefixed "Send failed" — it is a notice with a Compact action. */
    expect(describeSendError(new ApiError(422, detail, { detail }))).not.toMatch(/^Send failed/);
  });

  it("renders the images_over_budget 422 with sizes, as a notice (M8.10)", () => {
    const detail = { error: "images_over_budget", image_bytes: 300 * 1024 ** 2, max_image_bytes: 150 * 1024 ** 2 };
    expect(describeSendError(new ApiError(422, detail, { detail }))).toBe(
      "This conversation carries 300 MB of images, but one send can carry at most 150 MB.",
    );
    expect(describeSendError(new ApiError(422, detail, { detail }))).not.toMatch(/^Send failed/);
    /* A malformed body keeps the generic line. */
    const broken = { error: "images_over_budget", image_bytes: 1 };
    expect(describeSendError(new ApiError(422, broken, { detail: broken }))).toMatch(/^Send failed/);
  });

  it("a malformed overflow body (a missing number) keeps the generic line, never 'NaN tokens'", () => {
    const detail = { error: "context_overflow", estimate: 12400 };
    expect(describeSendError(new ApiError(422, detail, { detail }))).toBe("Send failed (HTTP 422).");
    const wrongStatus = {
      error: "context_overflow",
      estimate: 1,
      room: 1,
      context_length: 1,
      reserved: 1,
    };
    expect(describeSendError(new ApiError(409, wrongStatus, { detail: wrongStatus }))).toBe(
      "Send failed (HTTP 409).",
    );
  });
});

describe("describeContextOverflow / formatTokenCount", () => {
  it("formats plain below 1000, one decimal in k, none from 100k, M above a million", () => {
    expect(formatTokenCount(0)).toBe("0");
    expect(formatTokenCount(999)).toBe("999");
    expect(formatTokenCount(1000)).toBe("1k");
    expect(formatTokenCount(8192)).toBe("8.2k");
    expect(formatTokenCount(12400)).toBe("12.4k");
    expect(formatTokenCount(12460)).toBe("12.5k");
    expect(formatTokenCount(99950)).toBe("100k");
    expect(formatTokenCount(128000)).toBe("128k");
    expect(formatTokenCount(131072)).toBe("131k");
    expect(formatTokenCount(262144)).toBe("262k");
    expect(formatTokenCount(1_048_576)).toBe("1M");
    expect(formatTokenCount(1_500_000)).toBe("1.5M");
    expect(formatTokenCount(Number.NaN)).toBe("?");
  });

  it("names the estimate and the room, small numbers unformatted", () => {
    expect(
      describeContextOverflow({
        error: "context_overflow",
        estimate: 900,
        room: 500,
        context_length: 4596,
        reserved: 4096,
      }),
    ).toBe("This conversation is about 900 tokens with this message, but the model has room for 500.");
  });
});

describe("isReasoningLevelRejection", () => {
  it("recognises the send route's reasoning_level 422 (the retry needs a refetch)", () => {
    const refused = new ApiError(422, "reasoning_level must be one of: off, on", {
      detail: "reasoning_level must be one of: off, on",
    });
    expect(isReasoningLevelRejection(refused)).toBe(true);
  });

  it("controls: another 422, another status, a non-string detail, a non-ApiError", () => {
    const blind = new ApiError(422, "This model can't see images", {
      detail: "This model can't see images",
    });
    expect(isReasoningLevelRejection(blind)).toBe(false);
    const wrongStatus = new ApiError(400, "reasoning_level must be one of: off, on", {
      detail: "reasoning_level must be one of: off, on",
    });
    expect(isReasoningLevelRejection(wrongStatus)).toBe(false);
    const validation = [{ loc: ["body", "reasoning_level"], msg: "field required" }];
    expect(isReasoningLevelRejection(new ApiError(422, validation, { detail: validation }))).toBe(
      false,
    );
    expect(isReasoningLevelRejection(new Error("network"))).toBe(false);
    /* The overflow object is a 422 too, and not this one. */
    const overflow = { error: "context_overflow", estimate: 1, room: 1, context_length: 1, reserved: 1 };
    expect(isReasoningLevelRejection(new ApiError(422, overflow, { detail: overflow }))).toBe(false);
  });
});
