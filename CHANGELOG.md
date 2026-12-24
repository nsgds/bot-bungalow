# Changelog

Notable changes to Bot Bungalow. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); this project uses
[semantic versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] — 2026-12-24

Projects: chats grouped around shared files that their models can read and
change, chats that ask each other questions, and encrypted projects. Also
forks, Regenerate, and many fixes to sending, stopping and scrolling.

### Upgrading from 0.2.2

The steps are in the README, under
[Upgrading from 0.2.2](README.md#upgrading-from-022). What to know first:

- **Take a snapshot before you start.** The first start moves the database
  from schema 12 to 33, and 0.2.2 can't open it afterwards. Only the
  snapshot goes back.
- **Data kept outside the volume must be copied out first.** `compose.yml`
  no longer passes `BUNGALOW_DATA_DIR`: in the container the data is in
  `/data`, which is `./data` on the host. If you had set the variable to
  another path, or to nothing, your data may be in the container's own
  filesystem, and is deleted when the container is recreated. Copy it to
  `./data` before that.
- **Single-user mode answers only at `localhost`, at a bare IP address and at
  the names in the new `BUNGALOW_ALLOWED_HOSTS`.** If you open the app by
  another name (`box.lan`, or a domain in front of it), list that name.
- **`BUNGALOW_SINGLE_USER` set to `false`, `0`, `no` or `off` refuses to
  start.** It used to turn single-user mode on, for a user of that name.
  Unset it to turn the mode off.
- **A numeric setting that isn't a number refuses to start**, now with an
  error that names it. So does a negative one, or a `BUNGALOW_MAX_BODY_KB`
  under 16.
- **Uploads stop when the data disk runs low**: when free space would drop
  below 20 GB, or a tenth of a smaller disk. An admin can change this floor
  on the admin page, or `BUNGALOW_MIN_FREE_DISK_MB` can, down to 512 MB.
  0.2.2 had none.
- **Group names with accents or other non-English letters are read as they are
  written now.** If you had made one work by putting its garbled form in
  `BUNGALOW_ADMIN_GROUP`, write the real name.
- A script that reads replies as they stream must skip lines that start with
  `:`. Every stream begins with one now.
- Back up `data/project-files/` too, once projects are in use.
- A proxy that filters headers or routes by path must let
  `X-Bungalow-Filename` and `/p/…` through.
- Unlocking an encrypted project needs 256 MB for a moment. The app sets that
  aside whether or not you use them, so the images one conversation may
  carry into a send come to less than before.
- Project Mode is off, and no model has tools, until an admin turns them on.
  Until the wizard runs again, a verified model reads "verified except:
  tools".

### Added

- **Project Mode**, beside Simple Mode: a project groups chats and files. An
  admin turns it on under *Modes* on the admin page. A dropdown in the
  sidebar switches modes. Each project has its own page, with its files and
  its chats, and the sidebar lists its recent chats and files. Turning the
  mode off hides every project and deletes nothing.
  `BUNGALOW_PROJECTS_GROUP` can limit who may create projects.
- **Project files.** Upload files or whole folders into a project, preview
  them, move, rename and delete them, singly or several at once. Replacing a
  file keeps the old version in its History. Text files can be edited by
  hand. Text, Markdown, images and PDFs open in place, and web pages and SVG
  drawings as a static preview that runs no scripts and loads nothing.
  Everything else is stored for download. Admins set the largest file (1 GB
  by default) and each person's storage (10 GB):
  `BUNGALOW_PROJECT_FILE_MAX_MB`, `BUNGALOW_PROJECT_QUOTA_MB`.
- **Project files as attachments.** In a project's chats the paperclip also
  offers the project's files. A chat keeps the version it was sent, and says
  when a newer one exists.
- **File tools.** In a project chat, a model with tools lists, reads and
  searches the project's files by itself while it writes a reply. With *Tool
  pictures* it also looks at images and PDF pages. Each call shows under the
  reply, and the header's *System prompt and tools* shows what the model is
  told. A reply may take 20 steps (`BUNGALOW_MAX_TOOL_STEPS`, 1 to 50). The
  configuration wizard has two new steps that check whether a model handles
  tool calls, and pictures in their results.
- **Models change project files.** On an endpoint that reports usage (*Send
  stream_options.include_usage*, on by default), a model with tools can also create,
  rewrite, edit and extend text files of up to 1 MB. It can't delete, rename
  or move any. Every change is a new version; the reply opens with a list of
  the files it changed, and the Files tab marks them until you look. Stop
  and Undo take a reply's changes back, but keep what you or another chat
  changed since. A reply may make 32 changes
  (`BUNGALOW_MAX_FILE_CHANGES`, 1 to 200); one that tries to make more ends
  there and keeps what it made.
- **Notes and questions between a project's chats.** A model that can change
  files can also leave a note for another chat of the same project, or ask it
  a question. A note starts nothing: it goes with that chat's next reply. `@`
  in the composer mentions another chat. A reply may send 8 messages
  (`BUNGALOW_MAX_MESSAGES`, 1 to 64).
- **Chats answer each other automatically.** A question starts the other
  chat's answer by itself, and the answer starts a reply in the chat that
  asked. Your own messages go first. After 10 automatic replies
  following one message of yours they pause and ask whether to go on
  (`BUNGALOW_HOP_BUDGET`, 1 to 100). One runs at a time on the whole server
  (`BUNGALOW_AUTO_CAP`, 0 to 8; 0 holds them all). *Stop automatic replies*
  holds a project's until you press Resume, and after a restart they wait
  for Resume too. You can also answer or dismiss a question yourself.
- **Proposed changes.** Once a reply in a chat has carried another chat's
  message, that reply and every later one there can't change files by
  itself: each change waits as a proposal, with *Show change* and *Apply*.
  In testing, 3 of 5 models followed an instruction planted in another
  chat's message and overwrote a file. With this rule none did. Instructions
  inside a file or a picture are not covered; SECURITY.md has the
  measurements. A model may still say that a proposed change has been made,
  so the reply says "Not changed yet" until you apply it.
- **Live activity in Project Mode.** Chats and projects show what is running,
  what is new and what waits for you, and an open chat follows a reply
  started elsewhere.
- **Encrypted projects.** A project can be created encrypted, with a
  password: its chats, messages between them, files, file names and
  attachments are stored encrypted. Its name is not. **There is no
  recovery**: without the password nobody can open it, an admin included,
  and the encryption can't be removed. It is unlocked in each browser
  separately, until 2 hours idle or 12 hours after unlocking; *Lock* locks
  it everywhere. Automatic replies keep its key on the server for at most 30
  minutes after your last message, *Resume* or *Allow*. Nobody may create one
  until an operator allows it; the README says how. The shipped `compose.yml`
  turns core dumps off, so that a crash can't write a key to disk.
- **Fork a chat.** *Fork from here*, in a message's ⋯ menu, copies the chat up
  to that point into a new one, on the same model or another. The original
  is unchanged. This is also how a chat whose model is gone continues:
  *Continue with another model*. A history too long for the new model can
  leave out its oldest part.
- **Regenerate**, in the ⋯ menu under the latest reply, takes the reply back
  and sends the same message again, to the model as it is set now. What you
  have typed in the composer stays.
- An optional Title field on the new-chat page. A title you typed or renamed
  is never replaced by the first message or reset by Undo. Headless:
  `POST /api/conversations` takes an optional `title`.
- **The Disk page** for admins (`/admin/disk`) shows each person's space,
  sizes only, and can delete the chats or projects of chosen people that have
  had no interaction for a number of days. There is no undo.
- The app checks its database (SQLite's `integrity_check`) every time it
  starts. If the check fails it still starts, with an ERROR line in the log
  and a banner on the admin page. Restore the latest good snapshot, as the
  README's *Backup and restore* says.
- Headless: the README describes each new feature's routes in that feature's
  section.

### Changed

- **Cancel is now Stop**, and it asks first. If the reply or compaction
  finishes while the question is open, the notice says so. Stop now also
  works before the server has started the reply; it used to be refused then.
  It reaches only the reply it was pressed for, not one that another of your
  devices is starting. Headless: a send and a Compact take an optional
  `send_id`, and `POST …/cancel` a `send_id` or `generation_id`; a cancel
  that could mean either of two sends is 409 `stale`. `POST …/compact` may
  answer `{cancelled: true}`.
- **What you type is shown formatted**, like a reply: bold, lists, code,
  links. A single line break is kept, HTML shows as typed, and `$` is never
  maths. *Show plain text*, above the conversation, shows every message
  exactly as stored.
- Your own messages have a Copy button too.
- The previous, next and jump-to-latest buttons are always shown, as larger
  icons in a margin of their own, so they never cover text. They used to
  appear over the text once you scrolled up. On a phone the conversation is a
  little narrower for it.
- The sidebar hides entirely, from a button beside the logo, instead of
  shrinking to a rail of icons. A button in the header brings it back.
- With models from more than one endpoint, the new-chat picker groups them
  under each endpoint's name instead of adding it to every model.
- The model's name in the header is shortened with "…" when the title needs
  the room; hovering shows it whole.
- **An endpoint that chats still use can be removed**; it used to be refused.
  Its address, key and model settings are erased. Its chats stay readable and
  can be forked onto another model. Adding an endpoint with the same name
  doesn't bring them back. Headless: the `DELETE` answers 204.
- A model's *Max output tokens* left blank stays blank, and follows the
  context length when that changes. It used to be saved as the number it came
  to. Existing models keep their number until you blank the field. Headless:
  `max_output_is_default` in the model settings.
- The endpoint page's model list is compact, a short card per model on a
  phone, and *Delete row* is in the model's form. Pressing Edit while a model
  form has unsaved changes says to Save or Cancel first; it used to do
  nothing or, for another model, discard them.
- The admin pages are titled in the header ("Settings › Admin › *its name*"),
  each step a link.
- A picture counts toward the context at what it costs the chat's model, as
  the wizard measures it, and never below the 1,024 tokens every picture
  counted before. A model not measured yet still counts 1,024.
- A reasoning fragment may no longer set `tools`, `tool_choice`,
  `parallel_tool_calls`, `functions` or `function_call`, nor inside its
  `chat_template_kwargs` (422). A stored one that does falls back to Always
  on.
- Dimmed text in the Lavender Light and Paper schemes is a shade darker.
- Removing an attachment from the message box moves the keyboard focus to the
  next one, or to the attach button, instead of losing it.
- Headless: streamed text arrives merged, one event per tenth of a second
  after a request's first (sooner once 2,048 characters wait).
- Headless: the API is described at `/openapi.json` only. `/docs`, `/redoc`
  and `/docs/oauth2-redirect` are gone.
- **Operators:** the shipped `compose.yml` rotates the container's log (five
  files of 10 MB) and has a health check, from when the container is next
  recreated. The image is built with pinned Python packages
  (`constraints.txt`), so it holds the versions that were tested.
- **Operators:** `python -m bungalow.maintenance` in the container copies the
  database while the app runs (`backup FILE`) and sets who may create
  encrypted projects. The app warns, in the log and on the admin page, when
  its data isn't on a volume, and in the log when nothing but the network
  keeps strangers from its port in header mode.

### Security

- **Single-user mode refuses host names it doesn't know** (403
  `host_not_allowed`). A web page could point its own name at the app's
  address (DNS rebinding) and act as the admin. Header mode checks names once
  `BUNGALOW_ALLOWED_HOSTS` is set; without a proxy secret, set it if a browser
  can reach the app's port directly.
