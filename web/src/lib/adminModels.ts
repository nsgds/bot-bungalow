/* Admin panel (M3, reshaped M3.5): the pure helpers behind Admin.svelte,
 * AdminEndpoint.svelte and WizardReport.svelte — discovery-merge
 * bookkeeping, status and verified badges, form state <-> wire payloads,
 * the per-model reasoning struct (presets fill it, the wizard proposes it)
 * and its validation, the tolerant readers for the wizard report's
 * per-step data and the context-length probe's wording. No DOM and no
 * fetch: the calls are api.admin.* in api.ts.
 * Imported by the admin pages only, so it ships in their lazily loaded
 * chunk (App.svelte). */

import type {
  AdminEndpoint,
  AdminEndpointDetail,
  AdminEndpointInput,
  AdminModelEntry,
  ContextProbeResult,
  ContextProbeStep,
  ModelSettings,
  ModelSettingsInput,
  ModelStatus,
  ReasoningFragment,
  ReasoningPreset,
  ReasoningShape,
  ReasoningStruct,
  RunState,
  VerifiedBadge,
  VerifiedStatus,
  WizardProgressStep,
  WizardProposal,
  WizardReport,
  WizardStepId,
  WizardStepStatus,
} from "./api";
import { isPlainObject } from "./format";

/* ---- Discovery merge ------------------------------------------------------ */

/* The server's merge, re-derived client-side: the union of live-listed
 * models and configured rows, sorted by id. `new` = listed without a row,
 * `ok` = both, `not_listed` = a row the endpoint does not list right now
 * (kept — the server drops a row on the explicit delete, or with its
 * endpoint, not on absence from the listing). Lets the table
 * update after a row upsert/delete without another GET, which would
 * re-probe the endpoint. */
export function mergeModels(
  listed: Iterable<string>,
  rows: ModelSettings[],
  /* The entries being replaced — their `runs` carry over (a row
   * upsert says nothing about runs); a model new to the table has none. */
  previous: AdminModelEntry[] = [],
): AdminModelEntry[] {
  const live = new Set(listed);
  const byModel = new Map(rows.map((row) => [row.model, row]));
  const runsByModel = new Map(previous.map((entry) => [entry.model, entry.runs]));
  const names = [...new Set([...live, ...byModel.keys()])].sort();
  return names.map((model) => {
    const settings = byModel.get(model) ?? null;
    const status: ModelStatus = settings === null ? "new" : live.has(model) ? "ok" : "not_listed";
    return {
      model,
      status,
      enabled: settings?.enabled ?? false,
      settings,
      runs: runsByModel.get(model) ?? noRuns(),
    };
  });
}

/* The run state of a row nothing has run on. */
export function noRuns(): AdminModelEntry["runs"] {
  const none: RunState = { running: false, started_at: null, ran_at: null };
  return { wizard: none, probe: { ...none } };
}

/* What the endpoint listed at the last GET: every entry except `not_listed`. */
export function listedModels(models: AdminModelEntry[]): string[] {
  return models.filter((entry) => entry.status !== "not_listed").map((entry) => entry.model);
}

export function settingsRows(models: AdminModelEntry[]): ModelSettings[] {
  return models.flatMap((entry) => (entry.settings === null ? [] : [entry.settings]));
}

/* The merge after a settings-row upsert: a `new` model becomes `ok`; a
 * model absent from the last listing (configured ahead of it coming up)
 * appears as `not_listed`. */
export function withSettings(
  models: AdminModelEntry[],
  settings: ModelSettings,
): AdminModelEntry[] {
  const rows = settingsRows(models).filter((row) => row.model !== settings.model);
  return mergeModels(listedModels(models), [...rows, settings], models);
}

/* The merge after a settings-row delete: `ok` falls back to `new` (still
 * listed); `not_listed` disappears (nothing left to show). */
export function withoutSettings(models: AdminModelEntry[], model: string): AdminModelEntry[] {
  return mergeModels(
    listedModels(models),
    settingsRows(models).filter((row) => row.model !== model),
    models,
  );
}

export interface Badge {
  label: string;
  title: string;
}

export function badgeFor(status: ModelStatus): Badge {
  switch (status) {
    case "new":
      return {
        label: "new",
        title:
          "Listed by the endpoint, no settings row yet — invisible to users until configured and enabled.",
      };
    case "ok":
      return { label: "ok", title: "Listed by the endpoint and configured." };
    case "not_listed":
      return {
        label: "not listed",
        title:
          "Configured, but the endpoint does not list it right now. Kept on purpose: disappearing is often temporary.",
      };
  }
}

export interface ModelCounts {
  configured: number;
  enabled: number;
  listed: number;
}

export function modelCounts(models: AdminModelEntry[]): ModelCounts {
  return {
    configured: models.filter((entry) => entry.settings !== null).length,
    enabled: models.filter((entry) => entry.enabled).length,
    listed: listedModels(models).length,
  };
}

/* The one-line status on the endpoint list. */
export function endpointSummary(detail: AdminEndpointDetail): string {
  const counts = modelCounts(detail.models);
  if (detail.reachable) {
    return `Reachable · ${counts.listed} listed · ${counts.enabled} enabled`;
  }
  return `Unreachable · ${counts.enabled} enabled of ${counts.configured} configured`;
}

/* ---- Reasoning config ---------------------------------------------- */

export const REASONING_SHAPES: readonly ReasoningShape[] = ["switch", "dial", "none"];

/* The five measured fields (api.ts's ReasoningStruct) are what a preset's
 * `values`, a wizard proposal and the row itself carry; a preset pick or
 * "Use proposal" copies them into the row's form — there is no inheritance,
 * no endpoint default and no bulk apply. */

/* The server's default when a PUT omits the struct (the *Always on* preset). */
export const ALWAYS_ON: ReasoningStruct = {
  reasoning_shape: "none",
  reasoning_levels: ["on"],
  reasoning_default: "on",
  reasoning_fragments: { on: {} },
  resend_reasoning: false,
};

/* The struct out of anything that carries it (a row, a preset's values, a
 * proposal), without the carrier's other fields. */
