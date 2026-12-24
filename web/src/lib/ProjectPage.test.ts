/* The project page against a scripted fetch, hosted by a stand-in for the
 * shell (the URL drives the open file): its chats (from the shell) as
 * links, New chat, the Files and Chats tabs at every width, the remembered
 * tab, the upload queue above both, and deletion behind one confirm naming
 * the project, its files and its running uploads as they are now — never
 * asked once the page is left, and cancelling the uploads only once
 * confirmed, or once the project turns out deleted elsewhere. The Chats tab
 * names the models the project's chats use. Showing Files marks its files
 * seen, once the tab shown is known. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { Conversation, FeedEvent, Project } from "./api";
import { applyEvent, clearActivity } from "./projectFeed.svelte";
import ProjectPage from "./ProjectPage.svelte";
import source from "./ProjectPage.svelte?raw";
import { clearLeaveGuard, setLeaveGuard } from "./leaveGuard";
import ProjectPageHost from "./ProjectPageHost.test.svelte";

const scoped = vi.hoisted(() => ({
  values: {} as Record<string, string>,
  gate: null as Promise<void> | null,
  writes: [] as Array<[string, string | null]>,
  order: [] as string[],
}));

vi.mock("./toggles", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./toggles")>();
  return {
    ...actual,
    readScopedItem: async (base: string) => {
      if (scoped.gate !== null) await scoped.gate;
      return scoped.values[base] ?? null;
    },
    writeScopedItem: async (base: string, value: string | null) => {
      scoped.writes.push([base, value]);
    },
  };
});

vi.mock("./uploads.svelte", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./uploads.svelte")>();
  return {
    ...actual,
    cancelProject: (projectId: string) => {
      scoped.order.push(`cancel ${projectId}`);
      actual.cancelProject(projectId);
    },
  };
});

const uploadsModule = await import("./uploads.svelte");

interface Call {
  method: string;
  path: string;
}
interface Reply {
  status?: number;
  body?: unknown;
}

let calls: Call[] = [];
let handlers: Array<{ method: string; path: string; reply: () => Reply | Promise<Reply> }> = [];
let component: Record<string, unknown> | null = null;

function on(method: string, path: string, reply: () => Reply | Promise<Reply>): void {
  handlers.unshift({ method, path, reply });
}

const PROJECT: Project = {
  id: "p1",
  name: "Garden",
  created_at: "2026-09-20T00:00:00Z",
  updated_at: "2026-09-20T00:00:00Z",
  last_active: "2026-09-20T00:00:00Z",
  chat_count: 2,
};

const NO_FILES = { chats: 2, files: 0, folders: 0, versions: 0, bytes_freed: 0 };

function chat(id: string, title: string): Conversation {
  return {
    id,
    endpoint_id: "e1",
    model: "m1",
    title,
    system_prompt_name: null,
    project_id: "p1",
    project_number: 1,
    created_at: "2026-09-20T00:00:00Z",
    updated_at: "2026-09-20T00:00:00Z",
  };
}

const FILE = {
  id: "f1",
  kind: "file",
  name: "a.md",
  parent_id: null,
  created_at: "2026-09-20T00:00:00Z",
  updated_at: "2026-09-20T00:00:00Z",
  size: 10,
  version_count: 1,
  latest: { id: "v1", reader: "text", format: "Text" },
};

/* An upload that never answers, so the store keeps it in flight. */
class SilentXHR {
  upload = {};
  open(): void {}
  setRequestHeader(): void {}
  getResponseHeader(): null {
    return null;
  }
  send(): void {}
  abort(this: { onabort?: () => void }): void {
    this.onabort?.();
  }
}

beforeEach(() => {
  calls = [];
  handlers = [];
  scoped.values = {};
  scoped.gate = null;
  scoped.writes = [];
  scoped.order = [];
  history.replaceState({ from: "/p" }, "", "/p/p1");
  on("GET", "/api/projects/p1", () => ({ body: structuredClone(PROJECT) }));
  on("GET", "/api/projects/p1/delete-summary", () => ({ body: { ...NO_FILES } }));
  on("GET", "/api/projects/p1/mail?view=recent", () => ({ body: { view: "recent", mail: [] } }));
  on("GET", "/api/projects/p1/mail?view=waiting", () => ({
    body: { view: "waiting", questions: [], answers: [], answering: [] },
  }));
  on("GET", "/api/projects/p1/folders/root", () => ({
    body: { folder: { id: null, name: null, path: [] }, project_entries: 1, entries: [FILE] },
  }));
  on("GET", "/api/projects/p1/files/f1", () => ({ body: { entry: FILE, path: [] } }));
  on("GET", "/api/storage", () => ({
    body: {
      used_bytes: 0,
      quota_bytes: 1024 ** 3,
      file_max_bytes: 1024 ** 3,
      low_disk: false,
      person_entries: 1,
      person_entries_max: 50000,
      project_entries_max: 5000,
      depth_max: 16,
      batch_max: 500,
    },
  }));
  on("POST", "/api/projects/p1/files/check", () => ({
    body: { dirs: [], files: [{ state: "new" }, { state: "new" }, { state: "new" }], new_entries: 3, project_entries: 1 },
  }));
  vi.stubGlobal("XMLHttpRequest", SilentXHR);
  vi.stubGlobal("fetch", async (path: string, init: RequestInit = {}) => {
    const call: Call = { method: (init.method ?? "GET").toUpperCase(), path };
    calls.push(call);
    if (call.method === "DELETE") scoped.order.push(`DELETE ${path}`);
    const handler = handlers.find((h) => h.method === call.method && h.path === path);
    const out = handler ? await handler.reply() : { status: 404, body: { detail: "no route" } };
    const status = out.status ?? 200;
    return {
      ok: status >= 200 && status < 300,
      status,
      statusText: String(status),
      headers: { get: () => null },
      json: async () => out.body ?? null,
    } as unknown as Response;
  });
});

