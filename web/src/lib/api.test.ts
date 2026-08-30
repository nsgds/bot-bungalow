// @vitest-environment node
/* Fetch-level contracts of the M1 API surface that ChatView's teardown relies
 * on: the abort signal must reach fetch and settle an IDLE stream promptly
 * (generator .return() alone queues behind a pending reader.read() and cannot
 * run until the next chunk — which for a non-streaming send's reattach is the
 * end of the generation), and saveDraft's keepalive flag must reach fetch so
 * an unload-time flush can outlive its page. */

import { afterEach, describe, expect, it, vi } from "vitest";
import { api, reattachStream, saveDraft, sendMessage } from "./api";

interface RecordedCall {
  path: string;
  init: RequestInit;
}

function stubFetch(response: (init: RequestInit) => Partial<Response>): RecordedCall[] {
  const calls: RecordedCall[] = [];
  vi.stubGlobal("fetch", (path: string, init: RequestInit = {}) => {
    calls.push({ path, init });
    return Promise.resolve(response(init) as Response);
  });
  return calls;
}

/* Mimics a real fetch body on an idle connection: delivers nothing, and
 * errors with AbortError when the request's signal aborts. */
function idleBody(signal: AbortSignal | null | undefined): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      signal?.addEventListener("abort", () => {
        controller.error(new DOMException("The operation was aborted.", "AbortError"));
      });
    },
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("stream abort", () => {
  it("threads the signal into fetch and settles idle streams on abort", async () => {
    const calls = stubFetch((init) => ({ ok: true, body: idleBody(init.signal) }));
    const controller = new AbortController();
    const pending = [
      reattachStream("c1", controller.signal).next(),
      sendMessage(
        "c1",
        "hi",
        { reasoning: false, stream: true, long_response: false },
        controller.signal,
      ).next(),
    ];
    // Generator bodies run lazily; let both reach their pending read.
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(calls).toHaveLength(2);
    for (const call of calls) expect(call.init.signal).toBe(controller.signal);

    controller.abort();
    // Both iterations must reject with the AbortError, promptly — no chunk
    // ever arrives to let a queued .return() run instead.
    const results = await Promise.all(
      pending.map((p) => p.then(() => "resolved", (cause: unknown) => cause)),
    );
    for (const result of results) {
      expect((result as DOMException).name).toBe("AbortError");
    }
  });

  it("streams without a signal still work (signal is optional)", async () => {
    const encoder = new TextEncoder();
    stubFetch(() => ({
      ok: true,
      body: new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(
            encoder.encode('data: {"type":"content","text":"x"}\n\n'),
          );
          controller.close();
        },
      }),
    }));
    const events = [];
    for await (const event of reattachStream("c1")) events.push(event);
    expect(events).toEqual([{ type: "content", text: "x" }]);
  });
});

describe("saveDraft", () => {
  it("passes keepalive for unload-time flushes and defaults it off", async () => {
    const calls = stubFetch(() => ({ ok: true }));
    await saveDraft("c1", "typed", { keepalive: true });
    await saveDraft("c1", "typed");
    expect(calls[0].path).toBe("/api/conversations/c1/draft");
    expect(JSON.parse(String(calls[0].init.body))).toEqual({ draft: "typed" });
    expect(calls[0].init.keepalive).toBe(true);
    expect(calls[1].init.keepalive).toBe(false);
  });

  it("rides composer prefs on the same PUT when provided, omits them otherwise", async () => {
    // Omission matters: the server keeps stored prefs when the key is absent,
    // and rejects unknown keys — the body must be exactly this shape.
    const calls = stubFetch(() => ({ ok: true }));
    const prefs = { reasoning: true, streaming: false, long_response: true };
    await saveDraft("c1", "typed", { prefs });
    await saveDraft("c1", "typed");
    expect(JSON.parse(String(calls[0].init.body))).toEqual({
      draft: "typed",
      composer_prefs: prefs,
    });
    expect(JSON.parse(String(calls[1].init.body))).toEqual({ draft: "typed" });
  });
});

describe("cancel", () => {
  it("POSTs the cancel route with the JSON content type the CSRF rules demand", async () => {
    const calls = stubFetch(() => ({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ cancelled: true }),
    }));
    const result = await api.conversations.cancel("c1");
    expect(result).toEqual({ cancelled: true });
    expect(calls[0].path).toBe("/api/conversations/c1/cancel");
    expect(calls[0].init.method).toBe("POST");
    expect(
      new Headers(calls[0].init.headers as HeadersInit).get("Content-Type"),
    ).toBe("application/json");
  });
});
