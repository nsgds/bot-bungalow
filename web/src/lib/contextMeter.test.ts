/* The context meter's pure rules: the k-formatting, the used/room
 * arithmetic against the server's reservation (the waiting notes their own
 * part), the three bands and the red line's advice, the visible
 * label and title per source, and the Compact action's disabled reason and
 * confirmation text, both read off the plan the server sends. */
import { describe, expect, it } from "vitest";
import {
  AMBER_FRACTION,
  COMPACT_BLOCKED,
  compactConfirmText,
  compactDisabledReason,
  draftTokens,
  formatK,
  meterBand,
  meterFigures,
  meterLabel,
  meterTitle,
  MAIL_RED_ADVICE,
  RED_ADVICE,
  redAdvice,
  type MeterContext,
} from "./contextMeter";

const CONTEXT: MeterContext = {
  context_length: 131072,
  max_output_tokens: 4096,
  reserved: 4096 + 256, // M5.2: the one cap plus the server's clamp margin
  measured: 12000,
  added_estimate: 400,
  source: "usage",
};

describe("formatK", () => {
  it("plain below a thousand, one decimal in k, none from 100k, M from a million", () => {
    expect(formatK(0)).toBe("0");
    expect(formatK(999)).toBe("999");
    expect(formatK(1000)).toBe("1k");
    expect(formatK(12400)).toBe("12.4k");
    expect(formatK(12000)).toBe("12k");
    expect(formatK(99_950)).toBe("100k");
    expect(formatK(118_400)).toBe("118k");
    expect(formatK(1_500_000)).toBe("1.5M");
    /* Rounded, never negative. */
    expect(formatK(12449.6)).toBe("12.4k");
    expect(formatK(-5)).toBe("0");
    expect(formatK(Number.NaN)).toBe("?");
  });
});

describe("meterFigures", () => {
  it("adds the server's estimate and the draft at ceil(chars/4) to the measured count", () => {
    expect(draftTokens(0)).toBe(0);
    expect(draftTokens(1)).toBe(1);
    expect(draftTokens(40)).toBe(10);
    expect(draftTokens(41)).toBe(11);
    const figures = meterFigures(CONTEXT, 40);
    expect(figures).toEqual({
      measured: 12000,
      added: 410,
      replyEstimate: 400,
      draftEstimate: 10,
      attachmentEstimate: 0,
      mailEstimate: 0,
      used: 12410,
      room: 131072 - 4352,
      source: "usage",
    });
  });

  it("the room is the window minus the server's reservation, never re-derived", () => {
    /* One cap since M5.2: the server sends what its gates hold back (the cap
     * plus its clamp margin), and the meter draws exactly that line — the
     * pre-M5.2 "reserve the extended cap when Longer responses is on" rule
     * put the meter 12k off the gate on the primary model. */
    expect(meterFigures(CONTEXT, 0).room).toBe(131072 - 4352);
    expect(meterFigures({ ...CONTEXT, reserved: 16384 + 256 }, 0).room).toBe(131072 - 16640);
    /* A reservation covering the whole window is genuinely red — the server
     * refuses every send there — with no negative number on screen. */
    const small: MeterContext = {
      ...CONTEXT,
      context_length: 8192,
      max_output_tokens: 8192,
      reserved: 8192 + 256,
      measured: null,
      added_estimate: 400,
      source: "estimate",
    };
    const broken = meterFigures(small, 0);
    expect(broken.room).toBe(0);
    expect(meterBand(broken.used, broken.room)).toBe("red");
    /* The control: a sane row on the same window. */
    const sane = meterFigures({ ...small, max_output_tokens: 2048, reserved: 2048 + 256 }, 0);
    expect(sane.room).toBe(8192 - 2304);
    expect(meterBand(sane.used, sane.room)).toBe("neutral");
    expect(meterLabel(sane)).toBe("400 / 5.9k tokens");
    expect(meterTitle(sane)).toContain("of 5,888,");
  });

  it("without a measured count the whole figure is the estimate", () => {
    const figures = meterFigures({ ...CONTEXT, measured: null, source: "estimate" }, 8);
    expect(figures.measured).toBeNull();
    expect(figures.used).toBe(402);
    expect(figures.source).toBe("estimate");
  });

  it("charges extra tokens (composer attachments) as added", () => {
    const figures = meterFigures(CONTEXT, 0, 1000);
    expect(figures.added).toBe(1400);
    expect(figures.used).toBe(13400);
    /* The parts stay apart for the title. */
    expect(figures.replyEstimate).toBe(400);
    expect(figures.draftEstimate).toBe(0);
    expect(figures.attachmentEstimate).toBe(1000);
    /* A negative extra is not a credit. */
    expect(meterFigures(CONTEXT, 0, -50).added).toBe(400);
  });
});

