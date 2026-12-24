/* The M3.5 half of AdminEndpoint.svelte, mounted against a scripted global
 * fetch (the M3 half — merge, api_key semantics, delete — is in
 * Admin.test.ts): the per-model reasoning struct editor filled by a preset
 * and turning Custom on edit, the client validation mirroring the server's
 * struct rules, the verified badge's three states, the configuration
 * wizard (one long POST: the confirm stating the cost, the running state,
 * the report rendered from a fixture pinned to the measured series, "Use
 * proposal" filling the form and the PUT carrying it), and WizardReport on
 * its own for the replay series and the no-proposal state. A verified row
 * whose default differs from the proposal shows that default and no extra
 * note; the bulk preset apply is gone (no control, no
 * route); the cap-parameter chips replacing the datalist; the opt-in
 * context-length probe (two-step button, running state, the result's "Use
 * N" filling the field, inconclusive runs offering nothing, the 409); and
 * "Use proposal" + save returning to the model's row. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type {
  AdminEndpoint as AdminEndpointRow,
  AdminEndpointDetail,
  AdminModelEntry,
  ContextProbeResult,
  ContextProbeStep,
  Me,
  ModelSettings,
  ProbeProgress,
  ProbeState,
  ReasoningPreset,
  WizardProgress,
  WizardProgressStep,
  WizardReport as WizardRun,
} from "./api";
import { ALWAYS_ON, noRuns, RUN_ENDED_WITHOUT_RESULT, WIZARD_POLL_MS } from "./adminModels";
import { markRunViewed } from "./runViews";
import AdminEndpoint from "./AdminEndpoint.svelte";
import WizardReport from "./WizardReport.svelte";

/* ---- scripted fetch --------------------------------------------------------- */

interface Call {
  method: string;
  path: string;
  headers: Record<string, string>;
  body: unknown;
}
interface Reply {
  status?: number;
  body?: unknown;
}
type Handler = (call: Call, match: RegExpMatchArray) => Reply | Promise<Reply>;

const calls: Call[] = [];
let routes: Array<{ method: string; pattern: RegExp; handler: Handler }> = [];

function on(method: string, pattern: RegExp, handler: Handler): void {
  routes.push({ method, pattern, handler });
}

function reply(out: Reply): Response {
  const status = out.status ?? 200;
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: String(status),
    headers: { get: () => null },
    json: async () => out.body ?? null,
  } as unknown as Response;
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve: (value: T) => void = () => {};
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}

function callsTo(method: string, path: string): Call[] {
  return calls.filter((call) => call.method === method && call.path === path);
}

/* ---- fixtures ---------------------------------------------------------------- */

const admin: Me = {
  uid: "u1",
  username: "root",
  is_admin: true,
  may_create_projects: true,
  modes: { project: true },
};

const endpointA: AdminEndpointRow = {
  id: "e1",
  name: "Local vLLM",
  base_url: "http://vllm:8000",
  api_key: null,
  output_cap_param: "max_tokens",
  send_include_usage: false,
  created_at: "2026-09-01T00:00:00Z",
};

