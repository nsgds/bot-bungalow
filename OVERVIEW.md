# Bot Bungalow — OVERVIEW

Code map for cold readers (and LLM reviewers). Convention: any change that
alters behavior or structure updates this file **in the same commit**.
This file is the reference for what exists and why it is shaped this way.

**Status: M0 + M1 + M1.5 + M1.9 implemented.** Auth (header + single-user modes),
endpoint/model admin API, conversation CRUD, availability handling, and the
SPA all work end to end. M1 adds: the SSE streaming relay speaking our own
event vocabulary; detached generation tasks that persist on client
disconnect; the cross-device in-flight indicator + reattach; the Reasoning
toggle (request fragments + response parsing, both field names and `<think>`
fallback, streaming included); the Extra-long toggle + `finish_reason:
"length"` truncation footer; per-message toggle snapshots; server-synced
drafts with rollback-to-draft on failure; and the streaming interaction
contract in the UI. M1.5 (the usability round) adds: **always-stream** — the
generation task always uses `chat_completion_stream` upstream and the
Streaming toggle is presentation-only (an endpoint that cannot stream fails
loudly; documented non-goal); **Cancel** (reversing M1's no-Stop decision) —
`StreamHub.cancel` + `POST …/cancel`, rollback-to-draft with a distinct
`cancelled` terminal event, a no-op once the outcome is settling
(`Generation.settle` — persistence begun via `begin_persist`, or a failure's
rollback in progress), the send button morphing into Cancel;
**timeouts defaulting OFF** (`BUNGALOW_UPSTREAM_TIMEOUT_S=0` = no timeout; a
positive value is an idle-gap net between chunks — the wall-clock bound is
gone with always-stream); the server-anchored elapsed timer
(`generating_since` from `Generation.started_at`); per-conversation composer
prefs (migration 003, `conversations.composer_prefs`, riding the draft PUT);
the "Allow longer responses" relabel (internals keep `long_response`); the
turn-navigation cluster + Alt+↑/↓; and the mid-stream horizontal-scroll fix
(append-only open code fences + scrollLeft restore). M1.9 (the audit-fix
round, answering an independent adversarial review) adds: owner-is-gone
lifecycle paths — deleting a conversation cancels its in-flight generation
and shutdown drains them all with the same rollback-to-draft (audit
D1/D8/T3); client resync on `cancelled`/`error` terminals (D2/T2);
app-level security headers + a tightened DOMPurify profile (D6);
source-anchored `blocks.ts` segmentation with its invariant re-scoped
(D3/D4/T5); uid-scoped localStorage (D5); the mobile drawer `inert` while
closed (D7); the elapsed timer on the server's clock (D9); the README's
admin-API section (D10); pinning tests for the audit's five mutation-proven
gaps (§5); and a scoping pass over the absolute invariant comments the
audit falsified (T1, §3). Nothing from M2+ is
present: no attachments, no system prompts, no settings or admin UI, no
usage capture (`stream_options` is never sent, `prompt_tokens` never
stored), no compaction.

## Architecture

One container, three layers:

```
Browser (Svelte 5 SPA, static files, same-origin fetch)
   │
FastAPI backend ── SQLite (WAL) at {BUNGALOW_DATA_DIR}/bungalow.db
   │  async httpx, OpenAI-compatible
Admin-configured LLM endpoints ({base_url}/v1/models, /v1/chat/completions)
```

A reverse proxy (not in this repo) authenticates users and injects identity
headers; Bungalow trusts those and nothing else (see README).

## Request flow

Every request passes `security.csrf_middleware` (mutating methods only:
`Sec-Fetch-Site: cross-site` → 403; Content-Type must be `application/json` →
415, bodyless DELETEs included). Every response the app stack produces
leaves through `main.security_headers_middleware` (M1.9, audit D6): one
static header set — a CSP (self scripts/styles, `img-src 'self' data:` so
remote images are out, `form-action 'none'`, `frame-ancestors 'none'`),
nosniff, `Referrer-Policy: same-origin`, `X-Frame-Options: DENY` —
registered outermost, so CSRF rejections and HTTPException errors carry it
too (a crash escaping to Starlette's server-error handler is the one bare
500 without it). Every `/api` route then depends on
`identity.resolve_identity`, which authenticates (below) and lazily upserts
the user, and on `db.get_db`, which opens one SQLite connection for the
request (WAL, foreign keys on). Routes commit explicitly. Sends go out through
the single shared `httpx.AsyncClient` on `app.state.http`. Unmatched non-API
paths fall through to the SPA's `index.html`; unmatched `/api` paths stay 404.

## Auth modes

- **Header mode (default):** uid, username, and groups come from
  proxy-injected headers with configurable names (`BUNGALOW_UID_HEADER` etc.).
  Missing or blank uid → 401 — fail closed, no default user. Admin iff the
  configured group is present or the uid is in `BUNGALOW_ADMIN_USERS`,
  evaluated from the live headers on every request; `users.is_seen_admin` is a
  display cache and is never read for authorization.
- **Single-user mode:** `BUNGALOW_SINGLE_USER=<name>` bypasses header auth
  entirely — every request is that user, and that user is admin. Doubles as
  the local-dev identity.

Both modes resolve through the same `resolve_identity` dependency and the same
uid-keyed lazy upsert; everything downstream is identical.

## Backend (`bungalow/`)

| module | responsibility |
|---|---|
| `config.py` | `Settings` frozen dataclass; `load_settings(env)` reads `BUNGALOW_*` once at app creation. Data dir defaults to `/data`, falling back to `./data` when `/data` isn't writable (host dev). |
| `db.py` | `connect()` (WAL, `foreign_keys=ON`, row factory), `get_db` per-request dependency, `run_migrations()` (below). |
| `log.py` | Logger setup. **Metadata-only rule**, scoped (M1.9, audit §3): at the shipped log levels (INFO and up; nothing in the repo lowers it) no message content, reasoning, prompts, or upstream bodies — error paths included. DEBUG is outside the rule: third-party loggers (aiosqlite among them) emit SQL parameters, message content included. |
| `identity.py` | `Identity(uid, username, is_admin)`; `resolve_identity` dependency (both auth modes, lazy upsert); `require_admin` → 403. |
| `security.py` | `csrf_middleware` as described under Request flow. |
| `upstream.py` | OpenAI-compatible client. `make_client()` builds the one shared `httpx.AsyncClient`: `BUNGALOW_UPSTREAM_TIMEOUT_S` ≤ 0 (the default since M1.5) means NO read/write/pool timeout — generation is unbounded; the visible elapsed timer and Cancel are the escape — while a positive value becomes httpx's per-phase timeout, which on a streamed response is the optional idle-gap watchdog between chunks; `connect` is always `CONNECT_TIMEOUT_S` (10 s), so a dead host still fails fast. The M1 *total* wall-clock bound for non-streaming sends is REMOVED with always-stream: `chat_completion` is probe/tool-only (kept working for the M3 verification probe; routes send via `chat_completion_stream`). Tests inject a transport there. `list_models()` and `chat_completion()` raise `UpstreamUnreachable` (any `httpx.HTTPError` or `InvalidURL` — a bad stored base_url degrades, never 500s) or `UpstreamRejected(status, detail)`; httpx timeouts raise `UpstreamTimeout` from two sources (M1.9 rescope, audit §3 — this line used to say "positive setting only" while stating the always-on connect timeout in the same breath): the idle gap between chunks when the setting is positive, and `CONNECT_TIMEOUT_S` at ANY setting — the 0 default unbounds generation, not TCP. An `UpstreamUnreachable` subclass kept distinct so the send route can NAME the timeout in the user-facing detail. `list_models()` is the availability probe and fails fast with its own per-request `PROBE_TIMEOUT_S` (5 s) — a black-holed endpoint must not stall the picker or a send behind an unbounded generation. Error detail is scrubbed: truncated to 200 chars, dropped entirely if the body echoes any message content verbatim *or JSON-escaped*; it stays server-side on the exception (see send route). The output cap is always explicit — `min(max_output_tokens, context_length − est_prompt_tokens − 256)`, floored at 16, estimator `chars // 4` — sent under the endpoint's `output_cap_param`. **M1:** `resolve_fragments` picks the reasoning request-body fragment for the toggle state — model-settings JSON unless NULL (the only inherit signal), else the endpoint's; invalid or non-object JSON degrades to `{}` with one metadata-only warning, never an exception. `split_reasoning` extracts a *leading* `<think>…</think>` block (unclosed tag ⇒ everything is reasoning; a later tag is not reasoning and stays put). `chat_completion` returns `{content, reasoning, finish_reason}` — field-carried reasoning (`reasoning_content` or `reasoning`, stripped, empty→None) wins and leaves content untouched; inline `<think>` is the fallback. `chat_completion_stream` relays upstream SSE as our events: `reasoning`/`content` deltas then one terminal `done` carrying the full assembled texts (the caller persists from `done`, never by re-concatenating); partial `<think>` tags are buffered and never emitted as content; malformed data-lines are skipped, a clean end without `[DONE]`/finish_reason degrades to `"stop"`; an endpoint that cannot stream fails LOUDLY (the PLAN non-goal): a 2xx response whose Content-Type is not `text/event-stream` (a shim ignoring `stream: true`), or whose body ends with zero `data:` lines, raises `UpstreamRejected` pre-yield instead of relaying an empty `done` the route would persist as an empty success; mid-stream transport death raises `UpstreamUnreachable`, the idle-gap timeout `UpstreamTimeout` (no `done` after an error) — deliberately no total bound on the streaming path, which would kill long legitimate generations. Extended cap when `long_response`; never sends `stream_options` (usage capture is M4). |
| `streamhub.py` | **Implemented (M1; cancellation M1.5).** In-process registry of active generations. `Generation`: append-only event buffer + done flag + `asyncio.Condition`; `subscribe()` replays buffered events then follows live; `started_at` (wall-clock UTC) is the server-anchored `generating_since`; `settle()` marks the outcome-settlement barrier — set synchronously at the ENTRY of every terminal path: `begin_persist()` (which implies it) before the first persistence write, and the send task's failure handlers before their rollback awaits. `StreamHub.start(conversation_id, coro_factory)` runs `coro_factory(generation)` as a DETACHED task (persistence never depends on an HTTP client staying connected), raises `AlreadyGenerating` while one is in flight, guarantees `finish()` and appends a generic internal `error` event if the coroutine crashes; its wind-down is itself cancel-proof — the hub entry is deregistered synchronously before any await and the finish notify is shielded, so a cancel delivered mid-finally can neither leak the entry (which would 409 the conversation forever) nor leave subscribers parked. `get()` answers "is this conversation generating?". `cancel(conversation_id)` returns True only when THIS call initiated a cancellation — False when nothing is active, already done, past `settle` (cancel-after-persistence is a no-op by contract; a failure's rollback-in-progress must not be interrupted mid-write, its `error` event still arrives), or already being cancelled; it sets `generation.cancelled` BEFORE cancelling the task, so the coroutine's CancelledError handler can tell a hub cancel (roll back, append the distinct `cancelled` event) from a task cancelled around the hub, e.g. loop teardown (re-raise untouched); the hub wrapper appends no event for either kind of cancellation. **M1.9 owner-is-gone paths (audit D1/D8/T3 — `cancel` alone had one call site, behind the conversation row):** `wind_down(conversation_id)` (conversation delete) and `drain()` (process shutdown) both cancel through `cancel()` — so the rollback-to-draft still runs and subscribers still get a terminal event — then wait for the task(s), bounded by `WIND_DOWN_TIMEOUT_S` (per conversation / in total respectively); an outcome already settling is waited out, not cancelled, and on timeout the caller proceeds (a wedged task cannot hold a delete or shutdown hostage). Module-level `hub`; single-process by design. |
| `main.py` | `create_app(settings=None, *, transport=None)` factory: migrations in lifespan, CSRF + security-headers middleware (`SECURITY_HEADERS`, M1.9 audit D6 — see Request flow), routers, SPA static serving from `web/dist` (cwd- or package-relative) with `index.html` fallback. Cache split: hashed `assets/` are `immutable`, every stable name (index, favicon, the SPA fallback) is `no-cache` — without it a deploy serves the stale bundle under heuristic freshness until a hard refresh. Lifespan shutdown (M1.9, audit D8) runs `hub.drain()` BEFORE closing the shared http client: every in-flight generation gets the same rollback-to-draft as a user Cancel (bounded total wait), so a restart mid-generation returns the interrupted turn to the composer instead of stranding an unanswered user message. Under uvicorn the drain is only REACHED once open connections close, and a send holds its POST open for the whole generation — the Dockerfile CMD's `--timeout-graceful-shutdown 3` is the other half of the D8 fix (audit residual): at the deadline uvicorn cancels the subscriber request tasks (the hub-owned generation task survives to be drained), at the cost that clients attached at shutdown miss the terminal event and refetch on reconnect. |

