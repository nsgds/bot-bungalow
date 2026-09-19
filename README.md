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

![Fenced code blocks in a reply](docs/screenshots/code.png)

Phones are a primary client, not an afterthought:

![The mobile layout](docs/screenshots/mobile.png)

</details>

## Quickstart

```sh
BUNGALOW_SINGLE_USER=me docker compose up
```

Open <http://localhost:8080>. You are user `me`, and you are admin: open the
admin panel ([Administration](#administration) below — the gear in the
sidebar, then *Admin →*, or go straight to `/admin`), add an endpoint, enable
a model, chat. Data lives in `./data/` (the SQLite database and the
`attachments/` tree beside it) — that directory is the only copy of all user
data; back it up. The database runs in WAL mode, so copy it with
`sqlite3 data/bungalow.db ".backup <file>"` (or copy the `-wal` file with
it); a bare `cp` mid-write can be inconsistent.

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
| `BUNGALOW_PROXY_SECRET` | optional shared secret the proxy must send (see the hard requirements below) | *(empty = off)* |
| `BUNGALOW_PROXY_SECRET_HEADER` | the header it arrives in | `X-Bungalow-Proxy-Secret` |

A variable set to an empty value reads as its default — `NAME=` in an env
file, or a compose pass-through of a host variable that is set but empty —
for every variable except two whose empty value means something:
`BUNGALOW_ADMIN_GROUP` empty means no group confers admin, and
`BUNGALOW_ADMIN_USERS` empty means no fallback admins. (An empty
`BUNGALOW_PROXY_SECRET` is simply off, not a required empty secret.)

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

The proxy must also let the app's own request headers through. One matters
in practice: the browser sends `X-Bungalow-Upload: 1` on every attachment
upload and the server refuses an upload without it (403) — a proxy
configured to strip or allowlist custom client headers must pass that one.

The app has real URLs of its own — `/c/<id>` for a conversation, `/settings`,
`/admin` and `/admin/endpoints/<id>` — and answers every path that is not
under `/api` with its `index.html` itself, so a plain reverse proxy that
forwards everything needs nothing extra. A proxy that routes by path (say,
only `/` and `/api/*` to the app) must forward those paths too, or a reload
on a deep link dies at the proxy with a 404.

### Hard deployment requirements

Two rules the deployer must enforce — Bungalow cannot enforce them for you:

1. **The proxy MUST strip client-supplied copies of the identity headers**
   before injecting its own. Otherwise any client can claim any identity.
2. **Bungalow MUST NOT be reachable except through the proxy.** Keep the
   loopback-only port bind (or an internal Docker network). A client who can
   reach the app directly can be anyone — including an admin.

If you cannot guarantee rule 2 — the app shares a Docker network with
services you do not fully trust, say, because the LLM endpoint's hostname
only resolves there — set `BUNGALOW_PROXY_SECRET` and have the proxy send it
on every request. With it set, a request that does not carry the matching
value in `BUNGALOW_PROXY_SECRET_HEADER` is refused (401) before its identity
headers are read, so a neighbour that can reach the port directly gets
nothing. Mint one with `openssl rand -hex 32` and keep it out of version
control (the compose override or an env file). Caddy:

```
handle @bungalow {
    # ... your auth ...
    request_header X-Bungalow-Proxy-Secret {$BUNGALOW_PROXY_SECRET}
    reverse_proxy 127.0.0.1:8080
}
```

nginx: `proxy_set_header X-Bungalow-Proxy-Secret "<value>";` in the location
block. Either way, strip the client's copy of that header first, as for the
identity headers.

**The secret does not replace rule 1.** A proxy that fails to strip
client-supplied identity headers still lets a logged-in user claim any
identity, because the proxy adds the secret to that request too. It closes
the direct-reach path only. Single-user mode ignores it.

## Conversations

A conversation pins its endpoint and model when it is created and never
switches. Each one has a URL, `/c/<id>`, that survives a reload and can be
bookmarked or opened on another of your devices; an id that is not yours —
or no longer exists — lands on a not-found page offering a new chat, the
same either way. Rename one by clicking its title in the header (Enter
saves, Escape cancels); a title is at most 60 characters. **Undo**, beside
Copy on the latest reply, takes the latest exchange back: the reply is
removed and your message returns to the composer, attachments and all, so
you can rephrase it, change a setting, or just send it again. It asks
first, since the reply is gone for good; it works on the latest exchange
only, never on one already folded into a compaction summary; and while a
reply is still generating, Cancel is the way. In the composer,
Enter starts a new line; Ctrl+Enter (Cmd+Enter on a Mac) sends, as does the
Send button — on a phone, where the on-screen keyboard's Enter is a newline
too, the button is the way.

The conversation list is a sidebar on a wide screen and a drawer on a
phone. On a wide screen the button at the left of the header collapses it
to a narrow rail — the logo, *New* and the settings gear — and expands it
again; the choice is remembered on that device, per user, and the page
paints at the remembered width from the first frame. On a phone the same
button opens and closes the drawer.

Every assistant reply has a copy button that copies the reply's markdown
source, and every code block has one of its own. Copying shows "Copied" for
a moment; when the browser exposes no clipboard API — plain `http` on
anything but `localhost` is the usual reason — the button says so instead of
silently doing nothing.

TeX math in a reply renders as MathML, which browsers draw natively:
`$…$` and `\(…\)` inline, `$$…$$` and `\[…\]` as display blocks. A single
dollar is math only when it opens against a non-space and closes against
one that is not followed by a digit or a letter, so "$5 and $10" and
"$HOME/$PATH" stay prose (write `$n$-th`, not `$n$th`); `\$` is a literal
dollar; code spans and fences are never touched. TeX that fails to parse
shows as written. A formula too wide for the message scrolls inside it
rather than widening the page. The renderer (Temml) loads the first time a
message contains a possible opener — a dollar sign counts — and the math
font downloads when the first formula is drawn; neither happens on a page
without one; if the renderer fails to load, formulas stay as written and
say so on hover until the page is reloaded. Reasoning traces and rendered markdown attachments get the
same treatment; a compaction summary is shown as plain text and does not.

Timestamps are stored in UTC and shown in your local time zone: hover a
message on a desktop, tap it on a phone. A date line separates one day's
messages from the next.

The composer's reasoning control depends on the model: a **Reasoning**
checkbox for a model with a real off switch, a **Reasoning effort** select
for one that takes an effort level but cannot be turned off, and no control
at all for one that reasons on its own terms (or not at all) — the admin
decides which, per model (see [Reasoning presets](#reasoning-presets)). A
new conversation starts at the model's default; the conversation then
remembers its own level, like the Streaming toggle, and
each reply's meta line shows the level it was sent at. Should an admin
reconfigure the model so the remembered level no longer exists, the
conversation falls back to the model's new default and says so once.

## Availability

Availability is observed, never assumed. The pinned model is checked when
a conversation opens, on *Retry*, and — while it is unavailable and the tab
is visible — every 30 seconds and on return to the tab; a failed send is
itself read as an answer (below). While the model is unavailable a banner
says so, the composer is disabled and the transcript stays fully readable;
when the model reappears the banner clears and the conversation continues
where it left off. Bungalow performs no orchestration — it does not start a
model itself.

The banner names one of three reasons, two of them actionable:

- **its endpoint is unreachable** — the endpoint refused the connection,
  never answered, or answered the listing with an error;
- **it is not listed on its endpoint — it may need to be started** — the
  endpoint answered, and the model was not in its `/v1/models` listing (an
  on-demand model that has been unloaded, typically);
- **disabled by an admin** — the model's settings row was disabled or
  removed. This one has no *Retry* button: a re-check provably cannot help,
  and the conversation resumes when an admin re-enables the model.

*Retry* is disabled and reads "Checking…" while a check is in flight. It
buys latency, not recovery — "I just started it, check now" is the gesture
it exists for.

**Slow is not down.** Only a definitive answer changes what you see: a
listing without the model, a connection refused, a host that never
answered, a 4xx, or a 503. A listing that times out (Bungalow bounds its
own probe at five seconds), or a 504 or 502 from a router in front of the
engine, is *inconclusive*: the banner and the new-chat picker keep their
current state and the check is retried on the next tick. A check that
cannot reach *Bungalow itself* — a phone in a dead spot, a proxy hiccup —
is inconclusive for the same reason: it observed nothing about the model,
so nothing on screen moves and the next tick tries again. A failed send
follows the same split: a 504 — or a reply that never came after the host
was reached — reads "the model was reached but did not answer in time — try
again", a retry rather than a restart, and does not mark the model
unavailable; a connection failure, a 404 or a 503 does. A router that
answers 503 with a `model_not_running` code is read as "not listed", since
that is what it means.

The new-chat picker lists enabled models the endpoint is serving right now.
It refetches the list when the screen opens and whenever the tab becomes
visible again, so a model enabled or started meanwhile appears without a
reload; a model whose endpoint gave an inconclusive answer keeps whatever
state it last had (shown, on a first load).

## System prompts

Two places a prompt can live, and one rule about how they relate.

**The library.** *Shared presets* are written by an admin (in the admin
panel) and offered to everyone; *My prompts* are your own, managed on the
Settings page. Both are just named texts: a name of up to 80 characters
and a body of up to 32,000. Each user's library holds at most 100
prompts, and the shared presets are capped at 100 as well — a 101st is
refused with a message saying so. That is a bound on how far one library
can grow, not a quota anyone is expected to reach.

**The snapshot.** When you start a conversation, the picker on the new-chat
screen offers *None*, the presets, your prompts, and *Write custom…*; once
anything but *None* is chosen, the full text of the selection shows below
— and is editable.
Touching a preset's or a saved prompt's text turns it into a one-off custom
for this conversation, marked "edited", with a checkbox to save it to My
prompts under a name. The text showing when you send the first message is
stored on the conversation verbatim, and sent as the system message on every
turn from then on.

The stored text is a copy, not a reference. Editing or deleting a library
entry later changes nothing about a conversation that already used it, and a
conversation with a prompt keeps showing it: the prompt's name sits beside
the model's in the header, and at the head of the conversation a button —
*System prompt — <name>*, or plain *System prompt* for an unnamed custom —
opens the exact text in a read-only dialog (Escape, a click outside it or
*Close* dismisses it; on a phone it fills the screen). The transcript
underneath does not move. **What a
conversation shows is exactly what its model is sent, for as long as the
conversation exists.**
The model is remembered for your next new chat; the prompt is not — every
new chat starts at *None*, since a system prompt changes how the assistant
behaves and is something to pick each time rather than inherit from the
last chat. A system prompt goes to the endpoint like any message and
counts toward the model's context.

## Attachments

A message can carry up to eight attachments, added in the composer before
sending (a message may be attachments alone, with no text). Two kinds, told
apart by the server from the bytes themselves — the file extension and the
browser's Content-Type are not consulted:

- **Images** — for models an admin has marked vision-capable (`vision: true`
  on the model's settings row, see [Models](#models-discover-enable-verify));
  for other models the file picker offers text types only — a hint: a
  dropped or pasted image is still uploaded, and the server refuses it with
  a clear message. Every image is re-encoded on the server: EXIF orientation
  applied, downscaled so its longest side is at most `BUNGALOW_MAX_IMAGE_DIM`
  pixels (default 2048), metadata dropped. PNG stays PNG and JPEG stays JPEG;
  the other accepted formats (WebP, AVIF, a GIF's first frame, BMP, TIFF)
  become PNG, because some engines fail silently on the rarer formats.
  HEIC/HEIF is not supported — convert to JPEG or PNG first. An image whose
  header declares more than 25 million pixels is refused (413, naming the
  limit) before anything is decoded — a 24 MP phone photo fits; downscale
  larger camera files first.
- **Plain-text files** — `.txt`, `.md`, source code, `.csv`, `.json`, …:
  anything that decodes as valid UTF-8. They work with every model, no flag
  needed: the text is inlined into the message as a fenced block tagged with
  the filename. A file whose rough token estimate (characters ÷ 4) cannot fit
  the model's context length minus its output cap is rejected at upload, with
  the numbers — allowing it would just move the failure to send time.

- **PDFs** — for vision-capable models only, as page images: each page is
  rendered to a picture at the same size limit as an image (a text page
  as a small PNG, a scan or photo page as a JPEG) and sent to the model as
  one, so the model reads the pages exactly as it would a photo of them;
  filled-in form fields are drawn; the PDF itself is kept for download and
  never sent. Up to a page cap (20 by default, `BUNGALOW_PDF_MAX_PAGES`;
  an admin can change it under Uploads on the admin page), each page
  costing an image's estimate against the context (see below),
  so the fit check refuses a document the model has no room for, with the
  numbers. A PDF that needs a password, or that cannot be rendered, is
  refused at upload; on a model without vision the picker does not offer
  PDFs and an upload is refused like an image. Rendering runs in a separate
  process with its own memory and time limits — 512 MB of address space,
  0.3 CPU seconds per allowed page and at least 20, twice that on the
  clock — so a hostile file costs one
  upload, never the app, and a file built to burn CPU holds a render slot
  for seconds rather than a minute.

Anything else is refused (415), and the refusal names what it recognised
and what to do instead rather than saying "unsupported file type": a Word
document ("save as
.txt or .md, or paste the text"), an Excel workbook ("export a sheet as
CSV"), a PowerPoint file ("paste the text"), a ZIP archive ("attach the
files inside"), a UTF-16 text file ("save it as UTF-8 and attach again"),
HEIC/HEIF as above; any other file with a NUL byte or invalid UTF-8 reads
"not an image or UTF-8 text file". The recognition reads the file's leading
bytes. The one document parser in the app is the PDF renderer, which is
why that renderer runs in a separate process. Text extraction from PDFs or Word documents is not
offered: what a model would get from a PDF here is its pages as pictures.

In the transcript an image shows as a thumbnail that opens the full image
in a new tab; a text attachment shows as a chip that opens the stored text
in a read-only viewer — filename, size and the text itself. The text is
shown plain, never rendered as HTML, since it is what the model was sent;
the one exception is a file named `.md` or `.markdown`, which opens
rendered as markdown with a Rendered/Source switch above it, Source being
that same plain view. The download link lives inside the viewer. A PDF
shows as a card — its name, its page count, and a strip of its first pages
— that opens a page viewer: one page at a time, arrows and the arrow keys
to move, "Page 3 of 12" between them, and "Download PDF" for the original.
Clicking the page opens that page's image in a new tab, like an image
thumbnail, so zoom and save are the browser's.

Each file is capped at `BUNGALOW_MAX_UPLOAD_MB` (default 20; an admin can
change the cap in force under Uploads on the admin page). Files are
stored under the data directory (`data/attachments/<uid>/`, named by a
server-generated id, not the filename you uploaded) and served back to their
owner alone — another user's attachment id answers 404 exactly like a missing
one. Because the chat-completions API is stateless, attachments are
**re-sent on every later turn** of their conversation (that is how the model
keeps seeing an image; a PDF's pages are re-sent the same way). Against a
local engine this costs prefill time rather than money. One exception: if
the conversation's model has since lost its `vision` flag (an admin edit),
the images already in the history are left out of what is sent — a short
note takes each one's place, one per PDF rather than one per page — and the reply
carries a one-line notice saying so, instead of the send failing; new image
uploads to that conversation are refused as before. Uploads that never make
it into a sent message are deleted after 24 hours.

Because every image and PDF page is re-read and encoded into each request,
a conversation heavy with them costs memory on the server while its
request is built and sent — measured at about 1.7 times their stored size
at the peak, and back to idle within a couple of seconds of the request
going out, since the body is streamed piece by piece and nothing keeps the
encoded images afterwards. Sends are admitted against a budget: the
container's memory less what uploads, image decodes and PDF renders can
need at once (so a higher upload cap leaves sends less), each send weighed
at three times its stored image bytes. A send that fits passes at once, a
heavier one waits for earlier sends to open their responses — a matter of
seconds — and a lighter send may go ahead of a heavier one that is
waiting, until that one has waited ten seconds, after which it is next. A
conversation whose images exceed the whole budget is refused before
anything is written, with the numbers and a Compact action: compaction of
such a conversation sends its images as notes, so it is always the way out
(a new chat is the other). The admin Uploads section shows the resulting
"images per conversation" figure. Text-only conversations never wait. When
a wait lasts more than about a second at that gate, the reply shows
"Waiting to send — another large message is going out first." and the
indicator reads "Waiting to send…" rather than "Generating…", since nothing
has left yet. When a few seconds pass after the request has gone out with
no reply started, the line becomes "Waiting for the model to start. This
can take a while on a long conversation, or when it's handling other
requests." — the app cannot tell its own long prefill from other traffic,
this app's or another client's, nor know a queue position, so it offers
both causes and names no place. Either line clears when the first token
arrives. Cancel works while waiting, and returns the text to the
composer. Compaction takes the same gate, since its summary
request re-sends the history too.

Attachments count toward the model's context: a text file at its rough
estimate (characters ÷ 4), an image at a fixed 1024-token estimate whatever
its size (real costs vary by engine; the constant keeps an image from being
treated as free). Besides the upload-time check, **every send re-checks the
fit**: the conversation as it will be sent — system prompt, history, the new
message, its attachments — must leave room for the model's output cap (plus
a small margin) under its context length, otherwise the send is refused with the numbers
(422) before anything is stored — in the app, as a notice offering
*Compact* (see [Context and compaction](#context-and-compaction)) — rather
than relayed as a request the engine would reject with an opaque error.

Image decoding is the memory-hungry step of an upload (PDF rendering and an image-bearing send have their own bounds, above): a decode peaks
at roughly four times the raw pixel buffer, and at most two run at once —
and at most one per user, so one person's burst of photos queues behind
itself, not in front of another person's text upload. The shipped
`compose.yml` sets `mem_limit: 4g` on the container — the operator's one
memory knob: the app reads that limit back from its cgroup and derives the
upload ceilings from it (see [Uploads](#uploads) under Administration),
and the number must also cover the app's baseline, two concurrent decodes
at the pixel limit, two PDF render processes, and a send's images while
its request is built.

## Context and compaction

Every model has a context length its admin asserted, and a conversation
grows toward it: the system prompt, every turn so far (with its reasoning,
on a model that replays it), every attachment re-sent, and the message you
are typing. A thin **context meter** beside the composer shows how much of
it is spoken for — a bar and a number, `12.4k / 118k tokens`, from the first
reply on. Hover (or tap) for the exact figures and where they come from: the
count the model reported, then each estimated part on its own. Room is
the context length minus what the server holds back for the reply — the
model's output cap plus a small margin — the very number the server refuses
a send on, so the meter and the "does not fit" error never disagree. The
colour nudges: neutral, amber past 80 %, red when the next message would
not fit — and red says so, in the meter's tooltip and its menu, naming
Compact as the remedy.

**Where the number comes from.** When the engine reports token usage on a
reply, the meter shows the engine's own count of that request's prompt —
ground truth, not a guess (streamed requests ask for it with
`stream_options.include_usage`, which the endpoint's *Send include_usage*
setting controls). Whatever was added since — the reply itself and your
draft — is estimated at four characters per token (images at the fixed
estimate described under [Attachments](#attachments)); the hover text names
each estimated part separately. When no count exists — an endpoint that never reports usage,
messages from before the upgrade, or a conversation that was just
compacted — the whole figure is an estimate, and the meter says so: it is
degraded, not hidden. A conversation that no longer fits is refused before
anything is sent: a notice with the numbers ("this conversation is about N
tokens with this message, but the model has room for M") and a *Compact*
action, never a raw upstream error.

**Compact** is manual and always offered, from the meter's `…` menu; it is
disabled — with the reason shown — while a reply is generating, while the
model is unavailable, and when there is nothing to compact. It keeps the
**last two exchanges verbatim** (their reasoning included, on a model that
replays it) and asks the *same model* to summarise everything before them
in plain prose — every fact, answer, decision and open thread. From then on
the model is sent the system prompt (if any) followed by the summary, as
one system message, then the kept turns; the transcript on screen keeps
every message, with a divider at the seam — `── ✂ compacted here ── ▸ view
summary` — that opens the exact summary text, so what the model was told is
inspectable. While it still fits, a conversation with fewer than three
exchanges has nothing to compact, and neither does one already compacted
up to that point. Compacting again later folds the existing summary and
the turns since into a new summary; the seam moves.

When the conversation is too full for that rule, Compact keeps less. If the
last two exchanges are so large that a summary could not fit beside them,
it keeps only the latest exchange; if even that one is too large, it keeps
none and summarises everything, the latest exchange included. Either way
Compact says so before running and asks a second time — from the meter's
menu and from the "does not fit" notice alike — and the seam in the
transcript shows exactly which messages are now only in the summary. This
happens only when it has to, never to compact harder on request, so a
conversation can always be brought back to a size that sends. When no way
of splitting it would leave room for a summary — a single exchange larger
than the model's context can hold, or a model whose output cap is too small
for one — Compact is disabled and says so; nothing is sent. A summary that
comes back cut off at its budget is refused, and compacting again sends
the same request: at that point the remedy is a shorter recent exchange, or
compacting sooner next time.

Three things to know before pressing it. Compaction **spends a
generation** on the conversation's model, at its lowest reasoning level
(the summary is machine-to-machine work; a thinking level would spend the
budget on thinking) with a budget of its own — the model's output cap,
bounded by what the summarisation request leaves in the window and by what
the result must leave for the conversation to keep sending: it takes the
conversation's slot (sends are refused while it runs), shows as
"Compacting…" with the usual timer on every device, can be cancelled, and
writes nothing unless it succeeds — a failed or cancelled compaction
changes nothing. A summary the budget cut off mid-sentence counts as a
failure too: it would stand in for the covered turns for good, so it is
refused rather than stored. **Images above the seam are no longer sent** — the
summary is asked to note that they were there, but the model can no longer
see them. And the model now knows the older turns through the summary
alone: precision it would have found in the exact text is gone, which is
why the two most recent exchanges stay verbatim whenever they can. Nothing compacts
automatically, by design: it would spend a generation unasked, could fire
while the model is down, and would silently change what the model knows.

## Settings

The gear at the bottom of the sidebar opens `/settings`:

- **Appearance** — ten colour schemes in three groups. *Light*: *Lavender
  Light* (the default), *Paper* (neutral), *Tide* (cool, teal) and *Rose*
  (raspberry). *Dark*: *Lavender Dark*, *Slate* (neutral), *Ember* (warm,
  amber) and *Forest* (moss green). *High contrast*: *Black & White* and
  *B&W Inverted* — pure black and white and nothing else, no greys: secondary
  text is lighter and smaller rather than dimmer, hover and selection are
  outlines rather than fills, a disabled control is dashed and dithered
  rather than faded, spinners show a cutout so their turning is visible,
  and the context meter's three bands are solid, striped and hollow. Every scheme clears the 4.5:1 text-contrast bar on every text
  surface, checked by a test rather than by eye. There is no separate light/dark
  switch; each scheme is complete, native controls included. Clicking a
  swatch applies it at once and saves it. The logo in the sidebar follows
  the scheme: its roof takes the scheme's accent, its body a colour each
  scheme picks to read against its background, and its eyes show the
  sidebar's surface through — black in B&W Inverted, white in the light
  schemes — while the tab icon keeps white eyes. A grayscale filter over the
  fixed-colour mark would not have done: the two brand fills — violet roof,
  pink body — have near-identical luminance, so desaturating them collapses
  the mark into one grey shape. The browser tab's icon keeps the brand
  colours; an icon file gets no access to the page's scheme.
- **Text** — the size and the face of all text. Four sizes, Small to
  Extra large, scale the whole interface, so the composer and the meter
  grow with the words beside them. Ten faces: the system sans (the default)
  and serif, and eight bundled under the SIL Open Font License — Inter,
  Lexend, Source Serif, Mali, Delius, Playwrite (a joined school cursive)
  and Marck Script (a joined brush hand), plus JetBrains Mono for an
  all-monospace look. Code always uses JetBrains Mono, whatever the body
  face. A chat page downloads only the face in use (and the code face at
  its first code block); the Settings page fetches every face once, to show
  each sample in its own. A reload paints your face and size before the app
  loads, like the colour scheme.
- **My prompts** — create, rename, edit and delete your own system prompts
  (up to 100), with a preview of the exact text (see
  [System prompts](#system-prompts)).
- **Defaults** — the starting state of the composer's Streaming toggle. An
  open conversation remembers its own toggle state, so this seeds new
  chats; flipping the toggle in the composer updates the default as well.
  Reasoning has no default here: what the control is
  depends on the model (see [Reasoning presets](#reasoning-presets)), so a
  new chat starts at the model's own default level.
- **Admin →** — for admins, the link to the admin panel.

All of it is stored server-side under your user id, so your phone and your
desktop agree. The colour scheme is additionally cached in the browser and
applied before the app loads, so the page paints in the right colours from
the first frame rather than flashing the default. That cache is per browser,
not per user — on a shared browser the first paint uses whichever scheme was
applied there last, and the signed-in user's own choice takes over as soon
as the app has loaded.

## Privacy boundary

Per-user isolation is enforced at the application layer: every query is
filtered by the requesting uid, and admins have no route — API or UI — to
another user's conversations, attachments, or saved prompts. This does
**not** protect against someone with shell access to the host reading the
SQLite file or the `attachments/` tree; true admin-proof privacy would
require client-side encryption, which is incompatible with the server
relaying plaintext to an LLM. Attachment bytes and system prompts cross that
boundary exactly like message text: they go to the model endpoint, on every
turn of the conversation they belong to.

**Departed users.** Nothing deletes a removed user's data automatically, and
there is deliberately no admin purge route — it would be the first admin
capability touching user content. The procedure is shell access to the host
with the container stopped, using `sqlite3` against the database file.
Attachment rows must go explicitly: deleting a message only *unlinks* its
attachments, it does not remove them. Find the directory first. The server
derives it from the uid (`uid_segment` in `bungalow/attachments.py`): the uid
verbatim when it consists of `[A-Za-z0-9._-]` only and is not all dots,
otherwise the uid's URL-safe base64 without padding. **That rule is not
injective** — an encoded segment is itself a legal literal uid (`ZsO2bw` is
both the encoding of `föo` and a safe uid in its own right), so a directory
derived by hand can belong to a remaining user. Do not derive and `rm`
blind: read the directory off the departed uid's own `stored_path` rows,
check that no other uid's rows point into it, and only then delete rows and
files:

```sh
# 1. the directory: every row reads attachments/<dir>/<id>.<ext>
sqlite3 data/bungalow.db "SELECT DISTINCT stored_path FROM attachments WHERE user_uid = '<uid>'"
# 2. must return '<uid>' alone (or nothing) — another uid here means leave the directory
sqlite3 data/bungalow.db "SELECT DISTINCT user_uid FROM attachments WHERE stored_path GLOB 'attachments/<dir>/*'"
# 3. rows, then files
sqlite3 data/bungalow.db "PRAGMA foreign_keys = ON;
  DELETE FROM attachments WHERE user_uid = '<uid>';
  DELETE FROM conversations WHERE user_uid = '<uid>';
  DELETE FROM prompts WHERE owner_uid = '<uid>';
  DELETE FROM user_settings WHERE uid = '<uid>';
  DELETE FROM users WHERE uid = '<uid>';"
rm -r data/attachments/<dir>
```

A user with no `stored_path` rows has no files to remove; an empty leftover
directory derived by the rule above still gets step 2 before the `rm`.
Messages cascade from their conversation; the `PRAGMA` is required because
the `sqlite3` shell starts with foreign keys off, and without it the cascade
does not fire. The user's own prompts and settings rows do not cascade from
`users` either — hence the two explicit deletes. Shared presets have no
owner and are untouched.

## Administration

Admins — members of `BUNGALOW_ADMIN_GROUP`, or uids listed in
`BUNGALOW_ADMIN_USERS`; every request in single-user mode — get an admin
panel at `/admin`: the gear in the sidebar, then *Admin →*, or the URL
directly. The panel manages the three things admins manage — endpoints,
per-model settings, and shared system-prompt presets — and nothing else.
Every `/api/admin/*` route requires an admin identity (403 otherwise)
however it is called; the panel is a convenience, not the gate.

### Endpoints

An endpoint is any OpenAI-compatible `/v1` API — vLLM, llama.cpp, a local
router, a commercial API. `/admin` lists them and has the create form:

- **name** and **base URL** — stored **without** the `/v1` suffix
  (`http://llm-host:8000`, not `…:8000/v1`).
- **API key** (optional) — sent upstream as a bearer token. It is stored in
  the database and never shown again: the edit form shows a mask, leaving
  the field alone keeps the stored key, and clearing it removes the key.
- **Output cap parameter** — the name the output-token cap is sent under.
  Default `max_tokens`; set `max_completion_tokens` for endpoints that reject
  the deprecated name. The field is free text — an endpoint may take a name
  that is neither — with the two known names offered as chips under it that
  fill it on click. The [configuration wizard](#the-configuration-wizard)
  measures which name the endpoint actually honours and flags this field
  when the two disagree.
- **Send include_usage** — whether streamed requests ask the engine for a
  token-usage block (`stream_options.include_usage`). On by default, as an
  off-switch for shims that reject the field. With it on, every chat send
  asks, and the engine's own prompt count on the reply is what the
  [context meter](#context-and-compaction) shows; with it off — or against
  an engine that ignores the request — the meter falls back to an estimate.
  The wizard's streaming step asks regardless, and flags this field when
  what came back disagrees with it.

Nothing about reasoning lives on the endpoint. How to ask a model to think
— and whether it can be asked at all — is configured per model (below),
because one endpoint routinely serves models with different conventions,
and a fragment that is right for one of them is silently ignored by the
next.

Deleting an endpoint is refused (409) while conversations still pin it —
their pin must keep resolving. Opening an endpoint (`/admin/endpoints/<id>`)
shows its fields for editing plus the model table.

### Models: discover, enable, verify

Bungalow makes one universal assumption about model metadata: the endpoint
lists its models under `/v1/models`. The standard listing carries nothing
else — no context length, no modalities, no word on reasoning — so a
discovered model stays invisible to users until an admin fills in its
settings row.

The endpoint page's model table is the **discovery merge**: the union of
what the endpoint lists right now and models that already have a settings
row, each badged **new** (listed, not yet configured — disabled and
invisible), **ok** (listed and configured), or **not listed** (configured but
absent from the listing right now — the row is kept, never auto-deleted;
disappearing is often temporary, and the conversations pinned to it wait it
out). Removing a row is an explicit action on the table.

Enabling a model is a short form. The normal path to a filled row is the
[configuration wizard](#the-configuration-wizard); the form stands on its
own for an endpoint that is down or metered:

- **Context length** — mandatory. The listing does not say, so you assert it,
  and Bungalow treats the number as a claim: the wizard reports it as such,
  and the separate *Measure context length* action beside the field
  ([below](#measuring-the-context-length)) can measure it on request and
  propose a number for you to confirm. It bounds what a conversation may
  send and what a text attachment may be.
- **Vision** — the model accepts image content parts *and acts on them*. Off
  by default; it is what unlocks image attachments in conversations pinned
  to this model (see [Attachments](#attachments)). The wizard measures it:
  some engines accept an image without error and then answer from thin air,
  so "accepted" is not the test — "answered correctly" is.
- **Max output tokens** — the most a reply may run to, reasoning included.
  One number: it is both the ceiling on a reply and what every send holds
  back from the context, so the meter's room and the server's fit check are
  the same line and an admitted send always gets its whole cap. Blank means
  a quarter of the context length, between 1,024 and 16,384 and never more
  than half the window; it may be set to at most half the context length.
  Users never see the number.
- **Display name** — optional, shown in the picker instead of the model id.
- **Reasoning** — a [preset](#reasoning-presets), the wizard's proposal, or
  a hand-edited configuration. This decides which control — if any — the
  composer shows for the model, and whether its stored reasoning is replayed
  to it on later turns.

Each configured model carries a badge saying how much of its row has been
measured rather than typed:

- **verified** — the row's measurable fields (the reasoning shape, levels
  and fragments, the replay flag, vision) equal what the wizard last
  measured on this model, and the run measured all of them. The default
  level is not compared: it is a preference the wizard proposes and you
  may override, not a capability it discovered; a row whose default differs
  from the proposal stays verified.
- **partial** — the same, except that the run could not measure something;
  the badge lists what (typically *replay*, when a model produced no
  reasoning on the first turn, so there was nothing to replay).
- **unverified** — no run yet, a run that ended without a proposal, or a
  row that differs from the last proposal: an edit to a measured field, a
  preset applied over the proposal, a row that came through the upgrade
  migration, or a re-run that disagreed with what is stored. Nothing is
  written to clear the badge; it is computed from the row and the last run
  every time the row is read.

Context length and the output cap are outside the badge — they are
admin assertions the wizard does not check (the context length has its own
opt-in measurement, [below](#measuring-the-context-length), whose result is
still yours to confirm), and editing them changes nothing about it; so is
the default level, as above.

The model then appears in the new-chat picker — while the endpoint lists
it. A model that is enabled but currently down is left out of the picker
rather than shown greyed; a conversation already pinned to it still opens,
shows the unavailable banner and continues when the model returns. A
listing that times out, or a 504 or 502 from a router in front of the
engine, hides nothing: the picker keeps each model's last known state until
a definitive answer arrives (see [Availability](#availability)).
Enabling a model the endpoint does not list at the moment is allowed — it
goes live when the model appears.

### Reasoning presets

Engines and chat templates disagree about how a model is asked to think —
some take a true on/off switch, some take an effort level and cannot be
turned off, some think on their own terms whatever the request says, and a
wrong request key is *silently ignored* rather than refused. So the request
side is per-model configuration, in one fixed shape:

- **shape** — `switch`, `dial` or `none`.
- **levels** — the ordered level ids (`off`/`on` for a switch; for a dial
  the effort names the model takes, such as `low`, `medium`, `high`; a
  `none` model has exactly one level, named `on` or `off`).
- **default** — the level a new conversation starts at. A preference, not
  a measurement: the wizard proposes one, and a row whose default differs
  from the proposal keeps its verified badge.
- **fragments** — one JSON object per level, merged into the outgoing
  request body when that level is sent (fragment keys win over the rest of
  the body, EXCEPT the structural ones — `model`, `messages`, `stream`,
  `stream_options`, `n` and the two output-cap names are refused with a 422,
  since a fragment overriding those would silently send a different model,
  different messages or an uncapped request). A switch carries both an off
  and an on fragment, because templates default either way.
- **replay prior reasoning** — whether the model's own earlier reasoning is
  sent back to it with the history (next section).

The shape decides what the composer shows for the model:

| shape | composer | meaning |
|---|---|---|
| `switch` | a **Reasoning** checkbox | the model has a working off form: reasoning can be turned off and on per message |
| `dial` | a **Reasoning effort** select | the model takes an effort level but has no off — every message reasons at some level |
| `none` | nothing | one fixed request every time; the model reasons on its own terms, or not at all |

A checkbox that cannot turn reasoning off would be a lie, which is why a
`none` model shows no control and why a model with a working off form is a
`switch` rather than `none`.

Five presets fill the form in one click; the values are copied in,
inspectable and editable afterwards — the result is what is stored, not a
reference to the preset:

- **Switch — `enable_thinking`** — the `chat_template_kwargs` convention of
  vLLM/SGLang templates: off `{"chat_template_kwargs": {"enable_thinking":
  false}}`, on the same with `true`; default off.
- **Dial — `reasoning_effort`** — the OpenAI-style field, sent top-level:
  `low`, `medium`, `high`, each as `{"reasoning_effort": "<level>"}`; default
  `medium`; no replay.
- **Dial + replay prior reasoning** — the same dial, default `medium`, with
  replay on, for the templates that render prior reasoning back into the
  prompt and stop thinking without it.
- **Always on** — `none`, one level named `on`, fragment `{}`: the model
  reasons by default and nothing is sent to change that.
- **No reasoning** — `none`, one level named `off`, fragment `{}`: the model
  does not reason and nothing is sent to ask. Both `none` presets send an
  empty fragment on purpose — strict endpoints reject unrecognised
  arguments, so no key goes out that the model was not seen to accept.
- **Custom** — not a preset but the same form, hand-edited: any fragment
  JSON per level, for a convention the catalogue does not cover.

The form validates the configuration the way the server does (422
otherwise): the default must be one of the levels, every level needs an
object fragment, a `switch` is exactly `off` and `on`, a `none` has exactly
one level, a `dial` at least two. There is no endpoint-level default and no
inheritance — every inherit-versus-explicit ambiguity so far has produced
a silent wrong behaviour — and no bulk apply: a preset is picked per model,
on the row's form. One click that overwrites every row's hand edits and
un-badges them all is the wrong tool for a page whose point is per-model
verification, and the wizard makes filling a row a one-click job anyway.

The response side needs no configuration: `reasoning_content` / `reasoning`
fields and inline `<think>` blocks are parsed wherever they appear.

### Replaying prior reasoning

The chat-completions API is stateless, so Bungalow resends the
conversation on every turn, and by default it resends **content only**: a
model's earlier reasoning is stored and shown, not sent back. That is the
right call for most models, and the wrong one for some.

Some chat templates render an assistant turn's `reasoning_content` back
into the prompt, and a model trained on that format treats a history
without it as a run of "no reasoning" examples: on such a model, reasoning
stops at the second turn of every conversation and stays stopped, and
replaying every stored trace keeps it alive on every turn,
deterministically. Other models are unaffected either way, and on at least
one the replay is harmful — its traces shrank to a third of their
content-only length. Which of the three a model is does not follow from its
engine or template family; the wizard measures it, and the **replay prior
reasoning** flag on the row records the answer.

With the flag on, every stored assistant turn that has reasoning is sent
with its trace as `reasoning_content`, and the send-time fit check counts
those characters toward the context — traces are often longer than answers.
Expect a replaying model's traces to shorten over a conversation; that is a
property of replay, not a fault. Changing the effort level mid-conversation
on a replaying model is honoured for new turns.

### The configuration wizard

A settings row is a set of claims about a model. **Run configuration
wizard**, per model on the endpoint page, turns the measurable ones into
observed facts and *proposes* the row: the reasoning configuration, the
replay flag and vision come from measurement; the context length and the
output cap are carried over from the existing row (or the defaults, for a
model with no row yet) and stay yours to assert. The wizard writes nothing
to the row itself — **Use proposal** fills the form, and you save; once
that save succeeds the report closes and the page scrolls back to the
model's row in the table, so you land where you started rather than inside
the report. Any listed model can be run, with or without a settings row.

It runs on click — nothing schedules it — and it is a one-time job per
model: about 45 requests, capped at 1024 output tokens (the two cap probes ask for ten) and bounded at
120 seconds, so a slow local model takes **4–8 minutes**. While it runs, a
panel over the page lists the steps and ticks each one off as it finishes,
beside an elapsed clock; the report and the proposal arrive with the run.
The panel is not a modal: the rest of the page stays usable behind it, and
hiding it — Escape, its × or the browser's Back — keeps the run going. The
model's row then reads *Running…*, and once the run lands, *Report ready*;
either opens the panel again, and nothing pops up on its own. Leaving the
page does not lose the run either: come back and the row still reads
*Running…* — or *Report ready* if it landed while you were away — until
you have looked at the report, after which it reads *Report*. That one
button is the row's whole status: once a report exists it opens the
report, and a new run starts from the report's *Run again*. *Use proposal*
closes the report and takes you to the form. A
metered endpoint **spends real tokens** — the page
states a rough cost before you confirm. Every measured condition is sent
twice, because the first request after a change of context differs from a
warm repeat on most engines; judgements use the warm value, and they are
about presence, absence and ordering, not exact lengths, which vary between
identical requests.

The seven steps, in a fixed order, each `pass`, `fail`, `info`, `skipped`
or `inconclusive` with a one-line detail and its data:

1. **reachability** — the endpoint answers `/v1/models` and the model is
   listed. On failure the remaining steps are skipped and nothing is
   proposed; an existing row is untouched.
2. **cap parameter** — a prompt that must exceed ten tokens under a
   ten-token cap, once via `max_tokens` and once via
   `max_completion_tokens`. A name is *honoured* when the reply is cut at
   the cap; "accepted without error" proves nothing, since engines ignore
   unknown keys. Every later request uses the honoured name, and the report
   flags the endpoint's *Output cap parameter* when it is the other one.
   Both names rejected ends the run here, report only.
3. **streaming and usage** — a streamed request asking for a usage block,
   whatever the endpoint's *Send include_usage* says: whether usage arrived
   is reported, and the endpoint field is flagged when they disagree.
4. **reasoning shape** — a two-digit multiplication sent plain, with the
   switch off form, with the switch on form, and with the effort dial at
   each of `low`, `medium`, `high`, each twice. Every form's warm result is
   *absent*, *present*, *saturated* (cut at the cap), *rejected* (the
   engine refused it — expected from a strict endpoint, and listed),
   *timed out*, or *error* (a transport failure, kept apart from a refusal
   so a dead engine is not read as a strict one); those three are excluded
   from the proposal. The classification is an ordered list, first match wins:
   nothing reasoned
   under any form → **No reasoning**; the off form yields no reasoning
   while some form does → **switch** (a measured off wins even when the
   effort levels also show a gradient; the default is `on` when the plain
   request reasoned, else `off`); no off, and `high` reasons at least
   1.5× longer than `low` on both repeats → **dial** (the default is the
   level closest to what the plain request did, shown beside the lengths
   so you can override); everything reasons with no ordering → **Always
   on**; anything else → *unclassified*, the full matrix in the report and
   a preset or the form for you. A level pair that saturates is retried
   once at double the cap; a pair that still saturates leaves the dial
   marked *unconfirmed* rather than written as always-on.
5. **vision** — a solid red and a solid blue 256×256 image, "In one word,
   what colour is this image?", sent under the reasoning form step 4
   proposed. Vision is proposed when both answers name the right colour,
   and not otherwise: at least one engine accepts a tiny image, adds no
   image tokens to the prompt, and guesses. A rejection of either image is
   vision off, with the error in the report; a timeout or transport error
   leaves vision unmeasured, and the badge reads *partial*.
6. **replay** — for a model that reasons: six turns of six different
   trivial questions, once with content-only history and once with every
   prior trace replayed, each series twice, compared turn by turn.
   Reasoning that dies without replay proposes the flag on; reasoning that
   shrinks with it proposes off and says *harmful*; no difference proposes
   off. A model that produced no reasoning on the first turn makes replay
   *not measurable* — off, and the row's badge reads *partial* with
   *replay* listed. Both series are in the report as the evidence.
7. **context length** — reported as *asserted, not tested* (verifying it
   means sending a full window, which the wizard does not do on its own)
   with the room a conversation gets after the output cap and its margin; "not
   yet asserted" for a row-less model. The opt-in measurement is the
   separate action below.

Endpoint-level fields — the cap parameter's name and *Send include_usage*
— are **reported, not written**: a mismatch is a flag in the report with a
link to the endpoint form. The report is shown on the model page and kept
with the model, so the badge keeps meaning "the row equals what was last
measured" until the next run; re-running is one click. The report quotes
nothing the model said — details describe outcomes and lengths — and
nothing from the model reaches the server log.

### Measuring the context length

**Measure context length**, beside the *Context length* field in the
model form, is the one action that can put a full-window prompt through
the model — which is why it is its own button rather than a wizard step,
and asks for a second click: the button turns into a confirmation with the
cost, *Measure now* / *Cancel*.

The measurement runs in the same kind of panel as the wizard — hide it and
it keeps going, the button beside the field reads *Measuring…*, then
*Result ready* until you look, then *Result*, and opens the panel in every
state; *Measure again* in the panel asks the same question and starts a new
run. Clicking a row's *Edit* again closes its form when nothing was
changed; an edited form keeps its *Cancel*.

What it sends: a prompt that opens with a secret word, pads itself with
filler to the size under test, and ends by asking for the secret word
alone, with the reply capped at about a thousand tokens — small beside the
prompt, but room enough for a model that thinks before answering. Reasoning
is switched OFF for the measurement where the model has an off setting: the
window belongs to the engine, not to the setting, and a model that spends
the reply budget thinking never gets to the word.

The search has two phases. Sizes **descend** from about a million tokens,
halving each time, until the model answers one with the secret word. Then
the search **climbs** back toward the last size that was too large, by
bisection: a rejection narrows the answer from above for free, and the next
prompt the engine actually processes ends the run — with the word, it is the
proposal; without it, the model's recall ends between the two sizes and the
earlier acceptance stands. Rejections are practically free on an engine
that checks the length before scheduling the request (a rejection answers
in a fraction of a second, an acceptance takes the whole prefill), so **a
run normally costs two prefills** — the first accepted prompt's, plus at
most one more in the climb; a reply the engine processed but answered
without the word is a prefill too, so a model whose recall ends well below
the window pays one more for each such size the descent meets — and lands
within about a sixty-fourth of the smaller of the engine's limit and the
model's recall. On a metered endpoint those prefills cost money; on a
shared local engine they occupy the model for as long as a full-window
prompt takes to process. The page says so before *Measure now*.

Only the standard API is assumed: prompts are accepted or refused, and the
engine's own count of an accepted prompt (`usage.prompt_tokens`) is the
proposal, falling back to the nominal size, marked as an estimate, when the
engine reports no usage. Nothing is read from an error message's wording —
an engine that names its window in a refusal is not taken at its word,
because a model can stop recalling well before that limit, and the size it
still recalls at is the one the *Context length* field should hold.

Three rules keep the answer honest. A reply that finished **without the
secret word** counts as *too large*: an engine that silently drops the head
of an over-long prompt answers the very first probe with a 200 and would
otherwise be measured at a million tokens, and a model whose recall fades
before its window has, for this purpose, run out of window. The result
says which of the two it could not tell apart. (The word is matched
whatever case the model echoes it in, and a reply that simply ran out of
its cap is not read as a dropped head — that says nothing about the size,
so the run stops and says so.) A **timeout is inconclusive, not "too
large"**: a 504 from a router in front of the engine says nothing about the
window, so the run stops there rather than guessing lower. And **the run
has no time bound of its own**: after the engine has answered with headers,
the wait is the prefill, which on a slow model with a large window is
minutes — the page shows an elapsed clock and every probe as it lands, and
**Stop measuring** ends the run whenever you decide to, closing the request
in flight (the engine frees its slot) and keeping the largest size accepted
so far as the result, marked *stopped early*. A run stopped by anything —
you, a timeout, an error — proposes what it had accepted by then, and says
that the window may be larger.

The result lists every probe — size, outcome, seconds — and, when there
is one, the proposal: *Engine accepted N tokens — Use N*. **Use N** fills
the field; nothing is written to the model until you save, and a run that
ends with nothing accepted (stopped before the first acceptance, a timeout
or an error before it, the smallest size refused, or every size answered
without the word) says why and offers no number. The result itself is kept
(one per model, replaced by the next run), so leaving the page and coming
back finds *Measuring…* still ticking — with the probes so far — or *Result
ready* until you open it. A wizard run or another measurement in flight for
the same model is refused (409) rather than doubled up, in either direction:
a wizard started from a second tab while a measurement runs is refused the
same way. A restart of the app while a measurement runs stops it like
*Stop measuring* would, keeping what it had. The measurement writes nothing
to the model's row or to the wizard's stored run; like the wizard's
proposal, it is confirmed through the form.

### Upgrading from 0.1.0

The upgrade migration (see the [changelog](CHANGELOG.md)) maps every
existing model row onto the new shape
rather than resetting it: a row whose fragments used `enable_thinking`
becomes the *Switch* preset with default `off` (the old toggle's starting
state); one that used `reasoning_effort` becomes the *Dial* preset, with
the old ON fragment's level as the default when it is one of
`low`/`medium`/`high`; anything else — the inert `{}` pair included —
becomes *Always on*. Mapped rows stay enabled, so no conversation is
blocked, and each keeps a record of its pre-upgrade fragments. Every mapped
row is badged **unverified** until the wizard has run on it: the mapping
preserves the old behaviour, it does not measure anything, so plan on one
wizard run per model. Open conversations resume at their model's default
level (a remembered on/off carries over on switch rows; a remembered state
a reclassified model no longer has falls back to the default with a
one-time notice). The per-user reasoning default is gone from Settings —
a default cannot mean the same thing across shapes.

The [context meter](#context-and-compaction)'s migration (007) is additive:
a nullable per-message token count and three nullable compaction fields on
the conversation, no row rewritten. Messages from before the upgrade carry
no count, so an existing conversation's meter starts as an estimate and
switches to the engine's own count at the first new reply. The verified
badges are re-derived on every read, so a row that read *unverified* only
because its default level differed from the wizard's proposal now reads
*verified*.

### Downgrading

A database written by a newer build is refused at startup, naming both
versions: older code reading newer rows does the wrong thing quietly (an
older build once sent a PDF's raw bytes to the model as a text block). To
go back, run the build that wrote the file, or restore the snapshot taken
before it migrated — never point an older build at a newer file.

### Uploads

The admin page's *Uploads* section holds the two caps on what users may
attach: the largest file, in MB, and the most pages a PDF may have. The
environment sets the defaults (`BUNGALOW_MAX_UPLOAD_MB`,
`BUNGALOW_PDF_MAX_PAGES`); a value saved here overrides it for the next
upload, with no restart, and *Use default* hands the knob back to the
environment; Save writes only the values you edited. How high each may go follows the container's memory, which
the app reads from its own cgroup (with no limit of its own readable it
assumes a quarter of the host, and never more than 2 GB — the section says
which): the
largest upload up to a sixteenth of
it (128 MB at 2 GB, 256 MB at 4 GB, never above 500), the page cap one
page per 64 MB (32 at 2 GB, 64 at 4 GB, between 4 and 200). The section
shows the memory it read and each field's most. If the container is later
made smaller, a saved value above the new ceiling is clamped in force —
the page says "saved 100, in force 64" — and the saved value is kept, so
enlarging the container restores it. The reasoning behind the fractions:
the memory must first carry two image decodes at the pixel limit and two
PDF renders; beyond that an upload is read into memory at about twice its
size before it is checked, with several allowed at once, and every page of
a PDF is re-sent on every turn of its conversation. So the container's memory limit is the
whole knob: raise it and both ceilings rise with it. The fixed costs — the
idle process, two image decodes at the pixel limit, two PDF renders, and
four uploads being read at the file cap in force (one per user at a time,
and a body that sends nothing for 30 seconds is dropped with a 408, so a
stalled upload cannot hold a slot and one user holds at most one) — come
off the top, and
what is left is the send budget above; when that would be under 64 MB the
app warns at startup, and 2 GB is the minimum. The compose file sets the swap
limit equal to the memory limit, so the number the app reads is the number
the kernel enforces rather than one it can page past. Headless: `GET`/`PUT
/api/admin/settings` with `max_upload_mb` and `pdf_max_pages`; `null`
clears an override; the response's `memory` carries `send_budget_bytes`
and `max_image_bytes`.

### Shared presets

System prompts every user sees under *Presets* in the new-chat picker are
written here. They have no owner; users' own prompts live on their Settings
page and admins have no route to them. Editing or deleting a preset changes
no conversation that already used it — each holds its own copy (see
[System prompts](#system-prompts)).

### Headless: the admin API

Everything the panel does is a call to `/api/admin/*`, usable from a script
or `curl`. Two things to know first. Like every mutating route except the
browser's multipart attachment upload, the request must carry
`Content-Type: application/json` (415 without it, bodyless DELETEs
included), and its body must fit `BUNGALOW_MAX_BODY_KB` (413 above it —
see [Configuration](#configuration)). And in header mode you supply the
identity yourself, on the host
against the loopback bind (`-H 'X-Forwarded-User: <uid>' -H
'X-Forwarded-Groups: admins'`, plus `-H 'X-Bungalow-Proxy-Secret: <value>'`
when the secret is set) — that this works is exactly why the bind
must stay unreachable from anything you don't trust (hard requirement 2
above). The examples assume the single-user quickstart
(`BUNGALOW_SINGLE_USER=me`), where every request is admin.

Create an endpoint — the response carries the generated `id`, called `$EP`
below; the optional fields are `api_key`, `output_cap_param` and
`send_include_usage`:

```sh
curl -sS -X POST http://localhost:8080/api/admin/endpoints \
  -H 'Content-Type: application/json' \
  -d '{"name": "local-llm", "base_url": "http://llm-host:8000"}'
```

Discover — the endpoint plus `reachable` and the `models` array of the
discovery merge, with each model's `status` (`new` / `ok` / `not_listed`),
its settings row when it has one, and the row's `verified` badge
(`{status, unmeasured, ran_at}`):

```sh
curl -sS http://localhost:8080/api/admin/endpoints/$EP
```

Run the wizard first, if the endpoint is up — `POST
/api/admin/endpoints/$EP/models/my-model/wizard` (an empty JSON body is
fine; no settings row is needed) returns `{ran_at, report, proposed,
unmeasured}`: `report` is `{steps: [{id, status, detail, data}],
endpoint_flags}` with the seven step ids in the order above, `proposed` is
the five reasoning fields plus `vision` (or `null` when the run ended before
a proposal), and the run is stored so the badge can be derived from it. The
call answers 409 `already_running` while another wizard run or a context
measurement is in flight for the same model — the two share one slot per
model, so neither doubles the load on the engine. Expect the call to take
minutes on a local model:

```sh
curl -sS -X POST http://localhost:8080/api/admin/endpoints/$EP/models/my-model/wizard \
  -H 'Content-Type: application/json' -d '{}'
```

Measure the context length, for a number rather than a guess — `POST
/api/admin/endpoints/$EP/models/my-model/measure-context` (an empty JSON
body; no settings row needed) starts the probe described under
[Measuring the context length](#measuring-the-context-length) and answers
202 `{running: true, started_at}` at once: the run is the server's from
there, with no time bound of its own. `GET` the same path to follow it —
`{running, started_at, progress, result}`, where `progress` is `{steps,
current: {tokens, since} | null}` while it runs and `result` the stored
outcome once it has landed: `{ran_at, proposed_context_length, source,
inconclusive, stopped_early, largest_accepted, note, steps}`. `source` is
`"usage"` when the proposal is the engine's own prompt count, `"estimate"`
when it is the nominal size, `null` when there is no proposal; `steps` is
`[{tokens, outcome, detail, seconds, prompt_tokens}]` with `outcome` one of
`accepted`, `rejected`, `truncated`, `timed out`, `error`, `cancelled`;
`stopped_early` says the search did not run to its end (the proposal is
then the largest size accepted by then, and `note` says so). `POST …/
measure-context/cancel` stops a running measurement (202; 404
`not_running` otherwise). The result is stored per model (the admin page
restores it); the model row is not written — pass the proposal into the
`PUT` below yourself. The start answers 409 `already_running` while a
wizard run or another measurement is in flight for the model (and refuses
a wizard asked for meanwhile, the same way):

```sh
curl -sS -X POST http://localhost:8080/api/admin/endpoints/$EP/models/my-model/measure-context \
  -H 'Content-Type: application/json' -d '{}'
curl -sS http://localhost:8080/api/admin/endpoints/$EP/models/my-model/measure-context
```

Enable a model — `context_length` is mandatory; the optional fields are
`vision`, `max_output_tokens` (at most half of `context_length`: the send
path reserves it out of the context on every send; omitted, it is a quarter
of the context length, at most 16384 and at least 1024),
`display_name`, and the five reasoning fields
— `reasoning_shape`, `reasoning_levels`, `reasoning_default`,
`reasoning_fragments`, `resend_reasoning` — which default to the *Always
on* values when omitted. Pass the wizard's `proposed` object through, or
one preset's `values` from `GET /api/admin/reasoning-presets`, or write
them by hand (validated as in the panel → 422):

```sh
curl -sS -X PUT http://localhost:8080/api/admin/endpoints/$EP/models/my-model \
  -H 'Content-Type: application/json' \
  -d '{
    "enabled": true, "context_length": 32768,
    "reasoning_shape": "switch",
    "reasoning_levels": ["off", "on"],
    "reasoning_default": "off",
    "reasoning_fragments": {
      "off": {"chat_template_kwargs": {"enable_thinking": false}},
      "on":  {"chat_template_kwargs": {"enable_thinking": true}}
    },
    "resend_reasoning": false
  }'
```

A model id containing `/` (HF-style `org/name`, as vLLM lists them) goes in
the path as-is or percent-encoded (`org%2Fname`); both reach the route.
`PUT` replaces all mutable fields of the row.

The preset ids of `GET /api/admin/reasoning-presets` are
`switch_enable_thinking`, `dial_reasoning_effort`,
`dial_reasoning_effort_replay`, `always_on` and `no_reasoning`; each
entry's `values` is a ready-made set of the five reasoning fields for the
`PUT` above. There is no bulk-apply route — one `PUT` per model.

The rest: `GET /api/admin/endpoints` lists endpoints (keys masked); `PUT
/api/admin/endpoints/$EP` updates one (`name`, `base_url`,
`output_cap_param`, `send_include_usage`; `api_key` is the one keep-on-omit
field — omitted or `null` keeps the stored key, `""` clears it); `DELETE
/api/admin/endpoints/$EP` removes one (409 while conversations pin it);
`DELETE /api/admin/endpoints/$EP/models/{model}` removes a settings row
(the wizard's stored run stays, so a re-created row that matches it is
verified at once); `/api/admin/prompts` (`GET`, `POST`, `PUT /{id}`,
`DELETE /{id}`) manages the shared presets (at most 100) with `{name,
body}` payloads. The user-facing halves follow the same shape:
`/api/prompts` for a user's own prompts and `/api/settings` (`GET`, and
`PUT` of the full document — `color_scheme`, `font`, `text_size`,
`default_streaming`, all four required) for the Settings page.

## Configuration

All env vars are prefixed `BUNGALOW_`. Endpoint API keys are stored in the
database, never in this repo.

| var | default | purpose |
|---|---|---|
| `BUNGALOW_DATA_DIR` | `/data` (falls back to `./data` off-container) | SQLite database + the `attachments/` tree |
| `BUNGALOW_UID_HEADER` | `X-Forwarded-User` | stable user id — **all data is keyed on this** |
| `BUNGALOW_USERNAME_HEADER` | `X-Forwarded-Preferred-Username` | display name only |
| `BUNGALOW_GROUPS_HEADER` | `X-Forwarded-Groups` | group membership |
| `BUNGALOW_GROUPS_SEPARATOR` | `\|` | separator within the groups header |
| `BUNGALOW_ADMIN_GROUP` | `admins` | group conferring admin; empty means no group does |
| `BUNGALOW_ADMIN_USERS` | *(empty)* | comma-separated uid fallback for proxies that forward no groups |
| `BUNGALOW_SINGLE_USER` | *(unset)* | single-user mode: bypass header auth entirely; this user is admin |
| `BUNGALOW_PROXY_SECRET` | *(empty = off)* | proxy shared secret; see the hard deployment requirements under [Reverse-proxy auth](#reverse-proxy-auth) |
| `BUNGALOW_PROXY_SECRET_HEADER` | `X-Bungalow-Proxy-Secret` | the header the proxy sends it in |
| `BUNGALOW_UPSTREAM_TIMEOUT_S` | `0` | idle-gap timeout between streamed chunks; `0` disables it (Cancel is the escape) |
| `BUNGALOW_MAX_UPLOAD_MB` | `20` | per-attachment byte cap; a larger upload is rejected (413). The default: an admin can override it under Uploads on the admin page, up to a ceiling the container's memory sets, no restart |
| `BUNGALOW_PDF_MAX_PAGES` | `20` | pages a PDF may have; more is rejected (413). The default, likewise adjustable on the admin page up to a memory-derived ceiling |
| `BUNGALOW_MAX_IMAGE_DIM` | `2048` | longest side, in pixels, an uploaded image is downscaled to |
| `BUNGALOW_MAX_BODY_KB` | `256` | cap on every request body other than an attachment upload (those have `BUNGALOW_MAX_UPLOAD_MB`); a larger body is refused (413) |

The shipped `compose.yml` binds `127.0.0.1:8080` — loopback by default, because a
bare `docker compose up` must never publish an auth-less port on every interface.
It also sets `mem_limit: 4g` on the container (see [Uploads](#uploads) for
what the app derives from it) and `restart: unless-stopped`, so a container the kernel
kills at that limit comes back on its own instead of leaving the deployment
without the app until someone notices — an explicit `docker compose stop`
still holds. Deployment-specific settings (real port, network, header names,
a different memory limit) belong in an uncommitted `compose.override.yml`.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m ruff check . && .venv/bin/python -m pytest tests -q   # backend lint + tests
.venv/bin/uvicorn --factory bungalow.main:create_app --port 8080         # backend
cd web && npm install && npm test                                        # frontend tests (vitest)
cd web && npm run dev                                                    # frontend dev server, proxies /api
```

The tests need no model: the backend suite runs against an in-process fake
OpenAI endpoint, and the frontend suite against a scripted `fetch`. The
running server also serves FastAPI's interactive API reference at `/docs`
(and the OpenAPI document at `/openapi.json`); both sit outside the identity
gate and describe shapes only.

`BUNGALOW_SINGLE_USER=<name>` doubles as the local-dev identity — there is no
separate fake-user mechanism.

## License

0BSD. The bundled fonts under `web/public/fonts/` are third-party work
under the SIL Open Font License, each family with its licence text beside
it; the math renderer, Temml, is MIT.
