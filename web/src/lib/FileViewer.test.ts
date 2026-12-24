/* The project file viewer against a scripted fetch: each reader's body
 * (text and markdown through TextBody with the truncated note, the image
 * rendition, a PDF's first pages with the limited note, a failed page
 * asking for them once more, and the no_preview switch to the card, the
 * stored card), History (paging, the current mark, Restore hidden where
 * it would change nothing, View with its banner, Restore, version delete
 * worded from frees_bytes and keeping the pages loaded), Download
 * following the version shown, an answer for a version no longer shown
 * dropped, rename with its buttons, file delete, close, the heading
 * focused once it names the file, a refresh when uploads land, the gone
 * file, and Delete all older versions (only with older versions, asked
 * about the version shown as current, then back to it; none left said as
 * such). The Delete buttons keep focus while busy, and each action empties
 * the live region first. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { FileEntry, FileVersion } from "./api";
import FileViewer from "./FileViewer.svelte";
import FileViewerHost, { bump } from "./FileViewerHost.test.svelte";
import { leaveGuarded, mayLeave } from "./leaveGuard";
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
let onclose = vi.fn();
let onchanged = vi.fn();
let ondeleted = vi.fn();
let onopenfolder = vi.fn();
let questions: string[] = [];
let answer = true;

function on(method: string, path: string, reply: (body: unknown) => Reply | Promise<Reply>): void {
  handlers.unshift({ method, path, reply });
}

const WHEN = "2026-09-20T00:00:00Z";
const BASE = "/api/projects/p1/files/f1";

function version(number: number, extra: Partial<FileVersion> = {}): FileVersion {
  return {
    id: `v${number}`,
    number,
    size: 2150,
    action: number === 1 ? "uploaded" : "replaced",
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
    same_as_current: false,
    frees_bytes: 2150,
    ...extra,
  };
}

function entryOf(name: string, latest: FileVersion, extra: Partial<FileEntry> = {}): FileEntry {
  return {
    id: "f1",
    kind: "file",
    name,
    parent_id: null,
    created_at: WHEN,
    updated_at: WHEN,
    size: latest.size,
    version_count: latest.number,
    latest,
    ...extra,
  };
}

/* A reply the test settles by hand. */
function parked(): { reply: () => Promise<Reply>; settle: (reply: Reply) => void } {
  let settle: (reply: Reply) => void = () => {};
  const promise = new Promise<Reply>((resolve) => (settle = resolve));
  return { reply: () => promise, settle };
}

/* jsdom has no focus fixup; a browser drops focus to <body> the moment the
 * focused control is disabled (jsdom's blur() ignores a disabled one, so a
 * throwaway element takes focus and goes). */
let fixup: MutationObserver | null = null;
function blurOnDisable(): void {
  fixup = new MutationObserver(() => {
    const active = document.activeElement;
    if (!(active instanceof HTMLButtonElement && active.disabled)) return;
    const sink = document.createElement("span");
    sink.tabIndex = -1;
    document.body.append(sink);
    sink.focus();
    sink.remove();
  });
  fixup.observe(document.body, { attributes: true, attributeFilter: ["disabled"], subtree: true });
}

beforeEach(() => {
  calls = [];
  handlers = [];
  questions = [];
  answer = true;
  onclose = vi.fn();
  onchanged = vi.fn();
  ondeleted = vi.fn();
  onopenfolder = vi.fn();
  vi.stubGlobal("confirm", (question: string) => {
    questions.push(question);
    return answer;
  });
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
  fixup?.disconnect();
  fixup = null;
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  await new Promise((resolve) => setTimeout(resolve, 10));
});

function serve(entry: FileEntry, path: Array<{ id: string; name: string }> = []): void {
  on("GET", BASE, () => ({ body: { entry: structuredClone(entry), path } }));
}

function serveText(id: string, text: string, extra: { truncated?: boolean; chars_total?: number } = {}): void {
  on("GET", `${BASE}/versions/${id}/text`, () => ({
    body: { text, truncated: extra.truncated ?? false, chars_total: extra.chars_total ?? text.length },
  }));
}

async function open(focusOnMount = false, revision?: number): Promise<void> {
  component = mount(FileViewer, {
    target: document.body,
    props: { projectId: "p1", fileId: "f1", focusOnMount, revision, onclose, onchanged, ondeleted, onopenfolder },
  });
  await vi.waitFor(() => expect(document.querySelector(".facts, .file-viewer .error")).not.toBeNull());
}

const $ = <T extends Element = HTMLElement>(selector: string) => document.querySelector<T>(selector);
const text = (selector: string) => $(selector)?.textContent?.replace(/\s+/g, " ").trim();

function button(label: string, root: ParentNode = document): HTMLButtonElement {
  const found = [...root.querySelectorAll<HTMLButtonElement>("button")].find(
    (b) => b.textContent?.replace(/\s+/g, " ").trim() === label || b.getAttribute("aria-label") === label,
  );
  if (found === undefined) throw new Error(`no button ${label}`);
  return found;
}

function row(id: string): HTMLElement {
  const found = $(`[data-version="${id}"]`);
  if (found === null) throw new Error(`no row ${id}`);
  return found;
}

function labels(element: Element): string[] {
  return [...element.querySelectorAll("button, a")].map((b) => b.textContent?.trim() ?? "");
}

