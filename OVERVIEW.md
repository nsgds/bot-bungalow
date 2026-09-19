# Bot Bungalow — OVERVIEW

A code map for cold readers and for LLM reviewers. It describes the code as
it is, organised by system; the CHANGELOG records what changed and when.
Convention: **any change that alters behaviour or structure updates this
file in the same commit.**

Bot Bungalow is a self-hosted, multi-user chat frontend for OpenAI-compatible
LLM endpoints. A reverse proxy authenticates users and injects identity
headers; the app keys everything on the user id it is handed. Admins register
endpoints and enable models per endpoint, measure how each model reasons with
a configuration wizard, and can measure a model's real context window. Users
get conversations pinned to an endpoint and model, streaming replies with
reasoning shown separately, attachments, a prompt library, a context meter
with manual compaction, and ten colour schemes.

Contents: architecture and request flow · backend modules (platform;
reasoning, measurement, compaction, attachments) · API surface · database and
migrations · frontend (shell; conversation view; admin pages) · tests · build,
run and conventions.

Where to look first, for the changes people most often make:

| to change… | start at |
|---|---|
| how the output cap is clamped or reserved | `upstream._output_cap`, `upstream.prompt_size`; the gates in `routes/conversations.py` |
| what a streaming client does on a dropped connection | `ChatView.svelte` → `watchLive`, `reattachStream`, `refreshAfterMiss` |
| how the upstream history is assembled | `routes/conversations._assemble_history` and "What goes into context" below |
| a colour scheme | one block in `styles/tokens.css` + one `SCHEMES` entry in `theme.ts`; `theme.test.ts` computes contrast |
| the wizard's verdicts | `wizard.py` step methods and `classify_matrix`; `WizardReport.svelte` for the wording |
| an env variable | `config.py` (`_value` and its two literal exceptions), the README table, `compose.yml` pass-through |
| the schema | a new `bungalow/migrations/NNN_name.sql`; never edit an applied one |

## Architecture and request flow

One container, three layers:

```
Browser (Svelte 5 SPA — static files from the same process, same-origin fetch/SSE)
   │
FastAPI backend ── SQLite (WAL) at {data_dir}/bungalow.db
   │              + attachment files under {data_dir}/attachments/
   │  one shared httpx.AsyncClient (app.state.http), OpenAI-compatible
Admin-configured LLM endpoints ({base_url}/v1/models, /v1/chat/completions)
```

A reverse proxy (not in this repo) authenticates users and injects identity
headers; the app trusts those and nothing else. The `Dockerfile` builds the
SPA in a `node:18-alpine` stage and copies `web/dist` into a
`python:3.12-slim` image (`main._static_dir` resolves it cwd-relative, then
package-relative). `compose.yml` publishes `127.0.0.1:8080:8000` only, mounts
`./data:/data`, sets `mem_limit: 4g`, `restart: unless-stopped` and
`stop_grace_period: 15s`; deployment specifics go in an uncommitted
`compose.override.yml`.

