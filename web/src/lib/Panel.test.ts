/* The non-modal panel shell: opened with show() (never showModal),
 * Escape and × call onclose, focus lands on × when it opens, and the
 * content renders inside the body. */
import { flushSync, mount, unmount } from "svelte";
import { afterEach, describe, expect, it, vi } from "vitest";

import Panel from "./Panel.svelte";
import PanelHost from "./PanelHost.test.svelte";

let component: Record<string, unknown> | null = null;

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("Panel", () => {
  it("opens non-modally, focuses its Hide button, and hides on × and on Escape", () => {
    const onclose = vi.fn();
    const showModal = vi.fn();
    const show = vi.fn(function (this: HTMLDialogElement) {
      this.setAttribute("open", "");
    });
    Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, value: showModal });
    Object.defineProperty(HTMLDialogElement.prototype, "show", { configurable: true, value: show });
    try {
      component = mount(PanelHost, { target: document.body, props: { onclose } });
      flushSync();
      const dialog = document.querySelector<HTMLDialogElement>("dialog.panel.test-panel")!;
      expect(dialog).not.toBeNull();
      expect(show).toHaveBeenCalledTimes(1);
      expect(showModal).not.toHaveBeenCalled();
      expect(dialog.hasAttribute("open")).toBe(true);
      expect(dialog.getAttribute("aria-labelledby")).toBe("test-panel-title");
      expect(document.getElementById("test-panel-title")?.textContent).toBe("A title");
      expect(dialog.querySelector(".body")?.textContent).toContain("hello");
      const hide = dialog.querySelector<HTMLButtonElement>('[aria-label="Hide"]')!;
      expect(document.activeElement).toBe(hide);
      hide.click();
      expect(onclose).toHaveBeenCalledTimes(1);
      dialog.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      expect(onclose).toHaveBeenCalledTimes(2);
      /* Other keys are not close. */
      dialog.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
      expect(onclose).toHaveBeenCalledTimes(2);
    } finally {
      delete (HTMLDialogElement.prototype as { showModal?: unknown }).showModal;
      delete (HTMLDialogElement.prototype as { show?: unknown }).show;
    }
    void Panel;
  });
});
