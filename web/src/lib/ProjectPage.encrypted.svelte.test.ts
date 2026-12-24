/* An encrypted project's page: locked, an unlock form and no chats; a wrong
 * password says so; unlocked, a Lock button, the earlier expiry and Change
 * password, and its Files tab. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { Project } from "./api";
import ProjectPage from "./ProjectPage.svelte";
import { applyEvent, clearActivity, deliverFeedEvent } from "./projectFeed.svelte";
import { dropAtLock, droppedAtLock, enqueueBatch, pendingCount, uploads } from "./uploads.svelte";

interface Reply {
  status?: number;
  body?: unknown;
}

let calls: Array<{ method: string; path: string; body: unknown; headers: Record<string, string> }> = [];
let handlers: Array<{ method: string; path: string; reply: () => Reply }> = [];
let component: Record<string, unknown> | null = null;

function on(method: string, path: string, reply: () => Reply): void {
  handlers.unshift({ method, path, reply });
}

const LOCKED: Project = {
  id: "p1",
  name: null,
  created_at: "2026-09-20T00:00:00Z",
  updated_at: "2026-09-20T00:00:00Z",
  last_active: "2026-09-20T00:00:00Z",
  chat_count: 2,
  encrypted: true,
  locked: true,
  unlock_idle_at: null,
  unlock_ends_at: null,
};

function unlocked(idle: Date, ends: Date): Project {
  return {
    ...LOCKED,
    name: "Vault",
    locked: false,
    unlock_idle_at: idle.toISOString(),
    unlock_ends_at: ends.toISOString(),
  };
}

beforeEach(() => {
  calls = [];
  handlers = [];
  on("GET", "/api/projects/p1/mail?view=recent", () => ({ body: { view: "recent", mail: [] } }));
  on("GET", "/api/projects/p1/mail?view=waiting", () => ({
    body: { view: "waiting", questions: [], answers: [], answering: [] },
  }));
  vi.stubGlobal("fetch", async (path: string, init: RequestInit = {}) => {
    const method = (init.method ?? "GET").toUpperCase();
    const headers = Object.fromEntries(new Headers(init.headers).entries());
    calls.push({ method, path, body: init.body ? JSON.parse(String(init.body)) : null, headers });
    const handler = handlers.find((h) => h.method === method && h.path === path);
    const out = handler ? handler.reply() : { status: 404, body: { detail: "no route" } };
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

afterEach(() => {
  clearActivity();
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

function mountPage(props: Record<string, unknown> = {}) {
  const onkeychanged = vi.fn();
  component = mount(ProjectPage, {
    target: document.body,
    props: { projectId: "p1", navigate: vi.fn(), chats: [], onkeychanged, ...props },
  });
  flushSync();
  return { onkeychanged };
}

function button(label: string): HTMLButtonElement {
  const found = [...document.querySelectorAll<HTMLButtonElement>("button")].find(
    (b) => b.textContent?.trim() === label,
  );
  if (found === undefined) throw new Error(`no button ${label}`);
  return found;
}

function type(input: HTMLInputElement, value: string): void {
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

function submit(form: Element): void {
  form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
}

describe("ProjectPage, encrypted", () => {
  it("locked: an unlock form, no tabs; Unlock sends the password and shows the project", async () => {
    let state: Project = LOCKED;
    on("GET", "/api/projects/p1", () => ({ body: structuredClone(state) }));
    const later = new Date(Date.now() + 3_600_000);
    on("POST", "/api/projects/p1/unlock", () => {
      state = unlocked(later, later);
      return { body: { unlock_idle_at: later.toISOString(), unlock_ends_at: later.toISOString() } };
    });
    const { onkeychanged } = mountPage();
    await vi.waitFor(() => expect(document.querySelector(".unlock")).not.toBeNull());
    expect(document.querySelector(".key-title")?.textContent?.trim()).toBe("Locked project");
    expect(document.querySelector('[role="tablist"]')).toBeNull();
    expect(button("Delete project")).toBeTruthy();
    expect(document.querySelector(".unlock input")?.getAttribute("type")).toBe("password");
    expect(document.querySelector(".unlock button.toggle")?.getAttribute("aria-label")).toBe("Show password");
    type(document.querySelector<HTMLInputElement>(".unlock input")!, "correct horse battery");
    submit(document.querySelector(".unlock")!);
    await vi.waitFor(() => expect(document.querySelector(".key-bar")).not.toBeNull());
    expect(calls.find((c) => c.method === "POST")?.body).toEqual({ password: "correct horse battery" });
    expect(onkeychanged).toHaveBeenCalledWith(expect.objectContaining({ id: "p1", locked: false }));
    expect(document.querySelector("#tab-files")?.getAttribute("aria-selected")).toBe("true");
    expect(document.querySelector("#tab-chats")).not.toBeNull();
  });

  it("locked with its name: the title says Locked (the header carries the name)", async () => {
    on("GET", "/api/projects/p1", () => ({ body: { ...LOCKED, name: "Vault" } }));
    mountPage();
    await vi.waitFor(() => expect(document.querySelector(".unlock")).not.toBeNull());
    expect(document.querySelector(".key-title")?.textContent?.trim()).toBe("Locked");
  });

  it("a wrong password, and too many tries, say so", async () => {
    on("GET", "/api/projects/p1", () => ({ body: structuredClone(LOCKED) }));
    on("POST", "/api/projects/p1/unlock", () => ({ status: 403, body: { detail: { error: "wrong_password" } } }));
    mountPage();
    await vi.waitFor(() => expect(document.querySelector(".unlock")).not.toBeNull());
    type(document.querySelector<HTMLInputElement>(".unlock input")!, "nope nope nope");
    submit(document.querySelector(".unlock")!);
    await vi.waitFor(() => expect(document.querySelector(".error")?.textContent).toBe("That password isn't right."));
    on("POST", "/api/projects/p1/unlock", () => ({ status: 429, body: { detail: { error: "too_many_attempts" } } }));
    submit(document.querySelector(".unlock")!);
    await vi.waitFor(() =>
      expect(document.querySelector(".error")?.textContent).toBe("Too many tries. Wait a minute, then try again."),
    );
  });

  it("unlocked: the earlier end shows; Lock locks it and shows the form again", async () => {
    const idle = new Date(Date.now() + 2 * 3_600_000);
    idle.setSeconds(0, 0);
    const ends = new Date(idle.getTime() + 3_600_000);
    let state = unlocked(idle, ends);
    on("GET", "/api/projects/p1", () => ({ body: structuredClone(state) }));
    on("POST", "/api/projects/p1/lock", () => {
      state = LOCKED;
      return { status: 204 };
    });
    const { onkeychanged } = mountPage();
    await vi.waitFor(() => expect(document.querySelector(".key-bar")).not.toBeNull());
    const time = idle.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    expect(document.querySelector(".key-bar")?.textContent).toContain(time);
    button("Lock").click();
    await vi.waitFor(() => expect(document.querySelector(".unlock")).not.toBeNull());
    expect(onkeychanged).toHaveBeenCalledWith(expect.objectContaining({ locked: true }));
  });

  it("while its automatic replies hold the key, the bar says until when", async () => {
    const idle = new Date(Date.now() + 2 * 3_600_000);
    const held = new Date(Date.now() + 20 * 60_000);
    on("GET", "/api/projects/p1", () => ({ body: unlocked(idle, idle) }));
    mountPage();
    await vi.waitFor(() => expect(document.querySelector(".key-bar")).not.toBeNull());
    expect(document.querySelector(".key-held")).toBeNull();
    applyEvent({ type: "project", project: "p1", auto_paused: null, paused: [], needs_you: 0, key_until: held.toISOString() });
    flushSync();
    const time = held.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    expect(document.querySelector(".key-held")?.textContent?.trim()).toBe(
      `Key on the server for automatic replies until ${time}`,
    );
    applyEvent({ type: "project", project: "p1", auto_paused: null, paused: [], needs_you: 0, key_until: null });
    flushSync();
    expect(document.querySelector(".key-held")).toBeNull();
  });

  it("Change password needs a long, matching new password and sends old and new", async () => {
    const later = new Date(Date.now() + 3_600_000);
    on("GET", "/api/projects/p1", () => ({ body: unlocked(later, later) }));
    on("PUT", "/api/projects/p1/password", () => ({
      body: { unlock_idle_at: later.toISOString(), unlock_ends_at: later.toISOString() },
    }));
    mountPage();
    await vi.waitFor(() => expect(document.querySelector(".key-bar")).not.toBeNull());
    button("Change password").click();
    flushSync();
    const [old, next, again] = [...document.querySelectorAll<HTMLInputElement>(".change input")];
    expect(document.querySelectorAll(".change button.toggle")).toHaveLength(3);
    const go = () => document.querySelector<HTMLButtonElement>('.change button[type="submit"]')!;
    type(old, "old password here");
    type(next, "short");
    expect(go().disabled).toBe(true);
    type(next, "a brand new password");
    type(again, "a brand new passwor");
    expect(go().disabled).toBe(true);
    type(again, "a brand new password");
    expect(go().disabled).toBe(false);
    submit(document.querySelector(".change")!);
    await vi.waitFor(() => expect(document.querySelector(".change")).toBeNull());
    expect(calls.find((c) => c.method === "PUT")?.body).toEqual({
      old: "old password here",
      new: "a brand new password",
    });
  });

  it("a 423 the shell saw reads the project again, as a background read", async () => {
    const later = new Date(Date.now() + 3_600_000);
    let state: Project = LOCKED;
    on("GET", "/api/projects/p1", () => ({ body: structuredClone(state) }));
    const props = $state({ lockNotice: 0 });
    const onkeychanged = vi.fn();
    component = mount(ProjectPage, {
      target: document.body,
      props: {
        projectId: "p1",
        navigate: vi.fn(),
        chats: [],
        onkeychanged,
        get lockNotice() {
          return props.lockNotice;
        },
      },
    });
    await vi.waitFor(() => expect(document.querySelector(".unlock")).not.toBeNull());
    calls = [];
    state = unlocked(later, later);
    props.lockNotice = 1;
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".key-bar")).not.toBeNull());
    const reads = calls.filter((c) => c.method === "GET" && c.path === "/api/projects/p1");
    expect(reads).toHaveLength(1);
    expect(reads[0].headers["x-bungalow-background"]).toBe("1");
  });
});

describe("a file's hand edit while the project locks", () => {
  const VERSION = {
    id: "v1", number: 1, size: 4, action: "uploaded", restored_from: null, created_at: "2026-09-20T00:00:00Z",
    reader: "text", reader_note: null, format: "Text", text_encoding: "utf-8", text_chars: 4, pdf_pages: null,
    image_width: null, image_height: null, same_as_current: false, frees_bytes: 4,
  };
  const ENTRY = {
    id: "f1", kind: "file", name: "e.txt", parent_id: null, created_at: "2026-09-20T00:00:00Z",
    updated_at: "2026-09-20T00:00:00Z", size: 4, version_count: 1, latest: VERSION,
  };
  const area = () => document.querySelector<HTMLTextAreaElement>("textarea.edit-text");
  const held = () => document.querySelector(".edit-held")?.textContent?.replace(/\s+/g, " ").trim();
  let state: Project;
  let questions: string[];
  let agree: boolean;

  /* Open on the file, "old" changed to "old, and new" and not saved. */
  async function editing(minutesLeft: number): Promise<void> {
    state = unlocked(new Date(Date.now() + minutesLeft * 60_000), new Date(Date.now() + 600 * 60_000));
    questions = [];
    agree = true;
    vi.stubGlobal("confirm", (question: string) => {
      questions.push(question);
      return agree;
    });
    on("GET", "/api/projects/p1", () => ({ body: structuredClone(state) }));
    on("POST", "/api/projects/p1/lock", () => {
      state = LOCKED;
      return { status: 204 };
    });
    on("POST", "/api/projects/p1/unlock", () => {
      state = unlocked(new Date(Date.now() + 120 * 60_000), new Date(Date.now() + 600 * 60_000));
      return { body: { unlock_idle_at: state.unlock_idle_at, unlock_ends_at: state.unlock_ends_at } };
    });
    on("GET", "/api/projects/p1/files/f1", () => ({ body: { entry: ENTRY, path: [] } }));
    on("GET", "/api/projects/p1/files/f1/versions/v1/text", () => ({
      body: { text: "old", truncated: false, chars_total: 3 },
    }));
    openPage();
    await vi.waitFor(() => button("Edit"));
    button("Edit").click();
    await vi.waitFor(() => expect(area()).not.toBeNull());
    area()!.value = "old, and new";
    area()!.dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
  }
  const notice = $state({ lockNotice: 0 });
  function openPage(): void {
    component = mount(ProjectPage, {
      target: document.body,
      props: {
        projectId: "p1",
        navigate: vi.fn(),
        chats: [],
        file: "f1",
        get lockNotice() {
          return notice.lockNotice;
        },
      },
    });
    flushSync();
  }

  /* What the shell does when it learns of a lock. */
  async function toldLocked(): Promise<void> {
    state = LOCKED;
    notice.lockNotice += 1;
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".unlock")).not.toBeNull());
  }

  async function unlock(): Promise<void> {
    type(document.querySelector<HTMLInputElement>(".unlock input")!, "a long password");
    submit(document.querySelector(".unlock")!);
    await vi.waitFor(() => expect(document.querySelector(".key-bar")).not.toBeNull());
    await vi.waitFor(() => expect(document.querySelector(".facts")).not.toBeNull());
  }

  it("Lock asks first, and declined locks nothing", async () => {
    await editing(120);
    agree = false;
    button("Lock").click();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(questions).toEqual(["Discard your changes to e.txt?"]);
    expect(calls.some((call) => call.path.endsWith("/lock"))).toBe(false);
    expect(area()?.value).toBe("old, and new");
    agree = true;
    button("Lock").click();
    await vi.waitFor(() => expect(document.querySelector(".unlock")).not.toBeNull());
    expect(held()).toBeUndefined();
    await unlock();
    expect(area()).toBeNull();
  });

  it("an unlock that runs out keeps the edit, unseen, until the project is unlocked again", async () => {
    await editing(-1);
    await toldLocked();
    expect(held()).toBe("Your unsaved file changes are kept until you leave or reload this page.");
    expect(document.body.innerHTML).not.toContain("e.txt");
    expect(document.body.innerHTML).not.toContain("and new");
    await unlock();
    await vi.waitFor(() => expect(area()?.value).toBe("old, and new"));
    /* Saved against the version it started from: one changed meanwhile asks. */
    on("PUT", "/api/projects/p1/files/f1/text", () => ({
      status: 409,
      body: { detail: { error: "changed_since", entry: { ...ENTRY, latest: { ...VERSION, id: "v2", number: 2 } } } },
    }));
    button("Save").click();
    await vi.waitFor(() => {
      const save = calls.find((call) => call.method !== "GET" && call.path.includes("/files/f1"));
      expect(JSON.stringify(save?.body)).toContain("v1");
    });
    expect(area()?.value).toBe("old, and new");
  });

  it("locked before its time by someone, or left: nothing is held", async () => {
    await editing(120);
    await toldLocked();
    expect(held()).toBeUndefined();
    await unlock();
    expect(area()).toBeNull();
    unmount(component!);
    component = null;
    document.body.innerHTML = "";

    await editing(-1);
    await toldLocked();
    expect(held()).toBeDefined();
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    openPage();
    await vi.waitFor(() => expect(document.querySelector(".unlock")).not.toBeNull());
    expect(held()).toBeUndefined();
  });

  it("the page taken away without a question (Project Mode off) holds nothing", async () => {
    await editing(120);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    openPage();
    await vi.waitFor(() => expect(document.querySelector(".facts")).not.toBeNull());
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(area()).toBeNull();
  });

  it("the feed's word that Lock was pressed drops an edit already held", async () => {
    await editing(-1);
    applyEvent({ type: "locked", project: "p1" });
    deliverFeedEvent({ type: "locked", project: "p1" });
    await toldLocked();
    expect(held()).toBeUndefined();
  });

  it("a refresh that fails leaves the page and the edit; a first load that fails says so", async () => {
    await editing(120);
    on("GET", "/api/projects/p1", () => ({ status: 502, body: null }));
    notice.lockNotice += 1;
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector(".load-error")).toBeNull();
    expect(area()?.value).toBe("old, and new");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    mountPage({ lockNotice: 0 });
    await vi.waitFor(() => expect(document.querySelector(".load-error")).not.toBeNull());
  });
});