## API surface

All routes require identity; `/api/admin/*` additionally requires admin (403).
Cross-user access to a conversation is indistinguishable from a missing one
(404) via the `owned_conversation` helper, which every per-conversation route
resolves through. Uid scoping has exactly TWO paths (M1.9 rescope, audit §3 —
this line used to claim one): that helper, plus `list_conversations`' own
`user_uid` predicate.

| route | behavior |
|---|---|
| `GET /api/me` | `{uid, username, is_admin}` |
| `GET /api/models` | Enabled models across endpoints for the picker: `[{endpoint_id, endpoint_name, model, display_name, vision, live}]`. `live` observed per request via `/v1/models`; an unreachable endpoint greys its models, never errors. |
| `GET /api/conversations` | Own conversations, most recently updated first. |
| `POST /api/conversations` | `{endpoint_id, model}` → 201. Pins the pair immutably; 422 unless an enabled settings row exists. Title starts as "New conversation". |
| `GET /api/conversations/{id}` | Metadata + full message history (owner only), plus `draft` (server-synced composer draft, null = none), `composer_prefs` (saved per-conversation toggle states, null = never saved; a bad stored row degrades to null, never 500s), and `generating` (live in-flight state — true tells the client to show the indicator and reattach via `GET …/stream`). While generating — and ONLY then — `generating_since` carries the generation start (ISO-8601 UTC, from `Generation.started_at`): the server-anchored elapsed timer, so a reattaching device shows true elapsed time. The key is entirely absent otherwise (not null). Messages carry `reasoning` + the three toggle snapshots. |
| `PUT /api/conversations/{id}` | Rename (title). |
| `PUT /api/conversations/{id}/draft` | Server-synced composer draft: `{draft, composer_prefs?}` (null and `""` both clear the draft) → `{draft, composer_prefs}` as stored. `composer_prefs` (M1.5) is the per-conversation toggle memory riding the same debounced autosave: exactly `{reasoning, streaming, long_response}`, strict booleans, extras forbidden (422); omitted or null leaves the stored prefs untouched, so a draft-only save never wipes them. Debounce is the client's job. |
| `DELETE /api/conversations/{id}` | 204; messages cascade. M1.9 (audit D1): any in-flight generation is wound down FIRST — hub cancel, so its rollback lands against a still-present row and subscribers get the `cancelled` terminal; an outcome already settling completes before the row goes — with a bounded wait (`WIND_DOWN_TIMEOUT_S`), so a wedged task cannot make a conversation undeletable. Pre-fix the delete severed the hub's only cancel path and the task died on an FK violation (500 on the open send). The wind-down covers generations registered when it runs; one registering after it — a concurrent send still in its pre-flight window — is classified by the generation task itself (`conversation_gone`, see the messages route). |
| `GET /api/conversations/{id}/stream` | SSE reattach to the in-flight generation (any device): replays every buffered event from the start, then follows live until `done`/`error`/`cancelled` — for streaming AND non-streaming sends alike (the deltas are appended either way under always-stream). 404 JSON when nothing is generating — the client treats that as "already done, refetch" (deliberately not 204: indistinguishable from a dropped connection). Closing it never affects the generation; stopping one is the explicit `POST …/cancel`. |
| `POST /api/conversations/{id}/cancel` | **M1.5.** Abort the in-flight generation (owner only, 404 otherwise). 200 `{cancelled: true}` when THIS call aborted it: task cancelled, partial discarded, user message rolled back to `conversations.draft`, every subscriber gets the distinct `cancelled` terminal event (not an `error`) carrying `{draft}`. The DB work happens in the cancelled task after this response — the `cancelled` event, appended post-rollback, is the settlement signal. 409 `{detail: {error: "nothing_to_cancel"}}` when there is nothing to abort: idle, already finished, the outcome already settling — persistence begun (cancel-after-persist is a no-op by contract) or a failure's rollback in progress (interrupting it would strand the user message with no terminal event; the `error` event still arrives) — or a previous cancel already in flight. |
| `GET /api/conversations/{id}/availability` | `{available, reason}`; `reason ∈ endpoint_unreachable \| model_not_listed \| model_disabled` (settings row missing/disabled), or null. |
| `POST /api/conversations/{id}/messages` | Send: `{content, reasoning?, stream?, long_response?}` (toggles default false, snapshotted onto BOTH message rows). EVERY send runs as a detached generation task on its own DB connection (persistence survives any client disconnect; the request-scoped connection is never used inside the task), and — M1.5 always-stream — the task calls `chat_completion_stream` unconditionally: `stream` is PRESENTATION-ONLY, selecting the response shape and the `streamed` snapshot, nothing upstream. One generation per conversation: 409 `{detail: {error: "already_generating"}}` while in flight, checked before the availability probe (zero upstream calls). The user message + draft-clear commit before the upstream call, so other devices see them mid-flight. `stream=true` → `text/event-stream` of the vocabulary below; `stream=false` → the response buffers on the same event stream: 201 `{user_message, assistant_message}` (assistant carries `finish_reason` — `"length"` drives the truncation footer; not persisted, there is no column), or 200 `{cancelled: true, draft}` when a cancel landed mid-flight (the buffered twin of the `cancelled` event). First successful send sets the title from the user message (60 chars) via a guarded UPDATE that only retitles the untouched `NEW_CONVERSATION_TITLE` placeholder; otherwise the task bumps `updated_at` title-free — it never writes back the title it saw at send time, so a rename landing mid-generation always wins. 409 `{detail: {error: "model_unavailable", reason}}` pre-send. *Any* failure during generation rolls the just-persisted user message back and writes the content to `conversations.draft` — both halves server-side; a draft another device saved mid-flight (the send committed draft = NULL, so non-NULL proves a newer save) is prepended to, never overwritten. Upstream failures → 502 `{error: upstream_unreachable \| upstream_rejected, status, detail, draft}` (non-streaming) or the `error` event (streaming) — `status` is the upstream HTTP status (null when unreachable), `detail` a generic reason (upstream bodies are never relayed to clients: they can echo the prompt or request headers), except that an `UpstreamTimeout` gets the timeout-naming detail `"timed out waiting for the model"` (same `upstream_unreachable` error code, so the client's availability mapping is untouched; the idle-gap source needs a positive `BUNGALOW_UPSTREAM_TIMEOUT_S`, while the always-on connect timeout can fire at any setting — 0, the default, unbounds generation only). A conversation deleted mid-send (M1.9, audit D1 residual: a DELETE completing inside this route's pre-flight window — dominated by the availability probe — registers no generation for the delete's wind-down to cancel, so the task's first INSERT hits the FK; a wind-down that timed out can strand the assistant INSERT the same way) is classified by the task — row provably gone ⇒ the distinct `conversation_gone` error event (streaming) or a plain 404 (non-streaming), no rollback (0-row no-ops against deleted rows); row still present ⇒ a genuine integrity failure, handled below. Other failures: generic `internal` error event (streaming) or re-raise → 500 (non-streaming). |
| `GET /api/admin/endpoints` | All endpoints; `api_key` always masked (`****` + last 4). |
| `POST /api/admin/endpoints` | Create `{name, base_url, api_key?, output_cap_param, send_include_usage, reasoning_on_json?, reasoning_off_json?}`. `base_url` must parse as a URL (422 otherwise) — defense in depth on top of upstream.py's degrade-not-500 handling. The reasoning fragments default to `'{}'` (inert) and must parse as JSON objects (422 otherwise); stored verbatim, `resolve_fragments` re-parses at send time. |
| `GET /api/admin/endpoints/{id}` | Endpoint + discovery merge: `reachable` and `models: [{model, status, enabled, settings}]`, the union of live-listed and configured models; `status ∈ new \| ok \| not_listed`. Settings rows are never auto-deleted; unreachable is still 200. |
| `PUT /api/admin/endpoints/{id}` | Update (replace the mutable fields — omitted fragments reset to `'{}'`); `api_key: null` keeps the stored key, `""` clears it (the only keep-on-omit exception). |
| `DELETE /api/admin/endpoints/{id}` | 204; settings rows cascade. 409 while conversations still reference it (their pin must keep resolving). |
| `PUT /api/admin/endpoints/{id}/models/{model}` | model_settings upsert — how a discovered model becomes enabled. `context_length` mandatory (asserted, not tested). `reasoning_on_json`/`reasoning_off_json` nullable: NULL = inherit the endpoint fragment (`''` is invalid JSON, not inherit). |
| `DELETE /api/admin/endpoints/{id}/models/{model}` | The explicit settings-row delete. |

