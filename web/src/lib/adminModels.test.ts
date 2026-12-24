// @vitest-environment node
/* The pure helpers behind the admin UI: the client-side discovery merge and
 * its transitions after a row upsert/delete (the table updates without a
 * re-probing GET), status badges, the endpoint and model-settings forms'
 * validation and wire payloads — context_length mandatory, the api_key
 * keep/replace/clear semantics — and, since M3.5, the per-model reasoning
 * struct: preset matching (Custom = no match), the struct editor's reshape
 * and validation rules mirroring the server's 422s, the derived verified
 * badge's wording, the wizard report's tolerant readers pinned to the
 * measured series and the context-length probe's wording — the number
 * offered, why a run was inconclusive — plus the model-row id and the
 * cap-parameter chip names. The error wording, prompt-list order and
 * excerpt live in format.ts (format.test.ts); plainLeftClick in router.ts
 * (router.test.ts). */
import { describe, expect, it } from "vitest";
import type {
  AdminEndpointDetail,
  AdminModelEntry,
  ContextProbeResult,
  ContextProbeStep,
  ModelSettings,
  ReasoningPreset,
  ReasoningStruct,
  WizardReport,
} from "./api";
import {
  ALWAYS_ON,
  apiKeyForUpdate,
  applyProposal,
  badgeFor,
  canEnable,
  CAP_PARAM_NAMES,
  defaultOutputCap,
  endpointDeleteText,
  outputCapHint,
  cellText,
  elapsedLabel,
  emptyEndpointForm,
  endpointFormFrom,
  endpointPayload,
  endpointSummary,
  fillReasoning,
  flagText,
  formStruct,
  fragmentText,
  hasErrors,
  LEVEL_ID_MAX,
  levelsText,
  listedModels,
  matchingPreset,
  matrixHeading,
  mergeModels,
  modelCounts,
  modelFormFrom,
  modelPayload,
  modelRowId,
  noRuns,
  parseLevels,
  parsePositiveInt,
  pictureCost,
  pictureRows,
  picturesRefused,
  pictureUsageSeen,
  PROBE_ALREADY_RUNNING,
  PROBE_COST_NOTE,
  probeOutcomeClass,
  probeStepText,
  probeVerdict,
  RESERVED_FRAGMENT_KEYS,
  TEMPLATE_RESERVED_KEYS,
  reasoningStructOf,
  reasoningSummary,
  reshapeForm,
  runningSteps,
  stepExtras,
  stepMatrix,
  stepNote,
  stepSeries,
  structEquals,
  toolsRefused,
  unmeasuredLabel,
  unmeasuredNote,
  validateEndpointForm,
  validateFragment,
  validateModelForm,
  validateReasoning,
  verifiedBadge,
  withFragmentTexts,
  withoutSettings,
  withSettings,
  WIZARD_STEP_IDS,
  wizardConfirmText,
  wizardStepLabel,
  wizardSummary,
  PROBE_STOPPED_EARLY_NOTE,
  probeInFlightText,
} from "./adminModels";

/* The shipped catalogue as GET /api/admin/reasoning-presets serves it. */
const PRESETS: ReasoningPreset[] = [
  {
    id: "switch_enable_thinking",
    label: "Switch — enable_thinking",
    description: "vLLM/SGLang chat_template_kwargs; a true off exists.",
    values: {
      reasoning_shape: "switch",
      reasoning_levels: ["off", "on"],
      reasoning_default: "off",
      reasoning_fragments: {
        off: { chat_template_kwargs: { enable_thinking: false } },
        on: { chat_template_kwargs: { enable_thinking: true } },
      },
      resend_reasoning: false,
    },
  },
  {
    id: "dial_reasoning_effort",
    label: "Dial — reasoning_effort low/medium/high",
    description: "harmony, gpt-oss style; no off.",
    values: {
      reasoning_shape: "dial",
      reasoning_levels: ["low", "medium", "high"],
      reasoning_default: "medium",
      reasoning_fragments: {
        low: { reasoning_effort: "low" },
        medium: { reasoning_effort: "medium" },
        high: { reasoning_effort: "high" },
      },
      resend_reasoning: false,
    },
  },
  {
    id: "dial_reasoning_effort_replay",
    label: "Dial + replay prior reasoning",
    description: "the dial with prior reasoning replayed.",
    values: {
      reasoning_shape: "dial",
      reasoning_levels: ["low", "medium", "high"],
      reasoning_default: "high",
      reasoning_fragments: {
        low: { reasoning_effort: "low" },
        medium: { reasoning_effort: "medium" },
        high: { reasoning_effort: "high" },
      },
      resend_reasoning: true,
    },
  },
  {
    id: "always_on",
    label: "Always on (no control)",
    description: "One level, on, empty fragment.",
    values: {
      reasoning_shape: "none",
      reasoning_levels: ["on"],
      reasoning_default: "on",
      reasoning_fragments: { on: {} },
      resend_reasoning: false,
    },
  },
  {
    id: "no_reasoning",
    label: "No reasoning",
    description: "One level, off, empty fragment.",
    values: {
      reasoning_shape: "none",
      reasoning_levels: ["off"],
      reasoning_default: "off",
      reasoning_fragments: { off: {} },
      resend_reasoning: false,
    },
  },
];

function preset(id: string): ReasoningStruct {
  const entry = PRESETS.find((candidate) => candidate.id === id);
  if (entry === undefined) throw new Error(`no preset ${id}`);
  return entry.values;
}

function row(model: string, extra: Partial<ModelSettings> = {}): ModelSettings {
  return {
    id: `s-${model}`,
    endpoint_id: "e1",
    model,
    enabled: false,
    context_length: 32768,
    vision: false,
    tools: false,
    max_output_tokens: 4096,
    display_name: null,
    ...ALWAYS_ON,
    verified: { status: "unverified", unmeasured: [], ran_at: null },
    ...extra,
  };
}

function statuses(models: AdminModelEntry[]): Record<string, string> {
  return Object.fromEntries(models.map((entry) => [entry.model, entry.status]));
}

describe("discovery merge", () => {
  it("unions listed models and rows, sorted, with the server's statuses", () => {
    const merged = mergeModels(["beta", "alpha"], [row("beta", { enabled: true }), row("gamma")]);
    expect(merged.map((entry) => entry.model)).toEqual(["alpha", "beta", "gamma"]);
    expect(statuses(merged)).toEqual({ alpha: "new", beta: "ok", gamma: "not_listed" });
    expect(merged[0]).toEqual({
      model: "alpha",
      status: "new",
      enabled: false,
      settings: null,
      runs: noRuns(),
    });
    expect(merged[1].enabled).toBe(true);
    expect(merged[2].settings?.model).toBe("gamma");
  });

  it("listedModels excludes only not_listed entries", () => {
    const merged = mergeModels(["a", "b"], [row("b"), row("c")]);
    expect(listedModels(merged)).toEqual(["a", "b"]);
  });

  it("withSettings: new → ok, replaces an existing row, and an unlisted model appears not_listed", () => {
    const merged = mergeModels(["a", "b"], [row("b")]);
    const afterA = withSettings(merged, row("a", { enabled: true }));
    expect(statuses(afterA)).toEqual({ a: "ok", b: "ok" });
    expect(afterA[0].enabled).toBe(true);

    const replaced = withSettings(afterA, row("b", { context_length: 8 }));
    expect(replaced.find((entry) => entry.model === "b")?.settings?.context_length).toBe(8);
    expect(replaced).toHaveLength(2);

    const ahead = withSettings(replaced, row("zeta"));
    expect(statuses(ahead)).toEqual({ a: "ok", b: "ok", zeta: "not_listed" });
  });

  it("withoutSettings: ok → new, not_listed → gone, new untouched", () => {
    const merged = mergeModels(["a", "b"], [row("b"), row("c")]);
    const dropB = withoutSettings(merged, "b");
    expect(statuses(dropB)).toEqual({ a: "new", b: "new", c: "not_listed" });
    expect(dropB.find((entry) => entry.model === "b")).toEqual({
      model: "b",
      status: "new",
      enabled: false,
      settings: null,
      runs: noRuns(),
    });
    const dropC = withoutSettings(dropB, "c");
    expect(statuses(dropC)).toEqual({ a: "new", b: "new" });
    /* Deleting a row that does not exist changes nothing. */
    expect(withoutSettings(dropC, "a")).toEqual(dropC);
  });

  it("badges and counts", () => {
    expect(badgeFor("new").label).toBe("new");
    expect(badgeFor("ok").label).toBe("ok");
    expect(badgeFor("not_listed").label).toBe("not listed");
    for (const status of ["new", "ok", "not_listed"] as const) {
      expect(badgeFor(status).title.length).toBeGreaterThan(10);
    }
    const merged = mergeModels(["a", "b"], [row("b", { enabled: true }), row("c")]);
    expect(modelCounts(merged)).toEqual({ configured: 2, enabled: 1, listed: 2 });
  });

  it("endpointSummary reads differently for reachable and unreachable", () => {
    const base = {
      id: "e1",
      name: "E",
      base_url: "http://h",
      api_key: null,
      output_cap_param: "max_tokens",
      send_include_usage: true,
      created_at: "2026-09-01T00:00:00Z",
    };
    const models = mergeModels(["a", "b"], [row("b", { enabled: true }), row("c")]);
    const up: AdminEndpointDetail = { ...base, reachable: true, models };
    expect(endpointSummary(up)).toBe("Reachable · 2 listed · 1 enabled");
    const down: AdminEndpointDetail = {
      ...base,
      reachable: false,
      models: mergeModels([], [row("b", { enabled: true }), row("c")]),
    };
    expect(endpointSummary(down)).toBe("Unreachable · 1 enabled of 2 configured");
  });
});

