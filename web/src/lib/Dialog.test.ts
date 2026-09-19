/* The shared modal shell: a native <dialog> opened with showModal()
 * on mount, labelled from `name`, rendering the body snippet and the
 * optional header actions; closed by Escape (the dialog's `cancel`), a
 * backdrop click or the Close button, each reporting `onclose` exactly
 * once; no URL. jsdom has no showModal/close, so the test installs a
 * minimal pair that toggles the `open` attribute and fires `close` the way
 * the platform does. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createRawSnippet, flushSync, mount, unmount } from "svelte";
import Dialog from "./Dialog.svelte";

const body = createRawSnippet(() => ({ render: () => `<p class="content">The body.</p>` }));
const actions = createRawSnippet(() => ({ render: () => `<a class="extra" href="/x">Extra</a>` }));

let component: Record<string, unknown> | null = null;
let onclose = vi.fn();
const calls = { showModal: 0 };

function dialog(): HTMLDialogElement {
  const el = document.querySelector<HTMLDialogElement>("dialog.demo");
  if (el === null) throw new Error("no dialog");
  return el;
}

function installDialogApi(): void {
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
}

function removeDialogApi(): void {
  const proto = HTMLDialogElement.prototype as unknown as Record<string, unknown>;
  delete proto.showModal;
  delete proto.close;
}

beforeEach(() => {
  document.body.innerHTML = "";
  onclose = vi.fn();
  calls.showModal = 0;
  installDialogApi();
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  removeDialogApi();
});

function open(props: Record<string, unknown> = {}): void {
  component = mount(Dialog, {
    target: document.body,
    props: { name: "demo", title: "Demo", onclose, children: body, ...props },
  });
  flushSync();
}

describe("Dialog", () => {
  it("opens modally on mount, labelled from its name, with the body and the header actions", () => {
    open({ actions });
    expect(calls.showModal).toBe(1);
    expect(dialog().hasAttribute("open")).toBe(true);
    expect(dialog().classList.contains("dialog")).toBe(true);
    expect(dialog().getAttribute("aria-labelledby")).toBe("demo-title");
    expect(document.getElementById("demo-title")?.textContent).toBe("Demo");
    expect(dialog().querySelector(".content")?.textContent).toBe("The body.");
    /* Actions sit in the header, before Close; Close is an inline SVG icon. */
    const header = dialog().querySelector("header");
    const extra = header?.querySelector(".extra");
    const close = header?.querySelector('button[aria-label="Close"]');
    expect(extra).not.toBeNull();
    expect(close).not.toBeNull();
    expect(extra!.compareDocumentPosition(close!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(close?.querySelector("svg")).not.toBeNull();
    /* Both in one group after the title, so a narrow header wraps them
     * together (M8.13). */
    const tools = header?.querySelector(".tools");
    expect(Array.from(tools?.children ?? [])).toEqual([extra, close]);
    /* No URL: a read-only viewer leaves history alone. */
    expect(location.pathname).toBe("/");
  });

  it("control: without actions the header holds the title and Close only", () => {
    open();
    const header = dialog().querySelector("header");
    expect(header?.querySelector(".extra")).toBeNull();
    expect(header?.children).toHaveLength(2);
    expect(header?.querySelector(".tools")?.children).toHaveLength(1);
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
    (dialog().querySelector(".content") as HTMLElement).click();
    flushSync();
    expect(dialog().hasAttribute("open")).toBe(true);
    expect(onclose).not.toHaveBeenCalled();
    /* The backdrop is a click whose target is the dialog element itself. */
    dialog().dispatchEvent(new MouseEvent("click", { bubbles: true }));
    flushSync();
    expect(dialog().hasAttribute("open")).toBe(false);
    expect(onclose).toHaveBeenCalledTimes(1);
  });

  it("without showModal (an older DOM) it still renders open and closes", () => {
    removeDialogApi();
    open();
    expect(dialog().hasAttribute("open")).toBe(true);
    (dialog().querySelector('button[aria-label="Close"]') as HTMLButtonElement).click();
    flushSync();
    expect(dialog().hasAttribute("open")).toBe(false);
    expect(onclose).toHaveBeenCalledTimes(1);
  });
});