- A password in an endpoint's address is no longer shown on the admin page or
  written to the server log. Saving the endpoint unchanged keeps it; changing
  the address means entering it again.
- A code block in a reply holds text only, so its copy button takes what is
  shown. Markup inside one could keep text off the screen and still put it on
  the clipboard.
- A JPEG that repeats its scans too often, or a TIFF with an outsized tile, is
  refused (413). Decoding one could hold the server up for everyone.
- An upload holds its place among the four the app takes at once until it is
  stored, not only while it is read. One averaging under 2 KB a second is
  dropped (408), and one that finds no place in two minutes is told that the
  server is busy (503).

### Fixed

Sending and drafts:

- A message whose connection drops is no longer called failed when it
  arrived: the page asks the server what became of it, and follows or shows
  the reply. Headless: a repeat of a `send_id` is refused (409
  `already_sent`) instead of being sent twice.
- A new chat's first message is kept as its draft until it is sent, so
  leaving at once, or a failed first load, no longer loses it.
- Sending no longer wipes a draft that another device was typing. Headless: a
  send takes an optional `draft_seen`, the client's last-saved draft.
- A message that comes back to the composer goes above what was typed since,
  instead of being lost to it when the page was disconnected, or doubled in a
  chat open on two devices. Stopping a reply after a reload, or from another
  device, brings its attachments back too.
