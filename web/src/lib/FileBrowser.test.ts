/* The Files panel against a scripted fetch, hosted by a stand-in for the
 * shell (the URL drives the open file): the listing and its breadcrumb,
 * the folder remembered in the page's history entry, a navigation never
 * lost to an upload's refresh, a failed one kept beside the listing with
 * Retry until a navigation lands or its folder lists, new folder, rename
 * and delete with their refusals, buttons and focus, the drop zone taking
 * file drags from the shell's guard and uploading into the folder it
 * named, the pickers, the rows' narrow layout, and the viewer's open and
 * close — one Back, the scroll and focus restored — and its refresh when
 * an upload lands; the marks on rows a chat changed since the owner last
 * looked, and the visit that marks them seen. */
import { clearLeaveGuard, leaveGuarded, setLeaveGuard } from "./leaveGuard";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { EntryDeleteSummary, FileEntry, FolderEntry, FolderListing } from "./api";
import source from "./FileBrowser.svelte?raw";
import { deleteQuestion } from "./fileWords";
import FileBrowserHost from "./FileBrowserHost.test.svelte";
import { reactive } from "./reactiveForTests.svelte";
import { relativeTime } from "./time";
import { cancel, enqueueBatch, filesChanged, uploadRevision, uploads } from "./uploads.svelte";

interface Call {
  method: string;
  path: string;
  body: unknown;
}
type Reply = { status?: number; body?: unknown };

let calls: Call[] = [];
let handlers: Array<{ method: string; path: string; reply: (body: unknown) => Reply | Promise<Reply> }> = [];
let component: Record<string, unknown> | null = null;
let log: Array<[string, string]> = [];

function on(method: string, path: string, reply: (body: unknown) => Reply | Promise<Reply>): void {
  handlers.unshift({ method, path, reply });
}

const WHEN = "2026-09-20T00:00:00Z";

function fileEntry(id: string, name: string, extra: Partial<FileEntry["latest"]> = {}): FileEntry {
  return {
    id,
    kind: "file",
    name,
    parent_id: null,
    created_at: WHEN,
    updated_at: WHEN,
    size: 2150,
    version_count: 1,
    latest: {
      id: `v-${id}`,
      number: 1,
      size: 2150,
      action: "uploaded",
      restored_from: null,
      created_at: WHEN,
      reader: "text",
      reader_note: null,
      format: "Text",
      text_encoding: "utf-8",
      text_chars: 10,
      pdf_pages: null,
      image_width: null,
      image_height: null,
      same_as_current: true,
      frees_bytes: 0,
      ...extra,
    },
  };
}

function folderEntry(id: string, name: string, children = 2): FolderEntry {
  return { id, kind: "folder", name, parent_id: null, created_at: WHEN, updated_at: WHEN, child_count: children };
}

const ROOT: FolderListing = {
  folder: { id: null, name: null, path: [] },
  project_entries: 3,
  entries: [folderEntry("d1", "docs"), fileEntry("f1", "a.md"), fileEntry("f2", "b.zip", { reader: "stored", format: null })],
};

const DOCS: FolderListing = {
  folder: { id: "d1", name: "docs", path: [] },
  project_entries: 3,
  entries: [folderEntry("d2", "deep", 0)],
};

const DEEP: FolderListing = {
  folder: { id: "d2", name: "deep", path: [{ id: "d1", name: "docs" }] },
  project_entries: 3,
  entries: [],
};

/* The move picker's tree: every folder of the project. */
const FOLDERS = [
  { id: "d2", name: "deep", parent_id: "d1" },
  { id: "d1", name: "docs", parent_id: null },
];

/* jsdom's Blob has no arrayBuffer(); browsers' does (the drop fallback reads one byte). */
beforeAll(() => {
  if (typeof Blob.prototype.arrayBuffer === "function") return;
  Blob.prototype.arrayBuffer = function (this: Blob) {
    return new Promise<ArrayBuffer>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result as ArrayBuffer);
      reader.onerror = () => reject(reader.error);
      reader.readAsArrayBuffer(this);
    });
  };
});

