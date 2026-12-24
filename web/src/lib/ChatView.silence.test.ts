/* A reply's connection that dies without a word, on the real ./api and SSE
 * reader over scripted responses: silent for longer than the server's pings
 * allow, it is closed and followed again from the last frame, with nothing
 * lost or doubled; pings keep a quiet one; a healthy one cut by mistake ends
 * with the same text; a server that never pings is left alone; and while the
 * connection can't be made the page says so. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import ChatView from "./ChatView.svelte";

const WORDS = ["The", " plumber", " comes", " on", " Tuesday."];
const DONE = {
  type: "done", content: WORDS.join(""), reasoning: null, finish_reason: "stop", prompt_tokens: null, turn_id: "u1", steps: 0,
};

interface Line {
  url: string;
  aborted: boolean;
  send: (text: string) => void;
  close: () => void;
}

let lines: Line[] = [];
let offline = false;
/* Requests that go out on a dead connection: no answer, ever. */
let dead = 0;
let finished = false;
let component: Record<string, unknown> | null = null;
let visibility: DocumentVisibilityState = "visible";

const row = (id: string, role: string, content: string) => ({
  id, role, content, reasoning: null, reasoning_enabled: false, reasoning_level: null, streamed: true,
  long_response: false, attachments: [], prompt_tokens: null, created_at: "2026-09-30T00:00:00Z", turn_id: "u1",
});

const detail = () => ({
  id: "c1", endpoint_id: "e1", model: "m", title: "Chat", system_prompt_name: null, project_id: null, project_number: null,
  created_at: "2026-09-30T00:00:00Z", updated_at: "2026-09-30T00:00:00Z",
  messages: [row("u1", "user", "When?"), ...(finished ? [row("a1", "assistant", DONE.content)] : [])],
  draft: null, composer_prefs: { streaming: true }, generating: !finished, vision: false, system_prompt: null, reasoning: null,
  reasoning_level: null, reasoning_level_stale: false, context: null, summary: null,
  compact: { kept_exchanges: null, cutoff_id: null, blocked: "too_short" }, tools: null, tools_changed: null,
  ...(finished ? {} : { generating_kind: "send", generating_since: "2026-09-30T00:00:00Z", generation_id: "g1" }),
});

function json(body: unknown): Response {
  return { ok: true, status: 200, headers: new Headers(), json: async () => body } as unknown as Response;
}

function stream(url: string, signal?: AbortSignal | null): Response {
  const encoder = new TextEncoder();
  let control: ReadableStreamDefaultController<Uint8Array>;
  const body = new ReadableStream<Uint8Array>({ start: (c) => void (control = c) });
  const line: Line = {
    url,
    aborted: false,
    send: (text) => control.enqueue(encoder.encode(text)),
    close: () => control.close(),
  };
  signal?.addEventListener("abort", () => {
    if (line.aborted) return;
    line.aborted = true;
    try {
      control.error(new DOMException("aborted", "AbortError"));
    } catch {
      /* closed already */
    }
  });
  if (lines.length > 0) line.send(": ping\n\n"); // as the server answers; the first is each test's
  lines.push(line);
  return { ok: true, status: 200, headers: new Headers(), body } as unknown as Response;
}

const frame = (index: number, event: unknown) => `id: g1:${index}\ndata: ${JSON.stringify(event)}\n\n`;
const word = (index: number) => frame(index, { type: "content", text: WORDS[index] });
/* What the server sends a reattach: everything after the frame it names. */
function resumeFrom(line: Line): number {
  const after = new URL(line.url, "http://x").searchParams.get("after");
  return after === null ? 0 : Number(after.split(":")[1]) + 1;
}

async function pass(ms: number): Promise<void> {
  await vi.advanceTimersByTimeAsync(ms);
  flushSync();
}

const shown = () => document.body.textContent?.replace(/\s+/g, " ") ?? "";

async function open(): Promise<void> {
  component = mount(ChatView, { target: document.body, props: { id: "c1", onupdated: () => {} } });
  await pass(50);
  expect(lines).toHaveLength(1);
}

async function finish(line: Line): Promise<void> {
  for (let index = resumeFrom(line); index < WORDS.length; index++) line.send(word(index));
  finished = true;
  line.send(frame(WORDS.length, DONE));
  line.close();
  await pass(100);
}

