/* Typed client for the API. Shapes mirror the route docstrings in
 * bungalow/routes/ — change either side only together. */

import { parseSSE } from "./sse";
import { noteServerDate } from "./time";

export interface Me {
  uid: string;
  username: string;
  is_admin: boolean;
}

export interface ModelOption {
  endpoint_id: string;
  endpoint_name: string;
  model: string;
  display_name: string;
  vision: boolean;
  live: boolean;
}

export interface Conversation {
  id: string;
  endpoint_id: string;
  model: string;
  title: string;
  created_at: string; // UTC ISO-8601; rendered in the viewer's local timezone
  updated_at: string;
}

export interface Message {
  id: string;
  role: "user" | "assistant";
  content: string;
  /* Reasoning lives in its own column, never concatenated into content;
   * null when none. Collapsed-by-default block in the UI. */
  reasoning: string | null;
  /* Composer-toggle snapshots: what produced THIS message (display state,
   * not defaults). */
  reasoning_enabled: boolean;
  streamed: boolean;
  long_response: boolean;
  created_at: string;
}

/* The per-conversation composer-toggle memory (M1.5), stored as
 * conversations.composer_prefs and riding the draft PUT. Exactly these three
 * keys, strict booleans — the server forbids anything else. Note the wire
 * name is `streaming`; the client-internal Toggles keeps `stream`. */
export interface ComposerPrefs {
  reasoning: boolean;
  streaming: boolean;
  long_response: boolean;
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
}

export type AvailabilityReason =
  | "endpoint_unreachable"
  | "model_not_listed"
  | "model_disabled";

export interface Availability {
  available: boolean;
  reason: AvailabilityReason | null;
}

export interface SendResult {
  user_message: Message;
  assistant_message: Message & { finish_reason: string | null };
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
    /* Whole parsed error body — 502 send failures carry error/status/draft
     * at the top level, next to detail. */
    public body: unknown = null,
  ) {
    super(`API error ${status}`);
  }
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
  /* M1.9 (audit D9): JSON API responses carry the server's Date header —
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

    create: (endpoint_id: string, model: string): Promise<Conversation> =>
      request("/api/conversations", {
        method: "POST",
        body: JSON.stringify({ endpoint_id, model }),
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
  },
};

/* ---- M1 surface: streaming, drafts, toggles ---------------------------- */

/* The three composer toggles, sent with every message and snapshotted onto
 * its row. Defaults come from the caller (user_settings is M3; until then the
 * composer's own state is the source). */
export interface SendOpts {
  reasoning: boolean;
  stream: boolean;
  long_response: boolean;
}

/* The relay's event vocabulary — OUR events, never raw OpenAI chunks, so the
 * client stays engine-agnostic. Exactly one "done", "error" OR "cancelled"
 * ends a well-formed stream, emitted after the server has persisted/rolled
 * back: "done" means the assistant message is in the DB; "error" means the
 * partial vanished and `draft` (when present) belongs back in the composer,
 * with a notice naming `detail`; "cancelled" (M1.5) is the user's Cancel —
 * same rollback-to-draft, but NOT an error. */
export type StreamEvent =
  | { type: "reasoning"; text: string }
  | { type: "content"; text: string }
  | { type: "done"; content: string; reasoning: string | null; finish_reason: string }
  | { type: "error"; error: string; status: number | null; detail: string; draft?: string }
  | { type: "cancelled"; draft?: string };

/* POST /api/conversations/{id}/messages with {content, reasoning, stream,
 * long_response}. Since M1.5 the ENGINE call always streams; the body's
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
 *                 in-flight deltas are still observable via reattachStream —
 *                 that is how the OFF presentation shows the reasoning strip
 *                 live.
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
  const body = JSON.stringify({
    content,
    reasoning: opts.reasoning,
    stream: opts.stream,
    long_response: opts.long_response,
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
