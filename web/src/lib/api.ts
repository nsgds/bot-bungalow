/* Typed client for the API. Shapes mirror the route docstrings in
 * bungalow/routes/ — change either side only together. */

import { ANSWER_MS, Patience, SLOW_ANSWER_MS } from "./silence";
import { EVENT_TYPES, FEED_EVENT_TYPES, parseSSE, type Heard } from "./sse";
import { edited, filesEdited } from "./fileEdits.svelte";
import { noteServerDate } from "./time";

export interface Me {
  uid: string;
  username: string;
  is_admin: boolean;
  /* False only outside a deployment's BUNGALOW_PROJECTS_GROUP; an owner
   * always reads, chats in and deletes their own projects. Creating one
   * also needs `modes.project`. */
  may_create_projects: boolean;
  /* Creating an encrypted project is allowed too; absent from an older
   * server, read as false. */
  may_encrypt?: boolean;
  modes: Modes;
}

/* The app-wide mode switches an admin sets. Simple Mode has none: it is
 * always on. Off hides and refuses the mode's pages; nothing is deleted. */
export interface Modes {
  project: boolean;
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
  /* Whether a project chat on this model is offered the file tools (the
   * row's `tools`); absent from an older server, read as false. */
  tools?: boolean;
  /* With `tools`, whether the tools may show it pictures of project files
   * (`view_file`); absent from an older server, read as false. */
  tool_pictures?: boolean;
  /* With `tools`, whether a project chat on it may change the project's
   * files too (`tools` on an endpoint that reports usage); absent from an
   * older server, read as false. */
  tool_writes?: boolean;
  /* What one picture counts for on it: never below 1,024. */
  picture_tokens?: number;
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
  /* The project the chat belongs to, fixed at creation, and its number
   * there (never reused); both null for a Simple chat. */
  project_id: string | null;
  project_number: number | null;
  created_at: string; // UTC ISO-8601; rendered in the viewer's local timezone
  updated_at: string;
  /* On the project's chat list only: questions from other chats waiting
   * here for the user to answer, and answers waiting here for the next
   * message; absent elsewhere (read as 0). */
  waiting_requests?: number;
  waiting_answers?: number;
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
  /* A project file's version, on top-level rows made from one; null on
   * page rows and on rows that own their bytes. Absent from older shapes. */
  project?: AttachmentProject | null;
  /* "tool" on the pictures a tool row showed the model; null on the
   * user's own. Absent from older shapes. */
  origin?: "tool" | null;
  /* On a document row: the PDF's page count, which a tool row's page set
   * may hold only some of; null or absent when not known. */
  page_total?: number | null;
}

/* Where an attachment's version stands in its project now. `file_id` and
 * `latest` are null once the file was deleted; `newer` = a later version
 * with other bytes. */
export interface AttachmentProject {
  project_id: string;
  file_id: string | null;
  number: number;
  latest: number | null;
  newer: boolean;
}

/* What a project file is attached for: an existing project chat, or the
 * model picked on the project's new-chat page. */
export type AttachTarget = { conversation_id: string } | { endpoint_id: string; model: string };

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

/* One call a tool step made, as stored on its assistant row. `arguments`
 * is the string the model is sent back (`"{}"` when what it wrote wasn't a
 * JSON object); `raw_arguments`, present only then, is what it wrote,
 * cleaned and clipped. */
export interface ToolCall {
  id: string;
  name: string;
  arguments: string;
  raw_arguments?: string;
  /* Set when the detail clipped a write call's `arguments` (to
   * TOOL_PREVIEW_CHARS, so it may not parse): the full length.
   * api.conversations.getStepCalls serves the call whole. */
  arguments_chars?: number;
}

/* The versions a write tool makes. */
export type WriteAction = "created" | "written" | "edited" | "appended";

/* On a tool row whose call changed a file: the version it wrote. `path` is
 * the file's path now; `turn_base_version_id` is the version the file had
 * before the reply first wrote it (null: the reply created it), the start
 * of the reply's net change; `latest_number` the file's latest now;
 * `gone` the file was deleted, `version_gone` this version was.
 * `file_id` is null for a deleted file whose version a sent attachment
 * still holds (`gone` then): key such a change by its `version_id`. */
export interface ToolChange {
  file_id: string | null;
  path: string;
  version_id: string;
  number: number;
  parent_version_id: string | null;
  turn_base_version_id: string | null;
  action: WriteAction;
  latest_number: number | null;
  gone: boolean;
  version_gone: boolean;
  undone: boolean;
  /* On a fork's copied row: its source's version, shown, never undone. */
  copied?: boolean;
}

/* A write a reply wasn't allowed to make (it carried another chat's
 * message, or its chat holds one), kept for the owner to apply: on that
 * write's tool row, its id the row's. `file_id`: the file applying it would
 * change now (null: none), once applied the file it changed. `new_file`:
 * no file was at its path when it was proposed. `applied`: the version
 * applying it made, once applied. `reason`: "carried" (the reply carried
 * another chat's words) or "context" (the chat holds them); absent from an
 * older server. */
export type ProposalAction = "write" | "edit" | "append";

export type ProposalReason = "carried" | "context";

export interface ProposalApplied {
  version_id: string;
  number: number;
}

export interface ProposalRef {
  id: string;
  path: string;
  action: ProposalAction;
  file_id: string | null;
  new_file: boolean;
  applied: ProposalApplied | null;
  reason?: ProposalReason | null;
  /* A fork's copy: history only, it applies in the chat it came from. */
  copied?: boolean;
}

/* Why a proposal can't be applied now: `bad_arguments` its stored call
 * can't be read back, `path` its path can't be written, `too_large` over
 * the size models may change, `no_change` the file reads so already. */
export type ProposalWhyNot =
  | "applied"
  | "edit_no_match"
  | "turn_running"
  | "bad_arguments"
  | "gone"
  | "not_text"
  | "path"
  | "too_large"
  | "no_change";

/* GET …/proposals/{id}: the change against the file as it is now.
 * `current` null: no such file (`truncated`: its text is only the first
 * part); `proposed` null: an edit whose replaced text is no longer there;
 * `changed_since`: the file has a version newer than the proposal, another
 * file is at its path, or none is where one was (`current` null and
 * `new_file` false: renamed, moved or deleted since). */
export interface Proposal extends ProposalRef {
  current: { version_id: string; number: number; text: string; truncated?: boolean } | null;
  proposed: { text: string } | null;
  can_apply: boolean;
  why_not: ProposalWhyNot | null;
  changed_since: boolean;
}

/* POST …/proposals/{id}/apply: the proposal now, and the version it made
 * as a write's tool row carries it. */
export interface ProposalApplyResult {
  proposal: Proposal;
  change: ToolChange;
}

/* POST …/turns/{turn_id}/proposals/apply: what applied, in order, and
 * where it stopped (`error`: the code a single apply would have had). */
export interface ProposalsApplyAllResult {
  applied: Array<{ proposal_id: string; change: ToolChange }>;
  stopped: { proposal_id: string; error: string } | null;
}

/* An apply's refusal, from the status and the code in `detail` (or the
 * body): 409 changed_since | edit_no_match | applied | turn_running, 422
 * the write's own codes (with the server's `message` when it gives one),
 * 503 busy, 404 the proposal is gone. `gone`: a changed_since where no
 * file is at its path now. Null for anything else. */
export interface ProposalRefusal {
  status: number;
  error: string | null;
  message: string | null;
  gone: boolean;
}

export function proposalRefusalOf(cause: unknown): ProposalRefusal | null {
  if (!(cause instanceof ApiError) || ![404, 409, 422, 503].includes(cause.status)) return null;
  const from = (value: unknown): Record<string, unknown> | null =>
    typeof value === "object" && value !== null && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
  const detail = from(cause.detail) ?? from(cause.body) ?? {};
  return {
    status: cause.status,
    error: typeof detail.error === "string" ? detail.error : null,
    message: typeof detail.message === "string" && detail.message !== "" ? detail.message : null,
    gone: detail.gone === true,
  };
}

/* Who made the later change a revert left in place: the owner (an upload,
 * Replace or Restore), or another chat's reply — `title` null once that
 * chat was deleted. */
export type FileBy =
  | { kind: "you" }
  | { kind: "chat"; conversation_id: string | null; title: string | null };

export interface RevertedFile {
  file_id: string;
  path: string;
}

/* What taking a reply back did to the files it changed: put back to before
 * it (`undone`), put back to a later change it wrote on top of
 * (`to_later`), deleted because it created them (`removed`), left as they
 * are because someone changed, renamed or moved them since (`kept`, `why`
 * "changed" or "moved"), or not put back because the earlier version was
 * deleted (`lost`, `why` "base_deleted"). A file deleted meanwhile is not
 * named. */
export interface RevertReport {
  undone?: RevertedFile[];
  to_later?: Array<RevertedFile & { to_number: number; by: FileBy | null }>;
  removed?: RevertedFile[];
  kept?: Array<RevertedFile & { why: string; by?: FileBy | null }>;
  lost?: Array<RevertedFile & { why: string }>;
  /* Unsent attachments of a file it deleted: gone from the server, so the
   * client takes each chip out of its composer and the notice names it. */
  dropped?: Array<{ id: string; filename: string }>;
}

/* One file of GET …/file-changes: what taking the turn back would do to
 * it, as RevertReport says it after (`outcome` "undo", "to_later",
 * "remove", "keep" or "lost"). */
export interface FileChangeOutcome {
  file_id: string;
  path: string;
  created: boolean;
  outcome: "undo" | "to_later" | "remove" | "keep" | "lost";
  why?: string | null;
  by?: FileBy | null;
  to_number?: number | null;
}

/* The running turn's file changes while generating, else the last turn's;
 * `digest` names the set, and Undo sends it back so the dialog confirmed
 * is what is undone (409 files_changed otherwise). `{files: []}` when the
 * turn changed none. */
export interface FileChanges {
  turn_id?: string | null;
  running?: boolean;
  files: FileChangeOutcome[];
  digest?: string | null;
  /* What Undo would do to the messages the turn sent to other chats and
   * the ones it carried; absent from an older server or a turn with none.
   * `mail_digest` names that set: Undo sends it back as `mail` (409
   * `mail_changed` when it moved meanwhile). */
  mail?: UndoMail | null;
  mail_digest?: string | null;
}

/* Undo's messages: `withdrawn`, sent and not yet with their chat (they
 * never arrive), or a question another chat is answering (taken back);
 * `kept`, sent and already with their chat (read, or a question already
 * answered), so they stay; `returned`, carried by the turn: a question
 * waits here again, an answer that closed a question this chat is
 * answering (`closing_for`) waits with that question again, anything else
 * waits for the next message again; `answered`, the questions the turn
 * answered, as they stand (one whose answer is withdrawn waits here
 * again); `replies`, answers and the app's notices waiting here about
 * questions the turn sent, withdrawn with it. The last two are absent from
 * an older server. */
export interface UndoMail {
  withdrawn: MailPiece[];
  kept: MailPiece[];
  returned: MailPiece[];
  answered?: MailPiece[];
  replies?: MailPiece[];
}

/* A tool row's `content` in the detail (and a buffered send's
 * `step_messages`) is clipped to this many characters; `content_chars` is
 * the full length, served whole by api.conversations.getToolResult. */
export const TOOL_PREVIEW_CHARS = 2000;

/* ---- Messages between the chats of a project ------------------------------ */

/* What a message is: a note; a request (a question the other chat answers
 * when the user has it answer); an answer, which goes back to the chat that
 * asked; or the app's notice about a question (dismissed, its chat deleted,
 * a reminder). A note sent asking for an answer before requests existed is
 * a note with `asked`. */
export type MailKind = "note" | "request" | "answer" | "notice";