describe("meterBand", () => {
  it("neutral below 80 %, amber from 80 %, red once used exceeds room", () => {
    expect(meterBand(0, 1000)).toBe("neutral");
    expect(meterBand(799, 1000)).toBe("neutral");
    expect(meterBand(1000 * AMBER_FRACTION, 1000)).toBe("amber");
    expect(meterBand(1000, 1000)).toBe("amber");
    expect(meterBand(1001, 1000)).toBe("red");
  });

  it("a room of zero or less is red whatever is used", () => {
    expect(meterBand(0, 0)).toBe("red");
    expect(meterBand(0, -10)).toBe("red");
  });
});

describe("meterLabel / meterTitle", () => {
  it("the strip is the rounded total against the room, unit named", () => {
    expect(meterLabel(meterFigures(CONTEXT, 40))).toBe("12.4k / 127k tokens");
    expect(meterLabel(meterFigures({ ...CONTEXT, added_estimate: 0 }, 0))).toBe("12k / 127k tokens");
  });

  it("measured: leads with the model's count, then names each estimated part", () => {
    expect(meterTitle(meterFigures(CONTEXT, 40))).toBe(
      "12,000 tokens based on the model's count at its last response, plus an estimated 400 for that response and 10 for your draft. Roughly 12,410 of 126,720.",
    );
    /* No draft: the draft clause goes. */
    expect(meterTitle(meterFigures(CONTEXT, 0))).toBe(
      "12,000 tokens based on the model's count at its last response, plus an estimated 400 for that response. Roughly 12,400 of 126,720.",
    );
    /* Attachments waiting in the composer are named, with or without a draft. */
    expect(meterTitle(meterFigures(CONTEXT, 0, 1000))).toContain(
      "and 1,000 for your attachments. Roughly 13,400 of 126,720.",
    );
    expect(meterTitle(meterFigures(CONTEXT, 40, 1000))).toContain(
      "and 1,010 for your draft and attachments.",
    );
    /* Nothing estimated at all: just the count and the total. */
    expect(meterTitle(meterFigures({ ...CONTEXT, added_estimate: 0 }, 0))).toBe(
      "12,000 tokens based on the model's count at its last response. Roughly 12,000 of 126,720.",
    );
  });

  it("the notes waiting to go with the next message are their own estimated part", () => {
    const figures = meterFigures(CONTEXT, 40, 0, 800);
    expect(figures.mailEstimate).toBe(800);
    expect(figures.added).toBe(1210);
    expect(figures.used).toBe(13210);
    expect(meterTitle(figures)).toBe(
      "12,000 tokens based on the model's count at its last response, plus an estimated 400 for that response, 10 for your draft and 800 for the messages from other chats waiting here. Roughly 13,210 of 126,720.",
    );
    expect(meterTitle(meterFigures({ ...CONTEXT, added_estimate: 0 }, 0, 0, 800))).toBe(
      "12,000 tokens based on the model's count at its last response, plus an estimated 800 for the messages from other chats waiting here. Roughly 12,800 of 126,720.",
    );
    expect(meterTitle(meterFigures({ ...CONTEXT, measured: null, source: "estimate" }, 0, 0, 800))).toBe(
      "Not yet counted by the model. Roughly 1,200 of 126,720, estimated, 800 of it for the messages from other chats waiting here.",
    );
    /* None waiting, or a count that isn't one: no part. */
    expect(meterFigures(CONTEXT, 0, 0, 0).used).toBe(12400);
    expect(meterFigures(CONTEXT, 0, 0, Number.NaN).used).toBe(12400);
    expect(meterFigures(CONTEXT, 0, 0, -5).mailEstimate).toBe(0);
  });

  it("red only because of the waiting notes says so, not that the message won't fit", () => {
    const small = { ...CONTEXT, context_length: 13_000, reserved: 500 };
    /* 12,400 of 12,500 without the notes; 13,200 with them. */
    const byMail = meterFigures(small, 0, 0, 800);
    expect(meterBand(byMail.used, byMail.room)).toBe("red");
    expect(redAdvice(byMail)).toBe(MAIL_RED_ADVICE);
    expect(MAIL_RED_ADVICE).toContain("Don't send");
    /* Control: the message itself doesn't fit. */
    const byMessage = meterFigures(small, 800, 0, 800);
    expect(meterBand(byMessage.used, byMessage.room)).toBe("red");
    expect(redAdvice(byMessage)).toBe(RED_ADVICE);
  });

  it("estimate: says the model has not reported yet", () => {
    const figures = meterFigures({ ...CONTEXT, measured: null, source: "estimate" }, 0);
    expect(meterLabel(figures)).toBe("400 / 127k tokens");
    expect(meterTitle(figures)).toBe("Not yet counted by the model. Roughly 400 of 126,720, estimated.");
  });

  it("a stale measured count with source estimate is treated as an estimate", () => {
    /* The server nulls `measured` after a compaction; should a payload ever
     * carry both, `source` decides. */
    const figures = meterFigures({ ...CONTEXT, source: "estimate" }, 0);
    expect(meterLabel(figures)).toBe("12.4k / 127k tokens");
    expect(meterTitle(figures)).toContain("Not yet counted by the model.");
  });
});