describe("reasoning struct", () => {
  it("reasoningStructOf takes the five fields and nothing else, as a copy", () => {
    const settings = row("m", { ...preset("switch_enable_thinking"), enabled: true });
    const struct = reasoningStructOf(settings);
    expect(struct).toEqual(preset("switch_enable_thinking"));
    expect(Object.keys(struct).sort()).toEqual([
      "reasoning_default",
      "reasoning_fragments",
      "reasoning_levels",
      "reasoning_shape",
      "resend_reasoning",
    ]);
    struct.reasoning_levels.push("x");
    expect(settings.reasoning_levels).toEqual(["off", "on"]);
  });

  it("structEquals: fragments compare by value (key order free), levels in order", () => {
    const a = preset("switch_enable_thinking");
    const reordered: ReasoningStruct = {
      ...a,
      reasoning_fragments: {
        on: { chat_template_kwargs: { enable_thinking: true } },
        off: { chat_template_kwargs: { enable_thinking: false } },
      },
    };
    expect(structEquals(a, reordered)).toBe(true);
    expect(structEquals(a, { ...a, reasoning_levels: ["on", "off"] })).toBe(false);
    expect(structEquals(a, { ...a, reasoning_default: "on" })).toBe(false);
    expect(structEquals(a, { ...a, resend_reasoning: true })).toBe(false);
    expect(
      structEquals(a, {
        ...a,
        reasoning_fragments: { ...a.reasoning_fragments, on: { enable_thinking: true } },
      }),
    ).toBe(false);
    /* The two `none` presets differ by level id only — never equal. */
    expect(structEquals(preset("always_on"), preset("no_reasoning"))).toBe(false);
  });

  it("matchingPreset names the equal preset, Custom (null) otherwise", () => {
    for (const entry of PRESETS) {
      expect(matchingPreset(PRESETS, entry.values)).toBe(entry.id);
    }
    const edited: ReasoningStruct = {
      ...preset("dial_reasoning_effort"),
      reasoning_fragments: {
        low: { reasoning_effort: "low" },
        medium: { reasoning_effort: "medium" },
        high: { reasoning_effort: "high", extra: 1 },
      },
    };
    expect(matchingPreset(PRESETS, edited)).toBeNull();
    expect(matchingPreset(PRESETS, null)).toBeNull();
    expect(matchingPreset([], preset("always_on"))).toBeNull();
  });

  it("reasoningSummary is the table's one-liner per shape", () => {
    expect(reasoningSummary(preset("switch_enable_thinking"))).toBe("switch · default off");
    expect(reasoningSummary(preset("dial_reasoning_effort"))).toBe(
      "dial low / medium / high · default medium",
    );
    expect(reasoningSummary(preset("always_on"))).toBe("always on");
    expect(reasoningSummary(preset("no_reasoning"))).toBe("no reasoning");
  });
});

describe("verified badge", () => {
  it("reads verified / verified except: <list> / unverified, with a title each", () => {
    const verified = verifiedBadge({
      status: "verified",
      unmeasured: [],
      ran_at: "2026-09-03T10:00:00Z",
    });
    expect(verified.status).toBe("verified");
    expect(verified.label).toBe("verified");

    const partial = verifiedBadge({
      status: "partial",
      unmeasured: ["resend_reasoning"],
      ran_at: "2026-09-03T10:00:00Z",
    });
    expect(partial.status).toBe("partial");
    expect(partial.label).toBe("verified except: replay");

    const never = verifiedBadge({
      status: "unverified",
      unmeasured: [],
      ran_at: null,
    });
    expect(never.label).toBe("unverified");
    expect(never.title).toMatch(/not run/);
    const drifted = verifiedBadge({
      status: "unverified",
      unmeasured: [],
      ran_at: "2026-09-03T10:00:00Z",
    });
    expect(drifted.label).toBe("unverified");
    expect(drifted.title).toMatch(/differs/);
    /* A pre-M3.5 payload without the field is unverified, not a crash. */
    expect(verifiedBadge(undefined).label).toBe("unverified");
    expect(verifiedBadge(null).status).toBe("unverified");
  });

  it("a payload still carrying an older server's default_differs is read as its status alone", () => {
    /* The side note is gone; an older server's extra field changes nothing. */
    const stale = { status: "verified", unmeasured: [], ran_at: "2026-09-03T10:00:00Z", default_differs: true };
    const badge = verifiedBadge(stale as unknown as Parameters<typeof verifiedBadge>[0]);
    expect(badge.status).toBe("verified");
    expect(badge.label).toBe("verified");
    expect("note" in badge).toBe(false);
  });

  it("unmeasuredLabel words the field ids and passes unknown ones through", () => {
    /* The server's vocabulary, and only it: reasoning / resend_reasoning /
     * vision. */
    expect(unmeasuredLabel("resend_reasoning")).toBe("replay");
    expect(unmeasuredLabel("reasoning")).toBe("reasoning");
    expect(unmeasuredLabel("vision")).toBe("vision");
    expect(unmeasuredLabel("tools")).toBe("tools");
    expect(unmeasuredLabel("something_new")).toBe("something_new");
  });

  it("a run from before the tools step reads verified except: tools", () => {
    const old = verifiedBadge({ status: "partial", unmeasured: ["tools"], ran_at: "2026-09-03T10:00:00Z" });
    expect(old.status).toBe("partial");
    expect(old.label).toBe("verified except: tools");
    expect(
      verifiedBadge({ status: "partial", unmeasured: ["resend_reasoning", "tools"], ran_at: null }).label,
    ).toBe("verified except: replay, tools");
  });
});

describe("endpoint form", () => {
  it("validates name, an http(s) base URL without /v1 and the cap parameter — no fragments", () => {
    const empty = validateEndpointForm({ ...emptyEndpointForm(), output_cap_param: " " });
    expect(Object.keys(empty).sort()).toEqual(["base_url", "name", "output_cap_param"]);

    const form = { ...emptyEndpointForm(), name: "E", base_url: "localhost:8000" };
    expect(validateEndpointForm(form).base_url).toMatch(/http\(s\)/);
    expect(validateEndpointForm({ ...form, base_url: "ftp://h" }).base_url).toMatch(/http\(s\)/);
    expect(validateEndpointForm({ ...form, base_url: "http://h:8000/v1" }).base_url).toMatch(/\/v1/);
    expect(validateEndpointForm({ ...form, base_url: "http://h:8000/v1/" }).base_url).toMatch(
      /\/v1/,
    );
    expect(hasErrors(validateEndpointForm({ ...form, base_url: "http://h:8000" }))).toBe(false);
    expect(hasErrors(validateEndpointForm({ ...form, base_url: " https://h/x " }))).toBe(false);
    expect(Object.keys(emptyEndpointForm())).not.toContain("reasoning_on_json");
  });

  it("api_key: null keeps, '' clears, text replaces; clear wins over text", () => {
    expect(apiKeyForUpdate("", false)).toBeNull();
    expect(apiKeyForUpdate("sk-1", false)).toBe("sk-1");
    expect(apiKeyForUpdate("", true)).toBe("");
    expect(apiKeyForUpdate("sk-1", true)).toBe("");
  });

  it("endpointPayload trims, applies the create/update key semantics and carries no fragments", () => {
    const form = {
      ...emptyEndpointForm(),
      name: " E ",
      base_url: " http://h:8000 ",
      output_cap_param: " max_completion_tokens ",
      send_include_usage: false,
    };
    expect(endpointPayload(form, "create")).toEqual({
      name: "E",
      base_url: "http://h:8000",
      api_key: null,
      output_cap_param: "max_completion_tokens",
      send_include_usage: false,
    });
    expect(endpointPayload({ ...form, api_key: "k" }, "create").api_key).toBe("k");
    expect(endpointPayload(form, "update").api_key).toBeNull();
    expect(endpointPayload({ ...form, api_key: "k" }, "update").api_key).toBe("k");
    expect(endpointPayload({ ...form, api_key: "k", clear_api_key: true }, "update").api_key).toBe(
      "",
    );
  });

  it("endpointFormFrom never carries the masked key into the field", () => {
    const form = endpointFormFrom({
      id: "e1",
      name: "E",
      base_url: "http://h",
      api_key: "****abcd",
      output_cap_param: "max_tokens",
      send_include_usage: false,
      created_at: "2026-09-01T00:00:00Z",
    });
    expect(form.api_key).toBe("");
    expect(form.clear_api_key).toBe(false);
    expect(form.send_include_usage).toBe(false);
  });
});

