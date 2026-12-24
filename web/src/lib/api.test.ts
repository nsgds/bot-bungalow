// @vitest-environment node
/* Fetch-level contracts of the M1 API surface that ChatView's teardown relies
 * on: the abort signal must reach fetch and settle an IDLE stream promptly
 * (generator .return() alone queues behind a pending reader.read() and cannot
 * run until the next chunk — which for a non-streaming send's reattach is the
 * end of the generation), and saveDraft's keepalive flag must reach fetch so
 * an unload-time flush can outlive its page. M2 adds the upload route's
 * multipart shape (no hand-set Content-Type — the boundary must come from
 * fetch) and attachment_ids riding sendMessage. M3.5: reasoning_level (a
 * level id or null) replaces the reasoning boolean on the send body and
 * rides composer_prefs; the settings PUT has no default_reasoning; the
 * preset catalogue and the wizard replace the M3 probe. M4: the compact
 * POST (a bodyless JSON mutation like cancel), the context_overflow 422
 * recogniser, and the bulk apply GONE from the surface; M4b: the viewer's
 * attachments.text GET and the admin's measure-context POST. The Project
 * Mode switch: its admin routes, and the one refusal hook every path
 * reports through. Attaching a project file: the version-keyed POST with
 * either target, and a document row's original refused as text. */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  activityStream,
  api,
  ApiError,
  automaticBusyOf,
  fileDownloadUrl,
  fileImageUrl,
  filePageUrl,
  isContextOverflow,
  isImagesOverBudget,
  isMoveConflicts,
  BACKGROUND,
  isProjectModeOff,
  lockedProjectOf,
  noteProjectModeOff,
  onProjectLocked,
  onProjectModeOff,
  proposalRefusalOf,
  reattachStream,
  saveDraft,
  sendMessage,
  UPLOAD_HEADER,
  uploadProjectFile,
} from "./api";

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
        { reasoning_level: null, stream: true },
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
    const prefs = { reasoning_level: "high", streaming: false };
    await saveDraft("c1", "typed", { prefs });
    /* Reasoning_level is optional on the wire — absent means "the
     * row's default"; nothing here reintroduces a `reasoning` boolean. */
    await saveDraft("c1", "typed", { prefs: { streaming: true } });
    await saveDraft("c1", "typed");
    expect(JSON.parse(String(calls[0].init.body))).toEqual({
      draft: "typed",
      composer_prefs: prefs,
    });
    expect(JSON.parse(String(calls[1].init.body))).toEqual({
      draft: "typed",
      composer_prefs: { streaming: true },
    });
    expect(JSON.parse(String(calls[2].init.body))).toEqual({ draft: "typed" });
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
    /* Bodyless unless it names a generation. */
    expect(calls[0].init.body).toBeUndefined();
  });

  it("names the generation it stops when given one; a 409 stale is an ApiError with its code", async () => {
    const calls = stubFetch(() => ({ ok: true, status: 200, json: () => Promise.resolve({ cancelled: true }) }));
    await api.conversations.cancel("c 1", "g1");
    expect(calls[0].path).toBe("/api/conversations/c%201/cancel");
    expect(JSON.parse(String(calls[0].init.body))).toEqual({ generation_id: "g1" });
    stubFetch(() => ({ ok: false, status: 409, json: () => Promise.resolve({ detail: { error: "stale" } }) }));
    await expect(api.conversations.cancel("c1", "g0")).rejects.toMatchObject({ status: 409, detail: { error: "stale" } });
  });
});

describe("a send's own id", () => {
  it("rides a send on both shapes, a Compact, and a Stop that names no generation; a named generation wins", async () => {
    const sends = sendStub();
    await sendMessage("c1", "hi", { reasoning_level: null, stream: false, send_id: "s1" });
    for await (const _ of sendMessage("c1", "hi", { reasoning_level: null, stream: true, send_id: "s2" })) {
      /* drain */
    }
    await sendMessage("c1", "hi", { reasoning_level: null, stream: false });
    const bodies = sends.map((call) => JSON.parse(String(call.init.body)));
    expect([bodies[0].send_id, bodies[1].send_id, "send_id" in bodies[2]]).toEqual(["s1", "s2", false]);
    const calls = stubFetch(() => ({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, cancelled: true }) }));
    await api.conversations.compact("c1", "s3");
    await api.conversations.cancel("c1", null, "s3");
    await api.conversations.cancel("c1", "g1", "s3");
    expect(calls.map((call) => JSON.parse(String(call.init.body)))).toEqual([
      { send_id: "s3" },
      { send_id: "s3" },
      { generation_id: "g1" },
    ]);
  });
});

describe("the draft a send saw", () => {
  it("rides a send on both shapes, null included; omitted, the key is left out", async () => {
    const sends = sendStub();
    await sendMessage("c1", "hello world", { reasoning_level: null, stream: false, draft_seen: "hello wrld" });
    for await (const _ of sendMessage("c1", "hi", { reasoning_level: null, stream: true, draft_seen: null })) {
      /* drain */
    }
    await sendMessage("c1", "hi", { reasoning_level: null, stream: false });
    const bodies = sends.map((call) => JSON.parse(String(call.init.body)));
    expect([bodies[0].draft_seen, bodies[1].draft_seen, "draft_seen" in bodies[1], "draft_seen" in bodies[2]]).toEqual([
      "hello wrld",
      null,
      true,
      false,
    ]);
  });
});

describe("automatic replies' routes", () => {
  it("the project-wide Stop and Resume, and a paused run's Allow, Resume and Leave paused: bodyless JSON POSTs", async () => {
    const calls = stubFetch(() => ({ ok: true, status: 200, json: () => Promise.resolve({}) }));
    await api.projects.automatic.stop("p 1");
    await api.projects.automatic.resume("p 1");
    await api.projects.chains.allow("p 1", "k/1");
    await api.projects.chains.resume("p 1", "k/1");
    await api.projects.chains.hide("p 1", "k/1");
    expect(calls.map((call) => [call.path, call.init.method])).toEqual([
      ["/api/projects/p%201/automatic/stop", "POST"],
      ["/api/projects/p%201/automatic/resume", "POST"],
      ["/api/projects/p%201/chains/k%2F1/allow", "POST"],
      ["/api/projects/p%201/chains/k%2F1/resume", "POST"],
      ["/api/projects/p%201/chains/k%2F1/hide", "POST"],
    ]);
    for (const call of calls) {
      expect(new Headers(call.init.headers as HeadersInit).get("Content-Type")).toBe("application/json");
      expect(call.init.body).toBeUndefined();
    }
  });

  it("automatic_busy: the running reply's id and whom it answers; anything else is not one", () => {
    expect(
      automaticBusyOf(
        new ApiError(409, { error: "automatic_busy", generation_id: "g1", for: { id: "c2", number: 2, title: "Planner", kind: "answering" } }),
      ),
    ).toEqual({ error: "automatic_busy", generation_id: "g1", for: { id: "c2", number: 2, title: "Planner", kind: "answering" } });
    expect(automaticBusyOf(new ApiError(409, { error: "automatic_busy" }))).toEqual({
      error: "automatic_busy",
      generation_id: null,
      for: null,
    });
    expect(automaticBusyOf(new ApiError(409, { error: "automatic_busy", for: { id: 3, kind: "other" } }))).toEqual({
      error: "automatic_busy",
      generation_id: null,
      for: { id: null, number: null, title: null },
    });
    /* Its kind as `work` beside `for`. */
    expect(
      automaticBusyOf(
        new ApiError(409, { error: "automatic_busy", generation_id: "g2", for: { id: "c4", number: 4, title: "Critic" }, work: "continuing" }),
      ),
    ).toEqual({ error: "automatic_busy", generation_id: "g2", for: { id: "c4", number: 4, title: "Critic", kind: "continuing" } });
    expect(automaticBusyOf(new ApiError(409, { error: "already_generating" }))).toBeNull();
    expect(automaticBusyOf(new ApiError(422, { error: "automatic_busy" }))).toBeNull();
    expect(automaticBusyOf(new Error("x"))).toBeNull();
  });
});