describe("FileViewer bodies", () => {
  it("text: literal in a <pre>, with the facts line and Download of the latest", async () => {
    serve(entryOf("notes.txt", version(3, { text_encoding: "utf-16" })));
    serveText("v3", "<b>bold</b>\n  kept");
    await open();
    expect(text(".viewer-heading")).toBe("notes.txt");
    expect(text(".facts")).toBe(`Text · 2.1 KB · UTF-16 · v3, ${relativeTime(WHEN)}`);
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("<b>bold</b>\n  kept"));
    expect($("pre.text")?.querySelector("b")).toBeNull();
    expect($(".view")).toBeNull();
    expect($(".truncated")).toBeNull();
    const download = $<HTMLAnchorElement>(".actions a.download")!;
    expect(download.getAttribute("href")).toBe(`${BASE}/versions/v3/download`);
    expect(download.hasAttribute("download")).toBe(true);
    expect(download.textContent?.trim()).toBe("Download");
  });

  it("markdown opens Rendered with the switch; a truncated preview says how much is shown", async () => {
    serve(entryOf("README.md", version(2, { size: 12 * 1024 ** 2 })));
    serveText("v2", "# Title\n\n<script>x()</script>body", { truncated: true });
    await open();
    await vi.waitFor(() => expect(text(".rendered .md h1")).toBe("Title"));
    expect($(".rendered script")).toBeNull();
    expect(text(".truncated")).toBe("Showing the first 1 MB of 12 MB. Download for the whole file.");
    const chips = [...document.querySelectorAll<HTMLButtonElement>(".view .chip")];
    expect(chips.map((chip) => chip.getAttribute("aria-pressed"))).toEqual(["true", "false"]);
    chips[1].click();
    flushSync();
    expect($("pre.text")?.textContent).toBe("# Title\n\n<script>x()</script>body");
    expect($(".rendered")).toBeNull();
  });

  it("image: the server's rendition, the name as alt, the dimensions; a failed load says so", async () => {
    serve(entryOf("photo.png", version(1, { reader: "image", format: "PNG", image_width: 1920, image_height: 1080 })));
    await open();
    const image = $<HTMLImageElement>("img.image")!;
    expect(image.getAttribute("src")).toBe(`${BASE}/versions/v1/image`);
    expect(image.getAttribute("alt")).toBe("photo.png");
    expect([image.getAttribute("width"), image.getAttribute("height")]).toEqual(["1920", "1080"]);
    expect(text(".facts")).toContain("PNG · 2.1 KB · 1920 × 1080 · v1");
    expect(calls.some((call) => /\/(text|pages)$/.test(call.path))).toBe(false);
    image.dispatchEvent(new Event("error"));
    flushSync();
    expect($("img.image")).toBeNull();
    expect(text('.body [role="alert"]')).toBe("The preview couldn't be made. Download the file to view it.");
  });

  it("pdf: Rendering pages…, then the first pages stacked, and the limited note", async () => {
    serve(entryOf("long.pdf", version(1, { reader: "pdf", format: "PDF", pdf_pages: 300 })));
    const pages = parked();
    on("GET", `${BASE}/versions/v1/pages`, pages.reply);
    await open();
    expect(text('.body [role="status"]')).toBe("Rendering pages…");
    expect(text(".facts")).toContain("PDF · 2.1 KB · 300 pages");
    pages.settle({ body: { pages: 3, total: 300, limited: true } });
    await vi.waitFor(() => expect(document.querySelectorAll(".pages img")).toHaveLength(3));
    const images = [...document.querySelectorAll<HTMLImageElement>(".pages img")];
    expect(images.map((img) => img.getAttribute("alt"))).toEqual(["Page 1", "Page 2", "Page 3"]);
    expect(images.map((img) => img.getAttribute("src"))).toEqual([1, 2, 3].map((n) => `${BASE}/versions/v1/pages/${n}`));
    expect(images.every((img) => img.getAttribute("loading") === "lazy")).toBe(true);
    expect(text(".limited")).toBe("Showing 3 of 300 pages. Download for the whole file.");
    expect($('.body [role="status"]')).toBeNull();
  });

  it("pdf: a short one shows no limited note; a failed render gives the server's sentence", async () => {
    serve(entryOf("short.pdf", version(1, { reader: "pdf", format: "PDF", pdf_pages: 2 })));
    on("GET", `${BASE}/versions/v1/pages`, () => ({ body: { pages: 2, total: 2, limited: false } }));
    await open();
    await vi.waitFor(() => expect(document.querySelectorAll(".pages img")).toHaveLength(2));
    expect($(".limited")).toBeNull();
    unmount(component!);
    component = null;
    on("GET", `${BASE}/versions/v1/pages`, () => ({
      status: 422,
      body: { detail: { error: "preview_failed", message: "The pages couldn't be rendered." } },
    }));
    await open();
    await vi.waitFor(() => expect(text('.body [role="alert"]')).toBe("The pages couldn't be rendered."));
  });

  it("pdf: a page that fails to load asks for the pages once more and reloads those that failed; another failure ends it", async () => {
    serve(entryOf("long.pdf", version(1, { reader: "pdf", format: "PDF", pdf_pages: 3 })));
    on("GET", `${BASE}/versions/v1/pages`, () => ({ body: { pages: 3, total: 3, limited: false } }));
    await open();
    await vi.waitFor(() => expect(document.querySelectorAll(".pages img")).toHaveLength(3));
    const asked = () => calls.filter((call) => call.path === `${BASE}/versions/v1/pages`).length;
    const [first, second, third] = [...document.querySelectorAll<HTMLImageElement>(".pages img")];
    const again = parked();
    on("GET", `${BASE}/versions/v1/pages`, again.reply);
    third.dispatchEvent(new Event("error"));
    second.dispatchEvent(new Event("error"));
    await vi.waitFor(() => expect(asked()).toBe(2));
    again.settle({ body: { pages: 3, total: 3, limited: false } });
    await vi.waitFor(() => expect(third.isConnected).toBe(false));
    const now = [...document.querySelectorAll<HTMLImageElement>(".pages img")];
    expect(now.map((img) => img.getAttribute("src"))).toEqual([1, 2, 3].map((n) => `${BASE}/versions/v1/pages/${n}`));
    expect([now[0] === first, now[1] === second, now[2] === third]).toEqual([true, false, false]);
    now[2].dispatchEvent(new Event("error"));
    flushSync();
    expect($(".pages")).toBeNull();
    expect(text('.body [role="alert"]')).toBe("The preview couldn't be made. Download the file to open it.");
    expect(asked()).toBe(2);
  });

  it("pdf: a version shown again gets its one more ask afresh", async () => {
    const pdf = version(2, { reader: "pdf", format: "PDF", pdf_pages: 1, same_as_current: true, frees_bytes: 0 });
    serve(entryOf("doc.pdf", pdf));
    serveText("v1", "one");
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [pdf, version(1)], more: false } }));
    on("GET", `${BASE}/versions/v2/pages`, () => ({ body: { pages: 1, total: 1, limited: false } }));
    await open();
    const asked = () => calls.filter((call) => call.path === `${BASE}/versions/v2/pages`).length;
    await vi.waitFor(() => expect($(".pages img")).not.toBeNull());
    const failed = $<HTMLImageElement>(".pages img")!;
    failed.dispatchEvent(new Event("error"));
    await vi.waitFor(() => expect(failed.isConnected).toBe(false));
    $<HTMLImageElement>(".pages img")!.dispatchEvent(new Event("error"));
    flushSync();
    expect([$(".pages"), asked()]).toEqual([null, 2]);
    button("History").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(2));
    button("View version 1").click();
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("one"));
    button("Back to current").click();
    await vi.waitFor(() => expect($(".pages img")).not.toBeNull());
    expect(asked()).toBe(3);
    $<HTMLImageElement>(".pages img")!.dispatchEvent(new Event("error"));
    await vi.waitFor(() => expect(asked()).toBe(4));
    expect($(".pages img")).not.toBeNull();
  });

  it("pdf: no_preview reloads the entry and shows the stored card with its reason", async () => {
    serve(entryOf("locked.pdf", version(1, { reader: "pdf", format: "PDF" })));
    on("GET", `${BASE}/versions/v1/pages`, () => {
      serve(entryOf("locked.pdf", version(1, { reader: "stored", reader_note: "pdf_encrypted", format: "PDF" })));
      return { status: 422, body: { detail: { error: "no_preview", message: "No preview.", reader: "stored" } } };
    });
    await open();
    await vi.waitFor(() => expect(text(".stored-card .reason")).toBe("Password-protected PDF. Download to open it."));
    expect(calls.filter((call) => call.method === "GET" && call.path === BASE)).toHaveLength(2);
    expect(text(".card-kind")).toBe("PDF · 2.1 KB");
    expect($<HTMLAnchorElement>(".stored-card a.download")?.getAttribute("href")).toBe(`${BASE}/versions/v1/download`);
    expect($(".pages")).toBeNull();
  });

  it("stored: a card with the type, the size and why, and Download; nothing is fetched", async () => {
    serve(entryOf("backup.tar.gz", version(1, { reader: "stored", reader_note: "archive", format: "GZIP" })));
    await open();
    expect(text(".card-kind")).toBe("GZIP · 2.1 KB");
    expect(text(".stored-card .reason")).toBe("Archive. Stored as it is, never unpacked.");
    expect($<HTMLAnchorElement>(".stored-card a.download")?.getAttribute("href")).toBe(`${BASE}/versions/v1/download`);
    unmount(component!);
    component = null;
    serve(entryOf("blob.bin", version(1, { reader: "stored", reader_note: "binary", format: null })));
    await open();
    expect(text(".card-kind")).toBe("BIN · 2.1 KB");
    expect(text(".stored-card .reason")).toBe("No preview for this kind of file. Download to open it.");
    expect(calls.some((call) => /\/(text|pages|image)$/.test(call.path))).toBe(false);
  });
});

