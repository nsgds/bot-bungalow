/* Typed client for the API. Shapes mirror the route docstrings in
 * bungalow/routes/ — change either side only together. */

import { parseSSE } from "./sse";
import { noteServerDate } from "./time";

export interface Me {
  uid: string;
  username: string;
  is_admin: boolean;
}

/* The per-model reasoning config as the user-facing routes expose it
 * (the admin struct minus the fragments). `switch` = two levels, off/on, a
 * "Reasoning" checkbox; `dial` = an ordered list of effort levels and no
 * off, a select; `none` = exactly one level and NO composer control. */
export type ReasoningShape = "switch" | "dial" | "none";

export interface ReasoningConfig {
  shape: ReasoningShape;
  /* Level ids in order; a `switch` is exactly ["off", "on"]. */
  levels: string[];
  /* The level a new conversation starts at — always one of `levels`. */
  default: string;
}

export interface ModelOption {
  endpoint_id: string;
  endpoint_name: string;
  model: string;
  display_name: string;
  vision: boolean;
  /* Observed on this request from the endpoint's /v1/models. Tri-state —
   * true/false are definitive (listed, or not listed / endpoint unreachable;
   * disabled rows are absent from this list entirely);
   * null means the listing was inconclusive (the probe timed out, or the
   * router answered 504/502), and the picker keeps that model's LAST shown
   * or hidden state rather than making a healthy model vanish. */
  live: boolean | null;
  /* The new-chat composer renders its reasoning control from the
   * picked option and re-seeds the level from `default` on every change. */
  reasoning: ReasoningConfig;
}

export interface Conversation {
  id: string;
  endpoint_id: string;
  model: string;
  title: string;
  /* The pinned system prompt's name (null = none). The text itself is
   * on the detail only; both are a snapshot taken at creation — editing or
   * deleting the library entry later changes nothing here. */
  system_prompt_name: string | null;
  created_at: string; // UTC ISO-8601; rendered in the viewer's local timezone
  updated_at: string;
}

/* What POST /api/conversations pins as the system prompt — resolved by
 * the client (a preset, an own custom, or a one-off) and stored as text.
 * "Save to my prompts" is a separate api.prompts.create. Same limits as a
 * prompt row (name 1–80 chars after strip, body 1–32000) → 422 otherwise. */
export interface SystemPromptSnapshot {
  name: string;
  body: string;
}

/* M2. What every message object carries per attachment (list, detail,
 * SendResult, local echoes): display metadata only — bytes come from
 * attachmentUrl(id), owner-gated server-side. `filename` is the client's
 * original name (sanitized of control chars server-side), display only; the
 * stored file is named by the server id. */
export interface Attachment {
  id: string;
  kind: "image" | "text" | "document";
  filename: string;
  mime: string;
  size: number;
  /* M8.6: a PDF's page is an image row pointing at its document row
   * (`source_id`) with its 1-based `page`; both null otherwise. */
  source_id: string | null;
  page: number | null;
}

/* A page's id and number as the document's upload shape lists them. */
export interface PageRef {
  id: string;
  page: number;
}

/* POST /api/attachments 201 body. `token_estimate` is a ROUGH ceil(chars/4)
 * for text files and the fixed per-image charge for images;
 * `context_length` is the model row's, so
 * the composer can warn when one file eats half the window. */
export interface UploadResult extends Attachment {
  token_estimate: number | null;
  context_length: number;
  /* A document's pages (M8.6); absent for an image or text upload. A send
   * names the document id alone — the server links the pages with it. */
  pages?: PageRef[];
}

export interface Message {
  id: string;
  role: "user" | "assistant";
  content: string;
  /* Empty array when none (never absent). */
  attachments: Attachment[];
  /* Reasoning lives in its own column, never concatenated into content;
   * null when none. Collapsed-by-default block in the UI. */
  reasoning: string | null;
  /* The RESOLVED level id this message was sent at — for every shape,
   * so a `none` row's messages carry "on"/"off" too. Null means exactly a
   * pre-M3.5 row; the meta line then falls back to `reasoning_enabled`. */
  reasoning_level: string | null;
  /* M1 column, written since M3.5 as "a trace was received" (a non-empty
   * `reasoning`) — not derived from the level, which would read false
   * beside a stored trace on every Always-on message. */
  reasoning_enabled: boolean;
  /* Composer-toggle snapshots: what produced THIS message (display state,
   * not defaults). `long_response` is history since M5.2 — the "Longer
   * responses" toggle is gone with the second cap — still rendered on the
   * messages that carried it, false on every newer one. */
  streamed: boolean;
  long_response: boolean;
  /* On an assistant message, the engine's own `usage.prompt_tokens` for
   * the request that produced it — the ground truth the context meter
   * builds on. Null on user messages, on rows older than migration 007 and
   * whenever usage never arrived (an endpoint with send_include_usage off,
   * or a shim that omits the trailing usage frame). */
  prompt_tokens: number | null;
  created_at: string;
}

/* The per-conversation composer memory, stored as
 * conversations.composer_prefs and riding the draft PUT. Strict: `streaming`
 * is required, `reasoning_level` is optional AND nullable (absent
 * or null = "use the row's default"), unknown keys are refused (422). Note
 * the wire name is `streaming`; the client-internal Toggles keeps `stream`. */
export interface ComposerPrefs {
  reasoning_level?: string | null;
  streaming: boolean;
}

/* What the detail carries for the context meter — the pinned row's
 * window and caps plus a split count. `measured` is the LATEST assistant
 * message's prompt_tokens (the engine's count of that request's prompt); it
 * is null when that message has none, or when a compaction happened after
 * it (the payload shrank, so the count is stale). `added_estimate` is the
 * chars/4-style estimate of what the NEXT payload holds that `measured`
 * does not cover: with a measurement, the latest reply's own content (and
 * its trace when the row replays); without one, the whole would-be payload
 * (system message incl. the summary block, kept turns). `source` says which
 * case applies. The client adds its draft on top. M5.2: ONE cap, and
 * `reserved` is what every gate holds back — the cap plus the server's
 * clamp margin — so room = context_length − reserved is the gate's own
 * number, not a client re-derivation. */
