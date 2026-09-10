// @vitest-environment node
/* Pins parseTimestamp's UTC handling and the M1.9 clock-skew
 * correction: serverNow() must track the server's Date header, not the raw
 * client clock. */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  dayKey,
  isSameLocalDay,
  noteServerDate,
  parseTimestamp,
  separatorLabel,
  serverNow,
} from "./time";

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

describe("server clock skew", () => {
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

/* M3 date separators. Inputs are built from LOCAL-time Dates and serialized
 * to UTC ISO strings, so the expected local day is known whatever timezone
 * the test runs in. */
describe("local-day helpers (M3 separators)", () => {
  const local = (y: number, m: number, d: number, h: number, min = 0) =>
    new Date(y, m, d, h, min).toISOString();

  it("dayKey buckets by the viewer's local calendar day", () => {
    expect(dayKey(local(2026, 8, 2, 0, 5))).toBe("2026-09-02");
    expect(dayKey(local(2026, 8, 2, 23, 55))).toBe("2026-09-02");
    expect(dayKey(local(2026, 0, 7, 12))).toBe("2026-01-07");
  });

  it("isSameLocalDay: same day within, different across local midnight", () => {
    expect(isSameLocalDay(local(2026, 8, 2, 1), local(2026, 8, 2, 23, 30))).toBe(true);
    expect(isSameLocalDay(local(2026, 8, 2, 23, 30), local(2026, 8, 3, 0, 15))).toBe(false);
  });

  it("separatorLabel: Today / Yesterday relative to the given now", () => {
    const now = new Date(2026, 8, 3, 12);
    expect(separatorLabel(local(2026, 8, 3, 0, 1), now)).toBe("Today");
    expect(separatorLabel(local(2026, 8, 2, 23, 59), now)).toBe("Yesterday");
    /* Control: two days back is neither. */
    expect(separatorLabel(local(2026, 8, 1, 12), now)).not.toBe("Yesterday");
  });

  it("separatorLabel: Yesterday survives the year boundary", () => {
    const now = new Date(2027, 0, 1, 9);
    expect(separatorLabel(local(2026, 11, 31, 22), now)).toBe("Yesterday");
  });

  it("separatorLabel: a long date carries the year only when it differs from now's", () => {
    const now = new Date(2026, 8, 3, 12);
    const thisYear = separatorLabel(local(2026, 4, 20, 12), now);
    expect(thisYear).not.toBe("Today");
    expect(thisYear).not.toBe("Yesterday");
    expect(thisYear).not.toMatch(/\b2026\b/);
    expect(thisYear).toMatch(/20/); // the day of month is in there, whatever the locale order
    const lastYear = separatorLabel(local(2025, 4, 20, 12), now);
    expect(lastYear).toMatch(/\b2025\b/);
  });
});
