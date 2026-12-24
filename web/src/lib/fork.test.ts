import { describe, expect, it } from "vitest";
import { forkCopyText, forkedFromText, forkFitText, forkLeaveOutText, forkMailText, forkTitle, TITLE_MAX } from "./fork";

const CHECK = {
  fits: false,
  estimate: 12345,
  room: 8000,
  context_length: 9000,
  reserved: 1000,
  leave_out: null,
  copied_turns: 4,
  draft_attachments: 0,
  other_endpoint: null,
  replays_reasoning: false,
};

describe("fork words", () => {
  it("suggests the title with (fork), clipped to the limit", () => {
    expect(forkTitle("Notes")).toBe("Notes (fork)");
    const long = forkTitle("x".repeat(80));
    expect(long.length).toBe(TITLE_MAX);
    expect(long.endsWith("… (fork)")).toBe(true);
  });

  it("says what is copied and what becomes the draft", () => {
    expect(forkCopyText(1, false, 0)).toBe("Copies 1 exchange.");
    expect(forkCopyText(0, true, 0)).toBe("Nothing before it is copied. Your message becomes the new chat's draft.");
    expect(forkCopyText(3, true, 1)).toContain("Its attachment isn't copied — attach it again.");
  });

  it("gives the numbers when too long, with or without a way to leave out", () => {
    expect(forkFitText(CHECK, "Tiny")).toBe(
      "About 12,345 tokens; Tiny holds 8,000. Fork from an earlier message instead.",
    );
    expect(forkFitText({ ...CHECK, leave_out: { left_out: 2, kept: 1, estimate: 1 } }, "Tiny")).toMatch(/, or:$/);
    expect(forkLeaveOutText({ left_out: 1, kept: 3 })).toBe(
      "the oldest exchange stays shown but isn't sent; the newest 3 are.",
    );
    expect(forkLeaveOutText({ left_out: 2, kept: 1 })).toBe(
      "the oldest 2 exchanges stay shown but aren't sent; only the newest is.",
    );
  });

  it("names the source, with or without a number", () => {
    expect(forkedFromText(3, "Plan")).toBe("Copied from chat #3 “Plan”");
    expect(forkedFromText(null, "Plan")).toBe("Copied from “Plan”");
  });

  it("says where earlier mail stays, with or without a number", () => {
    expect(forkMailText(3)).toBe("Mail sent before this point stays with chat #3.");
    expect(forkMailText(null)).toBe("Mail sent before this point stays with the chat it was copied from.");
  });
});