export interface ContextInfo {
  context_length: number;
  max_output_tokens: number;
  reserved: number;
  measured: number | null;
  added_estimate: number;
  source: "usage" | "estimate";
  /* M8.10: the stored bytes of the images a send would carry (0 without
   * vision) and the most the server admits into one send; past it the
   * send is refused (`images_over_budget`) and Compact is the way out. */
  image_bytes: number;
  max_image_bytes: number;
}

/* The stored compaction summary. `upto_message_id` is the cutoff — the
 * last message the summary covers; the transcript draws its seam right after
 * it, and the upstream payload omits everything up to and including it. */
export interface ConversationSummary {
  text: string;
  upto_message_id: string;
  created_at: string;
}

export interface ConversationDetail extends Conversation {
  messages: Message[];
  /* Server-synced composer draft (null = none). The new-chat composer has no
   * conversation row and keeps its draft in localStorage instead. */
  draft: string | null;
  /* Saved composer toggle state for THIS conversation; null = never saved
   * (the client then seeds from its localStorage defaults). */
  composer_prefs: ComposerPrefs | null;
  /* Server-side in-flight state: true while a generation runs for this
   * conversation — drives the generating indicator on open and the
   * cross-device reattach (reattachStream below). */
  generating: boolean;
  /* Present only while generating: the generation's start as ISO-8601 UTC —
   * the server anchor for the elapsed timer, so a reattaching device shows
   * true elapsed time. */
  generating_since?: string;
  /* What the in-flight generation IS — a send, or a compaction (which
   * takes the same slot: sends 409 while it runs, the same cancel route
   * aborts it). Meaningful only while `generating`; absent or null otherwise.
   * The indicator reads "Compacting…" for a compaction. */
  generating_kind?: "send" | "compaction" | null;
  /* The pinned model row's vision flag — gates image attachments in the
   * composer. False when the row is gone. */
  vision: boolean;
  /* The system prompt text snapshotted at creation (null = none) —
   * exactly what is prepended upstream as the system message. */
  system_prompt: string | null;
  /* The pinned model row's reasoning config; null once the row is
   * gone (the composer then shows no control). */
  reasoning: ReasoningConfig | null;
  /* The EFFECTIVE level: the stored composer_prefs level when it is one of
   * the row's current levels, else the row's default — the composer seeds
   * from this, never from composer_prefs directly. Null with a gone row. */
  reasoning_level: string | null;
  /* True when the stored level was not one of the row's levels (a pre-M3.5
   * row, or one the wizard reclassified) and the default stood in for it —
   * the composer shows a one-time notice. */
  reasoning_level_stale: boolean;
  /* The context meter's inputs; null once the model row is gone (no
   * window to measure against). */
  context: ContextInfo | null;
  /* The compaction summary; null until the conversation was compacted. */
  summary: ConversationSummary | null;
  /* What Compact would do now — the server's plan (the cutoff ladder:
   * 2 exchanges kept normally; 1 or 0 only when the rung above would leave a
   * result that does not fit), or why it is blocked. Null without a model
   * row. The menu's state and the confirmation's wording come from here;
   * the client no longer mirrors the cutoff rule. */
  compact: CompactPlan | null;
}

export interface CompactPlan {
  kept_exchanges: number | null;
  cutoff_id: string | null;
  blocked: "too_short" | "unchanged" | "no_room" | null;
}

/* ---- M3: prompt library, user settings, admin ---------------------------- */

/* One prompts row. `shared` = a preset (owner_uid NULL, admin-managed);
 * otherwise it is the requester's own custom. */
export interface Prompt {
  id: string;
  name: string;
  body: string;
  shared: boolean;
  updated_at: string;
}

export interface PromptList {
  presets: Prompt[];
  mine: Prompt[];
}

/* GET/PUT /api/settings. PUT takes the FULL shape (strict bools; each id
 * must match ^[a-z][a-z0-9-]{0,31}$ → 422). Whether a scheme, font or size
 * id is one the client ships is the client's business: an unknown id falls
 * back to the default client-side. GET returns defaults when no row
 * exists and does not create one. Since M3.5 there is no reasoning default
 * here (a default cannot mean the same thing across shapes): the PUT body
 * is exactly these four keys (M5.2 retired default_long_response), and one
 * more is a 422 like any unknown key. */
export interface UserSettings {
  color_scheme: string;
  font: string;
  text_size: string;
  default_streaming: boolean;
}

/* GET/PUT /api/admin/settings (M8.7, M8.8). `value` is what applies: the
 * saved override or the env default, clamped to `ceiling` — what the
 * container's memory allows (`clamped` says when). `memory` is that limit. */
export type LimitKey = "max_upload_mb" | "pdf_max_pages";

export interface AdminLimit {
  value: number;
  saved: number | null;
  default: number;
  floor: number;
  ceiling: number;
  source: "env" | "admin";
  clamped: boolean;
}

export interface AdminLimits {
  limits: Record<LimitKey, AdminLimit>;
  memory: {
    limit_bytes: number;
    source: "cgroup" | "host" | "unknown";
    /* M8.10: what sends may hold at once after the fixed envelope at the
     * upload cap in force, and the most image bytes one send may carry. */
    send_budget_bytes: number;
    max_image_bytes: number;
  };
}

/* Endpoint row as the admin API returns it: api_key is MASKED (last four
 * chars, or null when none). Since M3.5 the endpoint carries no reasoning
 * fragments — the reasoning config is per model (ModelSettings), with no
 * endpoint default and no inheritance. */
export interface AdminEndpoint {
  id: string;
  name: string;
  base_url: string;
  api_key: string | null;
  output_cap_param: string;
  send_include_usage: boolean;
  created_at: string;
}

/* POST/PUT body. On PUT, api_key null keeps the stored key, "" clears it
 * (the server's semantics; the masked value must not be echoed back). */
export interface AdminEndpointInput {
  name: string;
  base_url: string;
  api_key?: string | null;
  output_cap_param?: string;
  send_include_usage?: boolean;
}

/* One request-body fragment: merged into the outgoing chat request as-is
 * (fragment keys win). `{}` sends nothing extra. */
export type ReasoningFragment = Record<string, unknown>;