/* `pending`: sent by a reply still running (it goes when that reply
 * finishes); `queued`: waiting for the recipient's next message (a
 * question: for the user to answer it); `delivered`: in a reply of the
 * recipient's that is running; `read`: that reply finished (a question: it
 * still waits for answers that reply asked other chats for); `answered`: a
 * question whose answer went back; `dismissed`: Don't send, or a question
 * the user dismissed; `withdrawn`: taken back (its reply stopped or undone)
 * or never delivered (its chat deleted). */
export type MailState = "pending" | "queued" | "delivered" | "read" | "answered" | "dismissed" | "withdrawn";

/* A side of a message: the chat, its number and its title as they were
 * when it was sent (never a later rename). `id` is null once that chat was
 * deleted; the whole side is null for the app's own notices. */
export interface MailParty {
  id: string | null;
  number: number | null;
  title: string | null;
}

/* One message. `text` may be clipped on the wire (`text_chars` is its full
 * length in code points; api.mail.get serves it whole). */
export interface MailPiece {
  id: string;
  number: number;
  kind: MailKind;
  state: MailState;
  /* `returned`: back to wait by the user's own action (the reply answering
   * it was stopped or undone); `failed:<code>`: an automatic answer failed
   * on it; null otherwise. */
  hold: string | null;
  from: MailParty | null;
  to: MailParty;
  /* The question an answer or notice is about: its number (and id). */
  request_number: number | null;
  request_id?: string | null;
  /* What the user did that led to it (a send that asked or answered). */
  chain_id?: string | null;
  text: string;
  text_chars: number;
  /* Sent; waiting since; carried into a turn; read; closed. */
  created_at: string;
  queued_at?: string | null;
  delivered_at?: string | null;
  read_at?: string | null;
  closed_at?: string | null;
  /* Sent with wants_reply before answers existed: shown, never answerable. */
  asked?: boolean | null;
  /* The last outcome's code (`recipient_deleted`, …); metadata only. On a
   * notice, what it says: `dismissed`, `recipient_deleted`, `reminder`,
   * `failed:<code>`, or a code this client may not know (then its text
   * stands alone). */
  reason?: string | null;
  /* On a notice: the other chat it is about, as it was then — the chat a
   * question went to, or for a reminder the chat that asked. Its `id` is
   * that chat's while it exists, null once it is deleted. */
  about?: MailParty | null;
  /* In Undo's `returned`: the question this chat is answering that this
   * piece closed (it waits with that question, never for the next
   * message); absent or null otherwise. */
  closing_for?: ClosingFor | null;
}

/* The question a returned closing piece waits with: its id, number and asker. */
export interface ClosingFor {
  id: string;
  number: number | null;
  from: MailParty | null;
}

/* A question this chat carried and still owes an answer to: its reply
 * asked other chats first, and answers once theirs are in. `closing`: what
 * came back for it and waits (answers, and the app's notices for a
 * question that closed without one), oldest first; they go only with a
 * message that answers it (a send with `carry: [request.id]`). `open`: the
 * questions it asked that are still open, each `to` a chat it waits on. */
export interface AnsweringRequest {
  request: MailPiece;
  closing: MailPiece[];
  open: MailPiece[];
}

/* A turn is the row that starts it (a user row) plus every row its reply
 * wrote: step rows (assistant rows with `tool_calls`), their tool rows (one
 * per call) and the final assistant row. Every row of a turn carries the
 * starting row's id as `turn_id`, the starting row its own; null on rows
 * older than the turn ids that no user row precedes. */
export interface Message {
  id: string;
  role: "user" | "assistant" | "tool";
  content: string;
  turn_id?: string | null;
  /* Copied from another chat by a fork; absent from an older server. */
  copied?: boolean;
  /* On a copied reply: the model that wrote it. */
  copied_model?: string;
  /* On a step row: the calls it made, in order. */
  tool_calls?: ToolCall[] | null;
  /* On a tool row: the call it answers, the tool's name as called, the
   * outcome and the one-line summary a chip shows. `deferred`: a call after
   * a write in the same step, not run (never a failure). */
  tool_call_id?: string | null;
  tool_name?: string | null;
  tool_status?: "ok" | "error" | "deferred" | null;
  tool_summary?: string | null;
  /* On a tool row whose call changed a file: the version it wrote (or
   * applying its proposal made). */
  change?: ToolChange | null;
  /* On a write's tool row refused as a proposal; null on every other row
   * (one that repeated a proposal too); absent from an older server. */
  proposal?: ProposalRef | null;
  /* On a write's tool row that repeated one the reply had proposed already. */
  proposal_duplicate?: boolean;
  /* On a tool row whose send_message call sent a message: that message as
   * it stands now (its state moves on; its text never does). */
  sent?: MailPiece | null;
  /* On a turn's starting row: who started it; absent from an older server,
   * read as "user". */
  origin?: "user" | "auto" | null;
  /* On a turn's starting row: the messages from other chats it carried, in
   * the order the model saw them, before the row's own text. Stored apart
   * from `content`, so they never reach the composer. Absent or empty when
   * none. */
  mail?: MailPiece[];
  /* On a turn's starting row, once the turn landed: the answers it sent,
   * each to the chat that asked (`to`), `request_number` naming the
   * question; and the questions this chat is answering that wait on the
   * answers this turn asked other chats for. Absent or empty when none. */
  answers?: MailPiece[];
  left_waiting?: MailPiece[];
  /* On a tool row: the result's full length (`content` is clipped). */
  content_chars?: number;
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
  /* On an answer row: why the model stopped when it was not the usual end
   * (`length`, `content_filter`); null or absent otherwise. */
  finish_reason?: string | null;
  /* On the last row of a reply that ended kept, without an answer: why
   * (`changes_limit`, `proposal_repeated`, `step_limit`, `messages_limit`);
   * null or absent on every other row. */
  turn_end?: string | null;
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
  /* An estimate of the messages from other chats waiting to go with the
   * next message; absent or 0 when none. */
  waiting_mail_estimate?: number;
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
  draft_max_chars?: number;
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
  generating_kind?: "send" | "compaction" | "automatic" | null;
  /* While an automatic reply runs (`generating_kind` "automatic"): the chat
   * it is for — whose question it answers, or whose answer it reads; absent
   * or null otherwise. */
  generating_for?: AutoFor | null;
  /* A person's send or Compact here hasn't started its reply yet. */
  sending?: boolean;
  /* The running generation's id, while generating: Stop names it, so a
   * Stop can't reach a generation that started after (409 `stale`). */
  generation_id?: string | null;
  /* An automatic reply waiting to start in this chat, held back by
   * another running in its project (`cause` "project"), by the server's
   * limit on automatic replies ("server"), or by that limit set to 0
   * ("held"); `next` names what it answers or reads. Absent or null when
   * none waits. */
  automatic?: AutomaticWait | null;
  /* The pinned model row's vision flag — gates image attachments in the
   * composer. False when the row is gone. */
  vision: boolean;
  /* What one picture counts for on the pinned model (never below 1,024);
   * absent from an older server or null with the row gone, read as 1,024. */
  picture_tokens?: number | null;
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
  /* The project a project chat belongs to; null for a Simple chat. */
  project?: ProjectRef | null;
  /* The tool definitions the next request carries, exactly as sent; null
   * for a Simple chat and for a project chat whose model has no tools. */
  tools?: ToolDefinition[] | null;
  /* Set when the chat has a reply and the tools its latest reply was sent
   * with differ from what the next request carries: the direction,
   * "messaging" when the only difference is the tools for messaging other
   * chats, or "changed" when both sides have tools. */
  tools_changed?: "gained" | "lost" | "changed" | "messaging" | null;
  /* Messages from other chats waiting for this chat's next message (it
   * carries every one that fits) — notes, answers to questions this chat
   * asked, and the app's notices about them — oldest first; absent or
   * empty when none. Questions never ride a message unless it answers them. */
  waiting_mail?: MailPiece[];
  /* Questions from other chats waiting here for the user (Answer, Answer
   * with a note…, Dismiss), oldest first: the `queued` ones, whatever their
   * `hold`, and those dismissed since this chat's latest message began
   * (drawn marked); absent or empty when none. */
  inbox?: MailPiece[];
  /* Questions this chat is answering that wait on other chats' answers;
   * absent or empty when none. */
  answering?: AnsweringRequest[];
  /* Replies here propose file changes instead of making them: the chat's
   * history or summary holds another chat's words. Absent from an older
   * server, read as false. */
  relayed_context?: boolean;
  /* A fork's source as it was copied (`id` null once that chat is
   * deleted); null or absent for a chat that isn't a fork. */
  forked_from?: ForkedFrom | null;
}

export interface ForkedFrom {
  id: string | null;
  number: number | null;
  title: string;
  at: string;
}

/* POST /api/conversations/{id}/fork?check=1: whether the fork could send
 * its first turn on the chosen model, and what the dialog should say. */
export interface ForkCheck {
  fits: boolean;
  estimate: number;
  room: number;
  context_length: number;
  reserved: number;
  /* When it doesn't fit: the newest turns that would, the oldest left out. */
  leave_out: { left_out: number; kept: number; estimate: number } | null;
  copied_turns: number;
  draft_attachments: number;
  other_endpoint: { id: string; name: string } | null;
  replays_reasoning: boolean;
}

export interface ForkRequest {
  at_message_id: string;
  endpoint_id: string;
  model: string;
  title?: string | null;
  leave_out_oldest?: boolean;
}

/* GET /api/projects/{id}/mail?view=recent: the project's latest notes,
 * newest first (at most 50). */
export interface MailList {
  view: "recent";
  mail: MailPiece[];
}

/* GET /api/projects/{id}/mail?view=waiting: where the project's next
 * clicks are. `questions`: questions waiting to be answered, each in its
 * chat (`to`), oldest first; `answers`: answers and the app's notices
 * waiting in the chats that asked, which go with the next message there;
 * `answering`: questions a chat carried that wait on other chats. */
export interface MailWaitingList {
  view: "waiting";
  questions: MailPiece[];
  answers: MailPiece[];
  answering: AnsweringRequest[];
}

/* GET /api/conversations/{id}/mail-summary, for the delete confirm: what
 * deleting the chat does to messages between chats. `unsent`: its notes and
 * questions not carried yet (they won't arrive); `asked`: its questions
 * other chats carried and are answering (taken back: no answer comes);
 * `questions`: questions to it, waiting or being answered (taken back, the
 * chats that asked told); `waiting`: answers and other messages waiting for
 * it (they go with it). All empty: nothing to name. */
export interface MailSummary {
  unsent: MailPiece[];
  asked: MailPiece[];
  questions: MailPiece[];
  waiting: MailPiece[];
}

/* ---- the activity feed ----------------------------------------------------- */

/* Why automatic work waits: behind another reply in its project
 * (`project`), behind the server's limit reached elsewhere (`server`), or
 * the server's limit set to 0, holding every one (`held`). */
export type WaitCause = "project" | "server" | "held";

/* An automatic reply queued for a chat (the detail's `automatic`): why it
 * waits, and the message it would start on (a question, or an answer this
 * chat reads), by its sender. */
export interface AutomaticWait {
  queued?: number | boolean | null;
  cause: WaitCause | null;
  next?: { number?: number | null; kind?: MailKind | null; from?: MailParty | null } | null;
}

/* Who an automatic reply is for: the chat whose question it answers
 * (`answering`), or whose answer it reads (`continuing`), as its snapshot
 * of number and title (`id` null once that chat was deleted). */
export interface AutoFor {
  id: string | null;
  number: number | null;
  title: string | null;
  kind?: "answering" | "continuing";
}

/* The one automatic reply running in a project: its chat and title, its
 * generation, whom it is for, the replies its run has used of those
 * allowed ("reply 3 of 10", read from the feed's `reply: {n, of}`) and its
 * start (ISO-8601 UTC). */
