# Changelog

Notable changes to Bot Bungalow. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); this project uses
[semantic versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] — 2026-08-30

First public release. Multi-user chat against any OpenAI-compatible endpoint,
behind a reverse proxy that supplies identity.

### Added

- **Identity.** Trusted-header auth with configurable header names, failing
  closed on a missing or blank uid. All data is keyed on the uid, so renaming a
  user never orphans anything. Single-user mode (`BUNGALOW_SINGLE_USER`)
  bypasses header auth entirely for local use and demos.
- **Endpoints and models.** Admin API for endpoint CRUD and per-model settings.
  Models are discovered from `/v1/models` and stay invisible until an admin
  explicitly enables one and states its context length. Availability is
  observed, never assumed — a model that disappears greys out and the
  conversation resumes when it returns.
- **Chat.** Conversations pin `(endpoint, model)` at creation. Markdown
  rendering with sanitised output, fenced code blocks with copy buttons, and
  server-synced drafts so a message begun on a phone can be finished on a
  desktop.
- **Streaming.** Bungalow always streams from the engine and relays a small
  event vocabulary of its own, so the client stays engine-agnostic. Generation
  runs as a detached task that owns persistence — closing the tab does not lose
  a response, and reopening reattaches to the live stream with a
  server-anchored elapsed timer.
- **Cancel.** The send button becomes Cancel while generating; cancelling
  discards the partial and returns the message to the composer as a draft.
  Upstream timeouts default to off, because only the person watching knows
  "slow" from "stuck".
- **Reasoning.** Per-message toggle. Request-side fragments are configuration
  rather than code, since engines disagree on how to ask. Response-side,
  reasoning is accepted from either field name or from inline `<think>` tags,
  stored separately from content, and stripped from resent history.
- **Output length.** An explicit cap is always sent and always clamped against
  the remaining context, never relying on engine defaults. A response cut off
  at the limit says so.

### Security

- Per-user isolation enforced on every conversation, message and draft route;
  cross-user access is indistinguishable from a missing record.
- CSRF defence: no cross-site mutating requests, and mutations require
  `Content-Type: application/json`.
- Content-Security-Policy and standard security headers served app-level; the
  markdown sanitiser forbids form controls and inline styles.
- Logs carry metadata only at shipped log levels, error paths included —
  upstream error bodies are scrubbed before they reach a logger, because they
  can echo the prompt back.

### Notes

This release was built in milestones, each landing with its own tests: **M0**
walking skeleton (auth, endpoints, conversations, non-streaming send), **M1**
streaming, reasoning and drafts, **M1.5** a usability round from real household
use (always-stream, Cancel, per-conversation composer prefs, turn navigation),
and **M1.9** the fixes from an independent adversarial review — generation
lifecycle when the owning conversation is deleted or the process shuts down,
client resync on cancel and error, a rewritten incremental-markdown block
splitter anchored in the source text, uid-scoped browser storage, an inert
mobile drawer, and pinning tests for five coverage gaps the review proved by
mutation.