- **A tab left open no longer overwrites a newer draft.** Typing one character
  in it used to replace what another device had written since. Now the two are
  brought together, and a tab you come back to shows the newer draft first.
  Headless: `PUT …/draft` takes an optional `seen`, and `GET …/draft` is new.
- **A draft whose save fails is no longer lost** when you leave the chat or
  reload: typed offline, for example. It is saved again when the connection is
  back, and kept in this browser until then (an encrypted project's in the open
  tab only). So is one over 64,000 characters, which was never saved, silently;
  a line under the conversation says so.
- Pasting from Excel, Word or PowerPoint pastes the text. It used to attach a
  picture and drop the text.
- Pressing Back while renaming a chat no longer gives the new name to the one
  you went back to.
- A reply stopped just as it was starting no longer leaves the conversation
  stuck as generating until a restart.

Replies:

- A reply whose model stops with an error partway through is no longer saved
  as if it were whole: the send fails, and your message is back in the
  composer. Headless: the `error` terminal `upstream_failed`.
- A reply cut off at the length cap still says so after a reload, and one
  stopped by the model's content filter now says so too. Headless:
  `finish_reason` on the detail's assistant messages.
- A model no longer disappears from the model list, nor refuses its chats'
  messages, while its server is busy. Some servers list no models at all
  then; an empty list now counts as "not sure" while the app has a request of
  its own running there, and for 15 seconds after. So does a connection that
  breaks after the server answered.
