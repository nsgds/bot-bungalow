/* Turns in a transcript. A turn is the row that starts it (a user row) and
 * every row its reply wrote: step rows (assistant rows carrying
 * `tool_calls`), their tool rows, and the final assistant row (none when
 * the reply ended on a step: the change limit keeps it so). Rows older
 * than turn ids pair positionally: a row belongs to the latest turn start
 * before it, which is also what `turn_id` says for every newer row. */

import type { Message, ToolCall } from "./api";
import { isProposal, isRepeatedProposal } from "./proposals";

type TurnRow = Pick<Message, "id" | "role" | "turn_id">;

/* The server's predicate: `turn_id = id`, or a user row the backfill
 * could not place (no `turn_id`). */
export function startsTurn(row: TurnRow): boolean {
  if (row.turn_id !== undefined && row.turn_id !== null) return row.turn_id === row.id;
  return row.role === "user";
}

export function isStepRow(row: Pick<Message, "role" | "tool_calls">): boolean {
  return row.role === "assistant" && Array.isArray(row.tool_calls) && row.tool_calls.length > 0;
}

export function isToolRow(row: Pick<Message, "role">): boolean {
  return row.role === "tool";
}

/* One step: its assistant row and the tool rows answering its calls (a
 * tool row whose step row is missing gets a group of its own). */
export interface StepGroup {
  row: Message | null;
  results: Message[];
}

export interface Turn {
  /* The starting row; null for rows before any (orphans of old data). */
  user: Message | null;
  rows: Message[];
  steps: StepGroup[];
  /* The last assistant row without tool calls: the answer; null when the
   * reply ended on its steps. */
  final: Message | null;
}

export function groupTranscript(messages: readonly Message[]): Turn[] {
  const turns: Turn[] = [];
  let current: Turn | null = null;
  for (const row of messages) {
    if (current === null || startsTurn(row)) {
      current = { user: startsTurn(row) ? row : null, rows: [], steps: [], final: null };
      turns.push(current);
    }
    current.rows.push(row);
    if (current.user === row) continue;
    if (isStepRow(row)) {
      current.steps.push({ row, results: [] });
    } else if (isToolRow(row)) {
      const answers = (step: StepGroup) =>
        step.row?.tool_calls?.some((call) => call.id === row.tool_call_id) ?? false;
      const owner = current.steps.find(answers) ?? current.steps[current.steps.length - 1];
      if (owner === undefined) current.steps.push({ row: null, results: [row] });
      else owner.results.push(row);
    } else if (row.role === "assistant") {
      current.final = row;
    }
  }
  return turns;
}

/* The turn a reply landed as: the one `turnId` starts, else the last. */
export function landedTurn(messages: readonly Message[], turnId?: string | null): Turn | undefined {
  const turns = groupTranscript(messages);
  return turns.find((turn) => typeof turnId === "string" && turn.user?.id === turnId) ?? turns.at(-1);
}

/* The last turn, for Undo: its starting row and its last row (the same row
 * when the message has no reply yet). Null when no row starts a turn. */
export function lastTurn(
  messages: readonly Message[],
): { start: Message; startIndex: number; last: Message } | null {
  for (let i = messages.length - 1; i >= 0; i--) {
    if (startsTurn(messages[i])) {
      return { start: messages[i], startIndex: i, last: messages[messages.length - 1] };
    }
  }
  return null;
}

export interface CallPair {
  call: ToolCall | null;
  result: Message | null;
}

/* A step's calls with their results, in the order the model made them; a
 * result whose call is not on the row comes last with no call. */
export function pairCalls(step: StepGroup): CallPair[] {
  const calls = step.row?.tool_calls ?? [];
  const pairs: CallPair[] = calls.map((call) => ({
    call,
    result: step.results.find((row) => row.tool_call_id === call.id) ?? null,
  }));
  for (const row of step.results) {
    if (!calls.some((call) => call.id === row.tool_call_id)) pairs.push({ call: null, result: row });
  }
  return pairs;
}