describe("FileViewer history", () => {
  const V5 = version(5, { same_as_current: true, frees_bytes: 0 });
  const V4 = version(4, { same_as_current: true, frees_bytes: 0 });
  const V3 = version(3, { action: "restored", restored_from: 1, frees_bytes: 0 });
  const V2 = version(2, { size: 1200, frees_bytes: 1200 });
  const V1 = version(1, { size: 0, frees_bytes: 0 });

  function serveHistory(): void {
    serve(entryOf("notes.txt", V5));
    serveText("v5", "five");
    serveText("v2", "two");
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [V5, V4, V3], more: true } }));
    on("GET", `${BASE}/versions?before=3`, () => ({ body: { versions: [V2, V1], more: false } }));
  }

  async function openHistory(): Promise<void> {
    await open();
    button("History").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(3));
  }

  it("pages back with before, marks the current version, and offers only what would change something", async () => {
    serveHistory();
    await open();
    const toggle = button("History");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(toggle.getAttribute("aria-controls")).toBe("file-history");
    expect($("#file-history")).toBeNull();
    toggle.click();
    flushSync();
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(3));
    expect($("#file-history")?.getAttribute("aria-labelledby")).toBe("file-history-title");
    const when = relativeTime(WHEN);
    /* The badge is its own word, not run into the time. */
    expect(text('[data-version="v5"] .line')).toBe(`v5 · uploaded with Replace · 2.1 KB · ${when} current`);
    expect(text('[data-version="v3"] .line')).toBe(`v3 · restored from v1 · 2.1 KB · ${when}`);
    expect(document.querySelectorAll(".badge.current")).toHaveLength(1);
    /* The current version: no View (it is shown), no Restore, no Delete. */
    expect(labels(row("v5"))).toEqual(["Download"]);
    expect(row("v5").getAttribute("aria-current")).toBe("true");
    /* Same bytes as the current one: Restore would change nothing. */
    expect(labels(row("v4"))).toEqual(["View", "Download", "Delete"]);
    expect(labels(row("v3"))).toEqual(["View", "Download", "Restore", "Delete"]);
    expect(button("Restore version 3").textContent?.trim()).toBe("Restore");
    expect(row("v3").querySelector("a")?.getAttribute("href")).toBe(`${BASE}/versions/v3/download`);
    expect(row("v3").querySelector("a")?.getAttribute("aria-label")).toBe("Download version 3");
    button("Show older").click();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(5));
    expect(calls.some((call) => call.path === `${BASE}/versions?before=3`)).toBe(true);
    expect([...document.querySelectorAll<HTMLElement>("[data-version]")].map((el) => el.dataset.version)).toEqual([
      "v5",
      "v4",
      "v3",
      "v2",
      "v1",
    ]);
    expect([...document.querySelectorAll("button")].some((b) => b.textContent?.trim() === "Show older")).toBe(false);
    await vi.waitFor(() => expect(document.activeElement).toBe(button("View version 2")));
  });

  it("View shows an old version under a banner, Download following it; Back to current returns", async () => {
    serveHistory();
    await openHistory();
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("five"));
    button("Show older").click();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(5));
    button("View version 2").click();
    flushSync();
    expect(text(".banner p")).toBe("Viewing version 2.");
    await vi.waitFor(() => expect(document.activeElement).toBe($(".banner p")));
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("two"));
    expect(calls.some((call) => call.path === `${BASE}/versions/v2/text`)).toBe(true);
    const download = $<HTMLAnchorElement>(".actions a.download")!;
    expect(download.getAttribute("href")).toBe(`${BASE}/versions/v2/download`);
    expect(download.textContent?.trim()).toBe("Download version 2");
    expect(text(".facts")).toContain("1.2 KB · v2");
    expect(row("v2").getAttribute("aria-current")).toBe("true");
    expect(row("v5").hasAttribute("aria-current")).toBe(false);
    expect(labels(row("v5"))).toEqual(["View", "Download"]);
    expect(labels($(".banner")!)).toEqual(["Back to current", "Restore"]);
    button("Back to current").click();
    flushSync();
    expect($(".banner")).toBeNull();
    expect($<HTMLAnchorElement>(".actions a.download")?.getAttribute("href")).toBe(`${BASE}/versions/v5/download`);
    await vi.waitFor(() => expect(document.activeElement).toBe($(".viewer-heading")));
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("five"));
    /* A version with the current one's bytes: the banner offers no Restore. */
    button("View version 4").click();
    flushSync();
    expect(labels($(".banner")!)).toEqual(["Back to current"]);
  });

  it("an answer for a version no longer shown is dropped", async () => {
    serveHistory();
    const late = parked();
    on("GET", `${BASE}/versions/v4/text`, late.reply);
    await openHistory();
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("five"));
    button("View version 4").click();
    flushSync();
    expect(text('.body [role="status"]')).toBe("Loading…");
    button("Back to current").click();
    flushSync();
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("five"));
    late.settle({ body: { text: "four, too late", truncated: false, chars_total: 14 } });
    await new Promise((resolve) => setTimeout(resolve, 10));
    flushSync();
    expect($("pre.text")?.textContent).toBe("five");
  });

  it("Restore adds a version, reloads, and tells the browser; a refusal says why", async () => {
    serveHistory();
    const V6 = version(6, { action: "restored", restored_from: 3, same_as_current: true, frees_bytes: 0 });
    on("POST", `${BASE}/versions/v3/restore`, () => {
      serve(entryOf("notes.txt", V6));
      const now = (v: FileVersion, same: boolean) => ({ ...v, same_as_current: same });
      on("GET", `${BASE}/versions`, () => ({
        body: { versions: [V6, now(V5, false), now(V4, false), now(V3, true)], more: true },
      }));
      return { status: 201, body: { entry: entryOf("notes.txt", V6) } };
    });
    serveText("v6", "six");
    await openHistory();
    button("View version 3").click();
    flushSync();
    button("Restore", $(".banner")!).click();
    await vi.waitFor(() => expect(onchanged).toHaveBeenCalledTimes(1));
    const post = calls.find((call) => call.method === "POST")!;
    expect([post.path, post.body]).toEqual([`${BASE}/versions/v3/restore`, {}]);
    expect($(".banner")).toBeNull();
    expect(text(".facts")).toContain("v6");
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(4));
    expect(document.querySelectorAll(".badge.current")).toHaveLength(1);
    expect($('[data-version="v6"] .badge.current')).not.toBeNull();
    await vi.waitFor(() => expect(document.activeElement).toBe($(".viewer-heading")));
    expect(text('[aria-live="polite"]')).toBe("Restored version 3 as version 6.");
    on("POST", `${BASE}/versions/v4/restore`, () => ({
      status: 422,
      body: { detail: { error: "unchanged", message: "That version is the same as the current one." } },
    }));
    expect(labels(row("v3"))).toEqual(["View", "Download", "Delete"]);
    button("Restore version 4").click();
    await vi.waitFor(() =>
      expect(text('.file-viewer > [role="alert"]')).toBe("That version is the same as the current one."),
    );
    expect(onchanged).toHaveBeenCalledTimes(1);
  });

  it("deleting a version asks with what it frees; cancelling sends nothing; the row goes", async () => {
    serveHistory();
    on("DELETE", `${BASE}/versions/v4`, () => {
      on("GET", `${BASE}/versions`, () => ({ body: { versions: [V5, V3], more: true } }));
      return { status: 204 };
    });
    await openHistory();
    answer = false;
    button("Delete version 3").click();
    expect(questions).toEqual([
      "Delete version 3? The same content is kept elsewhere, so no space is freed. This can't be undone.",
    ]);
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(calls.some((call) => call.method === "DELETE")).toBe(false);
    button("Show older").click();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(5));
    button("Delete version 2").click();
    button("Delete version 1").click();
    expect(questions.slice(1)).toEqual([
      "Delete version 2? This frees 1.2 KB. This can't be undone.",
      "Delete version 1? This can't be undone.",
    ]);
    answer = true;
    button("Delete version 4").click();
    await vi.waitFor(() => expect(onchanged).toHaveBeenCalledTimes(1));
    expect(calls.filter((call) => call.method === "DELETE").map((call) => call.path)).toEqual([`${BASE}/versions/v4`]);
    /* Reloaded as far as it was paged: the older rows stay. */
    await vi.waitFor(() =>
      expect([...document.querySelectorAll<HTMLElement>("[data-version]")].map((el) => el.dataset.version)).toEqual([
        "v5",
        "v3",
        "v2",
        "v1",
      ]),
    );
    expect(calls.filter((call) => call.method === "GET" && call.path === BASE).length).toBeGreaterThanOrEqual(2);
    await vi.waitFor(() => expect(document.activeElement).toBe(button("View version 3")));
  });

  it("Restore and a version delete each empty the live region as they start", async () => {
    serveHistory();
    const V6 = version(6, { action: "restored", restored_from: 3, same_as_current: true, frees_bytes: 0 });
    serveText("v6", "six");
    on("POST", `${BASE}/versions/v3/restore`, () => {
      serve(entryOf("notes.txt", V6));
      return { status: 201, body: { entry: entryOf("notes.txt", V6) } };
    });
    await openHistory();
    const live = () => text('[aria-live="polite"]');
    button("Restore version 3").click();
    await vi.waitFor(() => expect(live()).toBe("Restored version 3 as version 6."));
    const gone = parked();
    on("DELETE", `${BASE}/versions/v4`, gone.reply);
    button("Delete version 4").click();
    flushSync();
    expect(live()).toBe("");
    gone.settle({ status: 204 });
    await vi.waitFor(() => expect(live()).toBe("Deleted version 4."));
    await vi.waitFor(() => expect(button("Restore version 3").getAttribute("aria-disabled")).toBeNull());
    on("POST", `${BASE}/versions/v3/restore`, parked().reply);
    button("Restore version 3").click();
    flushSync();
    expect(live()).toBe("");
  });

  it("deleting a version from an older page keeps that page, focus on its neighbour", async () => {
    serveHistory();
    on("DELETE", `${BASE}/versions/v2`, () => {
      on("GET", `${BASE}/versions`, () => ({ body: { versions: [V5, V4, V3], more: true } }));
      on("GET", `${BASE}/versions?before=3`, () => ({ body: { versions: [V1], more: false } }));
      return { status: 204 };
    });
    await openHistory();
    button("Show older").click();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(5));
    button("Delete version 2").click();
    await vi.waitFor(() => expect(onchanged).toHaveBeenCalledTimes(1));
    await vi.waitFor(() => expect(document.activeElement).toBe(button("View version 1")));
    expect([...document.querySelectorAll<HTMLElement>("[data-version]")].map((el) => el.dataset.version)).toEqual([
      "v5",
      "v4",
      "v3",
      "v1",
    ]);
    expect([...document.querySelectorAll("button")].some((b) => b.textContent?.trim() === "Show older")).toBe(false);
  });

  it("uploads landing reload the entry and History, as far as it was paged", async () => {
    serveHistory();
    const V6 = version(6, { same_as_current: true, frees_bytes: 0 });
    serveText("v6", "six");
    component = mount(FileViewerHost, { target: document.body });
    await vi.waitFor(() => expect($(".facts")).not.toBeNull());
    button("History").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(3));
    button("Show older").click();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(5));
    serve(entryOf("notes.txt", V6));
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [V6, V5, V4], more: true } }));
    on("GET", `${BASE}/versions?before=4`, () => ({ body: { versions: [V3, V2, V1], more: false } }));
    bump();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(6));
    expect($('[data-version="v6"] .badge.current')).not.toBeNull();
    /* The body never swaps under the reader: v5 stays, the newer one offered. */
    expect(text(".facts")).toContain("v5,");
    expect($("pre.text")?.textContent).toBe("five");
    expect($('[data-version="v5"]')?.getAttribute("aria-current")).toBe("true");
    expect(text(".banner.newer p")).toBe("A newer version exists (version 6, uploaded with Replace).");
    button("Show it").click();
    await vi.waitFor(() => expect(text(".facts")).toContain("v6,"));
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("six"));
    expect($(".banner.newer")).toBeNull();
    expect(document.activeElement).toBe($(".viewer-heading"));
  });
});