describe("the live view's routes", () => {
  it("seen is a PUT with a JSON body; the activity snapshot a GET", async () => {
    const calls = stubFetch((init) =>
      init.method === "PUT"
        ? { ok: true, status: 204 }
        : { ok: true, status: 200, json: () => Promise.resolve({ projects: {}, chats: {} }) },
    );
    await api.conversations.seen("c/1");
    expect(await api.projects.activity()).toEqual({ projects: {}, chats: {} });
    expect(calls.map((call) => [call.path, call.init.method ?? "GET"])).toEqual([
      ["/api/conversations/c%2F1/seen", "PUT"],
      ["/api/projects/activity", "GET"],
    ]);
    expect(new Headers(calls[0].init.headers as HeadersInit).get("Content-Type")).toBe("application/json");
    expect(calls[0].init.body).toBe("{}");
  });

  it("the feed stream: SSE on its route, the feed's vocabulary only, torn down by its signal", async () => {
    const encoder = new TextEncoder();
    const calls = stubFetch(() => ({
      ok: true,
      body: new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(
            encoder.encode(
              'data: {"type":"snapshot","projects":{},"chats":{}}\n\n' +
                ": ping\n\n" +
                'data: {"type":"content","text":"not the feed\'s"}\n\n' +
                'data: {"type":"queue","project":"p1","queued":1,"cause":"server"}\n\n',
            ),
          );
          controller.close();
        },
      }) as unknown as ReadableStream<Uint8Array<ArrayBuffer>>,
    }));
    const types: string[] = [];
    for await (const event of activityStream()) types.push(event.type);
    expect(types).toEqual(["snapshot", "queue"]);
    expect(calls[0].path).toBe("/api/projects/activity/stream");
    expect(new Headers(calls[0].init.headers as HeadersInit).get("Accept")).toBe("text/event-stream");
    const controller = new AbortController();
    stubFetch((init) => ({ ok: true, body: idleBody(init.signal) as unknown as ReadableStream<Uint8Array<ArrayBuffer>> }));
    const pending = activityStream(controller.signal).next();
    controller.abort();
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
  });

  it("Project Mode off refuses the stream at its first read, told to the shell", async () => {
    const told = vi.fn();
    const stop = onProjectModeOff(told);
    stubFetch(() => ({
      ok: false,
      status: 403,
      json: () => Promise.resolve({ detail: { error: "project_mode_off", message: "off" } }),
    }));
    await expect(activityStream().next()).rejects.toSatisfy((cause) => isProjectModeOff(cause));
    expect(told).toHaveBeenCalledTimes(1);
    stop();
  });
});

describe("undoLast", () => {
  it("POSTs the undo route bodyless with the JSON content type and returns the draft and ids", async () => {
    const calls = stubFetch(() => ({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ draft: "again", attachment_ids: ["a1"] }),
    }));
    expect(await api.conversations.undoLast("c 1", { user_id: "u1", reply_id: "r1" })).toEqual({
      draft: "again",
      attachment_ids: ["a1"],
    });
    expect(calls[0].path).toBe("/api/conversations/c%201/undo");
    expect(calls[0].init.method).toBe("POST");
    /* The body names the exchange the reader confirmed. */
    expect(JSON.parse(calls[0].init.body as string)).toEqual({ user_id: "u1", reply_id: "r1" });
    expect(new Headers(calls[0].init.headers as HeadersInit).get("Content-Type")).toBe(
      "application/json",
    );
    for (const [status, detail] of [
      [409, { error: "already_generating" }],
      [422, { error: "behind_summary" }],
    ] as const) {
      stubFetch(() => ({
        ok: false,
        status,
        statusText: "nope",
        json: () => Promise.resolve({ detail }),
      }));
      await expect(
        api.conversations.undoLast("c1", { user_id: "u", reply_id: null }),
      ).rejects.toMatchObject({ status, detail });
    }
  });
});

describe("undoLast with the reply's file changes", () => {
  it("sends back the digest the question was worded from; without one the body is as before", async () => {
    const calls = stubFetch(() => ({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ draft: "again", attachment_ids: [], attachments: [], files: { undone: [] } }),
    }));
    await api.conversations.undoLast("c1", { user_id: "u1", reply_id: "r1", files: "0123456789abcdef" });
    expect(JSON.parse(calls[0].init.body as string)).toEqual({ user_id: "u1", reply_id: "r1", files: "0123456789abcdef" });
    stubFetch(() => ({ ok: false, status: 409, statusText: "Conflict", json: () => Promise.resolve({ detail: { error: "files_changed" } }) }));
    await expect(
      api.conversations.undoLast("c1", { user_id: "u1", reply_id: "r1", files: "x" }),
    ).rejects.toMatchObject({ status: 409, detail: { error: "files_changed" } });
  });
});

describe("fileChanges and getStepCalls", () => {
  it("GET the conversation's file-changes route, id encoded; a step row's calls come from the message route", async () => {
    const answer = { turn_id: "u1", running: false, files: [], digest: "d" };
    const calls = stubFetch(() => ({ ok: true, status: 200, json: () => Promise.resolve(answer) }));
    expect(await api.conversations.fileChanges("c 1")).toEqual(answer);
    expect(calls[0].path).toBe("/api/conversations/c%201/file-changes");
    expect(calls[0].init.method ?? "GET").toBe("GET");
    const step = { id: "s 1", tool_calls: [{ id: "c1", name: "write_file", arguments: "{}" }] };
    const more = stubFetch(() => ({ ok: true, status: 200, json: () => Promise.resolve(step) }));
    expect(await api.conversations.getStepCalls("c 1", "s 1")).toEqual(step);
    expect(more[0].path).toBe("/api/conversations/c%201/messages/s%201");
  });
});

describe("getToolResult", () => {
  it("GETs one tool row of the conversation, both ids encoded, and returns its full text", async () => {
    const calls = stubFetch(() => ({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ id: "t 1", content: "the whole result" }),
    }));
    expect(await api.conversations.getToolResult("c 1", "t 1")).toEqual({ id: "t 1", content: "the whole result" });
    expect(calls[0].path).toBe("/api/conversations/c%201/messages/t%201");
    expect(calls[0].init.method ?? "GET").toBe("GET");
    stubFetch(() => ({
      ok: false,
      status: 404,
      statusText: "Not Found",
      json: () => Promise.resolve({ detail: "message not found" }),
    }));
    await expect(api.conversations.getToolResult("c1", "m1")).rejects.toMatchObject({ status: 404 });
  });
});

/* ---- M4: compaction, overflow ------------------------------------------- */

describe("compact", () => {
  it("POSTs the compact route bodyless, JSON-typed, id encoded, and returns the ack", async () => {
    const calls = stubFetch(() => ({
      ok: true,
      status: 202,
      json: () => Promise.resolve({ ok: true }),
    }));
    const result = await api.conversations.compact("c/1");
    expect(result).toEqual({ ok: true });
    expect(calls).toHaveLength(1);
    expect(calls[0].path).toBe("/api/conversations/c%2F1/compact");
    expect(calls[0].init.method).toBe("POST");
    /* No body: the server computes the cutoff; the ack only says the
     * generation is registered — the client watches generating/stream. */
    expect(calls[0].init.body).toBeUndefined();
    expect(new Headers(calls[0].init.headers as HeadersInit).get("Content-Type")).toBe(
      "application/json",
    );
  });

  it("surfaces the 409 / 422 refusals as ApiError with the object detail", async () => {
    for (const [status, detail] of [
      [409, { error: "already_generating" }],
      [409, { error: "model_unavailable", reason: "model_not_listed" }],
      [422, { error: "nothing_to_compact" }],
    ] as const) {
      stubFetch(() => ({
        ok: false,
        status,
        statusText: "nope",
        json: () => Promise.resolve({ detail }),
      }));
      await expect(api.conversations.compact("c1")).rejects.toMatchObject({ status, detail });
    }
  });
});

describe("isImagesOverBudget", () => {
  const over = { error: "images_over_budget", image_bytes: 500 * 1024 ** 2, max_image_bytes: 452 * 1024 ** 2 };

  it("recognises the send route's over-budget 422 and narrows the detail (M8.10)", () => {
    const cause: unknown = new ApiError(422, over, { detail: over });
    expect(isImagesOverBudget(cause)).toBe(true);
    if (isImagesOverBudget(cause)) expect(cause.detail.max_image_bytes).toBe(452 * 1024 ** 2);
  });

  it("controls: another status, a string 422, a validation array, missing or non-finite numbers, another error, a non-ApiError", () => {
    expect(isImagesOverBudget(new ApiError(409, over, { detail: over }))).toBe(false);
    expect(isImagesOverBudget(new ApiError(422, "This model can't see images", { detail: "x" }))).toBe(false);
    const validation = [{ loc: ["body", "content"], msg: "field required" }];
    expect(isImagesOverBudget(new ApiError(422, validation, { detail: validation }))).toBe(false);
    const partial = { error: "images_over_budget", image_bytes: 1 };
    expect(isImagesOverBudget(new ApiError(422, partial, { detail: partial }))).toBe(false);
    const stringy = { ...over, max_image_bytes: "452" };
    expect(isImagesOverBudget(new ApiError(422, stringy, { detail: stringy }))).toBe(false);
    const infinite = { ...over, image_bytes: Number.POSITIVE_INFINITY };
    expect(isImagesOverBudget(new ApiError(422, infinite, { detail: infinite }))).toBe(false);
    const other = { ...over, error: "context_overflow" };
    expect(isImagesOverBudget(new ApiError(422, other, { detail: other }))).toBe(false);
    expect(isImagesOverBudget(new Error("network"))).toBe(false);
    expect(isImagesOverBudget(null)).toBe(false);
  });
});