beforeEach(() => {
  calls = [];
  handlers = [];
  log = [];
  history.replaceState({ from: "/p" }, "", "/p/p1");
  on("GET", "/api/projects/p1/folders/root", () => ({ body: structuredClone(ROOT) }));
  on("GET", "/api/projects/p1/folders/d1", () => ({ body: structuredClone(DOCS) }));
  on("GET", "/api/projects/p1/folders/d2", () => ({ body: structuredClone(DEEP) }));
  on("GET", "/api/projects/p1/folders", () => ({ body: { folders: structuredClone(FOLDERS) } }));
  on("GET", "/api/projects/p1/files/f1", () => ({ body: { entry: fileEntry("f1", "a.md"), path: [] } }));
  on("PUT", "/api/projects/p1/files-seen", () => ({ body: { files_seen_at: WHEN } }));
  on("GET", "/api/storage", () => ({
    body: {
      used_bytes: 2.3 * 1024 ** 3,
      quota_bytes: 10 * 1024 ** 3,
      file_max_bytes: 1024 ** 3,
      low_disk: false,
      person_entries: 3,
      person_entries_max: 50000,
      project_entries_max: 5000,
      depth_max: 16,
      batch_max: 500,
    },
  }));
  vi.stubGlobal("fetch", async (path: string, init: RequestInit = {}) => {
    const body = init.body ? JSON.parse(String(init.body)) : null;
    const call: Call = { method: (init.method ?? "GET").toUpperCase(), path, body };
    calls.push(call);
    const handler = handlers.find((h) => h.method === call.method && h.path === path);
    const out = handler ? await handler.reply(body) : { status: 404, body: { detail: "no route" } };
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
  for (const item of uploads.items) cancel(item.key);
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  delete (HTMLInputElement.prototype as { webkitdirectory?: boolean }).webkitdirectory;
  await new Promise((resolve) => setTimeout(resolve, 10));
});

async function mountBrowser(): Promise<void> {
  component = mount(FileBrowserHost, { target: document.body, props: { projectId: "p1", log } });
  await vi.waitFor(() => expect(document.querySelector(".entries, .empty")).not.toBeNull());
}

function names(): string[] {
  return [...document.querySelectorAll(".entry .name")].map((el) => el.textContent ?? "");
}

function button(label: string): HTMLButtonElement {
  const found = [...document.querySelectorAll<HTMLButtonElement>("button")].find(
    (b) => b.textContent?.trim() === label,
  );
  if (found === undefined) throw new Error(`no button ${label}`);
  return found;
}

function key(element: Element, name: string): void {
  element.dispatchEvent(new KeyboardEvent("keydown", { key: name, bubbles: true, cancelable: true }));
  flushSync();
}

function type(input: HTMLInputElement, value: string): void {
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

/* A reply the test settles by hand. */
function parked(): { reply: () => Promise<Reply>; settle: (reply: Reply) => void } {
  let settle: (reply: Reply) => void = () => {};
  const promise = new Promise<Reply>((resolve) => (settle = resolve));
  return { reply: () => promise, settle };
}

/* Bumps the project's upload revision as a landed upload does (debounced
 * 300 ms): a batch that only makes a folder. */
async function bumpRevision(): Promise<void> {
  const before = uploadRevision("p1");
  on("POST", "/api/projects/p1/files/check", () => ({
    body: { dirs: [{ state: "new" }], files: [], new_entries: 1, project_entries: 3 },
  }));
  on("POST", "/api/projects/p1/folders", () => ({ status: 201, body: folderEntry("d9", "made", 0) }));
  await enqueueBatch({ projectId: "p1", folderId: null, folderLabel: "All files", source: { dirs: ["made"], files: [] } });
  await vi.waitFor(() => expect(uploadRevision("p1")).toBe(before + 1));
}

/* Drop entries as a browser hands them over; a folder's reader answers
 * once `read` settles (a rejected one fails the read). */
function fileEntryOf(name: string): FileSystemEntry {
  return {
    name,
    isFile: true,
    isDirectory: false,
    file: (done: (file: File) => void) => done(new File(["hi"], name)),
  } as unknown as FileSystemEntry;
}

function dirEntryOf(name: string, children: FileSystemEntry[], read: Promise<void> = Promise.resolve()): FileSystemEntry {
  return {
    name,
    isFile: false,
    isDirectory: true,
    createReader: () => {
      let done = false;
      return {
        readEntries: (ok: (entries: FileSystemEntry[]) => void, fail: (error: Error) => void) => {
          read.then(
            () => {
              ok(done ? [] : children);
              done = true;
            },
            fail,
          );
        },
      };
    },
  } as unknown as FileSystemEntry;
}

function dropEntries(entries: FileSystemEntry[]): void {
  const event = new Event("drop", { bubbles: true, cancelable: true });
  const items = entries.map((entry) => ({ kind: "file", webkitGetAsEntry: () => entry }));
  Object.defineProperty(event, "dataTransfer", { value: { types: ["Files"], files: [], items } });
  document.querySelector(".file-browser")!.dispatchEvent(event);
  flushSync();
}

/* Chooses a folder in the move picker's tree. */
function destination(name: string): void {
  const row = [...document.querySelectorAll(".move-picker .tree label")].find((label) => label.querySelector(".name")?.textContent === name);
  if (row === undefined) throw new Error(`no folder ${name} in the picker`);
  row.querySelector<HTMLInputElement>('input[type="radio"]')!.click();
  flushSync();
}

function openMenu(name: string): void {
  document.querySelector<HTMLButtonElement>(`button[aria-label="Actions for ${name}"]`)!.click();
  flushSync();
}

describe("FileBrowser", () => {
  it("lists folders and files, with the usage line", async () => {
    await mountBrowser();
    expect(names()).toEqual(["docs", "a.md", "b.zip"]);
    const link = document.querySelector<HTMLAnchorElement>('[data-entry="f1"] a.name-link')!;
    expect(link.getAttribute("href")).toBe("/p/p1/files/f1");
    expect(document.querySelector('[data-entry="f1"] .badge')?.textContent).toBe("Text");
    const stored = document.querySelector('[data-entry="f2"] .badge')!;
    expect([stored.textContent, stored.classList.contains("stored")]).toEqual(["ZIP", true]);
    expect(document.querySelector('[data-entry="f1"] .meta')?.textContent).toBe(`2.1 KB · ${relativeTime(WHEN)}`);
    expect(document.querySelector('[data-entry="d1"] .meta')?.textContent).toBe("2 items");
    await vi.waitFor(() =>
      expect(document.querySelector(".usage")?.textContent?.trim()).toBe(
        "Across all your projects: 2.3 GB of 10 GB used",
      ),
    );
    /* The breadcrumb is always there, first in the panel: at the top it
     * names All files as where you are. */
    const nav = document.querySelector('nav[aria-label="Folder"]')!;
    expect(nav.querySelector('[aria-current="location"]')?.textContent).toBe("All files");
    expect(nav.querySelectorAll("button")).toHaveLength(0);
    expect(nav.compareDocumentPosition(document.querySelector(".tools")!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    /* Larger than the rows, the current step bold (jsdom lays nothing out). */
    expect(source).toMatch(/\.crumbs \{[^}]*font-size: 1\.1rem;/);
    expect(source).toMatch(/\.crumb\.current \{[^}]*font-weight: 650;/);
  });

  it("opens a folder into the page's history entry, keeping the shell's; the breadcrumb goes back up", async () => {
    await mountBrowser();
    const depth = history.length;
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    expect(history.state).toEqual({ from: "/p", folder: "d1" });
    document.querySelector<HTMLButtonElement>('[data-entry="d2"] .name-link')!.click();
    await vi.waitFor(() => expect(document.querySelector(".empty")).not.toBeNull());
    expect(document.querySelector(".empty")?.textContent).toBe(
      "No files yet. Drop files or folders here, or use Upload.",
    );
    const crumbs = document.querySelector('nav[aria-label="Folder"]')!;
    expect([...crumbs.querySelectorAll(".crumb")].map((el) => el.textContent)).toEqual([
      "All files",
      "docs",
      "deep",
    ]);
    expect(crumbs.querySelector('[aria-current="location"]')?.textContent).toBe("deep");
    expect(history.state).toEqual({ from: "/p", folder: "d2" });
    button("docs").click();
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    button("All files").click();
    await vi.waitFor(() => expect(names()).toEqual(["docs", "a.md", "b.zip"]));
    expect(history.state).toEqual({ from: "/p", folder: null });
    expect(history.length).toBe(depth);
  });

  it("mounts into the remembered folder; a gone one falls back to the top quietly", async () => {
    history.replaceState({ from: "/p", folder: "d1" }, "", "/p/p1");
    await mountBrowser();
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    unmount(component!);
    component = null;
    history.replaceState({ from: "/p", folder: "gone" }, "", "/p/p1");
    await mountBrowser();
    expect(names()).toEqual(["docs", "a.md", "b.zip"]);
    expect(document.querySelector(".error")).toBeNull();
    expect(history.state).toEqual({ from: "/p", folder: null });
  });

  it("New folder: Enter creates it in the folder shown; a taken name says so; Escape cancels", async () => {
    await mountBrowser();
    let created = false;
    on("POST", "/api/projects/p1/folders", (body) => {
      const { name } = body as { name: string };
      if (name === "docs") return { status: 409, body: { detail: { error: "name_conflict", message: "Taken." } } };
      created = true;
      return { status: 201, body: folderEntry("d9", name, 0) };
    });
    on("GET", "/api/projects/p1/folders/root", () => ({
      body: { ...structuredClone(ROOT), entries: [folderEntry("d9", "new", 0), ...structuredClone(ROOT).entries] },
    }));
    button("New folder").click();
    flushSync();
    await vi.waitFor(() => expect(document.activeElement?.getAttribute("aria-label")).toBe("New folder name"));
    const input = document.activeElement as HTMLInputElement;
    type(input, "docs");
    key(input, "Enter");
    await vi.waitFor(() =>
      expect(document.querySelector(".new-folder .error")?.textContent).toBe(
        "Something with that name is already here.",
      ),
    );
    /* The refusal is the field's description, not only a line beside it. */
    expect(input.getAttribute("aria-invalid")).toBe("true");
    expect(document.getElementById(input.getAttribute("aria-describedby")!)).toBe(document.querySelector(".new-folder .error"));
    expect(calls.find((call) => call.method === "POST")?.body).toEqual({
      parent_id: null,
      name: "docs",
      on_conflict: "ask",
    });
    type(input, "new");
    key(input, "Enter");
    await vi.waitFor(() => expect(created).toBe(true));
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector('[data-entry="d9"] .name-link')));
    button("New folder").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".new-folder input")).not.toBeNull());
    key(document.querySelector(".new-folder input")!, "Escape");
    await vi.waitFor(() => expect(document.activeElement).toBe(button("New folder")));
    expect(document.querySelector(".new-folder")).toBeNull();
  });

  it("Rename from the menu: Enter saves and keeps focus on the row; a taken name says so; Escape cancels", async () => {
    await mountBrowser();
    on("PUT", "/api/projects/p1/entries/f1", (body) =>
      (body as { name: string }).name === "b.zip"
        ? { status: 409, body: { detail: { error: "name_conflict", message: "Taken." } } }
        : { body: fileEntry("f1", "c.md") },
    );
    openMenu("a.md");
    button("Rename").click();
    flushSync();
    await vi.waitFor(() => expect(document.activeElement?.getAttribute("aria-label")).toBe("New name for a.md"));
    const input = document.activeElement as HTMLInputElement;
    type(input, "b.zip");
    key(input, "Enter");
    await vi.waitFor(() =>
      expect(document.querySelector(".rename .error")?.textContent).toBe("Something with that name is already here."),
    );
    expect(input.getAttribute("aria-invalid")).toBe("true");
    expect(document.getElementById(input.getAttribute("aria-describedby")!)).toBe(document.querySelector(".rename .error"));
    on("GET", "/api/projects/p1/folders/root", () => ({
      body: { ...structuredClone(ROOT), entries: [folderEntry("d1", "docs"), fileEntry("f1", "c.md"), ROOT.entries[2]] },
    }));
    type(input, "c.md");
    key(input, "Enter");
    await vi.waitFor(() => expect(names()).toEqual(["docs", "c.md", "b.zip"]));
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector('[data-entry="f1"] .name-link')));
    openMenu("c.md");
    button("Rename").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".rename input")).not.toBeNull());
    key(document.querySelector(".rename input")!, "Escape");
    expect(document.querySelector(".rename")).toBeNull();
    expect(calls.filter((call) => call.method === "PUT" && call.path.includes("/entries/"))).toHaveLength(2);
  });

  it("the actions menu is a disclosure: Escape, a press outside or focus leaving close it", async () => {
    await mountBrowser();
    const toggle = document.querySelector<HTMLButtonElement>('button[aria-label="Actions for a.md"]')!;
    openMenu("a.md");
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect([...document.querySelectorAll(".entry-menu button, .entry-menu a")].map((el) => el.textContent?.trim())).toEqual([
      "Rename",
      "Move to…",
      "Download",
      "Delete",
    ]);
    expect(document.querySelector<HTMLAnchorElement>(".entry-menu a")?.getAttribute("href")).toBe(
      "/api/projects/p1/files/f1/versions/v-f1/download",
    );
    document.querySelector<HTMLButtonElement>(".entry-menu button")!.focus();
    key(document.activeElement!, "Escape");
    expect(document.querySelector(".entry-menu")).toBeNull();
    expect(document.activeElement).toBe(toggle);
    openMenu("a.md");
    document.body.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    flushSync();
    expect(document.querySelector(".entry-menu")).toBeNull();
    openMenu("a.md");
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.focus();
    flushSync();
    expect(document.querySelector(".entry-menu")).toBeNull();
    /* Folders offer no Download. */
    openMenu("docs");
    expect(document.querySelector(".entry-menu a")).toBeNull();
  });

  it("Delete asks with the summary's figures and moves focus to the next row", async () => {
    await mountBrowser();
    on("GET", "/api/projects/p1/entries/f1/delete-summary", () => ({
      body: { files: 1, folders: 0, versions: 3, bytes_freed: 1.2 * 1024 ** 2, chats_keeping: 0 },
    }));
    on("DELETE", "/api/projects/p1/entries/f1", () => ({ status: 204 }));
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    openMenu("a.md");
    button("Delete").click();
    await vi.waitFor(() =>
      expect(confirm).toHaveBeenCalledWith("Delete “a.md” (3 versions, frees 1.2 MB)? This can't be undone."),
    );
    expect(calls.some((call) => call.method === "DELETE")).toBe(false);
    confirm.mockReturnValue(true);
    openMenu("a.md");
    button("Delete").click();
    await vi.waitFor(() => expect(names()).toEqual(["docs", "b.zip"]));
    expect(calls.filter((call) => call.method === "DELETE").map((call) => call.path)).toEqual([
      "/api/projects/p1/entries/f1",
    ]);
    expect(document.activeElement).toBe(document.querySelector('[data-entry="f2"] .name-link'));
  });

  it("words the delete confirm for folders, files and chats keeping a copy", () => {
    const summary = (extra: Partial<EntryDeleteSummary>): EntryDeleteSummary => ({
      files: 0,
      folders: 1,
      versions: 0,
      bytes_freed: 0,
      chats_keeping: 0,
      ...extra,
    });
    expect(deleteQuestion(folderEntry("d", "notes"), summary({ files: 14, versions: 31, bytes_freed: 12 * 1024 ** 2 }))).toBe(
      "Delete notes/ with 14 files and 31 versions (frees 12 MB)? This can't be undone.",
    );
    expect(deleteQuestion(folderEntry("d", "empty"), summary({}))).toBe("Delete empty/? This can't be undone.");
    expect(deleteQuestion(fileEntry("f", "a.md"), summary({ files: 1, versions: 1 }))).toBe(
      "Delete “a.md”? This can't be undone.",
    );
    expect(deleteQuestion(fileEntry("f", "a.md"), summary({ files: 1, versions: 2, chats_keeping: 2 }))).toBe(
      "Delete “a.md” (2 versions)? This can't be undone. 2 chats keep their copy; that space is freed when those chats are deleted.",
    );
    expect(deleteQuestion(fileEntry("f", "a.md"), summary({ files: 1, versions: 1, chats_keeping: 1 }))).toBe(
      "Delete “a.md”? This can't be undone. 1 chat keeps its copy; that space is freed when that chat is deleted.",
    );
  });

  it("takes file drags over the panel away from the shell's guard, and uploads a drop into the folder shown", async () => {
    await mountBrowser();
    on("POST", "/api/projects/p1/files/check", (body) => {
      const { files } = body as { files: unknown[] };
      return { body: { dirs: [], files: files.map(() => ({ state: "conflict", existing: fileEntry("f1", "a.md") })), new_entries: 0, project_entries: 3 } };
    });
    const panel = document.querySelector(".file-browser")!;
    const drag = (type: string, transfer: object | null) => {
      const event = new Event(type, { bubbles: true, cancelable: true });
      Object.defineProperty(event, "dataTransfer", { value: transfer });
      panel.dispatchEvent(event);
      flushSync();
      return event;
    };
    const text = drag("dragover", { types: ["text/plain"], files: [], dropEffect: "none" });
    expect(text.defaultPrevented).toBe(false);
    const over = drag("dragover", { types: ["Files"], files: [], dropEffect: "none" });
    expect(over.defaultPrevented).toBe(true);
    expect(document.querySelector(".drop-overlay")?.textContent).toBe("Drop to upload into All files");
    expect(document.querySelector(".drop-overlay")?.getAttribute("aria-hidden")).toBe("true");
    const dropped = new File(["hi"], "a.md");
    const drop = drag("drop", { types: ["Files"], files: [dropped], items: [] });
    expect(drop.defaultPrevented).toBe(true);
    expect(document.querySelector(".drop-overlay")).toBeNull();
    await vi.waitFor(() => expect(calls.some((call) => call.path.endsWith("/files/check"))).toBe(true));
    expect(calls.find((call) => call.path.endsWith("/files/check"))?.body).toEqual({
      folder_id: null,
      dirs: [],
      files: [{ dir: "", name: "a.md" }],
    });
  });

  it("names the drop's folder the way the breadcrumb does", async () => {
    await mountBrowser();
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    const over = new Event("dragover", { bubbles: true, cancelable: true });
    Object.defineProperty(over, "dataTransfer", { value: { types: ["Files"], files: [], dropEffect: "none" } });
    document.querySelector(".file-browser")!.dispatchEvent(over);
    flushSync();
    expect(document.querySelector(".drop-overlay")?.textContent).toBe("Drop to upload into All files › docs");
  });

  it("a drop goes into the folder shown when it was dropped, though a big folder is still being read", async () => {
    await mountBrowser();
    on("POST", "/api/projects/p1/files/check", (body) => {
      const { dirs, files } = body as { dirs: string[]; files: unknown[] };
      return {
        body: {
          dirs: dirs.map(() => ({ state: "new" })),
          files: files.map(() => ({ state: "conflict", existing: fileEntry("f1", "a.md") })),
          new_entries: dirs.length,
          project_entries: 3,
        },
      };
    });
    on("POST", "/api/projects/p1/folders", (body) => ({ status: 201, body: folderEntry("d8", (body as { name: string }).name, 0) }));
    let release: () => void = () => {};
    const read = new Promise<void>((resolve) => (release = resolve));
    dropEntries([dirEntryOf("photos", [fileEntryOf("a.md")], read)]);
    expect(document.querySelector(".reading")?.textContent).toBe("Reading what was dropped…");
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    release();
    await vi.waitFor(() => expect(calls.some((call) => call.path.endsWith("/files/check"))).toBe(true));
    expect(calls.find((call) => call.path.endsWith("/files/check"))?.body).toMatchObject({ folder_id: null });
    await vi.waitFor(() => expect(calls.some((call) => call.method === "POST" && call.path.endsWith("/folders"))).toBe(true));
    expect(calls.find((call) => call.method === "POST" && call.path.endsWith("/folders"))?.body).toEqual({
      parent_id: null,
      name: "photos",
      on_conflict: "merge",
    });
    expect(uploads.batches.at(-1)?.targetLabel).toBe("All files");
    expect(document.querySelector(".reading")).toBeNull();
  });

  it("a folder the browser can't read is refused on its own; the rest of the drop goes on", async () => {
    await mountBrowser();
    on("POST", "/api/projects/p1/files/check", (body) => {
      const { dirs, files } = body as { dirs: string[]; files: unknown[] };
      return {
        body: {
          dirs: dirs.map(() => ({ state: "new" })),
          files: files.map(() => ({ state: "conflict", existing: fileEntry("f1", "ok.md") })),
          new_entries: 0,
          project_entries: 3,
        },
      };
    });
    const denied = Promise.reject(new DOMException("denied", "NotReadableError"));
    denied.catch(() => {});
    dropEntries([fileEntryOf("ok.md"), dirEntryOf("secret", [fileEntryOf("x.md")], denied)]);
    await vi.waitFor(() => expect(calls.some((call) => call.path.endsWith("/files/check"))).toBe(true));
    expect(calls.find((call) => call.path.endsWith("/files/check"))?.body).toEqual({
      folder_id: null,
      dirs: [],
      files: [{ dir: "", name: "ok.md" }],
    });
    await vi.waitFor(() => expect(uploads.batches.at(-1)?.planning).toBe(false));
    expect(uploads.batches.at(-1)?.refused).toEqual([{ path: "All files › secret", reason: "Couldn't be read" }]);
    expect(document.querySelector(".notice")).toBeNull();
  });

  it("offers Upload folder only where the browser can pick one; an empty pick says why", async () => {
    await mountBrowser();
    expect(() => button("Upload folder")).toThrow();
    expect(document.querySelector("input[webkitdirectory]")).toBeNull();
    unmount(component!);
    component = null;
    Object.defineProperty(HTMLInputElement.prototype, "webkitdirectory", { value: false, configurable: true, writable: true });
    await mountBrowser();
    expect(button("Upload folder")).toBeTruthy();
    const input = document.querySelector<HTMLInputElement>("input[webkitdirectory]")!;
    Object.defineProperty(input, "files", { value: [], configurable: true });
    input.dispatchEvent(new Event("change", { bubbles: true }));
    flushSync();
    expect(document.querySelector(".notice")?.textContent).toBe(
      "That folder is empty. Folders picked this way can't be created empty; drag the folder in instead.",
    );
  });

  it("opens a file with one push, focusing its heading; Close goes Back, restoring the scroll and focus on its row", async () => {
    await mountBrowser();
    const box = document.querySelector<HTMLElement>(".project")!;
    box.scrollTop = 240;
    const depth = history.length;
    document.querySelector<HTMLAnchorElement>('[data-entry="f1"] a.name-link')!.click();
    flushSync();
    expect(log).toEqual([["/p/p1/files/f1", "push"]]);
    expect(location.pathname).toBe("/p/p1/files/f1");
    expect(history.length).toBe(depth + 1);
    expect(document.querySelector<HTMLElement>(".listing")!.hidden).toBe(true);
    await vi.waitFor(() => expect(document.activeElement?.classList.contains("viewer-heading")).toBe(true));
    await vi.waitFor(() => expect(document.activeElement?.textContent?.trim()).toBe("a.md"));
    box.scrollTop = 0;
    document.querySelector<HTMLButtonElement>(".file-viewer .close")!.click();
    flushSync();
    expect(document.querySelector(".file-viewer")).toBeNull();
    await vi.waitFor(() => expect(location.pathname).toBe("/p/p1"));
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector('[data-entry="f1"] .name-link')));
    expect(box.scrollTop).toBe(240);
    expect(history.length).toBe(depth + 1);
    expect(log).toHaveLength(1);
    expect(history.state).toEqual({ from: "/p", folder: null });
  });

  it("M17: with unsaved edits, Close and the breadcrumb ask once; declined, the viewer stays", async () => {
    await mountBrowser();
    document.querySelector<HTMLAnchorElement>('[data-entry="f1"] a.name-link')!.click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelectorAll(".file-viewer .crumb")).toHaveLength(1));
    const asked: string[] = [];
    let reply = false;
    vi.stubGlobal("confirm", (question: string) => {
      asked.push(question);
      return reply;
    });
    const guard = { dirty: () => true, message: () => "Discard your changes to a.md?", state: () => "a" };
    setLeaveGuard(guard);
    document.querySelector<HTMLButtonElement>(".file-viewer .close")!.click();
    flushSync();
    document.querySelector<HTMLButtonElement>(".file-viewer .crumb")!.click();
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(asked).toHaveLength(2);
    expect(document.querySelector(".file-viewer")).not.toBeNull();
    expect(location.pathname).toBe("/p/p1/files/f1");
    reply = true;
    document.querySelector<HTMLButtonElement>(".file-viewer .close")!.click();
    flushSync();
    await vi.waitFor(() => expect(location.pathname).toBe("/p/p1"));
    expect(document.querySelector(".file-viewer")).toBeNull();
    expect(asked).toHaveLength(3);
    expect(leaveGuarded()).toBe(true);
    clearLeaveGuard(guard);
  });

  it("Back closes the viewer; a deep-linked file closes by replace into its own folder", async () => {
    await mountBrowser();
    document.querySelector<HTMLAnchorElement>('[data-entry="f1"] a.name-link')!.click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".file-viewer")).not.toBeNull());
    history.back();
    await vi.waitFor(() => expect(document.querySelector(".file-viewer")).toBeNull());
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector('[data-entry="f1"] .name-link')));
    unmount(component!);
    component = null;
    /* A deep link: the list behind it is the file's folder. */
    on("GET", "/api/projects/p1/files/f7", () => ({
      body: { entry: { ...fileEntry("f7", "x.md"), parent_id: "d1" }, path: [{ id: "d1", name: "docs" }] },
    }));
    history.replaceState(null, "", "/p/p1/files/f7");
    log.length = 0;
    await mountBrowserWithViewer();
    await vi.waitFor(() => expect(calls.some((call) => call.path === "/api/projects/p1/folders/d1")).toBe(true));
    document.querySelector<HTMLButtonElement>(".file-viewer .close")!.click();
    flushSync();
    expect(log).toEqual([["/p/p1", "replace"]]);
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    await vi.waitFor(() => expect(history.state).toEqual({ folder: "d1" }));
  });

  it("the viewer's breadcrumb leaves it for that folder, focus on the folder's name", async () => {
    on("GET", "/api/projects/p1/files/f7", () => ({
      body: { entry: { ...fileEntry("f7", "x.md"), parent_id: "d2" }, path: [{ id: "d1", name: "docs" }, { id: "d2", name: "deep" }] },
    }));
    history.replaceState(null, "", "/p/p1/files/f7");
    await mountBrowserWithViewer();
    await vi.waitFor(() => expect(document.querySelectorAll(".file-viewer .crumb")).toHaveLength(3));
    const crumb = [...document.querySelectorAll<HTMLButtonElement>(".file-viewer .crumb")].find(
      (b) => b.textContent === "docs",
    )!;
    crumb.click();
    flushSync();
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    expect(document.querySelector(".file-viewer")).toBeNull();
    expect(location.pathname).toBe("/p/p1");
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector('.crumbs [aria-current="location"]')));
    expect(document.activeElement?.textContent).toBe("docs");
    await vi.waitFor(() => expect(history.state).toEqual({ folder: "d1" }));
  });

  it("a folder opened from its row or the breadcrumb puts focus on its name at the top, not <body>, scrolled to", async () => {
    await mountBrowser();
    const focusing = vi.spyOn(HTMLElement.prototype, "focus");
    const current = () => document.querySelector<HTMLElement>('.crumbs [aria-current="location"]');
    const row = document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!;
    row.focus();
    row.click();
    await vi.waitFor(() => expect(current()?.textContent).toBe("docs"));
    await vi.waitFor(() => expect(document.activeElement).toBe(current()));
    expect(current()?.getAttribute("tabindex")).toBe("-1");
    const top = document.querySelector<HTMLButtonElement>(".crumbs button")!;
    top.focus();
    top.click();
    await vi.waitFor(() => expect(current()?.textContent).toBe("All files"));
    await vi.waitFor(() => expect(document.activeElement).toBe(current()));
    /* Never preventScroll: a long listing can leave the page scrolled past it. */
    const onCrumb = focusing.mock.contexts.flatMap((element, at) =>
      (element as HTMLElement).matches?.('.crumbs [aria-current="location"]') ? [focusing.mock.calls[at][0]] : [],
    );
    expect(onCrumb.length).toBeGreaterThan(0);
    for (const options of onCrumb) expect((options as FocusOptions | undefined)?.preventScroll).not.toBe(true);
  });

  it("a delete in the viewer drops the row and closes onto the next one, in one Back", async () => {
    await mountBrowser();
    on("GET", "/api/projects/p1/entries/f1/delete-summary", () => ({
      body: { files: 1, folders: 0, versions: 1, bytes_freed: 2150, chats_keeping: 0 },
    }));
    /* The listing's refresh is held, so the row must go before it lands. */
    let release: () => void = () => {};
    const refreshed = new Promise<void>((resolve) => (release = resolve));
    on("DELETE", "/api/projects/p1/entries/f1", () => {
      on("GET", "/api/projects/p1/folders/root", async () => {
        await refreshed;
        return { body: { ...structuredClone(ROOT), entries: structuredClone(ROOT.entries).filter((e) => e.id !== "f1") } };
      });
      return { status: 204 };
    });
    vi.spyOn(window, "confirm").mockReturnValue(true);
    document.querySelector<HTMLAnchorElement>('[data-entry="f1"] a.name-link')!.click();
    flushSync();
    const depth = history.length;
    await vi.waitFor(() => expect(document.querySelector(".file-viewer .actions")).not.toBeNull());
    const storageAsks = calls.filter((call) => call.path === "/api/storage").length;
    button("Delete file").click();
    await vi.waitFor(() => expect(document.querySelector(".file-viewer")).toBeNull());
    await vi.waitFor(() => expect(location.pathname).toBe("/p/p1"));
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector('[data-entry="f2"] .name-link')));
    expect(names()).toEqual(["docs", "b.zip"]);
    release();
    /* Closed by Back: no entry added, none replaced. */
    expect(history.length).toBe(depth);
    expect(log).toEqual([["/p/p1/files/f1", "push"]]);
    await vi.waitFor(() =>
      expect(calls.filter((call) => call.path === "/api/storage").length).toBeGreaterThan(storageAsks),
    );
  });

  it("a rename in the viewer refreshes the listing behind it", async () => {
    await mountBrowser();
    on("PUT", "/api/projects/p1/entries/f1", () => {
      on("GET", "/api/projects/p1/folders/root", () => ({
        body: {
          ...structuredClone(ROOT),
          entries: [folderEntry("d1", "docs"), fileEntry("f1", "renamed.md"), fileEntry("f2", "b.zip", { reader: "stored", format: null })],
        },
      }));
      return { body: fileEntry("f1", "renamed.md") };
    });
    document.querySelector<HTMLAnchorElement>('[data-entry="f1"] a.name-link')!.click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelector('.file-viewer button[aria-label="Rename"]')).not.toBeNull());
    document.querySelector<HTMLButtonElement>('.file-viewer button[aria-label="Rename"]')!.click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".file-viewer .rename input")).not.toBeNull());
    const input = document.querySelector<HTMLInputElement>(".file-viewer .rename input")!;
    type(input, "renamed.md");
    key(input, "Enter");
    await vi.waitFor(() => expect(names()).toEqual(["docs", "renamed.md", "b.zip"]));
    expect(document.querySelector(".file-viewer .viewer-heading")?.textContent?.trim()).toBe("renamed.md");
  });

  it("an upload landing mid-navigation re-asks the folder being opened instead of dropping it", async () => {
    await mountBrowser();
    const docs = parked();
    on("GET", "/api/projects/p1/folders/d1", docs.reply);
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
    await vi.waitFor(() => expect(calls.some((call) => call.path === "/api/projects/p1/folders/d1")).toBe(true));
    await bumpRevision();
    await new Promise((resolve) => setTimeout(resolve, 20));
    docs.settle({ body: structuredClone(DOCS) });
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    expect([...document.querySelectorAll(".crumbs .crumb")].map((el) => el.textContent)).toEqual(["All files", "docs"]);
    expect(history.state).toEqual({ from: "/p", folder: "d1" });
  });

  it("a folder that fails to open keeps the listing, says so aloud, and offers Retry", async () => {
    await mountBrowser();
    on("GET", "/api/projects/p1/folders/d1", () => ({ status: 502, body: { detail: "bad gateway" } }));
    const folder = document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!;
    folder.focus();
    folder.click();
    await vi.waitFor(() => expect(document.querySelector(".list-error")).not.toBeNull());
    const alert = document.querySelector(".list-error .error")!;
    expect([alert.textContent, alert.getAttribute("role")]).toEqual(["Could not open that folder: bad gateway.", "alert"]);
    expect(names()).toEqual(["docs", "a.md", "b.zip"]);
    expect(document.activeElement).toBe(folder);
    expect(folder.isConnected).toBe(true);
    on("GET", "/api/projects/p1/folders/d1", () => ({ body: structuredClone(DOCS) }));
    button("Retry").click();
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    expect(document.querySelector(".list-error")).toBeNull();
    await vi.waitFor(() => expect(document.activeElement?.textContent).toBe("Files"));
    expect(history.state).toEqual({ from: "/p", folder: "d1" });
  });

  it("after a failed open, an upload landing re-lists the folder shown, not the failed one", async () => {
    await mountBrowser();
    on("GET", "/api/projects/p1/folders/d1", () => ({ status: 502, body: { detail: "bad gateway" } }));
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
    await vi.waitFor(() => expect(document.querySelector(".list-error")).not.toBeNull());
    on("GET", "/api/projects/p1/folders/d1", () => ({ body: structuredClone(DOCS) }));
    const before = calls.length;
    await bumpRevision();
    await vi.waitFor(() => expect(calls.slice(before).some((call) => call.path.includes("/folders/root"))).toBe(true));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(names()).toEqual(["docs", "a.md", "b.zip"]);
    expect(calls.slice(before).some((call) => call.path === "/api/projects/p1/folders/d1")).toBe(false);
  });

  it("a popstate back to the folder shown while another is opening wins over the late listing", async () => {
    await mountBrowser();
    const docs = parked();
    on("GET", "/api/projects/p1/folders/d1", docs.reply);
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
    await vi.waitFor(() => expect(calls.some((call) => call.path === "/api/projects/p1/folders/d1")).toBe(true));
    window.dispatchEvent(new PopStateEvent("popstate", { state: history.state }));
    await new Promise((resolve) => setTimeout(resolve, 20));
    docs.settle({ body: structuredClone(DOCS) });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(names()).toEqual(["docs", "a.md", "b.zip"]);
    expect(document.querySelector('.crumbs [aria-current="location"]')?.textContent).toBe("All files");
  });

  it("a refresh of the folder shown keeps a failed open's error and its focused Retry; one of that folder clears it", async () => {
    await mountBrowser();
    on("GET", "/api/projects/p1/folders/d1", () => ({ status: 502, body: { detail: "bad gateway" } }));
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
    await vi.waitFor(() => expect(document.querySelector(".list-error")).not.toBeNull());
    const retry = button("Retry");
    retry.focus();
    const before = calls.length;
    await bumpRevision();
    await vi.waitFor(() => expect(calls.slice(before).some((call) => call.path.includes("/folders/root"))).toBe(true));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector(".list-error .error")?.textContent).toBe("Could not open that folder: bad gateway.");
    expect(document.activeElement).toBe(retry);
    /* A refresh that fails on the folder shown, then one that lands. */
    retry.blur();
    on("GET", "/api/projects/p1/folders/root", () => ({ status: 503, body: { detail: "unavailable" } }));
    await bumpRevision();
    await vi.waitFor(() =>
      expect(document.querySelector(".list-error .error")?.textContent).toBe("Could not load this folder: unavailable."),
    );
    button("Retry").focus();
    on("GET", "/api/projects/p1/folders/root", () => ({ body: structuredClone(ROOT) }));
    await bumpRevision();
    await vi.waitFor(() => expect(document.querySelector(".list-error")).toBeNull());
    await vi.waitFor(() => expect(document.activeElement?.textContent).toBe("Files"));
  });

  it("a refresh that lands a navigation in flight clears an earlier failure's error", async () => {
    await mountBrowser();
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    on("GET", "/api/projects/p1/folders/d2", () => ({ status: 502, body: { detail: "bad gateway" } }));
    document.querySelector<HTMLButtonElement>('[data-entry="d2"] .name-link')!.click();
    await vi.waitFor(() => expect(document.querySelector(".list-error")).not.toBeNull());
    const top = parked();
    on("GET", "/api/projects/p1/folders/root", top.reply);
    button("All files").click();
    await bumpRevision();
    top.settle({ body: structuredClone(ROOT) });
    await vi.waitFor(() => expect(names()).toEqual(["docs", "a.md", "b.zip"]));
    expect(document.querySelector(".list-error")).toBeNull();
  });

  it("Retry says Retrying… while it asks, takes no second press, and a repeat failure is a new alert", async () => {
    await mountBrowser();
    on("GET", "/api/projects/p1/folders/d1", () => ({ status: 502, body: { detail: "bad gateway" } }));
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
    await vi.waitFor(() => expect(document.querySelector(".list-error")).not.toBeNull());
    const alert = document.querySelector(".list-error .error")!;
    const retry = button("Retry");
    retry.focus();
    const again = parked();
    on("GET", "/api/projects/p1/folders/d1", again.reply);
    const before = calls.length;
    retry.click();
    flushSync();
    expect([retry.textContent, retry.getAttribute("aria-disabled")]).toEqual(["Retrying…", "true"]);
    retry.click();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(calls.slice(before).filter((call) => call.path === "/api/projects/p1/folders/d1")).toHaveLength(1);
    again.settle({ status: 502, body: { detail: "bad gateway" } });
    await vi.waitFor(() => expect(retry.textContent).toBe("Retry"));
    const repeated = document.querySelector(".list-error .error")!;
    expect([repeated === alert, alert.isConnected, repeated.textContent, repeated.getAttribute("role")]).toEqual([
      false,
      false,
      "Could not open that folder: bad gateway.",
      "alert",
    ]);
    expect(retry.hasAttribute("aria-disabled")).toBe(false);
    expect(document.activeElement).toBe(retry);
  });

  it("an upload that replaces the open file refreshes the viewer, which offers the new version rather than swapping to it", async () => {
    await mountBrowser();
    document.querySelector<HTMLAnchorElement>('[data-entry="f1"] a.name-link')!.click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".file-viewer .facts")?.textContent).toContain("v1,"));
    const v2 = fileEntry("f1", "a.md", { id: "v2-f1", number: 2, action: "replaced" });
    on("GET", "/api/projects/p1/files/f1", () => ({ body: { entry: v2, path: [] } }));
    await bumpRevision();
    await vi.waitFor(() =>
      expect(document.querySelector(".file-viewer .banner.newer p")?.textContent).toBe(
        "A newer version exists (version 2, uploaded with Replace).",
      ),
    );
    expect(document.querySelector(".file-viewer .facts")?.textContent).toContain("v1,");
    [...document.querySelectorAll<HTMLButtonElement>(".file-viewer .banner.newer button")].find((b) => b.textContent === "Show it")!.click();
    await vi.waitFor(() => expect(document.querySelector(".file-viewer .facts")?.textContent).toContain("v2,"));
    expect(document.querySelector<HTMLAnchorElement>(".file-viewer .actions a.download")?.getAttribute("href")).toBe(
      "/api/projects/p1/files/f1/versions/v2-f1/download",
    );
  });

  it("a menu action that leaves focus nowhere puts it back on the menu's toggle", async () => {
    await mountBrowser();
    const toggle = () => document.querySelector<HTMLButtonElement>('button[aria-label="Actions for a.md"]');
    const menuItem = (label: string) =>
      [...document.querySelectorAll<HTMLElement>(".entry-menu button, .entry-menu a")].find(
        (el) => el.textContent?.trim() === label,
      )!;
    on("GET", "/api/projects/p1/entries/f1/delete-summary", () => ({
      body: { files: 1, folders: 0, versions: 1, bytes_freed: 2150, chats_keeping: 0 },
    }));
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    openMenu("a.md");
    menuItem("Delete").focus();
    menuItem("Delete").click();
    await vi.waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(document.activeElement).toBe(toggle());
    /* The summary refused: the error shows, focus stays put. */
    on("GET", "/api/projects/p1/entries/f1/delete-summary", () => ({ status: 500, body: { detail: "boom" } }));
    openMenu("a.md");
    menuItem("Delete").focus();
    menuItem("Delete").click();
    await vi.waitFor(() => expect(document.querySelector(".listing > .error")?.textContent).toBe("Could not delete a.md: boom."));
    expect(document.activeElement).toBe(toggle());
    /* Download starts in the browser, which moves focus nowhere. */
    openMenu("a.md");
    document.addEventListener("click", (event) => event.preventDefault(), { capture: true, once: true });
    menuItem("Download").focus();
    menuItem("Download").click();
    flushSync();
    expect(document.querySelector(".entry-menu")).toBeNull();
    expect(document.activeElement).toBe(toggle());
  });

  it("New folder and Rename have Create or Save and Cancel buttons, for a pointer or a phone", async () => {
    await mountBrowser();
    on("POST", "/api/projects/p1/folders", (body) => ({ status: 201, body: folderEntry("d9", (body as { name: string }).name, 0) }));
    button("New folder").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".new-folder input")).not.toBeNull());
    button("Cancel").click();
    flushSync();
    expect(document.querySelector(".new-folder")).toBeNull();
    await vi.waitFor(() => expect(document.activeElement).toBe(button("New folder")));
    button("New folder").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".new-folder input")).not.toBeNull());
    type(document.querySelector<HTMLInputElement>(".new-folder input")!, "made");
    button("Create").click();
    await vi.waitFor(() => expect(calls.some((call) => call.method === "POST")).toBe(true));
    expect(calls.find((call) => call.method === "POST")?.body).toEqual({ parent_id: null, name: "made", on_conflict: "ask" });
    await vi.waitFor(() => expect(document.querySelector(".new-folder")).toBeNull());
    on("PUT", "/api/projects/p1/entries/f1", () => ({ body: fileEntry("f1", "c.md") }));
    openMenu("a.md");
    button("Rename").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".rename input")).not.toBeNull());
    button("Cancel").click();
    flushSync();
    expect(document.querySelector(".rename")).toBeNull();
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector('[data-entry="f1"] .name-link')));
    openMenu("a.md");
    button("Rename").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".rename input")).not.toBeNull());
    type(document.querySelector<HTMLInputElement>(".rename input")!, "c.md");
    button("Save").click();
    const renames = () => calls.filter((call) => call.method === "PUT" && call.path.includes("/entries/"));
    await vi.waitFor(() => expect(renames()).toHaveLength(1));
    expect(renames()[0].body).toEqual({ name: "c.md" });
  });

  it("on a narrow panel a row's type, size and time go under its name (a container query)", async () => {
    await mountBrowser();
    const details = document.querySelector('[data-entry="f1"] .details')!;
    expect([...details.children].map((el) => el.className.split(" ")[0])).toEqual(["badge", "hint"]);
    expect(document.querySelector('[data-entry="d1"] .details .meta')?.textContent).toBe("2 items");
    const style = source.slice(source.indexOf("<style>"));
    expect(style).toMatch(/\.file-browser \{[^}]*container: file-browser \/ inline-size;[^}]*\}/);
    const narrow = style.slice(style.indexOf("@container file-browser (width < 30rem)"));
    expect(narrow).not.toBe(style.slice(-1));
    expect(narrow).toMatch(/^@container file-browser \(width < 30rem\) \{\s*\.entry \{\s*display: grid;/);
    expect(narrow).toMatch(/grid-template-columns: auto minmax\(0, 1fr\) auto;/);
    /* The checkbox: a third column at the left, its target 44 px there and
     * never under 24 px (1.75rem) anywhere. */
    expect(narrow).toMatch(/\.pick \{\s*grid-column: 1;\s*grid-row: 1 \/ 3;\s*width: 2\.75rem;\s*min-height: 2\.75rem;/);
    expect(style).toMatch(/\.box,\s*\.pick \{[^}]*width: 1\.75rem;/);
    expect(style).toMatch(/\.pick \{\s*align-self: stretch;\s*min-height: 1\.75rem;/);
    expect(narrow).toMatch(/\.menu-wrap \{\s*grid-column: 3;\s*grid-row: 1 \/ 3;/);
    expect(style).toMatch(/\.selection-bar \{\s*position: sticky;/);
    expect(style).not.toMatch(/position: fixed;/);
  });

  it("a file that is not the reader's says so, with Close", async () => {
    history.replaceState(null, "", "/p/p1/files/nope");
    await mountBrowserWithViewer();
    await vi.waitFor(() =>
      expect(document.querySelector(".file-viewer .error")?.textContent).toBe(
        "This file doesn't exist, or isn't yours.",
      ),
    );
    expect(document.querySelector(".file-viewer .close")).not.toBeNull();
  });
});

async function mountBrowserWithViewer(): Promise<void> {
  component = mount(FileBrowserHost, { target: document.body, props: { projectId: "p1", log } });
  await vi.waitFor(() => expect(document.querySelector(".file-viewer")).not.toBeNull());
}

describe("FileBrowser: files a chat changed", () => {
  function setVisibility(value: DocumentVisibilityState): void {
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => value });
    document.dispatchEvent(new Event("visibilitychange"));
  }

  afterEach(() => {
    delete (document as unknown as { visibilityState?: unknown }).visibilityState;
  });

  const lists = () => calls.filter((call) => call.method === "GET" && call.path === "/api/projects/p1/folders/root").length;
  const usage = () => calls.filter((call) => call.method === "GET" && call.path === "/api/storage").length;

  it("a chat's reply changing files in this tab: the listing and the usage line catch up", async () => {
    await mountBrowser();
    const [listed, used] = [lists(), usage()];
    const before = uploadRevision("p1");
    filesChanged("p1");
    await vi.waitFor(() => expect(uploadRevision("p1")).toBe(before + 1));
    await vi.waitFor(() => expect(lists()).toBe(listed + 1));
    await vi.waitFor(() => expect(usage()).toBe(used + 1));
    /* Another project's change is not this page's. */
    filesChanged("p2");
    await new Promise((resolve) => setTimeout(resolve, 350));
    expect(lists()).toBe(listed + 1);
  });

  it("coming back to the tab re-lists and re-reads the usage; leaving doesn't", async () => {
    await mountBrowser();
    const [listed, used] = [lists(), usage()];
    setVisibility("hidden");
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect([lists(), usage()]).toEqual([listed, used]);
    setVisibility("visible");
    await vi.waitFor(() => expect([lists(), usage()]).toEqual([listed + 1, used + 1]));
    unmount(component!);
    component = null;
    setVisibility("visible");
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(lists()).toBe(listed + 1);
  });

  it("the chat named as a version's writer in the open viewer is a link the page follows", async () => {
    await mountBrowser();
    const written = fileEntry("f1", "a.md", { action: "edited", writer: { conversation_id: "c7", title: "Planner", number: 3 } });
    on("GET", "/api/projects/p1/files/f1", () => ({ body: { entry: written, path: [] } }));
    document.querySelector<HTMLAnchorElement>('[data-entry="f1"] a.name-link')!.click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelector(".file-viewer .facts a.chat-link")).not.toBeNull());
    log.length = 0;
    document
      .querySelector(".file-viewer .facts a.chat-link")!
      .dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(log).toEqual([["/c/c7", "push"]]);
  });
});

