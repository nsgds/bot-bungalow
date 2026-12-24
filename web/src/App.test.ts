/* Shell-level contracts of App.svelte, mounted into jsdom against a scripted
 * ./lib/api: the window-level file-drop guard (a file dropped anywhere the
 * composer does not take it must not navigate the tab away), and open() on
 * the already-active conversation being a no-op — a rebuilt view object
 * does not remount ChatView ({#key view.id} is unchanged) but flips its
 * pendingSend/pendingAttachments props mid-init(), which lost a new chat's
 * first message. The path is the real one: NewChat's composer creates the
 * conversation, ChatView's init() is held on its first GET, and the sidebar
 * row for that conversation is clicked while it waits.
 *
 * M3 adds the History-API routing: which page each path renders on a cold
 * load (reload restores), admin routes hidden from non-admins, an unknown
 * conversation id landing on a not-found state, pushState/popstate wiring,
 * and the header's inline rename. The page components other than the chat
 * and the new chat (Settings, Admin, AdminEndpoint, ProjectsHome,
 * ProjectPage) are stubbed: this suite pins what the shell renders and hands
 * them, not their insides. The "Project Mode in the shell" block covers the
 * modes, the Projects home and a project's pages; it must run before the
 * suite that resets the module graph, so its stubs share App's Svelte
 * runtime.
 *
 * M3.5 adds the pending reasoning level: NewChat's oncreated hands a fourth
 * argument (the level its composer showed, or null for the model's
 * default) that must reach ChatView as `pendingReasoningLevel` and survive
 * open() on the active id like the other two pending props. That suite
 * stubs NewChat and ChatView in a fresh module graph, so it does not wait
 * on their own M3.5 changes.
 *
 * Project Mode turned off by an admin: the mocked routes refuse with 403
 * project_mode_off and tell the shell's listener, as api.ts's hook does. */
import { clearLeaveGuard, leaveGuarded, setLeaveGuard } from "./lib/leaveGuard";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type {
  Conversation,
  ConversationDetail,
  MailSummary,
  Me,
  ModelOption,
  Project,
  SendResult,
  StreamEvent,
} from "./lib/api";

const state = vi.hoisted(() => ({
  getCalls: 0,
  listCalls: 0,
  /* Resolved by the test to let ChatView's first GET return. */
  releaseGet: () => {},
  sendCalls: [] as Array<{ content: string; opts: Record<string, unknown> }>,
  uploadCalls: 0,
  renameCalls: [] as Array<{ id: string; title: string }>,
  /* What /api/me and /api/conversations answer; set per test. */
  me: {
    uid: "u1",
    username: "u1",
    is_admin: false,
    may_create_projects: true,
    modes: { project: true },
  } as Me,
  /* The uid-scoped storage the toggles mock serves (base → value),
   * and a gate that holds every scoped read open while set. */
  scoped: {} as Record<string, string>,
  scopedGate: null as Promise<void> | null,
  list: [] as Conversation[],
  /* The props each stubbed page component was last mounted with. */
  pageProps: {} as Record<string, Record<string, unknown>>,
  /* Project Mode: what /api/projects lists, each project's chats, the rows
   * the per-conversation lookup knows, and the project calls made. */
  projects: [] as Project[],
  projectChats: {} as Record<string, Conversation[]>,
  metaRows: {} as Record<string, Conversation>,
  projectCalls: [] as string[],
  /* Projects whose chats GET answers 404 (deleted), and a gate holding
   * the per-conversation lookup open. */
  missing: [] as string[],
  metaGate: null as Promise<void> | null,
  metaCalls: [] as string[],
  /* Gates holding /api/me and the project list open, the list GETs made,
   * and a list that fails. */
  meGate: null as Promise<void> | null,
  modelsGate: null as Promise<void> | null,
  projectsGate: null as Promise<void> | null,
  projectsListCalls: 0,
  projectsFail: false,
  /* Holds the project chats GETs sent while it is set. */
  chatsGate: null as Promise<void> | null,
  /* The project chats GETs fail (no answer, not a 404) while it is set. */
  chatsFail: false,
  /* The server has Project Mode off: the project routes, a project chat's
   * and a send answer 403 project_mode_off, told to the shell's listener as
   * the real api.ts does. */
  projectOff: false,
  offListener: null as (() => void) | null,
  lockedListener: null as ((projectId: string) => void) | null,
  projectGets: 0,
  projectGetInits: [] as RequestInit[],
  meCalls: 0,
  /* Fields laid over the chat detail every GET answers (a project chat's). */
  detailExtra: {} as Partial<ConversationDetail>,
  /* What a chat's mail summary answers (by id; absent = nothing to name),
   * the GETs made, one that fails, and a gate holding them open. */
  mailSummaries: {} as Record<string, Partial<MailSummary>>,
  summaryCalls: [] as string[],
  summaryFail: false,
  summaryGate: null as Promise<void> | null,
  /* Each activity feed stream opened: push a frame (null ends it), and the
   * signal that tears it down. */
  feeds: [] as Array<{ push: (item: unknown) => void; signal: AbortSignal | undefined }>,
}));

const CONVERSATION: Conversation = {
  id: "c1",
  endpoint_id: "e1",
  model: "m1",
  title: "New chat",
  system_prompt_name: null,
  project_id: null,
  project_number: null,
  created_at: "2026-09-02T00:00:00Z",
  updated_at: "2026-09-02T00:00:00Z",
};

vi.mock("./lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./lib/api")>();
  const conversation: Conversation = {
    id: "c1",
    endpoint_id: "e1",
    model: "m1",
    title: "New chat",
    system_prompt_name: null,
    project_id: null,
    project_number: null,
    created_at: "2026-09-02T00:00:00Z",
    updated_at: "2026-09-02T00:00:00Z",
  };
  const reasoning = { shape: "switch" as const, levels: ["off", "on"], default: "off" };
  const detail: ConversationDetail = {
    ...conversation,
    messages: [],
    draft: null,
    composer_prefs: null,
    generating: false,
    vision: true,
    system_prompt: null,
    reasoning,
    reasoning_level: "off",
    reasoning_level_stale: false,
    context: {
      context_length: 32768,
      max_output_tokens: 4096,
      reserved: 4096 + 256,
      measured: null,
      added_estimate: 0,
      source: "estimate",
      image_bytes: 0,
      max_image_bytes: 452 * 1024 ** 2,
    },
    summary: null,
    compact: { kept_exchanges: null, cutoff_id: null, blocked: "too_short" },
  };
  const model: ModelOption = {
    endpoint_id: "e1",
    endpoint_name: "E",
    model: "m1",
    display_name: "Model One",
    vision: true,
    live: true,
    reasoning,
  };
  const refused = () => {
    state.offListener?.();
    return new actual.ApiError(403, {
      error: "project_mode_off",
      message: "Project Mode is turned off.",
    });
  };
  const projectChat = (id: string) =>
    (state.metaRows[id]?.project_id ?? null) !== null ||
    Object.values(state.projectChats).some((chats) => chats.some((row) => row.id === id));
  return {
    ...actual,
    onProjectModeOff: (listener: () => void) => {
      state.offListener = listener;
      return () => {
        if (state.offListener === listener) state.offListener = null;
      };
    },
    onProjectLocked: (listener: (projectId: string) => void) => {
      state.lockedListener = listener;
      return () => {
        if (state.lockedListener === listener) state.lockedListener = null;
      };
    },
    api: {
      ...actual.api,
      me: async () => {
        state.meCalls += 1;
        const answer = structuredClone(state.me);
        if (state.meGate !== null) await state.meGate;
        return answer;
      },
      models: async () => {
        if (state.modelsGate !== null) await state.modelsGate;
        return [model];
      },
      conversations: {
        ...actual.api.conversations,
        list: async () => {
          state.listCalls += 1;
          return structuredClone(state.list);
        },
        create: async () => structuredClone(conversation),
        get: async (id: string) => {
          state.getCalls += 1;
          if (state.projectOff && projectChat(id)) throw refused();
          await new Promise<void>((resolve) => (state.releaseGet = resolve));
          return structuredClone({ ...detail, ...state.detailExtra });
        },
        rename: async (id: string, title: string) => {
          state.renameCalls.push({ id, title });
          const row = state.list.find((c) => c.id === id) ?? conversation;
          return { ...row, title, updated_at: "2026-09-02T01:00:00Z" };
        },
        availability: async () => ({ available: true, reason: null }),
        mailSummary: async (id: string) => {
          state.summaryCalls.push(id);
          if (state.summaryGate !== null) await state.summaryGate;
          if (state.projectOff && projectChat(id)) throw refused();
          if (state.summaryFail) throw new actual.ApiError(502, "bad gateway");
          return { unsent: [], asked: [], questions: [], waiting: [], ...structuredClone(state.mailSummaries[id] ?? {}) };
        },
        meta: async (id: string) => {
          state.metaCalls.push(id);
          if (state.metaGate !== null) await state.metaGate;
          if (state.projectOff && projectChat(id)) throw refused();
          const row = state.metaRows[id];
          if (row === undefined) throw new actual.ApiError(404, "conversation not found");
          return structuredClone(row);
        },
      },
      projects: {
        ...actual.api.projects,
        automatic: {
          stop: async (id: string) => {
            state.projectCalls.push(`automatic stop ${id}`);
            return { auto_paused: "stopped", stopped: [] };
          },
          resume: async (id: string) => {
            state.projectCalls.push(`automatic resume ${id}`);
            return { auto_paused: null, resumed: [] };
          },
        },
        /* The answer is the server's state when the GET was sent; the gate
         * set at that moment holds only this GET's arrival. */
        list: async () => {
          state.projectsListCalls += 1;
          if (state.projectOff) throw refused();
          const answer = structuredClone(state.projects);
          const fail = state.projectsFail;
          const gate = state.projectsGate;
          if (gate !== null) await gate;
          if (fail) throw new actual.ApiError(502, "bad gateway");
          return answer;
        },
        create: async (name: string) => {
          state.projectCalls.push(`create ${name}`);
          const created: Project = {
            id: "pnew",
            name,
            created_at: "2026-09-24T00:00:00Z",
            updated_at: "2026-09-24T00:00:00Z",
            last_active: "2026-09-24T00:00:00Z",
            chat_count: 0,
          };
          return created;
        },
        rename: async (id: string, name: string) => {
          state.projectCalls.push(`rename ${id} ${name}`);
          const row = state.projects.find((p) => p.id === id)!;
          return { ...row, name };
        },
        get: async (id: string, init: RequestInit = {}) => {
          state.projectGets += 1;
          state.projectGetInits.push(init);
          if (state.projectOff) throw refused();
          return structuredClone(state.projects.find((p) => p.id === id)!);
        },
        conversations: async (id: string) => {
          state.projectCalls.push(`chats ${id}`);
          if (state.projectOff) throw refused();
          const missing = state.missing.includes(id);
          const answer = structuredClone(state.projectChats[id] ?? []);
          const gate = state.chatsGate;
          const fail = state.chatsFail;
          if (gate !== null) await gate;
          if (missing) throw new actual.ApiError(404, "project not found");
          if (fail) throw new actual.ApiError(502, "bad gateway");
          return answer;
        },
      },
      attachments: {
        upload: async () => {
          state.uploadCalls += 1;
          return {
            id: `up${state.uploadCalls}`,
            kind: "text" as const,
            filename: "f.txt",
            mime: "text/plain",
            size: 1,
            source_id: null,
            page: null,
            token_estimate: 1,
            context_length: 8192,
          };
        },
      },
    },
    sendMessage: ((_id: string, content: string, opts: { stream: boolean }) => {
      state.sendCalls.push({ content, opts });
      if (state.projectOff) {
        if (!opts.stream) return Promise.reject(refused());
        return (async function* () {
          throw refused();
        })();
      }
      const done: StreamEvent = {
        type: "done",
        content: "ok",
        reasoning: null,
        finish_reason: "stop",
        prompt_tokens: null,
      };
      if (opts.stream) {
        return (async function* () {
          yield done;
        })();
      }
      const result: SendResult = {
        user_message: {
          id: "m1",
          role: "user",
          content,
          attachments: [],
          reasoning: null,
          reasoning_level: "off",
          reasoning_enabled: false,
          streamed: false,
          long_response: false,
          prompt_tokens: null,
          created_at: "2026-09-02T00:00:00Z",
        },
        assistant_message: {
          id: "m2",
          role: "assistant",
          content: "ok",
          attachments: [],
          reasoning: null,
          reasoning_level: "off",
          reasoning_enabled: false,
          streamed: false,
          long_response: false,
          prompt_tokens: 12,
          created_at: "2026-09-02T00:00:00Z",
          finish_reason: "stop",
        },
        notices: [],
      };
      return Promise.resolve(result);
    }) as typeof actual.sendMessage,
    reattachStream: (() =>
      (async function* () {
        /* nothing in flight */
      })()) as typeof actual.reattachStream,
    activityStream: ((signal?: AbortSignal) => {
      const queue: unknown[] = [];
      let wake: (() => void) | null = null;
      const push = (item: unknown) => {
        queue.push(item);
        wake?.();
      };
      signal?.addEventListener("abort", () => push(new DOMException("aborted", "AbortError")));
      state.feeds.push({ push, signal });
      return (async function* () {
        for (;;) {
          while (queue.length === 0) await new Promise<void>((resolve) => (wake = resolve));
          wake = null;
          const item = queue.shift();
          if (item === null) return;
          if (item instanceof DOMException) throw item;
          yield item as never;
        }
      })();
    }) as typeof actual.activityStream,
    saveDraft: vi.fn(async () => undefined),
  };
});

vi.mock("./lib/toggles", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./lib/toggles")>();
  return {
    ...actual,
    loadToggles: () => ({ ...actual.DEFAULT_TOGGLES }),
    loadSettings: async () => null,
    loadStoredToggles: async () => ({ ...actual.DEFAULT_TOGGLES }),
    saveToggles: () => {},
    readScopedItem: async (base: string) => {
      if (state.scopedGate !== null) await state.scopedGate;
      return state.scoped[base] ?? null;
    },
    writeScopedItem: async (base: string, value: string | null) => {
      if (value === null) delete state.scoped[base];
      else state.scoped[base] = value;
    },
  };
});

/* A page stub is a hand-written Svelte 5 component function: one node built
 * through the runtime's own template factory (so the block that mounted it
 * can tear it down) and a record of the props it was handed. The internal
 * module ships no types; these two functions are all that is used. */
interface Runtime {
  from_html: (html: string) => () => Node;
  append: (anchor: Node, dom: Node) => void;
}

async function pageStub(name: string) {
  // @ts-expect-error -- svelte/internal/client is untyped
  const runtime: Runtime = await import("svelte/internal/client");
  const root = runtime.from_html(`<div class="page-stub" data-page="${name}"></div>`);
  return {
    default: (anchor: Text, props: Record<string, unknown>) => {
      state.pageProps[name] = props;
      runtime.append(anchor, root());
    },
  };
}

vi.mock("./lib/Settings.svelte", () => pageStub("settings"));
vi.mock("./lib/Admin.svelte", () => pageStub("admin"));
vi.mock("./lib/AdminDisk.svelte", () => pageStub("admin-disk"));
vi.mock("./lib/AdminEndpoint.svelte", () => pageStub("admin-endpoint"));
vi.mock("./lib/ProjectPage.svelte", () => pageStub("project"));
vi.mock("./lib/ProjectsHome.svelte", () => pageStub("projects-home"));
vi.mock("./lib/NewProjectPage.svelte", () => pageStub("new-project"));

import App from "./App.svelte";

/* jsdom has no matchMedia; Sidebar's drawer-layout effect needs one. */
Object.defineProperty(window, "matchMedia", {
  configurable: true,
  value: (media: string) => ({
    media,
    matches: false,
    addEventListener: () => {},
    removeEventListener: () => {},
  }),
});

let component: Record<string, unknown> | null = null;

async function until(cond: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < 400; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

function attachButton(): HTMLButtonElement | null {
  return document.querySelector<HTMLButtonElement>('button[aria-label="Attach files"]');
}

function page(name: string): HTMLElement | null {
  return document.querySelector<HTMLElement>(`.page-stub[data-page="${name}"]`);
}

/* Mount and wait for the new-chat composer to unlock (models + uid landed). */
async function mountApp(): Promise<void> {
  component = mount(App, { target: document.body });
  await until(() => attachButton()?.disabled === false, "the new-chat composer to unlock");
}

/* Mount at a path (a cold load / reload) and wait for the boot fetches. */
async function mountAt(path: string): Promise<void> {
  history.replaceState(null, "", path);
  component = mount(App, { target: document.body });
  await until(() => state.listCalls >= 1, "the boot list fetch");
  await until(() => document.querySelector("footer .user")?.textContent === "u1", "identity");
}

/* jsdom has no DragEvent; a cancelable Event with a hand-made dataTransfer
 * carries what the guard reads (types at dragover, files at drop). */
function dragEvent(
  type: "dragover" | "drop",
  transfer: { types?: string[]; files?: File[] } | null,
): Event & { dataTransfer: { dropEffect: string } | null } {
  const event = new Event(type, { bubbles: true, cancelable: true });
  const dataTransfer =
    transfer === null
      ? null
      : { types: transfer.types ?? [], files: transfer.files ?? [], dropEffect: "copy" };
  Object.defineProperty(event, "dataTransfer", { value: dataTransfer });
  return event as Event & { dataTransfer: { dropEffect: string } | null };
}

function typeText(text: string): void {
  /* The composer's, not NewChat's prompt-preview textarea, which
   * precedes it in the DOM. */
  const textarea = document.querySelector(".composer textarea");
  if (textarea === null) throw new Error("no textarea");
  textarea.value = text;
  textarea.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

function click(selector: string): void {
  const element = document.querySelector<HTMLElement>(selector);
  if (element === null) throw new Error(`no element for ${selector}`);
  element.click();
  flushSync();
}

/* The header's trail: each ancestor's label and href. */
function trail(): Array<[string, string | null]> {
  return [...document.querySelectorAll<HTMLAnchorElement>('header nav.trail[aria-label="Breadcrumb"] li a')].map(
    (link) => [link.textContent?.trim() ?? "", link.getAttribute("href")],
  );
}

function key(element: Element, key: string): void {
  element.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }));
  flushSync();
}