/* The shipped catalogue as GET /api/admin/reasoning-presets serves it. */
const SWITCH = {
  reasoning_shape: "switch" as const,
  reasoning_levels: ["off", "on"],
  reasoning_default: "off",
  reasoning_fragments: {
    off: { chat_template_kwargs: { enable_thinking: false } },
    on: { chat_template_kwargs: { enable_thinking: true } },
  },
  resend_reasoning: false,
};
const DIAL = {
  reasoning_shape: "dial" as const,
  reasoning_levels: ["low", "medium", "high"],
  reasoning_default: "medium",
  reasoning_fragments: {
    low: { reasoning_effort: "low" },
    medium: { reasoning_effort: "medium" },
    high: { reasoning_effort: "high" },
  },
  resend_reasoning: false,
};
const PRESETS: ReasoningPreset[] = [
  {
    id: "switch_enable_thinking",
    label: "Switch — enable_thinking",
    description: "vLLM/SGLang chat_template_kwargs; a true off exists.",
    values: SWITCH,
  },
  {
    id: "dial_reasoning_effort",
    label: "Dial — reasoning_effort low/medium/high",
    description: "harmony, gpt-oss style; no off.",
    values: DIAL,
  },
  {
    id: "dial_reasoning_effort_replay",
    label: "Dial + replay prior reasoning",
    description: "the dial with prior reasoning replayed.",
    values: { ...DIAL, reasoning_default: "high", resend_reasoning: true },
  },
  {
    id: "always_on",
    label: "Always on (no control)",
    description: "One level, on, empty fragment.",
    values: ALWAYS_ON,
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

function detailA(): AdminEndpointDetail {
  return {
    ...endpointA,
    reachable: true,
    models: [
      { model: "alpha", status: "new", enabled: false, settings: null, runs: noRuns() },
      { model: "beta", status: "ok", enabled: true, settings: row("beta", { enabled: true }), runs: noRuns() },
      { model: "gamma", status: "not_listed", enabled: false, settings: row("gamma"), runs: noRuns() },
    ],
  };
}

/* gpt-oss-120b as measured 2026-09-03: a dial (low 39 / medium 72 / high
 * 275 chars, plain 72 → default medium), vision rejected with a proper
 * HTTP 500, replay with no effect (C and R identical), both cap names
 * honoured, usage arriving although the endpoint has include_usage off. */
const GPT_OSS_RUN: WizardRun = {
  ran_at: "2026-09-03T10:14:00Z",
  report: {
    steps: [
      { id: "reachability", status: "pass", detail: "listed by /v1/models", data: null },
      {
        id: "cap",
        status: "pass",
        detail: "max_tokens honoured (finish_reason length, 10 tokens)",
        data: { honoured: "max_tokens", max_completion_tokens: "honoured" },
      },
      {
        id: "usage",
        status: "pass",
        detail: "streamed; usage arrived",
        data: { usage_arrived: true },
      },
      {
        id: "shape",
        status: "pass",
        detail: "dial: low < high on both repeats (warm 39 vs 275); default medium (nearest plain 72)",
        data: {
          matrix: {
            plain: { cold: 72, warm: 72, outcome: "present" },
            "enable_thinking=false": { cold: 72, warm: 72, outcome: "present" },
            "enable_thinking=true": { cold: 72, warm: 72, outcome: "present" },
            "reasoning_effort=low": { cold: 39, warm: 39, outcome: "present" },
            "reasoning_effort=medium": { cold: 72, warm: 72, outcome: "present" },
            "reasoning_effort=high": { cold: 275, warm: 275, outcome: "present" },
          },
          channel: "field",
        },
      },
      {
        id: "vision",
        status: "fail",
        detail: "HTTP 500 on the red image",
        data: { red: "HTTP 500", blue: "not sent" },
      },
      {
        id: "replay",
        status: "info",
        detail: "no effect: R within noise of C on every turn",
        data: { C: [75, 99, 198, 276, 351, 351], R: [75, 99, 198, 276, 351, 351] },
      },
      {
        id: "context_length",
        status: "info",
        detail: "32768 asserted, not tested; 28672 left after the standard cap",
        data: null,
      },
    ],
    endpoint_flags: [
      {
        field: "send_include_usage",
        configured: false,
        measured: true,
        detail: "send_include_usage is off, but usage arrived when asked — turn it on",
      },
    ],
  },
  proposed: { ...DIAL, vision: false },
  unmeasured: [],
};

/* A replaying dial model's replay decision, the six varied questions: content-only
 * history stops reasoning from turn 2, every trace replayed keeps it. */
const REPLAY_RUN: WizardRun = {
  ran_at: "2026-09-03T09:30:00Z",
  report: {
    steps: [
      {
        id: "replay",
        status: "pass",
        detail: "dies: C is 0 while R > 0 on turns 2–6 — replay required",
        data: { C: [785, 0, 0, 0, 0, 0], R: [785, 135, 101, 89, 61, 65] },
      },
    ],
    endpoint_flags: [],
  },
  proposed: { ...DIAL, reasoning_default: "high", resend_reasoning: true, vision: true },
  unmeasured: [],
};

/* The context probe against a 40,000-token engine (the fake's
 * max_context_tokens): halving from 2^20 rejects five times, 32768 is
 * accepted, then the bisection between 32768 and 65536 closes to within
 * 1024 in five steps. The proposal is the engine's usage count of the
 * LARGEST accepted probe, not its nominal size. */
function rejected(tokens: number): ContextProbeStep {
  return {
    tokens,
    outcome: "rejected",
    detail: "HTTP 400: This model's maximum context length is 40000 tokens",
    seconds: 0.06,
    prompt_tokens: null,
  };
}
function accepted(tokens: number, prompt_tokens: number): ContextProbeStep {
  return { tokens, outcome: "accepted", detail: "", seconds: 11.2, prompt_tokens };
}
const PROBE_40K: ContextProbeResult = {
  ran_at: "2026-09-09T00:00:00Z",
  proposed_context_length: 36866,
  source: "usage",
  inconclusive: false,
  stopped_early: false,
  largest_accepted: 36864,
  steps: [
    rejected(1048576),
    rejected(524288),
    rejected(262144),
    rejected(131072),
    rejected(65536),
    accepted(32768, 32770),
    rejected(49152),
    rejected(40960),
    accepted(36864, 36866),
  ],
};

/* Stopped during the climb's first prefill: the descent's acceptance is the
 * proposal, marked stopped early. */
const PROBE_STOPPED: ContextProbeResult = {
  ran_at: "2026-09-09T00:20:00Z",
  proposed_context_length: 32770,
  source: "usage",
  inconclusive: false,
  stopped_early: true,
  largest_accepted: 32768,
  note: "cancelled after 7 probes: the proposal is the largest size accepted so far",
  steps: [
    rejected(1048576),
    rejected(524288),
    rejected(262144),
    rejected(131072),
    rejected(65536),
    accepted(32768, 32770),
    { tokens: 49152, outcome: "cancelled", detail: "stopped by the admin; the request was closed", seconds: 41.2, prompt_tokens: null },
  ],
};

/* An engine that silently drops the prompt's head answers 200 without the
 * needle at every size: the search runs to the floor and proposes nothing. */
const PROBE_TRUNCATED: ContextProbeResult = {
  ran_at: "2026-09-09T00:00:00Z",
  proposed_context_length: null,
  source: null,
  inconclusive: true,
  stopped_early: false,
  largest_accepted: null,
  steps: [1048576, 524288, 262144, 131072, 65536, 32768, 16384, 8192, 4096, 2048, 1024].map(
    (tokens) => ({ tokens, outcome: "truncated" as const, detail: "reply without the needle", seconds: 3.1, prompt_tokens: tokens + 2 }),
  ),
};

/* A timeout at the first probe stops the run: one step, nothing else sent. */
const PROBE_TIMED_OUT: ContextProbeResult = {
  ran_at: "2026-09-09T00:05:00Z",
  proposed_context_length: null,
  source: null,
  inconclusive: true,
  stopped_early: true,
  largest_accepted: null,
  steps: [{ tokens: 1048576, outcome: "timed out", detail: "HTTP 504 — upstream_timeout", seconds: 900, prompt_tokens: null }],
};

/* The probe as the server runs it since M7.2: the POST answers 202 at once
 * and the page polls the GET, which carries the live steps while running
 * and the stored result once it landed. `progress` advances the live view,
 * `land` is the run finishing (at once when a result is given up front).
 * Replaces any earlier stub of the same path. */
function probeRun(result: ContextProbeResult | null = null, url = MEASURE_URL) {
  routes = routes.filter((route) => !String(route.pattern).includes("measure-context"));
  let state: ProbeState = {
    running: true,
    started_at: "2026-09-09T10:00:00Z",
    progress: { steps: [], current: null },
    result: null,
  };
  const cancels: number[] = [];
  const land = (landed: ContextProbeResult) => {
    state = { running: false, started_at: null, progress: null, result: landed };
  };
  if (result !== null) land(result);
  on("POST", new RegExp(`^${url}/cancel$`), () => {
    cancels.push(Date.now());
    return { status: 202, body: { cancelling: true } };
  });
  on("POST", new RegExp(`^${url}$`), () => ({
    status: 202,
    body: { running: true, started_at: "2026-09-09T10:00:00Z" },
  }));
  on("GET", new RegExp(`^${url}$`), () => ({ body: state }));
  return {
    progress(progress: ProbeProgress) {
      if (state.running) state = { ...state, progress };
    },
    land,
    cancels,
  };
}
const MEASURE_URL = "/api/admin/endpoints/e1/models/beta/measure-context";

/* ---- DOM helpers ------------------------------------------------------------- */

let component: Record<string, unknown> | null = null;
let navigate = vi.fn<(path: string) => void>();

async function until(cond: () => boolean, what: string, timeoutMs = 2000): Promise<void> {
  for (let i = 0; i < timeoutMs / 5; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

function text(): string {
  return document.body.textContent ?? "";
}

function buttonByText(label: string, root: ParentNode = document): HTMLButtonElement {
  const button = [...root.querySelectorAll("button")].find(
    (candidate) => candidate.textContent?.trim() === label,
  );
  if (button === undefined) throw new Error(`no button "${label}"`);
  return button;
}

function field<T extends HTMLElement>(name: string, root: ParentNode = document): T {
  const element = root.querySelector<T>(`[name="${name}"]`);
  if (element === null) throw new Error(`no field ${name}`);
  return element;
}

function setValue(name: string, value: string, root: ParentNode = document): void {
  const input = field<HTMLInputElement | HTMLTextAreaElement>(name, root);
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

function select(name: string, value: string, root: ParentNode = document): void {
  const element = field<HTMLSelectElement>(name, root);
  element.value = value;
  element.dispatchEvent(new Event("change", { bubbles: true }));
  flushSync();
}

function modelRow(model: string): HTMLTableRowElement {
  const tr = [...document.querySelectorAll<HTMLTableRowElement>("tr.model")].find(
    (candidate) => candidate.querySelector(".id")?.textContent?.trim() === model,
  );
  if (tr === undefined) throw new Error(`no row for ${model}`);
  return tr;
}

function verifiedBadgeOf(model: string): HTMLElement {
  const badge = modelRow(model).querySelector<HTMLElement>(".badge.verified");
  if (badge === null) throw new Error(`no verified badge on ${model}`);
  return badge;
}

/* A proposal row's value, by its label. */
function proposalValue(label: string): string | null {
  const dt = [...document.querySelectorAll(".proposal dt")].find((node) => node.textContent === label);
  return dt?.nextElementSibling?.textContent ?? null;
}

function modelForm(): HTMLFormElement {
  const form = document.querySelector<HTMLFormElement>("form.model-form");
  if (form === null) throw new Error("no model form open");
  return form;
}

function fieldErrors(): string[] {
  return [...document.querySelectorAll(".field-error")].map((p) => p.textContent?.trim() ?? "");
}

function mountEndpoint(endpointId = "e1", me: Me = admin): void {
  component = mount(AdminEndpoint, {
    target: document.body,
    props: { me, navigate, endpointId },
  });
}

async function mountWithDetail(detail: AdminEndpointDetail = detailA()): Promise<void> {
  on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: detail }));
  on("GET", /^\/api\/admin\/reasoning-presets$/, () => ({ body: PRESETS }));
  mountEndpoint();
  await until(
    () =>
      document.querySelectorAll("tr.model").length === detail.models.length &&
      callsTo("GET", "/api/admin/reasoning-presets").length === 1,
    "the model table and the preset catalogue request",
  );
  /* Nothing renders from the catalogue until a form opens (the bulk select
   * that used to signal it is gone), so let the answered fetch settle into
   * state: a macrotask drains the request() → json() microtask chain. */
  await new Promise((resolve) => setTimeout(resolve, 0));
}

beforeEach(() => {
  calls.length = 0;
  routes = [];
  navigate = vi.fn();
  document.body.innerHTML = "";
  /* The viewed-runs record is per browser and would leak a fixture's
   * ran_at from one test to the next (the same report reads "Report" instead
   * of "Report ready"). */
  localStorage.clear();
  vi.stubGlobal("fetch", async (path: string, init: RequestInit = {}) => {
    const method = (init.method ?? "GET").toUpperCase();
    const call: Call = {
      method,
      path,
      headers: (init.headers as Record<string, string> | undefined) ?? {},
      body: typeof init.body === "string" ? JSON.parse(init.body) : null,
    };
    calls.push(call);
    for (const route of routes) {
      if (route.method !== method) continue;
      const match = path.match(route.pattern);
      if (match === null) continue;
      return reply(await route.handler(call, match));
    }
    return reply({ status: 500, body: { detail: `unrouted ${method} ${path}` } });
  });
  vi.stubGlobal("confirm", () => true);
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

/* ---- Struct editor ------------------------------------------------------------ */

describe("reasoning struct editor", () => {
  it("a preset FILLS the struct fields; editing one turns the picker to Custom; the PUT carries the struct", async () => {
    await mountWithDetail();
    on("PUT", /^\/api\/admin\/endpoints\/e1\/models\/alpha$/, (call) => ({
      body: { ...row("alpha"), ...(call.body as object) },
    }));
    expect(callsTo("GET", "/api/admin/reasoning-presets")).toHaveLength(1);

    buttonByText("Configure", modelRow("alpha")).click();
    flushSync();
    const form = modelForm();
    /* A fresh row starts as the server's own default, Always on. */
    expect(field<HTMLSelectElement>("reasoning_preset", form).value).toBe("always_on");
    expect(field<HTMLSelectElement>("reasoning_shape", form).value).toBe("none");
    expect(field<HTMLInputElement>("reasoning_levels", form).value).toBe("on");
    expect(text()).toContain("One level, on, empty fragment.");

    select("reasoning_preset", "switch_enable_thinking", form);
    expect(field<HTMLSelectElement>("reasoning_shape", form).value).toBe("switch");
    expect(field<HTMLInputElement>("reasoning_levels", form).value).toBe("off, on");
    expect(field<HTMLSelectElement>("reasoning_default", form).value).toBe("off");
    expect(field<HTMLTextAreaElement>("fragment_off", form).value).toBe(
      '{"chat_template_kwargs":{"enable_thinking":false}}',
    );
    expect(field<HTMLTextAreaElement>("fragment_on", form).value).toBe(
      '{"chat_template_kwargs":{"enable_thinking":true}}',
    );
    expect(field<HTMLInputElement>("resend_reasoning", form).checked).toBe(false);
    expect(text()).toContain("a true off exists");

    /* A hand edit is Custom — the picker follows the form, not a stored
     * preset id. Whitespace-only reformatting is still the same struct. */
    setValue("fragment_on", '{"chat_template_kwargs": {"enable_thinking": true}}', form);
    expect(field<HTMLSelectElement>("reasoning_preset", form).value).toBe("switch_enable_thinking");
    setValue("fragment_on", '{"chat_template_kwargs":{"enable_thinking":true},"seed":1}', form);
    expect(field<HTMLSelectElement>("reasoning_preset", form).value).toBe("custom");
    expect(text()).toContain("Custom — a hand-edited config.");
    select("reasoning_default", "on", form);
    field<HTMLInputElement>("resend_reasoning", form).click();
    flushSync();

    setValue("context_length", "8192", form);
    buttonByText("Save model", form).click();
    await until(() => callsTo("PUT", "/api/admin/endpoints/e1/models/alpha").length === 1, "the PUT");
    const [put] = callsTo("PUT", "/api/admin/endpoints/e1/models/alpha");
    expect(put.headers["Content-Type"]).toBe("application/json");
    expect(put.body).toEqual({
      enabled: false,
      context_length: 8192,
      vision: false,
      tools: false,
      tool_pictures: false,
      display_name: null,
      reasoning_shape: "switch",
      reasoning_levels: ["off", "on"],
      reasoning_default: "on",
      reasoning_fragments: {
        off: { chat_template_kwargs: { enable_thinking: false } },
        on: { chat_template_kwargs: { enable_thinking: true }, seed: 1 },
      },
      resend_reasoning: true,
    });
    await until(() => document.querySelector("form.model-form") === null, "the form to close");
    expect(modelRow("alpha").textContent).toContain("switch · default on");
  });

  it("validation mirrors the server's struct rules and blocks the PUT with a message per rule", async () => {
    await mountWithDetail();
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    const form = modelForm();
    const save = () => {
      buttonByText("Save model", form).click();
      flushSync();
    };

    /* Shape change reseeds the levels the shape can hold. */
    select("reasoning_shape", "dial", form);
    expect(field<HTMLInputElement>("reasoning_levels", form).value).toBe("low, medium, high");
    expect(field<HTMLSelectElement>("reasoning_default", form).value).toBe("medium");
    expect(form.querySelectorAll("textarea").length).toBe(3);
    expect(field<HTMLSelectElement>("reasoning_preset", form).value).toBe("custom");

    setValue("reasoning_levels", "low", form);
    save();
    expect(fieldErrors()).toEqual([
      "The default must be one of the levels.",
      "A dial needs at least two levels, e.g. low, medium, high.",
    ]);
    /* The stale default is still visible as such rather than silently
     * replaced. */
    expect(field<HTMLSelectElement>("reasoning_default", form).selectedOptions[0].textContent).toContain(
      "medium (not a level)",
    );

    setValue("reasoning_levels", "low, high, low", form);
    select("reasoning_default", "high", form);
    save();
    expect(fieldErrors()).toEqual(["Level ids must be distinct."]);

    setValue("reasoning_levels", "low, high", form);
    /* Typing a level adds its fragment textarea, empty. */
    expect(form.querySelectorAll("textarea").length).toBe(2);
    setValue("fragment_high", "[]", form);
    save();
    expect(fieldErrors()).toEqual(['Fragment for "high": Must be a JSON object, like {} or {"key": value}.']);
    setValue("fragment_high", "{", form);
    save();
    expect(fieldErrors()[0]).toMatch(/^Fragment for "high": Not valid JSON/);

    select("reasoning_shape", "switch", form);
    expect(field<HTMLInputElement>("reasoning_levels", form).value).toBe("off, on");
    /* The dial's default, high, is no switch level: the reshape fell to off. */
    expect(field<HTMLSelectElement>("reasoning_default", form).value).toBe("off");
    setValue("reasoning_levels", "on, off", form);
    save();
    expect(fieldErrors()).toEqual(['A switch has exactly the levels "off, on", in that order.']);

    select("reasoning_shape", "none", form);
    setValue("reasoning_levels", "maybe", form);
    select("reasoning_default", "maybe", form);
    save();
    expect(fieldErrors()).toEqual([
      'A "none" shape has exactly one level, "on" (always on) or "off" (no reasoning).',
    ]);

    expect(calls.filter((call) => call.method === "PUT")).toHaveLength(0);
  });

  it("the verified badge reads verified / verified except / unverified per row", async () => {
    await mountWithDetail({
      ...detailA(),
      models: [
        {
          model: "verified-one",
          status: "ok",
          enabled: true,
          settings: row("verified-one", {
            ...DIAL,
            verified: {
              status: "verified",
              unmeasured: [],
              ran_at: "2026-09-03T10:14:00Z",
            },
          }),
          runs: noRuns(),
        },
        {
          model: "partial-one",
          status: "ok",
          enabled: true,
          settings: row("partial-one", {
            ...SWITCH,
            verified: {
              status: "partial",
              unmeasured: ["resend_reasoning"],
              ran_at: "2026-09-03T10:14:00Z",
            },
          }),
          runs: noRuns(),
        },
        { model: "plain-one", status: "ok", enabled: true, settings: row("plain-one"), runs: noRuns() },
        { model: "no-row", status: "new", enabled: false, settings: null, runs: noRuns() },
        /* The admin overrode the proposed default (medium → high); the
         * capabilities still match, so the pill stays verified and no note
         * remarks on the difference. */
        {
          model: "other-default",
          status: "ok",
          enabled: true,
          settings: row("other-default", {
            ...DIAL,
            reasoning_default: "high",
            verified: {
              status: "verified",
              unmeasured: [],
              ran_at: "2026-09-03T10:14:00Z",
            },
          }),
          runs: noRuns(),
        },
      ],
    });
    expect(verifiedBadgeOf("verified-one").textContent?.trim()).toBe("verified");
    expect(verifiedBadgeOf("verified-one").classList.contains("verified")).toBe(true);
    expect(verifiedBadgeOf("partial-one").textContent?.trim()).toBe("verified except: replay");
    expect(verifiedBadgeOf("partial-one").classList.contains("partial")).toBe(true);
    expect(verifiedBadgeOf("plain-one").textContent?.trim()).toBe("unverified");
    expect(verifiedBadgeOf("plain-one").classList.contains("unverified")).toBe(true);
    expect(verifiedBadgeOf("plain-one").title).toMatch(/not run/);
    expect(modelRow("no-row").querySelector(".badge.verified")).toBeNull();
    expect(modelRow("verified-one").textContent).toContain("dial low / medium / high · default medium");
    expect(modelRow("partial-one").textContent).toContain("switch · default off");

    /* A default that differs from the proposal is just a verified row with
     * that default (M5.1 dropped M4's side note). */
    expect(verifiedBadgeOf("other-default").textContent?.trim()).toBe("verified");
    expect(verifiedBadgeOf("other-default").classList.contains("verified")).toBe(true);
    expect(modelRow("other-default").textContent).toContain("dial low / medium / high · default high");
    expect(document.querySelector(".badge-note")).toBeNull();
    /* No bulk control anywhere on the page. */
    expect(document.querySelector('select[name="bulk_preset"]')).toBeNull();
    const labels = [...document.querySelectorAll("button")].map((b) => b.textContent ?? "");
    expect(labels.some((label) => /Apply to all/.test(label))).toBe(false);
  });
});

/* ---- Wizard -------------------------------------------------------------------- */

describe("configuration wizard", () => {
  it("confirms the cost, POSTs once, shows the running state, renders the report and 'Use proposal' fills the form", async () => {
    const confirmSpy = vi.fn((_message?: string) => true);
    vi.stubGlobal("confirm", confirmSpy);
    await mountWithDetail();
    const held = deferred<Reply>();
    on("POST", /^\/api\/admin\/endpoints\/e1\/models\/beta\/wizard$/, () => held.promise);
    on("PUT", /^\/api\/admin\/endpoints\/e1\/models\/beta$/, (call) => ({
      body: {
        ...row("beta"),
        ...(call.body as object),
        verified: {
          status: "verified",
          unmeasured: [],
          ran_at: "2026-09-03T10:14:00Z",
        },
      },
    }));

    /* The wizard needs no settings row. */
    expect(buttonByText("Run wizard", modelRow("alpha")).disabled).toBe(false);

    const run = buttonByText("Run wizard", modelRow("beta"));
    run.click();
    flushSync();
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(String(confirmSpy.mock.calls[0][0])).toMatch(/About 70 requests/);
    await until(() => text().includes("expect 4–8"), "the running state");
    /* The run renders in the non-modal panel, opened by the page's
     * navigate (the URL names it); the row's button now shows the state and
     * re-opens the panel rather than being disabled. */
    expect(navigate).toHaveBeenCalledWith("/admin/endpoints/e1/wizard/beta", "push");
    expect(document.querySelector("dialog.panel.wizard-panel")).not.toBeNull();
    expect(run.disabled).toBe(false);
    expect(run.textContent?.trim()).toBe("Running…");
    /* Nothing has finished yet: step 1 is the one in flight, the rest queued. */
    expect(document.querySelectorAll(".wizard .step.state-running")).toHaveLength(1);
    expect(document.querySelectorAll(".wizard .step.state-queued")).toHaveLength(8);
    expect(text()).toContain("Elapsed 0:00");
    /* The clock sits in its own block-level span, on its own line at every width. */
    expect(document.querySelector(".running .clock")?.textContent?.trim()).toBe("Elapsed 0:00.");
    const posts = callsTo("POST", "/api/admin/endpoints/e1/models/beta/wizard");
    expect(posts).toHaveLength(1);
    expect(posts[0].headers["Content-Type"]).toBe("application/json");
    /* The panel CAN be hidden mid-run (the run keeps going — see the
     * dedicated test); the report's own × is gone, the panel's Hide stands. */
    expect(document.querySelector('.wizard [aria-label="Hide report"]')).toBeNull();
    expect(document.querySelector<HTMLButtonElement>('dialog.panel [aria-label="Hide"]')!.disabled).toBe(false);

    held.resolve({ body: GPT_OSS_RUN });
    await until(
      () => document.querySelectorAll(".wizard .step:not(.state-queued):not(.state-running)").length === 7,
      "the report",
    );
    expect(run.disabled).toBe(false);
    /* Shown while it landed: seen, so the row's button reads "Report"
     * (M5.8: the button is the whole status surface, no link beside it). */
    expect(run.textContent?.trim()).toBe("Report");
    expect(modelRow("beta").querySelectorAll("button.link")).toHaveLength(0);
    const steps = [...document.querySelectorAll(".wizard .step")];
    expect(steps.map((step) => step.querySelector(".label")?.textContent)).toEqual([
      "Reachability",
      "Cap parameter",
      "Streaming + usage",
      "Reasoning shape",
      "Vision",
      "Replay prior reasoning",
      "Context length",
    ]);
    expect(steps.map((step) => step.querySelector(".status")?.textContent)).toEqual([
      "pass",
      "pass",
      "pass",
      "pass",
      "fail",
      "info",
      "info",
    ]);
    expect(steps[4].classList.contains("fail")).toBe(true);
    expect(text()).toContain("1 failed · proposal ready");
    expect(text()).toContain("asserted, not tested");

    /* The shape step's matrix: every form with cold/warm/outcome. */
    const matrix = [...document.querySelectorAll(".wizard .matrix tbody tr")];
    expect(matrix.map((tr) => tr.children[0].textContent)).toEqual([
      "plain",
      "enable_thinking=false",
      "enable_thinking=true",
      "reasoning_effort=low",
      "reasoning_effort=medium",
      "reasoning_effort=high",
    ]);
    expect(matrix.map((tr) => tr.children[2].textContent)).toEqual(["72", "72", "72", "39", "72", "275"]);
    expect(matrix[0].children[3].textContent).toBe("present");
    expect(text()).toContain("channel");
    /* The replay step's series, turn by turn. */
    const series = [...document.querySelectorAll(".wizard .series tbody tr")];
    expect(series.map((tr) => tr.children[0].textContent)).toEqual(["C", "R"]);
    expect([...series[0].children].slice(1).map((td) => td.textContent)).toEqual([
      "75",
      "99",
      "198",
      "276",
      "351",
      "351",
    ]);
    expect(document.querySelectorAll(".wizard .series thead th")).toHaveLength(7);
    /* The cap step's honoured name shows as an extra line. */
    expect(text()).toContain("honoured");
    /* The endpoint flag, with the jump to the endpoint form. */
    const flags = document.querySelector(".wizard .flags")!;
    expect(flags.textContent).toContain("send_include_usage is off, but usage arrived");
    expect(flags.querySelector("button")?.textContent?.trim()).toBe("Open the endpoint form");
    flags.querySelector("button")!.click();
    /* The proposal, as measured. */
    const proposal = document.querySelector(".wizard .proposal")!;
    expect(proposal.textContent).toContain("dial");
    expect(proposal.textContent).toContain("low, medium, high");
    expect(proposal.textContent).toContain('{"reasoning_effort":"high"}');
    expect(proposal.textContent).toContain("Vision");
    expect(proposal.textContent).toContain("false");

    /* "Use proposal" opens beta's form filled with the measured fields;
     * nothing is written until Save. */
    expect(document.querySelector("form.model-form")).toBeNull();
    buttonByText("Use proposal", proposal).click();
    flushSync();
    /* The terminal action closes the report; the row still offers it. */
    expect(document.querySelector("dialog.panel")).toBeNull();
    expect(run.textContent?.trim()).toBe("Report");
    const form = modelForm();
    expect(form.querySelector("h3")?.textContent).toBe("beta");
    expect(field<HTMLSelectElement>("reasoning_preset", form).value).toBe("dial_reasoning_effort");
    expect(field<HTMLSelectElement>("reasoning_shape", form).value).toBe("dial");
    expect(field<HTMLInputElement>("reasoning_levels", form).value).toBe("low, medium, high");
    expect(field<HTMLSelectElement>("reasoning_default", form).value).toBe("medium");
    expect(field<HTMLTextAreaElement>("fragment_low", form).value).toBe('{"reasoning_effort":"low"}');
    expect(field<HTMLInputElement>("resend_reasoning", form).checked).toBe(false);
    expect(field<HTMLInputElement>("vision", form).checked).toBe(false);
    /* Asserted fields carried over from the row, untouched. */
    expect(field<HTMLInputElement>("context_length", form).value).toBe("32768");
    expect(field<HTMLInputElement>("enabled", form).checked).toBe(true);
    expect(calls.filter((call) => call.method === "PUT")).toHaveLength(0);

    buttonByText("Save model", form).click();
    await until(() => callsTo("PUT", "/api/admin/endpoints/e1/models/beta").length === 1, "the PUT");
    expect(callsTo("PUT", "/api/admin/endpoints/e1/models/beta")[0].body).toEqual({
      enabled: true,
      context_length: 32768,
      vision: false,
      tools: false,
      tool_pictures: false,
      max_output_tokens: 4096,
      display_name: null,
      ...DIAL,
    });
    await until(() => verifiedBadgeOf("beta").textContent?.trim() === "verified", "the badge from the PUT reply");
    /* The report survives the save — it exists server-side — and the
     * row still opens it (the return-to-row test below has the scroll). */
    expect(document.querySelector(".wizard")).toBeNull();
    expect(buttonByText("Report", modelRow("beta"))).not.toBeNull();
  });

  it("'Use proposal' + a successful save hides the report and scrolls the model's row into view; editing another model or a plain save does neither", async () => {
    await mountWithDetail();
    on("POST", /^\/api\/admin\/endpoints\/e1\/models\/beta\/wizard$/, () => ({ body: GPT_OSS_RUN }));
    for (const model of ["beta", "gamma"]) {
      on("PUT", new RegExp(`^/api/admin/endpoints/e1/models/${model}$`), (call) => ({
        body: { ...row(model), ...(call.body as object) },
      }));
    }
    buttonByText("Run wizard", modelRow("beta")).click();
    await until(() => text().includes("proposal ready"), "the report");
    const tr = modelRow("beta");
    expect(tr.id).toBe("model-row-beta");
    /* jsdom has no scrollIntoView; the component optional-chains it, so the
     * spy is the only way it is ever called here. The keyed each keeps this
     * element across the detail updates below. */
    const scroll = vi.fn();
    (tr as HTMLTableRowElement & { scrollIntoView: unknown }).scrollIntoView = scroll;
    const proposalPanel = () => document.querySelector(".wizard .proposal")!;

    /* Use proposal (M5.8: it closes the report); the applied form is dirty,
     * so Edit on ANOTHER model keeps it and says so (M16). Cancel, then
     * gamma: the mark drops, and saving gamma leaves beta's report in place
     * and scrolls nothing. */
    buttonByText("Use proposal", proposalPanel()).click();
    flushSync();
    expect(document.querySelector(".wizard")).toBeNull();
    expect(modelForm().querySelector("h3")?.textContent).toBe("beta");
    buttonByText("Edit", modelRow("gamma")).click();
    flushSync();
    expect(modelForm().querySelector("h3")?.textContent).toBe("beta");
    expect(document.querySelector(".unsaved")).not.toBeNull();
    buttonByText("Cancel", modelForm()).click();
    flushSync();
    buttonByText("Edit", modelRow("gamma")).click();
    flushSync();
    expect(modelForm().querySelector("h3")?.textContent).toBe("gamma");
    buttonByText("Save model", modelForm()).click();
    await until(() => callsTo("PUT", "/api/admin/endpoints/e1/models/gamma").length === 1, "gamma's PUT");
    await until(() => document.querySelector("form.model-form") === null, "gamma's form to close");
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(buttonByText("Report", modelRow("beta"))).not.toBeNull();
    expect(scroll).not.toHaveBeenCalled();

    /* Reopen the report, use the proposal again and save beta: the row is
     * brought into view, centred, and the report stays offered. */
    buttonByText("Report", modelRow("beta")).click();
    await until(() => document.querySelector(".wizard .proposal") !== null, "the report again");
    buttonByText("Use proposal", proposalPanel()).click();
    flushSync();
    expect(modelForm().querySelector("h3")?.textContent).toBe("beta");
    buttonByText("Save model", modelForm()).click();
    await until(() => callsTo("PUT", "/api/admin/endpoints/e1/models/beta").length === 1, "beta's PUT");
    await until(() => scroll.mock.calls.length === 1, "the scroll");
    expect(buttonByText("Report", modelRow("beta"))).not.toBeNull();
    expect(scroll).toHaveBeenCalledWith(expect.objectContaining({ block: "center" }));
    expect(document.querySelector("form.model-form")).toBeNull();
    expect(modelRow("beta").textContent).toContain("dial low / medium / high · default medium");

    /* The mark is spent: a plain edit + save afterwards scrolls nothing. */
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    buttonByText("Save model", modelForm()).click();
    await until(() => callsTo("PUT", "/api/admin/endpoints/e1/models/beta").length === 2, "the second PUT");
    await until(() => document.querySelector("form.model-form") === null, "the form to close");
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(scroll).toHaveBeenCalledTimes(1);
  });

  it("polls the run's progress while the POST is in flight, and stops when it lands", async () => {
    await mountWithDetail();
    const held = deferred<Reply>();
    on("POST", /^\/api\/admin\/endpoints\/e1\/models\/beta\/wizard$/, () => held.promise);
    /* The GET of the same path: the steps that have FINISHED so far. */
    on("GET", /^\/api\/admin\/endpoints\/e1\/models\/beta\/wizard$/, () => ({
      body: {
        running: true,
        steps: [
          { id: "reachability", status: "pass", detail: "listed; 3 models" },
          { id: "cap", status: "pass", detail: "max_tokens honoured (finish_reason=length)" },
        ],
      },
    }));

    buttonByText("Run wizard", modelRow("beta")).click();
    await until(
      () => document.querySelectorAll(".wizard .step.state-running").length === 1,
      "the first progress snapshot",
    );
    /* The first poll goes out at once — a 2 s wait before ANY progress is
     * indistinguishable from the static list this replaced. */
    const polls = callsTo("GET", "/api/admin/endpoints/e1/models/beta/wizard");
    expect(polls.length).toBeGreaterThanOrEqual(1);
    const steps = [...document.querySelectorAll(".wizard .step")];
    expect(steps.map((step) => step.querySelector(".status")?.textContent?.trim())).toEqual([
      "pass",
      "pass",
      "running",
      "queued",
      "queued",
      "queued",
      "queued",
      "queued",
      "queued",
    ]);

    held.resolve({ body: GPT_OSS_RUN });
    await until(
      () => document.querySelectorAll(".wizard .step:not(.state-queued):not(.state-running)").length === 7,
      "the report",
    );
    /* The run has landed: the poll loop's guard is the running flag, so the
     * loop ENDS rather than reading forever. Waiting out a full cadence is
     * the only way to see that — a shorter wait would pass either way. */
    const after = callsTo("GET", "/api/admin/endpoints/e1/models/beta/wizard").length;
    await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS + 200));
    expect(callsTo("GET", "/api/admin/endpoints/e1/models/beta/wizard")).toHaveLength(after);
    expect(text()).toContain("proposal ready");
  });

  it("the elapsed clock keeps counting across progress polls", async () => {
    /* Before M5.1 the start time lived in a closure inside the report's
     * effect, which the poll's slot replacement re-ran every 2 s: the clock
     * read 0:01, 0:00, 0:01, 0:00 for the whole run. Sampling across ONE
     * poll cadence is the shortest wait that tells the two apart. */
    await mountWithDetail();
    const held = deferred<Reply>();
    on("POST", /^\/api\/admin\/endpoints\/e1\/models\/beta\/wizard$/, () => held.promise);
    on("GET", /^\/api\/admin\/endpoints\/e1\/models\/beta\/wizard$/, () => ({
      body: { running: true, steps: [{ id: "reachability", status: "pass", detail: "listed" }] },
    }));
    const clock = () => /Elapsed (\d+:\d\d)/.exec(text())?.[1] ?? null;

    buttonByText("Run wizard", modelRow("beta")).click();
    await until(() => clock() !== null, "the running clock");
    const pollsBefore = callsTo("GET", "/api/admin/endpoints/e1/models/beta/wizard").length;
    const readings: string[] = [];
    for (let i = 0; i < 4; i++) {
      await new Promise((resolve) => setTimeout(resolve, 1000));
      readings.push(clock() ?? "none");
    }
    /* At least one full poll cadence elapsed while sampling. */
    expect(callsTo("GET", "/api/admin/endpoints/e1/models/beta/wizard").length).toBeGreaterThan(pollsBefore);
    const seconds = readings.map((r) => Number(r.split(":")[1]) + 60 * Number(r.split(":")[0]));
    expect(seconds[seconds.length - 1]).toBeGreaterThanOrEqual(3);
    for (let i = 1; i < seconds.length; i++) expect(seconds[i]).toBeGreaterThanOrEqual(seconds[i - 1]);

    held.resolve({ body: GPT_OSS_RUN });
    await until(() => text().includes("proposal ready"), "the report");
  });

  it("a failing progress poll leaves the run alone", async () => {
    await mountWithDetail();
    const held = deferred<Reply>();
    on("POST", /^\/api\/admin\/endpoints\/e1\/models\/beta\/wizard$/, () => held.promise);
    /* No GET route: the stub answers 500, which the poll must swallow. */
    buttonByText("Run wizard", modelRow("beta")).click();
    await until(() => text().includes("expect 4–8"), "the running state");
    await until(
      () => callsTo("GET", "/api/admin/endpoints/e1/models/beta/wizard").length >= 1,
      "a poll attempt",
    );
    expect(document.querySelectorAll(".wizard .step.state-running")).toHaveLength(1);
    held.resolve({ body: GPT_OSS_RUN });
    await until(() => text().includes("proposal ready"), "the report");
  });

  it("M5.4: hiding a running wizard keeps it going, the row reads the state, and landing never re-opens the panel", async () => {
    const confirmSpy = vi.fn((_message?: string) => true);
    vi.stubGlobal("confirm", confirmSpy);
    await mountWithDetail();
    const held = deferred<Reply>();
    on("POST", /^\/api\/admin\/endpoints\/e1\/models\/beta\/wizard$/, () => held.promise);
    on("GET", /^\/api\/admin\/endpoints\/e1\/models\/beta\/wizard$/, () => ({
      body: { running: true, steps: [] },
    }));
    const panel = () => document.querySelector<HTMLElement>("dialog.panel.wizard-panel");
    const run = buttonByText("Run wizard", modelRow("beta"));
    run.click();
    await until(() => panel() !== null, "the panel");
    expect(run.textContent?.trim()).toBe("Running…");

    /* Hide mid-run: the panel goes, the run does not — the poll keeps
     * going and the row still says so. */
    (panel()!.querySelector('[aria-label="Hide"]') as HTMLButtonElement).click();
    flushSync();
    expect(panel()).toBeNull();
    expect(run.textContent?.trim()).toBe("Running…");
    await until(() => document.activeElement === run, "focus back on the opener");
    const pollsBefore = callsTo("GET", "/api/admin/endpoints/e1/models/beta/wizard").length;
    await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS + 200));
    expect(callsTo("GET", "/api/admin/endpoints/e1/models/beta/wizard").length).toBeGreaterThan(pollsBefore);

    /* Landing while hidden: nothing pops open; the row reads "Report ready". */
    held.resolve({ body: GPT_OSS_RUN });
    await until(() => run.textContent?.trim() === "Report ready", "the landed state");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(panel()).toBeNull();
    expect(run.classList.contains("ready")).toBe(true);

    /* Clicking it shows the report (no new run, no confirm), and once seen
     * the row's button reads "Report" and reopens it. */
    const confirms = confirmSpy.mock.calls.length;
    const posts = callsTo("POST", "/api/admin/endpoints/e1/models/beta/wizard").length;
    run.click();
    await until(() => panel() !== null, "the report");
    expect(text()).toContain("proposal ready");
    expect(confirmSpy.mock.calls.length).toBe(confirms);
    expect(callsTo("POST", "/api/admin/endpoints/e1/models/beta/wizard")).toHaveLength(posts);
    (panel()!.querySelector('[aria-label="Hide"]') as HTMLButtonElement).click();
    flushSync();
    expect(run.textContent?.trim()).toBe("Report");
    run.click();
    await until(() => panel() !== null, "the report again");
    /* Escape hides too. */
    panel()!.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    flushSync();
    expect(panel()).toBeNull();
  });

  it("M5.4: one panel at a time, non-modal", async () => {
    vi.stubGlobal("confirm", vi.fn(() => true));
    await mountWithDetail();
    const heldA = deferred<Reply>();
    const heldB = deferred<Reply>();
    on("POST", /^\/api\/admin\/endpoints\/e1\/models\/alpha\/wizard$/, () => heldA.promise);
    on("POST", /^\/api\/admin\/endpoints\/e1\/models\/beta\/wizard$/, () => heldB.promise);
    on("GET", /^\/api\/admin\/endpoints\/e1\/models\/(alpha|beta)\/wizard$/, () => ({
      body: { running: true, steps: [] },
    }));
    buttonByText("Run wizard", modelRow("alpha")).click();
    await until(() => document.querySelector("dialog.panel.wizard-panel") !== null, "alpha's panel");
    const panelTitle = () => document.getElementById("wizard-panel-title")?.textContent?.trim();
    expect(panelTitle()).toBe("alpha");
    expect(navigate).toHaveBeenLastCalledWith("/admin/endpoints/e1/wizard/alpha", "push");
    /* Starting beta's shows beta's — REPLACING the history entry, so Hide
     * goes back to the page, not to alpha's panel; alpha keeps running
     * behind, its row says so. */
    buttonByText("Run wizard", modelRow("beta")).click();
    await until(() => panelTitle() === "beta", "beta's panel");
    expect(navigate).toHaveBeenLastCalledWith("/admin/endpoints/e1/wizard/beta", "replace");
    expect(document.querySelectorAll("dialog.panel")).toHaveLength(1);
    /* Focus moved to the swapped panel's Hide. */
    await until(() => document.activeElement?.getAttribute("aria-label") === "Hide", "focus on Hide");
    expect(buttonByText("Running…", modelRow("alpha"))).not.toBeNull();
    /* The shell is a non-modal dialog: open, no showModal. */
    const dialog = document.querySelector<HTMLDialogElement>("dialog.panel")!;
    expect(dialog.hasAttribute("open")).toBe(true);
    heldA.resolve({ body: GPT_OSS_RUN });
    heldB.resolve({ body: GPT_OSS_RUN });
    await until(() => text().includes("proposal ready"), "beta's report");
    expect(buttonByText("Report ready", modelRow("alpha"))).not.toBeNull();
  });

  it("a wizard failure lands in the panel, not as an exception; a declined confirm sends nothing", async () => {
    await mountWithDetail();
    on("POST", /^\/api\/admin\/endpoints\/e1\/models\/gamma\/wizard$/, () => ({
      status: 404,
      body: { detail: "no such endpoint" },
    }));
    buttonByText("Run wizard", modelRow("gamma")).click();
    await until(() => text().includes("The wizard could not run"), "the wizard error");
    expect(text()).toContain("no such endpoint");
    expect(document.querySelector(".wizard .step")).toBeNull();

    vi.stubGlobal("confirm", () => false);
    buttonByText("Run wizard", modelRow("alpha")).click();
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(callsTo("POST", "/api/admin/endpoints/e1/models/alpha/wizard")).toHaveLength(0);
  });

  it("a run whose request was dropped is followed to its report", async () => {
    await mountWithDetail();
    let running = true;
    on("POST", /^\/api\/admin\/endpoints\/e1\/models\/gamma\/wizard$/, () => ({ status: 504, body: null }));
    on("GET", /^\/api\/admin\/endpoints\/e1\/models\/gamma\/wizard$/, () => ({
      body: running ? { running: true, steps: [] } : { running: false, steps: [], run: GPT_OSS_RUN },
    }));
    buttonByText("Run wizard", modelRow("gamma")).click();
    await until(() => callsTo("GET", "/api/admin/endpoints/e1/models/gamma/wizard").length >= 2, "asked");
    expect(text()).not.toContain("The wizard could not run");
    running = false;
    await until(() => text().includes("proposal ready"), "the report", 6000);
    expect(text()).not.toContain("The wizard could not run");
  });

  it("one that never began says so, dropped or not", async () => {
    await mountWithDetail();
    on("POST", /^\/api\/admin\/endpoints\/e1\/models\/gamma\/wizard$/, () => ({ status: 504, body: null }));
    on("GET", /^\/api\/admin\/endpoints\/e1\/models\/gamma\/wizard$/, () => ({
      body: { running: false, steps: [], run: null },
    }));
    buttonByText("Run wizard", modelRow("gamma")).click();
    await until(() => text().includes("The wizard could not run"), "the error");
  });

  it("a 409 reads as the shared refusal, not as a bare server detail (a probe holds the model)", async () => {
    await mountWithDetail();
    on("POST", /^\/api\/admin\/endpoints\/e1\/models\/beta\/wizard$/, () => ({
      status: 409,
      body: { detail: { error: "already_running" } },
    }));
    buttonByText("Run wizard", modelRow("beta")).click();
    await until(() => text().includes("already in progress"), "the 409 text");
    expect(text()).toContain("a wizard run or measurement is already in progress");
    expect(text()).not.toContain("The wizard could not run");
  });
});