export function reasoningStructOf(source: ReasoningStruct): ReasoningStruct {
  return {
    reasoning_shape: source.reasoning_shape,
    reasoning_levels: [...source.reasoning_levels],
    reasoning_default: source.reasoning_default,
    reasoning_fragments: Object.fromEntries(
      Object.entries(source.reasoning_fragments).map(([level, fragment]) => [level, { ...fragment }]),
    ),
    resend_reasoning: source.resend_reasoning,
  };
}

/* JSON-value equality: arrays in order, objects by key set (order-free). */
function deepEqual(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (Array.isArray(a) || Array.isArray(b)) {
    return (
      Array.isArray(a) &&
      Array.isArray(b) &&
      a.length === b.length &&
      a.every((item, index) => deepEqual(item, b[index]))
    );
  }
  if (isPlainObject(a) && isPlainObject(b)) {
    const keys = Object.keys(a);
    return keys.length === Object.keys(b).length && keys.every((key) => deepEqual(a[key], b[key]));
  }
  return false;
}

export function structEquals(a: ReasoningStruct, b: ReasoningStruct): boolean {
  return (
    a.reasoning_shape === b.reasoning_shape &&
    a.reasoning_default === b.reasoning_default &&
    a.resend_reasoning === b.resend_reasoning &&
    deepEqual(a.reasoning_levels, b.reasoning_levels) &&
    deepEqual(a.reasoning_fragments, b.reasoning_fragments)
  );
}

/* The preset whose values equal the struct, else null (= Custom — not a
 * catalogue entry, the picker's state when nothing equals the form). */
export function matchingPreset(
  presets: readonly ReasoningPreset[],
  struct: ReasoningStruct | null,
): string | null {
  if (struct === null) return null;
  return presets.find((preset) => structEquals(preset.values, struct))?.id ?? null;
}

/* The table cell's one-liner. */
export function reasoningSummary(struct: ReasoningStruct): string {
  switch (struct.reasoning_shape) {
    case "switch":
      return `switch · default ${struct.reasoning_default}`;
    case "dial":
      return `dial ${struct.reasoning_levels.join(" / ")} · default ${struct.reasoning_default}`;
    case "none":
      return struct.reasoning_default === "off" ? "no reasoning" : "always on";
  }
}

/* ---- Verified badge -------------------------------------------------------- */

/* The wire's VerifiedBadge (api.ts: derived server-side at read time, not
 * stored) in words. `partial` names what the run could not measure. The
 * row's reasoning_default is outside the comparison and, since M5.1,
 * not remarked on either: a preference the admin chose is not a note. */
export interface VerifiedLabel extends Badge {
  status: VerifiedStatus;
}

/* Wire field ids the report and `unmeasured` name, in words. The server draws
 * that list from "reasoning" / "resend_reasoning" / "vision" / "tools" /
 * "tool_pictures". An id from a later server passes through as itself. */
export function unmeasuredLabel(id: string): string {
  if (id === "resend_reasoning") return "replay";
  if (id === "tool_pictures") return "tool pictures";
  return id;
}

/* Fields a run that couldn't measure them proposes at the row's value. */
const CARRIED_WHEN_UNMEASURED: ReadonlySet<string> = new Set(["tools", "tool_pictures"]);

/* The report's line under the proposal for what the run couldn't measure:
 * tools and tool pictures carry the row's current setting, every other
 * field a default. */
export function unmeasuredNote(ids: readonly string[]): string {
  const named = `Not measurable this run: ${ids.map(unmeasuredLabel).join(", ")}`;
  const carried = ids.filter((id) => CARRIED_WHEN_UNMEASURED.has(id));
  if (carried.length === 0) return `${named} — the proposal carries a default there.`;
  if (carried.length === ids.length) return `${named} — the proposal keeps the current setting there.`;
  const which = carried.map(unmeasuredLabel).join(" and ");
  return `${named} — the proposal carries a default there (for ${which}, the current setting).`;
}

export function verifiedBadge(verified: VerifiedBadge | null | undefined): VerifiedLabel {
  if (verified === null || verified === undefined) {
    return {
      status: "unverified",
      label: "unverified",
      title: "No wizard run matches this row.",
    };
  }
  switch (verified.status) {
    case "verified":
      return {
        status: "verified",
        label: "verified",
        title: "The measured fields equal what the wizard last measured.",
      };
    case "partial":
      return {
        status: "partial",
        label: `verified except: ${verified.unmeasured.map(unmeasuredLabel).join(", ")}`,
        title:
          "The measured fields equal the wizard's proposal, but the run could not measure the listed ones.",
      };
    case "unverified":
      return {
        status: "unverified",
        label: "unverified",
        title:
          verified.ran_at === null
            ? "The wizard has not run on this model (or produced no proposal)."
            : "The row differs from what the wizard last measured — edited, refilled from a preset, or reclassified by a re-run.",
      };
  }
}

/* ---- Endpoint form -------------------------------------------------------- */

export type FieldErrors<Form> = Partial<Record<keyof Form, string>>;

export function hasErrors(errors: object): boolean {
  return Object.keys(errors).length > 0;
}

export interface EndpointForm {
  name: string;
  base_url: string;
  /* A key to store; "" = nothing typed (on update: keep the stored one). */
  api_key: string;
  /* Update only: forget the stored key (sends "", the server's clear). */
  clear_api_key: boolean;
  output_cap_param: string;
  send_include_usage: boolean;
}

/* The two names engines are known to honour, offered as chips under the
 * free-text field (the field stays free text: the parameter must accept a
 * name this list does not know). */
export const CAP_PARAM_NAMES: readonly string[] = ["max_tokens", "max_completion_tokens"];

export function emptyEndpointForm(): EndpointForm {
  return {
    name: "",
    base_url: "",
    api_key: "",
    clear_api_key: false,
    output_cap_param: "max_tokens",
    send_include_usage: true,
  };
}

/* The masked api_key is display-only — endpointPayload does not send it
 * back — so the form starts with an empty key field. */