beforeEach(() => {
  vi.useFakeTimers();
  lines = [];
  offline = finished = false;
  dead = 0;
  visibility = "visible";
  vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visibility);
  vi.stubGlobal("fetch", async (url: string, init: RequestInit = {}) => {
    if (offline) throw new TypeError("network error");
    if (url.includes("/stream") && lines.length > 0 && dead > 0) {
      dead -= 1;
      return new Promise<Response>((_resolve, reject) =>
        init.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError"))),
      );
    }
    if (url.includes("/stream")) return stream(url, init.signal);
    if (url.endsWith("/availability")) return json({ available: true, reason: null });
    if (url.endsWith("/draft")) return json({ draft: null, latest: detail().messages.at(-1)!.id });
    if (url.endsWith("/api/me")) return json({ uid: "me" });
    if (url.endsWith("/conversations/c1")) return json(detail());
    return json({});
  });
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("a stream that has gone silent", () => {
  it("is followed again from its last frame, and the reply ends whole", async () => {
    await open();
    lines[0].send(word(0) + word(1) + ": ping\n\n");
    await pass(60_000);
    expect(lines[0].aborted).toBe(true);
    expect(lines).toHaveLength(2);
    expect(resumeFrom(lines[1])).toBe(2);
    expect(shown()).toContain("The plumber");
    await finish(lines[1]);
    expect(shown().split(DONE.content)).toHaveLength(2);
    expect(document.querySelector("button.stop, .stop")).toBeNull();
  });

  it("is found just the same when it dies in its first seconds, text arriving", async () => {
    await open();
    lines[0].send(": ping\n\n" + word(0));
    await pass(1_000);
    lines[0].send(word(1));
    await pass(52_000);
    expect(lines[0].aborted).toBe(true);
    expect(lines).toHaveLength(2);
    await finish(lines[1]);
    expect(shown().split(DONE.content)).toHaveLength(2);
  });

  it("a reattach that goes out on a dead connection too is given up soon, and made again", async () => {
    await open();
    lines[0].send(": ping\n\n" + word(0));
    dead = 2;
    await pass(80_000);
    expect(dead).toBe(0);
    expect(lines).toHaveLength(2);
    await finish(lines[1]);
    expect(shown().split(DONE.content)).toHaveLength(2);
  });

  it("isn't one that pings, however long the model thinks", async () => {
    await open();
    lines[0].send(word(0));
    for (let n = 0; n < 30; n++) {
      lines[0].send(": ping\n\n");
      await pass(20_000);
    }
    expect(lines).toHaveLength(1);
    expect(lines[0].aborted).toBe(false);
  });

  it("isn't judged where no ping ever came, but text did", async () => {
    await open();
    lines[0].send(word(0));
    await pass(300_000);
    expect(lines).toHaveLength(1);
  });

  it("back on the tab it is found at once; one heard lately is kept", async () => {
    await open();
    lines[0].send(word(0) + ": ping\n\n");
    visibility = "hidden";
    document.dispatchEvent(new Event("visibilitychange"));
    await pass(10_000);
    visibility = "visible";
    document.dispatchEvent(new Event("visibilitychange"));
    await pass(3_000);
    expect(lines).toHaveLength(1);
    await pass(17_000);
    visibility = "hidden";
    document.dispatchEvent(new Event("visibilitychange"));
    visibility = "visible";
    document.dispatchEvent(new Event("visibilitychange"));
    await pass(3_000);
    expect(lines).toHaveLength(2);
    await finish(lines[1]);
    expect(shown().split(DONE.content)).toHaveLength(2);
  });

  it("the page asleep, its stream healthy: what is queued is read, nothing is cut", async () => {
    await open();
    lines[0].send(word(0) + ": ping\n\n");
    await pass(1_000);
    /* Frozen: the clock runs on, no timer does. */
    vi.setSystemTime(Date.now() + 600_000);
    lines[0].send(word(1));
    await pass(10_000);
    expect(lines).toHaveLength(1);
    await finish(lines[0]);
    expect(shown().split(DONE.content)).toHaveLength(2);
  });

  it("while it can't be reached the page says so, and goes on trying", async () => {
    await open();
    lines[0].send(word(0) + ": ping\n\n");
    await pass(10);
    offline = true;
    await pass(65_000);
    expect(shown()).toContain("Connection lost — trying again…");
    expect(shown()).toContain("The");
    offline = false;
    await pass(5_000);
    expect(lines).toHaveLength(2);
    lines[1].send(word(1));
    await pass(10);
    expect(shown()).not.toContain("Connection lost");
    await finish(lines[1]);
    expect(shown().split(DONE.content)).toHaveLength(2);
  });
});
