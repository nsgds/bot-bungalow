/* The move picker against a scripted fetch: every folder of the project
 * as one fully expanded tree under All files (one GET, built from
 * `parent_id`, siblings in the server's order), a native radio group whose
 * checked row is the destination — All files at first, wherever the items
 * are — with the folder they are in bold and tagged, and a folder being
 * moved disabled with all it holds; no breadcrumb. Move here refused at
 * the items' own folder, Moving… taking no second press, a 422 or a
 * vanished destination said inline and the tree refetched; New folder in
 * the chosen folder, then chosen (and its 409); a change of revision
 * refetching the tree (not while a clash is asked), a chosen folder gone
 * falling back to All files with a notice; Cancel and Escape. On a 409 the
 * strip asks one clash at a time with no Replace anywhere, Merge only for
 * a folder meeting a folder, "Do the same" per kind with its hint,
 * answering the clashes listed (a standing choice only for what of a kind
 * is left past them) so a name a merge finds later is still asked, a
 * merge's next 409 with its own lead line, and the rest of a kind at once
 * past the answer cap; every send carries the answers and the standing
 * choices, and the strip's Cancel sends nothing. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type {
  Entry,
  FileEntry,
  FolderEntry,
  MoveConflict,
  MoveConflictKind,
  MoveCounts,
  MoveResult,
  PathStep,
  ProjectFolder,
} from "./api";
import MovePickerHost, { bump } from "./MovePickerHost.test.svelte";
import source from "./MovePicker.svelte?raw";
import { relativeTime } from "./time";

interface Call {
  method: string;
  path: string;
  body: unknown;
}
type Reply = { status?: number; body?: unknown };

let calls: Call[] = [];
let handlers: Array<{ method: string; path: string; reply: (body: unknown) => Reply | Promise<Reply> }> = [];
let component: Record<string, unknown> | null = null;
let onmoved = vi.fn();
let oncancel = vi.fn();

function on(method: string, path: string, reply: (body: unknown) => Reply | Promise<Reply>): void {
  handlers.unshift({ method, path, reply });
}

const WHEN = "2026-09-20T00:00:00Z";
const MOVE = "/api/projects/p1/entries/move";
const FOLDERS = "/api/projects/p1/folders";

function fileEntry(id: string, name: string): FileEntry {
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
    },
  };
}

function folderEntry(id: string, name: string): FolderEntry {
  return { id, kind: "folder", name, parent_id: null, created_at: WHEN, updated_at: WHEN, child_count: 1 };
}

function folder(id: string, name: string, parent_id: string | null = null): ProjectFolder {
  return { id, name, parent_id };
}

const NOTES = folderEntry("d3", "notes");
const B = fileEntry("f2", "b.md");
const C = fileEntry("f3", "c.md");

/* As the server sends them: every row by name, children before a parent
 * when their names sort first. */
const TREE: ProjectFolder[] = [
  folder("d4", "deep", "d1"),
  folder("d1", "docs"),
  folder("d6", "inner", "d3"),
  folder("d7", "leaf", "d6"),
  folder("d3", "notes"),
  folder("d2", "src"),
];
const TO_DOCS: PathStep[] = [{ id: "d1", name: "docs" }];

function conflict(id: string, clash: MoveConflictKind, name: string, path: PathStep[] = TO_DOCS): MoveConflict {
  const movedFolder = clash === "dir" || clash === "merge";
  const metFolder = clash === "folder" || clash === "merge";
  return {
    id,
    clash,
    source: movedFolder ? folderEntry(id, name) : fileEntry(id, name),
    existing: metFolder ? folderEntry(`x-${id}`, name) : fileEntry(`x-${id}`, name),
    path,
  };
}

function clashes(list: MoveConflict[], counts?: Partial<MoveCounts>): Reply {
  const counted: MoveCounts = { file: 0, folder: 0, dir: 0, merge: 0 };
  for (const item of list) counted[item.clash] += 1;
  return {
    status: 409,
    body: {
      detail: {
        error: "move_conflicts",
        message: "Some names are already taken there.",
        conflicts: list,
        counts: { ...counted, ...counts },
      },
    },
  };
}

function result(extra: Partial<MoveResult> = {}): MoveResult {
  return { moved: 0, merged: 0, unchanged: 0, gone: 0, kept_both: 0, skipped: 0, ...extra };
}

function serve(list: ProjectFolder[]): void {
  on("GET", FOLDERS, () => ({ body: { folders: structuredClone(list) } }));
}

beforeEach(() => {
  calls = [];
  handlers = [];
  onmoved = vi.fn();
  oncancel = vi.fn();
  serve(TREE);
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
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  await new Promise((resolve) => setTimeout(resolve, 10));
});

async function open(
  items: Entry[] = [NOTES, B],
  from: { id: string | null; path: PathStep[] } = { id: null, path: [] },
  batchMax = 500,
): Promise<void> {
  component = mount(MovePickerHost, {
    target: document.body,
    props: { projectId: "p1", items, from, batchMax, onmoved, oncancel },
  });
  await vi.waitFor(() => expect(document.querySelector(".tree")).not.toBeNull());
}

const $ = <T extends Element = HTMLElement>(selector: string) => document.querySelector<T>(selector);
const text = (selector: string) => $(selector)?.textContent?.replace(/\s+/g, " ").trim();
const squash = (element: Element | null | undefined) => element?.textContent?.replace(/\s+/g, " ").trim() ?? "";

function button(label: string): HTMLButtonElement {
  const found = [...document.querySelectorAll<HTMLButtonElement>("button")].find(
    (b) => b.textContent?.replace(/\s+/g, " ").trim() === label || b.getAttribute("aria-label") === label,
  );
  if (found === undefined) throw new Error(`no button ${label}`);
  return found;
}

function labels(selector: string): string[] {
  return [...document.querySelectorAll(`${selector} button`)].map((b) => b.textContent?.replace(/\s+/g, " ").trim() ?? "");
}

/* The tree's rows top to bottom: each label's text and its depth (All
 * files 0), read from the nesting of the lists. */