describe("compactDisabledReason (M5.3: the server's plan, no client mirror)", () => {
  const offered = { kept_exchanges: 2, blocked: null } as const;
  const base = { generating: false, compacting: false, unavailable: false, plan: offered };

  it("offered when nothing blocks it", () => {
    expect(compactDisabledReason(base)).toBeNull();
    expect(compactDisabledReason({ ...base, plan: { kept_exchanges: 1, blocked: null } })).toBeNull();
    expect(compactDisabledReason({ ...base, plan: { kept_exchanges: 0, blocked: null } })).toBeNull();
  });

  it("in flight wins, naming a compaction over a send", () => {
    expect(compactDisabledReason({ ...base, generating: true })).toBe(COMPACT_BLOCKED.generating);
    expect(compactDisabledReason({ ...base, generating: true, compacting: true })).toBe(
      COMPACT_BLOCKED.compacting,
    );
    /* Even when the plan would also block. */
    expect(
      compactDisabledReason({
        ...base,
        generating: true,
        plan: { kept_exchanges: null, blocked: "too_short" },
      }),
    ).toBe(COMPACT_BLOCKED.generating);
  });

  it("then unavailable — a missing plan (no model row) reads the same", () => {
    expect(compactDisabledReason({ ...base, unavailable: true })).toBe(COMPACT_BLOCKED.unavailable);
    expect(compactDisabledReason({ ...base, plan: null })).toBe(COMPACT_BLOCKED.unavailable);
  });

  it("then the server's reason: too short, unchanged, or no room at any rung", () => {
    expect(COMPACT_BLOCKED.noRoom).toMatch(/Cannot compact in one pass/);
    expect(
      compactDisabledReason({ ...base, plan: { kept_exchanges: null, blocked: "too_short" } }),
    ).toBe(COMPACT_BLOCKED.tooShort);
    expect(
      compactDisabledReason({ ...base, plan: { kept_exchanges: null, blocked: "unchanged" } }),
    ).toBe(COMPACT_BLOCKED.unchanged);
    expect(
      compactDisabledReason({ ...base, plan: { kept_exchanges: null, blocked: "no_room" } }),
    ).toBe(COMPACT_BLOCKED.noRoom);
  });
});

describe("compactConfirmText", () => {
  it("is null for the normal rung and for anything blocked, and names the loss otherwise", () => {
    expect(compactConfirmText(null)).toBeNull();
    expect(compactConfirmText({ kept_exchanges: 2, blocked: null })).toBeNull();
    expect(compactConfirmText({ kept_exchanges: null, blocked: "no_room" })).toBeNull();
    expect(compactConfirmText({ kept_exchanges: 1, blocked: null })).toMatch(
      /everything but the latest exchange will be summarized/,
    );
    expect(compactConfirmText({ kept_exchanges: 0, blocked: null })).toMatch(
      /the latest exchange included, will be summarized/,
    );
  });
});
