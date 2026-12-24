# Changelog

Notable changes to Bot Bungalow. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); this project uses
[semantic versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- An optional Title field on the new-chat page. Left blank, the title comes
  from the start of the first message as before. A typed title — or one
  renamed later — is never replaced by the first message or reset by Undo;
  only an automatic title is. A typed title is kept, like the message
  draft, if you leave the page before sending. Headless:
  `POST /api/conversations` takes an optional `title`.
- **Project Mode** beside Simple Mode: a project groups chats. It is off
  until an admin turns it on, under a new *Modes* section at the top of the
  admin page: a new install, or one upgraded from 0.2.2, offers Simple Mode
  only. Turning it off hides it from everyone — its pages and chats say it
  is turned off and can't be opened — and deletes nothing: a reply already
  being written still finishes and is saved (one reading project files
  with tools stops at its next step and is removed, its message returned;
  an automatic reply between chats stops at once, and what waits pauses),
  and turning it back on brings everything back as it was. A dropdown at
  the top of the sidebar switches modes and goes to that mode's home (a new
  chat, or the new Projects page); the mode stays on Settings and the other
  pages that belong to neither, and the logo goes to the current mode's
  home. In Project Mode the sidebar is tinted and projects are listed as
  cards with their chat count and last activity (a message in any of its
  chats, a rename, deleting one of its chats, or any change to its files).
  A project's page lists its
  chats, starts a new one and deletes the project with its chats; the
  header leads back up ("Projects › Garden › Beds", each step a link; on a
  phone only the nearest step); a chat in
  a project is otherwise an ordinary conversation, sent exactly as a Simple
  chat is (save the notes other chats of the project leave it, below).
  `BUNGALOW_PROJECTS_GROUP` can limit who may create projects.
  Headless: `/api/projects` (CRUD and `…/conversations`), `project_id` on
  `POST /api/conversations`, `GET /api/conversations/{id}/meta`; `GET
  /api/me` adds `may_create_projects` and `modes` (`{project}`); `GET` and
  `PUT /api/admin/modes` (`{project}`) read and set the switch; while it is
  off, every route under `/api/projects`, `GET /api/storage`, a project
  chat's routes, `POST /api/conversations` with a `project_id` and a
  project chat's attachments answer 403 `project_mode_off`; `GET
  /api/conversations` lists Simple chats only.
- **Project files.** Each project keeps its own files in folders, on its
  page in a Files tab beside a Chats tab. Upload files or a whole folder, from the pickers or by dragging them
  onto the page; they upload one at a time and keep going while you are
  elsewhere, with progress on the project's sidebar card. A name already
  taken asks Replace (a new version), Keep both or Skip, with "do the same
  for the rest" of that upload; a dropped folder merges into a folder of its
  name. Files open in place with a preview — text (Markdown rendered, with
  a Source switch), a scaled-down image, a PDF's first pages — or, for
  archives, Office documents, oversized images and other binaries, a card
  saying why the file is stored only; downloads always save as a file.
  History lists a file's versions to view, download, restore or delete.
  Deleting a file, a folder or the project deletes its files at once, after
  a confirmation naming the space it frees. Each person has a storage quota
  across their projects (identical files count once) and each file a size
  cap; names that differ only by case, width or invisible characters count
  as the same name, and a name needs a visible character. Previews are
  cached with limits of their own — about 64 MB of pictures per PDF, 8 GB
  in all, the least recently used removed first. Admins set the per-file
  cap, the quota and a free-disk
  floor under a new *Project files* section of the admin page
  (`BUNGALOW_PROJECT_FILE_MAX_MB`, default 1024; `BUNGALOW_PROJECT_QUOTA_MB`,
  10240; `BUNGALOW_MIN_FREE_DISK_MB`, 20480), and see the totals across all
  users there (the preview cache as last measured, with when) and each
  person's on the new Disk page (below). An environment
  default outside a setting's bounds, the upload caps' included, is held to
  them, as the field says. An hourly janitor
  removes abandoned uploads, leftover files and unused previews, and pauses
  — saying so on the admin page — rather than delete many files the
  database does not know; the Disk page's review of those files, or
  `python -m bungalow.filestore orphans [--delete]` from a shell, is the
  way past it. The README's departed-user procedure now removes a user's project
  files too, and describes the backup and restore order. Headless:
  `/api/projects/{id}/files` (a raw `application/octet-stream` upload with
  `X-Bungalow-Upload: 1` and `X-Bungalow-Filename`), `…/folders`,
  `…/files/check`, `…/entries/{id}`, the versions, download and preview
  routes, `GET /api/storage`, `GET /api/projects/{id}/delete-summary`; the
  admin settings carry the three new keys and a `storage` object.
  **Any file of a project can be attached in any of its chats:** in a
  project chat, and on a project's new-chat page, the
  paperclip offers *From this device* and *From project files* — a picker
  over the project's folders, each file with its rough token cost, and what
  the chat's model can't take shown disabled with the reason. A file picked
  from the device, dropped or pasted is saved into an `Uploads` folder
  first, then attached; a name already there is asked about as on the Files
  tab, and Skip attaches nothing. A file still uploading when you leave the
  chat keeps uploading into `Uploads`, unattached. Attaching checks the file
  against the chat's model and refuses with the numbers — too big for its
  context, text over the upload cap, a PDF past the page limit, pictures
  more than one message can send; images and PDFs need a model that sees
  images, and stored-only files can't be attached (a dropped one is still
  saved). Text may be UTF-8, or UTF-16/UTF-32 with a byte-order mark, and
  reaches the model as UTF-8. A chat keeps the version it was sent:
  replacing, moving or deleting the file changes nothing it sends, its
  attachments say when a newer version exists (with a link to the file),
  and the viewers show what the model saw and where the file is now.
  Deleting a file or a version also takes it out of messages not yet sent,
  and a version's delete confirm names the chats that keep it; Undo, a Stop
  or a failed send that brings a sent message back drops an attachment
  whose file or version was deleted since, frees its space and says so
  (headless: Undo's `dropped`, and `dropped_attachments` on the send's
  terminal, `[{id, filename, why}]`). The pictures
  a project image or PDF is sent as are kept apart from the previews,
  outside every quota, and made again when missing or empty (after a
  restore or a crash); the
  Disk page shows their size, and the janitor removes those no chat uses.
  The project's Chats tab lists the models its chats use. Headless: `POST
  /api/projects/{id}/files/{file}/versions/{version}/attach`
  (`{conversation_id}` or `{endpoint_id, model}`), whose id a send in that
  project's chats takes like an upload's; every attachment carries `project`
  (`{project_id, file_id, number, latest, newer}`, null for an upload); a
  version in History carries `chats_keeping`.
- **File tools in project chats.** In a project chat whose model has tools,
  the model lists, reads and searches the project's files on its own while
  it writes a reply — only that chat's project (and changes its text files,
  below). `list_files`
  shows every file with its type, size, rough token cost and version, and
  why an image, a PDF or a stored-only file can't be read (images and PDFs
  are for attaching); `read_file` reads a text file by lines (200 by
  default, at most 2,000 a call, always the current version, no line numbers
  added); `search_files` finds a phrase literally, ignoring case (up to 100
  matching lines, stopping at 64 MB or 2 seconds). No model has tools until
  an admin turns them on: the configuration wizard gains an eighth step,
  *Tool calls* (about 50 requests in all now, with a plain request as the
  control, so a busy model is never recorded as refusing tools — nor is a
  rate limit's 429, or a refusal after the same level's first try had
  worked), and the model form a *Tools* box, warning under it when the last
  check found the model doesn't handle tool calls, with a Tools column in
  the models table. Every model starts without tools, and a row verified
  before reads "verified except: tools" until the wizard runs again. A reply
  takes the steps it needs — a step is a request that called tools — up to
  20 by default, set from 1 to 50 under a new *Project chats* section of the
  admin page (`BUNGALOW_MAX_TOOL_STEPS`), then answers; at most 8 calls run
  in a step, the same call a third time ends the reply (the model's results
  say so at the last step and at a repeat), and results are capped at 32,768
  characters and share the room the conversation has left, counted
  conservatively (a digit, a symbol or a CJK character a token each) so the
  next request fits. While it runs each call is a line under the reply and
  the indicator counts the steps ("3 of up to 20 steps"), and a wait before
  a later step reads "Waiting to continue…"; with Streaming off each step
  appears once its calls have run. Afterwards the steps fold into one line
  above the answer ("3 steps · read 2 files, 1 search") whose calls open to
  their arguments and results as plain text. Stopping such a reply removes
  it whole, every step, and returns the message to the composer; so does
  every early end, each with a notice saying why — the model failing
  partway, the step limit (telling an admin where to raise it), a repeated
  call, running out of room (offering Compact when it can run; also when the
  engine itself refuses a later step as over its window and names why), a
  call cut off at the output cap, and Project Mode turned off, which stops
  the reply at its next step. A reply a crash left part-way through its
  steps is taken back to the draft at the next start. What a model read
  stays in the chat — counted toward its context until Compact, stored until
  the chat is deleted, even after the file is. Which chats read files shows
  under the model picker on a project's new-chat page, as "(reads files)"
  beside the models in its Chats tab, and in every project chat's *System
  prompt and tools* viewer, which shows the tool definitions as sent. A chat
  whose model gains or loses tools says so above the composer, and one that
  lost them sends its earlier steps as text. Compaction sends tool steps as
  text and asks the summary to keep what was learned from the files.
  Headless: the stream's `step`, `tool_call` and `tool_result` events;
  `turn_id` and `steps` on `done`, `steps` on every send terminal, the early
  ends `step_limit` (with `limit`), `loop_guard`, `out_of_room`,
  `tool_call_cut_off` and `project_mode_off` (buffered: 422, and 403 for the
  last); the wait line's `notice` carries `step` before a later step, and
  `tools_flattened` is new; the buffered 201's `turn_id` and
  `step_messages`; every message's `turn_id` and tool fields (`tool_calls`
  on a step row; `tool_call_id`, `tool_name`, `tool_status` and
  `tool_summary` on a `tool` row, whose text the detail clips to 2,000
  characters with `content_chars`, served whole by `GET
  /api/conversations/{id}/messages/{message_id}`); the detail's `tools` and
  `tools_changed`; `tools` on `GET /api/models` and on the admin model rows,
  and the model `PUT`'s optional `tools`, kept when omitted;
  `max_tool_steps` in the admin settings.
- **Pictures from project files in project chats.** A model with tools
  that an admin has also given *Tool pictures* (and that sees images) gets
  a fourth tool, `view_file`: it looks at a project image, or at chosen
  pages of a PDF ("5-8", "3", "1,4,9"; the first 4 when none are named, at
  most 8 a call), as the same pictures an attachment is sent as, at the
  attachment size. Only the pages asked for are rendered — the admin's
  per-PDF page limit doesn't apply to viewing — in the same limited
  renderer, with about 40 seconds for eight pages; a Stop lets a render
  already running finish, and its pages are reused. A step shows at most 16
  pictures and a reply 32, within the room the conversation has left and
  what one send can carry — each picture reckoned at the model's own count
  even when its engine counts a picture for less, so a reply is shown fewer
  pages rather than running out of room after the renders; when fewer fit,
  the model is shown what fits and told how to see the rest; once a reply's
  pictures are used up (its 32, or what one send can carry), later calls
  are answered at once without running, and a reply that keeps asking ends
  with a notice naming which limit it reached rather than as a repeated
  call. `list_files` then
  marks images and PDFs "view_file shows it", and `read_file` points at it.
  Viewed pictures stay in the chat like attachments: sent again with every
  later request and counted toward its context until Compact, which sends
  them as notes and asks the summary to keep what was seen; and a version a
  model viewed keeps counting toward its owner's quota until that chat is
  deleted (a version's delete confirmation already names the chats keeping
  it). The step's chip reads "Viewed report.pdf, pages 5–8 of 200" and,
  opened, shows the pictures as thumbnails, loaded only then; the fold
  counts "viewed 2 files"; a PDF card and page viewer holding only some
  pages say which ("pages 5–8 of 200", "Page 5 of 200") and their arrows
  walk those pages. A chat whose model loses vision, tools or the picture
  setting sends its earlier pictures as notes, and the turns that called
  `view_file` as text. A viewed picture that can't be made again is sent as
  a note, with a notice naming it as one the model viewed. The new-chat hint
  reads "Reads this project's files and sees pictures." when the model has
  tools, tool pictures and vision, and the *System prompt and tools* viewer
  names `view_file`. The configuration wizard gains a
  ninth step, *Tool pictures*, run only when the vision and tool-call
  checks passed: a tool result carrying page-sized pictures (and, in the
  last round, a square one, the largest a copy can be), after a control
  whose result says no picture could be loaded, three rounds at each level
  the tool-call step tries; it passes only when the model names every
  picture's colours in order, and no colour a picture lacks, at every level,
  and doesn't guess for the control (an answer of colour names, or two of
  its colours with no refusal), and it measures the most one picture
  costs the model (against the same result as text alone).
  The model form gains a *Tool pictures* box under Tools, with that cost
  beside it and a warning when the last check found the model doesn't see
  pictures in tool results; a row verified before reads "verified except:
  tool pictures" until the wizard runs again, which it should also do after
  any change to a model's engine or chat template, and a row counting
  pictures below the last measured cost is not verified. Headless: a tool row's
  `attachments` (each with `origin: "tool"`; a PDF's document row adds
  `page_total`), `pictures_exhausted` (`"reply_limit"` or `"byte_room"`) on
  a `loop_guard` or `step_limit` end that came from asking for more
  pictures, `pictures_viewed: true` on an `out_of_room` end after the reply
  showed pictures, `tool_pictures` (as offered: with tools and vision) and
  `picture_tokens` on `GET /api/models` and on the admin model rows,
  `picture_tokens` on the conversation detail, the model `PUT`'s optional
  `tool_pictures` and `picture_tokens`, kept when omitted, and the wizard's
  `tool_pictures` step with both in its proposal.
- **Models change project files.** In a project chat whose model has tools,
  on an endpoint that reports reply length (*Send include_usage*, on by
  default — without it a change cut off at the output cap couldn't be told
  from a finished one), the model can also change the project's text files:
  `write_file` creates a file or replaces all of it, `edit_file` replaces an
  exact passage (once, or every occurrence), `append_file` adds to the end
  (creating the file), the first and last making any folders missing from
  the path. Text files only, up to 1 MB (the file before an edit or an
  append too), in that chat's own
  project; nothing is deleted, renamed or moved, and no prompt or setting is
  touched. Every change is a new version — the earlier ones stay in
  History, which names the chat that wrote each ("v4 · edited by
  “Planner”", linked) — counted toward the project owner's quota; an
  existing file keeps its encoding, byte-order mark and line endings, and
  the bytes outside an edit stay exactly as they were. A reply may make 32
  file changes by default (each new version, and each folder made for one),
  set from 1 to 200 beside the step limit under *Project chats*
  (`BUNGALOW_MAX_FILE_CHANGES`); the change that takes the last one says so
  as it is saved, telling the model not to change files again in that
  reply but to answer, saying what it changed and what is left (a model
  that does answers with no "Not written" lines), and **a reply that tries
  to change more anyway ends there and keeps what it made** — no further
  request, its steps kept without an answer, the message not returned, the
  step that tried stored together with what marks the reply as kept, so
  neither a crash nor a Stop straight after can take it back — with the
  notice "This reply stopped at its limit of 32 file changes. The files it
  changed are kept; ask for the rest in your next message." (likewise, told or not, when a change call
  past the limit comes at the step limit or repeats a third time); the next message goes to the model with
  that reply as it is, and Undo takes it back like any other. An edit that would grow a file past 1 MB is refused before
  it is made. A step's changes are stored with the step, each
  checked against the file as it then is (an edit whose file changed
  meanwhile is refused so the model reads it again), and a read, list,
  search or view after a change in the same step runs in the next step
  instead, so it sees the change — shown muted, never as a failure. **Stop,
  every other early end and Undo take the reply's file changes back with it**,
  the sweep of a reply a crash left unfinished included: each file goes
  back to its version from before the reply, and a file the reply created
  is deleted with all its versions (and the folders it made, once empty) —
  unless you or another chat changed it since, when it stays as it is, or
  goes back to that later change when the reply wrote on top of it; a file
  the reply created that you renamed or moved since stays too, and so does
  everything in a folder the reply made that you renamed or moved. What the
  reply wrote stays in History, marked undone. Stop's question counts the
  files changed and created; Undo asks the server first and says what will
  happen to each file, and changes nothing if that no longer holds when you
  confirm; the notice after names every file, each a link to it, and an
  early end says "Your message is back in the composer." with those
  sentences in place of "Nothing was kept". A reply whose changes couldn't
  be taken back just then stays, and says Undo will retry. Deleting a chat
  takes back a still-unfinished reply's changes and keeps finished ones.
  A callout at the top of a reply that changed files names each file with
  its version ("Changed notes/plan.md v5 · Show changes · Open", up to
  three, then "and 2 more") and shows the reply's whole change to it; the
  steps line counts changes first ("4 steps · changed 2 files, created 1 ·
  read 2 files"),
  and a write's chip opens to its arguments as text, its own Show changes
  and Open in Files. The file viewer gains *Changes* beside its view switch
  — a version against the one before it, a line diff loaded only when first
  used — and the Files tab and an open file refresh when a reply changes a
  file or the tab comes back into view. Labels say which chats change
  files: "Reads and changes this project's files on its own." on the
  new-chat page, "(reads and changes files)" in "Models used here", and the
  *System prompt and tools* viewer. Later requests send a saved write's
  content as a short stand-in ("[120 lines, 3.2 KB, saved as version 4 of
  notes/plan.md; read_file shows them]"), so a file written in parts
  doesn't fill the conversation, and a big write in a fairly full chat is
  judged by its stand-in; a write that wasn't saved goes whole, as the
  model is asked to send it again. The chat keeps the whole call, and
  compaction's summary is asked to keep which files were changed and how.
  Headless: `tool_result` adds `change` (`{file_id, action}`) and
  `deferred`; `cancelled` and every send `error` add `files` (`{undone,
  to_later, removed, kept, lost, dropped}`) or `files_pending`, and the
  buffered bodies the same; the change limit's end is a `done` with
  `content: ""` and `notices: [{code: "changes_limit", detail}]`, buffered a
  201 with `assistant_message: null` and that notice in `notices` (an internal failure of a reply that changed files
  answers a JSON 500 with them); a send or compaction that first took back
  an earlier unfinished reply opens with the notice `earlier_reply_undone`
  (with `files`), answers 503 `busy` when it couldn't, and carries that
  notice on every answer after it — a refusal, a buffered body or a
  terminal before the notice as `notices: [it]`; `GET
  /api/conversations/{id}/file-changes` (`{turn_id, running, files,
  digest}`), whose `digest` Undo's body takes as `files` (409
  `files_changed` when it no longer matches, 503 `busy` when the files
  can't be locked), and Undo's answer adds `files`; a write tool row's
  `change`, `tool_status` `deferred`, a write call's `arguments` clipped to
  2,000 characters in the detail with `arguments_chars`, and `GET
  …/messages/{message_id}` serving a step row's `tool_calls` whole; a
  version's `writer`, `undone`, `previous_id`, `parent_version_id` and
  `turn_base_version_id`; `tool_writes` on `GET /api/models`;
  `max_file_changes` in the admin settings.
- **Notes between a project's chats.** A project chat whose model can
  change files can also leave notes for the project's other chats: two
  more tools, `list_chats` (each chat's number, title, model, prompt name,
  whether it can use tools and send messages, and which one is itself) and
  `send_message(to, text, wants_reply?)`, which addresses a chat by its
  number (`#3`), its exact title or a mention, up to 64,000 characters. A
  note starts nothing: it is held until the reply that sent it finishes (a
  reply stopped or taken back has sent nothing), then waits in the other
  chat until you next send a message there, which carries every waiting
  note that fits, oldest first, ahead of your text — each labelled as
  coming from that chat's model, not from you, and fenced so nothing in it
  can pass for a label or for your words, chat-template control text in it
  or in the sender's title broken up whatever model family the recipient
  runs (Gemma's `<|turn>`, Qwen's `<|im_start|>`, `[INST]` and the rest of
  that shape). No reply is ever generated for a note; with `wants_reply`
  the message is a question instead (below). A line above the
  composer says what waits ("2 notes from other chats will go with your
  next message · Show"), each with **Don't send**; Send works with nothing
  typed to pass them on (such a message titles nothing; the first one you
  write titles the chat); notes that don't fit the window keep waiting and
  the message says so, but a note never stops your own message, and
  Compact counts them without ever being blocked by one too big to fit; a
  message that carried notes and was killed before its reply started keeps
  them, read, when the app starts again. The notes show at the top of the
  message that carried them; the sending reply's steps show each one ("Sent to
  Researcher · waiting", then "read", or why it wasn't delivered) and the
  fold counts them ("sent 2 notes"). A reply may send 8 by default, set
  from 1 to 64 as *Messages per reply* under *Project chats*
  (`BUNGALOW_MAX_MESSAGES`); the same note twice in a reply is refused, and
  a third time ends the reply like any repeated call, as listing the chats
  a third time does. Stop, every other
  early end (save the file-change limit's, which keeps the reply) and Undo
  withdraw the notes a reply sent that no chat has carried yet, and their
  questions say so; taking back a message that carried notes puts them
  back to wait; deleting a chat withdraws what is on its way to it and
  what it sent that no chat has carried yet (and a note of its that a reply
  was carrying, once that reply is taken back). **@-mentions:** in a project
  chat's composer (and on its new-chat page) `@` opens a list of the
  project's other chats — keys and pointer, a one-line header saying the
  model decides what to send, and in a chat that can't message an
  explanation instead — and a pick inserts `@[#3 Researcher]`, the text the
  model receives, read back by a "Mentions: @Researcher" line and drawn as
  a link to the chat in the conversation; a mention sends nothing. A
  project's Chats tab lists its **recent notes** (the latest 50, read-only).
  A note can reach only a chat of the same project, never another project
  or another person's chats. Headless: the two tools; the detail's
  `waiting_mail`, `context.waiting_mail_estimate` and `tools_changed`
  `messaging`; a start row's `origin` and `mail` and a tool row's `sent`
  (each a note `{id, number, kind, state, hold, reason, asked, from, to,
  request_number, text, text_chars, created_at, queued_at, delivered_at,
  read_at, closed_at}`), a `send_message` call's arguments clipped like a
  write's; a send with `content: ""` when notes wait (422
  `mail_does_not_fit` when none fits), the `mail_left_waiting` notice, the
  `mail_unavailable` error (buffered 409) and `tool_result.sent`; a
  `loop_guard` end's `repeated` (`file_call`, `message` or `list_chats`);
  `GET
  /api/projects/{id}/mail?view=recent`, `GET /api/mail/{id}` and `POST
  /api/mail/{id}/dismiss` (409 `not_waiting`); `GET …/file-changes`' `mail`
  and `mail_digest`, which Undo's body takes as `mail` (409
  `mail_changed`); `max_messages` in the admin settings.