describe("isContextOverflow", () => {
  const overflow = {
    error: "context_overflow",
    estimate: 12400,
    room: 8192,
    context_length: 12288,
    reserved: 4096,
  };

  it("recognises the send route's fit-check 422 and narrows the detail", () => {
    const cause: unknown = new ApiError(422, overflow, { detail: overflow });
    expect(isContextOverflow(cause)).toBe(true);
    if (isContextOverflow(cause)) expect(cause.detail.room).toBe(8192);
  });

  it("controls: another status, a string 422, a validation array, missing or non-finite numbers, a non-ApiError", () => {
    expect(isContextOverflow(new ApiError(409, overflow, { detail: overflow }))).toBe(false);
    expect(
      isContextOverflow(new ApiError(422, "This model can't see images", { detail: "x" })),
    ).toBe(false);
    const validation = [{ loc: ["body", "content"], msg: "field required" }];
    expect(isContextOverflow(new ApiError(422, validation, { detail: validation }))).toBe(false);
    const partial = { error: "context_overflow", estimate: 12400, room: 8192 };
    expect(isContextOverflow(new ApiError(422, partial, { detail: partial }))).toBe(false);
    const stringy = { ...overflow, room: "8192" };
    expect(isContextOverflow(new ApiError(422, stringy, { detail: stringy }))).toBe(false);
    const infinite = { ...overflow, estimate: Number.POSITIVE_INFINITY };
    expect(isContextOverflow(new ApiError(422, infinite, { detail: infinite }))).toBe(false);
    const other = { ...overflow, error: "nothing_to_compact" };
    expect(isContextOverflow(new ApiError(422, other, { detail: other }))).toBe(false);
    expect(isContextOverflow(new Error("network"))).toBe(false);
    expect(isContextOverflow(null)).toBe(false);
  });
});

/* ---- M2: attachments ---------------------------------------------------- */

/* Node 18 has FormData/Blob but no global File; a named Blob stands in for
 * what a browser's picker hands over. */
function fakeFile(name: string, content: string, type: string): File {
  return Object.assign(new Blob([content], { type }), { name }) as unknown as File;
}

const UPLOADED = {
  id: "a1",
  kind: "text",
  filename: "notes.txt",
  mime: "text/plain",
  size: 5,
  source_id: null,
  page: null,
  token_estimate: 2,
  context_length: 8192,
};

describe("attachments.upload", () => {
  it("POSTs multipart form data, leaving Content-Type to fetch, and threads the signal", async () => {
    const calls = stubFetch(() => ({
      ok: true,
      status: 201,
      json: () => Promise.resolve(UPLOADED),
    }));
    const controller = new AbortController();
    const result = await api.attachments.upload(
      fakeFile("notes.txt", "hello", "text/plain"),
      "e1",
      "m1",
      controller.signal,
    );
    expect(result).toEqual(UPLOADED);
    expect(calls).toHaveLength(1);
    expect(calls[0].path).toBe("/api/attachments");
    expect(calls[0].init.method).toBe("POST");
    expect(calls[0].init.signal).toBe(controller.signal);
    /* The body is the FormData itself — never a string, never JSON. */
    const body = calls[0].init.body;
    expect(body).toBeInstanceOf(FormData);
    const form = body as FormData;
    expect(form.get("endpoint_id")).toBe("e1");
    expect(form.get("model")).toBe("m1");
    const sent = form.get("file");
    expect(sent).toBeInstanceOf(Blob);
    expect((sent as File).name).toBe("notes.txt");
    expect(await (sent as Blob).text()).toBe("hello");
    /* No Content-Type set by hand: fetch derives multipart/form-data with
     * the boundary from the FormData body. A manual header would drop it. */
    const headers = new Headers((calls[0].init.headers ?? {}) as HeadersInit);
    expect(headers.has("content-type")).toBe(false);
  });

  it("sends the X-Bungalow-Upload header — the multipart route's second CSRF gate", async () => {
    /* HTML forms cannot set custom headers, so a same-site form post fails
     * closed server-side (403) without this; the wire name is pinned here. */
    const calls = stubFetch(() => ({
      ok: true,
      status: 201,
      json: () => Promise.resolve(UPLOADED),
    }));
    await api.attachments.upload(fakeFile("notes.txt", "hello", "text/plain"), "e1", "m1");
    expect(UPLOAD_HEADER).toBe("X-Bungalow-Upload");
    const headers = new Headers((calls[0].init.headers ?? {}) as HeadersInit);
    expect(headers.get("x-bungalow-upload")).toBe("1");
    /* Still no hand-set Content-Type next to it. */
    expect(headers.has("content-type")).toBe(false);
  });

  it("surfaces the server's 413/415/422 detail verbatim in ApiError", async () => {
    for (const [status, detail] of [
      [413, "File is larger than the 20 MB limit."],
      [415, "PDF files aren't supported — paste the text, or export it as .txt or .md"],
      [422, "This model can't see images"],
    ] as const) {
      stubFetch(() => ({
        ok: false,
        status,
        statusText: "nope",
        json: () => Promise.resolve({ detail }),
      }));
      await expect(
        api.attachments.upload(fakeFile("x.bin", "x", "application/octet-stream"), "e1", "m1"),
      ).rejects.toMatchObject({ status, detail, body: { detail } });
    }
  });

  it("falls back to statusText with a null body when the error is not JSON (proxy 413)", async () => {
    stubFetch(() => ({
      ok: false,
      status: 413,
      statusText: "Request Entity Too Large",
      json: () => Promise.reject(new SyntaxError("not json")),
    }));
    await expect(
      api.attachments.upload(fakeFile("big.bin", "x", "application/octet-stream"), "e1", "m1"),
    ).rejects.toMatchObject({ status: 413, detail: "Request Entity Too Large", body: null });
  });
});

/* A fetch stub answering both send shapes: one `done` frame on the SSE
 * path, an empty JSON object on the buffered one. */
function sendStub(): RecordedCall[] {
  const encoder = new TextEncoder();
  return stubFetch((init) =>
    String(init.headers && (init.headers as Record<string, string>).Accept) === "text/event-stream"
      ? {
          ok: true,
          body: new ReadableStream<Uint8Array>({
            start(controller) {
              controller.enqueue(
                encoder.encode('data: {"type":"done","content":"","reasoning":null,"finish_reason":"stop"}\n\n'),
              );
              controller.close();
            },
          }),
        }
      : { ok: true, status: 200, json: () => Promise.resolve({}) },
  );
}

describe("sendMessage attachment_ids", () => {
  it("carries attachment_ids on the wire for both response shapes, [] when omitted", async () => {
    const calls = sendStub();
    await sendMessage("c1", "", {
      reasoning_level: null,
      stream: false,
      attachment_ids: ["a1", "a2"],
    });
    await sendMessage("c1", "hi", { reasoning_level: null, stream: false });
    for await (const _ of sendMessage("c1", "look", {
      reasoning_level: "on",
      stream: true,
      attachment_ids: ["img1"],
    })) {
      /* drain */
    }
    expect(calls).toHaveLength(3);
    expect(JSON.parse(String(calls[0].init.body))).toEqual({
      content: "",
      attachment_ids: ["a1", "a2"],
      reasoning_level: null,
      stream: false,
    });
    expect(JSON.parse(String(calls[1].init.body)).attachment_ids).toEqual([]);
    expect(JSON.parse(String(calls[2].init.body)).attachment_ids).toEqual(["img1"]);
  });
});

describe("sendMessage carry", () => {
  it("carries the questions a send answers on both shapes; no `carry` key when there are none", async () => {
    const calls = sendStub();
    await sendMessage("c1", "", { reasoning_level: null, stream: false, carry: ["q1"] });
    for await (const _ of sendMessage("c1", "see below", { reasoning_level: null, stream: true, carry: ["q2"] })) {
      /* drain */
    }
    await sendMessage("c1", "hi", { reasoning_level: null, stream: false, carry: [] });
    await sendMessage("c1", "hi", { reasoning_level: null, stream: false });
    const bodies = calls.map((call) => JSON.parse(String(call.init.body)));
    expect(bodies[0]).toEqual({ content: "", attachment_ids: [], reasoning_level: null, stream: false, carry: ["q1"] });
    expect(bodies[1].carry).toEqual(["q2"]);
    expect("carry" in bodies[2]).toBe(false);
    expect("carry" in bodies[3]).toBe(false);
  });

  it("the project's waiting view and a chat's mail summary have their own routes", async () => {
    const calls = stubFetch(() => ({ ok: true, status: 200, json: () => Promise.resolve({}) }));
    await api.projects.waiting("p/1");
    await api.conversations.mailSummary("c 1");
    expect(calls.map((call) => call.path)).toEqual([
      "/api/projects/p%2F1/mail?view=waiting",
      "/api/conversations/c%201/mail-summary",
    ]);
  });
});

