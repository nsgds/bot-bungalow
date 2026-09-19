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
 * attachments.text GET and the admin's measure-context POST. */

import { afterEach, describe, expect, it, vi } from "vitest";
import {
  api,
  ApiError,
  isContextOverflow,
  isImagesOverBudget,
  reattachStream,
  saveDraft,
  sendMessage,
  UPLOAD_HEADER,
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

describe("conversations.create with a system prompt", () => {
  it("always carries the system_prompt key: null by default, the snapshot when given", async () => {
    const calls = jsonStub(201, {});
    await api.conversations.create("e1", "m1");
    await api.conversations.create("e1", "m1", { name: "Terse", body: "Be terse." });
    await api.conversations.create("e1", "m1", null);
    expect(calls.map((call) => JSON.parse(String(call.init.body)))).toEqual([
      { endpoint_id: "e1", model: "m1", system_prompt: null },
      { endpoint_id: "e1", model: "m1", system_prompt: { name: "Terse", body: "Be terse." } },
      { endpoint_id: "e1", model: "m1", system_prompt: null },
    ]);
    for (const call of calls) expect(call.init.method).toBe("POST");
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