### Streaming event vocabulary

Both SSE routes (`POST …/messages?stream` and `GET …/stream`) speak OUR
events, never raw OpenAI chunks — the client stays engine-agnostic. Wire
format: `event:` mirrors the JSON payload's `type`, one `data:` line per
frame, `Cache-Control: no-store`, no `[DONE]` sentinel.

- `{type: "reasoning", text}` / `{type: "content", text}` — deltas.
- `{type: "done", content, reasoning, finish_reason}` — appended only AFTER
  the assistant message is committed; carries the full assembled texts.
- `{type: "error", error, status, detail, draft?}` — appended only after
  rollback-to-draft; `error ∈ upstream_unreachable | upstream_rejected |
  internal | conversation_gone`, `draft` is the content to put back in the
  composer (`conversation_gone` — M1.9, the delete-race terminal — skips the
  rollback: the rows it would touch are already deleted; the client's generic
  error handling covers it, no dedicated frontend path).
- `{type: "cancelled", draft}` — M1.5, the user's Cancel: appended only after
  rollback-to-draft, deliberately distinct from `error` (a cancel is not a
  failure; the client shows a neutral notice).

Exactly one `done`/`error`/`cancelled` ends a well-formed stream; a close
without one means the connection dropped mid-generation — reattach or
refetch, never treat the partial as final.