export interface RunningReply {
  chat: string;
  title?: string | null;
  generation_id?: string | null;
  for: AutoFor | null;
  used: number;
  budget: number;
  since: string;
}

/* Why automatic replies wait: `budget` (the replies allowed are used),
 * `changes` (the file changes allowed are used), `stopped`, `restart`,
 * `mode_off`, `key` (an encrypted project's key left the server). */
export type PauseReason = "budget" | "changes" | "stopped" | "restart" | "mode_off" | "key";

/* A paused run of automatic replies (one per message of the user's that
 * started them), as the feed's `paused` and the run's routes give it:
 * what the banner names, the model time and file changes it took,
 * `hidden` once Leave paused was pressed (on any device), and `more`, what
 * Allow adds now (the replies for a `budget` pause, the file changes for a
 * `changes` pause; null otherwise). */
export interface PausedChain {
  chain: string;
  reason: PauseReason | string;
  first_words: string;
  used: number;
  budget: number;
  changes?: number;
  changes_allowed?: number;
  seconds?: number;
  hidden?: boolean;
  more?: number | null;
}

/* A project's automatic work: the reply running, how many wait and why
 * (`project`: behind another in this project; `server`: behind the
 * server's limit; `held`: the limit is 0), paused runs, the project-wide
 * Stop (`auto_paused`), the questions whose automatic answer failed or
 * came back (`needs_you`), and until when an encrypted project's key stays
 * on the server for its automatic replies (`key_until`, ISO; null: not). */
export interface ProjectActivity {
  running: RunningReply | null;
  queued: number;
  cause: WaitCause | null;
  paused: PausedChain[];
  auto_paused: string | null;
  needs_you: number;
  key_until: string | null;
}

/* A chat with something to show: a reply running (`busy`: whose — the
 * user's, from any device, or automatic — its `kind`, a send or Compact,
 * and its `generation_id`), whom an automatic one is for, activity since
 * the owner last saw it, and what waits there (questions to answer;
 * answers and notices for its next message). `project` is null for a
 * Simple chat. */
export interface ChatActivity {
  project: string | null;
  busy: "user" | "auto" | null;
  kind?: "send" | "compaction" | null;
  generation_id?: string | null;
  for: AutoFor | null;
  unread: boolean;
  waiting_requests: number;
  waiting_answers: number;
}

/* The activity feed's state as the store keeps it: every project of the
 * user's with automatic work to show, and the chats with anything to show
 * (the rest are idle, read and waiting on nothing). */
export interface ActivitySnapshot {
  projects: Record<string, ProjectActivity>;
  chats: Record<string, ChatActivity>;
}

/* GET /api/projects/activity/stream: one `snapshot` (projects and chats
 * keyed by id; a running reply's `work` and `reply` beside its `for`),
 * then deltas. A chat's `turn_ended` `outcome` is its terminal's type.
 * `chat` sets a chat's marks whole, `project` a project's pauses and
 * needs-you whole, `queue` what waits in it and why; `files`: its files
 * changed. `project` is null on a Simple chat's turns. `resync`: the
 * server dropped this subscriber — reconnect. */
export type FeedEvent =
  | { type: "snapshot"; projects: Record<string, unknown>; chats: Record<string, unknown> }
  | {
      type: "turn_started";
      project: string | null;
      chat: string;
      origin: "user" | "auto";
      for: AutoFor | null;
      generation_id: string;
      /* The send or Compact's own id, as its body named it (the user's own
       * turns only). */
      send_id?: string | null;
      kind?: "send" | "compaction" | null;
      work?: "answering" | "continuing" | null;
      reply?: { n: number; of: number } | null;
      since?: string | null;
    }
  | {
      type: "turn_ended";
      project: string | null;
      chat: string;
      outcome: string;
      generation_id?: string;
      origin?: "user" | "auto";
    }
  | {
      type: "chat";
      project: string | null;
      chat: string;
      unread: boolean;
      waiting_requests: number;
      waiting_answers: number;
    }
  | { type: "queue"; project: string; queued: number; cause: WaitCause | null }
  | {
      type: "project";
      project: string;
      auto_paused: string | null;
      paused: PausedChain[];
      needs_you: number;
      key_until?: string | null;
    }
  | { type: "files"; project: string; files?: string[] }
  /* Every browser's unlock of an encrypted project ended. */
  | { type: "locked"; project: string }
  | { type: "resync" };

export interface ToolDefinition {
  type: "function";
  function: {
    name: string;
    description: string;
    parameters: Record<string, unknown>;
  };
}

export interface ProjectRef {
  id: string;
  name: string;
  number: number | null;
  /* An encrypted project's chat: no files, attachments or tools yet. */
  encrypted?: boolean;
}

export interface Project {
  id: string;
  /* null while the project is encrypted and locked in this browser. */
  name: string | null;
  created_at: string;
  updated_at: string;
  /* The project's own update or its newest chat's, whichever is later. */
  last_active: string;
  chat_count: number;
  /* The files marked in its Files tab (see FileEntry.changed_unseen);
   * absent from an older server, read as 0. */
  files_changed_unseen?: number;
  /* Encrypted with its own password; absent from an older server. */
  encrypted?: boolean;
  /* Encrypted and not unlocked in this browser: no name, no chats. */
  locked?: boolean;
  /* While unlocked here: when 2 h with no action in it would lock it, and
   * the 12 h cap (ISO UTC). */
  unlock_idle_at?: string | null;
  unlock_ends_at?: string | null;
}

export interface UnlockTimes {
  unlock_idle_at: string | null;
  unlock_ends_at: string | null;
}

/* GET /api/projects/{id}/delete-summary: what a project delete removes.
 * `bytes_freed` = the distinct stored bytes nothing else keeps. */
export interface ProjectDeleteSummary {
  chats: number;
  files: number;
  folders: number;
  versions: number;
  bytes_freed: number;
}

/* ---- M9.2a: the project file store --------------------------------------- */

/* How a version can be shown. `stored` = kept and downloadable, no preview;
 * `reader_note` says why (`archive`, `not_utf8`, `image_too_large`, …). */
export type FileReader = "text" | "image" | "pdf" | "stored";

export interface FileVersion {
  id: string;
  number: number;
  size: number;
  /* A write tool's (`WriteAction`), or `reverted`: Undo or Stop put the file
   * back to `restored_from`. */
  action: "uploaded" | "replaced" | "restored" | "hand_edited" | WriteAction | "reverted";
  /* The number a Restore or a revert copied; null otherwise. */
  restored_from: number | null;
  /* The nearest older visible version, for its before/after view. */
  previous_id?: string | null;
  /* The chat whose reply wrote or reverted it (`title` null once that chat
   * was deleted); null for the owner's own versions. */
  writer?: { conversation_id: string | null; title: string | null; number?: number | null } | null;
  /* The owner applied it from a proposal of `writer`'s reply. */
  applied?: boolean;
  /* A reply's write that Undo or Stop took back. */
  undone?: boolean;
  /* A reply's write: the version it was made from, and the version the
   * file had before that reply first wrote it. */
  parent_version_id?: string | null;
  turn_base_version_id?: string | null;
  created_at: string;
  reader: FileReader;
  reader_note: string | null;
  /* A display label ("PNG", "PDF", "ZIP", "Text"); null = show the extension. */
  format: string | null;
  text_encoding: string | null;
  text_chars: number | null;
  /* Null on a `pdf` = not counted yet (its first preview counts it). */
  pdf_pages: number | null;
  image_width: number | null;
  image_height: number | null;
  /* The same bytes as the latest version. */
  same_as_current: boolean;
  /* What deleting this version frees: 0 when other versions or chats keep
   * its bytes, and always 0 for the latest. */
  frees_bytes: number;
  /* Chats sent this version (they keep it); only on the versions list. */
  chats_keeping?: number;
}

/* `changed_unseen`: the file's latest version was written by a chat's
 * reply (not taken back) after the owner last looked at the Files tab
 * (api.projects.filesSeen; or after the listing's `since`), or they never
 * have; a folder's, that a file anywhere below it is. Absent from an
 * older server, read as false. */
export interface FileEntry {
  id: string;
  kind: "file";
  name: string;
  parent_id: string | null;
  created_at: string;
  updated_at: string;
  size: number;
  version_count: number;
  latest: FileVersion;
  changed_unseen?: boolean;
}

/* GET …/files/recent: a file and its parent folders, `/`-joined ("" at the root). */
export interface RecentFile extends FileEntry {
  path: string;
}

export interface FolderEntry {
  id: string;
  kind: "folder";
  name: string;
  parent_id: string | null;
  created_at: string;
  updated_at: string;
  child_count: number;
  changed_unseen?: boolean;
}

export type Entry = FileEntry | FolderEntry;

/* One breadcrumb step, root excluded. */
export interface PathStep {
  id: string;
  name: string;
}

/* GET /api/projects/{pid}/folders: every folder of the project, siblings in
 * the listing's order; the tree is built from `parent_id`. */
export interface ProjectFolder {
  id: string;
  name: string;
  parent_id: string | null;
  /* As FolderEntry's; the move picker doesn't show it. */
  changed_unseen?: boolean;
}

/* GET /api/projects/{pid}/folders/{id|root}: folders first, then by name. */
export interface FolderListing {
  folder: { id: string | null; name: string | null; path: PathStep[] };
  project_entries: number;
  entries: Entry[];
  /* What a files-seen PUT after this listing may record (null: nothing
   * to clear); absent from an older server. */
  seen_upto?: string | null;
}

/* GET /api/storage: the reader's own figures and the store's limits. */
export interface Storage {
  used_bytes: number;
  quota_bytes: number;
  file_max_bytes: number;
  low_disk: boolean;
  person_entries: number;
  person_entries_max: number;
  project_entries_max: number;
  depth_max: number;
  batch_max: number;
}

/* POST …/files/check, a dry run creating nothing. `dirs` and each file's
 * `dir` are raw relative paths from the drop target ("" = the target),
 * separated by "/"; results come back by index. */
export interface CheckRequest {
  folderId: string | null;
  dirs: string[];
  files: Array<{ dir: string; name: string }>;
}

/* `exists` = a folder with that name (a drop merges into it); `conflict` =
 * taken by an entry of the other kind (dirs) or by any entry (files);
 * `blocked` = under a dir that is conflict, invalid or blocked. */
export interface DirPlan {
  state: "new" | "exists" | "conflict" | "invalid" | "blocked";
  existing?: Entry;
  reason?: string;
}

export interface FilePlan {
  state: "new" | "conflict" | "invalid" | "blocked";
  existing?: Entry;
  reason?: string;
}

export interface CheckPlan {
  dirs: DirPlan[];
  files: FilePlan[];
  new_entries: number;
  project_entries: number;
}

export type UploadConflictPolicy = "ask" | "replace" | "keep_both";

/* 201 created/replaced/kept_both, 200 unchanged (a Replace with the same
 * bytes adds no version). */
export interface UploadOutcome {
  outcome: "created" | "replaced" | "kept_both" | "unchanged";
  deduped?: boolean;
  entry: FileEntry;
}

/* GET …/entries/{eid}/delete-summary. `chats_keeping` = chats whose
 * attachments keep a version of it (their bytes stay until those go). */
export interface EntryDeleteSummary {
  files: number;
  folders: number;
  versions: number;
  bytes_freed: number;
  chats_keeping: number;
}

/* POST …/entries/delete-summary: the union of the subtrees; `gone` = ids
 * that are no entry of this project any more. */
export interface EntriesDeleteSummary extends EntryDeleteSummary {
  gone: number;
}

/* GET …/files/{fid}/versions/delete-summary?older_than=…; `bytes` = the
 * older versions' distinct content, freed or not (0: they are all empty). */
export interface OlderVersionsSummary {
  versions: number;
  bytes: number;
  bytes_freed: number;
  chats_keeping: number;
}