describe("sendMessage reasoning_level", () => {
  it("carries reasoning_level on both shapes — null for the row's default — and never a `reasoning` boolean", async () => {
    const calls = sendStub();
    await sendMessage("c1", "hi", { reasoning_level: null, stream: false });
    await sendMessage("c1", "hi", { reasoning_level: "high", stream: false });
    for await (const _ of sendMessage("c1", "hi", {
      reasoning_level: "off",
      stream: true,
    })) {
      /* drain */
    }
    const bodies = calls.map((call) => JSON.parse(String(call.init.body)));
    /* The key is always present: the server reads null as the default and
     * refuses a level that is not one of the row's (422), so the client
     * sends exactly what the control shows. */
    expect(bodies[0]).toEqual({
      content: "hi",
      attachment_ids: [],
      reasoning_level: null,
      stream: false,
    });
    expect(bodies[1].reasoning_level).toBe("high");
    /* No long_response on the wire — one cap, nothing to select. */
    for (const body of bodies) expect("long_response" in body).toBe(false);
    expect(bodies[2].reasoning_level).toBe("off");
    expect(bodies[2].stream).toBe(true);
    for (const body of bodies) expect("reasoning" in body).toBe(false);
  });
});

/* ---- M3: prompts, settings, admin, system prompt at create -------------- */

function jsonStub(status: number, body: unknown): RecordedCall[] {
  return stubFetch(() => ({
    ok: status < 400,
    status,
    json: () => Promise.resolve(body),
  }));
}

function headersOf(call: RecordedCall): Headers {
  return new Headers((call.init.headers ?? {}) as HeadersInit);
}

describe("conversations.create with a system prompt and a title", () => {
  it("always carries both keys: null by default, the values when given", async () => {
    const calls = jsonStub(201, {});
    await api.conversations.create("e1", "m1");
    await api.conversations.create("e1", "m1", { name: "Terse", body: "Be terse." });
    await api.conversations.create("e1", "m1", null, "Soup ideas");
    expect(calls.map((call) => JSON.parse(String(call.init.body)))).toEqual([
      { endpoint_id: "e1", model: "m1", system_prompt: null, title: null },
      {
        endpoint_id: "e1",
        model: "m1",
        system_prompt: { name: "Terse", body: "Be terse." },
        title: null,
      },
      { endpoint_id: "e1", model: "m1", system_prompt: null, title: "Soup ideas" },
    ]);
    for (const call of calls) expect(call.init.method).toBe("POST");
  });

  it("carries project_id only for a chat in a project", async () => {
    const calls = jsonStub(201, {});
    await api.conversations.create("e1", "m1", null, null, "p1");
    expect(JSON.parse(String(calls[0].init.body))).toEqual({
      endpoint_id: "e1",
      model: "m1",
      system_prompt: null,
      title: null,
      project_id: "p1",
    });
  });
});

describe("projects", () => {
  it("uses the documented paths, methods and bodies, ids encoded", async () => {
    const calls = jsonStub(200, {});
    await api.projects.list();
    await api.projects.create("Garden");
    await api.projects.get("p/1");
    await api.projects.rename("p/1", "Yard");
    await api.projects.conversations("p/1");
    await api.conversations.meta("c/1");
    const removeCalls = stubFetch(() => ({ ok: true, status: 204 }));
    await api.projects.remove("p/1");
    expect(removeCalls.map((call) => [call.path, call.init.method])).toEqual([
      ["/api/projects/p%2F1", "DELETE"],
    ]);
    expect(calls.map((call) => [call.path, call.init.method ?? "GET"])).toEqual([
      ["/api/projects", "GET"],
      ["/api/projects", "POST"],
      ["/api/projects/p%2F1", "GET"],
      ["/api/projects/p%2F1", "PUT"],
      ["/api/projects/p%2F1/conversations", "GET"],
      ["/api/conversations/c%2F1/meta", "GET"],
    ]);
    const bodies = calls.map((call) => (call.init.body ? JSON.parse(String(call.init.body)) : null));
    expect(bodies[1]).toEqual({ name: "Garden" });
    expect(bodies[3]).toEqual({ name: "Yard" });
  });

  it("the Files tab seen: PUT with an empty body, the id encoded, the stamp back", async () => {
    const calls = jsonStub(200, { files_seen_at: "2026-10-01T00:00:00.000000+00:00" });
    await expect(api.projects.filesSeen("p/1")).resolves.toEqual({ files_seen_at: "2026-10-01T00:00:00.000000+00:00" });
    expect(calls.map((call) => [call.path, call.init.method])).toEqual([["/api/projects/p%2F1/files-seen", "PUT"]]);
    expect(JSON.parse(String(calls[0].init.body))).toEqual({});
  });

  it("the Files tab seen up to a listing's stamp, or null; a listing against the visit's stamp, encoded in the query", async () => {
    const calls = jsonStub(200, { files_seen_at: null, previous: null });
    await api.projects.filesSeen("p1", "2026-10-01T00:00:00.000000+00:00");
    await api.projects.filesSeen("p1", null);
    await api.files.list("p/1", "d/1", "2026-09-30T00:00:00.000000+00:00");
    await api.files.list("p/1", null, null);
    expect(calls.map((call) => (call.init.body ? JSON.parse(String(call.init.body)) : null))).toEqual([
      { seen_upto: "2026-10-01T00:00:00.000000+00:00" },
      { seen_upto: null },
      null,
      null,
    ]);
    expect(calls.slice(2).map((call) => call.path)).toEqual([
      "/api/projects/p%2F1/folders/d%2F1?since=2026-09-30T00%3A00%3A00.000000%2B00%3A00",
      "/api/projects/p%2F1/folders/root",
    ]);
  });
});

describe("proposals", () => {
  it("get, apply and apply all: ids encoded in the path, confirm_changed only when given", async () => {
    const calls = jsonStub(200, {});
    await api.proposals.get("c/1", "t/1");
    await api.proposals.apply("c/1", "t/1");
    await api.proposals.apply("c/1", "t/1", { confirm_changed: true });
    await api.proposals.applyAll("c/1", "u/1");
    await api.proposals.applyAll("c/1", "u/1", { confirm_changed: true });
    expect(calls.map((call) => [call.path, call.init.method ?? "GET"])).toEqual([
      ["/api/conversations/c%2F1/proposals/t%2F1", "GET"],
      ["/api/conversations/c%2F1/proposals/t%2F1/apply", "POST"],
      ["/api/conversations/c%2F1/proposals/t%2F1/apply", "POST"],
      ["/api/conversations/c%2F1/turns/u%2F1/proposals/apply", "POST"],
      ["/api/conversations/c%2F1/turns/u%2F1/proposals/apply", "POST"],
    ]);
    expect(calls.slice(1).map((call) => JSON.parse(String(call.init.body)))).toEqual([
      {},
      { confirm_changed: true },
      {},
      { confirm_changed: true },
    ]);
  });

  it("a refusal's status, code and message, from the detail or the body; anything else is not one", () => {
    expect(proposalRefusalOf(new ApiError(409, { error: "changed_since" }))).toEqual({ status: 409, error: "changed_since", message: null, gone: false });
    expect(proposalRefusalOf(new ApiError(409, { error: "changed_since", gone: true }, { detail: { error: "changed_since", gone: true } }))).toEqual({ status: 409, error: "changed_since", message: null, gone: true });
    expect(proposalRefusalOf(new ApiError(422, { error: "quota", message: "Full." }))).toEqual({ status: 422, error: "quota", message: "Full.", gone: false });
    expect(proposalRefusalOf(new ApiError(409, "Conflict", { error: "turn_running" }))).toEqual({ status: 409, error: "turn_running", message: null, gone: false });
    expect(proposalRefusalOf(new ApiError(404, "not found", { detail: "not found" }))).toEqual({ status: 404, error: null, message: null, gone: false });
    expect(proposalRefusalOf(new ApiError(500, { error: "internal" }))).toBeNull();
    expect(proposalRefusalOf(new ApiError(403, { error: "project_mode_off" }))).toBeNull();
    expect(proposalRefusalOf(new TypeError("network"))).toBeNull();
  });
});