## Database & migrations

Numbered SQL files in `bungalow/migrations/` (`NNN_name.sql`), applied at
startup in filename order, each inside one transaction that also bumps
`PRAGMA user_version` — a failed migration leaves the version untouched. The
runner is safe under concurrent startups sharing one DB file (`uvicorn
--workers`, replicas on a bind mount): migrators serialize on an OS **flock**
(`bungalow.db.migrate-lock`, released even on process death) *before*
touching SQLite, then take the write lock (`BEGIN IMMEDIATE`,
`busy_timeout=5000`) before reading `user_version`, so a racing process
waits and then skips what the winner applied. The flock exists because
`busy_timeout` alone is not enough: SQLite skips the busy handler on some
lock paths (the exclusive lock for switching INTO WAL mode among them),
which surfaced as instant "database is locked" races once a second migration
file existed. The DB is user data: never recreated, and no schema change
ships without its migration.

`001_initial.sql`: `users`, `endpoints`, `model_settings`
(`UNIQUE(endpoint_id, model)`, cascade from endpoints), `conversations`
(uid-keyed), `messages` (cascade from conversations).

`002_m1.sql` (ALTERs only): `conversations.draft`; `messages.reasoning` +
the three toggle snapshots (`reasoning_enabled`, `streamed`,
`long_response`, default 0); `endpoints.reasoning_on_json`/`_off_json`
(NOT NULL, default `'{}'` — the toggle ships inert);
`model_settings.reasoning_on_json`/`_off_json` (NULL = inherit endpoint).