/* ---- Cap-parameter chips ---------------------------------------------------- */

describe("cap-parameter chips", () => {
  it("the two known names fill the field on click (aria-pressed follows the value); unknown text still saves", async () => {
    await mountWithDetail();
    on("PUT", /^\/api\/admin\/endpoints\/e1$/, (call) => ({
      body: { ...endpointA, ...(call.body as object), api_key: null },
    }));
    /* No combobox: the datalist arrow filtered against the value and
     * opened on nothing. */
    expect(document.querySelector("datalist")).toBeNull();
    expect(document.querySelector("input[list]")).toBeNull();
    const chips = [...document.querySelectorAll<HTMLButtonElement>(".chip")];
    expect(chips.map((chip) => chip.textContent?.trim())).toEqual([
      "max_tokens",
      "max_completion_tokens",
    ]);
    const input = field<HTMLInputElement>("output_cap_param");
    expect(input.value).toBe("max_tokens");
    expect(chips.map((chip) => chip.getAttribute("aria-pressed"))).toEqual(["true", "false"]);

    chips[1].click();
    flushSync();
    expect(input.value).toBe("max_completion_tokens");
    expect(chips.map((chip) => chip.getAttribute("aria-pressed"))).toEqual(["false", "true"]);

    /* Free text stays: a name the chips do not know is typed and saved. */
    setValue("output_cap_param", "max_new_tokens");
    expect(chips.map((chip) => chip.getAttribute("aria-pressed"))).toEqual(["false", "false"]);
    buttonByText("Save endpoint").click();
    await until(() => callsTo("PUT", "/api/admin/endpoints/e1").length === 1, "the PUT");
    expect(callsTo("PUT", "/api/admin/endpoints/e1")[0].body).toMatchObject({
      output_cap_param: "max_new_tokens",
    });
    await until(() => text().includes("Saved."), "the saved note");
    expect(input.value).toBe("max_new_tokens");
  });

  it("the usage box's hint says models on the endpoint can't change project files while it is off", async () => {
    await mountWithDetail();
    const box = field<HTMLInputElement>("send_include_usage");
    const hint = box.closest("label")!.nextElementSibling!;
    expect(hint.classList.contains("hint")).toBe(true);
    expect(hint.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Asks the engine to report token usage on streamed replies. Turn off only for a shim that rejects the option. Models on this endpoint can't change project files while it is off.",
    );
  });
});