describe("project files", () => {
  it("uses the documented paths, methods and bodies, ids encoded, names only in bodies", async () => {
    const calls = jsonStub(200, {});
    await api.storage();
    await api.projects.deleteSummary("p/1");
    await api.files.list("p/1", null);
    await api.files.list("p/1", "d/1");
    await api.files.mkdir("p/1", null, "docs");
    await api.files.mkdir("p/1", "d/1", "docs", "merge");
    await api.files.check("p/1", {
      folderId: "d/1",
      dirs: ["a", "a/b"],
      files: [{ dir: "a/b", name: "x.md" }],
    });
    await api.files.get("p/1", "f/1");
    await api.files.rename("p/1", "e/1", "new.md");
    await api.files.deleteSummary("p/1", "e/1");
    await api.files.versions("p/1", "f/1");
    await api.files.versions("p/1", "f/1", 51);
    await api.files.restore("p/1", "f/1", "v/1");
    await api.files.text("p/1", "f/1", "v/1");
    await api.files.pages("p/1", "f/1", "v/1");
    expect(calls.map((call) => [call.path, call.init.method ?? "GET"])).toEqual([
      ["/api/storage", "GET"],
      ["/api/projects/p%2F1/delete-summary", "GET"],
      ["/api/projects/p%2F1/folders/root", "GET"],
      ["/api/projects/p%2F1/folders/d%2F1", "GET"],
      ["/api/projects/p%2F1/folders", "POST"],
      ["/api/projects/p%2F1/folders", "POST"],
      ["/api/projects/p%2F1/files/check", "POST"],
      ["/api/projects/p%2F1/files/f%2F1", "GET"],
      ["/api/projects/p%2F1/entries/e%2F1", "PUT"],
      ["/api/projects/p%2F1/entries/e%2F1/delete-summary", "GET"],
      ["/api/projects/p%2F1/files/f%2F1/versions", "GET"],
      ["/api/projects/p%2F1/files/f%2F1/versions?before=51", "GET"],
      ["/api/projects/p%2F1/files/f%2F1/versions/v%2F1/restore", "POST"],
      ["/api/projects/p%2F1/files/f%2F1/versions/v%2F1/text", "GET"],
      ["/api/projects/p%2F1/files/f%2F1/versions/v%2F1/pages", "GET"],
    ]);
    const bodies = calls.map((call) => (call.init.body ? JSON.parse(String(call.init.body)) : null));
    expect(bodies[4]).toEqual({ parent_id: null, name: "docs", on_conflict: "ask" });
    expect(bodies[5]).toEqual({ parent_id: "d/1", name: "docs", on_conflict: "merge" });
    expect(bodies[6]).toEqual({
      folder_id: "d/1",
      dirs: ["a", "a/b"],
      files: [{ dir: "a/b", name: "x.md" }],
    });
    expect(bodies[8]).toEqual({ name: "new.md" });
    expect(bodies[12]).toEqual({});
    for (const index of [4, 6, 8, 12]) {
      expect(headersOf(calls[index]).get("content-type")).toBe("application/json");
    }
    const removeCalls = stubFetch(() => ({ ok: true, status: 204 }));
    await api.files.remove("p/1", "e/1");
    await api.files.removeVersion("p/1", "f/1", "v/1");
    expect(removeCalls.map((call) => [call.path, call.init.method])).toEqual([
      ["/api/projects/p%2F1/entries/e%2F1", "DELETE"],
      ["/api/projects/p%2F1/files/f%2F1/versions/v%2F1", "DELETE"],
    ]);
    for (const call of removeCalls) {
      expect(headersOf(call).get("content-type")).toBe("application/json");
    }
  });

  it("M9.4: move, delete several and delete older versions send ids in bodies, the version in the query", async () => {
    const calls = jsonStub(200, {});
    await api.files.move("p/1", { ids: ["a", "b"], to: "d/1" });
    await api.files.move("p/1", {
      ids: ["a"],
      to: null,
      on_conflict: { merge: "merge", file: "keep_both" },
      decisions: { a: "skip" },
    });
    await api.files.deleteSummaryMany("p/1", ["a", "b"]);
    await api.files.removeMany("p/1", ["a", "b"]);
    await api.files.olderVersionsSummary("p/1", "f/1", "v/1");
    await api.files.removeOlderVersions("p/1", "f/1", "v/1");
    expect(calls.map((call) => [call.path, call.init.method ?? "GET"])).toEqual([
      ["/api/projects/p%2F1/entries/move", "POST"],
      ["/api/projects/p%2F1/entries/move", "POST"],
      ["/api/projects/p%2F1/entries/delete-summary", "POST"],
      ["/api/projects/p%2F1/entries/delete", "POST"],
      ["/api/projects/p%2F1/files/f%2F1/versions/delete-summary?older_than=v%2F1", "GET"],
      ["/api/projects/p%2F1/files/f%2F1/versions?older_than=v%2F1", "DELETE"],
    ]);
    const bodies = calls.map((call) => (call.init.body ? JSON.parse(String(call.init.body)) : null));
    /* No answers yet: neither key is sent. */
    expect(bodies[0]).toStrictEqual({ ids: ["a", "b"], to: "d/1" });
    expect(bodies[1]).toEqual({
      ids: ["a"],
      to: null,
      on_conflict: { merge: "merge", file: "keep_both" },
      decisions: { a: "skip" },
    });
    expect(bodies[2]).toEqual({ ids: ["a", "b"] });
    expect(bodies[3]).toEqual({ ids: ["a", "b"] });
    expect(bodies.slice(4)).toEqual([null, null]);
    for (const index of [0, 1, 2, 3, 5]) {
      expect(headersOf(calls[index]).get("content-type")).toBe("application/json");
    }
  });

  it("folders: every folder of the project in one GET, unwrapped to the list", async () => {
    const folders = [
      { id: "d1", name: "docs", parent_id: null },
      { id: "d2", name: "deep", parent_id: "d1" },
    ];
    const calls = jsonStub(200, { folders });
    expect(await api.files.folders("p/1")).toEqual(folders);
    expect(calls.map((call) => [call.path, call.init.method ?? "GET"])).toEqual([["/api/projects/p%2F1/folders", "GET"]]);
    expect(calls[0].init.body).toBeUndefined();
    jsonStub(404, { detail: "project not found" });
    await expect(api.files.folders("p/1")).rejects.toMatchObject({ status: 404 });
  });

  it("M9.4: recognises a move's 409 by its shape, and nothing else", () => {
    const detail = {
      error: "move_conflicts",
      message: "Some names are taken.",
      conflicts: [],
      counts: { file: 1, folder: 0, dir: 0, merge: 0 },
    };
    expect(isMoveConflicts(new ApiError(409, detail))).toBe(true);
    expect(isMoveConflicts(new ApiError(422, detail))).toBe(false);
    expect(isMoveConflicts(new ApiError(409, { error: "name_conflict", message: "Taken." }))).toBe(false);
    expect(isMoveConflicts(new ApiError(409, { ...detail, counts: null }))).toBe(false);
    expect(isMoveConflicts(new ApiError(409, "conflict"))).toBe(false);
    expect(isMoveConflicts(new Error("409"))).toBe(false);
  });

  it("builds the byte URLs under the version", () => {
    expect(fileDownloadUrl("p/1", "f/1", "v/1")).toBe(
      "/api/projects/p%2F1/files/f%2F1/versions/v%2F1/download",
    );
    expect(fileImageUrl("p1", "f1", "v1")).toBe("/api/projects/p1/files/f1/versions/v1/image");
    expect(filePageUrl("p1", "f1", "v1", 3)).toBe("/api/projects/p1/files/f1/versions/v1/pages/3");
  });
});

/* A scripted XMLHttpRequest: records the wire, and lets the test answer. */
class FakeXHR {
  static last: FakeXHR | null = null;
  method = "";
  url = "";
  headers: Record<string, string> = {};
  sent: unknown = undefined;
  responseType = "";
  status = 0;
  statusText = "";
  responseText = "";
  responseHeaders: Record<string, string> = {};
  aborted = false;
  upload: { onprogress?: (event: ProgressEvent) => void; onload?: () => void } = {};
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  ontimeout: (() => void) | null = null;
  onabort: (() => void) | null = null;

  constructor() {
    FakeXHR.last = this;
  }
  open(method: string, url: string): void {
    this.method = method;
    this.url = url;
  }
  setRequestHeader(name: string, value: string): void {
    this.headers[name.toLowerCase()] = value;
  }
  getResponseHeader(name: string): string | null {
    return this.responseHeaders[name.toLowerCase()] ?? null;
  }
  send(body: unknown): void {
    this.sent = body;
  }
  abort(): void {
    this.aborted = true;
    this.onabort?.();
  }
  respond(status: number, body: string, headers: Record<string, string> = {}): void {
    this.status = status;
    this.statusText = String(status);
    this.responseText = body;
    this.responseHeaders = headers;
    this.onload?.();
  }
}

