# Changelog

Notable changes to Bot Bungalow. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); this project uses
[semantic versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.2] — 2026-09-19

### Added

- Sends are admitted against a memory budget — the container's memory
  less what uploads, image decodes and PDF renders can need at once — each
  weighed by the images and PDF pages its conversation carries. A send that
  fits goes at once; a heavier one waits for earlier heavy sends to open
  their responses, a matter of seconds, with a "Waiting to send" line
  when the wait is noticeable; a lighter send may pass a waiting heavier
  one, which becomes next after ten seconds. A conversation whose images
  exceed what one send may carry is refused before anything is written,
  with the sizes and a Compact action (compaction sends the images as notes
  then, so it is always the way out), and shows the same notice on arrival.
  Text-only conversations never wait. Compaction takes the same gate. A
  cancel while waiting returns the text to the composer as a draft, on
  every device. Headless: `422 images_over_budget {image_bytes,
  max_image_bytes}`; the conversation detail's `context` carries the same
  two numbers; the admin settings' `memory` carries `send_budget_bytes`
  and `max_image_bytes`, and the Uploads section shows the figure.
- Uploads are read one per user at a time within the app-wide four, and a
  body that sends nothing for 30 seconds is dropped with a 408, so a
  stalled upload cannot hold a read slot, and one user's uploads hold at
  most one. The PDF renderer's CPU budget follows the page cap — 0.3
  seconds per allowed page, at least 20, twice that on the clock — instead
  of a flat minute: a 64-page document renders in under ten, and a file
  built to burn CPU no longer pins a render slot for everyone.
- A database written by a newer build is refused at startup, naming both
  versions, instead of being read by code that misunderstands its rows.
- While a reply has not started, the transcript says why. A send held at
  the app's own gate shows "Waiting to send — another large message is
  going out first." and the indicator reads "Waiting to send…" rather than
  "Generating…". A request out for a few seconds with no first token shows
  "Waiting for the model to start. This can take a while on a long
  conversation, or when it's handling other requests." Either clears the
  moment the reply begins. Headless: a `notice` event with code
  `model_pending` beside the gate's `queued`, each with its own sentence.
- The request body goes to the model piece by piece, and nothing keeps the
  encoded images once it is sent: a send's memory cost is now about 1.7
  times its stored image bytes for a few seconds, instead of several times
  for the whole reply, and the process returns that memory to the system
  afterwards.
- **Uploads** on the admin page: the largest-file cap and the PDF page cap
  are settings now. The environment still supplies the defaults; a saved
  value applies to the next upload with no restart, and "Use default"
  clears it. Headless: `GET`/`PUT /api/admin/settings` with
  `max_upload_mb` and `pdf_max_pages`, null clearing an override; a new
  `BUNGALOW_PDF_MAX_PAGES` variable (default 20) for the page cap's default.
  How high each cap may go follows the container's memory, read from the
  cgroup (with no limit of its own, a quarter of the host and never more
  than 2 GB): a sixteenth of it for the largest upload, one page per 64 MB for
  the page cap. A saved value above what a smaller container allows is
  clamped in force and kept, so enlarging the container restores it; the
  admin page shows the memory it read, each field's most, and any clamp.
  The shipped compose memory limit is now 4 GB, with the swap limit set
  equal to it. At most four upload bodies are read at once, and a container
  whose memory leaves sends under 64 MB after the fixed costs logs a
  warning at startup.
- **PDF attachments** for vision-capable models: each page is rendered to
  an image and sent as one, up to the page cap (20 by default), the fit
  check charging each page as an image; the original is kept for download and never sent. In
  the transcript a PDF is a card with a strip of its first pages that opens
  a one-page viewer with arrows and a page readout; a click on the page
  opens its image in a new tab. Rendering runs in a separate process under
  memory and time limits. Headless: an upload answers the document with
  `pages: [{id, page}]`, a send names the document id alone, and every
  attachment row now carries `source_id` and `page`.
- Settings gains a **Text** section: four text sizes that scale the whole
  interface, and ten faces — the system sans and serif plus eight bundled
  Open Font License families (Inter, Lexend, Source Serif, Mali, Delius,
  Playwrite, Marck Script, JetBrains Mono). Code always uses JetBrains
  Mono. A chat page downloads only the face in use (the Settings page
  fetches all, for its samples); a reload paints the choice before the app
  runs. Headless: `PUT /api/settings` now takes `font` and
  `text_size` beside `color_scheme` and `default_streaming` (all four
  required).
