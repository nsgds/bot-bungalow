import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "./api";
import { ANSWER_MS, PIECE_MS, SLOW_ANSWER_MS } from "./silence";

type Get = () => Promise<unknown>;

/* Every read, by how long the server may take to begin its answer. The slow
 * ones ask model servers (5 s each at most), draw pages, or count files. */
const SLOW: Record<string, Get> = {
  models: () => api.models(),
  endpoint: () => api.admin.endpoints.get("e"),
  disk: () => api.admin.disk.get(),
  strays: () => api.admin.disk.strays(),
  pages: () => api.files.pages("p", "f", "v"),
  projectSummary: () => api.projects.deleteSummary("p"),
};
const PLAIN: Record<string, Get> = {
  me: () => api.me(),
  chats: () => api.conversations.list(),
  chat: () => api.conversations.get("c"),
  draft: () => api.conversations.draft("c"),
  availability: () => api.conversations.availability("c"),
  projects: () => api.projects.list(),
  project: () => api.projects.get("p"),
  text: () => api.files.text("p", "f", "v"),
  seen: () => api.conversations.seen("c"),
};

let aborted = 0;

/* A server that never answers. */
function silent(_path: string, init: RequestInit = {}): Promise<Response> {
  return new Promise((_resolve, reject) =>
    init.signal?.addEventListener("abort", () => {
      aborted += 1;
      reject(new DOMException("aborted", "AbortError"));
    }),
  );
}

/* What became of a read: null while it goes on. */
function watch(read: Get): { outcome: unknown } {
  const seen: { outcome: unknown } = { outcome: null };
  read().then(
    (value) => (seen.outcome = { value }),
    (cause: unknown) => (seen.outcome = cause),
  );
  return seen;
}

beforeEach(() => {
  aborted = 0;
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("a read nobody answers", () => {
  it.each(Object.entries(PLAIN))("%s ends as a network error after 30 s", async (_name, read) => {
    vi.stubGlobal("fetch", silent);
    const seen = watch(read);
    await vi.advanceTimersByTimeAsync(ANSWER_MS - 100);
    expect(seen.outcome).toBeNull();
    await vi.advanceTimersByTimeAsync(200);
    expect(seen.outcome).toBeInstanceOf(TypeError);
    expect(aborted).toBe(1);
  });

  it.each(Object.entries(SLOW))("%s has two minutes", async (_name, read) => {
    vi.stubGlobal("fetch", silent);
    const seen = watch(read);
    await vi.advanceTimersByTimeAsync(SLOW_ANSWER_MS - 100);
    expect(seen.outcome).toBeNull();
    await vi.advanceTimersByTimeAsync(200);
    expect(seen.outcome).toBeInstanceOf(TypeError);
  });

  it("a write is never given up: it may have been done", async () => {
    vi.stubGlobal("fetch", silent);
    const seen = watch(() => api.conversations.rename("c", "New"));
    await vi.advanceTimersByTimeAsync(3_600_000);
    expect(seen.outcome).toBeNull();
    expect(aborted).toBe(0);
  });
});

describe("an answer on its way", () => {
  function answering(): { push: (text: string) => void; end: () => void } {
    let control: ReadableStreamDefaultController<Uint8Array>;
    const body = new ReadableStream<Uint8Array>({ start: (c) => void (control = c) });
    vi.stubGlobal("fetch", async (_path: string, init: RequestInit = {}) => {
      init.signal?.addEventListener("abort", () => control.error(new DOMException("aborted", "AbortError")));
      return { ok: true, status: 200, headers: new Headers(), body } as unknown as Response;
    });
    return { push: (text) => control.enqueue(new TextEncoder().encode(text)), end: () => control.close() };
  }

  it("however slow, is read to its end while it moves", async () => {
    const answer = answering();
    const seen = watch(() => api.conversations.list());
    answer.push('["é');
    for (let n = 0; n < 20; n++) {
      await vi.advanceTimersByTimeAsync(PIECE_MS - 1_000);
      answer.push("x");
    }
    answer.push('"]');
    answer.end();
    await vi.advanceTimersByTimeAsync(10);
    expect(seen.outcome).toEqual({ value: [`é${"x".repeat(20)}`] });
  });

  it("is given up when it stops halfway", async () => {
    const answer = answering();
    const seen = watch(() => api.conversations.list());
    answer.push('["half');
    await vi.advanceTimersByTimeAsync(PIECE_MS + 100);
    expect(seen.outcome).toBeInstanceOf(TypeError);
  });

  it("its caller's own abort stays an abort", async () => {
    vi.stubGlobal("fetch", silent);
    const mine = new AbortController();
    const seen = watch(() => api.projects.get("p", { signal: mine.signal }));
    await vi.advanceTimersByTimeAsync(10);
    mine.abort();
    await vi.advanceTimersByTimeAsync(10);
    expect((seen.outcome as Error).name).toBe("AbortError");
  });
});
