/* The one-page PDF viewer (M8.6): opens at `start`, the arrows and the
 * arrow keys move and disable at the ends, the readout follows, the page is
 * a new-tab link to its own image, the header downloads the original. A
 * project PDF's pages are the pictures made for the chat, Download PDF the
 * original version, and its version line tops the body. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { Attachment, AttachmentProject } from "./api";

const state = vi.hoisted(() => ({ fileGets: [] as string[], folders: [] as string[], name: "deck.pdf" }));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      files: {
        ...actual.api.files,
        get: async (projectId: string, fileId: string) => {
          state.fileGets.push(`${projectId}/${fileId}`);
          return { entry: { id: fileId, name: state.name }, path: state.folders.map((name, i) => ({ id: `d${i}`, name })) };
        },
      },
    },
  };
});

import PdfViewer from "./PdfViewer.svelte";

const doc = { id: "d1", kind: "document" as const, filename: "deck.pdf", mime: "application/pdf", size: 9, source_id: null, page: null };
const pages = [1, 2, 3].map((n) => ({ id: `p${n}`, kind: "image" as const, filename: `deck p${n}.png`, mime: "image/png", size: 1, source_id: "d1", page: n }));

let component: Record<string, unknown> | null = null;

function open(
  start?: number,
  list: Attachment[] = pages,
  document_: Attachment = doc,
  onnavigate?: (route: unknown) => void,
): ReturnType<typeof vi.fn> {
  const onclose = vi.fn();
  component = mount(PdfViewer, { target: document.body, props: { document: document_, pages: list, start, onclose, onnavigate } });
  flushSync();
  return onclose;
}

/* The version line's GET lands. */
async function landed(): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, 0));
  flushSync();
}

beforeEach(() => {
  state.fileGets = [];
  state.folders = [];
  state.name = "deck.pdf";
});

function dialog(): HTMLDialogElement {
  const el = document.querySelector<HTMLDialogElement>("dialog.pdf");
  if (el === null) throw new Error("no dialog");
  return el;
}

