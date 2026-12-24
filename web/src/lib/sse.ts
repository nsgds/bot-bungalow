/* SSE parsing for the streaming relay and the activity feed.
 *
 * parseSSE consumes a fetch Response.body and yields the events of one
 * vocabulary: the relay's own (StreamEvent — see api.ts) by default, or the
 * set it is handed (the activity feed's FEED_EVENT_TYPES). Contract:
 *
 * - Standard SSE framing: events separated by a blank line; each `data:` line's
 *   payload is JSON.parse'd into one StreamEvent. A frame's `id:` is kept on
 *   the event (frameId) for reattaching with `?after=`; `event:`, `retry:` and
 *   `:` comments are ignored; CRLF and LF both accepted.
 * - Decode with a streaming TextDecoder: chunk boundaries can split UTF-8
 *   sequences and SSE lines alike — buffer across reads, never assume a chunk
 *   ends on a line break.
 * - No [DONE] sentinel: the relay speaks our vocabulary, so the
 *   `done`/`compacted`/`error`/`cancelled` event is the semantic terminator. The
 *   generator simply ends when the stream closes; a close WITHOUT a prior
 *   terminal event means the connection dropped mid-generation — the caller
 *   reattaches (reattachStream) or refetches, it does NOT treat the partial
 *   as final.
 * - Cancelling the generator (breaking the for-await) releases the reader and
 *   closes the connection; the server-side generation keeps running.
 */

import type { StreamEvent } from "./api";

/* The relay's vocabulary (StreamEvent in api.ts). A type missing here is
 * dropped by parseFrame, so a new server event needs an entry: "notice"
 * (M3 audit fix set) joined for the per-turn advisories, "compacted" as
 * the compaction generation's terminal, and the tool steps' "step",
 * "tool_call" and "tool_result". Every type listed needs its own branch in
 * ChatView's consume: only the four terminals end a stream. A new field on
 * a listed type (a write's `change`, `deferred`, a terminal's `files`) needs
 * no entry here, but a branch there, and never ends a turn. */
export const TERMINAL_TYPES: ReadonlySet<string> = new Set([
  "done",
  "compacted",
  "error",
  "cancelled",
]);

export const EVENT_TYPES: ReadonlySet<string> = new Set([
  "reasoning",
  "content",
  "notice",
  "step",
  "tool_call",
  "tool_result",
  ...TERMINAL_TYPES,
]);

/* The activity feed's vocabulary (FeedEvent in api.ts): the `snapshot` its
 * stream opens with, then deltas, and `resync` when the server dropped this
 * subscriber (the client reconnects and reads a new snapshot). `chat` and
 * `project` carry a chat's marks or a project's pauses whole. Nothing ends
 * the feed; each type needs its own branch in projectFeed's applyEvent. */
export const FEED_EVENT_TYPES: ReadonlySet<string> = new Set([
  "snapshot",
  "turn_started",
  "turn_ended",
  "chat",
  "queue",
  "project",
  "files",
  "locked",
  "resync",
]);

/* Malformed JSON and unknown event types are skipped, not fatal: one bad
 * frame must not kill a live stream (and unknown types keep old clients
 * tolerant of a newer relay). */
function parseFrame<T>(dataLines: string[], types: ReadonlySet<string>): T | null {
  if (dataLines.length === 0) return null; // comment/heartbeat-only frame
  let parsed: unknown;
  try {
    parsed = JSON.parse(dataLines.join("\n"));
  } catch {
    return null;
  }
  if (
    typeof parsed !== "object" ||
    parsed === null ||
    !types.has((parsed as { type?: unknown }).type as string)
  ) {
    return null;
  }
  return parsed as T;
}

/* The SSE id of the frame an event came in (`<generation>:<index>` on a
 * conversation stream), kept off the event's own fields; null when the frame
 * had none. A reattach names the last one applied to resume after it. */
const FRAME_ID = Symbol("frameId");

export function frameId(event: object): string | null {
  return (event as { [FRAME_ID]?: string })[FRAME_ID] ?? null;
}

export function withFrameId<T>(event: T, id: string | null): T {
  if (id !== null) Object.defineProperty(event, FRAME_ID, { value: id, enumerable: false });
  return event;
}

/* Told of anything that arrives, and whether it was a ping (a `:` comment,
 * which a quiet stream sends every 20 s): how a page tells a quiet stream
 * from a dead one. */
export type Heard = (ping: boolean) => void;

export function parseSSE(stream: ReadableStream<Uint8Array>): AsyncGenerator<StreamEvent, void, void>;
export function parseSSE<T>(
  stream: ReadableStream<Uint8Array>,
  types: ReadonlySet<string>,
  onheard?: Heard,
): AsyncGenerator<T, void, void>;
export async function* parseSSE<T>(
  stream: ReadableStream<Uint8Array>,
  types: ReadonlySet<string> = EVENT_TYPES,
  onheard: Heard = () => {},
): AsyncGenerator<T, void, void> {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let dataLines: string[] = [];
  let id: string | null = null;
  try {
    let closed = false;
    while (!closed) {
      const { done, value } = await reader.read();
      closed = done;
      if (!done) onheard(false);
      buffer += decoder.decode(value ?? new Uint8Array(), { stream: !done });
      let newline: number;
      while ((newline = buffer.indexOf("\n")) !== -1) {
        let line = buffer.slice(0, newline);
        buffer = buffer.slice(newline + 1);
        if (line.endsWith("\r")) line = line.slice(0, -1);
        if (line === "") {
          const event = parseFrame<T>(dataLines, types);
          dataLines = [];
          if (event !== null) yield withFrameId(event, id);
          id = null;
        } else if (line.startsWith("data:")) {
          // Exactly one leading space after the colon is framing, not payload.
          dataLines.push(line.slice(line.startsWith("data: ") ? 6 : 5));
        } else if (line.startsWith(":")) {
          onheard(true);
        } else if (line.startsWith("id:")) {
          id = line.slice(line.startsWith("id: ") ? 4 : 3);
        }
        // event:/retry: lines carry nothing for our vocabulary.
      }
    }
    /* Lenient close: a final frame the server didn't terminate with a blank
     * line (or trailing newline) is still delivered. */
    if (buffer !== "") {
      const line = buffer.endsWith("\r") ? buffer.slice(0, -1) : buffer;
      if (line.startsWith("data:")) {
        dataLines.push(line.slice(line.startsWith("data: ") ? 6 : 5));
      }
    }
    const event = parseFrame<T>(dataLines, types);
    if (event !== null) yield withFrameId(event, id);
  } finally {
    try {
      await reader.cancel();
    } catch {
      /* already closed/errored */
    }
    reader.releaseLock();
  }
}