export function endpointFormFrom(endpoint: AdminEndpoint): EndpointForm {
  return {
    name: endpoint.name,
    base_url: endpoint.base_url,
    api_key: "",
    clear_api_key: false,
    output_cap_param: endpoint.output_cap_param,
    send_include_usage: endpoint.send_include_usage,
  };
}

/* Stricter than the server's parse check on purpose: a pasted
 * "localhost:8000" parses as a URL whose scheme is "localhost". */
function isHttpUrl(text: string): boolean {
  try {
    const url = new URL(text);
    return url.protocol === "http:" || url.protocol === "https:";
  } catch {
    return false;
  }
}

export function validateEndpointForm(form: EndpointForm): FieldErrors<EndpointForm> {
  const errors: FieldErrors<EndpointForm> = {};
  if (form.name.trim() === "") errors.name = "Name is required.";
  const url = form.base_url.trim();
  if (url === "") {
    errors.base_url = "Base URL is required.";
  } else if (!isHttpUrl(url)) {
    errors.base_url = "Must be an http(s) URL, e.g. http://localhost:8000";
  } else if (/\/v1\/?$/.test(url)) {
    /* The server appends /v1/models and /v1/chat/completions itself. */
    errors.base_url = "Leave off the /v1 suffix — it is appended automatically.";
  }
  if (form.output_cap_param.trim() === "") {
    errors.output_cap_param =
      "Required: max_tokens for most engines, max_completion_tokens for OpenAI's reasoning models.";
  }
  return errors;
}

/* PUT semantics on the server: null keeps the stored key, "" clears it,
 * anything else replaces it. Clearing wins over typed text. */
export function apiKeyForUpdate(typed: string, clear: boolean): string | null {
  if (clear) return "";
  return typed === "" ? null : typed;
}

export function endpointPayload(form: EndpointForm, mode: "create" | "update"): AdminEndpointInput {
  return {
    name: form.name.trim(),
    base_url: form.base_url.trim(),
    api_key:
      mode === "create"
        ? form.api_key === ""
          ? null
          : form.api_key
        : apiKeyForUpdate(form.api_key, form.clear_api_key),
    output_cap_param: form.output_cap_param.trim(),
    send_include_usage: form.send_include_usage,
  };
}

/* ---- Model settings form -------------------------------------------------- */

export interface ModelForm {
  enabled: boolean;
  /* Numeric fields are text here (free typing; validated on save). */
  context_length: string;
  vision: boolean;
  tools: boolean;
  /* Shown, and sent as set, only while `tools` is on. */
  tool_pictures: boolean;
  /* The measured cost per picture: the row's, or a proposal's once used;
   * never typed. Null when not measured. */
  picture_tokens: number | null;
  /* The ONE cap — blank means the server's default (a quarter of the
   * window, at most 16,384 and at least 1,024, then bounded to half the
   * window). */
  max_output_tokens: string;
  display_name: string;
  reasoning_shape: ReasoningShape;
  /* Level ids as typed: comma-separated, in order. */
  reasoning_levels: string;
  reasoning_default: string;
  /* Level id -> fragment JSON text. Keys for levels no longer listed are
   * kept (retyping a level gets its fragment back); the payload sends the
   * listed levels only. */
  reasoning_fragments: Record<string, string>;
  resend_reasoning: boolean;
}

export function parseLevels(text: string): string[] {
  return text
    .split(",")
    .map((level) => level.trim())
    .filter((level) => level !== "");
}

export function levelsText(levels: readonly string[]): string {
  return levels.join(", ");
}

/* The textarea text for a level: its fragment, "{}" when none is stored. */
export function fragmentText(form: ModelForm, level: string): string {
  return form.reasoning_fragments[level] ?? "{}";
}

/* The form's five struct fields, from a struct (row / preset / proposal). */
function formFieldsOf(struct: ReasoningStruct): Pick<
  ModelForm,
  | "reasoning_shape"
  | "reasoning_levels"
  | "reasoning_default"
  | "reasoning_fragments"
  | "resend_reasoning"
> {
  return {
    reasoning_shape: struct.reasoning_shape,
    reasoning_levels: levelsText(struct.reasoning_levels),
    reasoning_default: struct.reasoning_default,
    reasoning_fragments: Object.fromEntries(
      Object.entries(struct.reasoning_fragments).map(([level, fragment]) => [
        level,
        JSON.stringify(fragment),
      ]),
    ),
    resend_reasoning: struct.resend_reasoning,
  };
}

export function modelFormFrom(settings: ModelSettings | null): ModelForm {
  if (settings === null) {
    return {
      enabled: false,
      context_length: "",
      vision: false,
      tools: false,
      tool_pictures: false,
      picture_tokens: null,
      max_output_tokens: "",
      display_name: "",
      ...formFieldsOf(ALWAYS_ON),
    };
  }
  return {
    enabled: settings.enabled,
    context_length: String(settings.context_length),
    vision: settings.vision,
    tools: settings.tools ?? false,
    tool_pictures: settings.tool_pictures ?? false,
    picture_tokens: settings.picture_tokens ?? null,
    max_output_tokens: settings.max_output_is_default ? "" : String(settings.max_output_tokens),
    display_name: settings.display_name ?? "",
    ...formFieldsOf(settings),
  };
}

/* A preset pick: the struct is COPIED into the form (the other fields stay).
 * Editing any of it afterwards is "Custom" — the picker follows the form. */
export function fillReasoning(form: ModelForm, struct: ReasoningStruct): ModelForm {
  return { ...form, ...formFieldsOf(struct) };
}

/* "Use proposal": the wizard's measured fields, `vision`, `tools`, `tool_pictures`
 * and the picture cost included; context length and the output cap are
 * the admin's assertions and stay. A run older than a step proposes none of
 * its fields: the form's stand. */
export function applyProposal(form: ModelForm, proposal: WizardProposal): ModelForm {
  return {
    ...fillReasoning(form, proposal),
    vision: proposal.vision,
    tools: proposal.tools ?? form.tools,
    tool_pictures: proposal.tool_pictures ?? form.tool_pictures,
    picture_tokens: proposal.picture_tokens === undefined ? form.picture_tokens : proposal.picture_tokens,
  };
}