beforeEach(() => {
  document.body.innerHTML = "";
  history.replaceState(null, "", "/");
  state.getCalls = 0;
  state.listCalls = 0;
  state.releaseGet = () => {};
  state.sendCalls = [];
  state.uploadCalls = 0;
  state.renameCalls = [];
  state.me = {
    uid: "u1",
    username: "u1",
    is_admin: false,
    may_create_projects: true,
    modes: { project: true },
  };
  state.scoped = {};
  state.scopedGate = null;
  document.documentElement.removeAttribute("data-sidebar");
  localStorage.removeItem("bungalow.sidebar");
  state.list = [];
  state.pageProps = {};
  state.projects = [];
  state.projectChats = {};
  state.detailExtra = {};
  state.metaRows = {};
  state.projectCalls = [];
  state.missing = [];
  state.metaGate = null;
  state.metaCalls = [];
  state.meGate = null;
  state.projectsGate = null;
  state.projectsListCalls = 0;
  state.projectsFail = false;
  state.chatsGate = null;
  state.chatsFail = false;
  state.projectOff = false;
  state.offListener = null;
  state.lockedListener = null;
  state.meCalls = 0;
  state.mailSummaries = {};
  state.summaryCalls = [];
  state.summaryFail = false;
  state.summaryGate = null;
  state.feeds = [];
});

afterEach(async () => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  /* A history.back() the app left pending lands now, with no listener,
   * not in the next test. */
  await new Promise((resolve) => setTimeout(resolve, 10));
});

describe("window-level file-drop guard", () => {
  it("cancels a file dragover/drop outside any accepting composer", async () => {
    await mountApp();
    const file = new File(["x"], "x.txt", { type: "text/plain" });
    const over = dragEvent("dragover", { types: ["Files"] });
    document.body.dispatchEvent(over);
    expect(over.defaultPrevented).toBe(true);
    /* No-drop feedback where nothing accepts it. */
    expect(over.dataTransfer?.dropEffect).toBe("none");
    const drop = dragEvent("drop", { types: ["Files"], files: [file] });
    document.body.dispatchEvent(drop);
    expect(drop.defaultPrevented).toBe(true);
  });

  it("leaves text and link drags alone (control), and is gone after unmount", async () => {
    await mountApp();
    const text = dragEvent("drop", { types: ["text/plain", "text/uri-list"] });
    document.body.dispatchEvent(text);
    expect(text.defaultPrevented).toBe(false);
    const bare = dragEvent("drop", null);
    document.body.dispatchEvent(bare);
    expect(bare.defaultPrevented).toBe(false);

    unmount(component!);
    component = null;
    const after = dragEvent("drop", { types: ["Files"], files: [new File(["x"], "x.txt")] });
    document.body.dispatchEvent(after);
    expect(after.defaultPrevented).toBe(false);
  });

  it("does not interfere with the composer's own accepting drop", async () => {
    await mountApp();
    const composer = document.querySelector(".composer");
    if (composer === null) throw new Error("no composer");
    const file = new File(["x"], "dropped.txt", { type: "text/plain" });
    const drop = dragEvent("drop", { types: ["Files"], files: [file] });
    composer.dispatchEvent(drop);
    expect(drop.defaultPrevented).toBe(true);
    await until(() => state.uploadCalls === 1, "the composer to upload the dropped file");
    /* The guard saw the event as already handled: the copy effect stands. */
    const over = dragEvent("dragover", { types: ["Files"] });
    composer.dispatchEvent(over);
    expect(over.defaultPrevented).toBe(true);
    expect(over.dataTransfer?.dropEffect).toBe("copy");
  });
});

describe("open() on the active conversation", () => {
  it("is a no-op: ChatView is not rebuilt and the pending first message still goes out", async () => {
    await mountApp();
    typeText("hello");
    (document.querySelector("button.send") as HTMLButtonElement).click();
    /* NewChat created the row and handed over; ChatView is now inside its
     * first GET, which the mock holds open. */
    await until(() => state.getCalls === 1, "ChatView's init GET");
    const chat = document.querySelector(".chat");
    expect(chat).not.toBeNull();
    /* The URL followed the hand-over (deep-linkable from here on). */
    expect(location.pathname).toBe("/c/c1");
    const row = document.querySelector<HTMLElement>(".row.active .title");
    if (row === null) throw new Error("the new conversation is not the active sidebar row");
    expect(row.textContent?.trim()).toBe("New chat");
    row.click();
    flushSync();
    /* Same instance — the DOM node survives the click. */
    expect(document.querySelector(".chat")).toBe(chat);

    state.releaseGet();
    await until(() => state.sendCalls.length === 1, "the pending first message to be sent");
    expect(state.sendCalls[0]?.content).toBe("hello");
    expect(document.querySelector(".chat")).toBe(chat);
  });
});

describe("routes on a cold load", () => {
  it("/ renders the new chat", async () => {
    await mountAt("/");
    await until(() => attachButton() !== null, "the new-chat composer");
    expect(document.querySelector("h1")?.textContent).toBe("New chat");
    expect(document.querySelector(".page-stub")).toBeNull();
  });

  it("/c/<id> opens that conversation: ChatView, active row, title, model and prompt chips", async () => {
    state.list = [{ ...CONVERSATION, title: "Roof plans", system_prompt_name: "Terse" }];
    await mountAt("/c/c1");
    await until(() => state.getCalls === 1, "ChatView's init GET");
    expect(document.querySelector(".chat")).not.toBeNull();
    expect(document.querySelector(".row.active .title")?.textContent?.trim()).toBe("Roof plans");
    expect(document.querySelector("header h1")?.textContent?.trim()).toBe("Roof plans");
    const chips = [...document.querySelectorAll("header .chip")].map((c) => c.textContent?.trim());
    expect(chips).toEqual(["Model One", "▸ Terse"]);
    /* No prompt chip without a pinned prompt. */
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.list = [{ ...CONVERSATION }];
    state.getCalls = 0;
    state.listCalls = 0;
    await mountAt("/c/c1");
    await until(() => state.getCalls === 1, "ChatView's init GET");
    expect(
      [...document.querySelectorAll("header .chip")].map((c) => c.textContent?.trim()),
    ).toEqual(["Model One"]);
  });

  it("/c/<unknown> refetches the list once, then shows not-found offering a new chat", async () => {
    state.list = [{ ...CONVERSATION }];
    await mountAt("/c/nope");
    await until(() => document.querySelector(".notfound") !== null, "the not-found state");
    /* The boot list plus one re-check. ChatView mounted from the route in
     * the meantime (a valid deep link must not wait on the sidebar) and is
     * gone now. */
    expect(state.listCalls).toBe(2);
    expect(document.querySelector(".chat")).toBeNull();
    expect(document.querySelector("header h1")?.textContent).toBe("Not found");
    expect(document.querySelector(".row.active")).toBeNull();
    click(".notfound button");
    expect(location.pathname).toBe("/");
    await until(() => attachButton() !== null, "the new-chat composer");
    expect(document.querySelector(".notfound")).toBeNull();
  });

  it("/settings renders the settings page with me + a working navigate", async () => {
    await mountAt("/settings");
    await until(() => page("settings") !== null, "the settings page");
    expect(document.querySelector("header h1")?.textContent).toBe("Settings");
    const props = state.pageProps.settings;
    expect((props.me as Me).uid).toBe("u1");
    expect(typeof props.navigate).toBe("function");
    (props.navigate as (path: string) => void)("/");
    flushSync();
    expect(location.pathname).toBe("/");
    await until(() => attachButton() !== null, "the new-chat composer");
    expect(page("settings")).toBeNull();
  });

  it("/admin and /admin/endpoints/<id> render for an admin, with the endpoint id", async () => {
    state.me = {
      uid: "u1",
      username: "u1",
      is_admin: true,
      may_create_projects: true,
      modes: { project: true },
    };
    await mountAt("/admin");
    await until(() => page("admin") !== null, "the admin page");
    expect((state.pageProps.admin.me as Me).is_admin).toBe(true);
    (state.pageProps.admin.navigate as (path: string) => void)("/admin/endpoints/e%201");
    flushSync();
    expect(location.pathname).toBe("/admin/endpoints/e%201");
    await until(() => page("admin-endpoint") !== null, "the endpoint page");
    expect(page("admin")).toBeNull();
    expect(state.pageProps["admin-endpoint"].endpointId).toBe("e 1");
  });

  it("the admin pages are titled by a trail: Settings › Admin, Settings › Admin › the endpoint's name", async () => {
    state.me = {
      uid: "u1",
      username: "u1",
      is_admin: true,
      may_create_projects: true,
      modes: { project: true },
    };
    await mountAt("/admin");
    await until(() => page("admin") !== null, "the admin page");
    expect(trail()).toEqual([["Settings", "/settings"]]);
    expect(document.querySelector("header nav.trail + h1")?.textContent).toBe("Admin");

    (state.pageProps.admin.navigate as (path: string) => void)("/admin/endpoints/e1");
    await until(() => page("admin-endpoint") !== null, "the endpoint page");
    expect(trail()).toEqual([
      ["Settings", "/settings"],
      ["Admin", "/admin"],
    ]);
    const heading = () => document.querySelector("header h1")?.textContent;
    expect(heading()).toBe("Endpoint");
    const onname = state.pageProps["admin-endpoint"].onname as (id: string, name: string | null) => void;
    /* Another endpoint's report (a stale page) changes nothing. */
    onname("e2", "Other");
    flushSync();
    expect(heading()).toBe("Endpoint");
    onname("e1", "Box");
    flushSync();
    expect(heading()).toBe("Box");
    onname("e1", null);
    flushSync();
    expect(heading()).toBe("Endpoint");

    /* A crumb routes in-app. */
    click('header nav.trail a[href="/admin"]');
    expect(location.pathname).toBe("/admin");
    await until(() => page("admin") !== null, "the admin page again");
  });

  it("/admin/disk is the Disk page under Settings › Admin, handed `me`, reached from Admin and left by its crumb", async () => {
    state.me = {
      uid: "u1",
      username: "u1",
      is_admin: true,
      may_create_projects: true,
      modes: { project: false },
    };
    await mountAt("/admin/disk");
    await until(() => page("admin-disk") !== null, "the disk page");
    expect(trail()).toEqual([
      ["Settings", "/settings"],
      ["Admin", "/admin"],
    ]);
    expect(document.querySelector("header nav.trail + h1")?.textContent).toBe("Disk");
    expect((state.pageProps["admin-disk"].me as Me).modes.project).toBe(false);
    /* Neither mode's page: the off page never replaces it. */
    expect(document.querySelector(".off-page")).toBeNull();

    click('header nav.trail a[href="/admin"]');
    expect(location.pathname).toBe("/admin");
    await until(() => page("admin") !== null, "the admin page");
    expect(page("admin-disk")).toBeNull();
    (state.pageProps.admin.navigate as (path: string) => void)("/admin/disk");
    flushSync();
    expect(location.pathname).toBe("/admin/disk");
    await until(() => page("admin-disk") !== null, "the disk page again");
    expect(document.activeElement).toBe(document.querySelector("header.topbar"));
  });

  it("/admin/disk for a non-admin is replaced by /, on a cold load and in-app", async () => {
    await mountAt("/admin/disk");
    await until(() => attachButton() !== null, "the new-chat composer");
    expect(location.pathname).toBe("/");
    expect(page("admin-disk")).toBeNull();
    (component as { navigate: (path: string) => void }).navigate("/admin/disk");
    flushSync();
    expect(location.pathname).toBe("/");
    expect(page("admin-disk")).toBeNull();
  });

  it("M5.4: the endpoint page's panel rides the URL — pushed, no remount, popstate and replace both reach the prop", async () => {
    state.me = {
      uid: "u1",
      username: "u1",
      is_admin: true,
      may_create_projects: true,
      modes: { project: true },
    };
    await mountAt("/admin/endpoints/e1");
    await until(() => page("admin-endpoint") !== null, "the endpoint page");
    const node = page("admin-endpoint");
    const props = state.pageProps["admin-endpoint"];
    const nav = props.navigate as (path: string, mode?: "push" | "replace") => void;
    expect(props.panel).toBeNull();
    const depth = history.length;

    nav("/admin/endpoints/e1/wizard/beta");
    flushSync();
    expect(location.pathname).toBe("/admin/endpoints/e1/wizard/beta");
    expect(history.length).toBe(depth + 1);
    /* Same route: the page was not rebuilt, only its prop changed — and no
     * focus move (the panel takes focus itself). */
    expect(page("admin-endpoint")).toBe(node);
    expect(props.panel).toEqual({ kind: "wizard", model: "beta" });
    expect(document.activeElement).toBe(document.body);

    /* Back closes the panel: popstate lands on the bare route. */
    history.back();
    await until(() => location.pathname === "/admin/endpoints/e1", "the bare URL");
    window.dispatchEvent(new PopStateEvent("popstate"));
    flushSync();
    expect(props.panel).toBeNull();
    expect(page("admin-endpoint")).toBe(node);

    /* A probe panel opened, then closed by REPLACE (a deep-linked panel's
     * path): no extra history entry either way. */
    nav("/admin/endpoints/e1/probe/beta");
    flushSync();
    expect(props.panel).toEqual({ kind: "probe", model: "beta" });
    const depthOpen = history.length;
    nav("/admin/endpoints/e1", "replace");
    flushSync();
    expect(location.pathname).toBe("/admin/endpoints/e1");
    expect(history.length).toBe(depthOpen);
    expect(props.panel).toBeNull();
    expect(page("admin-endpoint")).toBe(node);
  });

  it("/admin for a non-admin is replaced by / and renders nothing of the admin UI", async () => {
    await mountAt("/admin");
    await until(() => attachButton() !== null, "the new-chat composer");
    expect(location.pathname).toBe("/");
    expect(page("admin")).toBeNull();
    /* And in-app navigation is refused the same way. */
    (component as { navigate: (path: string) => void }).navigate("/admin/endpoints/e1");
    flushSync();
    expect(location.pathname).toBe("/");
    expect(page("admin-endpoint")).toBeNull();
  });

  it("a path that is not ours becomes / (URL included)", async () => {
    await mountAt("/nope/x");
    await until(() => attachButton() !== null, "the new-chat composer");
    expect(location.pathname).toBe("/");
  });
});

describe("in-app navigation", () => {
  it("gear → /settings, brand → /, sidebar row → /c/<id>; each a history entry, popstate restores", async () => {
    state.list = [{ ...CONVERSATION }];
    await mountAt("/");
    await until(() => attachButton() !== null, "the new-chat composer");
    const depth = history.length;

    click('a[aria-label="Settings"]');
    expect(location.pathname).toBe("/settings");
    expect(history.length).toBe(depth + 1);
    await until(() => page("settings") !== null, "the settings page");
    /* The pane changed under the user: focus moves to the top bar (its
     * heading names the page) rather than staying on the gear. */
    await until(() => document.activeElement === document.querySelector("header.topbar"), "focus");

    click(".brand");
    expect(location.pathname).toBe("/");
    expect(history.length).toBe(depth + 2);
    await until(() => attachButton() !== null, "the new-chat composer");
    expect(page("settings")).toBeNull();

    click(".row .title");
    expect(location.pathname).toBe("/c/c1");
    expect(history.length).toBe(depth + 3);
    await until(() => state.getCalls === 1, "ChatView's init GET");
    expect(document.querySelector(".row.active .title")).not.toBeNull();

    /* Back: the browser moves the URL, the app follows the event. */
    history.replaceState(null, "", "/settings");
    window.dispatchEvent(new PopStateEvent("popstate"));
    flushSync();
    await until(() => page("settings") !== null, "the settings page after Back");
    expect(document.querySelector(".chat")).toBeNull();
    expect(document.querySelector(".row.active")).toBeNull();
    expect(history.length).toBe(depth + 3);
  });

  it("M17 leave guard: a declined navigation or Back changes nothing; accepting asks once and clears it", async () => {
    await mountAt("/");
    await until(() => attachButton() !== null, "the new-chat composer");
    const asked: string[] = [];
    let reply = false;
    vi.stubGlobal("confirm", (question: string) => {
      asked.push(question);
      return reply;
    });
    const guard = { dirty: () => true, message: () => "Discard your changes to a.txt?", state: () => "a" };
    setLeaveGuard(guard);
    const depth = history.length;

    click('a[aria-label="Settings"]');
    expect(location.pathname).toBe("/");
    expect(history.length).toBe(depth);
    expect(asked).toEqual(["Discard your changes to a.txt?"]);

    /* Back declined: the browser moved the URL; the app puts it back. */
    history.replaceState(null, "", "/settings");
    window.dispatchEvent(new PopStateEvent("popstate"));
    flushSync();
    expect(location.pathname).toBe("/");
    expect(page("settings")).toBeNull();
    expect(asked).toHaveLength(2);

    reply = true;
    click('a[aria-label="Settings"]');
    expect(location.pathname).toBe("/settings");
    expect(asked).toHaveLength(3);
    expect(leaveGuarded()).toBe(true);
    click(".brand");
    expect(location.pathname).toBe("/");
    expect(asked).toHaveLength(3);
    clearLeaveGuard(guard);
  });

  it("navigating to the current page pushes nothing and moves no focus", async () => {
    await mountAt("/settings");
    await until(() => page("settings") !== null, "the settings page");
    /* The cold-load resolve did not steal focus either. */
    expect(document.activeElement).toBe(document.body);
    const depth = history.length;
    const gear = document.querySelector<HTMLAnchorElement>('a[aria-label="Settings"]');
    if (gear === null) throw new Error("no gear");
    gear.focus();
    gear.click();
    flushSync();
    expect(location.pathname).toBe("/settings");
    expect(history.length).toBe(depth);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.activeElement).toBe(gear);
  });

  it("modified clicks on sidebar links are left to the browser", async () => {
    state.list = [{ ...CONVERSATION }];
    await mountAt("/");
    await until(() => attachButton() !== null, "the new-chat composer");
    const row = document.querySelector<HTMLAnchorElement>(".row .title");
    if (row === null) throw new Error("no row");
    expect(row.getAttribute("href")).toBe("/c/c1");
    const event = new MouseEvent("click", { bubbles: true, cancelable: true, ctrlKey: true });
    row.dispatchEvent(event);
    flushSync();
    expect(event.defaultPrevented).toBe(false);
    expect(location.pathname).toBe("/");
    expect(state.getCalls).toBe(0);
  });
});