/* ---- Context-length probe --------------------------------------------------- */

describe("measure context length", () => {
  const MEASURE = "/api/admin/endpoints/e1/models/beta/measure-context";

  function openBeta(): HTMLFormElement {
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    return modelForm();
  }

  /* The two-step button, scoped to the form's probe panel (the form's own
   * Cancel is another button). */
  function arm(form: HTMLFormElement): HTMLElement {
    buttonByText("Measure context length", form).click();
    flushSync();
    const panel = form.querySelector<HTMLElement>(".probe");
    if (panel === null) throw new Error("no probe panel");
    return panel;
  }

  /* Once a result exists, a new run starts from the result panel's
   * "Measure again" (the same question), not from the form. */
  function rearm(): HTMLElement {
    const panel = document.querySelector<HTMLElement>("dialog.panel.probe-panel");
    if (panel === null) throw new Error("no probe panel open");
    buttonByText("Measure again", panel).click();
    flushSync();
    const question = panel.querySelector<HTMLElement>('[aria-label="Measure again"]');
    if (question === null) throw new Error("no rerun question");
    return question;
  }

  it("two-step: the first click asks and states the cost, Cancel sends nothing, Measure now POSTs once with a running clock, and the result's 'Use N' fills the field", async () => {
    await mountWithDetail();
    const run = probeRun();
    const form = openBeta();
    const measure = buttonByText("Measure context length", form);
    expect(text()).not.toContain("Send one full-window prompt?");

    const panel = arm(form);
    expect(panel.textContent).toContain("Send one full-window prompt?");
    expect(panel.textContent).toContain("rejections are free");
    expect(panel.textContent).toContain("on a metered endpoint that costs money");
    /* An affordance in the form, not a modal. */
    expect(document.querySelector("dialog")).toBeNull();
    buttonByText("Cancel", panel).click();
    flushSync();
    expect(text()).not.toContain("Send one full-window prompt?");
    expect(callsTo("POST", MEASURE)).toHaveLength(0);
    /* The form is still open — the probe's Cancel is not the form's. */
    expect(document.querySelector("form.model-form")).not.toBeNull();

    buttonByText("Measure now", arm(form)).click();
    await until(() => text().includes("can take many minutes"), "the running state");
    /* The run renders in the non-modal probe panel (the URL names it);
     * the form's button now shows the state and re-opens it. */
    expect(navigate).toHaveBeenCalledWith("/admin/endpoints/e1/probe/beta", "push");
    const probePanel = () => document.querySelector<HTMLElement>("dialog.panel.probe-panel");
    expect(probePanel()).not.toBeNull();
    expect(measure.disabled).toBe(false);
    expect(measure.textContent?.trim()).toBe("Measuring…");
    expect(text()).toContain("Elapsed 0:00");
    /* The clock ticks outside the live region. */
    expect(form.querySelector('[role="status"]')?.textContent).not.toContain("Elapsed");
    const posts = callsTo("POST", MEASURE);
    expect(posts).toHaveLength(1);
    expect(posts[0].headers["Content-Type"]).toBe("application/json");
    expect(posts[0].body).toBeNull();
    /* The wizard shares the in-flight slot: refused meanwhile. */
    expect(buttonByText("Run wizard", modelRow("beta")).disabled).toBe(true);
    expect(buttonByText("Run wizard", modelRow("alpha")).disabled).toBe(false);
    /* The steps list live: the landed rejection, then the size in flight
     * with its own clock, and a Stop button. */
    run.progress({
      steps: [rejected(1048576)],
      current: { tokens: 524288, since: "2026-09-09T10:00:02Z" },
    });
    await until(() => text().includes("Sending an estimated"), "the live step list");
    const live = [...probePanel()!.querySelectorAll(".probe-steps.live li")];
    expect(live).toHaveLength(2);
    expect(live[0].textContent).toContain(`Sent an estimated ${(1048576).toLocaleString()} tokens → rejected`);
    expect(live[1].textContent).toContain(`Sending an estimated ${(524288).toLocaleString()} tokens…`);
    expect(live[1].className).toContain("in-flight");
    expect(buttonByText("Stop measuring", probePanel()!).disabled).toBe(false);

    run.land(PROBE_40K);
    await until(() => text().includes("Engine accepted"), "the result");
    /* Shown as it landed: seen, so the button reads "Result" and
     * reopens the panel; a new run starts from there. */
    expect(measure.textContent?.trim()).toBe("Result");
    expect(buttonByText("Run wizard", modelRow("beta")).disabled).toBe(false);
    const steps = [...probePanel()!.querySelectorAll(".probe-steps li")];
    expect(steps).toHaveLength(9);
    expect(steps[0].textContent).toContain(`Sent an estimated ${(1048576).toLocaleString()} tokens → rejected`);
    expect(steps[0].textContent).toContain("maximum context length is 40000");
    expect(steps[0].className).toContain("rejected");
    expect(steps[5].textContent).toContain(`Sent an estimated ${(32768).toLocaleString()} tokens → accepted`);
    expect(steps[5].textContent).toContain(`the engine counted ${(32770).toLocaleString()}`);
    expect(steps[5].className).toContain("accepted");
    /* The proposal is the usage count of the largest ACCEPTED probe. */
    expect(text()).toContain(`Engine accepted ${(36866).toLocaleString()} tokens`);
    expect(text()).not.toContain("estimated — the engine reported no usage");
    expect(text()).not.toContain("Stopped early");
    expect(field<HTMLInputElement>("context_length", form).value).toBe("32768");
    buttonByText(`Use ${(36866).toLocaleString()}`, probePanel()!).click();
    flushSync();
    expect(field<HTMLInputElement>("context_length", form).value).toBe("36866");
    /* The probe writes nothing: no PUT until the admin saves. "Use N" also
     * hides the panel (the form is the place to be now); the slot stays. */
    expect(calls.filter((call) => call.method === "PUT")).toHaveLength(0);
    expect(probePanel()).toBeNull();
    expect(form.querySelector(".probe")).toBeNull();
    expect(field<HTMLInputElement>("context_length", form).value).toBe("36866");
    /* Closing: this page pushed the entry, but the stubbed navigate never
     * moved the URL, so the fallback replaces the endpoint's own path (in
     * the app the URL matches and closing goes Back instead). */
    expect(navigate).toHaveBeenCalledTimes(2);
    expect(navigate).toHaveBeenLastCalledWith("/admin/endpoints/e1", "replace");
  });

  it("M5.4/M5.8: a seen, hidden probe result stays reachable through the Result button", async () => {
    await mountWithDetail();
    probeRun(PROBE_40K);
    const form = openBeta();
    buttonByText("Measure now", arm(form)).click();
    await until(() => text().includes("Engine accepted"), "the result");
    (document.querySelector('dialog.panel [aria-label="Hide"]') as HTMLButtonElement).click();
    flushSync();
    expect(document.querySelector("dialog.panel")).toBeNull();
    /* Seen: the button reads "Result" and reopens the panel — not a fresh
     * 20-minute run (M5.8: no link beside it). */
    expect(form.querySelectorAll("button.link")).toHaveLength(0);
    buttonByText("Result", form).click();
    await until(() => document.querySelector("dialog.panel.probe-panel") !== null, "the result again");
    expect(text()).toContain("Engine accepted");
    expect(callsTo("POST", MEASURE)).toHaveLength(1);
  });

  it("an inconclusive run says why and offers nothing to fill: truncated at every size, then a timeout at the first probe", async () => {
    await mountWithDetail();
    const run = probeRun(PROBE_TRUNCATED);
    const form = openBeta();
    /* The result lives in the probe panel, not the form. */
    const useButtons = () =>
      [...document.querySelectorAll("dialog.panel button")].filter((button) =>
        /^Use /.test(button.textContent?.trim() ?? ""),
      );

    buttonByText("Measure now", arm(form)).click();
    await until(() => text().includes("Inconclusive"), "the truncated result");
    expect(text()).toContain("without the secret word");
    expect(text()).toContain("drops the prompt's head");
    const steps = [...document.querySelectorAll("dialog.panel .probe-steps li")];
    expect(steps).toHaveLength(11);
    expect(steps.every((step) => step.className.includes("truncated"))).toBe(true);
    expect(steps[10].textContent).toContain(`Sent an estimated ${(1024).toLocaleString()} tokens → truncated`);
    expect(useButtons()).toHaveLength(0);
    expect(text()).not.toContain("Engine accepted");
    expect(field<HTMLInputElement>("context_length", form).value).toBe("32768");

    /* A second run may start from the result (M5.8: its "Measure again");
     * a timeout stops the run at once and says so — never "too large". */
    buttonByText("Measure now", rearm()).click();
    run.land(PROBE_TIMED_OUT);
    await until(() => text().includes("timed out"), "the timed-out result");
    expect(callsTo("POST", MEASURE)).toHaveLength(2);
    expect(document.querySelectorAll("dialog.panel .probe-steps li")).toHaveLength(1);
    expect(text()).toContain(`${(1048576).toLocaleString()}-token probe timed out`);
    expect(text()).toContain("says nothing about the window size");
    expect(useButtons()).toHaveLength(0);
    expect(field<HTMLInputElement>("context_length", form).value).toBe("32768");
  });

  it("announces how the run ended in one live region, and the trigger reports its two-step state", async () => {
    await mountWithDetail();
    const run = probeRun();
    const form = openBeta();
    const measure = buttonByText("Measure context length", form);
    const live = () => form.querySelector<HTMLElement>("p.sr[role='status']");
    /* Mounted before there is anything to say: a region added with its text
     * is not announced. */
    expect(live()).not.toBeNull();
    expect(live()?.textContent?.trim()).toBe("");
    expect(measure.getAttribute("aria-expanded")).toBe("false");
    /* Collapsed: no aria-controls, since the panel it would name is not in
     * the DOM yet (a dangling IDREF is what ARIA forbids). */
    expect(measure.hasAttribute("aria-controls")).toBe(false);

    const panel = arm(form);
    expect(measure.getAttribute("aria-expanded")).toBe("true");
    expect(measure.getAttribute("aria-controls")).toBe(panel.id);
    expect(panel.id).not.toBe("");

    buttonByText("Measure now", panel).click();
    await until(() => text().includes("can take many minutes"), "the running state");
    expect(live()?.textContent).toContain("Measuring context length for beta");
    /* One region: the per-second clock is not announced. */
    expect(form.querySelectorAll('[role="status"]')).toHaveLength(1);
    expect(live()?.textContent).not.toContain("Elapsed");

    run.land(PROBE_40K);
    await until(() => text().includes("Engine accepted"), "the result");
    expect(live()?.textContent).toContain(
      `Context length measurement finished for beta — engine accepted ${(36866).toLocaleString()} tokens.`,
    );

    buttonByText("Measure now", rearm()).click();
    run.land({ ...PROBE_TRUNCATED, ran_at: "2026-09-09T00:10:00Z" });
    await until(() => text().includes("Inconclusive"), "the inconclusive result");
    expect(live()?.textContent).toContain(
      "Context length measurement finished for beta — inconclusive.",
    );
  });

  it("Stop measuring posts the cancel once, and the stopped-early result lands with its caveat", async () => {
    await mountWithDetail();
    const run = probeRun();
    const form = openBeta();
    buttonByText("Measure now", arm(form)).click();
    await until(() => text().includes("can take many minutes"), "the running state");
    const panel = () => document.querySelector<HTMLElement>("dialog.panel.probe-panel")!;
    run.progress({
      steps: PROBE_STOPPED.steps.slice(0, 6),
      current: { tokens: 49152, since: "2026-09-09T10:00:30Z" },
    });
    await until(() => text().includes("Sending an estimated"), "the climb's probe in flight");
    const stop = buttonByText("Stop measuring", panel());
    stop.click();
    flushSync();
    await until(() => run.cancels.length === 1, "the cancel POST");
    expect(callsTo("POST", `${MEASURE}/cancel`)[0].headers["Content-Type"]).toBe("application/json");
    /* Asked once: the button waits for the landing, disabled. */
    expect(stop.textContent?.trim()).toBe("Stopping…");
    expect(stop.disabled).toBe(true);
    stop.click();
    flushSync();
    expect(run.cancels).toHaveLength(1);
    run.land(PROBE_STOPPED);
    await until(() => text().includes("Engine accepted"), "the partial result");
    expect(text()).toContain(`Engine accepted ${(32770).toLocaleString()} tokens`);
    expect(text()).toContain("Stopped early");
    expect(text()).toContain("cancelled after 7 probes");
    const steps = [...panel().querySelectorAll(".probe-steps li")];
    expect(steps).toHaveLength(7);
    expect(steps[6].className).toContain("cancelled");
    expect(steps[6].textContent).toContain(`Sent an estimated ${(49152).toLocaleString()} tokens → cancelled`);
    expect(buttonByText(`Use ${(32770).toLocaleString()}`, panel())).not.toBeNull();
  });

  it("a 409 reads as 'already in progress' (a wizard run or another probe holds the model); other failures keep the server's detail", async () => {
    await mountWithDetail();
    let status = 409;
    on("POST", new RegExp(`^${MEASURE}$`), () =>
      status === 409
        ? { status, body: { detail: { error: "already_running" } } }
        : { status, body: { detail: "no such endpoint" } },
    );
    const form = openBeta();
    buttonByText("Measure now", arm(form)).click();
    await until(() => text().includes("already in progress"), "the 409 text");
    const alert = document.querySelector('dialog.panel .probe[role="alert"]');
    expect(alert?.textContent).toContain(
      "a wizard run or measurement is already in progress",
    );
    expect(document.querySelectorAll("dialog.panel .probe-steps li")).toHaveLength(0);
    /* No Dismiss — hiding an error panel drops the slot, so the
     * button is back to its idle label. */
    (document.querySelector('dialog.panel [aria-label="Hide"]') as HTMLButtonElement).click();
    flushSync();
    expect(form.querySelector(".probe")).toBeNull();
    expect(buttonByText("Measure context length", form)).not.toBeNull();

    status = 404;
    buttonByText("Measure now", arm(form)).click();
    await until(() => text().includes("The measurement could not run"), "the 404 text");
    expect(text()).toContain("no such endpoint");
    expect(text()).not.toContain("already in progress");
  });
});