/* ---- M9.4: moving entries between folders ---------------------------------- */

/* The upload's clash names plus `merge`: `file` a file meeting a file,
 * `folder` a file meeting a folder, `dir` a folder meeting a file, `merge`
 * a folder meeting a folder. */
export type MoveConflictKind = "file" | "folder" | "dir" | "merge";

/* `merge` fits only a `merge` clash; a decision that doesn't fit is asked again. */
export type MoveChoice = "merge" | "keep_both" | "skip";

export type MoveCounts = Record<MoveConflictKind, number>;

/* One unresolved clash: `id` is the moved entry's (what `decisions` keys
 * on); `path` the folder it lands in, root down, inclusive ([] = the top). */
export interface MoveConflict {
  id: string;
  clash: MoveConflictKind;
  source: Entry;
  existing: Entry;
  path: PathStep[];
}

/* The 409's detail: the first batch_max clashes, and every one counted by kind. */
export interface MoveConflicts {
  error: "move_conflicts";
  message: string;
  conflicts: MoveConflict[];
  counts: MoveCounts;
}

export interface MoveRequest {
  ids: string[];
  to: string | null;
  /* A standing choice per clash kind. */
  on_conflict?: Partial<Record<MoveConflictKind, MoveChoice>>;
  decisions?: Record<string, MoveChoice>;
}

/* The first four count the request's items; the last two every clash
 * settled that way, however deep. */
export interface MoveResult {
  moved: number;
  merged: number;
  unchanged: number;
  gone: number;
  kept_both: number;
  skipped: number;
}

export function isMoveConflicts(cause: unknown): cause is ApiError & { detail: MoveConflicts } {
  if (!(cause instanceof ApiError) || cause.status !== 409) return false;
  const detail = cause.detail;
  if (typeof detail !== "object" || detail === null) return false;
  const candidate = detail as Record<string, unknown>;
  return (
    candidate.error === "move_conflicts" &&
    Array.isArray(candidate.conflicts) &&
    typeof candidate.counts === "object" &&
    candidate.counts !== null
  );
}

export interface VersionPage {
  versions: FileVersion[];
  more: boolean;
}

export interface TextPreview {
  text: string;
  truncated: boolean;
  chars_total: number;
}

export interface PagesPreview {
  pages: number;
  total: number;
  limited: boolean;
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

/* GET/PUT /api/admin/settings (M8.7, M8.8, M9.2a). `value` is what applies:
 * the saved override or the env default, clamped to `ceiling` — what the
 * container's memory allows for the memory keys (`clamped` says when), the
 * hard cap for the project-file keys, which never clamp. `memory` is that
 * limit; `storage` the app-wide file-store figures. `max_tool_steps` is how
 * many tool steps one reply in a project chat may take (1–50);
 * `max_file_changes` how many file changes (a new version or folder) one
 * reply may make (1–200); `max_messages` how many messages to other chats
 * one reply may send (1–64); `hop_budget` how many automatic replies may
 * follow from one message of a user's before they pause (1–100), and what
 * Allow adds; `auto_cap` how many automatic replies may run at once on the
 * whole server (0–8, 0 holding every one; each project runs one at a
 * time). */
export type LimitKey =
  | "max_upload_mb"
  | "pdf_max_pages"
  | "project_file_max_mb"
  | "project_quota_mb"
  | "min_free_disk_mb"
  | "max_tool_steps"
  | "max_file_changes"
  | "max_messages"
  | "hop_budget"
  | "auto_cap";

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
  /* Totals across every user, never one person's. `cache_bytes` was last
   * measured at `cache_swept_at` (by a sweep or Clear preview cache; null
   * before the first); `janitor_brake` = the last sweep found stored files
   * with no database row and deleted nothing. */
  storage: {
    store_bytes: number;
    cache_bytes: number;
    cache_swept_at: string | null;
    data_free_bytes: number;
    low_disk: boolean;
    janitor_brake: boolean;
  };
  /* The database's integrity check at this start; absent from an older
   * server. */
  integrity?: { ok: boolean; problems: number; checked_at: string };
  /* The data directory isn't on a volume: an upgrade would delete it. */
  outside_volume?: boolean;
  disk_full?: boolean;
}

/* GET /api/admin/disk: one row per person holding a stored file, a chat, a
 * project or a blob, largest first — sizes only, never a count or a name.
 * `simple_bytes` is attachments in Simple chats plus unsent uploads;
 * `project_bytes` the person's blobs (identical bytes once) plus attachments
 * in project chats. `others` counts the people not listed. */
export interface DiskUser {
  uid: string;
  username: string;
  simple_bytes: number;
  project_bytes: number;
}

/* Stored files no database row names, while the janitor has paused itself. */
export interface DiskStrays {
  files: number;
  bytes: number;
  all_files: number;
}

export interface DiskFigures {
  users: DiskUser[];
  total: { simple_bytes: number; project_bytes: number };
  others: number;
  app: {
    data_free_bytes: number;
    min_free_bytes: number;
    low_disk: boolean;
    cache_bytes: number;
    /* null before the preview cache was first measured. */
    cache_measured_at: string | null;
    /* The pictures made for chats' project attachments (cache/attachments),
     * in no person's figure; null until the sweep has measured them. */
    copies_bytes: number | null;
    /* bungalow.db plus its -wal. */
    database_bytes: number;
    janitor_brake: boolean;
    strays: DiskStrays | null;
  };
}

export type CleanupMode = "simple" | "project";

/* What a cleanup would delete: the selected people's chats (Simple) or
 * projects (Project) with no interaction at or before `cutoff`. `bytes`
 * leaves out previews and the database file; `uids_matched` the selected
 * people with anything matched, in the table's order. */
export interface CleanupPreview {
  cutoff: string;
  count: number;
  bytes: number;
  uids_matched: string[];
}

export interface CleanupResult {
  deleted: number;
  kept_in_use: number;
  bytes_freed: number;
  preview_bytes: number;
}

export type JanitorJob =
  | "unsent_uploads"
  | "partial_files"
  | "abandoned_uploads"
  | "strays_removed"
  | "strays_held"
  | "previews_removed"
  | "previews_evicted"
  | "copies_removed";

export interface JanitorRun {
  report: Record<JanitorJob, { count: number; bytes: number }>;
  cache_bytes: number;
  paused: boolean;
}

export interface CacheCleared {
  removed_bytes: number;
  cache_bytes: number;
}

export interface StrayReview {
  paused: boolean;
  files: number;
  bytes: number;
  all_files: number;
}

