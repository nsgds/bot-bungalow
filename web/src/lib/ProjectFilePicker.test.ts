/* "From project files" on its own, against a scripted listing: its states
 * (loading, a failed load with Retry, a folder gone, an empty project only
 * after a 200), the breadcrumb and folders, each file's cost by the
 * server's estimates, the files this model can't take disabled with the
 * reason as linked text and a count line, the slot cap, a selection kept
 * across folders with its "N selected" disclosure, and what Attach, Cancel
 * and Escape hand back. The composer's focus handoffs around it are pinned
 * in Composer.test.ts. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
// @ts-expect-error -- svelte/internal/client is untyped
import { proxy } from "svelte/internal/client";
import type { Entry, FileEntry, FileVersion, FolderListing } from "./api";
import ProjectFilePicker from "./ProjectFilePicker.svelte";

let component: Record<string, unknown> | null = null;
/* Per folder id ("root" at the top): a listing, a status to answer, or a
 * promise to wait on first. */
let answers: Record<string, FolderListing | number>;
let holds: Record<string, Promise<void>>;
let asked: string[];

function version(extra: Partial<FileVersion> = {}): FileVersion {
  return {
    id: "v",
    number: 1,
    size: 4,
    action: "uploaded",
    restored_from: null,
    created_at: "2026-09-20T00:00:00Z",
    reader: "text",
    reader_note: null,
    format: "Text",
    text_encoding: "utf-8",
    text_chars: 4,
    pdf_pages: null,
    image_width: null,
    image_height: null,
    same_as_current: true,
    frees_bytes: 0,
    ...extra,
  };
}

function fileRow(name: string, extra: Partial<FileVersion> = {}, size = 4): FileEntry {
  return {
    id: `f-${name}`,
    kind: "file",
    name,
    parent_id: null,
    created_at: "",
    updated_at: "",
    size,
    version_count: 1,
    latest: version({ id: `v-${name}`, size, ...extra }),
  };
}

function folderRow(name: string): Entry {
  return { id: `d-${name}`, kind: "folder", name, parent_id: null, created_at: "", updated_at: "", child_count: 1 };
}

function listing(id: string | null, entries: Entry[], path: Array<{ id: string; name: string }> = []): FolderListing {
  return {
    folder: { id, name: id === null ? null : id.slice(2), path },
    project_entries: entries.length,
    entries,
  };
}

beforeEach(() => {
  answers = {};
  holds = {};
  asked = [];
  vi.stubGlobal("fetch", async (path: string) => {
    const id = decodeURIComponent(path.split("/").pop() ?? "");
    asked.push(id);
    await holds[id];
    const answer = answers[id] ?? 500;
    const status = typeof answer === "number" ? answer : 200;
    const body = typeof answer === "number" ? { detail: status === 404 ? "folder not found" : "boom" } : answer;
    return {
      ok: status < 400,
      status,
      statusText: String(status),
      headers: { get: () => null },
      json: async () => body,
    } as unknown as Response;
  });
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
});

/* The props are a state proxy, so a test can change `slots` as the
 * composer would while the panel is open. */
function mountPicker(props: { vision?: boolean; slots?: number; pictureTokens?: number } = {}) {
  const handlers = { onattach: vi.fn(), oncancel: vi.fn() };
  const bound = proxy({
    projectId: "p1",
    vision: props.vision ?? true,
    slots: props.slots ?? 8,
    ...(props.pictureTokens === undefined ? {} : { pictureTokens: props.pictureTokens }),
    ...handlers,
  });
  component = mount(ProjectFilePicker, { target: document.body, props: bound });
  flushSync();
  return Object.assign(handlers, { props: bound as { slots: number } });
}

function region(): HTMLElement[] {
  return [...document.querySelectorAll<HTMLElement>('.project-picker [role="status"]')];
}

function text(selector: string): string[] {
  return [...document.querySelectorAll(selector)].map((node) => node.textContent?.replace(/\s+/g, " ").trim() ?? "");
}

function row(name: string): HTMLElement {
  const found = [...document.querySelectorAll<HTMLElement>(".picker-row")].find(
    (candidate) => candidate.querySelector(".name")?.textContent === name,
  );
  if (found === undefined) throw new Error(`no row ${name}`);
  return found;
}

function box(name: string): HTMLInputElement {
  return row(name).querySelector<HTMLInputElement>("input[type=checkbox]")!;
}