describe("uploadProjectFile", () => {
  function start(extra: Partial<Parameters<typeof uploadProjectFile>[0]> = {}) {
    vi.stubGlobal("XMLHttpRequest", FakeXHR);
    const file = new Blob(["hello"], { type: "text/markdown" });
    const upload = uploadProjectFile({
      projectId: "p/1",
      folderId: "d/1",
      file,
      name: "notes & ideas/ü.md",
      onConflict: "replace",
      ...extra,
    });
    return { upload, file, xhr: FakeXHR.last! };
  }

  it("POSTs the raw file with the three headers, the ids in the query and the name only in a header", async () => {
    const { upload, file, xhr } = start();
    expect(xhr.method).toBe("POST");
    expect(xhr.url).toBe("/api/projects/p%2F1/files?folder_id=d%2F1&on_conflict=replace");
    expect(xhr.url).not.toContain("notes");
    expect(xhr.headers).toEqual({
      "content-type": "application/octet-stream",
      [UPLOAD_HEADER.toLowerCase()]: "1",
      "x-bungalow-filename": encodeURIComponent("notes & ideas/ü.md"),
    });
    expect(xhr.sent).toBe(file);
    expect(xhr.responseType).toBe("text");
    const outcome = { outcome: "created", deduped: false, entry: { id: "f1" } };
    xhr.respond(201, JSON.stringify(outcome));
    await expect(upload.promise).resolves.toEqual(outcome);
  });

  it("leaves folder_id out at the root, and reports progress and the last byte leaving", async () => {
    const onProgress = vi.fn();
    const onSent = vi.fn();
    const { upload, xhr } = start({ folderId: null, onConflict: "ask", onProgress, onSent });
    expect(xhr.url).toBe("/api/projects/p%2F1/files?on_conflict=ask");
    xhr.upload.onprogress!({ loaded: 2, total: 5, lengthComputable: true } as ProgressEvent);
    xhr.upload.onprogress!({ loaded: 3, total: 0, lengthComputable: false } as ProgressEvent);
    expect(onProgress.mock.calls).toEqual([
      [2, 5],
      [3, 5],
    ]);
    expect(onSent).not.toHaveBeenCalled();
    xhr.upload.onload!();
    expect(onSent).toHaveBeenCalledOnce();
    xhr.respond(200, JSON.stringify({ outcome: "unchanged", entry: { id: "f1" } }));
    await expect(upload.promise).resolves.toMatchObject({ outcome: "unchanged" });
  });

  it("a refusal is an ApiError with the structured detail and a 429's Retry-After", async () => {
    const { upload, xhr } = start();
    const detail = { error: "uploads_busy", message: "Wait." };
    xhr.respond(429, JSON.stringify({ detail }), { "retry-after": "7" });
    const error = await upload.promise.catch((cause: unknown) => cause);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 429, detail, body: { detail }, retryAfter: 7 });
  });

  it("a proxy's HTML error keeps the status with a null body; no Retry-After is null", async () => {
    const { upload, xhr } = start();
    xhr.respond(413, "<html>too big</html>");
    const error = await upload.promise.catch((cause: unknown) => cause);
    expect(error).toMatchObject({ status: 413, detail: "413", body: null, retryAfter: null });
  });

  it("abort() rejects with an AbortError; a network failure is not an ApiError", async () => {
    const first = start();
    first.upload.abort();
    expect(first.xhr.aborted).toBe(true);
    const aborted = await first.upload.promise.catch((cause: unknown) => cause);
    expect(aborted).toBeInstanceOf(DOMException);
    expect((aborted as DOMException).name).toBe("AbortError");
    const second = start();
    second.xhr.onerror!();
    const failed = await second.upload.promise.catch((cause: unknown) => cause);
    expect(failed).toBeInstanceOf(TypeError);
  });
});

describe("prompts", () => {
  it("uses the documented paths, methods, bodies and JSON content type", async () => {
    const calls = jsonStub(200, {});
    await api.prompts.list();
    await api.prompts.create("N", "B");
    await api.prompts.update("p/1", "N2", "B2");
    stubFetch(() => ({ ok: true, status: 204 }));
    await api.prompts.remove("p/1");
    expect(calls.map((call) => [call.path, call.init.method ?? "GET"])).toEqual([
      ["/api/prompts", "GET"],
      ["/api/prompts", "POST"],
      ["/api/prompts/p%2F1", "PUT"],
    ]);
    expect(JSON.parse(String(calls[1].init.body))).toEqual({ name: "N", body: "B" });
    expect(JSON.parse(String(calls[2].init.body))).toEqual({ name: "N2", body: "B2" });
    expect(headersOf(calls[0]).has("content-type")).toBe(false);
    expect(headersOf(calls[1]).get("content-type")).toBe("application/json");
    expect(headersOf(calls[2]).get("content-type")).toBe("application/json");
  });

  it("DELETE is bodyless but still declares JSON (the CSRF gate) and resolves on 204", async () => {
    const calls = stubFetch(() => ({ ok: true, status: 204 }));
    await expect(api.prompts.remove("p1")).resolves.toBeUndefined();
    expect(calls[0].path).toBe("/api/prompts/p1");
    expect(calls[0].init.method).toBe("DELETE");
    expect(headersOf(calls[0]).get("content-type")).toBe("application/json");
  });
});

describe("settings", () => {
  it("GETs and PUTs the full shape — four keys, no default_reasoning nor default_long_response", async () => {
    const settings = {
      color_scheme: "slate",
      font: "system",
      text_size: "m",
      default_streaming: false,
    };
    const calls = jsonStub(200, settings);
    expect(await api.settings.get()).toEqual(settings);
    expect(await api.settings.put(settings)).toEqual(settings);
    expect(calls[0]).toMatchObject({ path: "/api/settings" });
    expect(calls[0].init.method ?? "GET").toBe("GET");
    expect(calls[1].path).toBe("/api/settings");
    expect(calls[1].init.method).toBe("PUT");
    const body = JSON.parse(String(calls[1].init.body));
    expect(body).toEqual(settings);
    /* The server refuses unknown keys, and default_reasoning is one now. */
    expect(Object.keys(body).sort()).toEqual(["color_scheme", "default_streaming", "font", "text_size"]);
  });
});

describe("admin", () => {
  it("prompts: preset CRUD under /api/admin/prompts", async () => {
    const calls = jsonStub(200, {});
    await api.admin.prompts.list();
    await api.admin.prompts.create("N", "B");
    await api.admin.prompts.update("x", "N", "B");
    stubFetch(() => ({ ok: true, status: 204 }));
    await api.admin.prompts.remove("x");
    expect(calls.map((call) => [call.path, call.init.method ?? "GET"])).toEqual([
      ["/api/admin/prompts", "GET"],
      ["/api/admin/prompts", "POST"],
      ["/api/admin/prompts/x", "PUT"],
    ]);
    expect(JSON.parse(String(calls[1].init.body))).toEqual({ name: "N", body: "B" });
  });

  it("endpoints: CRUD and model settings — ids and model names encoded", async () => {
    const calls = jsonStub(200, {});
    await api.admin.endpoints.list();
    await api.admin.endpoints.get("e 1");
    await api.admin.endpoints.create({ name: "E", base_url: "http://x" });
    await api.admin.endpoints.update("e1", { name: "E", base_url: "http://x", api_key: "" });
    await api.admin.endpoints.upsertModel("e1", "org/model", { context_length: 8192 });
    stubFetch(() => ({ ok: true, status: 204 }));
    await api.admin.endpoints.removeModel("e1", "org/model");
    await api.admin.endpoints.remove("e1");
    expect(calls.map((call) => [call.path, call.init.method ?? "GET"])).toEqual([
      ["/api/admin/endpoints", "GET"],
      ["/api/admin/endpoints/e%201", "GET"],
      ["/api/admin/endpoints", "POST"],
      ["/api/admin/endpoints/e1", "PUT"],
      ["/api/admin/endpoints/e1/models/org%2Fmodel", "PUT"],
    ]);
    /* The key-clearing "" must survive serialization — it is not "keep". */
    expect(JSON.parse(String(calls[3].init.body))).toEqual({
      name: "E",
      base_url: "http://x",
      api_key: "",
    });
    /* Omitted struct fields stay omitted: the server fills the Always-on
     * defaults, and the client must not invent a different preset. */
    expect(JSON.parse(String(calls[4].init.body))).toEqual({ context_length: 8192 });
  });

  it("the model PUT carries the M3.5 reasoning struct as given — decoded JSON, not strings", async () => {
    const calls = jsonStub(200, {});
    const struct = {
      reasoning_shape: "dial" as const,
      reasoning_levels: ["low", "medium", "high"],
      reasoning_default: "high",
      reasoning_fragments: {
        low: { reasoning_effort: "low" },
        medium: { reasoning_effort: "medium" },
        high: { reasoning_effort: "high" },
      },
      resend_reasoning: true,
    };
    await api.admin.endpoints.upsertModel("e1", "m", { context_length: 8192, vision: true, ...struct });
    expect(JSON.parse(String(calls[0].init.body))).toEqual({
      context_length: 8192,
      vision: true,
      ...struct,
    });
  });

  it("M3.5: the preset catalogue and the wizard — the M3 /test probe and the bulk apply are gone", async () => {
    const calls = jsonStub(200, {});
    await api.admin.reasoningPresets();
    await api.admin.wizard("e1", "org/model");
    /* The progress read is the GET of the same path — a run in flight, not
     * a stored result, so it carries no body and starts nothing. */
    await api.admin.wizardProgress("e1", "org/model");
    expect(calls.map((call) => [call.path, call.init.method ?? "GET"])).toEqual([
      ["/api/admin/reasoning-presets", "GET"],
      ["/api/admin/endpoints/e1/models/org%2Fmodel/wizard", "POST"],
      ["/api/admin/endpoints/e1/models/org%2Fmodel/wizard", "GET"],
    ]);
    expect(headersOf(calls[0]).has("content-type")).toBe(false);
    /* The wizard POST has no body but declares JSON like every mutation. */
    expect(calls[1].init.body).toBeUndefined();
    expect(headersOf(calls[1]).get("content-type")).toBe("application/json");
    expect(calls[2].init.body).toBeUndefined();
    expect(headersOf(calls[2]).has("content-type")).toBe(false);
    /* Replaced, not kept beside: the client has no path to the old routes —
     * neither M3's /test nor M3.5's bulk apply (removed in M4). */
    expect("test" in api.admin.endpoints).toBe(false);
    expect("applyReasoningPreset" in api.admin).toBe(false);
    expect(calls.some((call) => call.path.endsWith("/test"))).toBe(false);
    expect(calls.some((call) => call.path.includes("apply-reasoning-preset"))).toBe(false);
  });

  it("surfaces a 403 as ApiError with the server's detail", async () => {
    jsonStub(403, { detail: "admin only" });
    await expect(api.admin.endpoints.list()).rejects.toMatchObject({
      status: 403,
      detail: "admin only",
    });
  });
});