describe("FileViewer: back on the tab", () => {
  function setVisibility(value: DocumentVisibilityState): void {
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => value });
    document.dispatchEvent(new Event("visibilitychange"));
  }

  afterEach(() => {
    delete (document as unknown as { visibilityState?: unknown }).visibilityState;
  });

  it("coming back reloads the entry, since a chat in another tab may have changed the file; leaving doesn't", async () => {
    serve(entryOf("notes.txt", version(3)));
    serveText("v3", "three");
    await open();
    const gets = () => calls.filter((call) => call.method === "GET" && call.path === BASE).length;
    const before = gets();
    setVisibility("hidden");
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(gets()).toBe(before);
    serve(entryOf("notes.txt", version(4)));
    serveText("v4", "four");
    setVisibility("visible");
    await vi.waitFor(() => expect(gets()).toBe(before + 1));
    await vi.waitFor(() => expect($(".banner.newer")).not.toBeNull());
    expect(text(".facts")).toContain("v3,");
    button("Show it").click();
    await vi.waitFor(() => expect(text(".facts")).toContain("v4,"));
    /* Unmounted: no listener left behind. */
    unmount(component!);
    component = null;
    setVisibility("visible");
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(gets()).toBe(before + 1);
  });
});

describe("FileViewer: Delete all older versions", () => {
  const V5 = version(5, { same_as_current: true, frees_bytes: 0 });
  const V4 = version(4, { same_as_current: true, frees_bytes: 0 });
  const V3 = version(3, { action: "restored", restored_from: 1, frees_bytes: 0 });
  const SUMMARY = `${BASE}/versions/delete-summary?older_than=v5`;

  function serveHistory(): void {
    serve(entryOf("notes.txt", V5));
    serveText("v5", "five");
    serveText("v3", "three");
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [V5, V4, V3], more: true } }));
  }

  async function openHistory(): Promise<void> {
    await open();
    button("History").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(3));
  }

  it("shows beside the History heading only when there are older versions", async () => {
    serve(entryOf("one.txt", version(1)));
    serveText("v1", "one");
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [version(1)], more: false } }));
    await open();
    button("History").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(1));
    expect(labels($(".history-head")!)).toEqual([]);
    unmount(component!);
    component = null;
    serveHistory();
    await openHistory();
    const remove = button("Delete all older versions");
    expect(remove.closest(".history-head")?.querySelector("h4")?.textContent).toBe("History");
    expect(remove.className).toContain("danger");
    expect(remove.className).toContain("small");
  });

  it("asks with the summary for the version shown as current; cancelling sends nothing, focus kept", async () => {
    blurOnDisable();
    serveHistory();
    on("GET", SUMMARY, () => ({ body: { versions: 4, bytes_freed: 40 * 1024 ** 2, chats_keeping: 2 } }));
    await openHistory();
    /* An old version on show: older_than is still the current one. */
    button("View version 3").click();
    await vi.waitFor(() => expect(document.activeElement).toBe($(".banner p")));
    answer = false;
    const remove = button("Delete all older versions");
    remove.focus();
    remove.click();
    await vi.waitFor(() =>
      expect(questions).toEqual([
        "Delete all 4 older versions of “notes.txt”? This frees 40 MB. The current version stays. This can't be undone. 2 chats keep a copy of some of them; that space is freed when those chats are deleted.",
      ]),
    );
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(calls.some((call) => call.method === "DELETE")).toBe(false);
    expect(calls.filter((call) => call.path.includes("older_than")).map((call) => call.path)).toEqual([SUMMARY]);
    expect(text(".banner p")).toBe("Viewing version 3.");
    expect(document.activeElement).toBe(remove);
    on("GET", SUMMARY, () => ({ body: { versions: 4, bytes_freed: 0, chats_keeping: 0 } }));
    button("Delete all older versions").click();
    await vi.waitFor(() => expect(questions).toHaveLength(2));
    expect(questions[1]).toBe(
      "Delete all 4 older versions of “notes.txt”? The same content is kept elsewhere, so no space is freed. The current version stays. This can't be undone.",
    );
  });

  it("on confirm: deletes below the current one, back to current, refreshed, focus on History, announced", async () => {
    serveHistory();
    on("GET", SUMMARY, () => ({ body: { versions: 4, bytes_freed: 1200, chats_keeping: 0 } }));
    on("DELETE", `${BASE}/versions?older_than=v5`, () => {
      serve(entryOf("notes.txt", V5, { version_count: 1 }));
      on("GET", `${BASE}/versions`, () => ({ body: { versions: [V5], more: false } }));
      return { body: { removed: 4 } };
    });
    await openHistory();
    button("View version 3").click();
    flushSync();
    button("Delete all older versions").click();
    await vi.waitFor(() => expect(onchanged).toHaveBeenCalledTimes(1));
    expect(calls.filter((call) => call.method === "DELETE").map((call) => call.path)).toEqual([
      `${BASE}/versions?older_than=v5`,
    ]);
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(1));
    expect($(".banner")).toBeNull();
    expect($<HTMLAnchorElement>(".actions a.download")?.getAttribute("href")).toBe(`${BASE}/versions/v5/download`);
    expect([...document.querySelectorAll("button")].some((b) => b.textContent?.trim() === "Delete all older versions")).toBe(
      false,
    );
    await vi.waitFor(() => expect(document.activeElement).toBe($("#file-history-title")));
    expect(text('[aria-live="polite"]')).toBe("Deleted 4 older versions.");
  });

  it("is aria-disabled while an action runs, never disabled, so focus stays; a refusal says why", async () => {
    blurOnDisable();
    serveHistory();
    const summary = parked();
    on("GET", SUMMARY, summary.reply);
    await openHistory();
    const remove = button("Delete all older versions");
    remove.focus();
    remove.click();
    flushSync();
    expect([remove.getAttribute("aria-disabled"), remove.disabled]).toEqual(["true", false]);
    expect(button("Delete file").getAttribute("aria-disabled")).toBe("true");
    /* The busy guard: a press meanwhile starts nothing. */
    remove.click();
    button("Delete file").click();
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(calls.filter((call) => call.path.includes("delete-summary"))).toHaveLength(1);
    expect(document.activeElement).toBe(remove);
    summary.settle({ status: 404, body: { detail: "version not found" } });
    await vi.waitFor(() =>
      expect(text('.file-viewer > [role="alert"]')).toBe("Could not delete the older versions: version not found."),
    );
    expect(remove.hasAttribute("aria-disabled")).toBe(false);
    expect(document.activeElement).toBe(remove);
    expect(questions).toEqual([]);
  });

  it("Restore keeps focus while it runs (aria-disabled, never disabled), and a version's Delete meanwhile does nothing", async () => {
    blurOnDisable();
    serveHistory();
    const restoring = parked();
    on("POST", `${BASE}/versions/v3/restore`, restoring.reply);
    await openHistory();
    const restore = button("Restore version 3");
    restore.focus();
    restore.click();
    flushSync();
    expect([restore.getAttribute("aria-disabled"), restore.disabled]).toEqual(["true", false]);
    expect(button("Delete version 4").getAttribute("aria-disabled")).toBe("true");
    button("Delete version 4").click();
    expect(questions).toEqual([]);
    expect(document.activeElement).toBe(restore);
    restoring.settle({ status: 500, body: { detail: "boom" } });
    await vi.waitFor(() => expect(restore.hasAttribute("aria-disabled")).toBe(false));
    expect(document.activeElement).toBe(restore);
  });

  it("a summary of none (deleted elsewhere) asks nothing, re-fetches the entry and History, says so, focus on History", async () => {
    blurOnDisable();
    serveHistory();
    on("GET", SUMMARY, () => {
      serve(entryOf("notes.txt", V5, { version_count: 1 }));
      on("GET", `${BASE}/versions`, () => ({ body: { versions: [V5], more: false } }));
      return { body: { versions: 0, bytes_freed: 0, chats_keeping: 0 } };
    });
    await openHistory();
    button("View version 3").click();
    await vi.waitFor(() => expect(document.activeElement).toBe($(".banner p")));
    const fetched = () =>
      [BASE, `${BASE}/versions`].map((path) => calls.filter((call) => call.method === "GET" && call.path === path).length);
    const before = fetched();
    const remove = button("Delete all older versions");
    remove.focus();
    remove.click();
    await vi.waitFor(() => expect(document.activeElement).toBe($("#file-history-title")));
    expect(questions).toEqual([]);
    expect(calls.some((call) => call.method === "DELETE")).toBe(false);
    expect(fetched().map((n, index) => n - before[index])).toEqual([1, 1]);
    expect(document.querySelectorAll("[data-version]")).toHaveLength(1);
    expect(remove.isConnected).toBe(false);
    expect($(".banner")).toBeNull();
    expect(text('[aria-live="polite"]')).toBe("There are no older versions any more.");
  });

  it("versions deleted elsewhere while it asked: none removed is said as none left, never \"Deleted 0\"", async () => {
    serveHistory();
    on("GET", SUMMARY, () => ({ body: { versions: 2, bytes_freed: 0, chats_keeping: 0 } }));
    on("DELETE", `${BASE}/versions?older_than=v5`, () => {
      serve(entryOf("notes.txt", V5, { version_count: 1 }));
      on("GET", `${BASE}/versions`, () => ({ body: { versions: [V5], more: false } }));
      return { body: { removed: 0 } };
    });
    await openHistory();
    button("Delete all older versions").click();
    await vi.waitFor(() => expect(document.activeElement).toBe($("#file-history-title")));
    expect(questions).toHaveLength(1);
    expect(text('[aria-live="polite"]')).toBe("There are no older versions any more.");
    expect(document.querySelectorAll("[data-version]")).toHaveLength(1);
    expect(onchanged).not.toHaveBeenCalled();
  });

  it("empties the live region as it starts, so the same outcome twice is heard twice", async () => {
    const V2 = version(2, { same_as_current: true, frees_bytes: 0 });
    serve(entryOf("notes.txt", V2));
    serveText("v2", "two");
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [V2, version(1)], more: false } }));
    on("GET", `${BASE}/versions/delete-summary?older_than=v2`, () => ({
      body: { versions: 1, bytes_freed: 0, chats_keeping: 0 },
    }));
    on("DELETE", `${BASE}/versions?older_than=v2`, () => {
      serve(entryOf("notes.txt", V2, { version_count: 1 }));
      on("GET", `${BASE}/versions`, () => ({ body: { versions: [V2], more: false } }));
      return { body: { removed: 1 } };
    });
    component = mount(FileViewerHost, { target: document.body });
    await vi.waitFor(() => expect($(".facts")).not.toBeNull());
    button("History").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(2));
    const live = () => text('[aria-live="polite"]');
    button("Delete all older versions").click();
    await vi.waitFor(() => expect(live()).toBe("Deleted 1 older version."));
    /* An upload lands, so there is one older version again. */
    const V3 = version(3, { same_as_current: true, frees_bytes: 0 });
    serve(entryOf("notes.txt", V3, { version_count: 2 }));
    serveText("v3", "three");
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [V3, V2], more: false } }));
    bump();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(2));
    const summary = parked();
    on("GET", `${BASE}/versions/delete-summary?older_than=v3`, summary.reply);
    on("DELETE", `${BASE}/versions?older_than=v3`, () => ({ body: { removed: 1 } }));
    button("Delete all older versions").click();
    flushSync();
    expect(live()).toBe("");
    summary.settle({ body: { versions: 1, bytes_freed: 0, chats_keeping: 0 } });
    await vi.waitFor(() => expect(live()).toBe("Deleted 1 older version."));
  });
});