export interface StraysRemoved {
  removed: number;
  bytes: number;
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
  chats?: number;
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
 * the reasoning shape, levels and fragments, `resend_reasoning`, `vision`
 * and `tools` — and it measured everything; "partial" when they equal but
 * `unmeasured` names fields the run could not measure (the badge reads
 * "verified except: …"; a run from before the tools step reads "verified
 * except: tools"); "unverified" otherwise (no run, no proposal yet,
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
  /* Project chats on this model are offered the file tools. */
  tools: boolean;
  /* With tools, the tools may show it pictures (`view_file`). */
  tool_pictures?: boolean;
  /* What one picture costs on this model, as the wizard recorded it (never
   * below 1,024); null when not measured, counted as 1,024. */
  picture_tokens?: number | null;
  max_output_tokens: number;
  /* The cap was left blank: it is the computed default and follows the
   * context length on every save (M16). */
  max_output_is_default?: boolean;
  display_name: string | null;
  verified: VerifiedBadge;
}

/* PUT …/models/{model} body: context_length is mandatory (the /v1/models
 * schema carries none — it is the admin's assertion); the rest default
 * server-side (enabled false, vision false, the one cap a quarter of the
 * window at most 16384 and at least 1024, bounded to half the window —
 * M5.2). An omitted `tools`, `tool_pictures` or `picture_tokens` keeps the
 * stored value (false / null on a new row), so an older admin tab can't
 * switch it off. The five
 * struct fields default to the Always-on preset when omitted (level "on",
 * fragment {} — a plain request, no control) and are validated as a whole
 * (see ReasoningStruct) → 422. */
export interface ModelSettingsInput extends Partial<ReasoningStruct> {
  enabled?: boolean;
  context_length: number;
  vision?: boolean;
  tools?: boolean;
  tool_pictures?: boolean;
  picture_tokens?: number | null;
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
  /* The stored key holds a character no request can carry. */
  key_unusable?: boolean;
  models: AdminModelEntry[];
  /* How many conversations use it (M16: the removal confirm). */
  chats?: number;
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
 * the M3 probe). Nine steps in this order; `skipped` follows a failed
 * reachability (steps 2–8) or a rejected cap pair (3–8), `inconclusive` is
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
  | "tools"
  | "tool_pictures"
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
 * over from the existing row (or left at the defaults) by the form.
 * `tools` is absent from a run older than the tools step; when the step
 * could not measure it, it carries the row's value and `unmeasured` names
 * it. The same holds for `tool_pictures` and `picture_tokens` (the picture
 * step's measured cost, never below 1,024; null when not measured). */
export interface WizardProposal extends ReasoningStruct {
  vision: boolean;
  tools?: boolean;
  tool_pictures?: boolean;
  picture_tokens?: number | null;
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
  | "model_disabled"
  | "endpoint_removed";

/* Why a probe was INCONCLUSIVE (available: null): Bungalow's own 5 s
 * /v1/models probe timed out or broke after connecting, the router answered
 * 504 (connected, no response in time) or 502 (an error after connecting),
 * or the listing came back empty while Bungalow had its own request open on
 * that endpoint (some servers list nothing while busy). An established
 * connection is proof the model is running, so none of these says "down" —
 * the client keeps its last known state and the next tick retries. */
export type InconclusiveReason =
  | "probe_timeout"
  | "probe_interrupted"
  | "upstream_timeout"
  | "upstream_error"
  | "listed_nothing";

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
 * finish_reason. `tools_flattened`: the chat's model can't use tools now,
 * so earlier tool steps were sent to it as text (the first send after the
 * loss only). `queued` and `model_pending` are the wait line, not advisories;
 * `step`, when present on them, is the step the wait comes before (2 or
 * more: the reply is continuing after a tool step). */
export interface Notice {
  code: string;
  detail: string;
  step?: number;
  /* `earlier_reply_undone`: the send first took back this chat's earlier
   * reply that was still unfinished, and what that did to its files. Every
   * answer after that pre-flight (a send's or a compaction's) carries it in
   * a `notices` array: a refusal's JSON body beside `detail`, a Stop's
   * answer, and the `cancelled` and `conversation_changed` terminals.
   * `[]` when the earlier reply had changed no file and only its message's
   * text came back (into the server's draft). */
  files?: RevertReport | [];
  /* `mail_left_waiting`: how many of the messages waiting here didn't fit this
   * send and still wait. */
  count?: number;
}

/* An attachment a rolled-back turn could not return to the composer: its
 * file (`file_deleted`) or just that version (`version_deleted`) was
 * deleted after it was sent, so it was dropped and its space freed. */
export interface DroppedAttachment {
  id: string;
  filename: string;
  why: "file_deleted" | "version_deleted";
}

export interface SendResult {
  user_message: Message;
  /* Null (or absent) for a reply kept at its file change limit, which
   * ends on its steps: its rows are all in `step_messages`. */
  assistant_message?: (Message & { finish_reason: string | null }) | null;
  /* Empty array when none (never absent) — the buffered twin of the
   * `notice` stream event and of `done`'s `notices`. */
  notices: Notice[];
  turn_id?: string;
  /* The rows between the user row and the final one — step rows and their
   * tool rows (clipped like the detail's), in order. */
  step_messages?: Message[];
}

/* A buffered (stream: false) send that was cancelled settles as 200 with this
 * body instead of a SendResult — the twin of the `cancelled` stream event.
 * `draft` is the rolled-back message, already written server-side. */
export interface SendCancelled {
  cancelled: true;
  draft: string | null;
  /* A Regenerate stopped before its take-back: the reply stays. */
  kept?: boolean;
  steps?: number;
  /* The turn's uploads, handed back whole. */
  attachments?: UploadResult[];
  dropped_attachments?: DroppedAttachment[];
  /* What taking the reply back did to its files; absent when none. */
  files?: RevertReport;
  /* Its file changes couldn't be taken back: the reply is still stored,
   * and the message was not returned (Undo retries). */
  files_pending?: boolean;
  notices?: Notice[];
}

/* Undo's answer: the message as the draft, its attachments back as unsent
 * uploads (the upload's shape), and those it could not return. */
export interface UndoResult {
  draft: string | null;
  attachment_ids: string[];
  attachments: UploadResult[];
  dropped?: DroppedAttachment[];
  /* What taking the reply back did to its files; absent when none. */
  files?: RevertReport;
}

export function isSendCancelled(result: SendResult | SendCancelled): result is SendCancelled {
  return "cancelled" in result && result.cancelled === true;
}

export class ApiError extends Error {
  /* A 429's Retry-After in seconds, when the response carried one. */
  retryAfter: number | null = null;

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

/* A repeat of a send the server has seen (its answer was lost). */
export function isAlreadySent(cause: unknown): boolean {
  return (
    cause instanceof ApiError &&
    cause.status === 409 &&
    (cause.detail as { error?: unknown } | null)?.error === "already_sent"
  );
}

/* The draft another device saved meanwhile ("" when it was cleared), from
 * the refusal of a save that would have written over it; else null. */
export function draftChangedTo(cause: unknown): string | null {
  if (!(cause instanceof ApiError) || cause.status !== 409) return null;
  const detail = cause.detail as { error?: unknown; draft?: unknown } | null;
  if (detail?.error !== "draft_changed") return null;
  return typeof detail.draft === "string" ? detail.draft : "";
}

/* The app's own words, which are JSON, and not a proxy's in front of it. */
export function isOwnAnswer(cause: ApiError): boolean {
  return [cause.body, cause.detail].some((said) => typeof said === "object" && said !== null);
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

/* The 409 a send, Compact or Undo gets while an automatic reply holds the
 * chat: the running generation's id and whom it is for (its kind in `for`,
 * or as `work` beside it). Nothing was sent or undone. */
export interface AutomaticBusy {
  error: "automatic_busy";
  generation_id: string | null;
  for: AutoFor | null;
}

export function automaticBusyOf(cause: unknown): AutomaticBusy | null {
  if (!(cause instanceof ApiError) || cause.status !== 409) return null;
  const detail = cause.detail;
  if (typeof detail !== "object" || detail === null) return null;
  const raw = detail as Record<string, unknown>;
  if (raw.error !== "automatic_busy") return null;
  const target = typeof raw.for === "object" && raw.for !== null ? (raw.for as Record<string, unknown>) : null;
  const work = target?.kind ?? raw.work;
  const kind = work === "answering" || work === "continuing" ? work : undefined;
  return {
    error: "automatic_busy",
    generation_id: typeof raw.generation_id === "string" ? raw.generation_id : null,
    for:
      target === null
        ? null
        : {
            id: typeof target.id === "string" ? target.id : null,
            number: typeof target.number === "number" ? target.number : null,
            title: typeof target.title === "string" ? target.title : null,
            ...(kind !== undefined ? { kind } : {}),
          },
  };
}

/* The 403 every project route, a project chat's routes and a project
 * attachment answer while an admin has Project Mode turned off — the code
 * in `detail`, or at the top level of the body (a buffered send whose tool
 * turn the switch ended, beside `steps` and `draft`). */
export function isProjectModeOff(cause: unknown): boolean {
  if (!(cause instanceof ApiError) || cause.status !== 403) return false;
  const inDetail =
    typeof cause.detail === "object" &&
    cause.detail !== null &&
    (cause.detail as { error?: unknown }).error === "project_mode_off";
  const inBody =
    typeof cause.body === "object" &&
    cause.body !== null &&
    (cause.body as { error?: unknown }).error === "project_mode_off";
  return inDetail || inBody;
}

let projectModeOff: (() => void) | null = null;

/* The shell's listener, told of every such refusal whichever page, queue
 * or stream met it. Returns the unregister. */
export function onProjectModeOff(listener: () => void): () => void {
  projectModeOff = listener;
  return () => {
    if (projectModeOff === listener) projectModeOff = null;
  };
}

/* The 423 every route about an encrypted project answers while it is
 * locked in this browser; the project's id is beside the code. */
export function lockedProjectOf(cause: unknown): string | null {
  if (!(cause instanceof ApiError) || cause.status !== 423) return null;
  const body = cause.body as { detail?: unknown; project_id?: unknown } | null;
  return body?.detail === "project_locked" && typeof body.project_id === "string"
    ? body.project_id
    : null;
}

let projectLocked: ((projectId: string) => void) | null = null;

/* The shell's listener, told of every 423 whichever page met it. Returns
 * the unregister. */
export function onProjectLocked(listener: (projectId: string) => void): () => void {
  projectLocked = listener;
  return () => {
    if (projectLocked === listener) projectLocked = null;
  };
}

function noteRefusal(error: ApiError): void {
  if (isProjectModeOff(error)) projectModeOff?.();
  const locked = lockedProjectOf(error);
  if (locked !== null) projectLocked?.(locked);
}

/* A refetch the feed caused, not a person: it does not keep an unlocked
 * project unlocked (bungalow/keyscope.py). */
/* Projects whose unlock or password change this tab is waiting on. */
const keyRequests = new Set<string>();
export const keyRequested = (projectId: string): boolean => keyRequests.has(projectId);

function keyRequest<T>(projectId: string, answer: Promise<T>): Promise<T> {
  keyRequests.add(projectId);
  return answer.finally(() => keyRequests.delete(projectId));
}

export const BACKGROUND: RequestInit = { headers: { "X-Bungalow-Background": "1" } };

/* The same report for a refusal that arrived as a stream's `error` event
 * rather than an HTTP status. */
export function noteProjectModeOff(): void {
  projectModeOff?.();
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
  const error = new ApiError(response.status, detail, body);
  noteRefusal(error);
  throw error;
}

/* A read is given up when its answer stops coming (`answerMs` to its start),
 * as a network error. A write has no limit unless it names one: given up, it
 * may have been done all the same. */
async function request<T>(path: string, init: RequestInit = {}, answerMs?: number): Promise<T> {
  const method = (init.method ?? "GET").toUpperCase();
  const limit = answerMs ?? (method === "GET" ? ANSWER_MS : null);
  if (limit === null) return exchange<T>(path, method, init, null);
  const patience = new Patience(limit, init.signal);
  try {
    return await exchange<T>(path, method, { ...init, signal: patience.signal }, patience);
  } catch (cause) {
    throw patience.cause(cause);
  } finally {
    patience.done();
  }
}

async function exchange<T>(path: string, method: string, init: RequestInit, patience: Patience | null): Promise<T> {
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
  if (patience === null || !response.body) return (await response.json()) as T;
  return JSON.parse(await patience.text(response)) as T;
}

export const api = {
  me: (): Promise<Me> => request("/api/me"),

  models: (): Promise<ModelOption[]> => request("/api/models", {}, SLOW_ANSWER_MS),

  conversations: {
    list: (): Promise<Conversation[]> => request("/api/conversations"),

    /* `system_prompt` pins the resolved snapshot (null/omitted = none);
     * the wire body always carries the key. Immutable afterwards. `title`
     * is a typed title; null or blank leaves it to the first message. */
    create: (
      endpoint_id: string,
      model: string,
      system_prompt: SystemPromptSnapshot | null = null,
      title: string | null = null,
      project_id: string | null = null,
      /* The first message, kept as the chat's draft until its send takes it. */
      draft: string | null = null,
    ): Promise<Conversation> =>
      request("/api/conversations", {
        method: "POST",
        body: JSON.stringify({
          endpoint_id,
          model,
          system_prompt,
          title,
          ...(project_id !== null ? { project_id } : {}),
          ...(draft !== null && draft !== "" ? { draft } : {}),
        }),
      }),

    /* M18: a new chat holding copies of this one's turns up to a message,
     * on any model; `forkCheck` only reckons whether it fits, writing nothing. */
    fork: (id: string, body: ForkRequest): Promise<Conversation> =>
      request(`/api/conversations/${encodeURIComponent(id)}/fork`, {
        method: "POST",
        body: JSON.stringify(body),
      }),

    forkCheck: (id: string, body: ForkRequest): Promise<ForkCheck> =>
      request(`/api/conversations/${encodeURIComponent(id)}/fork?check=1`, {
        method: "POST",
        body: JSON.stringify(body),
      }),

    /* The list shape of one conversation, Simple or in a project. */
    meta: (id: string): Promise<Conversation> =>
      request(`/api/conversations/${encodeURIComponent(id)}/meta`),



    get: (id: string, init: RequestInit = {}): Promise<ConversationDetail> =>
      request(`/api/conversations/${encodeURIComponent(id)}`, init),

    /* What the server holds of the composer, and the last message's id;
     * asked by a page coming back. */
    draft: (id: string): Promise<{ draft: string | null; latest?: string | null }> =>
      request(`/api/conversations/${encodeURIComponent(id)}/draft`, BACKGROUND),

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
     * flight) — the active stream settles the truth momentarily. `sendId`
     * names this page's own send or Compact while its generation id is not
     * known. 409 {error: "stale"} without a `generation_id`: neither was
     * named and more than one of the person's sends was starting here, so
     * nothing was stopped. */
    cancel: (
      id: string,
      generationId: string | null = null,
      sendId: string | null = null,
    ): Promise<{ cancelled: boolean }> =>
      request(`/api/conversations/${encodeURIComponent(id)}/cancel`, {
        method: "POST",
        ...(generationId !== null
          ? { body: JSON.stringify({ generation_id: generationId }) }
          : sendId !== null
            ? { body: JSON.stringify({ send_id: sendId }) }
            : {}),
      }),

    /* PUT /api/conversations/{id}/seen — the open, visible chat was seen:
     * its activity stops reading as new. Never counts as interaction. */
    /* What became of a send whose answer never came, by the id this page gave
     * it: `back` = nothing of it is in the chat; `unknown` = the server
     * restarted since, or it was too long ago. */
    sendState: async (id: string, sendId: string): Promise<"running" | "landed" | "back" | "unknown"> =>
      (
        await request<{ state: "running" | "landed" | "back" | "unknown" }>(
          `/api/conversations/${encodeURIComponent(id)}/sends/${encodeURIComponent(sendId)}`,
          BACKGROUND,
        )
      ).state,

    seen: (id: string): Promise<void> =>
      request(`/api/conversations/${encodeURIComponent(id)}/seen`, { ...BACKGROUND, method: "PUT", body: "{}" }, ANSWER_MS),

    /* POST /api/conversations/{id}/compact (M4, owner only; the body names only an optional `send_id`) —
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
     * "nothing_to_undo" | "behind_summary"}. The exchange is the last
     * turn: `user_id` its starting row, `reply_id` its LAST row (a tool
     * turn's final answer), null when the message has no reply. `files`:
     * the digest from fileChanges the dialog was worded from, sent when the
     * reply changed files — 409 {error: "files_changed"} when the files have
     * changed since (nothing is undone), 503 {error: "busy"} when the files
     * couldn't be locked just now. `mail`: fileChanges' `mail_digest`, sent
     * when the turn sent or carried messages — 409 {error: "mail_changed"}
     * when they moved since. */
    undoLast: (
      id: string,
      expected: { user_id: string; reply_id: string | null; files?: string | null; mail?: string | null },
    ): Promise<UndoResult> =>
      request(`/api/conversations/${encodeURIComponent(id)}/undo`, {
        method: "POST",
        body: JSON.stringify(expected),
      }),

    /* A tool row's full result (the detail clips it to
     * TOOL_PREVIEW_CHARS). 404 for a row that is not a tool row of this
     * conversation; refused while Project Mode is off. */
    getToolResult: (id: string, messageId: string): Promise<{ id: string; content: string }> =>
      request(
        `/api/conversations/${encodeURIComponent(id)}/messages/${encodeURIComponent(messageId)}`,
      ),

    /* A step row's calls whole: the same route, for a step row (the detail
     * clips a write call's arguments). */
    getStepCalls: (id: string, messageId: string): Promise<{ id: string; tool_calls: ToolCall[] }> =>
      request(
        `/api/conversations/${encodeURIComponent(id)}/messages/${encodeURIComponent(messageId)}`,
      ),

    /* What taking the running turn (while generating) or the last turn back
     * would do to the files it changed, and the digest Undo sends back.
     * Owner-only; refused while Project Mode is off. */
    fileChanges: (id: string): Promise<FileChanges> =>
      request(`/api/conversations/${encodeURIComponent(id)}/file-changes`),

    /* What deleting the chat would do to messages between chats (the
     * delete confirm). Refused while Project Mode is off. */
    mailSummary: (id: string): Promise<MailSummary> =>
      request(`/api/conversations/${encodeURIComponent(id)}/mail-summary`),

    /* `{cancelled: true}`: a Stop landed during the compaction's pre-flight,
     * so it never started. */
    compact: (id: string, sendId: string | null = null): Promise<{ ok: true } | { cancelled: true; notices?: Notice[] }> =>
      request(`/api/conversations/${encodeURIComponent(id)}/compact`, {
        method: "POST",
        ...(sendId !== null ? { body: JSON.stringify({ send_id: sendId }) } : {}),
      }),
  },

  /* A reply's proposed file changes (Message.proposal). Owner-only, refused
   * while Project Mode is off; refusals: proposalRefusalOf. */
  proposals: {
    get: (conversationId: string, proposalId: string): Promise<Proposal> =>
      request(
        `/api/conversations/${encodeURIComponent(conversationId)}/proposals/${encodeURIComponent(proposalId)}`,
      ),

    /* `confirm_changed`: a write over a file changed since it was
     * proposed, or an append whose file is gone, goes ahead (409
     * changed_since without it). */
    apply: (
      conversationId: string,
      proposalId: string,
      opts: { confirm_changed?: boolean } = {},
    ): Promise<ProposalApplyResult> =>
      request(
        `/api/conversations/${encodeURIComponent(conversationId)}/proposals/${encodeURIComponent(proposalId)}/apply`,
        { method: "POST", body: JSON.stringify(opts.confirm_changed === true ? { confirm_changed: true } : {}) },
      ),

    /* The reply's open proposals, in order, until one can't apply. */
    applyAll: (
      conversationId: string,
      turnId: string,
      opts: { confirm_changed?: boolean } = {},
    ): Promise<ProposalsApplyAllResult> =>
      request(
        `/api/conversations/${encodeURIComponent(conversationId)}/turns/${encodeURIComponent(turnId)}/proposals/apply`,
        { method: "POST", body: JSON.stringify(opts.confirm_changed === true ? { confirm_changed: true } : {}) },
      ),
  },

  /* Project Mode. Every route is owner-scoped (another user's project is a
   * 404), and refused while the mode is off (isProjectModeOff). */
  projects: {
    list: (init: RequestInit = {}): Promise<Project[]> => request("/api/projects", init),

    /* With `password`, an encrypted project, unlocked in this browser. */
    create: (name: string, password?: string): Promise<Project> =>
      request("/api/projects", {
        method: "POST",
        body: JSON.stringify(
          password === undefined ? { name } : { name, encrypted: true, password },
        ),
      }),

    unlock: (id: string, password: string): Promise<UnlockTimes> =>
      keyRequest(
        id,
        request(`/api/projects/${encodeURIComponent(id)}/unlock`, {
          method: "POST",
          body: JSON.stringify({ password }),
        }),
      ),

    /* Locks it on every device. */
    lock: (id: string): Promise<void> =>
      request(`/api/projects/${encodeURIComponent(id)}/lock`, { method: "POST" }),

    changePassword: (id: string, old: string, next: string): Promise<UnlockTimes> =>
      keyRequest(
        id,
        request(`/api/projects/${encodeURIComponent(id)}/password`, {
          method: "PUT",
          body: JSON.stringify({ old, new: next }),
        }),
      ),

    get: (id: string, init: RequestInit = {}): Promise<Project> =>
      request(`/api/projects/${encodeURIComponent(id)}`, init),

    rename: (id: string, name: string): Promise<Project> =>
      request(`/api/projects/${encodeURIComponent(id)}`, {
        method: "PUT",
        body: JSON.stringify({ name }),
      }),

    remove: (id: string): Promise<void> =>
      request(`/api/projects/${encodeURIComponent(id)}`, { method: "DELETE" }),

    conversations: (id: string, init: RequestInit = {}): Promise<Conversation[]> =>
      request(`/api/projects/${encodeURIComponent(id)}/conversations`, init),

    deleteSummary: (id: string): Promise<ProjectDeleteSummary> =>
      request(`/api/projects/${encodeURIComponent(id)}/delete-summary`, {}, SLOW_ANSWER_MS),

    /* The Files tab was shown: its marks clear, on every device (the
     * feed's `files` event), from the next listing on; up to the listing's
     * `seenUpto` when given, else to now. `previous`, the stamp it
     * replaced (null: never looked; absent from an older server), is the
     * visit's `since` for files.list, so its marks stay all visit. */
    filesSeen: (
      id: string,
      seenUpto?: string | null,
    ): Promise<{ files_seen_at: string | null; previous?: string | null }> =>
      request<{ files_seen_at: string | null; previous?: string | null }>(
        `/api/projects/${encodeURIComponent(id)}/files-seen`,
        {
          ...BACKGROUND,
          method: "PUT",
          body: JSON.stringify(seenUpto === undefined ? {} : { seen_upto: seenUpto }),
        },
      ).then((seen) => {
        if (!("previous" in seen) || seen.previous !== seen.files_seen_at) filesEdited(id);
        return seen;
      }),

    /* The project's messages between its chats: `recent` = its latest notes. */
    mail: (id: string, view: "recent" = "recent"): Promise<MailList> =>
      request(`/api/projects/${encodeURIComponent(id)}/mail?view=${view}`),

    /* What waits for the user across the project's chats. */
    waiting: (id: string): Promise<MailWaitingList> =>
      request(`/api/projects/${encodeURIComponent(id)}/mail?view=waiting`),

    /* The activity feed's snapshot, without the stream (as the wire has
     * it: projectFeed's normalizeSnapshot makes it the store's). */
    activity: (): Promise<{ projects: Record<string, unknown>; chats: Record<string, unknown> }> =>
      request("/api/projects/activity"),

    /* The project's automatic replies, all at once: `stop` cancels the one
     * running (its question given up: the chat that asked is told, and the
     * question waits for the user) and holds the rest until `resume`. The
     * user's own messages are untouched. `resume` also lifts what a restart,
     * Project Mode off or an encrypted project's lock paused, and answers
     * the same when nothing was. */
    automatic: {
      stop: (id: string): Promise<unknown> =>
        request(`/api/projects/${encodeURIComponent(id)}/automatic/stop`, { method: "POST" }),
      resume: (id: string): Promise<unknown> =>
        request(`/api/projects/${encodeURIComponent(id)}/automatic/resume`, { method: "POST" }),
    },

    /* One paused run of automatic replies (those that followed one message
     * of the user's): `allow` lets it continue with more replies (a budget
     * pause) or file changes (a changes pause); `resume` lifts any other
     * pause (a restart, Project Mode off, the project's key gone); `hide` is Leave paused (it stays
     * paused, its banner hidden on every device). 409 `not_paused` once it
     * is no longer paused. */
    chains: {
      allow: (id: string, chain: string): Promise<unknown> =>
        request(`/api/projects/${encodeURIComponent(id)}/chains/${encodeURIComponent(chain)}/allow`, {
          method: "POST",
        }),
      resume: (id: string, chain: string): Promise<unknown> =>
        request(`/api/projects/${encodeURIComponent(id)}/chains/${encodeURIComponent(chain)}/resume`, {
          method: "POST",
        }),
      hide: (id: string, chain: string): Promise<unknown> =>
        request(`/api/projects/${encodeURIComponent(id)}/chains/${encodeURIComponent(chain)}/hide`, {
          method: "POST",
        }),
    },
  },

  /* One message between chats, owner-scoped (404 otherwise). */
  mail: {
    /* The message whole (a transcript's copy may be clipped). */
    get: (id: string): Promise<MailPiece> => request(`/api/mail/${encodeURIComponent(id)}`),

    /* Don't send: a waiting message stays out of the next message; for a
     * question, Dismiss: it is never answered, and the chat that asked is
     * told. → the message; 409 `not_waiting` (with its `state`) once it no
     * longer waits. */
    dismiss: (id: string): Promise<MailPiece> =>
      request(`/api/mail/${encodeURIComponent(id)}/dismiss`, { method: "POST" }),
  },

  storage: (): Promise<Storage> => request("/api/storage"),

  /* The project file store. Every route is owner-scoped (404 otherwise).
   * Names travel in bodies only, never in a URL (the access log records
   * paths). Structured refusals carry `detail: {error, message, …}`. */
  files: {
    /* `since`: marks against that stamp instead of the owner's. */
    list: (projectId: string, folderId: string | null, since: string | null = null): Promise<FolderListing> =>
      request(
        `${projectPath(projectId)}/folders/${folderId === null ? "root" : encodeURIComponent(folderId)}` +
          (since === null ? "" : `?since=${encodeURIComponent(since)}`),
      ),

    folders: async (projectId: string): Promise<ProjectFolder[]> =>
      (await request<{ folders: ProjectFolder[] }>(`${projectPath(projectId)}/folders`)).folders,

    /* `merge` answers the folder already there (200) instead of 409;
     * `keep_both` picks a free name ("docs (2)"). */
    mkdir: (
      projectId: string,
      parentId: string | null,
      name: string,
      onConflict: "ask" | "keep_both" | "merge" = "ask",
    ): Promise<FolderEntry> =>
      request(`${projectPath(projectId)}/folders`, {
        method: "POST",
        body: JSON.stringify({ parent_id: parentId, name, on_conflict: onConflict }),
      }),

    check: (projectId: string, plan: CheckRequest): Promise<CheckPlan> =>
      request(`${projectPath(projectId)}/files/check`, {
        method: "POST",
        body: JSON.stringify({ folder_id: plan.folderId, dirs: plan.dirs, files: plan.files }),
      }),

    /* The files whose content changed most recently, newest first (M19). */
    recent: async (projectId: string, limit = 6): Promise<RecentFile[]> =>
      (await request<{ files: RecentFile[] }>(`${projectPath(projectId)}/files/recent?limit=${limit}`)).files,

    get: (projectId: string, fileId: string): Promise<{ entry: FileEntry; path: PathStep[] }> =>
      request(filePath(projectId, fileId)),

    rename: (projectId: string, entryId: string, name: string): Promise<Entry> =>
      edited(projectId, request(`${projectPath(projectId)}/entries/${encodeURIComponent(entryId)}`, {
        method: "PUT",
        body: JSON.stringify({ name }),
      })),

    remove: (projectId: string, entryId: string): Promise<void> =>
      edited(projectId, request(`${projectPath(projectId)}/entries/${encodeURIComponent(entryId)}`, {
        method: "DELETE",
      })),

    deleteSummary: (projectId: string, entryId: string): Promise<EntryDeleteSummary> =>
      request(`${projectPath(projectId)}/entries/${encodeURIComponent(entryId)}/delete-summary`, {}, SLOW_ANSWER_MS),

    /* Ids travel in bodies: thousands don't belong in a logged URL. */
    deleteSummaryMany: (projectId: string, ids: string[]): Promise<EntriesDeleteSummary> =>
      request(`${projectPath(projectId)}/entries/delete-summary`, {
        method: "POST",
        body: JSON.stringify({ ids }),
      }),

    removeMany: (projectId: string, ids: string[]): Promise<{ deleted: number; gone: number }> =>
      edited(projectId, request(`${projectPath(projectId)}/entries/delete`, {
        method: "POST",
        body: JSON.stringify({ ids }),
      })),

    /* All or nothing: a clash nothing settles is a 409 (isMoveConflicts),
     * and the same request is sent again with the answers. */
    move: (projectId: string, body: MoveRequest): Promise<MoveResult> =>
      edited(projectId, request(`${projectPath(projectId)}/entries/move`, {
        method: "POST",
        body: JSON.stringify(body),
      })),

    /* Newest first, 50 at a time; `before` pages back by number. */
    versions: (projectId: string, fileId: string, before?: number): Promise<VersionPage> =>
      request(
        `${filePath(projectId, fileId)}/versions${before === undefined ? "" : `?before=${before}`}`,
      ),

    restore: (projectId: string, fileId: string, versionId: string): Promise<{ entry: FileEntry }> =>
      edited(projectId, request(`${versionPath(projectId, fileId, versionId)}/restore`, {
        method: "POST",
        body: "{}",
      })),

    /* A hand edit of the current text version: 201 edited, 200 unchanged;
     * 409 changed_since carries the entry as it is now. */
    editText: (
      projectId: string,
      fileId: string,
      text: string,
      baseVersionId: string,
    ): Promise<{ outcome: "edited" | "unchanged"; entry: FileEntry }> =>
      edited(projectId, request(`${filePath(projectId, fileId)}/text`, {
        method: "PUT",
        body: JSON.stringify({ text, base_version_id: baseVersionId }),
      })),

    removeVersion: (projectId: string, fileId: string, versionId: string): Promise<void> =>
      edited(projectId, request(versionPath(projectId, fileId, versionId), { method: "DELETE" })),

    /* The visible versions numbered below `olderThan`'s (the one shown as current). */
    olderVersionsSummary: (projectId: string, fileId: string, olderThan: string): Promise<OlderVersionsSummary> =>
      request(
        `${filePath(projectId, fileId)}/versions/delete-summary?older_than=${encodeURIComponent(olderThan)}`,
        {},
        SLOW_ANSWER_MS,
      ),

    removeOlderVersions: (projectId: string, fileId: string, olderThan: string): Promise<{ removed: number }> =>
      edited(projectId, request(`${filePath(projectId, fileId)}/versions?older_than=${encodeURIComponent(olderThan)}`, {
        method: "DELETE",
      })),

    text: (projectId: string, fileId: string, versionId: string): Promise<TextPreview> =>
      request(`${versionPath(projectId, fileId, versionId)}/text`),

    pages: (projectId: string, fileId: string, versionId: string): Promise<PagesPreview> =>
      request(`${versionPath(projectId, fileId, versionId)}/pages`, {}, SLOW_ANSWER_MS),

    /* A version attached to a message not sent yet: the upload shape plus
     * `project`. Refusals are structured 422s naming the numbers
     * (fileWords.attachRefusal), or plain-string 404s. */
    attach: (projectId: string, fileId: string, versionId: string, target: AttachTarget): Promise<UploadResult> =>
      request(`${versionPath(projectId, fileId, versionId)}/attach`, {
        method: "POST",
        body: JSON.stringify(target),
      }),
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
     * stub cannot know its kind before the refetch. A project PDF's document
     * row answers octet-stream (the original, download only). */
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
      if (type.startsWith("application/octet-stream")) {
        throw new ApiError(415, "This attachment can only be downloaded.", null);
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
        request(`/api/admin/endpoints/${encodeURIComponent(id)}`, {}, SLOW_ANSWER_MS),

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

    /* M8.7: the limits an admin may change at runtime. GET → the
     * effective value, the env default and which is in force, per key; PUT
     * takes any subset, null clearing an override (422 outside the bounds,
     * which the server owns), and answers the same shape. */
    limits: {
      get: (): Promise<AdminLimits> => request("/api/admin/settings"),
      put: (changes: Partial<Record<LimitKey, number | null>>): Promise<AdminLimits> =>
        request("/api/admin/settings", { method: "PUT", body: JSON.stringify(changes) }),
    },

    /* The mode switches. The PUT takes every key and answers the same shape. */
    modes: {
      get: (): Promise<Modes> => request("/api/admin/modes"),
      put: (modes: Modes): Promise<Modes> =>
        request("/api/admin/modes", { method: "PUT", body: JSON.stringify(modes) }),
    },

    /* The Disk page. Every refusal is `detail: {error, message}`: 409
     * `busy` while the janitor or another action holds its lock,
     * `cleanup_running`, and `changed` (with `figures`) when the set pinned
     * by the confirm has grown; the stray removal also `not_paused` and
     * `all_strays`. A cleanup sends the cutoff and count its confirm showed. */
    disk: {
      get: (): Promise<DiskFigures> => request("/api/admin/disk", {}, SLOW_ANSWER_MS),
      preview: (mode: CleanupMode, uids: string[], days: number): Promise<CleanupPreview> =>
        request("/api/admin/disk/cleanup/preview", {
          method: "POST",
          body: JSON.stringify({ mode, uids, days }),
        }),
      cleanup: (
        mode: CleanupMode,
        uids: string[],
        cutoff: string,
        count: number,
      ): Promise<CleanupResult> =>
        request("/api/admin/disk/cleanup", {
          method: "POST",
          body: JSON.stringify({ mode, uids, cutoff, count }),
        }),
      janitor: (): Promise<JanitorRun> => request("/api/admin/disk/janitor", { method: "POST" }),
      clearCache: (): Promise<CacheCleared> =>
        request("/api/admin/disk/cache/clear", { method: "POST" }),
      strays: (): Promise<StrayReview> => request("/api/admin/disk/strays", {}, SLOW_ANSWER_MS),
      removeStrays: (files: number, bytes: number): Promise<StraysRemoved> =>
        request("/api/admin/disk/strays/delete", {
          method: "POST",
          body: JSON.stringify({ files, bytes }),
        }),
    },

    /* The configuration wizard (see WizardReport): runs on ANY listed model,
     * row or not (404 only for an unknown endpoint), on click only, and
     * never writes model_settings — the result lands in wizard_runs and the
     * admin confirms the proposal through the form. About 70 upstream
     * requests, up to 20 with page-sized pictures, each bounded at 120 s:
     * minutes on a slow local model. */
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

function projectPath(projectId: string): string {
  return `/api/projects/${encodeURIComponent(projectId)}`;
}

function filePath(projectId: string, fileId: string): string {
  return `${projectPath(projectId)}/files/${encodeURIComponent(fileId)}`;
}

function versionPath(projectId: string, fileId: string, versionId: string): string {
  return `${filePath(projectId, fileId)}/versions/${encodeURIComponent(versionId)}`;
}

/* A version's bytes, always saved as a file (Content-Disposition:
 * attachment, octet-stream). */
export function fileDownloadUrl(projectId: string, fileId: string, versionId: string): string {
  return `${versionPath(projectId, fileId, versionId)}/download`;
}

/* A web page's or drawing's static preview (the file's current name
 * decides which): served only into the viewer's sandboxed frame or as an
 * image, with nothing loaded. */
export function filePreviewUrl(projectId: string, fileId: string, versionId: string): string {
  return `${versionPath(projectId, fileId, versionId)}/preview`;
}

/* A server-made PNG/JPEG preview of an image version. */
export function fileImageUrl(projectId: string, fileId: string, versionId: string): string {
  return `${versionPath(projectId, fileId, versionId)}/image`;
}

/* One rendered page (1-based) of a PDF version, after api.files.pages. */
export function filePageUrl(
  projectId: string,
  fileId: string,
  versionId: string,
  page: number,
): string {
  return `${versionPath(projectId, fileId, versionId)}/pages/${page}`;
}

export interface ProjectUpload {
  promise: Promise<UploadOutcome>;
  abort: () => void;
}

/* POST /api/projects/{pid}/files — one file as the raw body. XHR, not
 * fetch: fetch reports no upload progress, and a streamed fetch body drops
 * Content-Length, which the route requires. The Content-Type must be set by
 * hand (the Blob's own type would be sent and refused with 415); the name
 * rides a header, percent-encoded, and the query carries ids only.
 * `onSent` fires once the last byte has left (the server is still hashing
 * and storing it). Failures reject with ApiError; abort() rejects with an
 * AbortError DOMException. */
export function uploadProjectFile(options: {
  projectId: string;
  folderId: string | null;
  file: Blob;
  name: string;
  onConflict: UploadConflictPolicy;
  onProgress?: (loaded: number, total: number) => void;
  onSent?: () => void;
}): ProjectUpload {
  const xhr = new XMLHttpRequest();
  const query = new URLSearchParams();
  if (options.folderId !== null) query.set("folder_id", options.folderId);
  query.set("on_conflict", options.onConflict);
  const promise = new Promise<UploadOutcome>((resolve, reject) => {
    xhr.open("POST", `${projectPath(options.projectId)}/files?${query.toString()}`);
    xhr.responseType = "text";
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.setRequestHeader(UPLOAD_HEADER, "1");
    xhr.setRequestHeader("X-Bungalow-Filename", encodeURIComponent(options.name));
    xhr.upload.onprogress = (event) => {
      options.onProgress?.(event.loaded, event.lengthComputable ? event.total : options.file.size);
    };
    xhr.upload.onload = () => options.onSent?.();
    xhr.onload = () => {
      noteServerDate(xhr.getResponseHeader("date"));
      let body: unknown = null;
      try {
        body = JSON.parse(xhr.responseText);
      } catch {
        /* a proxy's HTML error page */
      }
      if (xhr.status >= 200 && xhr.status < 300 && body !== null) {
        resolve(body as UploadOutcome);
        return;
      }
      const detail = (body as { detail?: unknown } | null)?.detail ?? xhr.statusText;
      const error = new ApiError(xhr.status, detail, body);
      const retry = Number.parseInt(xhr.getResponseHeader("retry-after") ?? "", 10);
      if (retry >= 0) error.retryAfter = retry;
      noteRefusal(error);
      reject(error);
    };
    xhr.onerror = () => reject(new TypeError("network error"));
    xhr.ontimeout = () => reject(new TypeError("network error"));
    xhr.onabort = () => reject(new DOMException("Upload cancelled.", "AbortError"));
    xhr.send(options.file);
  });
  return { promise, abort: () => xhr.abort() };
}

/* ---- M1 surface: streaming, drafts, toggles ---------------------------- */

/* What rides every send and is snapshotted onto its rows. The two toggles
 * are seeded from user_settings (GET /api/settings through toggles.ts,
 * localStorage as the first-paint mirror) and overridden by the
 * conversation's composer_prefs once one is open; the reasoning level
 * is the composer control's current level — null means "the row's
 * default", and an explicit level must be one of the row's levels (the
 * server 422s naming them; never a silent substitution). */
export interface RegenerateTarget {
  user_id: string;
  reply_id: string;
  files?: string;
  mail?: string;
}

export interface SendOpts {
  reasoning_level: string | null;
  stream: boolean;
  /* Ids from api.attachments.upload, at most 8, each unlinked and owned
   * by the requester (the server 404s otherwise). Omitted = none; the wire
   * body always carries the key. Content may be "" only alongside a
   * non-empty list. */
  attachment_ids?: string[];
  /* The questions this send answers (mail ids): one waiting here (the
   * reply is sent back as its answer), or one this chat is answering whose
   * answers have arrived (they go with it). Omitted or empty = none, and
   * the body then has no `carry` key. Content may be "" with a carry. A
   * question no longer waiting is refused, nothing written:
   * `request_unavailable` (the stream's error, or 409 before it). */
  carry?: string[];
  /* This send's own id, which the feed's `turn_started` echoes and Stop
   * names until the generation's id is known. */
  send_id?: string;
  /* The draft as this page last saved it (null: none it knows of). The
   * server clears its stored draft only when that is NULL, equal to this,
   * or a trimmed prefix of the sent text, so a newer draft another device
   * saved survives. Omitted = the key is left out (an older client). */
  draft_seen?: string | null;
  /* Answer and Send now: the typed text stays in the composer, so the server
   * leaves its stored draft alone. */
  keep_draft?: boolean;
  /* M20: send to `…/regenerate` instead — the latest turn named (both ids),
   * with Undo's digests; the server takes its reply back and sends its
   * message again, so `content`, `attachment_ids`, `carry` and
   * `draft_seen` are not sent. */
  regenerate?: RegenerateTarget;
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
 * none; "cancelled" is the user's Stop — same rollback-to-draft,
 * but NOT an error. "compacted" ends a compaction's generation: the
 * summary is written, and the client refetches the detail; a compaction
 * emits no reasoning/content events, and its failure is the same "error"
 * event. "notice" (M3 audit fix set) is a per-turn advisory (see Notice),
 * emitted at most once per code and before any content event (the wait
 * line's codes may return before each later step). sse.ts lists every type
 * in EVENT_TYPES — one not listed there is skipped as unknown, so a new
 * server event needs an entry there too.
 *
 * A reply that uses tools runs in steps inside the one generation: a step
 * is a model request that called tools. `tool_call` (one per call, at the
 * step's end, before it runs: "the model asked") and `tool_result` (one
 * per call, once the step's rows are stored: `row_id` names the tool row)
 * carry a one-line summary, never arguments or results; `step` says `n`
 * tool steps are stored and the next request begins, `limit` being the
 * most a reply may take. Every terminal carries `steps`, the tool steps
 * stored; an early end of a tool turn removes the whole turn — `error`
 * with `step_limit` (and `limit`), `loop_guard`, `out_of_room`,
 * `tool_call_cut_off` or `project_mode_off` (status 403), or `cancelled`
 * for a Stop — and `dropped_attachments` lists what could not go back.
 * `pictures_exhausted` (on `loop_guard` or `step_limit`) says the reply
 * had run out of pictures before it ended: "reply_limit" (the most one
 * reply may show) or "byte_room" (the room one send has for pictures); an
 * older server sends true, read as "byte_room". `repeated` (on `loop_guard`)
 * names what was repeated: "file_call", "message" or "list_chats".
 * `relayed_refusals` (on `step_limit`, present only when above 0) counts
 * the writes kept as proposals (the reply carried, or its chat holds,
 * another chat's words) when the end is put down to them; each one's
 * tool row is an error that carries its `proposal`.
 *
 * A call that changed a file has `change` on its `tool_result` (the file
 * and the kind of version, never content or a path), and one that stored a
 * message `sent` (that message, which goes when the reply finishes); a
 * call after a write in the same step was not run and has `deferred: true`
 * (with `ok` false, never a failure); a write kept as a proposal has its
 * `proposal`, and one proposed already `proposal_duplicate: true` (both
 * `ok` false, never a failure). Taking a reply back reverts its file
 * changes too: `cancelled` and every `error` carry `files` (what that did,
 * absent when nothing) or `files_pending: true` when it couldn't be done — the reply
 * then stays, and `draft` is not the composer's. A send that first took
 * back an earlier unfinished reply says so in a `notice` with code
 * `earlier_reply_undone` and that reply's `files`, and its `cancelled`
 * and `conversation_changed` ends carry that notice in `notices` too.
 * None of these fields ends a turn.
 *
 * A reply that tried to change files past its limit ends there but is
 * KEPT, its file changes with it: `done` with `content` "" and a
 * `changes_limit` notice in its `notices`, the stored turn ending on that
 * step's tool rows. The other kept ends land the same way, each with its
 * own code: `proposal_repeated` (the same change proposed a third time),
 * `step_limit` (the step limit, in a reply that proposed) and
 * `messages_limit` (a send after the message limit was reached). An error
 * frame from the model partway through a reply is `error`
 * "upstream_failed", a failed send like any other. */
export type StreamEvent =
  | { type: "reasoning"; text: string }
  | { type: "content"; text: string }
  | ({ type: "notice" } & Notice)
  | { type: "step"; n: number; limit: number }
  | { type: "tool_call"; step: number; index: number; call_id: string; name: string; summary: string }
  | {
      type: "tool_result";
      step: number;
      call_id: string;
      row_id: string;
      ok: boolean;
      summary: string;
      change?: { file_id: string; action: WriteAction };
      deferred?: boolean;
      /* A send_message call that stored a message: it, as it stood then. */
      sent?: MailPiece | null;
      /* A write kept as a proposal: its row's `proposal`; one the reply had
       * proposed already: `proposal_duplicate`. */
      proposal?: ProposalRef | null;
      proposal_duplicate?: boolean;
    }
  | {
      type: "done";
      content: string;
      reasoning: string | null;
      finish_reason: string;
      prompt_tokens: number | null;
      turn_id?: string;
      steps?: number;
      notices?: Notice[];
    }
  | {
      type: "error";
      error: string;
      status: number | null;
      code: string | null;
      detail: string;
      draft?: string;
      /* No draft on the server holds it: its rollback failed. */
      draft_unsaved?: boolean;
      steps?: number;
      limit?: number;
      image_bytes?: number;
      max_image_bytes?: number;
      attachments?: UploadResult[];
      dropped_attachments?: DroppedAttachment[];
      pictures_exhausted?: "reply_limit" | "byte_room" | boolean;
      repeated?: "file_call" | "message" | "list_chats";
      relayed_refusals?: number;
      pictures_viewed?: boolean;
      only_wrote?: boolean;
      files?: RevertReport;
      files_pending?: boolean;
      notices?: Notice[];
    }
  | {
      type: "cancelled";
      draft?: string;
      kept?: boolean;
      steps?: number;
      /* An automatic reply's: why it was cancelled (the generation's
       * cancel reason: `stop`, `project_stop`, `preempted`,
       * `request_withdrawn`, `delete`, `drain`, `mode_off`,
       * `project_mode_off`) and what became of its mail (`gave_up`,
       * `requeued`, `paused`, `aborted`). Absent on the user's own. */
      reason?: string;
      outcome?: string;
      attachments?: UploadResult[];
      dropped_attachments?: DroppedAttachment[];
      files?: RevertReport;
      files_pending?: boolean;
      notices?: Notice[];
    }
  | { type: "compacted"; upto_message_id: string; created_at: string; kept_exchanges?: number };

/* POST /api/conversations/{id}/messages with {content, attachment_ids,
 * reasoning_level, stream} (and `carry` when the send answers questions). Since M1.5 the ENGINE call always streams; the body's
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
  onheard?: Heard,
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
  onheard?: Heard,
): Promise<SendResult | SendCancelled> | AsyncGenerator<StreamEvent, void, void> {
  const base = `/api/conversations/${encodeURIComponent(conversationId)}`;
  const path = opts.regenerate !== undefined ? `${base}/regenerate` : `${base}/messages`;
  const sendId = opts.send_id !== undefined ? { send_id: opts.send_id } : {};
  /* The wire body always carries reasoning_level (null = the row's default). */
  const body = JSON.stringify(
    opts.regenerate !== undefined
      ? { ...opts.regenerate, stream: opts.stream, ...sendId }
      : {
          content,
          attachment_ids: opts.attachment_ids ?? [],
          reasoning_level: opts.reasoning_level,
          stream: opts.stream,
          ...(opts.carry !== undefined && opts.carry.length > 0 ? { carry: opts.carry } : {}),
          ...sendId,
          ...(opts.draft_seen !== undefined ? { draft_seen: opts.draft_seen } : {}),
          ...(opts.keep_draft === true ? { keep_draft: true } : {}),
        },
  );
  if (!opts.stream) {
    return request<SendResult | SendCancelled>(path, { method: "POST", body });
  }
  return streamRequest(
    path,
    { method: "POST", headers: { "Content-Type": "application/json" }, body, signal },
    EVENT_TYPES,
    onheard,
  );
}

/* Shared fetch → SSE bridge (EventSource cannot POST, so both directions ride
 * fetch + parseSSE). The generator body runs lazily, so pre-stream HTTP
 * failures surface as ApiError at the first iteration — the documented
 * contract for sendMessage and reattachStream. Aborting init.signal rejects
 * the pending reader.read() (AbortError out of the iteration) and closes the
 * connection at once — the teardown path for idle streams. */
async function* streamRequest<T = StreamEvent>(
  path: string,
  init: RequestInit,
  types: ReadonlySet<string> = EVENT_TYPES,
  onheard?: Heard,
): AsyncGenerator<T, void, void> {
  const response = await fetch(path, {
    ...init,
    headers: { Accept: "text/event-stream", ...init.headers },
  });
  if (!response.ok) await throwApiError(response);
  if (response.body === null) {
    throw new ApiError(0, "response has no body");
  }
  yield* parseSSE<T>(response.body, types, onheard);
}

/* GET /api/conversations/{id}/stream (SSE) — attach to the in-flight
 * generation from any device: buffered events replay from the start, then
 * live ones follow until done/error. `after`: the frame id of the last event
 * applied (sse.frameId) — the server resumes after it when it names the
 * running generation, else starts over (the first frame's index is then 0). 404 (thrown as ApiError on first
 * iteration) when nothing is generating — treat as "already done" and
 * refetch the conversation. `signal`: see sendMessage — aborting is the only
 * prompt teardown for an idle stream (a non-streaming send's reattach emits
 * NOTHING until its terminal event, so the pending read can hold the
 * connection open for the whole generation). */
export function reattachStream(
  conversationId: string,
  signal?: AbortSignal,
  after: string | null = null,
  onheard?: Heard,
): AsyncGenerator<StreamEvent, void, void> {
  const query = after === null ? "" : `?after=${encodeURIComponent(after)}`;
  return streamRequest(
    `/api/conversations/${encodeURIComponent(conversationId)}/stream${query}`,
    { ...BACKGROUND, method: "GET", signal },
    EVENT_TYPES,
    onheard,
  );
}

/* GET /api/projects/activity/stream (SSE) — the signed-in user's activity
 * feed across all their projects: a `snapshot` frame first, then deltas,
 * never a terminal (the stream ends when the server drops it; `resync`
 * says it did so on purpose). Refused (403 project_mode_off) while Project
 * Mode is off. `signal`: aborting is the only prompt teardown. */
export function activityStream(signal?: AbortSignal, onheard?: Heard): AsyncGenerator<FeedEvent, void, void> {
  return streamRequest<FeedEvent>("/api/projects/activity/stream", { method: "GET", signal }, FEED_EVENT_TYPES, onheard);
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
  opts: { keepalive?: boolean; prefs?: ComposerPrefs; seen?: string; signal?: AbortSignal } = {},
): Promise<void> {
  const body: { draft: string; composer_prefs?: ComposerPrefs; seen?: string } = { draft: text };
  if (opts.prefs !== undefined) body.composer_prefs = opts.prefs;
  if (opts.seen !== undefined) body.seen = opts.seen;
  const response = await fetch(`/api/conversations/${encodeURIComponent(conversationId)}/draft`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    keepalive: opts.keepalive ?? false,
    ...(opts.signal !== undefined ? { signal: opts.signal } : {}),
  });
  if (!response.ok) await throwApiError(response);
  // Response body (if any) is irrelevant — the draft is fire-and-forget.
}