/* The per-model reasoning config — the five columns a preset fills
 * and the admin struct editor edits ("Custom" is this same struct with
 * hand-edited values, not a storage type). Server validation, mirrored
 * client-side (422 otherwise): `reasoning_default` is one of
 * `reasoning_levels`; every level has an object fragment; a `switch`'s
 * levels are exactly ["off", "on"]; `none` has exactly one level, "on" or
 * "off"; a `dial` has two or more. `resend_reasoning` replays every stored
 * trace as `reasoning_content` in the resent history (measured per model:
 * required on some templates, harmful on others). */
export interface ReasoningStruct {
  reasoning_shape: ReasoningShape;
  reasoning_levels: string[];
  reasoning_default: string;
  reasoning_fragments: Record<string, ReasoningFragment>;
  resend_reasoning: boolean;
}

/* The derived (never stored) verification badge on a model row: "verified"
 * when the last wizard run's proposal equals the row's measured fields —
 * the reasoning shape, levels and fragments, `resend_reasoning` and
 * `vision` — and it measured everything; "partial" when they equal but
 * `unmeasured` names fields the run could not measure (the badge reads
 * "verified except: …"); "unverified" otherwise (no run, no proposal yet,
 * or a mismatch — an edit to a measured field, a preset filled in and
 * saved, migration 006, or a re-run that disagrees). `ran_at` is the last
 * completed run's time, null when none. M4: `reasoning_default` is NOT in
 * the comparison — the default is a preference the admin is invited to
 * override, not a capability the wizard discovered. (M4 also sent a
 * `default_differs` side note; M5.1 dropped it, and a client tolerates the
 * field either way.) */
export type VerifiedStatus = "verified" | "partial" | "unverified";

export interface VerifiedBadge {
  status: VerifiedStatus;
  unmeasured: string[];
  ran_at: string | null;
}

/* A model_settings row, the M3.5 struct fields decoded (arrays/objects,
 * not JSON strings) plus the derived badge. */
export interface ModelSettings extends ReasoningStruct {
  id: string;
  endpoint_id: string;
  model: string;
  enabled: boolean;
  context_length: number;
  vision: boolean;
  max_output_tokens: number;
  display_name: string | null;
  verified: VerifiedBadge;
}

/* PUT …/models/{model} body: context_length is mandatory (the /v1/models
 * schema carries none — it is the admin's assertion); the rest default
 * server-side (enabled false, vision false, the one cap a quarter of the
 * window at most 16384 and at least 1024, bounded to half the window —
 * M5.2). The five
 * struct fields default to the Always-on preset when omitted (level "on",
 * fragment {} — a plain request, no control) and are validated as a whole
 * (see ReasoningStruct) → 422. */
export interface ModelSettingsInput extends Partial<ReasoningStruct> {
  enabled?: boolean;
  context_length: number;
  vision?: boolean;
  max_output_tokens?: number;
  display_name?: string | null;
}

/* The discovery merge: `new` = listed live, no settings row (disabled until
 * configured); `ok` = listed with a row; `not_listed` = row whose model the
 * endpoint no longer lists (rows are not auto-deleted — disappearance is
 * often temporary). */
export type ModelStatus = "new" | "ok" | "not_listed";

/* What is in flight or stored for a row's two long runs, so a page
 * that comes back restores its rows from the detail it already fetches.
 * `started_at` is set while running (the elapsed clock); `ran_at` is the
 * STORED result's timestamp (the wizard's counts only a real run, never the
 * M3.5 placeholder row) - the page keys seen/unseen on it. */
export interface RunState {
  running: boolean;
  started_at: string | null;
  ran_at: string | null;
}

export interface AdminModelEntry {
  model: string;
  status: ModelStatus;
  enabled: boolean;
  settings: ModelSettings | null;
  runs: { wizard: RunState; probe: RunState };
}

/* GET /api/admin/endpoints/{id}: the row plus the merge. `reachable` false
 * means the live listing failed and was treated as empty (still 200). */
export interface AdminEndpointDetail extends AdminEndpoint {
  reachable: boolean;
  models: AdminModelEntry[];
}

/* GET /api/admin/reasoning-presets — the shipped catalogue, server-side so
 * the client's per-row fill and the server's validation share one struct.
 * `values` is copied into the form (editable afterwards = Custom). Ids as
 * shipped:
 * switch_enable_thinking, dial_reasoning_effort,
 * dial_reasoning_effort_replay, always_on, no_reasoning. */
export interface ReasoningPreset {
  id: string;
  label: string;
  description: string;
  values: ReasoningStruct;
}

/* POST …/models/{model}/wizard — the configuration wizard (M3.5, replacing
 * the M3 probe). Seven steps in this order; `skipped` follows a failed
 * reachability (steps 2–7) or a rejected cap pair (3–7), `inconclusive` is
 * an ordering the retry could not settle (saturation) or a plain request
 * that was itself refused, `info` an observation with no pass/fail
 * (context_length is always "asserted, not tested"). Every request is
 * bounded server-side, so a hung upstream is an outcome, never a 500;
 * details describe outcomes and never quote model output. */
export type WizardStepId =
  | "reachability"
  | "cap"
  | "usage"
  | "shape"
  | "vision"
  | "replay"
  | "context_length";

export type WizardStepStatus = "pass" | "fail" | "info" | "skipped" | "inconclusive";

/* A measured form's warm result (each condition runs twice; judgements use
 * the warm value). `rejected` is an error status, `timed out` the per-request
 * bound, `error` a transport failure or an unexpected exception (kept apart
 * from `rejected` so a dead engine is not read as a strict one); those
 * three satisfy no predicate and are never proposed as fragments. */
export type WizardOutcome =
  | "absent"
  | "present"
  | "saturated"
  | "rejected"
  | "timed out"
  | "error";

/* One endpoint-level mismatch: `field` names the endpoint column
 * (`output_cap_param` or `send_include_usage`), `configured` and `measured`
 * its stored and observed values, `detail` the one-line explanation the
 * report shows. */
export interface EndpointFlag {
  field: string;
  configured: string | boolean;
  measured: string | boolean;
  detail: string;
}

export interface WizardStep {
  id: WizardStepId;
  status: WizardStepStatus;
  detail: string;
  /* The evidence, per step: `shape` carries the per-form matrix (form →
   * {cold, warm, outcome}), `replay` the two per-turn series (C content-only,
   * R replayed), `cap` the honoured cap name. Keys are the server's; the
   * report component renders what it knows and ignores the rest. */
  data: Record<string, unknown> | null;
}