describe("WizardReport", () => {
  function mountReport(props: {
    run: WizardRun | null;
    running?: boolean;
    error?: string | null;
    progress?: WizardProgressStep[];
    onuse?: (proposal: unknown) => void;
  }): void {
    component = mount(WizardReport, {
      target: document.body,
      props: {
        model: "replay-dial",
        running: props.running ?? false,
        run: props.run,
        error: props.error ?? null,
        progress: props.progress ?? [],
        onuse: props.onuse,
      },
    });
    flushSync();
  }

  it("renders a replaying model's series, the resend proposal and the unmeasured list", () => {
    const onuse = vi.fn();
    mountReport({
      run: { ...REPLAY_RUN, unmeasured: ["vision"] },
      onuse,
    });
    const series = [...document.querySelectorAll(".series tbody tr")];
    expect(series.map((tr) => tr.children[0].textContent)).toEqual(["C", "R"]);
    expect([...series[0].children].slice(1).map((td) => td.textContent)).toEqual([
      "785",
      "0",
      "0",
      "0",
      "0",
      "0",
    ]);
    expect([...series[1].children].slice(1).map((td) => td.textContent)).toEqual([
      "785",
      "135",
      "101",
      "89",
      "61",
      "65",
    ]);
    expect(text()).toContain("replay required");
    expect(text()).toContain("no failures · proposal ready");
    expect(text()).toContain("Not measurable this run: vision");
    const proposal = document.querySelector(".proposal")!;
    expect(proposal.textContent).toContain("high");
    expect(proposalValue("Replay prior reasoning")).toBe("true");
    buttonByText("Use proposal").click();
    expect(onuse).toHaveBeenCalledWith(REPLAY_RUN.proposed);
  });

  it("without a proposal there is nothing to use; an error shows as an alert", () => {
    mountReport({
      run: {
        ran_at: "2026-09-03T10:00:00Z",
        report: {
          steps: [
            { id: "reachability", status: "fail", detail: "connection refused", data: null },
            { id: "cap", status: "skipped", detail: "", data: null },
          ],
          endpoint_flags: [],
        },
        proposed: null,
        unmeasured: [],
      },
    });
    expect(text()).toContain("1 failed · no proposal");
    expect(text()).toContain("No proposal from this run");
    expect([...document.querySelectorAll("button")].map((b) => b.textContent?.trim())).not.toContain(
      "Use proposal",
    );
    expect(document.querySelector(".step.skipped")).not.toBeNull();

    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    mountReport({ run: null, error: "The wizard could not run: boom." });
    expect(document.querySelector('[role="alert"]')?.textContent).toContain("boom");
  });

  it("a progress snapshot marks the finished steps done, the next one running, the rest queued", () => {
    mountReport({
      run: null,
      running: true,
      progress: [
        { id: "reachability", status: "pass", detail: "listed; 3 models" },
        { id: "cap", status: "pass", detail: "max_tokens honoured" },
      ],
    });
    const steps = [...document.querySelectorAll(".step")];
    expect(steps).toHaveLength(9);
    expect(steps.map((step) => step.querySelector(".status")?.textContent?.trim())).toEqual([
      "pass",
      "pass",
      "running",
      "queued",
      "queued",
      "queued",
      "queued",
      "queued",
      "queued",
    ]);
    /* A finished step carries the server's own detail; a queued one has none. */
    expect(steps[1].querySelector(".detail")?.textContent).toContain("max_tokens honoured");
    expect(steps[3].querySelector(".detail")).toBeNull();
    expect(steps[2].className).toContain("state-running");
  });

  it("the live region is one short line: no ticking clock in it, no report tables", () => {
    mountReport({
      run: null,
      running: true,
      progress: [{ id: "reachability", status: "pass", detail: "listed; 3 models" }],
    });
    /* One live region, and it is not the panel: announcing the whole report
     * (and a per-second clock) is what a wrapping aria-live did. */
    const live = [...document.querySelectorAll('[aria-live], [role="status"], [role="alert"]')];
    expect(live).toHaveLength(1);
    expect(live[0].className).toContain("sr-status");
    expect(live[0].textContent).toContain("Configuration wizard running for replay-dial");
    expect(live[0].textContent).toContain("step 2 of 9: Cap parameter");
    expect(live[0].textContent).not.toContain("Elapsed");
    expect(live[0].querySelector(".steps")).toBeNull();
    expect(text()).toContain("Elapsed 0:00");

    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    mountReport({ run: REPLAY_RUN });
    const landed = document.querySelector('.sr-status[role="status"]')!;
    expect(landed.textContent).toContain("Configuration wizard finished for replay-dial");
    expect(landed.textContent).toContain("proposal ready");
    /* The evidence stays outside every live region — read on demand. */
    expect(document.querySelector('[role="status"] .series')).toBeNull();
    expect(document.querySelector(".series")).not.toBeNull();
  });
});

/* ---- M5.7: a run outlives the page ------------------------------------------- */

describe("M5.7: runs survive navigation", () => {
  const WIZARD = "/api/admin/endpoints/e1/models/beta/wizard";
  const MEASURE = "/api/admin/endpoints/e1/models/beta/measure-context";
  const running = (started_at = "2026-09-09T10:00:00Z") => ({
    running: true,
    started_at,
    ran_at: null,
  });
  const stored = (ran_at: string) => ({ running: false, started_at: null, ran_at });
  function withRuns(runs: Partial<AdminModelEntry["runs"]>): AdminEndpointDetail {
    const detail = detailA();
    return {
      ...detail,
      models: detail.models.map((entry) =>
        entry.model === "beta" ? { ...entry, runs: { ...entry.runs, ...runs } } : entry,
      ),
    };
  }
  /* Leave and come back: the component is unmounted and mounted again, as
   * the router does; the viewed-runs record is the only client state left. */
  async function comeBack(detail: AdminEndpointDetail): Promise<void> {
    if (component !== null) unmount(component);
    component = null;
    document.body.innerHTML = "";
    calls.length = 0;
    routes = routes.filter((route) => !String(route.pattern).includes("endpoints\\/e1$"));
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: detail }));
    mountEndpoint();
    await until(() => document.querySelectorAll("tr.model").length === 3, "the table again");
    await new Promise((resolve) => setTimeout(resolve, 0));
  }

  it("a wizard run in flight restores as Running… with the server's clock and lands from the poll", async () => {
    let progress: WizardProgress = { running: true, started_at: "2026-09-09T10:00:00Z", steps: [], run: null };
    on("GET", new RegExp(`^${WIZARD}$`), () => ({ body: progress }));
    await mountWithDetail(withRuns({ wizard: running() }));
    const run = () => buttonByText("Running…", modelRow("beta"));
    expect(run()).not.toBeNull();
    /* Nothing pops open on its own: the URL owns the panel. */
    expect(document.querySelector("dialog.panel")).toBeNull();
    expect(navigate).not.toHaveBeenCalled();
    expect(callsTo("POST", WIZARD)).toHaveLength(0);
    /* The poll resumed. */
    await until(() => callsTo("GET", WIZARD).length >= 1, "the resumed poll");
    /* The run lands while this page is on it: the poll reads the stored
     * report from the same route and the row reads Report ready. */
    progress = { running: false, started_at: null, steps: [], run: GPT_OSS_RUN };
    await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS + 50));
    await until(
      () => modelRow("beta").querySelector(".wizard-button")?.textContent?.trim() === "Report ready",
      "the landed state from the poll",
    );
    buttonByText("Report ready", modelRow("beta")).click();
    flushSync();
    await until(() => document.querySelector("dialog.panel.wizard-panel") !== null, "the panel");
    expect(text()).toContain("Configuration wizard finished for beta");
  });

  it("a report that landed while away reads Report ready, then Report once viewed, across navigations", async () => {
    on("GET", new RegExp(`^${WIZARD}$`), () => ({
      body: { running: false, started_at: null, steps: [], run: GPT_OSS_RUN },
    }));
    const detail = withRuns({ wizard: stored(GPT_OSS_RUN.ran_at) });
    await mountWithDetail(detail);
    await until(
      () => modelRow("beta").querySelector(".wizard-button")?.textContent?.trim() === "Report ready",
      "the restored report",
    );
    expect(callsTo("GET", WIZARD)).toHaveLength(1);
    /* Other rows: nothing stored, nothing fetched. */
    expect(calls.filter((call) => call.path.includes("/models/alpha/"))).toHaveLength(0);
    expect(buttonByText("Run wizard", modelRow("alpha"))).not.toBeNull();

    buttonByText("Report ready", modelRow("beta")).click();
    flushSync();
    await until(() => document.querySelector("dialog.panel.wizard-panel") !== null, "the panel");
    expect(modelRow("beta").querySelector(".wizard-button")?.textContent?.trim()).toBe("Report");

    /* Leave and come back: viewed, so Report, not Report ready. */
    await comeBack(detail);
    await until(
      () => modelRow("beta").querySelector(".wizard-button")?.textContent?.trim() === "Report",
      "Report after coming back",
    );

    /* A NEW run (a later ran_at) is unseen again. */
    const later = { ...GPT_OSS_RUN, ran_at: "2026-09-09T11:00:00Z" };
    routes = routes.filter((route) => !String(route.pattern).includes("wizard"));
    on("GET", new RegExp(`^${WIZARD}$`), () => ({
      body: { running: false, started_at: null, steps: [], run: later },
    }));
    await comeBack(withRuns({ wizard: stored(later.ran_at) }));
    await until(
      () => modelRow("beta").querySelector(".wizard-button")?.textContent?.trim() === "Report ready",
      "unseen again",
    );
  });

  it("the viewed record is per user: another uid sees Report ready", async () => {
    on("GET", new RegExp(`^${WIZARD}$`), () => ({
      body: { running: false, started_at: null, steps: [], run: GPT_OSS_RUN },
    }));
    const detail = withRuns({ wizard: stored(GPT_OSS_RUN.ran_at) });
    await mountWithDetail(detail);
    await until(
      () => modelRow("beta").querySelector(".wizard-button")?.textContent?.trim() === "Report ready",
      "the restored report",
    );
    buttonByText("Report ready", modelRow("beta")).click();
    flushSync();
    await until(() => document.querySelector("dialog.panel.wizard-panel") !== null, "the panel");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    component = mount(AdminEndpoint, {
      target: document.body,
      props: {
        me: { uid: "u2", username: "other", is_admin: true, may_create_projects: true, modes: { project: true } },
        navigate,
        endpointId: "e1",
      },
    });
    await until(
      () =>
        document.querySelectorAll("tr.model").length === 3 &&
        modelRow("beta").querySelector(".wizard-button")?.textContent?.trim() === "Report ready",
      "Report ready for the other user",
    );
  });

  it("a run that ended without storing a report says so instead of showing the previous one", async () => {
    let progress: WizardProgress = {
      running: true,
      started_at: "2026-09-09T10:00:00Z",
      steps: [],
      run: null,
    };
    on("GET", new RegExp(`^${WIZARD}$`), () => ({ body: progress }));
    /* A previous report exists (ran_at known to the detail) and the run in
     * flight is a later one. */
    await mountWithDetail(withRuns({ wizard: { ...running(), ran_at: GPT_OSS_RUN.ran_at } }));
    expect(buttonByText("Running…", modelRow("beta"))).not.toBeNull();
    /* It ends, and the stored report is still the OLD one. */
    progress = { running: false, started_at: null, steps: [], run: GPT_OSS_RUN };
    await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS + 50));
    await until(
      () => modelRow("beta").querySelector(".wizard-button")?.textContent?.trim() === "Report ready",
      "the ended state",
    );
    buttonByText("Report ready", modelRow("beta")).click();
    flushSync();
    await until(() => text().includes(RUN_ENDED_WITHOUT_RESULT), "the ended-without-result message");
  });

  it("a probe in flight restores as Measuring… and its stored result as Result ready, viewed per ran_at", async () => {
    let state: ProbeState = {
      running: true,
      started_at: "2026-09-09T10:00:00Z",
      progress: { steps: [], current: null },
      result: null,
    };
    on("GET", new RegExp(`^${MEASURE}$`), () => ({ body: state }));
    await mountWithDetail(withRuns({ probe: running() }));
    /* The probe's button lives in the form: open it. */
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    const measure = () => modelForm().querySelector<HTMLButtonElement>(".probe-button")!;
    expect(measure().textContent?.trim()).toBe("Measuring…");
    expect(callsTo("POST", MEASURE)).toHaveLength(0);
    await until(() => callsTo("GET", MEASURE).length >= 1, "the resumed probe poll");
    state = { running: false, started_at: null, progress: null, result: PROBE_40K };
    await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS + 50));
    await until(() => measure().textContent?.trim() === "Result ready", "the landed probe");
    measure().click();
    flushSync();
    await until(() => text().includes("Engine accepted"), "the result panel");
    expect(measure().textContent?.trim()).toBe("Result");

    /* Come back: stored and viewed → the idle label; a later ran_at → Result ready. */
    const detail = withRuns({ probe: stored(PROBE_40K.ran_at) });
    await comeBack(detail);
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    await until(() => callsTo("GET", MEASURE).length >= 1, "the stored result fetch");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(measure().textContent?.trim()).toBe("Result");

    const later = { ...PROBE_40K, ran_at: "2026-09-09T12:00:00Z" };
    state = { running: false, started_at: null, progress: null, result: later };
    await comeBack(withRuns({ probe: stored(later.ran_at) }));
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    await until(() => measure().textContent?.trim() === "Result ready", "unseen again");
  });
});