/* ---- M4b: the text viewer's fetch, the context probe --------------------- */

describe("files.attach", () => {
  it("POSTs the target as JSON to the version's attach path, ids encoded, for a chat or a new chat's model", async () => {
    const answer = {
      id: "a1",
      kind: "text",
      filename: "notes/a.md",
      mime: "text/plain",
      size: 4,
      source_id: null,
      page: null,
      token_estimate: 1,
      context_length: 32768,
      project: { project_id: "p/1", file_id: "f/1", number: 2, latest: 2, newer: false },
    };
    const calls = jsonStub(201, answer);
    expect(await api.files.attach("p/1", "f/1", "v/1", { conversation_id: "c1" })).toEqual(answer);
    await api.files.attach("p/1", "f/1", "v/1", { endpoint_id: "e1", model: "m/1" });
    expect(calls.map((call) => [call.path, call.init.method])).toEqual([
      ["/api/projects/p%2F1/files/f%2F1/versions/v%2F1/attach", "POST"],
      ["/api/projects/p%2F1/files/f%2F1/versions/v%2F1/attach", "POST"],
    ]);
    expect(calls.map((call) => JSON.parse(String(call.init.body)))).toEqual([
      { conversation_id: "c1" },
      { endpoint_id: "e1", model: "m/1" },
    ]);
    for (const call of calls) expect(headersOf(call).get("content-type")).toBe("application/json");
  });

  it("a refusal surfaces as ApiError with the structured detail", async () => {
    const detail = { error: "too_many_pages", pages: 212, max_pages: 64, message: "Too many." };
    stubFetch(() => ({ ok: false, status: 422, statusText: "422", json: () => Promise.resolve({ detail }) }));
    await expect(api.files.attach("p1", "f1", "v1", { conversation_id: "c1" })).rejects.toMatchObject({
      status: 422,
      detail,
    });
  });
});

describe("attachments.text", () => {
  it("GETs the attachment URL with no content type and resolves the body as text", async () => {
    const calls = stubFetch(() => ({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "text/plain; charset=utf-8" }),
      text: () => Promise.resolve("<b>not html</b>\nline 2"),
    }));
    expect(await api.attachments.text("a/1")).toBe("<b>not html</b>\nline 2");
    expect(calls).toHaveLength(1);
    /* The same URL the download link and <img src> use, id encoded. */
    expect(calls[0].path).toBe("/api/attachments/a%2F1");
    expect(calls[0].init.method ?? "GET").toBe("GET");
    expect(headersOf(calls[0]).has("content-type")).toBe(false);
  });

  it("a 404 surfaces as ApiError; an image answer is refused (415), not decoded as text", async () => {
    stubFetch(() => ({
      ok: false,
      status: 404,
      statusText: "Not Found",
      json: () => Promise.resolve({ detail: "Not Found" }),
    }));
    await expect(api.attachments.text("gone")).rejects.toMatchObject({ status: 404 });
    /* M8.6: a document row answers application/pdf — refused like an image. */
    stubFetch(() => ({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "application/pdf" }),
      text: () => Promise.resolve("%PDF-"),
    }));
    await expect(api.attachments.text("doc")).rejects.toMatchObject({
      status: 415,
      detail: "This attachment is a PDF.",
    });
    const text = vi.fn(() => Promise.resolve("\u0089PNG"));
    stubFetch(() => ({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "image/png" }),
      text,
    }));
    await expect(api.attachments.text("img")).rejects.toMatchObject({
      status: 415,
      detail: "This attachment is an image.",
    });
    expect(text).not.toHaveBeenCalled();
    /* A project PDF's document row serves the original as octet-stream. */
    const original = vi.fn(() => Promise.resolve("%PDF-"));
    stubFetch(() => ({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "application/octet-stream" }),
      text: original,
    }));
    await expect(api.attachments.text("doc-row")).rejects.toMatchObject({
      status: 415,
      detail: "This attachment can only be downloaded.",
    });
    expect(original).not.toHaveBeenCalled();
    /* Control: a stub Response without headers is read as text. */
    stubFetch(() => ({ ok: true, status: 200, text: () => Promise.resolve("plain") }));
    expect(await api.attachments.text("t")).toBe("plain");
  });
});

describe("admin.measureContext", () => {
  const STARTED = { running: true, started_at: "2026-09-12T10:00:00+00:00" };

  it("POSTs measure-context bodyless, JSON-typed, ids encoded, and returns the 202 start", async () => {
    const calls = jsonStub(202, STARTED);
    expect(await api.admin.measureContext("e 1", "org/model")).toEqual(STARTED);
    expect(calls).toHaveLength(1);
    expect(calls[0].path).toBe("/api/admin/endpoints/e%201/models/org%2Fmodel/measure-context");
    expect(calls[0].init.method).toBe("POST");
    /* No body — the server owns the schedule; JSON declared like every mutation. */
    expect(calls[0].init.body).toBeUndefined();
    expect(headersOf(calls[0]).get("content-type")).toBe("application/json");
  });

  it("cancelProbe POSTs the cancel sub-path the same way; a 404 not_running is an ApiError", async () => {
    const calls = jsonStub(202, { cancelling: true });
    expect(await api.admin.cancelProbe("e 1", "org/model")).toEqual({ cancelling: true });
    expect(calls[0].path).toBe(
      "/api/admin/endpoints/e%201/models/org%2Fmodel/measure-context/cancel",
    );
    expect(calls[0].init.method).toBe("POST");
    expect(calls[0].init.body).toBeUndefined();
    expect(headersOf(calls[0]).get("content-type")).toBe("application/json");
    stubFetch(() => ({
      ok: false,
      status: 404,
      statusText: "nope",
      json: () => Promise.resolve({ detail: { error: "not_running" } }),
    }));
    await expect(api.admin.cancelProbe("e1", "m")).rejects.toMatchObject({
      status: 404,
      detail: { error: "not_running" },
    });
  });

  it("surfaces 409 already_running and the 404/422 refusals as ApiError with the detail", async () => {
    for (const [status, detail] of [
      [409, { error: "already_running" }],
      [404, "endpoint not found"],
      [422, "model must not be empty"],
    ] as const) {
      stubFetch(() => ({
        ok: false,
        status,
        statusText: "nope",
        json: () => Promise.resolve({ detail }),
      }));
      await expect(api.admin.measureContext("e1", "m")).rejects.toMatchObject({ status, detail });
    }
  });
});

/* ---- the Project Mode switch ------------------------------------------------- */

describe("admin.modes", () => {
  it("GETs and PUTs /api/admin/modes, the PUT JSON-typed with the whole shape", async () => {
    const calls = jsonStub(200, { project: true });
    expect(await api.admin.modes.get()).toEqual({ project: true });
    await api.admin.modes.put({ project: false });
    expect(calls.map((call) => [call.init.method ?? "GET", call.path])).toEqual([
      ["GET", "/api/admin/modes"],
      ["PUT", "/api/admin/modes"],
    ]);
    expect(JSON.parse(String(calls[1].init.body))).toEqual({ project: false });
    expect(headersOf(calls[1]).get("content-type")).toBe("application/json");
  });
});