| file | what it owns |
|---|---|
| `bungalow/main.py` | `create_app`, lifespan (migrate, client, janitor, probe stop, drain), middleware stack, `SECURITY_HEADERS`, SPA route |
| `bungalow/config.py` | frozen `Settings` and `load_settings` — the environment is read once, at app creation; `_value` maps absent OR EMPTY to the default (compose's bare pass-through hands the container `""`, and `float("")` would crash-loop), while `BUNGALOW_ADMIN_GROUP`/`BUNGALOW_ADMIN_USERS` keep literal reads |
| `bungalow/identity.py` | `resolve_identity`, `Identity`, `CurrentUser`, `AdminUser` (`require_admin`, 403) |
| `bungalow/security.py` | `csrf_middleware`, `BodyCapMiddleware`, `MULTIPART_ROUTES` |
| `bungalow/db.py` | `get_db` (one connection per request), `run_migrations` — `bungalow/migrations/NNN_name.sql` newer than `PRAGMA user_version`, one transaction each, concurrent starters serialised by an OS flock on `bungalow.db.migrate-lock` |
| `bungalow/streamhub.py` | `StreamHub`, `Generation`, the process-wide `hub` |
| `bungalow/sendgate.py` | `SendGate`, the process-wide `gate`: admission of sends and compactions by attachment bytes against the send budget (the container's memory less the fixed envelope); over it is refused |
| `bungalow/log.py` | `logger`, `configure_logging` — metadata only (uid, ids, model, tokens, durations, status) at INFO+; content never reaches a logger, DEBUG is outside the rule |
| `bungalow/routes/me.py` | `GET /api/me` → `{uid, username, is_admin}` |
| `bungalow/routes/models.py` | `GET /api/models` — enabled `model_settings` rows across endpoints, one `probe_listing` per endpoint for `live` (`true`/`false`/`null` = inconclusive) |

**Lifespan.** Startup: create `data_dir`, `run_migrations`, `app.state.http
= make_client(...)` (connect bounded by `CONNECT_TIMEOUT_S`; read unbounded
unless `BUNGALOW_UPSTREAM_TIMEOUT_S` > 0, an idle-gap bound between chunks),
then `app.state.janitor` (`run_janitor`: orphan sweep at startup, hourly).

**Middleware**, inner to outer (the last-registered runs outermost):

1. `security.BodyCapMiddleware` (pure ASGI, wraps `receive`): every body
   except `MULTIPART_ROUTES` (`POST /api/attachments`, which counts its own
   bytes against `BUNGALOW_MAX_UPLOAD_MB`) is bounded at `max_body_kb` × 1024:
   a declared `Content-Length` above the cap is refused unread; otherwise
   bytes are counted as they arrive and the request fails with 413 `request
   body too large` when the count passes the cap (Starlette buffers a JSON
   body whole before Pydantic's bounds run).
2. `security.csrf_middleware`, `MUTATING_METHODS` (`POST`, `PUT`, `DELETE`)
   only: `Sec-Fetch-Site: cross-site` → 403; Content-Type not
   `application/json` (`ALLOWED_CONTENT_TYPES`) → 415, bodyless DELETEs
   included. The one exception is `multipart/form-data` at an exact
   `MULTIPART_ROUTES` match, which must carry `x-bungalow-upload: 1`
   (`UPLOAD_HEADER`) → 403 otherwise — a form cannot set a custom header.
3. `main.api_cache_control_middleware`: `API_CACHE_CONTROL` (`private,
   no-store`) on every `/api/` response that did not set its own.
4. `main.security_headers_middleware`, outermost: `SECURITY_HEADERS` on every
   response the stack produces, error paths and CSRF short-circuits included
   — CSP `default-src 'self'; script-src 'self'; style-src 'self'; img-src
   'self' data:; form-action 'none'; frame-ancestors 'none'`,
   `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`,
   `X-Frame-Options: DENY`. Static by design; only a bare 500 from the
   server-error handler lacks them.

**Routing.** Routers in order: `me`, `models`, `conversations`, `attachments`,
`prompts`, `settings`, `admin`, all under `/api`. Every `/api` route depends
on `CurrentUser` (authenticates, lazily upserts `users`) and `DbConnection`
(`get_db`: WAL, `foreign_keys=ON`, `aiosqlite.Row`; routes commit
explicitly, an unhandled exception drops uncommitted work). The SPA catch-all
`GET /{path:path}` is registered last, and only when `_static_dir` finds a
`web/dist/index.html`: `api/...` stays 404; a real file under `web/dist`
gets `public, max-age=31536000, immutable` under `assets/` and `no-cache`
otherwise; anything else falls through to `index.html` (`no-cache`), which
keeps `web/src/lib/router.ts` routes reload-safe.

**Send → detached generation → subscribers.** `POST
/api/conversations/{id}/messages` calls `hub.start(conversation_id,
generate)`; `AlreadyGenerating` → 409 `{"error": "already_generating"}`. The
coroutine is a detached task the request never awaits — it owns the upstream
call, persistence and rollback-to-draft — and appends events to its
`Generation`. Clients are pure subscribers (`Generation.subscribe`: buffered
events replayed, then live; closing one never affects the task).
`stream=true` returns `text/event-stream` from `_sse_frames` (`event:
<type>\ndata: <json>\n\n`, `SSE_HEADERS` = `Cache-Control: no-store`);
`stream=false` subscribes server-side and returns the buffered outcome.
`GET …/stream` reattaches from any device (404 when idle — the client
refetches); `POST …/cancel` → `hub.cancel`; `POST …/compact` takes the same
per-conversation slot with `kind="compaction"`. Events (routes produce, hub
relays verbatim): `notice` (pre-delta), `reasoning`, `content`, then exactly
one terminal — `done`, `compacted`, `cancelled` or `error` — appended only
AFTER the DB holds the outcome; `_run` guarantees `finish()` however the
task ends. `Generation.settle` (entry of every terminal path) and
`begin_persist` (first DB write) make `hub.cancel` a no-op from then on, so
a cancel never interrupts a rollback or tears out a response already
landing. `Generation.cancelled` is set BEFORE the task is cancelled: a
`CancelledError` with it unset means loop teardown — re-raise, touch nothing.
`hub.wind_down(id)` (conversation delete) cancels the same way and waits up
to `WIND_DOWN_TIMEOUT_S` (5 s) before the row is destroyed.

**Shutdown drain.** Lifespan exit cancels `app.state.janitor` first (cheap
to stop, so the drain keeps its whole budget), then sets every running
context probe's cancel event and waits up to `PROBE_SHUTDOWN_WAIT_S` (5 s)
for them to store their partial results, then `hub.drain()` — every
in-flight generation gets the same rollback-to-draft as a user Cancel,
waited on for `WIND_DOWN_TIMEOUT_S` in total — then `app.state.http.aclose()`.
The drain is reachable only because the Dockerfile CMD passes
`--timeout-graceful-shutdown 3`: uvicorn otherwise waits unboundedly for open
connections, and a send holds its POST open for the whole generation. At 3 s
uvicorn cancels the request handlers (subscribers only; the hub-owned task
survives to be drained), so attached clients miss the terminal event and
refetch on reconnect. 3 s + 5 s + client close must fit inside
`stop_grace_period: 15s`.

**Process memory (never persisted).** `streamhub.hub` — single-process by
design; multi-worker uvicorn would need shared state (out of scope).
`app.state.wizard_progress` and `app.state.run_started_at` — the in-flight
registry of admin runs, keyed `(endpoint_id, model)` for the wizard and
`(endpoint_id, model, "measure-context")` for the probe (its value there
the live `{steps, current}`); either in flight → 409
(`routes.admin._claim_in_flight`). `app.state.probe_runs` — the probe tasks
running now, key → `{task, cancel}`, for the cancel route and shutdown.

### Auth modes

- **Header mode (default):** `resolve_identity` reads uid from
  `BUNGALOW_UID_HEADER` (`X-Forwarded-User`), username from
  `BUNGALOW_USERNAME_HEADER` (`X-Forwarded-Preferred-Username`, falls back to
  the uid), groups from `BUNGALOW_GROUPS_HEADER` (`X-Forwarded-Groups`) split
  on `BUNGALOW_GROUPS_SEPARATOR` (`|`). Missing or blank uid → 401 — fail
  closed, no default user. `is_admin` iff a NON-EMPTY `admin_group`
  (`BUNGALOW_ADMIN_GROUP`, default `admins`) is among the groups or the uid
  is in `admin_users`, evaluated from the live headers on every request;
  `users.is_seen_admin` is a display cache never read for authorization.
  With `BUNGALOW_PROXY_SECRET` set (stripped; empty = off), the request
  must first carry it in `BUNGALOW_PROXY_SECRET_HEADER`
  (`X-Bungalow-Proxy-Secret`) — missing or mismatched → 401 before any
  identity header is read and before the upsert (`_require_proxy_secret`,
  `hmac.compare_digest`; the detail names the rule, never the value). It
  closes the direct-reach path only: a proxy that fails to strip client
  copies of the identity headers still lets a logged-in user claim another
  identity, because the proxy adds the secret to that request too.
- **Single-user mode:** `BUNGALOW_SINGLE_USER=<name>` bypasses header auth
  and the proxy secret entirely — every request is that user, `is_admin`
  true (the local-dev identity).

Both modes end in the same uid-keyed upsert into `users` (renames are safe).

## Backend modules: platform

| module | what it owns |
|---|---|
| `config.py` | `Settings` (frozen dataclass) and `load_settings(env)`: every `BUNGALOW_*` variable, read once at app creation. |
| `identity.py` | `Identity(uid, username, is_admin)`; `resolve_identity` (`CurrentUser`), `require_admin` (`AdminUser`); the proxy-secret gate. |
| `security.py` | `csrf_middleware` (cross-site + Content-Type rules), `BodyCapMiddleware`, `MULTIPART_ROUTES` and the upload header. |
| `log.py` | The `bungalow` logger, `configure_logging`, the metadata-only rule. |
| `db.py` | `connect`, the per-request `get_db` (`DbConnection`), `run_migrations` and its lock; M8.11: a `user_version` above the newest migration file raises `RuntimeError` naming both (a downgrade is refused at startup, the stamp untouched). |
| `sendgate.py` | M8.9/M8.10: `SendGate` — `budget()` (`limits.send_budget(memory.limit_bytes(), limits.upload_mb_in_force(…))`, read on each acquire), `max_image_bytes()` (the budget over `WEIGHT_FACTOR`), `acquire(weight)` (raises `OverBudget` above the whole budget — nothing oversized is ever admitted; passes when `in_flight + weight ≤ budget` and no waiter is ahead, else queues and runs `_wake` at once — a fitting waiter may be admitted without a wait; `_wake` admits every waiter that fits in order, passing over one that does not unless it is the head and has waited `HEAD_PRIORITY_AFTER_S` 10 s — then nothing behind it goes; returns the seconds waited; cancelled while waiting holds nothing), `release(weight)`; `weight_of(bytes)` = stored image bytes × `limits.WEIGHT_FACTOR` 3 (measured 1.7× at peak with the part-by-part body: the data URLs in the assembled history, one part's JSON in flight, the reads' file cache; back at idle within two seconds of the request going out); zero weight never waits nor counts; `release` floors at zero and logs an over-release; a cancelled waiter is a corpse, dropped on the next wake; `NOTICE_AFTER_S` 1.0 and `QUEUED_NOTICE`; M8.14's `MODEL_PENDING_NOTICE` and `MODEL_PENDING_AFTER_S` 4.0 (the wait line once the request is out — `_pending_noter` in routes/conversations.py). Module-level `gate`, like `hub`. |
| `streamhub.py` | `Generation`, `StreamHub`, module-level `hub`: the in-process registry of generations and the cancel contract. |
| `availability.py` | The tri-state table: `classify_listing_failure`, `probe_listing`/`Listing`, `check_availability`/`Availability`. |
| `upstream.py` | The OpenAI-compatible client: `make_client`, `list_models`, `chat_completion`, `chat_completion_stream`, `probe_stream`, the clamp, `prompt_size`, the SSE and `<think>` parsers. M8.10: `_BodyStream` — the request body as chunks (the head, then each message, a multipart message part by part) under an explicit Content-Length summed from a first pass (an ordinary body on the wire, never chunked transfer), the messages dropped once the last chunk is out; both callers `del` their `body`/`messages` behind it and keep only `_scrub_shape(messages)` (text fragments and traces, no image parts) for `_scrubbed_detail`, and `_SSEChunks` drops even that once the status is in — so nothing holds an image past the send. |
| `routes/me.py` | `GET /api/me` → `{uid, username, is_admin}`. |
| `routes/models.py` | `GET /api/models`, the picker source. |
| `routes/settings.py` | `GET`/`PUT /api/settings`, per-user settings: scheme, body face, text size, the Streaming default. |
| `routes/prompts.py` | `/api/prompts`, the user surface of the prompt library; `PromptIn`/`prompt_out` are shared with the admin presets and conversation create. |
| `routes/admin.py` | Everything under `/api/admin` (`AdminUser` dependency): endpoint CRUD (`EndpointCreate`/`EndpointUpdate`, the api_key kept unless replaced), the per-model `ModelSettingsUpsert` PUT/DELETE (a full replace, `reasoning.validate_struct`), the wizard routes and the context-probe routes with their in-flight claim (`_claim_run`), the reasoning presets, the prompt presets, and `GET`/`PUT /api/admin/settings` (`LimitsIn`, the upload caps). |

**config.** Every variable reads absent OR empty as its default (`_value`),
because compose's bare pass-through and `NAME=` in an env file both hand the
process `""` — except the three marked literal. `BUNGALOW_DATA_DIR` (literal;
unset ⇒ `/data` when writable, else relative `data`); `BUNGALOW_UID_HEADER`,
`BUNGALOW_USERNAME_HEADER`, `BUNGALOW_GROUPS_HEADER`,
`BUNGALOW_GROUPS_SEPARATOR` (`X-Forwarded-User`,
`X-Forwarded-Preferred-Username`, `X-Forwarded-Groups`, `|`);
`BUNGALOW_ADMIN_GROUP` (`admins`; literal — empty means no group grants admin);
`BUNGALOW_ADMIN_USERS` (comma-separated uids; literal — empty means no fallback
admins); `BUNGALOW_SINGLE_USER` (empty ⇒ `None` = header mode);
`BUNGALOW_UPSTREAM_TIMEOUT_S` (`0` = no read timeout; positive = idle gap
between streamed chunks); `BUNGALOW_MAX_UPLOAD_MB` (`20`) and
`BUNGALOW_PDF_MAX_PAGES` (`20`) — the defaults an admin may override at
runtime (M8.7, `limits.py`);
`BUNGALOW_MAX_IMAGE_DIM` (`2048`); `BUNGALOW_MAX_BODY_KB` (`256`);
`BUNGALOW_PROXY_SECRET` (whitespace-stripped, empty ⇒ `None` = off);
`BUNGALOW_PROXY_SECRET_HEADER` (`X-Bungalow-Proxy-Secret`).

**identity.** Single-user mode (`settings.single_user` set): every request is
that uid with `is_admin=True` (headers and proxy secret ignored). Header mode:
`_require_proxy_secret` first when `settings.proxy_secret` is set — absent or
mismatched (`hmac.compare_digest`) → 401 before anything is written; it closes
the direct-reach path only, not a proxy that forwards client copies of the
identity headers. Then `_resolve_headers`: blank uid ⇒ 401 (fail closed);
username defaults to the uid; `is_admin` iff a NON-EMPTY `admin_group` is among
the groups or the uid is in `admin_users` — from the live headers every
request, never the DB. Both modes end in `_upsert_user` (`users.is_seen_admin`
is a display cache); `require_admin` → 403.

**security.** `csrf_middleware` covers `MUTATING_METHODS` (`POST`, `PUT`,
`DELETE`) only. `Sec-Fetch-Site: cross-site` → 403; Content-Type not in
`ALLOWED_CONTENT_TYPES` (`application/json`) → 415, bodyless DELETEs included.
The one exception: `multipart/form-data` at a `MULTIPART_ROUTES` entry
(`("POST", "/api/attachments")`) must instead carry `UPLOAD_HEADER`
(`x-bungalow-upload`) = `UPLOAD_HEADER_VALUE` (`1`) → 403 otherwise.
`BodyCapMiddleware(app, max_bytes=)` is pure ASGI (it wraps `receive`), wired
with `max_body_kb * 1024`, skipping `MULTIPART_ROUTES` (bounded by
`BUNGALOW_MAX_UPLOAD_MB` instead): a declared Content-Length above the cap →
413 before a byte is read; otherwise bytes are counted as they arrive and
`BodyTooLarge` (an `HTTPException`, 413) is raised inside `receive` the moment
the count passes.

**log.** Logger `bungalow`; `configure_logging(level=logging.INFO)`. At INFO
and up, logs carry metadata only (uid, conversation id, model, token counts,
durations, HTTP status), never message content, reasoning, system prompts or
attachment bytes, error paths included; DEBUG is outside the rule (aiosqlite
logs SQL parameters).

**db.** `connect(path)`: `aiosqlite.Row`, `PRAGMA journal_mode=WAL`, `PRAGMA
foreign_keys=ON`; `get_db` opens one per request. `run_migrations(path)`:
`NNN_name.sql` files in `MIGRATIONS_DIR`, filename order; each numbered above
`PRAGMA user_version` runs inside one `BEGIN IMMEDIATE` transaction that also
sets `user_version`, so a failed migration leaves the version untouched.
Migrators serialise on an OS `flock` of `bungalow.db.migrate-lock`, taken
before SQLite is touched, because `busy_timeout` (5000) cannot carry concurrent
starters — SQLite skips the busy handler on some lock paths, switching INTO WAL
among them.

**streamhub.** One detached task per conversation owns the whole outcome; HTTP
clients are subscribers that never keep it alive; single-process only.
`Generation`: `kind` (`"send"` | `"compaction"`), `started_at` (the API's
`generating_since`), `events` (append-only; `subscribe()` replays then follows
live). `settle()` is the barrier at the ENTRY of every terminal path;
`begin_persist()` implies it before the first DB write.
`StreamHub.start(conversation_id, coro_factory, *, kind="send")` raises
`AlreadyGenerating` while one is active (a compaction takes the same slot),
guarantees `finish()` however the coroutine ends, and appends an `error` event
(`"error": "internal"`, `"detail": "generation failed"`) on a crash.
`cancel(conversation_id)` → True only when THIS
call initiated it (False: nothing active, done, `settling`, or already
cancelled); it sets `generation.cancelled` BEFORE cancelling the task, and the
coroutine's `CancelledError` handler MUST check it — True ⇒ roll back and
append `cancelled`; False ⇒ the hub was bypassed (loop teardown): re-raise,
touch nothing. `wind_down(conversation_id)` (call BEFORE deleting the row the
rollback writes to) and `drain()` (shutdown) cancel through `cancel()`, then
wait, bounded by `WIND_DOWN_TIMEOUT_S` (5.0); on timeout the caller proceeds.
Exactly one terminal event is appended AFTER the DB commit.

**availability.** `AvailabilityReason` = `endpoint_unreachable` |
`model_not_listed` | `model_disabled` (definitive); `InconclusiveReason` =
`probe_timeout` | `upstream_timeout` | `upstream_error`.
`classify_listing_failure(exc)`: `UpstreamRejected` 504 → `(None,
"upstream_timeout")`, 502 → `(None, "upstream_error")`, any other status →
`(False, "endpoint_unreachable")`; `UpstreamTimeout(connect=False)` → `(None,
"probe_timeout")`; any other `UpstreamUnreachable` → `(False,
"endpoint_unreachable")`. `probe_listing` → `Listing`; `Listing.live(model)` is
the picker's tri-state. `check_availability(request, db, conversation)` →
`Availability(available, reason, endpoint, settings)`: a missing or disabled
`model_settings` row is `(False, "model_disabled")` before any probe; then the
listing verdict; then `(False, "model_not_listed")`; else `(True, None)`;
`.wire()` is `{available, reason}`. Only `False` refuses a send.

**upstream.** Constants: `CLAMP_MARGIN_TOKENS` 256, `CLAMP_FLOOR_TOKENS` 16,
`PROBE_TIMEOUT_S` 5.0, `CONNECT_TIMEOUT_S` 10.0, `DETAIL_MAX_CHARS` 200.
`make_client(settings, transport=None)` builds the one shared
`httpx.AsyncClient` (`app.state.http`): `upstream_timeout_s <= 0` ⇒ no
read/write/pool timeout (Cancel is the escape), positive ⇒ per-phase, which on
a stream bounds each gap between chunks; `connect` is always
`CONNECT_TIMEOUT_S`. Errors: `UpstreamUnreachable`;
`UpstreamTimeout(connect=)`, its subclass, `connect=True` only for
`httpx.ConnectTimeout`; `UpstreamRejected(status, detail, code)` — `detail` is
dropped entirely if the body echoes any message text (raw or JSON-escaped), a
replayed `reasoning_content` or the `api_key`, then truncated to
`DETAIL_MAX_CHARS`; `code` is the body's `error.code` when it matches
`_ERROR_CODE_RE`. Clamp: `_output_cap(model_settings, size)` =
`max(min(max_output_tokens, context_length - size - CLAMP_MARGIN_TOKENS),
CLAMP_FLOOR_TOKENS)`, sent under the endpoint's `output_cap_param`
(`max_tokens` when unset); an explicit `output_cap` bypasses it verbatim.
`prompt_size(messages, measured)` = `measured` (the engine's `prompt_tokens`
for the latest assistant reply's request) + `est_prompt_tokens` of that reply
onward, never below `est_prompt_tokens` of the whole payload (chars // 4 plus
`IMAGE_TOKEN_ESTIMATE` per image). `fragment_for_level` returns the level's
fragment (`None` ⇒ `{}`; unknown level ⇒ `ValueError`), which `_request_body`
merges over the body (fragment keys win, the cap param included; `extra_body`
last). `chat_completion` (buffered; only the
compaction task calls it) → `{content, reasoning, finish_reason,
prompt_tokens}`; `chat_completion_stream` (the send path) yields
`reasoning`/`content` events then one `done` with the assembled texts,
`stream_options.include_usage` following the endpoint's `send_include_usage`.
Reasoning channels: `choices[0].delta.reasoning_content` OR `.reasoning` (first
non-empty wins); else a LEADING `<think>…</think>` block in content —
`split_reasoning`, and `_ThinkStreamParser` for streams, which never emits a
partial tag; a later `<think>` is content. `_SSEChunks`: `data:` lines until
`[DONE]`, undecodable payloads skipped; `UpstreamRejected` on an error status,
a non-`text/event-stream` success, or zero `data:` frames — an endpoint
ignoring `stream: true` fails loudly rather than persisting an empty reply.

**Small routes.** `GET /api/models`: one entry per ENABLED `model_settings` row
— `{endpoint_id, endpoint_name, model, display_name, vision, live, reasoning}`
— one `probe_listing` per endpoint, never an error. `/api/settings`:
`SettingsIn` is the full `{color_scheme, font, text_size, default_streaming}`
(strict: an unknown key is a 422); GET answers `DEFAULT_SETTINGS` without
creating a row.
`/api/prompts`: `owner_uid IS ?` (NULL = preset) is the one predicate for every
read and write, so a preset or another user's row is a 404 on PUT/DELETE, never
a 403; `PromptIn` is name 1–`NAME_MAX_CHARS` (80) stripped, body
1–`BODY_MAX_CHARS` (32000) verbatim; `PROMPTS_PER_OWNER_MAX` (100) — create
counts and inserts in one statement (422 past it), lists `LIMIT` there. `GET`
returns `{presets, mine}`, each item `prompt_out` = `{id, name, body, shared,
updated_at}`; `POST` → 201, `DELETE` → 204.

## Backend modules: reasoning, measurement, compaction, attachments

| file | what it owns |
|---|---|
| `reasoning.py` | The per-model reasoning struct: types, the one validator, the preset catalogue, level resolution, the derived `verified` badge. |
| `wizard.py` | The seven-step configuration wizard: measures a model and PROPOSES its settings row; writes nothing. |
| `contextprobe.py` | The opt-in context-length probe: a descending needle search that proposes `context_length`; writes nothing. |
| `compaction.py` | The pure half of compaction: cutoff ladder, summary budget, summary block, the two refusal exceptions. |
| `attachments.py` | Attachment storage: byte sniffing, image transcoding, text inlining, the uid-scoped layout, the orphan janitor. |
| `limits.py` | M8.7/M8.8: the runtime upload caps — `BOUNDS` (floor and hard cap: `max_upload_mb` 1–500, `pdf_max_pages` 4–200), `ceilings(limit_bytes)` (what the container allows: a sixteenth of memory in MiB for the upload, one page per 64 MiB, within the bounds), `stored` (the `app_settings` overrides; out-of-bounds or unparsable rows ignored and logged), `effective(db, settings)` → `{limits: {key: {value, saved, default, floor, ceiling, source, clamped}}, memory: {limit_bytes, source, send_budget_bytes, max_image_bytes}}` with `value` the saved-or-default clamped to the ceiling (logged once per clamp), `in_force` (the values alone, for the upload route), `write` (null deletes). M8.10, the memory envelope: `UPLOAD_CONCURRENCY` 4 (the upload read gate's count) and `UPLOAD_READ_FACTOR` 2, `IDLE_BYTES` 100 MiB, `DECODE_ENVELOPE_BYTES` 800 MiB, `RENDER_ENVELOPE_BYTES` 320 MiB, `fixed_envelope(upload_mb)`, `send_budget(limit_bytes, upload_mb)` (the container less the envelope, floored at `SEND_BUDGET_FLOOR_BYTES` 64 MiB — the floor means "does not fit"), `envelope_fits`, `WEIGHT_FACTOR` 3; `effective` remembers the upload cap in force (`upload_mb_in_force(limit)` — unknown yet: the ceiling, the conservative answer) so the send gate reckons its budget without a database read; `main.py` primes it at startup. |
| `memory.py` | M8.8: `limit_bytes()` → `(bytes, source)`: cgroup v2 `memory.max`, else v1 `memory.limit_in_bytes`, else the SMALLER of a quarter of host `MemTotal` and the assumed 2 GiB (`"host"` — inside a container `/proc/meminfo` is the host's, and `--cgroupns=host` or a limited parent slice shows no limit of its own, so the fallback must not scale with the host), else the assumed 2 GiB (`"unknown"`); read on each call, a `docker update` applies live. M8.10: the startup warning is `limits.envelope_fits` (the memory less the fixed envelope at the upload cap in force must leave the send floor), logged by `main.py` with the numbers; otherwise an INFO line states the send budget. |
| `pdf.py` / `pdfworker.py` | PDF → page images (M8.6): `render_pages` runs `pdfworker` as a child process under `RLIMIT_AS` (512 MB), `RLIMIT_CPU` (`cpu_budget(max_pages)`: `RENDER_CPU_PER_PAGE_S` 0.3 per allowed page, at least `RENDER_CPU_SECONDS` 20 — M8.11; a 1 KB shading bomb pinned a slot for the whole minute, and a dense 200-page document needs more than 20) and a wall clock of twice that (`wall_budget`; `RENDER_TIMEOUT_S` is a test override, None by default), at most `RENDER_CONCURRENCY` (2) app-wide; the worker initialises forms (filled fields render), writes PNG per page or JPEG q85 when the PNG would pass `JPEG_THRESHOLD` (300 KB — scans and photos), and returns `RenderedPage(data, mime, extension)`; every failure but the worker's own verdicts (`encrypted`, `too_many_pages`, `unreadable`) is `PdfRefused("unreadable")`. |
| `routes/attachments.py` | `POST /api/attachments` (images, text, and PDFs via `_store_pdf`) and `GET /api/attachments/{attachment_id}`. |

### reasoning.py

A `model_settings` row carries `STRUCT_FIELDS`: `reasoning_shape` (`switch` |
`dial` | `none`), `reasoning_levels` (JSON list, in order), `reasoning_default`,
`reasoning_fragments` (JSON object level → request-body fragment) and
`resend_reasoning`. `MEASURED_FIELDS` adds `vision` (what a wizard proposal
carries); `BADGE_FIELDS` is `MEASURED_FIELDS` minus `reasoning_default`.

`validate_struct(values)` accepts wire values or a row's JSON text and returns
a frozen `ReasoningConfig` (`.wire()` → `{shape, levels, default}`; `.values()`
→ the five fields as values; `.columns()` → JSON text plus an int flag). It
raises `InvalidStruct` (a `ValueError`, so pydantic maps it to 422) when: the
shape is not in `SHAPES`; levels are empty, repeated, empty strings or longer
than `LEVEL_ID_MAX_CHARS` (64 — the id is persisted on every message row); a
`switch` is not exactly `SWITCH_LEVELS` (`("off", "on")`); a `none` has other
than one level from `on`/`off`; a `dial` has fewer than two; the default is
not a level; any level lacks an object fragment (a fragment for an unknown
level is kept); or ANY fragment sets a key in `RESERVED_FRAGMENT_KEYS`
(`model`, `messages`, `stream`, `stream_options`, `n`, `max_tokens`,
`max_completion_tokens`) because fragments are merged OVER the request body.

`PRESETS` are templates copied onto a row (no inheritance):
`switch_enable_thinking` (`chat_template_kwargs.enable_thinking`, default
`off`), `dial_reasoning_effort` (top-level `reasoning_effort` low/medium/high,
default `medium`), `dial_reasoning_effort_replay` (same, `resend_reasoning`
true), `always_on` (`none`/`["on"]`, fragment `{}`) and `no_reasoning`
(`none`/`["off"]`, `{}`). `presets_out()` is `GET /api/admin/reasoning-presets`
(`[{id, label, description, values}]`); `ALWAYS_ON` is the validated default.

`config_from_row(row)` degrades a row the validator refuses to `ALWAYS_ON`
with one warning naming the row id. `effective_level(config, stored)` →
`(level, stale)`: the stored id when it is a level, else the default (`stale`
when the stored id names a level the row no longer has). `lowest_level` is a
switch's `off`, else `levels[0]` — what compaction runs at.
`derive_verified(row, run)` → `{status, unmeasured, ran_at}` from the
`wizard_runs` row: `verified` when the run's `proposed` matches the row on
`BADGE_FIELDS` and `unmeasured` is empty, `partial` when it matches but the
list is not, `unverified` otherwise. Nothing is stored; an edit to a
capability field un-badges by construction.

### wizard.py

`run_wizard(endpoint, model, existing, *, client, request_timeout_s, on_step)`
behind `POST /api/admin/endpoints/{endpoint_id}/models/{model}/wizard`. Every
request is bounded by `REQUEST_TIMEOUT_S` (120) and every failure lands in the
report, so the route answers 200 whenever the endpoint resolves (only
`CancelledError` propagates; a bug inside a step is recorded as
`inconclusive` on that step by `_step_bug`). Result:

```
{"ran_at", "report": {"steps": [{id, status, detail, data}] × STEP_IDS,
                      "endpoint_flags": [{field, configured, measured, detail}]},
 "proposed": {STRUCT_FIELDS…, "vision"} | None,
 "unmeasured": ["reasoning" | "resend_reasoning" | "vision", …]}
```

`Status` is `pass | fail | info | skipped | inconclusive`. Each measured
condition runs twice (`_twice`: cold, then warm; a cold non-accepted sample
is final) and is judged on the warm `Sample`, whose `Outcome` is `absent`,
`present`, `saturated` (trace cut at the cap — presence, never an ordering),
`rejected`, `timed out` or `error`. Report entries carry lengths, statuses
and `excerpt`-scrubbed error lines (`DETAIL_EXCERPT_CHARS` 120); `usage` is
reduced to `USAGE_KEYS` ints by `usage_counts`. Steps, in `STEP_IDS` order:

1. `reachability` — `list_models` must list the model. `fail` on a definitive
   failure (unreachable, 4xx/503, unlisted); `inconclusive` when
   `classify_listing_failure` says nothing (timeouts, 502/504). Either stops
   the run, report only.
2. `cap` — `CAP_PROMPT` under `CAP_PROBE_TOKENS` (10) once per name in
   `CAP_PARAMS`; honoured iff `finish_reason == "length"`, demoted to
   `ignored` when a volunteered `completion_tokens` differs from 10. None
   honoured stops the run. The endpoint's `output_cap_param` is flagged when
   it is not the honoured name (also when it is neither probed name).
3. `usage` — `USAGE_PROMPT` streamed with `include_usage`; `pass` when usage
   arrives, `info` otherwise; flagged when this differs from
   `send_include_usage`.
4. `shape` — `SHAPE_PROMPT` under each of `FORMS` (plain, switch off/on, the
   `DIAL_LEVELS` effort forms — the catalogue presets' own fragments), then
   `classify_matrix`, first match wins: (1) plain absent on both repeats and
   no form present → `no_reasoning`; (2) off absent on both repeats while
   plain or any other form is present → `switch_enable_thinking` with the on
   fragment from `on`, else the first unsaturated effort level, else any
   present effort level, else plain; default `on` iff plain reasoned;
   (3) every accepted form present and low < high on both repeats with warm
   high ≥ `ORDERING_MARGIN` (1.5) × warm low → `dial_reasoning_effort` over
   the accepted levels, default the level nearest the plain length (a
   saturated pair is retried at `2 * WIZARD_OUTPUT_CAP`; still saturated →
   `dial` with `ordering: "inconclusive"`, default the highest non-saturated
   level); (4) every accepted form present, no ordering → `always_on`;
   (5) `unclassified`. A non-accepted plain request is `inconclusive`.
   Without a struct the step carries `carried_struct` (the existing row's,
   else Always on) with `reasoning` in `unmeasured`. `data.channel` records
   where the trace arrived (`inline` or a field).
5. `vision` — red and blue `IMAGE_SIZE` (256) squares with `VISION_PROMPT`
   under `_vision_fragment` of the PROPOSED struct (switch off, dial lowest,
   none's single; plain when unmeasured). `vision` iff `names_colour` holds
   for both. A `rejected` image part is `fail`; a timeout/error is `fail` with
   `vision` unmeasured.
6. `replay` — skipped without a measured shape (`resend_reasoning` carried,
   unmeasured) or for No reasoning. Under `_replay_fragment` (switch on, dial
   default, `{}`): `REPLAY_PROMPTS` as a growing history, series C
   (content-only) and R (traces replayed as `reasoning_content`), twice each.
   `replay_verdict` over turns 2–6: `dies` (C 0, R > 0 on ≥ `REPLAY_MIN_TURNS`
   turns) → true; `shrinks` (C ≥ `SHRINK_MARGIN` × R on ≥ 3 unsaturated
   turns) → false; `no effect` → false; `not measurable` → false, unmeasured.
7. `context_length` — `info`, asserted not tested; reports `room =
   context_length − max_output_tokens − upstream.CLAMP_MARGIN_TOKENS`.

Steps 3–6 send `WIZARD_OUTPUT_CAP` (1024) under step 2's honoured name and
never read an existing row's fragments. `on_step` (`ProgressCallback`) gets
`[{id, status, detail}]` of the finished steps after each one; it is
best-effort and cannot fail the run. Unattempted steps are `skipped` naming
the step the run stopped at.

### contextprobe.py

`measure_context(endpoint, model, existing, *, client, cancel, on_step,
clock)` behind `POST …/models/{model}/measure-context`, run as a task the
server owns (`routes.admin._run_context_probe`). It is never part of a
wizard run because an accepted probe is a full-window prefill; in flight it
parks under `(endpoint_id, model, PROGRESS_KEY_SUFFIX)` so
`routes.admin._claim_in_flight` refuses a concurrent wizard or probe, and
its value there is the live `{steps, current}` the GET twin serves.

`Search` descends from `PROBE_START_TOKENS` (2**20) halving to
`PROBE_FLOOR_TOKENS` (1024) until a size is accepted, then climbs: bisection
between `accepted` and `too_large` (the smallest size rejected or truncated)
where a rejection narrows from above and the climb goes on, while the next
PROCESSED reply ends it — accepted (`done`, the new proposal) or truncated
(`done`, recall ends between the two); at most `CLIMB_MAX_STEPS` (8) climb
probes or until the bracket is within `max(CLIMB_MIN_RESOLUTION, accepted //
CLIMB_RESOLUTION_DIVISOR)` (1024, 64). So a run is the first accepted
prefill plus at most one more processed reply in the climb (a descent
reply without the needle is a prefill too). `build_prompt` is
`NEEDLE_PREFIX` + a fresh `make_needle()` (8 letters), `FILLER_WORDS` to
`tokens * CHARS_PER_TOKEN` chars, then `INSTRUCTION`. Each probe streams via
`probe_stream` with `include_usage=True`, `PROBE_OUTPUT_CAP` (1024), and
`reasoning_level` = `OFF_LEVEL` when the row has it, else None, with NO time
bound of the probe's own (the shared client's connect timeout still
applies): the request runs as its own task raced against `cancel`, an
`asyncio.Event`; when it is set the request is cancelled (the stream closes,
the engine releases its slot) and the step is `cancelled`. Per-probe
`Outcome`: 4xx → `rejected` (nothing is read from the wording); a reply
containing the case-folded needle in content or trace → `accepted`; finished
without it → `truncated` (counted as too large); `finish_reason: length`
without it → `error` (stops); an httpx timeout or a 504 → `timed out`
(stops); any other failure → `error` (stops); `cancel` → `cancelled`
(stops, also recorded unsent when set between probes).

The proposal is the largest accepted probe's `prompt_tokens` (`"usage"`) or
its nominal size (`"estimate"`) — from any run that accepted a size,
including one that stopped. Result: `{proposed_context_length, source,
inconclusive, stopped_early, largest_accepted, note, steps: [{tokens,
outcome, detail, seconds, prompt_tokens}]}`; `inconclusive` when nothing was
accepted, `stopped_early` when a stop ended the search, `note` when it
stopped early (the window may be larger) or a truncation bracketed the
recall. `on_step(steps, current)` is called before each send with the size
going out and after each landing with the steps so far. The prompt and
needle stay out of the result and the logs.

### compaction.py

Principles: no message row is deleted or rewritten (the payload shrinks, the
transcript does not); the summary is a SYSTEM block, never an assistant turn
(a trace-less assistant turn kills a replaying model's reasoning); the last
two exchanges stay verbatim with their traces. `summary_block` prefixes
`SUMMARY_BLOCK_HEADER`; `system_content(system_prompt, summary)` is the ONE
system message (both joined by a blank line, either alone, None when neither
— templates disagree about a second system message). `SUMMARY_INSTRUCTION` is
the request's final user message.

`LADDER` is `(2, 1, 0)` kept exchanges. `cutoff_for(messages, kept,
current_cutoff_id)` returns the id before `U[-kept]` (the last message for
0), None when too short (`kept` 2 needs `MIN_USER_TURNS` (3) user turns, 1
needs two, 0 needs any message), before the first message, or when the seam
would not move past `current_cutoff_id`; `new_cutoff` is `cutoff_for` at
`LADDER[0]`. `Rung(kept, cutoff_id, prompt_tokens, tail_tokens)` is sized by
the route. `plan(rungs, *, room, cap, margin, context_length, system_tokens,
fits_now, has_summary)` → `Plan(kept, cutoff_id, budget, blocked, estimate)`
(`.wire()` → `{kept_exchanges, cutoff_id, blocked}`). A rung's budget is
`min(cap, context_length − prompt − margin, room − system_tokens − tail −
SUMMARY_BLOCK_OVERHEAD_TOKENS (16) − NEXT_TURN_ALLOWANCE_TOKENS (256))`; the
first rung whose budget ≥ `SUMMARY_MIN_TOKENS` (1024) wins, and a rung whose
`prompt_tokens > room` ends the search (no lower rung is consulted). `blocked`
is `too_short` / `unchanged` (no rungs, or the normal rung absent while
`fits_now`) or `no_room`; lower rungs are consulted only by necessity, never
on demand. `split_at_cutoff` → `(covered, kept)`, failing open on an unknown
id. `EmptySummary` (no content) and `TruncatedSummary` (`finish_reason:
"length"`) both write nothing: the seam cannot move back, so a truncation at
the chosen rung is a fixed point and raising `max_output_tokens` can LOWER
the budget.

### attachments.py

`sniff(data)` is phase one (cheap): `Image.open` over `IMAGE_FORMATS` only
(`PNG`, `JPEG`, `GIF`, `WEBP`, `BMP`, `TIFF`, `AVIF` — an allowlist because
EPS shells out to Ghostscript and text-encoded formats would become pixels),
then `_check_pixel_cap` against `MAX_IMAGE_PIXELS` (25 MP, `ImageTooLarge` →
413; `Image.MAX_IMAGE_PIXELS` is set to None so Pillow's tiering is not
duplicated); an image returns open for `decode_image`. Otherwise: an ISO-BMFF
`_HEIF_BRANDS` head, a `%PDF-` prefix (even when ASCII throughout), a NUL, or
invalid UTF-8 → `UnsupportedType` (415) whose message names HEIC/HEIF, PDF,
Word/Excel/PowerPoint (`PK\x03\x04` plus `word/`, `xl/`, `ppt/`), ZIP or
UTF-16 (`_UTF16_BOMS`, or NUL-interleaved text in the first
`UTF16_PROBE_BYTES`); valid UTF-8 → `Processed(kind="text", mime="text/plain",
extension="txt")` with `estimate_tokens` = `ceil(chars / CHARS_PER_TOKEN)`.
`decode_image(image, *, max_dim)` is phase two (peak ≈ `DECODE_PEAK_MULTIPLIER`
× the raw buffer): JPEG `draft` reduction, in-place `exif_transpose`,
`thumbnail` to `max_dim`, metadata dropped except palette `transparency`;
JPEG/MPO → JPEG quality 90 (non-L/RGB → RGB), everything else → PNG;
`token_estimate` is `IMAGE_TOKEN_ESTIMATE` (1024). `sniff_and_process` is
both in one call. Classification is by bytes, never extension or MIME.

Layout: `new_stored_path` → `attachments/{uid_segment(uid)}/{id}.{ext}`
(`uid_segment` is the uid when `[A-Za-z0-9._-]+` and not dot-only, else
unpadded urlsafe base64); `stored_file` raises `ValueError` outside the root;
`write_file` is temp + fsync + `os.replace`. `sanitize_filename` is
display-only (Cc/Zl/Zp and `_BIDI_CONTROLS` dropped, `FILENAME_MAX_CHARS`
255, `"file"` when empty). `inline_text_block(filename, text, *, preceding)`
fences the text with a backtick run one longer than any in `text` or
`preceding` (min 3) and `text name="…"` as the info string, so neither the
file nor an open fence in the user's message can break out. `rows_out` is the
`attachments` array on a message; `content_disposition` builds the RFC 6266
value; `read_data_url`/`read_text` (BOM dropped) run off-thread.

Janitor: `sweep_orphans` deletes rows with `message_id IS NULL` older than
`ORPHAN_TTL_S` (24 h), re-checking the predicate per DELETE, then unlinks
files after commit (`now_iso` uses fixed microseconds so the string cutoff
compares exactly). `run_janitor` sweeps at startup and every
`JANITOR_INTERVAL_S` (3600); a cancel mid-sweep waits up to
`SWEEP_WIND_DOWN_S` (2.0) via `asyncio.wait`, abandoning rather than
cancelling the sweep.

### routes/attachments.py

`POST /api/attachments` (201): multipart `file`, `endpoint_id`, `model`
(422 when missing or the file is empty; 404 unless the pair is an enabled
`model_settings` row). The body streams through `_bounded_stream` into
`MultiPartParser(max_files=1, max_fields=4)` at `cap + FORM_OVERHEAD_BYTES`;
Content-Length is refused when honestly oversize but never trusted to accept;
413 over the effective byte cap (`limits.effective`, the admin's override or the env default), 400 for a malformed body or a
`ClientDisconnect` ("upload aborted"). `sniff` runs on the default pool; an
image needs the row's `vision` (422 "This model can't see images" before any
decode) and is decoded on `_TRANSCODE_POOL` (`TRANSCODE_CONCURRENCY` 2, sized
with compose's memory limit) under `_decode_gate`, a per-uid
`asyncio.Semaphore(1)` on `app.state.decode_gates`. The estimate must fit
`context_length − (max_output_tokens + upstream.CLAMP_MARGIN_TOKENS)` (422
naming the numbers). File first, row second; an insert failure removes the
file. Returns `{id, kind, filename, mime, size, token_estimate,
context_length}`; the row stays unlinked until a send claims it.

`GET /api/attachments/{attachment_id}` filters by `user_uid` — not-yours,
missing, a path outside the root and a missing file are all 404. Images are
`Content-Disposition: inline`; text is `attachment`; every response carries
`NO_STORE_HEADERS` (`Cache-Control: private, no-store`).

## API surface

Every route requires identity (`CurrentUser`); `/api/admin/*` requires
`AdminUser` (403) instead. Isolation rule everywhere: not-found and
not-yours are the same 404, never a 403 — `owned_conversation` resolves every
`/conversations/{id}` route, `user_uid` filters the attachment GET and the
send's claim, `owner_uid IS ?` scopes the prompt routes, and the admin preset
routes read `owner_uid IS NULL` rows only. Ids are uuid4 hex; timestamps are
UTC ISO-8601. Bodyless POSTs still carry `Content-Type: application/json`.

### Identity, models, settings, prompts

| route | what it does |
|---|---|
| `GET /api/me` | `{uid, username, is_admin}` |
| `GET /api/models` | Picker source: `[{endpoint_id, endpoint_name, model, display_name, vision, live, reasoning: {shape, levels, default}}]`, one per ENABLED `model_settings` row. `live` is one `/v1/models` probe per endpoint (`probe_listing`): true when listed, false when absent or the listing failed definitively, null for every model of an inconclusive endpoint. Never an error. |
| `GET /api/settings` | `{color_scheme, font, text_size, default_streaming}`; `DEFAULT_SETTINGS` (`lavender-light`, `system`, `m`, true) when the user has no row — none is created. |
| `PUT /api/settings` | The full body, `extra="forbid"`, strict booleans, each of the three ids matching `SCHEME_ID_PATTERN` (`[a-z][a-z0-9-]{0,31}`) → 422 otherwise; upserts, returns the body. |
| `GET /api/prompts` | `{presets: [PromptOut], mine: [PromptOut]}`, each sorted by name, at most `PROMPTS_PER_OWNER_MAX` (100). `PromptOut = {id, name, body, shared, updated_at}`. |
| `POST /api/prompts` | `PromptIn {name, body}` — name 1–`NAME_MAX_CHARS` (80) after strip, body 1–`BODY_MAX_CHARS` (32000) verbatim → 201 `PromptOut`; 422 outside the bounds or at 100 own rows (count and insert in one statement). |
| `PUT /api/prompts/{id}` | Own custom → `PromptOut`; a preset or another user's row is 404. Conversations keep their snapshot. |
| `DELETE /api/prompts/{id}` | Own custom → 204; else 404. |

### Conversations

| route | what it does |
|---|---|
| `GET /api/conversations` | Own rows, `updated_at DESC`: `[{id, endpoint_id, model, title, system_prompt_name, created_at, updated_at}]`. |
| `POST /api/conversations` | `{endpoint_id, model, system_prompt?: PromptIn}` → 201, the list shape. 422 unless an ENABLED `model_settings` row exists. The pin and the snapshot (`system_prompt` + `system_prompt_name`, copied, never a reference) are immutable; title starts as `NEW_CONVERSATION_TITLE`. |
| `GET /api/conversations/{id}` | The detail (below). Reads the hub BEFORE the rows, so a generation that finishes in between shows as finished with its writes visible — never `generating: false` beside a pre-commit row (the compaction poll's race, closed with M8.9). |
| `PUT /api/conversations/{id}` | `{title}`, stripped, 1–`TITLE_MAX_CHARS` (60) → the list shape; 422 empty or over. |
| `PUT /api/conversations/{id}/draft` | `{draft: str \| null, composer_prefs?: {reasoning_level?, streaming}}` → `{draft, composer_prefs}` as stored. Draft ≤ `DRAFT_MAX_CHARS` (64000); null and `""` both clear it. Prefs are `extra="forbid"` (a `long_response` key is tolerated and dropped), `reasoning_level` unchecked against the row; omitted or null leaves stored prefs untouched. |
| `DELETE /api/conversations/{id}` | 204. `hub.wind_down` first (bounded by `WIND_DOWN_TIMEOUT_S`, 5 s), then collect linked attachments, delete the row (messages cascade) and the attachment rows, commit, THEN unlink files best-effort. |
| `GET /api/conversations/{id}/availability` | `check_availability(...).wire()`: `{available: true \| false \| null, reason}` — false with `model_disabled`, `endpoint_unreachable` or `model_not_listed`; null (inconclusive) with `probe_timeout`, `upstream_timeout` or `upstream_error`; true with null. |
| `GET /api/conversations/{id}/stream` | SSE reattach: replays every buffered event, then follows live to the terminal. 404 when nothing is generating. Closing it never affects the generation. |
| `POST /api/conversations/{id}/cancel` | 200 `{cancelled: true}` when this call aborted the task; 409 `{error: "nothing_to_cancel"}` when idle, done, settling, or already being cancelled. |
| `POST /api/conversations/{id}/undo` | `undo_last_exchange`, body `UndoIn {user_id?, reply_id?}` (what the reader confirmed): the last user message and its reply (when there is one) come out — the reply row deleted, the user row through `_return_to_draft` (attachments unlinked and their `created_at` re-stamped for the orphan janitor, the text merged above a newer draft), the title reset to `NEW_CONVERSATION_TITLE` when nothing is left — → 200 `{draft, attachment_ids, attachments: [upload shape]}`. `hub.bump` first, so a send that passed its pre-flight check before this refuses to insert (`conversation_changed`). 409 `{error: "already_generating"}` while a generation holds the conversation, 409 `{error: "stale"}` when the body names an exchange that is no longer the latest; 422 `{error: "nothing_to_undo"}` (empty, or the last row is not part of an exchange) and `{error: "behind_summary"}` (the exchange is at or before `_active_summary`'s cutoff — the ladder's lowest rung). One level, owner-scoped. |
| `POST /api/conversations/{id}/messages` | The send (below): 201 buffered JSON, or a 200 `text/event-stream`. |
| `POST /api/conversations/{id}/compact` | Compaction (below): 202 `{ok: true}` once the task is registered. |

**The detail.** The list fields plus `system_prompt` (snapshot text or
null), `draft`, `composer_prefs` (as stored; unparseable JSON degrades to
null), `vision` (the pinned row's flag, false once the row is gone),
`reasoning` (`{shape, levels, default}`, null without the row),
`reasoning_level` (the EFFECTIVE level: the stored prefs id when the row
still has it, else the row's default — `reasoning.effective_level`),
`reasoning_level_stale` (true when a stored id was overridden), `summary`
(`{text, upto_message_id, created_at}` while `_active_summary` applies —
text stored AND its cutoff message still present — else null), `context`,
`compact`, `generating`, `generating_kind` (`"send"` | `"compaction"` |
null) and, only while generating, `generating_since`
(`Generation.started_at`). `messages` is chronological: `{id, role, content,
reasoning, reasoning_enabled, reasoning_level, streamed, long_response,
prompt_tokens, created_at, attachments: [{id, kind, filename, mime,
size}]}`, attachments in upload order from ONE query
(`_conversation_attachments`).

`context` (`_context_out`, null without a settings row) is `{context_length,
max_output_tokens, reserved, measured, added_estimate, source}`. `reserved`
is `max_output_tokens + CLAMP_MARGIN_TOKENS` (256) — what every gate holds
back. `measured` (`_measured_prompt_tokens`) is the latest assistant reply's
`prompt_tokens`, null when there is none or when an active summary's
`summary_created_at` is at or after that reply. `added_estimate` is
`upstream.prompt_size(payload, measured) − (measured or 0)` over an
`estimate_only` assembly; `source` is `"usage"` or `"estimate"`.

`compact` (`_compaction_plan` → `Plan.wire()`, null without a settings row)
is `{kept_exchanges, cutoff_id, blocked}`: `blocked` null when Compact may
run, else `too_short`, `unchanged` or `no_room`. Rungs come from
`compaction.LADDER` via `cutoff_for`; each is sized by its estimate-only
request and kept tail; `fits_now` is `prompt_size(whole, measured) +
NEXT_TURN_ALLOWANCE_TOKENS <= context_length − reserved`.

**Send.** Body `MessageSend {content, attachment_ids? (≤
`MAX_ATTACHMENTS_PER_MESSAGE`, 8; duplicates collapse), reasoning_level?,
stream?}`. Checks, in order and all before anything persists: 422 empty
content without attachments; 409 `{error: "already_generating"}`; 404 when
any id is missing, another user's or already linked, and 422
`{error: "page_without_document"}` for a PDF page named without its
document (`_claimable_attachments`, M8.13); the availability probe — 409 `{error:
"model_unavailable", reason}` on a definitive False only; 422 for an image
sent to a row without `vision`; 422 naming the row's levels for a
`reasoning_level` outside them (null = `reasoning_default`); then the fit
check on the assembled history — `upstream.prompt_size(history, measured)`
must be ≤ `context_length − reserved`, else 422 `{error:
"context_overflow", estimate, room, context_length, reserved}`. The
generation then runs detached (`hub.start`) on its own connection: it
inserts the user message and claims the uploads (`_link_attachments`) in one
transaction, clears the draft, appends any `notice`, streams
`chat_completion_stream` (always streaming upstream; `stream` only picks the
response shape and is snapshotted as `streamed`), and after `begin_persist`
inserts the assistant row with `prompt_tokens` from usage, titles a first
message from the content or first filename truncated to `TITLE_MAX_CHARS`
(only while the title is still the placeholder), and bumps `updated_at`.

`stream=true` → SSE of the vocabulary below. `stream=false` → 201
`{user_message, assistant_message (+ finish_reason), notices: [{code,
detail}]}`; 200 `{cancelled: true, draft}` on cancel; 502 `{error, status,
code, detail, draft}` on `upstream_unreachable` / `upstream_timeout` /
`upstream_rejected`; 404 for `conversation_gone` (the row vanished mid-send)
and `attachment_unavailable` (the in-task claim lost a race); 409
`{error: "conversation_changed", draft}` when an Undo moved the
conversation between this send's pre-flight check and its task's insert
(the hub epoch captured at the check no longer matches — nothing persisted,
the draft Undo returned untouched); 500 otherwise.
Every failure or cancel except `conversation_gone` and `conversation_changed`
rolls back to draft through `_return_to_draft` (shared with Undo): the
user message is deleted (SET NULLing its attachment links, so the uploads
stay re-sendable, their `created_at` re-stamped) and the content is written
to `conversations.draft` — prepended when a newer draft landed mid-flight. `_upstream_failure` fields:
`detail` is generic (no upstream body is relayed), `code` is a gateway's
reason token or null; a read timeout is `upstream_timeout` (the model was
reached), a connect timeout `upstream_unreachable`.

**Compact.** No body. 409 `already_generating`; the plan against the pinned
row — 422 `{error: "nothing_to_compact"}` when blocked `too_short` /
`unchanged`, 422 `context_overflow` (with `chosen.estimate`) when
`no_room`; the availability probe (409 as the send); the plan again with
`build_request` against the probe's row. The task sends the REAL assembly
(attachments read) through `upstream.chat_completion`, non-streaming, at
`reasoning.lowest_level` with `output_cap=budget`. Empty content or
`finish_reason == "length"` is an `error` with `upstream_rejected` and
`status: 200`; nothing is written. Success writes `summary`,
`summary_upto_message_id` and `summary_created_at` in one transaction, then
emits `compacted`. No message row is touched.

### Attachments

| route | what it does |
|---|---|
| `POST /api/attachments` | `multipart/form-data` with `file`, `endpoint_id`, `model` (an ENABLED row → 404 otherwise; missing field or empty file 422). M8.11: the body is read under a per-user `_upload_slot` (Semaphore(1) per uid on `app.state.upload_slots`) inside the app-wide `_upload_gate`, and `_bounded_stream` waits at most `UPLOAD_IDLE_TIMEOUT_S` (30 s) for each chunk — a stall is `_BodyStalled` → 408 `upload stalled…`. M8.6: a PDF (`%PDF-` head, `attachments.PendingPdf`) needs `vision` (422), renders under the per-user gate and the app-wide `_render_gate` via `pdf.render_pages` (password 415, unrenderable 415, past the effective page cap — `limits.effective`, 20 by default — → 413 without quoting the count, which a header can fake), is charged `IMAGE_TOKEN_ESTIMATE` per page by the fit check, and is stored as one `document` row (the original, `application/pdf`) plus one `image` row per page (`source_id`, `page`, PNG or JPEG at `max_image_dim`) — 201 with the document's shape plus `pages: [{id, page}]`. Body counted in chunks against the effective byte cap (`limits.effective`: the admin's override or `BUNGALOW_MAX_UPLOAD_MB`) (an oversize `Content-Length` is refused unread, but acceptance counts received bytes) → 413; malformed body or client abort → 400. Bytes sniffed (`attachments.sniff`): the body is read under `_upload_gate` (`UPLOAD_CONCURRENCY` 4 app-wide, M8.8 — a body peaks at ~2× its size while read); an image needs `vision` (422), decodes on `_TRANSCODE_POOL` (`TRANSCODE_CONCURRENCY` 2) one per user at a time; `ImageTooLarge` 413; `UnsupportedType` 415. `token_estimate` must fit `context_length − (max_output_tokens + CLAMP_MARGIN_TOKENS)` → 422 naming the numbers. File written before the row; 201 `{id, kind, filename, mime, size, source_id, page, token_estimate, context_length}`. Unlinked (`message_id IS NULL`) until a send claims it. |
| `GET /api/attachments/{id}` | Stored bytes, owner only (unknown, foreign, path outside the root, missing file: all 404). Image: its mime, `Content-Disposition: inline`; text and a PDF document: `attachment`. `Cache-Control: private, no-store`. |

### Admin

| route | what it does |
|---|---|
| `GET /api/admin/endpoints` | All endpoints, creation order, via `scrub_endpoint`: `{id, name, base_url, api_key (masked: `****` + last 4), output_cap_param, send_include_usage, created_at}`. |
| `POST /api/admin/endpoints` | `EndpointCreate {name, base_url, api_key?, output_cap_param="max_tokens", send_include_usage=true}` → 201; `base_url` must parse (`httpx.URL`) → 422. |
| `GET /api/admin/endpoints/{id}` | Scrubbed fields + `reachable` + `models: [{model, status, enabled, settings, runs}]` — the union of live-listed and configured models, sorted; `status` ∈ `new` \| `ok` \| `not_listed`; `settings` is the row plus the derived `verified` badge `{status: verified \| partial \| unverified, unmeasured, ran_at}`; `runs: {wizard: {running, started_at, ran_at}, probe: {…}}`. Unreachable → `reachable=false`, still 200; rows are never auto-deleted. |
| `PUT /api/admin/endpoints/{id}` | `EndpointUpdate`: replace the fields; `api_key: null` keeps the stored key, `""` clears it. 404 unknown. |
| `DELETE /api/admin/endpoints/{id}` | 204; `model_settings`, `wizard_runs`, `context_probes` cascade. 409 while conversations reference it. |
| `PUT /api/admin/endpoints/{id}/models/{model:path}` | `ModelSettingsUpsert {enabled, context_length (required, >0), vision, max_output_tokens?, display_name?, reasoning_shape, reasoning_levels, reasoning_default, reasoning_fragments, resend_reasoning}` upsert → the settings dict with `verified`. Cap: omitted → `default_output_cap` (a quarter of the window within [`OUTPUT_CAP_DEFAULT_MIN` 1024, `OUTPUT_CAP_DEFAULT_MAX` 16384], then ≤ half, ≥ 1); explicit → 422 below `CLAMP_FLOOR_TOKENS` (16) or above `context_length // 2`. Struct validated by `reasoning.validate_struct` (422); defaults to the always-on shape. `{model:path}` because engines list `org/name` ids; an empty segment is 422. |
| `DELETE /api/admin/endpoints/{id}/models/{model:path}` | 204; 404 without a row. The model's `wizard_runs` row stays. |
| `POST …/models/{model:path}/wizard` | `run_wizard` → 200 `{ran_at, report, proposed, unmeasured}`, upserted into `wizard_runs` (a proposal-less run keeps the previous `proposed`/`unmeasured`). Never writes `model_settings`. 404 unknown endpoint, 422 empty model, 409 `{error: "already_running"}` while a wizard or probe holds the `(endpoint_id, model)` slot (`_claim_in_flight`). Slot released AFTER the store. |
| `GET …/models/{model:path}/wizard` | `{running, started_at, steps: [{id, status, detail}], run}` — finished steps while running; `run` is the stored POST shape when idle (null while running or when only a `ran_at IS NULL` placeholder exists). |
| `POST …/models/{model:path}/measure-context` | Starts `measure_context` as a task the server owns (`_run_context_probe`, its own DB connection, registered in `app.state.probe_runs`) → 202 `{running: true, started_at}`. The result `{ran_at, proposed_context_length, source, inconclusive, stopped_early, largest_accepted, note, steps}` is upserted into `context_probes` when the run lands; the slot is released AFTER the store. Same 404/422/409 as the wizard; parks under the `PROGRESS_KEY_SUFFIX` key. Never writes `model_settings`. |
| `GET …/models/{model:path}/measure-context` | `{running, started_at, progress, result}` — while running `progress` is the live `{steps, current: {tokens, since} | null}`; idle, `result` is the stored result (null when never probed) and `progress` null. |
| `POST …/models/{model:path}/measure-context/cancel` | Sets the run's cancel event → 202 `{cancelling: true}`; the run lands with the largest accepted size, `stopped_early`. 404 `{error: "not_running"}` when nothing is in flight. A POST sub-path, not a DELETE: the settings row's greedy `DELETE …/models/{model:path}` is registered first. Shutdown sets every run's event and waits `PROBE_SHUTDOWN_WAIT_S` (5 s) for the partial results to store. |
| `GET /api/admin/settings` | M8.7/M8.8: `limits.effective` — `{limits: {max_upload_mb: {value, saved, default, floor, ceiling, source: env \| admin, clamped}, pdf_max_pages: {…}}, memory: {limit_bytes, source: cgroup \| host \| unknown, send_budget_bytes, max_image_bytes}}` (the last two M8.10: what the send gate has after the envelope at the cap in force, and the most stored image bytes one send may carry). |
| `PUT /api/admin/settings` | `LimitsIn {max_upload_mb?, pdf_max_pages?}` (strict ints; null clears the override; outside the floor–hard-cap `limits.BOUNDS` or an unknown key → 422 in the model; above the container's current ceiling → 422 in the route, naming it) → the effective set; applies to the next upload. |
| `GET /api/admin/reasoning-presets` | `reasoning.presets_out()`: `[{id, label, description, values}]`, `values` the five struct fields. |
| `GET` / `POST` / `PUT {id}` / `DELETE {id}` `/api/admin/prompts` | Shared presets (`owner_uid IS NULL`): list `[PromptOut]`; `PromptIn` → 201; update → `PromptOut`; 204. An owned row is 404 on every one; 422 at `PROMPTS_PER_OWNER_MAX` presets. |

### Streaming event vocabulary

Both SSE routes (`POST …/messages` with `stream: true` and `GET …/stream`)
relay the hub's buffer verbatim (`_sse_frames`): one frame per event,
`event: <type>` then `data: <json>`, `Cache-Control: no-store`
(`SSE_HEADERS`), no `[DONE]` sentinel. The events, as `streamhub.py`
defines them:

- `{type: "reasoning", text}` / `{type: "content", text}` — deltas.
- `{type: "notice", code, detail}` — informational, before any delta:
  `IMAGES_OMITTED_NOTICE` (`code: "images_omitted"`), once per send, and
  the wait line — M8.9's `QUEUED_NOTICE` (`code: "queued"`) when the send
  waited more than `NOTICE_AFTER_S` at the send gate, and M8.14's
  `MODEL_PENDING_NOTICE` (`code: "model_pending"`) when the request has
  been out for `MODEL_PENDING_AFTER_S` (4 s) with no first event (the model
  prefilling its own long conversation, or busy with other requests —
  Bungalow's or another client's — indistinguishable from the client, so
  the sentence offers both and asserts neither; the OpenAI contract reports
  no queue position, so none is named). Each carries its own sentence
  ("Waiting to send — another large message is going out first." / "Waiting
  for the model to start. This can take a while on a long conversation, or
  when it's handling other requests."); live-only, never persisted with the
  turn; the client keeps either in `live.waiting` (`{code, detail}`, not
  `notices`), one line whose text changes when the request leaves, cleared
  by the first reply event; a buffered 201 body still carries `queued` in
  its `notices` (through `late_notices` — API-visible to a headless caller)
  and never `model_pending` (stream-only), and the CLIENT drops both at
  settle: true only while the wait lasts. While the code is `queued` the indicator
  and the composer placeholder read "Waiting to send…" instead of
  "Generating…" (`queuedAtGate`), since nothing has been sent. `_pending_noter` is the timer, cancelled at the first event and
  in the task's finally, and silent once the outcome is settling (a failure
  landing as it expires shows no line during its rollback); compaction's
  non-streamed request runs the same timer around `chat_completion`.
- `{type: "done", content, reasoning, finish_reason, prompt_tokens}` — a
  send's terminal, appended after the assistant row is committed.
- `{type: "compacted", upto_message_id, created_at, kept_exchanges}` — a
  compaction's terminal, appended after the summary commits.
- `{type: "cancelled", draft}` — appended after rollback; `draft` absent for
  a compaction.
- `{type: "error", error, status, code, detail, draft}` — `error` ∈
  `upstream_unreachable` | `upstream_timeout` | `upstream_rejected` |
  `internal` | `conversation_gone` | `attachment_unavailable` |
  `conversation_changed` | `images_over_budget` (M8.10: the budget shrank
  under a queued send — nothing persisted, `image_bytes`/`max_image_bytes`
  ride along, the buffered response is the route's own 422 shape plus
  `draft`; on a compaction the same code with no draft, and a retry takes
  the notes path). `draft` is
  absent for a compaction and on the hub's own `internal` event; `code` is
  absent on the hub's own `internal` event and on the send task's
  `internal`, `conversation_gone`, `attachment_unavailable` and
  `conversation_changed` events. `conversation_gone` skips the rollback (the
  rows are already gone); `conversation_changed` persisted nothing to roll
  back (an Undo landed inside the pre-flight window; the message is the
  client's again via `draft`).

Exactly one `done` / `compacted` / `error` / `cancelled` ends a well-formed
generation, appended only AFTER the DB holds the outcome; the hub appends a
generic `internal` error if the task dies without one. A stream that closes
without a terminal dropped mid-generation — reattach or refetch, never treat
the partial as final. `Generation.append` after `finish` raises.

### The send gate (M8.9, M8.10)

Every image and PDF page of the conversation is re-read and base64-encoded
into the request body on every send, and nothing else bounds how many such
sends run at once. `sendgate.gate` does: the route's pre-flight assembly is
the ESTIMATE-ONLY twin (no file read before admission; the fit check sees
the same shape), and `_assemble_history` reports the stored image bytes the
wire assembly will carry. M8.10: the route first refuses a conversation
whose bytes exceed `gate.max_image_bytes()` — 422 `images_over_budget
{image_bytes, max_image_bytes}`, before anything is persisted; the detail's
`context` carries the same two numbers so the composer shows the notice on
arrival. Otherwise the task calls `_admit` — `gate.acquire` of
`weight_of(bytes)` before anything is persisted (a cancel while queued
rolls nothing back but still writes the draft: `_return_to_draft` with a
None message id) — then builds the REAL assembly on its own connection
(the stored user row read back, not `new_turn` again), hands the history to
the stream generator and `del`s its own name, and releases the weight at
the FIRST event: the response is open, the body has gone, the encoder has
dropped the messages, and measured resident memory is back at idle within
two seconds of the request going out (8 × 16.8 MB: 1.7× peak, then idle
for the whole reply). The finally still releases whatever is held when the
request never opened. A wait past `NOTICE_AFTER_S` appends `QUEUED_NOTICE`
to the stream at once and, through `late_notices`, to the buffered 201
body — never through the route's `notices` list, whose loop would emit it
twice. Compaction takes the same gate through the same `_admit`:
`_compaction_plan` returns the chosen rung's assembly kwargs and its image
bytes; over `max_image_bytes` the task assembles with `vision=False` (the
images as the omission notes, weight zero — so the way out of an
over-budget conversation always runs); the `compact` task admits,
connects, assembles, hands the messages over (`handover.pop()`, so its
frame keeps no reference through the summary's generation), requests, and
releases in its finally — the non-streamed call returns only when the
summary is done, so its weight is held that long.

### What goes into context

`_assemble_history` builds the upstream `messages` twice since M8.9: the
estimate-only twin on the request connection before anything persists (the
fit check reads it; no file is opened), and the real one inside the
generation task, on its own connection, after the send gate admits it (the
stored user row read back). Both are built in this order:

1. At most ONE `system` message: `compaction.system_content(system_prompt,
   summary)` — the snapshot text, then a blank line and
   `compaction.summary_block` (`SUMMARY_BLOCK_HEADER` + newline + summary)
   when a summary applies; either alone; none when neither. One message
   because chat templates disagree about a second; never an assistant turn.
2. The stored turns after the active summary's cutoff
   (`compaction.split_at_cutoff`) — every message up to and including
   `summary_upto_message_id` is omitted, never deleted. Without a placeable
   summary the whole history goes out again. `until_message_id` truncates
   the kept turns (the summarization request only).
3. The new turn with its claimed uploads.

Each turn (`_history_message`): assistant turns and attachment-free user
turns are plain strings. A text attachment is inlined after the content
(`attachments.inline_text_block`, fenced past any backtick run in the text
so far). Images turn the content into parts — a `text` part (omitted when
empty) then one `image_url` data URL per image — unless the row lacks
`vision` NOW: each image becomes `IMAGE_OMITTED_NOTE` in the text (a PDF's
pages: one `PDF_OMITTED_NOTE` for the document, its pages silent), nothing
is read, and the send reports it once. A `document` row is never sent. A stored file that has gone missing
becomes `[Attached file: <filename> — no longer available]` in the text with
a metadata-only warning, so one lost upload never blocks later turns.
Attachments are re-sent on every later turn (the API is stateless). Stored
`reasoning` is stripped, except on a row with `resend_reasoning`, where each
assistant turn's trace rides as `reasoning_content` verbatim — and the kept
tail after a summary keeps its traces the same way.

The fit check reckons the payload as `upstream.prompt_size(history,
measured)`: the latest reply's measured `prompt_tokens` (the engine's count
of everything before it) plus `est_prompt_tokens` of the reply and what
follows, never below the whole-payload estimate; without a usable
measurement, the whole estimate. `est_prompt_tokens` is text and
`reasoning_content` at `chars // 4` plus `IMAGE_TOKEN_ESTIMATE` (1024) per
image part. It must fit `context_length − (max_output_tokens +
CLAMP_MARGIN_TOKENS)` — the same reservation the meter's `reserved`, the
upload gate and the compaction plan use, so an admitted send carries its
whole cap to the clamp (`size=estimate`). The detail's `estimate_only`
assembly builds the same shape without reading any file: an image part with
an empty URL counts the same, and a text attachment is charged its stored
`token_estimate` as `CHARS_PER_TOKEN` filler characters each.

## Database and migrations

One SQLite file, `bungalow.db` under the data dir (`db_path` in
`bungalow/db.py`). `connect` opens every connection with the invariants each
query relies on: `PRAGMA journal_mode=WAL`, `PRAGMA foreign_keys=ON`, rows as
`aiosqlite.Row`. `get_db` is the FastAPI dependency (`DbConnection`): one
connection per request, closed when the request ends; routes commit
explicitly, and an unhandled exception drops uncommitted work.

### Schema (`PRAGMA user_version` = 12)

The uid-keying rule: every per-user row keys on `users.uid`
(`conversations.user_uid`, `attachments.user_uid`, `prompts.owner_uid`,
`user_settings.uid`) and no FK to `users` carries an `ON DELETE` clause, so
removing a user is an explicit delete of each dependent table, never a
cascade. Timestamps are TEXT; JSON columns are TEXT.

- `users` — `uid` PK, `username`, `is_seen_admin` (default 0), `last_seen`.
- `endpoints` — `id` PK, `name`, `base_url`, `api_key` (nullable),
  `output_cap_param` (default `'max_tokens'`), `send_include_usage`
  (default 1), `created_at`.
- `model_settings` — `id` PK, `endpoint_id` → `endpoints(id)` ON DELETE
  CASCADE, `model`, `enabled` (default 0), `context_length`, `vision`
  (default 0), `max_output_tokens` (default 4096; the single output cap),
  `display_name`, and the reasoning struct: `reasoning_shape` (default
  `'none'`), `reasoning_levels` (JSON array of level ids, default `'["on"]'`),
  `reasoning_default` (default `'on'`), `reasoning_fragments` (JSON object
  level → request-body fragment, default `'{"on":{}}'`), `resend_reasoning`
  (default 0). The defaults are the "Always on" preset, which is what a bare
  insert means because `ADD COLUMN ... NOT NULL` needs one.
  `UNIQUE(endpoint_id, model)`.
- `conversations` — `id` PK, `user_uid` → `users(uid)`, `endpoint_id` →
  `endpoints(id)` (no cascade: an endpoint with conversations cannot be
  deleted), `model`, `title`, `created_at`, `updated_at`; `draft` (NULL =
  none); `composer_prefs` (JSON `{reasoning_level?, streaming}`, NULL = never
  saved; a stored `long_response` key is ignored); `system_prompt` +
  `system_prompt_name` (the TEXT snapshot, not a library reference, so a
  library edit never changes what an existing conversation sends; NULL = no
  prompt); `summary`, `summary_upto_message_id` → `messages(id)` ON DELETE
  SET NULL, `summary_created_at` (compaction: the payload omits everything
  up to and including the seam message; SET NULL because a summary whose
  seam is gone stops applying while the conversation survives). Index
  `idx_conversations_user(user_uid, updated_at)`.
- `messages` — `id` PK, `conversation_id` → `conversations(id)` ON DELETE
  CASCADE, `role`, `content`, `created_at`; `reasoning` (stored separately,
  never concatenated into `content`); the toggle snapshots
  `reasoning_enabled`, `streamed`, `long_response` (default 0; display
  state of what produced the row, not defaults — `long_response` is never
  written again); `reasoning_level` (the resolved level id, NULL = row
  predating the column); `prompt_tokens` (the engine's `usage.prompt_tokens`,
  NULL whenever usage never arrived). Index
  `idx_messages_conversation(conversation_id, created_at)`.
- `attachments` — `id` PK, `message_id` → `messages(id)` ON DELETE SET NULL
  (NULL between upload and send: uploads happen first, the send links them),
  `user_uid` → `users(uid)`, `kind` CHECK IN (`'image'`, `'text'`, `'document'` since 011),
  `filename` (display only), `mime`, `size`, `stored_path` (relative to the
  data dir, server-named), `token_estimate` (nullable), `created_at`. Index
  `idx_attachments_message(message_id)`. SET NULL, not CASCADE, because a
  rollback-to-draft deletes the user message and must leave its attachments
  for the client to re-send; `bungalow.attachments.sweep_orphans` is the
  backstop for rows never re-linked, and a conversation delete removes its
  attachment rows explicitly.
  M8.6: `kind` ∈ image | text | document; `source_id` → the document row a
  page belongs to (ON DELETE SET NULL), `page` its 1-based number; both null
  for anything else.
- `app_settings` — `key` PK, `value` (text; parsed by `bungalow.limits`),
  `updated_at`. M8.7: the admin's overrides of the upload caps; no row means
  the environment's default.
- `prompts` — `id` PK, `owner_uid` → `users(uid)` (NULL = shared preset,
  admin-managed; a value = that user's own), `name`, `body`, `created_at`,
  `updated_at`. Index `idx_prompts_owner(owner_uid, name)`.
- `user_settings` — `uid` PK → `users(uid)`, `color_scheme` (default
  `'lavender-light'`), `font` (default `'system'`), `text_size` (default
  `'m'`), `default_streaming` (default 1), `updated_at`. No row means these
  defaults; only a PUT creates one. The three ids share one shape rule
  server-side; membership is the client's.
- `wizard_runs` — `endpoint_id` → `endpoints(id)` ON DELETE CASCADE,
  `model`, `ran_at` (nullable), `report` (JSON, NOT NULL), `proposed` (JSON,
  NULL = no proposal; the verified badge is derived from it at read time and
  stored nowhere), `unmeasured` (JSON array, default `'[]'`).
  `UNIQUE(endpoint_id, model)`. No FK to `model_settings`: a run measures the
  model, and row-less models are included.
- `context_probes` — `endpoint_id` → `endpoints(id)` ON DELETE CASCADE,
  `model`, `ran_at`, `result` (JSON). `UNIQUE(endpoint_id, model)`; a re-run
  replaces the row. Nothing here touches `model_settings`.

### Migration runner

`run_migrations(path, migrations_dir)` runs at startup. Its contract:

- Files are `bungalow/migrations/NNN_name.sql`, globbed as `[0-9]*.sql`,
  sorted by filename; the number is the integer before the first `_`.
- Before touching SQLite the process takes an exclusive OS flock on
  `<db>.migrate-lock` (blocking, in `asyncio.to_thread`). `busy_timeout`
  alone cannot carry concurrent startups because SQLite skips the busy
  handler on some lock paths (the exclusive lock for switching INTO WAL mode
  among them). The flock releases on process death.
- The migrator connection sets `busy_timeout=5000` and WAL, then per file:
  `BEGIN IMMEDIATE`, read `PRAGMA user_version`, skip when
  `number <= version`, else execute every statement, `PRAGMA user_version =
  number`, commit. Any exception rolls back, so a failed file leaves the
  version untouched and re-runs after the fix.
- `_split_statements` splits on `;` using `sqlite3.complete_statement`
  (literals and comments are understood) and executes one statement at a
  time; `executescript()` is never used because it would COMMIT the
  migration transaction first. The trailing-statement rule: text left after
  the last `;` that does not complete on its own (an unterminated literal, a
  trigger body without END) raises `RuntimeError` naming the file before the
  version bump; trailing comments complete as a no-op and are executed as
  such. The runner appends a `;` when the script lacks one.
- The database is user data: it is never recreated, and no schema change
  ships without its migration. Migrations are plain statements only; a TEMP
  table inside one file is fine (006 uses one).

### Migrations

| file | what it does |
|---|---|
| `001_initial.sql` | `users`, `endpoints`, `model_settings`, `conversations`, `messages`, `idx_conversations_user`, `idx_messages_conversation`. |
| `002_streaming_reasoning_drafts.sql` | Adds `conversations.draft`; `messages.reasoning`, `reasoning_enabled`, `streamed`, `long_response`; `reasoning_on_json`/`reasoning_off_json` on `endpoints` (default `'{}'`) and on `model_settings` (NULL = inherit). All four fragment columns are dropped by 006. |
| `003_composer_prefs.sql` | Adds `conversations.composer_prefs`. |
| `004_attachments.sql` | Creates `attachments`, `idx_attachments_message`, and the partial index `idx_attachments_orphans` (dropped by 005). |
| `005_prompts_settings.sql` | Adds `conversations.system_prompt`, `system_prompt_name`; creates `prompts` + `idx_prompts_owner` and `user_settings`; `DROP INDEX IF EXISTS idx_attachments_orphans` (the planner never picks it for the janitor's scan without `sqlite_stat1`, so it is a write cost for nothing). |
| `006_reasoning_config.sql` | Adds the five-column reasoning struct to `model_settings` and creates `wizard_runs`. Maps every existing row from its effective fragment pair (`COALESCE(model override, endpoint)` per column; anything not a JSON object reads as `'{}'`, `json_valid` guarding every JSON call so one bad fragment cannot block boot), first match wins: an `enable_thinking` key (top-level or under `chat_template_kwargs`) in either fragment → `reasoning_shape` `'switch'`, levels `["off","on"]`, default `off`, fragments `chat_template_kwargs.enable_thinking` false/true; else a `reasoning_effort` key → `'dial'`, levels `["low","medium","high"]`, default the ON fragment's level when it is one of those, else `medium`, fragments `reasoning_effort` per level; else `'none'` with `{"on": {}}`; `resend_reasoning` = 0. Inserts one `wizard_runs` row per mapped model with `report = {"migrated_from": {on, off, source, mapped_to}}` (`mapped_to` one of `switch_enable_thinking`, `dial_reasoning_effort`, `always_on`), `ran_at` and `proposed` NULL. Rewrites `composer_prefs`: non-object values become NULL; on switch rows `reasoning` true/false becomes `reasoning_level` `on`/`off`; every row then loses the `reasoning` key. Drops the four fragment columns and `user_settings.default_reasoning`; adds `messages.reasoning_level`. |
| `007_usage_compaction.sql` | Adds `messages.prompt_tokens` and `conversations.summary`, `summary_upto_message_id` (SET NULL), `summary_created_at`. No data rewrite. |
| `008_one_output_cap.sql` | Rewrites `model_settings.max_output_tokens = MAX(1, MIN(context_length / 2, MAX(max_output_tokens, MIN(extended_max_output_tokens, context_length / 4))))` — the standard cap stays as chosen, the extended cap joins bounded to a quarter of the window, the larger wins, bounded to half the window, floored at 1. Clamps rather than rejects because a migration that refuses to run is worse than a row an admin can re-edit; no 1024 floor, since that is `OUTPUT_CAP_DEFAULT_MIN` for `default_output_cap` on new rows, not a reason to raise a cap set on purpose. Drops `model_settings.extended_max_output_tokens` and `user_settings.default_long_response`; `messages.long_response` stays as history. |
| `009_context_probes.sql` | Creates `context_probes`. |
| `010_text_settings.sql` | Adds `user_settings.font` and `text_size` with the defaults, so existing rows read unchanged. |
| `011_pdf_pages.sql` | Rebuilds `attachments` (a CHECK cannot be widened in place): `kind` gains `document`, plus `source_id` (→ `attachments(id)` ON DELETE SET NULL) and `page`; rows copied verbatim, `idx_attachments_message` recreated, `idx_attachments_source` added. |
| `012_app_settings.sql` | Creates `app_settings (key PK, value, updated_at)`: the admin overrides `bungalow.limits` reads. |

`tests/test_runs_persist.py` asserts `user_version` reads 12 after a full run.

## Frontend: shell, routing, settings and the new-chat page

Vite 5 + Svelte 5 + TypeScript; a plain SPA, no SvelteKit. `index.html`
holds `<div id="app">`, links `/favicon.svg`, and loads a blocking
`<script src="/prepaint.js">` in `<head>` — external, not inline, because
the CSP is `script-src 'self'` with no inline allowance. `main.ts` mounts
`App` and imports the three stylesheets in order: `tokens.css`, `forms.css`,
`bw.css`. The dev server proxies `/api` to `127.0.0.1:8080`.

The URL is the view. `router.ts` is a pure path ↔ `Route` mapping; `App`
owns the History API wiring (`pushState`, `popstate`, the reload restore).
The server answers every non-API path with `index.html`, so a deep link
parses on a cold load. `Admin.svelte` and `AdminEndpoint.svelte` are loaded
by dynamic `import()` (`loadAdmin`, `loadAdminEndpoint`) inside `{#await}`
blocks, so Vite emits them (with `adminModels` and `WizardReport`) as a
chunk non-admin users never download; the server's 403 remains the gate.

| file | what it owns |
|---|---|
| `src/main.ts` | mounts `App`; imports the three global stylesheets |
| `src/App.svelte` | the shell: sidebar, top bar, view switch, history wiring, focus |
| `src/lib/router.ts` | `Route`/`AdminPanel`, `parse`/`build`, `plainLeftClick` |
| `src/lib/api.ts` | the typed client, every wire type, `ApiError`, the CSRF headers |
| `src/lib/theme.ts` | the `SCHEMES` registry, `applyScheme`, the pre-paint hint key |
| `src/lib/text.ts` | the `FONTS` and `TEXT_SIZES` registries, `applyFont`/`applyTextSize`, their hint keys |
| `src/styles/fonts.css` | `--font-body`/`--font-mono`, the size steps, every `@font-face`, one rule per face (`data-font` and `.font-<id>`) |
| `src/styles/tokens.css` | one token block per scheme; the default on `:root` |
| `src/styles/bw.css` | the monochrome layer for `bw` and `bw-dark` |
| `public/prepaint.js` | sets `data-scheme` / `data-font` / `data-size` / `data-sidebar` on `<html>` before paint |
| `public/fonts/` | the self-hosted faces (ten woff2 files: eight body/code families — Mali as two static weights, the rest one file each — plus `NotoSansMath-Regular`), each family's OFL text beside it; a file downloads only once an element uses its family |
| `public/favicon.svg` | the brand mark; tab icon and inlined sidebar mark alike |
| `src/lib/toggles.ts` | user settings sync, toggle mirror, uid-scoped storage helpers |
| `src/lib/sidebarState.ts` | the desktop collapse: scoped key, unscoped hint, `DRAWER_QUERY` |
| `src/lib/Sidebar.svelte` | brand, New, grouped conversation list, gear; drawer and rail |
| `src/lib/Settings.svelte` | `/settings`: appearance, own prompts, defaults, admin link |
| `src/lib/PromptEditor.svelte` | the one prompt form (Settings and Admin) |
| `src/lib/NewChat.svelte` | `/`: model picker, prompt picker, draft, first send |
| `src/lib/format.ts` | `describeApiError`, `promptExcerpt`, `sortByName`, `isPlainObject` |
| `src/lib/time.ts` | UTC parsing, clock-skew estimate, day separators |
| `src/lib/copy.ts` | clipboard outcome, code-block copy buttons |
| `src/lib/Icon.svelte` | inline SVG icons: `paperclip`, `file`, `close`, `download` |
| `src/styles/forms.css` | the `.forms`-scoped form vocabulary |

### App.svelte

`View` is `Route` with the chat variant widened by `pendingSend`,
`pendingAttachments` and `pendingReasoningLevel` — the first message of a
just-created conversation, handed to `ChatView` to send on mount.
`init()` fetches `api.me()`, `api.models()` and `api.conversations.list()`
together, then calls `loadSettings()` (so the scheme syncs on every route,
`/admin` included) and `loadCollapsed()`. Headings: New chat, Conversation
or Not found, Settings, Admin, Endpoint; an open chat shows `RenameTitle`
plus a model chip and a `▸ system_prompt_name` chip (hidden below 760px).

`apply(route, mode)` is the single place view and URL change together:

- Navigating to where the app already is (`sameRoute`) keeps the current
  view object, because a rebuilt one would flip `ChatView`'s pending props
  to nothing mid-init without remounting it (`{#key view.id}` is unchanged).
- A panel change on the endpoint route (`panelOf`/`samePanel`) replaces the
  view so the page's `panel` prop updates, but is not a view change: no
  remount, no focus move.
- An admin route for a non-admin becomes `{kind: "new"}` with `replace`.
- A user-driven navigation that changed the view (`push` and popstate, not
  `replace`, not the initial resolve) focuses the top bar (`tabindex="-1"`,
  no ring) so keyboard and screen-reader users are not left on the link.
- `navigate(path, mode = "push")` is exported and passed to the pages;
  an unparseable path is `/`.

`notFoundId` is explicit state: a chat id absent from the loaded list gets
one list refetch (`verifyExists`), and only then the not-found page; a later
sidebar refresh cannot turn an open conversation into not-found.
`guardFileDrag` cancels window-level file `dragover`/`drop` the composer did
not accept, so a stray drop cannot navigate the tab away. `toggleSidebar`
flips `drawerOpen` below `DRAWER_QUERY` and `sidebarCollapsed` above it
(writing the scoped key and the hint); `sidebarTouched` lets a flip made
before `loadCollapsed()` lands win over it. `oncreated(conversation,
pendingSend, pendingAttachmentIds, pendingReasoningLevel)` prepends the row
and pushes `/c/<id>`.

### router.ts

`Route` is `new` | `chat {id}` | `settings` | `admin` | `admin-endpoint
{id, panel?}`; `AdminPanel` is `{kind: "wizard" | "probe"; model}`. Paths:
`/`, `/c/<id>`, `/settings`, `/admin`, `/admin/endpoints/<id>`, and
`/admin/endpoints/<id>/wizard/<model>` or `…/probe/<model>`. The panel
suffix is part of the endpoint route, not a route: `sameRoute` compares
kind and id only, so Back closes the panel instead of leaving the page.
`parse` ignores query and hash, tolerates one trailing slash, and returns
`null` for empty segments or malformed percent-encoding; `build`
percent-encodes ids so any id round-trips. `plainLeftClick(event)` is the
one rule for every in-app `<a href>`: an unmodified primary click routes
in-app, anything else is left to the browser (a new tab via the fallback).

### api.ts

`request(path, init)` sets `Content-Type: application/json` on every
non-GET (bodyless DELETEs included) — the CSRF middleware requires it —
feeds each response's `Date` header to `time.noteServerDate`, throws
`ApiError(status, detail, body)` on a non-2xx (`detail` is the JSON
`detail` or the statusText; `body` the whole parsed error, `null` when
non-JSON), and returns `undefined` on 204. `api.attachments.upload`
bypasses `request()`: a `FormData` body with no hand-set Content-Type
(setting it drops the boundary) and the `UPLOAD_HEADER`
`X-Bungalow-Upload: 1` as its CSRF gate. `streamRequest` adds `Accept:
text/event-stream` and yields `parseSSE`; pre-stream HTTP failures throw at
the first iteration. Type guards: `isSendCancelled`, `isContextOverflow`
(a 422 whose detail is `context_overflow` with four finite numbers).

Surface: `api.me`, `api.models`, `api.conversations.{list, create, get,
rename, remove, availability, cancel, compact}`, `api.attachments.{upload,
text}`, `api.prompts.{list, create, update, remove}`,
`api.settings.{get, put}` (`put` takes `{keepalive}`), `api.admin.prompts`,
`api.admin.endpoints.{list, get, create, update, remove, upsertModel,
removeModel}`, `api.admin.{reasoningPresets, wizard, wizardProgress,
measureContext, probeState, cancelProbe}`; plus `sendMessage` (overloaded: an SSE
generator when `stream: true`, JSON otherwise), `reattachStream`,
`saveDraft` and `attachmentUrl`. Wire types live here and mirror the route
docstrings in `bungalow/routes/`: `Me`, `ReasoningConfig`, `ModelOption`
(`live: boolean | null`), `Conversation`, `ConversationDetail`,
`SystemPromptSnapshot`, `Attachment`, `UploadResult`, `Message`,
`ComposerPrefs` (wire key `streaming`; the client's `Toggles` says
`stream`), `ContextInfo`, `ConversationSummary`, `CompactPlan`, `Prompt`,
`PromptList`, `UserSettings` (`{color_scheme, default_streaming}`, PUT is
the full shape, one more key is a 422), the admin structs, `Availability`,
`ContextOverflowDetail`, `Notice`, `SendResult`, `SendCancelled`,
`SendOpts` and the `StreamEvent` union.

### theme.ts, tokens.css, bw.css, text.ts, fonts.css, prepaint.js, favicon.svg

`SCHEMES` holds ten complete schemes; there is no light/dark switch, each
entry carries `dark` (for `--scheme`), a `group` and a `swatch {bg, accent,
fg}`. `SCHEME_GROUPS` orders the Settings groups: `light` (Lavender Light,
Paper, Tide, Rose), `dark` (Lavender Dark, Slate, Ember, Forest) and
`contrast` (Black & White, B&W Inverted). `DEFAULT_SCHEME_ID` is
`lavender-light`, whose tokens live on `:root`; every other scheme is a
`[data-scheme="<id>"]` block, so `applyScheme(id)` sets or removes the
attribute on `<html>` and writes the hint. The server validates only the
id's shape (`^[a-z][a-z0-9-]{0,31}$`); `resolveScheme` maps anything not
registered to the default.

Each block carries all 14 tokens: `--scheme`, `--bg`, `--bg-elev`,
`--bg-hover`, `--fg`, `--fg-dim`, `--accent`, `--accent-text`,
`--accent-tint`, `--border`, `--on-accent`, `--danger`, `--danger-tint`,
`--logo-body`; `--logo-eye` is set once on `:root` as `var(--bg-elev)`.
Components style against tokens only. Contrast is computed, not recorded:
`theme.test.ts` checks nine text pairs (`--fg`/`--fg-dim`/`--accent-text`/
`--danger` on `--bg`, `--fg` on the elevated, hover and tint surfaces,
`--on-accent` on `--accent`) at ≥ 4.5:1 for every scheme, and that
`--logo-body` differs from `--accent` outside the monochrome pair. Adding a
scheme is one block here plus one `SCHEMES` entry.

`bw` and `bw-dark` use only `#000000` and `#ffffff`, so everything the other
schemes say with a grey is said by `bw.css`: lighter weight and size for the
dim-text classes, inset `--fg` outlines for hover/selection/tints, disabled
controls dashed and dithered (masked through a 2 px checkerboard, so the
half-tone is pure `--fg`/`--bg` pixels), spinners with a transparent top edge
(both ring colours are `--fg` here, so the cutout is what shows rotation),
no shadows, hatched backdrops, solid/striped/hollow meter bands, a focus
ring held off by a `--bg` gap, a static shimmer, and the selected Text
card (face or size) inverted to `--fg` on `--bg`, since an outline over a
card that already has a 2 px border says nothing.
Every rule is `html:is([data-scheme="bw"], [data-scheme="bw-dark"]) …`,
written in `var(--fg)`/`var(--bg)` so one file serves both orientations
and no literal colour appears.

`prepaint.js` reads `bungalow.scheme` and, when it passes the shape rule and
is not the default id, sets `data-scheme`; it reads `bungalow.sidebar` and,
when it is `collapsed`, sets `data-sidebar="collapsed"`. Both hints are
UNSCOPED — the two exceptions to the uid rule below — because the script
runs before any fetch can name the uid and neither value is user content;
on a shared browser the previous user's colours and width show for one
paint, then the user's own choice (the server row for the scheme, the
uid-scoped key for the sidebar) replaces them and rewrites the hints. The
key names are duplicated in the script (plain JS); `theme.test.ts` and
`sidebarState.test.ts` pin that they agree.

`text.ts` and `fonts.css` (M8.5) repeat the scheme's pattern for the body
face and the text size. `FONTS` is ten faces — `system` (the default,
the `system-ui` stack), `system-serif`, and eight self-hosted OFL
families: Inter, Lexend, Source Serif 4, Mali, Delius, Playwrite US Modern,
Marck Script, JetBrains Mono (Delius, Playwrite and Marck Script ship one
weight and Mali two; the browser synthesises a missing bold) — and `TEXT_SIZES` four steps, `s`/`m`/`l`/`xl`
at 87.5/100/112.5/125 % of the browser default. `applyFont` and
`applyTextSize` set `data-font`/`data-size` on `<html>` (absent for the
default) and write the unscoped hints `bungalow.font`/`bungalow.size`,
which `prepaint.js` reads with the same shape rule; `toggles.ts` applies
all three ids together after `/api/me` and on a Settings save. In
`fonts.css`, `:root` sets `--font-body` (the system stack) and
`--font-mono` (JetBrains Mono, then the system monospace stack; `code`,
`pre`, `kbd`, `samp` and the admin's monospace fields use it, so code keeps
one face under every body face); each non-default face is one rule for
`html[data-font="<id>"]` AND `.font-<id>`, the class letting a Settings
sample show the face without an inline style (the CSP forbids those). A
`@font-face` fetches nothing until an element uses the family, so a chat
page downloads the chosen face and, at its first code block, the code face
— nothing else; the Settings page, whose samples use every face, fetches
them all once. The two scripts carry `size-adjust` so their body size
matches the sans faces. Every `font-size` in the app is `rem`
(`text.test.ts` fails on a `px` one), which is what makes the root step
scale all text and nothing else — the `px` breakpoints and widths stay.

`favicon.svg` fills are `var(--accent, #8f60c4)` (roof and antenna),
`var(--logo-body, #ff4fb8)` (body) and `var(--logo-eye, #ffffff)` (eyes).
Inlined, the mark follows the scheme; loaded as the tab icon it paints the
fallbacks, which are the default scheme's `--accent` and `--logo-body`
(`theme.test.ts` pins them to the `:root` tokens). No `--` may appear
inside an SVG comment: XML forbids it and the file silently stops decoding
as an image.

### toggles.ts and sidebarState.ts

Every `bungalow.*` localStorage key is uid-scoped as `${base}.${uid}`,
because a shared browser behind one SSO gate serves several users from one
origin. The uid comes from a memoized `api.me()` (`storageUid`); a failed
call is not cached, and until it succeeds reads return nothing and writes
are dropped rather than falling back to an unscoped key. An older unscoped
key is migrate-read once and removed. Scoped keys: `bungalow.toggleDefaults`
(`KEY`), `bungalow.settingsReconciled` (`RECONCILED_KEY`),
`bungalow.sidebarCollapsed` (`SIDEBAR_KEY`), and NewChat's
`bungalow.lastModel` and `bungalow.newChatDraft`. `readScopedItem`,
`writeScopedItem` (null removes) and `scopedUid` are the helpers.

The colour scheme, body face, text size and the streaming default are
server state (`GET`/`PUT /api/settings`); the mirror seeds first paint and
is the fallback offline. `loadSettings()` is the boot sync: one memoized
GET after `/api/me` that applies the row's three appearance ids, refreshes
the mirror, and resolves
to the row as it stands (server echo plus `localEdits`); `currentSettings()`
is the synchronous read of the same row. `saveToggles` (a composer flip)
mirrors at once and PUTs the full row debounced by `FLUSH_MS` (500 ms), on a
`putChain` so two PUTs cannot land out of order; a flip still pending at
`pagehide` or `visibilitychange`→hidden is flushed with `keepalive`.
`saveSettings` (the Settings page) applies and PUTs at once and rejects on
failure. `reconcileMirror` promotes a pre-existing mirror that differs from
`DEFAULT_TOGGLES` to the server once, only while the server still reports
the defaults, then writes the reconciled marker. `Toggles` is `{stream}`;
`togglesToPrefs`/`prefsToToggles` translate to the `composer_prefs` wire
shape (`streaming`, optional nullable `reasoning_level`). The reasoning
level is never a user default here: it is composer state seeded from the
model's `ReasoningConfig.default`.

`sidebarState.ts` keeps the desktop collapse per device, never as a server
column. `initialCollapsed()` reads the attribute prepaint set, so the aside
is created with `class:rail` already right and no transition fires;
`applySidebarHint` writes attribute and hint together; `loadCollapsed()`
returns `null` when identity cannot be resolved (the caller keeps what it
has), else whether the scoped key is `"1"`; `saveCollapsed` writes `"1"` or
removes the key. `DRAWER_QUERY` (`(max-width: 760px)`) is shared with
`Sidebar` and `App` and must match the CSS breakpoints.

### Sidebar.svelte

Props: `conversations`, `activeId`, `username`, `open`, `collapsed`,
`onselect`, `onnew`, `onsettings`, `ondelete`. Rows, brand and gear are real
anchors (row hrefs from `build`; the brand `/`, the gear `/settings`)
routed by `plainLeftClick`. The list is grouped Today / Yesterday / Earlier
on `parseTimestamp(updated_at)`. Two independent layouts from one
`matchMedia(DRAWER_QUERY)`:

- Drawer (below the breakpoint): `offCanvas = drawerLayout && !open` puts
  `inert` and `aria-hidden` on the aside, because the `translateX` hide
  leaves Delete buttons tab-reachable. A `visibility: hidden` fallback rides
  the closed state for build targets without `inert`, delayed 0.2 s so the
  slide-out shows, with `.sidebar:not(.open) .delete` pinned hidden because
  a descendant re-declaring visibility rejoins the tab order.
- Rail (desktop and `collapsed`): `rail = !drawerLayout && collapsed` puts
  the `hidden` attribute on the list, wordmark, New label and username —
  `display: none`, never a transform — and narrows the aside from 17rem to
  3.25rem; the brand link gains an `aria-label` while its text is hidden.

The brand mark is `public/favicon.svg` imported `?raw` by relative path,
with its `<title>` and comments stripped, rendered by `{@html}` so the
`var()` fills reach it; `aria-hidden`, since the adjacent text names the
app.

### Settings.svelte and PromptEditor.svelte

Settings seeds from `currentSettings()` after `loadSettings()`; when the
server cannot be asked it shows `togglesToSettings(loadToggles(),
currentScheme())` with a notice. Every `persist(patch)` PUTs the live row
plus the one changed field, so a composer flip made earlier in the session
rides along rather than being reverted. Appearance renders one `radiogroup`
per `SCHEME_GROUPS` entry; swatches are SVG with presentation attributes
(the CSP allows no `style` attributes). My prompts lists
`api.prompts.list().mine` (`sortByName`, `promptExcerpt`) and keys
`PromptEditor` on `editing.id`. Defaults is the `default_streaming`
checkbox. The Admin link renders for `me.is_admin` only.

`PromptEditor` takes `prompt: {name, body} | null` (null = create),
`onsave(name, body)` (may be async; a rejection shows inline via
`describeApiError`) and `oncancel`. `NAME_MAX` 80 (after trim) and
`BODY_MAX` 32000 mirror the server's 422 rules. Fields seed once, untracked,
so a parent must `{#key}` it on the row edited. The preview is the exact
text in a `<pre>`: a system prompt goes upstream verbatim.

### NewChat.svelte

Props: `models` (the shell's boot list), `isAdmin`, `oncreated`, optional
`navigate`. The picker shows enabled AND live models only; `listing` holds
the latest list plus a per-model `shown` map keyed `${endpoint_id}::${model}`
(`keyOf`), refetched on mount and on `visibilitychange`→visible. A `live:
null` keeps the model's previous state (shown on first sight), so an
inconclusive probe cannot make a healthy model vanish. Preselect is the
stored `LAST_MODEL_KEY` when still live, else the first live model; a
user's choice is never overridden while still offered. Empty states: admin
gets a `/admin` link, others "ask your admin".

The prompt `<select>` (`Choice`: `""`, `custom`, `preset:<id>`, `mine:<id>`)
feeds an editable preview shown once a choice is made; editing a library
row's text forks it into a one-off custom (`forkedFrom` marks it "edited")
and never writes the library. `resolvePrompt()` yields the
`SystemPromptSnapshot` the create pins (whitespace-only custom = none) or an
error naming the field, using `PROMPT_NAME_MAX` 80 and `PROMPT_BODY_MAX`
32000. The prompt choice is not remembered; `LEGACY_LAST_PROMPT_KEY` is
cleared on restore. `reasoningLevel` is re-seeded from the picked option's
`reasoning.default` whenever `reasoningSeedKey` changes.

The draft is localStorage-only (`NEW_DRAFT_KEY`, debounced 300 ms, written
only after `storageLoaded`); attachments are not persisted. Switching to a
model without `vision` drops uploaded images (`partitionForModel`, with a
notice). `send()` saves a "Save to my prompts" custom via
`api.prompts.create` BEFORE `api.conversations.create` (a refused save
creates nothing; once saved, the picker moves onto the saved row, so a
refused create retries against that row rather than saving a second copy),
then writes `LAST_MODEL_KEY`, clears the draft and calls
`oncreated(conversation, content, attachmentIds, level)` with
`level = resolveLevel(...)`.

### format.ts, time.ts, copy.ts, Icon.svelte, forms.css

`describeApiError(cause, what)`: a server string detail verbatim, a
pydantic 422 flattened to `field: message`, else `(HTTP <status>)`, else
"network error". `sortByName` sorts in code-unit order (SQLite's BINARY
collation) so a client-added row sits where a reload puts it.

`parseTimestamp` treats an offset-less ISO string as UTC. `noteServerDate`
records server `Date` minus client clock; `serverNow()` applies it (compare
`generating_since` against this, not `Date.now()`). `dayKey`,
`isSameLocalDay` and `separatorLabel(iso, now)` group by the viewer's local
day.

`copyText` resolves to `"copied"` or `"unavailable"` (no `execCommand`
fallback); `COPIED_MS` 1500; `COPY_LABEL`; `attachCodeCopyButtons(root)`
appends one `.copy-code` button inside each `<pre>` (never wraps it — the
node is Svelte-owned `{@html}` output) with no text node, its label being
CSS and `aria-label`; `codeTextOf(pre)` drops marked's trailing newline.

`Icon` renders stroked `currentColor` paths, 1em square, `aria-hidden`,
with `data-icon` for tests. `forms.css` is scoped under `.forms` (a class
each page root carries: Settings, PromptEditor, Admin, AdminEndpoint, the
not-found page) so the chat's own buttons keep their looks: `.primary`,
`.secondary`, `.danger`, `.small`, labels and `label.check`, inputs,
`.hint`, `.error`, `.field-error`, the `.fields` card. A component's rule
of equal specificity is emitted later and wins.

## Frontend: the conversation view

`ChatView.svelte` owns one open conversation: the history, the live turn,
the composer and every notice around it. Everything below it is either a
pure module (no DOM, no fetch, unit-testable) or a small component with one
job. The wire types (`ConversationDetail`, `Message`, `StreamEvent`,
`UploadResult`, `ApiError`) come from `api.ts`.

| file | what it owns |
| --- | --- |
| `ChatView.svelte` | history, the streaming relay and reattach, terminal events and resync, Cancel, the availability banner, the compaction seam, turn navigation, the elapsed clock |
| `Composer.svelte` | textarea, Streaming toggle, the reasoning control, attachment chips and uploads, Send/Cancel |
| `reasoningControl.ts` | pure rules for the reasoning control and the meta-line label |
| `Reasoning.svelte` | the collapsed reasoning strip above a reply |
| `attachments.ts` | accept lists, caps, formatting, upload-error text, file extraction, the `.md` name check behind the viewer's switch, `groupAttachments` (a PDF's pages under its document) |
| `AttachmentList.svelte` | the attachments of one user message, with metadata; a PDF as a card with its page strip |
| `PdfViewer.svelte` | the one-page PDF viewer: arrows, readout, page-as-link, Download PDF |
| `sendFailure.ts` | failed send / `error` frame → notice text and availability reason |
| `sse.ts` | `parseSSE`: bytes → `StreamEvent` |
| `blocks.ts` | block segmentation for the streaming render; `openFenceTail` |
| `morph.ts` | positional in-place DOM patch of sanitized HTML |
| `markdown.ts` / `Markdown.svelte` | `renderMarkdown` (marked + DOMPurify) and its two render paths |
| `StreamCode.svelte` | the append-only `<pre><code>` for an open fence |
| `contextMeter.ts` / `ContextMeter.svelte` | figures, bands, Compact's disabled reason and confirmation |
| `Dialog.svelte` | the one modal shell (native `<dialog>` + `showModal()`) |
| `SummaryDialog.svelte`, `SystemPromptViewer.svelte`, `TextAttachmentViewer.svelte` | the three read-only viewers |
| `RenameTitle.svelte` | inline rename of the title in the header |

### ChatView

Props: `id`, `pendingSend` (a new chat's first message, sent on mount),
`pendingAttachments` (its upload ids, metadata-less), `pendingReasoningLevel`
(the level the new-chat composer showed; the fresh row has no
`composer_prefs`), `onupdated` (the parent refreshes the list).

**History.** Every refetch of the detail goes through `applyDetail`
(init, `done`, the cancelled/error resync, the reattach miss), so `vision`,
`reasoning`, `context`, `summary`, `compact` and `generating_kind` cannot go
stale on one path. `init` seeds the toggles from `composer_prefs` over the
stored defaults and marks them saved, so opening never writes prefs; the
reasoning level seeds from the detail's effective `reasoning_level` (or
`pendingReasoningLevel`), and `reasoning_level_stale` shows
`staleLevelNotice` once. The draft is restored only when nothing is pending.

**The live turn.** `Live` holds `reasoning`, `reasoningLive`,
`reasoningStarted`, `reasoningShown`, `notices`, `content`, `closed` and
`tail`. `closed` blocks are frozen — pushed once, keyed by index, never
mutated — so a selection in finished text survives chunks; only `tail`
re-renders. `consume(gen, sentContent, renderContent)` drives one stream to
an `Outcome`: `"done"`, `"error"`, `"cancelled"`, or `"closed"` (the
transport ended without a terminal). `renderContent=false` is the
Streaming-OFF presentation: reasoning buffers and the strip appears whole,
collapsed, at the first `content` frame; content frames are not rendered and
the text arrives with `done`'s refetch. `reasoningShown` is sticky within a
generation, so a `reasoning` frame after the reveal appends instead of
tearing the strip down.

**Send.** `sendContent` snapshots `{reasoning_level, stream}` as the composer
shows them (`SendSnapshot`), clears the draft and `lastSavedDraft`, moves the
composer's uploads into `pendingShown` and ids-only stubs into
`pendingStubs`, then either streams (`sendMessage` with `stream: true`) or
calls `sendBuffered`. Streaming ON: a transport failure before any event is a
send failure (rollback); after one (`sawStreamEvent`) the generation lives on
server-side and `watchLive` follows it. Streaming OFF: the HTTP response is
buffered JSON, but the generation streams server-side either way, so a
follower loop of `reattachStream` runs beside the request (retry naps of
500 ms for four attempts, then 2500 ms); whichever side reaches a terminal
first settles the UI and the other's result is discarded.

**Reattach.** A detail with `generating: true` (possibly started on another
device) enters `watchLive(null, toggles.stream)` — the conversation's
restored Streaming preference decides the presentation, as the send's toggle
did (the server does not carry the in-flight generation's choice; `streamed`
is snapshotted on the row only when it lands); a compaction in flight
(`generating_kind`) always renders, its events not being a reply:
`reattachStream` replays buffered events
from the start, then live ones; a close without a terminal retries after
1000 ms, a thrown transport error after 2500 ms, and any `ApiError`
(typically a 404: it finished between requests) goes to `refreshAfterMiss`,
which reads the
outcome — persisted reply or rolled-back `draft` — from the DB. Reattached
content renders live: the sender's presentation toggle is unknowable
mid-flight.

**Terminals and resync.** `done` → `finalizeDone` refetches the detail and
re-renders the persisted reply as one document (healing any segmentation
divergence); if that refetch fails, local `local-user-*` / `local-assistant-*`
rows keep the result visible until reload. `finish_reason` is not a column,
so `finishReasons` and the "Cut off at the maximum response length" footer
are session-local, as are `turnNotices` (the `notice` frames' `detail`, or
`SendResult.notices`). `cancelled` → `applyCancelled` and `error` →
`handleErrorEvent` both refill the composer (the rolled-back draft, in front
of anything typed since) and then `resyncMessages`, because a client that
loaded mid-generation holds the in-flight user message as a sent row that the
rollback just deleted server-side. `compacted` → `finalizeCompacted`.

**Abort.** Every stream gets an `AbortController` (`activeAbort`), aborted on
unmount and after each `consume`, because a queued `gen.return()` cannot run
while the generator awaits an idle `reader.read()` — only the abort closes
the socket, and parked connections hit the browser's per-origin cap and hang
every API call. The resulting AbortError under `disposed` is teardown, never
a transport drop. A disconnect never stops the generation; Cancel does.

**Cancel.** `cancel` POSTs `api.conversations.cancel`; success is only the
request landing, and the button reads "Cancelling…" until the `cancelled`
terminal (event, buffered `SendCancelled`, or inferred from a rolled-back
draft in `refreshAfterMiss`). A 409 or network failure re-arms the button.

**Attachments in flight.** A rollback (`cancelled`, `error`, pre-stream
failure, a rolled-back draft found on refetch) returns them through
`restoreAttachments`: uploads with metadata go back into the composer,
ids-only stubs become `carriedStubs` — chips beside the composer, sent with
the next message, passed as `reservedSlots` so the cap stays honest. The one
exception: a pre-stream 404 on a send that carried attachment ids, or the
`attachment_unavailable` error frame, drops them (`dropPendingAttachments`)
because restoring a dead id would loop the user into the same refusal.

**Send failures.** A 409 that is not `model_unavailable` means a generation
is already in flight from another device: attach to it. `isContextOverflow`
→ `overflowNotice` with a Compact action, never a raw error.
`isReasoningLevelRejection` (an admin reclassified the model under the open
conversation) → `resyncMessages` plus `reclassifiedNotice`, because only a
refetch re-renders the control on the new shape. Otherwise
`describeSendError` names it and `unavailableReasonFromSendError` may set the
banner directly (an immediate re-probe could clear it).

**Availability.** `check` is one probe at a time; only a definitive answer
(`available !== null`) changes the banner or the composer. A null answer or a
failed probe request sets `probeInconclusive`: nothing was observed about the
endpoint, so nothing moves, but the poll continues. The `$effect` re-checks
every `30_000` ms while unavailable or inconclusive and the tab is visible,
and on returning to the tab. The banner distinguishes `model_disabled`,
`model_not_listed` (may need to be started) and endpoint unreachable; Retry
reads "Checking…" while `checking` and is hidden for `model_disabled`. A
completed send or compaction is proof of availability.

**Compaction.** `compact` (offered only when `compactBlocked` is null) calls
`api.conversations.compact`, sets `generatingKind = "compaction"` — the same
indicator and timer read "Compacting…" — and follows the stream with
`watchLive`. 409 `already_generating` → `anchorToInFlight` then follow; a
`context_overflow` 422 is a plain alert (Compact is the action, so offering it
again would loop); any other 422 → `NOTHING_TO_COMPACT_NOTICE` and a resync.
`compactFromNotice` asks `compactConfirmText`'s question as a native
`confirm()` first, since the overflow notice is where a lower rung is
likeliest. The seam (`✂ compacted here`, `role="separator"`) renders after
the message whose id is `summary.upto_message_id`; "view summary" mounts
`SummaryDialog`.

**Drafts.** One debounced (1000 ms) `saveDraft` PUT carries the text and
`togglesToPrefs(toggles, reasoningLevel)`; paused while generating because
the send owns the draft column then. `flushDraft` runs on unmount and on
`visibilitychange` → hidden (keepalive), never in the effect teardown.

**Navigation and clocks.** `atBottom` pins the follow, and changes only on
the reader's account. Three signals: an upward wheel or a single-finger
touch move of more than 4 px (`onWheel`, `onTouchMove`) detaches at once,
synchronously — before the browser has dispatched the scroll event, so a
chunk landing in between cannot pull the view back — provided the
transcript overflows at all (`canScroll`; a gesture on a short one can never
produce the scroll event that would re-attach); `onScroll` detaches on a
scrollTop decrease of more than 1 px that does not end at the bottom, and
re-attaches within `PIN_PX` (48) of it — but decides nothing on an event
where the content height went DOWN or the viewport height changed, since the
browser's clamp of `scrollTop` there (the live reply's node leaving at
landing; a notice dismissed, the composer autosizing, a phone keyboard
closing) is not a gesture; and `jumpTurn` upward detaches itself. The
follow runs from a `ResizeObserver` on the message column
(`onColumnResize` → `follow`: visible growth only — hidden reasoning while
Streaming is off resizes nothing; a transcript that stops overflowing
re-attaches; the geometry baseline `noteScroll` compares against is
refreshed on every resize), never from reactive state; without
`ResizeObserver` (jsdom) there is no follow. Scrolled away, the cluster
offers ▲/▼ between `.user-msg` boundaries (`jumpTurn`,
the pending bubble counts) and ⤓ `jumpToLatest`; Alt+↑/↓ mirror them outside
editable elements. The elapsed `mm:ss` uses the server's clock on both sides:
`generatingSince` is the detail's `generating_since` on open/reattach or
`serverNow()` for a fresh send, and the tick is `serverNow()` too, so the
device's skew cancels. Tap-to-reveal (`onTranscriptClick`, touch/pen only)
shows `messageMeta`; the per-message copy button copies the raw markdown.

**Undo (M8.2).** `undoTarget` names the latest exchange — the last user
message and its reply, or a reply-less last user message — when nothing is
in flight, the model is available and the exchange sits after the summary's
cutoff (the server refuses the same way). Its button is a `.tool.undo`
beside Copy on that reply, or a `.user-tools` row beside the bubble (never
inside it — the bubble is the message). `undoLast` asks once with the
native confirm (the wording adds "placed above the draft you have typed"
when the composer is not empty), posts `api.conversations.undoLast` with
the exchange's ids, then refills the composer: the returned attachments —
the upload's own shape, accounting included — as chips, as many as
`MAX_ATTACHMENTS` leaves room for (the rest stay unlinked on the server and
the notice says so), the text merged above a typed draft the way
`applyCancelled` merges, `UNDONE_NOTICE` in the cancel notice slot,
`resyncMessages`. A 409 `stale` (another device sent meanwhile) shows
`UNDO_STALE_NOTICE` and refetches, nothing undone; `already_generating`
reads `UNDO_BUSY_NOTICE`; anything else lands in `sendError` as "Undo
failed (HTTP N)" or "Undo failed: network error".

### Composer and its helpers

`Composer.svelte` binds `value`, `toggles` (`{stream}` only), `attachments`
and `reasoningLevel`; takes `reasoning`, `uploadTarget`, `vision`,
`reservedSlots`, `disabled`, `busy`, `cancelling`, `onsend`, `oncancel`.
While `busy` the textarea and toggles wait, and Send morphs into Cancel when
`oncancel` is given. Enter inserts a newline; Ctrl+Enter or Cmd+Enter sends
(never mid-IME-composition), so on a phone the button is the only send. A user flip of Streaming calls `saveToggles` (the
account default); a programmatic restore of another conversation's prefs
must not, hence no `$effect`. The reasoning level is per-model state: never
mirrored to localStorage nor PUT to `/api/settings`. `sendable` requires no
upload in flight and text or a ready attachment — carried stubs are not
chips here, so an attachment-only re-send of a stub needs a word typed.

Uploads: picker, paste and drop all feed `addFiles`; each pick uploads at
once (`api.attachments.upload`, one `AbortController` per pick) against
`uploadTarget`; a change of target (keyed on `endpoint_id::model`) aborts
in-flight uploads. `slotsLeft(ready, inFlight, reserved)` refuses a pick past
`MAX_ATTACHMENTS` (8, the server's cap) with an inline failed chip rather
than a request. Removing a ready chip only forgets the id; the server's
janitor deletes the unlinked file. `acceptList(vision)` is a picker hint:
`image/*` generically (so iOS converts HEIC to JPEG on the way out), never a
filter — the server sniffs bytes and its 422 lands on the chip via
`describeUploadError` (server detail verbatim when `ApiError.body` is
non-null, a per-status generic line otherwise). `isLargeForContext`: a text
upload over half `context_length`. `partitionForModel` keeps text everywhere,
images only with vision. `isFileDrag` tells file drags from text/link drags.

`reasoningControl.ts`: `controlFor(config)` — `switch` → checkbox over
`SWITCH_OFF`/`SWITCH_ON`, `dial` → select over `levels` in order, `none` or
null → no control. `resolveLevel(config, level)` returns the level when the
row still has it, else `config.default` — the server's own stale-level rule.
`reasoningMetaLabel`: `reasoning: <level>` for switch/dial rows, nothing on
a `none` row, `reasoning on` for a null-level row with `reasoning_enabled`.

`Reasoning.svelte`: collapsed by default, never persisted; controlled by
`open` + `ontoggle` when the parent passes them (ChatView keeps
`liveReasoningOpen` for the streaming reply and `reasoningOpen[id]` per
persisted row, and hands the live value to the landed row's id on every
landing path — `finalizeDone`, its local fallback, `refreshAfterMiss` —
via `carryReasoningOpen`, which then resets it so the next reply's strip
starts collapsed; so landing does not close a strip the reader opened),
uncontrolled otherwise; `live` adds
the shimmer and a per-second elapsed timer from `startedAt`, and renders the
body through Markdown's live (morph) path so a code block inside the trace
keeps its node — and its horizontal scroll — across chunks.

`AttachmentList.svelte`: images as bounded thumbnails linking to
`attachmentUrl(id)` in a new tab; text chips open `TextAttachmentViewer`;
a PDF (M8.6) is a card — chip with the page count, a strip of its first
four pages, `+N more` — whose every part opens `PdfViewer` at that page.
`groupAttachments` gathers a document's pages by `source_id` (or from an
upload shape's `pages` before the refetch) so no page is listed twice; a
page whose document row is gone stays a plain thumbnail. `PdfViewer` shows
one page fit to the dialog with previous/next (buttons and arrow keys,
disabled at the ends), a "Page n of N" readout, the page as a new-tab link
to its own image, and Download PDF for the original; no page is fetched
ahead — one request per page shown. On a wide screen the stage keeps a
viewport-sized height whatever the page's aspect (M8.13: a landscape page
after a portrait one shrank the dialog and re-centred it, so a second
click at the old Next position hit the backdrop and closed it). The
composer shows a PDF as one chip (first page as its thumbnail, page count,
tokens) and a send names the document id alone — the server links the
pages with it; a page id without its document is refused (422
`page_without_document`, M8.13).
`filename` is the sanitized display name; nothing here exposes a path.

`sendFailure.ts`: the 502 body and the stream's `error` frame share
`{error, status, code}`. `reasonFromUpstreamFailure` flips the banner only on
definitive failures — `upstream_unreachable`, or `upstream_rejected` with 404
(→ `endpoint_unreachable`) or 503 (→ `model_not_listed` when `code` is
`model_not_running`, else `endpoint_unreachable`). `upstream_timeout`, 504
and 502 are `reachedButSlow`: worded `REACHED_BUT_SLOW`, no flip. A 409
`model_unavailable` reason outside `DEFINITIVE_REASONS` reads as the
endpoint. `describeSendError` relays server-authored string details for 502,
404 and 422 only; `formatTokenCount` is `contextMeter.formatK`.

### The stream and the incremental markdown pipeline

`sse.ts` — `parseSSE(ReadableStream)` yields `StreamEvent`s: standard
framing, `data:` lines JSON-parsed, other fields ignored, CRLF and LF both
accepted, a streaming `TextDecoder` because chunks split UTF-8 and lines
alike. `EVENT_TYPES` is the closed vocabulary — `reasoning`, `content`,
`notice`, `done`, `compacted`, `error`, `cancelled`; malformed JSON and
unknown types are skipped, not fatal, so a new server event needs an entry.
No `[DONE]` sentinel: a terminal event ends the turn; a close without one
means the connection dropped and the caller reattaches. Breaking the
for-await closes the connection; the server-side generation keeps running.

`blocks.ts` — `segmentBlocks` lets `marked.lexer` decide boundaries (fences,
lists and tables never split mid-construct); the tail starts at the last
non-`space` token, and a trailing blank-line `space` stays in the tail so a
list continues through it. Boundaries are anchored by locating each token's
`raw` in the source, never by summing lengths: the lexer consumes text it
emits no token for (link-reference definitions). Lossless invariant, per
call: `closed.join("") + tail` equals the source with line endings normalized
to LF (`normalizeNewlines` at both entry points, append-stable across a
split `\r\n`). `advanceSegments(prev, source)` accepts new closed blocks only
when the fresh lex agrees exactly with the frozen prefix; otherwise
everything past it stays in the tail — frozen wins over pretty, and `done`'s
re-render heals it. `openFenceTail(tail)` returns `{lang, code}` for an open
fence once its opener line is complete and until a closer arrives; `code`
grows only by appending while the fence is open.

`morph.ts` — `morph(container, html)` parses `html` via a `<template>` and
walks old and new children by position: text nodes update `data`, same-tag
same-namespace elements sync attributes and recurse (a `<template>` through
its `.content`), anything else is replaced. Null-namespace attributes go
through `setAttribute`/`removeAttribute` (`setAttributeNS(null, "xml:space")`
throws `NamespaceError`); the NS calls stay for namespaced ones. `html` is
always `renderMarkdown()` output — this module adds no sanitization and must
never be handed raw model text.

The live path caps what it re-parses (M8.12): a tail past 16,000 chars
(`LIVE_RENDER_MAX_CHARS`, `Markdown.svelte`), or one whose last render took
more than `LIVE_RENDER_BUDGET_MS` (80 — a length cap alone does not bound
marked's quadratic shapes; `slowTailFrom` resets when the tail restarts
shorter), is shown as escaped text in `pre.plain-text` until the block
closes and renders once in a static segment — one block that never closes
was O(n²) across the deltas (30 KB of open math froze the tab for eleven
seconds).

`markdown.ts` — `renderMarkdown` is the single sanitization boundary:
`marked.parse` (`gfm: true`) then `DOMPurify.sanitize` with `FORBID_TAGS`
(form controls, `style`, `details`, `summary`) and `FORBID_ATTR` (`style`,
`hidden`). Forms and CSS are forbidden because DOMPurify's defaults keep
enough for model output to render a password form or a fixed overlay;
`hidden` because it keeps text out of view yet in `textContent`, which the
code-copy button reads, and a closed `<details>` because it does the same
through the UA stylesheet (the elements go, their text stays). MathML from
the math extension passes the default profile untouched; Temml's few
inline styles (display blocks, `\color`, `\boxed`, align widths) are
stripped like any other — Temml's own stylesheet makes `.tml-display`
a block, `math.css` restores the box (remapped to `.tml-boxed` in
`math.ts`) and sets `position: relative` on every `<math>` so a positioned
descendant (`.tml-cancel`, from Temml or from raw MathML) stays inside its
formula; colour and widths are lost.
An `uponSanitizeAttribute` hook adds two rules: `class` survives only on
MathML elements and on the renderer's own markers (`language-*`,
`math-src`), because Temml's stylesheet has unscoped classes that model
HTML could otherwise claim (`.tml-cancel` is an absolutely positioned
rectangle); and MathML sizes are capped at 20 em EFFECTIVE (M8.12: a
length is converted by its unit — em, ex, px, pt, %, cm … — an unlisted
unit or a non-number dropped rather than guessed, then multiplied by the
scale the element sits at: every surviving `mathsize` from the root down,
the element's own included, and 1/0.71 per negative cumulative
`scriptlevel` — signed levels add, unsigned set — with the level itself
bounded to ±3; `ancestorScale` reads what the parents still carry, since
DOMPurify sanitises them first. The earlier bare-number cap let `49em`
through, and a per-attribute cap let 20 em × 20 em × three nested -3
levels reach two hundred thousand pixels) — Temml caps its own output at
20 em (`maxSize`), raw MathML in a reply reaches the hook directly.
`renderMarkdown` also refuses to parse a source with more than
`MARKDOWN_MAX_DELIMITERS` (4,000) emphasis/link characters outside code
(`tooManyDelimiters`) and shows it as text (`plainHtml`, `pre.plain-text`)
on every path — marked's emphasis and link scans are quadratic in
unmatched openers (32 KB of `*a ` took thirty seconds once). Containment (M8.12): `.md` scrolls sideways
(`overflow-x: auto`), so a wide inline formula — raw MathML or a long
`$…$` — scrolls inside its message like a display block or a code block
instead of widening the transcript.

`math.ts` — the marked extension for TeX math, registered once on the
shared instance (`markdown.ts` and `blocks.ts` both import it, so the
renderer and the segmenter lex alike) plus the lazy loader. Block level:
`$$…$$` or `\[…\]` at a line start, one token however many blank lines it
spans; inline: `\(…\)`, `$$…$$` (display), `$…$` under pandoc's rule
(opener not followed by whitespace, closer not preceded by it nor followed
by a digit — nor, M8.12, by a letter: `$HOME/$PATH`, `$foo-$bar` and
`$A,$B` are prose; no backtick inside). `render` returns Temml's MathML
when `mathEngine.render` is set and the TeX parses, else the delimited
source escaped in `.math-src` — with a `title` saying to reload when
`mathEngine.failed` (M8.12: the browser memoises a failed dynamic import
for the page's life, so `loadMath`'s retry cannot fetch again). `loadMath` imports `temml`, its stylesheet and
`math.css` (whose `@font-face` fetches `public/fonts/NotoSansMath-Regular.woff2`
on the first formula painted) and installs the engine; `ensureMath(source)`
is `Markdown.svelte`'s hook, a no-op without a delimiter (`hasMath`).
`mathEngine.svelte.ts` holds the engine as `$state`, so every render that
read it re-evaluates when it lands — the swap from source text to MathML
needs no source change and no second fetch.

`Markdown.svelte` — an effect calls `ensureMath(source)`; `live=false` is
the `{@html}` render plus
`attachCodeCopyButtons` on each `<pre>`; `live=true` morphs each new render
into the same bound div, so a `<pre>` or `<table>` nested in a list item or
blockquote keeps its node — and the user's in-progress scroll gesture —
across chunks. The `<code>` child is the horizontal scroller, not the `<pre>`,
so the absolutely positioned copy button stays put. ChatView routes an
open-fence tail to `StreamCode.svelte` (text appended into one long-lived
`<code>` via `createTextNode`; a non-append change resets `textContent`),
and any other tail to `Markdown` in live mode.

### Context meter

`contextMeter.ts` types the detail's `context` structurally as
`MeterContext` (`context_length`, `max_output_tokens`, `reserved`,
`measured`, `added_estimate`, `source`) and its `compact` as
`MeterCompactPlan` (`kept_exchanges`, `blocked`). `meterFigures`: `used =
(measured ?? 0) + added_estimate + ceil(draftChars/4) + attachment tokens`,
`room = context_length − reserved` clamped at 0 — the server's own
reservation, the same line the send gate refuses on, so the meter and the
gate cannot disagree. `meterBand`: red when `room <= 0` or `used > room`
(the next turn would not fit), amber from `AMBER_FRACTION` (0.8) of room.
`meterLabel` is the rounded total against the room with the unit named
(`12.4k / 127k tokens`); `meterTitle` leads with the model's count and names
each estimated part — the latest reply (`replyEstimate`, the server's
`added_estimate`), the draft, attachments waiting in the composer — then
the exact total, or says no count has been reported yet. `compactDisabledReason({generating, compacting,
unavailable, plan})` returns a `COMPACT_BLOCKED` text — local states first,
then the plan's `too_short` / `unchanged` / `no_room`; a null plan reads as
unavailable — or null when Compact may run. The server re-plans on the
request, so a stale plan can still meet its 422. `compactConfirmText(plan)`
is the extra question for `kept_exchanges` of 1 or 0; `RED_ADVICE` is
appended to the red title.

`ContextMeter.svelte` renders the bar (`role="progressbar"`), the label, and
a light-dismissed `…` menu whose first line is the title and whose one item
is "Compact older messages" — disabled with the reason shown, never hidden.
With a `confirmText` the first click arms the item ("Compact anyway"); the
`armed` state resets whenever `plan` changes under an open menu.

### Dialogs, viewers, rename

`Dialog.svelte` is a native `<dialog>` opened with `showModal()` (top layer,
Escape, focus trap and inertness from the platform; jsdom gets the `open`
attribute). Props `name` (a class and the title id's prefix, e.g.
`#summary-title`), `title`, `onclose`, `children`, optional `actions` in the
header. Closed by Escape, a click on the dialog element itself (the
backdrop) or Close; the parent mounts to open and unmounts on `onclose`. No
URL: Back closes the page. Full-screen at or below 760 px. The header
wraps (M8.13): at 320 px and the largest text size the actions and Close
drop under the title as one group instead of squeezing it to "p2…".

`SummaryDialog` shows `summary.text` verbatim with its `created_at` and the
caveat that images above the seam are no longer sent. `SystemPromptViewer`
shows `body` in a `<pre>`, not markdown: byte-for-byte what goes upstream;
its module export `systemPromptLabel(name)` is the header button's label too.
`TextAttachmentViewer` fetches `api.attachments.text(id)` on mount and
renders it as text in a `<pre>`, never HTML — except a name
`isMarkdownName` accepts (`.md`/`.markdown`, any case), which opens
rendered through `Markdown.svelte`'s static path (the reply sanitizer
profile, copy buttons on fences) with a Rendered/Source pair of
`aria-pressed` chips on the size row; the choice (`chosen`, null until
pressed) lasts for one open, a file past `MARKDOWN_RENDER_MAX_CHARS`
(200,000 characters) opens as Source instead, and Source is the same
`<pre>`. `filename`/
`size` are null for an id-only stub, whose fetch refuses an image as the
error state and whose unknown name gets no switch; the Download link
(`attachmentUrl(id)`) lives in the header.

`RenameTitle.svelte`: click the title or pencil → an input; Enter and blur
commit, Escape cancels, empty or unchanged cancels. `editing` clears before
`onsave` so the blur after Enter's unmount is a no-op; a keyboard-ended edit
refocuses the title button after `tick`.

## Frontend: the admin pages

Both pages check `me.is_admin` only to avoid rendering a page whose every
call would 403; the server enforces. They and their helpers are imported by
nothing else, so they ship in the lazily loaded admin chunk.

| file | what it owns |
|---|---|
| `web/src/lib/Admin.svelte` | `/admin`: the endpoint list, the create form, the Uploads limits (M8.7: the two caps with their env defaults, Save PUTs only the keys the admin edited to a new value — M8.13: a clamped saved 100 shown as 64 stays 100 on file until the admin types otherwise, and a no-op Save says "Nothing changed." with no stale "Saved" beside it —, Use default sends null), the shared prompt presets. |
| `web/src/lib/AdminEndpoint.svelte` | `/admin/endpoints/<id>`: the endpoint form, the models table, the model form with its reasoning editor, the wizard and probe run slots, the one non-modal panel. |
| `web/src/lib/adminModels.ts` | The pure helpers behind both (no DOM, no fetch): merge, forms, validation mirror, badges, proposal fill, report and probe wording. |
| `web/src/lib/WizardReport.svelte` | The wizard's running state, report and proposal, inside the panel. |
| `web/src/lib/Panel.svelte` | The non-modal `<dialog>` shell. |
| `web/src/lib/CapParamChips.svelte` | The cap-parameter name chips under both pages' free-text field. |
| `web/src/lib/runViews.ts` | Which landed runs this browser has shown (localStorage). |

### Admin.svelte

`api.admin.endpoints.list()` fills the list first; each row's status then
comes from its own `api.admin.endpoints.get(id)` (`loadDetail`) because that
GET probes the endpoint, and the list must not wait on it. The row reads
"Checking…" / "Could not load" / `endpointSummary(detail)`. Create posts
`endpointPayload(form, "create")` after `validateEndpointForm` and navigates
to the new endpoint's page; usage, models and reasoning live there.

Presets are `api.admin.prompts` rows edited through `PromptEditor`, which
seeds its fields once at mount — so the editor is wrapped in
`{#key editing.id}`: Edit on a second preset while one is open must remount
it, or Save writes the first preset's text over the second.

### AdminEndpoint.svelte

Props: `me`, `navigate(path, mode?: "push" | "replace")`, `endpointId`,
`panel: AdminPanel | null` (App parses it from the URL). `load(id)` runs
from an effect keyed on `loadedId`, i.e. only when the id changes — the
parent replaces the view object on a panel change too, and reloading then
would wipe the run slots the panel was just opened for.

Endpoint form: `endpointFormFrom(detail)` starts with an empty `api_key`
(the stored mask is the placeholder) and `clear_api_key`;
`endpointPayload(form, "update")` sends `null` to keep, `""` to clear.
Delete goes through `api.admin.endpoints.remove`; a 409 means conversations
still pin one of its models.

Models table: `detail.models` is the server's merge; after
`api.admin.endpoints.upsertModel` / `removeModel` the table is recomputed
with `withSettings` / `withoutSettings` rather than re-fetched (a GET
re-probes the endpoint). "Re-check" (`refresh`) does re-fetch and calls
`restoreRuns`. Each row shows `badgeFor(row.status)`,
`reasoningSummary(row.settings)`, `verifiedBadge(row.settings?.verified)`,
and its `id` is `modelRowId(row.model)`.

Model form (`settingsForm` snippet): one open at a time (`editingModel`),
rendered in a `tr.expand` under the row, or in `div.panel` below the table
for a model no row names (`editingUnlisted`; the add-by-name form calls
`configure` with `status: "not_listed"`, `runs: noRuns()`). The enabled
checkbox is gated by `canEnable` (a parsable `context_length`). The
reasoning editor: a preset `<select>` whose value is
`matchingPreset(presets ?? [], formStruct(modelForm)) ?? "custom"` (so it
reads Custom the moment any struct field is edited); `pickPreset` copies
the preset's `values` in with `fillReasoning`; the shape select goes
through `reshapeForm`; the levels input through `editLevels`
(`withFragmentTexts` gives every listed level a textarea,
`fragment_<level>`); the default select lists `formLevels` (de-duplicated
for keying; validation reports the duplicate). Presets come from
`api.admin.reasoningPresets()` once; without them the editor still works by
hand.

Edit toggle and pristine rule: the row's Edit / Configure button is
`toggleEdit` — on the open row it closes the form only when
`formPristine()` (JSON-equal to `seededForm`, captured by `configure`), and
does nothing to a dirty one (Cancel does that). `configure` itself never
toggles, because add-by-name and "Use proposal" want the form open.

#### Run slots

`wizards: Record<string, WizardState>` and `probes: Record<string,
ProbeState>` are keyed by model and outlive the form. `WizardState` is
`{running, run, error, progress, startedAt, heldRun, seen, previousRanAt}`;
`ProbeState` is a union of `phase: "running"` (`startedAt`,
`previousRanAt`, `heldResult`), `"done"` (`result`, `seen`) and `"error"`
(`message`, `seen`, `result`). Starting a run (`runWizard` after
`confirm(wizardConfirmText(model))`; `measureContext` after the two-step
question) writes a running slot, opens the panel, starts a poll, then awaits
the long POST (`api.admin.wizard` / `api.admin.measureContext`).
`previousRanAt` is the `ran_at` stored before the run began — from the
slot, else `storedRanAt(kind, model)` out of the detail's `runs`;
`heldRun` / `heldResult` carry the previous result so a run that ends in an
error hands it back (`erroredWizard` / `erroredProbe`: the message shows
over the earlier report, never a dead end). A 409 on either POST reads
`PROBE_ALREADY_RUNNING` (the server has one in-flight registry per
endpoint+model).

Polling: `pollProgress` reads `api.admin.wizardProgress`, `pollProbe` reads
`api.admin.probeState`, every `WIZARD_POLL_MS` while the slot is running,
`alive` (cleared in `onDestroy`) and the id still matches. A poll ends the
run only once `sawRunning` is true (`true` from the start for a run the
detail reported running, otherwise OR-ed with each response's `running`)
because the page's first poll can reach the server before its own POST has
claimed the slot and would otherwise read the previous result as this run's
outcome. At the end, the stored result lands when its `ran_at !==
previousRanAt`; the same `ran_at` means the run stored nothing —
`RUN_ENDED_WITHOUT_RESULT`. A failed poll keeps the last snapshot, except a
404 (endpoint gone), which ends the run. The wizard's POST lands its own
result (deferring to a poll that landed first); the probe's POST answers
202 and only then starts `pollProbe(id, model, true)` — the claim is known
to exist, so no first-poll race — and each poll copies the live `progress`
into the running slot, whose panel lists the steps and the size in flight
(`probeInFlightText`, clocked from `startedAtMs(current.since)`) with a
**Stop measuring** button: `cancelProbe` posts the cancel once
(`cancelling` disables the button; a 404 means it already landed) and the
poll reads the landing like any other, its `stopped_early` shown as
`PROBE_STOPPED_EARLY_NOTE` under the proposal.

Restore on load: `restoreRuns(id, detail)` reads each row's
`runs.{wizard,probe}` (`{running, started_at, ran_at}`). A run in flight
becomes a running slot clocked from `startedAtMs(started_at)` with its poll
resumed; a stored result with no slot yet is fetched best-effort
(`restoreWizardReport` / `restoreProbeResult`) into a landed slot whose
`seen` is `runViewed(...)`. Idempotent, so `refresh` can call it. Nothing
pops open on restore: the URL owns the panel.

Landed slots are `landedWizard` / `landedProbe`. An effect marks a landed
slot `seen` when `shownPanel` shows it and writes `markRunViewed(me.uid,
endpointId, kind, model, ran_at)`.

Button ladders (`wizardButton`, `probeButton`): with no slot, "Run wizard" /
"Measure context length" and the click starts (or arms) a run; with a slot,
"Running…" / "Measuring…", then "Report ready" / "Result ready" until seen,
then "Report" / "Result" — and the click opens the panel. A new run then
starts only from the panel's "Run again" / "Measure again". The idle button
(no slot) and the panel's re-run control are disabled while the other kind
runs on that model; a button with a slot always opens its panel. The
form's `probeArmed` question shows only while no probe slot exists; the
panel's `rerunArmed` is separate so the two never show at once.

#### The panel

The URL names it: `/admin/endpoints/<id>/wizard/<model>` or
`/probe/<model>` (`AdminPanel {kind, model}` on the `admin-endpoint` route;
`sameRoute` ignores it, so a panel change never rebuilds the page). The page
keeps `localPanel`; the `panel` prop is synced into it only when its value
changes (`samePanel`) — Back/Forward or a deep link. `shownPanel` is the
derived truth: the wizard's while its slot exists, the probe's while its
slot exists and that model's form is open. `openPanel` navigates with
`"push"`, or `"replace"` when a panel this page pushed is already open (two
pushes would make Hide go Back into the first panel). `closePanel` calls
`history.back()` when `pushedPanel` and `location.pathname` still equals
`panelPath(kind, model)`, else `navigate(base, "replace")`. An effect
corrects a URL naming a panel nothing stands behind the same way, waiting
while `restoring["<kind> <model>"]` says its result is still being fetched.
Hiding keeps the run going. `focusOpener` returns focus to
`#<modelRowId> .wizard-button` or `form.model-form .probe-button` after any
close, Back included; `focusInPanel(selector)` moves focus after an
in-panel swap. `dropIfError` runs on every close: a slot holding only an
error is deleted (the button returns to idle); one holding a result keeps
it and clears the error.

"Use proposal" (`useProposal`): opens the form if needed, `applyProposal`,
sets `proposalApplied`, closes the wizard panel and scrolls
`form.model-form` into view. The save that follows for that model closes a
still-open panel and scrolls the row into view; the report stays (it exists
server-side). "Use N" (`useMeasured`) fills `context_length` and closes the
probe panel; nothing is written until the form is saved.

### adminModels.ts

- Merge: `mergeModels(listed, rows, previous)` → `AdminModelEntry[]` sorted
  by id with status `new` / `ok` / `not_listed`, carrying `runs` over from
  `previous` (`noRuns()` for a new model); `withSettings`,
  `withoutSettings`, `listedModels`, `settingsRows`, `modelCounts`,
  `endpointSummary`, `badgeFor`.
- Endpoint form: `EndpointForm`, `emptyEndpointForm` (`output_cap_param:
  "max_tokens"`, `send_include_usage: true`), `endpointFormFrom`,
  `validateEndpointForm` (http(s) only, and rejects a trailing `/v1` —
  the server appends it), `apiKeyForUpdate`, `endpointPayload`,
  `CAP_PARAM_NAMES`.
- Model form: `ModelForm` keeps numbers as text and fragments as JSON text
  per level (`reasoning_fragments`, keys for unlisted levels kept);
  `modelFormFrom` (null → `ALWAYS_ON`), `fillReasoning`, `applyProposal`
  (struct plus `vision`; `context_length` and the cap stay),
  `reshapeForm`, `withFragmentTexts`, `parseLevels`, `levelsText`,
  `fragmentText`, `formStruct` (null while invalid), `modelPayload`
  (throws if called before validation passes; sends the struct explicitly,
  omits a blank `max_output_tokens`).
- Validation mirror of the server's rules so errors land inline instead of
  as a form-level 422: `validateModelForm` (`context_length` positive
  integer; `max_output_tokens` blank or at most half the context) plus
  `validateReasoning` (default ∈ levels; ids distinct and ≤ `LEVEL_ID_MAX`
  = 64; `switch` exactly `off, on`; `none` exactly one of on/off; `dial`
  ≥ 2; every fragment a JSON object with no `RESERVED_FRAGMENT_KEYS` key).
- Badge: `verifiedBadge(VerifiedBadge | null)` → `{status, label, title}`;
  `partial` lists `unmeasured` through `unmeasuredLabel`
  (`resend_reasoning` → "replay"). `matchingPreset`, `structEquals`,
  `reasoningStructOf`, `reasoningSummary`, `REASONING_SHAPES`.
- Wizard wording: `WIZARD_STEP_IDS` (seven, in run order),
  `wizardStepLabel`, `wizardConfirmText`, `WIZARD_POLL_MS` = 2000,
  `runningSteps(progress)` (reported steps done, the first unreported one
  running, the rest queued — position suffices because the run walks the
  ids in order), `wizardSummary`, and the tolerant readers over a step's
  `data`: `stepMatrix`, `stepSeries`, `stepExtras`, `sampleText`,
  `cellText`, `flagText`.
- Probe wording: `PROBE_COST_NOTE`, `PROBE_RUNNING_NOTE`,
  `PROBE_ALREADY_RUNNING`, `RUN_ENDED_WITHOUT_RESULT`, `elapsedLabel`,
  `probeStepText`, `probeOutcomeClass`, `probeVerdict(result)` →
  `{proposed, text, stoppedEarly, note}` — a number is offered only when
  `proposed_context_length` is set and `inconclusive` is false.
- `modelRowId(model)`: `model-row-` plus the id with runs of characters
  outside `[A-Za-z0-9_-]` collapsed to one hyphen.

### WizardReport.svelte

Props: `model`, `running`, `run`, `error`, `progress`, `startedAt`,
`onuse(proposal)`, `onendpoint`, `onrerun`, `rerunDisabled`. Running: the
seven steps via `runningSteps(progress)` with `MARKS` / `▸` / `…`, and an
elapsed clock on its own line (`.clock`, block) ticked here from the
parent-owned `startedAt` (the parent
replaces the slot object on every poll, so a start captured here would
restart with it; the effect only advances `now`). Landed: `ran_at`,
`wizardSummary`, `endpoint_flags` (with "Open the endpoint form" →
`onendpoint`), each step with its matrix, series and extras, and the
proposal (`fragmentLines`, `unmeasured`) with "Use proposal" → `onuse`. An
error with a `run` shows the message above the report that still stands.
"Run again" → `onrerun`. The `role="status"` live region is one visually
hidden line; the error and the `endpoint_flags` block are separate
`role="alert"` elements, never nested in it; the tables and the clock are in
neither.

### Panel.svelte

Props `name`, `title`, `onclose`, `children`. A native `<dialog>` opened
with `show()`, never `showModal()` — no backdrop, focus trap or background
inertness, so the page stays usable behind a multi-minute run; positioned
by its own CSS (fixed, centred, `z-index: 40`, full-screen at 760 px).
Escape reaches a non-modal dialog as a keydown, so both `keydown` and
`cancel` call `onclose`, which hides. Focus lands on the Hide button on open
and whenever `title` changes (content swapped under the same element).
Element `dialog.panel.<name>`, title `#<name>-title`.

### CapParamChips.svelte

`value` is `$bindable`; one `aria-pressed` button per `CAP_PARAM_NAMES`
entry sets it. Chips rather than a `<datalist>` because browsers filter a
datalist against the current value; the field stays free text.

### runViews.ts

`localStorage["bungalow.viewedRuns.<uid>"]` (`RUN_VIEWS_KEY`): a map of
`"<endpointId> <kind> <model>"` → the shown result's `ran_at`.
`runViewed(uid, endpointId, kind, model, ranAt)` and `markRunViewed(...)`.
Keyed on `ran_at`, so a new run of the same model is unseen without
clearing; unreadable storage reads as nothing viewed.

## Tests

Backend: `pytest` from the repo root (`pyproject.toml` sets
`asyncio_mode = "auto"`, `testpaths = ["tests"]`). App suites run the app
in-process over `httpx.ASGITransport`; the unit suites (`test_upstream.py`,
`test_reasoning_parsing.py`, `test_reasoning.py`, `test_streamhub.py` and the
unit halves of `test_contextprobe.py` / `test_wizard.py`) call functions
directly with a `make_client(..., transport=...)` client and no app;
`test_lifecycle.py` additionally serves the app under a real `uvicorn.Server`
on an ephemeral `127.0.0.1` port. The upstream is always
`tests/fake_openai.py`; no real model. Frontend: `cd web && npm test` runs
`vitest run` in jsdom over `src/**/*.test.ts`; pure modules opt into
`@vitest-environment node` in their first line. `web/vite.config.ts` resolves
the `browser` condition only when `VITEST` is set, because the node condition
picks Svelte's server entry, which cannot `mount()`; builds are untouched.

### Backend fixtures (`tests/conftest.py`)

- `make_settings(data_dir, **overrides)` builds a `Settings` with the default
  header names, `groups_separator="|"`, `admin_group="admins"`,
  `upstream_timeout_s=5.0`, `max_upload_mb=20`, `max_image_dim=2048`,
  `max_body_kb=256`. `app` runs migrations inside the lifespan on a tmp data
  dir with the fake's transport injected; `client` wraps it; `app_with(tmp_path,
  fake, **overrides)` is the same pair on non-default settings (settings are
  per-app and frozen).
- `as_user(uid, username, groups)` / `as_admin(uid)` craft the identity
  headers (`X-Forwarded-User`, `X-Forwarded-Preferred-Username`,
  `X-Forwarded-Groups`). Suites define `JSON = {"Content-Type":
  "application/json"}` and send it on bodyless DELETE/POST because the CSRF
  middleware requires it on every mutation. `UPLOAD_HEADERS`
  (`X-Bungalow-Upload: 1`) rides every multipart POST.
- `seed_model(app, endpoint_id="ep-1", model="test-model", enabled, base_url,
  api_key, vision, context_length=8192, max_output_tokens=4096, preset=
  "always_on", reasoning_values)` inserts an endpoint + `model_settings` row
  directly, so only `test_admin.py` depends on the admin API; the reasoning
  struct comes from a `bungalow.reasoning` preset id or a verbatim struct.
  `seed_prompt(app, name, body, owner_uid)` inserts a library row (None =
  shared preset). `upload_attachment()` returns a 201 body for suites that
  need an upload to link.
- `png_bytes`, `jpeg_bytes`, `image_bytes(fmt)`, `exif_rotated_jpeg` are real
  Pillow encodings so sniffing runs the production decoders.

### The fake upstream (`tests/fake_openai.py`)

`FakeOpenAI(models)` answers `GET …/v1/models` and `POST
…/v1/chat/completions` through `httpx.MockTransport`, routed by path suffix
so any `base_url` matches; `requests`, `last_body()` and
`completion_bodies()` record what went out. Reply precedence per request:
`script()` / `script_stream()` queues, then `reasoning_policy`, then the
default `ok` (or the needle echo: a prompt containing "The secret word is
X." is answered with `X` unless `truncate_head`). Streams have the real wire
shape — role chunk, deltas, finish chunk, `data: [DONE]` — with a usage frame
(`prompt_tokens = est_prompt_tokens(messages)` floored at 1) only when
`stream_options.include_usage` was sent and `stream_usage` is on, or
unasked when `stream_usage_unsolicited`. A `StreamDelta` is a str (content),
a dict of raw delta fields (`reasoning_content`, `reasoning`), or an
`asyncio.Event` that parks the stream until set — the hook the cancel tests
race against. Knobs: `down`/`down_exc`, `fail_status`/`fail_body`,
`models_status`/`models_body`/`models_delay_s` (a delay past the request's
read timeout raises `httpx.ReadTimeout` after sleeping the timeout out,
because `MockTransport` enforces no timeouts itself), `disconnect_after` /
`timeout_after` on a scripted stream, `accept_images` /
`reject_images_status`, `reject_when(body) -> status | None`, `usage_extra`,
`finish_reason_override`, `server_ceiling_chars`, `delay_s`,
`max_context_tokens` (400 in vLLM's "maximum context length is N tokens"
wording, or a bare "prompt too long" when `context_error_names_limit` is
False), `truncate_head`, `recall_limit_tokens`, `first_chunk_delay_s`.

`ReasoningPolicy(forms, channel, series, series_prompts, content_by_prompt,
sees_images)` drives the wizard: `forms` maps `plain` / `off` / `on` / `low` /
`medium` / `high` (read from `chat_template_kwargs.enable_thinking` and
`reasoning_effort`) to a reasoning length in chars, a `(cold, warm)` pair
(first request under a condition cold, repeats warm) or `Reject(status)`;
`channel` is `reasoning`, `reasoning_content` or `inline` (`<think>` in the
content, split across two deltas); `series["content_only"]` /
`series["resend"]` script the replay step by prior-assistant count, chosen
by whether any prior assistant turn carries `reasoning_content`; caps under
`honoured_cap_params` are enforced at 4 chars per token with
`finish_reason: length`. `test_wizard.py` keeps five policies recorded from
real models (`GEMMA`, `QWEN36`, `QWEN38`, `REPLAY_DIAL`, `GPT_OSS`).

Interaction model for in-flight tests: `ASGITransport` buffers a response
until the app finishes, so a generation is held open by gating the fake —
`GatedFake` (`test_streaming_routes.py`: `gate_after=N` parks a stream before
its Nth chunk, `0` gates a buffered reply), `CompactFake` (also gates a
`fail_status` reply), `PreflightGatedFake` (gates `/v1/models`),
`ChatFlakyFake` (chat-only failures the listing cannot see) — while the send
runs as an asyncio task and the test pokes it through other requests
(`wait_for`, `wait_subscribers`, `wait_upstream_completion_called`).

### Backend suites

| file | what it pins |
|---|---|
| `test_admin.py` | endpoint CRUD, `api_key` masked to `****` + last 4 with keep/clear/replace on PUT, the non-admin 403 sweep, discovery merge statuses `new`/`ok`/`not_listed` surviving an unreachable listing, `model_settings` PUT (`context_length` mandatory, `max_output_tokens` ≤ half the window and defaulting to a quarter clamped to 1024..16384 with the half binding first below 2048, `verified` badge derived from `wizard_runs`), the reasoning-struct 422 matrix, `GET /api/admin/reasoning-presets`, no bulk-apply route, `…/models/{model}` taking ids with `/`, shared prompt presets with `PROMPTS_PER_OWNER_MAX` |
| `test_limits.py` | M8.7: `GET`/`PUT /api/admin/settings` — env defaults without a row, an override and its `source`, null clearing it, the bounds and strict ints (422), an unknown key (422), non-admin 403 and 401; an out-of-bounds row on file ignored; a lowered page cap refusing the next PDF and a lowered byte cap the next upload, no restart; M8.8: the report's shape with `memory`, a downsized container clamping a saved 100 to 64 with the row kept and restored on upsizing, a PUT above the ceiling 422 naming it, an env default clamped, the upload route honouring the clamp; M8.10: `send_budget_bytes`/`max_image_bytes` in the report, the envelope arithmetic (`fixed_envelope`, `send_budget` at 4 GiB and at a 256 MB cap, the floor at 1 GiB, `envelope_fits` at 2 GiB and not at a 128 MB cap), the startup warning's exact wording and numbers below the envelope, the INFO budget line and the upload cap primed at startup |
| `test_memory.py` | `memory.limit_bytes` against fixture files (v2 number, v2 `max` → a quarter of the host, v1 number, v1's near-2^63 no-limit, nothing readable → the assumed 2 GiB) and `limits.ceilings` at 1/2/4/16 GiB with the floors and hard caps |
| `test_attachment_send.py` | upstream history shapes (fenced text via `inline_text_block`, image `image_url` parts from the STORED bytes, no empty text part), a lost file degrading to a note with a metadata-only warning, `IMAGES_OMITTED_NOTICE` once per turn when the row loses vision, the send-time fit re-check as the `context_overflow` object before any insert, the claim re-check inside the transaction (`attachment_unavailable` on SSE), the 404/422 matrix, rollback leaving uploads unlinked and re-sendable, delete removing rows and files |
| `test_attachments.py` | pure helpers (`uid_segment`, `estimate_tokens`, `inline_text_block` fence escalation, `sanitize_filename`, `content_disposition`, `stored_file` root guard), migration 004's `attachments` schema, the sniff/transcode matrix and `IMAGE_FORMATS` allowlist (EPS never reaches Pillow's plugin), typed 415 messages, 413 at `max_upload_mb` and `MAX_IMAGE_PIXELS`, `TRANSCODE_CONCURRENCY == 2` with one decode per user, the compose `mem_limit` covering the decode envelope, client abort as a quiet 400, GET isolation, the janitor (`sweep_orphans`, `run_janitor`, `SWEEP_WIND_DOWN_S`), the two CSRF gates, logs without filename or content |
| `test_pdf.py` | M8.6: a PDF upload → the document row plus one image row per page (order, `source_id`, PNG at `max_image_dim`, the original downloadable as `attachment`); refusals storing nothing (no vision 422, a password 415, unrenderable 415, the page cap 413, a hung or dead worker via a stand-in `worker_argv`); the token gate charging pages as images; a send naming the document and linking its pages as `image_url` parts with the PDF never sent; the detail rows; Undo returning the document with its pages and a re-send re-linking them; the janitor; a 200000 pt page box rendering at the cap. Fixtures: `pdf_fixtures.py` hand-builds the PDFs, the encrypted one with a real RC4 standard-security handler |
| `test_auth.py` | header identity (blank uid 401, substring groups never match), `admin_group=""` failing closed, `admin_users` fallback, single-user mode ignoring headers, lazy `users` upsert only on accepted requests, the proxy secret checked before identity (`missing proxy secret` / `proxy secret mismatch`, whole-value compare, configurable header), the CSRF middleware (cross-site mutation 403, non-JSON mutation 415, cross-site GET passes) |
| `test_availability.py` | `classify_listing_failure` and `INCONCLUSIVE_REASONS`, the tri-state `MATRIX` through `…/availability` and `/api/models` (one probe per endpoint, `PROBE_TIMEOUT_S` patched to `FAST_PROBE_S`), `model_disabled` skipping the probe, an inconclusive listing nulling only its own endpoint, the pre-send 409 refusing on `False` alone |
| `test_body_cap.py` | `BodyCapMiddleware`: declared oversize 413 before a byte is read, a lying `Content-Length` meeting the counter, the exact boundary, the upload route keeping its own cap, `BODY_TOO_LARGE_DETAIL` with `API_CACHE_CONTROL` and the security headers |
| `test_cancel.py` | `POST …/cancel`: mid-stream 200 `{cancelled}` with the `cancelled` terminal and the draft written back, the buffered send settling as `{cancelled, draft}`, 409 `nothing_to_cancel` when idle or past `begin_persist`, a cancel racing an error rollback refused with the error terminal landing, a cancel parked in `connect()` still emitting the terminal, the rollback prepended to a draft another device saved, owner-scoped 404; M8.9: a cancel before the task connects still writes the draft |
| `test_sendgate.py` | M8.9/M8.10: the gate (pass-through under the budget with the envelope arithmetic, zero weight never counting, a fitting waiter passing a heavier head until the head has aged past `HEAD_PRIORITY_AFTER_S`, heavier-than-budget raising `OverBudget` with nothing admitted, cancel while queued holding nothing, the budget following the memory limit AND the upload cap in force — the ceiling when unknown —, a double release floored at zero, a cancelled head never blocking the waiters behind it) and through the routes (a send weighed by its image rows, the weight released once the response is open — a parked stream holds nothing, and the finally logs no over-release —, an admin read or PUT of the upload cap moving the gate's budget through the routes, a held gate queuing a send with the `queued` notice before any reply event and never persisting it, no notice for a short wait, a cancel while queued persisting nothing but writing the draft, compaction taking the gate, a send over the budget refused 422 with the numbers and nothing persisted while the detail carries `image_bytes`/`max_image_bytes`, compaction over the budget sending the images as notes with no image parts and weight zero) |
| `test_compaction.py` | `new_cutoff` / `cutoff_for` / `split_at_cutoff` / `system_content` / `plan` as pure rules, `POST …/compact` (202 then the `compacted` event, 422 `nothing_to_compact` and `context_overflow` with nothing transmitted, 409 `model_unavailable` / `already_generating`), the summarization request at the row's lowest level with the plan's budget and the real attachments, ONE system message carrying `SUMMARY_BLOCK_HEADER`, traces replayed on a `resend_reasoning` row, all-or-nothing writes (empty, `length`, error, cancel), the detail's `context` (usage vs estimate, `reserved = cap + CLAMP_MARGIN_TOKENS`) and `compact` objects, the gate reckoning from the measured count |
| `test_config.py` | `EMPTY_MEANS_DEFAULT`: an env variable present but empty reads as its default, with a real-value control, and identity still resolves under each empty header setting |
| `test_contextprobe.py` | the contract constants (no timeout of its own), `make_needle`, `build_prompt`, `Search` (halve from 2^20, then climb: rejections narrow for free, the next processed reply ends it, `CLIMB_MAX_STEPS`, the 1/64 resolution), `measure_context` against the fake's window knobs (source `usage` / `estimate`, `truncated` in the descent and in the climb, a fading recall proposing the recall-safe size, `timed out`, `error`), cancel mid-prefill closing the request and keeping an earlier acceptance, the `on_step` sequence, a 700 s-per-probe clock completing, reasoning off and the cap name on each probe, no prompt text in the result or the logs; the routes: 202 + the landing, the GET's live `progress`, the cancel route (202, 404 `not_running`, 415 without JSON), 409 in both directions against the wizard, 404/422/403, a landed result on upstream misbehaviour |
| `test_conversations.py` | the migrated schema column by column at `user_version == 12`, struct defaults on bare rows, migration idempotence and the two-process race, CRUD, `TITLE_MAX_CHARS`, the 60-char auto-title, send happy path, the failure wire (`upstream_rejected` + `code`, `upstream_timeout` vs `upstream_unreachable`, no upstream body relayed), rollback on any exception, the system-prompt snapshot (leading `system` message, immutable, counted by the fit check), `reasoning_level` per shape with 422 naming the levels, the detail's effective level and stale flag, replay under `resend_reasoning` and its fit cost |
| `test_drafts.py` | `PUT …/draft` round trip, `""`/null clearing, `DRAFT_MAX_CHARS`, `composer_prefs` `{reasoning_level?, streaming}` riding the same PUT and surviving draft-only saves, strict validation, owner scoping, a failed send writing the draft and a successful one clearing it |
| `test_isolation.py` | FKs on per connection, uid-keyed rows, every conversation route 404 for another user with zero upstream calls, lists never leak, admin group grants no read path |
| `test_lifecycle.py` | DELETE mid-generation winds the task down (204, `cancelled` terminal, no orphan rows), waits out a settling persist, `conversation_gone` when the delete lands inside the pre-flight probe, lifespan shutdown draining to `conversations.draft`, and under a real `uvicorn.Server` SIGTERM (`should_exit`) reaching the drain only with `timeout_graceful_shutdown` |
| `test_undo.py` | `POST …/undo`: after a reply, an empty reply, a user row alone; the draft merge (newest first, a newer typed draft prepended to, an attachment-only message leaving it alone); attachments unlinked not deleted, returned in the upload shape with `created_at` re-stamped, re-linked by the next send; 409 while a generation holds the conversation; 422 on empty and behind the seam (cutoff on the reply AND on the user message; an earlier cutoff allowed); 409 `stale` on ids that are no longer the latest; the title reset when the conversation empties; a send that passed its check before an Undo refusing to insert (`conversation_changed`, the returned draft intact); owner scoping, the CSRF content type |
| `test_runs_persist.py` | migration 009's `context_probes` (unique per endpoint+model, cascade), the probe result persisted (the 202 start, then polled to its landing) and re-served by `GET …/measure-context` with `progress` while running, the in-flight slot released only after the store, the detail's per-row `runs`, the wizard progress GET carrying the stored `run` |
| `test_migration_reasoning_config.py` / `test_migration_usage_compaction.py` (007) / `test_migration_one_output_cap.py` (008) | each migration against a fixture DB at the prior version: 006's on/off-pair classification into presets with a proposal-less `wizard_runs` row and `composer_prefs` rewritten per shape; 007 additive and NULL with the seam FK `SET NULL`; 008 collapsing the two caps into one bounded to half the window, `messages.long_response` kept |
| `test_migration_pdf_pages.py` | 011 against a v10 fixture with rows: the `attachments` rebuild keeps every row and link, `kind` admits `document`, `source_id`/`page` arrive NULL, the indexes and the self-referencing `ON DELETE SET NULL` survive the rename |
| `test_migrations.py` | `run_migrations` fails a file with an incomplete trailing statement by name, `user_version` untouched, and applies it once fixed; trailing comments and a missing final `;` are fine |
| `test_pinning.py` | the SPA fallback (index for non-API paths, real asset bytes, unmatched `/api` 404), the traversal guard against a `%2e%2e` vector, and two `<think>` parser branches: a whole block in one delta and a stream ending on a held partial close tag |
| `test_prompts.py` | the user library `{presets, mine}`: CRUD on own customs, `NAME_MAX_CHARS` / `BODY_MAX_CHARS`, name order under the default collation (`Cherry` before `apple`), another user's or a preset's id 404 on PUT/DELETE, the per-owner cap and bounded lists, both list SELECTs naming their columns |
| `test_reasoning_parsing.py` | `split_reasoning`, the {`reasoning_content`, `reasoning`, inline, unclosed, none} × {stream, buffered} matrix incl. partial-tag holding, the level's fragment merged per shape, reserved fragment keys refused, a broken row degrading to Always on with `stream: true` intact, the one cap and its clamp (`size` overriding the estimate), mid-stream `UpstreamTimeout` / `UpstreamUnreachable` |
| `test_reasoning.py` | `PRESETS` ids and values, `validate_struct` rules by message, `ReasoningConfig.wire()/values()/columns()`, `config_from_row` degrading to `ALWAYS_ON` with one scrubbed warning, `effective_level`, `MEASURED_FIELDS`/`BADGE_FIELDS`, `derive_verified`, `fragment_for_level` |
| `test_security_headers.py` | the literal CSP and companion headers on API, error, CSRF and SPA responses, `Cache-Control` `no-cache` for stable names vs `immutable` for hashed assets, `private, no-store` on every API body |
| `test_settings.py` | `/api/settings`: `DEFAULT_SETTINGS` without a row, upsert, strict four-key validation and the id pattern on `color_scheme`/`font`/`text_size`, per-user rows |
| `test_streamhub.py` | `Generation` replay-then-follow, `StreamHub` one-per-conversation, detached generations surviving subscriber disconnect, crashes as `internal`, the cancel contract (`begin_persist` / `settle` refusals, external cancel ≠ hub cancel, a cancel during a contended `finish()`), `wind_down` and `drain` |
| `test_streaming_routes.py` | the SSE relay end to end (`sse_events` asserts `event:` matches `type`), disconnect persistence, reattach replay, 409 `already_generating` with zero upstream calls, mid-stream error events incl. `code`, a rename surviving completion, message-row snapshots, reasoning stripped without `resend_reasoning`, `stream=false` sharing the in-flight machinery, always-stream upstream, a non-streaming endpoint failing loudly, `generating_since` |
| `test_upstream.py` | `list_models` / `chat_completion` / `chat_completion_stream` / `probe_stream` with a `MockTransport` client: bearer header, cap param naming, clamp math incl. content parts, `PROBE_TIMEOUT_S` per request, the `upstream_timeout_s` contract (0 = no read timeout, `CONNECT_TIMEOUT_S` kept), error mapping with the `connect` flag, `UpstreamRejected.code` as a token, usage capture and its degradations, `DETAIL_MAX_CHARS` scrubbing (echoed prompt or api_key drops the detail), `est_prompt_tokens`, `prompt_size`, `extra_body`; M8.10: the body streamed in pieces under an explicit Content-Length (no chunked transfer) decoding to exactly the `json=` shape on both the streamed and the plain call, `_BodyStream` chunking a three-part non-ASCII message part by part with `length` the joined bytes and the messages dropped behind the last chunk, `_SSEChunks` dropping the scrub shape once the status is in (kept for an error), the streamed path scrubbing an echoed text part |
| `test_wizard.py` | `run_wizard`'s seven `STEP_IDS` against the scripted policies: the ordered classification rules 1–5 and `classify_matrix`, the double-cap retry, `replay_verdict` on the recorded series, cap-name and usage `endpoint_flags`, reachability fail vs inconclusive, per-request timeout, no model output or key in the report, and the route (persisted run, report-only runs keeping `proposed`, the badge, progress polling, 404/403, never 500) |

### Frontend suites (`web/src`)

| file | what it pins |
|---|---|
| `App.test.ts` | the shell mounted whole against a scripted `./lib/api` with `Settings`/`Admin`/`AdminEndpoint` stubbed: the window file-drop guard, `open()` on the active id keeping `pendingSend`/`pendingAttachments`/`pendingReasoningLevel`, every route on a cold load, admin routes refused for non-admins, the panel riding the URL, popstate, focus after navigation, the desktop sidebar rail with its uid-scoped persistence, the header rename |
| `lib/ChatView.test.ts` | terminal resync (`cancelled`/`error` refetch like `done`), the two-chunk streaming-OFF reveal and its stickiness, the truncation footer, attachments in transcript and send path with rollback stubs, per-turn notices, the system-prompt viewer leaving `scrollTop` alone, copy buttons, day separators, tap-to-reveal, the reasoning level (seed, stale notice, 422 refetch), the availability banner with Retry and the 30 s poll, the context meter, the compaction ladder confirms, the `context_overflow` notice; M8.10: the `images_over_budget` 422 as the same notice with Compact, the standing notice on arrival, hidden while a reply generates |
| `lib/AdminEndpoint.test.ts` | against a scripted global `fetch`: the struct editor and preset picker, validation mirroring the server, the `verified` badge, the wizard (confirm, one POST, progress poll, report, "Use proposal" → PUT), cap-parameter chips, the two-step context probe, runs restored across navigation via `runViews`, poll/POST races, the button ladders |
| `lib/theme.test.ts` | `SCHEMES` against `tokens.css` and `public/prepaint.js`: ten schemes, complete token blocks, the monochrome pair exact mirrors of each other with a `styles/bw.css` layer scoped to both and written only in `var(--fg)`/`var(--bg)`, WCAG contrast computed from the tokens, `applyScheme`/`resolveScheme`, prepaint executed in jsdom, `favicon.svg` fills as `var()`; `lib/text.test.ts` — `FONTS`/`TEXT_SIZES` against `fonts.css` (a rule per face and step, every `@font-face` file shipped with an OFL beside it), `prepaint.js`'s hint keys and shape rule, apply/resolve/current, and that no `font-size` in `src/` is in px |
| `lib/markdown.test.ts` | `renderMarkdown` as the sanitization boundary: scripts, handlers, `javascript:`, iframes, form controls, `style`, `hidden`, `details` stripped; benign GFM kept; M8.12: MathML lengths capped in em whatever the unit (`49em`, `1000px`, `1e9px`, `-49em`, an unlisted unit dropped; `10em`, `300px`, `50%` kept), `scriptlevel` bounded, the same attribute names untouched outside MathML; `lib/math.test.ts` — the math extension through the same boundary: source text before the engine, every delimiter after, pandoc's dollar rule plus the letter-glued closer (`$HOME/$PATH` prose, `$n$-th` math), escapes, code precedence, bad TeX as text, no `style`/link from a formula, the reload hint on `.math-src` after a failed load; `lib/Reasoning.test.ts` also covers the live tail cap (a 20k-char open formula shown as `pre.plain-text`, a short tail rendered) |
| `lib/blocks.test.ts` | `segmentBlocks`/`advanceSegments`: lossless reassembly and frozen closed blocks at every chunk (refdefs, CRLF, the straddling-relex guard), `openFenceTail`; a `$$`/`\[` display block with an interior blank line is one closed block and an unclosed one waits in the tail |
| `lib/Admin.test.ts`, `lib/Admin.editor.test.ts` | the admin list/create/preset editor and the endpoint page's merge, `api_key` semantics and delete; the editor keyed on the row being edited; M8.7: the Uploads section — effective values and sources, a Save PUTting only the changed key, Use default sending null, a non-number never reaching the server; M8.8: the memory line, each input's `max` from the server's ceiling, the clamp note naming saved, in-force and ceiling; M8.10: the Sends line (images per conversation) under a real limit and under the host fallback |
| `lib/adminModels.test.ts`, `lib/format.test.ts`, `lib/CapParamChips.test.ts` | the pure admin helpers (merge, badges, form validation and payloads, preset matching, report readers), error wording and `sortByName`, the chip widget |
| `lib/attachments.test.ts`, `lib/Composer.test.ts`, `lib/NewChat.test.ts`, `lib/reasoningControl.test.ts` | the composer's upload chips and cap, its per-shape reasoning control, NewChat's prompt picker and live-only model picker with its refetch, the pure level rules; M8.6: `groupAttachments`/`pageCount`, PDFs in the accept list under vision only, a document dropped with the images on a model switch, the composer's one chip per PDF (first page, page count, tokens), the transcript card with a four-page strip and `+N more` opening the viewer at that page |
| `lib/PdfViewer.test.ts` | opens at `start` (clamped), the page as a new-tab link to its own image, Download PDF, arrows and arrow keys moving and disabling at the ends, the readout, the no-pages note |
| `lib/api.test.ts`, `lib/sse.test.ts`, `lib/sendFailure.test.ts`, `lib/router.test.ts`, `lib/time.test.ts` | fetch-level contracts (abort, keepalive, wire bodies), the 422 guards `isContextOverflow` and `isImagesOverBudget` with their malformed-body controls, `parseSSE`, the send-failure → availability mapping, the `images_over_budget` sentence, path ↔ route round trips, UTC parsing and server-clock skew |
| `lib/toggles.test.ts`, `lib/sidebarState.test.ts`, `lib/runViews.test.ts`, `lib/contextMeter.test.ts`, `lib/copy.test.ts` | server-synced defaults with the uid-scoped mirror, the sidebar key/hint pair, the viewed-runs record, meter arithmetic and compact reasons, clipboard outcomes |
| `lib/morph.test.ts`, `lib/Markdown.live.test.ts`, `lib/Markdown.static.test.ts` | in-place patching keeping node identity across chunks, the live vs `{@html}` paths, one copy button per `<pre>`; the math engine landing swaps source text for MathML on both paths |
| `lib/Dialog.test.ts`, `lib/Panel.test.ts`, `lib/SummaryDialog.test.ts`, `lib/SystemPromptViewer.test.ts`, `lib/TextAttachmentViewer.test.ts`, `lib/Icon.test.ts`, `lib/Sidebar.test.ts`, `lib/Settings.test.ts` | the modal and non-modal shells (`showModal` vs `show()`, close paths, focus), the three viewers rendering exact text (and the attachment viewer's Rendered/Source switch for a `.md` name: sanitized render, the `<pre>` on Source, the size ceiling, no switch for `.txt` or a stub), the SVG icons, the sidebar rail and gear geometry, the settings page; the Text section: four sizes and ten faces with the server's choice checked and applied, a click applying at once with its hint and the full four-key PUT, the default removing the attribute |

jsdom lays out nothing and cascades no styles (the suites shim `matchMedia`,
`showModal` and `scrollIntoView`), so the frontend suites assert tokens,
attributes and DOM structure, never rendered colour, scroll containment or
element geometry.

## Build, run and conventions

### The image (`Dockerfile`)

Two stages. `node:18-alpine` runs `npm ci` and `npm run build` in `web/`;
`python:3.12-slim` copies `pyproject.toml`, `README.md`, `LICENSE` and
`bungalow/`, runs `pip install --no-cache-dir .` (no apt step), then copies
the built bundle to `/app/web/dist`. `main._static_dir` looks for `web/dist`
relative to the cwd first (`WORKDIR /app`), then relative to the package, so
the same code serves the container and a repo-root dev run. `pyproject.toml`
ships `bungalow/migrations/*.sql` as package data; an install without them
has no schema.

`CMD` is `uvicorn --factory bungalow.main:create_app --host 0.0.0.0 --port
8000 --timeout-graceful-shutdown 3`. The flag is load-bearing: without it
uvicorn waits unboundedly for open connections before firing lifespan
shutdown, and a send holds its POST open for the whole generation, so a
SIGTERM mid-generation with a client attached never reaches the drain and
Docker's stop grace SIGKILLs the process. At 3 s uvicorn cancels the
request-handler tasks (subscribers only — the generation task is hub-owned and
is what the drain winds down). Accepted trade-off: a client attached at
shutdown misses the `cancelled` terminal event and refetches on reconnect; the
drain guarantees DB integrity, not delivery. Budget: 3 s + the 5 s drain bound
(`streamhub.WIND_DOWN_TIMEOUT_S`) + client close must fit inside the
container's stop grace.

`.dockerignore` keeps `.git`, `.venv`, `data`, `node_modules`, `web/node_modules`,
`web/dist`, `__pycache__`, `*.egg-info`, `.pytest_cache`, `docs`, `.github`,
`CHANGELOG.md` and `SECURITY.md` out of the build context.

### Compose (`compose.yml`)

| key | value | why |
|---|---|---|
| `ports` | `127.0.0.1:8080:8000` | a bare `docker compose up` must never publish an auth-less port on every interface |
| `volumes` | `./data:/data` | the DB and the `attachments/` tree — one volume, the only copy of user data |
| `stop_grace_period` | `15s` | fits the shutdown budget above; Docker's default 10 s leaves under 2 s for the drain's rollback commits |
| `mem_limit` | `4g` | the number the app reads back (`bungalow.memory`) to derive its upload ceilings (`limits.ceilings`: a sixteenth for the upload, a page per 64 MiB); must cover the app's ~100 MB baseline, the image-decode envelope (~4x raw RGBA per decode at `attachments.MAX_IMAGE_PIXELS`, `TRANSCODE_CONCURRENCY = 2` → ~800 MB), two `pdf.RENDER_CONCURRENCY` render children (budgeted at `limits.RENDER_ENVELOPE_BYTES`, 160 MiB each, under a 512 MB address space), up to `limits.UPLOAD_CONCURRENCY` (4) upload bodies at `UPLOAD_READ_FACTOR` 2x their size while read (the app-wide `_upload_gate`, one per user through `_upload_slot`, at the cap in force), and a send's images at ~1.7x their stored size while its request is built and sent (weighed at `WEIGHT_FACTOR` 3). The fixed terms are `limits.fixed_envelope(cap)`: 100 + 800 + 320 = 1220 MiB plus the upload reads (160 MiB at the 20 MB default, 2 GiB at a 256 MB cap); what is left is the send budget |
| `restart` | `unless-stopped` | an OOM kill under `mem_limit` must not leave users without the app; an explicit `docker compose stop` still sticks |
| `environment` | bare `BUNGALOW_*` names | host pass-through; a host variable that is set but empty arrives as an empty string, which `config.py` reads as the default — except `BUNGALOW_ADMIN_GROUP` (empty = no group confers admin) and `BUNGALOW_ADMIN_USERS` (empty = no fallback admins), which keep a literal read |

Deployment specifics — real port, network, header names, a different memory
limit, `BUNGALOW_PROXY_SECRET` — go in `compose.override.yml`, which is
gitignored and never committed.

### CI (`.github/workflows/ci.yml`)

Three jobs on push to `main` and on every pull request, in this order within
each job:

- `backend` — Python 3.12, `pip install ".[dev]"`, `ruff check .`, `pytest -q`.
- `frontend` — Node 18 (matches the Dockerfile's build stage; bump both
  together), `npm ci`, `npx vitest run`, `npm run build`.
- `image` — `docker build -t bot-bungalow:ci .`, because the image is the
  deployment artifact, not a by-product.

No type-check step runs anywhere: `web/tsconfig.json` (`strict`, `noEmit`,
`moduleResolution: bundler`) serves editors, and `web/package.json` has no
`tsc` or `svelte-check` script.

### Tooling rules

- `[tool.ruff]`: `line-length = 100`, `target-version = "py312"`;
  `[tool.ruff.lint]`: `extend-select = ["E501"]` — `ruff check` does not
  enable E501 by default, so without it the width would be advisory only.
- `ruff format` is deliberately not run and not enforced; the tree is not
  formatter-clean, and demanding it would force an unrelated reformat.
- pytest: `asyncio_mode = "auto"`, function-scoped loops, `testpaths = ["tests"]`.
- vitest: `environment: "jsdom"` (DOMPurify needs a real DOM), tests are
  `src/**/*.test.ts`; under `VITEST` the config resolves the `browser`
  condition so component tests can `mount()` — builds are untouched.
- `vite` dev server proxies `/api` to `http://127.0.0.1:8080`, the port the
  README's backend command listens on.

### Where the docs live

| file | audience |
|---|---|
| `README.md` | users and deployers: quickstart, proxy auth and its two hard requirements, every feature as a user sees it, the env-var table, the headless admin API |
| `SECURITY.md` | the threat model and trust boundaries; how to report privately |
| `CHANGELOG.md` | Keep-a-Changelog, semver; the release notes |
| `OVERVIEW.md` | this file: the code map for cold readers and reviewers |

### Conventions

- This file is updated in the same commit as any change that alters
  behaviour or structure.
- Every server change that touches the schema ships a numbered migration in
  `bungalow/migrations/NNN_name.sql`, applied by `db.run_migrations` against
  `PRAGMA user_version`; the database is user data and is never recreated.
- No secrets in the repo: endpoint API keys live in the database and are
  masked in API responses; the proxy secret lives in the override or an env
  file (`.env*` is gitignored).
- The deployment override (`compose.override.yml`) is uncommitted; the shipped
  `compose.yml` must stay safe to run bare.