describe("races between the page's poll and its own POST", () => {
  const WIZARD = "/api/admin/endpoints/e1/models/beta/wizard";
  const MEASURE = "/api/admin/endpoints/e1/models/beta/measure-context";
  const idle = (ran_at: string | null = null) => ({ running: false, started_at: null, ran_at });
  function withRuns(runs: Partial<AdminModelEntry["runs"]>): AdminEndpointDetail {
    const detail = detailA();
    return {
      ...detail,
      models: detail.models.map((entry) =>
        entry.model === "beta" ? { ...entry, runs: { ...entry.runs, ...runs } } : entry,
      ),
    };
  }
  const wizardLabel = () => modelRow("beta").querySelector(".wizard-button")?.textContent?.trim();

  it("the page's own first poll beating its POST does not end the run or lose the report", async () => {
    /* The server has a PREVIOUS report stored; the page starts a new run.
     * Its first poll reaches the server before the POST claims the slot and
     * reads running:false with the OLD report — which must not land, must
     * not read as ended, and must not stop the poll. */
    const old = { ...GPT_OSS_RUN, ran_at: "2026-09-01T00:00:00Z" };
    const polls: WizardProgress[] = [
      { running: false, started_at: null, steps: [], run: old },
      { running: true, started_at: "2026-09-09T10:00:00Z", steps: [], run: null },
    ];
    let served = 0;
    on("GET", new RegExp(`^${WIZARD}$`), () => ({
      body: polls[Math.min(served++, polls.length - 1)],
    }));
    const held = deferred<Reply>();
    on("POST", new RegExp(`^${WIZARD}$`), () => held.promise);
    on("GET", new RegExp(`^${WIZARD}$`), () => ({ body: polls[polls.length - 1] }));
    /* The old report was viewed before, so the row offers Run wizard. */
    markRunViewed(admin.uid, "e1", "wizard", "beta", old.ran_at);
    await mountWithDetail(withRuns({ wizard: idle(old.ran_at) }));
    await until(() => callsTo("GET", WIZARD).length >= 1, "the restore fetch");
    await until(() => wizardLabel() === "Report", "the restored, viewed report");
    /* A new run starts from the report's "Run again". */
    buttonByText("Report", modelRow("beta")).click();
    await until(() => document.querySelector("dialog.panel.wizard-panel") !== null, "the report");
    buttonByText("Run again", document.querySelector<HTMLElement>("dialog.panel")!).click();
    flushSync();
    await until(() => callsTo("POST", WIZARD).length === 1, "the POST");
    /* Two poll intervals: still running, nothing landed, no error. */
    await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS * 2 + 100));
    expect(wizardLabel()).toBe("Running…");
    expect(text()).not.toContain(RUN_ENDED_WITHOUT_RESULT);
    expect(callsTo("GET", WIZARD).length).toBeGreaterThan(2);
    held.resolve({ body: GPT_OSS_RUN });
    await until(() => text().includes("Configuration wizard finished for beta"), "the NEW report");
    expect(text()).toContain("9/3/2026");
  });

  it("a 409 from the POST reaches the user, not the ended-without-result message", async () => {
    on("GET", new RegExp(`^${WIZARD}$`), () => ({
      body: { running: false, started_at: null, steps: [], run: null },
    }));
    on("POST", new RegExp(`^${WIZARD}$`), () => ({
      status: 409,
      body: { detail: { error: "already_running" } },
    }));
    await mountWithDetail();
    buttonByText("Run wizard", modelRow("beta")).click();
    flushSync();
    await until(() => text().includes("already in progress"), "the 409 message");
    expect(text()).not.toContain(RUN_ENDED_WITHOUT_RESULT);
  });

  it("Run wizard before the restore fetch lands still knows the previous ran_at", async () => {
    const old = { ...GPT_OSS_RUN, ran_at: "2026-09-01T00:00:00Z" };
    const restore = deferred<Reply>();
    let phase: "restore" | "running" | "ended" = "restore";
    on("GET", new RegExp(`^${WIZARD}$`), () => {
      if (phase === "restore") return restore.promise;
      if (phase === "running")
        return { body: { running: true, started_at: "2026-09-09T10:00:00Z", steps: [], run: null } };
      return { body: { running: false, started_at: null, steps: [], run: old } };
    });
    const held = deferred<Reply>();
    on("POST", new RegExp(`^${WIZARD}$`), () => held.promise);
    await mountWithDetail(withRuns({ wizard: idle(old.ran_at) }));
    /* The restore fetch is parked; the admin clicks Run meanwhile. */
    phase = "running";
    buttonByText("Run wizard", modelRow("beta")).click();
    flushSync();
    await until(() => callsTo("POST", WIZARD).length === 1, "the POST");
    restore.resolve({ body: { running: false, started_at: null, steps: [], run: old } });
    await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS + 50));
    expect(wizardLabel()).toBe("Running…");
    /* The run ends WITHOUT storing: the poll finds the OLD report. The
     * poll interval is longer than `until`'s patience, so wait for the next
     * poll to have gone out first. */
    phase = "ended";
    const polls = callsTo("GET", WIZARD).length;
    await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS + 50));
    await until(() => callsTo("GET", WIZARD).length > polls, "the next poll");
    /* The panel has been open since the click, so the outcome shows there
     * at once: the ended-without-result message, never the old report. */
    await until(() => text().includes(RUN_ENDED_WITHOUT_RESULT), "ended without result");
    expect(text()).not.toContain("Configuration wizard finished for beta");
    /* Seen (the panel is open): "Report" opens the message; hiding it drops
     * the error slot and the row offers "Run wizard" again. */
    expect(wizardLabel()).toBe("Report");
    (document.querySelector('dialog.panel [aria-label="Hide"]') as HTMLButtonElement).click();
    flushSync();
    expect(wizardLabel()).toBe("Run wizard");
  }, 10000);

  it("polls stop with the page", async () => {
    on("GET", new RegExp(`^${WIZARD}$`), () => ({
      body: { running: true, started_at: "2026-09-09T10:00:00Z", steps: [], run: null },
    }));
    on("GET", new RegExp(`^${MEASURE}$`), () => ({
      body: { running: true, started_at: "2026-09-09T10:00:00Z", progress: { steps: [], current: null }, result: null },
    }));
    await mountWithDetail(withRuns({ wizard: { ...idle(), running: true }, probe: { ...idle(), running: true } }));
    await until(() => callsTo("GET", WIZARD).length >= 1 && callsTo("GET", MEASURE).length >= 1, "polls");
    unmount(component!);
    component = null;
    const wizardPolls = callsTo("GET", WIZARD).length;
    const probePolls = callsTo("GET", MEASURE).length;
    await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS * 2 + 100));
    expect(callsTo("GET", WIZARD).length).toBe(wizardPolls);
    expect(callsTo("GET", MEASURE).length).toBe(probePolls);
  });

  it("a deep link to a stored report waits for the restore and shows it", async () => {
    const restore = deferred<Reply>();
    on("GET", new RegExp(`^${WIZARD}$`), () => restore.promise);
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: withRuns({ wizard: idle(GPT_OSS_RUN.ran_at) }) }));
    on("GET", /^\/api\/admin\/reasoning-presets$/, () => ({ body: PRESETS }));
    component = mount(AdminEndpoint, {
      target: document.body,
      props: { me: admin, navigate, endpointId: "e1", panel: { kind: "wizard", model: "beta" } },
    });
    await until(() => document.querySelectorAll("tr.model").length === 3, "the table");
    await new Promise((resolve) => setTimeout(resolve, 20));
    /* Not corrected away while the fetch is pending. */
    expect(navigate).not.toHaveBeenCalled();
    restore.resolve({ body: { running: false, started_at: null, steps: [], run: GPT_OSS_RUN } });
    await until(() => document.querySelector("dialog.panel.wizard-panel") !== null, "the deep-linked panel");
    expect(navigate).not.toHaveBeenCalled();
  });

  it("a poll that meets a 404 stops and says the run ended", async () => {
    let gone = false;
    on("GET", new RegExp(`^${WIZARD}$`), () =>
      gone
        ? { status: 404, body: { detail: "no such endpoint" } }
        : { body: { running: true, started_at: "2026-09-09T10:00:00Z", steps: [], run: null } },
    );
    await mountWithDetail(withRuns({ wizard: { ...idle(), running: true } }));
    await until(() => callsTo("GET", WIZARD).length >= 1, "the first poll");
    gone = true;
    await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS + 50));
    await until(() => wizardLabel() === "Report ready", "the ended state");
    const polls = callsTo("GET", WIZARD).length;
    await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS + 50));
    expect(callsTo("GET", WIZARD).length).toBe(polls);
  });
});

/* ---- M5.8: the row is the status surface, the panel the detail view --------- */

describe("M5.8: report lifecycle and the Edit toggle", () => {
  const WIZARD = "/api/admin/endpoints/e1/models/beta/wizard";
  const MEASURE = "/api/admin/endpoints/e1/models/beta/measure-context";
  const wizardLabel = () => modelRow("beta").querySelector(".wizard-button")?.textContent?.trim();
  const panel = () => document.querySelector<HTMLElement>("dialog.panel");

  it("the wizard button walks Run wizard → Running… → Report ready → Report, and Run again lives in the report", async () => {
    await mountWithDetail();
    const held = deferred<Reply>();
    on("POST", new RegExp(`^${WIZARD}$`), () => held.promise);
    on("GET", new RegExp(`^${WIZARD}$`), () => ({
      body: { running: true, started_at: "2026-09-09T10:00:00Z", steps: [], run: null },
    }));
    const confirmSpy = vi.fn(() => true);
    vi.stubGlobal("confirm", confirmSpy);
    expect(wizardLabel()).toBe("Run wizard");
    expect(modelRow("beta").querySelectorAll("button.link")).toHaveLength(0);

    buttonByText("Run wizard", modelRow("beta")).click();
    flushSync();
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(wizardLabel()).toBe("Running…");
    /* Hide the panel so the landing is unseen. */
    (panel()!.querySelector('[aria-label="Hide"]') as HTMLButtonElement).click();
    flushSync();
    held.resolve({ body: GPT_OSS_RUN });
    await until(() => wizardLabel() === "Report ready", "the unseen landing");
    /* The button opens the report; seen, it reads Report and still opens it. */
    buttonByText("Report ready", modelRow("beta")).click();
    await until(() => panel() !== null, "the report");
    expect(wizardLabel()).toBe("Report");
    (panel()!.querySelector('[aria-label="Hide"]') as HTMLButtonElement).click();
    flushSync();
    expect(panel()).toBeNull();
    buttonByText("Report", modelRow("beta")).click();
    await until(() => panel() !== null, "the report again");
    expect(callsTo("POST", WIZARD)).toHaveLength(1);

    /* Run again: the same cost question, a second POST, the panel shows the
     * run in place, the row reads Running…. */
    const held2 = deferred<Reply>();
    routes = routes.filter((route) => !(route.method === "POST" && String(route.pattern).includes("wizard")));
    on("POST", new RegExp(`^${WIZARD}$`), () => held2.promise);
    buttonByText("Run again", panel()!).click();
    flushSync();
    expect(confirmSpy).toHaveBeenCalledTimes(2);
    expect(callsTo("POST", WIZARD)).toHaveLength(2);
    expect(wizardLabel()).toBe("Running…");
    expect(panel()!.textContent).toContain("Configuration wizard running for beta");
    /* Declined: nothing happens. */
    held2.resolve({ body: GPT_OSS_RUN });
    await until(() => panel()!.textContent?.includes("Configuration wizard finished for beta") ?? false, "the second landing");
    confirmSpy.mockReturnValueOnce(false);
    buttonByText("Run again", panel()!).click();
    flushSync();
    expect(callsTo("POST", WIZARD)).toHaveLength(2);
    expect(wizardLabel()).toBe("Report");
  });

  it("Run again is refused while a probe holds the model, like the row's button", async () => {
    on("GET", new RegExp(`^${WIZARD}$`), () => ({
      body: { running: false, started_at: null, steps: [], run: GPT_OSS_RUN },
    }));
    on("GET", new RegExp(`^${MEASURE}$`), () => ({
      body: { running: true, started_at: "2026-09-09T10:00:00Z", progress: { steps: [], current: null }, result: null },
    }));
    const detail = detailA();
    const beta = detail.models.find((entry) => entry.model === "beta")!;
    beta.runs = {
      wizard: { running: false, started_at: null, ran_at: GPT_OSS_RUN.ran_at },
      probe: { running: true, started_at: "2026-09-09T10:00:00Z", ran_at: null },
    };
    await mountWithDetail(detail);
    await until(() => wizardLabel() === "Report ready", "the restored report");
    buttonByText("Report ready", modelRow("beta")).click();
    await until(() => panel() !== null, "the report");
    expect(buttonByText("Run again", panel()!).disabled).toBe(true);
  });

  it("Use proposal closes the report, scrolls to the form and leaves the report offered", async () => {
    await mountWithDetail();
    on("POST", new RegExp(`^${WIZARD}$`), () => ({ body: GPT_OSS_RUN }));
    buttonByText("Run wizard", modelRow("beta")).click();
    await until(() => text().includes("proposal ready"), "the report");
    buttonByText("Use proposal", panel()!).click();
    flushSync();
    expect(panel()).toBeNull();
    expect(modelForm().querySelector("h3")?.textContent).toBe("beta");
    expect(wizardLabel()).toBe("Report");
    /* Opening the panel pushed its own history entry (closing takes the
     * replace fallback here, since the stubbed navigate moves no URL). */
    expect(navigate).toHaveBeenCalledWith("/admin/endpoints/e1/wizard/beta", "push");
  });

  it("the probe button walks Measure context length → Measuring… → Result ready → Result; Measure again and no Dismiss", async () => {
    await mountWithDetail();
    const run = probeRun();
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    const form = modelForm();
    const measure = () => form.querySelector<HTMLButtonElement>(".probe-button")!;
    expect(measure().textContent?.trim()).toBe("Measure context length");
    measure().click();
    flushSync();
    buttonByText("Measure now", form.querySelector<HTMLElement>(".probe")!).click();
    await until(() => panel() !== null, "the running panel");
    expect(measure().textContent?.trim()).toBe("Measuring…");
    (panel()!.querySelector('[aria-label="Hide"]') as HTMLButtonElement).click();
    flushSync();
    run.land(PROBE_40K);
    await until(() => measure().textContent?.trim() === "Result ready", "the unseen result");
    measure().click();
    await until(() => panel() !== null, "the result");
    expect(measure().textContent?.trim()).toBe("Result");
    expect(form.querySelectorAll("button.link")).toHaveLength(0);
    expect([...panel()!.querySelectorAll("button")].map((b) => b.textContent?.trim())).not.toContain("Dismiss");
    /* Measure again: the question in the panel, NOT in the form; Cancel
     * disarms; Measure now POSTs again and the panel shows the run. */
    const run2 = probeRun();
    buttonByText("Measure again", panel()!).click();
    flushSync();
    expect(form.querySelector(".probe")).toBeNull();
    const question = panel()!.querySelector<HTMLElement>('[aria-label="Measure again"]')!;
    expect(question.textContent).toContain("Send one full-window prompt again?");
    buttonByText("Cancel", question).click();
    flushSync();
    expect(panel()!.querySelector('[aria-label="Measure again"]')).toBeNull();
    expect(callsTo("POST", MEASURE)).toHaveLength(1);
    buttonByText("Measure again", panel()!).click();
    flushSync();
    buttonByText("Measure now", panel()!.querySelector<HTMLElement>('[aria-label="Measure again"]')!).click();
    await until(() => callsTo("POST", MEASURE).length === 2, "the second POST");
    expect(measure().textContent?.trim()).toBe("Measuring…");
    expect(text()).toContain("can take many minutes");
    run2.land({ ...PROBE_40K, ran_at: "2026-09-09T11:00:00Z" });
  });

  it("hiding an error panel drops the slot; the buttons return to their idle labels", async () => {
    await mountWithDetail();
    on("POST", new RegExp(`^${WIZARD}$`), () => ({ status: 500, body: { detail: "boom" } }));
    on("GET", new RegExp(`^${WIZARD}$`), () => ({
      body: { running: false, started_at: null, steps: [], run: null },
    }));
    buttonByText("Run wizard", modelRow("beta")).click();
    await until(() => text().includes("boom"), "the error");
    expect(wizardLabel()).toBe("Report");
    (panel()!.querySelector('[aria-label="Hide"]') as HTMLButtonElement).click();
    flushSync();
    expect(wizardLabel()).toBe("Run wizard");
    /* The same through the browser's Back (the prop sync). */
  });

  it("a failed re-run keeps the stored report reachable: the error shows over it, and hiding keeps Report", async () => {
    on("GET", new RegExp(`^${WIZARD}$`), () => ({
      body: { running: false, started_at: null, steps: [], run: GPT_OSS_RUN },
    }));
    on("POST", new RegExp(`^${WIZARD}$`), () => ({
      status: 409,
      body: { detail: { error: "already_running" } },
    }));
    const detail = detailA();
    detail.models.find((entry) => entry.model === "beta")!.runs.wizard = {
      running: false,
      started_at: null,
      ran_at: GPT_OSS_RUN.ran_at,
    };
    await mountWithDetail(detail);
    await until(() => wizardLabel() === "Report ready", "the restored report");
    buttonByText("Report ready", modelRow("beta")).click();
    await until(() => panel() !== null, "the report");
    buttonByText("Run again", panel()!).click();
    flushSync();
    await until(() => text().includes("already in progress"), "the 409");
    /* The report is still there, under the error. */
    expect(panel()!.textContent).toContain("Configuration wizard ran");
    expect(buttonByText("Run again", panel()!)).not.toBeNull();
    (panel()!.querySelector('[aria-label="Hide"]') as HTMLButtonElement).click();
    flushSync();
    expect(wizardLabel()).toBe("Report");
    buttonByText("Report", modelRow("beta")).click();
    await until(() => panel() !== null, "the report again");
    expect(text()).not.toContain("already in progress");
  });

  it("focus stays in the panel after Run again, Measure again, its Cancel and Measure now", async () => {
    await mountWithDetail();
    const heldWizard = deferred<Reply>();
    on("POST", new RegExp(`^${WIZARD}$`), () => heldWizard.promise);
    on("GET", new RegExp(`^${WIZARD}$`), () => ({
      body: { running: true, started_at: "2026-09-09T10:00:00Z", steps: [], run: null },
    }));
    const probe = probeRun();
    /* A landed report first. */
    buttonByText("Run wizard", modelRow("beta")).click();
    flushSync();
    heldWizard.resolve({ body: GPT_OSS_RUN });
    await until(() => panel()?.textContent?.includes("Run again") ?? false, "the report");
    const again = buttonByText("Run again", panel()!);
    again.focus();
    const heldAgain = deferred<Reply>();
    routes = routes.filter((route) => !(route.method === "POST" && String(route.pattern).includes("wizard")));
    on("POST", new RegExp(`^${WIZARD}$`), () => heldAgain.promise);
    again.click();
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(panel()!.contains(document.activeElement)).toBe(true);
    /* Land it — a wizard in flight rightly disables the probe button. */
    heldAgain.resolve({ body: GPT_OSS_RUN });
    await until(() => panel()?.textContent?.includes("Run again") ?? false, "the second landing");
    (panel()!.querySelector('[aria-label="Hide"]') as HTMLButtonElement).click();
    flushSync();
    /* The probe: Measure again → the question's Measure now; Cancel → back
     * to Measure again; Measure now → the panel's Hide. */
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    const form = modelForm();
    form.querySelector<HTMLButtonElement>(".probe-button")!.click();
    flushSync();
    buttonByText("Measure now", form.querySelector<HTMLElement>(".probe")!).click();
    await until(() => panel() !== null, "the running probe");
    probe.land(PROBE_40K);
    await until(() => panel()?.textContent?.includes("Measure again") ?? false, "the result");
    buttonByText("Measure again", panel()!).click();
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(document.activeElement?.textContent?.trim()).toBe("Measure now");
    buttonByText("Cancel", panel()!.querySelector<HTMLElement>('[aria-label="Measure again"]')!).click();
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(document.activeElement?.textContent?.trim()).toBe("Measure again");
    probeRun();
    buttonByText("Measure again", panel()!).click();
    flushSync();
    buttonByText("Measure now", panel()!.querySelector<HTMLElement>('[aria-label="Measure again"]')!).click();
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(panel()!.contains(document.activeElement)).toBe(true);
    expect(document.activeElement?.getAttribute("aria-label")).toBe("Hide");
  });

  it("add-by-name keeps an open pristine form open (the toggle is the row's Edit only)", async () => {
    await mountWithDetail();
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    expect(modelForm().querySelector("h3")?.textContent).toBe("beta");
    setValue("add_model", "beta");
    document.querySelector<HTMLFormElement>("form.add")!.requestSubmit();
    flushSync();
    expect(modelForm().querySelector("h3")?.textContent).toBe("beta");
    /* And the arm is cleared when another panel opens over the result. */
  });

  it("the Measure again arm is cleared when another panel opens over it", async () => {
    await mountWithDetail();
    probeRun(PROBE_40K);
    on("POST", new RegExp(`^${WIZARD}$`), () => ({ body: GPT_OSS_RUN }));
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    const form = modelForm();
    form.querySelector<HTMLButtonElement>(".probe-button")!.click();
    flushSync();
    buttonByText("Measure now", form.querySelector<HTMLElement>(".probe")!).click();
    await until(() => panel()?.textContent?.includes("Measure again") ?? false, "the result");
    buttonByText("Measure again", panel()!).click();
    flushSync();
    expect(panel()!.querySelector('[aria-label="Measure again"]')).not.toBeNull();
    buttonByText("Run wizard", modelRow("beta")).click();
    await until(() => panel()?.textContent?.includes("Run again") ?? false, "the wizard report over it");
    form.querySelector<HTMLButtonElement>(".probe-button")!.click();
    await until(() => panel()?.textContent?.includes("Measure again") ?? false, "the result again");
    expect(panel()!.querySelector('[aria-label="Measure again"]')).toBeNull();
  });

  it("Edit again closes a pristine form and leaves a dirty one to Cancel", async () => {
    await mountWithDetail();
    const edit = () => buttonByText("Edit", modelRow("beta"));
    edit().click();
    flushSync();
    expect(document.querySelector("form.model-form")).not.toBeNull();
    edit().click();
    flushSync();
    expect(document.querySelector("form.model-form")).toBeNull();
    /* Typed then reverted: still pristine. */
    edit().click();
    flushSync();
    setValue("display_name", "Beta!", modelForm());
    setValue("display_name", "", modelForm());
    edit().click();
    flushSync();
    expect(document.querySelector("form.model-form")).toBeNull();
    /* Dirty: the toggle does nothing; Cancel still closes. */
    edit().click();
    flushSync();
    setValue("display_name", "Beta!", modelForm());
    edit().click();
    flushSync();
    expect(document.querySelector("form.model-form")).not.toBeNull();
    expect(field<HTMLInputElement>("display_name", modelForm()).value).toBe("Beta!");
    buttonByText("Cancel", modelForm()).click();
    flushSync();
    expect(document.querySelector("form.model-form")).toBeNull();
    /* Another row's Edit switches forms as before. */
    edit().click();
    flushSync();
    buttonByText("Edit", modelRow("gamma")).click();
    flushSync();
    expect(modelForm().querySelector("h3")?.textContent).toBe("gamma");
  });
});

