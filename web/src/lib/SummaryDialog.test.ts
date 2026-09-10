/* The compaction summary viewer: a native <dialog> opened with
 * showModal(), showing the exact summary text, when it was made and the
 * caveats; closed by Escape (the dialog's `cancel`), a backdrop click or
 * the Close button, each reporting `onclose` exactly once. Since M4b it is
 * a thin use of the shared Dialog shell, and these tests pin that the
 * behaviour survived the extraction. jsdom has no showModal/close, so the
 * test installs a minimal pair that toggles the `open` attribute and fires
 * `close` the way the platform does. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import SummaryDialog from "./SummaryDialog.svelte";

const SUMMARY = {
  text: "The user asked about A.\n\nThe assistant answered B; C stays open.",
  upto_message_id: "a1",
  created_at: "2026-09-05T10:20:30Z",
};

let component: Record<string, unknown> | null = null;
let onclose = vi.fn();
const calls = { showModal: 0 };

function dialog(): HTMLDialogElement {
  const el = document.querySelector<HTMLDialogElement>("dialog.summary");
  if (el === null) throw new Error("no dialog");
  return el;
}

beforeEach(() => {
  document.body.innerHTML = "";
  onclose = vi.fn();
  calls.showModal = 0;
  const proto = HTMLDialogElement.prototype as unknown as Record<string, unknown>;
  proto.showModal = function (this: HTMLDialogElement) {
    calls.showModal += 1;
    this.setAttribute("open", "");
  };
  proto.close = function (this: HTMLDialogElement) {
    if (!this.hasAttribute("open")) return;
    this.removeAttribute("open");
    this.dispatchEvent(new Event("close"));
  };
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  const proto = HTMLDialogElement.prototype as unknown as Record<string, unknown>;
  delete proto.showModal;
  delete proto.close;
});

function open(): void {
  component = mount(SummaryDialog, {
    target: document.body,
    props: { summary: SUMMARY, onclose },
  });
  flushSync();
}

describe("SummaryDialog", () => {
  it("opens modally on mount with the exact text, the time and the caveats", () => {
    open();
    expect(calls.showModal).toBe(1);
    expect(dialog().hasAttribute("open")).toBe(true);
    expect(dialog().querySelector(".text")?.textContent).toBe(SUMMARY.text);
    expect(dialog().querySelector(".meta")?.textContent).toContain("Compacted ");
    expect(dialog().querySelector(".meta")?.textContent).toContain(
      new Date(SUMMARY.created_at).toLocaleString(),
    );
    expect(dialog().querySelector(".caveat")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Compaction spent a generation; images above the seam are no longer sent.",
    );
    expect(dialog().getAttribute("aria-labelledby")).toBe("summary-title");
    /* Built on the shared shell. */
    expect(dialog().classList.contains("dialog")).toBe(true);
    expect(document.getElementById("summary-title")?.textContent).toBe("Summary");
    /* No URL: a read-only viewer leaves history alone. */
    expect(location.pathname).toBe("/");
  });

  it("the Close button closes and reports once", () => {
    open();
    (dialog().querySelector('button[aria-label="Close"]') as HTMLButtonElement).click();
    flushSync();
    expect(dialog().hasAttribute("open")).toBe(false);
    expect(onclose).toHaveBeenCalledTimes(1);
  });

  it("Escape (the dialog's cancel) closes and reports once", () => {
    open();
    dialog().dispatchEvent(new Event("cancel", { cancelable: true }));
    flushSync();
    expect(dialog().hasAttribute("open")).toBe(false);
    expect(onclose).toHaveBeenCalledTimes(1);
  });

  it("a click on the backdrop closes; a click inside the sheet does not", () => {
    open();
    /* Inside: the text block. */
    (dialog().querySelector(".text") as HTMLElement).click();
    flushSync();
    expect(dialog().hasAttribute("open")).toBe(true);
    expect(onclose).not.toHaveBeenCalled();
    /* The backdrop is a click whose target is the dialog element itself. */
    dialog().dispatchEvent(new MouseEvent("click", { bubbles: true }));
    flushSync();
    expect(dialog().hasAttribute("open")).toBe(false);
    expect(onclose).toHaveBeenCalledTimes(1);
  });

  it("without showModal (an older DOM) it still renders open", () => {
    const proto = HTMLDialogElement.prototype as unknown as Record<string, unknown>;
    delete proto.showModal;
    delete proto.close;
    open();
    expect(dialog().hasAttribute("open")).toBe(true);
    (dialog().querySelector('button[aria-label="Close"]') as HTMLButtonElement).click();
    flushSync();
    expect(dialog().hasAttribute("open")).toBe(false);
    expect(onclose).toHaveBeenCalledTimes(1);
  });
});