describe("uploads into an encrypted project", () => {
  let state: Project;
  const FILE = {
    id: "f1", kind: "file", name: "a.md", parent_id: null, created_at: "2026-09-20T00:00:00Z",
    updated_at: "2026-09-20T00:00:00Z", size: 1, version_count: 1, latest: { id: "v1", number: 1, size: 1 },
  };
  afterEach(() => {
    dropAtLock("p1");
    delete droppedAtLock.p1;
  });

  async function openAndUpload(): Promise<void> {
    const later = new Date(Date.now() + 3_600_000);
    state = unlocked(later, later);
    on("GET", "/api/projects/p1", () => ({ body: structuredClone(state) }));
    on("POST", "/api/projects/p1/unlock", () => {
      state = unlocked(later, later);
      return { body: { unlock_idle_at: state.unlock_idle_at, unlock_ends_at: state.unlock_ends_at } };
    });
    on("POST", "/api/projects/p1/lock", () => {
      state = LOCKED;
      return { status: 204 };
    });
    on("GET", "/api/storage", () => ({
      body: {
        used_bytes: 0, quota_bytes: 1024 ** 3, file_max_bytes: 1024 ** 3, low_disk: false, person_entries: 1,
        person_entries_max: 50000, project_entries_max: 5000, depth_max: 16, batch_max: 500,
      },
    }));
    on("POST", "/api/projects/p1/files/check", () => ({
      body: { dirs: [], files: [{ state: "conflict", existing: FILE }], new_entries: 0, project_entries: 1 },
    }));
    mountPage();
    await vi.waitFor(() => expect(document.querySelector(".key-bar")).not.toBeNull());
    await enqueueBatch({
      projectId: "p1",
      folderId: null,
      folderLabel: "All files",
      source: { dirs: [], files: [{ path: "a.md", dir: "", file: new File(["x"], "a.md") }] },
    });
    flushSync();
  }

  it("the question about a name already taken shows, as in any project", async () => {
    await openAndUpload();
    await vi.waitFor(() => button("Replace"));
    expect(document.body.textContent).toContain("a.md");
  });

  it("a lock drops them, and says how many, naming none", async () => {
    await openAndUpload();
    await vi.waitFor(() => button("Replace"));
    dropAtLock("p1"); // the shell's, on every lock it learns of
    expect(pendingCount("p1")).toBe(0);
    expect(uploads.items.filter((item) => item.projectId === "p1")).toEqual([]);
    button("Lock").click();
    await vi.waitFor(() => expect(document.querySelector(".unlock")).not.toBeNull());
    const said = document.querySelector(".uploads-dropped")?.textContent?.replace(/\s+/g, " ").trim();
    expect(said).toBe("1 upload was dropped when the project locked.");
    expect(document.body.innerHTML).not.toContain("a.md");
    type(document.querySelector<HTMLInputElement>(".unlock input")!, "a long password");
    submit(document.querySelector(".unlock")!);
    await vi.waitFor(() => expect(document.querySelector(".key-bar")).not.toBeNull());
    expect(document.querySelector(".uploads-dropped")).toBeNull();
    expect(droppedAtLock.p1).toBeUndefined();
  });
});