/* The levels a shape can validly hold, seeded from what is typed: a switch
 * is fixed; `none` keeps a lone on/off; a dial keeps two or more levels.
 * Anything else is replaced by the shape's canonical set, and every listed
 * level gets a fragment text ("{}", not a guessed key). */
export function reshapeForm(form: ModelForm, shape: ReasoningShape): ModelForm {
  const typed = parseLevels(form.reasoning_levels);
  let levels: string[];
  switch (shape) {
    case "switch":
      levels = ["off", "on"];
      break;
    case "none":
      levels = typed.length === 1 && (typed[0] === "on" || typed[0] === "off") ? typed : ["on"];
      break;
    case "dial":
      levels = typed.length >= 2 ? typed : ["low", "medium", "high"];
      break;
  }
  let fallback = levels[0];
  if (shape === "dial" && levels.includes("medium")) fallback = "medium";
  const reasoning_default = levels.includes(form.reasoning_default)
    ? form.reasoning_default
    : fallback;
  return {
    ...form,
    reasoning_shape: shape,
    reasoning_levels: levelsText(levels),
    reasoning_default,
    reasoning_fragments: withFragmentTexts(form.reasoning_fragments, levels),
  };
}

/* Every listed level gets a text (kept when present, "{}" otherwise). */
export function withFragmentTexts(
  fragments: Record<string, string>,
  levels: readonly string[],
): Record<string, string> {
  const next = { ...fragments };
  for (const level of levels) next[level] ??= "{}";
  return next;
}

/* The reserved key a fragment sets (at its top level, or a tools key inside
 * chat_template_kwargs), worded; null when it sets none. Call after
 * validateFragment has said the text parses to an object. */
function reservedKeyProblem(text: string): string | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return null;
  }
  if (!isPlainObject(parsed)) return null;
  const reserved = RESERVED_FRAGMENT_KEYS.find((key) => key in parsed);
  if (reserved !== undefined) {
    return `must not set "${reserved}" — a fragment is merged over the whole request, and that key names the pinned model, the conversation, the transport, the output cap or the tools.`;
  }
  const kwargs = parsed.chat_template_kwargs;
  const nested = isPlainObject(kwargs) ? TEMPLATE_RESERVED_KEYS.find((key) => key in kwargs) : undefined;
  return nested === undefined
    ? null
    : `must not set "chat_template_kwargs.${nested}" — the chat template reads it as the tools, which only the app sets.`;
}

/* A fragment must be a JSON object: the server 422s arrays and scalars
 * (they merge into nothing sensible). Returns the problem, null when valid. */
export function validateFragment(text: string): string | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch (cause) {
    return `Not valid JSON: ${cause instanceof Error ? cause.message : String(cause)}`;
  }
  return isPlainObject(parsed) ? null : 'Must be a JSON object, like {} or {"key": value}.';
}

/* Mirrors reasoning.LEVEL_ID_MAX_CHARS: a level id is persisted on every
 * message row and composer pref, so the server bounds it. */
export const LEVEL_ID_MAX = 64;

/* Mirrors reasoning.RESERVED_FRAGMENT_KEYS: a fragment is merged OVER the
 * outgoing request body, so these keys — the pinned model, the conversation,
 * the transport, the output cap the context-fit clamp computes and the tools
 * (the legacy function-calling pair too) — are a 422 server-side. Reported
 * inline here rather than as a form-level error. */
export const RESERVED_FRAGMENT_KEYS: readonly string[] = [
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
];

/* Mirrors reasoning.TOOL_KEYS, refused inside a fragment's
 * chat_template_kwargs as well: a template renders them as tool
 * definitions, even in a Simple chat. */
export const TEMPLATE_RESERVED_KEYS: readonly string[] = [
  "tools",
  "tool_choice",
  "parallel_tool_calls",
  "functions",
  "function_call",
];

/* Mirrors the server's struct rules (a 422 otherwise): the default is one
 * of the levels, every level has an object fragment carrying no reserved
 * key, a switch is exactly off/on, `none` is exactly one of on/off, a dial
 * has two or more levels, a level id is at most LEVEL_ID_MAX characters,
 * and level ids are distinct (a duplicate would name one fragment twice;
 * the server refuses it too). */
export function validateReasoning(form: ModelForm): FieldErrors<ModelForm> {
  const errors: FieldErrors<ModelForm> = {};
  const levels = parseLevels(form.reasoning_levels);
  if (levels.length === 0) {
    errors.reasoning_levels = "At least one level id is required.";
  } else if (new Set(levels).size !== levels.length) {
    errors.reasoning_levels = "Level ids must be distinct.";
  } else if (levels.some((level) => level.length > LEVEL_ID_MAX)) {
    errors.reasoning_levels = `Level ids must be at most ${LEVEL_ID_MAX} characters.`;
  } else {
    switch (form.reasoning_shape) {
      case "switch":
        if (levels.length !== 2 || levels[0] !== "off" || levels[1] !== "on") {
          errors.reasoning_levels = 'A switch has exactly the levels "off, on", in that order.';
        }
        break;
      case "none":
        if (levels.length !== 1 || (levels[0] !== "on" && levels[0] !== "off")) {
          errors.reasoning_levels =
            'A "none" shape has exactly one level, "on" (always on) or "off" (no reasoning).';
        }
        break;
      case "dial":
        if (levels.length < 2) {
          errors.reasoning_levels = "A dial needs at least two levels, e.g. low, medium, high.";
        }
        break;
    }
  }
  if (!levels.includes(form.reasoning_default)) {
    errors.reasoning_default = "The default must be one of the levels.";
  }
  const problems = levels.flatMap((level) => {
    const text = fragmentText(form, level);
    const problem = validateFragment(text) ?? reservedKeyProblem(text);
    return problem === null ? [] : [`Fragment for "${level}": ${problem}`];
  });
  if (problems.length > 0) errors.reasoning_fragments = problems.join(" ");
  return errors;
}

