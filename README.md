<img src="web/public/favicon.svg" width="76" alt="">

# Bot Bungalow

A minimal, self-hosted, multi-user LLM chat frontend. One container: FastAPI +
SQLite backend, Svelte SPA, talking to any OpenAI-compatible endpoint (vLLM,
llama.cpp, a local router, or a commercial API). Deliberately small — features
are added one at a time, only when they earn their place. See
[OVERVIEW.md](OVERVIEW.md) for the code map.

![Bot Bungalow — a conversation](docs/screenshots/chat.png)

<details>
<summary>More screenshots — code blocks, and the mobile layout</summary>

![Fenced code blocks with copy buttons](docs/screenshots/code.png)

Phones are a primary client, not an afterthought:

![The mobile layout](docs/screenshots/mobile.png)

</details>

## Quickstart

```sh
BUNGALOW_SINGLE_USER=me docker compose up
```

Open <http://localhost:8080>. You are user `me`, and you are admin: add an
endpoint via the admin API ([Administration](#administration-api-only-until-m3)
below), enable a model, chat. Data lives in `./data/`
(the SQLite database; attachments join it in a later milestone) — that
directory is the only copy of all user data; back it up.

The shipped compose file binds `127.0.0.1` only. **Never expose single-user
mode on a network** — it trusts every request. Multi-user means a reverse
proxy (below). Deployment-specific overrides (real port, network, header
names) belong in an uncommitted `compose.override.yml`.

## Reverse-proxy auth

Bungalow has no login of its own. A reverse proxy in front of it terminates
TLS, authenticates the user, and injects identity headers; Bungalow trusts
those headers and nothing else. Header names are configurable:

| env var | meaning | default |
|---|---|---|
| `BUNGALOW_UID_HEADER` | stable user id — all data is keyed on this | `X-Forwarded-User` |
| `BUNGALOW_USERNAME_HEADER` | display name only | `X-Forwarded-Preferred-Username` |
| `BUNGALOW_GROUPS_HEADER` | group list | `X-Forwarded-Groups` |
| `BUNGALOW_GROUPS_SEPARATOR` | group list separator | `\|` |
| `BUNGALOW_ADMIN_GROUP` | members of this group are admins | `admins` |
| `BUNGALOW_ADMIN_USERS` | comma-separated uid fallback for proxies that don't forward groups | *(empty)* |

Requests without the uid header are rejected (401). There is no default user
and no implicit fallback.

**Example: Authentik** (proxy provider forwarding its headers):

```sh
BUNGALOW_UID_HEADER=X-Authentik-Uid
BUNGALOW_USERNAME_HEADER=X-Authentik-Username
BUNGALOW_GROUPS_HEADER=X-Authentik-Groups
```

Any identity-aware proxy works the same way (oauth2-proxy, Authelia, …). For
multi-user without an IdP, Caddy alone can do it: `basic_auth` plus a
hardcoded `request_header X-Forwarded-User <name>` per user.

### Hard deployment requirements

Two rules the deployer must enforce — Bungalow cannot enforce them for you:

1. **The proxy MUST strip client-supplied copies of the identity headers**
   before injecting its own. Otherwise any client can claim any identity.
2. **Bungalow MUST NOT be reachable except through the proxy.** Keep the
   loopback-only port bind (or an internal Docker network). A client who can
   reach the app directly can be anyone — including an admin.

## Privacy boundary

Per-user isolation is enforced at the application layer: every query is
filtered by the requesting uid, and admins have no route — API or UI — to
another user's conversations. This does **not** protect against someone with
shell access to the host reading the SQLite file; true admin-proof privacy
would require client-side encryption, which is incompatible with the server
relaying plaintext to an LLM.

## Administration (API-only until M3)

There is no admin UI yet — the admin panel ships in M3. Until then, endpoints
and models are managed by calling the admin API directly; this section is
where the app's *"No endpoints yet — configure via the admin API (see
README)"* empty state points.

Every `/api/admin/*` route requires an admin identity (403 otherwise), and —
like all mutating routes — the request must carry
`Content-Type: application/json` (415 without it, bodyless DELETEs included).
The examples assume the single-user quickstart (`BUNGALOW_SINGLE_USER=me`),
where every request is admin. In header mode, run them on the host against
the loopback bind and supply the identity headers yourself
(`-H 'X-Forwarded-User: <uid>' -H 'X-Forwarded-Groups: admins'`) — that this
works is exactly why the bind must stay unreachable from anything you don't
trust (hard requirement 2 above).

### 1. Create an endpoint

An endpoint is any OpenAI-compatible `/v1` API — vLLM, llama.cpp, a local
router, a commercial API. `base_url` is stored **without** the `/v1` suffix:

```sh
curl -sS -X POST http://localhost:8080/api/admin/endpoints \
  -H 'Content-Type: application/json' \
  -d '{"name": "local-llm", "base_url": "http://llm-host:8000"}'
```