describe("model settings form", () => {
  it("parsePositiveInt accepts whole positive numbers only", () => {
    expect(parsePositiveInt("8192")).toBe(8192);
    expect(parsePositiveInt(" 42 ")).toBe(42);
    expect(parsePositiveInt("0")).toBeNull();
    expect(parsePositiveInt("-1")).toBeNull();
    expect(parsePositiveInt("1.5")).toBeNull();
    expect(parsePositiveInt("1e3")).toBeNull();
    expect(parsePositiveInt("")).toBeNull();
    expect(parsePositiveInt("abc")).toBeNull();
    expect(parsePositiveInt("9007199254740993")).toBeNull();
  });

  it("a fresh form has the server defaults (Always on) and cannot enable without a context length", () => {
    const form = modelFormFrom(null);
    expect(form).toEqual({
      enabled: false,
      context_length: "",
      vision: false,
      tools: false,
      tool_pictures: false,
      picture_tokens: null,
      max_output_tokens: "", // M5.2: blank = the server's default (a quarter of the window)
      display_name: "",
      reasoning_shape: "none",
      reasoning_levels: "on",
      reasoning_default: "on",
      reasoning_fragments: { on: "{}" },
      resend_reasoning: false,
    });
    expect(formStruct(form)).toEqual(ALWAYS_ON);
    expect(canEnable(form)).toBe(false);
    const errors = validateModelForm({ ...form, enabled: true });
    expect(errors.context_length).toMatch(/required/);
    expect(Object.keys(errors)).toEqual(["context_length"]);
    expect(validateModelForm({ ...form, context_length: "x" }).context_length).toMatch(
      /positive whole number/,
    );
    expect(canEnable({ ...form, context_length: "8192" })).toBe(true);
    expect(hasErrors(validateModelForm({ ...form, context_length: "8192" }))).toBe(false);
  });

  it("validates the one cap: blank is the default, else a positive number", () => {
    const base = { ...modelFormFrom(null), context_length: "8192" };
    expect(validateModelForm({ ...base, max_output_tokens: "0" }).max_output_tokens).toMatch(
      /positive whole number/,
    );
    expect(validateModelForm({ ...base, max_output_tokens: "x" }).max_output_tokens).toBeDefined();
    expect(hasErrors(validateModelForm(base))).toBe(false); // blank
    expect(hasErrors(validateModelForm({ ...base, max_output_tokens: " " }))).toBe(false);
    /* Blank is OMITTED from the payload — the server fills its default —
     * and a number goes through as one. */
    expect("max_output_tokens" in modelPayload({ ...base, context_length: "8192" })).toBe(false);
    expect(modelPayload({ ...base, max_output_tokens: "1500" }).max_output_tokens).toBe(1500);
  });

  it("the cap may be at most half the context length (the server's rule too, M5.2)", () => {
    /* The cap is reserved out of the window on every send; more than half
     * of it leaves too little for the conversation. */
    const small = { ...modelFormFrom(null), context_length: "4096" };
    expect(hasErrors(validateModelForm(small))).toBe(false); // blank: the server's quarter
    expect(hasErrors(validateModelForm({ ...small, max_output_tokens: "2048" }))).toBe(false);
    for (const cap of ["2049", "4096", "8192"]) {
      expect(validateModelForm({ ...small, max_output_tokens: cap }).max_output_tokens).toMatch(
        /at most half the context length \(2,048\)/,
      );
    }
    /* Without a parseable context the cap gets only its own check. */
    expect(
      validateModelForm({ ...small, context_length: "", max_output_tokens: "4096" }).max_output_tokens,
    ).toBeUndefined();
  });

  it("levels are comma-separated text; fragments are per-level JSON text", () => {
    expect(parseLevels(" low, medium ,high,, ")).toEqual(["low", "medium", "high"]);
    expect(parseLevels("")).toEqual([]);
    expect(levelsText(["off", "on"])).toBe("off, on");
    const form = modelFormFrom(null);
    expect(fragmentText(form, "on")).toBe("{}");
    expect(fragmentText(form, "never-typed")).toBe("{}");
    expect(withFragmentTexts({ on: '{"a":1}' }, ["on", "off"])).toEqual({ on: '{"a":1}', off: "{}" });
  });

  it("round-trips a row and builds the PUT body with the struct explicit and fragments parsed", () => {
    const settings = row("m", {
      ...preset("switch_enable_thinking"),
      enabled: true,
      context_length: 8192,
      vision: true,
      tools: true,
      display_name: "M",
    });
    const form = modelFormFrom(settings);
    expect(form.reasoning_shape).toBe("switch");
    expect(form.reasoning_levels).toBe("off, on");
    expect(form.reasoning_default).toBe("off");
    expect(form.reasoning_fragments).toEqual({
      off: '{"chat_template_kwargs":{"enable_thinking":false}}',
      on: '{"chat_template_kwargs":{"enable_thinking":true}}',
    });
    expect(modelPayload(form)).toEqual({
      enabled: true,
      context_length: 8192,
      vision: true,
      tools: true,
      tool_pictures: false,
      max_output_tokens: 4096,
      display_name: "M",
      ...preset("switch_enable_thinking"),
    });
    expect(modelPayload({ ...form, display_name: "  " }).display_name).toBeNull();
    expect(() => modelPayload({ ...form, context_length: "" })).toThrow(/context_length/);
    expect(() => modelPayload({ ...form, reasoning_default: "maybe" })).toThrow(/reasoning/);
    /* Fragment texts for levels no longer listed are kept in the form but
     * never sent. */
    const dial = reshapeForm({ ...modelFormFrom(null), context_length: "8192" }, "dial");
    expect(dial.reasoning_fragments.on).toBe("{}");
    expect(Object.keys(modelPayload(dial).reasoning_fragments ?? {})).toEqual([
      "low",
      "medium",
      "high",
    ]);
  });

  it("fillReasoning copies a preset's struct in and leaves the other fields alone", () => {
    const form = { ...modelFormFrom(null), context_length: "8192", vision: true, display_name: "X" };
    const filled = fillReasoning(form, preset("dial_reasoning_effort_replay"));
    expect(filled.context_length).toBe("8192");
    expect(filled.vision).toBe(true);
    expect(filled.display_name).toBe("X");
    expect(filled.reasoning_shape).toBe("dial");
    expect(filled.reasoning_levels).toBe("low, medium, high");
    expect(filled.reasoning_default).toBe("high");
    expect(filled.resend_reasoning).toBe(true);
    expect(filled.reasoning_fragments.high).toBe('{"reasoning_effort":"high"}');
    expect(formStruct(filled)).toEqual(preset("dial_reasoning_effort_replay"));
    /* Not the same object: the preset catalogue is never mutated. */
    filled.reasoning_fragments.high = "{";
    expect(preset("dial_reasoning_effort_replay").reasoning_fragments.high).toEqual({
      reasoning_effort: "high",
    });
  });

  it("applyProposal also takes vision; context length and the caps stay asserted", () => {
    const form = { ...modelFormFrom(null), context_length: "131072", max_output_tokens: "2048" };
    const applied = applyProposal(form, { ...preset("switch_enable_thinking"), vision: true });
    expect(applied.vision).toBe(true);
    expect(applied.context_length).toBe("131072");
    expect(applied.max_output_tokens).toBe("2048");
    expect(formStruct(applied)).toEqual(preset("switch_enable_thinking"));
  });

  it("applyProposal takes the proposed tools both ways; a run older than the tools step leaves the form's", () => {
    const off = { ...modelFormFrom(null), context_length: "8192", tools: false };
    const on = { ...off, tools: true };
    expect(applyProposal(off, { ...ALWAYS_ON, vision: false, tools: true }).tools).toBe(true);
    expect(applyProposal(on, { ...ALWAYS_ON, vision: false, tools: false }).tools).toBe(false);
    /* No key at all: never undefined, never a silent switch-off. */
    expect(applyProposal(on, { ...ALWAYS_ON, vision: false }).tools).toBe(true);
    expect(applyProposal(off, { ...ALWAYS_ON, vision: false }).tools).toBe(false);
    expect(modelPayload(applyProposal(on, { ...ALWAYS_ON, vision: false })).tools).toBe(true);
  });

  it("the form carries the row's tools and always sends them; a row from an older server reads off", () => {
    expect(modelFormFrom(row("m", { tools: true })).tools).toBe(true);
    expect(modelFormFrom(row("m")).tools).toBe(false);
    const older = { ...row("m") } as Partial<ModelSettings>;
    delete older.tools;
    expect(modelFormFrom(older as ModelSettings).tools).toBe(false);
    expect(modelPayload({ ...modelFormFrom(null), context_length: "8192" }).tools).toBe(false);
  });

  it("tool pictures: the row's setting and cost seed the form; the PUT sends pictures only with tools, and an unmeasured cost not at all", () => {
    const form = modelFormFrom(row("m", { tools: true, tool_pictures: true, picture_tokens: 3712 }));
    expect([form.tool_pictures, form.picture_tokens]).toEqual([true, 3712]);
    const older = { ...row("m") } as Partial<ModelSettings>;
    delete older.tool_pictures;
    delete older.picture_tokens;
    expect([modelFormFrom(older as ModelSettings).tool_pictures, modelFormFrom(older as ModelSettings).picture_tokens]).toEqual([false, null]);
    const payload = modelPayload({ ...form, context_length: "8192" });
    expect([payload.tool_pictures, payload.picture_tokens]).toEqual([true, 3712]);
    /* Tools off hides the box, and what is hidden is sent as off. */
    expect(modelPayload({ ...form, tools: false }).tool_pictures).toBe(false);
    expect(modelPayload({ ...form, tool_pictures: false }).tool_pictures).toBe(false);
    /* Not measured: omitted, so the row keeps what it has. */
    expect("picture_tokens" in modelPayload({ ...form, picture_tokens: null })).toBe(false);
  });

  it("applyProposal takes the proposed tool pictures and cost; a run older than the picture step leaves the form's", () => {
    const form = { ...modelFormFrom(null), context_length: "8192", tools: true, tool_pictures: false, picture_tokens: 1500 };
    const measured = applyProposal(form, { ...ALWAYS_ON, vision: true, tools: true, tool_pictures: true, picture_tokens: 1024 });
    expect([measured.tool_pictures, measured.picture_tokens]).toEqual([true, 1024]);
    const refused = applyProposal({ ...form, tool_pictures: true }, { ...ALWAYS_ON, vision: true, tools: true, tool_pictures: false, picture_tokens: null });
    expect([refused.tool_pictures, refused.picture_tokens]).toEqual([false, null]);
    const older = applyProposal({ ...form, tool_pictures: true }, { ...ALWAYS_ON, vision: true, tools: true });
    expect([older.tool_pictures, older.picture_tokens]).toEqual([true, 1500]);
  });

  it("reshapeForm seeds the levels a shape can hold and keeps what fits", () => {
    const base = modelFormFrom(null);
    const asSwitch = reshapeForm(base, "switch");
    expect(asSwitch.reasoning_shape).toBe("switch");
    expect(asSwitch.reasoning_levels).toBe("off, on");
    /* Always on's default, `on`, is a switch level too, so it stays. */
    expect(asSwitch.reasoning_default).toBe("on");
    expect(asSwitch.reasoning_fragments).toEqual({ on: "{}", off: "{}" });
    /* A default that is not a switch level falls to off. */
    expect(
      reshapeForm({ ...base, reasoning_levels: "low, medium", reasoning_default: "medium" }, "switch")
        .reasoning_default,
    ).toBe("off");

    /* One typed level cannot be a dial: the canonical trio, default medium. */
    const asDial = reshapeForm(base, "dial");
    expect(asDial.reasoning_levels).toBe("low, medium, high");
    expect(asDial.reasoning_default).toBe("medium");
    /* Never a guessed key: new levels get an empty fragment. */
    expect(asDial.reasoning_fragments.low).toBe("{}");

    /* Two or more typed levels survive a switch to dial, as does a default
     * among them — a switch's off/on included. */
    expect(reshapeForm(asSwitch, "dial").reasoning_levels).toBe("off, on");
    const custom = { ...base, reasoning_levels: "quick, deep", reasoning_default: "deep" };
    const customDial = reshapeForm(custom, "dial");
    expect(customDial.reasoning_levels).toBe("quick, deep");
    expect(customDial.reasoning_default).toBe("deep");

    /* `none` keeps a lone on/off and otherwise falls back to on. */
    expect(reshapeForm(asDial, "none").reasoning_levels).toBe("on");
    expect(reshapeForm(asDial, "none").reasoning_default).toBe("on");
    const off = { ...base, reasoning_levels: "off", reasoning_default: "off" };
    expect(reshapeForm(off, "none").reasoning_levels).toBe("off");
    expect(reshapeForm(off, "none").reasoning_default).toBe("off");
  });

  it("validateReasoning mirrors the server's struct rules with one message each", () => {
    const base = { ...modelFormFrom(null), context_length: "8192" };
    expect(validateReasoning(base)).toEqual({});

    expect(validateReasoning({ ...base, reasoning_levels: " , " }).reasoning_levels).toMatch(
      /At least one level/,
    );
    expect(
      validateReasoning({ ...base, reasoning_shape: "dial", reasoning_levels: "low, high, low" })
        .reasoning_levels,
    ).toMatch(/distinct/);

    const asSwitch = reshapeForm(base, "switch");
    expect(validateReasoning(asSwitch)).toEqual({});
    expect(
      validateReasoning({ ...asSwitch, reasoning_levels: "on, off", reasoning_default: "on" })
        .reasoning_levels,
    ).toMatch(/"off, on"/);
    expect(validateReasoning({ ...asSwitch, reasoning_levels: "off, on, more" }).reasoning_levels).toMatch(
      /"off, on"/,
    );

    expect(validateReasoning({ ...base, reasoning_levels: "maybe", reasoning_default: "maybe" }).reasoning_levels).toMatch(
      /exactly one level, "on"/,
    );
    expect(validateReasoning({ ...base, reasoning_levels: "on, off" }).reasoning_levels).toMatch(
      /exactly one level/,
    );

    const asDial = reshapeForm(base, "dial");
    expect(validateReasoning(asDial)).toEqual({});
    expect(
      validateReasoning({ ...asDial, reasoning_levels: "low", reasoning_default: "low" }).reasoning_levels,
    ).toMatch(/at least two levels/);

    /* The server bounds a level id at LEVEL_ID_MAX; without this the save
     * came back as a form-level 422 instead of an inline levels error. Only
     * a dial can reach it — switch/none pin their ids to off/on. */
    const longId = "x".repeat(LEVEL_ID_MAX + 1);
    expect(
      validateReasoning({ ...asDial, reasoning_levels: `low, ${longId}`, reasoning_default: "low" })
        .reasoning_levels,
    ).toMatch(/at most 64 characters/);
    expect(
      validateReasoning({
        ...asDial,
        reasoning_levels: `low, ${"x".repeat(LEVEL_ID_MAX)}`,
        reasoning_default: "low",
        reasoning_fragments: { ...asDial.reasoning_fragments, ["x".repeat(LEVEL_ID_MAX)]: "{}" },
      }).reasoning_levels,
    ).toBeUndefined();

    expect(validateReasoning({ ...asDial, reasoning_default: "max" }).reasoning_default).toMatch(
      /one of the levels/,
    );

    const badFragments = {
      ...asDial,
      reasoning_fragments: { ...asDial.reasoning_fragments, low: "{", high: "[]" },
    };
    const problem = validateReasoning(badFragments).reasoning_fragments ?? "";
    expect(problem).toMatch(/Fragment for "low": Not valid JSON/);
    expect(problem).toMatch(/Fragment for "high": Must be a JSON object/);
    /* A stale fragment text for an unlisted level is not validated. */
    expect(
      validateReasoning({ ...asDial, reasoning_fragments: { ...asDial.reasoning_fragments, on: "{" } }),
    ).toEqual({});
    /* validateModelForm carries the same keys. */
    expect(validateModelForm(badFragments).reasoning_fragments).toBe(problem);
    expect(formStruct(badFragments)).toBeNull();
  });

  it("the reserved-key mirror refuses the tools keys, the legacy function-calling pair included", () => {
    expect([...RESERVED_FRAGMENT_KEYS]).toEqual([
      "model",
      "messages",
      "stream",
      "stream_options",
      "n",
      "max_tokens",
      "max_completion_tokens",
      "tools",
      "tool_choice",
      "parallel_tool_calls",
      "functions",
      "function_call",
    ]);
    const base = { ...modelFormFrom(null), context_length: "8192" };
    for (const key of ["tools", "tool_choice", "parallel_tool_calls", "functions", "function_call"]) {
      const problem = validateReasoning({
        ...base,
        reasoning_fragments: { on: JSON.stringify({ [key]: "auto" }) },
      }).reasoning_fragments;
      expect(problem, key).toBe(
        `Fragment for "on": must not set "${key}" — a fragment is merged over the whole request, and that key names the pinned model, the conversation, the transport, the output cap or the tools.`,
      );
    }
    /* Control: a key of the same family that is no request parameter passes. */
    expect(
      validateReasoning({ ...base, reasoning_fragments: { on: '{"tool_use": true}' } }).reasoning_fragments,
    ).toBeUndefined();
  });

  it("the tools keys are refused inside chat_template_kwargs too; the template's own keys pass", () => {
    expect([...TEMPLATE_RESERVED_KEYS]).toEqual(["tools", "tool_choice", "parallel_tool_calls", "functions", "function_call"]);
    const base = { ...modelFormFrom(null), context_length: "8192" };
    for (const key of TEMPLATE_RESERVED_KEYS) {
      const fragment = { chat_template_kwargs: { enable_thinking: true, [key]: [{ type: "function", function: { name: "x" } }] } };
      expect(
        validateReasoning({ ...base, reasoning_fragments: { on: JSON.stringify(fragment) } }).reasoning_fragments,
        key,
      ).toBe(
        `Fragment for "on": must not set "chat_template_kwargs.${key}" — the chat template reads it as the tools, which only the app sets.`,
      );
    }
    /* Controls: the template's thinking switch, and a non-object kwargs left to the server. */
    expect(
      validateReasoning({ ...base, reasoning_fragments: { on: '{"chat_template_kwargs": {"enable_thinking": true}}' } })
        .reasoning_fragments,
    ).toBeUndefined();
    expect(
      validateReasoning({ ...base, reasoning_fragments: { on: '{"chat_template_kwargs": ["tools"]}' } }).reasoning_fragments,
    ).toBeUndefined();
  });

  it("validateFragment accepts objects only", () => {
    expect(validateFragment("{}")).toBeNull();
    expect(validateFragment('{"a": {"b": true}}')).toBeNull();
    expect(validateFragment("[]")).toMatch(/JSON object/);
    expect(validateFragment("null")).toMatch(/JSON object/);
    expect(validateFragment('"x"')).toMatch(/JSON object/);
    expect(validateFragment("{")).toMatch(/^Not valid JSON/);
    expect(validateFragment("")).toMatch(/^Not valid JSON/);
  });
});