/* Digits only, > 0, within the safe range; null otherwise. */
/* The endpoint delete's confirm: in use, it says what is erased for good. */
export function endpointDeleteText(name: string, chats: number): string {
  if (chats === 0) return `Delete the endpoint "${name}" and its model settings?`;
  const used = chats === 1 ? "1 chat uses" : `${chats.toLocaleString("en-US")} chats use`;
  return (
    `${used} the endpoint "${name}". Removing it erases its address, key, and every model's ` +
    "settings and measurements. There is no undo. The chats stay readable and can continue on another model."
  );
}

/* The server's default_output_cap: a quarter of the window, 1,024–16,384,
 * then bounded to half the window. */
export function defaultOutputCap(context: number): number {
  const quarter = Math.max(1024, Math.min(16384, Math.floor(context / 4)));
  return Math.max(1, Math.min(Math.floor(context / 2), quarter));
}

export function outputCapHint(contextText: string): string {
  const context = parsePositiveInt(contextText);
  const figure = context === null ? "" : ` ${defaultOutputCap(context).toLocaleString("en-US")}`;
  return `Default:${figure} — a quarter of the window, 1,024–16,384; follows the context length.`;
}

export function parsePositiveInt(text: string): number | null {
  const trimmed = text.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const value = Number(trimmed);
  return value > 0 && Number.isSafeInteger(value) ? value : null;
}

/* Context length is the mandatory field (the server rejects a row without
 * one), so the form cannot save — and therefore cannot enable — without it. */
export function canEnable(form: ModelForm): boolean {
  return parsePositiveInt(form.context_length) !== null;
}

export function validateModelForm(form: ModelForm): FieldErrors<ModelForm> {
  const errors: FieldErrors<ModelForm> = {};
  if (!canEnable(form)) {
    errors.context_length =
      form.context_length.trim() === ""
        ? "Context length is required — a model cannot be saved or enabled without it."
        : "Must be a positive whole number of tokens.";
  }
  const context = parsePositiveInt(form.context_length);
  if (form.max_output_tokens.trim() !== "") {
    const cap = parsePositiveInt(form.max_output_tokens);
    if (cap === null) {
      errors.max_output_tokens = "Must be a positive whole number, or blank for the default.";
    } else if (context !== null && cap > Math.floor(context / 2)) {
      /* The server's rule too (422, M5.2): the cap is reserved out of the
       * window on every send, so more than half of it leaves too little. */
      errors.max_output_tokens = `Must be at most half the context length (${Math.floor(context / 2).toLocaleString()}) — the cap is reserved out of the context on every send.`;
    }
  }
  return { ...errors, ...validateReasoning(form) };
}

/* The form's struct, or null while it does not parse (the picker then
 * reads "Custom"; validateReasoning has the wording). */
export function formStruct(form: ModelForm): ReasoningStruct | null {
  if (hasErrors(validateReasoning(form))) return null;
  const levels = parseLevels(form.reasoning_levels);
  return {
    reasoning_shape: form.reasoning_shape,
    reasoning_levels: levels,
    reasoning_default: form.reasoning_default,
    reasoning_fragments: Object.fromEntries(
      levels.map((level) => [level, JSON.parse(fragmentText(form, level)) as ReasoningFragment]),
    ),
    resend_reasoning: form.resend_reasoning,
  };
}

function requireInt(text: string, field: string): number {
  const value = parsePositiveInt(text);
  if (value === null) throw new Error(`${field} is not a positive integer`);
  return value;
}

/* Wire body for PUT …/models/{model}. Call after validateModelForm came
 * back empty — an unparseable number or struct throws here rather than
 * being sent. The struct is sent explicitly (omitted, the server would
 * write *Always on*). Tool pictures are off whenever tools are; an
 * unmeasured picture cost is omitted, which keeps the row's. */
export function modelPayload(form: ModelForm): ModelSettingsInput {
  const displayName = form.display_name.trim();
  const struct = formStruct(form);
  if (struct === null) throw new Error("reasoning config is not valid");
  return {
    enabled: form.enabled,
    context_length: requireInt(form.context_length, "context_length"),
    vision: form.vision,
    tools: form.tools,
    tool_pictures: form.tools && form.tool_pictures,
    ...(form.picture_tokens === null ? {} : { picture_tokens: form.picture_tokens }),
    /* Blank: omitted, and the server fills its default. */
    ...(form.max_output_tokens.trim() === ""
      ? {}
      : { max_output_tokens: requireInt(form.max_output_tokens, "max_output_tokens") }),
    display_name: displayName === "" ? null : displayName,
    ...struct,
  };
}

/* ---- Configuration wizard -------------------------------------------------- */

/* The wire shapes are api.ts's WizardReport / WizardStep / WizardProposal:
 * one long POST that lands whole. The readers below take the per-step
 * `data` as unknown and show what they recognise — the keys are the
 * server's, and an unrecognised one still renders as a key: value line. */

/* The nine steps in run order; the running state lists them before any
 * status exists. */
export const WIZARD_STEP_IDS: readonly WizardStepId[] = [
  "reachability",
  "cap",
  "usage",
  "shape",
  "vision",
  "replay",
  "tools",
  "tool_pictures",
  "context_length",
];

const WIZARD_STEP_LABELS: Record<WizardStepId, string> = {
  reachability: "Reachability",
  cap: "Cap parameter",
  usage: "Streaming + usage",
  shape: "Reasoning shape",
  vision: "Vision",
  replay: "Replay prior reasoning",
  tools: "Tool calls",
  tool_pictures: "Tool pictures",
  context_length: "Context length",
};

/* A step id this client does not know (a later server adding one) shows as
 * itself rather than breaking the report. */
export function wizardStepLabel(id: string): string {
  return (WIZARD_STEP_LABELS as Record<string, string>)[id] ?? id;
}

/* What the click costs, stated before the run (metered endpoints exist). */
export function wizardConfirmText(model: string): string {
  return (
    `Run the configuration wizard on ${model}?\n\n` +
    "About 70 requests of up to 1,024 output tokens each (a cut answer is retried once at " +
    "twice that), up to 20 of them with page-sized pictures when the model has vision and " +
    "tools — 4–8 minutes on a slow local model, a little longer with the pictures, and real " +
    "token cost on a metered endpoint. Nothing is written until you accept the proposal and save."
  );
}

