/* The write tools as the client sees them: their names, the verb each kind
 * of version reads as (the same in a chip and in History), a live event's
 * `change`, the live counts Stop's question is worded from and the
 * callout's live lines, and a write call's arguments as text. */

import type { ToolCall, WriteAction } from "./api";

export const WRITE_TOOLS: ReadonlySet<string> = new Set(["write_file", "edit_file", "append_file"]);

export function isWriteTool(name: string | null | undefined): boolean {
  return typeof name === "string" && WRITE_TOOLS.has(name);
}

const VERBS: Record<WriteAction, string> = {
  created: "Created",
  written: "Rewrote",
  edited: "Edited",
  appended: "Extended",
};

export function changeVerb(action: string): string {
  return VERBS[action as WriteAction] ?? "Changed";
}

const ACTIONS: ReadonlySet<string> = new Set(Object.keys(VERBS));

export interface LiveChange {
  file_id: string;
  action: WriteAction;
}

/* A `tool_result`'s `change`, or null when absent or malformed. */
export function changeOf(value: unknown): LiveChange | null {
  if (typeof value !== "object" || value === null) return null;
  const change = value as { file_id?: unknown; action?: unknown };
  if (typeof change.file_id !== "string" || typeof change.action !== "string" || !ACTIONS.has(change.action)) {
    return null;
  }
  return { file_id: change.file_id, action: change.action as WriteAction };
}

/* A file the running reply changed, for the callout: its id, and its
 * latest write's chip line as the server worded it. */
export interface LiveFileLine {
  key: string;
  text: string;
}

/* Each file the live calls changed once, in the order first changed, with
 * its latest successful write's line. */
export function liveFileLines(
  calls: ReadonlyArray<{ change: LiveChange | null; result: { ok: boolean; summary: string } | null }>,
): LiveFileLine[] {
  const lines = new Map<string, LiveFileLine>();
  for (const call of calls) {
    if (call.change === null || call.result === null || !call.result.ok) continue;
    lines.set(call.change.file_id, { key: call.change.file_id, text: call.result.summary });
  }
  return [...lines.values()];
}

/* Distinct files the live events changed, and those among them whose first
 * change created them — counted apart, so a created file is never also a
 * change. */
export function liveFileCounts(changes: ReadonlyArray<LiveChange | null>): { changed: number; created: number } {
  const first = new Map<string, WriteAction>();
  for (const change of changes) {
    if (change !== null && !first.has(change.file_id)) first.set(change.file_id, change.action);
  }
  const created = [...first.values()].filter((action) => action === "created").length;
  return { changed: first.size - created, created };
}

/* A JSON string member of a possibly cut-off object: the text up to its
 * closing quote, or all there is when the cut came first. Null when the key
 * isn't there. */
export function looseStringField(raw: string, key: string): string | null {
  const start = new RegExp(`"${key}"\\s*:\\s*"`).exec(raw);
  if (start === null) return null;
  const escapes: Record<string, string> = { n: "\n", t: "\t", r: "\r", b: "\b", f: "\f", '"': '"', "\\": "\\", "/": "/" };
  let out = "";
  let i = start.index + start[0].length;
  while (i < raw.length) {
    const ch = raw[i];
    if (ch === '"') return out;
    if (ch !== "\\") {
      out += ch;
      i += 1;
      continue;
    }
    const next = raw[i + 1];
    if (next === undefined) break;
    if (next === "u") {
      const hex = raw.slice(i + 2, i + 6);
      if (!/^[0-9a-fA-F]{4}$/.test(hex)) break;
      out += String.fromCharCode(parseInt(hex, 16));
      i += 6;
      continue;
    }
    out += escapes[next] ?? next;
    i += 2;
  }
  return out;
}

export interface WriteArguments {
  path: string | null;
  /* write_file's content or append_file's text. */
  text: string | null;
  oldText: string | null;
  newText: string | null;
  replaceAll: boolean;
}

/* What a write call asked for, as text. Its arguments may be cut off (the
 * detail clips them), so what doesn't parse is read member by member. */
export function writeArguments(call: ToolCall): WriteArguments {
  const textKey = call.name === "append_file" ? "text" : "content";
  let parsed: Record<string, unknown> | null = null;
  try {
    const value: unknown = JSON.parse(call.arguments);
    if (typeof value === "object" && value !== null && !Array.isArray(value)) parsed = value as Record<string, unknown>;
  } catch {
    /* cut off: read below */
  }
  const field = (key: string): string | null => {
    if (parsed !== null) return typeof parsed[key] === "string" ? (parsed[key] as string) : null;
    return looseStringField(call.arguments, key);
  };
  const replaceAll =
    parsed !== null
      ? parsed.replace_all === true || parsed.replace_all === "true"
      : /"replace_all"\s*:\s*(true|"true")/.test(call.arguments);
  return {
    path: field("path"),
    text: call.name === "edit_file" ? null : field(textKey),
    oldText: call.name === "edit_file" ? field("old_text") : null,
    newText: call.name === "edit_file" ? field("new_text") : null,
    replaceAll,
  };
}

/* The detail cut this call's arguments: `arguments_chars` (code points, as
 * the server counts) is longer than what came. */
export function isClipped(call: ToolCall): boolean {
  return typeof call.arguments_chars === "number" && call.arguments_chars > [...call.arguments].length;
}