function counted(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

/* One file a turn changed, from its tool rows' `change` refs: created when
 * the turn made it; the reply's net change runs from `baseVersionId` (the
 * version before the turn first wrote it; null for a file it created) to
 * `versionId`, the turn's last version of it. `key` names it in a list:
 * its id, or its version's for a deleted file whose id is gone (null). */
export interface TurnFile {
  key: string;
  fileId: string | null;
  path: string;
  created: boolean;
  /* The file was deleted since. */
  gone: boolean;
  baseVersionId: string | null;
  versionId: string;
  number: number;
}

/* The files a turn's steps changed, each once, in the order first changed. */
export function turnFiles(steps: readonly StepGroup[]): TurnFile[] {
  const files = new Map<string, TurnFile>();
  for (const step of steps) {
    for (const row of step.results) {
      const change = row.change;
      if (change === null || change === undefined) continue;
      const key = change.file_id ?? `v:${change.version_id}`;
      const known = files.get(key);
      if (known === undefined) {
        /* Every write of a file the turn created carries a null base, so a
         * later write still says so once the first version is deleted; an
         * older server without the field falls back to the parent. */
        const created = change.action === "created" || change.turn_base_version_id === null;
        files.set(key, {
          key,
          fileId: change.file_id,
          path: change.path,
          created,
          gone: change.gone,
          baseVersionId: created ? null : (change.turn_base_version_id ?? change.parent_version_id ?? null),
          versionId: change.version_id,
          number: change.number,
        });
        continue;
      }
      known.path = change.path;
      known.gone ||= change.gone;
      if (change.number >= known.number) {
        known.versionId = change.version_id;
        known.number = change.number;
      }
    }
  }
  return [...files.values()];
}

/* What a tool turn did, as its fold line says it, the file changes first,
 * then the messages it sent: "4 steps · changed 2 files, created 1 · sent 1
 * note · read 2 files, 1 search, listed chats". Files are counted once each
 * (a created file is not also changed), the rest by tool name, failures
 * apart; a deferred call (not run yet) is neither, nor is a write proposed
 * already, and a write refused as a proposal is a proposed change
 * ("proposed 2 changes"), never a failure; once applied it is its file's
 * change alone.
 * Never a path or a title. */
export function foldLabel(steps: readonly StepGroup[]): string {
  let reads = 0;
  let views = 0;
  let searches = 0;
  let listings = 0;
  let chatLists = 0;
  let notes = 0;
  let requests = 0;
  let failed = 0;
  let proposed = 0;
  for (const step of steps) {
    for (const row of step.results) {
      if (row.tool_status === "deferred" || isRepeatedProposal(row)) continue;
      if (isProposal(row.proposal)) {
        if (row.proposal.applied == null) proposed += 1;
      } else if (row.tool_status === "error") failed += 1;
      else if (row.tool_name === "read_file") reads += 1;
      else if (row.tool_name === "view_file") views += 1;
      else if (row.tool_name === "search_files") searches += 1;
      else if (row.tool_name === "list_files") listings += 1;
      else if (row.tool_name === "list_chats") chatLists += 1;
      else if (row.tool_name === "send_message") {
        if (row.sent?.kind === "request") requests += 1;
        else notes += 1;
      }
    }
  }
  const parts: string[] = [];
  if (reads > 0) parts.push(`read ${counted(reads, "file", "files")}`);
  if (views > 0) parts.push(`viewed ${counted(views, "file", "files")}`);
  if (searches > 0) parts.push(counted(searches, "search", "searches"));
  if (listings > 0) parts.push(counted(listings, "listing", "listings"));
  if (chatLists > 0) parts.push("listed chats");
  if (failed > 0) parts.push(`${failed} failed`);
  const sent: string[] = [];
  if (notes > 0) sent.push(counted(notes, "note", "notes"));
  if (requests > 0) sent.push(counted(requests, "question", "questions"));
  const files = turnFiles(steps);
  const created = files.filter((file) => file.created).length;
  const changed = files.length - created;
  const changes: string[] = [];
  if (changed > 0) changes.push(`changed ${counted(changed, "file", "files")}`);
  if (created > 0) changes.push(changed > 0 ? `created ${created}` : `created ${counted(created, "file", "files")}`);
  if (proposed > 0) changes.push(`proposed ${counted(proposed, "change", "changes")}`);
  return [
    counted(steps.length, "step", "steps"),
    changes.join(", "),
    sent.length > 0 ? `sent ${sent.join(", ")}` : "",
    parts.join(", "),
  ]
    .filter((part) => part !== "")
    .join(" · ");
}

/* A chip line cut after each "/", so a long path wraps at its folders on a
 * phone before it has to break mid-name. */
export function slashParts(text: string): string[] {
  return text.split(/(?<=\/)/);
}

/* The live indicator's progress: tool steps stored, against the limit. */
export function stepProgress(n: number, limit: number): string {
  return `${n} of up to ${limit} steps`;
}

/* A tool turn's fold, named by its starting row (or, for rows before any,
 * its first step or tool row). */
export function foldKey(turn: Turn): string {
  const first = turn.rows.find((row) => row !== turn.user && (isStepRow(row) || isToolRow(row)));
  return `fold:${turn.user?.id ?? first?.id ?? ""}`;
}

/* Where a turn's reply is drawn, for what goes with it (its notices, its
 * files line): its answer, or its fold when it ended on its steps (the
 * change limit's kept end, or changes not taken back yet). */
export function replyKey(turn: Turn): string {
  return turn.final?.id ?? foldKey(turn);
}

/* The transcript as drawn: every row but a turn's step and tool rows, which
 * are drawn as one fold where the first of them stands. */
export type TranscriptItem =
  | { kind: "row"; message: Message }
  | { kind: "fold"; key: string; turn: Turn; ids: string[] };

export function transcriptItems(messages: readonly Message[]): TranscriptItem[] {
  const items: TranscriptItem[] = [];
  for (const turn of groupTranscript(messages)) {
    const folded = turn.rows.filter((row) => row !== turn.user && (isStepRow(row) || isToolRow(row)));
    let foldPlaced = false;
    for (const row of turn.rows) {
      if (folded.includes(row)) {
        if (!foldPlaced) {
          items.push({ kind: "fold", key: foldKey(turn), turn, ids: folded.map((item) => item.id) });
          foldPlaced = true;
        }
        continue;
      }
      items.push({ kind: "row", message: row });
    }
  }
  return items;
}