afterEach(async () => {
  if (component !== null) unmount(component);
  component = null;
  uploadsModule.cancelProject("p1");
  for (const batch of [...uploadsModule.uploads.batches]) uploadsModule.dismiss(batch.id);
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  await new Promise((resolve) => setTimeout(resolve, 10));
});

async function mountPage(props: Record<string, unknown> = {}) {
  const log: Array<[string, string]> = [];
  const ondeleted = vi.fn((id: string) => scoped.order.push(`ondeleted ${id} at ${location.pathname}`));
  const onloaded = vi.fn();
  component = mount(ProjectPageHost, {
    target: document.body,
    props: {
      chats: [chat("c1", "Beds"), chat("c2", "Soil")],
      log,
      ondeleted,
      onloaded,
      ...props,
    },
  });
  await vi.waitFor(() => expect(document.querySelector(".chats")).not.toBeNull());
  return { log, ondeleted, onloaded };
}

function button(label: string): HTMLButtonElement {
  const found = [...document.querySelectorAll<HTMLButtonElement>("button")].find(
    (b) => b.textContent?.trim() === label,
  );
  if (found === undefined) throw new Error(`no button ${label}`);
  return found;
}

function tab(name: "files" | "chats"): HTMLButtonElement {
  return document.querySelector<HTMLButtonElement>(`#tab-${name}`)!;
}

function key(element: Element, name: string): void {
  element.dispatchEvent(new KeyboardEvent("keydown", { key: name, bubbles: true, cancelable: true }));
  flushSync();
}