/* What the wizard PROPOSES for the row: the measured fields only. The
 * context length and the output cap stay admin assertions and are carried
 * over from the existing row (or left at the defaults) by the form. */
export interface WizardProposal extends ReasoningStruct {
  vision: boolean;
}

export interface WizardReport {
  ran_at: string;
  report: {
    steps: WizardStep[];
    /* Endpoint-level mismatches (configured `output_cap_param` /
     * `send_include_usage` vs measured): red flags pointing at the endpoint
     * form — the wizard never writes the endpoint row. */
    endpoint_flags: EndpointFlag[];
  };
  /* Null when the run ended without a proposal (step 1 failed, or both cap
   * names were rejected); the server then keeps the previous proposal. */
  proposed: WizardProposal | null;
  /* Fields the run could not measure (e.g. "resend_reasoning" when turn 1
   * of the replay series was 0) — the badge reads "verified except: …". */
  unmeasured: string[];
}

/* GET …/models/{model}/wizard — the progress of a run IN FLIGHT, for the
 * page that started it: the steps that have FINISHED, in run order, without
 * their evidence (the POST's response carries that). `running` false with an
 * empty list means no run is in flight in this process; the `steps` list is
 * best-effort progress without evidence, and once nothing is in flight `run`
 * carries the stored report. */
export interface WizardProgressStep {
  id: WizardStepId;
  status: WizardStepStatus;
  detail: string;
}

export interface WizardProgress {
  running: boolean;
  started_at: string | null;
  steps: WizardProgressStep[];
  /* The STORED report once nothing is in flight (the POST's shape),
   * null while running or when the model was never run. */
  run: WizardReport | null;
}

/* POST …/models/{model}/measure-context — the opt-in context-length
 * probe, its own action and never part of a wizard run. One probe per
 * step: `rejected` is an HTTP 4xx (the engine counted and refused before
 * any GPU work — nearly free), `accepted` a reply echoing the prompt's
 * needle, `truncated` a 200 WITHOUT it (an engine silently dropping the
 * prompt's head: too large for the search, and flagged), `timed out` the
 * router's 504, `error` a transport failure, `cancelled` the admin's stop
 * — the last three end the run with whatever was accepted so far (a
 * timeout says nothing about size). `prompt_tokens` is the engine's usage
 * count when it arrived. */
export type ContextProbeOutcome =
  | "accepted"
  | "rejected"
  | "truncated"
  | "timed out"
  | "error"
  | "cancelled";

export interface ContextProbeStep {
  tokens: number;
  outcome: ContextProbeOutcome;
  detail: string;
  seconds: number;
  prompt_tokens: number | null;
}

/* `proposed_context_length` is the usage count of the LARGEST accepted
 * probe (source "usage"), or its nominal size when usage never arrived
 * (source "estimate") — from any run that accepted a size, including one
 * that was cancelled, timed out or failed before its search ended
 * (`stopped_early`, with `note` saying so); null with `inconclusive` when
 * nothing was accepted. Nothing is read from an engine's error wording.
 * The server writes none of it to the row — the admin fills the field. */
export interface ContextProbeResult {
  /* When the probe ran (server time, ISO Z) - the result persists and
   * this is what the page keys seen/unseen on. */
  ran_at: string;
  proposed_context_length: number | null;
  source: "usage" | "estimate" | null;
  inconclusive: boolean;
  stopped_early: boolean;
  largest_accepted: number | null;
  note?: string | null;
  steps: ContextProbeStep[];
}

/* The live view of a run: the steps landed so far and what is being sent
 * now (`since` is the server's clock, like `started_at`). */
export interface ProbeProgress {
  steps: ContextProbeStep[];
  current: { tokens: number; since: string } | null;
}

export interface ProbeState {
  running: boolean;
  started_at: string | null;
  /* While running, the live view; null otherwise. */
  progress: ProbeProgress | null;
  result: ContextProbeResult | null;
}

/* What the POST answers: the run is the server's from here on. */
export interface ProbeStarted {
  running: true;
  started_at: string;
}

/* The DEFINITIVE reasons a pinned model is unavailable (available: false):
 * a listing without the model, a connect failure / refusal / 4xx / 503 from
 * its endpoint, or an admin's disable (the one a re-probe cannot help). */
export type AvailabilityReason =
  | "endpoint_unreachable"
  | "model_not_listed"
  | "model_disabled";

/* Why a probe was INCONCLUSIVE (available: null): Bungalow's own 5 s
 * /v1/models probe timed out, or the router answered 504 (connected, no
 * response in time) or 502 (an error after connecting). An established
 * connection is proof the model is running, so none of these says "down" —
 * the client keeps its last known state and the next tick retries. */
export type InconclusiveReason = "probe_timeout" | "upstream_timeout" | "upstream_error";

/* GET /api/conversations/{id}/availability. `available` is tri-state since
 * True/false are observed facts (the banner follows them), null changes
 * nothing on screen — the banner and composer keep their current state. */
export interface Availability {
  available: boolean | null;
  reason: AvailabilityReason | InconclusiveReason | null;
}

/* The send route's fit-check 422 detail — the next payload does not fit
 * the pinned model's window. `estimate` is the would-be prompt in tokens
 * (chars/4 rule, images and replayed traces included), `room` what is left
 * of `context_length` after `reserved` (the active output cap plus the clamp
 * margin). Rendered as a notice with a Compact action, never as a raw
 * error. Identified with isContextOverflow below. */
export interface ContextOverflowDetail {
  error: "context_overflow";
  estimate: number;
  room: number;
  context_length: number;
  reserved: number;
}

/* The 422 body when a conversation's images exceed what one send may
 * carry (M8.10): refused before anything is written, like the overflow. */
export interface ImagesOverBudgetDetail {
  error: "images_over_budget";
  image_bytes: number;
  max_image_bytes: number;
}

export function isImagesOverBudget(
  cause: unknown,
): cause is ApiError & { detail: ImagesOverBudgetDetail } {
  if (!(cause instanceof ApiError) || cause.status !== 422) return false;
  const detail = cause.detail;
  if (typeof detail !== "object" || detail === null) return false;
  const candidate = detail as Record<string, unknown>;
  return (
    candidate.error === "images_over_budget" &&
    ["image_bytes", "max_image_bytes"].every(
      (key) => typeof candidate[key] === "number" && Number.isFinite(candidate[key]),
    )
  );
}