describe("admin.disk", () => {
  it("every Disk page call: its path and method, JSON-typed, the bodies the routes take", async () => {
    const calls = jsonStub(200, {});
    await api.admin.disk.get();
    await api.admin.disk.preview("project", ["u1", "u2"], 90);
    await api.admin.disk.cleanup("simple", ["u1"], "2026-06-29T12:00:00.000000+00:00", 14);
    await api.admin.disk.janitor();
    await api.admin.disk.clearCache();
    await api.admin.disk.strays();
    await api.admin.disk.removeStrays(12, 1024);
    expect(calls.map((call) => [call.init.method ?? "GET", call.path])).toEqual([
      ["GET", "/api/admin/disk"],
      ["POST", "/api/admin/disk/cleanup/preview"],
      ["POST", "/api/admin/disk/cleanup"],
      ["POST", "/api/admin/disk/janitor"],
      ["POST", "/api/admin/disk/cache/clear"],
      ["GET", "/api/admin/disk/strays"],
      ["POST", "/api/admin/disk/strays/delete"],
    ]);
    expect(calls.map((call) => (call.init.body === undefined ? null : JSON.parse(String(call.init.body))))).toEqual([
      null,
      { mode: "project", uids: ["u1", "u2"], days: 90 },
      { mode: "simple", uids: ["u1"], cutoff: "2026-06-29T12:00:00.000000+00:00", count: 14 },
      null,
      null,
      null,
      { files: 12, bytes: 1024 },
    ]);
    for (const call of calls.filter((c) => c.init.method === "POST")) {
      expect(headersOf(call).get("content-type")).toBe("application/json");
    }
  });

  it("a refusal keeps its structured detail for the page to read", async () => {
    const detail = { error: "changed", message: "More matches now.", figures: { cutoff: "c", count: 3, bytes: 1, uids_matched: [] } };
    jsonStub(409, { detail });
    const failure = await api.admin.disk.cleanup("simple", ["u1"], "c", 1).catch((cause: unknown) => cause);
    expect(failure).toBeInstanceOf(ApiError);
    expect((failure as ApiError).status).toBe(409);
    expect((failure as ApiError).detail).toEqual(detail);
  });
});

describe("the Project Mode refusal hook", () => {
  const OFF = { error: "project_mode_off", message: "Project Mode is turned off." };
  let fired = 0;
  let stop: () => void = () => {};

  beforeEach(() => {
    fired = 0;
    stop = onProjectModeOff(() => (fired += 1));
  });

  afterEach(() => stop());

  function refuse(status = 403, detail: unknown = OFF): RecordedCall[] {
    return stubFetch(() => ({
      ok: false,
      status,
      statusText: "Forbidden",
      json: () => Promise.resolve({ detail }),
    }));
  }

  /* Each call is refused, the listener told once, and the caller still gets the ApiError. */
  async function expectReported(call: () => Promise<unknown>): Promise<void> {
    const before = fired;
    const error = await call().catch((cause: unknown) => cause);
    expect(isProjectModeOff(error)).toBe(true);
    expect(error).toMatchObject({ status: 403, detail: OFF });
    expect(fired).toBe(before + 1);
  }

  it("fires from request(), a send (both shapes), reattach, saveDraft and an attachment fetch", async () => {
    refuse();
    await expectReported(() => api.projects.list());
    await expectReported(() => api.conversations.meta("pc1"));
    await expectReported(() => sendMessage("pc1", "hi", { reasoning_level: null, stream: false }));
    await expectReported(() =>
      sendMessage("pc1", "hi", { reasoning_level: null, stream: true }).next(),
    );
    await expectReported(() => reattachStream("pc1").next());
    await expectReported(() => saveDraft("pc1", "draft"));
    await expectReported(() => api.attachments.text("a1"));
    expect(fired).toBe(7);
  });

  it("fires from the upload XHR's refusal", async () => {
    vi.stubGlobal("XMLHttpRequest", FakeXHR);
    const upload = uploadProjectFile({
      projectId: "p1",
      folderId: null,
      file: new Blob(["x"]),
      name: "x.txt",
      onConflict: "ask",
    });
    FakeXHR.last!.respond(403, JSON.stringify({ detail: OFF }));
    const error = await upload.promise.catch((cause: unknown) => cause);
    expect(isProjectModeOff(error)).toBe(true);
    expect(fired).toBe(1);
  });

  it("not for another 403, another status with the code, or an XHR's other refusal", async () => {
    refuse(403, "admin only");
    await expect(api.admin.endpoints.list()).rejects.toMatchObject({ status: 403 });
    refuse(403, { error: "quota", message: "Full." });
    await expect(api.projects.list()).rejects.toMatchObject({ status: 403 });
    refuse(404, OFF);
    await expect(api.projects.list()).rejects.toMatchObject({ status: 404 });
    stubFetch(() => ({
      ok: false,
      status: 403,
      statusText: "Forbidden",
      json: () => Promise.reject(new Error("html")),
    }));
    await expect(saveDraft("c1", "x")).rejects.toMatchObject({ status: 403, detail: "Forbidden" });
    vi.stubGlobal("XMLHttpRequest", FakeXHR);
    const upload = uploadProjectFile({
      projectId: "p1",
      folderId: null,
      file: new Blob(["x"]),
      name: "x",
      onConflict: "ask",
    });
    FakeXHR.last!.respond(403, JSON.stringify({ detail: "missing upload header" }));
    await upload.promise.catch(() => undefined);
    expect(fired).toBe(0);
    expect(isProjectModeOff(new ApiError(403, OFF))).toBe(true);
    expect(isProjectModeOff(new Error("project_mode_off"))).toBe(false);
  });

  it("a buffered send whose tool turn the switch ended: the code at the body's top level counts too", async () => {
    const body = { error: "project_mode_off", detail: "Project Mode is turned off.", steps: 2, draft: "hi" };
    stubFetch(() => ({
      ok: false,
      status: 403,
      statusText: "Forbidden",
      json: () => Promise.resolve(body),
    }));
    const error = await sendMessage("pc1", "hi", { reasoning_level: null, stream: false }).catch(
      (cause: unknown) => cause,
    );
    expect(isProjectModeOff(error)).toBe(true);
    expect(fired).toBe(1);
    /* Controls: the same body at another status; another code at the top level. */
    expect(isProjectModeOff(new ApiError(422, body.detail, body))).toBe(false);
    expect(isProjectModeOff(new ApiError(403, "x", { error: "quota" }))).toBe(false);
  });

  it("a stream's refusal reports through the same hook", () => {
    noteProjectModeOff();
    expect(fired).toBe(1);
  });

  it("a replaced listener hears nothing, its stale unregister keeps the newer one, and unregistered nobody is told", async () => {
    refuse();
    let other = 0;
    const stopOther = onProjectModeOff(() => (other += 1));
    stop();
    await api.projects.list().catch(() => undefined);
    expect([fired, other]).toEqual([0, 1]);
    stopOther();
    await api.projects.list().catch(() => undefined);
    expect([fired, other]).toEqual([0, 1]);
  });
});

describe("encrypted projects", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("a 423 project_locked names the project, told to the shell; other refusals are not", async () => {
    const told = vi.fn();
    const stop = onProjectLocked(told);
    stubFetch(() => ({
      ok: false,
      status: 423,
      json: () => Promise.resolve({ detail: "project_locked", project_id: "p9" }),
    }));
    const cause = await api.conversations.get("c1").catch((error: unknown) => error);
    expect(lockedProjectOf(cause)).toBe("p9");
    expect(told).toHaveBeenCalledWith("p9");
    stubFetch(() => ({
      ok: false,
      status: 403,
      json: () => Promise.resolve({ detail: "project_locked", project_id: "p9" }),
    }));
    const other = await api.conversations.get("c1").catch((error: unknown) => error);
    expect(lockedProjectOf(other)).toBeNull();
    expect(told).toHaveBeenCalledTimes(1);
    stop();
  });

  it("a background read carries the header; create sends the password only when given", async () => {
    const calls = stubFetch(() => ({ ok: true, status: 200, json: () => Promise.resolve([]) }));
    await api.projects.list(BACKGROUND);
    await api.projects.list();
    expect((calls[0].init.headers as Record<string, string>)["X-Bungalow-Background"]).toBe("1");
    expect((calls[1].init.headers as Record<string, string>)["X-Bungalow-Background"]).toBeUndefined();
    await api.projects.create("A");
    await api.projects.create("B", "a long password");
    expect(JSON.parse(String(calls[2].init.body))).toEqual({ name: "A" });
    expect(JSON.parse(String(calls[3].init.body))).toEqual({ name: "B", encrypted: true, password: "a long password" });
  });
});