describe("wizard report readers", () => {
  it("knows the nine steps in order, the tools and picture steps before the context length, and falls back to the id", () => {
    expect([...WIZARD_STEP_IDS]).toEqual([
      "reachability",
      "cap",
      "usage",
      "shape",
      "vision",
      "replay",
      "tools",
      "tool_pictures",
      "context_length",
    ]);
    expect(wizardStepLabel("cap")).toBe("Cap parameter");
    expect(wizardStepLabel("replay")).toBe("Replay prior reasoning");
    expect(wizardStepLabel("tools")).toBe("Tool calls");
    expect(wizardStepLabel("tool_pictures")).toBe("Tool pictures");
    expect(wizardStepLabel("future_step")).toBe("future_step");
    expect(wizardConfirmText("m")).toMatch(/About 70 requests of up to 1,024 output tokens each/);
    expect(wizardConfirmText("m")).toMatch(/up to 20 of them with page-sized pictures/);
    expect(wizardConfirmText("m")).toMatch(/4–8 minutes/);
  });

  it("runningSteps positions the run: finished, the one in flight, then queued", () => {
    /* Nothing polled yet (the first read, or a run started elsewhere): the
     * run always starts at reachability, so step 1 is the one in flight. */
    const fresh = runningSteps([]);
    expect(fresh.map((step) => step.state)).toEqual([
      "running",
      "queued",
      "queued",
      "queued",
      "queued",
      "queued",
      "queued",
      "queued",
      "queued",
    ]);
    expect(fresh[0]).toMatchObject({ id: "reachability", number: 1, label: "Reachability" });

    const midRun = runningSteps([
      { id: "reachability", status: "pass", detail: "listed; 3 models" },
      { id: "cap", status: "pass", detail: "max_tokens honoured" },
      { id: "usage", status: "fail", detail: "no usage arrived" },
    ]);
    expect(midRun.map((step) => step.state)).toEqual([
      "done",
      "done",
      "done",
      "running",
      "queued",
      "queued",
      "queued",
      "queued",
      "queued",
    ]);
    expect(midRun[2]).toMatchObject({ status: "fail", detail: "no usage arrived" });
    expect(midRun[3]).toMatchObject({ id: "shape", number: 4, status: null, detail: "" });

    /* A run whose last steps were skipped still reports them, so nothing is
     * left showing "running" once every id has landed. */
    const finished = runningSteps(
      WIZARD_STEP_IDS.map((id) => ({ id, status: "skipped" as const, detail: "" })),
    );
    expect(finished.every((step) => step.state === "done")).toBe(true);
  });

  it("stepMatrix reads form -> {cold, warm, outcome}; the gpt-oss dial matrix", () => {
    const data = {
      matrix: {
        plain: { cold: 72, warm: 72, outcome: "present" },
        "enable_thinking=false": { cold: 72, warm: 72, outcome: "present" },
        "enable_thinking=true": { cold: 72, warm: 72, outcome: "present" },
        "reasoning_effort=low": { cold: 39, warm: 39, outcome: "present" },
        "reasoning_effort=medium": { cold: 72, warm: 72, outcome: "present" },
        "reasoning_effort=high": { cold: 275, warm: 275, outcome: "present" },
      },
      channel: "field",
      nearest_plain: "medium",
    };
    const rows = stepMatrix(data);
    expect(rows?.map((row) => row.form)).toEqual([
      "plain",
      "enable_thinking=false",
      "enable_thinking=true",
      "reasoning_effort=low",
      "reasoning_effort=medium",
      "reasoning_effort=high",
    ]);
    expect(rows?.map((row) => row.warm)).toEqual(["72", "72", "72", "39", "72", "275"]);
    expect(rows?.[0]).toEqual({ form: "plain", cold: "72", warm: "72", outcome: "present" });
    expect(stepExtras(data)).toEqual([
      ["channel", "field"],
      ["nearest_plain", "medium"],
    ]);
    /* A rejected form's cells may be text or null. */
    expect(
      stepMatrix({ matrix: { "enable_thinking=false": { cold: null, warm: "HTTP 400", outcome: "rejected" } } }),
    ).toEqual([{ form: "enable_thinking=false", cold: "—", warm: "HTTP 400", outcome: "rejected" }]);
    expect(stepMatrix({ matrix: {} })).toBeNull();
    expect(stepMatrix({ other: 1 })).toBeNull();
    expect(stepMatrix(undefined)).toBeNull();
    expect(stepMatrix("text")).toBeNull();
    /* The server's cells are sample objects: the length for an accepted
     * outcome (the cap marked), the outcome and detail otherwise. */
    const sample = (outcome: string, chars: number, extra: Record<string, unknown> = {}) => ({
      outcome,
      chars,
      finish_reason: outcome === "saturated" ? "length" : "stop",
      channel: "reasoning",
      status: null,
      detail: "",
      usage: null,
      ...extra,
    });
    expect(
      stepMatrix({
        matrix: {
          on: { fragment: {}, cold: sample("present", 538), warm: sample("saturated", 4096), outcome: "saturated" },
          off: { fragment: {}, cold: sample("absent", 0), warm: sample("absent", 0), outcome: "absent" },
          low: {
            fragment: {},
            cold: sample("rejected", 0, { status: 400, detail: "HTTP 400 — unknown field" }),
            warm: sample("timed out", 0, { detail: "timed out after 120 s" }),
            outcome: "timed out",
          },
        },
      }),
    ).toEqual([
      { form: "on", cold: "538", warm: "4096 (saturated)", outcome: "saturated" },
      { form: "off", cold: "0", warm: "0", outcome: "absent" },
      { form: "low", cold: "rejected: HTTP 400 — unknown field", warm: "timed out: timed out after 120 s", outcome: "timed out" },
    ]);
  });

  it("stepSeries reads the replay step's own payload; a replaying model's dies series", () => {
    /* Copied from a wizard run (tests/test_wizard.py's replaying-dial case): `C`/`R`
     * are the WARM runs the verdict reads, `cold` and `saturated` the
     * matching lists — none of which may fall through to a JSON blob. */
    const replay = {
      fragment: { reasoning_effort: "high" },
      C: [785, 0, 0, 0, 0, 0],
      R: [785, 135, 101, 89, 61, 65],
      cold: { C: [701, 0, 0, 0, 0, 0], R: [785, 135, 101, 89, 61, 65] },
      saturated: {
        C: [false, false, false, false, false, false],
        R: [false, false, false, false, false, false],
      },
      verdict: "dies",
    };
    expect(stepSeries(replay)).toEqual([
      { label: "C warm", values: ["785", "0", "0", "0", "0", "0"] },
      { label: "C cold", values: ["701", "0", "0", "0", "0", "0"] },
      { label: "R warm", values: ["785", "135", "101", "89", "61", "65"] },
      { label: "R cold", values: ["785", "135", "101", "89", "61", "65"] },
    ]);
    expect(stepExtras(replay)).toEqual([
      ["fragment", '{"reasoning_effort":"high"}'],
      ["verdict", "dies"],
    ]);
    /* A saturated turn is marked: the shrink rule skips exactly those. */
    const saturating = {
      C: [4096, 300],
      R: [280, 300],
      saturated: { C: [true, false], R: [false, false] },
    };
    expect(stepSeries(saturating)).toEqual([
      { label: "C", values: ["4096 (saturated)", "300"] },
      { label: "R", values: ["280", "300"] },
    ]);
    expect(stepSeries({ C: "not a series" })).toBeNull();
    expect(stepSeries(null)).toBeNull();
  });

  it("the unmeasured line: a default for every field but tools, which keeps the current setting", () => {
    expect(unmeasuredNote(["vision"])).toBe("Not measurable this run: vision — the proposal carries a default there.");
    expect(unmeasuredNote(["tools"])).toBe("Not measurable this run: tools — the proposal keeps the current setting there.");
    expect(unmeasuredNote(["resend_reasoning", "tools"])).toBe(
      "Not measurable this run: replay, tools — the proposal carries a default there (for tools, the current setting).",
    );
  });

  it("tool pictures unmeasured: named in words, and kept at the current setting like tools", () => {
    expect(unmeasuredLabel("tool_pictures")).toBe("tool pictures");
    expect(unmeasuredNote(["tool_pictures"])).toBe(
      "Not measurable this run: tool pictures — the proposal keeps the current setting there.",
    );
    expect(unmeasuredNote(["tools", "tool_pictures"])).toBe(
      "Not measurable this run: tools, tool pictures — the proposal keeps the current setting there.",
    );
    expect(unmeasuredNote(["vision", "tool_pictures"])).toBe(
      "Not measurable this run: vision, tool pictures — the proposal carries a default there (for tool pictures, the current setting).",
    );
    expect(unmeasuredNote(["resend_reasoning", "tools", "tool_pictures"])).toBe(
      "Not measurable this run: replay, tools, tool pictures — the proposal carries a default there (for tools and tool pictures, the current setting).",
    );
    expect(verifiedBadge({ status: "partial", unmeasured: ["tool_pictures"], ran_at: "2026-09-28T00:00:00Z" }).label).toBe(
      "verified except: tool pictures",
    );
  });

  it("the picture step: its levels as rows of pictures seen, its figures never as raw keys, and no usage a caveat", () => {
    const accepted = (usage: Record<string, number> | null) => ({ outcome: "absent", chars: 0, usage });
    const trial = (outcome: string, usage: Record<string, number> | null = { prompt_tokens: 1300 }) => ({
      kind: "split",
      pictures: 1,
      outcome,
      named: outcome === "seen",
      in_order: outcome === "seen",
      per_picture: usage === null ? null : 268,
      request: accepted(usage),
      retry: null,
    });
    const data = {
      tool: "show_picture",
      size: [1448, 2048],
      rounds: 3,
      matrix: {
        off: { fragment: {}, control: accepted({ prompt_tokens: 1032 }), trials: [trial("seen"), trial("seen")], seen: 2, outcome: "seen" },
        on: { fragment: {}, control: accepted({ prompt_tokens: 1032 }), trials: [trial("seen"), trial("not seen")], seen: 1, outcome: "not seen" },
      },
      cost: { measured: 268, picture_tokens: 1024 },
    };
    expect(pictureRows(data)).toEqual([
      { level: "off", seen: "2 of 2", outcome: "seen" },
      { level: "on", seen: "1 of 2", outcome: "not seen" },
    ]);
    expect(pictureRows({ matrix: { off: { outcome: "error" } } })).toEqual([{ level: "off", seen: "—", outcome: "error" }]);
    expect(pictureRows(null)).toBeNull();
    expect(stepExtras(data, "tool_pictures")).toEqual([["tool", "show_picture"]]);
    expect(pictureUsageSeen(data)).toBe(true);
    expect(stepNote(data, "tool_pictures")).toBeNull();
    /* Every accepted request without usage: the caveat. */
    const blind = {
      ...data,
      matrix: { off: { fragment: {}, control: accepted(null), trials: [trial("seen", null), trial("seen", null)], seen: 2, outcome: "seen" } },
      cost: { measured: null, picture_tokens: null },
    };
    expect(pictureUsageSeen(blind)).toBe(false);
    expect(stepNote(blind, "tool_pictures")).toBe("What a picture costs can't be measured on this endpoint (no usage).");
    /* Nothing accepted (every request timed out): nothing to judge by. */
    const dead = { matrix: { off: { control: { outcome: "timed out", usage: null }, trials: [{ outcome: "timed out", request: { outcome: "timed out", usage: null }, retry: null }], seen: 0, outcome: "timed out" } } };
    expect(pictureUsageSeen(dead)).toBeNull();
    expect(stepNote(dead, "tool_pictures")).toBeNull();
    /* A stated usage_seen wins; a skipped step says nothing. */
    expect(pictureUsageSeen({ ...data, usage_seen: false })).toBe(false);
    expect(stepNote(null, "tool_pictures")).toBeNull();
    /* The same keys on another step still show (control), and the tools
     * step's own caveat is unchanged. */
    expect(stepExtras({ cost: 1, rounds: 2 }, "vision")).toEqual([["cost", "1"], ["rounds", "2"]]);
    expect(stepNote({ usage_seen: false }, "tools")).toBe("Truncation can't be detected on this endpoint (no usage).");
    expect(stepNote({ usage_seen: false }, "tool_pictures")).toBe("What a picture costs can't be measured on this endpoint (no usage).");
  });

  it("pictureCost: the counted figure, or that it wasn't measured", () => {
    expect(pictureCost(1024)).toBe("about 1,024 tokens per picture");
    expect(pictureCost(3712)).toBe("about 3,712 tokens per picture");
    expect(pictureCost(null)).toBe("not measured, counted as 1,024 tokens per picture");
    expect(pictureCost(undefined)).toBe("not measured, counted as 1,024 tokens per picture");
  });

  it("picturesRefused: a picture step that failed with a measured false — never skipped, unmeasured, passed or missing", () => {
    const run = (
      status: "pass" | "fail" | "info" | "skipped" | "inconclusive" | null,
      proposed: Record<string, unknown> | null,
      unmeasured: string[] = [],
    ): WizardReport => ({
      ran_at: "2026-09-28T00:00:00Z",
      report: {
        steps: status === null ? [] : [{ id: "tool_pictures", status, detail: "", data: null }],
        endpoint_flags: [],
      },
      proposed: proposed === null ? null : ({ ...ALWAYS_ON, vision: true, tools: true, ...proposed } as WizardReport["proposed"]),
      unmeasured,
    });
    expect(picturesRefused(run("fail", { tool_pictures: false }))).toBe(true);
    expect(picturesRefused(run("info", { tool_pictures: false }))).toBe(true);
    expect(picturesRefused(run("fail", { tool_pictures: false }, ["tool_pictures"]))).toBe(false);
    expect(picturesRefused(run("skipped", { tool_pictures: false }))).toBe(false);
    expect(picturesRefused(run("inconclusive", { tool_pictures: false }, ["tool_pictures"]))).toBe(false);
    expect(picturesRefused(run("pass", { tool_pictures: true }))).toBe(false);
    expect(picturesRefused(run(null, { tool_pictures: false }))).toBe(false);
    expect(picturesRefused(run("fail", null))).toBe(false);
    expect(picturesRefused(null)).toBe(false);
    expect(picturesRefused(undefined)).toBe(false);
  });

  it("the tools step: its matrix is by level, its overhead stays out, and no usage is a caveat", () => {
    const data = {
      tool: "get_code_word",
      matrix: {
        off: {
          fragment: { chat_template_kwargs: { enable_thinking: false } },
          baseline: { outcome: "present", chars: 0 },
          cold: { outcome: "answered", detail: "", calls: 1 },
          warm: { outcome: "no call", detail: "replied in prose", calls: 0 },
          outcome: "no call",
        },
      },
      overhead: { measured: 402, reckoned: 990 },
      usage_seen: false,
    };
    expect(stepMatrix(data)).toEqual([
      { form: "off", cold: "answered", warm: "no call: replied in prose", outcome: "no call" },
    ]);
    expect(matrixHeading("tools")).toBe("Level");
    expect(matrixHeading("shape")).toBe("Form");
    expect(stepExtras(data)).toEqual([["tool", "get_code_word"]]);
    expect(stepNote(data)).toBe("Truncation can't be detected on this endpoint (no usage).");
    expect(stepNote({ ...data, usage_seen: true })).toBeNull();
    expect(stepNote(null)).toBeNull();
    /* Another step's data is untouched (control). */
    expect(stepNote({ usage_arrived: false })).toBeNull();
  });

  it("toolsRefused: only a measured false — never an unmeasured one, a run older than the step, or no proposal", () => {
    const run = (proposed: Record<string, unknown> | null, unmeasured: string[] = []): WizardReport => ({
      ran_at: "2026-09-28T00:00:00Z",
      report: { steps: [], endpoint_flags: [] },
      proposed: proposed === null ? null : ({ ...ALWAYS_ON, vision: false, ...proposed } as WizardReport["proposed"]),
      unmeasured,
    });
    expect(toolsRefused(run({ tools: false }))).toBe(true);
    expect(toolsRefused(run({ tools: false }, ["tools"]))).toBe(false);
    expect(toolsRefused(run({ tools: true }))).toBe(false);
    expect(toolsRefused(run({}))).toBe(false);
    expect(toolsRefused(run(null))).toBe(false);
    expect(toolsRefused(null)).toBe(false);
    expect(toolsRefused(undefined)).toBe(false);
  });

  it("stepExtras still shows the usage step's single cold/warm samples", () => {
    /* `cold` means a per-series list on the replay step and ONE sample on
     * the usage and vision steps; only the first is consumed by stepSeries. */
    const usage = {
      cold: { outcome: "absent", chars: 0, finish_reason: "stop", detail: "", usage: null },
      warm: { outcome: "absent", chars: 0, finish_reason: "stop", detail: "", usage: null },
      usage_arrived: true,
      send_include_usage: true,
    };
    expect(stepSeries(usage)).toBeNull();
    expect(stepExtras(usage)).toEqual([
      ["cold", "0"],
      ["warm", "0"],
      ["usage_arrived", "true"],
      ["send_include_usage", "true"],
    ]);
  });

  it("cellText, flagText and wizardSummary", () => {
    expect(cellText(null)).toBe("—");
    expect(cellText(undefined)).toBe("—");
    expect(cellText(0)).toBe("0");
    expect(cellText(true)).toBe("true");
    expect(cellText({ a: 1 })).toBe('{"a":1}');
    expect(flagText("output_cap_param: configured max_completion_tokens, honoured max_tokens")).toBe(
      "output_cap_param: configured max_completion_tokens, honoured max_tokens",
    );
    expect(
      flagText({ field: "send_include_usage", configured: false, measured: true, detail: "usage arrived" }),
    ).toBe("usage arrived");
    expect(flagText({ field: "send_include_usage", configured: false, measured: true })).toBe(
      "field: send_include_usage · configured: false · measured: true",
    );
    expect(flagText(7)).toBe("7");

    const run: WizardReport = {
      ran_at: "2026-09-03T10:00:00Z",
      report: {
        steps: [
          { id: "reachability", status: "pass", detail: "", data: null },
          { id: "cap", status: "fail", detail: "", data: null },
          { id: "shape", status: "inconclusive", detail: "", data: null },
        ],
        endpoint_flags: [],
      },
      proposed: null,
      unmeasured: [],
    };
    expect(wizardSummary(run)).toBe("1 failed · 1 inconclusive · no proposal");
    expect(
      wizardSummary({
        ...run,
        report: {
          steps: [{ id: "reachability", status: "pass", detail: "", data: null }],
          endpoint_flags: [],
        },
        proposed: { ...preset("always_on"), vision: false },
      }),
    ).toBe("no failures · proposal ready");
  });
});