/* How often the page re-reads an in-flight run's progress. The POST answers
 * only when every step has run — minutes on a slow model — and the read is
 * in-memory server-side (no upstream call), so this trades a handful of
 * cheap reads for a step list that moves. */
export const WIZARD_POLL_MS = 2000;

/* One row of the running panel's step list: the steps the server reports as
 * FINISHED carry their status and detail, the first one it has not reported
 * is the one in flight, the rest are queued. The run always walks
 * WIZARD_STEP_IDS in order, so position is enough — no server-side "current
 * step" is needed, and an empty poll (the first one, or a run started in
 * another process) still shows step 1 as the one running. */
export interface RunningStep {
  id: WizardStepId;
  label: string;
  number: number;
  state: "done" | "running" | "queued";
  status: WizardStepStatus | null;
  detail: string;
}

export function runningSteps(progress: readonly WizardProgressStep[]): RunningStep[] {
  const done = new Map(progress.map((step) => [step.id, step]));
  let running = true; /* the first id with no report is the one in flight */
  return WIZARD_STEP_IDS.map((id, index) => {
    const finished = done.get(id);
    if (finished !== undefined) {
      return {
        id,
        label: wizardStepLabel(id),
        number: index + 1,
        state: "done" as const,
        status: finished.status,
        detail: finished.detail,
      };
    }
    const state = running ? ("running" as const) : ("queued" as const);
    running = false;
    return { id, label: wizardStepLabel(id), number: index + 1, state, status: null, detail: "" };
  });
}

export function wizardSummary(run: WizardReport): string {
  const failed = run.report.steps.filter((step) => step.status === "fail").length;
  const inconclusive = run.report.steps.filter((step) => step.status === "inconclusive").length;
  const parts: string[] = [];
  parts.push(failed === 0 ? "no failures" : `${failed} failed`);
  if (inconclusive > 0) parts.push(`${inconclusive} inconclusive`);
  parts.push(run.proposed === null ? "no proposal" : "proposal ready");
  return parts.join(" · ");
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return isPlainObject(value) ? value : null;
}

/* A report value as one display string; nested values fall back to JSON. */
export function cellText(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  return JSON.stringify(value);
}

export interface MatrixRow {
  form: string;
  cold: string;
  warm: string;
  outcome: string;
}

/* One sample of the matrix as one cell. The server reports a sample as
 * `{outcome, chars, finish_reason, detail, …}`: an accepted outcome shows
 * its reasoning length (marked when it hit the cap), anything else its
 * outcome and detail. A bare number or string shows as-is. */
export function sampleText(value: unknown): string {
  const record = asRecord(value);
  if (record === null || typeof record.outcome !== "string") return cellText(value);
  const outcome = record.outcome;
  if (typeof record.chars === "number") {
    if (outcome === "absent" || outcome === "present") return String(record.chars);
    if (outcome === "saturated") return `${record.chars} (saturated)`;
  }
  return typeof record.detail === "string" && record.detail !== ""
    ? `${outcome}: ${record.detail}`
    : outcome;
}

/* The shape step's per-form matrix, as wizard.py reports it under `matrix`:
 * form -> {fragment, cold, warm, outcome}. Absent or differently shaped =
 * null, and the step's other data still shows through stepExtras. */
export function stepMatrix(data: unknown): MatrixRow[] | null {
  const record = asRecord(data);
  if (record === null) return null;
  const matrix = asRecord(record.matrix);
  if (matrix === null) return null;
  const rows = Object.entries(matrix).flatMap(([form, cell]) => {
    const entry = asRecord(cell);
    if (entry === null) return [];
    return [
      {
        form,
        cold: sampleText(entry.cold),
        warm: sampleText(entry.warm),
        outcome: cellText(entry.outcome),
      },
    ];
  });
  return rows.length > 0 ? rows : null;
}

export interface SeriesRow {
  label: string;
  values: string[];
}

/* The replay step's two series — C (content-only history) and R (every trace
 * replayed) — per turn, in the shape wizard.py reports: `C`/`R` hold the WARM
 * runs (the ones the verdict is read from), `cold` and `saturated` hold the
 * matching per-turn lists. A turn whose sample hit the cap is marked, because
 * the verdict's ordering rules skip exactly those. */
export function stepSeries(data: unknown): SeriesRow[] | null {
  const record = asRecord(data);
  if (record === null) return null;
  const cold = asRecord(record.cold);
  const saturated = asRecord(record.saturated);
  const rows: SeriesRow[] = [];
  for (const key of ["C", "R"]) {
    const warm = record[key];
    const coldRun = cold?.[key];
    if (Array.isArray(warm)) {
      const flags = saturated?.[key];
      rows.push({
        /* Unlabelled when there is no cold run to tell it apart from. */
        label: Array.isArray(coldRun) ? `${key} warm` : key,
        values: warm.map((value, turn) =>
          Array.isArray(flags) && flags[turn] === true
            ? `${cellText(value)} (saturated)`
            : cellText(value),
        ),
      });
    }
    if (Array.isArray(coldRun)) {
      rows.push({ label: `${key} cold`, values: coldRun.map(cellText) });
    }
  }
  return rows.length > 0 ? rows : null;
}

const STRUCTURED_KEYS = new Set(["matrix", "C", "R"]);
/* The tools step's measured overhead is kept for the record, not shown;
 * whether usage arrived is worded by stepNote. */
const UNRENDERED_KEYS = new Set(["overhead", "usage_seen"]);
/* The picture step's cost is the proposal's and the detail's to say; its
 * picture size and rounds are the detail's. */
const PICTURE_KEYS = new Set(["cost", "size", "rounds", "usage_seen"]);

/* The matrix's first column: the shape step's rows are request forms, the
 * tools step's the levels it tried. */
export function matrixHeading(stepId: string): string {
  return stepId === "tools" ? "Level" : "Form";
}

/* The counted cost of one picture, in words. */
export function pictureCost(tokens: number | null | undefined): string {
  return typeof tokens === "number"
    ? `about ${tokens.toLocaleString()} tokens per picture`
    : "not measured, counted as 1,024 tokens per picture";
}