`003_m15.sql` (ALTER only): `conversations.composer_prefs` — JSON
`{reasoning, streaming, long_response}` saved alongside the draft via the
same debounced PUT; NULL = never saved (new-chat seeds from localStorage).

Deliberately absent — the schema is the exact M1.5 subset, guarded by a
test: `prompt_tokens` (M4 usage capture), `system_prompt`/`summary` columns,
and the prompts/user_settings/attachments tables all arrive with their
milestones as new migrations.

## Frontend (`web/`)

Vite 5 + Svelte 5 + TypeScript (Node 18). Plain SPA, no SvelteKit. Dev server
proxies `/api` to `127.0.0.1:8080`.

- `index.html` — shell; links `/favicon.svg` and carries the description meta.
- `public/favicon.svg` — the logo, and the single source for both the tab icon
  and the in-app brand mark (`Sidebar.svelte` points an `<img>` at this same
  file, so the two cannot drift). A bungalow that is also a bot: a violet-to-pink
  gradient roof (`#a57fff` to `#ff1eae`, `userSpaceOnUse` so the roof and the
  antenna ball sample one gradient and meet without a seam) over an `#ff1eae`
  body, with the antenna as part of the roof silhouette and the roof detached
  from the walls. The palette is the project's avatar rather than the UI
  tokens, so the mark reads a touch brighter than the `--accent` beside it;
  that is intentional and it does not re-tint with the colour scheme. Transparent, ~1 KB, no tile and no PNG
  fallback set. Three constraints are load-bearing and easy to undo by
  accident: (a) the antenna must be filled geometry, not a stroked path — the
  stem is a narrow rectangle and stroking it renders a hollow tube; (b) the
  fills must stay mid-tone, since a near-white or near-black plane vanishes
  against one of the backgrounds a transparent mark has to survive; (c) **no
  `--` anywhere in the file, including comments** — SVG is XML, XML forbids a
  double hyphen inside a comment, and the result is a file that serves as
  `200 image/svg+xml` yet silently fails to decode as an image. Vite copies
  `public/` to the bundle root, so the SPA static handler serves it like any
  other asset.

- `src/lib/api.ts` — typed fetch client mirroring the route docstrings;
  mutations always send `Content-Type: application/json` (CSRF contract).
  Surface: `SendOpts`, the `StreamEvent` union
  (`reasoning`/`content`/`done`/`error`/`cancelled`), `sendMessage`
  (overloaded: SSE generator when `stream: true`, JSON otherwise; pre-stream
  HTTP failures — 409, 422, 502 — throw `ApiError` at the first iteration; a
  buffered send may settle as `SendCancelled` `{cancelled: true, draft}`,
  discriminated via `isSendCancelled`), `reattachStream` (404 at first
  iteration = "already done, refetch"), `saveDraft` (optional `keepalive`
  for unload-time flushes; optional `prefs` rides `composer_prefs` onto the
  same PUT — omitted means "leave stored prefs alone"), `cancel`
  (`POST …/cancel`; the settlement signal is the `cancelled` event, not the
  200); `Message` carries `reasoning` + the toggle snapshots,
  `ConversationDetail` carries `draft` + `composer_prefs` + `generating` +
  optional `generating_since` (absent when idle). Both stream functions take
  an optional `AbortSignal`, threaded into fetch: aborting is the only
  PROMPT teardown for an idle stream — a `.return()` queued while the
  generator awaits `reader.read()` cannot run until the next chunk arrives.
  Every JSON response's `Date` header feeds `time.noteServerDate` (M1.9,
  audit D9 — the clock-skew measurement rides existing traffic).
- `src/lib/sse.ts` — `parseSSE(ReadableStream)` →
  `AsyncGenerator<StreamEvent>`: streaming TextDecoder (chunk boundaries can
  split UTF-8 and lines alike), `data:` JSON frames, non-`data:` fields and
  malformed/unknown frames skipped, no `[DONE]` sentinel —
  `done`/`error`/`cancelled` is the semantic terminator; a close without one
  means the connection dropped, the caller reattaches. Cancelling the
  generator closes the connection; the server-side generation keeps running.
- `src/lib/blocks.ts` — incremental block-level markdown segmentation behind
  selection-safe rendering: the marked tokenizer decides block boundaries
  (fences/lists/tables never split mid-construct); `advanceSegments` enforces
  the freeze — a closed block, once emitted at an index, never changes even
  if a relex disagrees (frozen wins; the disagreeing text stays in the tail).
  M1.9 rework (audit D3/D4/T5): boundaries are anchored by locating each
  token's `raw` in the SOURCE text, never by summing token lengths — the
  lexer consumes text it emits no token for (link-reference definitions),
  which is exactly how the old offsets drifted — and both entry points
  normalize line endings once (`\r\n` and lone `\r` → `\n`, mirroring
  marked's own preprocessing; append-stable even when a chunk boundary
  splits `\r\n`). The invariant, re-scoped from the audit-falsified absolute:
  per call, `closed.join("") + tail` equals the LF-NORMALIZED source —
  verbatim only when the source is already LF-only; for CRLF-emitting models
  the segments are in LF coordinates. The frozen-wins guard is defense in
  depth on top of that, pinned by a test using the audit's breaking
  construct.
  M1.5: `openFenceTail(tail)` detects a tail that is an open code fence and
  splits out `{lang, code}` for `StreamCode.svelte`, with the guarantee that
  `code` only ever grows by appending while the fence stays open.
- `src/lib/StreamCode.svelte` — M1.5, the mid-stream horizontal-scroll fix
  for open code fences: ONE long-lived `<pre><code>` that deltas are
  appended into as text nodes (never re-rendered), so a user's horizontal
  scroll and in-fence selection survive every chunk; a non-append change
  falls back to one full reset. Plain text via `createTextNode` — nothing is
  parsed as HTML.
