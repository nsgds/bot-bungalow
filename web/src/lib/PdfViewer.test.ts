/* The one-page PDF viewer (M8.6): opens at `start`, the arrows and the
 * arrow keys move and disable at the ends, the readout follows, the page is
 * a new-tab link to its own image, the header downloads the original. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import PdfViewer from "./PdfViewer.svelte";

const doc = { id: "d1", kind: "document" as const, filename: "deck.pdf", mime: "application/pdf", size: 9, source_id: null, page: null };
const pages = [1, 2, 3].map((n) => ({ id: `p${n}`, kind: "image" as const, filename: `deck p${n}.png`, mime: "image/png", size: 1, source_id: "d1", page: n }));

let component: Record<string, unknown> | null = null;

function open(start?: number, list = pages): ReturnType<typeof vi.fn> {
  const onclose = vi.fn();
  component = mount(PdfViewer, { target: document.body, props: { document: doc, pages: list, start, onclose } });
  flushSync();
  return onclose;
}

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
});