The response carries the generated endpoint `id` — the examples below call it
`$EP`. Optional fields: `api_key` (sent upstream as a bearer token; stored in
the database, masked in every API response) and `output_cap_param` (default
`max_tokens`; set `max_completion_tokens` for endpoints that reject the
deprecated name), plus the reasoning fragments below.

### 2. Discover models

```sh
curl -sS http://localhost:8080/api/admin/endpoints/$EP
```

returns the endpoint plus `reachable` and a `models` array — the union of
what the endpoint currently lists under `/v1/models` and models that already
have settings rows. Per-model `status`: `new` (listed, not yet configured —
disabled and invisible to users), `ok` (listed and configured), `not_listed`
(configured but currently absent from the listing — the settings row is kept,
not auto-deleted; disappearing is often temporary).

### 3. Enable a model

A discovered model stays invisible until an admin writes its settings row
with `enabled: true`. `context_length` is **mandatory** — the standard
`/v1/models` schema carries no metadata, so you assert it (a claim, not a
tested fact):

```sh
curl -sS -X PUT http://localhost:8080/api/admin/endpoints/$EP/models/my-model \
  -H 'Content-Type: application/json' \
  -d '{"enabled": true, "context_length": 32768}'
```

Optional fields (with defaults): `vision` (false), `max_output_tokens`
(4096), `extended_max_output_tokens` (16384 — the "Allow longer responses"
cap), `display_name` (null), and per-model reasoning-fragment overrides
(below). The model now appears in the new-chat picker. Enabling a model the
endpoint doesn't currently list is allowed — it goes live when the model
appears.

### Reasoning fragments

The composer's Reasoning toggle has no universal wire form across engines, so
it is configuration: two JSON-object fragments per endpoint —
`reasoning_on_json` and `reasoning_off_json` — merged into the outgoing
request body when the toggle is on resp. off. Both default to `{}`, which
leaves the toggle inert: strict endpoints (OpenAI among them) reject
unrecognized arguments, so nothing extra is sent until you configure it. For
vLLM / llama.cpp:

```sh
curl -sS -X PUT http://localhost:8080/api/admin/endpoints/$EP \
  -H 'Content-Type: application/json' \
  -d '{
    "name": "local-llm", "base_url": "http://llm-host:8000",
    "reasoning_on_json":  "{\"chat_template_kwargs\": {\"enable_thinking\": true}}",
    "reasoning_off_json": "{\"chat_template_kwargs\": {\"enable_thinking\": false}}"
  }'
```

Two things to note: the fragments are JSON *strings containing* JSON objects,
and `PUT` replaces all mutable fields — omitted fragments reset to `{}`
(`api_key` is the one keep-on-omit exception: omitted or `null` keeps the
stored key, `""` clears it). The same two fields on a model-settings row
override the endpoint's; `null` — their default — inherits. The response side
needs no configuration: `reasoning_content` / `reasoning` fields and inline
`<think>` blocks are parsed wherever they appear.

### Everything else

`GET /api/admin/endpoints` lists all endpoints (keys masked);
`DELETE /api/admin/endpoints/$EP` removes one (409 while conversations still
pin it); `DELETE /api/admin/endpoints/$EP/models/{model}` removes a settings
row — the explicit admin action, and short of deleting the endpoint the only
thing that removes one.

## Configuration

All env vars are prefixed `BUNGALOW_`. Endpoint API keys are stored in the
database, never in this repo.

| var | default | purpose |
|---|---|---|
| `BUNGALOW_DATA_DIR` | `/data` (falls back to `./data` off-container) | SQLite database directory |
| `BUNGALOW_UID_HEADER` | `X-Forwarded-User` | stable user id — **all data is keyed on this** |
| `BUNGALOW_USERNAME_HEADER` | `X-Forwarded-Preferred-Username` | display name only |
| `BUNGALOW_GROUPS_HEADER` | `X-Forwarded-Groups` | group membership |
| `BUNGALOW_GROUPS_SEPARATOR` | `\|` | separator within the groups header |
| `BUNGALOW_ADMIN_GROUP` | `admins` | group conferring admin; empty means no group does |
| `BUNGALOW_ADMIN_USERS` | *(empty)* | comma-separated uid fallback for proxies that forward no groups |
| `BUNGALOW_SINGLE_USER` | *(unset)* | single-user mode: bypass header auth entirely; this user is admin |
| `BUNGALOW_UPSTREAM_TIMEOUT_S` | `0` | idle-gap timeout between streamed chunks; `0` disables it (Cancel is the escape) |

The shipped `compose.yml` binds `127.0.0.1:8080` — loopback by default, because a
bare `docker compose up` must never publish an auth-less port on every interface.
Deployment-specific settings (real port, network, header names) belong in an
uncommitted `compose.override.yml`.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest tests -q
.venv/bin/uvicorn --factory bungalow.main:create_app --port 8080   # backend
cd web && npm install && npm run dev                               # frontend, proxies /api
```

`BUNGALOW_SINGLE_USER=<name>` doubles as the local-dev identity — there is no
separate fake-user mechanism.

## License

0BSD.