/* A per-turn advisory from the send route (M3 audit fix set): something the
 * server changed about THIS turn without refusing it. `images_omitted`: the
 * pinned model lost vision, so the history's images were not sent. Shown as
 * a dismissible line above that turn's reply; session-local, like
 * finish_reason. */
export interface Notice {
  code: string;
  detail: string;
}

export interface SendResult {
  user_message: Message;
  assistant_message: Message & { finish_reason: string | null };
  /* Empty array when none (never absent) — the buffered twin of the
   * `notice` stream event. */
  notices: Notice[];
}

/* A buffered (stream: false) send that was cancelled settles as 200 with this
 * body instead of a SendResult — the twin of the `cancelled` stream event.
 * `draft` is the rolled-back message, already written server-side. */
export interface SendCancelled {
  cancelled: true;
  draft: string | null;
}

export function isSendCancelled(result: SendResult | SendCancelled): result is SendCancelled {
  return "cancelled" in result && result.cancelled === true;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    public detail: unknown,
    /* Whole parsed error body — 502 send failures carry
     * error/status/code/draft at the top level, next to detail. */
    public body: unknown = null,
  ) {
    super(`API error ${status}`);
  }
}

/* True for the send route's context_overflow 422 (see ContextOverflowDetail)
 * and nothing else: another 422 (a body-validation array, the vision or
 * reasoning_level refusals — string details) is not one. The numbers are
 * checked too, so a malformed body falls back to the generic error line
 * instead of rendering "about NaN tokens". */
export function isContextOverflow(
  cause: unknown,
): cause is ApiError & { detail: ContextOverflowDetail } {
  if (!(cause instanceof ApiError) || cause.status !== 422) return false;
  const detail = cause.detail;
  if (typeof detail !== "object" || detail === null) return false;
  const candidate = detail as Record<string, unknown>;
  return (
    candidate.error === "context_overflow" &&
    ["estimate", "room", "context_length", "reserved"].every(
      (key) => typeof candidate[key] === "number" && Number.isFinite(candidate[key]),
    )
  );
}