describe("FileBrowser: selecting, moving and deleting several", () => {
  const FIVE: FolderListing = {
    folder: { id: null, name: null, path: [] },
    project_entries: 5,
    entries: [
      folderEntry("d1", "docs"),
      folderEntry("d5", "src"),
      fileEntry("f1", "a.md"),
      fileEntry("f2", "b.zip"),
      fileEntry("f3", "c.md"),
    ],
  };

  function box(name: string): HTMLInputElement {
    const found = document.querySelector<HTMLInputElement>(`.entry input[aria-label="Select ${name}"]`);
    if (found === null) throw new Error(`no box for ${name}`);
    return found;
  }

  function pick(name: string, shiftKey = false): void {
    box(name).dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, shiftKey }));
    flushSync();
  }

  function picked(): string[] {
    return [...document.querySelectorAll(".entry.selected .name")].map((el) => el.textContent ?? "");
  }

  const live = () => document.querySelector('.file-browser > [aria-live="polite"]')?.textContent ?? "";
  const bar = () => document.querySelector<HTMLElement>(".selection-bar");
  const selectAll = () => document.querySelector<HTMLInputElement>(".select-all input")!;
  const moves = () => calls.filter((call) => call.method === "POST" && call.path === "/api/projects/p1/entries/move");

  async function mountFive(): Promise<void> {
    on("GET", "/api/projects/p1/folders/root", () => ({ body: structuredClone(FIVE) }));
    on("GET", "/api/projects/p1/folders", () => ({
      body: {
        folders: [
          { id: "d1", name: "docs", parent_id: null },
          { id: "d5", name: "src", parent_id: null },
        ],
      },
    }));
    await mountBrowser();
  }

  it("every row starts with a native checkbox outside the name, labelled; a click toggles it and the bar counts", async () => {
    await mountBrowser();
    const row = document.querySelector('[data-entry="f1"]')!;
    const check = box("a.md");
    expect(check.type).toBe("checkbox");
    expect(check.closest(".name-link")).toBeNull();
    /* Checkbox, name, then ⋯: one tab stop more per row. */
    expect([...row.querySelectorAll("input, a, button")].map((el) => el.tagName)).toEqual(["INPUT", "A", "BUTTON"]);
    expect(bar()).toBeNull();
    pick("a.md");
    expect(check.checked).toBe(true);
    expect(row.classList.contains("selected")).toBe(true);
    expect(bar()?.getAttribute("role")).toBe("group");
    expect(bar()?.getAttribute("aria-label")).toBe("Selection");
    expect(bar()?.querySelector(".selected-count")?.textContent).toBe("1 selected");
    expect(live()).toBe("1 selected");
    expect([...bar()!.querySelectorAll("button")].map((b) => [b.textContent?.trim(), b.getAttribute("aria-label")])).toEqual([
      ["Move…", "Move the selected item"],
      ["Delete", "Delete the selected item"],
      ["Clear", "Clear the selection"],
    ]);
    pick("docs");
    expect(picked()).toEqual(["docs", "a.md"]);
    expect(bar()?.querySelector(".selected-count")?.textContent).toBe("2 selected");
    expect(live()).toBe("2 selected");
    expect(bar()?.querySelector("button")?.getAttribute("aria-label")).toBe("Move the 2 selected items");
    /* The bar sits between the breadcrumb's place and the list. */
    expect(bar()!.compareDocumentPosition(document.querySelector(".entries")!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    pick("a.md");
    expect(picked()).toEqual(["docs"]);
    expect(row.classList.contains("selected")).toBe(false);
    /* A click on the name still opens it, without touching the selection. */
    expect(document.querySelector('[data-entry="d1"] .name-link input')).toBeNull();
  });

  it("Shift-click sets the range from the anchor to the clicked row, either way, to the clicked box's state; the anchor moves", async () => {
    await mountFive();
    pick("src");
    pick("c.md", true);
    expect(picked()).toEqual(["src", "a.md", "b.zip", "c.md"]);
    /* One change, one announcement. */
    expect(live()).toBe("4 selected");
    /* The anchor is c.md now: unticking a.md with Shift unticks a.md to c.md. */
    pick("a.md", true);
    expect(picked()).toEqual(["src"]);
    expect(live()).toBe("1 selected");
    /* Upwards, from the anchor (a.md) to docs. */
    pick("docs", true);
    expect(picked()).toEqual(["docs", "src", "a.md"]);
    /* A plain click moves the anchor without a range. */
    pick("c.md");
    expect(picked()).toEqual(["docs", "src", "a.md", "c.md"]);
    pick("b.zip", true);
    expect(picked()).toEqual(["docs", "src", "a.md", "b.zip", "c.md"]);
  });

  it("Shift+Space does the same on keydown, and cancels the keyup's click; a Shift press starts no text selection", async () => {
    await mountFive();
    pick("docs");
    const target = box("b.zip");
    const down = new KeyboardEvent("keydown", { key: " ", shiftKey: true, bubbles: true, cancelable: true });
    target.dispatchEvent(down);
    flushSync();
    expect(down.defaultPrevented).toBe(true);
    expect(picked()).toEqual(["docs", "src", "a.md", "b.zip"]);
    const up = new KeyboardEvent("keyup", { key: " ", shiftKey: true, bubbles: true, cancelable: true });
    target.dispatchEvent(up);
    expect(up.defaultPrevented).toBe(true);
    /* Again on the anchor itself: it unticks just that one. */
    target.dispatchEvent(new KeyboardEvent("keydown", { key: " ", shiftKey: true, bubbles: true, cancelable: true }));
    flushSync();
    expect(picked()).toEqual(["docs", "src", "a.md"]);
    /* A plain Space is the browser's own toggle. */
    const plain = new KeyboardEvent("keydown", { key: " ", bubbles: true, cancelable: true });
    target.dispatchEvent(plain);
    expect(plain.defaultPrevented).toBe(false);
    const shiftDown = new MouseEvent("mousedown", { shiftKey: true, bubbles: true, cancelable: true });
    target.closest("label")!.dispatchEvent(shiftDown);
    expect(shiftDown.defaultPrevented).toBe(true);
    const plainDown = new MouseEvent("mousedown", { bubbles: true, cancelable: true });
    target.dispatchEvent(plainDown);
    expect(plainDown.defaultPrevented).toBe(false);
  });

  it("Select all: checked when all are, indeterminate when some are, and clears when all are selected", async () => {
    await mountBrowser();
    expect(document.querySelector(".select-all")?.textContent?.trim()).toBe("Select all");
    expect([selectAll().checked, selectAll().indeterminate]).toEqual([false, false]);
    pick("a.md");
    expect([selectAll().checked, selectAll().indeterminate]).toEqual([false, true]);
    selectAll().click();
    flushSync();
    expect(picked()).toEqual(["docs", "a.md", "b.zip"]);
    expect([selectAll().checked, selectAll().indeterminate]).toEqual([true, false]);
    expect(live()).toBe("3 selected");
    selectAll().click();
    flushSync();
    expect(picked()).toEqual([]);
    expect([selectAll().checked, selectAll().indeterminate]).toEqual([false, false]);
    expect(live()).toBe("Nothing selected");
    expect(bar()).toBeNull();
  });

  it("Clear, and Escape inside the bar, clear it and put focus on Select all", async () => {
    await mountBrowser();
    pick("a.md");
    pick("b.zip");
    const clear = [...bar()!.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Clear")!;
    clear.focus();
    clear.click();
    flushSync();
    expect(picked()).toEqual([]);
    expect(bar()).toBeNull();
    await vi.waitFor(() => expect(document.activeElement).toBe(selectAll()));
    expect(live()).toBe("Nothing selected");
    pick("docs");
    const move = bar()!.querySelector("button")!;
    move.focus();
    key(move, "Escape");
    expect(picked()).toEqual([]);
    await vi.waitFor(() => expect(document.activeElement).toBe(selectAll()));
  });

  it("another folder clears the selection; a refresh prunes it; opening a file keeps it; it is never saved", async () => {
    await mountBrowser();
    pick("a.md");
    pick("b.zip");
    expect(JSON.stringify(history.state)).not.toContain("f1");
    expect(JSON.stringify({ ...localStorage })).not.toContain("f1");
    /* Opening a file and closing it keeps the selection. */
    document.querySelector<HTMLAnchorElement>('[data-entry="f1"] a.name-link')!.click();
    await vi.waitFor(() => expect(document.querySelector(".file-viewer .facts")).not.toBeNull());
    expect(document.querySelector<HTMLElement>(".listing")!.hidden).toBe(true);
    document.querySelector<HTMLButtonElement>(".file-viewer .close")!.click();
    await vi.waitFor(() => expect(document.querySelector(".file-viewer")).toBeNull());
    expect(picked()).toEqual(["a.md", "b.zip"]);
    /* A refresh without b.zip keeps a.md only. */
    on("GET", "/api/projects/p1/folders/root", () => ({
      body: { ...structuredClone(ROOT), entries: structuredClone(ROOT.entries).filter((row) => row.id !== "f2") },
    }));
    await bumpRevision();
    await vi.waitFor(() => expect(names()).toEqual(["docs", "a.md"]));
    expect(picked()).toEqual(["a.md"]);
    expect(bar()?.querySelector(".selected-count")?.textContent).toBe("1 selected");
    /* New rows arrive unselected. */
    on("GET", "/api/projects/p1/folders/root", () => ({ body: structuredClone(ROOT) }));
    await bumpRevision();
    await vi.waitFor(() => expect(names()).toEqual(["docs", "a.md", "b.zip"]));
    expect(picked()).toEqual(["a.md"]);
    /* Another folder clears it, and coming back does not restore it. */
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    expect(bar()).toBeNull();
    button("All files").click();
    await vi.waitFor(() => expect(names()).toEqual(["docs", "a.md", "b.zip"]));
    expect(picked()).toEqual([]);
  });

  it("Delete with one selected asks the row's question; with more, the union's, then drops them and says so", async () => {
    await mountFive();
    const questions: string[] = [];
    let answer = false;
    vi.spyOn(window, "confirm").mockImplementation((question) => {
      questions.push(String(question));
      return answer;
    });
    on("GET", "/api/projects/p1/entries/f1/delete-summary", () => ({
      body: { files: 1, folders: 0, versions: 1, bytes_freed: 2150, chats_keeping: 0 },
    }));
    pick("a.md");
    button("Delete").click();
    await vi.waitFor(() => expect(questions).toEqual(["Delete “a.md” (frees 2.1 KB)? This can't be undone."]));
    expect(calls.some((call) => call.path.endsWith("/entries/delete-summary"))).toBe(false);
    pick("src");
    on("POST", "/api/projects/p1/entries/delete-summary", () => ({
      body: { files: 17, folders: 2, versions: 31, bytes_freed: 12 * 1024 ** 2, chats_keeping: 1, gone: 0 },
    }));
    on("POST", "/api/projects/p1/entries/delete", () => ({ body: { deleted: 1, gone: 1 } }));
    button("Delete").click();
    await vi.waitFor(() => expect(questions).toHaveLength(2));
    expect(questions[1]).toBe(
      "Delete the 2 selected items — 17 files, 2 folders and 31 versions in all (frees 12 MB)? This can't be undone. 1 chat keeps its copy; that space is freed when that chat is deleted.",
    );
    expect(calls.find((call) => call.path.endsWith("/entries/delete-summary"))?.body).toEqual({ ids: ["d5", "f1"] });
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(calls.some((call) => call.path.endsWith("/entries/delete"))).toBe(false);
    expect(picked()).toEqual(["src", "a.md"]);
    answer = true;
    const storageAsks = calls.filter((call) => call.path === "/api/storage").length;
    button("Delete").click();
    await vi.waitFor(() => expect(names()).toEqual(["docs", "b.zip", "c.md"]));
    expect(calls.find((call) => call.path.endsWith("/entries/delete"))?.body).toEqual({ ids: ["d5", "f1"] });
    expect(picked()).toEqual([]);
    expect(bar()).toBeNull();
    expect(document.querySelector(".listing .notice")?.textContent).toBe("Deleted 1 item. 1 was already gone.");
    expect(live()).toBe("Deleted 1 item. 1 was already gone.");
    /* The first row left after the first one deleted. */
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector('[data-entry="f2"] .name-link')));
    await vi.waitFor(() => expect(calls.filter((call) => call.path === "/api/storage").length).toBe(storageAsks + 1));
    /* Nothing left after them: focus falls back to the Files tab (the heading). */
    on("POST", "/api/projects/p1/entries/delete-summary", () => ({
      body: { files: 2, folders: 0, versions: 2, bytes_freed: 0, chats_keeping: 0, gone: 0 },
    }));
    on("POST", "/api/projects/p1/entries/delete", () => ({ body: { deleted: 2, gone: 0 } }));
    pick("b.zip");
    pick("c.md");
    button("Delete").click();
    await vi.waitFor(() => expect(names()).toEqual(["docs"]));
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector(".project h2")));
    expect(document.querySelector(".listing .notice")?.textContent).toBe("Deleted 2 items.");
  });

  it("a failed summary or delete says so and keeps the selection", async () => {
    await mountBrowser();
    pick("a.md");
    pick("b.zip");
    on("POST", "/api/projects/p1/entries/delete-summary", () => ({ status: 500, body: { detail: "boom" } }));
    button("Delete").click();
    await vi.waitFor(() =>
      expect(document.querySelector(".listing > .error")?.textContent).toBe("Could not delete the 2 items: boom."),
    );
    expect(picked()).toEqual(["a.md", "b.zip"]);
    /* The summary answers and the delete itself fails, after the confirm. */
    on("POST", "/api/projects/p1/entries/delete-summary", () => ({
      body: { files: 2, folders: 0, versions: 2, bytes_freed: 0, chats_keeping: 0, gone: 0 },
    }));
    on("POST", "/api/projects/p1/entries/delete", () => ({ status: 500, body: { detail: "boom" } }));
    vi.spyOn(window, "confirm").mockReturnValue(true);
    button("Delete").click();
    await vi.waitFor(() => expect(calls.some((call) => call.path === "/api/projects/p1/entries/delete")).toBe(true));
    await vi.waitFor(() =>
      expect(document.querySelector(".listing > .error")?.textContent).toBe("Could not delete the 2 items: boom."),
    );
    expect(picked()).toEqual(["a.md", "b.zip"]);
    expect(names()).toEqual(["docs", "a.md", "b.zip"]);
  });

  it("while a delete is going the bar's Delete and Move… are aria-disabled, never disabled, and a second press does nothing", async () => {
    await mountBrowser();
    const confirms = vi.spyOn(window, "confirm").mockReturnValue(true);
    pick("a.md");
    pick("b.zip");
    const summary = parked();
    const removal = parked();
    on("POST", "/api/projects/p1/entries/delete-summary", summary.reply);
    on("POST", "/api/projects/p1/entries/delete", removal.reply);
    const [barMove, barDelete] = [...bar()!.querySelectorAll("button")];
    barDelete.focus();
    barDelete.click();
    flushSync();
    expect(barDelete.getAttribute("aria-disabled")).toBe("true");
    expect(barMove.getAttribute("aria-disabled")).toBe("true");
    /* `disabled` would blur the pressed button. */
    expect(barDelete.disabled).toBe(false);
    expect(document.activeElement).toBe(barDelete);
    barDelete.click();
    barMove.click();
    flushSync();
    expect(document.querySelector(".move-picker")).toBeNull();
    summary.settle({ body: { files: 2, folders: 0, versions: 2, bytes_freed: 0, chats_keeping: 0, gone: 0 } });
    const deletes = () => calls.filter((call) => call.path === "/api/projects/p1/entries/delete");
    await vi.waitFor(() => expect(deletes()).toHaveLength(1));
    barDelete.click();
    flushSync();
    removal.settle({ body: { deleted: 2, gone: 0 } });
    await vi.waitFor(() => expect(names()).toEqual(["docs"]));
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(calls.filter((call) => call.path === "/api/projects/p1/entries/delete-summary")).toHaveLength(1);
    expect(deletes()).toHaveLength(1);
    expect(confirms).toHaveBeenCalledTimes(1);
    expect(document.querySelector(".listing .notice")?.textContent).toBe("Deleted 2 items.");
    expect(live()).toBe("Deleted 2 items.");
    /* And they look it, as the viewer's busy buttons do (B&W: theme.test). */
    expect(source).toMatch(/\.selection-bar \[aria-disabled="true"\] \{\s*opacity: 0\.6;\s*cursor: default;/);
  });

  it("the live region empties when the selection changes under it, so the next line is heard though it reads the same", async () => {
    await mountBrowser();
    pick("a.md");
    expect(live()).toBe("1 selected");
    /* Another folder. */
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    expect(live()).toBe("");
    pick("deep");
    expect(live()).toBe("1 selected");
    button("All files").click();
    await vi.waitFor(() => expect(names()).toEqual(["docs", "a.md", "b.zip"]));
    /* A row deleted from its own menu. */
    pick("a.md");
    pick("b.zip");
    expect(live()).toBe("2 selected");
    vi.spyOn(window, "confirm").mockReturnValue(true);
    on("GET", "/api/projects/p1/entries/f1/delete-summary", () => ({
      body: { files: 1, folders: 0, versions: 1, bytes_freed: 2150, chats_keeping: 0 },
    }));
    on("DELETE", "/api/projects/p1/entries/f1", () => ({ status: 204 }));
    openMenu("a.md");
    document.querySelector<HTMLButtonElement>('[data-entry="f1"] .danger-item')!.click();
    await vi.waitFor(() => expect(names()).toEqual(["docs", "b.zip"]));
    expect(live()).toBe("");
    pick("docs");
    expect(live()).toBe("2 selected");
    /* A move starts afresh: its notice may read as the last one did. */
    openMenu("docs");
    button("Move to…").click();
    await vi.waitFor(() => expect(document.querySelector(".move-picker")).not.toBeNull());
    expect(live()).toBe("");
  });

  it("the row menu's Move to… acts on its own row, whatever is selected; Cancel and Escape go back to what opened it", async () => {
    await mountBrowser();
    pick("a.md");
    pick("b.zip");
    const toggle = document.querySelector<HTMLButtonElement>('button[aria-label="Actions for docs"]')!;
    openMenu("docs");
    button("Move to…").click();
    await vi.waitFor(() => expect(document.querySelector(".move-picker .tree")).not.toBeNull());
    expect(document.querySelector(".move-picker .picker-heading")?.textContent).toBe("Move “docs”");
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector(".picker-heading")));
    /* In place of the list, which stays mounted and hidden; one breadcrumb on screen. */
    expect(document.querySelector<HTMLElement>(".listing")!.hidden).toBe(true);
    expect(document.querySelector(".move-picker")?.closest("dialog")).toBeNull();
    expect(document.querySelector('.move-picker [aria-label="Actions for docs"]')).toBeNull();
    /* The picker's own tree, not the list's rows: the folder being moved can't be chosen. */
    const docsRow = [...document.querySelectorAll(".move-picker .tree label")].find((label) => label.querySelector(".name")?.textContent === "docs");
    expect(docsRow?.textContent?.replace(/\s+/g, " ").trim()).toBe("docs — being moved");
    expect(docsRow?.querySelector<HTMLInputElement>('input[type="radio"]')?.disabled).toBe(true);
    button("Cancel").click();
    await vi.waitFor(() => expect(document.querySelector(".move-picker")).toBeNull());
    expect(document.querySelector<HTMLElement>(".listing")!.hidden).toBe(false);
    await vi.waitFor(() => expect(document.activeElement).toBe(toggle));
    expect(picked()).toEqual(["a.md", "b.zip"]);
    /* From the bar: the selection, and Escape returns to Move…. */
    const barMove = bar()!.querySelector("button")!;
    barMove.click();
    await vi.waitFor(() => expect(document.querySelector(".move-picker .tree")).not.toBeNull());
    expect(document.querySelector(".move-picker .picker-heading")?.textContent).toBe("Move 2 items");
    key(document.querySelector(".move-picker .picker-heading")!, "Escape");
    await vi.waitFor(() => expect(document.querySelector(".move-picker")).toBeNull());
    await vi.waitFor(() => expect(document.activeElement).toBe(barMove));
    expect(moves()).toEqual([]);
  });

  it("after a move: the list refreshes, the selection clears, the notice says where, and focus moves as after a delete", async () => {
    await mountFive();
    pick("a.md");
    pick("b.zip");
    bar()!.querySelector("button")!.click();
    await vi.waitFor(() => expect(document.querySelector(".move-picker .tree")).not.toBeNull());
    destination("docs");
    await vi.waitFor(() => expect(document.querySelector("#move-destination")?.textContent?.trim()).toBe("To All files › docs"));
    const answered = parked();
    on("POST", "/api/projects/p1/entries/move", answered.reply);
    button("Move here").click();
    await vi.waitFor(() => expect(moves()).toHaveLength(1));
    expect(moves()[0].body).toStrictEqual({ ids: ["f1", "f2"], to: "d1" });
    on("GET", "/api/projects/p1/folders/root", () => ({
      body: { ...structuredClone(FIVE), entries: structuredClone(FIVE.entries).filter((row) => !["f1", "f2"].includes(row.id)) },
    }));
    answered.settle({ body: { moved: 2, merged: 0, unchanged: 0, gone: 0, kept_both: 1, skipped: 0 } });
    await vi.waitFor(() => expect(document.querySelector(".move-picker")).toBeNull());
    expect(names()).toEqual(["docs", "src", "c.md"]);
    expect(picked()).toEqual([]);
    expect(document.querySelector(".listing .notice")?.textContent).toBe("Moved 2 items to All files › docs. 1 kept both.");
    expect(live()).toBe("Moved 2 items to All files › docs. 1 kept both.");
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector('[data-entry="f3"] .name-link')));
    /* Everything skipped: nothing went, focus on the item; a row's own
     * Move to… drops just that row from the selection. */
    pick("docs");
    pick("c.md");
    openMenu("c.md");
    button("Move to…").click();
    await vi.waitFor(() => expect(document.querySelector(".move-picker .tree")).not.toBeNull());
    destination("src");
    await vi.waitFor(() => expect(document.querySelector("#move-destination")?.textContent?.trim()).toBe("To All files › src"));
    on("POST", "/api/projects/p1/entries/move", () => ({
      body: { moved: 0, merged: 0, unchanged: 0, gone: 0, kept_both: 0, skipped: 1 },
    }));
    button("Move here").click();
    await vi.waitFor(() => expect(document.querySelector(".move-picker")).toBeNull());
    expect(document.querySelector(".listing .notice")?.textContent).toBe("Nothing was moved.");
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector('[data-entry="f3"] .name-link')));
    expect(picked()).toEqual(["docs"]);
  });

  it("a refresh an upload's overtook is asked again: focus lands on a row of the fresh list, never one that moved", async () => {
    await mountFive();
    pick("a.md");
    pick("b.zip");
    bar()!.querySelector("button")!.click();
    await vi.waitFor(() => expect(document.querySelector(".move-picker .tree")).not.toBeNull());
    destination("docs");
    await vi.waitFor(() => expect(document.querySelector("#move-destination")?.textContent?.trim()).toBe("To All files › docs"));
    const after = { ...structuredClone(FIVE), entries: structuredClone(FIVE.entries).filter((row) => !["f1", "f2"].includes(row.id)) };
    const theMove = parked();
    const theUpload = parked();
    const held = [theMove.reply, theUpload.reply];
    on("GET", "/api/projects/p1/folders/root", () => held.shift()?.() ?? { body: structuredClone(after) });
    on("POST", "/api/projects/p1/entries/move", () => ({
      body: { moved: 2, merged: 0, unchanged: 0, gone: 0, kept_both: 0, skipped: 0 },
    }));
    const lists = () => calls.filter((call) => call.path === "/api/projects/p1/folders/root").length;
    const before = lists();
    button("Move here").click();
    await vi.waitFor(() => expect(lists()).toBe(before + 1));
    await bumpRevision();
    await vi.waitFor(() => expect(lists()).toBe(before + 2));
    theMove.settle({ body: structuredClone(after) });
    await vi.waitFor(() => expect(document.querySelector(".move-picker")).toBeNull());
    expect(names()).toEqual(["docs", "src", "c.md"]);
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector('[data-entry="f3"] .name-link')));
    theUpload.settle({ body: structuredClone(after) });
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(document.activeElement).toBe(document.querySelector('[data-entry="f3"] .name-link'));
  });

  it("a move whose refresh fails says so with Retry, and focus goes to the heading, not a row that may have moved", async () => {
    await mountBrowser();
    openMenu("a.md");
    button("Move to…").click();
    await vi.waitFor(() => expect(document.querySelector(".move-picker .tree")).not.toBeNull());
    destination("docs");
    await vi.waitFor(() => expect(document.querySelector("#move-destination")?.textContent?.trim()).toBe("To All files › docs"));
    on("GET", "/api/projects/p1/folders/root", () => ({ status: 500, body: { detail: "boom" } }));
    on("POST", "/api/projects/p1/entries/move", () => ({
      body: { moved: 1, merged: 0, unchanged: 0, gone: 0, kept_both: 0, skipped: 0 },
    }));
    button("Move here").click();
    await vi.waitFor(() => expect(document.querySelector(".move-picker")).toBeNull());
    expect(document.querySelector(".list-error .error")?.textContent).toBe("Could not load this folder: boom.");
    expect(document.querySelector(".listing .notice")?.textContent).toBe("Moved “a.md” to All files › docs.");
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector(".project h2")));
  });

  it("a file opening (Back or Forward to it) closes the picker, and it stays closed when the file does", async () => {
    await mountBrowser();
    openMenu("a.md");
    button("Move to…").click();
    await vi.waitFor(() => expect(document.querySelector(".move-picker .tree")).not.toBeNull());
    history.pushState({}, "", "/p/p1/files/f1");
    window.dispatchEvent(new PopStateEvent("popstate"));
    await vi.waitFor(() => expect(document.querySelector(".file-viewer")).not.toBeNull());
    expect(document.querySelector(".move-picker")).toBeNull();
    history.back();
    await vi.waitFor(() => expect(location.pathname).toBe("/p/p1"));
    await vi.waitFor(() => expect(document.querySelector(".file-viewer")).toBeNull());
    expect(document.querySelector(".move-picker")).toBeNull();
    expect(document.querySelector<HTMLElement>(".listing")!.hidden).toBe(false);
  });

  it("rows keep a scroll margin of the sticky bar's height, wrapped or not, and the row whose tick brings the bar is scrolled clear of it", async () => {
    let height = 42;
    vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(function (this: HTMLElement) {
      return this.classList.contains("selection-bar") ? height : 0;
    });
    /* The observer's callback, while it watches the bar. */
    let resized: (() => void) | null = null;
    vi.stubGlobal(
      "ResizeObserver",
      class {
        callback: () => void;
        constructor(callback: () => void) {
          this.callback = callback;
        }
        observe(element: Element): void {
          if (element.classList.contains("selection-bar")) resized = this.callback;
        }
        disconnect(): void {
          resized = null;
        }
      },
    );
    /* What the list says when a row is scrolled to (jsdom has no scrollIntoView). */
    const scrolled: Array<[string | undefined, boolean, string, ScrollIntoViewOptions | undefined]> = [];
    Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
      configurable: true,
      value(this: HTMLElement, options?: ScrollIntoViewOptions) {
        const list = this.closest<HTMLElement>(".entries")!;
        scrolled.push([this.dataset.entry, list.classList.contains("under-bar"), list.style.getPropertyValue("--bar-h"), options]);
      },
    });
    try {
      await mountBrowser();
      const list = document.querySelector<HTMLElement>(".entries")!;
      expect(list.classList.contains("under-bar")).toBe(false);
      pick("a.md");
      await vi.waitFor(() => expect(scrolled).toHaveLength(1));
      /* The margin is in place when the row is scrolled to. */
      expect(scrolled[0]).toEqual(["f1", true, "42px", { block: "nearest" }]);
      /* The bar was there already: no scroll. */
      pick("b.zip");
      await new Promise((resolve) => setTimeout(resolve, 10));
      expect(scrolled).toHaveLength(1);
      /* The bar wraps on a narrow panel. */
      height = 84;
      resized!();
      flushSync();
      expect(list.style.getPropertyValue("--bar-h")).toBe("84px");
      bar()!.querySelectorAll("button")[2].click();
      flushSync();
      expect(bar()).toBeNull();
      expect(list.classList.contains("under-bar")).toBe(false);
      expect(resized).toBeNull();
      /* Select all is above the bar: nothing to scroll clear. */
      selectAll().click();
      flushSync();
      await new Promise((resolve) => setTimeout(resolve, 10));
      expect(scrolled).toHaveLength(1);
    } finally {
      delete (HTMLElement.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
    const style = source.slice(source.indexOf("<style>"));
    expect(style).toMatch(
      /\.under-bar \.entry,\s*\.under-bar \.entry :is\(input, a, button\) \{\s*scroll-margin-top: calc\(var\(--bar-h\) \+ 0\.5rem\);/,
    );
  });

  it("while the picker is open, file drops are off, and an upload landing re-lists its folder", async () => {
    await mountBrowser();
    openMenu("a.md");
    button("Move to…").click();
    await vi.waitFor(() => expect(document.querySelector(".move-picker .tree")).not.toBeNull());
    const over = new Event("dragover", { bubbles: true, cancelable: true });
    Object.defineProperty(over, "dataTransfer", { value: { types: ["Files"], dropEffect: "none" } });
    document.querySelector(".move-picker")!.dispatchEvent(over);
    flushSync();
    expect(over.defaultPrevented).toBe(false);
    expect(document.querySelector(".drop-overlay")).toBeNull();
    const lists = () => calls.filter((call) => call.path === "/api/projects/p1/folders/root").length;
    const trees = () => calls.filter((call) => call.method === "GET" && call.path === "/api/projects/p1/folders").length;
    const before = [lists(), trees()];
    await bumpRevision();
    /* The picker's tree and the hidden list behind it. */
    await vi.waitFor(() => expect([lists(), trees()]).toEqual([before[0] + 1, before[1] + 1]));
  });
});