function described(input: HTMLElement): string[] {
  return (input.getAttribute("aria-describedby") ?? "")
    .split(" ")
    .filter((id) => id !== "")
    .map((id) => document.getElementById(id)?.textContent ?? `(missing ${id})`);
}

function button(label: string): HTMLButtonElement | undefined {
  return [...document.querySelectorAll<HTMLButtonElement>(".project-picker button")].find(
    (candidate) => candidate.textContent?.trim() === label,
  );
}

describe("ProjectFilePicker", () => {
  it("says Loading until the first listing lands, and the empty project's sentence only after a 200", async () => {
    let release: () => void = () => {};
    holds.root = new Promise((resolve) => (release = resolve));
    answers.root = listing(null, []);
    mountPicker();
    expect(document.activeElement?.textContent).toBe("Attach from project files");
    expect(text(".project-picker .line")).toEqual(["Loading files…"]);
    release();
    await vi.waitFor(() =>
      expect(text(".project-picker .line")).toEqual([
        "No files in this project yet. Drop files on the message box, or upload them on the project's Files tab.",
      ]),
    );
  });

  it("a failed load is an alert with Retry, which reads Retrying… while it runs", async () => {
    answers.root = 500;
    mountPicker();
    await vi.waitFor(() => expect(document.querySelector('[role="alert"]')?.textContent).toContain("Couldn't load the files."));
    expect(text(".project-picker .line")).not.toContain("Loading files…");
    let release: () => void = () => {};
    holds.root = new Promise((resolve) => (release = resolve));
    answers.root = listing(null, [fileRow("a.md")]);
    button("Retry")!.click();
    flushSync();
    expect(button("Retrying…")?.getAttribute("aria-disabled")).toBe("true");
    button("Retrying…")!.click();
    expect(asked.filter((id) => id === "root")).toHaveLength(2);
    release();
    await vi.waitFor(() => expect(document.querySelectorAll(".picker-row")).toHaveLength(1));
    expect(document.querySelector('[role="alert"]')).toBeNull();
  });

  it("lists folders and files under a breadcrumb; a folder opens with focus on its name; a vanished one goes back to All files", async () => {
    answers.root = listing(null, [folderRow("docs"), folderRow("old"), fileRow("a.md")]);
    answers["d-docs"] = listing("d-docs", [fileRow("in.md")], [{ id: "d-docs", name: "docs" }]);
    answers["d-old"] = 404;
    mountPicker();
    await vi.waitFor(() => expect(text(".picker-folder")).toEqual(["docs", "old"]));
    expect(text(".project-picker .crumbs")).toEqual(["All files"]);
    [...document.querySelectorAll<HTMLButtonElement>(".picker-folder")][0].click();
    await vi.waitFor(() => expect(text(".project-picker .crumbs")).toEqual(["All files › docs"]));
    await vi.waitFor(() => expect(document.activeElement?.textContent).toBe("docs"));
    expect(document.activeElement?.getAttribute("aria-current")).toBe("location");
    button("All files")!.click();
    await vi.waitFor(() => expect(text(".picker-folder")).toEqual(["docs", "old"]));
    [...document.querySelectorAll<HTMLButtonElement>(".picker-folder")][1].click();
    await vi.waitFor(() => expect(text(".project-picker .line")).toContain("That folder is no longer there."));
    expect(text(".project-picker .crumbs")).toEqual(["All files"]);
  });

  it("each file's cost: text by the server's estimate, pictures at the floor when the model's cost isn't given", async () => {
    answers.root = listing(null, [
      fileRow("a.md", { text_chars: 12400 }, 12 * 1024),
      fileRow("photo.png", { reader: "image", format: "PNG", image_width: 1920, image_height: 1080 }),
      fileRow("scan.pdf", { reader: "pdf", format: "PDF", pdf_pages: 30 }),
      fileRow("new.pdf", { reader: "pdf", format: "PDF", pdf_pages: null }, 2 * 1024 ** 2),
      fileRow("data.zip", { reader: "stored", reader_note: "archive", format: "ZIP" }),
    ]);
    mountPicker();
    await vi.waitFor(() => expect(document.querySelectorAll(".picker-row")).toHaveLength(5));
    expect(text(".picker-row .cost")).toEqual([
      "Text · 12 KB · ~3,100 tokens",
      "Image · 1920 × 1080 · ~1,024 tokens",
      "PDF · 30 pages · ~30,720 tokens",
      "PDF · 2 MB",
      "ZIP · 4 B",
    ]);
  });

  it("prices each picture at the model's own cost", async () => {
    answers.root = listing(null, [
      fileRow("a.md", { text_chars: 12400 }, 12 * 1024),
      fileRow("photo.png", { reader: "image", format: "PNG", image_width: 1920, image_height: 1080 }),
      fileRow("scan.pdf", { reader: "pdf", format: "PDF", pdf_pages: 10 }),
    ]);
    mountPicker({ pictureTokens: 3700 });
    await vi.waitFor(() => expect(document.querySelectorAll(".picker-row")).toHaveLength(3));
    expect(text(".picker-row .cost")).toEqual([
      "Text · 12 KB · ~3,100 tokens",
      "Image · 1920 × 1080 · ~3,700 tokens",
      "PDF · 10 pages · ~37,000 tokens",
    ]);
  });

  it("what this model can't take is disabled with its reason as linked text, and a line counts them", async () => {
    answers.root = listing(null, [
      fileRow("a.md"),
      fileRow("photo.png", { reader: "image", format: "PNG" }),
      fileRow("scan.pdf", { reader: "pdf", format: "PDF", pdf_pages: 3 }),
      fileRow("latin1.txt", { reader: "stored", reader_note: "not_utf8" }),
    ]);
    mountPicker({ vision: false });
    await vi.waitFor(() => expect(document.querySelectorAll(".picker-row")).toHaveLength(4));
    expect(text(".project-picker .line")).toEqual(["3 files here can't be attached with this model."]);
    expect(box("a.md").disabled).toBe(false);
    expect(box("photo.png").disabled).toBe(true);
    expect(described(box("photo.png"))).toEqual(["Image · 4 B · ~1,024 tokens", "This model can't see images."]);
    expect(described(box("scan.pdf"))[1]).toBe("This model can't see images, so it can't read PDF pages.");
    expect(described(box("latin1.txt"))[1]).toBe(
      "Stored only — no model can read it. Save it as UTF-8 to make it readable.",
    );
    expect(described(box("a.md"))).toEqual(["Text · 4 B · ~1 token"]);
    unmount(component!);
    component = null;
    /* A model that sees images takes them. */
    mountPicker({ vision: true });
    await vi.waitFor(() => expect(document.querySelectorAll(".picker-row")).toHaveLength(4));
    expect(box("photo.png").disabled).toBe(false);
    expect(box("scan.pdf").disabled).toBe(false);
    expect(box("latin1.txt").disabled).toBe(true);
    expect(text(".project-picker .line")).toEqual(["1 file here can't be attached with this model."]);
  });

  it("picks across folders up to the slots left; the disclosure lists them with Remove; Attach hands back each file and its latest version", async () => {
    answers.root = listing(null, [folderRow("docs"), fileRow("a.md"), fileRow("b.md"), fileRow("c.md")]);
    answers["d-docs"] = listing("d-docs", [fileRow("in.md")], [{ id: "d-docs", name: "docs" }]);
    const handlers = mountPicker({ slots: 2 });
    await vi.waitFor(() => expect(document.querySelectorAll(".picker-row")).toHaveLength(3));
    expect(button("Attach")?.getAttribute("aria-disabled")).toBe("true");
    button("Attach")!.click();
    expect(handlers.onattach).not.toHaveBeenCalled();
    box("a.md").click();
    flushSync();
    [...document.querySelectorAll<HTMLButtonElement>(".picker-folder")][0].click();
    await vi.waitFor(() => expect(document.querySelectorAll(".picker-row")).toHaveLength(1));
    box("in.md").click();
    flushSync();
    expect(document.querySelector(".chosen summary")?.textContent).toBe("2 selected");
    button("All files")!.click();
    await vi.waitFor(() => expect(document.querySelectorAll(".picker-row")).toHaveLength(3));
    /* Selection kept; the rest capped, with the reason linked. */
    expect(box("a.md").checked).toBe(true);
    expect(box("b.md").disabled).toBe(true);
    expect(described(box("b.md"))).toContain("At most 8 attachments per message.");
    expect(box("a.md").disabled).toBe(false);
    expect(text(".chosen li .name")).toEqual(["a.md", "in.md"]);
    const remove = document.querySelector<HTMLButtonElement>('.chosen button[aria-label="Remove a.md"]')!;
    remove.focus();
    remove.click();
    flushSync();
    await vi.waitFor(() =>
      expect(document.activeElement).toBe(document.querySelector('.chosen button[aria-label="Remove in.md"]')),
    );
    expect(box("a.md").checked).toBe(false);
    expect(box("b.md").disabled).toBe(false);
    box("c.md").click();
    flushSync();
    button("Attach 2")!.click();
    expect(handlers.onattach).toHaveBeenCalledTimes(1);
    const handed = handlers.onattach.mock.calls[0][0] as FileEntry[];
    expect(handed.map((entry) => [entry.id, entry.latest.id])).toEqual([
      ["f-in.md", "v-in.md"],
      ["f-c.md", "v-c.md"],
    ]);
  });

  it("slots taken while it is open: Attach waits, described by the cap line, until the choice fits", async () => {
    answers.root = listing(null, [fileRow("p.md"), fileRow("q.md")]);
    const picker = mountPicker({ slots: 2 });
    await vi.waitFor(() => expect(document.querySelectorAll(".picker-row")).toHaveLength(2));
    box("p.md").click();
    box("q.md").click();
    flushSync();
    expect(button("Attach 2")?.hasAttribute("aria-disabled")).toBe(false);
    /* A drop on the message box took a slot. */
    picker.props.slots = 1;
    flushSync();
    const attach = button("Attach 2")!;
    expect(attach.getAttribute("aria-disabled")).toBe("true");
    expect(described(attach)).toEqual(["At most 8 attachments per message."]);
    attach.click();
    expect(picker.onattach).not.toHaveBeenCalled();
    document.querySelector<HTMLButtonElement>('.chosen button[aria-label="Remove q.md"]')!.click();
    flushSync();
    expect(button("Attach 1")?.hasAttribute("aria-disabled")).toBe(false);
    expect(button("Attach 1")?.hasAttribute("aria-describedby")).toBe(false);
    button("Attach 1")!.click();
    expect((picker.onattach.mock.calls[0][0] as FileEntry[]).map((entry) => entry.id)).toEqual(["f-p.md"]);
  });

  it("one status region, there from the start, speaks the listing, the cap and a vanished folder; the lines are plain text", async () => {
    let release: () => void = () => {};
    holds.root = new Promise((resolve) => (release = resolve));
    answers.root = listing(null, [folderRow("docs"), folderRow("old"), fileRow("a.md"), fileRow("b.md")]);
    answers["d-docs"] = listing("d-docs", [], [{ id: "d-docs", name: "docs" }]);
    answers["d-old"] = 404;
    mountPicker({ slots: 1 });
    expect(region()).toHaveLength(1);
    const status = region()[0];
    expect(status.classList.contains("sr-only")).toBe(true);
    expect(status.textContent?.trim()).toBe("Loading files…");
    release();
    await vi.waitFor(() => expect(status.textContent?.replace(/\s+/g, " ").trim()).toBe("2 folders, 2 files."));
    box("a.md").click();
    flushSync();
    expect(status.textContent?.replace(/\s+/g, " ").trim()).toBe("2 folders, 2 files. At most 8 attachments per message.");
    const cap = [...document.querySelectorAll(".project-picker .line")].find((line) => line.textContent === "At most 8 attachments per message.");
    expect(cap?.hasAttribute("role")).toBe(false);
    [...document.querySelectorAll<HTMLButtonElement>(".picker-folder")][0].click();
    await vi.waitFor(() => expect(status.textContent?.trim()).toBe("This folder is empty."));
    button("All files")!.click();
    await vi.waitFor(() => expect(document.querySelectorAll(".picker-folder")).toHaveLength(2));
    [...document.querySelectorAll<HTMLButtonElement>(".picker-folder")][1].click();
    await vi.waitFor(() => expect(status.textContent).toContain("That folder is no longer there."));
    const notice = [...document.querySelectorAll(".project-picker .line")].find((line) => line.textContent === "That folder is no longer there.");
    expect(notice?.hasAttribute("role")).toBe(false);
    /* Still the one region it started with. */
    expect(region()).toEqual([status]);
  });

  it("Cancel and Escape hand back nothing", async () => {
    answers.root = listing(null, [fileRow("a.md")]);
    const handlers = mountPicker();
    await vi.waitFor(() => expect(document.querySelectorAll(".picker-row")).toHaveLength(1));
    button("Cancel")!.click();
    expect(handlers.oncancel).toHaveBeenCalledTimes(1);
    box("a.md").dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    expect(handlers.oncancel).toHaveBeenCalledTimes(2);
    expect(handlers.onattach).not.toHaveBeenCalled();
  });
});