async function throwApiError(response: Response): Promise<never> {
  let detail: unknown = response.statusText;
  let body: unknown = null;
  try {
    body = await response.json();
    detail = (body as { detail?: unknown }).detail ?? detail;
  } catch {
    /* non-JSON error body */
  }
  throw new ApiError(response.status, detail, body);
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const method = (init.method ?? "GET").toUpperCase();
  const response = await fetch(path, {
    ...init,
    headers: {
      // Mutations always declare JSON (even bodyless DELETEs) — the CSRF
      // middleware requires it; see bungalow/security.py.
      ...(method === "GET" ? {} : { "Content-Type": "application/json" }),
      ...init.headers,
    },
  });
  /* JSON API responses carry the server's Date header —
   * noting it here keeps the clock-skew estimate for the elapsed timer
   * fresh. Optional-chained because test stubs build partial Responses. */
  noteServerDate(response.headers?.get("date") ?? null);
  if (!response.ok) {
    await throwApiError(response);
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

export const api = {
  me: (): Promise<Me> => request("/api/me"),

  models: (): Promise<ModelOption[]> => request("/api/models"),

  conversations: {
    list: (): Promise<Conversation[]> => request("/api/conversations"),

    /* `system_prompt` pins the resolved snapshot (null/omitted = none);
     * the wire body always carries the key. Immutable afterwards. */
    create: (
      endpoint_id: string,
      model: string,
      system_prompt: SystemPromptSnapshot | null = null,
    ): Promise<Conversation> =>
      request("/api/conversations", {
        method: "POST",
        body: JSON.stringify({ endpoint_id, model, system_prompt }),
      }),

    get: (id: string): Promise<ConversationDetail> =>
      request(`/api/conversations/${encodeURIComponent(id)}`),

    rename: (id: string, title: string): Promise<Conversation> =>
      request(`/api/conversations/${encodeURIComponent(id)}`, {
        method: "PUT",
        body: JSON.stringify({ title }),
      }),

    remove: (id: string): Promise<void> =>
      request(`/api/conversations/${encodeURIComponent(id)}`, { method: "DELETE" }),

    availability: (id: string): Promise<Availability> =>
      request(`/api/conversations/${encodeURIComponent(id)}/availability`),

    /* POST /api/conversations/{id}/cancel — abort the in-flight generation.
     * 200 {cancelled: true} when this call aborted it; the SETTLEMENT signal
     * is the `cancelled` stream event (or the buffered send response), not
     * this response. 409 {error: "nothing_to_cancel"} when there is nothing
     * to abort (already done, persistence begun, or a cancel already in
     * flight) — the active stream settles the truth momentarily. */
    cancel: (id: string): Promise<{ cancelled: boolean }> =>
      request(`/api/conversations/${encodeURIComponent(id)}/cancel`, { method: "POST" }),

    /* POST /api/conversations/{id}/compact (M4, owner only, no body) —
     * summarize the older turns on the pinned model. Answers {ok: true} as
     * soon as the generation is registered: compaction IS a generation (it
     * takes the conversation's in-flight slot, shows on every device as
     * generating with generating_kind "compaction", and the cancel route
     * aborts it), so the client watches generating/reattachStream and the
     * terminal `compacted` event (or refetches the detail afterwards). 409
     * {error: "already_generating"} while anything is in flight; 409 {error:
     * "model_unavailable", reason} when the model is definitively down (an
     * inconclusive probe proceeds — the request itself is the better probe);
     * 422 {error: "nothing_to_compact"} when the plan is blocked (too_short,
     * unchanged, no_room — see CompactPlan); 422 {error: "context_overflow",
     * …} when even the summarization request would not fit. Nothing is
     * written on failure or cancel. */
    /* M8.2 Undo: take the latest exchange back — the last user message and
     * its reply — and get the message back as the server-synced draft, with
     * its attachments (unlinked, re-sendable) in the upload's shape so the
     * chips keep their accounting. The body names the exchange the reader
     * confirmed; 409 {error: "stale"} when it is no longer the latest
     * (another device sent meanwhile), 409 {error: "already_generating"}
     * while a generation holds the conversation; 422 {error:
     * "nothing_to_undo" | "behind_summary"}. */
    undoLast: (
      id: string,
      expected: { user_id: string; reply_id: string | null },
    ): Promise<{ draft: string | null; attachment_ids: string[]; attachments: UploadResult[] }> =>
      request(`/api/conversations/${encodeURIComponent(id)}/undo`, {
        method: "POST",
        body: JSON.stringify(expected),
      }),

    compact: (id: string): Promise<{ ok: true }> =>
      request(`/api/conversations/${encodeURIComponent(id)}/compact`, { method: "POST" }),
  },

  attachments: {
    /* POST /api/attachments — multipart/form-data: file + endpoint_id +
     * model (together naming an enabled model row; 404 otherwise). Bypasses
     * request(): the Content-Type must NOT be set by hand, or the boundary
     * fetch generates for the FormData body is lost. This is the one
     * mutating route the CSRF middleware accepts multipart on; every other
     * mutation stays JSON-only. In place of the JSON gate it requires the
     * custom `X-Bungalow-Upload: 1` header (403 without it): an HTML form —
     * a same-site sibling origin's, or a browser without Sec-Fetch-Site —
     * cannot set custom headers, so the multipart exemption is not a single
     * gate. Failures throw ApiError whose `detail` is
     * the server's message — 413 (over the byte cap / decompression bomb),
     * 415 (unsupported type, HEIC), 422 (model can't see images; text file
     * too large for the model's context) are written to be shown as-is. A
     * proxy-issued 413 has no JSON body, so detail may also be a bare
     * statusText — attachments.ts's describeUploadError handles both. */
    upload: async (
      file: File,
      endpoint_id: string,
      model: string,
      signal?: AbortSignal,
    ): Promise<UploadResult> => {
      const form = new FormData();
      form.append("file", file, file.name);
      form.append("endpoint_id", endpoint_id);
      form.append("model", model);
      const response = await fetch("/api/attachments", {
        method: "POST",
        headers: { [UPLOAD_HEADER]: "1" },
        body: form,
        signal,
      });
      noteServerDate(response.headers?.get("date") ?? null);
      if (!response.ok) await throwApiError(response);
      return (await response.json()) as UploadResult;
    },

    /* GET /api/attachments/{id} as text — the stored bytes of a TEXT
     * attachment for the read-only viewer, same-origin (the owner gate is
     * the server's; 404 otherwise). The route's Content-Disposition:
     * attachment steers a navigation, not a fetch, so one URL serves the
     * viewer and its download link. An image answers with an image/* type
     * and is refused here (415) rather than decoded as text: an id-only
     * stub cannot know its kind before the refetch. */
    text: async (id: string): Promise<string> => {
      const response = await fetch(attachmentUrl(id));
      noteServerDate(response.headers?.get("date") ?? null);
      if (!response.ok) await throwApiError(response);
      const type = response.headers?.get("content-type") ?? "";
      if (type.startsWith("image/")) {
        throw new ApiError(415, "This attachment is an image.", null);
      }
      if (type.startsWith("application/pdf")) {
        throw new ApiError(415, "This attachment is a PDF.", null);
      }
      return await response.text();
    },
  },

  /* The prompt library, user side. `list` returns the shared presets
   * (sorted by name) and the requester's customs (by name). Mutations touch
   * own rows only — a preset or another user's row is 404, not 403. Limits:
   * name 1–80 chars after strip, body 1–32000 → 422 otherwise. */
  prompts: {
    list: (): Promise<PromptList> => request("/api/prompts"),

    create: (name: string, body: string): Promise<Prompt> =>
      request("/api/prompts", { method: "POST", body: JSON.stringify({ name, body }) }),

    update: (id: string, name: string, body: string): Promise<Prompt> =>
      request(`/api/prompts/${encodeURIComponent(id)}`, {
        method: "PUT",
        body: JSON.stringify({ name, body }),
      }),

    remove: (id: string): Promise<void> =>
      request(`/api/prompts/${encodeURIComponent(id)}`, { method: "DELETE" }),
  },

  /* Server-side user settings (see UserSettings for the PUT rules).
   * `keepalive` lets the unload-time flush of a composer flip (toggles.ts)
   * outlive its page, as saveDraft's does; the body is a few dozen bytes,
   * far under the browser's keepalive cap. */
  settings: {
    get: (): Promise<UserSettings> => request("/api/settings"),

    put: (settings: UserSettings, opts: { keepalive?: boolean } = {}): Promise<UserSettings> =>
      request("/api/settings", {
        method: "PUT",
        body: JSON.stringify(settings),
        keepalive: opts.keepalive ?? false,
      }),
  },

  /* Admin surface — every route 403s for non-admins; the client hides the
   * UI on me.is_admin but that is a courtesy, not the gate. */
  admin: {
    /* Shared presets (owner_uid NULL). Own/user rows are not reachable here
     * (404) — admins manage endpoints, models and presets, nothing of a
     * user's. */
    prompts: {
      list: (): Promise<Prompt[]> => request("/api/admin/prompts"),

      create: (name: string, body: string): Promise<Prompt> =>
        request("/api/admin/prompts", { method: "POST", body: JSON.stringify({ name, body }) }),

      update: (id: string, name: string, body: string): Promise<Prompt> =>
        request(`/api/admin/prompts/${encodeURIComponent(id)}`, {
          method: "PUT",
          body: JSON.stringify({ name, body }),
        }),

      remove: (id: string): Promise<void> =>
        request(`/api/admin/prompts/${encodeURIComponent(id)}`, { method: "DELETE" }),
    },

    endpoints: {
      list: (): Promise<AdminEndpoint[]> => request("/api/admin/endpoints"),

      /* The row plus the discovery merge (a live /v1/models call). */
      get: (id: string): Promise<AdminEndpointDetail> =>
        request(`/api/admin/endpoints/${encodeURIComponent(id)}`),

      create: (input: AdminEndpointInput): Promise<AdminEndpoint> =>
        request("/api/admin/endpoints", { method: "POST", body: JSON.stringify(input) }),

      update: (id: string, input: AdminEndpointInput): Promise<AdminEndpoint> =>
        request(`/api/admin/endpoints/${encodeURIComponent(id)}`, {
          method: "PUT",
          body: JSON.stringify(input),
        }),

      /* 409 while conversations still pin this endpoint. */
      remove: (id: string): Promise<void> =>
        request(`/api/admin/endpoints/${encodeURIComponent(id)}`, { method: "DELETE" }),

      /* PUT …/models/{model}: create-or-update the settings row — how a
       * discovered model becomes enabled. The model need not be listed. */
      upsertModel: (id: string, model: string, input: ModelSettingsInput): Promise<ModelSettings> =>
        request(
          `/api/admin/endpoints/${encodeURIComponent(id)}/models/${encodeURIComponent(model)}`,
          { method: "PUT", body: JSON.stringify(input) },
        ),

      /* The explicit row delete (nothing else removes one); 404 without a row. */
      removeModel: (id: string, model: string): Promise<void> =>
        request(
          `/api/admin/endpoints/${encodeURIComponent(id)}/models/${encodeURIComponent(model)}`,
          { method: "DELETE" },
        ),
    },

    /* The reasoning-preset catalogue (see ReasoningPreset). The M3.5
     * bulk apply (POST …/apply-reasoning-preset) is gone since M4: one click
     * that overwrote every row's Custom edits and un-badged them all was the
     * wrong tool for a per-model verification page. */
    reasoningPresets: (): Promise<ReasoningPreset[]> => request("/api/admin/reasoning-presets"),

    /* M8.7: the upload caps an admin may change at runtime. GET → the
     * effective value, the env default and which is in force, per key; PUT
     * takes any subset, null clearing an override (422 outside the bounds,
     * which the server owns), and answers the same shape. */
    limits: {
      get: (): Promise<AdminLimits> => request("/api/admin/settings"),
      put: (changes: Partial<Record<LimitKey, number | null>>): Promise<AdminLimits> =>
        request("/api/admin/settings", { method: "PUT", body: JSON.stringify(changes) }),
    },

    /* The configuration wizard (see WizardReport): runs on ANY listed model,
     * row or not (404 only for an unknown endpoint), on click only, and
     * never writes model_settings — the result lands in wizard_runs and the
     * admin confirms the proposal through the form. About 45 upstream
     * requests, each bounded at 120 s: minutes on a slow local model. */
    wizard: (id: string, model: string): Promise<WizardReport> =>
      request(
        `/api/admin/endpoints/${encodeURIComponent(id)}/models/${encodeURIComponent(model)}/wizard`,
        { method: "POST" },
      ),

    /* GET of the same path: which steps of an in-flight run have landed, so
     * a minutes-long POST can show progress. Read-only and cheap; the POST
     * still carries the result. */
    wizardProgress: (id: string, model: string): Promise<WizardProgress> =>
      request(
        `/api/admin/endpoints/${encodeURIComponent(id)}/models/${encodeURIComponent(model)}/wizard`,
      ),

    /* Start the opt-in context-length probe (see ContextProbeResult) — its
     * own button, never a wizard step, because an accepted probe is a
     * full-window prefill (minutes on a slow model, money on a metered
     * endpoint). The server owns the run: the POST answers 202 at once and
     * `probeState` is polled for the steps and the result. Bodyless. 404
     * for an unknown endpoint, 422 for an empty model, 409 {error:
     * "already_running"} while a wizard run or another probe holds the same
     * (endpoint, model). Never writes model_settings. */
    measureContext: (id: string, model: string): Promise<ProbeStarted> => {
      const base = `/api/admin/endpoints/${encodeURIComponent(id)}/models`;
      return request(`${base}/${encodeURIComponent(model)}/measure-context`, { method: "POST" });
    },

    /* GET of the same path - running (with `started_at` and the live
     * `progress`), or the stored result once nothing is in flight; null
     * when never probed. */
    probeState: (id: string, model: string): Promise<ProbeState> => {
      const base = `/api/admin/endpoints/${encodeURIComponent(id)}/models`;
      return request(`${base}/${encodeURIComponent(model)}/measure-context`);
    },

    /* Stop the run in flight: the request being prefilled is closed and
     * the run lands with the largest size accepted so far, marked stopped
     * early — read from `probeState` like any landing. 202 {cancelling:
     * true}; 404 {error: "not_running"} when nothing is in flight. */
    cancelProbe: (id: string, model: string): Promise<{ cancelling: true }> => {
      const base = `/api/admin/endpoints/${encodeURIComponent(id)}/models`;
      return request(`${base}/${encodeURIComponent(model)}/measure-context/cancel`, {
        method: "POST",
      });
    },
  },
};

/* The upload route's second CSRF gate; the server rejects a POST without it.
 * Exported for the test that pins it on the wire. */
export const UPLOAD_HEADER = "X-Bungalow-Upload";

/* GET /api/attachments/{id} — the bytes, owner-only (404 otherwise). Used
 * as an <img src> for image chips/thumbnails and as the viewer's download
 * link: text files are served with Content-Disposition: attachment, so
 * navigating to one downloads it (api.attachments.text fetches the same
 * URL for display). */
export function attachmentUrl(id: string): string {
  return `/api/attachments/${encodeURIComponent(id)}`;
}

/* ---- M1 surface: streaming, drafts, toggles ---------------------------- */

/* What rides every send and is snapshotted onto its rows. The two toggles
 * are seeded from user_settings (GET /api/settings through toggles.ts,
 * localStorage as the first-paint mirror) and overridden by the
 * conversation's composer_prefs once one is open; the reasoning level
 * is the composer control's current level — null means "the row's
 * default", and an explicit level must be one of the row's levels (the
 * server 422s naming them; never a silent substitution). */
export interface SendOpts {
  reasoning_level: string | null;
  stream: boolean;
  /* Ids from api.attachments.upload, at most 8, each unlinked and owned
   * by the requester (the server 404s otherwise). Omitted = none; the wire
   * body always carries the key. Content may be "" only alongside a
   * non-empty list. */
  attachment_ids?: string[];
}

/* The relay's event vocabulary — OUR events, never raw OpenAI chunks, so the
 * client stays engine-agnostic. Exactly one "done", "error", "cancelled" OR
 * "compacted" ends a well-formed stream, emitted after the server has
 * persisted/rolled back: "done" means the assistant message is in the DB
 * (M4: with `prompt_tokens`, the engine's count of that request's prompt,
 * null when usage never arrived); "error" means the partial vanished and
 * `draft` (when present) belongs back in the composer, with a notice naming
 * `detail` — M4 adds `code`, the router's error code from the upstream body
 * (e.g. "model_not_running", "upstream_timeout"), null when the body had
 * none; "cancelled" is the user's Cancel — same rollback-to-draft,
 * but NOT an error. "compacted" ends a compaction's generation: the
 * summary is written, and the client refetches the detail; a compaction
 * emits no reasoning/content events, and its failure is the same "error"
 * event. "notice" (M3 audit fix set) is a per-turn advisory (see Notice),
 * emitted at most once per code and before any content event. sse.ts lists
 * every type in EVENT_TYPES — one not listed there is skipped as unknown,
 * so a new server event needs an entry there too. */
export type StreamEvent =
  | { type: "reasoning"; text: string }
  | { type: "content"; text: string }
  | ({ type: "notice" } & Notice)
  | {
      type: "done";
      content: string;
      reasoning: string | null;
      finish_reason: string;
      prompt_tokens: number | null;
    }
  | {
      type: "error";
      error: string;
      status: number | null;
      code: string | null;
      detail: string;
      draft?: string;
    }
  | { type: "cancelled"; draft?: string }
  | { type: "compacted"; upto_message_id: string; created_at: string; kept_exchanges?: number };

/* POST /api/conversations/{id}/messages with {content, attachment_ids,
 * reasoning_level, stream}. Since M1.5 the ENGINE call always streams; the body's
 * `stream` flag is the user's presentation toggle (snapshotted onto the
 * message rows) and selects only the HTTP response shape:
 *
 * stream: true  → the response is SSE; the generator yields StreamEvents
 *                 until done/error/cancelled. Pre-stream failures (409 while
 *                 a generation is already in flight, 422) throw ApiError at
 *                 the first iteration.
 * stream: false → JSON that buffers until the generation settles: a
 *                 SendResult, or {cancelled: true, draft} when it was
 *                 cancelled mid-flight (isSendCancelled discriminates). The
 *                 in-flight events are still observable via reattachStream —
 *                 the OFF presentation (M2 two-chunk) follows them to reveal
 *                 the whole reasoning at the first content frame and to catch
 *                 a cancelled/error terminal; it does not render deltas live.
 *
 * Abandoning the generator only detaches the viewer (reattachStream
 * resumes it); stopping the generation is the explicit cancel endpoint.
 *
 * `signal` (streaming only): abort it to tear the connection down promptly.
 * Calling .return() on the generator alone is NOT enough — a return queued
 * while it is suspended at reader.read() on an idle connection cannot run
 * until the next chunk arrives, which for a quiet stream is the end of the
 * generation; the abort settles that pending read immediately. */
export function sendMessage(
  conversationId: string,
  content: string,
  opts: SendOpts & { stream: true },
  signal?: AbortSignal,
): AsyncGenerator<StreamEvent, void, void>;
export function sendMessage(
  conversationId: string,
  content: string,
  opts: SendOpts & { stream: false },
): Promise<SendResult | SendCancelled>;
export function sendMessage(
  conversationId: string,
  content: string,
  opts: SendOpts,
  signal?: AbortSignal,
): Promise<SendResult | SendCancelled> | AsyncGenerator<StreamEvent, void, void> {
  const path = `/api/conversations/${encodeURIComponent(conversationId)}/messages`;
  /* The wire body always carries reasoning_level (null = the row's default). */
  const body = JSON.stringify({
    content,
    attachment_ids: opts.attachment_ids ?? [],
    reasoning_level: opts.reasoning_level,
    stream: opts.stream,
  });
  if (!opts.stream) {
    return request<SendResult | SendCancelled>(path, { method: "POST", body });
  }
  return streamRequest(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body,
    signal,
  });
}

/* Shared fetch → SSE bridge (EventSource cannot POST, so both directions ride
 * fetch + parseSSE). The generator body runs lazily, so pre-stream HTTP
 * failures surface as ApiError at the first iteration — the documented
 * contract for sendMessage and reattachStream. Aborting init.signal rejects
 * the pending reader.read() (AbortError out of the iteration) and closes the
 * connection at once — the teardown path for idle streams. */
async function* streamRequest(
  path: string,
  init: RequestInit,
): AsyncGenerator<StreamEvent, void, void> {
  const response = await fetch(path, {
    ...init,
    headers: { Accept: "text/event-stream", ...init.headers },
  });
  if (!response.ok) await throwApiError(response);
  if (response.body === null) {
    throw new ApiError(0, "response has no body");
  }
  yield* parseSSE(response.body);
}

/* GET /api/conversations/{id}/stream (SSE) — attach to the in-flight
 * generation from any device: buffered events replay from the start, then
 * live ones follow until done/error. 404 (thrown as ApiError on first
 * iteration) when nothing is generating — treat as "already done" and
 * refetch the conversation. `signal`: see sendMessage — aborting is the only
 * prompt teardown for an idle stream (a non-streaming send's reattach emits
 * NOTHING until its terminal event, so the pending read can hold the
 * connection open for the whole generation). */
export function reattachStream(
  conversationId: string,
  signal?: AbortSignal,
): AsyncGenerator<StreamEvent, void, void> {
  return streamRequest(`/api/conversations/${encodeURIComponent(conversationId)}/stream`, {
    method: "GET",
    signal,
  });
}

/* PUT /api/conversations/{id}/draft with {draft: text, composer_prefs?} —
 * the server-synced composer draft ("" clears) plus, since M1.5, the
 * per-conversation toggle memory riding the same request (`prefs`; omitted =
 * keep what is stored). Callers debounce; every keystroke must NOT become a
 * request. `keepalive` lets an unload-time flush (tab close, phone lock)
 * outlive its page. */
export async function saveDraft(
  conversationId: string,
  text: string,
  opts: { keepalive?: boolean; prefs?: ComposerPrefs } = {},
): Promise<void> {
  const body: { draft: string; composer_prefs?: ComposerPrefs } = { draft: text };
  if (opts.prefs !== undefined) body.composer_prefs = opts.prefs;
  const response = await fetch(`/api/conversations/${encodeURIComponent(conversationId)}/draft`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    keepalive: opts.keepalive ?? false,
  });
  if (!response.ok) await throwApiError(response);
  // Response body (if any) is irrelevant — the draft is fire-and-forget.
}