- `src/lib/toggles.ts` — composer toggle defaults in localStorage (Allow-
  longer off out of the box, streaming on); flipping a toggle persists it as
  the new default. M1.9 (audit D5): every `bungalow.*` storage key is
  uid-scoped (`${base}.${uid}`) — one shared browser behind one SSO gate
  serves several users from one origin, and unscoped keys leaked one user's
  unsent draft and defaults to the next. The uid comes from a memoized
  /api/me call made here (at most one extra GET per page load while /api/me
  succeeds — a failed call is deliberately not memoized, so each later
  storage access retries; App.svelte's own boot fetch is out of this
  module's reach); while it is unresolved or
  the call failed, reads return hard defaults and writes are dropped —
  falling back to unscoped keys would recreate the leak. A pre-M1.9 unscoped
  key is migrate-read once (claimed by the first uid to read it in that
  browser) then removed. `readScopedItem`/`writeScopedItem` scope NewChat's
  keys the same way; `loadToggles` stays synchronous for Composer's
  $bindable default (hard defaults until the uid memoizes) and
  `loadStoredToggles` is the uid-aware tier ChatView and NewChat seed from.
  Since M1.5 an open conversation's toggles are
  per-conversation memory (`composer_prefs`); localStorage only seeds the
  new-chat composer and conversations that never saved prefs. user_settings
  (M3) will make the defaults server-synced.
- `src/lib/Reasoning.svelte` — collapsed-by-default reasoning block above the
  response; expandable mid-stream, with a live shimmer + elapsed timer while
  reasoning tokens arrive. Expansion is per-mount, never persisted.
- `src/lib/Composer.svelte` — textarea + the three toggle checkboxes
  (Reasoning / Stream / "Allow longer responses" — the M1.5 relabel, internals
  keep `long_response`) + send. Toggles are bindable so ChatView can restore
  per-conversation prefs. While generating, send morphs into **Cancel**
  (M1.5; "Cancelling…" once clicked, until the terminal event settles it) and
  the rest of the composer waits out the generation.
- `src/App.svelte` — shell: sidebar + top bar + either NewChat or ChatView.
- `src/lib/Sidebar.svelte` — brand block (the favicon mark + wordmark, above
  `+ New`, ruled off with `--border`; the title takes `--accent-text` so it
  follows the colour scheme while the mark deliberately does not), then
  conversations grouped Today/Yesterday/Earlier, delete, mobile drawer. Note
  the brand block lives inside the aside, so below the drawer breakpoint it is
  off-canvas with everything else — there is currently no brand in the top bar
  on mobile. M1.9 (audit D7): off-canvas — drawer layout active
  AND closed — the aside gets `inert` + `aria-hidden`, because the
  `translateX` hiding removes nothing from the tab order and left the
  invisible delete button keyboard/AT-reachable; the layout state tracks a
  `matchMedia` query kept in sync with the CSS breakpoint. A CSS
  `visibility: hidden` fallback rides the same closed state (D7 residual:
  the Vite build target predates `inert` support, so on the oldest browsers
  the bundle claims the attribute alone changed nothing) — delayed 0.2s so
  the slide-out still shows. A visible descendant of a hidden ancestor
  rejoins the tab order, so the delete buttons are pinned hidden while
  closed: the touch-affordance rule is scoped to the open drawer, and a
  closed-state override outranks the desktop hover/focus/active rules that
  would otherwise re-declare the active row's delete visible.
- `src/lib/NewChat.svelte` — picker of enabled models (down ones greyed),
  last-used model remembered in localStorage; first send creates the
  conversation then hands the message to ChatView. The new-chat draft is
  localStorage-only (no conversation row yet, debounced ~300ms, cleared on
  create). Both keys go through toggles.ts' uid-scoped
  `readScopedItem`/`writeScopedItem` (M1.9, audit D5 — the unscoped draft
  key was the audit's live shared-browser leak). Empty states: admin → "no
  endpoints yet" (pointing at the README's admin-API section — audit D10),
  user → "ask your admin".
- `src/lib/ChatView.svelte` — history + the streaming interaction contract:
  frozen closed blocks + one live tail via `blocks.ts` (an open-code-fence
  tail renders through `StreamCode.svelte`; other scrollable tails — pre,
  table — get `scrollLeft` measured and restored across re-renders; on
  `done` the view refetches and re-renders the persisted message as one
  document, healing any segmentation divergence); pinned autoscroll, with
  the M1 jump pill grown into the scroll-away-only turn-navigation cluster
  (▲ prev / ▼ next user-message boundary + ⤓ jump to latest; Alt+↑/↓ mirror
  the arrows while the chat pane has focus); the Streaming toggle is
  presentation-only — every send drives the same live stream, toggle-OFF
  just withholds content until `done` while the reasoning strip still runs
  live; server-driven generating indicator for both modes with a mm:ss
  elapsed timer anchored to the server's `generating_since` and ticked
  against `time.serverNow()` (M1.9, audit D9: both sides of the subtraction
  are on the server's clock, so a skewed device still shows true elapsed;
  invalid/absent anchor falls back to the attach-time `serverNow()`);
  Cancel wires
  `POST …/cancel` — the `cancelled` terminal (event, buffered response, or
  inferred) rolls the message back into the composer with a neutral notice,
  a 409 `nothing_to_cancel` re-arms the button; opening a conversation with
  `generating: true` reattaches via `GET …/stream` (retrying after transient
  drops, refetching when the reattach 404s; reattached content renders live
  — the sender's presentation toggle is unknowable mid-flight); `error`
  frames roll the content back into the composer (in front of anything newly
  typed) with a notice naming the detail — and both the `cancelled` and
  `error` terminals then RESYNC the message list from the server, exactly as
  `done`'s refetch does (M1.9, audit D2/T2: a client that loaded
  mid-generation holds the in-flight user message as a sent row, and the
  rollback just deleted it server-side; hand-patching local state alone left
  it on screen as a phantom bubble); a `finish_reason: "length"` result
  shows the truncation footer (session-local — finish_reason has no column,
  so it is gone after reload); toggle snapshots surface as a tooltip on
  assistant messages; server-synced draft autosave debounced ~1s, carrying
  `composer_prefs` on the same PUT (restored on open — saved prefs win over
  localStorage defaults; opening alone never writes prefs, only a user
  change does), with the pending save FLUSHED on unmount and on
  visibilitychange→hidden (keepalive fetch) so the last second of typing
  survives a conversation switch, tab close, or phone lock. Every stream gets
  an AbortController aborted on unmount and after each consume — without it a
  view switch parks the connection (and its server-side request-scoped DB
  connection) until the generation ends, and six parked HTTP/1.1 streams hang
  every API call at the browser's per-origin cap; the resulting AbortError is
  swallowed as teardown, never treated as a transport drop. Availability
  banner (distinct wording for `model_disabled`) with retry + 30s re-check
  while visible, composer disabled when unavailable.
- `src/lib/sendFailure.ts` — maps a failed send to an availability reason:
  a connect error / upstream 404 / 503 marks the model unavailable directly
  (PLAN's rule — even while `/v1/models` still lists it; the 30s re-check
  and manual Retry own recovery), other failures just show the notice.
  `unavailableReasonFromStreamError`/`describeStreamError` are the streaming
  twins, fed by `error` frames instead of HTTP statuses.
- `src/lib/Markdown.svelte` / `markdown.ts` — `marked` + DOMPurify (model
  output is untrusted HTML-wise; everything reaching `{@html}` passes
  through `renderMarkdown`). M1.9 (audit D6): the profile is tightened
  beyond DOMPurify's defaults, which left enough HTML for model output to
  render a working password form and a `position:fixed` overlay covering the
  app's own chrome — form-control elements and `style` (element and
  attribute alike) are forbidden; the cost is GFM task-list checkboxes,
  whose text still renders. Remote images are cut by the CSP
  (`img-src 'self' data:`), not here.
- `src/lib/time.ts` — UTC timestamps rendered in the viewer's local
  timezone. M1.9 (audit D9): one measured clock-skew offset —
  `noteServerDate` records server `Date` header minus client clock (api.ts
  feeds it from every JSON API response, so the estimate stays fresh at zero
  extra requests) and `serverNow()` applies it. Coarse by nature (1s header
  resolution plus transit latency), which is plenty for a mm:ss display;
  before any measurement the skew is 0, i.e. the pre-M1.9 behavior.
- `src/styles/tokens.css` — the shared token vocabulary (`--bg`, `--fg`,
  `--accent`, …). Lavender Light on `:root`, Lavender Dark under
  `[data-scheme="lavender-dark"]`. Components style against tokens only.

## Tests (`tests/`)

pytest + pytest-asyncio (auto mode), httpx `ASGITransport` — no network, no
real model. `conftest.py` builds the app on a tmp data dir with migrations run
and the fake upstream's transport injected; `as_user()`/`as_admin()` craft
identity headers. `fake_openai.py` is an in-process OpenAI-compatible fake
(`httpx.MockTransport`): configurable model list, scripted completions,
failure modes (`down`, `fail_status`), request recording — and, for
`stream: true` requests, scripted SSE streams (`script_stream`: content /
`reasoning_content` / `reasoning` deltas, configurable `finish_reason`,
`disconnect_after=N` mid-stream transport death, `timeout_after=N` its
idle-gap-timeout twin raising `httpx.ReadTimeout`, and — M1.5 — an
`asyncio.Event` delta that PARKS the stream until the test sets it, the
hanging-upstream hook cancel tests cancel against; realistic wire shape with
a role chunk, a finish chunk, and `data: [DONE]`; no usage chunk — M1.5 never
asks for one).

Suites: `test_auth` (fail-closed header auth incl. empty-admin-group,
single-user mode, CSRF rules), `test_admin` (CRUD incl. reasoning-fragment
validation and inherit semantics, discovery merge, key masking, non-admin
403, delete-with-conversations 409), `test_conversations` (migration schema
guard + defaults + race, CRUD, send — scripted via `script_stream` since
always-stream, the unexpected-exception rollback patches
`chat_completion_stream` — title, rollback-to-draft incl. the
timeout-naming 502 detail, error scrubbing), `test_availability` (state
transitions, recovery, bad-base_url degradation), `test_isolation`
(cross-user 404s, admin-route 403s), `test_upstream` (clamp math, scrubbing,
probe timeout, malformed responses, `UpstreamTimeout` mapping incl.
mid-stream idle gap, the M1.5 timeout contract — default 0 = read/write/pool
None with connect kept fast, positive = per-phase, the non-streaming
wall-clock bound provably GONE against a byte-trickling body — the
Event-gated fake stream hook, streaming relay parse, and the always-stream
loud failure: a buffered-JSON answer to `stream: true` and an SSE-headed
frameless body both `UpstreamRejected` pre-yield, with a charset-parameter
control),
`test_reasoning_parsing` (field names × streaming × `<think>` matrix,
partial-tag buffering), `test_streamhub` (replay-then-follow subscription,
one-generation-per-conversation, subscriber-disconnect survival, crash →
internal error event, and the M1.5 cancel contract: cancel before/mid
events → rollback + `cancelled` terminal, refusal after `begin_persist` and
once an outcome is settling (the error-rollback race), the cancel-proof
wind-down — a task-cancel during a contended `finish()` still deregisters
and releases subscribers — double cancel, external task-cancel ≠ hub cancel,
`started_at` wall clock, and the M1.9 owner-is-gone paths: `wind_down`
cancel-then-wait with rollback, a settling outcome waited out instead of
cancelled, the bounded timeout reporting False, `drain` cancelling every
active generation), `test_streaming_routes` (SSE relay end to end,
disconnect persistence, cross-device reattach replay, 409 while in flight
with zero upstream calls, mid-stream error rollback + timeout-naming error
event, mid-flight rename surviving the generation's completion write — both
the stale-write-back and first-send auto-title races, toggle snapshots, no
`stream_options`; M1.5: a `stream=false` send registers in-flight state and
serves deltas to a reattacher, both presentation modes provably send
`stream: true` upstream, an endpoint that ignores `stream: true` fails
loudly for both presentation shapes — error event / 502, rollback, title
untouched, no empty assistant row — and `generating_since` present exactly
while in flight), `test_cancel` (the route-level M1.5 cancel contract
against the Event-gated hanging fake: mid-stream cancel → rollback +
`cancelled` event, the buffered `stream=false` response settling as
`{cancelled: true, draft}`, 409 `nothing_to_cancel` when idle, 409 after
`begin_persist` with the reply surviving, 409 when a cancel races an
upstream-error rollback — the task parked inside `rollback_to_draft` via a
delegating connection proxy, the `error` terminal + rollback landing intact,
with a no-cancel control — a cancel parked in `connect()` still emitting the
`cancelled` terminal, the rollback prepending to (never overwriting) a draft
another device saved mid-flight, owner scoping), `test_drafts`
(server-synced draft lifecycle: PUT, clear on send, write-back on failure;
M1.5 composer prefs: roundtrip + null-leaves-stored semantics, strict
validation — extras/non-bool/missing keys 422, owner scoping),
`test_lifecycle` (M1.9 audit D1/D8: delete-mid-generation → 204 + the
`cancelled` terminal + hub entry gone, for the SSE and the buffered send
shapes alike — the audit's 500/FK reproduction; delete waiting out a
settling persist before removing the row; an idle-delete control; the
lifespan shutdown drain rolling a parked generation back to
`conversations.draft` before the http client closes; the D1 residual — a
DELETE parked inside the send's availability probe via a models-gated fake
classifies as `conversation_gone`/404, with an IntegrityError-with-row-
present control staying `internal`; and the D8 residual under a REAL
uvicorn `Server.serve()` on a TCP port, the lifespan-context test being
blind to server-level ordering — an attached SSE client + SIGTERM's
`should_exit` reaches the drain within the graceful-timeout bound and the
draft lands, with a no-timeout control proving the attached connection
genuinely parks shutdown until the generation is released, so the fixed
test cannot pass on an accidentally detached client),
`test_security_headers`
(M1.9 audit D6: the static header set on an API 200, the fail-closed 401 and
CSRF 403 short-circuits, and SPA responses via a stand-in dist dir — literal
expected values, not `SECURITY_HEADERS` asserted against itself),
`test_pinning` (M1.9, audit §5: the backend gaps whose mutations left the
suite green — the SPA handler exercised at all, against a stand-in dist dir:
index fallback, real asset bytes, unmatched-`/api` 404; the traversal guard,
with a bait file above the root and a percent-encoded `/%2e%2e/` vector
because clients — httpx included — dot-segment-normalize a literal `..` away
before it reaches the server; and the two `<think>` parser branches the
matrix's tag-shredding always missed: a whole `<think>…</think>` block in
ONE delta, and a stream ending while holding a partial close-tag prefix —
each test verified to turn red under the audit's exact mutation, reapplied
temporarily during M1.9). httpx
0.28's `ASGITransport` buffers
responses until the app finishes, so mid-flight tests gate the fake upstream
(`GatedFake`) and interleave via asyncio tasks rather than reading a live
response.

Frontend: vitest, `cd web && npm test` — `markdown.test.ts` (jsdom) pins the
sanitization boundary (script tags, event handlers, `javascript:` hrefs
stripped; benign GFM survives) plus the M1.9 tightened profile (audit D6:
form controls, `style` element and attribute, the audit's password-form and
full-viewport-overlay payloads; task-list text survives its dropped
checkbox), `sendFailure.test.ts` pins the send-failure →
availability mapping, `sse.test.ts` pins parseSSE (split chunks/UTF-8, CRLF,
skipped bad frames, generator cancellation, the `cancelled` terminal frame),
`api.test.ts` pins the fetch-level teardown contracts (abort signal threaded
into both stream directions and settling an IDLE stream promptly; saveDraft
keepalive + prefs-ride-or-omit; the cancel POST's CSRF content type),
`blocks.test.ts` pins segmentation (the scoped lossless invariant;
freeze-wins, including the M1.9 straddling-relex test that reddens under the
audit's `if (true)` mutation of the frozen-wins guard; never splitting
fences/lists/tables) plus the M1.9 source-anchored regression corpus (audit
D3/T5: refdefs one-shot and streamed, CRLF sources including chunk
boundaries splitting `\r\n`, the audit's 1/3/7/15/40-char chunk fuzz) and
`openFenceTail` (fence detection, close → null, the append-only growth
contract behind `StreamCode`), `time.test.ts` pins UTC parsing and the D9
skew arithmetic (ahead and behind, missing/unparseable headers), and
`ChatView.test.ts` — the one component-mount suite (Svelte 5 `mount` into
jsdom against a scripted `./api` module; vite.config.ts resolves the
`browser` condition under vitest only, so builds are untouched) — pins the
M1.9 D2 resync contract: after a `cancelled` or `error` terminal on a client
that loaded mid-generation, the message list is refetched — the rolled-back
user row disappears and the composer refills — with a `done`-refetch
control; each of the two resync tests reddens when the `resyncMessages()`
calls are removed (the pre-fix hand-patching).

## Build & run

- `Dockerfile` — node:18-alpine builds `web/dist` → python:3.12-slim runs
  `uvicorn --factory bungalow.main:create_app` on :8000 with the bundle at
  `/app/web/dist`, plus `--timeout-graceful-shutdown 3` (M1.9, audit D8
  residual — without it uvicorn waits unboundedly for the open send
  connections and the shutdown drain never runs while a client is attached;
  see `main.py` above).
- `.github/workflows/ci.yml` — three jobs on push to `main` and on PRs:
  backend (`ruff check` + `pytest`), frontend (`vitest` + `vite build`), and a
  `docker build`, because the image is the deployment artifact rather than a
  by-product. `ruff format` is deliberately NOT enforced — the tree is not
  formatter-clean and making CI demand it would force an unrelated reformat.
- `compose.yml` — binds `127.0.0.1:8080` only; `./data:/data`; passes
  `BUNGALOW_*` through; `stop_grace_period: 15s` fits the shutdown budget
  (3s connection grace + the 5s drain bound + client close — Docker's
  default 10s left under 2s for the drain's commits). Overrides live in
  uncommitted `compose.override.yml`.
