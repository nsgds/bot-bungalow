/* The composer's draft against a server that keeps one, as two pages, a
 * lost connection or a refusal leave it. The server here compares `seen` as
 * the real one does (tests/test_drafts.py).
 *
 * Pinned: a page left open never writes over a draft another device went on
 * with, and takes it up on return; a save that fails is tried again, on a
 * timer, when the connection is back and on return, never while a send has
 * the draft; what isn't saved is kept in this browser (an encrypted
 * project's in memory only) and comes back, once; a draft too long to save
 * says so; and a send names only a draft that was saved. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import { ApiError, type ConversationDetail, type Message, type StreamEvent } from "./api";

interface Save {
  value: string;
  seen: string | undefined;
  keepalive: boolean;
}

const server = vi.hoisted(() => ({
  draft: null as string | null,
  max: 64_000,
  fail: null as null | (() => unknown),
  hold: null as Promise<void> | null,
  /* The save lands, its answer is lost. */
  deaf: false,
  unreadable: false,
  saves: [] as Save[],
  reads: 0,
  messages: [] as unknown[],
  project: null as string | null,
  sends: [] as Array<Record<string, unknown>>,
  reply: [] as unknown[],
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      me: async () => ({ uid: "me" }),
      conversations: {
        ...actual.api.conversations,
        get: async () => {
          if (server.unreadable) throw new TypeError("network error");
          return {
          id: "c1",
          endpoint_id: "e1",
          model: "test-model",
          title: "Chat",
          system_prompt_name: null,
          project_id: server.project,
          project_number: null,
          created_at: "2026-09-30T00:00:00Z",
          updated_at: "2026-09-30T00:00:00Z",
          messages: structuredClone(server.messages),
          draft: server.draft,
          draft_max_chars: server.max,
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
          } as unknown as ConversationDetail;
        },
        draft: async () => {
          server.reads += 1;
          return { draft: server.draft };
        },
        meta: async () => ({ id: "c1" }),
        availability: async () => ({ available: true, reason: null }),
        seen: async () => {},
      },
    },
    sendMessage: ((_id: string, content: string, opts: Record<string, unknown>) => {
      server.sends.push({ content, ...opts });
      return (async function* (): AsyncGenerator<StreamEvent, void, void> {
        for (const item of server.reply) {
          if (item instanceof Promise) await item;
          else if (item instanceof Error) throw item;
          else yield item as StreamEvent;
        }
      })();
    }) as unknown as typeof actual.sendMessage,
    saveDraft: async (_id: string, value: string, opts: { seen?: string; keepalive?: boolean; signal?: AbortSignal } = {}) => {
      server.saves.push({ value, seen: opts.seen, keepalive: opts.keepalive ?? false });
      if (server.hold !== null) {
        await Promise.race([
          server.hold,
          new Promise((_resolve, reject) =>
            opts.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError"))),
          ),
        ]);
      }
      if (server.fail !== null) throw server.fail();
      if ([...value].length > server.max) throw new actual.ApiError(422, "draft must be shorter");
      const stored = server.draft ?? "";
      if (opts.seen !== undefined && stored !== opts.seen && stored !== value) {
        throw new actual.ApiError(409, { error: "draft_changed", draft: server.draft });
      }
      server.draft = value === "" ? null : value;
      if (server.deaf) throw new TypeError("network error");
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
  };
});

import ChatView from "./ChatView.svelte";
import { forgetUnsent } from "./unsentMemory";

const KEY = "bungalow.unsent.c1.me";
const NETWORK = () => new TypeError("network error");
type Page = { view: ReturnType<typeof mount>; box: () => HTMLTextAreaElement; at: HTMLElement };
let pages: Page[] = [];
let visibility: DocumentVisibilityState = "visible";
let online = true;

async function pass(ms: number): Promise<void> {
  flushSync();
  await vi.advanceTimersByTimeAsync(ms);
  flushSync();
}