/* ---- Context-length probe --------------------------------------------- */

describe("context-length probe", () => {
  function step(
    tokens: number,
    outcome: ContextProbeStep["outcome"],
    extra: Partial<ContextProbeStep> = {},
  ): ContextProbeStep {
    return { tokens, outcome, detail: "", seconds: 1, prompt_tokens: null, ...extra };
  }
  const found: ContextProbeResult = {
    ran_at: "2026-09-09T00:00:00Z",
    proposed_context_length: 36866,
    source: "usage",
    inconclusive: false,
    stopped_early: false,
    largest_accepted: 36864,
    steps: [
      step(65536, "rejected", { detail: "HTTP 400: maximum context length is 40000 tokens" }),
      step(32768, "accepted", { prompt_tokens: 32770 }),
      step(49152, "rejected"),
      step(36864, "accepted", { prompt_tokens: 36866 }),
    ],
  };
  const nothing: ContextProbeResult = {
    ran_at: "2026-09-09T00:00:00Z",
    proposed_context_length: null,
    source: null,
    inconclusive: true,
    stopped_early: false,
    largest_accepted: null,
    steps: [],
  };
  it("probeVerdict offers the usage count of the largest accepted probe, marks an estimate, and a stopped-early caveat", () => {
    const usage = probeVerdict(found);
    expect(usage.proposed).toBe(36866);
    expect(usage.text).toBe(`Engine accepted ${(36866).toLocaleString()} tokens`);
    expect(usage.stoppedEarly).toBeNull();
    expect(usage.note).toBeNull();

    /* Usage never arrived: the nominal size, said so. */
    const estimate = probeVerdict({
      ...found,
      proposed_context_length: 36864,
      source: "estimate",
    });
    expect(estimate.proposed).toBe(36864);
    expect(estimate.text).toBe(
      `Engine accepted ${(36864).toLocaleString()} tokens (estimated — the engine reported no usage)`,
    );
    expect(estimate.stoppedEarly).toBeNull();

    /* Cancelled after the descent's acceptance: the largest size accepted
     * so far is still offered, with the caveat and the server's note. */
    const stopped = probeVerdict({
      ...found,
      proposed_context_length: 32770,
      largest_accepted: 32768,
      stopped_early: true,
      note: "cancelled after 7 probes: the proposal is the largest size accepted so far",
      steps: [step(65536, "rejected"), step(32768, "accepted", { prompt_tokens: 32770 }), step(49152, "cancelled")],
    });
    expect(stopped.proposed).toBe(32770);
    expect(stopped.text).toBe(`Engine accepted ${(32770).toLocaleString()} tokens`);
    expect(stopped.stoppedEarly).toBe(PROBE_STOPPED_EARLY_NOTE);
    expect(stopped.note).toContain("cancelled after 7 probes");

    /* A recall that ended in the climb arrives as the server's note. */
    const recall = probeVerdict({
      ...found,
      note: "the model answered a 49152-token prompt without the secret word: recall ends between 32768 and 49152 tokens",
    });
    expect(recall.proposed).toBe(36866);
    expect(recall.note).toContain("recall ends between");

    /* A proposal on an inconclusive run is a shape the server does not
     * produce (it proposes whenever a size was accepted); if one ever
     * arrived, nothing is offered to fill. */
    const mixed = probeVerdict({ ...found, inconclusive: true, steps: [step(1024, "timed out")] });
    expect(mixed.proposed).toBeNull();
    expect(mixed.text).toMatch(/^Inconclusive/);
  });

  it("an inconclusive run says why — cancelled, timed out, error, truncated, floor rejected — and offers nothing", () => {
    const cancelled = probeVerdict({
      ...nothing,
      stopped_early: true,
      steps: [step(1048576, "cancelled", { detail: "stopped by the admin" })],
    });
    expect(cancelled.proposed).toBeNull();
    expect(cancelled.text).toBe("Stopped before any size was accepted — nothing to propose.");
    expect(cancelled.stoppedEarly).toBeNull();

    const timedOut = probeVerdict({
      ...nothing,
      stopped_early: true,
      steps: [step(1048576, "timed out", { detail: "HTTP 504", seconds: 600 })],
    });
    expect(timedOut.proposed).toBeNull();
    expect(timedOut.text).toContain(`${(1048576).toLocaleString()}-token probe timed out`);
    expect(timedOut.text).toContain("says nothing about the window size");

    const failed = probeVerdict({
      ...nothing,
      stopped_early: true,
      steps: [step(1048576, "rejected"), step(524288, "error", { detail: "connection reset" })],
    });
    expect(failed.proposed).toBeNull();
    expect(failed.text).toBe(
      `Inconclusive — the ${(524288).toLocaleString()}-token probe failed: connection reset.`,
    );
    expect(probeVerdict({ ...nothing, steps: [step(1024, "error")] }).text).toMatch(/probe failed\.$/);

    const truncated = probeVerdict({
      ...nothing,
      steps: [step(2048, "truncated"), step(1024, "truncated")],
    });
    expect(truncated.proposed).toBeNull();
    expect(truncated.text).toContain("without the secret word at every size");
    expect(truncated.text).toContain("drops the prompt's head");

    /* A timeout wins the wording over an earlier truncation: it is what
     * stopped the run. */
    expect(
      probeVerdict({ ...nothing, steps: [step(2048, "truncated"), step(1024, "timed out")] }).text,
    ).toContain("timed out");

    const floor = probeVerdict({
      ...nothing,
      steps: [step(2048, "rejected"), step(1024, "rejected")],
    });
    expect(floor.proposed).toBeNull();
    expect(floor.text).toBe(
      `Inconclusive — even the smallest probe (${(1024).toLocaleString()} tokens) was rejected.`,
    );

    expect(probeVerdict(nothing).text).toBe("Inconclusive — no size could be confirmed.");
  });

  it("probeInFlightText names the size being sent", () => {
    expect(probeInFlightText(262144)).toBe(`Sending an estimated ${(262144).toLocaleString()} tokens…`);
  });

  it("probeStepText words a step; probeOutcomeClass is CSS-safe", () => {
    expect(probeStepText(step(1048576, "rejected", { detail: "HTTP 400: too long" }))).toBe(
      `Sent an estimated ${(1048576).toLocaleString()} tokens → rejected — HTTP 400: too long`,
    );
    /* The engine's count replaces the server's "accepted; …" detail. */
    expect(
      probeStepText(step(32768, "accepted", { prompt_tokens: 32770, detail: "accepted; the engine counted 32770 prompt tokens" })),
    ).toBe(`Sent an estimated ${(32768).toLocaleString()} tokens → accepted — the engine counted ${(32770).toLocaleString()}`);
    /* A truncated reply's usage count is not a count of anything trusted. */
    expect(probeStepText(step(32768, "truncated", { prompt_tokens: 32770 }))).toBe(
      `Sent an estimated ${(32768).toLocaleString()} tokens → truncated`,
    );
    expect(probeStepText(step(1024, "timed out"))).toBe(`Sent an estimated ${(1024).toLocaleString()} tokens → timed out`);
    expect(probeOutcomeClass("timed out")).toBe("timed-out");
    expect(probeOutcomeClass("accepted")).toBe("accepted");
  });

  it("the wording constants, elapsedLabel, modelRowId and the chip names", () => {
    expect(PROBE_COST_NOTE).toMatch(/^Sends prompts up to 1M tokens/);
    expect(PROBE_COST_NOTE).toContain("rejections are free");
    expect(PROBE_ALREADY_RUNNING).toContain("already in progress");
    expect(elapsedLabel(0)).toBe("0:00");
    expect(elapsedLabel(5.9)).toBe("0:05");
    expect(elapsedLabel(65)).toBe("1:05");
    expect(elapsedLabel(1200)).toBe("20:00");
    expect(elapsedLabel(-3)).toBe("0:00");
    expect(modelRowId("beta")).toBe("model-row-beta");
    expect(modelRowId("Qwen/Qwen3-8B")).toBe("model-row-Qwen-Qwen3-8B");
    expect(modelRowId("some:model 30b.q4")).toBe("model-row-some-model-30b-q4");
    expect(CAP_PARAM_NAMES).toEqual(["max_tokens", "max_completion_tokens"]);
  });
});

