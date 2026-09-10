/* The pure rules behind the M3.5 reasoning control: which control a shape
 * gets, how a level resolves against the row's current levels, the switch's
 * checkbox ↔ level mapping, and the transcript meta-line rule. */
import { describe, expect, it } from "vitest";
import type { ReasoningConfig } from "./api";
import {
  controlFor,
  reasoningMetaLabel,
  resolveLevel,
  staleLevelNotice,
  switchChecked,
  switchLevel,
} from "./reasoningControl";

const SWITCH: ReasoningConfig = { shape: "switch", levels: ["off", "on"], default: "off" };
const DIAL: ReasoningConfig = { shape: "dial", levels: ["low", "medium", "high"], default: "medium" };
const ALWAYS_ON: ReasoningConfig = { shape: "none", levels: ["on"], default: "on" };

describe("controlFor", () => {
  it("switch → checkbox, dial → select, none and a gone row → no control", () => {
    expect(controlFor(SWITCH)).toBe("switch");
    expect(controlFor(DIAL)).toBe("dial");
    expect(controlFor(ALWAYS_ON)).toBeNull();
    expect(controlFor(null)).toBeNull();
    expect(controlFor(undefined)).toBeNull();
  });
});

describe("resolveLevel", () => {
  it("keeps a level the row still has and falls back to the default otherwise", () => {
    expect(resolveLevel(DIAL, "high")).toBe("high");
    expect(resolveLevel(DIAL, "medium")).toBe("medium");
    /* A pre-M3.5 or reclassified level: the default, never a guess. */
    expect(resolveLevel(DIAL, "on")).toBe("medium");
    expect(resolveLevel(DIAL, null)).toBe("medium");
    expect(resolveLevel(DIAL, undefined)).toBe("medium");
    expect(resolveLevel(SWITCH, "on")).toBe("on");
    expect(resolveLevel(SWITCH, "low")).toBe("off");
    expect(resolveLevel(ALWAYS_ON, "off")).toBe("on");
  });

  it("is null without a config (the row is gone)", () => {
    expect(resolveLevel(null, "high")).toBeNull();
    expect(resolveLevel(undefined, null)).toBeNull();
  });
});

describe("switch mapping", () => {
  it("checked is exactly the on level, and round-trips", () => {
    expect(switchChecked("on")).toBe(true);
    expect(switchChecked("off")).toBe(false);
    expect(switchChecked(null)).toBe(false);
    expect(switchLevel(true)).toBe("on");
    expect(switchLevel(false)).toBe("off");
    expect(switchChecked(switchLevel(true))).toBe(true);
  });
});

describe("staleLevelNotice", () => {
  it("names the level the composer was reset to", () => {
    expect(staleLevelNotice("medium")).toContain('"medium"');
    expect(staleLevelNotice("medium")).toContain("no longer exists");
  });
});

describe("reasoningMetaLabel", () => {
  it("shows the level for switch and dial rows", () => {
    expect(reasoningMetaLabel({ reasoning_level: "high", reasoning_enabled: true }, DIAL)).toBe(
      "reasoning: high",
    );
    expect(reasoningMetaLabel({ reasoning_level: "off", reasoning_enabled: false }, SWITCH)).toBe(
      "reasoning: off",
    );
    /* The trace boolean does not override the level. */
    expect(reasoningMetaLabel({ reasoning_level: "low", reasoning_enabled: false }, DIAL)).toBe(
      "reasoning: low",
    );
  });

  it("shows nothing for a none row, whatever the trace boolean says", () => {
    expect(
      reasoningMetaLabel({ reasoning_level: "on", reasoning_enabled: true }, ALWAYS_ON),
    ).toBeNull();
    expect(
      reasoningMetaLabel({ reasoning_level: "off", reasoning_enabled: false }, {
        shape: "none",
        levels: ["off"],
        default: "off",
      }),
    ).toBeNull();
  });

  it("falls back to the M1 boolean on a pre-M3.5 row (NULL level)", () => {
    expect(reasoningMetaLabel({ reasoning_level: null, reasoning_enabled: true }, DIAL)).toBe(
      "reasoning on",
    );
    expect(reasoningMetaLabel({ reasoning_level: null, reasoning_enabled: false }, DIAL)).toBeNull();
    expect(reasoningMetaLabel({ reasoning_level: null, reasoning_enabled: true }, null)).toBe(
      "reasoning on",
    );
  });

  it("with the row gone the shape is unknown, so a stored level is shown", () => {
    expect(reasoningMetaLabel({ reasoning_level: "on", reasoning_enabled: true }, null)).toBe(
      "reasoning: on",
    );
  });
});