describe("the marks: rows a chat changed since you last looked", () => {
  const MARKED: FolderListing = {
    ...ROOT,
    entries: [{ ...folderEntry("d1", "docs"), changed_unseen: true }, { ...fileEntry("f1", "a.md"), changed_unseen: true }, ROOT.entries[2]],
  };
  const lists = () => calls.filter((call) => call.method === "GET" && call.path === "/api/projects/p1/folders/root");
  const seen = () => calls.filter((call) => call.path === "/api/projects/p1/files-seen");
  const marked = () =>
    [...document.querySelectorAll<HTMLElement>(".entry")].filter((row) => row.querySelector(".changed-mark") !== null).map((row) => row.dataset.entry);

  async function mountShown(props: { shown: boolean }): Promise<void> {
    component = mount(FileBrowserHost, { target: document.body, props: reactive({ projectId: "p1", log, ...props }) as never });
    await vi.waitFor(() => expect(document.querySelector(".entries, .empty")).not.toBeNull());
  }

  it("a file and a folder a chat changed carry a dot and words for a screen reader; others none", async () => {
    on("GET", "/api/projects/p1/folders/root", () => ({ body: structuredClone(MARKED) }));
    await mountBrowser();
    expect(marked()).toEqual(["d1", "f1"]);
    expect(document.querySelector('[data-entry="f1"] .name-link')?.textContent).toBe("a.md, changed by a chat since you last looked");
    expect(document.querySelector('[data-entry="d1"] .name-link')?.textContent).toBe(
      "docs, something in it changed by a chat since you last looked",
    );
    expect(document.querySelector(".changed-mark")?.getAttribute("aria-hidden")).toBe("true");
    expect(document.querySelector('[data-entry="f2"] .sr-only')).toBeNull();
  });

  it("the listing lands first, then the tab is marked seen, once, with an empty body", async () => {
    const held = parked();
    on("GET", "/api/projects/p1/folders/root", held.reply);
    component = mount(FileBrowserHost, { target: document.body, props: { projectId: "p1", log } });
    await vi.waitFor(() => expect(lists()).toHaveLength(1));
    /* Nothing is marked seen while the listing is still on its way. */
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(seen()).toHaveLength(0);
    held.settle({ body: structuredClone(MARKED) });
    await vi.waitFor(() => expect(seen()).toHaveLength(1));
    expect(seen()[0]).toMatchObject({ method: "PUT", body: {} });
    expect(calls.indexOf(seen()[0])).toBeGreaterThan(calls.indexOf(lists()[0]));
    /* The listing that showed the marks is drawn. */
    expect(marked()).toEqual(["d1", "f1"]);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(seen()).toHaveLength(1);
  });

  it("a tab in the background marks nothing; coming back lists afresh and marks then", async () => {
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "hidden" });
    try {
      on("GET", "/api/projects/p1/folders/root", () => ({ body: structuredClone(MARKED) }));
      await mountBrowser();
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(seen()).toHaveLength(0);
      expect(marked()).toEqual(["d1", "f1"]);
      Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "visible" });
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.waitFor(() => expect(seen()).toHaveLength(1));
      expect(lists()).toHaveLength(2);
      expect(calls.indexOf(seen()[0])).toBeGreaterThan(calls.indexOf(lists()[1]));
    } finally {
      delete (document as unknown as { visibilityState?: unknown }).visibilityState;
    }
  });

  /* The stamp the seen mark replaced, and a path that lists against it. */
  const PREVIOUS = "2026-09-30T00:00:00.000000+00:00";
  const since = (path: string, stamp = PREVIOUS) => `${path}?since=${encodeURIComponent(stamp)}`;
  const DOCS_MARKED: FolderListing = { ...DOCS, entries: [{ ...folderEntry("d2", "deep", 0), changed_unseen: true }] };
  const folderGets = () => calls.filter((call) => call.method === "GET" && call.path.startsWith("/api/projects/p1/folders/"));

  it("a folder opened after the seen mark is listed against the stamp it replaced, so its marks still lead to the file", async () => {
    on("GET", "/api/projects/p1/folders/root", () => ({ body: structuredClone(MARKED) }));
    on("PUT", "/api/projects/p1/files-seen", () => ({ body: { files_seen_at: WHEN, previous: PREVIOUS } }));
    /* The server has them seen now: listed against its own stamp, none. */
    on("GET", since("/api/projects/p1/folders/d1"), () => ({ body: structuredClone(DOCS_MARKED) }));
    on("GET", since("/api/projects/p1/folders/root"), () => ({ body: structuredClone(MARKED) }));
    await mountBrowser();
    await vi.waitFor(() => expect(seen()).toHaveLength(1));
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    expect(marked()).toEqual(["d2"]);
    button("All files").click();
    await vi.waitFor(() => expect(names()).toEqual(["docs", "a.md", "b.zip"]));
    expect(marked()).toEqual(["d1", "f1"]);
    expect(folderGets().map((call) => call.path)).toEqual([
      "/api/projects/p1/folders/root",
      since("/api/projects/p1/folders/d1"),
      since("/api/projects/p1/folders/root"),
    ]);
    expect(seen()).toHaveLength(1);
  });

  it("the seen mark's own refresh keeps the marks; a refetch's new mark joins them; a change taken back loses its mark", async () => {
    on("GET", "/api/projects/p1/folders/root", () => ({ body: structuredClone(MARKED) }));
    on("PUT", "/api/projects/p1/files-seen", () => ({ body: { files_seen_at: WHEN, previous: PREVIOUS } }));
    on("GET", since("/api/projects/p1/folders/root"), () => ({ body: structuredClone(MARKED) }));
    await mountBrowser();
    await vi.waitFor(() => expect(seen()).toHaveLength(1));
    const asked = () => calls.filter((call) => call.path === since("/api/projects/p1/folders/root")).length;
    filesChanged("p1");
    await vi.waitFor(() => expect(asked()).toBe(1));
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(marked()).toEqual(["d1", "f1"]);
    on("GET", since("/api/projects/p1/folders/root"), () => ({
      body: structuredClone({ ...MARKED, entries: [MARKED.entries[0], MARKED.entries[1], { ...ROOT.entries[2], changed_unseen: true }] }),
    }));
    filesChanged("p1");
    await vi.waitFor(() => expect(marked()).toEqual(["d1", "f1", "f2"]));
    /* a.md's change was taken back (Stop, Undo, an end that removes the reply). */
    on("GET", since("/api/projects/p1/folders/root"), () => ({
      body: structuredClone({ ...ROOT, entries: [MARKED.entries[0], ROOT.entries[1], ROOT.entries[2]] }),
    }));
    filesChanged("p1");
    await vi.waitFor(() => expect(marked()).toEqual(["d1"]));
    expect(document.querySelector('[data-entry="f1"] .name-link')?.textContent).toBe("a.md");
    expect(seen()).toHaveLength(1);
  });

  it("the seen mark records up to what the visit's listing covered: its seen_upto, null included; none from an older server", async () => {
    for (const [upto, body] of [
      ["2026-09-29T00:00:00.000000+00:00", { seen_upto: "2026-09-29T00:00:00.000000+00:00" }],
      [null, { seen_upto: null }],
      [undefined, {}],
    ] as Array<[string | null | undefined, unknown]>) {
      calls = [];
      on("GET", "/api/projects/p1/folders/root", () => ({
        body: { ...structuredClone(MARKED), ...(upto === undefined ? {} : { seen_upto: upto }) },
      }));
      await mountBrowser();
      await vi.waitFor(() => expect(seen()).toHaveLength(1));
      expect(seen()[0].body).toEqual(body);
      unmount(component!);
      component = null;
      document.body.innerHTML = "";
    }
  });

  it("a listing asked while the seen mark is on its way waits for the stamp, then carries it", async () => {
    const held = parked();
    on("GET", "/api/projects/p1/folders/root", () => ({ body: structuredClone(MARKED) }));
    on("PUT", "/api/projects/p1/files-seen", held.reply);
    on("GET", since("/api/projects/p1/folders/d1"), () => ({ body: structuredClone(DOCS_MARKED) }));
    await mountBrowser();
    await vi.waitFor(() => expect(seen()).toHaveLength(1));
    document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(folderGets()).toHaveLength(1);
    held.settle({ body: { files_seen_at: WHEN, previous: PREVIOUS } });
    await vi.waitFor(() => expect(names()).toEqual(["deep"]));
    expect(folderGets().map((call) => call.path)).toEqual(["/api/projects/p1/folders/root", since("/api/projects/p1/folders/d1")]);
    expect(marked()).toEqual(["d2"]);
  });

  it("never looked before (no stamp replaced): later listings count every change; no word (an older server's answer, a failed seen mark): they go without a stamp", async () => {
    const NEVER = since("/api/projects/p1/folders/d1", "1970-01-01T00:00:00+00:00");
    for (const [reply, later] of [
      [{ body: { files_seen_at: WHEN, previous: null } }, NEVER],
      [{ body: { files_seen_at: WHEN } }, "/api/projects/p1/folders/d1"],
      [{ status: 500, body: { detail: "boom" } }, "/api/projects/p1/folders/d1"],
    ] as const) {
      calls = [];
      on("PUT", "/api/projects/p1/files-seen", () => reply);
      on("GET", NEVER, () => ({ body: structuredClone(DOCS_MARKED) }));
      await mountBrowser();
      await vi.waitFor(() => expect(seen()).toHaveLength(1));
      document.querySelector<HTMLButtonElement>('[data-entry="d1"] .name-link')!.click();
      await vi.waitFor(() => expect(names()).toEqual(["deep"]));
      expect(folderGets().map((call) => call.path)).toEqual(["/api/projects/p1/folders/root", later]);
      unmount(component!);
      component = null;
      document.body.innerHTML = "";
      history.replaceState({ from: "/p" }, "", "/p/p1");
    }
  });

  it("hidden, nothing is marked seen; shown, it lists afresh and then marks it seen; the next visit's listing has them cleared", async () => {
    on("GET", "/api/projects/p1/folders/root", () => ({ body: structuredClone(MARKED) }));
    const props = reactive({ projectId: "p1", log, shown: false });
    component = mount(FileBrowserHost, { target: document.body, props: props as never });
    await vi.waitFor(() => expect(document.querySelector(".entries")).not.toBeNull());
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(seen()).toHaveLength(0);
    const before = lists().length;
    props.shown = true;
    flushSync();
    await vi.waitFor(() => expect(seen()).toHaveLength(1));
    expect(lists().length).toBe(before + 1);
    expect(calls.indexOf(seen()[0])).toBeGreaterThan(calls.indexOf(lists()[before]));
    expect(marked()).toEqual(["d1", "f1"]);
    /* The server has them seen now: the next visit shows none, its own
     * listing asked without a stamp, its later ones with the new one. */
    on("GET", "/api/projects/p1/folders/root", () => ({ body: structuredClone(ROOT) }));
    on("PUT", "/api/projects/p1/files-seen", () => ({ body: { files_seen_at: "2026-10-02T00:00:00Z", previous: WHEN } }));
    props.shown = false;
    flushSync();
    props.shown = true;
    flushSync();
    await vi.waitFor(() => expect(seen()).toHaveLength(2));
    expect(marked()).toEqual([]);
    expect(calls.indexOf(seen()[1])).toBeGreaterThan(calls.indexOf(lists()[lists().length - 1]));
    on("GET", since("/api/projects/p1/folders/root", WHEN), () => ({ body: structuredClone(ROOT) }));
    filesChanged("p1");
    await vi.waitFor(() => expect(calls.some((call) => call.path === since("/api/projects/p1/folders/root", WHEN))).toBe(true));
  });

  it("a visit that ends before its listing lands marks nothing seen", async () => {
    const held = parked();
    on("GET", "/api/projects/p1/folders/root", held.reply);
    const props = reactive({ projectId: "p1", log, shown: true });
    component = mount(FileBrowserHost, { target: document.body, props: props as never });
    await vi.waitFor(() => expect(lists()).toHaveLength(1));
    props.shown = false;
    flushSync();
    held.settle({ body: structuredClone(MARKED) });
    await vi.waitFor(() => expect(document.querySelector(".entries")).not.toBeNull());
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(seen()).toHaveLength(0);
  });

  it("a failed seen mark is quiet: the marks stay, nothing is said", async () => {
    on("GET", "/api/projects/p1/folders/root", () => ({ body: structuredClone(MARKED) }));
    on("PUT", "/api/projects/p1/files-seen", () => ({ status: 500, body: { detail: "boom" } }));
    await mountShown({ shown: true });
    await vi.waitFor(() => expect(seen()).toHaveLength(1));
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(marked()).toEqual(["d1", "f1"]);
    expect(document.querySelector(".file-browser .error, [role='alert']")).toBeNull();
  });

  it("an older server's rows (no field) carry no mark (control)", async () => {
    await mountBrowser();
    expect(marked()).toEqual([]);
  });
});