/* ---- The tools capability --------------------------------------------------------- */

describe("the Tools capability", () => {
  const WIZARD = "/api/admin/endpoints/e1/models/beta/wizard";
  const WARNING =
    "The last check found this model doesn't handle tool calls. Project chats on it may fail or ignore files.";

  /* A run measured after the tools step: its eighth step and proposal. */
  function toolsRun(step: { status: "pass" | "fail" | "info" | "inconclusive"; detail: string }, tools: boolean, unmeasured: string[] = []): WizardRun {
    return {
      ran_at: "2026-09-28T09:00:00Z",
      report: {
        steps: [
          ...GPT_OSS_RUN.report.steps.slice(0, 6),
          {
            id: "tools",
            status: step.status,
            detail: step.detail,
            data: {
              tool: "get_code_word",
              matrix: {
                medium: {
                  fragment: { reasoning_effort: "medium" },
                  baseline: { outcome: "present", chars: 0 },
                  cold: { outcome: "answered", detail: "" },
                  warm: { outcome: step.status === "pass" ? "answered" : "no call", detail: "" },
                  outcome: step.status === "pass" ? "answered" : "no call",
                },
              },
              overhead: { measured: 402, reckoned: 990 },
              usage_seen: false,
            },
          },
          GPT_OSS_RUN.report.steps[6],
        ],
        endpoint_flags: [],
      },
      proposed: { ...DIAL, vision: false, tools },
      unmeasured,
    };
  }

  function withStored(run: WizardRun, settings: Partial<ModelSettings> = {}): AdminEndpointDetail {
    const detail = detailA();
    return {
      ...detail,
      models: detail.models.map((entry) =>
        entry.model === "beta"
          ? {
              ...entry,
              settings: row("beta", { enabled: true, ...settings }),
              runs: { ...entry.runs, wizard: { running: false, started_at: null, ran_at: run.ran_at } },
            }
          : entry,
      ),
    };
  }

  async function openBetaWith(run: WizardRun, settings: Partial<ModelSettings> = {}): Promise<HTMLFormElement> {
    on("GET", new RegExp(`^${WIZARD}$`), () => ({ body: { running: false, started_at: null, steps: [], run } }));
    await mountWithDetail(withStored(run, settings));
    await until(() => callsTo("GET", WIZARD).length === 1, "the stored report");
    await new Promise((resolve) => setTimeout(resolve, 0));
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    return modelForm();
  }

  function warning(form: ParentNode = document): string | null {
    return form.querySelector(".tools-warning")?.textContent?.replace(/\s+/g, " ").trim() ?? null;
  }

  it("a box beside Vision, seeded from the row; the PUT sends it both ways; the table has a column", async () => {
    await mountWithDetail({
      ...detailA(),
      models: [
        { model: "beta", status: "ok", enabled: true, settings: row("beta", { enabled: true, tools: true }), runs: noRuns() },
        { model: "gamma", status: "ok", enabled: true, settings: row("gamma", { enabled: true }), runs: noRuns() },
      ],
    });
    const headers = [...document.querySelectorAll(".models thead th")].map((th) => th.textContent?.trim());
    expect(headers).toEqual(["Model", "Context", "Reasoning", "Actions"]);
    const toolsCell = (model: string) => (chips(model).includes("tools") ? "yes" : "no");
    expect([toolsCell("beta"), toolsCell("gamma")]).toEqual(["yes", "no"]);
    on("PUT", /^\/api\/admin\/endpoints\/e1\/models\/beta$/, (call) => ({ body: { ...row("beta"), ...(call.body as object) } }));

    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    const form = modelForm();
    const box = field<HTMLInputElement>("tools", form);
    expect(box.checked).toBe(true);
    expect(box.closest("label")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Tools — project chats may read the project's files through tool calls",
    );
    /* Right after Vision, in the same kind of row. */
    const checks = [...form.querySelectorAll('label.check input[type="checkbox"]')].map((input) => (input as HTMLInputElement).name);
    expect(checks.slice(0, 3)).toEqual(["enabled", "vision", "tools"]);
    /* No run behind it: no warning, nothing it describes. */
    expect(warning(form)).toBeNull();
    expect(box.hasAttribute("aria-describedby")).toBe(false);

    box.click();
    flushSync();
    buttonByText("Save model", form).click();
    await until(() => callsTo("PUT", "/api/admin/endpoints/e1/models/beta").length === 1, "the PUT");
    expect((callsTo("PUT", "/api/admin/endpoints/e1/models/beta")[0].body as { tools: boolean }).tools).toBe(false);
    await until(() => toolsCell("beta") === "no", "the column from the reply");
  });

  it("warns under the box when the last check refused tools or found them ignored — and describes the box by it", async () => {
    const form = await openBetaWith(toolsRun({ status: "fail", detail: "the engine refused a request with tools (HTTP 500)" }, false));
    expect(warning(form)).toBe(WARNING);
    const box = field<HTMLInputElement>("tools", form);
    expect(document.getElementById(box.getAttribute("aria-describedby") ?? "")?.textContent?.replace(/\s+/g, " ").trim()).toBe(WARNING);
    /* The warning never locks the box: the form stands on its own. */
    expect(box.disabled).toBe(false);
    box.click();
    flushSync();
    expect(box.checked).toBe(true);
    expect(warning(form)).toBe(WARNING);

    if (component !== null) unmount(component);
    component = null;
    document.body.innerHTML = "";
    routes = [];
    calls.length = 0;
    const info = await openBetaWith(toolsRun({ status: "info", detail: "accepted, not honoured: no call" }, false));
    expect(warning(info)).toBe(WARNING);
  });

  it("no warning after a check that couldn't measure tools, one that passed, or one from before the step", async () => {
    const cases: Array<[string, WizardRun]> = [
      ["unmeasured", toolsRun({ status: "fail", detail: "HTTP 503 — the model is restarting" }, false, ["tools"])],
      ["inconclusive", toolsRun({ status: "inconclusive", detail: "cut at the output cap" }, false, ["tools"])],
      ["passed", toolsRun({ status: "pass", detail: "called and answered" }, true)],
      ["older run", GPT_OSS_RUN],
    ];
    for (const [what, run] of cases) {
      const form = await openBetaWith(run);
      expect(warning(form), what).toBeNull();
      if (component !== null) unmount(component);
      component = null;
      document.body.innerHTML = "";
      routes = [];
      calls.length = 0;
    }
  });

  it("the report's eighth step: levels as rows, no overhead, the no-usage caveat; the proposal's Tools; Use proposal ticks it", async () => {
    /* The detail as wizard.py words a pass: the caveat is stepNote's alone. */
    const run = toolsRun({ status: "pass", detail: "called the tool and answered from its result at every level (medium answered)" }, true);
    const form = await openBetaWith(run);
    expect(field<HTMLInputElement>("tools", form).checked).toBe(false);
    buttonByText("Report ready", modelRow("beta")).click();
    flushSync();
    await until(() => document.querySelector("dialog.panel.wizard-panel .wizard") !== null, "the report");
    const steps = [...document.querySelectorAll(".wizard .step")];
    expect(steps.map((step) => step.querySelector(".label")?.textContent)).toEqual([
      "Reachability",
      "Cap parameter",
      "Streaming + usage",
      "Reasoning shape",
      "Vision",
      "Replay prior reasoning",
      "Tool calls",
      "Context length",
    ]);
    const tools = steps[6];
    expect(tools.querySelector("thead th")?.textContent).toBe("Level");
    expect([...tools.querySelectorAll("tbody td")].map((td) => td.textContent)).toEqual(["medium", "answered", "answered", "answered"]);
    expect(tools.textContent).toContain("Truncation can't be detected on this endpoint (no usage).");
    expect(tools.textContent!.toLowerCase().split("truncation can't be detected")).toHaveLength(2);
    expect(tools.textContent).not.toMatch(/overhead|402|990|usage_seen/);
    /* The shape step still says Form (control). */
    expect(steps[3].querySelector("thead th")?.textContent).toBe("Form");
    const proposal = document.querySelector(".wizard .proposal")!;
    const dts = [...proposal.querySelectorAll("dt")].map((dt) => dt.textContent);
    expect(dts.slice(-4)).toEqual(["Vision", "Tools", "Tool pictures", "Cost per picture"]);
    expect(proposalValue("Tools")).toBe("true");
    expect(text()).toContain("Up to about 70 requests, like the first run.");
    buttonByText("Use proposal", proposal).click();
    flushSync();
    expect(field<HTMLInputElement>("tools", modelForm()).checked).toBe(true);
  });

  it("a run that couldn't measure tools says the proposal keeps the current setting, as its Tools row shows", async () => {
    const run = toolsRun(
      {
        status: "fail",
        detail:
          "the model couldn't be measured (a timeout, an error or a gateway's refusal) (medium no call; no call at medium) — the current setting is carried, unmeasured",
      },
      true,
      ["tools"],
    );
    await openBetaWith(run, { tools: true });
    buttonByText("Report ready", modelRow("beta")).click();
    flushSync();
    await until(() => document.querySelector("dialog.panel.wizard-panel .wizard") !== null, "the report");
    const line = () => document.querySelector(".wizard .unmeasured")?.textContent?.replace(/\s+/g, " ").trim();
    expect(line()).toBe("Not measurable this run: tools — the proposal keeps the current setting there.");
    expect(proposalValue("Tools")).toBe("true");
  });

  it("an older report shows Tools as not measured, and Use proposal leaves the box as it was", async () => {
    const form = await openBetaWith(GPT_OSS_RUN, { tools: true });
    expect(field<HTMLInputElement>("tools", form).checked).toBe(true);
    buttonByText("Report ready", modelRow("beta")).click();
    flushSync();
    await until(() => document.querySelector("dialog.panel.wizard-panel .wizard") !== null, "the report");
    const proposal = document.querySelector(".wizard .proposal")!;
    expect(proposalValue("Tools")).toBe("—");
    expect(proposalValue("Tool pictures")).toBe("—");
    expect(proposalValue("Cost per picture")).toBe("—");
    buttonByText("Use proposal", proposal).click();
    flushSync();
    expect(field<HTMLInputElement>("tools", modelForm()).checked).toBe(true);
  });

  /* The picture step's data as wizard.py reports it: per level a control
   * and the trials run, stopping at the first picture not seen. */
  function pictureData(last: string, usage: Record<string, number> | null): Record<string, unknown> {
    const sample = { outcome: "absent", chars: 0, finish_reason: "stop", channel: null, status: 200, detail: "", usage };
    const trial = (outcome: string) => ({
      kind: "split",
      pictures: 1,
      outcome,
      named: outcome === "seen",
      in_order: outcome === "seen",
      per_picture: usage === null ? null : 268,
      request: sample,
      retry: null,
    });
    return {
      tool: "show_picture",
      size: [1448, 2048],
      rounds: 3,
      matrix: {
        medium: {
          fragment: { reasoning_effort: "medium" },
          control: sample,
          trials: last === "seen" ? Array.from({ length: 6 }, () => trial("seen")) : [trial("seen"), trial(last)],
          seen: last === "seen" ? 6 : 1,
          outcome: last,
        },
      },
      cost: { measured: usage === null ? null : 268, picture_tokens: usage === null ? null : 1024 },
    };
  }

  /* A run measured after the picture step: tools passed, then its ninth step. */
  function picturesRun(
    step: { status: "pass" | "fail" | "info" | "skipped" | "inconclusive"; detail: string; data?: Record<string, unknown> },
    proposed: { tool_pictures?: boolean; picture_tokens?: number | null } = {},
    unmeasured: string[] = [],
  ): WizardRun {
    const tools = toolsRun({ status: "pass", detail: "called the tool and answered from its result at every level (medium answered)" }, true);
    return {
      ...tools,
      report: {
        ...tools.report,
        steps: [
          ...tools.report.steps.slice(0, 7),
          {
            id: "tool_pictures",
            status: step.status,
            detail: step.detail,
            data: step.data ?? pictureData(step.status === "pass" ? "seen" : "not seen", { prompt_tokens: 1300 }),
          },
          tools.report.steps[7],
        ],
      },
      proposed: { ...DIAL, vision: true, tools: true, ...proposed },
      unmeasured,
    };
  }

  const PICTURES_WARNING =
    "The last check found this model doesn't see pictures in tool results. Project chats on it may misread or ignore the files it views.";

  function picturesBox(form: ParentNode = modelForm()): HTMLInputElement | null {
    return form.querySelector<HTMLInputElement>('[name="tool_pictures"]');
  }

  function squashed(el: Element | null | undefined): string | null {
    return el?.textContent?.replace(/\s+/g, " ").trim() ?? null;
  }

  it("Tool pictures: a box under Tools, shown only while Tools is on, seeded from the row; the PUT sends it, and off with Tools off", async () => {
    await mountWithDetail({
      ...detailA(),
      models: [
        {
          model: "beta",
          status: "ok",
          enabled: true,
          settings: row("beta", { enabled: true, vision: true, tools: true, tool_pictures: true, picture_tokens: 3712 }),
          runs: noRuns(),
        },
        { model: "gamma", status: "ok", enabled: true, settings: row("gamma", { enabled: true }), runs: noRuns() },
      ],
    });
    on("PUT", /^\/api\/admin\/endpoints\/e1\/models\/(beta|gamma)$/, (call) => ({ body: { ...row("beta"), ...(call.body as object) } }));
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    const form = modelForm();
    const box = picturesBox(form)!;
    expect(box.checked).toBe(true);
    expect(squashed(box.closest("label"))).toBe("Tool pictures — project chats may also see the project's images and PDF pages");
    const checks = [...form.querySelectorAll('label.check input[type="checkbox"]')].map((input) => (input as HTMLInputElement).name);
    expect(checks.slice(0, 4)).toEqual(["enabled", "vision", "tools", "tool_pictures"]);
    /* The measured cost beside it, and the box described by it. */
    const badge = form.querySelector(".badge.cost")!;
    expect(squashed(badge)).toBe("about 3,712 tokens per picture");
    expect(badge.classList.contains("unmeasured")).toBe(false);
    expect(box.getAttribute("aria-describedby")).toBe(badge.id);
    expect(form.querySelector(".pictures-warning")).toBeNull();

    /* Tools off: the box goes, and the PUT says off; the form still holds it. */
    field<HTMLInputElement>("tools", form).click();
    flushSync();
    expect(picturesBox(form)).toBeNull();
    expect(form.querySelector(".badge.cost")).toBeNull();
    field<HTMLInputElement>("tools", form).click();
    flushSync();
    expect(picturesBox(form)?.checked).toBe(true);
    field<HTMLInputElement>("tools", form).click();
    flushSync();
    buttonByText("Save model", form).click();
    await until(() => callsTo("PUT", "/api/admin/endpoints/e1/models/beta").length === 1, "the PUT");
    const body = callsTo("PUT", "/api/admin/endpoints/e1/models/beta")[0].body as Record<string, unknown>;
    expect([body.tools, body.tool_pictures, body.picture_tokens]).toEqual([false, false, 3712]);

    /* A row without it: tools on shows an empty box, and unmeasured cost. */
    await until(() => document.querySelector("form.model-form") === null, "the form to close");
    buttonByText("Edit", modelRow("gamma")).click();
    flushSync();
    expect(picturesBox()).toBeNull();
    field<HTMLInputElement>("tools", modelForm()).click();
    flushSync();
    expect(picturesBox()?.checked).toBe(false);
    const unmeasured = modelForm().querySelector(".badge.cost")!;
    expect(squashed(unmeasured)).toBe("not measured, counted as 1,024 tokens per picture");
    expect(unmeasured.classList.contains("unmeasured")).toBe(true);
    /* Vision off: said beside the box, never locked. */
    expect(squashed(picturesBox()!.closest("label"))).toContain("(needs Vision)");
    expect(picturesBox()!.disabled).toBe(false);
    picturesBox()!.click();
    flushSync();
    buttonByText("Save model", modelForm()).click();
    await until(() => callsTo("PUT", "/api/admin/endpoints/e1/models/gamma").length === 1, "the second PUT");
    const second = callsTo("PUT", "/api/admin/endpoints/e1/models/gamma")[0].body as Record<string, unknown>;
    expect([second.tools, second.tool_pictures]).toEqual([true, true]);
    expect("picture_tokens" in second).toBe(false);
  });

  it("warns under the Tool pictures box when the last picture check failed — and describes the box by it", async () => {
    const form = await openBetaWith(
      picturesRun({ status: "fail", detail: "the model didn't name the picture's colours (medium wrong colours)" }, { tool_pictures: false }),
      { vision: true, tools: true, tool_pictures: true },
    );
    const warning = form.querySelector(".pictures-warning")!;
    expect(squashed(warning)).toBe(PICTURES_WARNING);
    const box = picturesBox(form)!;
    expect(box.getAttribute("aria-describedby")?.split(" ")).toEqual([form.querySelector(".badge.cost")!.id, warning.id]);
    expect(box.disabled).toBe(false);
    /* The tools warning is not the pictures one. */
    expect(form.querySelector(".tools-warning")).toBeNull();
  });

  it("no pictures warning after a picture check skipped, unmeasured or passed, or one from before the step", async () => {
    const cases: Array<[string, WizardRun]> = [
      ["skipped", picturesRun({ status: "skipped", detail: "needs vision and tools" }, { tool_pictures: false })],
      ["unmeasured", picturesRun({ status: "fail", detail: "HTTP 503" }, { tool_pictures: true }, ["tool_pictures"])],
      ["passed", picturesRun({ status: "pass", detail: "named both colours in order at every level" }, { tool_pictures: true, picture_tokens: 1024 })],
      ["older run", toolsRun({ status: "pass", detail: "called and answered" }, true)],
    ];
    for (const [what, run] of cases) {
      const form = await openBetaWith(run, { vision: true, tools: true, tool_pictures: true });
      expect(form.querySelector(".pictures-warning"), what).toBeNull();
      if (component !== null) unmount(component);
      component = null;
      document.body.innerHTML = "";
      routes = [];
      calls.length = 0;
    }
  });

  it("the report's picture step: levels as rows of pictures seen, no raw figures; the proposal's rows; Use proposal ticks the box and sets the cost", async () => {
    const run = picturesRun(
      {
        status: "pass",
        detail: "named every picture's colours in order at every level (medium 6/6 seen); a 1448×2048 picture costs about 268 prompt tokens, counted as 1024",
      },
      { tool_pictures: true, picture_tokens: 1024 },
    );
    const form = await openBetaWith(run, { vision: true, tools: true });
    expect(picturesBox(form)?.checked).toBe(false);
    expect(squashed(form.querySelector(".badge.cost"))).toBe("not measured, counted as 1,024 tokens per picture");
    buttonByText("Report ready", modelRow("beta")).click();
    flushSync();
    await until(() => document.querySelector("dialog.panel.wizard-panel .wizard") !== null, "the report");
    const steps = [...document.querySelectorAll(".wizard .step")];
    expect(steps.map((step) => step.querySelector(".label")?.textContent)).toEqual([
      "Reachability",
      "Cap parameter",
      "Streaming + usage",
      "Reasoning shape",
      "Vision",
      "Replay prior reasoning",
      "Tool calls",
      "Tool pictures",
      "Context length",
    ]);
    const pictures = steps[7];
    expect([...pictures.querySelectorAll("thead th")].map((th) => th.textContent)).toEqual(["Level", "Seen", "Outcome"]);
    expect([...pictures.querySelectorAll("tbody td")].map((td) => td.textContent)).toEqual(["medium", "6 of 6", "seen"]);
    expect(pictures.querySelector(".note")).toBeNull();
    expect([...pictures.querySelectorAll(".extras dt")].map((dt) => dt.textContent)).toEqual(["tool"]);
    expect(pictures.textContent).not.toMatch(/picture_tokens|rounds|1448,|"measured"/);
    expect(proposalValue("Tool pictures")).toBe("true");
    expect(proposalValue("Cost per picture")).toBe("about 1,024 tokens per picture");
    buttonByText("Use proposal", document.querySelector(".wizard .proposal")!).click();
    flushSync();
    expect(picturesBox()?.checked).toBe(true);
    expect(squashed(modelForm().querySelector(".badge.cost"))).toBe("about 1,024 tokens per picture");
  });

  it("the report's picture step without usage: the caveat once, written here", async () => {
    const run = picturesRun(
      {
        status: "inconclusive",
        detail: "named every picture's colours in order (medium 6/6 seen) — the current setting is carried, unmeasured",
        data: pictureData("seen", null),
      },
      { tool_pictures: false, picture_tokens: null },
      ["tool_pictures"],
    );
    await openBetaWith(run, { vision: true, tools: true });
    buttonByText("Report ready", modelRow("beta")).click();
    flushSync();
    await until(() => document.querySelector("dialog.panel.wizard-panel .wizard") !== null, "the report");
    const pictures = [...document.querySelectorAll(".wizard .step")][7];
    const caveat = "What a picture costs can't be measured on this endpoint (no usage).";
    expect(squashed(pictures.querySelector(".note"))).toBe(caveat);
    /* The server's detail leaves usage to the note. */
    expect(pictures.textContent!.match(/usage/gi)).toHaveLength(1);
    expect(document.querySelector(".wizard")!.textContent!.split("can't be measured on this endpoint")).toHaveLength(2);
    expect(proposalValue("Cost per picture")).toBe("not measured, counted as 1,024 tokens per picture");
  });

  it("a run that couldn't measure tool pictures says the proposal keeps the current setting", async () => {
    const run = picturesRun({ status: "fail", detail: "the model couldn't be measured — the current setting is carried, unmeasured" }, { tool_pictures: true, picture_tokens: 1300 }, ["tool_pictures"]);
    await openBetaWith(run, { vision: true, tools: true, tool_pictures: true, picture_tokens: 1300 });
    buttonByText("Report ready", modelRow("beta")).click();
    flushSync();
    await until(() => document.querySelector("dialog.panel.wizard-panel .wizard") !== null, "the report");
    expect(squashed(document.querySelector(".wizard .unmeasured"))).toBe(
      "Not measurable this run: tool pictures — the proposal keeps the current setting there.",
    );
    expect(proposalValue("Tool pictures")).toBe("true");
    expect(proposalValue("Cost per picture")).toBe("about 1,300 tokens per picture");
  });

  it("the wizard button says what it measures and what it costs", async () => {
    await mountWithDetail();
    expect(buttonByText("Run wizard", modelRow("beta")).title).toBe(
      "Measure this model's reasoning shape, replay behaviour, vision, tool calls and tool pictures, and propose its settings (about 70 requests)",
    );
  });
});

