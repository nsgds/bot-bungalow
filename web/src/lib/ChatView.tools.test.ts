/* ChatView and replies that use tools, against a scripted ./api module.
 *
 * A reply in a project chat can run in steps — model requests that called
 * the project's file tools — inside one generation. Pinned here: every
 * event the stream lists is handled and none but the four terminals ends a
 * turn; the live turn draws each step (its reasoning, its in-between text,
 * its calls as plain lines), counts the steps on the indicator (voiced on
 * its own, never with the ticking time), and moves the wait line under the
 * steps with the "continue" wording; Streaming off shows a step when its
 * results are stored; a stored tool turn is the user bubble, one fold line
 * saying what happened, and the answer — the fold landing open for a reader
 * who was elsewhere, on every landing path, and taking a day separator when
 * it starts a new day; Undo takes the whole turn and hands focus to the
 * composer; every early end words its reason, hands focus to the composer,
 * puts unasked removals in the alert slot and probes nothing; attachments a
 * rollback dropped are named and left out, and so are the chips on files a
 * revert deleted; an earlier reply taken back is said on every answer after
 * it, refusals included; a replayed step is drawn once, and a call id
 * reused across turns leaves the earlier fold alone; a reply kept at its
 * file change limit lands as a success on every path, its notice, files
 * line and Undo under its fold. */
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import { mount, unmount } from "svelte";
import {
  ApiError,
  onProjectModeOff,
  saveDraft,
  type Availability,
  type ConversationDetail,
  type FileChanges,
  type Message,
  type ToolChange,
  type SendResult,
  type StreamEvent,
  type UndoResult,
  type UploadResult,
} from "./api";
import { EVENT_TYPES, TERMINAL_TYPES } from "./sse";
import { uploadRevision } from "./uploads.svelte";

interface Gate {
  promise: Promise<void>;
  release: () => void;
}

const scoped = vi.hoisted(() => ({ values: {} as Record<string, string> }));

const state = vi.hoisted(() => ({
  details: [] as ConversationDetail[],
  getCalls: 0,
  script: [] as Array<StreamEvent | { promise: Promise<void>; release: () => void }>,
  reattachCalls: 0,
  sendPromise: new Promise<unknown>(() => {}),
  sendCalls: [] as Array<{ content: string; opts: Record<string, unknown> }>,
  cancelCalls: 0,
  cancelHook: null as (() => Promise<unknown>) | null,
  undoBodies: [] as unknown[],
  undoResult: { draft: null, attachment_ids: [], attachments: [] } as UndoResult,
  undoFailure: null as Error | null,
  /* GET …/file-changes: the calls, and the answer (a value, a failure, or
   * parked until a gate opens). */
  fileChangesCalls: 0,
  fileChangesAnswer: { files: [] } as FileChanges | Error,
  fileChangesGate: null as Promise<void> | null,
  availabilityCalls: 0,
  /* Set: a reattach is refused (the generation ended while detached). */
  reattachError: null as ApiError | null,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  const scripted = (): AsyncGenerator<StreamEvent, void, void> =>
    (async function* () {
      for (const item of state.script) {
        if ("release" in item) await item.promise;
        else yield item;
      }
    })();
  return {
    ...actual,
    api: {
      ...actual.api,
      conversations: {
        ...actual.api.conversations,
        get: async (): Promise<ConversationDetail> => {
          const index = Math.min(state.getCalls, state.details.length - 1);
          state.getCalls += 1;
          return structuredClone(state.details[index]);
        },
        meta: async () => ({ id: "c1" }),
        availability: async (): Promise<Availability> => {
          state.availabilityCalls += 1;
          return { available: true, reason: null };
        },
        cancel: async () => {
          state.cancelCalls += 1;
          if (state.cancelHook !== null) return state.cancelHook();
          return { cancelled: true };
        },
        undoLast: async (_id: string, expected: unknown) => {
          state.undoBodies.push(structuredClone(expected));
          if (state.undoFailure !== null) throw state.undoFailure;
          return structuredClone(state.undoResult);
        },
        fileChanges: async () => {
          state.fileChangesCalls += 1;
          if (state.fileChangesGate !== null) await state.fileChangesGate;
          if (state.fileChangesAnswer instanceof Error) throw state.fileChangesAnswer;
          return structuredClone(state.fileChangesAnswer);
        },
        getToolResult: async (_id: string, messageId: string) => ({ id: messageId, content: "full" }),
      },
    },
    reattachStream: () => {
      state.reattachCalls += 1;
      const refused = state.reattachError;
      if (refused !== null) {
        return (async function* () {
          throw refused;
        })() as AsyncGenerator<StreamEvent, void, void>;
      }
      return scripted();
    },
    sendMessage: ((_id: string, content: string, opts: { stream: boolean }) => {
      state.sendCalls.push({ content, opts });
      return opts.stream ? scripted() : state.sendPromise;
    }) as typeof actual.sendMessage,
    saveDraft: vi.fn(async () => ({ draft: null, composer_prefs: null })),
  };
});

/* Every call telling the project's file views to catch up, by project. */
const files = vi.hoisted(() => ({ changed: [] as string[] }));

vi.mock("./uploads.svelte", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./uploads.svelte")>();
  return {
    ...actual,
    filesChanged: (projectId: string) => {
      files.changed.push(projectId);
      actual.filesChanged(projectId);
    },
  };
});

vi.mock("./toggles", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./toggles")>();
  return {
    ...actual,
    loadToggles: () => ({ ...actual.DEFAULT_TOGGLES }),
    loadStoredToggles: async () => ({ ...actual.DEFAULT_TOGGLES }),
    saveToggles: () => {},
    readScopedItem: async (base: string) => scoped.values[base] ?? null,
    writeScopedItem: async (base: string, value: string | null) => {
      if (value === null) delete scoped.values[base];
      else scoped.values[base] = value;
      return true;
    },
  };
});

import ChatView from "./ChatView.svelte";

const QUESTION = "what do my notes say?";
const ANSWER = "The plumber comes Tuesday.";
const LIMIT_SENTENCE =
  "Stopped: the reply was still using tools after 20 steps, the most allowed. Nothing was kept — your message is back in the composer. Try asking for less at once.";
const FINISHED = "The reply finished before you stopped it. Use Undo to remove it.";

function gate(): Gate {
  let release: () => void = () => {};
  const promise = new Promise<void>((resolve) => (release = resolve));
  return { promise, release };
}

function detail(overrides: Partial<ConversationDetail>): ConversationDetail {
  return {
    id: "c1",
    endpoint_id: "e1",
    model: "test-model",
    title: "t",
    system_prompt_name: null,
    project_id: "p1",
    project_number: 1,
    created_at: "2026-09-28T00:00:00Z",
    updated_at: "2026-09-28T00:00:00Z",
    messages: [],
    draft: null,
    composer_prefs: { streaming: true },
    generating: false,
    vision: false,
    system_prompt: null,
    reasoning: null,
    reasoning_level: null,
    reasoning_level_stale: false,
    context: null,
    summary: null,
    compact: { kept_exchanges: null, cutoff_id: null, blocked: "too_short" },
    tools: null,
    tools_changed: null,
    ...overrides,
  };
}

function message(overrides: Partial<Message> & Pick<Message, "id" | "role">): Message {
  return {
    content: "",
    reasoning: null,
    reasoning_enabled: false,
    reasoning_level: null,
    streamed: true,
    long_response: false,
    attachments: [],
    prompt_tokens: null,
    created_at: "2026-09-28T00:00:00Z",
    ...overrides,
  };
}

function toolRow(id: string, callId: string, name: string, summary: string, content: string): Message {
  return message({
    id,
    role: "tool",
    content,
    turn_id: "u1",
    tool_call_id: callId,
    tool_name: name,
    tool_status: "ok",
    tool_summary: summary,
    content_chars: content.length,
  });
}

const DROPPED = [{ id: "a1", filename: "notes/a.md", why: "version_deleted" as const }];
const DROPPED_SENTENCE =
  "The version of “a.md” you attached was deleted, so it's no longer attached. Attach the current one from project files.";

const READ_A = "Read notes/a.md, lines 1-40 of 40";
const SEARCH = "Search for “plumber”: 2 matching lines in 1 file";
const READ_B = "Read notes/b.md, lines 1-5 of 5";

/* The turn as stored: two steps (two calls, then one) and the answer. */
function storedTurn(): Message[] {
  return [
    message({ id: "u1", role: "user", content: QUESTION, turn_id: "u1" }),
    message({
      id: "s1",
      role: "assistant",
      content: "Looking at your notes.",
      reasoning: "let me look",
      turn_id: "u1",
      tool_calls: [
        { id: "c1", name: "read_file", arguments: '{"path":"notes/a.md"}' },
        { id: "c2", name: "search_files", arguments: '{"query":"plumber"}' },
      ],
    }),
    toolRow("t1", "c1", "read_file", READ_A, "RESULT-ONE"),
    toolRow("t2", "c2", "search_files", SEARCH, "RESULT-TWO"),
    message({
      id: "s2",
      role: "assistant",
      turn_id: "u1",
      tool_calls: [{ id: "c3", name: "read_file", arguments: '{"path":"notes/b.md"}' }],
    }),
    toolRow("t3", "c3", "read_file", READ_B, "RESULT-THREE"),
    message({ id: "f1", role: "assistant", content: ANSWER, turn_id: "u1" }),
  ];
}

function toolCall(step: number, index: number, callId: string, name: string, summary: string): StreamEvent {
  return { type: "tool_call", step, index, call_id: callId, name, summary };
}

function toolResult(
  step: number,
  callId: string,
  rowId: string,
  summary: string,
  ok = true,
  extra: { change?: { file_id: string; action: "created" | "written" | "edited" | "appended" }; deferred?: boolean } = {},
): StreamEvent {
  return { type: "tool_result", step, call_id: callId, row_id: rowId, ok, summary, ...extra };
}

function done(): StreamEvent {
  return {
    type: "done",
    content: ANSWER,
    reasoning: null,
    finish_reason: "stop",
    prompt_tokens: null,
    turn_id: "u1",
    steps: 2,
  };
}

function limitError(): StreamEvent {
  return {
    type: "error",
    error: "step_limit",
    status: null,
    code: null,
    detail: "Stopped: the reply was still using tools after 20 steps, the most allowed.",
    draft: QUESTION,
    steps: 20,
    limit: 20,
  };
}

/* The live turn of storedTurn(), gated between its steps. */
function liveScript(g: Gate[], terminal: StreamEvent = done()): Array<StreamEvent | Gate> {
  return [
    { type: "reasoning", text: "let me look" },
    { type: "content", text: "Looking at your notes." },
    toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"),
    toolCall(1, 1, "c2", "search_files", "Searching for “plumber”"),
    g[0],
    toolResult(1, "c1", "t1", READ_A),
    toolResult(1, "c2", "t2", SEARCH),
    { type: "step", n: 1, limit: 20 },
    g[1],
    toolCall(2, 0, "c3", "read_file", "Reading notes/b.md"),
    toolResult(2, "c3", "t3", READ_B),
    { type: "step", n: 2, limit: 20 },
    g[2],
    { type: "content", text: ANSWER },
    g[3],
    terminal,
  ];
}

async function until(cond: () => boolean, what: string, timeoutMs = 2000): Promise<void> {
  for (let i = 0; i < timeoutMs / 5; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

async function settle(): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, 25));
}

function bodyText(): string {
  return document.body.textContent ?? "";
}

function liveChips(): string[] {
  return [...document.querySelectorAll(".live-chip")].map((node) => node.textContent?.replace(/\s+/g, " ").trim() ?? "");
}

function indicator(): HTMLElement | null {
  return document.querySelector<HTMLElement>(".generating");
}

function foldButton(): HTMLButtonElement | null {
  return document.querySelector<HTMLButtonElement>(".tool-fold .fold-toggle");
}