const readout = () => dialog().querySelector(".readout")?.textContent;
const arrow = (label: string) => dialog().querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`)!;

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("PdfViewer", () => {
  it("opens at the start page with the page as a new-tab link and the original downloadable", () => {
    open(2);
    expect(document.getElementById("pdf-title")?.textContent).toBe("deck.pdf");
    expect(readout()).toBe("Page 2 of 3");
    const sheet = dialog().querySelector<HTMLAnchorElement>("a.sheet");
    expect(sheet?.getAttribute("href")).toBe("/api/attachments/p2");
    expect(sheet?.getAttribute("target")).toBe("_blank");
    expect(sheet?.querySelector("img")?.getAttribute("src")).toBe("/api/attachments/p2");
    const download = dialog().querySelector<HTMLAnchorElement>("header a.download");
    expect(download?.getAttribute("href")).toBe("/api/attachments/d1");
    expect(download?.getAttribute("download")).toBe("deck.pdf");
    expect(download?.textContent).toContain("Download PDF");
  });

  it("arrows and arrow keys move; the ends disable; an out-of-range start clamps", () => {
    open(99);
    expect(readout()).toBe("Page 3 of 3");
    expect(arrow("Next page").disabled).toBe(true);
    expect(arrow("Previous page").disabled).toBe(false);
    arrow("Previous page").click();
    flushSync();
    expect(readout()).toBe("Page 2 of 3");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft" }));
    flushSync();
    expect(readout()).toBe("Page 1 of 3");
    expect(arrow("Previous page").disabled).toBe(true);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft" }));
    flushSync();
    expect(readout()).toBe("Page 1 of 3");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight" }));
    flushSync();
    expect(readout()).toBe("Page 2 of 3");
    expect(dialog().querySelector("a.sheet")?.getAttribute("href")).toBe("/api/attachments/p2");
  });

  it("no pages: a note instead of a stage; Close reports once", () => {
    const onclose = open(1, []);
    expect(dialog().querySelector(".state")?.textContent).toBe("This PDF has no pages to show.");
    expect(dialog().querySelector("a.sheet")).toBeNull();
    (dialog().querySelector('button[aria-label="Close"]') as HTMLButtonElement).click();
    flushSync();
    expect(onclose).toHaveBeenCalledTimes(1);
  });

  it("a project PDF: the path in the header, the pages the pictures made for the chat, Download PDF the original under its base name", async () => {
    /* The file is where it was attached: nothing is said about where it is now. */
    state.folders = ["reports"];
    const project: AttachmentProject = { project_id: "p1", file_id: "f1", number: 2, latest: 2, newer: false };
    open(1, pages, { ...doc, filename: "reports/deck.pdf", project });
    await landed();
    expect(state.fileGets).toEqual(["p1/f1"]);
    expect(document.getElementById("pdf-title")?.textContent).toBe("reports/deck.pdf");
    expect(dialog().querySelector(".sheet img")?.getAttribute("src")).toBe("/api/attachments/p1");
    const download = dialog().querySelector<HTMLAnchorElement>("header a.download")!;
    expect(download.getAttribute("href")).toBe("/api/attachments/d1");
    expect(download.getAttribute("download")).toBe("deck.pdf");
    const line = dialog().querySelector(".version-line")!;
    expect(line.textContent?.trim()).toBe("Sent as version 2, the current version.");
    expect(line.querySelector(".now")).toBeNull();
    expect(line.compareDocumentPosition(dialog().querySelector(".stage")!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("a project PDF moved since: its line says where it is now; a Simple PDF has no line and asks nothing", async () => {
    state.fileGets = [];
    state.folders = ["archive"];
    state.name = "deck.pdf";
    const project: AttachmentProject = { project_id: "p1", file_id: "f1", number: 1, latest: 3, newer: true };
    open(1, pages, { ...doc, filename: "reports/deck.pdf", project });
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
    expect(dialog().querySelector(".version-line")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "A newer version exists (version 3). Open it in Files Now “archive/deck.pdf”.",
    );
    expect(state.fileGets).toEqual(["p1/f1"]);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.fileGets = [];
    open(1);
    expect(dialog().querySelector(".version-line")).toBeNull();
    expect(state.fileGets).toEqual([]);
  });

  it("Open it in Files closes the viewer, then navigates in the app", async () => {
    const calls: string[] = [];
    const onnavigate = vi.fn(() => calls.push("navigate"));
    const project: AttachmentProject = { project_id: "p1", file_id: "f1", number: 1, latest: 3, newer: true };
    const onclose = open(1, pages, { ...doc, filename: "deck.pdf", project }, onnavigate);
    onclose.mockImplementation(() => calls.push("close"));
    await landed();
    const link = [...dialog().querySelectorAll<HTMLAnchorElement>(".version-line a")].find(
      (a) => a.textContent === "Open it in Files",
    )!;
    expect(link.getAttribute("href")).toBe("/p/p1/files/f1");
    const click = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    link.dispatchEvent(click);
    expect(click.defaultPrevented).toBe(true);
    expect(calls).toEqual(["close", "navigate"]);
    expect(onnavigate).toHaveBeenCalledWith({ kind: "project", id: "p1", file: "f1" });
  });
});

describe("PdfViewer: a tool's pages, only some of the PDF", () => {
  const toolDoc = { ...doc, origin: "tool" as const, page_total: 200 };
  const held = (numbers: number[]) =>
    numbers.map((n) => ({ id: `p${n}`, kind: "image" as const, filename: `deck p${n}.png`, mime: "image/png", size: 1, source_id: "d1", page: n, origin: "tool" as const }));
  const partial = () => dialog().querySelector(".partial")?.textContent?.replace(/\s+/g, " ").trim() ?? null;

  it("opens at the page asked for, reads out its real number of the PDF's count, and says which pages were shown", () => {
    open(6, held([5, 6, 7, 8]), toolDoc);
    expect(readout()).toBe("Page 6 of 200");
    expect(dialog().querySelector(".sheet img")?.getAttribute("alt")).toBe("Page 6 of 200");
    expect(dialog().querySelector("a.sheet")?.getAttribute("href")).toBe("/api/attachments/p6");
    expect(partial()).toBe("Shown to the model: pages 5–8 of 200.");
    /* The line comes before the page. */
    expect(dialog().querySelector(".partial")!.compareDocumentPosition(dialog().querySelector(".stage")!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("the arrows and keys walk the pages held, skipping the rest, and stop at the ends", () => {
    open(1, held([1, 4, 9]), { ...toolDoc, page_total: 1234 });
    expect(readout()).toBe("Page 1 of 1,234");
    expect(arrow("Previous page").disabled).toBe(true);
    arrow("Next page").click();
    flushSync();
    expect(readout()).toBe("Page 4 of 1,234");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight" }));
    flushSync();
    expect(readout()).toBe("Page 9 of 1,234");
    expect(dialog().querySelector("a.sheet")?.getAttribute("href")).toBe("/api/attachments/p9");
    expect(arrow("Next page").disabled).toBe(true);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight" }));
    flushSync();
    expect(readout()).toBe("Page 9 of 1,234");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft" }));
    flushSync();
    expect(readout()).toBe("Page 4 of 1,234");
    expect(partial()).toBe("Shown to the model: pages 1, 4, 9 of 1,234.");
  });

  it("a start between the pages held opens at the next one; past them, at the last", () => {
    open(2, held([1, 4, 9]), toolDoc);
    expect(readout()).toBe("Page 4 of 200");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    open(50, held([1, 4, 9]), toolDoc);
    expect(readout()).toBe("Page 9 of 200");
  });

  it("without the PDF's count: the real number alone, never a count made from the pages held", () => {
    open(1, held([1, 2, 3, 4]), { ...doc, origin: "tool" as const });
    expect(readout()).toBe("Page 1");
    expect(partial()).toBe("Shown to the model: pages 1–4.");
    arrow("Next page").click();
    flushSync();
    expect(readout()).toBe("Page 2");
  });

  it("a tool's view of a whole PDF reads like an attachment's (control)", () => {
    open(1, held([1, 2, 3]), { ...toolDoc, page_total: 3 });
    expect(readout()).toBe("Page 1 of 3");
    expect(partial()).toBeNull();
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    open(2);
    expect(readout()).toBe("Page 2 of 3");
    expect(partial()).toBeNull();
  });
});