- TeX math renders as native MathML: `$…$` and `\(…\)` inline, `$$…$$`
  and `\[…\]` as display blocks, in replies, reasoning traces and
  rendered markdown attachments. A single dollar counts as math only under
  pandoc's rule — and never when the closer is glued to a letter — so
  prices and `$HOME/$PATH` stay prose. The renderer loads the first time a
  message holds a possible opener and the math font when the first formula
  is drawn; a page without either loads neither; if the renderer fails to
  load, formulas stay as written with a reload hint.
- A `.md` or `.markdown` attachment opens rendered in the viewer, with a
  Rendered/Source switch above the text. Other text files show as plain
  text as before.
- **Undo**, beside Copy on the latest reply: removes the reply and returns
  your message to the composer with its attachments, so it can be rephrased
  or re-sent under different settings. Asks first; the latest exchange only,
  and never one already folded into a compaction summary. Headless:
  `POST /api/conversations/{id}/undo` → `{draft, attachment_ids, attachments}`.

### Security

- The markdown sanitiser keeps `class` only inside MathML and on the
  renderer's own markers, caps MathML sizes at 20 em as actually rendered
  — lengths, `mathsize` and script levels compound through nesting, and
  the cap follows the compounding — and every formula bounds its own
  positioned descendants, so model HTML cannot use the math stylesheet to
  paint over the transcript, draw a rule taller than the page, or grow a
  box to thousands of pixels. A wide inline formula scrolls inside its
  message instead of widening the transcript.
- While a reply streams, a block that has not closed yet is re-rendered
  on every delta; past 16,000 characters, or once a render takes longer
  than a frame or two, it is shown as text until it closes; and text with
  thousands of emphasis or link markers outside code is shown as written
  on every path, since the markdown parser is quadratic in them.
- The markdown sanitiser now drops `<details>` and `<summary>` (their text
  stays and renders): a collapsed block inside a code fence could put text
  on the clipboard that the fence never showed, the same channel the
  `hidden` attribute was removed for.

### Fixed

- The wait line shown while a send is held clears the moment the reply
  starts, instead of staying on the turn for the rest of the session.
- The PDF viewer keeps its size on a wide screen when a landscape page
  follows a portrait one, so the arrows stay where they were and a second
  click no longer lands on the backdrop and closes it.
- At 320 px with the largest text size, a dialog's title no longer
  collapses to a few letters: the actions wrap under it.
- A boxed formula in a display block draws its frame around the formula,
  not across the whole line.
- On the admin Uploads section, Save writes only the values you edited: a
  cap the container's memory has clamped keeps its saved value on file (and
  comes back when the container grows) unless you type a new one, and a
  Save with nothing edited says so without a stale "Saved" beside it.
- A PDF page sent without its document is refused instead of leaving the
  document behind for the cleanup and an Undo with nothing to return.
- A conversation fetched at the exact moment a compaction finished could
  report it as not running while still showing the summary as missing;
  the detail now checks the running state before reading the rows.
- When a reply lands, the view no longer jumps to the bottom if you had
  scrolled up, and a Reasoning section you opened stays open. The pinned
  follow now changes only on your own scrolling: a wheel tick or a short
  flick detaches it the moment it happens (a phone's flick used to lose the
  race to the next chunk, which pulled the view back), and scrolling back to
  the bottom re-attaches it; the follow itself reacts to visible growth
  only, and a layout change such as the composer shrinking no longer counts
  as you scrolling.
- With Streaming off, coming back to a conversation while its reply is still
  generating keeps the two-chunk presentation instead of streaming the text.

## [0.2.1] — 2026-09-12

The context-length measurement reworked around the standard API alone,
with no time bound and a Stop button, plus a round of interface fixes from
daily use. No migration.

### Changed

- The context-length measurement no longer reads the engine's error
  wording for a stated window: only the standard API is assumed, and the
  proposal is the largest prompt the model both accepted and recalled the
  secret word from. After the first acceptance the search climbs back
  toward the last size that was too large — rejections narrow it for free,
  and the next reply the engine processes ends the run — so a run normally
  costs two prefills (the first accepted one plus at most one more in the
  climb; a reply answered without the word is a prefill too), where it used
  to bisect through several.