- **Questions between a project's chats, answered by your click.** With
  `wants_reply`, `send_message` asks another chat of the project a
  question; like a note it goes once the asking reply finishes, and the
  model is told the other chat will answer, and that the answer comes
  back as a message. A question to a chat whose model is
  disabled or gone is refused (a note to it still goes). In the chat
  asked, each question waits above the composer — "Question from Planner"
  — with **Answer** (a message with nothing typed that carries it),
  **Answer with a note…** (a strip over the composer; your next message
  carries it with your words) and **Dismiss** (after a confirm; the asking
  chat is told no answer will come, and the question stays in view,
  marked, until the next message). The reply is the answer: its final
  text, clipped at 64,000 characters, or a stand-in when it wrote none or
  stopped at its file-change limit, sent back in the same commit that
  lands it; a line under it reads "Sent
  to Planner as its answer · Open Planner". A chat answering a question
  writes the answer as its reply: sent with nothing typed, its message
  ends by asking the model to answer
  Planner's question now as its reply, `send_message`'s description says
  so, and a message it tries to send the asking chat while answering is
  refused and never sent, telling it that any question back goes in the
  answer (messages to other chats go as ever). A question never rides a
  message not sent for it, and only such a message answers it. The answer waits in the chat that asked
  ("Researcher answered; the answer goes with your next message · Send
  now") and goes with its next message, labelled as another chat's answer;
  a question dismissed, or whose chat is deleted first, sends the asking
  chat an update from the app instead. A reply that asks other chats while
  answering leaves its question waiting ("Planner's question waits for the
  answers this reply asked for"); when their answers come back they go
  only with a reply sent for that question, from a line saying "The
  answers this chat asked for have arrived. The reply you send with them
  goes to Planner as its answer · Send now · Answer with a note…", and a
  question asked in turn that closes without an answer lets it go on with
  what it has. Send now carries a reminder from the app pointing at the
  question, so the model knows what it answers, and works with nothing
  left to pass on too (the question asked in turn went back, or you chose
  Don't send on what arrived). Chats also answer and carry on by
  themselves (the next entry); what is described here is how you answer
  by hand, and what a question held back for you waits for. An arrived
  answer too long for the chat's window never holds
  the question up: it goes as a line saying it was too long and left out,
  with its length, the send says so, and Undo puts it back whole. A
  question summarized away (Compact) since it was taken up is restated
  first, as a reminder from the app, in the message that answers it, and
  Compact's summary is asked to keep an unanswered question's number, who
  asked and what. The asking reply's steps read
  "Asked Researcher · waiting to be answered" ("waiting for you to answer
  there" once it is held back for you), then "being answered" and
  "answered", and the fold counts "sent 1 question". A
  project's Chats tab lists **Questions waiting** (with **Open and
  answer**, which opens the chat asked and answers there, and Dismiss),
  **Answers waiting** and **Waiting on other chats**, and its label counts
  them ("Chats · 2 waiting"); each chat row reads "2 questions to answer ·
  1 answer waiting" (a question whose answers have arrived counting once,
  as the tab counts it), and a project chat's sidebar row shows a mail icon
  with the total — counts read with the list, not live. Stopping a reply
  that answered, or undoing it while its answer still waits in the chat
  that asked, puts the question back to wait ("Waiting again: …"), the
  answer taken back (once that chat has read it, or has taken the question
  back with its own Undo, the question stays answered); only what you
  typed returns to the composer. Undo of a reply that asked takes back its
  questions, the ones another chat has taken up included, and the answers
  waiting for them; Undo's question says what arrived with a Send-now
  reply goes back to wait for that question. Deleting a chat
  withdraws the questions to it in every state, telling each chat that
  asked, and its own questions not yet answered; an answer it already
  gave still arrives; and a project chat's delete confirm names what it
  will do ("Delete “Researcher”? Planner's question to it won't be
  answered; Planner will be told. Its note to Critic won't arrive.").
  A note sent asking
  for an answer before this stays a note and can't be answered. A message
  with no mail is sent exactly as before, byte for byte. Headless: `carry`
  on the send (up to 16 question ids; `content` may be `""` with it; 404
  for no question of yours to this chat, 422 `not_a_request`, 409
  `request_unavailable` with its `reason`, the `request_unavailable` error
  when one went at the last moment, `mail_does_not_fit` with `answering:
  true`, and the `mail_left_out` notice); the message shape's `request` /
  `answer` / `notice` kinds, `answered` state, `left_out` hold, `about`
  (its `id` the chat's while it exists), `request_id` and `chain_id`; the
  detail's `inbox` and `answering`, a start row's `answers` and
  `left_waiting`, and `waiting_mail` holding answers and notices too; `GET
  /api/projects/{id}/mail?view=waiting`; `waiting_requests` and
  `waiting_answers` on `GET /api/projects/{id}/conversations`; `POST
  /api/mail/{id}/dismiss` taking a question; `GET
  /api/conversations/{id}/mail-summary`; and in `GET …/file-changes`'
  `mail`, `answered` and `replies`, questions another chat has taken up
  under `withdrawn`, and `closing_for` on what goes back to wait for a
  question.
- **Chats answer each other automatically.** A question one chat's model
  asks another now starts that chat's answer by itself: at once when the
  chat is idle, after its current reply when it is busy. When the answer
  lands, the chat that asked carries on with it in a reply of its own, and
  answers that arrive before that reply starts go in it together. A
  question whose automatic answer is stopped or fails lets the asking chat
  carry on with what it has, and a question asked while answering another
  that closes without an answer in any way (dismissed or its chat deleted
  too) lets the chat answering carry on, so no chat waits forever. An
  automatic reply starts from a neutral bubble
  on your side, "Automatic · answering Planner's question" (or "reading
  Researcher's answer"), holding what it carried, with "automatic ·
  question from Planner" on its meta line. The model reads that it has no
  message from you and is to answer Planner's question now as its reply.
  An automatic reply never touches your draft and never titles a chat, and
  it runs with the chat's own reasoning level and Streaming preference.
  **Limits.** The automatic replies that follow one message of yours (one
  that asked or answered a question) may run 10 times by default, however
  they end once started: an answer that fails counts as one of them, as
  does the reply it starts in the chat that asked, so a model that keeps
  failing still stops there. An answer that can't start at all (its model
  unavailable, its pictures more than one send may carry, no room in its
  chat) runs nothing and isn't counted, but the reply it starts in the
  chat that asked is. Otherwise only ends that need you to go on anyway
  don't count: your own Stop, your message taking over a reply that hadn't
  started writing, a restart or Project Mode off, your own delete or Undo.
  At the limit they pause, and a banner on the project's pages reads
  "Automatic replies paused — the replies that followed “plant beans”
  have run 10 times (about 12 minutes of model time, 14 file changes)",
  with **Allow 10 more** and **Leave paused**. Those replies also share one
  allowance of file changes: as many as one reply may make (32 by default),
  each automatic reply capped at what is left — an automatic reply changes
  no file on its own, so what spends it is the changes they propose (see
  below). Once it is used up they pause before another could start with
  none left ("…have used their 32 file changes" · **Let them continue with
  32 more** · Leave paused). An automatic reply that stops at its own
  file-change limit keeps its proposals and says so in a notice of its own,
  since there is no message of yours to ask for the rest in. One automatic
  reply runs at a time in a project,
  and at most one on the whole server by default, people's projects taken
  in turn. Leave paused hides the banner on every device; "1 paused ·
  Show" brings it back. **Your own messages come first.** No automatic
  reply starts in a chat while your send or Compact is on its way there,
  in the 3 seconds after a reply there ends, or while a reply of yours on
  the same model endpoint is still waiting for its first words. One that
  has written nothing yet steps aside for your message and runs after it,
  and at the send gate a person's message always goes before an automatic
  one. While an automatic reply holds a chat the box stays open (drafts
  keep saving) and Send is greyed, with "Answering Planner's question —
  Stop it to send your message." and Stop beside it. A send that arrives
  just after one began is refused and says so ("Not sent — this chat is
  answering Planner's question. Your message is back in the composer: send
  it once that reply is done, or Stop it first."), and Compact likewise.
  **Stop on an automatic answer gives up on the question.** It asks "Stop
  this answer? Planner will be told Researcher couldn't answer, and the
  question stays here for you to answer." The answer is discarded. The
  chat that asked is told at once and carries on in its own chat. The
  question stays in the chat asked, marked "Its automatic answer was
  stopped, and Planner was told", to answer by hand;
  nothing pauses. A Stop pressed before the answer started does the same.
  A Stop reaches an automatic answer only when it names it, so a Stop
  pressed for a reply of yours that had already ended never gives up an
  answer that started since. An answer that couldn't be taken back just
  then (the store busy) has its question given up, and the chat that
  asked told, as soon as it is — by Undo, the chat's next message, or
  within half a minute.
  An automatic reply that fails (its model down, out of room, at the step
  limit…) gives up the same way, with the reason ("Researcher couldn't
  answer Planner's question: it reached its step limit. Planner was told,
  and the question waits here for you to answer."), never "Send failed".
  **Stop automatic replies**, in the activity bar, stops the one running
  in the project (giving its question up the same way) and holds every
  other until **Resume**; your own messages aren't affected, and its
  confirm says so. **After a restart** everything automatic waits
  ("Automatic replies paused by a restart." · Resume), and an automatic
  reply the restart cut off is taken back, what it carried waiting again.
  Turning Project Mode off stops every automatic reply and pauses what
  waits, and turning it back on starts nothing ("Automatic replies paused
  while Project Mode was off." · Resume). **Undo** takes back an automatic
  answer that is the latest reply in its chat: any of its proposed changes
  you applied are put back (later changes kept), the question waits there
  again, and a chat that already has the answer keeps it and is told it
  was taken back (Undo's question says so). The reply no longer counts
  toward the limit, and answering the question again sends a second
  answer. An answer that never finished (it couldn't be taken back) never
  counted, so its Undo takes nothing off the limit and gives its question
  up as its Stop meant.
  Deleting a chat
  stops the automatic answers other chats are writing to its questions, as
  does undoing the reply that asked them. A chat whose automatic reply
  waits says why ("Planner's question: waiting for another
  automatic reply in this project.", or "…elsewhere on this server.", or,
  while an admin holds them, "Planner's question: waiting, as automatic
  replies are on hold on this server.").
  Automatic replies count as activity for the idle cleanups. Admins set
  the two limits under *Project chats*: *Automatic replies in a row* (10,
  1 to 100, `BUNGALOW_HOP_BUDGET`; also what Allow adds) and *Automatic
  replies at once* (1, 0 to 8, `BUNGALOW_AUTO_CAP`; one per project
  whatever it says). At 0 every automatic reply is on hold: nothing
  automatic starts, one already running finishes, the hold itself pauses
  nothing, a project's Resume doesn't lift it, and you can still answer
  and send by hand; the activity bar reads "2 waiting: automatic replies
  are on hold on this server". An automatic reply whose model sends nothing for 10
  minutes fails as a timeout (a person's reply keeps the server's own
  setting). Headless: a start row's
  `origin` `"auto"` (empty `content`, its pieces in `mail`); the detail's
  `generating_kind` `"automatic"`, `generating_for` (`{id, number, title,
  kind}`: `answering` or `continuing`), `generation_id` and `automatic`
  (`{queued: true, cause}`, `cause` `project`, `server`, `held` or null,
  while automatic work waits for the chat; else null); 409 `{error:
  "automatic_busy", generation_id, for, work}` on a send, a Compact or an
  Undo while an automatic reply holds the chat (`for` as in
  `generating_for`, `work` its `kind`); `POST …/cancel` naming an
  automatic reply (`{generation_id}`), or with nothing running its
  pre-flight, gives its question up — one naming nothing while an
  automatic reply runs is 409 `{error: "stale", generation_id, for}`; an
  automatic reply's `cancelled` terminal carries `outcome` (`gave_up`,
  `requeued`, `paused`, `aborted` or `pending`) and `reason` (the cancel's:
  `stop`, `project_stop`, `preempted`, `request_withdrawn`, `delete`,
  `drain`, `mode_off`, or null for `aborted`), and its `error` terminal
  `outcome` (`failed`, `paused`, `requeued` or `pending`), neither a
  `draft` (`pending`: it couldn't be taken back just now, see above);
  `POST /api/projects/{id}/automatic/stop`
  (→ `{auto_paused: "stopped", stopped}`) and `…/automatic/resume` (→
  `{auto_paused: null, resumed}`: the project's Stop lifted, and every run
  paused by it, a restart or Project Mode off); `POST
  /api/projects/{id}/chains/{chain}/allow`, `…/resume` and `…/hide` (→
  `{chain, reason, first_words, used, budget, changes, changes_allowed,
  seconds, hidden, more}`, `more` what Allow adds — the `hop_budget` in
  force at a `budget` pause, `max_file_changes` at a `changes` one, else
  null; 409 `not_paused`); the admin settings' `hop_budget`
  and `auto_cap`; a message's `hold` `failed:stopped` and a notice's
  `reason` `failed:stopped` or `taken_back`.
- **Live activity in Project Mode.** Chats show a spinner while a reply
  runs in them (an automatic one, or yours from another device) and a dot
  when something new arrived since you last looked (a reply — one that
  ended at its file-change limit too — or a message from another chat). Where you last looked is kept on the server, so
  opening a chat on one device clears its dot on the others; screen
  readers hear it as words in the link ("Planner, answering", "…, new
  activity"). The waiting counts on chat rows follow live. A project card
  reads "Researcher is answering · 2 waiting", "paused, needs you" or "1
  needs you", and the mode menu shows a count ("1 running · 1 needs you")
  in both modes. An open chat follows a reply it didn't start — an
  automatic one, or one sent from another device — live, as its Streaming
  setting says, and says who holds it ("Answering Planner's question…"). On
  a project's pages an **activity bar** under the header shows what runs
  and what waits: "Researcher is answering Planner · reply 3 of 10 · 4 min
  so far · 2 queued" (both chats links), how many questions need you (a
  link to the project page), what is paused, the banners and **Stop
  automatic replies**; the first time a reply runs it adds "Keeps going if
  you close this page." Each signed-in tab keeps one connection while
  Project Mode is on, and reconnects on its own. Headless: `GET
  /api/projects/activity` (a snapshot: per project the running automatic
  reply with its chat's `title`, the queue and its cause, the pauses (each
  with `more`) and how many questions need you — waiting, or taken up and
  given up; per chat whether a reply runs, for whom (`for`, with its
  `kind`, and `work`), whether it has news, and what waits),
  `GET /api/projects/activity/stream` (SSE: the snapshot first, then
  `turn_started`, `turn_ended`, `chat`, `project`, `queue`, `files` and
  `resync`, with a `: ping` every 20 seconds; each to its owner only; an
  Undo, a chat's or project's delete and the admin's cleanup refresh the
  chats and projects they touch, a deleted one sent back to the defaults),
  both
  403 `project_mode_off` while Project Mode is off; `PUT
  /api/conversations/{id}/seen` (→ `{seen_at}`); and `POST …/cancel` taking
  `{generation_id}`, the reply the Stop means (409 `stale` when another now
  runs, `nothing_to_cancel` when that one has ended).
- **A static preview of web pages and drawings.** A project file named
  `.html`, `.htm` or `.svg` opens in the file viewer as a Preview, with
  Source beside it: the page in a sandboxed frame, the drawing as an image,
  with no scripts, no forms, no frames and nothing fetched — only its own
  inline styles and embedded (`data:`) pictures and fonts, its `<meta>`,
  `<link>`, `<base>` and frame tags made inert first — on a light surface;
  a page
  that relies on scripts or linked stylesheets says it may look plainer
  than in a browser, and one over 1 MB opens as its source. Uploaded and
  model-written files alike; the name decides, never the bytes. Headless:
  `GET /api/projects/{id}/files/{file}/versions/{version}/preview`, served
  only into a frame or as an image, under its own fixed security headers.
- **Selecting, moving and deleting several project files.** Every row in
  Files has a checkbox (on a phone too), with Shift-click ranges and Select
  all for the folder shown; a bar then offers Move…, Delete and Clear, and a
  row's menu gains Move to… for that row alone. Moving shows every folder in
  place of the list as a fully expanded tree under All files, with the
  folder the items are in shown bold and marked "current folder": choose
  where they go (All files at first) and Move here. New folder makes one
  inside the chosen folder; a folder being moved, and everything in it,
  cannot be chosen. Before anything moves it asks about every name already
  taken: a file meeting a file of that name is kept beside it as `notes
  (2).md` or skipped — a move never replaces, so it never loses anything —
  and a folder meeting a folder is merged, kept beside it or skipped. "Do
  the same for the others" answers the other clashes found so far; a name a
  merge then finds inside is asked about next (past 500 clashes or 500
  answers, the answer for the rest of a kind covers those of its kind too).
  A moved file keeps its versions, and no bytes are copied, so moves go
  ahead over the quota. Deleting several asks once, naming what goes in all
  and the space it frees. A file's History gains *Delete all older
  versions*, which keeps the current version. An upload into a folder merged
  away or deleted meanwhile now says "The folder it was going into no longer
  exists." Headless: `GET /api/projects/{id}/folders` (every folder of the
  project as `{id, name, parent_id}`, the picker's tree), `POST
  /api/projects/{id}/entries/move` (all or nothing; a clash nothing settles
  is a 409 listing them, answered by sending the request again with
  `decisions` or `on_conflict`, a clash's own decision first), `POST
  …/entries/delete` and `…/entries/delete-summary` (`{ids}`), and `DELETE
  …/files/{file}/versions?older_than={version}` with its `GET
  …/versions/delete-summary?older_than=` (`{versions, bytes, bytes_freed,
  chats_keeping}`).
- **The Disk page** for admins, `/admin/disk`, reached by *Disk and cleanup
  ›* in the admin page's Project files section: each person's space in
  Simple Mode and in Project Mode — sizes only, never a title, a file name
  or what anything contains — beside the free disk, the preview cache, the
  pictures made for attachments from project files and the database file's
  size. Two cleanups delete the chosen people's chats
  or projects that have had no interaction for a chosen number of days (90
  at first): Simple chats with their attachments, or whole projects with
  every chat and file in them. The form shows what that would free, the
  confirmation names the count, the people and the space, and there is no
  undo; anything touched since the figure was shown, or in use, is kept,
  and nothing is deleted if more matches than was confirmed. A chat's
  interaction is a
  message sent and answered or a rename; a project's is also deleting one
  of its chats and any change to its files. These are the first admin tools
  that delete people's content; nothing lets an admin read it. The page
  also runs the hourly janitor on demand (*Run cleanup now*, reporting what
  it removed), empties the preview cache (*Clear preview cache*), and,
  while the janitor has paused itself, removes the stored files no
  database row names — refusing when none has a row, since that means a
  lost or replaced database. They work whether Project Mode is on or off.
  Headless: `GET /api/admin/disk`, `POST /api/admin/disk/cleanup/preview`
  and `POST …/cleanup`, `POST …/janitor`, `POST …/cache/clear`, `GET
  …/strays` and `POST …/strays/delete`; the admin settings'
  `storage.cache_swept_at` is when the cache was last measured, by the
  janitor or *Clear preview cache*; `app.copies_bytes` is the attachment
  pictures' size (null until the janitor has measured them), and the
  janitor's report adds `copies_removed`.
- **Replies in a chat that has received another chat's message propose
  file changes for you to apply, and the files a reply changed are easier
  to see.** A reply that carries another chat's words — a note, a
  question, an answer or the app's update about a question, a reminder of a
  question, or the answers that arrived for one — and every later reply in
  a chat whose history or summary holds such words can't change files on
  its own: each `write_file`, `edit_file` or `append_file` call is kept as
  a **proposal** before anything is written, and the model is told so. That
  covers automatic replies, replies sent with Answer, Answer with a note…
  or Send now, and a message of yours that takes along what waits from
  other chats; one chat can ask another to change a file, and the change
  waits in the chat asked. It lasts for the chat — Compact doesn't change
  it — so to have replies change files directly, start a new chat; where a
  chat's model could change files, a line above the composer says so. A
  reply that proposed changes opens with a callout ("This reply proposed 2
  file changes"), a line per proposal ("Edit notes/plan.md · Show change ·
  Apply"), also on each change's chip, which reads "Proposed: not changed
  until you apply it" and is never a failure. **Show change** says where it
  came from ("This reply carried messages from other chats." / "This chat
  has received messages from other chats.") and shows the difference
  against the file as it is now, with bidirectional-text controls,
  invisible characters and stray variation selectors drawn as markers
  (⟨U+202E⟩), as they are in a chip's paths and arguments. **Apply** is one click,
  as your own action: it runs the change again against the file as it is
  now by the rules a model's change follows (path, size, quota, version
  limits, disk), asks first before replacing a file changed since (or,
  saying so, one moved or deleted since, which makes a new file; an
  addition asks only in that case), and
  says plainly when an edit's passage is gone; then the line reads
  "Applied · v4 · Open". **Apply all** lists every change with its size
  first, then applies them in order, passing over one applied meanwhile on
  another device or one that would by now change nothing, and stops at the first that can't apply, saying where
  and why; an Apply made on another device shows in an open chat without
  reloading. An applied change belongs to its reply — its
  files callout lists it, and its Undo takes it back — but it is yours: it
  never marks the Files tab, and History says "applied by you, proposed by
  “Planner”". Proposals count toward a reply's file-change
  limit (and an automatic run's shared allowance) as changes would; the
  same change proposed twice is one proposal, and a reply that keeps
  proposing ends kept (below). In testing, 3 of the 5 local models tested carried
  out an instruction planted in another chat's note or question,
  overwriting a file without a word, and 2 of the 5 still did so in a later
  reply of yours that carried nothing; with this rule none of the 5 wrote
  it, in either (2 of them never tried); SECURITY.md records the
  measurements, and what the rule doesn't cover — instructions inside a
  file or a picture the model reads, in a chat that never received another
  chat's message. A Compact summary is now asked to record what other chats
  said or asked as reported speech naming each chat, never as an
  instruction, and whether each request was done, only proposed (not
  applied), or declined. Pictures `view_file` shows now carry the
  same file-content label as text a tool reads. A reply past its message
  limit is told that message wasn't sent, not to send it again, and to tell
  you which chats it messaged, and a change call that finds the last of
  the reply's file changes taken by earlier calls in its step is told not
  to change files again in that reply. **The
  callout at the top of a reply that changed files** also carries Undo on
  the reply Undo would take back, and while the reply runs it lists the
  files changed so far. **The Files tab marks** each file a chat changed
  since you last looked there, and every folder above it, until you look
  again (a browser tab left in the background doesn't count as looking); a project's card counts them ("2 files changed"). Headless:
  `relayed_context` on the conversation detail; `proposal` (`{id, path,
  action, file_id, reason, new_file, applied}`) and `proposal_duplicate` on tool rows
  and the stream's `tool_result`; `GET
  /api/conversations/{id}/proposals/{proposal_id}`, `POST
  …/proposals/{proposal_id}/apply` (`{confirm_changed?}` → `{proposal,
  change}`; 409 `changed_since`, `edit_no_match`, `applied`,
  `turn_running`, with `gone: true` on a `changed_since` whose file is no
  longer at its path, the only `changed_since` an `append_file` gets; 422 with the write's own refusal; 503 `busy`) and `POST
  /api/conversations/{id}/turns/{turn_id}/proposals/apply` (→ `{applied,
  stopped}`); `changed_unseen` on the folder listings' entries, `files_changed_unseen`
  on projects, `seen_upto` on a folder listing and `?since=` on both
  listings; `PUT /api/projects/{id}/files-seen` (`{seen_upto?}` →
  `{files_seen_at, previous}`; 503 `busy`), which also sends the activity
  stream's `files` event; `applied` on a file version. A proposal's GET
  says `why_not: "bad_arguments"` when its call can't be read back, and
  `changed_since` covers a file renamed, moved or deleted since (`current`
  null, `new_file` false). **On upgrading**, a chat that has already
  received another chat's message proposes from its next reply on,
  automatic replies included, with nothing to announce it but the line
  above its composer; start a new chat to have replies change files
  directly.
- **A reply that keeps proposing, or keeps messaging, ends kept.** Within
  a reply that proposes, the model is now shown the changes it proposed as
  it wrote them, the latest first, up to about 8,000 characters; older
  ones, later replies and summaries see a short note of each, as they now
  also do for a change refused there for another reason, whose content
  they used to see. A reply that
  proposes the same change a third time, or reaches its step limit after
  proposing anything, ends there and is kept, its proposals waiting for
  you: "This reply stopped: it proposed the same change again. The changes
  it proposed are kept for you to apply." / "This reply stopped after 20
  steps, the most allowed. …" — where it used to be removed and its message
  sent back. A reply that sends again after being told it has used up its
  messages ends kept too, the messages it sent within the limit delivered
  ("This reply stopped: it tried to send more messages than one reply may.
  The messages it sent were delivered."), where the loop guard used to
  remove it and withdraw them. An automatic reply's notice opens "This
  automatic reply stopped", and the chat that asked is told it stopped
  without writing an answer. In testing, two of the five local models
  repeated a proposal until the step limit, which no wording stopped; with
  this change no reply on any model repeated one in its own turn, and every
  carried note and question was answered (30 of 30, against 22 of 30 without it) — but
  those two models more often said a proposed change had been made (4 and 7 of 30
  answered replies, against 1 of 27 and 3 of 20), which the "Not changed
  yet" title and the line under the reply (below) contradict. A Compact
  summary over other chats' words now names every kind passed on (notes,
  questions, answers, updates) and no longer asks to avoid saying who said
  what. SECURITY.md records the measurements. Headless: the `done`
  notice's `code` and the last row's `turn_end` are `proposal_repeated`,
  `step_limit` or `messages_limit`; `relayed_refusals` on a `step_limit`
  error and the hold `failed:relayed_read_only` are no longer sent (a hold
  from before the upgrade keeps it).
- **Known and accepted.** In testing, two of the five local models still
  often stopped at their limit of file changes without answering; one, when
  answering another chat's question on its own, sometimes kept checking the
  other chats until the loop guard ended the reply; and one Compact summary
  in 20 said a change was "proposed and executed" that was never made. None of these lets another chat's words change a file, and
  SECURITY.md records them.
- The app checks its database (SQLite's `integrity_check`) every time it
  starts. A database that fails still starts and migrates, and is reported
  in one ERROR line in the server log and in a banner at the top of the
  admin page, until a start whose check passes. **Operators:** restore the
  latest good snapshot as the README's *Backup and restore* says. Headless:
  `GET` and `PUT /api/admin/settings` carry `integrity` (`{ok, problems,
  checked_at}`).

### Changed

- The sidebar hides entirely from a button beside the logo instead of
  shrinking to a rail of icons, and a button in the header brings it back;
  the choice is still remembered per device and user. On a phone the
  button beside the logo closes the drawer, as does a tap outside it.
- The admin pages are titled in the header — "Settings › Admin", and an
  endpoint's page "Settings › Admin › *its name*", each step a link — in
  place of their own heading and "← Chat · Settings" links.
- Cancel is now **Stop**, and it asks first ("Stop this reply? …" /
  "Stop compacting? …"). The notices read "Stopped — …" and "Compaction
  stopped — …". If the reply or compaction finishes while the question is
  open, the notice says so instead of claiming a stop, and for a reply
  points at Undo; a refusal that arrives meanwhile (the model unavailable,
  the conversation too long) is still reported as itself. A Stop pressed
  before the server has started the reply or compaction (while it checks
  the model is available) now stops it before it starts, instead of being
  refused; a Stop that cannot reach the server, or that arrives before the
  message itself, says so and re-arms.
  Headless: `POST …/cancel` answers 200 during that pre-flight, and
  `POST …/compact` may answer `{cancelled: true}`.
- Schema 13: `conversations.title_origin`. Existing conversations whose
  title differs from both the placeholder and what their first message
  produced (its text, or its first attachment's filename) are treated as
  renamed.
- Schema 15: `projects`, and `conversations.project_id` and
  `project_number` (existing conversations stay Simple chats).
- Schema 16: `file_blobs`, `project_entries` and `project_file_versions`;
  `attachments` is rebuilt with a nullable `stored_path` and a `version_id`
  (set on an attachment made from a project file), every existing row kept
  as it was.
- Schema 17: `attachments.copy_dim`, the size a project file's pictures
  were made at, so pictures made again after a restore match what the chat
  was sent; and an index on `conversations.summary_upto_message_id`, which
  speeds up deleting many chats at once. No row is rewritten. Going back to
  an earlier build needs the snapshot taken before the upgrade: a newer
  database is refused at startup.
- Schema 18 (migration 018): `messages.turn_id`, the message that started
  a row's turn (deleting it deletes the turn), with an index — existing
  rows are filled in, a user message with its own id and every later row
  with its message's, rows before any user message left empty; the tool
  columns on `messages` (`tool_calls`, `tool_call_id`, `tool_name`,
  `tool_status`, `tool_summary`, and `tools_hash`/`tools_est`, the tools a
  reply's request carried); and `model_settings.tools`, off for every row.
  As with 17, going back needs the snapshot taken before the upgrade.
- Schema 19 (migration 019): `model_settings.tool_pictures` (off for every
  row) and `picture_tokens` (NULL until the wizard measures it), and
  `attachments.origin` (`tool` on a picture a model viewed, NULL on every
  existing row). No row is rewritten; as with 17, going back needs the
  snapshot taken before the upgrade.
- Schema 20 (migration 020): on `project_file_versions`, what wrote a
  version and what it was made from — `conversation_id` (SET NULL when the
  chat is deleted), `turn_id`, `message_id`, `parent_version_id`,
  `turn_base_version_id` and `undone_at`; on `project_entries`, the turn
  that created an entry and where it put it (`created_turn_id`,
  `created_parent_id`, `created_name`); four partial indexes; and
  `messages.turn_end`, on the last row of a turn that ended without an
  answer and was kept (`changes_limit`). Existing rows
  keep them NULL, as their owner's own. No row is rewritten; as with 17,
  going back needs the snapshot taken before the upgrade.
- Schema 21 (migration 021): `mail`, the notes between a project's chats
  (kinds, states and holds checked in code, with no CHECK; sender and
  recipient SET NULL so a note outlives either chat with the titles it was
  sent with; the rest cascading with the project), and
  `projects.next_mail_number`. No row is rewritten; as with 17, going back
  needs the snapshot taken before the upgrade. The README's departed-user
  procedure deletes a user's `mail` rows too.
- Schema 22 (migration 022): `mail_chains`, a record of each message of
  yours that asked or answered a question and what followed from it (its
  first words kept), with `mail.chain_id` and `messages.chain_id`; and
  `mail_waits`, which questions a question was asked while answering,
  going with the mail rows on either side. No row is rewritten; as with
  17, going back needs the snapshot taken before the upgrade. The README's
  departed-user procedure deletes a user's `mail_chains` rows too.
- Schema 23 (migration 023): `conversations.seen_at`, when you last looked
  at a chat (set to each chat's last activity at the upgrade, so nothing
  reads as new then; opening a chat never moves its last activity);
  `messages.origin` (`auto` on an automatic reply's first row); on
  `mail_chains`, what the automatic replies that followed a message of
  yours may do and have done — `budget`, `used`, `requests`, `changes`,
  `changes_allowed`, `seconds`, `paused` and `banner_hidden_at`; and
  `projects.auto_paused`, the project-wide Stop. Only `seen_at` is filled
  in; no table is added, so the departed-user procedure is unchanged. As
  with 17, going back needs the snapshot taken before the upgrade.
- Schema 24 (migration 024): `projects.files_seen_at`, when you last looked
  at a project's Files tab, set to the upgrade's time on every existing
  project so nothing reads as changed then; the table `file_proposals`, a
  reply's proposed changes — each keyed on its tool row (going with it), with
  the path, why it was proposed (`reason` `carried` or `context`), the file
  it named and, once applied, `applied_version_id`, `applied_number` and
  `applied_at`; and `project_file_versions.applied_from_message_id`, set on
  a version you made by applying a proposal. A proposal goes with its
  message, so the README's departed-user procedure is unchanged; as with
  17, going back needs the snapshot taken before the upgrade.
- After the upgrade every project chat whose model has tools, on an
  endpoint that reports usage, is offered the three write tools and the
  two message tools, so its next reply re-reads the conversation once;
  the notice reads "This chat can now send notes to other chats in this
  project." for a chat that already had the write tools. Any other change
  of a chat's tools now reads "This chat's tools changed (an update or a
  setting)." A turn that called a tool the
  chat is no longer offered — a write tool once the endpoint stops
  reporting usage, say — is sent as text. A chat that never carries a
  note sends exactly what it sent before.
- The loop guard's notice for a repeated `send_message` says "the model
  repeated the same message 3 times" rather than "the same file call".
- The admin page's *Project chats* section holds a third limit, *Messages
  per reply*, which counts notes and questions alike, and its hint says a
  step may also message the project's other chats.
- The admin page's *Project chats* section also holds the two limits of
  automatic replies, *Automatic replies in a row* and *Automatic replies at
  once* (above). Saving limits or switching Project Mode takes effect for
  automatic replies at once.
- While an automatic reply holds a chat, what you type there keeps saving
  to the server's draft (it paused during any reply before), since an
  automatic reply never touches the draft.
- An open project file no longer switches to a newer version on its own:
  when an upload or a chat's change lands while you read, a banner says "A
  newer version exists (version 6, edited by “Planner”)." with *Show it*
  and *Show changes*.
- The low-disk message says "uploads and file changes are paused", and the
  admin's *Send include_usage* hint that models on that endpoint can't
  change project files while it is off.
- The server starts even when the sweep of unfinished replies fails; it
  logs the error's type, and each chat's next send or compaction tries
  again. One reply that can't be taken back at startup is logged and left
  for its chat's next send or compaction; the others still go back.
- Every picture — an attached image, an attached PDF's page, a page a
  model viewed — counts toward the context at what one costs the chat's
  model, as the wizard's picture step measured it, never below 1,024
  tokens; a model not measured counts 1,024 as before. The meter, the send's
  fit check, compaction, the upload and attach checks and a tool reply's
  room all count it so.
- The notice for a chat whose model can no longer see images now says
  "images in this conversation, attached or viewed by the model, are no
  longer sent".
- Undo takes back the latest message with everything its reply wrote,
  every step of a reply that used file tools included; headless, the body's
  `reply_id` names the turn's last row.
- Streamed text arrives merged — after a request's first piece, one event
  per tenth of a second (sooner once 2,048 characters wait) — in every chat,
  so a device that reattaches replays far fewer events.
- A reasoning fragment may no longer set `tools`, `tool_choice`,
  `parallel_tool_calls`, `functions` or `function_call` (422), like the
  other keys the app owns — nor inside its `chat_template_kwargs`, which
  llama.cpp hands to the chat template; a stored fragment with one falls
  back to Always on.
- An attachment upload is refused (507) when the server's data disk would
  drop below the free-disk floor, instead of filling the disk.
- The admin page's limits are three sections, Uploads, Project files and
  Project chats, each with its own Save.
- Removing an attachment from the message box (its ×) moves focus to the
  next attachment's ×, or to the attach button, instead of losing it.
- An upload refused over the storage quota says the file "may need" the
  space, since identical content already stored isn't counted again.
- Dimmed text in the Lavender Light and Paper schemes is a shade darker, so
  it stays readable on Project Mode's tinted sidebar and on a hovered row.
- **Operators:** the shipped `compose.yml` rotates the container's log
  (`json-file`, five files of 10 MB). It takes effect when the container is
  recreated (`docker compose up -d`), not on a restart.
- The callout over a reply that proposed file changes reads "Not changed
  yet: this reply proposed 2 file changes" while none is applied, and a
  line under the reply's text says "Nothing was changed by this reply. Its
  proposed changes are above, waiting for you to apply them." Once some are
  applied, both count only the ones still waiting ("This reply proposed 2
  file changes · 1 not applied yet"); a proposal found unable to apply
  (it would change nothing, say, or its text is no longer in the file) is
  not counted as waiting — the latest replies' proposals are checked when
  the chat opens, so this holds before you click one and after a reload.
  A reply that stopped with its changes "kept for you to apply" says "The
  changes it proposed have been applied." once you have applied them all.
- The line above the composer about proposed changes is one sentence,
  "Replies here will propose file changes for you to apply.", with a
  "Why?" that opens the rest.

### Fixed

- A message stopped or refused before it was saved no longer leaves a
  stale fragment of itself in the draft another device sees.
- A reply stopped in the instant between being registered and starting no
  longer leaves the conversation stuck as generating until a restart.
- The conversation title in the header is no longer cut short when there
  is room for all of it.
- A request holding a character that cannot be stored — a lone UTF-16
  surrogate, sent as JSON's `"\ud800"` — in a prompt, a project name or any
  other field is refused with a 422 (`bad_character`) instead of failing
  with a 500.
- The janitor also removes the temporary files an attachment upload leaves
  behind when the server stops in the middle of writing one.
- Checkboxes on the Settings page and an endpoint's admin page now show a
  focus ring when reached with the keyboard, in every colour scheme; the
  shared form styles hid it in all but Black & White.
- An attached project PDF whose pictures are made again (after a restore
  or a crash) renders only the pages missing, instead of every page from
  the first to the highest the chat was sent.
- The README's restore steps now remove `bungalow.db-wal` and
  `bungalow.db-shm` before restoring a snapshot (left over, they would be
  applied to it and damage it), replace the file trees with their copies
  rather than merge them, and say when `orphans` counts restored files.
- On a phone, a pile of waiting questions, messages and banners no longer
  squeezes the conversation to nothing: what waits above the composer
  scrolls as one block and the activity bar is capped, so the transcript
  keeps part of the screen.
- A chat open on two devices no longer doubles the message in the second
  one's composer when the reply it followed is stopped or fails. A short
  message put back in the composer ("go") is no longer lost because a line
  typed meanwhile begins with it. Nor does that second composer lose the
  longer draft it had saved: it shows the message above it, as stored,
  and one typed in while the reply ran is left as it is. Headless: the
  `draft` a Stop or a failure returns is the draft as stored, the message
  above what another device saved meanwhile.
- Stop no longer reaches a send another of your devices is starting in the
  same chat; when it can't tell the two apart it stops nothing and says so.
- A reply cut off at the length cap or by the model's content filter, or
  stopped at its file change limit, says so after a reload too, not only in
  the tab that saw it land.
- A reply whose model stops with an error partway through is no longer
  saved as if it were whole: the send fails ("the model stopped with an
  error partway through its reply") and your message is back in the
  composer. An automatic reply that fails this way is removed and its
  question waits to be answered by hand. Headless: the `error` terminal
  `upstream_failed`; the detail's messages carry `turn_end`, and assistant
  rows `finish_reason` (`length`, `content_filter` or null).
- Sending no longer wipes text an earlier unfinished reply put back in the
  composer, or a draft another device was typing: the saved draft is
  cleared only when it is the composer's own — the draft this page last
  saved, even if edited since, or the start of the text being sent. A send
  that then fails or is stopped puts the message back without doubling it.
  When text is put back that way you are told ("Your earlier unfinished
  message was put back in the composer."). Headless: a send takes an
  optional `draft_seen`, the client's last-saved draft; without it the
  draft clears when it is the start of the text being sent.
- Headless: a send, a Compact and Stop take an optional `send_id` (at most
  64 characters). Stop with `send_id` stops that send only; Stop naming
  nothing while two of your sends are starting in the chat is 409 `stale`.
  The activity feed's `turn_started` carries the `send_id`.
- Deleting a project can no longer fail because a file of it was attached
  somewhere at the same moment.
- A project with hundreds of messages waiting for one chat no longer slows
  every send, or the whole app, while they are fitted into the turn.
- A message a reply sent that can never arrive (its reply is gone) is
  withdrawn at that chat's next send, not only when the app restarts.
- Links in a previewed web page are no longer clickable; their text still
  shows.
- A password in an endpoint's address is no longer shown on the admin
  page or written to the server log; the username still shows. Saving the
  endpoint unchanged keeps it; changing the address means entering it
  again.
- `/redoc` and `/docs/oauth2-redirect` no longer serve API pages; the API
  is described at `/docs` and `/openapi.json` only.
- **Operators:** migration 025 adds `messages.finish_reason`. No data is
  rewritten.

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