describe("desktop sidebar collapse", () => {
  const show = () => document.querySelector<HTMLButtonElement>("header button.sidebar-show");
  const hide = () => document.querySelector<HTMLButtonElement>(".sidebar button.sidebar-hide")!;
  const aside = () => document.querySelector<HTMLElement>(".sidebar")!;
  const drawerMedia = (matches: boolean) =>
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: (media: string) => ({
        media,
        matches: matches && media.includes("760"),
        addEventListener: () => {},
        removeEventListener: () => {},
      }),
    });

  it("a hide made before the scoped read lands is not reverted by it (a review's race)", async () => {
    let release: () => void = () => {};
    state.scopedGate = new Promise<void>((resolve) => (release = resolve));
    await mountAt("/");
    hide().click();
    flushSync();
    expect(aside().hasAttribute("hidden")).toBe(true);
    /* The boot read now lands with "no key" — and must NOT undo the click
     * or erase the hint it wrote. */
    release();
    state.scopedGate = null;
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(aside().hasAttribute("hidden")).toBe(true);
    expect(localStorage.getItem("bungalow.sidebar")).toBe("collapsed");
    await until(() => state.scoped["bungalow.sidebarCollapsed"] === "1", "the scoped write");
  });

  it("the saved choice landing after boot moves focus off the control it takes away", async () => {
    /* The hint said hidden (another user); this user never hid it. */
    let release: () => void = () => {};
    state.scopedGate = new Promise<void>((resolve) => (release = resolve));
    document.documentElement.setAttribute("data-sidebar", "collapsed");
    await mountAt("/");
    show()!.focus();
    release();
    state.scopedGate = null;
    await until(() => !aside().hasAttribute("hidden"), "shown for this user");
    await until(() => document.activeElement === hide(), "focus on Hide");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";

    /* The hint said shown; this user hid it, and focus is in the sidebar. */
    state.scopedGate = new Promise<void>((resolve) => (release = resolve));
    document.documentElement.removeAttribute("data-sidebar");
    localStorage.removeItem("bungalow.sidebar");
    state.scoped = { "bungalow.sidebarCollapsed": "1" };
    state.listCalls = 0;
    await mountAt("/");
    hide().focus();
    release();
    state.scopedGate = null;
    await until(() => aside().hasAttribute("hidden"), "hidden for this user");
    await until(() => document.activeElement === show(), "focus on Show");
  });

  it("a hint painted hidden is hidden from the first render, with Show in the top bar", async () => {
    document.documentElement.setAttribute("data-sidebar", "collapsed");
    state.scoped = { "bungalow.sidebarCollapsed": "1" };
    history.replaceState(null, "", "/");
    component = mount(App, { target: document.body });
    flushSync();
    expect(aside().hasAttribute("hidden")).toBe(true);
    expect(show()).not.toBeNull();
  });

  it("Hide on desktop hides the aside with focus on Show; Show brings it back with focus on Hide; per uid with the hint", async () => {
    await mountAt("/");
    /* Shown: nothing in the top bar to show it with. */
    expect(show()).toBeNull();
    expect(aside().hasAttribute("hidden")).toBe(false);
    expect(hide().getAttribute("aria-label")).toBe("Hide sidebar");
    hide().focus();
    hide().click();
    flushSync();
    expect(aside().hasAttribute("hidden")).toBe(true);
    await until(() => document.activeElement === show(), "focus on Show");
    expect(show()!.getAttribute("aria-label")).toBe("Show sidebar");
    expect(show()!.getAttribute("aria-controls")).toBe("sidebar");
    /* It only ever shows, so it has no toggle state. */
    expect(show()!.hasAttribute("aria-expanded")).toBe(false);
    expect(document.documentElement.getAttribute("data-sidebar")).toBe("collapsed");
    expect(localStorage.getItem("bungalow.sidebar")).toBe("collapsed");
    await until(() => state.scoped["bungalow.sidebarCollapsed"] === "1", "the scoped write");
    /* The drawer stayed closed: on desktop the buttons are not the drawer's. */
    expect(document.querySelector(".backdrop")).toBeNull();

    show()!.click();
    flushSync();
    expect(aside().hasAttribute("hidden")).toBe(false);
    expect(show()).toBeNull();
    await until(() => document.activeElement === hide(), "focus on Hide");
    expect(document.documentElement.hasAttribute("data-sidebar")).toBe(false);
    await until(() => state.scoped["bungalow.sidebarCollapsed"] === undefined, "the scoped clear");
    hide().click();
    flushSync();
    await until(() => state.scoped["bungalow.sidebarCollapsed"] === "1", "the scoped write again");

    /* A remount for the same uid restores it — from the scoped key, not the
     * hint (the hint only bridges the first paint). */
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    localStorage.removeItem("bungalow.sidebar");
    document.documentElement.removeAttribute("data-sidebar");
    state.listCalls = 0;
    await mountAt("/");
    await until(() => aside().hasAttribute("hidden"), "the restored hide");
    expect(show()).not.toBeNull();
    expect(document.documentElement.getAttribute("data-sidebar")).toBe("collapsed");

    /* Another uid on the same browser: the hint painted it hidden, then that
     * user's own (absent) choice shows it. */
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.scoped = {};
    state.me = {
      uid: "u2",
      username: "u2",
      is_admin: false,
      may_create_projects: true,
      modes: { project: true },
    };
    state.listCalls = 0;
    history.replaceState(null, "", "/");
    component = mount(App, { target: document.body });
    await until(() => document.querySelector("footer .user")?.textContent === "u2", "the other user");
    await until(() => !aside().hasAttribute("hidden"), "shown for the other user");
    expect(show()).toBeNull();
    expect(document.documentElement.hasAttribute("data-sidebar")).toBe(false);
  });

  it("in the drawer: Show opens it onto its Hide; Hide and the backdrop close it onto Show; Show while open refocuses Hide", async () => {
    const desktop = window.matchMedia;
    drawerMedia(true);
    try {
      await mountAt("/");
      expect(show()).not.toBeNull();
      expect(show()!.hasAttribute("aria-expanded")).toBe(false);
      show()!.click();
      flushSync();
      expect(aside().classList.contains("open")).toBe(true);
      await until(() => document.activeElement === hide(), "focus on the drawer's Hide");
      hide().click();
      flushSync();
      expect(aside().classList.contains("open")).toBe(false);
      await until(() => document.activeElement === show(), "focus back on Show");

      show()!.click();
      flushSync();
      const backdrop = document.querySelector<HTMLButtonElement>(".backdrop")!;
      expect(backdrop.getAttribute("aria-label")).toBe("Hide sidebar");
      /* A pointer target: the drawer's Hide is the keyboard path. */
      expect(backdrop.getAttribute("tabindex")).toBe("-1");
      backdrop.click();
      flushSync();
      expect(aside().classList.contains("open")).toBe(false);
      await until(() => document.activeElement === show(), "focus on Show after the backdrop");

      show()!.click();
      flushSync();
      await until(() => document.activeElement === hide(), "focus on Hide");
      show()!.focus();
      show()!.click();
      flushSync();
      expect(aside().classList.contains("open")).toBe(true);
      await until(() => document.activeElement === hide(), "focus on Hide again");
      /* The drawer, not the desktop hide: the collapsed flag is untouched. */
      expect(aside().hasAttribute("hidden")).toBe(false);
      expect(document.documentElement.getAttribute("data-sidebar")).toBeNull();
    } finally {
      Object.defineProperty(window, "matchMedia", { configurable: true, value: desktop });
    }
  });
});

describe("a model server that takes its time", () => {
  it("keeps nothing else waiting: the chats and an open chat show", async () => {
    let come: () => void = () => {};
    state.modelsGate = new Promise((resolve) => (come = resolve));
    try {
      state.list = [{ ...CONVERSATION, title: "Already here" }];
      await mountAt("/c/c1");
      await until(() => state.getCalls === 1, "the chat's own read");
      expect(document.querySelector("header h1")?.textContent?.trim()).toBe("Already here");
    } finally {
      come();
      state.modelsGate = null;
    }
  });
});

describe("header rename", () => {
  async function openChat(): Promise<void> {
    state.list = [{ ...CONVERSATION, title: "Old title" }];
    await mountAt("/c/c1");
    await until(() => state.getCalls === 1, "ChatView's init GET");
  }

  function input(): HTMLInputElement {
    const element = document.querySelector<HTMLInputElement>('input[aria-label="Conversation title"]');
    if (element === null) throw new Error("no rename input");
    return element;
  }

  function setValue(element: HTMLInputElement, value: string): void {
    element.value = value;
    element.dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
  }

  it("Enter saves through the API and updates the header and the sidebar row", async () => {
    await openChat();
    click("header h1 button");
    expect(input().value).toBe("Old title");
    setValue(input(), "  New title ");
    key(input(), "Enter");
    await until(() => state.renameCalls.length === 1, "the rename PUT");
    expect(state.renameCalls[0]).toEqual({ id: "c1", title: "New title" });
    await until(
      () => document.querySelector("header h1")?.textContent?.trim() === "New title",
      "the header to follow",
    );
    expect(document.querySelector(".row.active .title")?.textContent?.trim()).toBe("New title");
    expect(document.querySelector('input[aria-label="Conversation title"]')).toBeNull();
    /* A keyboard-ended edit hands focus back to the title, not to <body>. */
    expect(document.activeElement).toBe(document.querySelector("header h1 button"));
  });

  it("Escape returns focus to the title button; a blur leaves focus where it went", async () => {
    await openChat();
    click("header h1 button");
    await until(() => document.activeElement === input(), "the input to take focus");
    key(input(), "Escape");
    await until(
      () => document.activeElement === document.querySelector("header h1 button"),
      "focus back on the title",
    );

    click("header h1 button");
    await until(() => document.activeElement === input(), "the input to take focus again");
    const elsewhere = document.querySelector<HTMLElement>('a.gear[aria-label="Settings"]');
    if (elsewhere === null) throw new Error("no gear");
    elsewhere.focus();
    input().dispatchEvent(new FocusEvent("blur"));
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.activeElement).toBe(elsewhere);
  });

  it("blur saves; Escape, an empty title and an unchanged title cancel without a request", async () => {
    await openChat();
    click('button[aria-label="Rename conversation"]');
    setValue(input(), "Changed");
    key(input(), "Escape");
    expect(document.querySelector('input[aria-label="Conversation title"]')).toBeNull();
    expect(document.querySelector("header h1")?.textContent?.trim()).toBe("Old title");

    click("header h1 button");
    setValue(input(), "   ");
    key(input(), "Enter");
    expect(document.querySelector('input[aria-label="Conversation title"]')).toBeNull();

    click("header h1 button");
    key(input(), "Enter");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(state.renameCalls).toEqual([]);

    click("header h1 button");
    setValue(input(), "Blurred");
    input().dispatchEvent(new FocusEvent("blur"));
    flushSync();
    await until(() => state.renameCalls.length === 1, "the rename PUT on blur");
    expect(state.renameCalls[0]).toEqual({ id: "c1", title: "Blurred" });
  });

  it("Back during an edit renames the chat it was started on, not the one it lands on", async () => {
    state.list = [
      { ...CONVERSATION, title: "Chat A" },
      { ...CONVERSATION, id: "c2", title: "Chat B" },
    ];
    await mountAt("/c/c2");
    click('a[href="/c/c1"]');
    await until(() => document.querySelector("header h1")?.textContent?.trim() === "Chat A", "chat A");
    click("header h1 button");
    setValue(input(), "Meant for A");
    history.replaceState(null, "", "/c/c2");
    window.dispatchEvent(new PopStateEvent("popstate"));
    await until(() => state.renameCalls.length > 0, "the rename");
    expect(state.renameCalls).toEqual([{ id: "c1", title: "Meant for A" }]);
    expect(document.querySelector("header h1")?.textContent?.trim()).toBe("Chat B");
  });
});