describe("FileViewer header", () => {
  it("focuses the heading once it names the file, not while it says Loading…", async () => {
    const entry = parked();
    on("GET", BASE, entry.reply);
    serveText("v1", "x");
    const focusedWith: string[] = [];
    const focus = HTMLElement.prototype.focus;
    vi.spyOn(HTMLElement.prototype, "focus").mockImplementation(function (this: HTMLElement, options?: FocusOptions) {
      if (this.classList.contains("viewer-heading")) focusedWith.push(this.textContent?.trim() ?? "");
      focus.call(this, options);
    });
    component = mount(FileViewer, {
      target: document.body,
      props: { projectId: "p1", fileId: "f1", focusOnMount: true, onclose },
    });
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(text(".viewer-heading")).toBe("Loading…");
    expect(focusedWith).toEqual([]);
    entry.settle({ body: { entry: entryOf("notes.txt", version(1)), path: [] } });
    await vi.waitFor(() => expect(document.activeElement).toBe($(".viewer-heading")));
    expect(focusedWith).toEqual(["notes.txt"]);
  });

  it("focus that went somewhere shown while the file loaded stays there", async () => {
    const entry = parked();
    on("GET", BASE, entry.reply);
    serveText("v1", "x");
    const elsewhere = document.createElement("button");
    document.body.append(elsewhere);
    component = mount(FileViewer, {
      target: document.body,
      props: { projectId: "p1", fileId: "f1", focusOnMount: true, onclose },
    });
    elsewhere.focus();
    entry.settle({ body: { entry: entryOf("notes.txt", version(1)), path: [] } });
    await vi.waitFor(() => expect(text(".viewer-heading")).toBe("notes.txt"));
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(document.activeElement).toBe(elsewhere);
  });

  it("Rename has Save and Cancel buttons, for a pointer or a phone", async () => {
    serve(entryOf("a.md", version(1)));
    serveText("v1", "x");
    on("PUT", "/api/projects/p1/entries/f1", () => ({ body: entryOf("c.md", version(1)) }));
    await open();
    button("Rename").click();
    flushSync();
    await vi.waitFor(() => expect($(".rename input")).not.toBeNull());
    button("Cancel").click();
    flushSync();
    expect($(".rename")).toBeNull();
    await vi.waitFor(() => expect(document.activeElement).toBe($(".viewer-heading")));
    button("Rename").click();
    flushSync();
    await vi.waitFor(() => expect($(".rename input")).not.toBeNull());
    const input = $<HTMLInputElement>(".rename input")!;
    input.value = "c.md";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    button("Save").click();
    await vi.waitFor(() => expect(text(".viewer-heading")).toBe("c.md"));
    expect(calls.filter((call) => call.method === "PUT").map((call) => call.body)).toEqual([{ name: "c.md" }]);
    expect(onchanged).toHaveBeenCalledTimes(1);
  });

  it("Close reports; the heading takes focus when asked; the breadcrumb opens a folder", async () => {
    serve(entryOf("a.md", version(1)), [{ id: "d1", name: "docs" }]);
    serveText("v1", "x");
    await open(true);
    await vi.waitFor(() => expect(document.activeElement).toBe($(".viewer-heading")));
    expect($(".viewer-heading")?.getAttribute("tabindex")).toBe("-1");
    expect([...document.querySelectorAll(".crumbs .crumb")].map((c) => c.textContent)).toEqual(["All files", "docs"]);
    button("docs").click();
    expect(onopenfolder).toHaveBeenCalledWith("d1");
    button("All files").click();
    expect(onopenfolder).toHaveBeenLastCalledWith(null);
    const close = $<HTMLButtonElement>(".file-viewer .close")!;
    expect(close.textContent?.replace(/\s+/g, " ").trim()).toBe("← Close");
    close.click();
    expect(onclose).toHaveBeenCalledTimes(1);
  });

  it("Rename in place: Enter saves and tells the browser; a taken name says so; Escape cancels", async () => {
    serve(entryOf("a.md", version(1)));
    serveText("v1", "x");
    await open();
    button("Rename").click();
    flushSync();
    await vi.waitFor(() => expect(document.activeElement).toBe($(".rename input")));
    const input = $<HTMLInputElement>(".rename input")!;
    expect(input.value).toBe("a.md");
    expect($(".viewer-heading")).toBeNull();
    on("PUT", "/api/projects/p1/entries/f1", () => ({
      status: 409,
      body: { detail: { error: "name_conflict", message: "taken" } },
    }));
    input.value = "b.md";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    await vi.waitFor(() => expect(text(".rename .error")).toBe("Something with that name is already here."));
    expect(input.getAttribute("aria-invalid")).toBe("true");
    expect(input.getAttribute("aria-describedby")).toBe("file-rename-error");
    expect(onchanged).not.toHaveBeenCalled();
    on("PUT", "/api/projects/p1/entries/f1", () => ({ body: entryOf("c.md", version(1)) }));
    input.value = "c.md";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    await vi.waitFor(() => expect(text(".viewer-heading")).toBe("c.md"));
    expect(calls.filter((call) => call.method === "PUT").at(-1)?.body).toEqual({ name: "c.md" });
    expect(onchanged).toHaveBeenCalledTimes(1);
    await vi.waitFor(() => expect(document.activeElement).toBe($(".viewer-heading")));
    button("Rename").click();
    flushSync();
    $(".rename input")!.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    flushSync();
    expect($(".rename")).toBeNull();
    await vi.waitFor(() => expect(document.activeElement).toBe($(".viewer-heading")));
    expect(calls.filter((call) => call.method === "PUT")).toHaveLength(2);
  });

  it("Delete file asks with the summary, then reports the delete; cancelling sends nothing", async () => {
    serve(entryOf("a.md", version(3)));
    serveText("v3", "x");
    on("GET", "/api/projects/p1/entries/f1/delete-summary", () => ({
      body: { files: 1, folders: 0, versions: 3, bytes_freed: 1258291, chats_keeping: 0 },
    }));
    on("DELETE", "/api/projects/p1/entries/f1", () => ({ status: 204 }));
    await open();
    answer = false;
    button("Delete file").click();
    await vi.waitFor(() => expect(questions).toHaveLength(1));
    expect(questions[0]).toBe("Delete “a.md” (3 versions, frees 1.2 MB)? This can't be undone.");
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(calls.some((call) => call.method === "DELETE")).toBe(false);
    expect(ondeleted).not.toHaveBeenCalled();
    answer = true;
    button("Delete file").click();
    await vi.waitFor(() => expect(ondeleted).toHaveBeenCalledWith("f1"));
    expect(calls.filter((call) => call.method === "DELETE").map((call) => call.path)).toEqual([
      "/api/projects/p1/entries/f1",
    ]);
  });

  it("Delete file keeps focus through its summary and a dismissed confirm (aria-disabled, never disabled)", async () => {
    blurOnDisable();
    serve(entryOf("a.md", version(3)));
    serveText("v3", "x");
    const summary = parked();
    on("GET", "/api/projects/p1/entries/f1/delete-summary", summary.reply);
    await open();
    const remove = button("Delete file");
    remove.focus();
    answer = false;
    remove.click();
    flushSync();
    expect([remove.getAttribute("aria-disabled"), remove.disabled]).toEqual(["true", false]);
    remove.click();
    summary.settle({ body: { files: 1, folders: 0, versions: 3, bytes_freed: 0, chats_keeping: 0 } });
    await vi.waitFor(() => expect(remove.hasAttribute("aria-disabled")).toBe(false));
    expect(questions).toHaveLength(1);
    expect(calls.filter((call) => call.path.endsWith("/delete-summary"))).toHaveLength(1);
    expect(document.activeElement).toBe(remove);
  });

  it("a file that is gone says so, with Close and nothing else", async () => {
    await open();
    expect(text(".file-viewer .error")).toBe("This file doesn't exist, or isn't yours.");
    expect($(".file-viewer .close")).not.toBeNull();
    expect($(".actions")).toBeNull();
    expect($(".crumbs")).toBeNull();
    expect($('button[aria-label="Rename"]')).toBeNull();
  });
});