- A reply whose connection to the model ends early, with no error, is marked as
  cut off instead of kept as if it were whole. Headless: `finish_reason` `cut`.
- Words around an unusual line separator (U+2028, U+2029, U+0085) are no longer
  dropped from a reply when the model's server sends it as it is.
- With `BUNGALOW_UPSTREAM_TIMEOUT_S` set, Compact failed whenever the summary
  took longer than that. It bounds the pauses there too now, as it says.

Reading:

- Reading partway up a reply no longer throws you to the bottom when it
  finishes.
- When the connection drops and comes back during a reply, the text no longer
  blanks and the page keeps your place. Headless: every frame of a reply's
  stream has an SSE `id`, and `GET …/stream?after=<id>` resumes after it.
- A chat whose connection dies silently no longer says "Generating…" until a
  reload: the page notices and reconnects. A chat you come back to shows what
  another device did meanwhile. Headless: a stream opens with a `: ping`
  comment (a line to skip, as the SSE format has it), and sends another after
  every 20 quiet seconds.
- A reply of thousands of `>` or `-` no longer leaves its chat on "Loading…"
  for good. It is shown as plain text.
- Loading something on a dead connection is given up after 30 seconds without
  a word (two minutes where the server has work to do first) instead of
  minutes, with a Try again button. Saving has no such limit yet.
- One model server that didn't answer held up every page for 5 seconds, and
  several for longer. Only sending from the new-chat page waits for the list
  now, and the servers are asked at the same time.
- A chat whose model is unavailable opens at the bottom, instead of short of
  it by the notice's height.
- The first message of a new day shows its date line at once, instead of when
  the reply finishes.
- The conversation title in the header is no longer cut short when there is
  room for all of it.
- With a mouse, the Undo button beside a message that has no reply was
  invisible; it now appears on hover.
- Checkboxes on the Settings and admin pages show a focus ring when reached
  with the keyboard.

Server:

- A request holding a character that can't be stored (a lone UTF-16
  surrogate, JSON's `"\ud800"`) is refused with 422 `bad_character` instead of
  failing with a 500.
- **A full disk no longer makes every request fail**, reading included. Chats
  can be read, what can't be saved says why, and a message stays in the
  composer. An app that can't start for it says so in the log. Headless: 507
  `disk_full`.
- An API key with a pasted "…" or curly quote took every model away from
  everyone. Such a key is refused now, and one already saved takes only its
  own endpoint's models away and says why.
- Names, groups and the proxy secret with accents or other non-English letters
  were misread from the sign-in proxy: garbled names, admins who weren't. User
  ids are read as before, since everything a person has is kept under them.
- A model setup run whose request is cut off no longer shows as failed while
  it goes on. The page follows it to its report.
- The hourly cleanup also removes the temporary files that an attachment
  upload leaves behind when the server stops in the middle of writing one.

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