describe("ProjectPage", () => {
  it("the Chats list puts the number beside a title two chats share, and only there", async () => {
    await mountPage({
      chats: [
        { ...chat("c1", "Plan"), project_number: 4 },
        { ...chat("c2", "Plan"), project_number: 7 },
        { ...chat("c3", "Soil"), project_number: 8 },
      ],
    });
    const links = [...document.querySelectorAll<HTMLAnchorElement>(".chat-list a")];
    expect(links.map((a) => a.querySelector(".chat-name")?.textContent?.replace(/\s+/g, " ").trim())).toEqual([
      "Plan #4",
      "Plan #7",
      "Soil",
    ]);
    expect(links.map((a) => a.querySelector(".chat-number")?.textContent ?? null)).toEqual(["#4", "#7", null]);
    expect(links.map((a) => a.querySelector(".chat-title")?.textContent)).toEqual(["Plan", "Plan", "Soil"]);
  });

  it("lists the project's chats as links; New chat and a chat route in-app", async () => {
    const { log, onloaded } = await mountPage();
    const links = [...document.querySelectorAll<HTMLAnchorElement>(".chat-list a")];
    expect(links.map((a) => [a.querySelector(".chat-title")?.textContent, a.getAttribute("href")])).toEqual([
      ["Beds", "/c/c1"],
      ["Soil", "/c/c2"],
    ]);
    expect(document.querySelector(".chats .top .hint")?.textContent).toBe("2 chats");
    links[1].click();
    expect(log).toEqual([["/c/c2", "push"]]);
    history.replaceState({ from: "/p" }, "", "/p/p1");
    document.querySelector<HTMLAnchorElement>("a.new-chat")!.click();
    expect(log[1]).toEqual(["/p/p1/new", "push"]);
    expect(onloaded).toHaveBeenCalledWith(PROJECT);
    expect(document.querySelector("textarea")).toBeNull();
  });

  it("the Chats tab shows the project's recent notes above its chats, read again when Chats is chosen again", async () => {
    let answer: unknown[] = [];
    on("GET", "/api/projects/p1/mail?view=recent", () => ({ body: { view: "recent", mail: structuredClone(answer) } }));
    answer = [
      {
        id: "m1",
        number: 1,
        kind: "note",
        state: "read",
        hold: null,
        from: { id: "c1", number: 1, title: "Beds" },
        to: { id: "c2", number: 2, title: "Soil" },
        request_number: null,
        text: "Tomatoes go in bed 3.",
        text_chars: 21,
        created_at: "2026-09-29T10:00:00Z",
        queued_at: "2026-09-29T10:00:00Z",
      },
    ];
    await mountPage();
    await vi.waitFor(() => expect(document.querySelector(".chats .recent-notes")).not.toBeNull());
    const reads = () => calls.filter((call) => call.path === "/api/projects/p1/mail?view=recent").length;
    expect(reads()).toBe(1);
    const panel = document.querySelector("#panel-chats")!;
    const notes = panel.querySelector(".recent-notes")!;
    const list = panel.querySelector(".chat-list")!;
    expect(notes.compareDocumentPosition(list) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(notes.querySelector(".note-first")?.textContent).toBe("Tomatoes go in bed 3.");
    expect([...notes.querySelectorAll("a.note-chat")].map((a) => a.getAttribute("href"))).toEqual(["/c/c1", "/c/c2"]);
    /* Choosing Files then Chats reads again; choosing the tab it is on does not. */
    tab("files").click();
    flushSync();
    expect(reads()).toBe(1);
    tab("chats").click();
    await vi.waitFor(() => expect(reads()).toBe(2));
    tab("chats").click();
    flushSync();
    expect(reads()).toBe(2);
  });

  it("the Chats tab shows what waits between its chats above Recent notes, counts it on its label, and reads it again when chosen again", async () => {
    const question = (id: string, to: Conversation) => ({
      id,
      number: 7,
      kind: "request",
      state: "queued",
      hold: null,
      from: { id: "c1", number: 1, title: "Beds" },
      to: { id: to.id, number: 2, title: to.title },
      request_number: null,
      text: "Which soil?",
      text_chars: 11,
      created_at: "2026-09-30T10:00:00Z",
      queued_at: "2026-09-30T10:00:00Z",
    });
    let body: Record<string, unknown> = { view: "waiting", questions: [question("q1", chat("c2", "Soil"))], answers: [], answering: [] };
    on("GET", "/api/projects/p1/mail?view=waiting", () => ({ body: structuredClone(body) }));
    on("GET", "/api/projects/p1/mail?view=recent", () => ({
      body: {
        view: "recent",
        mail: [
          {
            id: "m1",
            number: 1,
            kind: "note",
            state: "read",
            hold: null,
            from: { id: "c1", number: 1, title: "Beds" },
            to: { id: "c2", number: 2, title: "Soil" },
            request_number: null,
            text: "Tomatoes go in bed 3.",
            text_chars: 21,
            created_at: "2026-09-29T10:00:00Z",
            queued_at: "2026-09-29T10:00:00Z",
          },
        ],
      },
    }));
    const onanswer = vi.fn();
    await mountPage({ onanswer });
    await vi.waitFor(() => expect(document.querySelector(".chats .waits-group")).not.toBeNull());
    await vi.waitFor(() => expect(document.querySelector(".chats .recent-notes")).not.toBeNull());
    const reads = () => calls.filter((call) => call.path === "/api/projects/p1/mail?view=waiting").length;
    expect(reads()).toBe(1);
    const panel = document.querySelector("#panel-chats")!;
    const waiting = panel.querySelector(".waits-group")!;
    expect(waiting.compareDocumentPosition(panel.querySelector(".recent-notes")!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(waiting.compareDocumentPosition(panel.querySelector(".chat-list")!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    /* The label counts it, on either tab. */
    await vi.waitFor(() => expect(tab("chats").textContent).toBe("Chats · 1 waiting"));
    expect(tab("files").getAttribute("aria-selected")).toBe("true");
    /* Open and answer goes up to the shell. */
    button("Open and answer").click();
    expect(onanswer).toHaveBeenCalledWith("c2", "q1");
    /* Choosing Files then Chats reads again; choosing the tab it is on does not. */
    body = { view: "waiting", questions: [], answers: [], answering: [] };
    tab("chats").click();
    await vi.waitFor(() => expect(reads()).toBe(2));
    await vi.waitFor(() => expect(tab("chats").textContent).toBe("Chats"));
    expect(document.querySelector(".chats .waits-group")).toBeNull();
    tab("chats").click();
    flushSync();
    tab("files").click();
    flushSync();
    expect(reads()).toBe(2);
    tab("chats").click();
    await vi.waitFor(() => expect(reads()).toBe(3));
  });

  it("a dismissal on the page tells the shell, whose counts are then read again", async () => {
    on("GET", "/api/projects/p1/mail?view=waiting", () => ({
      body: {
        view: "waiting",
        questions: [
          {
            id: "q1",
            number: 7,
            kind: "request",
            state: "queued",
            hold: null,
            from: { id: "c1", number: 1, title: "Beds" },
            to: { id: "c2", number: 2, title: "Soil" },
            request_number: null,
            text: "Which soil?",
            text_chars: 11,
            created_at: "2026-09-30T10:00:00Z",
          },
        ],
        answers: [],
        answering: [],
      },
    }));
    on("POST", "/api/mail/q1/dismiss", () => ({ body: { id: "q1", state: "dismissed" } }));
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const onmailchanged = vi.fn();
    await mountPage({ onmailchanged });
    tab("chats").click();
    await vi.waitFor(() => expect(document.querySelector(".chats .waits-group")).not.toBeNull());
    button("Dismiss").click();
    await vi.waitFor(() => expect(onmailchanged).toHaveBeenCalledTimes(1));
    expect(calls.some((call) => call.method === "POST" && call.path === "/api/mail/q1/dismiss")).toBe(true);
  });

  it("each chat row shows its static waiting count, and only where something waits", async () => {
    await mountPage({
      chats: [
        { ...chat("c1", "Beds"), waiting_requests: 2, waiting_answers: 1 },
        { ...chat("c2", "Soil"), waiting_answers: 1 },
        chat("c3", "Paths"),
      ],
    });
    const links = [...document.querySelectorAll<HTMLAnchorElement>(".chat-list a")];
    expect(links.map((a) => a.querySelector(".chat-waiting")?.textContent ?? null)).toEqual([
      "2 questions to answer · 1 answer waiting",
      "1 answer waiting",
      null,
    ]);
    /* Between the name and the time; the whole row stays one link. */
    const row = links[0];
    expect([...row.children].map((child) => child.className.split(" ").find((name) => name !== "" && !name.startsWith("s-")))).toEqual([
      "chat-name",
      "chat-waiting",
      "hint",
    ]);
  });

  it("its Delete section is not a .delete, which B&W outlines whole on hover", async () => {
    await mountPage();
    expect(document.querySelector(".delete")).toBeNull();
    expect(document.querySelector("section.delete-project h2")?.textContent).toBe("Delete project");
  });

  it("says when there are no chats, when they are loading, and when they failed", async () => {
    const chatsHint = () => document.querySelector(".chats > .hint")?.textContent;
    await mountPage({ chats: [] });
    expect(chatsHint()).toBe("No chats yet — start one with New chat.");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    await mountPage({ chats: null });
    expect(chatsHint()).toBe("Loading…");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    await mountPage({ chats: [chat("c1", "Beds")], chatsFailed: true });
    expect(document.querySelector(".chats .error")?.textContent).toBe("This project's chats couldn't be loaded.");
    expect(document.querySelectorAll(".chat-list a")).toHaveLength(1);
  });

  it("is tabs at every width: no container query, a stable gutter, panels hidden by CSS only", () => {
    const style = source.slice(source.indexOf("<style>"));
    expect(source).not.toMatch(/@container/);
    expect(style).not.toMatch(/container:/);
    expect(source).not.toMatch(/ResizeObserver/);
    expect(style).toMatch(/\.project \{[^}]*scrollbar-gutter: stable;[^}]*\}/);
    expect(style).toMatch(/\.panel\.inactive \{\s*display: none;/);
    /* The hidden headings are absolute: placed against the window, a tall
     * upload queue pushed them past it and the whole app scrolled. */
    expect(style).toMatch(/\.project \{[^}]*position: relative;[^}]*\}/);
    expect(style).toMatch(/\.panel > h2 \{\s*position: absolute;/);
  });

  it("tabs control tabpanels labelled by them; both panels stay mounted", async () => {
    await mountPage();
    const files = document.querySelector("#panel-files")!;
    const chats = document.querySelector("#panel-chats")!;
    expect(files.getAttribute("role")).toBe("tabpanel");
    expect(files.getAttribute("aria-labelledby")).toBe("tab-files");
    expect(chats.getAttribute("role")).toBe("tabpanel");
    expect(chats.getAttribute("aria-labelledby")).toBe("tab-chats");
    expect(tab("files").getAttribute("aria-controls")).toBe("panel-files");
    expect(tab("chats").getAttribute("aria-controls")).toBe("panel-chats");
    expect([tab("files").getAttribute("aria-selected"), tab("chats").getAttribute("aria-selected")]).toEqual([
      "true",
      "false",
    ]);
    expect(chats.classList.contains("inactive")).toBe(true);
    expect(files.classList.contains("inactive")).toBe(false);
    /* Hidden, never unmounted. */
    expect(chats.querySelector(".chat-list")).not.toBeNull();
    expect(files.querySelector(".file-browser")).not.toBeNull();
    /* The headings stay for heading navigation, not as focus targets. */
    expect([...document.querySelectorAll(".panel > h2")].map((h) => [h.textContent, h.getAttribute("tabindex")])).toEqual([
      ["Files", null],
      ["Chats", null],
    ]);
  });

  it("deleting the open file with no row after it puts focus on the Files tab", async () => {
    on("GET", "/api/projects/p1/entries/f1/delete-summary", () => ({
      body: { files: 1, folders: 0, versions: 1, bytes_freed: 10, chats_keeping: 0 },
    }));
    on("DELETE", "/api/projects/p1/entries/f1", () => {
      on("GET", "/api/projects/p1/folders/root", () => ({
        body: { folder: { id: null, name: null, path: [] }, project_entries: 0, entries: [] },
      }));
      return { status: 204 };
    });
    vi.spyOn(window, "confirm").mockReturnValue(true);
    await mountPage();
    await vi.waitFor(() => expect(document.querySelector('[data-entry="f1"] a')).not.toBeNull());
    document.querySelector<HTMLAnchorElement>('[data-entry="f1"] a')!.click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".file-viewer .actions")).not.toBeNull());
    button("Delete file").click();
    await vi.waitFor(() => expect(document.querySelector(".file-viewer")).toBeNull());
    await vi.waitFor(() => expect(document.activeElement).toBe(tab("files")));
  });

  it("tabs follow the ARIA pattern: arrows wrap and activate, Home and End, one tab stop", async () => {
    await mountPage();
    tab("files").focus();
    key(tab("files"), "ArrowRight");
    await vi.waitFor(() => expect(document.activeElement).toBe(tab("chats")));
    expect(tab("chats").getAttribute("aria-selected")).toBe("true");
    expect([tab("files").tabIndex, tab("chats").tabIndex]).toEqual([-1, 0]);
    expect(document.querySelector("#panel-files")!.classList.contains("inactive")).toBe(true);
    key(tab("chats"), "ArrowRight");
    await vi.waitFor(() => expect(document.activeElement).toBe(tab("files")));
    key(tab("files"), "ArrowLeft");
    await vi.waitFor(() => expect(document.activeElement).toBe(tab("chats")));
    key(tab("chats"), "Home");
    await vi.waitFor(() => expect(document.activeElement).toBe(tab("files")));
    key(tab("files"), "End");
    await vi.waitFor(() => expect(document.activeElement).toBe(tab("chats")));
    expect(scoped.writes.at(-1)).toEqual(["bungalow.projectTab.project.p1", "chats"]);
  });

  it("remembers the tab per project; a stored value that lands after a click is ignored", async () => {
    scoped.values["bungalow.projectTab.project.p1"] = "chats";
    await mountPage();
    await vi.waitFor(() => expect(tab("chats").getAttribute("aria-selected")).toBe("true"));
    expect(scoped.writes).toEqual([]);
    unmount(component!);
    component = null;
    let release: () => void = () => {};
    scoped.gate = new Promise((resolve) => (release = resolve));
    await mountPage();
    expect(tab("files").getAttribute("aria-selected")).toBe("true");
    tab("files").click();
    flushSync();
    release();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(tab("files").getAttribute("aria-selected")).toBe("true");
    expect(scoped.writes).toEqual([["bungalow.projectTab.project.p1", "files"]]);
  });

  it("the Files tab marks its files seen once its listing is shown: not while the remembered tab is unknown, not on Chats; a switch to Files lists, then marks", async () => {
    on("PUT", "/api/projects/p1/files-seen", () => ({ body: { files_seen_at: "2026-10-01T00:00:00Z" } }));
    const seen = () => calls.filter((call) => call.path === "/api/projects/p1/files-seen");
    const lists = () => calls.filter((call) => call.method === "GET" && call.path === "/api/projects/p1/folders/root");
    /* Remembered Chats: the hidden list loads, nothing is marked seen. */
    scoped.values["bungalow.projectTab.project.p1"] = "chats";
    await mountPage();
    await vi.waitFor(() => expect(tab("chats").getAttribute("aria-selected")).toBe("true"));
    await vi.waitFor(() => expect(lists().length).toBeGreaterThan(0));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(seen()).toHaveLength(0);
    const before = lists().length;
    tab("files").click();
    flushSync();
    await vi.waitFor(() => expect(seen()).toHaveLength(1));
    expect(lists().length).toBe(before + 1);
    expect(calls.indexOf(seen()[0])).toBeGreaterThan(calls.indexOf(lists()[before]));
    expect(seen()[0].method).toBe("PUT");
    /* Chats and back is another visit. */
    tab("chats").click();
    flushSync();
    tab("files").click();
    flushSync();
    await vi.waitFor(() => expect(seen()).toHaveLength(2));
    unmount(component!);
    component = null;
    calls = [];
    /* While the remembered tab is still being read, nothing; once it says Files, one. */
    scoped.values["bungalow.projectTab.project.p1"] = "files";
    let release: () => void = () => {};
    scoped.gate = new Promise((resolve) => (release = resolve));
    await mountPage();
    await vi.waitFor(() => expect(lists().length).toBeGreaterThan(0));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(seen()).toHaveLength(0);
    release();
    await vi.waitFor(() => expect(seen()).toHaveLength(1));
  });

  it("a deep link to a file shows Files whatever was remembered, and saves nothing", async () => {
    scoped.values["bungalow.projectTab.project.p1"] = "chats";
    history.replaceState(null, "", "/p/p1/files/f1");
    await mountPage();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(tab("files").getAttribute("aria-selected")).toBe("true");
    expect(scoped.writes).toEqual([]);
    await vi.waitFor(() => expect(document.querySelector(".file-viewer")).not.toBeNull());
  });

  it("choosing Chats with a file open closes the viewer (Back never closes one nobody sees)", async () => {
    await mountPage();
    await vi.waitFor(() => expect(document.querySelector('[data-entry="f1"] a')).not.toBeNull());
    document.querySelector<HTMLAnchorElement>('[data-entry="f1"] a')!.click();
    flushSync();
    expect(location.pathname).toBe("/p/p1/files/f1");
    await vi.waitFor(() => expect(document.querySelector(".file-viewer")).not.toBeNull());
    tab("chats").focus();
    tab("chats").click();
    flushSync();
    expect(document.querySelector(".file-viewer")).toBeNull();
    await vi.waitFor(() => expect(location.pathname).toBe("/p/p1"));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.activeElement).toBe(tab("chats"));
  });

  it("puts the upload queue above the tabs and both panels", async () => {
    await mountPage();
    await uploadsModule.enqueueBatch({
      projectId: "p1",
      folderId: null,
      folderLabel: "All files",
      source: { dirs: [], files: ["a", "b", "c"].map((name) => ({ path: name, dir: "", file: new File(["x"], name) })) },
    });
    flushSync();
    const queue = document.querySelector(".upload-queue")!;
    expect(queue).not.toBeNull();
    const after = (a: Element, b: Element) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
    expect(after(queue, document.querySelector(".tabs")!)).toBe(true);
    expect(after(queue, document.querySelector(".grid")!)).toBe(true);
    expect(after(document.querySelector("[aria-live]")!, document.querySelector(".tabs")!)).toBe(true);
  });

  it("dismissing the queue's last batch hands focus to the tab shown", async () => {
    await mountPage();
    const enqueue = () =>
      uploadsModule.enqueueBatch({
        projectId: "p1",
        folderId: null,
        folderLabel: "All files",
        source: { dirs: [], files: [{ path: "a", dir: "", file: new File(["x"], "a") }] },
      });
    const dismissLast = async () => {
      flushSync();
      button("Cancel all").click();
      await vi.waitFor(() => expect(button("Dismiss")).toBeTruthy());
      button("Dismiss").focus();
      button("Dismiss").click();
      flushSync();
    };
    await enqueue();
    await dismissLast();
    await vi.waitFor(() => expect(document.activeElement).toBe(tab("files")));
    button("Chats").click();
    flushSync();
    await enqueue();
    await dismissLast();
    await vi.waitFor(() => expect(document.activeElement).toBe(tab("chats")));
  });

  it("a project deleted elsewhere cancels what its queue still holds, decisions included", async () => {
    on("POST", "/api/projects/p1/files/check", () => ({
      body: { dirs: [], files: [{ state: "conflict", existing: FILE }], new_entries: 0, project_entries: 1 },
    }));
    await uploadsModule.enqueueBatch({
      projectId: "p1",
      folderId: null,
      folderLabel: "All files",
      source: { dirs: [], files: [{ path: "a.md", dir: "", file: new File(["x"], "a.md") }] },
    });
    expect(uploadsModule.pendingCount("p1")).toBe(1);
    on("GET", "/api/projects/p1", () => ({ status: 404, body: { detail: "project not found" } }));
    component = mount(ProjectPage, { target: document.body, props: { projectId: "p1", navigate: vi.fn() } });
    await vi.waitFor(() =>
      expect(document.querySelector(".load-error")?.textContent).toBe("This project doesn't exist, or isn't yours."),
    );
    expect(scoped.order).toEqual(["cancel p1"]);
    expect(uploadsModule.pendingCount("p1")).toBe(0);
  });

  it("Delete names the project as it is now in its confirm; declined does nothing", async () => {
    on("DELETE", "/api/projects/p1", () => ({ status: 204 }));
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const { ondeleted } = await mountPage();
    on("GET", "/api/projects/p1", () => ({ body: { ...PROJECT, name: "Yard", chat_count: 1 } }));
    button("Delete project").click();
    await vi.waitFor(() =>
      expect(confirm).toHaveBeenCalledWith("Delete “Yard” and its 1 chat? This can't be undone."),
    );
    await vi.waitFor(() => expect(button("Delete project").disabled).toBe(false));
    expect(calls.some((call) => call.method === "DELETE")).toBe(false);
    confirm.mockReturnValue(true);
    button("Delete project").click();
    await vi.waitFor(() => expect(ondeleted).toHaveBeenCalledWith("p1"));
  });

  it("with files, the confirm counts them and the space; running uploads are named too", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    await mountPage();
    on("GET", "/api/projects/p1", () => ({ body: { ...PROJECT, chat_count: 7 } }));
    on("GET", "/api/projects/p1/delete-summary", () => ({
      body: { chats: 7, files: 23, folders: 2, versions: 30, bytes_freed: 140 * 1024 ** 2 },
    }));
    button("Delete project").click();
    await vi.waitFor(() =>
      expect(confirm).toHaveBeenLastCalledWith(
        "Delete “Garden” with its 7 chats and 23 files (140 MB)? This can't be undone.",
      ),
    );
    await vi.waitFor(() => expect(button("Delete project").disabled).toBe(false));
    await uploadsModule.enqueueBatch({
      projectId: "p1",
      folderId: null,
      folderLabel: "All files",
      source: { dirs: [], files: ["a", "b", "c"].map((name) => ({ path: name, dir: "", file: new File(["x"], name) })) },
    });
    expect(uploadsModule.pendingCount("p1")).toBe(3);
    button("Delete project").click();
    await vi.waitFor(() =>
      expect(confirm).toHaveBeenLastCalledWith(
        "Delete “Garden” with its 7 chats and 23 files (140 MB)? This can't be undone. " +
          "3 uploads in progress will be cancelled.",
      ),
    );
    /* Declined: the uploads run on. */
    await vi.waitFor(() => expect(button("Delete project").disabled).toBe(false));
    expect(uploadsModule.pendingCount("p1")).toBe(3);
    expect(scoped.order).toEqual([]);
  });

  it("confirmed: the uploads are cancelled before the DELETE, and a viewer it opened is closed by Back before ondeleted", async () => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
    on("DELETE", "/api/projects/p1", () => ({ status: 204 }));
    await mountPage();
    await vi.waitFor(() => expect(document.querySelector('[data-entry="f1"] a')).not.toBeNull());
    await uploadsModule.enqueueBatch({
      projectId: "p1",
      folderId: null,
      folderLabel: "All files",
      source: { dirs: [], files: ["a", "b", "c"].map((name) => ({ path: name, dir: "", file: new File(["x"], name) })) },
    });
    document.querySelector<HTMLAnchorElement>('[data-entry="f1"] a')!.click();
    flushSync();
    expect(location.pathname).toBe("/p/p1/files/f1");
    button("Delete project").click();
    await vi.waitFor(() => expect(scoped.order.at(-1)).toMatch(/^ondeleted/));
    expect(scoped.order).toEqual(["cancel p1", "DELETE /api/projects/p1", "ondeleted p1 at /p/p1"]);
    expect(uploadsModule.pendingCount("p1")).toBe(0);
    expect(history.state).toMatchObject({ from: "/p" });
  });

  it("a project already gone when Delete is pressed reports itself deleted, its uploads cancelled", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { ondeleted } = await mountPage();
    on("POST", "/api/projects/p1/files/check", () => ({
      body: { dirs: [], files: [{ state: "conflict", existing: FILE }], new_entries: 0, project_entries: 1 },
    }));
    await uploadsModule.enqueueBatch({
      projectId: "p1",
      folderId: null,
      folderLabel: "All files",
      source: { dirs: [], files: [{ path: "a.md", dir: "", file: new File(["x"], "a.md") }] },
    });
    expect(uploadsModule.pendingCount("p1")).toBe(1);
    on("GET", "/api/projects/p1", () => ({ status: 404, body: { detail: "project not found" } }));
    button("Delete project").click();
    await vi.waitFor(() => expect(ondeleted).toHaveBeenCalledWith("p1"));
    expect(confirm).not.toHaveBeenCalled();
    expect(scoped.order).toEqual(["cancel p1", "ondeleted p1 at /p/p1"]);
    expect(uploadsModule.pendingCount("p1")).toBe(0);
  });

  it("a page left while Delete fetches never asks and never deletes", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { ondeleted } = await mountPage();
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    on("GET", "/api/projects/p1", async () => {
      await held;
      return { body: structuredClone(PROJECT) };
    });
    button("Delete project").click();
    unmount(component!);
    component = null;
    release();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(confirm).not.toHaveBeenCalled();
    expect(ondeleted).not.toHaveBeenCalled();
    expect(calls.some((call) => call.method === "DELETE")).toBe(false);
  });

  it("a page left before its own GET lands reports nothing", async () => {
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    on("GET", "/api/projects/p1", async () => {
      await held;
      return { body: structuredClone(PROJECT) };
    });
    const onloaded = vi.fn();
    component = mount(ProjectPage, {
      target: document.body,
      props: { projectId: "p1", chats: [], navigate: vi.fn(), onloaded },
    });
    flushSync();
    unmount(component);
    component = null;
    release();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(onloaded).not.toHaveBeenCalled();
  });

  it("a project that is not the reader's says so", async () => {
    component = mount(ProjectPage, {
      target: document.body,
      props: { projectId: "nope", navigate: vi.fn() },
    });
    await vi.waitFor(() =>
      expect(document.querySelector(".load-error")?.textContent).toBe(
        "This project doesn't exist, or isn't yours.",
      ),
    );
  });
});