describe("FileViewer: a chat's writing, the preview, Changes and a newer version", () => {
  const PLANNER = { conversation_id: "c7", title: "Planner", number: 3 };

  it("History names the chat that wrote each version, as a link that routes in the app; the facts line too", async () => {
    const V2 = version(2, { action: "edited", writer: PLANNER, frees_bytes: 0 });
    const V1 = version(1, { action: "created", writer: { conversation_id: null, title: null }, undone: true });
    serve(entryOf("notes.txt", V2));
    serveText("v2", "two");
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [V2, V1], more: false } }));
    const onnavigate = vi.fn();
    component = mount(FileViewer, {
      target: document.body,
      props: { projectId: "p1", fileId: "f1", onclose, onchanged, ondeleted, onopenfolder, onnavigate },
    });
    await vi.waitFor(() => expect($(".facts")).not.toBeNull());
    expect(text(".facts")).toBe(`Text · 2.1 KB · v2, ${relativeTime(WHEN)} · by “Planner”`);
    button("History").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(2));
    expect(text('[data-version="v2"] .line')).toBe(`v2 · edited by “Planner” · 2.1 KB · ${relativeTime(WHEN)} current`);
    expect(text('[data-version="v1"] .line')).toBe(`v1 · created by a deleted chat · undone · 2.1 KB · ${relativeTime(WHEN)}`);
    expect($('[data-version="v1"] .line a')).toBeNull();
    const link = $<HTMLAnchorElement>('[data-version="v2"] .line a.chat-link')!;
    expect([link.getAttribute("href"), link.getAttribute("title")]).toEqual(["/c/c7", "Planner"]);
    link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(onnavigate).toHaveBeenCalledWith({ kind: "chat", id: "c7" });
    /* A modified click is the browser's (kept from jsdom's navigation here). */
    onnavigate.mockClear();
    let leftToBrowser = false;
    document.addEventListener(
      "click",
      (event) => {
        leftToBrowser = !event.defaultPrevented;
        event.preventDefault();
      },
      { once: true },
    );
    const opened = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ctrlKey: true });
    $<HTMLAnchorElement>(".facts a.chat-link")!.dispatchEvent(opened);
    expect(onnavigate).not.toHaveBeenCalled();
    expect(leftToBrowser).toBe(true);
  });

  it("a web page opens as its static preview of the version shown, with Source beside it", async () => {
    serve(entryOf("index.html", version(3)));
    serveText("v3", "<p>hi</p>");
    await open();
    const frame = $<HTMLIFrameElement>(".body iframe")!;
    expect(frame.getAttribute("src")).toBe(`${BASE}/versions/v3/preview`);
    expect(frame.getAttribute("sandbox")).toBe("");
    expect([...document.querySelectorAll(".view .chip")].map((chip) => chip.textContent?.trim())).toEqual(["Preview", "Source"]);
    button("Source").click();
    flushSync();
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("<p>hi</p>"));
  });

  it("a drawing opens as an image of its preview; too large, as its source with a line saying so", async () => {
    serve(entryOf("logo.svg", version(1)));
    serveText("v1", "<svg/>");
    await open();
    expect($<HTMLImageElement>(".body .preview-drawing img")?.getAttribute("src")).toBe(`${BASE}/versions/v1/preview`);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    serve(entryOf("logo.svg", version(1, { size: 3 * 1024 ** 2 })));
    await open();
    expect($(".body img")).toBeNull();
    expect(text(".too-large")).toBe("This file is too large to preview (over 1 MB); this is its source.");
  });

  it("a text version with one before it has Changes: the version shown against its previous one, an old version too", async () => {
    const V3 = version(3, { previous_id: "v2", frees_bytes: 0 });
    const V2 = version(2, { previous_id: "v1" });
    const V1 = version(1, { previous_id: null });
    serve(entryOf("notes.txt", V3));
    serveText("v3", "a\nb\nc\n");
    serveText("v2", "a\nc\n");
    serveText("v1", "a\n");
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [V3, V2, V1], more: false } }));
    await open();
    await vi.waitFor(() => expect($("pre.text")).not.toBeNull());
    expect([...document.querySelectorAll(".view .chip")].map((chip) => chip.textContent?.trim())).toEqual(["Text", "Changes"]);
    button("Changes").click();
    flushSync();
    await vi.waitFor(() => expect(text(".diff-summary")).toBe("1 line added."));
    expect(text("ins.diff-line")).toContain("b");
    /* An old version compares with the one before it; the first has none. */
    button("History").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(3));
    button("View version 2").click();
    flushSync();
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("a\nc\n"));
    button("Changes").click();
    flushSync();
    await vi.waitFor(() => expect(text("ins.diff-line")).toContain("c"));
    expect(calls.filter((call) => call.path.endsWith("/v1/text"))).toHaveLength(1);
    button("View version 1").click();
    flushSync();
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("a\n"));
    expect($(".view")).toBeNull();
  });

  it("no Changes for a version that isn't text", async () => {
    serve(entryOf("photo.png", version(2, { reader: "image", format: "PNG", previous_id: "v1" })));
    await open();
    expect($(".view")).toBeNull();
    expect(button.bind(null, "Changes")).toThrow();
  });

  it("a chat's newer version is offered with who wrote it; Show changes compares the version held with it", async () => {
    serve(entryOf("notes.txt", version(5, { frees_bytes: 0 })));
    serveText("v5", "five\n");
    serveText("v6", "five\nsix\n");
    component = mount(FileViewerHost, { target: document.body });
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("five\n"));
    serve(entryOf("notes.txt", version(6, { action: "edited", writer: PLANNER, frees_bytes: 0 })));
    bump();
    await vi.waitFor(() => expect(text(".banner.newer p")).toBe("A newer version exists (version 6, edited by “Planner”)."));
    /* Said once through the viewer's live region, which is there before it changes. */
    expect(text('.file-viewer [aria-live="polite"]')).toBe("A newer version exists (version 6, edited by “Planner”).");
    expect($(".banner.newer a.chat-link")?.getAttribute("href")).toBe("/c/c7");
    expect($("pre.text")?.textContent).toBe("five\n");
    button("Show changes").click();
    flushSync();
    const dialog = $("dialog.changes")!;
    expect(text("#changes-title")).toBe("Changes in notes.txt, version 5 to 6");
    expect(dialog.querySelector<HTMLElement>(".changes-body")!.dataset).toMatchObject({ from: "v5", to: "v6" });
    await vi.waitFor(() => expect(dialog.querySelector(".diff-summary")?.textContent).toBe("1 line added."));
    dialog.querySelector<HTMLButtonElement>("button.close")!.click();
    flushSync();
    expect($("dialog.changes")).toBeNull();
    /* A later refresh with the same latest keeps holding; the version held is still what's read. */
    bump();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect($("pre.text")?.textContent).toBe("five\n");
    expect($(".banner.newer")).not.toBeNull();
  });

  it("a newer version that isn't text is offered with no Show changes (control: both text)", async () => {
    serve(entryOf("notes.txt", version(5, { frees_bytes: 0 })));
    serveText("v5", "five\n");
    component = mount(FileViewerHost, { target: document.body });
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("five\n"));
    serve(entryOf("notes.txt", version(6, { reader: "stored", format: "Binary", frees_bytes: 0 })));
    bump();
    await vi.waitFor(() => expect($(".banner.newer")).not.toBeNull());
    expect(labels($(".banner.newer")!)).toEqual(["Show it"]);
    serve(entryOf("notes.txt", version(7, { frees_bytes: 0 })));
    bump();
    await vi.waitFor(() => expect(text(".banner.newer p")).toContain("version 7"));
    expect(labels($(".banner.newer")!)).toEqual(["Show it", "Show changes"]);
  });

  it("the latest going back to the version held (the newer one taken back) ends the hold", async () => {
    const V5 = version(5, { frees_bytes: 0 });
    serve(entryOf("notes.txt", V5));
    serveText("v5", "five");
    serveText("v6", "six");
    component = mount(FileViewerHost, { target: document.body });
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("five"));
    serve(entryOf("notes.txt", version(6, { frees_bytes: 0 })));
    bump();
    await vi.waitFor(() => expect($(".banner.newer")).not.toBeNull());
    serve(entryOf("notes.txt", V5));
    bump();
    await vi.waitFor(() => expect($(".banner.newer")).toBeNull());
    expect($("pre.text")?.textContent).toBe("five");
    /* Not held any more: a newer version is offered afresh, and said. */
    serve(entryOf("notes.txt", version(7, { frees_bytes: 0 })));
    bump();
    await vi.waitFor(() => expect(text(".banner.newer p")).toContain("version 7"));
    expect(text('.file-viewer [aria-live="polite"]')).toBe("A newer version exists (version 7, uploaded with Replace).");
  });

  it("the version held, deleted from History, gives way to the current one", async () => {
    const V5 = version(5, { frees_bytes: 0 });
    const V6 = version(6, { frees_bytes: 0 });
    serve(entryOf("notes.txt", V5));
    serveText("v5", "five");
    serveText("v6", "six");
    component = mount(FileViewerHost, { target: document.body });
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("five"));
    serve(entryOf("notes.txt", V6));
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [V6, V5], more: false } }));
    bump();
    await vi.waitFor(() => expect($(".banner.newer")).not.toBeNull());
    button("History").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(2));
    on("DELETE", `${BASE}/versions/v5`, () => ({ status: 204 }));
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [V6], more: false } }));
    button("Delete version 5").click();
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("six"));
    expect($(".banner.newer")).toBeNull();
  });

  it("the viewer's own Restore shows its new version at once, with no banner", async () => {
    const V2 = version(2, { frees_bytes: 0 });
    const V1 = version(1);
    const V3 = version(3, { action: "restored", restored_from: 1, frees_bytes: 0 });
    serve(entryOf("notes.txt", V2));
    serveText("v2", "two");
    serveText("v3", "one");
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [V2, V1], more: false } }));
    on("POST", `${BASE}/versions/v1/restore`, () => ({ body: { entry: entryOf("notes.txt", V3) } }));
    await open();
    button("History").click();
    flushSync();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(2));
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [V3, V2, V1], more: false } }));
    button("Restore version 1").click();
    await vi.waitFor(() => expect(text(".facts")).toContain("v3,"));
    expect($(".banner.newer")).toBeNull();
  });
});

