/* PasswordInput: the Show/Hide toggle. Shown is a text field, so the
 * spell-check, capitalise and correct attributes must hold in both states,
 * and the field must be a password field again by the time its form's
 * submit handler runs (the handler is what sends it). */
import { afterEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import Host from "./PasswordInputHost.test.svelte";

let component: Record<string, unknown> | null = null;

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

function render(props: Record<string, unknown> = {}): {
  input: HTMLInputElement;
  toggle: HTMLButtonElement;
  onsubmit: ReturnType<typeof vi.fn>;
} {
  const onsubmit = vi.fn();
  component = mount(Host, { target: document.body, props: { onsubmit, ...props } });
  flushSync();
  return {
    input: document.querySelector("input") as HTMLInputElement,
    toggle: document.querySelector("button.toggle") as HTMLButtonElement,
    onsubmit,
  };
}

function type(input: HTMLInputElement, text: string): void {
  input.value = text;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

describe("PasswordInput", () => {
  it("starts hidden with a Show toggle", () => {
    const { input, toggle } = render();
    expect(input.type).toBe("password");
    expect(toggle.getAttribute("aria-label")).toBe("Show password");
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
    expect(toggle.type).toBe("button");
  });

  it("keeps spell checking, capitalising and correcting off when shown or hidden", () => {
    const { input, toggle } = render();
    for (const _ of [0, 1]) {
      expect(input.getAttribute("spellcheck")).toBe("false");
      expect(input.getAttribute("autocapitalize")).toBe("off");
      expect(input.getAttribute("autocorrect")).toBe("off");
      expect(input.getAttribute("autocomplete")).toBe("new-password");
      toggle.click();
      flushSync();
    }
  });

  it("shows and hides, keeping focus and the caret", () => {
    const { input, toggle } = render();
    type(input, "correct horse");
    input.focus();
    input.setSelectionRange(3, 5);
    toggle.click();
    flushSync();
    expect(input.type).toBe("text");
    expect(toggle.getAttribute("aria-label")).toBe("Hide password");
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
    expect(document.activeElement).toBe(input);
    expect([input.selectionStart, input.selectionEnd]).toEqual([3, 5]);
    toggle.click();
    flushSync();
    expect(input.type).toBe("password");
  });

  it("never submits the form itself", () => {
    const { input, toggle, onsubmit } = render();
    type(input, "correct horse");
    toggle.click();
    flushSync();
    expect(onsubmit).not.toHaveBeenCalled();
  });

  it("is a password field again when the form's handler runs", () => {
    const { input, toggle, onsubmit } = render();
    type(input, "correct horse");
    toggle.click();
    flushSync();
    (document.querySelector("form") as HTMLFormElement).requestSubmit();
    expect(onsubmit).toHaveBeenCalledWith("password");
    flushSync();
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
  });

  it("hides again when emptied", () => {
    const { input, toggle } = render();
    type(input, "correct horse");
    toggle.click();
    flushSync();
    type(input, "");
    expect(input.type).toBe("password");
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
  });

  it("starts hidden again on a fresh mount", () => {
    const first = render();
    type(first.input, "correct horse");
    first.toggle.click();
    flushSync();
    unmount(component as Record<string, unknown>);
    component = null;
    const { input } = render({ value: "correct horse" });
    expect(input.type).toBe("password");
  });
});
