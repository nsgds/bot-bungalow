// @vitest-environment node
/* parseSSE is pure transport logic — no DOM. Node 18 provides ReadableStream
 * and TextEncoder as globals. */

import { describe, expect, it } from "vitest";
import type { StreamEvent } from "./api";
import { parseSSE } from "./sse";

const encoder = new TextEncoder();

function streamOf(chunks: (string | Uint8Array)[]): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(typeof chunk === "string" ? encoder.encode(chunk) : chunk);
      }
      controller.close();
    },
  });
}

async function collect(chunks: (string | Uint8Array)[]): Promise<StreamEvent[]> {
  const events: StreamEvent[] = [];
  for await (const event of parseSSE(streamOf(chunks))) {
    events.push(event);
  }
  return events;
}

function frame(event: object): string {
  return `data: ${JSON.stringify(event)}\n\n`;
}

describe("parseSSE framing", () => {
  it("parses a single event", async () => {
    const events = await collect([frame({ type: "content", text: "hi" })]);
    expect(events).toEqual([{ type: "content", text: "hi" }]);
  });

  it("parses multiple events in one chunk", async () => {
    const events = await collect([
      frame({ type: "reasoning", text: "hm" }) +
        frame({ type: "content", text: "a" }) +
        frame({ type: "done", content: "a", reasoning: "hm", finish_reason: "stop" }),
    ]);
    expect(events.map((event) => event.type)).toEqual(["reasoning", "content", "done"]);
  });

  it("handles an event split across chunks mid-line", async () => {
    const whole = frame({ type: "content", text: "split right here" });
    const events = await collect([whole.slice(0, 18), whole.slice(18, 25), whole.slice(25)]);
    expect(events).toEqual([{ type: "content", text: "split right here" }]);
  });

  it("handles a chunk boundary splitting a UTF-8 sequence", async () => {
    const bytes = encoder.encode(frame({ type: "content", text: "héllo — ✓" }));
    // Find a multi-byte char and cut inside it.
    const cut = bytes.findIndex((byte) => byte > 0x7f) + 1;
    const events = await collect([bytes.slice(0, cut), bytes.slice(cut)]);
    expect(events).toEqual([{ type: "content", text: "héllo — ✓" }]);
  });

  it("accepts CRLF line endings", async () => {
    const events = await collect(['data: {"type":"content","text":"x"}\r\n\r\n']);
    expect(events).toEqual([{ type: "content", text: "x" }]);
  });

  it("ignores event:/id:/retry: fields and comments", async () => {
    const events = await collect([
      ': heartbeat\nevent: message\nid: 7\nretry: 100\ndata: {"type":"content","text":"x"}\n\n',
    ]);
    expect(events).toEqual([{ type: "content", text: "x" }]);
  });

  it("joins multiple data: lines with a newline", async () => {
    // JSON tolerates the interior newline the join reintroduces.
    const events = await collect(['data: {"type":"content",\ndata: "text":"x"}\n\n']);
    expect(events).toEqual([{ type: "content", text: "x" }]);
  });

  it("strips only the single space after the colon", async () => {
    const events = await collect(['data:{"type":"content","text":" padded"}\n\n']);
    expect(events).toEqual([{ type: "content", text: " padded" }]);
  });
});

describe("parseSSE event vocabulary", () => {
  it("yields reasoning, content, error and done frames unchanged", async () => {
    const events = await collect([
      frame({ type: "reasoning", text: "r" }),
      frame({ type: "content", text: "c" }),
      frame({ type: "error", error: "upstream_unreachable", status: null, detail: "x" }),
      frame({ type: "done", content: "c", reasoning: null, finish_reason: "length" }),
    ]);
    expect(events).toEqual([
      { type: "reasoning", text: "r" },
      { type: "content", text: "c" },
      { type: "error", error: "upstream_unreachable", status: null, detail: "x" },
      { type: "done", content: "c", reasoning: null, finish_reason: "length" },
    ]);
  });

  it("yields the notice advisory (M3 audit fix set) — an unlisted type would be dropped", async () => {
    const events = await collect([
      frame({ type: "notice", code: "images_omitted", detail: "images not sent" }),
      frame({ type: "content", text: "c" }),
    ]);
    expect(events).toEqual([
      { type: "notice", code: "images_omitted", detail: "images not sent" },
      { type: "content", text: "c" },
    ]);
  });

  it("yields the cancelled terminal (M1.5 — user Cancel, distinct from error)", async () => {
    const events = await collect([
      frame({ type: "reasoning", text: "thinking" }),
      frame({ type: "cancelled", draft: "the rolled-back message" }),
    ]);
    expect(events).toEqual([
      { type: "reasoning", text: "thinking" },
      { type: "cancelled", draft: "the rolled-back message" },
    ]);
  });

  it("skips malformed JSON frames without killing the stream", async () => {
    const events = await collect([
      "data: {not json\n\n" + frame({ type: "content", text: "after" }),
    ]);
    expect(events).toEqual([{ type: "content", text: "after" }]);
  });

  it("skips frames with unknown or missing type", async () => {
    const events = await collect([
      frame({ type: "usage", prompt_tokens: 5 }),
      'data: "just a string"\n\n',
      "data: null\n\n",
      frame({ type: "content", text: "kept" }),
    ]);
    expect(events).toEqual([{ type: "content", text: "kept" }]);
  });

  it("yields the compacted terminal — a compaction stream ends on it, not on done", async () => {
    const events = await collect([
      frame({ type: "compacted", upto_message_id: "m4", created_at: "2026-09-05T00:00:00+00:00" }),
    ]);
    expect(events).toEqual([
      { type: "compacted", upto_message_id: "m4", created_at: "2026-09-05T00:00:00+00:00" },
    ]);
  });

  it("skips comment-only frames", async () => {
    const events = await collect([": ping\n\n" + frame({ type: "content", text: "x" })]);
    expect(events).toEqual([{ type: "content", text: "x" }]);
  });
});

describe("parseSSE stream close", () => {
  it("ends without a terminator event when the connection drops", async () => {
    const events = await collect([frame({ type: "content", text: "partial" })]);
    // No done/error — just ends; the CALLER decides to reattach.
    expect(events).toEqual([{ type: "content", text: "partial" }]);
  });

  it("delivers a final frame missing its trailing blank line", async () => {
    const events = await collect([
      frame({ type: "content", text: "a" }) +
        'data: {"type":"done","content":"a","reasoning":null,"finish_reason":"stop"}',
    ]);
    expect(events.map((event) => event.type)).toEqual(["content", "done"]);
  });

  it("discards an incomplete partial line at close", async () => {
    const events = await collect([frame({ type: "content", text: "a" }) + 'data: {"type":"conte']);
    expect(events).toEqual([{ type: "content", text: "a" }]);
  });

  it("cancels the underlying stream when the consumer breaks out", async () => {
    let cancelled = false;
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encoder.encode(frame({ type: "content", text: "1" })));
        // Stream deliberately left open.
      },
      cancel() {
        cancelled = true;
      },
    });
    for await (const event of parseSSE(stream)) {
      expect(event.type).toBe("content");
      break; // abandon the generator mid-stream
    }
    expect(cancelled).toBe(true);
  });
});
