/* Pins PLAN's availability rule as implemented client-side: a send failing
 * with a connection error / 404 / 503 marks the model unavailable even when
 * /v1/models still lists it (the 502 body carries the upstream status). */

import { describe, expect, it } from "vitest";
import { ApiError } from "./api";
import { unavailableReasonFromSendError } from "./sendFailure";

function send502(error: string, status: number | null): ApiError {
  const body = { error, status, detail: "x", draft: "d" };
  return new ApiError(502, body.detail, body);
}

describe("unavailableReasonFromSendError", () => {
  it("maps upstream_unreachable to endpoint_unreachable", () => {
    expect(unavailableReasonFromSendError(send502("upstream_unreachable", null))).toBe(
      "endpoint_unreachable",
    );
  });

  it("maps upstream_rejected 503 to endpoint_unreachable (models may still list it)", () => {
    expect(unavailableReasonFromSendError(send502("upstream_rejected", 503))).toBe(
      "endpoint_unreachable",
    );
  });

  it("maps upstream_rejected 404 to endpoint_unreachable", () => {
    expect(unavailableReasonFromSendError(send502("upstream_rejected", 404))).toBe(
      "endpoint_unreachable",
    );
  });

  it("says nothing about availability for other upstream rejections", () => {
    expect(unavailableReasonFromSendError(send502("upstream_rejected", 400))).toBeNull();
    expect(unavailableReasonFromSendError(send502("upstream_rejected", 500))).toBeNull();
  });

  it("passes through the pre-send 409 reason", () => {
    const detail = { error: "model_unavailable", reason: "model_disabled" };
    const err = new ApiError(409, detail, { detail });
    expect(unavailableReasonFromSendError(err)).toBe("model_disabled");
  });

  it("returns null for non-API failures", () => {
    expect(unavailableReasonFromSendError(new TypeError("fetch failed"))).toBeNull();
  });
});
