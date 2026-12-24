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
  afterSteps,
  describeContextOverflow,
  describeSendError,
  describeStreamError,
  describeTurnEnd,
  droppedNotice,
  formatTokenCount,
  isReasoningLevelRejection,
  isTurnEnd,
  picturesExhaustedOf,
  EARLIER_REPLY_BUSY,
  earlierOf,
  filesOf,
  filesPendingOf,
  isBusy,
  isMailUnavailable,
  isRequestUnavailable,
  mailDoesNotFitAnswering,
  mailDoesNotFitOf,
  REACHED_BUT_SLOW,
  relayedRefusalsOf,
  stoppedNotice,
  stoppedParts,
  turnEndOf,
  turnEndParts,
  withFileParts,
  unavailableReasonFromSendError,
  unavailableReasonFromStreamError,
  UPSTREAM_FAILED,
  UPSTREAM_FAILED_NOTICE,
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
  it("a model that stopped with an error partway through: a failed send, the message back, on both shapes; never a banner", () => {
    const words = "Send failed: the model stopped with an error partway through its reply. Your message is back in the composer.";
    expect(UPSTREAM_FAILED_NOTICE).toBe(words);
    expect(describeStreamError(streamError("upstream_failed", 200, "server_error"))).toBe(words);
    expect(describeSendError(send502("upstream_failed", 200, "server_error"))).toBe(words);
    expect(unavailableReasonFromStreamError(streamError("upstream_failed", 503, null))).toBeNull();
    expect(unavailableReasonFromSendError(send502("upstream_failed", 503, null))).toBeNull();
  });

  it("a model error whose reply couldn't be taken back: what happened, never that the message is back", () => {
    const what = "Send failed: the model stopped with an error partway through its reply.";
    expect(UPSTREAM_FAILED).toBe(what);
    expect(describeStreamError({ ...streamError("upstream_failed", 200, null), files_pending: true })).toBe(what);
    const pending = new ApiError(502, "x", { error: "upstream_failed", status: 200, code: null, detail: "x", files_pending: true });
    expect(describeSendError(pending)).toBe(what);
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
    expect(of("endpoint_removed")).toBe("Send failed — this model's endpoint was removed.");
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

describe("a tool turn's early ends", () => {
  const BACK = "Nothing was kept — your message is back in the composer.";

  it("the four codes read as what happened, never as a failed send", () => {
    expect(describeStreamError({ ...streamError("step_limit", null), steps: 20, limit: 20 })).toBe(
      `Stopped: the reply was still using tools after 20 steps, the most allowed. ${BACK} Try asking for less at once.`,
    );
    expect(describeStreamError({ ...streamError("loop_guard", null), steps: 2 })).toBe(
      "Stopped: the model repeated the same file call 3 times. Nothing was kept — your message is back in the composer; try rephrasing.",
    );
    // The loop guard says what was repeated: a message, or listing the chats.
    expect(describeStreamError({ ...streamError("loop_guard", null), steps: 3, repeated: "message" })).toBe(
      "Stopped: the model repeated the same message 3 times. Nothing was kept — your message is back in the composer; try rephrasing.",
    );
    expect(describeStreamError({ ...streamError("loop_guard", null), steps: 3, repeated: "list_chats" })).toBe(
      "Stopped: the model listed the chats 3 times. Nothing was kept — your message is back in the composer; try rephrasing.",
    );
    expect(describeStreamError({ ...streamError("out_of_room", null), steps: 7 })).toBe(
      `Ran out of room after 7 steps: what it read didn't fit in this chat. ${BACK} Ask about a smaller part (one folder, or part of a file).`,
    );
    expect(describeStreamError({ ...streamError("tool_call_cut_off", null), steps: 2 })).toBe(
      `Stopped: a tool call was cut off at the output cap after 2 steps. ${BACK}`,
    );
    for (const code of ["step_limit", "loop_guard", "out_of_room", "tool_call_cut_off"]) {
      expect(isTurnEnd(code)).toBe(true);
      expect(describeStreamError({ ...streamError(code, null), steps: 1 })).not.toMatch(/^Send failed/);
    }
    expect(isTurnEnd("upstream_rejected")).toBe(false);
    expect(isTurnEnd(undefined)).toBe(false);
  });

  it("an end after the reply ran out of pictures names the limit, on the stream and in a buffered body", () => {
    const ROOM = `the model kept asking to see pictures after this reply had shown as many as one send can carry. ${BACK} Ask about fewer pages at once.`;
    const REPLY = `the model kept asking to see pictures after this reply had shown the most pictures one reply may. ${BACK} Ask about fewer pages at once.`;
    expect(describeStreamError({ ...streamError("loop_guard", null), steps: 4, pictures_exhausted: "byte_room" })).toBe(
      `Stopped after 4 steps: ${ROOM}`,
    );
    expect(describeStreamError({ ...streamError("loop_guard", null), steps: 4, pictures_exhausted: "reply_limit" })).toBe(
      `Stopped after 4 steps: ${REPLY}`,
    );
    expect(describeTurnEnd({ error: "step_limit", steps: 20, limit: 20, pictures_exhausted: "reply_limit" })).toBe(
      `Stopped after 20 steps: ${REPLY}`,
    );
    expect(describeTurnEnd({ error: "step_limit", steps: 20, limit: 20, pictures_exhausted: "byte_room" })).toBe(
      `Stopped after 20 steps: ${ROOM}`,
    );
    /* An older server's bare true is the send's room. */
    expect(describeTurnEnd({ error: "loop_guard", steps: 4, pictures_exhausted: true })).toBe(`Stopped after 4 steps: ${ROOM}`);
    for (const [value, words] of [
      ["reply_limit", REPLY],
      ["byte_room", ROOM],
      [true, ROOM],
    ] as const) {
      const body = { error: "loop_guard", detail: "x", steps: 3, draft: "hi", pictures_exhausted: value };
      const end = turnEndOf(new ApiError(422, body.detail, body));
      expect(end).toMatchObject({ error: "loop_guard", steps: 3, pictures_exhausted: value === true ? "byte_room" : value });
      expect(describeSendError(new ApiError(422, body.detail, body))).toBe(`Stopped after 3 steps: ${words}`);
    }
    /* Controls: false, absent or an unknown value keeps the codes' own
     * words; other ends never take it. */
    const REPEATED =
      "Stopped: the model repeated the same file call 3 times. Nothing was kept — your message is back in the composer; try rephrasing.";
    expect(describeTurnEnd({ error: "loop_guard", steps: 2, pictures_exhausted: false })).toBe(REPEATED);
    expect(picturesExhaustedOf("elsewhere")).toBeNull();
    const plain = { error: "loop_guard", detail: "x", steps: 3, draft: "hi" };
    expect(turnEndOf(new ApiError(422, plain.detail, plain))).not.toHaveProperty("pictures_exhausted");
    const listed = { error: "loop_guard", detail: "Stopped", steps: 3, draft: "hi", repeated: "list_chats" };
    expect(turnEndOf(new ApiError(422, listed.detail, listed))?.repeated).toBe("list_chats");
    expect(turnEndOf(new ApiError(422, plain.detail, plain))).not.toHaveProperty("repeated");
    const odd = { ...plain, pictures_exhausted: "elsewhere" };
    expect(turnEndOf(new ApiError(422, odd.detail, odd))).not.toHaveProperty("pictures_exhausted");
    expect(describeTurnEnd({ error: "out_of_room", steps: 1, pictures_exhausted: "reply_limit" })).toMatch(/^Ran out of room/);
  });

  it("the room notice names the pictures when the reply had viewed some", () => {
    expect(describeTurnEnd({ error: "out_of_room", steps: 2, pictures_viewed: true })).toBe(
      `Ran out of room after 2 steps: what it read and the pictures it viewed didn't fit in this chat. ${BACK} Ask about fewer pages, or a smaller part (one folder, or part of a file).`,
    );
    const body = { error: "out_of_room", steps: 2, detail: "x", draft: "d", pictures_viewed: true };
    expect(turnEndOf(new ApiError(422, body.detail, body))).toMatchObject({ pictures_viewed: true });
    const plain = { error: "out_of_room", steps: 2, detail: "x", draft: "d" };
    expect(turnEndOf(new ApiError(422, plain.detail, plain))).not.toHaveProperty("pictures_viewed");
  });

  it("a full disk, refused at once or in the stream, reads the same", () => {
    const said = "Send failed: the server's disk is full, so nothing was saved. Your message is back in the composer. Tell the admin.";
    const detail = { error: "disk_full", message: "x" };
    expect(describeSendError(new ApiError(507, detail, { detail }))).toBe(said);
    expect(describeStreamError({ error: "disk_full", status: null, code: null, detail: "x" } as never)).toBe(said);
  });

  it("a reply that only wrote is said to have run out of room for that", () => {
    const body = { error: "out_of_room", steps: 3, detail: "x", draft: "d", only_wrote: true };
    const end = turnEndOf(new ApiError(422, body.detail, body))!;
    expect(describeTurnEnd(end)).toBe(
      `Ran out of room after 3 steps: what it wrote didn't fit in this chat. ${BACK} Ask for less at once.`,
    );
  });

  it("the room notice suggests Compact only when it can run", () => {
    expect(describeTurnEnd({ error: "out_of_room", steps: 1 }, true)).toBe(
      `Ran out of room after 1 step: what it read didn't fit in this chat. ${BACK} Ask about a smaller part (one folder, or part of a file), or Compact and send again.`,
    );
  });

  it("the step count: none before the first step, singular, plural", () => {
    expect(afterSteps(0)).toBe("");
    expect(afterSteps(undefined)).toBe("");
    expect(afterSteps(null)).toBe("");
    expect(afterSteps(1)).toBe(" after 1 step");
    expect(afterSteps(3)).toBe(" after 3 steps");
    expect(describeTurnEnd({ error: "tool_call_cut_off", steps: 0 })).toBe(
      `Stopped: a tool call was cut off at the output cap. ${BACK}`,
    );
  });

  it("an upstream failure partway keeps today's words, after N steps", () => {
    expect(describeStreamError({ ...streamError("upstream_rejected", 400), steps: 3 })).toBe(
      "Send failed after 3 steps — x.",
    );
    expect(describeStreamError({ ...streamError("upstream_timeout", null), steps: 1 })).toBe(
      `Send failed after 1 step — ${REACHED_BUT_SLOW}.`,
    );
    /* Control: no steps, today's line exactly. */
    expect(describeStreamError(streamError("upstream_rejected", 400))).toBe("Send failed — x.");
    const body = { error: "upstream_rejected", status: 400, code: null, detail: "upstream rejected (400)", draft: "d", steps: 2 };
    expect(describeSendError(new ApiError(502, body.detail, body))).toBe(
      "Send failed after 2 steps — upstream rejected (400).",
    );
  });

  it("Stop names the steps; the plain wording before any", () => {
    expect(stoppedNotice(3)).toBe("Stopped after 3 steps — your message is back in the composer.");
    expect(stoppedNotice(0)).toBe("Stopped — your message is back in the composer.");
    expect(stoppedNotice(undefined)).toBe("Stopped — your message is back in the composer.");
  });

  it("an attachment dropped because its file or its version was deleted, by name", () => {
    expect(
      droppedNotice([
        { id: "a1", filename: "notes/a.md", why: "file_deleted" },
        { id: "a2", filename: "b.md", why: "version_deleted" },
      ]),
    ).toBe(
      "“a.md” was deleted from the project, so it's no longer attached. " +
        "The version of “b.md” you attached was deleted, so it's no longer attached. Attach the current one from project files.",
    );
    expect(droppedNotice([])).toBe("");
    expect(droppedNotice(undefined)).toBe("");
  });

  it("a buffered refusal's body: the code at the top level or in detail, with steps, limit, draft and drops", () => {
    const top = {
      error: "step_limit",
      detail: "Stopped: the reply was still using tools after 20 steps.",
      steps: 20,
      limit: 20,
      draft: "hi",
      dropped_attachments: [{ id: "a1", filename: "a.md", why: "file_deleted" }],
    };
    expect(turnEndOf(new ApiError(422, top.detail, top))).toEqual({
      error: "step_limit",
      steps: 20,
      limit: 20,
      draft: "hi",
      dropped_attachments: top.dropped_attachments,
    });
    const nested = { detail: { error: "loop_guard", steps: 4, draft: "hi" } };
    expect(turnEndOf(new ApiError(422, nested.detail, nested))).toMatchObject({ error: "loop_guard", steps: 4, limit: null });
    expect(describeSendError(new ApiError(422, top.detail, top))).toBe(describeTurnEnd(top));
    const off = { error: "project_mode_off", detail: "Project Mode is turned off.", steps: 2, draft: "hi" };
    expect(turnEndOf(new ApiError(403, off.detail, off))?.error).toBe("project_mode_off");
    /* Controls: an overflow, a 502, something that is not an API error. */
    const overflow = { error: "context_overflow", estimate: 1, room: 1, context_length: 1, reserved: 1 };
    expect(turnEndOf(new ApiError(422, overflow, { detail: overflow }))).toBeNull();
    expect(turnEndOf(send502("upstream_rejected", 400))).toBeNull();
    expect(turnEndOf(new Error("step_limit"))).toBeNull();
  });
});

describe("an early end that changed files", () => {
  const FILES = { undone: [{ file_id: "f1", path: "notes/plan.md" }], removed: [{ file_id: "f2", path: "ideas.md" }] };
  const SAID =
    "The reply's change to “plan.md” was undone; the file's History keeps what the reply wrote. " +
    "“ideas.md”, which the reply created, was deleted.";
  const PENDING =
    "The reply couldn't be taken back just now, so it and its file changes are still here. Press Undo to try again.";
  const text = (parts: Array<{ text: string }>) => parts.map((part) => part.text).join("");

  it("never 'Nothing was kept': the message sentence, then the files, then the advice", () => {
    expect(describeTurnEnd({ error: "step_limit", steps: 20, limit: 20, files: FILES })).toBe(
      `Stopped: the reply was still using tools after 20 steps, the most allowed. Your message is back in the composer. ${SAID} Try asking for less at once.`,
    );
    expect(describeTurnEnd({ error: "loop_guard", steps: 3, files: FILES })).toBe(
      `Stopped: the model repeated the same file call 3 times. Your message is back in the composer. ${SAID} Try rephrasing.`,
    );
    expect(describeTurnEnd({ error: "out_of_room", steps: 3, files: FILES }, true)).toBe(
      `Ran out of room after 3 steps: what it read didn't fit in this chat. Your message is back in the composer. ${SAID} Ask about a smaller part (one folder, or part of a file), or Compact and send again.`,
    );
    expect(describeTurnEnd({ error: "tool_call_cut_off", steps: 2, files: FILES })).toBe(
      `Stopped: a tool call was cut off at the output cap after 2 steps. Your message is back in the composer. ${SAID}`,
    );
    expect(describeTurnEnd({ error: "project_mode_off", steps: 2, files: FILES })).toBe(
      `Stopped after 2 steps: Project Mode was turned off. Your message is back in the composer. ${SAID}`,
    );
    for (const error of ["step_limit", "loop_guard", "out_of_room", "tool_call_cut_off", "project_mode_off"]) {
      expect(describeTurnEnd({ error, steps: 1, files: FILES }), error).not.toContain("Nothing was kept");
    }
    /* Control: a turn that changed no file keeps today's words. */
    expect(describeTurnEnd({ error: "step_limit", steps: 20, limit: 20, files: { undone: [] } })).toContain(
      "Nothing was kept — your message is back in the composer.",
    );
  });

  it("the changed file's name is a link; the deleted one's is not", () => {
    const parts = turnEndParts({ error: "step_limit", steps: 20, limit: 20, files: FILES });
    expect(parts.filter((part) => part.file !== undefined)).toEqual([{ text: "plan.md", file: "f1" }]);
  });

  it("the loop guard and the step limit are worded by their own code: a reply at its change limit is kept instead", () => {
    const said = {
      loop_guard: `Stopped: the model repeated the same file call 3 times. Your message is back in the composer. ${SAID} Try rephrasing.`,
      step_limit: `Stopped: the reply was still using tools after 20 steps, the most allowed. Your message is back in the composer. ${SAID} Try asking for less at once.`,
    };
    for (const [error, words] of Object.entries(said)) {
      const body = { error, detail: "x", steps: 20, limit: 20, draft: "hi", changes_exhausted: true, files: FILES };
      const end = turnEndOf(new ApiError(422, body.detail, body));
      expect(end).toMatchObject({ files: FILES });
      expect(end).not.toHaveProperty("changes_exhausted");
      /* The stream hands its frame over as it came. */
      expect(describeTurnEnd(body), error).toBe(words);
    }
    const plain = { error: "loop_guard", detail: "x", steps: 3, draft: "hi" };
    expect(turnEndOf(new ApiError(422, plain.detail, plain))).not.toHaveProperty("files");
  });

  it("the file changes couldn't be taken back: the reply is still there and nothing is back in the composer", () => {
    const said = describeTurnEnd({ error: "step_limit", steps: 20, limit: 20, files_pending: true });
    expect(said).toBe(`Stopped: the reply was still using tools after 20 steps, the most allowed. ${PENDING}`);
    expect(said).not.toContain("composer");
    /* The loop guard too, with no report at all. */
    const guard = describeTurnEnd({ error: "loop_guard", steps: 3, files_pending: true });
    expect(guard).toBe(`Stopped: the model repeated the same file call 3 times. ${PENDING}`);
    expect(guard).not.toContain("composer");
    const body = { error: "step_limit", detail: "x", steps: 20, limit: 20, draft: "hi", files_pending: true };
    expect(turnEndOf(new ApiError(422, body.detail, body))).toMatchObject({ files_pending: true });
    expect(filesPendingOf(new ApiError(422, body.detail, body))).toBe(true);
    expect(filesPendingOf(new ApiError(422, "x", { error: "step_limit" }))).toBe(false);
  });

  it("Stop: its notice with the files; pending instead of the composer", () => {
    expect(text(stoppedParts(3, FILES, false))).toBe(
      `Stopped after 3 steps — your message is back in the composer. ${SAID}`,
    );
    expect(text(stoppedParts(3, FILES, true))).toBe(`Stopped after 3 steps. ${PENDING}`);
    expect(text(stoppedParts(0, undefined, undefined))).toBe("Stopped — your message is back in the composer.");
  });

  it("Stop of a send that gave the composer nothing (waiting notes alone): it doesn't say the message is back", () => {
    expect(text(stoppedParts(0, undefined, false, false))).toBe("Stopped.");
    expect(text(stoppedParts(3, FILES, false, false))).toBe(`Stopped after 3 steps. ${SAID}`);
    expect(text(stoppedParts(3, FILES, true, false))).toBe(`Stopped after 3 steps. ${PENDING}`);
  });

  it("a send of waiting notes alone: its two refusals in their own words, never a bare HTTP status", () => {
    const tooBig = new ApiError(422, { error: "mail_does_not_fit", waiting: 3 }, { detail: { error: "mail_does_not_fit", waiting: 3 } });
    expect(mailDoesNotFitOf(tooBig)).toBe(3);
    expect(describeSendError(tooBig)).toBe(
      "The messages from other chats waiting here don't fit in this chat's window, so nothing was sent. Compact to make room, or use Don't send.",
    );
    expect(describeSendError(new ApiError(422, { error: "mail_does_not_fit", waiting: 1 }))).toBe(
      "The message from another chat waiting here doesn't fit in this chat's window, so nothing was sent. Compact to make room, or use Don't send.",
    );
    const gone = new ApiError(409, "Conflict", { error: "mail_unavailable", draft: "" });
    expect(isMailUnavailable(gone)).toBe(true);
    expect(describeSendError(gone)).toBe("The messages from other chats waiting here went meanwhile — nothing was sent.");
    expect(
      describeStreamError({ error: "mail_unavailable", status: null, detail: "the notes it was to carry are no longer waiting" }),
    ).toBe("The messages from other chats waiting here went meanwhile — nothing was sent.");
    /* Controls: other 422s and 409s are not these. */
    expect(mailDoesNotFitOf(new ApiError(422, "content must not be empty"))).toBeNull();
    expect(mailDoesNotFitOf(new ApiError(409, { error: "mail_does_not_fit" }))).toBeNull();
    expect(isMailUnavailable(new ApiError(409, { error: "model_unavailable", reason: "model_disabled" }))).toBe(false);
    expect(isMailUnavailable(new ApiError(422, "x", { error: "mail_unavailable" }))).toBe(false);
  });

  it("a send whose question needs more room than there is (answering: true): worded as the question, not notes", () => {
    const refusal = { error: "mail_does_not_fit", waiting: 2, answering: true };
    const cause = new ApiError(422, refusal, { detail: refusal });
    expect(mailDoesNotFitAnswering(cause)).toBe(true);
    expect(describeSendError(cause)).toBe(
      "The question this message answers, or what arrived for it, doesn't fit in this chat's window, so nothing was sent. Compact to make room.",
    );
    /* Controls: the plain refusal, and answering read only off this refusal. */
    expect(mailDoesNotFitAnswering(new ApiError(422, { error: "mail_does_not_fit", waiting: 2 }))).toBe(false);
    expect(mailDoesNotFitAnswering(new ApiError(422, { error: "context_overflow", answering: true }))).toBe(false);
  });

  it("a send answering a question that no longer waited: its own words, never a reply running elsewhere", () => {
    const gone = new ApiError(409, { error: "request_unavailable" }, { detail: { error: "request_unavailable" } });
    expect(isRequestUnavailable(gone)).toBe(true);
    expect(describeSendError(gone)).toBe("That question was withdrawn or already answered.");
    expect(
      describeStreamError({ error: "request_unavailable", status: null, detail: "the question no longer waits" }),
    ).toBe("That question was withdrawn or already answered.");
    /* Controls: another 409, and the notes' own refusal, are not this. */
    expect(isRequestUnavailable(new ApiError(409, { error: "already_generating" }))).toBe(false);
    expect(isRequestUnavailable(new ApiError(409, "Conflict", { error: "mail_unavailable" }))).toBe(false);
    expect(isRequestUnavailable(new ApiError(422, { error: "request_unavailable" }))).toBe(false);
  });

  it("any other end: its sentence, then the files", () => {
    expect(text(withFileParts("Send failed after 2 steps — x.", FILES, false))).toBe(`Send failed after 2 steps — x. ${SAID}`);
    expect(text(withFileParts("Send failed after 2 steps — x.", FILES, true))).toBe(`Send failed after 2 steps — x. ${PENDING}`);
    const body = { error: "upstream_rejected", status: 400, code: null, detail: "d", draft: "d", steps: 2, files: FILES };
    expect(filesOf(new ApiError(502, body.detail, body))).toEqual(FILES);
    expect(filesOf(new ApiError(502, "d", { error: "upstream_rejected", files: { undone: [] } }))).toBeNull();
    expect(filesOf(new Error("x"))).toBeNull();
  });

  it("a send whose pre-flight couldn't take an earlier reply back: busy, worded, never 'HTTP 503'", () => {
    const busy = new ApiError(503, { error: "busy" }, { detail: { error: "busy" } });
    expect(isBusy(busy)).toBe(true);
    expect(describeSendError(busy)).toBe(EARLIER_REPLY_BUSY);
    expect(EARLIER_REPLY_BUSY).toBe("This chat's last reply couldn't be taken back just now; try again in a moment.");
    /* Controls: another 503, another code. */
    expect(isBusy(new ApiError(503, "Service Unavailable"))).toBe(false);
    expect(isBusy(new ApiError(409, { error: "busy" }))).toBe(false);
  });

  it("a refusal after the pre-flight took an earlier reply back carries its notice beside the detail", () => {
    const notice = { code: "earlier_reply_undone", detail: "", files: FILES };
    const refused = new ApiError(404, "attachment not found", { detail: "attachment not found", notices: [notice] });
    expect(earlierOf(refused)).toEqual(notice);
    /* An object detail keeps its own shape; the notices sit beside it. */
    const unavailable = { detail: { error: "model_unavailable", reason: "model_disabled" }, notices: [notice] };
    expect(earlierOf(new ApiError(409, unavailable.detail, unavailable))).toEqual(notice);
    expect(describeSendError(new ApiError(409, unavailable.detail, unavailable))).toBe(
      "Send failed — this model was disabled by an admin.",
    );
    /* Controls: other notices, none, not an API error. */
    expect(earlierOf(new ApiError(404, "x", { detail: "x", notices: [{ code: "queued", detail: "d" }] }))).toBeNull();
    expect(earlierOf(new ApiError(404, "x", { detail: "x" }))).toBeNull();
    expect(earlierOf(new Error("x"))).toBeNull();
  });
});

describe("an end the relayed-text rule brought about (relayed_refusals)", () => {
  const BACK = "Nothing was kept — your message is back in the composer.";
  const KEPT_TRYING = "it kept trying to change files, which replies in this chat can only propose";

  it("a step-limit end names the rule, with no advice that wouldn't help", () => {
    expect(describeStreamError({ ...streamError("step_limit", null), steps: 20, limit: 20, relayed_refusals: 4 })).toBe(
      `Stopped: the reply was still using tools after 20 steps, the most allowed; ${KEPT_TRYING}. ${BACK}`,
    );
    /* One refused call: said as one. */
    expect(describeTurnEnd({ error: "step_limit", steps: 20, limit: 20, relayed_refusals: 1 })).toBe(
      `Stopped: the reply was still using tools after 20 steps, the most allowed; it tried to change a file, which replies in this chat can only propose. ${BACK}`,
    );
    /* With files taken back, or not: the same sentence, then what happened to them. */
    expect(describeTurnEnd({ error: "step_limit", steps: 20, limit: 20, relayed_refusals: 2, files_pending: true })).toBe(
      `Stopped: the reply was still using tools after 20 steps, the most allowed; ${KEPT_TRYING}. The reply couldn't be taken back just now, so it and its file changes are still here. Press Undo to try again.`,
    );
    expect(describeTurnEnd({ error: "step_limit", steps: 20, limit: 20, relayed_refusals: 2, files: { undone: [{ file_id: "f1", path: "a.md" }] } })).toBe(
      `Stopped: the reply was still using tools after 20 steps, the most allowed; ${KEPT_TRYING}. Your message is back in the composer. The reply's change to “a.md” was undone; the file's History keeps what the reply wrote.`,
    );
  });

  it("a loop-guard end is never put down to the rule (refused writes aren't counted): its own words and advice", () => {
    expect(describeStreamError({ ...streamError("loop_guard", null), steps: 3, repeated: "list_chats", relayed_refusals: 1 })).toBe(
      "Stopped: the model listed the chats 3 times. Nothing was kept — your message is back in the composer; try rephrasing.",
    );
    expect(describeTurnEnd({ error: "loop_guard", steps: 3, relayed_refusals: 2, files: { undone: [{ file_id: "f1", path: "a.md" }] } })).toBe(
      "Stopped: the model repeated the same file call 3 times. Your message is back in the composer. The reply's change to “a.md” was undone; the file's History keeps what the reply wrote. Try rephrasing.",
    );
  });

  it("a buffered body carries the count to the same words; the count is read only when it is one", () => {
    const body = { error: "step_limit", detail: "x", steps: 20, limit: 20, draft: "hi", relayed_refusals: 5 };
    expect(turnEndOf(new ApiError(422, body.detail, body))).toMatchObject({ error: "step_limit", relayed_refusals: 5 });
    expect(describeSendError(new ApiError(422, body.detail, body))).toBe(
      `Stopped: the reply was still using tools after 20 steps, the most allowed; ${KEPT_TRYING}. ${BACK}`,
    );
    /* Inside an object detail too. */
    const nested = new ApiError(422, { error: "loop_guard", steps: 3, relayed_refusals: 2 }, { detail: { error: "loop_guard", steps: 3, relayed_refusals: 2 } });
    expect(turnEndOf(nested)?.relayed_refusals).toBe(2);
    for (const odd of [0, -1, 1.5, "3", null, true]) {
      const plain = { error: "loop_guard", detail: "x", steps: 3, draft: "hi", relayed_refusals: odd };
      expect(turnEndOf(new ApiError(422, plain.detail, plain)), String(odd)).not.toHaveProperty("relayed_refusals");
      expect(relayedRefusalsOf(odd), String(odd)).toBe(0);
    }
    expect(relayedRefusalsOf(3)).toBe(3);
  });

  it("controls: without it, today's words; the other ends and a picture end keep their own", () => {
    expect(describeTurnEnd({ error: "step_limit", steps: 20, limit: 20, relayed_refusals: 0 })).toBe(
      `Stopped: the reply was still using tools after 20 steps, the most allowed. ${BACK} Try asking for less at once.`,
    );
    expect(describeTurnEnd({ error: "loop_guard", steps: 3, relayed_refusals: null })).toBe(
      "Stopped: the model repeated the same file call 3 times. Nothing was kept — your message is back in the composer; try rephrasing.",
    );
    expect(describeTurnEnd({ error: "out_of_room", steps: 7, relayed_refusals: 2 })).toBe(
      `Ran out of room after 7 steps: what it read didn't fit in this chat. ${BACK} Ask about a smaller part (one folder, or part of a file).`,
    );
    expect(describeTurnEnd({ error: "loop_guard", steps: 4, relayed_refusals: 2, pictures_exhausted: "byte_room" })).toMatch(
      /^Stopped after 4 steps: the model kept asking to see pictures/,
    );
  });
});