describe("the models its chats use", () => {
  const option = (endpoint: [string, string], model: string, name: string) => ({
    endpoint_id: endpoint[0],
    endpoint_name: endpoint[1],
    model,
    display_name: name,
    vision: false,
    live: true,
    reasoning: { shape: "none", levels: [], default: "" },
  });
  const MODELS = [
    option(["e1", "Local"], "m1", "Gemma 4"),
    option(["e1", "Local"], "m2", "Falcon 3"),
    option(["e1", "Local"], "m3", "Unused"),
  ];
  const used = () => document.querySelector(".chats .models-used")?.textContent ?? null;
  const asked = () => calls.filter((call) => call.path === "/api/models").length;
  const onModel = (id: string, title: string, model: string, endpoint = "e1"): Conversation => ({
    ...chat(id, title),
    endpoint_id: endpoint,
    model,
  });

  it("one line above the list: each model once, by its display name, an unlisted one by its id", async () => {
    on("GET", "/api/models", () => ({ body: MODELS }));
    await mountPage({
      chats: [
        onModel("c1", "Beds", "m1"),
        onModel("c2", "Soil", "m2"),
        onModel("c3", "Roots", "retired-7b"),
        onModel("c4", "Seeds", "m1"),
      ],
    });
    await vi.waitFor(() => expect(used()).not.toBeNull());
    expect(used()).toBe("Models used here: Falcon 3, Gemma 4, retired-7b.");
    const line = document.querySelector(".chats .models-used")!;
    expect(line.classList.contains("hint")).toBe(true);
    expect(line.nextElementSibling?.classList.contains("chat-list")).toBe(true);
    expect(asked()).toBe(1);
  });

  it("nothing for a project without chats (and no request for the names)", async () => {
    on("GET", "/api/models", () => ({ body: MODELS }));
    await mountPage({ chats: [] });
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(used()).toBeNull();
    expect(asked()).toBe(0);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    await mountPage({ chats: null });
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(used()).toBeNull();
    expect(asked()).toBe(0);
  });

  it("waits for the names rather than flashing ids; a failed fetch names the models by their ids", async () => {
    let answer: (reply: Reply) => void = () => {};
    on("GET", "/api/models", () => new Promise<Reply>((resolve) => (answer = resolve)));
    await mountPage({ chats: [onModel("c1", "Beds", "m1"), onModel("c2", "Soil", "m2")] });
    await vi.waitFor(() => expect(asked()).toBe(1));
    expect(used()).toBeNull();
    answer({ status: 500, body: { detail: "boom" } });
    await vi.waitFor(() => expect(used()).toBe("Models used here: m1, m2."));
  });

  it("marks the models whose chats read the project's files themselves", async () => {
    on("GET", "/api/models", () => ({
      body: [
        { ...option(["e1", "Local"], "m1", "Gemma 4"), tools: true },
        { ...option(["e1", "Local"], "m2", "Falcon 3"), tools: false },
      ],
    }));
    await mountPage({
      chats: [onModel("c1", "Beds", "m1"), onModel("c2", "Soil", "m2"), onModel("c3", "Roots", "retired-7b")],
    });
    await vi.waitFor(() => expect(used()).not.toBeNull());
    expect(used()).toBe("Models used here: Falcon 3, Gemma 4 (reads files), retired-7b.");
    const marks = [...document.querySelectorAll(".chats .models-used .reads-files")];
    expect(marks).toHaveLength(1);
    expect(marks[0].textContent).toBe("(reads files)");
  });

  it("marks the models whose chats also change the project's files (tools on a server that reports usage)", async () => {
    on("GET", "/api/models", () => ({
      body: [
        { ...option(["e1", "Local"], "m1", "Gemma 4"), tools: true, tool_writes: true },
        { ...option(["e1", "Local"], "m2", "Falcon 3"), tools: true, tool_writes: false },
        /* tool_writes without tools offers nothing. */
        { ...option(["e1", "Local"], "m3", "Plain"), tools: false, tool_writes: true },
      ],
    }));
    await mountPage({ chats: [onModel("c1", "Beds", "m1"), onModel("c2", "Soil", "m2"), onModel("c3", "Roots", "m3")] });
    await vi.waitFor(() => expect(used()).not.toBeNull());
    expect(used()).toBe("Models used here: Falcon 3 (reads files), Gemma 4 (reads and changes files), Plain.");
    expect([...document.querySelectorAll(".chats .models-used .reads-files")].map((mark) => mark.textContent)).toEqual([
      "(reads files)",
      "(reads and changes files)",
    ]);
  });

  it("one label for two models (same name, same endpoint name) says the stronger use, whichever chat came first", async () => {
    on("GET", "/api/models", () => ({
      body: [
        { ...option(["e1", "Local"], "gemma", "Gemma 4"), tools: true, tool_writes: false },
        { ...option(["e2", "Local"], "gemma", "Gemma 4"), tools: true, tool_writes: true },
        { ...option(["e3", "Local"], "gemma", "Gemma 4"), tools: true, tool_writes: false },
      ],
    }));
    await mountPage({
      chats: [onModel("c1", "Beds", "gemma", "e1"), onModel("c2", "Soil", "gemma", "e2"), onModel("c3", "Roots", "gemma", "e3")],
    });
    await vi.waitFor(() => expect(used()).not.toBeNull());
    expect(used()).toBe("Models used here: Gemma 4 — Local (reads and changes files).");
  });

  it("a name two endpoints share carries each one's endpoint name", async () => {
    on("GET", "/api/models", () => ({
      body: [...MODELS, option(["e2", "Cloud"], "gemma", "Gemma 4")],
    }));
    await mountPage({ chats: [onModel("c1", "Beds", "m1"), onModel("c2", "Soil", "gemma", "e2"), onModel("c3", "Roots", "m2")] });
    await vi.waitFor(() => expect(used()).not.toBeNull());
    expect(used()).toBe("Models used here: Falcon 3, Gemma 4 — Cloud, Gemma 4 — Local.");
  });
});

