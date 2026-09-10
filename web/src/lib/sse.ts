/* SSE parsing for the streaming relay.
 *
 * parseSSE consumes a fetch Response.body and yields the relay's own event
 * vocabulary (StreamEvent — see api.ts). Contract:
 *
 * - Standard SSE framing: events separated by a blank line; each `data:` line's
 *   payload is JSON.parse'd into one StreamEvent. Non-`data:` fields (`event:`,
 *   `id:`, `retry:`, `:` comments) are ignored; CRLF and LF both accepted.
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
 * the compaction generation's terminal. */
const EVENT_TYPES = new Set([
  "reasoning",
  "content",
  "notice",
  "done",
  "compacted",
  "error",
  "cancelled",
]);

/* Malformed JSON and unknown event types are skipped, not fatal: one bad
 * frame must not kill a live stream (and unknown types keep old clients
 * tolerant of a newer relay). */
function parseFrame(dataLines: string[]): StreamEvent | null {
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
    !EVENT_TYPES.has((parsed as { type?: unknown }).type as string)
  ) {
    return null;
  }
  return parsed as StreamEvent;
}

export async function* parseSSE(
  stream: ReadableStream<Uint8Array>,
): AsyncGenerator<StreamEvent, void, void> {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let dataLines: string[] = [];
  try {
    let closed = false;
    while (!closed) {
      const { done, value } = await reader.read();
      closed = done;
      buffer += decoder.decode(value ?? new Uint8Array(), { stream: !done });
      let newline: number;
      while ((newline = buffer.indexOf("\n")) !== -1) {
        let line = buffer.slice(0, newline);
        buffer = buffer.slice(newline + 1);
        if (line.endsWith("\r")) line = line.slice(0, -1);
        if (line === "") {
          const event = parseFrame(dataLines);
          dataLines = [];
          if (event !== null) yield event;
        } else if (line.startsWith("data:")) {
          // Exactly one leading space after the colon is framing, not payload.
          dataLines.push(line.slice(line.startsWith("data: ") ? 6 : 5));
        }
        // event:/id:/retry:/comment lines carry nothing for our vocabulary.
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
    const event = parseFrame(dataLines);
    if (event !== null) yield event;
  } finally {
    try {
      await reader.cancel();
    } catch {
      /* already closed/errored */
    }
    reader.releaseLock();
  }
}