function alertText(): string {
  return document.querySelector('.notice[role="alert"]')?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

function quietNotice(): string {
  return document.querySelector(".notice.quiet")?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

/* What a live region voices: its text, less what is aria-hidden. */
function spoken(node: Node): string {
  if (node instanceof Element && node.getAttribute("aria-hidden") === "true") return "";
  if (node.nodeType === Node.TEXT_NODE) return node.textContent ?? "";
  return [...node.childNodes].map(spoken).join("");
}

/* The transcript's drawn items in order, by kind. */
function drawnOrder(): string[] {
  return [...document.querySelector(".messages")!.children]
    .map((node) =>
      node.classList.contains("user-msg")
        ? "user"
        : node.classList.contains("tool-fold")
          ? "fold"
          : node.classList.contains("assistant-msg")
            ? "answer"
            : node.classList.contains("day-sep")
              ? "day"
              : "other",
    )
    .filter((kind) => kind !== "other");
}

function textarea(): HTMLTextAreaElement {
  const el = document.querySelector<HTMLTextAreaElement>(".composer textarea");
  if (el === null) throw new Error("no composer");
  return el;
}

let component: Record<string, unknown> | null = null;

function mountView(props: Record<string, unknown> = {}): void {
  component = mount(ChatView, {
    target: document.body,
    props: { id: "c1", onupdated: () => {}, ...props },
  });
}

function remount(): void {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
}

/* A send in a project chat that runs the scripted stream. */
async function startTurn(script: Array<StreamEvent | Gate>, after: ConversationDetail[], props: Record<string, unknown> = {}) {
  state.details = [detail({}), ...after];
  state.script = script;
  mountView({ pendingSend: QUESTION, ...props });
  await until(() => state.sendCalls.length === 1, "the send");
}

const realConfirm = globalThis.confirm;

beforeEach(() => {
  document.body.innerHTML = "";
  state.details = [];
  state.getCalls = 0;
  state.script = [];
  state.reattachCalls = 0;
  state.sendPromise = new Promise<unknown>(() => {});
  state.sendCalls = [];
  state.cancelCalls = 0;
  state.cancelHook = null;
  state.undoBodies = [];
  state.undoResult = { draft: null, attachment_ids: [], attachments: [] };
  state.undoFailure = null;
  state.fileChangesCalls = 0;
  state.fileChangesAnswer = { files: [] };
  state.fileChangesGate = null;
  state.availabilityCalls = 0;
  state.reattachError = null;
  files.changed = [];
  (saveDraft as unknown as Mock).mockClear();
  scoped.values = {};
  globalThis.confirm = () => true;
});

afterEach(() => {
  remount();
  globalThis.confirm = realConfirm;
});

describe("every event the stream lists", () => {
  const NOTICE = "This model can't use tools now; earlier file reads are sent to it as text.";
  const SAMPLES: Record<string, { before: StreamEvent[]; event: StreamEvent; shows: () => boolean }> = {
    reasoning: {
      before: [],
      event: { type: "reasoning", text: "pondering" },
      shows: () => document.querySelector(".live-turn .reasoning") !== null,
    },
    content: {
      before: [],
      event: { type: "content", text: "partial words" },
      shows: () => document.querySelector(".live-turn")?.textContent?.includes("partial words") === true,
    },
    notice: {
      before: [],
      event: { type: "notice", code: "tools_flattened", detail: NOTICE },
      shows: () => document.querySelector(".live-turn .turn-notice")?.textContent?.includes(NOTICE) === true,
    },
    step: {
      before: [],
      event: { type: "step", n: 1, limit: 20 },
      shows: () => indicator()?.textContent?.includes("1 of up to 20 steps") === true,
    },
    tool_call: {
      before: [],
      event: toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"),
      shows: () => liveChips().join() === "Reading notes/a.md …",
    },
    tool_result: {
      before: [toolCall(1, 0, "c1", "read_file", "Reading notes/a.md")],
      event: toolResult(1, "c1", "t1", READ_A),
      shows: () => liveChips().join() === READ_A,
    },
  };

  it("each one that is no terminal keeps the turn running and shows what it says", async () => {
    const listed = [...EVENT_TYPES].filter((type) => !TERMINAL_TYPES.has(type)).sort();
    /* A type listed without a sample here fails: it needs a branch, then a sample. */
    expect(Object.keys(SAMPLES).sort()).toEqual(listed);
    for (const [type, sample] of Object.entries(SAMPLES)) {
      const held = gate();
      await startTurn([...sample.before, sample.event, held, done()], [detail({ messages: storedTurn() })]);
      await until(sample.shows, `the ${type} event on screen`);
      await settle();
      expect(indicator(), type).not.toBeNull();
      expect(alertText(), type).toBe("");
      expect(quietNotice(), type).toBe("");
      expect(textarea().value, type).toBe("");
      held.release();
      await until(() => indicator() === null, `the ${type} turn to land`);
      remount();
      state.getCalls = 0;
      state.sendCalls = [];
    }
  });
});

describe("the live turn", () => {
  it("draws each step: its text, its calls as plain lines, then their results; the indicator counts steps", async () => {
    const g = [gate(), gate(), gate(), gate()];
    await startTurn(liveScript(g), [detail({ messages: storedTurn() })]);
    await until(() => liveChips().length === 2, "the first step's calls");
    /* Plain text: nothing to open while the reply runs. */
    expect(document.querySelector(".live-chips button, .live-chips [aria-expanded]")).toBeNull();
    expect(document.querySelector(".live-chips .tool-chip")).toBeNull();
    expect(liveChips()).toEqual(["Reading notes/a.md …", "Searching for “plumber” …"]);
    expect(document.querySelector(".live-turn")?.textContent).toContain("Looking at your notes.");
    expect(document.querySelectorAll(".live-chips bdi")).toHaveLength(2);
    expect(indicator()?.querySelector(".steps")).toBeNull();

    g[0].release();
    await until(() => indicator()?.textContent?.includes("1 of up to 20 steps") === true, "the first step counted");
    expect(liveChips()).toEqual([READ_A, SEARCH]);
    expect(indicator()?.getAttribute("role")).toBe("status");
    /* Chips stay silent: the indicator is the one voice. */
    expect(document.querySelector(".live-chips")?.closest('[role="status"], [aria-live]')).toBeNull();

    g[1].release();
    await until(() => indicator()?.textContent?.includes("2 of up to 20 steps") === true, "the second step counted");
    expect(liveChips()).toEqual([READ_A, SEARCH, READ_B]);
    /* Each step's chips in its own group. */
    expect([...document.querySelectorAll(".live-step")].map((step) => step.querySelectorAll(".live-chip").length)).toEqual([2, 1]);
    expect(indicator()?.querySelector(".steps")?.textContent).toBe("2 of up to 20 steps");
    expect(document.querySelector(".live-turn [style], .live-turn[style]")).toBeNull();

    g[2].release();
    await until(() => document.querySelector(".live-turn")?.textContent?.includes(ANSWER) === true, "the answer streaming");
    g[3].release();
    await until(() => indicator() === null, "done");
    await settle();
    /* Landed: the user bubble, one fold line, the answer — never a tool row as a bubble. */
    expect(foldButton()?.textContent?.replace(/\s+/g, " ").trim()).toBe("▸ 2 steps · read 2 files, 1 search");
    expect(document.querySelectorAll(".assistant-msg")).toHaveLength(1);
    expect(document.querySelector(".assistant-msg")?.getAttribute("data-message-id")).toBe("f1");
    expect(bodyText()).not.toContain("RESULT-ONE");
    expect(document.querySelectorAll(".tool-fold")).toHaveLength(1);
  });

  it("the step count has a voice of its own that only a step changes; the ticking time is in no voice", async () => {
    const called = gate();
    const held = gate();
    await startTurn(
      [toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"), called, toolResult(1, "c1", "t1", READ_A), { type: "step", n: 1, limit: 20 }, held, done()],
      [detail({ messages: storedTurn() })],
    );
    const voice = () => document.querySelector<HTMLElement>('.step-status[role="status"]');
    await until(() => liveChips().length === 1, "the call");
    /* There before the first step, so its first change is heard. */
    expect(voice()).not.toBeNull();
    expect(voice()!.textContent).toBe("");
    expect(voice()!.closest(".generating")).toBeNull();
    called.release();
    await until(() => voice()?.textContent === "1 of up to 20 steps", "the step voiced");
    expect(indicator()!.querySelector(".steps")?.getAttribute("aria-hidden")).toBe("true");
    const elapsed = () => indicator()!.querySelector(".elapsed")!;
    expect(elapsed().getAttribute("aria-hidden")).toBe("true");
    const before = elapsed().textContent;
    await until(() => elapsed().textContent !== before, "a tick", 2500);
    expect(voice()!.textContent).toBe("1 of up to 20 steps");
    for (const region of document.querySelectorAll('[role="status"]')) {
      expect(spoken(region)).not.toMatch(/\d:\d\d/);
    }
    held.release();
    await until(() => indicator() === null, "the turn to land");
    expect(voice()).toBeNull();
  });

  it("a live chip's long path may wrap at its folders, its text unchanged", async () => {
    const held = gate();
    await startTurn(
      [toolCall(1, 0, "c1", "read_file", "Reading Archive/2025/q1/notes.md"), held, done()],
      [detail({ messages: storedTurn() })],
    );
    await until(() => liveChips().length === 1, "the chip");
    const bdi = document.querySelector(".live-chip bdi")!;
    expect(bdi.textContent).toBe("Reading Archive/2025/q1/notes.md");
    expect(bdi.querySelectorAll("wbr")).toHaveLength(3);
    held.release();
    await until(() => indicator() === null, "the turn to land");
  });

  it("the wait line after a step: the continue wording, under the steps, cleared by the next event", async () => {
    const queued = gate();
    const pending = gate();
    const answering = gate();
    await startTurn(
      [
        { type: "notice", code: "queued", detail: "Waiting to send — another large message is going out first." },
        queued,
        toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"),
        toolResult(1, "c1", "t1", READ_A),
        { type: "step", n: 1, limit: 20 },
        { type: "notice", code: "queued", detail: "Waiting to continue — another large message is going out first." },
        pending,
        {
          type: "notice",
          code: "model_pending",
          detail: "Waiting for the model to start. This can take a while on a long conversation, or when it's handling other requests.",
          step: 2,
        },
        answering,
        { type: "content", text: ANSWER },
        done(),
      ],
      [detail({ messages: storedTurn() })],
    );
    /* Before any step: today's line, at the top of the reply. */
    await until(() => document.querySelector(".turn-notice.waiting") !== null, "the first wait line");
    const turn = () => document.querySelector(".live-turn")!;
    expect(turn().firstElementChild?.classList.contains("waiting")).toBe(true);
    expect(indicator()?.textContent).toContain("Waiting to send…");

    queued.release();
    await until(() => turn().querySelector(".turn-notice.waiting.below") !== null, "the wait line under the steps");
    const line = turn().querySelector(".turn-notice.waiting")!;
    expect(line.textContent).toBe("Waiting to continue — another large message is going out first.");
    expect(turn().lastElementChild).toBe(line);
    expect(line.compareDocumentPosition(turn().querySelector(".live-chips")!) & Node.DOCUMENT_POSITION_PRECEDING).toBeTruthy();
    expect(turn().querySelectorAll(".turn-notice.waiting")).toHaveLength(1);
    expect(indicator()?.textContent).toContain("Waiting to continue…");
    expect(indicator()?.getAttribute("aria-label")).toBe("Waiting to continue");
    expect(textarea().placeholder).toBe("Waiting to continue…");

    pending.release();
    await until(
      () => turn().querySelector(".turn-notice.waiting")?.textContent?.includes("to continue. This can take") === true,
      "the model wait, continuing",
    );
    expect(turn().querySelector(".turn-notice.waiting")?.textContent).toBe(
      "Waiting for the model to continue. This can take a while on a long conversation, or when it's handling other requests.",
    );
    expect(textarea().placeholder).toBe("Generating…");

    answering.release();
    await until(() => indicator() === null, "done");
    expect(document.querySelector(".turn-notice.waiting")).toBeNull();
  });

  it("a tool event clears the wait line like reply text does", async () => {
    const held = gate();
    await startTurn(
      [
        { type: "notice", code: "model_pending", detail: "Waiting for the model to start." },
        held,
        toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"),
        gate(),
      ],
      [detail({ messages: storedTurn() })],
    );
    await until(() => document.querySelector(".turn-notice.waiting") !== null, "the wait line");
    held.release();
    await until(() => liveChips().length === 1, "the call");
    expect(document.querySelector(".turn-notice.waiting")).toBeNull();
  });
});

describe("Streaming off", () => {
  it("a step shows whole when its results are stored; the answer at done", async () => {
    const buffered = { resolve: (_value: SendResult) => {} };
    state.sendPromise = new Promise<SendResult>((resolve) => (buffered.resolve = resolve));
    const called = gate();
    const answering = gate();
    const answered = gate();
    state.details = [detail({ composer_prefs: { streaming: false } }), detail({ messages: storedTurn() })];
    state.script = [
      { type: "reasoning", text: "let me look" },
      toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"),
      called,
      toolResult(1, "c1", "t1", READ_A),
      { type: "step", n: 1, limit: 20 },
      answering,
      { type: "content", text: "ANSWER-LIVE" },
      answered,
      done(),
    ];
    mountView({ pendingSend: QUESTION });
    await until(() => state.sendCalls.length === 1, "the buffered send");
    expect(state.sendCalls[0].opts.stream).toBe(false);
    await until(() => state.reattachCalls === 1, "the follower");
    await settle();
    /* Asked, not yet stored: nothing of the step shows. */
    expect(indicator()).not.toBeNull();
    expect(liveChips()).toEqual([]);
    expect(document.querySelector(".live-turn .reasoning")).toBeNull();

    called.release();
    await until(() => liveChips().length === 1, "the step at its results");
    expect(liveChips()).toEqual([READ_A]);
    expect(document.querySelector(".live-turn .reasoning")).not.toBeNull();
    expect(indicator()?.textContent).toContain("1 of up to 20 steps");

    answering.release();
    await settle();
    /* The answer's text waits for done. */
    expect(bodyText()).not.toContain("ANSWER-LIVE");
    answered.release();
    await until(() => foldButton() !== null, "the landed turn");
    const rows = storedTurn();
    buffered.resolve({
      user_message: rows[0],
      assistant_message: { ...rows[6], finish_reason: "stop" },
      notices: [],
      turn_id: "u1",
      step_messages: rows.slice(1, 6),
    });
    await until(() => indicator() === null, "the indicator to clear");
    expect(bodyText()).toContain(ANSWER);
  });

  it("the buffered answer carries the step rows: they fold like any stored turn", async () => {
    const rows = storedTurn();
    state.details = [detail({ composer_prefs: { streaming: false } })];
    state.script = [];
    state.sendPromise = Promise.resolve({
      user_message: rows[0],
      assistant_message: { ...rows[6], finish_reason: "stop" },
      notices: [],
      turn_id: "u1",
      step_messages: rows.slice(1, 6),
    });
    mountView({ pendingSend: QUESTION });
    await until(() => foldButton() !== null, "the fold");
    expect(foldButton()?.textContent).toContain("2 steps · read 2 files, 1 search");
    expect(document.querySelectorAll(".assistant-msg")).toHaveLength(1);
    expect(bodyText()).toContain(ANSWER);
    /* The fold stands above the answer, as in a stored turn. */
    expect(drawnOrder().filter((kind) => kind !== "day")).toEqual(["user", "fold", "answer"]);
  });

  /* A buffered send whose follower has shown a step, parked until the test
   * settles the JSON side; releasing `held` then ends the follower's stream
   * without a terminal, so the JSON answer is what lands. */
  async function bufferedStep(): Promise<{
    held: Gate;
    settle: { resolve: (value: unknown) => void; reject: (cause: unknown) => void };
  }> {
    const settleSend = { resolve: (_value: unknown) => {}, reject: (_cause: unknown) => {} };
    state.sendPromise = new Promise<unknown>((resolve, reject) => {
      settleSend.resolve = resolve;
      settleSend.reject = reject;
    });
    const held = gate();
    state.details = [detail({ composer_prefs: { streaming: false } }), detail({ messages: [] })];
    state.script = [
      { type: "reasoning", text: "let me look" },
      toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"),
      toolResult(1, "c1", "t1", READ_A),
      { type: "step", n: 1, limit: 20 },
      held,
    ];
    mountView({ pendingSend: QUESTION });
    await until(() => document.querySelector(".live-turn .reasoning .head") !== null, "the shown step");
    return { held, settle: settleSend };
  }

  it("focus in the live turn: the buffered answer lands its fold open, focus on the fold's button", async () => {
    const { held, settle: settleSend } = await bufferedStep();
    document.querySelector<HTMLButtonElement>(".live-turn .reasoning .head")!.focus();
    const rows = storedTurn();
    settleSend.resolve({
      user_message: rows[0],
      assistant_message: { ...rows[6], finish_reason: "stop" },
      notices: [],
      turn_id: "u1",
      step_messages: rows.slice(1, 6),
    });
    held.release();
    await until(() => foldButton() !== null, "the landed fold");
    expect(foldButton()!.getAttribute("aria-expanded")).toBe("true");
    await until(() => document.activeElement === foldButton(), "focus on the fold's button");
  });

  it("a buffered removal while focus was in the live turn hands focus to the composer", async () => {
    const { held, settle: settleSend } = await bufferedStep();
    document.querySelector<HTMLButtonElement>(".live-turn .reasoning .head")!.focus();
    const body = { error: "step_limit", detail: "Stopped at the step limit.", steps: 20, limit: 20, draft: QUESTION };
    settleSend.reject(new ApiError(422, body.detail, body));
    held.release();
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toContain(LIMIT_SENTENCE);
    await until(() => document.activeElement === textarea(), "focus in the composer");
    expect(textarea().value).toBe(QUESTION);
  });

  it("a buffered refusal at the step limit is the alert, with the message back", async () => {
    const body = { error: "step_limit", detail: "Stopped at the step limit.", steps: 20, limit: 20, draft: QUESTION };
    state.details = [detail({ composer_prefs: { streaming: false } })];
    state.script = [];
    state.sendPromise = Promise.reject(new ApiError(422, body.detail, body));
    mountView({ pendingSend: QUESTION });
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toContain(LIMIT_SENTENCE);
    expect(textarea().value).toBe(QUESTION);
    /* The model is fine: nothing re-probed beyond the open's own check. */
    await settle();
    expect(state.availabilityCalls).toBe(1);
  });

  it("a buffered refusal — a turn end or an upstream failure — leaves out the attachments it dropped and names them", async () => {
    const failures = [
      new ApiError(422, "Stopped at the step limit.", {
        error: "step_limit",
        detail: "Stopped at the step limit.",
        steps: 20,
        limit: 20,
        draft: QUESTION,
        dropped_attachments: DROPPED,
      }),
      new ApiError(502, "upstream rejected (500)", {
        error: "upstream_rejected",
        status: 500,
        code: null,
        detail: "upstream rejected (500)",
        draft: QUESTION,
        steps: 2,
        dropped_attachments: DROPPED,
      }),
    ];
    for (const failure of failures) {
      state.details = [detail({ composer_prefs: { streaming: false } })];
      state.script = [];
      state.sendPromise = Promise.reject(failure);
      mountView({ pendingSend: QUESTION, pendingAttachments: ["a1", "a2"] });
      await until(() => alertText() !== "", `the ${failure.status} alert`);
      expect(alertText(), String(failure.status)).toContain(DROPPED_SENTENCE);
      expect(document.querySelectorAll(".stubs.carried .stub"), String(failure.status)).toHaveLength(1);
      remount();
      state.getCalls = 0;
      state.sendCalls = [];
    }
  });

  it("a buffered Stop names its steps and the attachments it dropped", async () => {
    state.details = [detail({ composer_prefs: { streaming: false } }), detail({ messages: [] })];
    state.script = [];
    state.sendPromise = Promise.resolve({ cancelled: true, draft: QUESTION, steps: 3, dropped_attachments: DROPPED });
    mountView({ pendingSend: QUESTION, pendingAttachments: ["a1", "a2"] });
    await until(() => quietNotice() !== "", "the stop notice");
    expect(quietNotice()).toBe(`Stopped after 3 steps — your message is back in the composer. ${DROPPED_SENTENCE} ×`);
    expect(document.querySelectorAll(".stubs.carried .stub")).toHaveLength(1);
    expect(textarea().value).toBe(QUESTION);
  });
});

describe("a stored tool turn", () => {
  function mountStored(extra: Partial<ConversationDetail> = {}): void {
    state.details = [detail({ messages: storedTurn(), ...extra })];
    mountView();
  }

  it("is the user bubble, one collapsed fold line, and the answer; the fold opens to each step", async () => {
    mountStored();
    await until(() => foldButton() !== null, "the fold");
    expect(foldButton()!.getAttribute("aria-expanded")).toBe("false");
    const column = document.querySelector(".messages")!;
    const order = [...column.children].map((node) =>
      node.classList.contains("user-msg") ? "user" : node.classList.contains("tool-fold") ? "fold" : node.classList.contains("assistant-msg") ? "answer" : "other",
    );
    expect(order.filter((kind) => kind !== "other")).toEqual(["user", "fold", "answer"]);
    expect(document.querySelector(".tool-chip")).toBeNull();

    foldButton()!.click();
    await until(() => document.querySelectorAll(".tool-chip").length === 3, "the chips");
    expect(foldButton()!.getAttribute("aria-expanded")).toBe("true");
    expect([...document.querySelectorAll(".tool-chip bdi")].map((node) => node.textContent)).toEqual([READ_A, SEARCH, READ_B]);
    expect(document.querySelectorAll(".fold-step")).toHaveLength(2);
    expect(document.querySelector(".fold-step")?.textContent).toContain("Looking at your notes.");
    expect(document.querySelector(".fold-step .reasoning")).not.toBeNull();
    /* No row identity inside the fold (a tap there reveals no meta), no inline style. */
    expect(document.querySelector(".tool-fold[data-message-id], .tool-fold [data-message-id]")).toBeNull();
    expect(document.querySelector(".tool-fold[style], .tool-fold [style]")).toBeNull();
    /* The chip opens to the result as text. */
    document.querySelector<HTMLButtonElement>(".tool-chip .chip-head")!.click();
    await until(() => document.querySelector(".chip-body") !== null, "the chip's body");
    expect(document.querySelector(".chip-body")?.textContent).toContain("RESULT-ONE");
  });

  it("a file viewed as pictures: the fold counts it; its chip draws the pages only once opened, and routes in the app", async () => {
    const VIEWED = "Viewed docs/report.pdf, pages 5–6 of 200";
    const onnavigate = vi.fn();
    const pictures = [
      {
        id: "d1",
        kind: "document" as const,
        filename: "docs/report.pdf",
        mime: "application/pdf",
        size: 9,
        source_id: null,
        page: null,
        origin: "tool" as const,
        page_total: 200,
        project: { project_id: "p1", file_id: "f1", number: 2, latest: 3, newer: true },
      },
      ...[5, 6].map((n) => ({
        id: `pg${n}`,
        kind: "image" as const,
        filename: `report.pdf p${n}`,
        mime: "image/png",
        size: 1,
        source_id: "d1",
        page: n,
        origin: "tool" as const,
      })),
    ];
    state.details = [
      detail({
        messages: [
          message({ id: "u1", role: "user", content: QUESTION, turn_id: "u1" }),
          message({
            id: "s1",
            role: "assistant",
            turn_id: "u1",
            tool_calls: [{ id: "c1", name: "view_file", arguments: '{"path":"docs/report.pdf","pages":"5-6"}' }],
          }),
          { ...toolRow("t1", "c1", "view_file", VIEWED, "docs/report.pdf, version 2, pages 5–6 of 200"), attachments: pictures },
          message({ id: "f1", role: "assistant", content: ANSWER, turn_id: "u1" }),
        ],
      }),
    ];
    mountView({ onnavigate });
    await until(() => foldButton() !== null, "the fold");
    expect(foldButton()!.querySelector("span:not(.arrow)")?.textContent).toBe("1 step · viewed 1 file");
    foldButton()!.click();
    await until(() => document.querySelector(".tool-chip") !== null, "the chip");
    expect(document.querySelector(".tool-chip bdi")?.textContent).toBe(VIEWED);
    expect(document.querySelector(".tool-fold img")).toBeNull();
    document.querySelector<HTMLButtonElement>(".tool-chip .chip-head")!.click();
    await until(() => document.querySelector(".chip-pictures") !== null, "the pictures");
    expect([...document.querySelectorAll(".chip-pictures img")].map((img) => img.getAttribute("src"))).toEqual([
      "/api/attachments/pg5",
      "/api/attachments/pg6",
    ]);
    expect(document.querySelector(".chip-pictures .document button.chip")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "report.pdf · pages 5–6 of 200",
    );
    const link = document.querySelector<HTMLAnchorElement>(".chip-pictures .caption a")!;
    link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(onnavigate).toHaveBeenCalledWith({ kind: "project", id: "p1", file: "f1" });
  });

  it("Undo takes the whole turn: offered on the answer, naming the user row and the answer", async () => {
    state.undoResult = { draft: QUESTION, attachment_ids: [], attachments: [] };
    state.details = [detail({ messages: storedTurn() }), detail({ messages: [] })];
    mountView();
    await until(() => document.querySelector("button.tool.undo") !== null, "Undo");
    const buttons = [...document.querySelectorAll("button.tool.undo")];
    expect(buttons).toHaveLength(1);
    expect(buttons[0].closest("[data-message-id]")?.getAttribute("data-message-id")).toBe("f1");
    (buttons[0] as HTMLButtonElement).focus();
    (buttons[0] as HTMLButtonElement).click();
    await until(() => state.undoBodies.length === 1, "the undo request");
    expect(state.undoBodies).toEqual([{ user_id: "u1", reply_id: "f1" }]);
    await until(() => textarea().value === QUESTION, "the message back");
    /* The button went with the turn: focus goes where the message is. */
    await until(() => document.activeElement === textarea(), "focus in the composer");
    expect(document.querySelector("button.tool.undo")).toBeNull();
  });

  it("a turn that ended on a step offers Undo right after its fold, naming its last row", async () => {
    state.undoResult = { draft: QUESTION, attachment_ids: [], attachments: [] };
    state.details = [detail({ messages: storedTurn().slice(0, 6) }), detail({ messages: [] })];
    mountView();
    await until(() => foldButton() !== null, "the fold");
    const buttons = [...document.querySelectorAll<HTMLButtonElement>("button.tool.undo")];
    expect(buttons).toHaveLength(1);
    expect(buttons[0].closest(".msg-tools")?.previousElementSibling?.classList.contains("tool-fold")).toBe(true);
    buttons[0].click();
    await until(() => state.undoBodies.length === 1, "the undo request");
    expect(state.undoBodies).toEqual([{ user_id: "u1", reply_id: "t3" }]);
  });

  it("a fold whose steps start a new day gets the day's separator; the answer under it does not", async () => {
    const at = (rows: Message[], days: string[]) =>
      rows.map((row, index) => ({ ...row, created_at: `2026-09-${days[index]}T12:00:00Z` }));
    /* The steps and the answer a day after the message. */
    mountStored({ messages: at(storedTurn(), ["26", "28", "28", "28", "28", "28", "28"]) });
    await until(() => foldButton() !== null, "the fold");
    expect(drawnOrder()).toEqual(["day", "user", "day", "fold", "answer"]);
    remount();
    state.getCalls = 0;
    /* A fold that crosses midnight stands under its first step's day; the answer gets its own. */
    mountStored({ messages: at(storedTurn(), ["26", "26", "28", "28", "28", "28", "28"]) });
    await until(() => foldButton() !== null, "the fold");
    expect(drawnOrder()).toEqual(["day", "user", "fold", "day", "answer"]);
    remount();
    state.getCalls = 0;
    /* Control: one day, one separator. */
    mountStored();
    await until(() => foldButton() !== null, "the fold");
    expect(drawnOrder()).toEqual(["day", "user", "fold", "answer"]);
  });

  it("Undo names the attachments it could not return, one sentence each, and leaves them out", async () => {
    state.details = [detail({ messages: storedTurn() }), detail({ messages: [] })];
    const chip = (id: string, filename: string) => ({
      id,
      kind: "text" as const,
      filename,
      mime: "text/plain",
      size: 6,
      source_id: null,
      page: null,
      token_estimate: 2,
      context_length: 131072,
    });
    state.undoResult = {
      draft: QUESTION,
      attachment_ids: ["a3"],
      attachments: [chip("a1", "notes/a.md"), chip("a3", "keep.md")],
      dropped: [
        { id: "a1", filename: "notes/a.md", why: "file_deleted" },
        { id: "a2", filename: "b.md", why: "version_deleted" },
      ],
    };
    mountView();
    await until(() => document.querySelector("button.tool.undo") !== null, "Undo");
    document.querySelector<HTMLButtonElement>("button.tool.undo")!.click();
    await until(() => quietNotice().includes("Undone"), "the notice");
    expect(quietNotice()).toContain(
      "“a.md” was deleted from the project, so it's no longer attached. The version of “b.md” you attached was deleted, so it's no longer attached. Attach the current one from project files.",
    );
    const chips = [...document.querySelectorAll(".composer .chip")].map((node) => node.textContent ?? "");
    expect(chips.some((text) => text.includes("keep.md"))).toBe(true);
    expect(chips.some((text) => text.includes("a.md") && !text.includes("keep"))).toBe(false);
  });

  it("the composer says once which way the chat's tools changed, until dismissed", async () => {
    mountStored({ tools_changed: "gained" });
    await until(() => document.querySelector(".notice.tools-changed") !== null, "the notice");
    expect(document.querySelector(".notice.tools-changed")?.textContent).toContain(
      "This chat can now read the project's files. Your next reply will take longer: the model re-reads the whole conversation once.",
    );
    document.querySelector<HTMLButtonElement>(".notice.tools-changed .dismiss")!.click();
    await until(() => document.querySelector(".notice.tools-changed") === null, "dismissed");
    /* Gained with the write tools among them: it says so. */
    remount();
    state.getCalls = 0;
    const tool = (name: string) => ({ type: "function" as const, function: { name, description: "d", parameters: {} } });
    mountStored({ tools_changed: "gained", tools: [tool("read_file"), tool("write_file")] });
    await until(() => document.querySelector(".notice.tools-changed") !== null, "the writes notice");
    expect(document.querySelector(".notice.tools-changed")?.textContent).toContain(
      "This chat can now read and change the project's files. Your next reply will take longer",
    );
    remount();
    state.getCalls = 0;
    mountStored({ tools_changed: "lost" });
    await until(() => document.querySelector(".notice.tools-changed") !== null, "the lost notice");
    expect(document.querySelector(".notice.tools-changed")?.textContent).toContain(
      "This chat's model can no longer read the project's files; what it read before is sent to it as text.",
    );
    remount();
    state.getCalls = 0;
    mountStored({ tools_changed: "changed" });
    await until(() => document.querySelector(".notice.tools-changed") !== null, "the changed notice");
    expect(document.querySelector(".notice.tools-changed")?.textContent).toContain(
      "This chat's tools changed (an update or a setting).",
    );
    /* Control: nothing changed, nothing said. */
    remount();
    state.getCalls = 0;
    mountStored();
    await until(() => foldButton() !== null, "the fold");
    expect(document.querySelector(".notice.tools-changed")).toBeNull();
  });
});

describe("landing", () => {
  it("a reader following the reply with focus elsewhere gets the fold collapsed", async () => {
    const g = [gate(), gate(), gate(), gate()];
    await startTurn(liveScript(g), [detail({ messages: storedTurn() })]);
    for (const item of g) item.release();
    await until(() => foldButton() !== null, "the landed fold");
    expect(foldButton()!.getAttribute("aria-expanded")).toBe("false");
  });

  it("a reader who scrolled up keeps it open", async () => {
    const g = [gate(), gate(), gate(), gate()];
    await startTurn(liveScript(g), [detail({ messages: storedTurn() })]);
    await until(() => liveChips().length === 2, "the live turn");
    const el = document.querySelector<HTMLElement>(".scroll")!;
    Object.defineProperty(el, "scrollHeight", { configurable: true, get: () => 2000 });
    Object.defineProperty(el, "clientHeight", { configurable: true, get: () => 600 });
    el.dispatchEvent(new WheelEvent("wheel", { deltaY: -10, bubbles: true }));
    for (const item of g) item.release();
    await until(() => foldButton() !== null, "the landed fold");
    expect(foldButton()!.getAttribute("aria-expanded")).toBe("true");
  });

  it("a missed terminal: the refetched turn lands its fold open for a reader who scrolled up", async () => {
    const held = gate();
    await startTurn(
      [
        { type: "content", text: "Looking at your notes." },
        toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"),
        toolResult(1, "c1", "t1", READ_A),
        { type: "step", n: 1, limit: 20 },
        held,
      ],
      [detail({ messages: storedTurn() })],
    );
    await until(() => liveChips().length === 1, "the live turn");
    const el = document.querySelector<HTMLElement>(".scroll")!;
    Object.defineProperty(el, "scrollHeight", { configurable: true, get: () => 2000 });
    Object.defineProperty(el, "clientHeight", { configurable: true, get: () => 600 });
    el.dispatchEvent(new WheelEvent("wheel", { deltaY: -10, bubbles: true }));
    /* The connection closes without a terminal, and the reply has ended by the reattach. */
    state.reattachError = new ApiError(404, "nothing generating");
    held.release();
    await until(() => foldButton() !== null, "the refetched turn");
    expect(state.reattachCalls).toBe(1);
    expect(foldButton()!.getAttribute("aria-expanded")).toBe("true");
  });

  it("a live step's reasoning strip opened while it ran is still open on its step in the fold", async () => {
    const g = [gate(), gate(), gate(), gate()];
    await startTurn(liveScript(g), [detail({ messages: storedTurn() })]);
    await until(() => document.querySelector(".live-turn .reasoning .head") !== null, "the live strip");
    document.querySelector<HTMLButtonElement>(".live-turn .reasoning .head")!.click();
    await until(
      () => document.querySelector(".live-turn .reasoning .head")?.getAttribute("aria-expanded") === "true",
      "the strip open",
    );
    for (const item of g) item.release();
    await until(() => foldButton() !== null, "the landed fold");
    foldButton()!.click();
    await until(() => document.querySelector(".fold-step .reasoning .head") !== null, "the step's strip");
    expect(document.querySelector(".fold-step .reasoning .head")!.getAttribute("aria-expanded")).toBe("true");
  });

  it("focus inside the live turn: the fold lands open and focus goes to its button", async () => {
    const g = [gate(), gate(), gate(), gate()];
    await startTurn(liveScript(g), [detail({ messages: storedTurn() })]);
    await until(() => document.querySelector(".live-turn .reasoning .head") !== null, "the live strip");
    document.querySelector<HTMLButtonElement>(".live-turn .reasoning .head")!.focus();
    expect(document.activeElement?.closest(".live-turn")).not.toBeNull();
    const focusSpy = vi.spyOn(HTMLElement.prototype, "focus");
    for (const item of g) item.release();
    await until(() => foldButton() !== null, "the landed fold");
    await until(() => document.activeElement === foldButton(), "focus on the fold's button");
    expect(foldButton()!.getAttribute("aria-expanded")).toBe("true");
    // The reader may be scrolled away from the fold: moving focus must not scroll to it.
    const calls = focusSpy.mock.calls.filter((_, i) => focusSpy.mock.contexts[i] === foldButton());
    expect(calls).toEqual([[{ preventScroll: true }]]);
    focusSpy.mockRestore();
  });
});

describe("an early end", () => {
  it("the step limit: nothing kept, the alert says why, the message is back and focused", async () => {
    const g = [gate(), gate(), gate(), gate()];
    await startTurn(liveScript(g, limitError()), [detail({ messages: [] })]);
    await until(() => document.querySelector(".live-turn .reasoning .head") !== null, "the live strip");
    document.querySelector<HTMLButtonElement>(".live-turn .reasoning .head")!.focus();
    for (const item of g) item.release();
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toBe(`${LIMIT_SENTENCE} ×`);
    expect(document.querySelector(".limit-link")).toBeNull();
    expect(document.querySelector(".live-turn")).toBeNull();
    await until(() => document.activeElement === textarea(), "focus in the composer");
    expect(textarea().value).toBe(QUESTION);
  });

  it("no turn end re-probes the model: it is fine", async () => {
    const ends: StreamEvent[] = [
      limitError(),
      { type: "error", error: "loop_guard", status: null, code: null, detail: "x", draft: QUESTION, steps: 2 },
      { type: "error", error: "out_of_room", status: null, code: null, detail: "x", draft: QUESTION, steps: 2 },
      { type: "error", error: "tool_call_cut_off", status: null, code: null, detail: "x", draft: QUESTION, steps: 2 },
    ];
    for (const end of ends) {
      const code = (end as { error: string }).error;
      await startTurn([toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"), end], [detail({ messages: [] })]);
      await until(() => alertText() !== "" || document.querySelector(".notice.overflow") !== null, `the ${code} notice`);
      await settle();
      /* The open's own check, and nothing since. */
      expect(state.availabilityCalls, code).toBe(1);
      remount();
      state.getCalls = 0;
      state.sendCalls = [];
      state.availabilityCalls = 0;
    }
  });

  it("a stream error — a turn end or an upstream failure — leaves out the attachments it dropped and names them", async () => {
    const ends: StreamEvent[] = [
      { ...(limitError() as Extract<StreamEvent, { type: "error" }>), dropped_attachments: DROPPED },
      {
        type: "error",
        error: "upstream_unreachable",
        status: null,
        code: null,
        detail: "endpoint unreachable",
        draft: QUESTION,
        steps: 2,
        dropped_attachments: DROPPED,
      },
    ];
    for (const end of ends) {
      const code = (end as { error: string }).error;
      await startTurn([toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"), end], [detail({ messages: [] })], {
        pendingAttachments: ["a1", "a2"],
      });
      await until(() => alertText() !== "", `the ${code} alert`);
      expect(alertText(), code).toContain(DROPPED_SENTENCE);
      /* The one left rides the next send; the dropped one is gone. */
      expect(document.querySelectorAll(".stubs.carried .stub"), code).toHaveLength(1);
      expect(textarea().value, code).toBe(QUESTION);
      remount();
      state.getCalls = 0;
      state.sendCalls = [];
    }
  });

  it("a Stop landing while focus is in the live turn hands focus to the composer", async () => {
    const held = gate();
    await startTurn(
      [
        { type: "reasoning", text: "let me look" },
        toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"),
        held,
        { type: "cancelled", draft: QUESTION, steps: 1 },
      ],
      [detail({ messages: [] })],
    );
    await until(() => document.querySelector(".live-turn .reasoning .head") !== null, "the live strip");
    document.querySelector<HTMLButtonElement>(".live-turn .reasoning .head")!.focus();
    held.release();
    await until(() => quietNotice() !== "", "the stop notice");
    expect(quietNotice()).toBe("Stopped after 1 step — your message is back in the composer. ×");
    await until(() => document.activeElement === textarea(), "focus in the composer");
    expect(textarea().value).toBe(QUESTION);
  });

  it("admins get the way to the limit, in the app", async () => {
    const onnavigate = vi.fn();
    await startTurn([limitError()], [detail({ messages: [] })], { isAdmin: true, onnavigate });
    await until(() => document.querySelector(".limit-link") !== null, "the admin link");
    const link = document.querySelector<HTMLAnchorElement>(".limit-link")!;
    expect(link.textContent).toBe("An admin can raise the limit in Admin › Project chats.");
    expect(link.getAttribute("href")).toBe("/admin");
    link.click();
    expect(onnavigate).toHaveBeenCalledWith({ kind: "admin" });
  });

  it("the loop guard and a cut-off call are the alert too; no focus moves when it was elsewhere", async () => {
    await startTurn(
      [{ type: "error", error: "loop_guard", status: null, code: null, detail: "x", draft: QUESTION, steps: 2 }],
      [detail({ messages: [] })],
    );
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toContain("Stopped: the model repeated the same file call 3 times.");
    await settle();
    expect(document.activeElement).not.toBe(textarea());
    remount();
    state.getCalls = 0;
    state.sendCalls = [];
    await startTurn(
      [{ type: "error", error: "tool_call_cut_off", status: null, code: null, detail: "x", draft: QUESTION, steps: 2 }],
      [detail({ messages: [] })],
    );
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toContain("Stopped: a tool call was cut off at the output cap after 2 steps.");
  });

  it("a step-limit end the server puts down to refused writes names the rule: streamed, and buffered; a loop-guard end never does", async () => {
    await startTurn(
      [
        toolCall(1, 0, "c1", "write_file", "Writing notes/plan.md"),
        toolResult(1, "c1", "t1", "Proposed: not changed until you apply it", false),
        { type: "error", error: "step_limit", status: null, code: null, detail: "x", draft: QUESTION, steps: 20, limit: 20, relayed_refusals: 3 },
      ],
      [detail({ messages: [] })],
    );
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toBe(
      "Stopped: the reply was still using tools after 20 steps, the most allowed; it kept trying to change files, which replies in this chat can only propose. Nothing was kept — your message is back in the composer. ×",
    );
    expect(textarea().value).toBe(QUESTION);
    remount();
    state.getCalls = 0;
    state.sendCalls = [];
    await startTurn(
      [
        toolCall(1, 0, "c1", "write_file", "Writing notes/plan.md"),
        toolResult(1, "c1", "t1", "Proposed: not changed until you apply it", false),
        { type: "error", error: "loop_guard", status: null, code: null, detail: "x", draft: QUESTION, steps: 4, repeated: "list_chats", relayed_refusals: 1 },
      ],
      [detail({ messages: [] })],
    );
    await until(() => alertText() !== "", "the loop-guard alert");
    expect(alertText()).toBe(
      "Stopped: the model listed the chats 3 times. Nothing was kept — your message is back in the composer; try rephrasing. ×",
    );
    expect(textarea().value).toBe(QUESTION);
    remount();
    state.getCalls = 0;
    state.sendCalls = [];
    state.details = [detail({ composer_prefs: { streaming: false } }), detail({ messages: [] })];
    state.script = [];
    const body = { error: "step_limit", detail: "x", steps: 20, limit: 20, draft: QUESTION, relayed_refusals: 1 };
    state.sendPromise = Promise.reject(new ApiError(422, body.detail, body));
    mountView({ pendingSend: QUESTION });
    await until(() => alertText() !== "", "the buffered alert");
    expect(alertText()).toContain(
      "Stopped: the reply was still using tools after 20 steps, the most allowed; it tried to change a file, which replies in this chat can only propose.",
    );
    expect(alertText()).not.toContain("Try asking for less at once.");
  });

  it("an end after the reply ran out of pictures names the limit, never a repeated call", async () => {
    await startTurn(
      [{ type: "error", error: "loop_guard", status: null, code: null, detail: "x", draft: QUESTION, steps: 3, pictures_exhausted: "reply_limit" }],
      [detail({ messages: [] })],
    );
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toContain(
      "Stopped after 3 steps: the model kept asking to see pictures after this reply had shown the most pictures one reply may.",
    );
    expect(alertText()).not.toContain("one send can carry");
    expect(alertText()).not.toContain("repeated the same file call");
    expect(textarea().value).toBe(QUESTION);
    remount();
    state.getCalls = 0;
    state.sendCalls = [];
    await startTurn(
      [{ type: "error", error: "loop_guard", status: null, code: null, detail: "x", draft: QUESTION, steps: 3, pictures_exhausted: "byte_room" }],
      [detail({ messages: [] })],
    );
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toContain(
      "Stopped after 3 steps: the model kept asking to see pictures after this reply had shown as many as one send can carry.",
    );
  });

  it("out of room goes through the overflow notice, offering Compact only when it can run", async () => {
    const room = { type: "error" as const, error: "out_of_room", status: null, code: null, detail: "x", draft: QUESTION, steps: 7 };
    await startTurn([room], [detail({ messages: [], compact: { kept_exchanges: null, cutoff_id: null, blocked: "too_short" } })]);
    await until(() => document.querySelector(".notice.overflow") !== null, "the overflow notice");
    const text = () => document.querySelector(".notice.overflow span")?.textContent ?? "";
    expect(text()).toBe(
      "Ran out of room after 7 steps: what it read didn't fit in this chat. Nothing was kept — your message is back in the composer. Ask about a smaller part (one folder, or part of a file).",
    );
    expect(document.querySelector(".notice.overflow button.act")).not.toBeNull();
    remount();
    state.getCalls = 0;
    state.sendCalls = [];
    await startTurn([room], [detail({ messages: [], compact: { kept_exchanges: 2, cutoff_id: "m2", blocked: null } })]);
    await until(() => document.querySelector(".notice.overflow") !== null, "the overflow notice");
    expect(text()).toContain("Ask about a smaller part (one folder, or part of a file), or Compact and send again.");
  });

  it("Stop names the steps taken; the notice stays quiet", async () => {
    await startTurn(
      [toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"), { type: "cancelled", draft: QUESTION, steps: 3 }],
      [detail({ messages: [] })],
    );
    await until(() => quietNotice() !== "", "the stop notice");
    expect(quietNotice()).toBe("Stopped after 3 steps — your message is back in the composer. ×");
    expect(alertText()).toBe("");
  });

  it("a removal that lands while the Stop question is open words the removal, never Undo", async () => {
    const held = gate();
    await startTurn(
      [toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"), held, limitError()],
      [detail({ messages: [] })],
    );
    await until(() => document.querySelector("button.send.cancel") !== null, "Stop");
    globalThis.confirm = () => {
      held.release(); // the removal arrives while the dialog blocks the page
      return true;
    };
    document.querySelector<HTMLButtonElement>("button.send.cancel")!.click();
    await until(() => alertText() !== "", "the removal's notice");
    await settle();
    expect(alertText()).toContain(LIMIT_SENTENCE);
    expect(bodyText()).not.toContain(FINISHED);
    expect(state.cancelCalls).toBe(0);
  });

  it("a removal after a Stop that was refused: still the removal's notice", async () => {
    const held = gate();
    await startTurn(
      [toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"), held, limitError()],
      [detail({ messages: [] })],
    );
    state.cancelHook = async () => {
      held.release();
      await until(() => alertText() !== "", "the terminal to land");
      throw new ApiError(409, { error: "nothing_to_cancel" });
    };
    await until(() => document.querySelector("button.send.cancel") !== null, "Stop");
    document.querySelector<HTMLButtonElement>("button.send.cancel")!.click();
    await until(() => alertText() !== "", "the removal's notice");
    await settle();
    expect(alertText()).toContain(LIMIT_SENTENCE);
    expect(bodyText()).not.toContain(FINISHED);
  });

  it("attachments a Stop could not return are dropped and named", async () => {
    await startTurn(
      [
        toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"),
        {
          type: "cancelled",
          draft: QUESTION,
          steps: 1,
          dropped_attachments: [{ id: "a1", filename: "notes/a.md", why: "version_deleted" }],
        },
      ],
      [detail({ messages: [] })],
      { pendingAttachments: ["a1", "a2"] },
    );
    await until(() => quietNotice() !== "", "the stop notice");
    expect(quietNotice()).toContain(
      "Stopped after 1 step — your message is back in the composer. The version of “a.md” you attached was deleted, so it's no longer attached. Attach the current one from project files.",
    );
    /* The one left rides the next send; the dropped one is gone. */
    expect(document.querySelectorAll(".stubs.carried .stub")).toHaveLength(1);
  });

  it("Project Mode turned off mid-turn: kept in this browser and reported like a refused request", async () => {
    let told = 0;
    const stop = onProjectModeOff(() => (told += 1));
    try {
      await startTurn(
        [
          toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"),
          toolResult(1, "c1", "t1", READ_A),
          { type: "step", n: 1, limit: 20 },
          { type: "error", error: "project_mode_off", status: 403, code: null, detail: "Project Mode is turned off.", draft: QUESTION, steps: 1 },
        ],
        [detail({ messages: [] })],
      );
      await until(() => told === 1, "the shell told");
      await until(() => scoped.values["bungalow.unsent.c1"] !== undefined, "the message kept");
      expect(JSON.parse(scoped.values["bungalow.unsent.c1"]).text).toBe(QUESTION);
      expect(alertText()).toContain("Stopped after 1 step: Project Mode was turned off.");
    } finally {
      stop();
    }
  });
});

describe("a replayed turn", () => {
  it("a step the detail already holds is drawn once, live", async () => {
    const held = gate();
    const rows = storedTurn();
    state.details = [
      detail({ generating: true, generating_since: "2026-09-28T00:00:00Z", messages: rows.slice(0, 4) }),
      detail({ messages: rows }),
    ];
    state.script = [
      { type: "content", text: "Looking at your notes." },
      toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"),
      toolCall(1, 1, "c2", "search_files", "Searching for “plumber”"),
      toolResult(1, "c1", "t1", READ_A),
      toolResult(1, "c2", "t2", SEARCH),
      { type: "step", n: 1, limit: 20 },
      held,
      done(),
    ];
    mountView();
    await until(() => liveChips().length === 2, "the replayed step");
    await settle();
    expect(document.querySelector(".tool-fold")).toBeNull();
    expect(bodyText().split(READ_A)).toHaveLength(2);
    held.release();
    await until(() => foldButton() !== null, "the landed turn");
    expect(document.querySelectorAll(".tool-fold")).toHaveLength(1);
  });
});

describe("a call id an earlier turn used too", () => {
  const NEXT = "and the electrician?";
  const READ_C = "Read notes/c.md, lines 1-9 of 9";
  const OLD_FOLD = "▸ 2 steps · read 2 files, 1 search";

  /* A second turn whose one call reuses the first turn's id "c1". */
  function secondTurn(): Message[] {
    return [
      message({ id: "u2", role: "user", content: NEXT, turn_id: "u2" }),
      message({ id: "s9", role: "assistant", turn_id: "u2", tool_calls: [{ id: "c1", name: "read_file", arguments: '{"path":"notes/c.md"}' }] }),
      { ...toolRow("t9", "c1", "read_file", READ_C, "RESULT-NINE"), turn_id: "u2" },
      message({ id: "f2", role: "assistant", content: "Thursday.", turn_id: "u2" }),
    ];
  }

  function script(held: Gate): StreamEvent[] | Array<StreamEvent | Gate> {
    return [
      toolCall(1, 0, "c1", "read_file", "Reading notes/c.md"),
      toolResult(1, "c1", "t9", READ_C),
      { type: "step", n: 1, limit: 20 },
      held,
      { ...(done() as Extract<StreamEvent, { type: "done" }>), content: "Thursday.", turn_id: "u2", steps: 1 },
    ];
  }

  function foldLabels(): string[] {
    return [...document.querySelectorAll(".tool-fold .fold-toggle")].map((node) => node.textContent?.replace(/\s+/g, " ").trim() ?? "");
  }

  it("a new send's live turn leaves the earlier turn's fold whole", async () => {
    const held = gate();
    state.details = [detail({ messages: storedTurn() }), detail({ messages: [...storedTurn(), ...secondTurn()] })];
    state.script = script(held);
    mountView({ pendingSend: NEXT });
    await until(() => liveChips().join() === READ_C, "the new turn's step");
    await settle();
    expect(foldLabels()).toEqual([OLD_FOLD]);
    foldButton()!.click();
    await until(() => document.querySelectorAll(".tool-fold .tool-chip").length === 3, "the earlier turn's chips");
    expect(document.querySelector(".tool-fold .fold-step")?.textContent).toContain("Looking at your notes.");
    held.release();
    await until(() => indicator() === null, "the new turn landed");
    expect(foldLabels()).toEqual([OLD_FOLD.replace("▸", "▾"), "▸ 1 step · read 1 file"]);
  });

  it("attached mid-turn: the running turn's stored step is drawn once, live; the earlier fold stays whole", async () => {
    const held = gate();
    const rows = [...storedTurn(), ...secondTurn()];
    state.details = [
      detail({ generating: true, generating_since: "2026-09-28T00:00:00Z", messages: rows.slice(0, 10) }),
      detail({ messages: rows }),
    ];
    state.script = script(held);
    mountView();
    await until(() => liveChips().join() === READ_C, "the replayed step");
    await settle();
    expect(foldLabels()).toEqual([OLD_FOLD]);
    expect(bodyText().split(READ_C)).toHaveLength(2);
    held.release();
    await until(() => indicator() === null, "the turn landed");
    expect(foldLabels()).toEqual([OLD_FOLD, "▸ 1 step · read 1 file"]);
  });
});

describe("the system prompt and tools button", () => {
  const TOOLS = [
    {
      type: "function" as const,
      function: {
        name: "read_file",
        description: "Read lines from a text file in this project.",
        parameters: { properties: { path: { type: "string" } }, required: ["path"], type: "object" },
      },
    },
  ];

  function button(): HTMLButtonElement | null {
    return document.querySelector<HTMLButtonElement>(".chat-head .sys-prompt");
  }

  function viewer(): HTMLDialogElement | null {
    return document.querySelector<HTMLDialogElement>("dialog.system-prompt");
  }

  async function mountDetail(extra: Partial<ConversationDetail>): Promise<void> {
    state.details = [detail(extra)];
    mountView();
    await until(() => document.querySelector(".composer textarea") !== null, "the chat");
  }

  it("a project chat with tools and no prompt of its own still has it, and it shows the tools", async () => {
    await mountDetail({ tools: TOOLS });
    expect(button()?.textContent?.trim()).toBe("System prompt and tools");
    expect(button()?.title).toBe("View the system prompt and tools");
    button()!.click();
    await until(() => viewer() !== null, "the viewer");
    expect(document.getElementById("system-prompt-title")?.textContent).toBe("System prompt and tools");
    expect(viewer()!.textContent).toContain("This chat sends no system prompt of its own.");
    expect(viewer()!.querySelector("pre.tools")?.textContent).toBe(JSON.stringify(TOOLS, null, 2));
  });

  it("a project chat whose model has no tools says so there; earlier reads go as text", async () => {
    await mountDetail({ messages: storedTurn(), tools: null });
    expect(button()?.textContent?.trim()).toBe("System prompt and tools");
    button()!.click();
    await until(() => viewer() !== null, "the viewer");
    expect(viewer()!.querySelector("pre.tools")).toBeNull();
    expect(viewer()!.textContent?.replace(/\s+/g, " ")).toContain(
      "None. This chat's model isn't set up for tool calls, so it can't read the project's files on its own — attach them instead. Earlier file reads are sent to it as text.",
    );
  });

  it("a named prompt with tools: the label names both, the prompt byte-for-byte above the tools", async () => {
    const prompt = "Be brief.\n\n  Keep this indent.";
    await mountDetail({ system_prompt: prompt, system_prompt_name: "Garden helper", tools: TOOLS });
    expect(button()?.textContent?.trim()).toBe("System prompt — Garden helper, and tools");
    button()!.click();
    await until(() => viewer() !== null, "the viewer");
    expect(viewer()!.querySelector("pre.body")?.textContent).toBe(prompt);
    expect([...viewer()!.querySelectorAll("h3")].map((h) => h.textContent)).toEqual(["This chat's prompt", "Tools"]);
  });

  it("a Simple chat is as before: no button without a prompt, today's label with one (control)", async () => {
    await mountDetail({ project_id: null, project_number: null, tools: null });
    expect(button()).toBeNull();
    remount();
    state.getCalls = 0;
    await mountDetail({ project_id: null, project_number: null, system_prompt: "Be brief.", system_prompt_name: "Terse" });
    expect(button()?.textContent?.trim()).toBe("System prompt — Terse");
    expect(button()?.title).toBe("View the system prompt");
    button()!.click();
    await until(() => viewer() !== null, "the viewer");
    expect(viewer()!.querySelector("h3")).toBeNull();
    expect(viewer()!.textContent).not.toContain("Tools");
  });
});

describe("a change in the chat's tools", () => {
  it("the composer's notice goes once the next reply has landed with the new tools", async () => {
    const held = gate();
    state.details = [
      detail({ tools_changed: "lost" }),
      detail({ messages: storedTurn(), tools_changed: null }),
    ];
    state.script = [{ type: "content", text: ANSWER }, held, done()];
    mountView({ pendingSend: QUESTION });
    await until(() => document.querySelector(".notice.tools-changed") !== null, "the lost notice");
    held.release();
    await until(() => indicator() === null, "the reply to land");
    await until(() => document.querySelector(".notice.tools-changed") === null, "the notice gone");
  });

  it("the first reply after the model lost its tools says, above that reply, that earlier reads went as text", async () => {
    const NOTICE = "This model can't use tools now; earlier file reads are sent to it as text.";
    const rows = storedTurn();
    state.details = [detail({ composer_prefs: { streaming: false }, tools_changed: "lost" })];
    state.script = [];
    state.sendPromise = Promise.resolve({
      user_message: rows[0],
      assistant_message: { ...rows[6], finish_reason: "stop" },
      notices: [{ code: "tools_flattened", detail: NOTICE }],
      turn_id: "u1",
      step_messages: rows.slice(1, 6),
    });
    mountView({ pendingSend: QUESTION });
    await until(() => foldButton() !== null, "the landed turn");
    const answer = document.querySelector('.assistant-msg[data-message-id="f1"]')!;
    expect(answer.querySelector(".turn-notice")?.textContent).toContain(NOTICE);
  });
});

/* ---- replies that change the project's files ---------------------------- */

const EDIT_PLAN = "Edited notes/plan.md (+1 −1) → version 4";
const CREATE_IDEAS = "Created notes/ideas.md";

function writeChange(
  fileId: string,
  path: string,
  action: ToolChange["action"],
  number: number,
  extra: Partial<ToolChange> = {},
): ToolChange {
  return {
    file_id: fileId,
    path,
    version_id: `${fileId}-v${number}`,
    number,
    parent_version_id: action === "created" ? null : `${fileId}-v${number - 1}`,
    turn_base_version_id: action === "created" ? null : `${fileId}-base`,
    action,
    latest_number: number,
    gone: false,
    version_gone: false,
    undone: false,
    ...extra,
  };
}

/* A read, an edit of notes/plan.md, a new notes/ideas.md, and the answer. */
function storedWriteTurn(extraFiles = 0): Message[] {
  const extra = Array.from({ length: extraFiles }, (_, i) => ({
    ...toolRow(`tx${i}`, `cx${i}`, "write_file", `Rewrote more/${i}.md → version 2`, "Wrote"),
    change: writeChange(`fx${i}`, `more/${i}.md`, "written", 2),
  }));
  return [
    message({ id: "u1", role: "user", content: QUESTION, turn_id: "u1" }),
    message({
      id: "s1",
      role: "assistant",
      turn_id: "u1",
      tool_calls: [
        { id: "c1", name: "read_file", arguments: '{"path":"notes/plan.md"}' },
        { id: "c2", name: "edit_file", arguments: '{"path":"notes/plan.md","old_text":"a","new_text":"b"}' },
      ],
    }),
    toolRow("t1", "c1", "read_file", READ_A, "RESULT-ONE"),
    { ...toolRow("t2", "c2", "edit_file", EDIT_PLAN, "Edited notes/plan.md (version 4)"), change: writeChange("f1", "notes/plan.md", "edited", 4) },
    message({
      id: "s2",
      role: "assistant",
      turn_id: "u1",
      tool_calls: [
        { id: "c3", name: "write_file", arguments: '{"path":"notes/ideas.md","content":"x"}' },
        ...extra.map((row, i) => ({ id: row.tool_call_id as string, name: "write_file", arguments: `{"path":"more/${i}.md","content":"y"}` })),
      ],
    }),
    { ...toolRow("t3", "c3", "write_file", CREATE_IDEAS, "Created notes/ideas.md (version 1)"), change: writeChange("f2", "notes/ideas.md", "created", 1) },
    ...extra,
    message({ id: "f1", role: "assistant", content: ANSWER, turn_id: "u1" }),
  ];
}

const PLAN_UNDONE =
  "The reply's change to “plan.md” was undone; the file's History keeps what the reply wrote.";
const IDEAS_DELETED = "“ideas.md”, which the reply created, was deleted.";
const PENDING =
  "The reply couldn't be taken back just now, so it and its file changes are still here. Press Undo to try again.";
const REVERTED = { undone: [{ file_id: "f1", path: "notes/plan.md" }], removed: [{ file_id: "f2", path: "notes/ideas.md" }] };

function writeScript(): Array<StreamEvent | Gate> {
  return [
    toolCall(1, 0, "c2", "edit_file", "Editing notes/plan.md"),
    toolCall(1, 1, "c3", "write_file", "Writing notes/ideas.md"),
    toolResult(1, "c2", "t2", EDIT_PLAN, true, { change: { file_id: "f1", action: "edited" } }),
    toolResult(1, "c3", "t3", CREATE_IDEAS, true, { change: { file_id: "f2", action: "created" } }),
    { type: "step", n: 1, limit: 20 },
    toolCall(2, 0, "c4", "append_file", "Extending notes/ideas.md"),
    toolCall(2, 1, "c5", "edit_file", "Editing notes/plan.md"),
    toolResult(2, "c4", "t4", "Extended notes/ideas.md → version 2", true, { change: { file_id: "f2", action: "appended" } }),
    toolResult(2, "c5", "t5", "Edited notes/plan.md (+2 −0) → version 5", true, { change: { file_id: "f1", action: "edited" } }),
    { type: "step", n: 2, limit: 20 },
  ];
}

describe("the new fields on the stream", () => {
  it("each keeps the turn running and shows what it says: a write's change, a deferred call, an earlier reply taken back", async () => {
    const SAMPLES: Array<{ what: string; before: StreamEvent[]; event: StreamEvent; shows: () => boolean }> = [
      {
        what: "tool_result.change",
        before: [toolCall(1, 0, "c2", "edit_file", "Editing notes/plan.md")],
        event: toolResult(1, "c2", "t2", EDIT_PLAN, true, { change: { file_id: "f1", action: "edited" } }),
        shows: () => liveChips().join() === EDIT_PLAN,
      },
      {
        what: "tool_result.deferred",
        before: [toolCall(1, 0, "c1", "read_file", "Reading notes/a.md")],
        event: toolResult(1, "c1", "t1", "Not run yet: runs in the next step", false, { deferred: true }),
        shows: () => document.querySelector(".live-chip.deferred") !== null,
      },
      {
        what: "notice earlier_reply_undone",
        before: [],
        event: { type: "notice", code: "earlier_reply_undone", detail: "", files: REVERTED },
        shows: () => document.querySelector(".notice.earlier") !== null,
      },
    ];
    for (const sample of SAMPLES) {
      const held = gate();
      await startTurn([...sample.before, sample.event, held, done()], [detail({ messages: storedTurn() })]);
      await until(sample.shows, `${sample.what} on screen`);
      await settle();
      expect(indicator(), sample.what).not.toBeNull();
      expect(alertText(), sample.what).toBe("");
      expect(textarea().value, sample.what).toBe("");
      held.release();
      await until(() => indicator() === null, `the ${sample.what} turn to land`);
      remount();
      state.getCalls = 0;
      state.sendCalls = [];
    }
  });

  it("a write's result tells the project's file views, before the reply ends; a read's does not", async () => {
    const held = gate();
    const wrote = gate();
    await startTurn(
      [
        toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"),
        toolResult(1, "c1", "t1", READ_A),
        held,
        toolCall(2, 0, "c2", "edit_file", "Editing notes/plan.md"),
        toolResult(2, "c2", "t2", EDIT_PLAN, true, { change: { file_id: "f1", action: "edited" } }),
        wrote,
        done(),
      ],
      [detail({ messages: storedWriteTurn() })],
    );
    await until(() => liveChips().join() === READ_A, "the read");
    /* An earlier test's debounced bump settles first. */
    await new Promise((resolve) => setTimeout(resolve, 350));
    const before = uploadRevision("p1");
    await new Promise((resolve) => setTimeout(resolve, 350));
    expect(uploadRevision("p1")).toBe(before);
    held.release();
    await until(() => uploadRevision("p1") === before + 1, "the file views told");
    expect(indicator()).not.toBeNull();
    wrote.release();
    await until(() => indicator() === null, "done");
  });

  it("a deferred call's live line is muted, never dashed as a failure (control: a failed call is)", async () => {
    const held = gate();
    await startTurn(
      [
        toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"),
        toolCall(1, 1, "c9", "read_file", "Reading notes/z.md"),
        toolResult(1, "c1", "t1", "Not run yet: runs in the next step", false, { deferred: true }),
        toolResult(1, "c9", "t9", "Couldn't read notes/z.md: not found", false),
        held,
        done(),
      ],
      [detail({ messages: storedTurn() })],
    );
    await until(() => document.querySelectorAll(".live-chip").length === 2, "the chips");
    await until(() => document.querySelector(".live-chip.deferred") !== null, "the deferred chip");
    const [deferred, failed] = [...document.querySelectorAll(".live-chip")];
    expect(deferred.classList.contains("deferred")).toBe(true);
    expect(deferred.classList.contains("error")).toBe(false);
    expect(failed.classList.contains("error")).toBe(true);
    held.release();
    await until(() => indicator() === null, "done");
  });
});

describe("Stop, when the reply changed files", () => {
  it("the question counts the live changes, changed and created apart, and nothing is awaited before it", async () => {
    const held = gate();
    await startTurn([...writeScript(), held, done()], [detail({ messages: storedWriteTurn() })]);
    await until(() => liveChips().length === 4 && !liveChips().some((chip) => chip.endsWith("…")), "the writes stored");
    await until(() => document.querySelector("button.send.cancel") !== null, "Stop");
    const asked: string[] = [];
    globalThis.confirm = (question?: string) => {
      asked.push(question ?? "");
      return false;
    };
    document.querySelector<HTMLButtonElement>("button.send.cancel")!.click();
    /* Asked within the click itself: no fetch, no wait. */
    expect(asked).toEqual([
      "Stop this reply? It will be discarded, your message returned to the composer, its change to 1 file undone, and the 1 file it created deleted.",
    ]);
    expect(state.fileChangesCalls).toBe(0);
    expect(state.cancelCalls).toBe(0);
    held.release();
    await until(() => indicator() === null, "done");
  });

  it("with no change, the question is today's", async () => {
    const held = gate();
    await startTurn([toolCall(1, 0, "c1", "read_file", "Reading notes/a.md"), toolResult(1, "c1", "t1", READ_A), held, done()], [
      detail({ messages: storedTurn() }),
    ]);
    await until(() => liveChips().join() === READ_A, "the read");
    const asked: string[] = [];
    globalThis.confirm = (question?: string) => {
      asked.push(question ?? "");
      return false;
    };
    document.querySelector<HTMLButtonElement>("button.send.cancel")!.click();
    expect(asked).toEqual(["Stop this reply? It will be discarded and your message returned to the composer."]);
    held.release();
    await until(() => indicator() === null, "done");
  });

  it("the notice after says what happened to each file, names linked in the app; the file views catch up", async () => {
    const onnavigate = vi.fn();
    const before = uploadRevision("p1");
    await startTurn(
      [...writeScript(), { type: "cancelled", draft: QUESTION, steps: 2, files: REVERTED }],
      [detail({ messages: [] })],
      { onnavigate },
    );
    await until(() => quietNotice() !== "", "the stop notice");
    expect(quietNotice()).toBe(
      `Stopped after 2 steps — your message is back in the composer. ${PLAN_UNDONE} ${IDEAS_DELETED} ×`,
    );
    const links = [...document.querySelectorAll<HTMLAnchorElement>(".notice.quiet a.file-link")];
    /* The deleted file has nothing to open. */
    expect(links.map((a) => [a.textContent, a.getAttribute("href")])).toEqual([["plan.md", "/p/p1/files/f1"]]);
    links[0].dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(onnavigate).toHaveBeenCalledWith({ kind: "project", id: "p1", file: "f1" });
    expect(textarea().value).toBe(QUESTION);
    await until(() => uploadRevision("p1") > before, "the file views told");
  });

  it("when the changes couldn't be taken back: nothing goes back to the composer, and the reply is still there", async () => {
    await startTurn(
      [...writeScript(), { type: "cancelled", draft: QUESTION, steps: 2, files_pending: true }],
      [detail({ messages: storedWriteTurn().slice(0, 6) })],
    );
    await until(() => quietNotice() !== "", "the stop notice");
    expect(quietNotice()).toBe(`Stopped after 2 steps. ${PENDING} ×`);
    await settle();
    expect(textarea().value).toBe("");
    /* The unfinished turn is back in the transcript, with Undo to retry. */
    await until(() => foldButton() !== null, "the turn");
    expect(document.querySelector("button.tool.undo")).not.toBeNull();
  });
});

describe("an early end that changed files", () => {
  it("never 'Nothing was kept': the message sentence, what happened to the files, then the advice", async () => {
    await startTurn([...writeScript(), { ...limitError(), files: REVERTED } as StreamEvent], [detail({ messages: [] })]);
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toBe(
      "Stopped: the reply was still using tools after 20 steps, the most allowed. Your message is back in the composer. " +
        `${PLAN_UNDONE} ${IDEAS_DELETED} Try asking for less at once. ×`,
    );
    expect(document.querySelector('.notice[role="alert"] a.file-link')?.getAttribute("href")).toBe("/p/p1/files/f1");
    expect(textarea().value).toBe(QUESTION);
  });

  it("when the changes couldn't be taken back: no refill, and it says the reply is still here", async () => {
    await startTurn(
      [...writeScript(), { ...limitError(), files_pending: true } as StreamEvent],
      [detail({ messages: storedWriteTurn().slice(0, 6) })],
    );
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toBe(`Stopped: the reply was still using tools after 20 steps, the most allowed. ${PENDING} ×`);
    await settle();
    expect(textarea().value).toBe("");
  });

  it("a model error partway whose changes couldn't be taken back: no refill, and never that the message is back", async () => {
    await startTurn(
      [
        ...writeScript(),
        {
          type: "error",
          error: "upstream_failed",
          status: 200,
          code: null,
          detail: "the model stopped with an error partway through its reply",
          steps: 2,
          files_pending: true,
        } as StreamEvent,
      ],
      [detail({ messages: storedWriteTurn().slice(0, 6) })],
    );
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toBe(`Send failed: the model stopped with an error partway through its reply. ${PENDING} ×`);
    await settle();
    expect(textarea().value).toBe("");
  });

  it("an upstream failure partway names what happened to the files after its own sentence", async () => {
    const failure: StreamEvent = {
      type: "error",
      error: "upstream_rejected",
      status: 400,
      code: null,
      detail: "upstream rejected (400)",
      draft: QUESTION,
      steps: 2,
      files: REVERTED,
    };
    await startTurn([...writeScript(), failure], [detail({ messages: [] })]);
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toBe(`Send failed after 2 steps — upstream rejected (400). ${PLAN_UNDONE} ${IDEAS_DELETED} ×`);
  });
});

describe("a send that took back an earlier unfinished reply first", () => {
  it("says so in its own notice, names linked, and it outlasts the reply's landing", async () => {
    await startTurn(
      [{ type: "notice", code: "earlier_reply_undone", detail: "", files: { undone: [{ file_id: "f1", path: "notes/plan.md" }] } }, done()],
      [detail({ messages: storedTurn() })],
    );
    await until(() => indicator() === null, "done");
    const notice = document.querySelector(".notice.earlier");
    expect(notice?.textContent?.replace(/\s+/g, " ").trim()).toBe(`Your earlier reply was taken back first. ${PLAN_UNDONE} ×`);
    expect(notice?.querySelector("a.file-link")?.getAttribute("href")).toBe("/p/p1/files/f1");
    /* Never a per-turn advisory above the reply. */
    expect(document.querySelector(".assistant-msg .turn-notice")).toBeNull();
  });

  it("an earlier message whose reply changed no file: only its text came back, and the composer shows it once the reply lands", async () => {
    await startTurn(
      [{ type: "notice", code: "earlier_reply_undone", detail: "", files: [] }, done()],
      [detail({ messages: storedTurn(), draft: "half a thought" })],
    );
    await until(() => indicator() === null, "done");
    expect(document.querySelector(".notice.earlier")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Your earlier unfinished message was put back in the composer. ×",
    );
    await until(() => textarea().value === "half a thought", "the text in the composer");
  });

  it("text typed meanwhile that only begins the same way is kept: the earlier message goes above it", async () => {
    const held = gate();
    await startTurn(
      [{ type: "notice", code: "earlier_reply_undone", detail: "", files: [] }, held, done()],
      [detail({ messages: storedTurn(), draft: "going on about it" })],
    );
    textarea().value = "go";
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    held.release();
    await until(() => indicator() === null, "done");
    await until(() => textarea().value === "going on about it\ngo", "both in the composer");
  });

  it("the text that came back was cleared before it was read: a later draft is never taken for it", async () => {
    await startTurn(
      [{ type: "notice", code: "earlier_reply_undone", detail: "", files: [] }, done()],
      [detail({ messages: storedTurn(), draft: null }), detail({ messages: storedTurn(), draft: "typed on the phone" })],
    );
    await until(() => indicator() === null, "done");
    await until(() => state.getCalls >= 2, "the read after");
    state.script = [done()];
    textarea().value = "next";
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    await until(() => !document.querySelector<HTMLButtonElement>("button.send")!.disabled, "Send");
    document.querySelector<HTMLButtonElement>("button.send")!.click();
    await until(() => state.sendCalls.length === 2, "the second send");
    await until(() => indicator() === null, "the second reply's end");
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(textarea().value).toBe("");
  });

  it("a buffered send's notices carry it the same way", async () => {
    const rows = storedTurn();
    state.details = [detail({ composer_prefs: { streaming: false } })];
    state.script = [];
    state.sendPromise = Promise.resolve({
      user_message: rows[0],
      assistant_message: { ...rows[6], finish_reason: "stop" },
      notices: [{ code: "earlier_reply_undone", detail: "", files: { removed: [{ file_id: "f2", path: "ideas.md" }] } }],
      turn_id: "u1",
      step_messages: rows.slice(1, 6),
    });
    mountView({ pendingSend: QUESTION });
    await until(() => document.querySelector(".notice.earlier") !== null, "the notice");
    expect(document.querySelector(".notice.earlier")?.textContent).toContain(
      "Your earlier reply was taken back first. “ideas.md”, which the reply created, was deleted.",
    );
    expect(document.querySelector(".turn-notice")).toBeNull();
  });

  it("a pre-flight that couldn't take it back answers busy, worded, with the message back", async () => {
    const busy = Promise.reject(new ApiError(503, { error: "busy" }, { detail: { error: "busy" } }));
    busy.catch(() => {});
    state.sendPromise = busy;
    state.details = [detail({ composer_prefs: { streaming: false } })];
    state.script = [];
    mountView({ pendingSend: QUESTION });
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toBe("This chat's last reply couldn't be taken back just now; try again in a moment. ×");
    expect(textarea().value).toBe(QUESTION);
  });
});

describe("Undo, when the reply changed files", () => {
  const CHANGES: FileChanges = {
    turn_id: "u1",
    running: false,
    files: [
      { file_id: "f1", path: "notes/plan.md", created: false, outcome: "undo" },
      { file_id: "f2", path: "notes/ideas.md", created: true, outcome: "remove" },
      { file_id: "f3", path: "notes/a.md", created: false, outcome: "keep", why: "changed", by: { kind: "you" } },
    ],
    digest: "0123456789abcdef",
  };

  function mountWrites(): void {
    state.details = [detail({ messages: storedWriteTurn() }), detail({ messages: [] })];
    mountView();
  }

  const undoButton = () => document.querySelector<HTMLButtonElement>("button.tool.undo");

  it("asks the server what it will do to the files, says so in the question, and sends the digest back", async () => {
    state.fileChangesAnswer = CHANGES;
    state.undoResult = { draft: QUESTION, attachment_ids: [], attachments: [], files: REVERTED };
    const asked: string[] = [];
    globalThis.confirm = (question?: string) => {
      asked.push(question ?? "");
      return true;
    };
    mountWrites();
    await until(() => undoButton() !== null, "Undo");
    undoButton()!.click();
    await until(() => state.undoBodies.length === 1, "the undo request");
    expect(state.fileChangesCalls).toBe(1);
    expect(asked).toEqual([
      "Remove this reply and return your message to the composer? The reply's change to “plan.md” will be undone. " +
        "“ideas.md”, which the reply created, will be deleted. “a.md” will stay as it is: you changed it since.",
    ]);
    expect(state.undoBodies).toEqual([{ user_id: "u1", reply_id: "f1", files: "0123456789abcdef" }]);
    await until(() => quietNotice().startsWith("Undone"), "the notice");
    expect(quietNotice()).toBe(`Undone — your message is back in the composer. ${PLAN_UNDONE} ${IDEAS_DELETED} ×`);
    expect(document.querySelector(".notice.quiet a.file-link")?.getAttribute("href")).toBe("/p/p1/files/f1");
  });

  it("a second press while it asks is ignored, and the button says it is busy", async () => {
    const asking = gate();
    state.fileChangesGate = asking.promise;
    state.fileChangesAnswer = CHANGES;
    mountWrites();
    await until(() => undoButton() !== null, "Undo");
    undoButton()!.click();
    await until(() => state.fileChangesCalls === 1, "the file check");
    await settle();
    expect(undoButton()!.getAttribute("aria-disabled")).toBe("true");
    undoButton()!.click();
    undoButton()!.click();
    await settle();
    expect(state.fileChangesCalls).toBe(1);
    asking.release();
    await until(() => state.undoBodies.length === 1, "the one request");
    await settle();
    expect(state.undoBodies).toHaveLength(1);
  });

  it("the files changed since the question: its own notice, nothing undone, no resync", async () => {
    state.fileChangesAnswer = CHANGES;
    state.undoFailure = new ApiError(409, { error: "files_changed" });
    mountWrites();
    await until(() => undoButton() !== null, "Undo");
    const gets = state.getCalls;
    undoButton()!.click();
    await until(() => quietNotice() !== "", "the notice");
    expect(quietNotice()).toBe(
      "One of the files this reply changed was changed again meanwhile, so nothing was undone. Press Undo again to see what it will do now. ×",
    );
    expect(bodyText()).not.toContain("changed on another device");
    await settle();
    expect(state.getCalls).toBe(gets);
    expect(textarea().value).toBe("");
    /* Undo is still there, and asks afresh. */
    state.undoFailure = null;
    undoButton()!.click();
    await until(() => state.fileChangesCalls === 2, "a fresh check");
  });

  it("the files couldn't be locked just now: says to try again", async () => {
    state.fileChangesAnswer = CHANGES;
    state.undoFailure = new ApiError(503, { error: "busy" }, { detail: { error: "busy" } });
    mountWrites();
    await until(() => undoButton() !== null, "Undo");
    undoButton()!.click();
    await until(() => alertText() !== "", "the notice");
    expect(alertText()).toBe("Undo couldn't run just now; try again. ×");
  });

  it("the check itself failing asks nothing and undoes nothing", async () => {
    state.fileChangesAnswer = new TypeError("offline");
    let asked = 0;
    globalThis.confirm = () => {
      asked += 1;
      return true;
    };
    mountWrites();
    await until(() => undoButton() !== null, "Undo");
    undoButton()!.click();
    await until(() => alertText() !== "", "the notice");
    expect(alertText()).toBe("Undo couldn't check what it would do to the reply's files; try again. ×");
    expect(asked).toBe(0);
    expect(state.undoBodies).toEqual([]);
  });

  it("a reply that changed no file: no check, today's question and body (control)", async () => {
    const asked: string[] = [];
    globalThis.confirm = (question?: string) => {
      asked.push(question ?? "");
      return true;
    };
    state.details = [detail({ messages: storedTurn() }), detail({ messages: [] })];
    mountView();
    await until(() => undoButton() !== null, "Undo");
    undoButton()!.click();
    await until(() => state.undoBodies.length === 1, "the undo request");
    expect(state.fileChangesCalls).toBe(0);
    expect(asked).toEqual(["Remove this reply and return your message to the composer?"]);
    expect(state.undoBodies).toEqual([{ user_id: "u1", reply_id: "f1" }]);
  });
});

describe("the files a reply changed, in the transcript", () => {
  const lines = () =>
    [...document.querySelectorAll(".changed-files li")].map((li) => {
      const clone = li.cloneNode(true) as HTMLElement;
      clone.querySelectorAll(".sr-only").forEach((node) => node.remove());
      return clone.textContent?.replace(/\s+/g, " ").trim() ?? "";
    });

  it("a callout at the top of the reply, above its fold and answer, naming each file and version; the fold says the changes first", async () => {
    state.details = [detail({ messages: storedWriteTurn() })];
    mountView();
    await until(() => foldButton() !== null, "the fold");
    expect(foldButton()!.getAttribute("aria-expanded")).toBe("false");
    expect(foldButton()!.textContent?.replace(/\s+/g, " ").trim()).toBe("▸ 2 steps · changed 1 file, created 1 · read 1 file");
    const callout = document.querySelector(".changed-files")!;
    expect(callout.previousElementSibling?.classList.contains("user-tools")).toBe(true);
    expect(callout.previousElementSibling?.previousElementSibling?.classList.contains("user-msg")).toBe(true);
    expect(callout.nextElementSibling).toBe(document.querySelector(".tool-fold"));
    expect(callout.closest(".assistant-msg, .tool-fold")).toBeNull();
    expect(drawnOrder().filter((kind) => kind !== "day")).toEqual(["user", "fold", "answer"]);
    expect(document.querySelector(".assistant-msg .changed-files")).toBeNull();
    expect(lines()).toEqual(["Changed notes/plan.md v4 · Show changes · Open", "Created notes/ideas.md v1 · Open"]);
    /* A labelled group, never a landmark (one per reply), the versions said in words. */
    expect([callout.tagName, callout.getAttribute("role")]).toEqual(["DIV", "group"]);
    expect(document.getElementById(callout.getAttribute("aria-labelledby")!)?.textContent?.trim()).toBe("Files this reply changed");
    expect([...callout.querySelectorAll(".sr-only")].map((node) => node.textContent)).toContain(", version 4");
  });

  it("Undo in the callout only on the reply Undo would take back: the same question and request as the reply's own", async () => {
    const asked: string[] = [];
    globalThis.confirm = (question?: string) => {
      asked.push(question ?? "");
      return false;
    };
    state.fileChangesAnswer = {
      turn_id: "u1",
      running: false,
      files: [{ file_id: "f1", path: "notes/plan.md", created: false, outcome: "undo" }],
      digest: "d1",
    };
    const earlier = storedWriteTurn().map((row) => ({
      ...row,
      id: `e-${row.id}`,
      turn_id: "e-u1",
      ...(row.change ? { change: { ...row.change, file_id: `e-${row.change.file_id}` } } : {}),
    }));
    state.details = [detail({ messages: [...earlier, ...storedWriteTurn()] })];
    mountView();
    await until(() => document.querySelectorAll(".changed-files").length === 2, "both callouts");
    const [older, latest] = [...document.querySelectorAll<HTMLElement>(".changed-files")];
    expect(older.querySelector(".callout-undo")).toBeNull();
    const undo = latest.querySelector<HTMLButtonElement>("button.callout-undo")!;
    expect(undo.textContent).toBe("Undo this reply");
    undo.click();
    await until(() => asked.length === 1, "the question");
    expect(asked[0]).toMatch(/^Remove this reply and return your message to the composer\?/);
    expect(state.fileChangesCalls).toBe(1);
    expect(state.undoBodies).toEqual([]);
  });

  it("no Undo in the callout while the next reply runs", async () => {
    const held = gate();
    state.details = [detail({ messages: storedWriteTurn() }), detail({ messages: storedWriteTurn() })];
    mountView();
    await until(() => document.querySelector(".callout-undo") !== null, "the callout's Undo");
    state.script = [held, done()];
    textarea().value = "and then?";
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    await settle();
    document.querySelector<HTMLButtonElement>("button.send")!.click();
    await until(() => indicator() !== null, "generating");
    expect(document.querySelector(".changed-files")).not.toBeNull();
    expect(document.querySelector(".callout-undo")).toBeNull();
    held.release();
    await until(() => indicator() === null, "done");
  });

  it("past three files, 'and N more' opens the fold and takes focus to it", async () => {
    state.details = [detail({ messages: storedWriteTurn(3) })];
    mountView();
    await until(() => foldButton() !== null, "the fold");
    expect(lines().at(-1)).toBe("and 2 more");
    [...document.querySelectorAll<HTMLButtonElement>(".changed-files button")].find((b) => b.textContent === "and 2 more")!.click();
    await until(() => foldButton()!.getAttribute("aria-expanded") === "true", "the fold open");
    await until(() => document.activeElement === foldButton(), "focus on the fold");
    /* Each write's chip names its version, with its own links. */
    const chips = [...document.querySelectorAll<HTMLElement>(".tool-chip")];
    const edit = chips.find((chip) => chip.textContent?.includes(EDIT_PLAN))!;
    edit.querySelector<HTMLButtonElement>(".chip-head")!.click();
    await until(() => edit.querySelector(".chip-change") !== null, "the chip's change");
    expect(edit.querySelector(".chip-change")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Edited notes/plan.md (version 4) · Show changes · Open in Files",
    );
  });

  it("a turn with no answer (its changes not taken back yet) has the callout above its fold", async () => {
    state.details = [detail({ messages: storedWriteTurn().slice(0, 6) })];
    mountView();
    await until(() => foldButton() !== null, "the fold");
    const line = document.querySelector(".changed-files");
    expect(line).not.toBeNull();
    expect(line?.nextElementSibling?.classList.contains("tool-fold")).toBe(true);
    expect(line?.closest(".assistant-msg")).toBeNull();
  });

  it("live: the running reply's callout at its top names each file by its latest write, then the stored one lands", async () => {
    const held = gate();
    await startTurn([...writeScript(), held, done()], [detail({ messages: storedWriteTurn() })]);
    await until(() => liveChips().length === 4, "the live steps");
    const live = document.querySelector(".live-turn .changed-files")!;
    expect(live.parentElement?.firstElementChild).toBe(live);
    expect(document.getElementById(live.getAttribute("aria-labelledby")!)?.textContent?.trim()).toBe(
      "Files this reply has changed so far",
    );
    /* First changed first; each with its latest write, as the server worded it. */
    expect(lines()).toEqual(["Edited notes/plan.md (+2 −0) → version 5", "Extended notes/ideas.md → version 2"]);
    expect(live.querySelector("a, button")).toBeNull();
    held.release();
    await until(() => indicator() === null && document.querySelector(".live-turn") === null, "landed");
    expect(lines()).toEqual(["Changed notes/plan.md v4 · Show changes · Open", "Created notes/ideas.md v1 · Open"]);
  });

  it("live: a refused or deferred write adds nothing to the callout (control)", async () => {
    const held = gate();
    await startTurn(
      [
        toolCall(1, 0, "c2", "write_file", "Writing notes/plan.md"),
        toolResult(1, "c2", "t2", "Couldn't rewrite notes/plan.md: storage is full", false),
        held,
        done(),
      ],
      [detail({ messages: [] })],
    );
    await until(() => liveChips().length === 1, "the live chip");
    expect(document.querySelector(".live-chip")!.classList.contains("error")).toBe(true);
    expect(document.querySelector(".changed-files")).toBeNull();
    held.release();
    await until(() => indicator() === null, "done");
  });

  it("a turn that changed no file has no line (control)", async () => {
    state.details = [detail({ messages: storedTurn() })];
    mountView();
    await until(() => foldButton() !== null, "the fold");
    expect(document.querySelector(".changed-files")).toBeNull();
  });
});

/* ---- the chips a revert deleted, and every answer after an earlier reply was taken back ---- */

describe("chips on files a revert deleted, and the earlier reply's notice on every answer after it", () => {
  const EARLIER_SENTENCE = "Your earlier reply was taken back first.";
  const CHIP_GONE = "“ideas.md” was deleted from the project, so it's no longer attached.";
  const DELETED_WITH_CHIP = { removed: [{ file_id: "f2", path: "notes/ideas.md" }], dropped: [{ id: "a9", filename: "notes/ideas.md" }] };

  function chip(filename: string, id: string): UploadResult {
    return {
      id,
      kind: "text",
      filename,
      mime: "text/plain",
      size: 6,
      source_id: null,
      page: null,
      token_estimate: 2,
      context_length: 131072,
      project: { project_id: "p1", file_id: `f-${id}`, number: 1, latest: 1, newer: false },
    };
  }

  const composerChips = () =>
    [...document.querySelectorAll(".composer .chip")].map((node) => node.textContent?.replace(/\s+/g, " ").trim() ?? "");
  const earlierText = () => document.querySelector(".notice.earlier")?.textContent?.replace(/\s+/g, " ").trim() ?? "";
  const undoButton = () => document.querySelector<HTMLButtonElement>("button.tool.undo");

  /* A plain turn's Undo puts two chips in the composer: ideas.md (a9) and plan.md (a8). */
  async function chipsInComposer(after: ConversationDetail[], prefs: Partial<ConversationDetail> = {}): Promise<void> {
    state.details = [detail({ messages: storedTurn(), ...prefs }), ...after];
    state.undoResult = { draft: QUESTION, attachment_ids: ["a9", "a8"], attachments: [chip("notes/ideas.md", "a9"), chip("notes/plan.md", "a8")] };
    mountView();
    await until(() => undoButton() !== null, "Undo");
    undoButton()!.click();
    await until(() => composerChips().length === 2, "the chips in the composer");
    await settle();
    files.changed = [];
  }

  it("Undo that deletes a file takes its chip out of the composer, names it, and the file views catch up", async () => {
    await chipsInComposer([detail({ messages: storedWriteTurn() }), detail({ messages: [] })]);
    state.fileChangesAnswer = { turn_id: "u1", running: false, files: [{ file_id: "f2", path: "notes/ideas.md", created: true, outcome: "remove" }], digest: "d1" };
    state.undoResult = { draft: QUESTION, attachment_ids: [], attachments: [], files: DELETED_WITH_CHIP };
    await until(() => undoButton() !== null, "Undo on the write turn");
    undoButton()!.click();
    await until(() => state.undoBodies.length === 2, "the second Undo");
    await until(() => quietNotice().includes("deleted"), "its notice");
    expect(quietNotice()).toBe(`Undone — your message is back in the composer. ${IDEAS_DELETED} ${CHIP_GONE} ×`);
    expect(composerChips()).toHaveLength(1);
    expect(composerChips()[0]).toContain("plan.md");
    expect(files.changed).toContain("p1");
  });

  it("a Stop's end with files tells the file views, though no write event came (and one without files doesn't)", async () => {
    await startTurn([{ type: "cancelled", draft: QUESTION, steps: 1, files: REVERTED }], [detail({ messages: [] })]);
    await until(() => quietNotice() !== "", "the stop notice");
    expect(files.changed).toEqual(["p1"]);
    remount();
    files.changed = [];
    state.getCalls = 0;
    state.sendCalls = [];
    await startTurn([{ type: "cancelled", draft: QUESTION, steps: 1 }], [detail({ messages: [] })]);
    await until(() => quietNotice() !== "", "the stop notice");
    await settle();
    expect(files.changed).toEqual([]);
  });

  it("an error end with files tells the file views, though no write event came", async () => {
    await startTurn([{ ...limitError(), files: REVERTED } as StreamEvent], [detail({ messages: [] })]);
    await until(() => alertText() !== "", "the alert");
    expect(files.changed).toEqual(["p1"]);
  });

  it("a Stop's end that takes a chip on a deleted file out of a send's pending ones names it and leaves it out", async () => {
    await startTurn(
      [{ type: "cancelled", draft: QUESTION, steps: 1, files: DELETED_WITH_CHIP }],
      [detail({ messages: [] })],
      { pendingAttachments: ["a9", "a7"] },
    );
    await until(() => quietNotice() !== "", "the stop notice");
    expect(quietNotice()).toBe(`Stopped after 1 step — your message is back in the composer. ${IDEAS_DELETED} ${CHIP_GONE} ×`);
    /* The other stub rides the next send; the deleted one never does. */
    const held = gate();
    state.script = [held, done()];
    document.querySelector<HTMLButtonElement>("button.send")!.click();
    await until(() => state.sendCalls.length === 2, "the next send");
    expect(state.sendCalls[1].opts.attachment_ids).toEqual(["a7"]);
    held.release();
    await until(() => indicator() === null, "done");
  });

  it("a send refused after its pre-flight took an earlier reply back: that notice, the chip it deleted named and gone, the rest back, the chat refetched", async () => {
    const off = { composer_prefs: { streaming: false } };
    await chipsInComposer([detail({ messages: [], ...off }), detail({ messages: storedTurn(), ...off })], off);
    const earlier = { code: "earlier_reply_undone", detail: "", files: DELETED_WITH_CHIP };
    const refused = Promise.reject(new ApiError(404, "attachment not found", { detail: "attachment not found", notices: [earlier] }));
    refused.catch(() => {});
    state.sendPromise = refused;
    const gets = state.getCalls;
    document.querySelector<HTMLButtonElement>("button.send")!.click();
    await until(() => state.sendCalls.length === 1, "the send");
    await until(() => earlierText() !== "", "the earlier notice");
    expect(earlierText()).toBe(`${EARLIER_SENTENCE} ${IDEAS_DELETED} ${CHIP_GONE} ×`);
    expect(alertText()).toBe("Send failed — attachment not found. ×");
    expect(state.sendCalls[0].opts.attachment_ids).toEqual(["a9", "a8"]);
    expect(composerChips()).toHaveLength(1);
    expect(composerChips()[0]).toContain("plan.md");
    expect(textarea().value).toBe(QUESTION);
    await until(() => state.getCalls > gets, "the refetch");
    await until(() => foldButton() !== null, "the refetched chat");
    expect(files.changed).toContain("p1");
  });

  it("a refused send's stub on a file the earlier reply's revert deleted is gone; its other stubs ride the next send", async () => {
    const off = { composer_prefs: { streaming: false } };
    state.details = [detail({ messages: [], ...off }), detail({ messages: [], ...off })];
    const earlier = { code: "earlier_reply_undone", detail: "", files: DELETED_WITH_CHIP };
    const refused = Promise.reject(new ApiError(404, "attachment not found", { detail: "attachment not found", notices: [earlier] }));
    refused.catch(() => {});
    state.sendPromise = refused;
    mountView({ pendingSend: QUESTION, pendingAttachments: ["a9", "a7"] });
    await until(() => earlierText() !== "", "the earlier notice");
    expect(earlierText()).toBe(`${EARLIER_SENTENCE} ${IDEAS_DELETED} ${CHIP_GONE} ×`);
    await until(() => indicator() === null, "settled");
    state.sendPromise = new Promise<unknown>(() => {});
    await settle();
    document.querySelector<HTMLButtonElement>("button.send")!.click();
    await until(() => state.sendCalls.length === 2, "the next send");
    expect(state.sendCalls[1].opts.attachment_ids).toEqual(["a7"]);
  });

  it("Undo takes a carried chip on a file it deleted out too, so the next send never names it", async () => {
    await startTurn(
      [{ type: "cancelled", draft: QUESTION, steps: 0 }],
      [detail({ messages: storedWriteTurn() }), detail({ messages: [] })],
      { pendingAttachments: ["a9", "a7"] },
    );
    await until(() => quietNotice() !== "", "the stop notice");
    state.fileChangesAnswer = { turn_id: "u1", running: false, files: [{ file_id: "f2", path: "notes/ideas.md", created: true, outcome: "remove" }], digest: "d1" };
    state.undoResult = { draft: null, attachment_ids: [], attachments: [], files: DELETED_WITH_CHIP };
    await until(() => undoButton() !== null, "Undo");
    undoButton()!.click();
    await until(() => quietNotice().includes("no longer attached"), "the notice");
    expect(quietNotice()).toBe(`Undone — your message is back in the composer. ${IDEAS_DELETED} ${CHIP_GONE} ×`);
    const held = gate();
    state.script = [held, done()];
    document.querySelector<HTMLButtonElement>("button.send")!.click();
    await until(() => state.sendCalls.length === 2, "the next send");
    expect(state.sendCalls[1].opts.attachment_ids).toEqual(["a7"]);
    held.release();
    await until(() => indicator() === null, "done");
  });

  it("a stream's conversation_changed end after the pre-flight took an earlier reply back says so and refetches", async () => {
    const changed: StreamEvent = {
      type: "error",
      error: "conversation_changed",
      status: null,
      code: null,
      detail: "the conversation changed while sending",
      draft: QUESTION,
      steps: 0,
      notices: [{ code: "earlier_reply_undone", detail: "", files: { undone: [{ file_id: "f1", path: "notes/plan.md" }] } }],
    };
    await startTurn([changed], [detail({ messages: storedTurn() })]);
    await until(() => earlierText() !== "", "the earlier notice");
    expect(earlierText()).toBe(`${EARLIER_SENTENCE} ${PLAN_UNDONE} ×`);
    expect(textarea().value).toBe(QUESTION);
    await until(() => foldButton() !== null, "the refetched chat");
  });

  it("a stream's cancelled end carries it too", async () => {
    await startTurn(
      [{ type: "cancelled", draft: QUESTION, steps: 0, notices: [{ code: "earlier_reply_undone", detail: "", files: REVERTED }] }],
      [detail({ messages: [] })],
    );
    await until(() => earlierText() !== "", "the earlier notice");
    expect(earlierText()).toBe(`${EARLIER_SENTENCE} ${PLAN_UNDONE} ${IDEAS_DELETED} ×`);
    expect(quietNotice()).toContain("Stopped — your message is back in the composer.");
  });

  it("the earlier reply's notice goes when the next send starts", async () => {
    await startTurn(
      [{ type: "notice", code: "earlier_reply_undone", detail: "", files: REVERTED }, done()],
      [detail({ messages: storedTurn() })],
    );
    await until(() => indicator() === null, "done");
    expect(earlierText()).not.toBe("");
    const held = gate();
    state.script = [held, done()];
    textarea().value = "and then?";
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    await settle();
    document.querySelector<HTMLButtonElement>("button.send")!.click();
    await until(() => state.sendCalls.length === 2, "the next send");
    await settle();
    expect(document.querySelector(".notice.earlier")).toBeNull();
    held.release();
    await until(() => indicator() === null, "done again");
  });

  it("a turn with no answer loses its files line once the send's pre-flight says it took it back", async () => {
    const held = gate();
    state.details = [detail({ messages: storedWriteTurn().slice(0, 6) }), detail({ messages: [] })];
    mountView();
    await until(() => document.querySelector(".changed-files") !== null, "the line");
    state.script = [{ type: "notice", code: "earlier_reply_undone", detail: "", files: REVERTED }, held, done()];
    textarea().value = "try again";
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    await settle();
    document.querySelector<HTMLButtonElement>("button.send")!.click();
    await until(() => earlierText() !== "", "the pre-flight's notice");
    await settle();
    expect(document.querySelector(".changed-files")).toBeNull();
    /* The unfinished turn itself is still drawn until the refetch. */
    expect(foldButton()).not.toBeNull();
    held.release();
    await until(() => indicator() === null, "done");
    expect(foldButton()).toBeNull();
  });

  it("a buffered refusal whose reply couldn't be taken back refetches, so the message and its turn stay in view", async () => {
    const off = { composer_prefs: { streaming: false } };
    state.details = [detail({ messages: [], ...off }), detail({ messages: storedWriteTurn().slice(0, 6), ...off })];
    const body = {
      error: "upstream_rejected",
      status: 400,
      code: null,
      detail: "upstream rejected (400)",
      draft: QUESTION,
      steps: 2,
      files_pending: true,
    };
    const refused = Promise.reject(new ApiError(502, body.detail, body));
    refused.catch(() => {});
    state.sendPromise = refused;
    mountView({ pendingSend: QUESTION });
    await until(() => alertText() !== "", "the alert");
    expect(alertText()).toBe(`Send failed after 2 steps — upstream rejected (400). ${PENDING} ×`);
    expect(textarea().value).toBe("");
    await until(() => foldButton() !== null, "the turn, refetched");
    expect(bodyText()).toContain(QUESTION);
  });

  it("Undo asks nothing when a send started while it checked the files", async () => {
    const asking = gate();
    state.fileChangesGate = asking.promise;
    state.fileChangesAnswer = { turn_id: "u1", running: false, files: [{ file_id: "f1", path: "notes/plan.md", created: false, outcome: "undo" }], digest: "d1" };
    let asked = 0;
    globalThis.confirm = () => {
      asked += 1;
      return true;
    };
    state.details = [detail({ messages: storedWriteTurn() })];
    mountView();
    await until(() => undoButton() !== null, "Undo");
    undoButton()!.click();
    await until(() => state.fileChangesCalls === 1, "the file check");
    const held = gate();
    state.script = [held, done()];
    textarea().value = "one more thing";
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    await settle();
    document.querySelector<HTMLButtonElement>("button.send")!.click();
    await until(() => indicator() !== null, "generating");
    asking.release();
    await settle();
    expect(asked).toBe(0);
    expect(state.undoBodies).toEqual([]);
    held.release();
    await until(() => indicator() === null, "done");
  });
});

/* ---- a model that stopped with an error partway through ------------------ */

describe("a model that stops with an error partway through its reply", () => {
  it("is a failed send: the partial goes, the message is back in the composer, and the notice says why", async () => {
    await startTurn(
      [
        { type: "content", text: "Half an ans" },
        { type: "error", error: "upstream_failed", status: 200, code: null, detail: "upstream failed", draft: QUESTION },
      ],
      [detail({})],
    );
    await until(() => indicator() === null, "the end");
    await until(() => alertText() !== "", "the notice");
    expect(alertText()).toContain(
      "Send failed: the model stopped with an error partway through its reply. Your message is back in the composer.",
    );
    expect(textarea().value).toBe(QUESTION);
    expect(bodyText()).not.toContain("Half an ans");
  });
});

/* ---- a reply kept at its file change limit ------------------------------- */

describe("a reply kept at its file change limit", () => {
  const KEPT =
    "This reply stopped at its limit of 2 file changes. The files it changed are kept; ask for the rest in your next message.";
  const KEPT_OURS =
    "This reply stopped at its file change limit. The files it changed are kept; ask for the rest in your next message.";
  const CREATE_A = "Created notes/a.md";
  const CREATE_B = "Created notes/b.md";
  const NOT_WRITTEN = "Not written: no file changes left";
  const LINES = ["Created notes/a.md v1 · Open", "Created notes/b.md v1 · Open"];

  /* Two files created, then a write past the limit: the turn ends on that
   * step's tool row, with no answer. */
  function keptTurn(): Message[] {
    return [
      message({ id: "u1", role: "user", content: QUESTION, turn_id: "u1" }),
      message({
        id: "s1",
        role: "assistant",
        turn_id: "u1",
        tool_calls: [
          { id: "c1", name: "write_file", arguments: '{"path":"notes/a.md","content":"a"}' },
          { id: "c2", name: "write_file", arguments: '{"path":"notes/b.md","content":"b"}' },
        ],
      }),
      { ...toolRow("t1", "c1", "write_file", CREATE_A, "Created"), change: writeChange("f1", "notes/a.md", "created", 1) },
      { ...toolRow("t2", "c2", "write_file", CREATE_B, "Created"), change: writeChange("f2", "notes/b.md", "created", 1) },
      message({
        id: "s2",
        role: "assistant",
        turn_id: "u1",
        tool_calls: [{ id: "c3", name: "write_file", arguments: '{"path":"notes/c.md","content":"c"}' }],
      }),
      { ...toolRow("t3", "c3", "write_file", NOT_WRITTEN, "Don't call write_file again"), tool_status: "error" },
    ];
  }

  function keptDone(words = KEPT): StreamEvent {
    return {
      type: "done",
      content: "",
      reasoning: null,
      finish_reason: "stop",
      prompt_tokens: null,
      turn_id: "u1",
      steps: 2,
      notices: [{ code: "changes_limit", detail: words }],
    };
  }

  /* The live turn, up to its terminal. */
  function keptSteps(): StreamEvent[] {
    return [
      toolCall(1, 0, "c1", "write_file", "Writing notes/a.md"),
      toolCall(1, 1, "c2", "write_file", "Writing notes/b.md"),
      toolResult(1, "c1", "t1", CREATE_A, true, { change: { file_id: "f1", action: "created" } }),
      toolResult(1, "c2", "t2", CREATE_B, true, { change: { file_id: "f2", action: "created" } }),
      { type: "step", n: 1, limit: 20 },
      toolCall(2, 0, "c3", "write_file", "Writing notes/c.md"),
      toolResult(2, "c3", "t3", NOT_WRITTEN, false),
    ];
  }

  function buffered(answer: { assistant_message?: null }): SendResult {
    const rows = keptTurn();
    return {
      user_message: rows[0],
      ...answer,
      notices: [{ code: "changes_limit", detail: KEPT }],
      turn_id: "u1",
      step_messages: rows.slice(1),
    };
  }

  const keptNotices = () =>
    [...document.querySelectorAll(".messages > .turn-notice")].map((node) => node.querySelector("span")?.textContent ?? "");
  const changedLines = () =>
    [...document.querySelectorAll(".changed-files li")].map((li) => {
      const clone = li.cloneNode(true) as HTMLElement;
      clone.querySelectorAll(".sr-only").forEach((node) => node.remove());
      return clone.textContent?.replace(/\s+/g, " ").trim() ?? "";
    });
  const undoButton = () => document.querySelector<HTMLButtonElement>("button.tool.undo");

  /* The landed turn as a success: no error, nothing back in the composer;
   * the user bubble, the callout with Undo, the fold, then under it the
   * notice and Undo; no answer row. */
  function expectLanded(words: string): void {
    expect(alertText()).toBe("");
    expect(quietNotice()).toBe("");
    expect(textarea().value).toBe("");
    expect(bodyText()).toContain(QUESTION);
    expect(document.querySelectorAll(".assistant-msg")).toHaveLength(0);
    expect(drawnOrder().filter((kind) => kind !== "day")).toEqual(["user", "fold"]);
    expect(foldButton()!.textContent?.replace(/\s+/g, " ").trim()).toContain("2 steps · created 2 files · 1 failed");
    expect(keptNotices()).toEqual([words]);
    const notice = document.querySelector(".messages > .turn-notice")!;
    expect(notice.getAttribute("role")).toBe("status");
    expect(document.querySelector(".tool-fold")!.nextElementSibling).toBe(notice);
    const callout = document.querySelector(".changed-files")!;
    expect(callout.nextElementSibling).toBe(document.querySelector(".tool-fold"));
    expect(changedLines()).toEqual(LINES);
    expect(callout.querySelector("button.callout-undo")).not.toBeNull();
    expect(notice.nextElementSibling?.querySelector("button.tool.undo")).not.toBeNull();
  }

  it("streamed: lands as a success, its notice under the fold in the server's words", async () => {
    await startTurn([...keptSteps(), keptDone()], [detail({ messages: keptTurn() })]);
    await until(() => indicator() === null && foldButton() !== null, "the landed turn");
    expectLanded(KEPT);
    /* Unasked but no failure: the model is fine, so nothing is probed. */
    expect(state.availabilityCalls).toBe(1);
  });

  it("without the server's words, ours", async () => {
    await startTurn([...keptSteps(), keptDone("")], [detail({ messages: keptTurn() })]);
    await until(() => indicator() === null && foldButton() !== null, "the landed turn");
    expectLanded(KEPT_OURS);
  });

  it("a notice event with the same code before done is filed once", async () => {
    await startTurn(
      [...keptSteps(), { type: "notice", code: "changes_limit", detail: KEPT }, keptDone()],
      [detail({ messages: keptTurn() })],
    );
    await until(() => indicator() === null && foldButton() !== null, "the landed turn");
    expect(keptNotices()).toEqual([KEPT]);
  });

  it("the other kept ends land the same way, each worded by its code; the server's words win, and the stored turn_end never doubles them", async () => {
    const withEnd = (end: string): Message[] => {
      const rows = keptTurn();
      rows[rows.length - 1] = { ...rows[rows.length - 1], turn_end: end };
      return rows;
    };
    const cases: Array<[string, string, string]> = [
      ["proposal_repeated", "", "This reply stopped: it proposed the same change again. The changes it proposed are kept for you to apply."],
      ["step_limit", "This reply stopped after 20 steps, the most allowed. The changes it proposed are kept for you to apply.", "This reply stopped after 20 steps, the most allowed. The changes it proposed are kept for you to apply."],
      ["messages_limit", "", "This reply stopped: it tried to send more messages than one reply may. The messages it sent were delivered."],
      ["changes_limit", KEPT, KEPT],
    ];
    for (const [code, words, shown] of cases) {
      const end: StreamEvent = {
        type: "done",
        content: "",
        reasoning: null,
        finish_reason: "stop",
        prompt_tokens: null,
        turn_id: "u1",
        steps: 2,
        notices: [{ code, detail: words }],
      };
      /* Without words, the rows as an older server stores them (no
       * turn_end), so the words shown are the terminal's. */
      await startTurn([...keptSteps(), end], [detail({ messages: words === "" ? keptTurn() : withEnd(code) })]);
      await until(() => indicator() === null && foldButton() !== null, "the landed turn");
      expect(alertText(), code).toBe("");
      expect(keptNotices(), code).toEqual([shown]);
      remount();
      state.getCalls = 0;
      state.sendCalls = [];
    }
  });

  it("buffered: the 201 without an answer row lands the same way", async () => {
    for (const answer of [{ assistant_message: null }, {}]) {
      state.details = [detail({ composer_prefs: { streaming: false } })];
      state.script = [];
      state.sendPromise = Promise.resolve(buffered(answer));
      mountView({ pendingSend: QUESTION });
      await until(() => indicator() === null && foldButton() !== null, "the landed turn");
      expectLanded(KEPT);
      remount();
      state.getCalls = 0;
      state.sendCalls = [];
    }
  });

  it("buffered: the follower's done lands it first, the same way", async () => {
    const json = { resolve: (_value: SendResult) => {} };
    state.sendPromise = new Promise<SendResult>((resolve) => (json.resolve = resolve));
    state.details = [detail({ composer_prefs: { streaming: false } }), detail({ messages: keptTurn(), composer_prefs: { streaming: false } })];
    state.script = [...keptSteps(), keptDone()];
    mountView({ pendingSend: QUESTION });
    await until(() => foldButton() !== null, "the turn landed by the follower");
    json.resolve(buffered({ assistant_message: null }));
    await until(() => indicator() === null, "the indicator to clear");
    expectLanded(KEPT);
  });

  it("focus in the live turn: its fold lands open with focus on its button", async () => {
    const held = gate();
    await startTurn(
      [{ type: "reasoning", text: "writing them" }, ...keptSteps(), held, keptDone()],
      [detail({ messages: keptTurn() })],
    );
    await until(() => document.querySelector(".live-turn .reasoning .head") !== null, "the live strip");
    document.querySelector<HTMLButtonElement>(".live-turn .reasoning .head")!.focus();
    held.release();
    await until(() => foldButton() !== null && indicator() === null, "the landed fold");
    await until(() => document.activeElement === foldButton(), "focus on the fold's button");
    expect(foldButton()!.getAttribute("aria-expanded")).toBe("true");
    expect(textarea().value).toBe("");
  });

  it("a missed terminal: the refetched kept turn has landed, so the send's attachments stay with it (control: a rollback's come back)", async () => {
    for (const [after, landed] of [
      [keptTurn(), true],
      [[], false],
    ] as const) {
      const held = gate();
      await startTurn([...keptSteps(), held], [detail({ messages: [...after] })], { pendingAttachments: ["a1"] });
      await until(() => liveChips().length === 3, "the live turn");
      state.reattachError = new ApiError(404, "nothing generating");
      held.release();
      await until(() => state.reattachCalls === 1 && indicator() === null, "the refetch");
      await settle();
      expect(document.querySelector(".stub-note") === null, `landed: ${landed}`).toBe(landed);
      expect(foldButton() !== null).toBe(landed);
      remount();
      state.getCalls = 0;
      state.sendCalls = [];
      state.reattachCalls = 0;
      state.reattachError = null;
    }
  });

  it("stored: its fold and files line, no notice (it is this session's); Undo takes the whole turn by its last row", async () => {
    state.fileChangesAnswer = {
      turn_id: "u1",
      running: false,
      files: [
        { file_id: "f1", path: "notes/a.md", created: true, outcome: "remove" },
        { file_id: "f2", path: "notes/b.md", created: true, outcome: "remove" },
      ],
      digest: "d1",
    };
    state.undoResult = { draft: QUESTION, attachment_ids: [], attachments: [] };
    state.details = [detail({ messages: keptTurn() }), detail({ messages: [] })];
    mountView();
    await until(() => undoButton() !== null, "Undo");
    expect(changedLines()).toEqual(LINES);
    expect(keptNotices()).toEqual([]);
    expect(document.querySelectorAll(".assistant-msg")).toHaveLength(0);
    undoButton()!.click();
    await until(() => state.undoBodies.length === 1, "the undo request");
    expect(state.fileChangesCalls).toBe(1);
    expect(state.undoBodies).toEqual([{ user_id: "u1", reply_id: "t3", files: "d1" }]);
    await until(() => textarea().value === QUESTION, "the message back");
  });

  it("the meter counts from a first reply kept with no answer", async () => {
    const context = {
      context_length: 131072,
      max_output_tokens: 4096,
      reserved: 4352,
      measured: 12000,
      added_estimate: 400,
      source: "usage" as const,
      image_bytes: 0,
      max_image_bytes: 452 * 1024 ** 2,
    };
    state.details = [detail({ messages: keptTurn(), context })];
    mountView();
    await until(() => foldButton() !== null, "the fold");
    expect(document.querySelector(".meter")).not.toBeNull();
  });

  it("keeps its files line while the next send runs: no pre-flight takes it back", async () => {
    const held = gate();
    state.details = [detail({ messages: keptTurn() }), detail({ messages: keptTurn() })];
    mountView();
    await until(() => document.querySelector(".changed-files") !== null, "the line");
    state.script = [held, done()];
    textarea().value = "now the rest";
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    await settle();
    document.querySelector<HTMLButtonElement>("button.send")!.click();
    await until(() => indicator() !== null, "generating");
    await settle();
    expect(changedLines()).toEqual(LINES);
    held.release();
    await until(() => indicator() === null, "done");
  });
});

describe("M15: Plain in a fold", () => {
  it("a step's text is shown exactly as stored; formatted again on switching back", async () => {
    const turn = storedTurn();
    turn[1] = { ...turn[1], content: "Looking at **your** notes." };
    state.details = [detail({ messages: turn })];
    mountView();
    await until(() => foldButton() !== null, "the fold");
    foldButton()!.click();
    await until(() => document.querySelector(".fold-step .step-text strong") !== null, "the formatted step");
    document.querySelector<HTMLButtonElement>(".chat-head .format-toggle")!.click();
    await until(() => document.querySelector(".fold-step .step-text .plain-view") !== null, "the plain step");
    expect(document.querySelector(".fold-step .step-text .plain-view")?.textContent).toBe("Looking at **your** notes.");
    expect(document.querySelector(".fold-step .step-text strong")).toBeNull();
    document.querySelector<HTMLButtonElement>(".chat-head .format-toggle")!.click();
    await until(() => document.querySelector(".fold-step .step-text strong") !== null, "formatted again");
  });
});
