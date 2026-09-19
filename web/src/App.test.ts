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
 * and the header's inline rename. The three page components other than the
 * chat (Settings, Admin, AdminEndpoint) are stubbed: this suite pins what
 * the shell renders and hands them, not their insides.
 *
 * M3.5 adds the pending reasoning level: NewChat's oncreated hands a fourth
 * argument (the level its composer showed, or null for the model's
 * default) that must reach ChatView as `pendingReasoningLevel` and survive
 * open() on the active id like the other two pending props. That suite
 * stubs NewChat and ChatView in a fresh module graph, so it does not wait
 * on their own M3.5 changes. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type {
  Conversation,
  ConversationDetail,
  Me,
  ModelOption,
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
  me: { uid: "u1", username: "u1", is_admin: false } as Me,
  /* The uid-scoped storage the toggles mock serves (base → value),
   * and a gate that holds every scoped read open while set. */
  scoped: {} as Record<string, string>,
  scopedGate: null as Promise<void> | null,
  list: [] as Conversation[],
  /* The props each stubbed page component was last mounted with. */
  pageProps: {} as Record<string, Record<string, unknown>>,
}));

const CONVERSATION: Conversation = {
  id: "c1",
  endpoint_id: "e1",
  model: "m1",
  title: "New chat",
  system_prompt_name: null,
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
  return {
    ...actual,
    api: {
      ...actual.api,
      me: async () => ({ ...state.me }),
      models: async () => [model],
      conversations: {
        ...actual.api.conversations,
        list: async () => {
          state.listCalls += 1;
          return structuredClone(state.list);
        },
        create: async () => structuredClone(conversation),
        get: async () => {
          state.getCalls += 1;
          await new Promise<void>((resolve) => (state.releaseGet = resolve));
          return structuredClone(detail);
        },
        rename: async (id: string, title: string) => {
          state.renameCalls.push({ id, title });
          const row = state.list.find((c) => c.id === id) ?? conversation;
          return { ...row, title, updated_at: "2026-09-02T01:00:00Z" };
        },
        availability: async () => ({ available: true, reason: null }),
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
vi.mock("./lib/AdminEndpoint.svelte", () => pageStub("admin-endpoint"));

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
  state.me = { uid: "u1", username: "u1", is_admin: false };
  state.scoped = {};
  state.scopedGate = null;
  document.documentElement.removeAttribute("data-sidebar");
  localStorage.removeItem("bungalow.sidebar");
  state.list = [];
  state.pageProps = {};
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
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
    state.me = { uid: "u1", username: "u1", is_admin: true };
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

  it("M5.4: the endpoint page's panel rides the URL — pushed, no remount, popstate and replace both reach the prop", async () => {
    state.me = { uid: "u1", username: "u1", is_admin: true };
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
  const menu = () => document.querySelector<HTMLButtonElement>('button.menu[aria-label="Toggle conversation list"]')!;
  const aside = () => document.querySelector<HTMLElement>(".sidebar")!;

  it("a flip made before the scoped read lands is not reverted by it (a review's race)", async () => {
    let release: () => void = () => {};
    state.scopedGate = new Promise<void>((resolve) => (release = resolve));
    await mountAt("/");
    menu().click();
    flushSync();
    expect(aside().classList.contains("rail")).toBe(true);
    /* The boot read now lands with "no key" — and must NOT undo the click
     * or erase the hint it wrote. */
    release();
    state.scopedGate = null;
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(aside().classList.contains("rail")).toBe(true);
    expect(localStorage.getItem("bungalow.sidebar")).toBe("collapsed");
    await until(() => state.scoped["bungalow.sidebarCollapsed"] === "1", "the scoped write");
  });

  it("M5.9: below the drawer breakpoint the glyph follows the drawer — lines closed, chevron open", async () => {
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
      expect(menu().getAttribute("aria-expanded")).toBe("false");
      expect(menu().querySelector("path.glyph-show")).not.toBeNull();
      menu().click();
      flushSync();
      expect(menu().getAttribute("aria-expanded")).toBe("true");
      expect(menu().querySelector("path.glyph-hide")).not.toBeNull();
      expect(menu().querySelector("path.glyph-show")).toBeNull();
      /* The drawer, not the rail: the collapsed flag is untouched. */
      expect(aside().classList.contains("rail")).toBe(false);
      expect(document.documentElement.getAttribute("data-sidebar")).toBeNull();
    } finally {
      Object.defineProperty(window, "matchMedia", { configurable: true, value: desktop });
    }
  });

  it("the top-bar button collapses to a rail on desktop, reports aria-expanded, and persists per uid with the hint", async () => {
    await mountAt("/");
    expect(menu().getAttribute("aria-expanded")).toBe("true");
    expect(aside().classList.contains("rail")).toBe(false);
    /* The glyph follows the state — a chevron while the list shows. */
    expect(menu().querySelector("path.glyph-hide")).not.toBeNull();
    expect(menu().querySelector("path.glyph-show")).toBeNull();
    menu().click();
    flushSync();
    expect(aside().classList.contains("rail")).toBe(true);
    expect(menu().getAttribute("aria-expanded")).toBe("false");
    expect(menu().querySelector("path.glyph-show")).not.toBeNull();
    expect(menu().querySelector("path.glyph-hide")).toBeNull();
    expect(document.documentElement.getAttribute("data-sidebar")).toBe("collapsed");
    expect(localStorage.getItem("bungalow.sidebar")).toBe("collapsed");
    await until(() => state.scoped["bungalow.sidebarCollapsed"] === "1", "the scoped write");
    /* The drawer stayed closed: on desktop the button is not the drawer's. */
    expect(document.querySelector(".backdrop")).toBeNull();

    /* A remount for the same uid restores it — from the scoped key, not the
     * hint (the hint only bridges the first paint). */
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    localStorage.removeItem("bungalow.sidebar");
    document.documentElement.removeAttribute("data-sidebar");
    state.listCalls = 0;
    await mountAt("/");
    await until(() => aside().classList.contains("rail"), "the restored rail");
    expect(menu().getAttribute("aria-expanded")).toBe("false");
    expect(document.documentElement.getAttribute("data-sidebar")).toBe("collapsed");

    /* Another uid on the same browser: the hint painted the rail, then that
     * user's own (absent) choice expands it. */
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.scoped = {};
    state.me = { uid: "u2", username: "u2", is_admin: false };
    state.listCalls = 0;
    history.replaceState(null, "", "/");
    component = mount(App, { target: document.body });
    await until(() => document.querySelector("footer .user")?.textContent === "u2", "the other user");
    await until(() => !aside().classList.contains("rail"), "expanded for the other user");
    expect(document.documentElement.hasAttribute("data-sidebar")).toBe(false);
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
    const elsewhere = document.querySelector<HTMLButtonElement>('button[aria-label="Toggle conversation list"]');
    if (elsewhere === null) throw new Error("no menu button");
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