- The measurement has no time bound of its own any more (a full-window
  prefill on a slow model took longer than the old ten-minute bound and was
  thrown away at 90 %); the engine's connect timeout still applies. It runs
  as a job the server owns: the start answers at once, the page lists every
  probe as it lands (each size labelled as the estimate it is, beside the
  engine's own count once it answered) with the size in flight on its own
  clock, **Stop measuring** closes the request in flight and keeps the largest size
  accepted so far as the result, marked stopped early, and a restart of the
  app stops a running measurement the same way. A stuck measurement no
  longer blocks re-runs until a restart. Headless callers: the start now
  answers 202 and the result is read from the GET, which also carries the
  live progress; the result has `stopped_early` and no longer `engine_hint`
  or the `"engine"` source; `POST …/measure-context/cancel` is new.
- The composer's Enter key inserts a newline; Ctrl+Enter or Cmd+Enter sends
  (the Send button says so on hover). On a phone the on-screen keyboard's
  Enter no longer sends — use the button.
- The context meter's strip reads as the rounded total against the room with
  the unit named (`12.4k / 127k tokens`). Its hover title and menu line lead
  with the model's own count and name each estimated part separately: the
  latest response, the draft, attachments waiting to go.
- The wizard's elapsed clock sits on its own line.
- Black & White and B&W Inverted: spinners show a cutout so their rotation is
  visible, and disabled controls are dithered through a checkerboard rather
  than dashed alone.

### Fixed

- Code blocks inside the Reasoning section can be scrolled horizontally while
  the trace is still streaming; each chunk used to reset the scroll position.

## [0.2.0] — 2026-09-10

Attachments, a system-prompt library, per-model reasoning configuration with
a measuring wizard, a context meter with manual compaction, ten colour
schemes, and an admin page that replaces the headless setup. Every server
change ships with a migration; the database is user data and is never
recreated.

### Added

- **Attachments.** Images and plain-text files, uploaded before send and
  shown as chips in the composer and the transcript. Images are sniffed,
  downscaled to `BUNGALOW_MAX_IMAGE_DIM` and re-encoded; text files travel
  inside the message as a fenced block named by the file. A file that is
  neither (PDF, Office documents, archives, UTF-16 text) is refused with a
  message naming the reason. Uploads are capped at `BUNGALOW_MAX_UPLOAD_MB`
  each and eight per message, must carry the `X-Bungalow-Upload` header, and
  are budgeted against the model's context like text. Clicking a text chip
  opens the stored text; an image chip opens the image. Attachments only
  appear on models whose row has `vision` on, and a conversation whose model
  has since lost it says so instead of sending them.
- **System prompts.** A library of shared presets an admin writes and private
  prompts each user keeps, picked on the new-chat page and pinned to the
  conversation as a snapshot, so a later edit never changes an old
  conversation. A button at the head of the transcript shows the pinned
  prompt. Admins manage presets at `/admin`; users manage their own on the
  Settings page, up to 100 each.
- **Settings page** at `/settings`: the colour scheme, the Streaming default,
  and the user's own prompts. Choices are server state, so devices agree.
- **Ten colour schemes** in three groups. Light: Lavender Light (the
  default), Paper, Tide, Rose. Dark: Lavender Dark, Slate, Ember, Forest.
  High contrast: Black & White and B&W Inverted — pure black and white with
  no greys, where secondary text is lighter and smaller rather than dimmer,
  hover and selection are outlines rather than fills, disabled controls are
  dashed rather than faded, and the context meter's states are a solid, a
  striped and a hollow bar. Every scheme clears 4.5:1 text contrast on every
  surface, checked by a test. The logo follows the scheme: its roof takes the
  accent, its body a colour each scheme picks, and its eyes show the sidebar
  surface through; the tab icon keeps the fixed brand colours.
- **Admin page** at `/admin` (admins only): endpoints, their models, and the
  shared prompt presets — everything the admin API does, with validation
  messages inline. Model ids containing `/` work throughout.
- **Per-model reasoning configuration.** How a model is asked to think is
  configured per model row, not per endpoint: a *shape* (a switch, a dial of
  levels, always on, or none), the levels, a default level, the request
  fragment sent for each level, and whether the model's prior reasoning is
  replayed into the history. Five presets cover the common templates; any
  field can be edited afterwards. The composer shows a switch or a dial to
  match, and each message records the level it was sent at.
- **Configuration wizard.** Per model on the admin page: about forty-five
  requests that measure which output-cap parameter the endpoint honours,
  whether usage is reported, the reasoning shape, whether replaying prior
  reasoning is needed, and vision, then propose the row's settings. *Use
  proposal* fills the form; nothing is written until saved. The row shows a
  *verified* badge while its settings match the last run. The run outlives
  the page and the browser tab: the row reads *Running…* until it lands and
  *Report ready* until the report has been opened, and a new run starts from
  the report's *Run again*.
- **Measure context length.** An opt-in admin action that finds the largest
  prompt the engine accepts by sending full-window prompts of descending
  size, preferring the window the engine itself names when a rejection
  carries one. The result is kept per model and offered as *Use N*; the
  admin still saves. Like the wizard, a measurement outlives the page.
- **Context meter.** A bar and a figure beside the composer showing how much
  of the model's context the conversation uses, from the engine's own usage
  count when it reports one and an estimate otherwise. It turns amber at
  80 % and red when the next turn would not fit.
- **Compact.** From the meter's menu: the conversation's older turns are
  summarised by its own model, at that model's lowest reasoning level and
  with a budget of its own, into a system block the next turns carry. The
  last two exchanges stay verbatim when room allows, one or none when it
  does not, and the menu says so before running. No message is deleted;
  the seam is visible in the transcript and the summary can be read there.
  Nothing compacts automatically.
- **Availability is tri-state.** A model that has definitively gone (absent
  from the listing, refused, or a client error) greys out; a slow or
  timed-out probe is inconclusive and changes nothing. The banner says
  which, and *Retry* re-checks.
- **URLs for everything.** `/c/<id>` opens a conversation, `/settings` and
  `/admin` their pages, and an open wizard report or measurement is a URL
  too, so Back closes it.
- **Rename in place** by clicking the title, **copy buttons** on each reply
  and each code block, **date separators** and timestamps in the transcript,
  a **collapsible sidebar** on wide screens, and a **truncation footer** that
  says why a reply stopped.
- **An opt-in proxy shared secret** (`BUNGALOW_PROXY_SECRET`) for deployments
  that cannot keep the app reachable only through the proxy: a request
  without the matching header is refused before its identity headers are
  read. It supplements the "reachable only through the proxy" rule and does
  not replace header stripping.

### Changed

- **One output cap per model.** `max_output_tokens` is the reply's ceiling
  and every gate's reservation; the previous extended cap and the *Longer
  responses* toggle are gone. The cap must sit at or below half the context
  length; the default for a new row is a quarter of it, between 1,024 and
  16,384, bounded to that half.
- **Empty environment variables read as their defaults.** A `BUNGALOW_*`
  variable set to an empty value, as compose's bare pass-through produces,
  no longer crashes startup or fails requests. `BUNGALOW_ADMIN_GROUP` and
  `BUNGALOW_ADMIN_USERS` keep their literal reads: empty means no group and
  no fallback users confer admin.
- **Request bodies and persisted strings are bounded.** Every non-upload
  request body must fit `BUNGALOW_MAX_BODY_KB` (413 above it); drafts,
  titles and prompts have length limits; every list route is bounded.
- **Non-streaming replies arrive in two chunks**, reasoning first, so the
  reasoning strip renders without waiting for the whole reply.
- **The default scheme's violet is one step darker** so white text on its
  buttons clears 4.5:1.

### Removed

- Endpoint-level reasoning fragments and the per-model fragment overrides.
  The per-model reasoning configuration replaces them; the endpoint create
  and update bodies lose the fields, and a migration carries existing rows
  across.
- `default_reasoning` from user settings; the per-message toggle now follows
  the model row's default level.

### Fixed

- An upstream error with an empty body and a very long HTTP reason no longer
  produces an unbounded error detail.
- Horizontal scrolling inside a code fence nested in a list item or
  blockquote works again.
- The migration runner refuses a migration whose trailing statement lacks a
  terminator instead of silently skipping it.
- JSON API responses carry `Cache-Control: private, no-store`.
- The code-block copy button copies only the code, never hidden text.
- Keyboard rename returns focus to the title after Enter or Escape.
- An admin-facing upstream error detail no longer relays a body that could
  echo the prompt.

### Security

- Attachment bytes are sniffed, images are re-encoded, and the decode
  envelope is enforced with a concurrency bound, so a hostile upload cannot
  exhaust memory.
- The markdown sanitiser also forbids the `hidden` attribute, so the copy
  button cannot lift text the transcript does not show.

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
streaming, reasoning and drafts, **M1.5** a usability round from real
use (always-stream, Cancel, per-conversation composer prefs, turn navigation),
and **M1.9** the fixes from an independent adversarial review — generation
lifecycle when the owning conversation is deleted or the process shuts down,
client resync on cancel and error, a rewritten incremental-markdown block
splitter anchored in the source text, uid-scoped browser storage, an inert
mobile drawer, and pinning tests for five coverage gaps the review proved by
mutation.