function rows(): Array<[string, number]> {
  return [...document.querySelectorAll<HTMLLabelElement>(".tree label")].map((label) => {
    let depth = -1;
    for (let at = label.parentElement; at !== null; at = at.parentElement) if (at.tagName === "UL") depth += 1;
    return [squash(label), depth];
  });
}

function row(name: string): HTMLLabelElement {
  const found = [...document.querySelectorAll<HTMLLabelElement>(".tree label")].find(
    (label) => label.querySelector(".name")?.textContent === name,
  );
  if (found === undefined) throw new Error(`no row ${name}`);
  return found;
}

const radio = (name: string) => row(name).querySelector<HTMLInputElement>('input[type="radio"]')!;
const radios = () => [...document.querySelectorAll<HTMLInputElement>('.tree input[type="radio"]')];
const chosen = () => radios().filter((input) => input.checked).map((input) => input.closest("label")!.querySelector(".name")!.textContent);

function choose(name: string): void {
  radio(name).click();
  flushSync();
}

function key(element: Element, name: string, type: "keydown" | "keyup" = "keydown"): void {
  element.dispatchEvent(new KeyboardEvent(type, { key: name, bubbles: true, cancelable: true }));
  flushSync();
}

function type(input: HTMLInputElement, value: string): void {
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

function parked(): { reply: () => Promise<Reply>; settle: (reply: Reply) => void } {
  let settle: (reply: Reply) => void = () => {};
  const promise = new Promise<Reply>((resolve) => (settle = resolve));
  return { reply: () => promise, settle };
}

const moves = () => calls.filter((call) => call.method === "POST" && call.path === MOVE);
const lists = () => calls.filter((call) => call.method === "GET" && call.path === FOLDERS).length;

/* Chooses docs and presses Move here. */
async function moveIntoDocs(): Promise<void> {
  choose("docs");
  await vi.waitFor(() => expect(text("#move-destination")).toBe("To All files › docs"));
  button("Move here").click();
}

describe("MovePicker: the folder tree", () => {
  it("keeps Move here in reach under a long tree: the action row is pinned, a focused row scrolled clear of it", async () => {
    const scrolled: Array<[string, unknown]> = [];
    Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
      configurable: true,
      value(this: HTMLElement, options: unknown) {
        scrolled.push([this.textContent?.trim() ?? "", options]);
      },
    });
    try {
      await open();
      expect($(".pick-actions")?.textContent).toContain("Move here");
      const style = source.slice(source.indexOf("<style>"));
      expect(style).toMatch(/\.pick-actions \{[^}]*position: sticky;[^}]*bottom: 0;[^}]*background: var\(--bg\);/);
      expect(style).toMatch(/\.node \{[^}]*scroll-margin-bottom: calc\(var\(--actions-h, 0px\) \+ 0\.5rem\);/);
      expect($<HTMLElement>(".move-picker")!.style.getPropertyValue("--actions-h")).toMatch(/^\d+px$/);
      /* The radio that takes focus is too small to bring its row into view:
       * its whole row (the label, which keeps the margin) is scrolled to. */
        /* Focus alone (a click, the window coming back) scrolls nothing. */
      radio("docs").focus();
      expect(scrolled).toEqual([]);
      key(radio("docs"), "ArrowDown", "keyup");
      expect(scrolled.at(-1)).toEqual([row("docs").textContent!.trim(), { block: "nearest" }]);
      key(radio("docs"), "Tab", "keyup");
      expect(scrolled).toHaveLength(2);
      key(radio("docs"), "a", "keyup");
      expect(scrolled).toHaveLength(2);
    } finally {
      delete (HTMLElement.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it("the pinned row holds New folder's form and a refusal, so neither opens off-screen or under it", async () => {
    await open([fileEntry("f5", "in.md")]);
    button("New folder").click();
    await vi.waitFor(() => expect($(".pick-actions .new-folder input")).not.toBeNull());
    expect(document.activeElement).toBe($(".pick-actions .new-folder input"));
    key($(".new-folder input")!, "Escape");
    choose("docs");
    on("POST", "/api/projects/p1/entries/move", () => ({ status: 422, body: { detail: { error: "too_deep", message: "Folders can be nested at most 16 deep." } } }));
    button("Move here").click();
    await vi.waitFor(() => expect(text(".pick-actions .error")).toBe("Folders can be nested at most 16 deep."));
    /* Measured at 360px: without it the one-line "In …" widened the page. */
    expect(source).toMatch(/\.pick-actions > :is\(\.new-folder, \.error\) \{[^}]*min-width: 0;/);
  });

  it("the pinned row shows the destination's last two steps; Move here's description keeps the whole path", async () => {
    await open([fileEntry("f5", "in.md")]);
    choose("leaf");
    expect(text("#move-destination")).toBe("To All files › notes › inner › leaf");
    expect(text(".pick-actions .destination")).toBe("To … › inner › leaf");
    expect($(".pick-actions .destination")?.getAttribute("aria-hidden")).toBe("true");
    expect(button("Move here").getAttribute("aria-describedby")).toBe("move-destination");
    choose("deep");
    expect(text(".pick-actions .destination")).toBe("To All files › docs › deep");
    /* One line: the steps before give up their width first, the name last. */
    const style = source.slice(source.indexOf("<style>"));
    expect(style).toMatch(/\.destination \{[^}]*display: flex;[^}]*white-space: nowrap;/);
    expect(style).toMatch(/\.destination \.before \{\s*flex: 0 100000 auto;/);
    expect($(".pick-actions .destination .leaf")?.textContent).toBe("deep");
  });

  it("opens with its heading focused and every folder at once, fully expanded under All files; no breadcrumb", async () => {
    await open();
    expect(text(".picker-heading")).toBe("Move 2 items");
    expect(document.activeElement).toBe($(".picker-heading"));
    expect($(".move-picker")?.closest("dialog")).toBeNull();
    /* One request, for the folders alone. */
    expect(calls.map((call) => [call.method, call.path])).toEqual([["GET", FOLDERS]]);
    expect(rows()).toEqual([
      ["All files current folder", 0],
      ["docs", 1],
      ["deep", 2],
      ["notes — being moved", 1],
      ["inner", 2],
      ["leaf", 3],
      ["src", 1],
    ]);
    /* Nested lists: a folder's list sits inside its parent's item. */
    const parentOf = (name: string) => row(name).closest("li")!.parentElement!.closest("li")!.querySelector(".name")!.textContent;
    expect(parentOf("deep")).toBe("docs");
    expect(parentOf("leaf")).toBe("inner");
    expect(parentOf("docs")).toBe("All files");
    expect(row("All files").closest("li")!.parentElement!.closest("li")).toBeNull();
    expect(document.querySelectorAll(".tree ul")).toHaveLength(5);
    expect($<HTMLElement>("fieldset.tree")!.style.getPropertyValue("--levels")).toBe("3");
    /* The old navigation is gone. */
    expect($('nav[aria-label="Destination"]')).toBeNull();
    expect($(".crumbs")).toBeNull();
    expect($("[aria-current]")).toBeNull();
    expect($(".move-picker .folders")).toBeNull();
    expect(document.querySelectorAll(".tree button")).toHaveLength(0);
  });

  it("builds from parent_id whatever the flat order, keeping each level's order as sent", async () => {
    serve([
      folder("d7", "leaf", "d6"),
      folder("d2", "src"),
      folder("d6", "inner", "d3"),
      folder("d1", "docs"),
      folder("d8", "zed", "d1"),
      folder("d3", "notes"),
      folder("d4", "deep", "d1"),
      /* Its parent isn't listed: nowhere to hang it. */
      folder("d9", "stray", "gone"),
    ]);
    await open([B]);
    expect(rows()).toEqual([
      ["All files current folder", 0],
      ["src", 1],
      ["docs", 1],
      ["zed", 2],
      ["deep", 2],
      ["notes", 1],
      ["inner", 2],
      ["leaf", 3],
    ]);
  });

  it("goes as deep as the folders do, sixteen levels included", async () => {
    const chain = Array.from({ length: 16 }, (_, index) => folder(`c${index}`, `level ${index + 1}`, index === 0 ? null : `c${index - 1}`));
    serve(chain.reverse());
    await open([B]);
    expect(rows().map(([, depth]) => depth)).toEqual(Array.from({ length: 17 }, (_, depth) => depth));
    /* The stylesheet narrows a level's step by the deepest one. */
    expect($<HTMLElement>("fieldset.tree")!.style.getPropertyValue("--levels")).toBe("16");
    expect(radio("level 16").getAttribute("aria-describedby")).toBe("move-in-c15");
    expect(text("#move-in-c15")).toBe(`in All files › ${Array.from({ length: 15 }, (_, index) => `level ${index + 1}`).join(" › ")}`);
    choose("level 16");
    expect(text("#move-destination")).toMatch(/^To All files › level 1 › .* › level 16$/);
  });

  it("is a native radio group: a fieldset named Destination, a labelled radio per row, one checked — All files at first", async () => {
    await open();
    const group = $("fieldset.tree")!;
    expect(squash(group.querySelector("legend"))).toBe("Destination");
    const inputs = radios();
    expect(inputs).toHaveLength(7);
    for (const input of inputs) {
      expect(input.type).toBe("radio");
      expect(input.name).toBe("move-destination");
      expect(input.closest("fieldset")).toBe(group);
      /* Its row is its label. */
      expect(input.closest("label")?.classList.contains("node")).toBe(true);
    }
    expect(chosen()).toEqual(["All files"]);
    expect(row("All files").classList.contains("selected")).toBe(true);
    /* Where each sits, for a reader: the root needs none. */
    expect(radio("All files").hasAttribute("aria-describedby")).toBe(false);
    expect(text(`#${radio("docs").getAttribute("aria-describedby")}`)).toBe("in All files");
    expect(text(`#${radio("deep").getAttribute("aria-describedby")}`)).toBe("in All files › docs");
    expect(text(`#${radio("leaf").getAttribute("aria-describedby")}`)).toBe("in All files › notes › inner");
    const where = $(`#${radio("deep").getAttribute("aria-describedby")}`)!;
    expect(row("deep").contains(where)).toBe(false);
    expect(where.hidden).toBe(true);
    /* Choosing moves nothing; the highlight follows the checked radio. */
    choose("deep");
    expect(chosen()).toEqual(["deep"]);
    expect(radios().filter((input) => input.checked)).toHaveLength(1);
    expect([...document.querySelectorAll(".tree .selected")]).toEqual([row("deep")]);
    expect(text("#move-destination")).toBe("To All files › docs › deep");
    choose("All files");
    expect(chosen()).toEqual(["All files"]);
    expect(text("#move-destination")).toBe("Already in this folder.");
    expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
  });

  it("the folder the items are in is bold and tagged “current folder”, and nothing else is", async () => {
    await open([fileEntry("f5", "in.md")], { id: "d1", path: TO_DOCS });
    expect(text(".picker-heading")).toBe("Move “in.md”");
    const current = [...document.querySelectorAll(".tree .current")];
    expect(current).toEqual([row("docs")]);
    expect(squash(row("docs"))).toBe("docs current folder");
    expect(squash(row("docs").querySelector(".tag"))).toBe("current folder");
    expect(document.querySelectorAll(".tree .tag")).toHaveLength(1);
    /* Still opened at the top, and not a disabled row. */
    expect(chosen()).toEqual(["All files"]);
    expect(radio("docs").disabled).toBe(false);
    expect(squash(row("All files"))).toBe("All files");
  });

  it("a folder being moved is disabled with everything under it, and only it says why", async () => {
    await open();
    expect(squash(row("notes"))).toBe("notes — being moved");
    for (const name of ["notes", "inner", "leaf"]) {
      expect(radio(name).disabled, name).toBe(true);
      expect(row(name).classList.contains("blocked"), name).toBe(true);
    }
    for (const name of ["All files", "docs", "deep", "src"]) {
      expect(radio(name).disabled, name).toBe(false);
      expect(row(name).classList.contains("blocked"), name).toBe(false);
    }
    expect(squash(row("inner"))).toBe("inner");
    expect(document.querySelectorAll(".tree .moving")).toHaveLength(1);
    choose("leaf");
    expect(chosen()).toEqual(["All files"]);
  });

  it("Move here is aria-disabled with the current folder chosen, and sends nothing; anywhere else it's live", async () => {
    await open();
    const move = button("Move here");
    expect(move.getAttribute("aria-disabled")).toBe("true");
    expect(move.disabled).toBe(false);
    expect(move.getAttribute("aria-describedby")).toBe("move-destination");
    expect(text("#move-destination")).toBe("Already in this folder.");
    move.click();
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(moves()).toEqual([]);
    choose("docs");
    expect(text("#move-destination")).toBe("To All files › docs");
    expect(move.hasAttribute("aria-disabled")).toBe(false);
    unmount(component!);
    component = null;
    /* Items inside docs: All files is somewhere else, docs is not. */
    await open([fileEntry("f5", "in.md")], { id: "d1", path: TO_DOCS });
    expect(button("Move here").getAttribute("aria-disabled")).toBeNull();
    expect(text("#move-destination")).toBe("To All files");
    choose("docs");
    expect(button("Move here").getAttribute("aria-disabled")).toBe("true");
    expect(text("#move-destination")).toBe("Already in this folder.");
    button("Move here").click();
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(moves()).toEqual([]);
  });

  it("New folder: made inside the chosen folder, then the tree refetched and it chosen, focus on Move here; a taken name says so", async () => {
    await open();
    choose("docs");
    on("POST", FOLDERS, () => ({ status: 409, body: { detail: { error: "name_conflict", message: "Taken." } } }));
    button("New folder").click();
    await vi.waitFor(() => expect(document.activeElement).toBe($(".new-folder input")));
    expect(text(".new-folder .in")).toBe("In All files › docs");
    expect($(".new-folder input")?.getAttribute("aria-describedby")).toBe("move-new-folder-in");
    type($<HTMLInputElement>(".new-folder input")!, "deep");
    key($(".new-folder input")!, "Enter");
    await vi.waitFor(() => expect(text(".new-folder .error")).toBe("Something with that name is already here."));
    /* Disabled while asking, which dropped focus: it is given back. */
    await vi.waitFor(() => expect(document.activeElement).toBe($(".new-folder input")));
    expect(calls.find((call) => call.method === "POST")?.body).toEqual({ parent_id: "d1", name: "deep", on_conflict: "ask" });
    /* Escape leaves the naming, not the picker. */
    key($(".new-folder input")!, "Escape");
    expect($(".new-folder")).toBeNull();
    expect(oncancel).not.toHaveBeenCalled();
    await vi.waitFor(() => expect(document.activeElement).toBe(button("New folder")));
    on("POST", FOLDERS, () => ({ status: 201, body: { ...folderEntry("d9", "fresh"), parent_id: "d1" } }));
    serve([...TREE, folder("d9", "fresh", "d1")]);
    const before = lists();
    button("New folder").click();
    await vi.waitFor(() => expect($(".new-folder input")).not.toBeNull());
    type($<HTMLInputElement>(".new-folder input")!, "fresh");
    button("Create").click();
    await vi.waitFor(() => expect(chosen()).toEqual(["fresh"]));
    expect(lists()).toBe(before + 1);
    expect(calls.filter((call) => call.method === "POST").at(-1)?.body).toEqual({ parent_id: "d1", name: "fresh", on_conflict: "ask" });
    expect(rows().slice(1, 4)).toEqual([
      ["docs", 1],
      ["deep", 2],
      ["fresh", 2],
    ]);
    await vi.waitFor(() => expect(document.activeElement).toBe(button("Move here")));
    expect(text("#move-destination")).toBe("To All files › docs › fresh");
    expect($(".new-folder")).toBeNull();
  });

  it("New folder at the top by default; made but not listed (the refetch failed), it is shown and chosen anyway", async () => {
    await open([B]);
    on("POST", FOLDERS, () => ({ status: 201, body: folderEntry("d9", "fresh") }));
    on("GET", FOLDERS, () => ({ status: 503, body: { detail: "unavailable" } }));
    button("New folder").click();
    await vi.waitFor(() => expect($(".new-folder input")).not.toBeNull());
    expect(text(".new-folder .in")).toBe("In All files");
    type($<HTMLInputElement>(".new-folder input")!, "fresh");
    button("Create").click();
    await vi.waitFor(() => expect(chosen()).toEqual(["fresh"]));
    expect(calls.find((call) => call.method === "POST")?.body).toEqual({ parent_id: null, name: "fresh", on_conflict: "ask" });
    expect(rows().at(-1)).toEqual(["fresh", 1]);
    expect(text('.move-picker [role="alert"]')).toBe("Could not list the folders: unavailable.");
    expect(text("#move-destination")).toBe("To All files › fresh");
  });

  it("New folder into a chosen folder that has gone says so, and the tree falls back to All files", async () => {
    await open();
    choose("src");
    on("POST", FOLDERS, () => ({ status: 404, body: { detail: "folder not found" } }));
    serve(TREE.filter((row) => row.id !== "d2"));
    button("New folder").click();
    await vi.waitFor(() => expect($(".new-folder input")).not.toBeNull());
    type($<HTMLInputElement>(".new-folder input")!, "fresh");
    button("Create").click();
    await vi.waitFor(() => expect(text(".new-folder .error")).toBe("That folder no longer exists."));
    await vi.waitFor(() => expect(chosen()).toEqual(["All files"]));
    expect(text(".new-folder .in")).toBe("In All files");
    /* The error says it already: no notice too. */
    expect($(".notice")).toBeNull();
  });

  it("a change of revision refetches the tree; a chosen folder gone, or now inside one being moved, falls back to All files with a notice", async () => {
    await open();
    choose("docs");
    expect(lists()).toBe(1);
    serve([...TREE, folder("d8", "zed")]);
    bump();
    await vi.waitFor(() => expect(rows().at(-1)).toEqual(["zed", 1]));
    expect(lists()).toBe(2);
    /* Still there: still chosen, nothing said. */
    expect(chosen()).toEqual(["docs"]);
    expect($(".notice")).toBeNull();
    choose("deep");
    radio("deep").focus();
    serve(TREE.filter((row) => row.id !== "d4"));
    bump();
    await vi.waitFor(() => expect(chosen()).toEqual(["All files"]));
    expect(text(".notice")).toBe("“deep” no longer exists; All files is selected instead.");
    /* Its radio went with it: focus on All files, now the one chosen. */
    await vi.waitFor(() => expect(document.activeElement).toBe(radio("All files")));
    expect($(".notice")?.getAttribute("role")).toBe("status");
    expect(text("#move-destination")).toBe("Already in this folder.");
    expect(rows().map(([name]) => name)).not.toContain("deep");
    /* Choosing again clears the notice. */
    choose("docs");
    expect($(".notice")).toBeNull();
    serve(TREE.map((row) => (row.id === "d1" ? { ...row, parent_id: "d3" } : row)));
    bump();
    await vi.waitFor(() => expect(chosen()).toEqual(["All files"]));
    expect(text(".notice")).toBe("“docs” is now inside a folder being moved; All files is selected instead.");
    expect(radio("docs").disabled).toBe(true);
    expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
  });

  it("Moving… takes no second press, and then hands the answer and the destination over", async () => {
    await open();
    const answer = parked();
    on("POST", MOVE, answer.reply);
    await moveIntoDocs();
    flushSync();
    const move = button("Moving…");
    expect(move.getAttribute("aria-disabled")).toBe("true");
    move.click();
    key(move, "Escape");
    button("Cancel").click();
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(moves()).toHaveLength(1);
    expect(moves()[0].body).toStrictEqual({ ids: ["d3", "f2"], to: "d1" });
    expect(oncancel).not.toHaveBeenCalled();
    answer.settle({ body: result({ moved: 2 }) });
    await vi.waitFor(() => expect(onmoved).toHaveBeenCalledWith(result({ moved: 2 }), "All files › docs"));
    expect(moves()).toHaveLength(1);
  });

  it("a refusal says why, keeps the picker and refetches the tree; a destination gone says so and falls back to All files", async () => {
    await open();
    on("POST", MOVE, () => ({
      status: 422,
      body: { detail: { error: "too_deep", message: "That would make the folders too deep.", id: "d3" } },
    }));
    await moveIntoDocs();
    await vi.waitFor(() => expect(text('.move-picker [role="alert"]')).toBe("That would make the folders too deep."));
    expect(chosen()).toEqual(["docs"]);
    expect(document.activeElement).toBe(button("Move here"));
    await vi.waitFor(() => expect(lists()).toBe(2));
    expect(onmoved).not.toHaveBeenCalled();
    /* Choosing elsewhere clears it. */
    choose("src");
    expect($('.move-picker [role="alert"]')).toBeNull();
    choose("docs");
    on("POST", MOVE, () => ({ status: 404, body: { detail: "folder not found" } }));
    serve(TREE.filter((row) => row.id !== "d1" && row.id !== "d4"));
    button("Move here").click();
    await vi.waitFor(() => expect(text('.move-picker [role="alert"]')).toBe("That folder no longer exists."));
    await vi.waitFor(() => expect(chosen()).toEqual(["All files"]));
    expect(rows().map(([name]) => name)).not.toContain("docs");
    expect($(".notice")).toBeNull();
    expect(onmoved).not.toHaveBeenCalled();
  });

  it("Cancel and Escape leave", async () => {
    await open();
    button("Cancel").click();
    expect(oncancel).toHaveBeenCalledTimes(1);
    key(radio("docs"), "Escape");
    expect(oncancel).toHaveBeenCalledTimes(2);
  });

  it("a folder list that fails says so; Move here to All files still works from the items' folder", async () => {
    on("GET", FOLDERS, () => ({ status: 500, body: { detail: "boom" } }));
    component = mount(MovePickerHost, {
      target: document.body,
      props: { projectId: "p1", items: [B], from: { id: "d1", path: TO_DOCS }, onmoved, oncancel },
    });
    await vi.waitFor(() => expect(text('.move-picker [role="alert"]')).toBe("Could not list the folders: boom."));
    expect($(".tree")).toBeNull();
    expect(text("#move-destination")).toBe("To All files");
    serve(TREE);
    bump();
    await vi.waitFor(() => expect($(".tree")).not.toBeNull());
    expect($('.move-picker [role="alert"]')).toBeNull();
  });

  it("a folder made while the list has never loaded is shown and chosen, at the top", async () => {
    on("GET", FOLDERS, () => ({ status: 500, body: { detail: "boom" } }));
    on("POST", FOLDERS, () => ({ status: 201, body: folderEntry("d9", "archive") }));
    component = mount(MovePickerHost, {
      target: document.body,
      props: { projectId: "p1", items: [B], from: { id: "d1", path: TO_DOCS }, onmoved, oncancel },
    });
    await vi.waitFor(() => expect(text('.move-picker [role="alert"]')).toBe("Could not list the folders: boom."));
    button("New folder").click();
    await vi.waitFor(() => expect($(".new-folder input")).not.toBeNull());
    type($<HTMLInputElement>(".new-folder input")!, "archive");
    button("Create").click();
    await vi.waitFor(() => expect(chosen()).toEqual(["archive"]));
    expect(text("#move-destination")).toBe("To All files › archive");
  });
});

describe("MovePicker: name clashes", () => {
  it("asks one at a time, Merge only for a folder meeting a folder, never Replace; the last answer sends them all", async () => {
    await open([NOTES, B, C]);
    on("POST", MOVE, () => clashes([conflict("d3", "merge", "notes"), conflict("f2", "file", "b.md")]));
    await moveIntoDocs();
    await vi.waitFor(() =>
      expect(text(".lead")).toBe("2 of the 3 items have the same name as something there. Nothing has been moved yet."),
    );
    await vi.waitFor(() => expect(document.activeElement).toBe($(".lead")));
    /* The tree and Move here give way. */
    expect($(".tree")).toBeNull();
    expect(document.querySelectorAll('input[type="radio"]')).toHaveLength(0);
    expect(document.querySelectorAll(".strip")).toHaveLength(1);
    expect($(".strip")?.getAttribute("role")).toBe("group");
    expect($(".strip")?.getAttribute("aria-labelledby")).toBe("move-conflict");
    expect(text(".strip .ask")).toBe("The folder “notes” already exists in All files › docs.");
    expect(text(".strip .hint")).toBe(
      "Merge moves what's inside into the folder there; a name taken inside is asked about too.",
    );
    expect(labels(".strip .choices")).toEqual(["Merge", "Keep both", "Skip"]);
    expect(text(".strip label")).toBe("Do the same for the other 1");
    expect(text(".strip .coverage")).toBe("Merge doesn't apply to it; Keep both and Skip do.");
    button("Merge").click();
    await vi.waitFor(() =>
      expect(text(".strip .ask")).toBe(`“b.md” already exists in All files › docs (2.1 KB, ${relativeTime(WHEN)}).`),
    );
    await vi.waitFor(() => expect(document.activeElement).toBe($(".strip .ask")));
    expect(labels(".strip .choices")).toEqual(["Keep both", "Skip"]);
    expect($(".strip label")).toBeNull();
    expect(moves()).toHaveLength(1);
    expect(document.body.textContent).not.toContain("Replace");
    on("POST", MOVE, () => ({ body: result({ moved: 1, merged: 1, skipped: 1 }) }));
    button("Skip").click();
    await vi.waitFor(() => expect(onmoved).toHaveBeenCalledTimes(1));
    expect(moves()[1].body).toStrictEqual({ ids: ["d3", "f2", "f3"], to: "d1", decisions: { d3: "merge", f2: "skip" } });
    expect(onmoved).toHaveBeenCalledWith(result({ moved: 1, merged: 1, skipped: 1 }), "All files › docs");
  });

  it("the other kinds: a file meeting a folder and a folder meeting a file offer Keep both and Skip", async () => {
    await open([NOTES, B]);
    on("POST", MOVE, () => clashes([conflict("d3", "dir", "notes"), conflict("f2", "folder", "b.md")]));
    await moveIntoDocs();
    await vi.waitFor(() => expect(text(".strip .ask")).toBe("A file named “notes” already exists in All files › docs."));
    expect(text(".lead")).toBe("All 2 items have the same name as something there. Nothing has been moved yet.");
    expect(labels(".strip .choices")).toEqual(["Keep both", "Skip"]);
    expect($(".strip .hint")).toBeNull();
    button("Keep both").click();
    await vi.waitFor(() => expect(text(".strip .ask")).toBe("A folder named “b.md” already exists in All files › docs."));
    expect(labels(".strip .choices")).toEqual(["Keep both", "Skip"]);
  });

  it("Do the same: Merge answers only the merges listed (and says so); Keep both and Skip then every clash listed", async () => {
    const items = [NOTES, folderEntry("d5", "lib"), folderEntry("d6", "img"), B];
    await open(items);
    on("POST", MOVE, () =>
      clashes([
        conflict("d3", "merge", "notes"),
        conflict("d5", "merge", "lib"),
        conflict("d6", "dir", "img"),
        conflict("f2", "file", "b.md"),
      ]),
    );
    await moveIntoDocs();
    await vi.waitFor(() => expect(text(".strip label")).toBe("Do the same for the other 3"));
    expect(text(".strip .coverage")).toBe(
      "Merge applies only to the 1 folder that matches a folder; Keep both and Skip apply to all 3.",
    );
    $<HTMLInputElement>(".strip input[type=checkbox]")!.click();
    flushSync();
    button("Merge").click();
    /* lib is covered; img is asked. */
    await vi.waitFor(() => expect(text(".strip .ask")).toBe("A file named “img” already exists in All files › docs."));
    expect(text(".strip label")).toBe("Do the same for the other 1");
    expect($<HTMLInputElement>(".strip input[type=checkbox]")!.checked).toBe(false);
    expect($(".strip .coverage")).toBeNull();
    $<HTMLInputElement>(".strip input[type=checkbox]")!.click();
    flushSync();
    on("POST", MOVE, () => ({ body: result({ moved: 2, merged: 2, kept_both: 2 }) }));
    button("Keep both").click();
    await vi.waitFor(() => expect(onmoved).toHaveBeenCalledTimes(1));
    expect(moves()[1].body).toStrictEqual({
      ids: ["d3", "d5", "d6", "f2"],
      to: "d1",
      decisions: { d3: "merge", d5: "merge", d6: "keep_both", f2: "keep_both" },
    });
  });

  it("Do the same with Skip from the first question covers everything listed", async () => {
    await open([NOTES, B, C]);
    on("POST", MOVE, () =>
      clashes([conflict("f2", "file", "b.md"), conflict("f3", "file", "c.md"), conflict("d3", "merge", "notes")]),
    );
    await moveIntoDocs();
    await vi.waitFor(() => expect(text(".strip label")).toBe("Do the same for the other 2"));
    expect($(".strip .coverage")).toBeNull();
    $<HTMLInputElement>(".strip input[type=checkbox]")!.click();
    flushSync();
    on("POST", MOVE, () => ({ body: result({ skipped: 3 }) }));
    button("Skip").click();
    await vi.waitFor(() => expect(onmoved).toHaveBeenCalledTimes(1));
    expect(moves()[1].body).toStrictEqual({
      ids: ["d3", "f2", "f3"],
      to: "d1",
      decisions: { f2: "skip", f3: "skip", d3: "skip" },
    });
  });

  it("Do the same never reaches a name a merge finds later: that comes back and is asked", async () => {
    await open([NOTES, B, C]);
    on("POST", MOVE, () =>
      clashes([conflict("d3", "merge", "notes"), conflict("f2", "file", "b.md"), conflict("f3", "file", "c.md")]),
    );
    await moveIntoDocs();
    await vi.waitFor(() => expect(text(".strip .ask")).toMatch(/^The folder “notes”/));
    button("Merge").click();
    await vi.waitFor(() => expect(text(".strip .ask")).toMatch(/^“b\.md”/));
    expect(text(".strip label")).toBe("Do the same for the other 1");
    $<HTMLInputElement>(".strip input[type=checkbox]")!.click();
    flushSync();
    const inside: PathStep[] = [...TO_DOCS, { id: "x-d3", name: "notes" }];
    on("POST", MOVE, () => clashes([conflict("f8", "file", "todo.md", inside)]));
    button("Skip").click();
    await vi.waitFor(() => expect(text(".lead")).toBe("Merging “notes” found 1 more name already there. Nothing has been moved yet."));
    expect(moves()[1].body).toStrictEqual({
      ids: ["d3", "f2", "f3"],
      to: "d1",
      decisions: { d3: "merge", f2: "skip", f3: "skip" },
    });
    expect(text(".strip .ask")).toBe(`“todo.md” already exists in All files › docs › notes (2.1 KB, ${relativeTime(WHEN)}).`);
    on("POST", MOVE, () => ({ body: result({ merged: 1, kept_both: 1, skipped: 2 }) }));
    button("Keep both").click();
    await vi.waitFor(() => expect(onmoved).toHaveBeenCalledTimes(1));
    expect(moves()[2].body).toStrictEqual({
      ids: ["d3", "f2", "f3"],
      to: "d1",
      decisions: { d3: "merge", f2: "skip", f3: "skip", f8: "keep_both" },
    });
  });

  it("Do the same past the listed clashes or the answer cap: a standing choice for just what of each kind is left", async () => {
    await open([NOTES, B, C], { id: null, path: [] }, 2);
    on("POST", MOVE, () =>
      clashes(
        [conflict("f2", "file", "b.md"), conflict("f3", "file", "c.md"), conflict("f4", "file", "d.md")],
        { file: 5, dir: 2 },
      ),
    );
    await moveIntoDocs();
    await vi.waitFor(() => expect(text(".strip label")).toBe("Do the same for the other 6"));
    $<HTMLInputElement>(".strip input[type=checkbox]")!.click();
    flushSync();
    on("POST", MOVE, () => ({ body: result({ skipped: 7 }) }));
    button("Skip").click();
    await vi.waitFor(() => expect(onmoved).toHaveBeenCalledTimes(1));
    /* f3 fits the cap of 2 answers; d.md and the unlisted rest take the
     * standing choice, and only for the kinds that have any left. */
    expect(moves()[1].body).toStrictEqual({
      ids: ["d3", "f2", "f3"],
      to: "d1",
      on_conflict: { file: "skip", dir: "skip" },
      decisions: { f2: "skip", f3: "skip" },
    });
    unmount(component!);
    component = null;
    /* Merge covers the merges alone; the file left is still asked for. */
    await open([NOTES, folderEntry("d5", "lib"), folderEntry("d6", "img"), B], { id: null, path: [] }, 2);
    on("POST", MOVE, () => clashes([conflict("d3", "merge", "notes"), conflict("d5", "merge", "lib")], { merge: 3, file: 1 }));
    await moveIntoDocs();
    await vi.waitFor(() => expect(text(".strip label")).toBe("Do the same for the other 3"));
    $<HTMLInputElement>(".strip input[type=checkbox]")!.click();
    flushSync();
    button("Merge").click();
    await vi.waitFor(() => expect(text(".strip .ask")).toBe("The other file that matches a file:"));
    on("POST", MOVE, () => ({ body: result({ merged: 3, skipped: 1 }) }));
    button("Skip").click();
    await vi.waitFor(() => expect(onmoved).toHaveBeenCalledTimes(2));
    expect(moves().at(-1)?.body).toStrictEqual({
      ids: ["d3", "d5", "d6", "f2"],
      to: "d1",
      on_conflict: { merge: "merge", file: "skip" },
      decisions: { d3: "merge", d5: "merge" },
    });
  });

  it("a merge's next 409 asks only what is new, led by what the merge found, and sends every answer so far", async () => {
    await open([NOTES, B]);
    on("POST", MOVE, () => clashes([conflict("d3", "merge", "notes")]));
    await moveIntoDocs();
    await vi.waitFor(() => expect($(".lead")).not.toBeNull());
    expect(text(".lead")).toBe("1 of the 2 items has the same name as something there. Nothing has been moved yet.");
    const inside: PathStep[] = [...TO_DOCS, { id: "x-d3", name: "Notes" }];
    on("POST", MOVE, () =>
      clashes([conflict("f8", "file", "todo.md", inside), conflict("f9", "file", "done.md", inside)], { file: 2 }),
    );
    button("Merge").click();
    await vi.waitFor(() =>
      expect(text(".lead")).toBe("Merging “Notes” found 2 more names already there. Nothing has been moved yet."),
    );
    await vi.waitFor(() => expect(document.activeElement).toBe($(".lead")));
    expect(moves()[1].body).toStrictEqual({ ids: ["d3", "f2"], to: "d1", decisions: { d3: "merge" } });
    expect(text(".strip .ask")).toBe(
      `“todo.md” already exists in All files › docs › Notes (2.1 KB, ${relativeTime(WHEN)}).`,
    );
    button("Keep both").click();
    await vi.waitFor(() => expect(text(".strip .ask")).toMatch(/^“done\.md” already exists/));
    on("POST", MOVE, () => clashes([conflict("f2", "file", "b.md")]));
    button("Skip").click();
    /* A name taken meanwhile at the destination itself. */
    await vi.waitFor(() => expect(text(".lead")).toBe("1 more name is already there. Nothing has been moved yet."));
    expect(moves()[2].body).toStrictEqual({
      ids: ["d3", "f2"],
      to: "d1",
      decisions: { d3: "merge", f8: "keep_both", f9: "skip" },
    });
    on("POST", MOVE, () => ({ body: result({ merged: 1, moved: 1, kept_both: 2, skipped: 1 }) }));
    button("Keep both").click();
    await vi.waitFor(() => expect(onmoved).toHaveBeenCalledTimes(1));
    expect(moves()[3].body).toStrictEqual({
      ids: ["d3", "f2"],
      to: "d1",
      decisions: { d3: "merge", f8: "keep_both", f9: "skip", f2: "keep_both" },
    });
  });

  it("past the answer cap, asks once for the rest of each kind left, from the counts", async () => {
    await open([NOTES, B, C], { id: null, path: [] }, 2);
    on("POST", MOVE, () =>
      clashes(
        [conflict("f2", "file", "b.md"), conflict("f3", "file", "c.md"), conflict("f4", "file", "d.md")],
        { file: 5, dir: 2 },
      ),
    );
    await moveIntoDocs();
    await vi.waitFor(() => expect(text(".strip .ask")).toMatch(/^“b\.md”/));
    expect(text(".strip label")).toBe("Do the same for the other 6");
    button("Skip").click();
    await vi.waitFor(() => expect(text(".strip .ask")).toMatch(/^“c\.md”/));
    button("Keep both").click();
    await vi.waitFor(() => expect(text(".strip .ask")).toBe("The other 2 folders that match a file:"));
    expect(labels(".strip .choices")).toEqual(["Keep both", "Skip"]);
    expect($(".strip label")).toBeNull();
    expect($(".strip")?.getAttribute("aria-labelledby")).toBe("move-rest");
    button("Skip").click();
    await vi.waitFor(() => expect(text(".strip .ask")).toBe("The other 3 files that match a file:"));
    await vi.waitFor(() => expect(document.activeElement).toBe($(".strip .ask")));
    on("POST", MOVE, () => ({ body: result({ moved: 3 }) }));
    button("Keep both").click();
    await vi.waitFor(() => expect(onmoved).toHaveBeenCalledTimes(1));
    expect(moves()[1].body).toStrictEqual({
      ids: ["d3", "f2", "f3"],
      to: "d1",
      on_conflict: { dir: "skip", file: "keep_both" },
      decisions: { f2: "skip", f3: "keep_both" },
    });
  });

  it("the rest of the merges get Merge too", async () => {
    await open([NOTES, B], { id: null, path: [] }, 1);
    on("POST", MOVE, () => clashes([conflict("f2", "file", "b.md")], { file: 1, merge: 4 }));
    await moveIntoDocs();
    await vi.waitFor(() => expect(text(".strip .ask")).toMatch(/^“b\.md”/));
    button("Skip").click();
    await vi.waitFor(() => expect(text(".strip .ask")).toBe("The other 4 folders that match a folder:"));
    expect(labels(".strip .choices")).toEqual(["Merge", "Keep both", "Skip"]);
    expect(text(".strip .hint")).toBe(
      "Merge moves what's inside into the folder there; a name taken inside is asked about too.",
    );
  });

  it("the strip's Cancel and Escape send nothing and go back to the folders: nothing was moved", async () => {
    await open([NOTES, B]);
    on("POST", MOVE, () => clashes([conflict("f2", "file", "b.md"), conflict("d3", "merge", "notes")]));
    await moveIntoDocs();
    await vi.waitFor(() => expect($(".strip")).not.toBeNull());
    button("Skip").click();
    await vi.waitFor(() => expect(text(".strip .ask")).toMatch(/^The folder “notes”/));
    button("Cancel").click();
    await vi.waitFor(() => expect($(".strip")).toBeNull());
    expect(moves()).toHaveLength(1);
    expect(text(".notice")).toBe("Nothing was moved.");
    /* The tree is back with the same folder chosen. */
    expect(chosen()).toEqual(["docs"]);
    expect(text("#move-destination")).toBe("To All files › docs");
    await vi.waitFor(() => expect(document.activeElement).toBe($(".picker-heading")));
    expect(oncancel).not.toHaveBeenCalled();
    /* A fresh press starts over: no answers carried. */
    button("Move here").click();
    await vi.waitFor(() => expect($(".strip")).not.toBeNull());
    expect(moves()[1].body).toStrictEqual({ ids: ["d3", "f2"], to: "d1" });
    expect($(".notice")).toBeNull();
    key($(".strip .ask")!, "Escape");
    await vi.waitFor(() => expect($(".strip")).toBeNull());
    expect(moves()).toHaveLength(2);
    expect(oncancel).not.toHaveBeenCalled();
  });

  it("a change of revision while a clash is asked waits: the tree is refetched once the strip is cancelled", async () => {
    await open([NOTES, B]);
    on("POST", MOVE, () => clashes([conflict("f2", "file", "b.md")]));
    await moveIntoDocs();
    await vi.waitFor(() => expect($(".strip")).not.toBeNull());
    serve([...TREE, folder("d8", "zed")]);
    bump();
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(lists()).toBe(1);
    expect($(".strip")).not.toBeNull();
    button("Cancel").click();
    await vi.waitFor(() => expect(rows().at(-1)).toEqual(["zed", 1]));
    expect(lists()).toBe(2);
    expect(chosen()).toEqual(["docs"]);
    expect(text(".notice")).toBe("Nothing was moved.");
  });

  it("a 409 with nothing it can ask is shown as a refusal, not sent again", async () => {
    await open([NOTES, B]);
    on("POST", MOVE, () => clashes([], { file: 0 }));
    await moveIntoDocs();
    await vi.waitFor(() => expect(text('.move-picker [role="alert"]')).toBe("Some names are already taken there."));
    expect(moves()).toHaveLength(1);
    expect($(".strip")).toBeNull();
  });
});
