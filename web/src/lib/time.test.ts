// @vitest-environment node
/* Pins parseTimestamp's UTC handling and the M1.9 (audit D9) clock-skew
 * correction: serverNow() must track the server's Date header, not the raw
 * client clock. */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { noteServerDate, parseTimestamp, serverNow } from "./time";

describe("parseTimestamp", () => {
  it("treats offsetless ISO strings as UTC, not local time", () => {
    expect(parseTimestamp("2026-08-29T12:00:00").getTime()).toBe(
      Date.UTC(2026, 7, 29, 12, 0, 0),
    );
  });

  it("leaves explicit offsets alone", () => {
    expect(parseTimestamp("2026-08-29T12:00:00Z").getTime()).toBe(Date.UTC(2026, 7, 29, 12));
    expect(parseTimestamp("2026-08-29T12:00:00+02:00").getTime()).toBe(
      Date.UTC(2026, 7, 29, 10),
    );
  });
});

describe("server clock skew (audit D9)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    /* skewMs is module state shared across tests: zero it before handing the
     * clock back so later tests see an unskewed serverNow(). */
    noteServerDate(new Date(Date.now()).toUTCString());
    vi.useRealTimers();
  });

  /* Declaration order matters here: this must run before any test in this
   * file feeds noteServerDate a measurement (module state). */
  it("starts unskewed: serverNow equals Date.now before any measurement", () => {
    expect(serverNow()).toBe(Date.now());
  });

  it("applies the measured Date-header offset", () => {
    vi.setSystemTime(new Date("2026-08-29T12:00:00Z"));
    noteServerDate(new Date(Date.now() + 90_000).toUTCString());
    expect(serverNow() - Date.now()).toBe(90_000);
  });

  it("handles a client clock AHEAD of the server (negative skew)", () => {
    vi.setSystemTime(new Date("2026-08-29T12:00:00Z"));
    noteServerDate(new Date(Date.now() - 30_000).toUTCString());
    expect(serverNow() - Date.now()).toBe(-30_000);
  });

  it("ignores missing or unparseable headers, keeping the last measurement", () => {
    vi.setSystemTime(new Date("2026-08-29T12:00:00Z"));
    noteServerDate(new Date(Date.now() + 60_000).toUTCString());
    noteServerDate(null);
    noteServerDate("not a date");
    expect(serverNow() - Date.now()).toBe(60_000);
  });
});