describe("FileViewer: hand edit", () => {
  const editor = () => $<HTMLTextAreaElement>("textarea.edit-text");

  function type(value: string): void {
    const area = editor()!;
    area.value = value;
    area.dispatchEvent(new Event("input"));
    flushSync();
  }

  async function editing(textBody = "one\ntwo\n", latest = version(3)): Promise<void> {
    serve(entryOf("notes.txt", latest));
    serveText(latest.id, textBody);
    await open();
    await vi.waitFor(() => expect($("pre.text")).not.toBeNull());
    button("Edit").click();
    await vi.waitFor(() => expect(editor()).not.toBeNull());
  }

  it("is offered only on the current, whole text without old Mac breaks", async () => {
    serve(entryOf("notes.txt", version(3)));
    serveText("v3", "plain\n");
    await open();
    await vi.waitFor(() => expect($("pre.text")).not.toBeNull());
    expect(labels($(".actions")!)).toContain("Edit");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";

    for (const [latest, body, extra] of [
      [version(2, { size: 2 * 1024 ** 2 }), "cut", { truncated: true }],
      [version(2), "old\rmac\r", {}],
    ] as const) {
      serve(entryOf("notes.txt", latest));
      serveText("v2", body, extra);
      await open();
      await vi.waitFor(() => expect($("pre.text")).not.toBeNull());
      expect(labels($(".actions")!)).not.toContain("Edit");
      unmount(component!);
      component = null;
      document.body.innerHTML = "";
    }

    serve(entryOf("photo.png", version(1, { reader: "image", format: "PNG" })));
    await open();
    expect(labels($(".actions")!)).not.toContain("Edit");
  });

  it("is not offered on an older version being viewed", async () => {
    const V3 = version(3, { same_as_current: true });
    const V2 = version(2);
    serve(entryOf("notes.txt", V3));
    serveText("v3", "three");
    serveText("v2", "two");
    on("GET", `${BASE}/versions`, () => ({ body: { versions: [V3, V2], more: false } }));
    await open();
    await vi.waitFor(() => expect(labels($(".actions")!)).toContain("Edit"));
    button("History").click();
    await vi.waitFor(() => expect(document.querySelectorAll("[data-version]")).toHaveLength(2));
    button("View", row("v2")).click();
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("two"));
    expect(labels($(".actions")!)).not.toContain("Edit");
  });

  it("a CRLF text opened and left at once is not dirty and asks nothing", async () => {
    await editing("one\r\ntwo\r\n");
    expect(editor()!.value).toBe("one\ntwo\n");
    expect(button("Save").disabled).toBe(true);
    button("Cancel").click();
    flushSync();
    expect(questions).toEqual([]);
    expect(editor()).toBeNull();
    expect(leaveGuarded()).toBe(false);
  });

  it("autocorrection is off and lines don't wrap", async () => {
    await editing();
    const area = editor()!;
    expect(
      ["spellcheck", "autocomplete", "autocapitalize", "autocorrect", "wrap"].map((name) => area.getAttribute(name)),
    ).toEqual(["false", "off", "off", "off", "off"]);
  });

  it("Save sends the text on the version edited and shows the new one", async () => {
    await editing();
    type("one\nTWO\n");
    const saved = entryOf("notes.txt", version(4, { action: "hand_edited" }));
    on("PUT", `${BASE}/text`, () => ({ status: 201, body: { outcome: "edited", entry: saved } }));
    serveText("v4", "one\nTWO\n");
    button("Save").click();
    await vi.waitFor(() => expect(editor()).toBeNull());
    expect(calls.find((call) => call.method === "PUT")?.body).toEqual({
      text: "one\nTWO\n",
      base_version_id: "v3",
    });
    expect(text(".sr-only")).toBe("Saved as version 4.");
    expect(onchanged).toHaveBeenCalledTimes(1);
    await vi.waitFor(() => expect($("pre.text")?.textContent).toBe("one\nTWO\n"));
    expect(text(".facts")).toContain("v4,");
    expect(leaveGuarded()).toBe(false);
  });

  it("an unchanged answer says so and changes nothing", async () => {
    await editing();
    type("one\ntwo\n ");
    on("PUT", `${BASE}/text`, () => ({ status: 200, body: { outcome: "unchanged", entry: entryOf("notes.txt", version(3)) } }));
    button("Save").click();
    await vi.waitFor(() => expect(editor()).toBeNull());
    expect(text(".sr-only")).toBe("No changes to save.");
    expect(onchanged).not.toHaveBeenCalled();
  });

  it("changed since: the text stays, Show changes compares, Overwrite saves on the latest after asking", async () => {
    await editing();
    type("mine\n");
    const theirs = version(4);
    on("PUT", `${BASE}/text`, () => ({
      status: 409,
      body: { detail: { error: "changed_since", message: "x", entry: entryOf("notes.txt", theirs) } },
    }));
    button("Save").click();
    await vi.waitFor(() => expect($(".banner.conflict")).not.toBeNull());
    expect(text(".banner.conflict p")).toBe(
      "This file changed since you started editing (version 4, uploaded with Replace).",
    );
    expect(editor()!.value).toBe("mine\n");
    serveText("v4", "theirs\n");
    button("Show changes").click();
    await vi.waitFor(() => expect($("dialog.changes")).not.toBeNull());
    expect($<HTMLElement>("dialog.changes .changes-body")!.dataset).toMatchObject({ from: "v3", to: "v4" });
    $<HTMLButtonElement>("dialog.changes button.close")!.click();
    flushSync();

    answer = false;
    const asked = questions.length;
    button("Overwrite").click();
    expect(questions.slice(asked)).toEqual([
      "Save your text as the newest version, over version 4? Version 4 stays in History.",
    ]);
    expect(calls.filter((call) => call.method === "PUT")).toHaveLength(1);
    answer = true;
    const saved = entryOf("notes.txt", version(5, { action: "hand_edited" }));
    on("PUT", `${BASE}/text`, () => ({ status: 201, body: { outcome: "edited", entry: saved } }));
    serveText("v5", "mine\n");
    button("Overwrite").click();
    await vi.waitFor(() => expect(editor()).toBeNull());
    expect(questions).toHaveLength(asked + 2);
    expect(calls.filter((call) => call.method === "PUT").at(-1)?.body).toEqual({
      text: "mine\n",
      base_version_id: "v4",
    });
  });

  it("Overwrite refused for old Mac breaks, gone, or moved again keeps the text", async () => {
    await editing();
    type("mine\n");
    const conflict = (n: number) => ({
      status: 409,
      body: { detail: { error: "changed_since", message: "x", entry: entryOf("notes.txt", version(n)) } },
    });
    on("PUT", `${BASE}/text`, () => conflict(4));
    button("Save").click();
    await vi.waitFor(() => expect($(".banner.conflict")).not.toBeNull());
    answer = true;

    const refusals = [
      { status: 422, body: { detail: { error: "bare_cr", message: "This file uses old Mac line breaks." } } },
      { status: 404, body: { detail: "file not found" } },
    ];
    const puts = () => calls.filter((call) => call.method === "PUT").length;
    async function overwriteOnce(): Promise<void> {
      const before = puts();
      button("Overwrite").click();
      await vi.waitFor(() => expect(puts()).toBe(before + 1));
      await vi.waitFor(() => expect(button("Overwrite").disabled).toBe(false));
    }
    for (const refusal of refusals) {
      on("PUT", `${BASE}/text`, () => refusal);
      await overwriteOnce();
      expect(text(".body .error")).not.toBe("");
      expect(editor()!.value).toBe("mine\n");
      expect(leaveGuarded()).toBe(true);
    }

    on("PUT", `${BASE}/text`, () => conflict(5));
    await overwriteOnce();
    expect(text(".banner.conflict p")).toContain("version 5");
    expect(editor()!.value).toBe("mine\n");
    expect(calls.filter((call) => call.method === "PUT").map((call) => call.body)).toEqual([
      { text: "mine\n", base_version_id: "v3" },
      { text: "mine\n", base_version_id: "v4" },
      { text: "mine\n", base_version_id: "v4" },
      { text: "mine\n", base_version_id: "v4" },
    ]);
  });

  it("any other refusal keeps the text and says why", async () => {
    await editing();
    type("mine\n");
    on("PUT", `${BASE}/text`, () => ({
      status: 507,
      body: { detail: { error: "quota_exceeded", message: "Only 1 KB of your 1 MB is left." } },
    }));
    button("Save").click();
    await vi.waitFor(() => expect(text(".body .error")).toBe("Only 1 KB of your 1 MB is left."));
    expect(editor()!.value).toBe("mine\n");
    expect(leaveGuarded()).toBe(true);
  });

  it("Cancel with changes asks once; declining keeps them", async () => {
    await editing();
    type("mine\n");
    answer = false;
    button("Cancel").click();
    flushSync();
    expect(questions).toEqual(["Discard your changes to notes.txt?"]);
    expect(editor()!.value).toBe("mine\n");
    answer = true;
    button("Cancel").click();
    flushSync();
    expect(editor()).toBeNull();
    expect(questions).toHaveLength(2);
  });

  it("the leave guard asks only while dirty, and goes with the editor", async () => {
    await editing();
    expect(leaveGuarded()).toBe(true);
    expect(mayLeave()).toBe(true);
    type("mine\n");
    answer = false;
    expect(mayLeave()).toBe(false);
    expect(questions).toEqual(["Discard your changes to notes.txt?"]);
    const unload = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(unload);
    expect(unload.defaultPrevented).toBe(true);
    unmount(component!);
    component = null;
    expect(leaveGuarded()).toBe(false);
    const after = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(after);
    expect(after.defaultPrevented).toBe(false);
  });

  it("a leave accepted while the viewer stays asks again once more is typed", async () => {
    await editing();
    type("mine\n");
    answer = true;
    expect(mayLeave()).toBe(true);
    expect(mayLeave()).toBe(true);
    expect(questions).toEqual(["Discard your changes to notes.txt?"]);
    expect(leaveGuarded()).toBe(true);
    type("mine, more\n");
    answer = false;
    expect(mayLeave()).toBe(false);
    expect(questions).toHaveLength(2);
    expect(editor()!.value).toBe("mine, more\n");
  });

  it("a refresh while editing never re-seeds the text; a file gone elsewhere keeps it", async () => {
    serve(entryOf("notes.txt", version(3)));
    serveText("v3", "one\n");
    component = mount(FileViewerHost, { target: document.body });
    await vi.waitFor(() => expect($("pre.text")).not.toBeNull());
    button("Edit").click();
    await vi.waitFor(() => expect(editor()).not.toBeNull());
    type("mine\n");
    serve(entryOf("notes.txt", version(4)));
    serveText("v4", "theirs\n");
    bump();
    await vi.waitFor(() => expect($(".banner.newer")).not.toBeNull());
    expect(editor()!.value).toBe("mine\n");
    on("GET", BASE, () => ({ status: 404, body: { detail: "file not found" } }));
    bump();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(editor()!.value).toBe("mine\n");
    expect(document.body.textContent).not.toContain("This file doesn't exist");
  });
});