describe("Project Mode in the shell", () => {
  const GARDEN: Project = {
    id: "p1",
    name: "Garden",
    created_at: "2026-09-20T00:00:00Z",
    updated_at: "2026-09-20T00:00:00Z",
    last_active: "2026-09-20T00:00:00Z",
    chat_count: 1,
  };
  const BEDS: Conversation = {
    ...CONVERSATION,
    id: "pc1",
    title: "Beds",
    project_id: "p1",
    project_number: 1,
  };

  /* The mode the switcher shows; null when it is not offered. */
  function modeValue(): string | null {
    const label = document.querySelector(".sidebar .mode-button .mode-label")?.textContent;
    if (label == null) return null;
    return label.includes("Project Mode") ? "project" : "simple";
  }

  function pickMode(value: "simple" | "project"): void {
    click(".sidebar .mode-button");
    const wanted = value === "project" ? "Project Mode" : "Simple Mode";
    const option = [...document.querySelectorAll<HTMLButtonElement>(".sidebar .mode-option")].find(
      (button) => button.textContent?.trim() === wanted,
    );
    if (option === undefined) throw new Error(`no ${wanted} option`);
    option.click();
    flushSync();
  }

  function cardMeta(): string[] {
    return [...document.querySelectorAll(".sidebar .project-card .card-meta")].map(
      (meta) => meta.textContent?.split(" · ")[0] ?? "",
    );
  }

  function projectMode(): boolean {
    return document.querySelector(".sidebar")?.classList.contains("project-mode") ?? false;
  }

  function sidebarRows(): string[] {
    return [...document.querySelectorAll(".sidebar .list .title")].map(
      (row) => row.textContent?.trim() ?? "",
    );
  }

  function cards(): string[] {
    return [...document.querySelectorAll(".sidebar .project-card .name-text")].map(
      (card) => card.textContent?.trim() ?? "",
    );
  }

  it("no switcher for a user who may not create projects and owns none", async () => {
    state.me = {
      uid: "u1",
      username: "u1",
      is_admin: false,
      may_create_projects: false,
      modes: { project: true },
    };
    state.list = [{ ...CONVERSATION }];
    await mountAt("/");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(modeValue()).toBeNull();
    expect(sidebarRows()).toEqual(["New chat"]);
  });

  it("an owner outside the group still reaches Project Mode (nothing is stranded)", async () => {
    state.me = {
      uid: "u1",
      username: "u1",
      is_admin: false,
      may_create_projects: false,
      modes: { project: true },
    };
    state.projects = [GARDEN];
    await mountAt("/");
    await until(() => modeValue() === "simple", "the switcher");
    pickMode("project");
    expect(location.pathname).toBe("/p");
    expect(cards()).toEqual(["Garden"]);
    expect(document.querySelector('.sidebar .new[aria-label="New project"]')).toBeNull();
    await until(() => page("projects-home") !== null, "the Projects home");
    expect(state.pageProps["projects-home"].canCreate).toBe(false);
  });

  it("picking a mode goes to its home; the logo goes to the current mode's home", async () => {
    state.projects = [GARDEN];
    state.list = [{ ...CONVERSATION }];
    await mountAt("/c/c1");
    await until(() => modeValue() === "simple", "Simple Mode");
    expect(projectMode()).toBe(false);
    const depth = history.length;
    pickMode("project");
    expect(location.pathname).toBe("/p");
    expect(history.length).toBe(depth + 1);
    await until(() => page("projects-home") !== null, "the Projects home");
    expect(document.querySelector("header h1")?.textContent).toBe("Projects");
    expect(projectMode()).toBe(true);
    expect(cards()).toEqual(["Garden"]);
    click(".brand");
    expect(location.pathname).toBe("/p");
    pickMode("simple");
    expect(location.pathname).toBe("/");
    expect(modeValue()).toBe("simple");
    expect(sidebarRows()).toEqual(["New chat"]);
    click(".brand");
    expect(location.pathname).toBe("/");
  });

  it("picking the mode already at its home keeps focus on the switcher", async () => {
    state.projects = [GARDEN];
    await mountAt("/p");
    await until(() => modeValue() === "project", "Project Mode");
    const depth = history.length;
    pickMode("project");
    expect(location.pathname).toBe("/p");
    expect(history.length).toBe(depth);
    await until(
      () => document.activeElement === document.querySelector(".sidebar .mode-button"),
      "focus back on the switcher",
    );
  });

  it("picking a mode that navigates moves focus to the top bar, not back to the switcher", async () => {
    state.projects = [GARDEN];
    await mountAt("/p");
    await until(() => modeValue() === "project", "Project Mode");
    pickMode("simple");
    expect(location.pathname).toBe("/");
    await until(
      () => document.activeElement === document.querySelector("header.topbar"),
      "focus on the top bar",
    );
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.activeElement).toBe(document.querySelector("header.topbar"));
  });

  it("Settings keeps the mode, and so does a reload onto it", async () => {
    state.projects = [GARDEN];
    await mountAt("/p");
    await until(() => modeValue() === "project", "Project Mode");
    click('a[aria-label="Settings"]');
    expect(location.pathname).toBe("/settings");
    await until(() => page("settings") !== null, "the settings page");
    expect(modeValue()).toBe("project");
    expect(projectMode()).toBe(true);
    expect(cards()).toEqual(["Garden"]);
    expect(document.querySelector(".sidebar .brand")?.getAttribute("href")).toBe("/p");
    expect(state.scoped["bungalow.mode"]).toBe("project");
    /* A reload onto Settings: the remembered mode. */
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.listCalls = 0;
    await mountAt("/settings");
    await until(() => modeValue() === "project", "the remembered mode");
    /* A page of one mode overrides what is remembered. */
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.listCalls = 0;
    await mountAt("/");
    await until(() => modeValue() === "simple", "Simple Mode on /");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(modeValue()).toBe("simple");
    expect(state.scoped["bungalow.mode"]).toBe("simple");
  });

  it("/p/<id> renders the project page with its chats, the sidebar in the project, and the name to rename", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    await mountAt("/p/p1");
    await until(() => page("project") !== null, "the project page");
    expect(state.pageProps.project.projectId).toBe("p1");
    await until(() => sidebarRows().join() === "Beds", "the project's chats");
    expect(document.querySelector(".sidebar .project-name")?.textContent?.trim()).toBe("Garden");
    expect(projectMode()).toBe(true);
    const title = document.querySelector<HTMLButtonElement>("header h1 button.title");
    expect(title?.textContent?.trim()).toBe("Garden");
    title!.click();
    flushSync();
    const input = document.querySelector<HTMLInputElement>('header input[aria-label="Project name"]')!;
    input.value = "Yard";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    key(input, "Enter");
    await until(() => state.projectCalls.includes("rename p1 Yard"), "the rename");
    await until(
      () => document.querySelector(".sidebar .project-name")?.textContent?.trim() === "Yard",
      "the sidebar to follow",
    );
    /* The way back goes to all projects. */
    click(".sidebar .back");
    expect(location.pathname).toBe("/p");
    expect(cards()).toEqual(["Yard"]);
  });

  it("the project page is handed the project's chats as the sidebar holds them", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    await mountAt("/p/p1");
    await until(() => sidebarRows().join() === "Beds", "the project's chats");
    await until(
      () => (state.pageProps.project.chats as Conversation[] | null)?.length === 1,
      "the chats handed to the page",
    );
    expect((state.pageProps.project.chats as Conversation[])[0].id).toBe("pc1");
  });

  it("a file on the project page rides the URL: pushed, no remount, no focus move; Back and replace reach the prop", async () => {
    state.projects = [GARDEN];
    await mountAt("/p/p1");
    await until(() => page("project") !== null, "the project page");
    const node = page("project");
    const props = state.pageProps.project;
    const nav = props.navigate as (path: string, mode?: "push" | "replace") => void;
    expect(props.file).toBeNull();
    nav("/p/p1/files/f1");
    flushSync();
    expect(location.pathname).toBe("/p/p1/files/f1");
    /* Pushed (a replace leaves no state), from the page's own entry. */
    expect(history.state).toEqual({ from: "/p/p1" });
    expect(page("project")).toBe(node);
    expect(props.file).toBe("f1");
    expect(document.activeElement).toBe(document.body);
    await until(() => document.querySelector("header h1 button.title") !== null, "the header");
    expect(document.querySelector("header h1 button.title")?.textContent?.trim()).toBe("Garden");

    history.back();
    await until(() => location.pathname === "/p/p1", "the page's URL");
    window.dispatchEvent(new PopStateEvent("popstate"));
    flushSync();
    expect(props.file).toBeNull();
    expect(page("project")).toBe(node);
    expect(document.activeElement).toBe(document.body);

    /* A file opened over another replaces it; closing by replace too. */
    nav("/p/p1/files/f2");
    flushSync();
    nav("/p/p1/files/f3", "replace");
    flushSync();
    expect(props.file).toBe("f3");
    nav("/p/p1", "replace");
    flushSync();
    expect(location.pathname).toBe("/p/p1");
    expect(props.file).toBeNull();
    expect(page("project")).toBe(node);
  });

  it("a cold load of a file's URL opens the project page with that file", async () => {
    state.projects = [GARDEN];
    await mountAt("/p/p1/files/f9");
    await until(() => page("project") !== null, "the project page");
    expect(state.pageProps.project.projectId).toBe("p1");
    expect(state.pageProps.project.file).toBe("f9");
    await until(() => trail().length === 1, "the trail");
    expect(trail()).toEqual([["Projects", "/p"]]);
    await until(() => document.querySelector("header nav.trail + h1")?.textContent?.trim() === "Garden", "the name");
  });

  it("a project's page is Projects › its name, still renamable; the crumb goes home", async () => {
    state.projects = [GARDEN];
    await mountAt("/p/p1");
    await until(() => page("project") !== null, "the project page");
    await until(() => trail().length === 1, "the trail");
    expect(trail()).toEqual([["Projects", "/p"]]);
    await until(() => document.querySelector("header nav.trail + h1 button") !== null, "the renamable name");
    expect(document.querySelector("header h1 button")?.textContent?.trim()).toBe("Garden");
    click('header nav.trail a[href="/p"]');
    expect(location.pathname).toBe("/p");
    expect(trail()).toEqual([]);
    expect(document.querySelector("header h1")?.textContent).toBe("Projects");
  });

  it("the folder the page keeps in its history entry survives Back from a chat, beside the shell's `from`", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    await mountAt("/");
    await until(() => modeValue() === "simple", "the switcher");
    pickMode("project");
    await until(() => cards().length === 1, "the cards");
    click(".sidebar .project-card");
    await until(() => page("project") !== null, "the project page");
    /* What the Files panel does when a folder opens. */
    history.replaceState({ ...history.state, folder: "d1" }, "");
    const nav = state.pageProps.project.navigate as (path: string) => void;
    nav("/c/pc1");
    flushSync();
    expect(location.pathname).toBe("/c/pc1");
    history.back();
    await until(() => location.pathname === "/p/p1", "Back to the project");
    expect(history.state).toEqual({ from: "/p", folder: "d1" });
  });

  it("a project deleted with a file open, opened from the Projects home, still leaves one Back to where the home came from", async () => {
    state.projects = [GARDEN, { ...GARDEN, id: "p2", name: "Kitchen" }];
    await mountAt("/");
    await until(() => modeValue() === "simple", "the switcher");
    pickMode("project");
    await until(() => cards().length === 2, "the cards");
    click(".sidebar .project-card");
    await until(() => page("project") !== null, "the project page");
    const props = state.pageProps.project;
    (props.navigate as (path: string) => void)("/p/p1/files/f1");
    flushSync();
    expect(location.pathname).toBe("/p/p1/files/f1");
    /* The page closes its viewer by Back, then reports the delete. */
    history.back();
    await until(() => location.pathname === "/p/p1", "the viewer's entry left");
    window.dispatchEvent(new PopStateEvent("popstate"));
    flushSync();
    state.projects = [{ ...GARDEN, id: "p2", name: "Kitchen" }];
    (props.ondeleted as (id: string) => void)("p1");
    flushSync();
    await until(() => location.pathname === "/p", "the step back onto the home's entry");
    expect(cards()).toEqual(["Kitchen"]);
    history.back();
    await until(() => location.pathname === "/", "the first Back to leave the home");
  });

  it("a deep link to a project chat finds its project: Project Mode, the trail in the header", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc1: BEDS };
    await mountAt("/c/pc1");
    await until(() => trail().length === 2, "the trail");
    expect(trail()).toEqual([
      ["Projects", "/p"],
      ["Garden", "/p/p1"],
    ]);
    /* The current page is the h1 after the nav, not a crumb. */
    expect(document.querySelector("header nav.trail + h1")?.textContent?.trim()).toBe("Beds");
    const link = document.querySelectorAll<HTMLAnchorElement>("header nav.trail a")[1];
    /* M15: the model chip stays in a project chat, its full name as its title.
     * Whether it shows on a phone is CSS jsdom cannot see: measured on the
     * rig (360 and 411 px, Simple and project chats). */
    expect(document.querySelector("header .chip.model")?.getAttribute("title")).toBe(document.querySelector("header .chip.model")?.textContent);
    expect(modeValue()).toBe("project");
    expect(document.querySelector(".sidebar .row.active .title")?.textContent?.trim()).toBe("Beds");
    expect(document.querySelector(".notfound")).toBeNull();
    link.click();
    flushSync();
    expect(location.pathname).toBe("/p/p1");
  });

  it("a project locked while one of its chats is open lands on its page (the row's emptied list must not hide the route)", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc1: BEDS };
    await mountAt("/c/pc1");
    await until(() => trail().length === 2, "the trail");
    state.lockedListener?.("p1");
    flushSync();
    expect(location.pathname).toBe("/p/p1");
  });

  it("a stale 423 for a project this tab holds unlocked is checked and ignored when it is still unlocked", async () => {
    state.projects = [{ ...GARDEN, encrypted: true, locked: false }];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc1: BEDS };
    await mountAt("/c/pc1");
    await until(() => trail().length === 2, "the trail");
    state.lockedListener?.("p1");
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
    expect(location.pathname).toBe("/c/pc1");
    expect(sidebarRows()).toEqual(["Beds"]);
  });

  it("a 423 for a project this tab holds unlocked routes once the check says it is locked", async () => {
    state.projects = [{ ...GARDEN, encrypted: true, locked: false }];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc1: BEDS };
    await mountAt("/c/pc1");
    await until(() => trail().length === 2, "the trail");
    state.projects = [{ ...GARDEN, encrypted: true, locked: true, name: null }];
    const before = state.projectGets;
    state.lockedListener?.("p1");
    state.lockedListener?.("p1");
    state.lockedListener?.("p1");
    await until(() => location.pathname === "/p/p1", "the project page");
    expect(state.projectGets - before).toBe(1);
    expect(state.projectGetInits.at(-1)).toEqual(expect.objectContaining({ headers: { "X-Bungalow-Background": "1" } }));
    expect(sidebarRows()).toEqual([]);
  });

  it("a locked project keeps its name in the header, with no rename", async () => {
    state.projects = [{ ...GARDEN, encrypted: true, locked: true }];
    await mountAt("/p/p1");
    await until(() => document.querySelector("header h1")?.textContent?.trim() === "Garden", "the header");
    expect(document.querySelector("header h1 button")).toBeNull();
  });

  it("a name still sealed reads Locked project in the header", async () => {
    state.projects = [{ ...GARDEN, encrypted: true, locked: true, name: null }];
    await mountAt("/p/p1");
    await until(() => document.querySelector("header h1")?.textContent?.trim() === "Locked project", "the header");
  });

  it("a lock found by the check keeps the project's name", async () => {
    state.projects = [{ ...GARDEN, encrypted: true, locked: false }];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc1: BEDS };
    await mountAt("/c/pc1");
    await until(() => trail().length === 2, "the trail");
    state.projects = [{ ...GARDEN, encrypted: true, locked: true }];
    state.lockedListener?.("p1");
    await until(() => location.pathname === "/p/p1", "the project page");
    await until(() => document.querySelector("header h1")?.textContent?.trim() === "Garden", "the header");
  });

  it("an open chat of an encrypted project closes when the feed says the project locked", async () => {
    state.projects = [{ ...GARDEN, encrypted: true, locked: false }];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc1: BEDS };
    await mountAt("/c/pc1");
    await until(() => trail().length === 2, "the trail");
    await until(() => state.feeds.length >= 1, "the feed");
    /* Still unlocked here (this browser changed the password): it stays. */
    state.feeds.at(-1)!.push({ type: "locked", project: "p1" });
    await new Promise((resolve) => setTimeout(resolve, 1200));
    flushSync();
    expect(location.pathname).toBe("/c/pc1");
    state.projects = [{ ...GARDEN, encrypted: true, locked: true }];
    state.feeds.at(-1)!.push({ type: "locked", project: "p1" });
    await until(() => location.pathname === "/p/p1", "the unlock form", 3000);
    expect(state.projectGetInits.at(-1)).toEqual(
      expect.objectContaining({ headers: { "X-Bungalow-Background": "1" } }),
    );
  });

  it("old unsent text goes only on a list the server just gave: a project made in another tab keeps its own", async () => {
    localStorage.setItem("bungalow.newChatDraft.project.p1.u1", "encrypted, stored by an earlier version");
    state.projects = [{ ...GARDEN, encrypted: true, locked: false }];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc1: BEDS };
    await mountAt("/c/pc1");
    await until(() => localStorage.getItem("bungalow.newChatDraft.project.p1.u1") === null, "the removal");
    localStorage.setItem("bungalow.newChatDraft.project.elsewhere.u1", "typed in another tab");
    const before = state.projectGets;
    document.dispatchEvent(new Event("visibilitychange"));
    await until(() => state.projectGets > before, "the check, which edits this tab's list");
    await new Promise((resolve) => setTimeout(resolve, 20));
    flushSync();
    expect(localStorage.getItem("bungalow.newChatDraft.project.elsewhere.u1")).toBe("typed in another tab");
    localStorage.clear();
  });

  it("an open chat of an encrypted project closes when its unlock runs out", async () => {
    const soon = (ms: number) => new Date(Date.now() + ms).toISOString();
    const row = { ...GARDEN, encrypted: true, locked: false, unlock_idle_at: soon(300), unlock_ends_at: soon(9e6) };
    state.projects = [row];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc1: BEDS };
    await mountAt("/c/pc1");
    await until(() => trail().length === 2, "the trail");
    state.projects = [{ ...row, locked: true, unlock_idle_at: null, unlock_ends_at: null }];
    await until(() => location.pathname === "/p/p1", "the unlock form", 3000);
  });

  it("a return to the tab asks about the unlock; a failed answer locks nothing", async () => {
    state.projects = [{ ...GARDEN, encrypted: true, locked: false }];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc1: BEDS };
    await mountAt("/c/pc1");
    await until(() => trail().length === 2, "the trail");
    const before = state.projectGets;
    const real = state.projects;
    state.projects = []; // the read fails
    document.dispatchEvent(new Event("visibilitychange"));
    await until(() => state.projectGets > before, "the check");
    await new Promise((resolve) => setTimeout(resolve, 20));
    flushSync();
    expect(location.pathname).toBe("/c/pc1");
    state.projects = real.map((row) => ({ ...row, locked: true }));
    document.dispatchEvent(new Event("visibilitychange"));
    await until(() => location.pathname === "/p/p1", "the unlock form");
  });

  it("a lock of another project leaves the open chat alone (control)", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc1: BEDS };
    await mountAt("/c/pc1");
    await until(() => trail().length === 2, "the trail");
    state.lockedListener?.("p2");
    flushSync();
    expect(location.pathname).toBe("/c/pc1");
  });

  it("a Simple chat's model chip carries its full name as its title too (control: no trail)", async () => {
    state.list = [{ ...CONVERSATION }];
    await mountAt("/c/c1");
    await until(() => document.querySelector("header .chip.model") !== null, "the model chip");
    const chip = document.querySelector("header .chip.model")!;
    expect(chip.textContent?.trim()).not.toBe("");
    expect(chip.getAttribute("title")).toBe(chip.textContent);
    expect(document.querySelector("header nav.trail")).toBeNull();
  });

  it("an id neither list nor the lookup knows is still not found", async () => {
    state.projects = [GARDEN];
    await mountAt("/c/ghost");
    await until(() => document.querySelector(".notfound") !== null, "the not-found state");
  });

  async function createFromPage(name: string, password?: string): Promise<void> {
    (component as { navigate: (path: string) => void }).navigate("/p/new");
    await until(() => page("new-project") !== null, "the New project page");
    await (state.pageProps["new-project"].oncreate as (name: string, password?: string) => Promise<void>)(
      name,
      password,
    );
  }

  it("New project in the sidebar opens its page; Create opens the project in the page's place", async () => {
    state.projects = [GARDEN];
    await mountAt("/p");
    await until(() => modeValue() === "project", "Project Mode");
    click('.sidebar .new[aria-label="New project"]');
    await until(() => location.pathname === "/p/new" && page("new-project") !== null, "the New project page");
    expect(document.querySelector("header h1")?.textContent?.trim()).toBe("New project");
    expect(state.pageProps["new-project"].canCreate).toBe(true);
    await (state.pageProps["new-project"].oncreate as (name: string) => Promise<void>)("Porch");
    expect(state.projectCalls[0]).toBe("create Porch");
    await until(() => location.pathname === "/p/pnew" && page("project") !== null, "the project page");
    history.back();
    await until(() => location.pathname === "/p", "Back to the Projects home, not the form");
  });

  it("the Projects home's New project opens the page; Cancel goes back where it came from", async () => {
    state.projects = [GARDEN];
    await mountAt("/p");
    await until(() => page("projects-home") !== null, "the Projects home");
    (state.pageProps["projects-home"].onnew as () => void)();
    await until(() => location.pathname === "/p/new" && page("new-project") !== null, "the New project page");
    (state.pageProps["new-project"].oncancel as () => void)();
    await until(() => location.pathname === "/p", "back on the Projects home");
  });

  it("a New project page reached directly cancels to the Projects home", async () => {
    state.projects = [GARDEN];
    await mountAt("/p/new");
    await until(() => page("new-project") !== null, "the New project page");
    (state.pageProps["new-project"].oncancel as () => void)();
    await until(() => location.pathname === "/p" && page("projects-home") !== null, "the Projects home");
  });

  /* M19: the sidebar's waiting line and All files ask the project page for
   * a tab; the ask belongs to the navigation that made it. */
  function pageRequest(): { projectId: string; tab: string; waiting: boolean; seq: number } | null {
    return (state.pageProps.project?.request as never) ?? null;
  }

  it("the waiting line opens the project page with a request for its Waiting list; done clears it", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [{ ...BEDS, waiting_requests: 2 }] };
    state.metaRows = { pc1: BEDS };
    await mountAt("/c/pc1");
    await until(() => document.querySelector(".sidebar .waiting-line") !== null, "the waiting line");
    expect(document.querySelector(".sidebar .waiting-words")?.textContent).toBe("2 waiting for you");
    click(".sidebar .waiting-line");
    await until(() => location.pathname === "/p/p1" && page("project") !== null, "the project page");
    const asked = pageRequest()!;
    expect({ ...asked, seq: undefined }).toEqual({ projectId: "p1", tab: "chats", waiting: true, seq: undefined });
    (state.pageProps.project.onrequestdone as (seq: number) => void)(asked.seq);
    flushSync();
    expect(pageRequest()).toBeNull();
  });

  it("All files while already on the page asks it in place; a later navigation drops an unanswered ask", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc1: BEDS };
    await mountAt("/p/p1");
    await until(() => document.querySelector(".sidebar .all-files") !== null, "All files");
    click(".sidebar .all-files");
    flushSync();
    expect(location.pathname).toBe("/p/p1");
    expect(pageRequest()).toMatchObject({ projectId: "p1", tab: "files", waiting: false });
    (component as { navigate: (path: string) => void }).navigate("/c/pc1");
    await until(() => location.pathname === "/c/pc1", "the chat");
    (component as { navigate: (path: string) => void }).navigate("/p/p1");
    await until(() => page("project") !== null, "the project page again");
    expect(pageRequest()).toBeNull();
  });

  it("All files from an open file of that project leaves the file for the listing; a declined leave keeps it", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    await mountAt("/p/p1/files/f1");
    await until(() => document.querySelector(".sidebar .all-files") !== null, "All files");
    const guard = { dirty: () => true, message: () => "Leave?", state: () => "x" };
    setLeaveGuard(guard);
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    try {
      click(".sidebar .all-files");
      flushSync();
      expect(confirm).toHaveBeenCalled();
      expect(location.pathname).toBe("/p/p1/files/f1");
      expect(pageRequest()).toBeNull();
    } finally {
      clearLeaveGuard(guard);
      confirm.mockRestore();
    }
    click(".sidebar .all-files");
    await until(() => location.pathname === "/p/p1", "the listing");
    expect(pageRequest()).toMatchObject({ projectId: "p1", tab: "files", waiting: false });
  });

  it("a declined leave makes no request", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc1: BEDS };
    await mountAt("/c/pc1");
    await until(() => document.querySelector(".sidebar .all-files") !== null, "All files");
    const guard = { dirty: () => true, message: () => "Leave?", state: () => "x" };
    setLeaveGuard(guard);
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    try {
      click(".sidebar .all-files");
      flushSync();
      expect(confirm).toHaveBeenCalled();
      expect(location.pathname).toBe("/c/pc1");
      expect(state.pageProps.project).toBeUndefined();
    } finally {
      clearLeaveGuard(guard);
      confirm.mockRestore();
    }
  });

  it("the switcher's New project opens the New project page", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    await mountAt("/p/p1");
    await until(() => document.querySelector(".sidebar button.switch") !== null, "the switcher");
    click(".sidebar button.switch");
    const item = [...document.querySelectorAll<HTMLAnchorElement>("#project-menu a")].find((a) =>
      a.textContent?.includes("New project"),
    )!;
    item.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    await until(() => page("new-project") !== null, "the New project page");
    expect(location.pathname).toBe("/p/new");
  });

  it("a deleted project lands on the Projects home with focus on the top bar", async () => {
    state.projects = [GARDEN, { ...GARDEN, id: "p2", name: "Kitchen" }];
    await mountAt("/p/p1");
    await until(() => page("project") !== null, "the project page");
    (state.pageProps.project.ondeleted as (id: string) => void)("p1");
    flushSync();
    expect(location.pathname).toBe("/p");
    expect(cards()).toEqual(["Kitchen"]);
    await until(
      () => document.activeElement === document.querySelector("header.topbar"),
      "focus on the top bar",
    );
  });

  it("deleting the open project chat goes back to its project's page", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc1: BEDS };
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    vi.stubGlobal("fetch", async () => ({ ok: true, status: 204, headers: { get: () => null } }));
    try {
      await mountAt("/c/pc1");
      await until(() => document.querySelector(".sidebar .row.active") !== null, "the active row");
      /* The server's list once the chat is gone (the page's arrival reads it again). */
      state.projectChats = { p1: [] };
      click(".sidebar .row.active .delete");
      await until(() => location.pathname === "/p/p1", "the project page");
      expect(sidebarRows()).toEqual([]);
    } finally {
      confirm.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it("a project deleted elsewhere shows the project cards, not a sidebar stuck loading", async () => {
    /* p1 is gone: the list no longer has it and its chats are a 404. */
    state.projects = [{ ...GARDEN, id: "p2", name: "Kitchen" }];
    state.missing = ["p1"];
    await mountAt("/p/p1");
    await until(() => cards().join() === "Kitchen", "the cards without the gone project");
    expect(document.querySelector(".sidebar .project-name")).toBeNull();
    expect(document.querySelector(".sidebar .list .empty")).toBeNull();
  });

  it("a delete that lands after the user left the page leaves them where they are", async () => {
    state.projects = [GARDEN];
    state.list = [{ ...CONVERSATION }];
    await mountAt("/p/p1");
    await until(() => page("project") !== null, "the project page");
    const ondeleted = state.pageProps.project.ondeleted as (id: string) => void;
    pickMode("simple");
    click(".sidebar .list .title");
    expect(location.pathname).toBe("/c/c1");
    const depth = history.length;
    ondeleted("p1");
    flushSync();
    expect(location.pathname).toBe("/c/c1");
    expect(history.length).toBe(depth);
    expect(modeValue()).toBe("simple");
  });

  it("a delete that lands while the user is in one of that project's chats leaves the dead chat", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    await mountAt("/p/p1");
    await until(() => page("project") !== null, "the project page");
    const ondeleted = state.pageProps.project.ondeleted as (id: string) => void;
    await until(() => sidebarRows().join() === "Beds", "the project's chats");
    click(".sidebar .list .title");
    expect(location.pathname).toBe("/c/pc1");
    ondeleted("p1");
    flushSync();
    expect(location.pathname).toBe("/p");
  });

  it("a chats load that fails keeps the rows held and says so, a found row included", async () => {
    const SOIL: Conversation = { ...BEDS, id: "pc2", title: "Soil" };
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    state.metaRows = { pc2: SOIL };
    await mountAt("/p/p1");
    await until(() => sidebarRows().join() === "Beds", "the project's chats");
    /* pc2 was made elsewhere; its lookup reloads p1's chats, which fails. */
    const { api, ApiError } = await import("./lib/api");
    const failing = vi
      .spyOn(api.projects, "conversations")
      .mockRejectedValue(new ApiError(502, "bad gateway"));
    try {
      (component as { navigate: (path: string) => void }).navigate("/c/pc2");
      await until(() => trail().length === 2, "Soil's header");
      expect(document.querySelector("header h1")?.textContent?.trim()).toBe("Soil");
      expect(sidebarRows()).toEqual(["Soil", "Beds"]);
      expect(document.querySelector(".sidebar .list .empty")?.textContent).toBe(
        "This project's chats couldn't be loaded.",
      );
      expect(modeValue()).toBe("project");
    } finally {
      failing.mockRestore();
    }
  });

  it("a slow lookup for a chat the user has since left changes nothing", async () => {
    const KITCHEN: Project = { ...GARDEN, id: "p2", name: "Kitchen" };
    const OVEN: Conversation = { ...BEDS, id: "pc2", title: "Oven", project_id: "p2" };
    state.projects = [GARDEN, KITCHEN];
    state.projectChats = { p1: [BEDS], p2: [OVEN] };
    state.metaRows = { pc1: BEDS, pc2: OVEN };
    await mountAt("/p/p2");
    await until(() => sidebarRows().join() === "Oven", "Kitchen's chats");
    let release = () => {};
    state.metaGate = new Promise<void>((resolve) => (release = resolve));
    (component as { navigate: (path: string) => void }).navigate("/c/pc1");
    /* Leave while pc1's lookup is at the per-conversation step. */
    await until(() => state.metaCalls.includes("pc1"), "pc1's lookup to reach meta");
    (component as { navigate: (path: string) => void }).navigate("/c/pc2");
    await until(() => trail().length === 2, "Oven's header");
    release();
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(location.pathname).toBe("/c/pc2");
    expect(trail()[1]).toEqual(["Kitchen", "/p/p2"]);
    expect(document.querySelector("header h1")?.textContent?.trim()).toBe("Oven");
    expect(modeValue()).toBe("project");
    expect(sidebarRows()).toEqual(["Oven"]);
  });

  it("at the project cap the page says why, not to try again", async () => {
    state.projects = [GARDEN];
    const { api } = await import("./lib/api");
    const create = vi
      .spyOn(api.projects, "create")
      .mockRejectedValue(
        new (await import("./lib/api")).ApiError(422, "at most 100 projects per user", {
          detail: "at most 100 projects per user",
        }),
      );
    try {
      await mountAt("/p/new");
      await until(() => page("new-project") !== null, "the New project page");
      await expect(
        (state.pageProps["new-project"].oncreate as (name: string) => Promise<void>)("One more"),
      ).rejects.toThrow("Could not create the project: at most 100 projects per user.");
      expect(location.pathname).toBe("/p/new");
    } finally {
      create.mockRestore();
    }
  });

  it("a project chat's @ picker lists the project's other chats from the shell's list, asked afresh as it opens", async () => {
    const SOIL: Conversation = { ...BEDS, id: "pc2", title: "Soil", project_number: 2 };
    state.projects = [{ ...GARDEN, chat_count: 2 }];
    state.projectChats = { p1: [SOIL, BEDS] };
    state.metaRows = { pc1: BEDS };
    const tool = (name: string) => ({ type: "function" as const, function: { name, description: "d", parameters: {} } });
    state.detailExtra = { ...BEDS, tools: [tool("read_file"), tool("send_message")] };
    await mountAt("/c/pc1");
    await until(() => document.querySelector(".sidebar .row.active") !== null, "the active row");
    state.releaseGet();
    await until(() => document.querySelector(".composer textarea") !== null, "the composer");
    const asked = state.projectCalls.filter((call) => call === "chats p1").length;
    const box = document.querySelector<HTMLTextAreaElement>(".composer textarea")!;
    box.focus();
    box.value = "@";
    box.setSelectionRange(1, 1);
    box.dispatchEvent(new Event("input", { bubbles: true }));
    await until(() => document.querySelector('[role="listbox"]') !== null, "the list");
    expect([...document.querySelectorAll('[role="option"]')].map((row) => row.textContent?.trim())).toEqual(["Soil"]);
    await until(() => state.projectCalls.filter((call) => call === "chats p1").length === asked + 1, "the refresh");
  });

  it("a failed first load of the project's chats: a mention reads as typed, never deleted, and the picker says it couldn't load them", async () => {
    const SOIL: Conversation = { ...BEDS, id: "pc2", title: "Soil", project_number: 2 };
    state.projects = [{ ...GARDEN, chat_count: 2 }];
    state.projectChats = { p1: [SOIL, BEDS] };
    state.chatsFail = true;
    state.metaRows = { pc1: BEDS };
    const tool = (name: string) => ({ type: "function" as const, function: { name, description: "d", parameters: {} } });
    const row = (id: string, role: "user" | "assistant", content: string) => ({
      id,
      role,
      content,
      reasoning: null,
      reasoning_enabled: false,
      reasoning_level: null,
      streamed: true,
      long_response: false,
      attachments: [],
      prompt_tokens: null,
      created_at: "2026-09-29T00:00:00Z",
      turn_id: "u1",
    });
    state.detailExtra = {
      ...BEDS,
      tools: [tool("read_file"), tool("send_message")],
      messages: [row("u1", "user", "Ask @[#2 Soil] about it"), row("a1", "assistant", "Asked.")],
    };
    await mountAt("/c/pc1");
    await until(() => document.querySelector(".sidebar .row.active") !== null, "the active row");
    state.releaseGet();
    await until(() => document.querySelector(".user-md") !== null, "the transcript");
    expect(document.querySelector(".sidebar .list .empty")?.textContent).toBe("This project's chats couldn't be loaded.");
    expect(document.querySelector(".user-md")?.textContent?.trim()).toBe("Ask @Soil about it");
    expect(document.querySelector(".user-md a")).toBeNull();
    expect(document.body.textContent).not.toContain("(deleted)");
    const box = document.querySelector<HTMLTextAreaElement>(".composer textarea")!;
    const type = (value: string) => {
      box.focus();
      box.value = value;
      box.setSelectionRange(value.length, value.length);
      box.dispatchEvent(new Event("input", { bubbles: true }));
    };
    const asked = state.projectCalls.filter((call) => call === "chats p1").length;
    type("@");
    await until(() => document.querySelector(".mention-picker") !== null, "the picker");
    await until(() => state.projectCalls.filter((call) => call === "chats p1").length === asked + 1, "the retry");
    await new Promise((resolve) => setTimeout(resolve, 20));
    const said = document.querySelector(".mention-picker")?.textContent ?? "";
    expect(said).toContain("This project's chats couldn't be loaded; try again in a moment.");
    expect(said).not.toContain("There are no other chats");
    /* The next opening asks again, and this time the list comes. */
    state.chatsFail = false;
    box.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    type("@ and @");
    await until(() => document.querySelector('[role="listbox"]') !== null, "the list");
    expect([...document.querySelectorAll('[role="option"]')].map((option) => option.textContent?.trim())).toEqual(["Soil"]);
    await until(() => document.querySelector(".user-md a.mention") !== null, "the mention linked");
    expect(document.querySelector(".user-md a.mention")?.getAttribute("href")).toBe("/c/pc2");
  });

  it("a project's new chat asks for the project's chats afresh as its picker opens", async () => {
    state.projects = [GARDEN];
    state.projectChats = { p1: [BEDS] };
    await mountAt("/p/p1/new");
    await until(() => attachButton() !== null, "the new-chat composer");
    await until(() => state.projectCalls.includes("chats p1"), "the first list");
    const asked = state.projectCalls.filter((call) => call === "chats p1").length;
    typeText("@");
    const box = document.querySelector<HTMLTextAreaElement>(".composer textarea")!;
    box.setSelectionRange(1, 1);
    box.dispatchEvent(new Event("input", { bubbles: true }));
    await until(() => document.querySelector(".mention-picker") !== null, "the picker");
    await until(() => state.projectCalls.filter((call) => call === "chats p1").length === asked + 1, "the refresh");
  });

  it("/p/<id>/new is the project's new chat, under its name in the trail, in Project Mode", async () => {
    state.projects = [GARDEN];
    await mountAt("/p/p1/new");
    await until(() => attachButton() !== null, "the new-chat composer");
    await until(() => trail().length === 2, "the trail");
    expect(trail()).toEqual([
      ["Projects", "/p"],
      ["Garden", "/p/p1"],
    ]);
    expect(document.querySelector("header h1")?.textContent).toBe("New chat");
    expect(modeValue()).toBe("project");
  });

  it("a cold load of /p says nothing about projects until identity and the list land", async () => {
    state.projects = [GARDEN];
    let releaseMe = () => {};
    let releaseList = () => {};
    state.meGate = new Promise<void>((resolve) => (releaseMe = resolve));
    state.projectsGate = new Promise<void>((resolve) => (releaseList = resolve));
    history.replaceState(null, "", "/p");
    component = mount(App, { target: document.body });
    await until(() => page("projects-home") !== null, "the Projects home");
    expect(state.pageProps["projects-home"].projects).toBeNull();
    releaseMe();
    await until(() => projectMode(), "Project Mode once identity lands");
    expect(state.pageProps["projects-home"].projects).toBeNull();
    expect(state.pageProps["projects-home"].canCreate).toBe(true);
    expect(document.querySelector(".sidebar .list .empty")?.textContent).toBe("Loading…");
    releaseList();
    await until(() => cards().join() === "Garden", "the cards");
    expect((state.pageProps["projects-home"].projects as Project[]).map((p) => p.id)).toEqual(["p1"]);
    expect(state.pageProps["projects-home"].failed).toBe(false);
    expect(state.projectsListCalls).toBe(1);
  });

  it("a list that fails says so, and the next visit to the Projects home tries again", async () => {
    state.projects = [GARDEN];
    state.projectsFail = true;
    await mountAt("/p");
    await until(() => state.pageProps["projects-home"]?.failed === true, "the failure");
    expect(document.querySelector(".sidebar .list .empty")?.textContent).toBe(
      "Your projects couldn't be loaded.",
    );
    state.projectsFail = false;
    click('a[aria-label="Settings"]');
    expect(cards()).toEqual([]);
    click(".brand");
    expect(location.pathname).toBe("/p");
    await until(() => cards().join() === "Garden", "the cards on the retry");
    expect(state.pageProps["projects-home"].failed).toBe(false);
    expect(document.querySelector(".sidebar .list .empty")).toBeNull();
  });

  it("deleting a project chat from the sidebar refreshes that project's count", async () => {
    const SOIL: Conversation = { ...BEDS, id: "pc2", title: "Soil" };
    state.projects = [{ ...GARDEN, chat_count: 2 }];
    state.projectChats = { p1: [BEDS, SOIL] };
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    vi.stubGlobal("fetch", async () => ({ ok: true, status: 204, headers: { get: () => null } }));
    try {
      await mountAt("/p/p1");
      await until(() => sidebarRows().join() === "Beds,Soil", "the project's chats");
      state.projects = [{ ...GARDEN, chat_count: 1 }];
      document.querySelectorAll<HTMLButtonElement>(".sidebar .row .delete")[1].click();
      flushSync();
      await until(() => sidebarRows().join() === "Beds", "the row gone");
      /* Settings keeps Project Mode and shows the cards without a refetch of its own. */
      click('a[aria-label="Settings"]');
      await until(() => cardMeta().join() === "1 chat", "the refreshed count");
    } finally {
      confirm.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it("a project opened from the Projects home and deleted leaves one Back to where the home came from", async () => {
    state.projects = [GARDEN, { ...GARDEN, id: "p2", name: "Kitchen" }];
    await mountAt("/");
    await until(() => modeValue() === "simple", "the switcher");
    pickMode("project");
    expect(location.pathname).toBe("/p");
    await until(() => cards().length === 2, "the cards");
    click(".sidebar .project-card");
    expect(location.pathname).toBe("/p/p1");
    await until(() => page("project") !== null, "the project page");
    const depth = history.length;
    state.projects = [{ ...GARDEN, id: "p2", name: "Kitchen" }];
    (state.pageProps.project.ondeleted as (id: string) => void)("p1");
    flushSync();
    expect(document.querySelector("header h1")?.textContent).toBe("Projects");
    await until(() => location.pathname === "/p", "the step back onto the home's entry");
    expect(history.length).toBe(depth);
    expect(cards()).toEqual(["Kitchen"]);
    await until(
      () => document.activeElement === document.querySelector("header.topbar"),
      "focus on the top bar",
    );
    history.back();
    await until(() => location.pathname === "/", "the first Back to leave the home");
  });

  it("the last project of a user who may not create more: deleting it lands on the new chat", async () => {
    state.me = {
      uid: "u1",
      username: "u1",
      is_admin: false,
      may_create_projects: false,
      modes: { project: true },
    };
    state.projects = [GARDEN];
    await mountAt("/p/p1");
    await until(() => page("project") !== null, "the project page");
    (state.pageProps.project.ondeleted as (id: string) => void)("p1");
    flushSync();
    expect(location.pathname).toBe("/");
    expect(document.querySelector("header h1")?.textContent).toBe("New chat");
    expect(modeValue()).toBeNull();
    await until(() => state.scoped["bungalow.mode"] === "simple", "Simple Mode saved");
  });

  it("deleting the last project lands on the new chat even when the list never loaded", async () => {
    state.me = {
      uid: "u1",
      username: "u1",
      is_admin: false,
      may_create_projects: false,
      modes: { project: true },
    };
    state.projects = [GARDEN];
    state.projectsFail = true;
    await mountAt("/p/p1");
    await until(() => page("project") !== null, "the project page");
    await until(() => state.projectsListCalls >= 1, "the failed list");
    (state.pageProps.project.ondeleted as (id: string) => void)("p1");
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(location.pathname).toBe("/");
  });

  it("/p for a user without Project Mode becomes the new chat once the list says so", async () => {
    state.me = {
      uid: "u1",
      username: "u1",
      is_admin: false,
      may_create_projects: false,
      modes: { project: true },
    };
    await mountAt("/p");
    await until(() => location.pathname === "/", "the redirect");
    expect(document.querySelector("header h1")?.textContent).toBe("New chat");
    await until(() => state.scoped["bungalow.mode"] === "simple", "Simple Mode saved");
  });

  it("an owner outside the group keeps the Projects home (control)", async () => {
    state.me = {
      uid: "u1",
      username: "u1",
      is_admin: false,
      may_create_projects: false,
      modes: { project: true },
    };
    state.projects = [GARDEN];
    await mountAt("/p");
    await until(() => cards().join() === "Garden", "the cards");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(location.pathname).toBe("/p");
  });

  it("each arrival on the Projects home refetches, so its counts are current", async () => {
    state.projects = [GARDEN];
    await mountAt("/p");
    await until(() => cardMeta().join() === "1 chat", "the cards");
    const calls = state.projectsListCalls;
    /* Another device added chats meanwhile. */
    state.projects = [{ ...GARDEN, chat_count: 5 }];
    click('a[aria-label="Settings"]');
    click(".brand");
    await until(() => cardMeta().join() === "5 chats", "the fresh count");
    expect(state.projectsListCalls).toBe(calls + 1);
    expect((state.pageProps["projects-home"].projects as Project[])[0].chat_count).toBe(5);
  });

  it("an older list answer never overwrites a newer one", async () => {
    const KITCHEN: Project = { ...GARDEN, id: "p2", name: "Kitchen" };
    state.projects = [GARDEN];
    await mountAt("/");
    await until(() => modeValue() === "simple", "the switcher");
    let release = () => {};
    state.projectsGate = new Promise<void>((resolve) => (release = resolve));
    pickMode("project");
    await until(() => state.projectsListCalls === 2, "the held GET");
    state.projectsGate = null;
    state.projects = [GARDEN, KITCHEN];
    click('a[aria-label="Settings"]');
    click(".brand");
    await until(() => cards().join() === "Garden,Kitchen", "the newer answer");
    release();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(cards()).toEqual(["Garden", "Kitchen"]);
  });

  it("a list answer sent before a create does not undo it: the list is asked again", async () => {
    const SHED: Project = { ...GARDEN, id: "pnew", name: "Shed", chat_count: 0 };
    state.projects = [GARDEN];
    await mountAt("/");
    await until(() => modeValue() === "simple", "the switcher");
    let release = () => {};
    state.projectsGate = new Promise<void>((resolve) => (release = resolve));
    pickMode("project");
    await until(() => page("projects-home") !== null, "the Projects home");
    state.projectsGate = null;
    await createFromPage("Shed");
    expect(location.pathname).toBe("/p/pnew");
    state.projects = [SHED, GARDEN];
    const calls = state.projectsListCalls;
    release();
    await until(() => state.projectsListCalls === calls + 1, "the list asked again");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector("header h1 button.title")?.textContent?.trim()).toBe("Shed");
    expect(document.querySelector(".sidebar .project-name")?.textContent?.trim()).toBe("Shed");
  });

  it("a project the list lacks joins it from its page's own GET, so the header can rename it", async () => {
    state.projects = [GARDEN];
    state.projectsFail = true;
    await mountAt("/p/p1");
    await until(() => page("project") !== null, "the project page");
    await until(() => state.projectsListCalls >= 1, "the failed list");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector("header h1 button.title")).toBeNull();
    const onloaded = state.pageProps.project.onloaded as (project: Project) => void;
    onloaded(GARDEN);
    flushSync();
    expect(document.querySelector("header h1 button.title")?.textContent?.trim()).toBe("Garden");
    expect(document.querySelector(".sidebar .project-name")?.textContent?.trim()).toBe("Garden");
  });

  it("a page's GET never overwrites a row the list holds, nor adds one once the page is left", async () => {
    const KITCHEN: Project = { ...GARDEN, id: "p2", name: "Kitchen" };
    state.projects = [GARDEN];
    await mountAt("/p/p1");
    await until(() => page("project") !== null, "the project page");
    await until(() => document.querySelector("header h1 button.title") !== null, "the header");
    const onloaded = state.pageProps.project.onloaded as (project: Project) => void;
    /* Renamed in the header while the page's GET was out: the GET's old
     * name must not come back. */
    click("header h1 button.title");
    const input = document.querySelector<HTMLInputElement>('header input[aria-label="Project name"]')!;
    input.value = "Yard";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    key(input, "Enter");
    await until(
      () => document.querySelector("header h1 button.title")?.textContent?.trim() === "Yard",
      "the rename",
    );
    onloaded({ ...GARDEN });
    flushSync();
    expect(document.querySelector("header h1 button.title")?.textContent?.trim()).toBe("Yard");
    /* A page left (deleted, say) before its GET landed adds nothing. */
    click('a[aria-label="Settings"]');
    onloaded(KITCHEN);
    flushSync();
    expect(cards()).toEqual(["Yard"]);
  });

  it("a project page's GET brings a rename made on another device into the header", async () => {
    state.projects = [GARDEN];
    await mountAt("/p");
    await until(() => page("projects-home") !== null, "the Projects home");
    /* A local change made before this page opened does not block it. */
    await createFromPage("Shed");
    state.projects = [{ ...GARDEN, id: "pnew", name: "Shed" }, GARDEN];
    click(".sidebar .back");
    await until(() => cards().join() === "Shed,Garden", "the cards");
    [...document.querySelectorAll<HTMLAnchorElement>(".sidebar .project-card")][1].click();
    flushSync();
    expect(location.pathname).toBe("/p/p1");
    await until(() => page("project") !== null, "the project page");
    (state.pageProps.project.onloaded as (project: Project) => void)({ ...GARDEN, name: "Renamed elsewhere" });
    flushSync();
    expect(document.querySelector("header h1 button.title")?.textContent?.trim()).toBe("Renamed elsewhere");
    expect(document.querySelector(".sidebar .project-name")?.textContent?.trim()).toBe("Renamed elsewhere");
  });

  it("a chats GET out across its project's delete does not bring the chats back", async () => {
    const KITCHEN: Project = { ...GARDEN, id: "p2", name: "Kitchen" };
    state.projects = [GARDEN, KITCHEN];
    state.projectChats = { p1: [BEDS] };
    await mountAt("/p");
    await until(() => cards().length === 2, "the cards");
    let release = () => {};
    state.chatsGate = new Promise<void>((resolve) => (release = resolve));
    click(".sidebar .project-card");
    await until(() => state.projectCalls.includes("chats p1"), "the held chats GET");
    await until(() => page("project") !== null, "the project page");
    state.chatsGate = null;
    state.projects = [KITCHEN];
    (state.pageProps.project.ondeleted as (id: string) => void)("p1");
    flushSync();
    await until(() => location.pathname === "/p", "the home");
    release();
    await new Promise((resolve) => setTimeout(resolve, 20));
    history.forward();
    await until(() => location.pathname === "/p/p1", "Forward onto the gone project");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(sidebarRows()).toEqual([]);
    expect(document.querySelector(".sidebar .project-name")).toBeNull();
    expect(cards()).toEqual(["Kitchen"]);
    expect(state.pageProps.project.chats).toEqual([]);
  });

  it("deleting the open chat from the drawer puts focus on the new page's top bar", async () => {
    const desktop = window.matchMedia;
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: (media: string) => ({
        media,
        matches: media.includes("760"),
        addEventListener: () => {},
        removeEventListener: () => {},
      }),
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { api } = await import("./lib/api");
    const remove = vi.spyOn(api.conversations, "remove").mockResolvedValue(undefined);
    try {
      state.list = [{ ...CONVERSATION }];
      await mountAt("/c/c1");
      await until(() => document.querySelector(".sidebar .row.active") !== null, "the active row");
      click("header button.sidebar-show");
      await until(() => document.activeElement?.classList.contains("sidebar-hide") === true, "the drawer's Hide");
      const del = document.querySelector<HTMLButtonElement>(".sidebar .row.active .delete")!;
      del.focus();
      del.click();
      await until(() => location.pathname === "/", "the new chat");
      await until(
        () => document.activeElement === document.querySelector("header.topbar"),
        "focus on the top bar",
      );
      expect(document.querySelector(".sidebar")?.classList.contains("open")).toBe(false);
      expect(remove).toHaveBeenCalledWith("c1");
    } finally {
      confirm.mockRestore();
      remove.mockRestore();
      Object.defineProperty(window, "matchMedia", { configurable: true, value: desktop });
    }
  });

  it("a Projects home loaded as /p/ still counts as the home a deleted project steps back to", async () => {
    state.projects = [GARDEN, { ...GARDEN, id: "p2", name: "Kitchen" }];
    await mountAt("/p/");
    await until(() => cards().length === 2, "the cards");
    const depth = history.length;
    click(".sidebar .project-card");
    await until(() => page("project") !== null, "the project page");
    state.projects = [{ ...GARDEN, id: "p2", name: "Kitchen" }];
    (state.pageProps.project.ondeleted as (id: string) => void)("p1");
    flushSync();
    await until(() => location.pathname === "/p/", "Back onto the home's own entry");
    expect(history.length).toBe(depth + 1);
    expect(state.projectCalls.filter((call) => call === "chats p1").length).toBe(1);
  });

  it("a failed answer to an older list GET does not say the newer one failed", async () => {
    state.projects = [GARDEN];
    let releaseFirst = () => {};
    state.projectsGate = new Promise<void>((resolve) => (releaseFirst = resolve));
    state.projectsFail = true;
    await mountAt("/");
    await until(() => state.projectsListCalls === 1, "the boot GET");
    state.projectsFail = false;
    let releaseSecond = () => {};
    state.projectsGate = new Promise<void>((resolve) => (releaseSecond = resolve));
    pickMode("project");
    await until(() => state.projectsListCalls === 2, "the arrival GET");
    releaseFirst();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector(".sidebar .list .empty")?.textContent).toBe("Loading…");
    expect(state.pageProps["projects-home"].projects).toBeNull();
    releaseSecond();
    await until(() => cards().join() === "Garden", "the cards");
  });

  it("the mode menu closes, and stops taking Escape, when the sidebar collapses under it", async () => {
    state.projects = [GARDEN];
    await mountAt("/");
    await until(() => modeValue() === "simple", "the switcher");
    click(".sidebar .mode-button");
    expect(document.querySelector(".sidebar .mode-menu")).not.toBeNull();
    click(".sidebar button.sidebar-hide");
    expect(document.querySelector(".sidebar")?.hasAttribute("hidden")).toBe(true);
    const escape = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
    document.body.dispatchEvent(escape);
    expect(escape.defaultPrevented).toBe(false);
    click("header button.sidebar-show");
    expect(document.querySelector(".sidebar .mode-button")?.getAttribute("aria-expanded")).toBe("false");
    expect(document.querySelector(".sidebar .mode-menu")).toBeNull();
  });

  it("an owner outside the group deleting their last project, opened from the home, leaves no dud Back", async () => {
    state.me = {
      uid: "u1",
      username: "u1",
      is_admin: false,
      may_create_projects: false,
      modes: { project: true },
    };
    state.projects = [GARDEN];
    state.list = [{ ...CONVERSATION }];
    await mountAt("/c/c1");
    await until(() => modeValue() === "simple", "the switcher");
    pickMode("project");
    await until(() => cards().join() === "Garden", "the card");
    click(".sidebar .project-card");
    await until(() => page("project") !== null, "the project page");
    state.projects = [];
    (state.pageProps.project.ondeleted as (id: string) => void)("p1");
    flushSync();
    await until(() => location.pathname === "/", "the new chat");
    await until(() => document.querySelector("header h1")?.textContent === "New chat", "its heading");
    history.back();
    await until(() => location.pathname === "/c/c1", "the first Back to reach the chat");
    /* The page stayed on the gone project until Back landed: not refetched. */
    expect(state.projectCalls.filter((call) => call === "chats p1").length).toBe(1);
  });

  it("a failed list keeps a user without Project Mode on /p, saying so (they may own projects)", async () => {
    state.me = {
      uid: "u1",
      username: "u1",
      is_admin: false,
      may_create_projects: false,
      modes: { project: true },
    };
    state.projectsFail = true;
    await mountAt("/p");
    await until(() => state.pageProps["projects-home"]?.failed === true, "the failure");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(location.pathname).toBe("/p");
  });

  it("in the drawer, a pick that stays put hands focus to Show, not <body>", async () => {
    const desktop = window.matchMedia;
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: (media: string) => ({
        media,
        matches: media.includes("760"),
        addEventListener: () => {},
        removeEventListener: () => {},
      }),
    });
    try {
      state.projects = [GARDEN];
      await mountAt("/");
      await until(() => modeValue() === "simple", "the switcher");
      click("header button.sidebar-show");
      expect(document.querySelector(".sidebar")?.classList.contains("open")).toBe(true);
      pickMode("simple");
      expect(location.pathname).toBe("/");
      expect(document.querySelector(".sidebar")?.classList.contains("open")).toBe(false);
      await until(
        () => document.activeElement === document.querySelector("header button.sidebar-show"),
        "focus on Show",
      );
    } finally {
      Object.defineProperty(window, "matchMedia", { configurable: true, value: desktop });
    }
  });

  it("closing the drawer leaves focus alone when it is not in the drawer", async () => {
    const desktop = window.matchMedia;
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: (media: string) => ({
        media,
        matches: media.includes("760"),
        addEventListener: () => {},
        removeEventListener: () => {},
      }),
    });
    try {
      await mountAt("/");
      click("header button.sidebar-show");
      await until(() => document.activeElement?.classList.contains("sidebar-hide") === true, "the drawer's Hide");
      const outside = document.querySelector<HTMLElement>("header.topbar")!;
      outside.focus();
      (component as { navigate: (path: string) => void }).navigate("/");
      flushSync();
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(document.querySelector(".sidebar")?.classList.contains("open")).toBe(false);
      expect(document.activeElement).toBe(outside);
    } finally {
      Object.defineProperty(window, "matchMedia", { configurable: true, value: desktop });
    }
  });

  it("widening past the breakpoint with the drawer open drops the drawer and its backdrop", async () => {
    const desktop = window.matchMedia;
    const listeners: Array<(event: { matches: boolean }) => void> = [];
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: (media: string) => ({
        media,
        matches: media.includes("760"),
        addEventListener: (_: string, listener: (event: { matches: boolean }) => void) => listeners.push(listener),
        removeEventListener: () => {},
      }),
    });
    try {
      await mountAt("/");
      click("header button.sidebar-show");
      expect(document.querySelector(".backdrop")).not.toBeNull();
      for (const listener of listeners) listener({ matches: false });
      flushSync();
      expect(document.querySelector(".backdrop")).toBeNull();
      expect(document.querySelector(".sidebar")?.classList.contains("open")).toBe(false);
      /* Shown on desktop: no Show, and focus is left where it was. */
      expect(document.querySelector("header button.sidebar-show")).toBeNull();
    } finally {
      Object.defineProperty(window, "matchMedia", { configurable: true, value: desktop });
    }
  });

  it("every navigation to a page of one mode saves it, whatever another tab saved since", async () => {
    state.projects = [GARDEN];
    await mountAt("/p");
    await until(() => state.scoped["bungalow.mode"] === "project", "Project Mode saved");
    state.scoped["bungalow.mode"] = "simple";
    (component as { navigate: (path: string) => void }).navigate("/p/p1");
    await until(() => state.scoped["bungalow.mode"] === "project", "saved again");
  });

  it("focus in a sidebar that goes away on a resize moves to Show", async () => {
    const desktop = window.matchMedia;
    const listeners: Array<(event: { matches: boolean }) => void> = [];
    let narrow = true;
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: (media: string) => ({
        media,
        matches: narrow && media.includes("760"),
        addEventListener: (_: string, listener: (event: { matches: boolean }) => void) => listeners.push(listener),
        removeEventListener: () => {},
      }),
    });
    const resize = (matches: boolean) => {
      narrow = matches;
      for (const listener of listeners) listener({ matches });
      flushSync();
    };
    const show = () => document.querySelector<HTMLButtonElement>("header button.sidebar-show");
    try {
      /* Widened with the drawer open and the desktop sidebar hidden. */
      state.scoped["bungalow.sidebarCollapsed"] = "1";
      await mountAt("/");
      click("header button.sidebar-show");
      await until(() => document.activeElement?.classList.contains("sidebar-hide") === true, "the drawer's Hide");
      resize(false);
      await until(() => document.querySelector(".sidebar")?.hasAttribute("hidden") === true, "hidden on desktop");
      await until(() => document.activeElement === show(), "focus on Show after widening");

      /* Narrowed with focus in the shown desktop sidebar: it goes off-canvas. */
      click("header button.sidebar-show");
      await until(() => document.activeElement?.classList.contains("sidebar-hide") === true, "the sidebar's Hide");
      resize(true);
      await until(() => document.activeElement === show(), "focus on Show after narrowing");

      /* Widened with focus on Show and the sidebar not hidden: Show goes,
       * and its place is the sidebar's Hide. */
      resize(false);
      await until(() => show() === null, "no Show on desktop");
      await until(
        () => document.activeElement?.classList.contains("sidebar-hide") === true,
        "focus on Hide after widening",
      );
    } finally {
      Object.defineProperty(window, "matchMedia", { configurable: true, value: desktop });
    }
  });

  describe("the activity feed", () => {
    function live(): { push: (item: unknown) => void; signal: AbortSignal | undefined } {
      const open = state.feeds.filter((feed) => feed.signal?.aborted !== true);
      expect(open).toHaveLength(1);
      return open[0];
    }

    it("opens once Project Mode is the user's, in Simple Mode too, and closes when it goes off", async () => {
      await mountAt("/");
      await until(() => state.feeds.length === 1, "the feed");
      expect(modeValue()).toBe("simple");
      /* An admin turns it off while the tab is away. */
      state.me = { ...state.me, modes: { project: false } };
      Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "hidden" });
      document.dispatchEvent(new Event("visibilitychange"));
      Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "visible" });
      document.dispatchEvent(new Event("visibilitychange"));
      await until(() => modeValue() === null, "the switcher gone");
      await until(() => state.feeds.every((feed) => feed.signal?.aborted === true), "the feed closed");
      delete (document as { visibilityState?: unknown }).visibilityState;
    });

    it("never opens for a user Project Mode isn't offered to", async () => {
      state.me = { ...state.me, may_create_projects: false };
      await mountAt("/");
      await new Promise((resolve) => setTimeout(resolve, 30));
      expect(state.feeds).toHaveLength(0);
    });

    it("closes with the shell", async () => {
      await mountAt("/");
      await until(() => state.feeds.length === 1, "the feed");
      unmount(component!);
      component = null;
      expect(state.feeds[0].signal?.aborted).toBe(true);
    });

    it("drives the sidebar's marks, and another chat's landing reads the project's chats again", async () => {
      state.projects = [GARDEN];
      state.projectChats = { p1: [{ ...BEDS }, { ...BEDS, id: "pc2", title: "Soil", project_number: 2 }] };
      await mountAt("/p/p1");
      await until(() => sidebarRows().join(",") === "Beds,Soil", "the project's chats");
      await until(() => state.feeds.length >= 1, "the feed");
      const feed = live();
      feed.push({ type: "snapshot", projects: {}, chats: {} });
      feed.push({
        type: "turn_started",
        project: "p1",
        chat: "pc2",
        origin: "auto",
        for: { id: "pc1", number: 1, title: "Beds", kind: "answering" },
        generation_id: "g1",
      });
      await until(() => document.querySelector(".sidebar .row-busy") !== null, "the spinner");
      expect(sidebarRows()).toEqual(["Beds", "Soil, answering"]);
      const reads = state.projectCalls.filter((call) => call === "chats p1").length;
      feed.push({ type: "turn_ended", project: "p1", chat: "pc2", outcome: "done" });
      /* The dot is the server's word, after the turn. */
      feed.push({ type: "chat", project: "p1", chat: "pc2", unread: true, waiting_requests: 0, waiting_answers: 0 });
      await until(() => document.querySelector(".sidebar .row-unread") !== null, "the dot");
      await until(
        () => state.projectCalls.filter((call) => call === "chats p1").length === reads + 1,
        "the chats read again",
      );
      /* A reply that didn't land moves nothing. */
      feed.push({ type: "turn_ended", project: "p1", chat: "pc1", outcome: "cancelled" });
      await new Promise((resolve) => setTimeout(resolve, 1200));
      expect(state.projectCalls.filter((call) => call === "chats p1").length).toBe(reads + 1);
    });

    it("on the Projects home, a project's files changing reads the projects again, for the cards' counts; elsewhere it doesn't", async () => {
      state.projects = [GARDEN];
      await mountAt("/p");
      await until(() => document.querySelector(".sidebar .project-card") !== null, "the cards");
      await until(() => state.feeds.length >= 1, "the feed");
      const feed = live();
      feed.push({ type: "snapshot", projects: {}, chats: {} });
      await new Promise((resolve) => setTimeout(resolve, 20));
      const reads = state.projectsListCalls;
      state.projects = [{ ...GARDEN, files_changed_unseen: 2 }];
      feed.push({ type: "files", project: "p1" });
      feed.push({ type: "files", project: "p1" });
      await until(() => document.querySelector(".sidebar .card-files") !== null, "the count");
      expect(document.querySelector(".sidebar .card-files")?.textContent).toBe("2 files changed by a chat since you last looked");
      /* Several events, one read. */
      expect(state.projectsListCalls).toBe(reads + 1);
      history.pushState(null, "", "/");
      window.dispatchEvent(new PopStateEvent("popstate"));
      await new Promise((resolve) => setTimeout(resolve, 20));
      const elsewhere = state.projectsListCalls;
      feed.push({ type: "files", project: "p1" });
      await new Promise((resolve) => setTimeout(resolve, 1200));
      expect(state.projectsListCalls).toBe(elsewhere);
    });

    it("the sidebar's cards follow a files event wherever they show; one that came while a project was open is read when they show next", async () => {
      state.projects = [{ ...GARDEN, files_changed_unseen: 2 }];
      await mountAt("/p/p1");
      await until(() => state.feeds.length >= 1, "the feed");
      const feed = live();
      feed.push({ type: "snapshot", projects: {}, chats: {} });
      await new Promise((resolve) => setTimeout(resolve, 50));
      const reads = state.projectsListCalls;
      /* Its Files tab seen: the server counts none now. No cards show, so nothing is read yet. */
      state.projects = [{ ...GARDEN, files_changed_unseen: 0 }];
      feed.push({ type: "files", project: "p1" });
      await new Promise((resolve) => setTimeout(resolve, 1200));
      expect(state.projectsListCalls).toBe(reads);
      history.pushState(null, "", "/settings");
      window.dispatchEvent(new PopStateEvent("popstate"));
      await until(() => document.querySelector(".sidebar .project-card") !== null, "the cards");
      await until(() => state.projectsListCalls === reads + 1, "the read");
      await until(() => document.querySelector(".sidebar .card-files") === null, "the count gone");
      /* On Settings the cards show, so a files event reads them again. */
      state.projects = [{ ...GARDEN, files_changed_unseen: 1 }];
      feed.push({ type: "files", project: "p1" });
      await until(() => document.querySelector(".sidebar .card-files") !== null, "the count");
      expect(document.querySelector(".sidebar .card-files")?.textContent).toBe("1 file changed by a chat since you last looked");
      expect(state.projectsListCalls).toBe(reads + 2);
    });

    it("the activity bar sits under the top bar on the project's pages only, naming its chats", async () => {
      state.projects = [GARDEN];
      state.projectChats = { p1: [{ ...BEDS }, { ...BEDS, id: "pc2", title: "Soil", project_number: 2 }] };
      await mountAt("/p/p1");
      await until(() => sidebarRows().join(",") === "Beds,Soil", "the project's chats");
      await until(() => state.feeds.length >= 1, "the feed");
      const feed = live();
      feed.push({
        type: "snapshot",
        projects: {
          p1: {
            running: {
              chat: "pc2",
              title: "Soil",
              for: { id: "pc1", number: 1, title: "Beds", kind: "answering" },
              work: "answering",
              reply: { n: 2, of: 10 },
              since: new Date().toISOString(),
            },
            queued: 0,
            cause: null,
            paused: [],
            auto_paused: null,
            needs_you: 0,
          },
        },
        chats: {},
      });
      await until(() => document.querySelector(".activity-bar") !== null, "the bar");
      const bar = document.querySelector(".activity-bar")!;
      expect(bar.previousElementSibling?.classList.contains("topbar")).toBe(true);
      expect(bar.querySelector(".activity-who")?.textContent?.replace(/\s+/g, " ").trim()).toBe("Soil is answering Beds");
      /* A Simple page shows no bar, whatever the project is doing. */
      history.pushState(null, "", "/");
      window.dispatchEvent(new PopStateEvent("popstate"));
      await until(() => document.querySelector(".activity-bar") === null, "no bar in Simple Mode");
      expect(document.querySelector(".activity-voice")).toBeNull();
    });

    it("the status voice is there, empty, before anything happens on the project's pages, so a reply starting and a pause are voiced", async () => {
      state.projects = [GARDEN];
      state.projectChats = { p1: [{ ...BEDS }, { ...BEDS, id: "pc2", title: "Soil", project_number: 2 }] };
      await mountAt("/p/p1");
      await until(() => sidebarRows().join(",") === "Beds,Soil", "the project's chats");
      await until(() => state.feeds.length >= 1, "the feed");
      const feed = live();
      feed.push({ type: "snapshot", projects: {}, chats: {} });
      await new Promise((resolve) => setTimeout(resolve, 20));
      const voice = document.querySelector('.activity-voice[role="status"]')!;
      expect(voice).not.toBeNull();
      expect(voice.textContent).toBe("");
      expect(document.querySelector(".activity-bar")).toBeNull();
      feed.push({
        type: "turn_started",
        project: "p1",
        chat: "pc2",
        origin: "auto",
        title: "Soil",
        for: { id: "pc1", number: 1, title: "Beds", kind: "answering" },
        work: "answering",
        reply: { n: 1, of: 10 },
        generation_id: "g1",
      });
      await until(() => document.querySelector(".activity-bar") !== null, "the bar");
      /* The same region, changed: voiced. */
      expect(document.querySelector(".activity-voice")).toBe(voice);
      expect(voice.textContent).toBe("Soil is answering Beds.");
      expect(document.querySelectorAll('[role="status"]').length).toBeGreaterThan(0);
      /* The turn ends and the bar goes; the pause brings it back, the region the same. */
      feed.push({ type: "turn_ended", project: "p1", chat: "pc2", outcome: "done" });
      await until(() => document.querySelector(".activity-bar") === null, "the bar gone");
      expect(voice.textContent).toBe("");
      feed.push({
        type: "project",
        project: "p1",
        auto_paused: null,
        paused: [{ chain: "k1", reason: "budget", first_words: "Plan", used: 10, budget: 10, more: 10, hidden: false }],
        needs_you: 0,
      });
      await until(() => document.querySelector(".activity-bar") !== null, "the bar back");
      expect(document.querySelector(".activity-voice")).toBe(voice);
      expect(voice.textContent).toBe("Automatic replies paused.");
    });

    it("an action in the bar that takes the bar away hands focus to the top bar, never the page", async () => {
      state.projects = [GARDEN];
      state.projectChats = { p1: [{ ...BEDS }] };
      await mountAt("/p/p1");
      await until(() => state.feeds.length >= 1, "the feed");
      const feed = live();
      feed.push({ type: "snapshot", projects: { p1: { auto_paused: "stopped", paused: [], needs_you: 0 } }, chats: {} });
      await until(() => document.querySelector(".activity-bar .activity-go") !== null, "Resume");
      const resume = document.querySelector<HTMLButtonElement>(".activity-bar .activity-go")!;
      resume.focus();
      resume.click();
      await until(() => state.projectCalls.includes("automatic resume p1"), "the resume");
      await until(() => document.querySelector(".activity-bar") === null, "the bar gone");
      await until(() => document.activeElement !== document.body, "focus kept");
      expect(document.activeElement).toBe(document.querySelector(".topbar"));
    });

    it("a deleted project's activity goes with it: the mode menu no longer counts it", async () => {
      state.projects = [GARDEN];
      state.projectChats = { p1: [{ ...BEDS }] };
      await mountAt("/p/p1");
      await until(() => page("project") !== null, "the project page");
      await until(() => state.feeds.length >= 1, "the feed");
      const feed = live();
      feed.push({
        type: "snapshot",
        projects: { p1: { auto_paused: "stopped", paused: [], needs_you: 2 } },
        chats: { pc1: { project: "p1", busy: null, unread: true, waiting_requests: 1, waiting_answers: 0 } },
      });
      await until(() => document.querySelector(".mode-count") !== null, "the mode count");
      state.projects = [];
      (state.pageProps.project.ondeleted as (id: string) => void)("p1");
      await until(() => document.querySelector(".mode-count") === null, "the count gone");
    });
  });

  describe("questions between a project's chats", () => {
    const PLANNER: Conversation = { ...BEDS, id: "pc2", title: "Planner", project_number: 2 };
    const piece = (id: string, kind: "note" | "request" | "answer", from: Conversation | null, to: Conversation) => ({
      id,
      number: 7,
      kind,
      state: "queued" as const,
      hold: null,
      from: from === null ? null : { id: from.id, number: from.project_number, title: from.title },
      to: { id: to.id, number: to.project_number ?? 0, title: to.title },
      request_number: null,
      text: "What soil?",
      text_chars: 10,
      created_at: "2026-09-30T00:00:00Z",
    });

    function deleteRow(title: string): void {
      const row = [...document.querySelectorAll(".sidebar .row")].find(
        (candidate) => candidate.querySelector(".title-text")?.textContent === title,
      );
      if (row === undefined) throw new Error(`no row ${title}`);
      row.querySelector<HTMLButtonElement>(".delete")!.click();
      flushSync();
    }

    it("deleting a project chat asks with what it does to messages between chats, read just then", async () => {
      state.projects = [{ ...GARDEN, chat_count: 2 }];
      state.projectChats = { p1: [BEDS, PLANNER] };
      state.mailSummaries = {
        pc1: {
          questions: [piece("m1", "request", PLANNER, BEDS)],
          unsent: [piece("m2", "note", BEDS, PLANNER)],
        },
      };
      const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
      const { api } = await import("./lib/api");
      const remove = vi.spyOn(api.conversations, "remove").mockResolvedValue(undefined);
      try {
        await mountAt("/p/p1");
        await until(() => sidebarRows().length === 2, "the project's chats");
        deleteRow("Beds");
        await until(() => confirm.mock.calls.length === 1, "the question");
        expect(state.summaryCalls).toEqual(["pc1"]);
        expect(confirm.mock.calls[0][0]).toBe(
          "Delete “Beds”? Planner's question to it won't be answered; Planner will be told. Its note to Planner won't arrive.",
        );
        /* Declined: nothing deleted. */
        await new Promise((resolve) => setTimeout(resolve, 10));
        expect(remove).not.toHaveBeenCalled();
        expect(sidebarRows()).toEqual(["Beds", "Planner"]);
      } finally {
        confirm.mockRestore();
        remove.mockRestore();
      }
    });

    it("a project chat with nothing to name keeps the plain question; a Simple chat asks the server nothing first", async () => {
      state.projects = [GARDEN];
      state.projectChats = { p1: [BEDS] };
      state.list = [{ ...CONVERSATION }];
      const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
      const { api } = await import("./lib/api");
      const remove = vi.spyOn(api.conversations, "remove").mockResolvedValue(undefined);
      try {
        await mountAt("/p/p1");
        await until(() => sidebarRows().join() === "Beds", "the project's chats");
        deleteRow("Beds");
        await until(() => remove.mock.calls.length === 1, "the delete");
        expect(confirm.mock.calls[0][0]).toBe("Delete this conversation?");
        expect(state.summaryCalls).toEqual(["pc1"]);
        pickMode("simple");
        await until(() => sidebarRows().join() === "New chat", "the Simple chats");
        deleteRow("New chat");
        await until(() => remove.mock.calls.length === 2, "the second delete");
        expect(confirm.mock.calls[1][0]).toBe("Delete this conversation?");
        expect(state.summaryCalls).toEqual(["pc1"]);
      } finally {
        confirm.mockRestore();
        remove.mockRestore();
      }
    });

    it("a summary that can't be read still asks, saying so; a second click while it is out asks once", async () => {
      state.projects = [GARDEN];
      state.projectChats = { p1: [BEDS] };
      state.summaryFail = true;
      let release = () => {};
      state.summaryGate = new Promise<void>((resolve) => (release = resolve));
      const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
      try {
        await mountAt("/p/p1");
        await until(() => sidebarRows().join() === "Beds", "the project's chats");
        deleteRow("Beds");
        deleteRow("Beds");
        await until(() => state.summaryCalls.length === 1, "the summary GET");
        release();
        await until(() => confirm.mock.calls.length === 1, "the question");
        await new Promise((resolve) => setTimeout(resolve, 10));
        expect(state.summaryCalls).toEqual(["pc1"]);
        expect(confirm).toHaveBeenCalledTimes(1);
        expect(confirm.mock.calls[0][0]).toBe(
          "Delete this conversation? What it would do to messages between this project's chats couldn't be checked.",
        );
        /* Settled: the next click asks again. */
        state.summaryGate = null;
        state.summaryFail = false;
        deleteRow("Beds");
        await until(() => confirm.mock.calls.length === 2, "the question again");
        expect(state.summaryCalls).toEqual(["pc1", "pc1"]);
      } finally {
        confirm.mockRestore();
      }
    });

    it("Project Mode turned off while the summary is read: no question, no delete, the off page", async () => {
      state.projects = [GARDEN];
      state.projectChats = { p1: [BEDS] };
      state.metaRows = { pc1: BEDS };
      const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
      const { api } = await import("./lib/api");
      const remove = vi.spyOn(api.conversations, "remove").mockResolvedValue(undefined);
      try {
        await mountAt("/p/p1");
        await until(() => sidebarRows().join() === "Beds", "the project's chats");
        state.projectOff = true;
        deleteRow("Beds");
        await until(() => document.querySelector(".off-page") !== null, "the off page");
        await new Promise((resolve) => setTimeout(resolve, 10));
        expect(state.summaryCalls).toEqual(["pc1"]);
        expect(confirm).not.toHaveBeenCalled();
        expect(remove).not.toHaveBeenCalled();
      } finally {
        confirm.mockRestore();
        remove.mockRestore();
      }
    });

    it("Open and answer opens the chat, which answers the question with nothing typed; Back and Forward never answer again", async () => {
      state.projects = [{ ...GARDEN, chat_count: 2 }];
      state.projectChats = { p1: [BEDS, PLANNER] };
      state.metaRows = { pc1: BEDS };
      state.detailExtra = { ...BEDS, inbox: [piece("m7", "request", PLANNER, BEDS)] };
      await mountAt("/p/p1");
      await until(() => page("project") !== null, "the project page");
      (state.pageProps.project.onanswer as (chatId: string, mailId: string) => void)("pc1", "m7");
      flushSync();
      expect(location.pathname).toBe("/c/pc1");
      await until(() => state.getCalls === 1, "ChatView's GET");
      state.releaseGet();
      await until(() => state.sendCalls.length === 1, "the answer");
      expect(state.sendCalls[0].content).toBe("");
      expect(state.sendCalls[0].opts.carry).toEqual(["m7"]);
      /* The question is never in the URL: Back to the page and Forward open the chat only. */
      history.back();
      await until(() => location.pathname === "/p/p1", "Back on the project page");
      history.forward();
      await until(() => location.pathname === "/c/pc1", "Forward to the chat");
      await until(() => state.getCalls >= 3, "the chat's GET again");
      state.releaseGet();
      await new Promise((resolve) => setTimeout(resolve, 30));
      expect(state.sendCalls).toHaveLength(1);
    });

    it("back on a project's page from one of its chats, its chats (and their waiting counts) are read again", async () => {
      state.projects = [GARDEN];
      state.projectChats = { p1: [BEDS] };
      state.metaRows = { pc1: BEDS };
      await mountAt("/c/pc1");
      await until(() => sidebarRows().join() === "Beds", "the project's chats");
      expect(document.querySelector(".sidebar .row-waiting")).toBeNull();
      const asked = state.projectCalls.filter((call) => call === "chats p1").length;
      state.projectChats = { p1: [{ ...BEDS, waiting_requests: 2, waiting_answers: 1 }] };
      click(".sidebar .project-name");
      expect(location.pathname).toBe("/p/p1");
      await until(() => state.projectCalls.filter((call) => call === "chats p1").length === asked + 1, "the re-read");
      await until(() => document.querySelector(".sidebar .row-waiting") !== null, "the count");
      expect(document.querySelector(".sidebar .row-waiting")?.textContent?.trim()).toBe("3");
      /* A dismissal on the page reads them again too. */
      (state.pageProps.project.onmailchanged as () => void)();
      await until(() => state.projectCalls.filter((call) => call === "chats p1").length === asked + 2, "the next re-read");
    });
  });

  describe("turned off by an admin", () => {
    const OFF_TEXT =
      "An admin has turned Project Mode off, so projects and their chats can't be opened. Nothing was deleted. A reply already being written finishes in the background, unless it was reading the project's files: that one was stopped, and your message will be back in the chat's composer when Project Mode is on again.";

    function turnOff(): void {
      state.me = { ...state.me, modes: { project: false } };
      state.projectOff = true;
    }

    function offPage(): HTMLElement | null {
      return document.querySelector<HTMLElement>(".off-page");
    }

    function offLinks(): Array<[string, string | null]> {
      return [...document.querySelectorAll<HTMLAnchorElement>(".off-page a")].map((link) => [
        link.textContent?.trim() ?? "",
        link.getAttribute("href"),
      ]);
    }

    /* The off page as a whole: its h1 in a header with no trail, its text, its links. */
    function expectOffPage(links: Array<[string, string | null]>): void {
      expect(document.querySelector("header h1")?.textContent?.trim()).toBe("Project Mode is turned off");
      expect(document.querySelector("header nav.trail")).toBeNull();
      expect(document.querySelector("header .rename")).toBeNull();
      expect(offPage()?.querySelector("p")?.textContent?.replace(/\s+/g, " ").trim()).toBe(OFF_TEXT);
      expect(offLinks()).toEqual(links);
      expect(document.querySelector(".notfound")).toBeNull();
      expect(document.querySelector(".chat")).toBeNull();
      expect(page("project")).toBeNull();
      expect(page("projects-home")).toBeNull();
    }

    function setVisibility(value: "visible" | "hidden"): void {
      Object.defineProperty(document, "visibilityState", { configurable: true, get: () => value });
      document.dispatchEvent(new Event("visibilitychange"));
    }

    afterEach(() => {
      delete (document as { visibilityState?: unknown }).visibilityState;
    });

    it("a project chat's delete asks the plain question and never reads the mail summary, which would be refused", async () => {
      turnOff();
      state.list = [{ ...CONVERSATION }, { ...BEDS }];
      const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
      try {
        await mountAt("/");
        await until(() => sidebarRows().includes("Beds"), "the row");
        const row = [...document.querySelectorAll(".sidebar .row")].find(
          (candidate) => candidate.querySelector(".title-text")?.textContent === "Beds",
        )!;
        row.querySelector<HTMLButtonElement>(".delete")!.click();
        await until(() => confirm.mock.calls.length === 1, "the question");
        expect(confirm.mock.calls[0][0]).toBe("Delete this conversation?");
        expect(state.summaryCalls).toEqual([]);
      } finally {
        confirm.mockRestore();
      }
    });

    it("no mode menu, the sidebar in Simple Mode, and nothing of Project Mode fetched", async () => {
      turnOff();
      state.projects = [GARDEN];
      state.list = [{ ...CONVERSATION }];
      state.scoped["bungalow.mode"] = "project";
      await mountAt("/");
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(modeValue()).toBeNull();
      expect(projectMode()).toBe(false);
      expect(sidebarRows()).toEqual(["New chat"]);
      expect(document.querySelector('.sidebar .new[aria-label="New project"]')).toBeNull();
      click('a[aria-label="Settings"]');
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(projectMode()).toBe(false);
      expect(state.projectsListCalls).toBe(0);
      expect(state.projectCalls).toEqual([]);
    });

    it("/p, a project's page, a file and its new chat are the off page, the URL kept", async () => {
      for (const path of ["/p", "/p/p1", "/p/p1/files/f1", "/p/p1/new"]) {
        turnOff();
        state.projects = [GARDEN];
        state.projectChats = { p1: [BEDS] };
        await mountAt(path);
        await until(() => offPage() !== null, `the off page on ${path}`);
        expectOffPage([["Go to Simple Mode", "/"]]);
        await new Promise((resolve) => setTimeout(resolve, 20));
        expect(location.pathname).toBe(path);
        expect(modeValue()).toBeNull();
        unmount(component!);
        component = null;
        document.body.innerHTML = "";
      }
    });

    it("/p stays the off page, not Simple Mode's home, for an owner outside the group", async () => {
      state.me = { ...state.me, may_create_projects: false };
      state.projects = [GARDEN];
      await mountAt("/p");
      await until(() => cards().join() === "Garden", "the cards");
      /* Refused from anywhere: the mode goes, and with it the only reason /p was kept. */
      state.offListener?.();
      flushSync();
      expect(offPage()).not.toBeNull();
      await new Promise((resolve) => setTimeout(resolve, 30));
      expect(location.pathname).toBe("/p");
      expect(offPage()).not.toBeNull();
    });

    it("a deep link to a project chat its lookup refuses is the off page, never Not found", async () => {
      turnOff();
      state.list = [{ ...CONVERSATION }];
      state.metaRows = { pc1: BEDS };
      await mountAt("/c/pc1");
      await until(() => offPage() !== null, "the off page");
      expect(state.metaCalls).toEqual(["pc1"]);
      expectOffPage([["Go to Simple Mode", "/"]]);
      expect(document.querySelector("header h1")?.textContent).not.toContain("Not found");
      /* Go to Simple Mode, and a Simple chat still opens (control). */
      click('.off-page a[href="/"]');
      expect(location.pathname).toBe("/");
      await until(() => attachButton() !== null, "the new-chat composer");
      click(".sidebar .row .title");
      expect(location.pathname).toBe("/c/c1");
      await until(() => document.querySelector(".chat") !== null, "the Simple chat");
      expect(offPage()).toBeNull();
    });

    it("a refused send in an open project chat turns the page into the off page", async () => {
      state.projects = [GARDEN];
      state.projectChats = { p1: [BEDS] };
      state.metaRows = { pc1: BEDS };
      await mountAt("/c/pc1");
      await until(() => trail().length === 2, "the trail");
      await until(() => state.getCalls === 1, "ChatView's GET");
      state.releaseGet();
      await until(
        () => document.querySelector<HTMLTextAreaElement>(".composer textarea")?.disabled === false,
        "the composer",
      );
      expect(modeValue()).toBe("project");
      state.projectOff = true;
      typeText("hello");
      document.querySelector<HTMLTextAreaElement>(".composer textarea")!.focus();
      click("button.send");
      await until(() => offPage() !== null, "the off page");
      expect(state.sendCalls.map((call) => call.content)).toEqual(["hello"]);
      expectOffPage([["Go to Simple Mode", "/"]]);
      expect(location.pathname).toBe("/c/pc1");
      expect(modeValue()).toBeNull();
      expect(projectMode()).toBe(false);
      /* The composer holding focus went with the chat. */
      await until(
        () => document.activeElement === document.querySelector("header.topbar"),
        "focus on the top bar",
      );
    });

    it("becoming visible re-reads identity: back on, the page returns and Project Mode is fetched again", async () => {
      turnOff();
      state.projects = [GARDEN];
      state.projectChats = { p1: [BEDS] };
      await mountAt("/p/p1");
      await until(() => offPage() !== null, "the off page");
      expect(state.projectsListCalls).toBe(0);
      const chatsAsked = state.projectCalls.filter((call) => call === "chats p1").length;
      const meAsked = state.meCalls;

      state.me = { ...state.me, modes: { project: true } };
      state.projectOff = false;
      setVisibility("hidden");
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(state.meCalls).toBe(meAsked);
      expect(offPage()).not.toBeNull();

      setVisibility("visible");
      await until(() => page("project") !== null, "the project page");
      expect(state.meCalls).toBe(meAsked + 1);
      expect(offPage()).toBeNull();
      await until(() => state.projectsListCalls === 1, "the list");
      await until(
        () => state.projectCalls.filter((call) => call === "chats p1").length === chatsAsked + 1,
        "the project's chats",
      );
      await until(() => trail().join() === "Projects,/p", "the trail");
      await until(() => modeValue() === "project", "Project Mode");
      expect(sidebarRows()).toEqual(["Beds"]);
    });

    it("the page turning back from the off page puts focus on the top bar, not <body>", async () => {
      turnOff();
      state.projects = [GARDEN];
      state.projectChats = { p1: [BEDS] };
      await mountAt("/p/p1");
      await until(() => offPage() !== null, "the off page");
      document.querySelector<HTMLAnchorElement>(".off-page a")!.focus();
      state.me = { ...state.me, modes: { project: true } };
      state.projectOff = false;
      setVisibility("visible");
      await until(() => page("project") !== null, "the project page");
      await until(() => document.activeElement === document.querySelector("header.topbar"), "focus on the top bar");
    });

    it("a project chat's delete refused because the mode went off says nothing more: the off page says why", async () => {
      state.projects = [GARDEN];
      state.projectChats = { p1: [BEDS] };
      state.metaRows = { pc1: BEDS };
      await mountAt("/c/pc1");
      await until(() => document.querySelector(".sidebar .row.active .delete") !== null, "the chat's row");
      const ask = vi.spyOn(window, "confirm").mockReturnValue(true);
      const alerted = vi.spyOn(window, "alert").mockImplementation(() => {});
      const { api, ApiError } = await import("./lib/api");
      const remove = vi.spyOn(api.conversations, "remove").mockImplementation(async () => {
        turnOff();
        state.offListener?.();
        throw new ApiError(403, { error: "project_mode_off", message: "Project Mode is turned off." });
      });
      try {
        click(".sidebar .row.active .delete");
        await until(() => offPage() !== null, "the off page");
        await new Promise((resolve) => setTimeout(resolve, 20));
        expect(remove).toHaveBeenCalledWith("pc1");
        expect(alerted).not.toHaveBeenCalled();
      } finally {
        ask.mockRestore();
        alerted.mockRestore();
        remove.mockRestore();
      }
    });

    it("a re-read answered after a refusal it did not see keeps the mode off", async () => {
      state.projects = [GARDEN];
      await mountAt("/p");
      await until(() => page("projects-home") !== null, "the Projects home");
      let releaseMe = () => {};
      state.meGate = new Promise<void>((resolve) => (releaseMe = resolve));
      setVisibility("visible");
      await until(() => state.meCalls === 2, "the re-read");
      /* Refused meanwhile: off, and the re-read's older "on" does not undo it. */
      state.offListener?.();
      flushSync();
      expect(offPage()).not.toBeNull();
      releaseMe();
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(offPage()).not.toBeNull();
    });

    it("a refusal before identity lands wins over its answer", async () => {
      state.projects = [GARDEN];
      state.projectChats = { p1: [BEDS] };
      let releaseMe = () => {};
      state.meGate = new Promise<void>((resolve) => (releaseMe = resolve));
      state.projectOff = true;
      history.replaceState(null, "", "/p/p1");
      component = mount(App, { target: document.body });
      await until(() => state.projectCalls.includes("chats p1"), "the chats GET");
      await until(() => offPage() !== null, "the off page before identity");
      releaseMe();
      await until(() => document.querySelector("footer .user")?.textContent === "u1", "identity");
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(offPage()).not.toBeNull();
      expect(modeValue()).toBeNull();
      /* Off from the start: the boot never asked for the list. */
      expect(state.projectsListCalls).toBe(0);
    });

    it("admins also get the way back to Admin", async () => {
      turnOff();
      state.me = { ...state.me, is_admin: true };
      await mountAt("/p/p1");
      await until(() => offPage() !== null, "the off page");
      expectOffPage([
        ["Go to Simple Mode", "/"],
        ["Turn it back on in Admin", "/admin"],
      ]);
      click('.off-page a[href="/admin"]');
      expect(location.pathname).toBe("/admin");
      await until(() => page("admin") !== null, "the admin page");
    });

    it("the switch's own save reaches the shell through onmodes: off at once, back on refetching", async () => {
      state.me = { ...state.me, is_admin: true };
      state.projects = [GARDEN];
      await mountAt("/admin");
      await until(() => page("admin") !== null, "the admin page");
      await until(() => modeValue() === "simple", "the switcher");
      const onmodes = state.pageProps.admin.onmodes as (modes: { project: boolean }) => void;
      onmodes({ project: false });
      flushSync();
      expect(modeValue()).toBeNull();
      const listed = state.projectsListCalls;
      onmodes({ project: true });
      flushSync();
      await until(() => state.projectsListCalls === listed + 1, "the list asked again");
      await until(() => modeValue() === "simple", "the switcher back");
      /* The same state again asks nothing. */
      onmodes({ project: true });
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(state.projectsListCalls).toBe(listed + 1);
    });
  });
});