const ACCEPTED_OUTCOMES: ReadonlySet<unknown> = new Set(["absent", "present", "saturated"]);

/* Whether usage arrived on any request of the picture step that the engine
 * accepted: its `usage_seen` when it says, else read from the requests its
 * matrix reports (each level's control, and each trial's request and
 * retry). Null when no request was accepted — nothing to judge by. */
export function pictureUsageSeen(data: unknown): boolean | null {
  const record = asRecord(data);
  if (record === null) return null;
  if (typeof record.usage_seen === "boolean") return record.usage_seen;
  const matrix = asRecord(record.matrix);
  if (matrix === null) return null;
  const samples: unknown[] = [];
  for (const cell of Object.values(matrix)) {
    const entry = asRecord(cell);
    if (entry === null) continue;
    samples.push(entry.control);
    for (const trial of Array.isArray(entry.trials) ? entry.trials : []) {
      samples.push(asRecord(trial)?.request, asRecord(trial)?.retry);
    }
  }
  const accepted = samples.map(asRecord).filter((sample) => sample !== null && ACCEPTED_OUTCOMES.has(sample.outcome));
  if (accepted.length === 0) return null;
  return accepted.some((sample) => sample !== null && sample.usage !== null && sample.usage !== undefined);
}

/* A caveat a step's data carries; the server's detail leaves it out. */
export function stepNote(data: unknown, stepId = ""): string | null {
  if (stepId === "tool_pictures") {
    return pictureUsageSeen(data) === false
      ? "What a picture costs can't be measured on this endpoint (no usage)."
      : null;
  }
  return asRecord(data)?.usage_seen === false
    ? "Truncation can't be detected on this endpoint (no usage)."
    : null;
}

export interface PictureRow {
  level: string;
  seen: string;
  outcome: string;
}

/* The picture step's levels, as wizard.py reports them under `matrix`:
 * level -> {control, trials, seen, outcome}, the trials stopping at the
 * first picture not seen. "Seen" is the trials seen of those run. */
export function pictureRows(data: unknown): PictureRow[] | null {
  const matrix = asRecord(asRecord(data)?.matrix);
  if (matrix === null) return null;
  const rows = Object.entries(matrix).flatMap(([level, cell]) => {
    const entry = asRecord(cell);
    if (entry === null) return [];
    const run = Array.isArray(entry.trials) ? entry.trials.length : null;
    const seen =
      typeof entry.seen !== "number" ? "—" : run === null ? String(entry.seen) : `${entry.seen} of ${run}`;
    return [{ level, seen, outcome: cellText(entry.outcome) }];
  });
  return rows.length > 0 ? rows : null;
}

/* `cold` and `saturated` are the replay step's per-series lists, which
 * stepSeries has already rendered — but the usage step uses `cold` for a
 * single SAMPLE, which must still show. Tell them apart by shape. */
function isSeriesMap(value: unknown): boolean {
  const record = asRecord(value);
  return record !== null && ["C", "R"].some((key) => Array.isArray(record[key]));
}

/* Everything else in a step's data, as key: value lines. A sample object
 * (the usage step carries its cold/warm samples here) reads as its one cell
 * rather than as raw JSON. */
export function stepExtras(data: unknown, stepId = ""): Array<[string, string]> {
  const record = asRecord(data);
  if (record === null) return [];
  return Object.entries(record)
    .filter(
      ([key, value]) =>
        !STRUCTURED_KEYS.has(key) &&
        !UNRENDERED_KEYS.has(key) &&
        !(stepId === "tool_pictures" && PICTURE_KEYS.has(key)) &&
        !((key === "cold" || key === "saturated") && isSeriesMap(value)),
    )
    .map(([key, value]) => [key, isSample(value) ? sampleText(value) : cellText(value)]);
}

function isSample(value: unknown): boolean {
  const record = asRecord(value);
  return record !== null && typeof record.outcome === "string" && typeof record.chars === "number";
}

/* The last check found the model doesn't handle tool calls: the run
 * proposed `tools: false` and measured it (a refusal after an accepted
 * control, or a reply that never honoured the tool). A run that could not
 * measure it, or one older than the tools step, says nothing. */
export function toolsRefused(run: WizardReport | null | undefined): boolean {
  if (run === null || run === undefined || run.proposed === null) return false;
  return run.proposed.tools === false && !run.unmeasured.includes("tools");
}

/* The last picture check ran and found the model doesn't see pictures in
 * tool results: its step failed (or was accepted but not honoured) and the
 * run proposed `tool_pictures: false` as measured. A step skipped (no
 * vision or no tools), unmeasured, or missing from an older run says
 * nothing. */
export function picturesRefused(run: WizardReport | null | undefined): boolean {
  if (run === null || run === undefined || run.proposed === null) return false;
  const step = run.report.steps.find((item) => item.id === "tool_pictures");
  if (step === undefined || (step.status !== "fail" && step.status !== "info")) return false;
  return run.proposed.tool_pictures === false && !run.unmeasured.includes("tool_pictures");
}

/* An endpoint flag as one line: a string as-is; an object by its `detail`,
 * else its fields. */
export function flagText(flag: unknown): string {
  if (typeof flag === "string") return flag;
  const record = asRecord(flag);
  if (record === null) return cellText(flag);
  if (typeof record.detail === "string") return record.detail;
  return Object.entries(record)
    .map(([key, value]) => `${key}: ${cellText(value)}`)
    .join(" · ");
}

/* ---- Context-length probe --------------------------------------------- */

/* The wire shape is api.ts's ContextProbeResult, read from GET
 * …/measure-context once the run the POST started has landed; nothing
 * writes the row. The helpers below word it for the model form; the number
 * offered to fill context_length is the engine's own usage count of the
 * largest accepted probe ("usage"), else its nominal size when usage never
 * arrived ("estimate") — from any run that accepted a size, a stopped one
 * included. */

/* Stated before the run: rejections cost nothing (the engine refuses before
 * any GPU work) but an accepted probe is a full prefill, and a run has at
 * most two. */
export const PROBE_COST_NOTE =
  "Sends prompts up to 1M tokens — rejections are free; every prompt the engine processes " +
  "is a full prefill, normally two per run (more when the model answers without the secret " +
  "word at large sizes); on a metered endpoint that costs money.";