describe("M16 A3: the default output cap", () => {
  const settings = (extra: Partial<ModelSettings>): ModelSettings => ({
    id: "s",
    endpoint_id: "e1",
    model: "m",
    enabled: true,
    context_length: 32768,
    vision: false,
    tools: false,
    max_output_tokens: 8192,
    display_name: null,
    ...ALWAYS_ON,
    verified: { status: "unverified", unmeasured: [], ran_at: null },
    ...extra,
  });

  it("mirrors the server's default_output_cap", () => {
    /* Values computed by bungalow.routes.admin.default_output_cap. */
    const server: Array<[number, number]> = [
      [1, 1], [1000, 500], [2048, 1024], [4096, 1024], [8192, 2048], [32768, 8192],
      [62629, 15657], [65536, 16384], [801616, 16384],
    ];
    expect(server.map(([context]) => [context, defaultOutputCap(context)])).toEqual(server);
  });

  it("a default row's form is blank and a typed row's carries its number", () => {
    expect(modelFormFrom(settings({ max_output_is_default: true })).max_output_tokens).toBe("");
    expect(modelFormFrom(settings({ max_output_is_default: false })).max_output_tokens).toBe("8192");
    expect(modelFormFrom(settings({})).max_output_tokens).toBe("8192");
  });

  it("the wizard's Use proposal keeps default as default and typed as typed", () => {
    const proposal = { ...preset("switch_enable_thinking"), vision: true };
    const fromDefault = applyProposal(modelFormFrom(settings({ max_output_is_default: true })), proposal);
    const fromTyped = applyProposal(modelFormFrom(settings({ max_output_is_default: false })), proposal);
    expect("max_output_tokens" in modelPayload(fromDefault)).toBe(false);
    expect(modelPayload(fromTyped).max_output_tokens).toBe(8192);
  });

  it("the hint names the default for a parsable context only", () => {
    expect(outputCapHint("36866")).toBe(
      "Default: 9,216 — a quarter of the window, 1,024–16,384; follows the context length.",
    );
    expect(outputCapHint("")).toBe("Default: — a quarter of the window, 1,024–16,384; follows the context length.");
  });

  it("upsertModel has exactly one call site, so every path to the PUT goes through the form", () => {
    const sources = import.meta.glob(["../**/*.svelte", "../**/*.ts", "!../**/*.test.ts"], {
      query: "?raw",
      import: "default",
      eager: true,
    }) as Record<string, string>;
    const callers = Object.entries(sources).flatMap(([path, text]) =>
      [...text.matchAll(/\.upsertModel\(/g)].map(() => path.split("/").pop()),
    );
    expect(callers).toEqual(["AdminEndpoint.svelte"]);
  });
});

describe("M16 A1: the endpoint delete confirm", () => {
  it("is today's sentence when unused, and says what is erased when chats use it", () => {
    expect(endpointDeleteText("Box", 0)).toBe('Delete the endpoint "Box" and its model settings?');
    expect(endpointDeleteText("Box", 1)).toBe(
      '1 chat uses the endpoint "Box". Removing it erases its address, key, and every model\'s settings and measurements. There is no undo. The chats stay readable and can continue on another model.',
    );
    expect(endpointDeleteText("Box", 1200)).toContain("1,200 chats use");
  });
});