async function open(props: Record<string, unknown> = {}): Promise<Page> {
  const at = document.body.appendChild(document.createElement("div"));
  const view = mount(ChatView, { target: at, props: { id: "c1", onupdated: () => {}, ...props } });
  const page = { view, at, box: () => at.querySelector("textarea") as HTMLTextAreaElement };
  pages.push(page);
  await pass(20);
  return page;
}

function leave(page: Page): void {
  unmount(page.view);
  page.at.remove();
  pages = pages.filter((other) => other !== page);
}

function type(page: Page, value: string): void {
  page.box().value = value;
  page.box().dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

async function show(state: DocumentVisibilityState): Promise<void> {
  visibility = state;
  document.dispatchEvent(new Event("visibilitychange"));
  await pass(5);
}

const kept = () => JSON.parse(localStorage.getItem(KEY) ?? "null") as { text: string; seen: string } | null;
const notice = (page: Page) => page.at.querySelector(".notice.too-long")?.textContent?.trim() ?? null;

function person(id: string, content: string, at: string): Message {
  return {
    id, role: "user", content, reasoning: null, reasoning_enabled: false, reasoning_level: null,
    streamed: true, long_response: false, attachments: [], prompt_tokens: null, created_at: at, turn_id: id,
  } as unknown as Message;
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  Object.assign(server, {
    draft: null, max: 64_000, fail: null, hold: null, deaf: false, unreadable: false, saves: [], reads: 0, messages: [], project: null, sends: [], reply: [],
  });
  localStorage.clear();
  visibility = "visible";
  online = true;
  vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visibility);
  vi.spyOn(navigator, "onLine", "get").mockImplementation(() => online);
});