/* The Chats list follows the activity feed: a spinner on a chat replying, a
 * dot on one with news, their words inside the link (the list clips, so the
 * link places them), and the live waiting counts once the feed has a
 * snapshot. */
describe("the Chats list, live", () => {
  afterEach(() => clearActivity());

  it("marks a chat replying and one with news, and the counts follow the feed", async () => {
    await mountPage({
      chats: [{ ...chat("c1", "Beds"), waiting_answers: 1 }, chat("c2", "Soil"), chat("c3", "Paths")],
    });
    tab("chats").click();
    flushSync();
    applyEvent({
      type: "snapshot",
      projects: {},
      chats: {
        c2: { project: "p1", busy: "auto", for: { id: "c1", number: 1, title: "Beds", kind: "answering" } },
        c3: { project: "p1", unread: true, waiting_requests: 1 },
      },
    } as unknown as FeedEvent);
    flushSync();
    const links = [...document.querySelectorAll<HTMLAnchorElement>(".chat-list a")];
    expect(links[0].querySelector(".chat-busy, .chat-unread")).toBeNull();
    expect(links[0].querySelector(".chat-waiting")).toBeNull();
    const spinner = links[1].querySelector(".chat-busy")!;
    expect(spinner.getAttribute("aria-hidden")).toBe("true");
    expect(spinner.classList.contains("spinner")).toBe(true);
    expect(links[1].querySelector(".sr-only")?.textContent).toBe(", answering");
    expect(links[2].querySelector(".chat-unread")?.getAttribute("aria-hidden")).toBe("true");
    expect(links[2].querySelector(".sr-only")?.textContent).toBe(", new activity");
    expect(links[2].querySelector(".chat-waiting")?.textContent).toBe("1 question to answer");
    applyEvent({ type: "turn_ended", project: "p1", chat: "c2", outcome: "done" });
    flushSync();
    expect(links[1].querySelector(".chat-busy")).toBeNull();
    /* The news is the server's word after the turn. */
    applyEvent({ type: "chat", project: "p1", chat: "c2", unread: true, waiting_requests: 0, waiting_answers: 0 });
    flushSync();
    expect(links[1].querySelector(".chat-unread")).not.toBeNull();
    expect(document.querySelectorAll(".chat-list [role='status']")).toHaveLength(0);
  });

  it("the link places its hidden words, the marks are in rem and still under reduced motion", () => {
    expect(source).toMatch(/\n  \.chat-list a \{\s*position: relative;/);
    expect(source).toMatch(/\.chat-busy \{[^}]*width: 0\.7rem;/);
    expect(source).toMatch(/@media \(prefers-reduced-motion: reduce\) \{\s*\.chat-busy \{\s*animation: none;/);
    expect(source).not.toMatch(/\sstyle=/);
  });
});

/* M19: the sidebar's one-shot ask (the waiting line, All files), taken as
 * a click on its tab would be. */
describe("the sidebar's page request", () => {
  type Host = { ask: (request: unknown) => void; done: number[] };
  const host = () => component as unknown as Host;
  const waitingBody = (questions: unknown[]) => ({
    body: { view: "waiting", questions, answers: [], answering: [] },
  });
  const question = {
    id: "q1",
    number: 7,
    kind: "request",
    state: "queued",
    hold: null,
    from: { id: "c1", number: 1, title: "Beds" },
    to: { id: "c2", number: 2, title: "Soil" },
    request_number: null,
    text: "Which soil?",
    text_chars: 11,
    created_at: "2026-09-30T10:00:00Z",
    queued_at: "2026-09-30T10:00:00Z",
  };

  it("waiting: Chats is shown and saved as a choice, and the Waiting list's heading takes focus", async () => {
    on("GET", "/api/projects/p1/mail?view=waiting", () => waitingBody([question]));
    await mountPage();
    expect(tab("files").getAttribute("aria-selected")).toBe("true");
    host().ask({ projectId: "p1", tab: "chats", waiting: true, seq: 1 });
    flushSync();
    await vi.waitFor(() => expect(host().done).toEqual([1]));
    expect(tab("chats").getAttribute("aria-selected")).toBe("true");
    expect(scoped.writes).toContainEqual(["bungalow.projectTab.project.p1", "chats"]);
    expect(document.activeElement?.id).toBe("questions-waiting-title");
  });

  it("waiting, asked as the page mounts (the shell's navigation): the heading still takes focus", async () => {
    scoped.values["bungalow.projectTab.project.p1"] = "chats";
    on("GET", "/api/projects/p1/mail?view=waiting", () => waitingBody([question]));
    await mountPage({ initialRequest: { projectId: "p1", tab: "chats", waiting: true, seq: 9 } });
    await vi.waitFor(() => expect(host().done).toEqual([9]));
    expect(document.activeElement?.id).toBe("questions-waiting-title");
  });

  it("waiting with nothing left by the time the list lands: the Chats tab takes focus", async () => {
    await mountPage();
    host().ask({ projectId: "p1", tab: "chats", waiting: true, seq: 2 });
    flushSync();
    await vi.waitFor(() => expect(host().done).toEqual([2]));
    expect(document.activeElement).toBe(tab("chats"));
  });

  it("All files: the Files tab, from Chats; honoured while already on the page", async () => {
    scoped.values["bungalow.projectTab.project.p1"] = "chats";
    await mountPage();
    await vi.waitFor(() => expect(tab("chats").getAttribute("aria-selected")).toBe("true"));
    host().ask({ projectId: "p1", tab: "files", waiting: false, seq: 3 });
    flushSync();
    await vi.waitFor(() => expect(host().done).toEqual([3]));
    expect(tab("files").getAttribute("aria-selected")).toBe("true");
  });

  it("another project's request is ignored and never reported done", async () => {
    await mountPage();
    host().ask({ projectId: "p2", tab: "chats", waiting: false, seq: 4 });
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(host().done).toEqual([]);
    expect(tab("files").getAttribute("aria-selected")).toBe("true");
  });

  it("with a file open and unsaved work, a declined leave keeps the file and the tab", async () => {
    await mountPage();
    await vi.waitFor(() => expect(document.querySelector('[data-entry="f1"] a')).not.toBeNull());
    document.querySelector<HTMLAnchorElement>('[data-entry="f1"] a')!.click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".file-viewer")).not.toBeNull());
    const guard = { dirty: () => true, message: () => "Leave?", state: () => "x" };
    setLeaveGuard(guard);
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    try {
      host().ask({ projectId: "p1", tab: "chats", waiting: true, seq: 5 });
      flushSync();
      await vi.waitFor(() => expect(host().done).toEqual([5]));
      expect(confirmSpy).toHaveBeenCalled();
      expect(document.querySelector(".file-viewer")).not.toBeNull();
      expect(tab("files").getAttribute("aria-selected")).toBe("true");
    } finally {
      clearLeaveGuard(guard);
    }
  });
});