/* No time bound of the run's own: a full-window prefill on a slow model is
 * minutes, and Cancel keeps whatever was accepted so far. */
export const PROBE_RUNNING_NOTE =
  "Measuring — a full-window prefill can take many minutes on a slow model. " +
  "Stop measuring keeps the sizes accepted so far.";

/* The caveat under a proposal from a run that did not search to its end. */
export const PROBE_STOPPED_EARLY_NOTE = "Stopped early — the window may be larger than this.";

/* The 409 both long actions answer with: they share one in-flight registry
 * per (endpoint, model), so whichever is asked for second — a probe while a
 * wizard runs, a wizard from a second tab while a probe prefills — is
 * refused rather than doubling the load on one engine. */
export const PROBE_ALREADY_RUNNING =
  "Refused — a wizard run or measurement is already in progress for this model.";

/* What a page that came back to a run says when the run ended
 * without storing a result — cancelled, or the endpoint deleted under it.
 * The page that started it hears the real error from its own POST. */
export const RUN_ENDED_WITHOUT_RESULT =
  "The run ended without a result. Run it again to measure this model.";

/* "m:ss" for the running states' elapsed clocks. */
export function elapsedLabel(seconds: number): string {
  const whole = Math.max(0, Math.floor(seconds));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

/* One step as a line. The size sent is an ESTIMATE (the prompt is built at
 * four characters per token, and a tokenizer counts differently — on one
 * model about three quarters of it), so it is labelled as one; the engine's
 * own count, when it arrived, is the number that matters and replaces the
 * server's "accepted; …" detail, which would repeat it. */
export function probeStepText(step: ContextProbeStep): string {
  let line = `Sent an estimated ${step.tokens.toLocaleString()} tokens → ${step.outcome}`;
  if (step.prompt_tokens !== null && step.outcome === "accepted") {
    return `${line} — the engine counted ${step.prompt_tokens.toLocaleString()}`;
  }
  if (step.detail !== "") line += ` — ${step.detail}`;
  return line;
}

/* CSS-safe class for an outcome ("timed out" → "timed-out"). */
export function probeOutcomeClass(outcome: ContextProbeStep["outcome"]): string {
  return outcome.replace(/\s+/g, "-");
}

export interface ProbeVerdict {
  /* The number offered to fill context_length; null when nothing can be. */
  proposed: number | null;
  /* One sentence: what was found, or why nothing was. */
  text: string;
  /* PROBE_STOPPED_EARLY_NOTE beside a proposal from a run that was
   * cancelled, timed out or failed before its search ended; null otherwise. */
  stoppedEarly: string | null;
  /* The server's caveat about the run — a recall that ended before the
   * engine's window, or a stop it recorded; null when none. */
  note: string | null;
}

/* Why an inconclusive run found nothing, from its steps. A cancel before
 * any acceptance; a timeout says nothing about the size (the run stops
 * there); a needle-less 200 means the engine truncates the prompt's head
 * or the model recalls nothing at that size; an error stops the run; and
 * every size down to the floor rejected leaves nothing to climb from. */
function inconclusiveText(result: ContextProbeResult): string {
  const steps = result.steps;
  if (steps.some((step) => step.outcome === "cancelled")) {
    return "Stopped before any size was accepted — nothing to propose.";
  }
  const timedOut = steps.find((step) => step.outcome === "timed out");
  if (timedOut !== undefined) {
    return (
      `Inconclusive — the ${timedOut.tokens.toLocaleString()}-token probe timed out. ` +
      "A timeout says nothing about the window size; try again when the model is idle."
    );
  }
  const failed = steps.find((step) => step.outcome === "error");
  if (failed !== undefined) {
    return `Inconclusive — the ${failed.tokens.toLocaleString()}-token probe failed${
      failed.detail === "" ? "" : `: ${failed.detail}`
    }.`;
  }
  if (steps.some((step) => step.outcome === "truncated")) {
    return (
      "Inconclusive — the engine answered without the secret word at every size: it drops " +
      "the prompt's head, or the model recalls nothing even at the smallest size."
    );
  }
  if (steps.length > 0 && steps.every((step) => step.outcome === "rejected")) {
    const smallest = Math.min(...steps.map((step) => step.tokens));
    return `Inconclusive — even the smallest probe (${smallest.toLocaleString()} tokens) was rejected.`;
  }
  return "Inconclusive — no size could be confirmed.";
}

export function probeVerdict(result: ContextProbeResult): ProbeVerdict {
  const proposed = result.proposed_context_length;
  /* A number is offered whenever a size was accepted — the server proposes
   * the largest one even from a run that stopped early, and says so; the
   * `inconclusive` flag is read here too so a mixed shape from an older or
   * misbehaving server falls through to "why nothing was found". */
  const note = result.note ?? null;
  if (proposed !== null && !result.inconclusive) {
    const estimated =
      result.source === "estimate" ? " (estimated — the engine reported no usage)" : "";
    return {
      proposed,
      text: `Engine accepted ${proposed.toLocaleString()} tokens${estimated}`,
      stoppedEarly: result.stopped_early ? PROBE_STOPPED_EARLY_NOTE : null,
      note,
    };
  }
  return { proposed: null, text: inconclusiveText(result), stoppedEarly: null, note };
}

/* The in-flight row of the live step list: what is being sent now. */
export function probeInFlightText(tokens: number): string {
  return `Sending an estimated ${tokens.toLocaleString()} tokens…`;
}

/* ---- Model rows ------------------------------------------------------------- */

/* The DOM id of a model's table row, so "Use proposal" + save can scroll
 * back to it: a readable slug of the model id (characters outside
 * [A-Za-z0-9_-] collapse to one hyphen). Two ids that differ by such
 * characters alone would share a slug and the first row would win. */
export function modelRowId(model: string): string {
  return `model-row-${model.replace(/[^A-Za-z0-9_-]+/g, "-")}`;
}

/* The error wording (describeApiError), the prompt-list order and excerpt
 * live in format.ts — the user pages share them. */