afterEach(() => {
  for (const page of [...pages]) leave(page);
  forgetUnsent("p1");
  document.body.innerHTML = "";
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("two pages on one chat", () => {
  it("a page left open doesn't write over what another device went on with", async () => {
    server.draft = "start";
    const old = await open();
    server.draft = "start, and much more";
    type(old, "start.");
    await pass(3000);
    expect(server.draft).toBe("start, and much more\nstart.");
    expect(old.box().value).toBe(server.draft);
  });

  it("an edit elsewhere in the text is made beside it", async () => {
    server.draft = "one\ntwo\nthree";
    const old = await open();
    server.draft = "one\ntwo\nthree\nfour";
    type(old, "ONE\ntwo\nthree");
    await pass(3000);
    expect(server.draft).toBe("ONE\ntwo\nthree\nfour");
  });

  it("the return to the tab takes up the newer draft before a key is pressed", async () => {
    server.draft = "start";
    const old = await open();
    await show("hidden");
    server.draft = "start, and much more";
    await show("visible");
    expect(old.box().value).toBe("start, and much more");
    await pass(3000);
    expect(server.saves).toEqual([]);
  });

  it("cleared or sent there: what shows here stays, and an edit saves it", async () => {
    server.draft = "hello";
    const old = await open();
    server.draft = null;
    await show("visible");
    expect(old.box().value).toBe("hello");
    type(old, "hello, and");
    await pass(3000);
    expect(server.draft).toBe("hello, and");
  });

  it("both typing without a pause: nothing goes, and each debounce saves at most twice", async () => {
    const [left, right] = [await open(), await open()];
    for (let n = 0; n < 12; n++) {
      for (const [page, mark] of [[left, "L"], [right, "R"]] as const) {
        const text = page.box().value;
        const at = text.lastIndexOf(mark);
        type(page, at < 0 ? `${text}${text === "" ? "" : "\n"}${mark}` : `${text.slice(0, at + 1)}${mark}${text.slice(at + 1)}`);
      }
      await pass(1100);
    }
    await pass(5000);
    const lines = (server.draft ?? "").split("\n");
    expect(lines.filter((line) => line.includes("L")).some((line) => line.length >= 12)).toBe(true);
    expect(lines.filter((line) => line.includes("R")).some((line) => line.length >= 12)).toBe(true);
    expect(lines.length).toBeLessThanOrEqual(6);
    expect(server.saves.length).toBeLessThanOrEqual(60);
  });
});

describe("a save that fails", () => {
  it("is tried again until it lands, and the copy kept meanwhile goes", async () => {
    const page = await open();
    server.fail = NETWORK;
    type(page, "typed offline");
    await pass(1100);
    expect(kept()).toMatchObject({ text: "typed offline", seen: "" });
    await pass(8000);
    expect(server.saves.length).toBeGreaterThanOrEqual(2);
    server.fail = null;
    await pass(20_000);
    expect(server.draft).toBe("typed offline");
    expect(kept()).toBeNull();
  });

  it("waits longer each time, a minute at most", async () => {
    const page = await open();
    server.fail = () => new ApiError(503, "busy");
    type(page, "x");
    await pass(600_000);
    expect(server.saves.length).toBeGreaterThan(8);
    expect(server.saves.length).toBeLessThan(18);
  });

  it("goes at once when the connection is back, and on return to the tab", async () => {
    const page = await open();
    server.fail = NETWORK;
    type(page, "x");
    await pass(40_000);
    server.saves = [];
    server.fail = null;
    window.dispatchEvent(new Event("online"));
    await pass(1100);
    expect(server.draft).toBe("x");
    server.fail = () => new ApiError(401, "sign in"); // no timer for that one
    type(page, "xy");
    await pass(300_000);
    expect(server.saves.filter((save) => save.value === "xy")).toHaveLength(1);
    server.fail = null;
    await show("visible");
    await pass(1100);
    expect(server.draft).toBe("xy");
  });

  it("left for another chat while offline: it is there on the next open, and only once", async () => {
    server.draft = "saved";
    const page = await open();
    server.fail = NETWORK;
    type(page, "saved, and more");
    leave(page);
    await pass(10);
    expect(kept()).toMatchObject({ text: "saved, and more", seen: "saved" });
    server.fail = null;
    const next = await open();
    expect(next.box().value).toBe("saved, and more");
    await pass(3000);
    expect(server.draft).toBe("saved, and more");
    expect(kept()).toBeNull();
  });

  it("hidden while offline, back online: saved", async () => {
    const page = await open();
    server.fail = NETWORK;
    online = false;
    type(page, "on the train");
    await show("hidden");
    expect(kept()).toMatchObject({ text: "on the train" });
    server.fail = null;
    online = true;
    await show("visible");
    await pass(1100);
    expect(server.draft).toBe("on the train");
  });

  it("comes back beside what another device saved meanwhile", async () => {
    localStorage.setItem(KEY, JSON.stringify({ text: "mine", files: [], seen: "", at: Date.now(), project: null }));
    server.draft = "theirs";
    const page = await open();
    expect(page.box().value).toBe("theirs\nmine");
  });

  it("a copy already sent, or over 30 days old, is forgotten", async () => {
    const at = Date.now();
    localStorage.setItem(KEY, JSON.stringify({ text: "went out", files: [], seen: "", at, project: null }));
    server.messages = [person("u1", "went out", new Date(at + 60_000).toISOString())];
    const page = await open();
    expect(page.box().value).toBe("");
    expect(kept()).toBeNull();
    leave(page);
    localStorage.setItem(KEY, JSON.stringify({ text: "old", files: [], seen: "", at: at - 31 * 86_400_000, project: null }));
    expect((await open()).box().value).toBe("");
    expect(kept()).toBeNull();
  });

  it("the chat is gone: nothing is kept", async () => {
    const page = await open();
    server.fail = () => new ApiError(404, "not found");
    type(page, "to nobody");
    await pass(120_000);
    expect(kept()).toBeNull();
    expect(server.saves).toHaveLength(1);
  });

  it("an encrypted project's stays out of the browser's storage", async () => {
    server.project = "p1";
    const page = await open({ encrypted: true });
    server.fail = NETWORK;
    type(page, "a secret");
    leave(page);
    await pass(10);
    expect(JSON.stringify({ ...localStorage })).not.toContain("a secret");
    server.fail = null;
    const next = await open({ encrypted: true });
    expect(next.box().value).toBe("a secret");
    server.fail = () => new ApiError(423, { error: "project_locked", project_id: "p1" });
    type(next, "a secret, longer");
    await pass(1100);
    forgetUnsent("p1");
    leave(next);
    await pass(10);
    server.fail = null;
    expect((await open({ encrypted: true })).box().value).toBe("");
  });

  it("one that hangs is given up after 20 s, and holds up no later one", async () => {
    const page = await open();
    server.hold = new Promise(() => {});
    type(page, "first");
    await pass(1100);
    type(page, "first, second");
    await pass(15_000);
    expect(server.saves).toHaveLength(1);
    server.hold = null;
    await pass(10_000);
    expect(server.draft).toBe("first, second");
  });

  it("while one hangs, hiding the tab keeps the text here first", async () => {
    const page = await open();
    server.hold = new Promise(() => {});
    type(page, "in the air");
    await pass(1100);
    expect(kept()).toBeNull();
    await show("hidden");
    expect(kept()?.text).toBe("in the air");
  });

  it("one that landed unheard is this page's own text, not another device's", async () => {
    const page = await open();
    server.deaf = true;
    type(page, "hello wor");
    await pass(1100);
    expect(server.draft).toBe("hello wor");
    type(page, "hello, wXrld");
    server.deaf = false;
    await pass(8000);
    expect(server.draft).toBe("hello, wXrld");
    expect(page.box().value).toBe("hello, wXrld");
    /* The same, found on the next open. */
    server.deaf = true;
    type(page, "again wor");
    await pass(1100);
    server.fail = NETWORK;
    type(page, "a_gain wor");
    leave(page);
    await pass(10);
    server.fail = null;
    server.deaf = false;
    expect((await open()).box().value).toBe("a_gain wor");
  });

  it("a refusal for another reason than its length doesn't say it is too long", async () => {
    const page = await open();
    server.fail = () => new ApiError(422, "no such level");
    type(page, "short");
    await pass(1100);
    expect(notice(page)).toBeNull();
    expect(kept()?.text).toBe("short");
  });

  it("never lands in the middle of a send", async () => {
    const page = await open();
    server.fail = NETWORK;
    type(page, "to send");
    await pass(1100);
    server.fail = null;
    let finish: () => void = () => {};
    server.reply = [
      { type: "content", text: "partial" },
      new Promise<void>((resolve) => (finish = resolve)),
      { type: "done", content: "whole", reasoning: null, finish_reason: "stop", prompt_tokens: null, turn_id: "u1", steps: 0 },
    ];
    server.saves = [];
    page.at.querySelector<HTMLButtonElement>("button.send")!.click();
    await pass(20);
    expect(server.sends).toHaveLength(1);
    expect(server.sends[0].draft_seen).toBe("");
    expect(kept()).toBeNull(); // it is the server's now
    window.dispatchEvent(new Event("online"));
    await show("visible");
    await pass(120_000);
    expect(server.saves).toEqual([]);
    finish();
    await pass(50);
  });
});

describe("a draft too long to save", () => {
  it("is kept here, says so, and never goes out; shortened, it is saved", async () => {
    server.max = 20;
    const page = await open();
    type(page, "a".repeat(21));
    await pass(1100);
    expect(server.saves).toEqual([]);
    expect(kept()?.text).toHaveLength(21);
    expect(notice(page)).toBe("Too long to save as a draft (20 characters). It is kept in this browser only.");
    type(page, "a".repeat(20));
    await pass(1100);
    expect(server.draft).toHaveLength(20);
    expect(notice(page)).toBeNull();
    expect(kept()).toBeNull();
  });

  it("emptied, the notice and the copy go", async () => {
    server.max = 20;
    const page = await open();
    type(page, "a".repeat(21));
    await pass(1100);
    type(page, "");
    await pass(1100);
    expect(notice(page)).toBeNull();
    expect(kept()).toBeNull();
  });

  it("where the browser doesn't store it, the notice says that instead", async () => {
    server.max = 20;
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("full", "QuotaExceededError");
    });
    const page = await open();
    type(page, "a".repeat(21));
    await pass(1100);
    expect(notice(page)).toBe(
      "Too long to save as a draft (20 characters). It is kept only until you reload or close this page.",
    );
  });

  it("a send after the tab was hidden names the last draft that was saved", async () => {
    server.max = 20;
    const page = await open();
    type(page, "short");
    await pass(1100);
    type(page, "b".repeat(30));
    await show("hidden");
    await show("visible");
    page.at.querySelector<HTMLButtonElement>("button.send")!.click();
    await pass(20);
    expect(server.sends[0].draft_seen).toBe("short");
  });
});