function chips(model: string): string[] {
  return [...modelRow(model).querySelectorAll(".chips .badge")].map((b) => b.textContent?.trim() ?? "");
}

describe("M16 A2: the compact model list", () => {
  it("four columns; name, id when they differ, and chips for state", async () => {
    await mountWithDetail({
      ...detailA(),
      models: [
        { model: "beta", status: "ok", enabled: true, settings: row("beta", { enabled: true, vision: true, tools: true, display_name: "Beta" }), runs: noRuns() },
        { model: "gamma", status: "ok", enabled: false, settings: row("gamma", { enabled: false }), runs: noRuns() },
        { model: "delta", status: "not_listed", enabled: true, settings: row("delta", { enabled: true, display_name: "delta" }), runs: noRuns() },
        { model: "fresh", status: "new", enabled: false, settings: null, runs: noRuns() },
      ],
    });
    expect([...document.querySelectorAll(".models thead th")].map((th) => th.textContent?.trim())).toEqual([
      "Model",
      "Context",
      "Reasoning",
      "Actions",
    ]);
    expect(modelRow("beta").querySelector(".name")?.textContent).toBe("Beta");
    expect(modelRow("beta").querySelector(".id")?.textContent).toBe("beta");
    expect(modelRow("delta").querySelector(".name")).toBeNull();
    expect(chips("beta")).toEqual(["vision", "tools"]);
    expect(chips("gamma")).toEqual(["off"]);
    expect(chips("delta")).toEqual(["not listed"]);
    expect(chips("fresh")).toEqual(["new"]);
    expect(modelRow("beta").querySelectorAll("td")).toHaveLength(4);
    expect(modelRow("beta").textContent).not.toContain("Delete row");
  });

  it("Delete row lives in the edit form, behind its confirm", async () => {
    await mountWithDetail({
      ...detailA(),
      models: [{ model: "beta", status: "ok", enabled: true, settings: row("beta", { enabled: true }), runs: noRuns() }],
    });
    on("DELETE", /^\/api\/admin\/endpoints\/e1\/models\/beta$/, () => ({ status: 204 }));
    const confirmSpy = vi.fn(() => false);
    vi.stubGlobal("confirm", confirmSpy);
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    buttonByText("Delete row", modelForm()).click();
    expect(confirmSpy).toHaveBeenCalledWith(
      "Delete settings for beta? It disappears from the model picker; chats on it become read-only.",
    );
    expect(callsTo("DELETE", "/api/admin/endpoints/e1/models/beta")).toHaveLength(0);
    confirmSpy.mockReturnValue(true);
    buttonByText("Delete row", modelForm()).click();
    await until(() => callsTo("DELETE", "/api/admin/endpoints/e1/models/beta").length === 1, "the DELETE");
    await until(() => document.querySelector(".model-form") === null, "the form closes");
  });

  it("a configure form for a row with no settings has no Delete row", async () => {
    await mountWithDetail({
      ...detailA(),
      models: [{ model: "fresh", status: "new", enabled: false, settings: null, runs: noRuns() }],
    });
    buttonByText("Configure", modelRow("fresh")).click();
    flushSync();
    expect(modelForm().textContent).not.toContain("Delete row");
  });
});

describe("M16 A4: endpoint page items", () => {
  const two = () => ({
    ...detailA(),
    models: [
      { model: "beta", status: "ok" as const, enabled: true, settings: row("beta", { enabled: true }), runs: noRuns() },
      { model: "gamma", status: "ok" as const, enabled: true, settings: row("gamma", { enabled: true }), runs: noRuns() },
    ],
  });
  const notice = () => document.querySelector(".unsaved")?.textContent?.trim() ?? null;

  it("the Models hint is one line, with the rest behind More", async () => {
    await mountWithDetail(two());
    const hint = document.querySelector<HTMLDetailsElement>("details.more-hint")!;
    expect(hint.open).toBe(false);
    expect(hint.querySelector("summary")?.textContent).toContain("More");
    expect(hint.querySelector("p")?.textContent).toContain("Run wizard");
  });

  it("a pristine form toggles closed and another row opens; no notice", async () => {
    await mountWithDetail(two());
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    buttonByText("Edit", modelRow("gamma")).click();
    flushSync();
    expect(modelForm().querySelector("h3")?.textContent).toBe("gamma");
    buttonByText("Edit", modelRow("gamma")).click();
    flushSync();
    expect(document.querySelector(".model-form")).toBeNull();
    expect(notice()).toBeNull();
  });

  it("a dirty form is neither closed nor replaced by Edit: it says so, until reverted or cancelled", async () => {
    await mountWithDetail(two());
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    const input = field<HTMLInputElement>("context_length", modelForm());
    const before = input.value;
    input.value = "4096";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
    buttonByText("Edit", modelRow("gamma")).click();
    flushSync();
    expect(modelForm().querySelector("h3")?.textContent).toBe("beta");
    expect(field<HTMLInputElement>("context_length", modelForm()).value).toBe("4096");
    expect(notice()).toBe("This form has unsaved changes. Save or Cancel them first.");
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    expect(document.querySelector(".model-form")).not.toBeNull();
    input.value = before;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
    expect(notice()).toBeNull();
    buttonByText("Cancel", modelForm()).click();
    flushSync();
    buttonByText("Edit", modelRow("gamma")).click();
    flushSync();
    expect(notice()).toBeNull();
  });
});

describe("M16 A3: a default output cap stays blank and follows the context", () => {
  const beta = (extra: Partial<ModelSettings>): AdminEndpointDetail => ({
    ...detailA(),
    models: [
      { model: "beta", status: "ok", enabled: true, settings: row("beta", { enabled: true, max_output_tokens: 8192, ...extra }), runs: noRuns() },
    ],
  });
  const hint = () => document.querySelector(".model-form .cap-default")?.textContent?.trim();

  function openForm(): HTMLFormElement {
    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    return modelForm();
  }

  async function measureAndUse(form: HTMLFormElement): Promise<void> {
    probeRun(PROBE_40K);
    buttonByText("Measure context length", form).click();
    flushSync();
    buttonByText("Measure now", form.querySelector<HTMLElement>(".probe")!).click();
    await until(() => text().includes("Engine accepted"), "the result");
    buttonByText(`Use ${(36866).toLocaleString()}`, document.querySelector<HTMLElement>("dialog.panel")!).click();
    flushSync();
  }

  async function saved(form: HTMLFormElement): Promise<Record<string, unknown>> {
    on("PUT", /^\/api\/admin\/endpoints\/e1\/models\/beta$/, (call) => ({ body: { ...row("beta"), ...(call.body as object) } }));
    buttonByText("Save model", form).click();
    await until(() => callsTo("PUT", "/api/admin/endpoints/e1/models/beta").length === 1, "the PUT");
    return callsTo("PUT", "/api/admin/endpoints/e1/models/beta")[0].body as Record<string, unknown>;
  }

  it("a default row opens blank with the computed default named, and the hint follows the context field", async () => {
    await mountWithDetail(beta({ max_output_is_default: true }));
    const form = openForm();
    expect(field<HTMLInputElement>("max_output_tokens", form).value).toBe("");
    expect(hint()).toBe("Default: 8,192 — a quarter of the window, 1,024–16,384; follows the context length.");
    setValue("context_length", "131072", form);
    expect(hint()).toBe("Default: 16,384 — a quarter of the window, 1,024–16,384; follows the context length.");
    setValue("context_length", "", form);
    expect(hint()).toBe("Default: — a quarter of the window, 1,024–16,384; follows the context length.");
  });

  it("applying a measured context to a default row sends no cap, so the server recomputes it", async () => {
    await mountWithDetail(beta({ max_output_is_default: true }));
    const form = openForm();
    await measureAndUse(form);
    expect(hint()).toContain("Default: 9,216");
    const body = await saved(form);
    expect(body.context_length).toBe(36866);
    expect("max_output_tokens" in body).toBe(false);
  });

  it("applying a measured context to a typed row keeps its number", async () => {
    await mountWithDetail(beta({ max_output_is_default: false }));
    const form = openForm();
    expect(field<HTMLInputElement>("max_output_tokens", form).value).toBe("8192");
    await measureAndUse(form);
    const body = await saved(form);
    expect(body.context_length).toBe(36866);
    expect(body.max_output_tokens).toBe(8192);
  });
});