describe("pendingReasoningLevel threading", () => {
  /* NewChat and ChatView are stubbed HERE, in a fresh module graph — the
   * file-level mocks keep the real ones for the suites above. The shell's
   * contract: oncreated's fourth argument reaches ChatView's
   * `pendingReasoningLevel`, alongside pendingSend/pendingAttachments, and
   * a click on the now-active sidebar row leaves all three in place. The
   * svelte runtime is inlined under vitest, so mount/flush/unmount must
   * come from the same fresh graph as the component. */
  let fresh: typeof import("svelte");
  let freshComponent: Record<string, unknown> | null = null;

  async function mountFresh(): Promise<void> {
    vi.resetModules();
    vi.doMock("./lib/NewChat.svelte", () => pageStub("newchat"));
    vi.doMock("./lib/ChatView.svelte", () => pageStub("chat"));
    fresh = await import("svelte");
    const { default: FreshApp } = await import("./App.svelte");
    freshComponent = fresh.mount(FreshApp, { target: document.body });
    await until(() => page("newchat") !== null, "the new-chat stub");
    await until(() => document.querySelector("footer .user")?.textContent === "u1", "identity");
  }

  function handOver(level: string | null | undefined): void {
    const oncreated = state.pageProps.newchat.oncreated as (...args: unknown[]) => void;
    if (level === undefined) oncreated({ ...CONVERSATION }, "hello", ["a1"]);
    else oncreated({ ...CONVERSATION }, "hello", ["a1"], level);
    fresh.flushSync();
  }

  afterEach(() => {
    if (freshComponent !== null) fresh.unmount(freshComponent);
    freshComponent = null;
    vi.doUnmock("./lib/NewChat.svelte");
    vi.doUnmock("./lib/ChatView.svelte");
  });

  it("hands the level to ChatView with the message and ids, and open() on the active id keeps it", async () => {
    await mountFresh();
    handOver("high");
    await until(() => page("chat") !== null, "the chat stub");
    expect(page("newchat")).toBeNull();
    expect(location.pathname).toBe("/c/c1");
    const props = state.pageProps.chat;
    expect(props.id).toBe("c1");
    expect(props.pendingSend).toBe("hello");
    expect(props.pendingAttachments).toEqual(["a1"]);
    expect(props.pendingReasoningLevel).toBe("high");

    /* The sidebar row for the new conversation is the active one; clicking
     * it must not rebuild the view (which would remount nothing — the key
     * is unchanged — but flip every pending prop to undefined). */
    const stub = page("chat");
    const row = document.querySelector<HTMLElement>(".row.active .title");
    if (row === null) throw new Error("the new conversation is not the active sidebar row");
    row.click();
    fresh.flushSync();
    expect(page("chat")).toBe(stub);
    expect(props.pendingReasoningLevel).toBe("high");
    expect(props.pendingSend).toBe("hello");
    expect(props.pendingAttachments).toEqual(["a1"]);
    expect(location.pathname).toBe("/c/c1");
  });

  it("null (the model's default) rides through as null; a three-argument hand-over reads as null too", async () => {
    await mountFresh();
    handOver(null);
    await until(() => page("chat") !== null, "the chat stub");
    expect(state.pageProps.chat.pendingReasoningLevel).toBeNull();
    fresh.unmount(freshComponent!);
    freshComponent = null;
    document.body.innerHTML = "";
    state.pageProps = {};
    history.replaceState(null, "", "/");

    await mountFresh();
    handOver(undefined);
    await until(() => page("chat") !== null, "the chat stub");
    expect(state.pageProps.chat.pendingReasoningLevel).toBeNull();
    expect(state.pageProps.chat.pendingSend).toBe("hello");
  });
});