describe("the tab is hidden", () => {
  it("the save outlives the page; one too big for that is kept here first", async () => {
    server.draft = "s";
    const page = await open();
    type(page, "small");
    await show("hidden");
    expect(server.saves).toEqual([{ value: "small", seen: "s", keepalive: true }]);
    expect(kept()).toBeNull();
    await show("visible");
    /* With what was saved it would be over the limit: it goes without. */
    type(page, "m".repeat(40_000));
    await pass(1100);
    server.saves = [];
    type(page, "n".repeat(40_000));
    await show("hidden");
    expect(server.saves).toMatchObject([{ seen: undefined, keepalive: true }]);
    await show("visible");
    server.saves = [];
    server.hold = new Promise(() => {});
    type(page, "漢".repeat(30_000));
    await show("hidden");
    expect(server.saves).toMatchObject([{ keepalive: false }]);
    expect(kept()?.text).toHaveLength(30_000);
  });
});

it("text the server gave back but could not store is kept here and saved once it can be", async () => {
  const page = await open();
  type(page, "on a full disk");
  server.reply = [
    { type: "error", error: "disk_full", status: null, code: null, detail: "full", draft: "on a full disk", draft_unsaved: true },
  ];
  server.fail = () => new ApiError(507, { error: "disk_full", message: "full" });
  page.at.querySelector<HTMLButtonElement>("button.send")!.click();
  await pass(50);
  expect(page.box().value).toBe("on a full disk");
  expect(page.at.textContent).toContain("the server's disk is full");
  await pass(1100);
  expect(kept()?.text).toBe("on a full disk");
  server.fail = null;
  await pass(20_000);
  expect(server.draft).toBe("on a full disk");
  expect(kept()).toBeNull();
});

it("a chat that couldn't be read offers to try again", async () => {
  server.unreadable = true;
  const page = await open();
  expect(page.at.textContent).toContain("Could not load this conversation: network error.");
  server.unreadable = false;
  server.draft = "here after all";
  page.at.querySelector<HTMLButtonElement>("button.retry-load")!.click();
  await pass(50);
  expect(page.box().value).toBe("here after all");
});

it("a send that failed gives the text back and saves it as one, not beside its own autosave", async () => {
  const page = await open();
  type(page, "hello wor");
  await pass(1100);
  expect(server.draft).toBe("hello wor");
  type(page, "hello world");
  server.reply = [new ApiError(422, "no such level")];
  page.at.querySelector<HTMLButtonElement>("button.send")!.click();
  await pass(50);
  expect(page.box().value).toBe("hello world");
  await pass(3000);
  expect(server.draft).toBe("hello world");
  expect(page.box().value).toBe("hello world");
});
