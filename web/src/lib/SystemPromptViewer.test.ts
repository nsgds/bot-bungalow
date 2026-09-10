/* The system-prompt viewer: the pinned prompt, read-only, in the
 * shared Dialog — titled by the prompt's name, the exact snapshot in a
 * <pre> (plain text, never markdown), closed through the shell. jsdom has
 * no showModal, so the shell's `open`-attribute fallback renders it. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import SystemPromptViewer from "./SystemPromptViewer.svelte";

const BODY = "You are **terse**.\n\n  Keep indentation.";

let component: Record<string, unknown> | null = null;
let onclose = vi.fn();

function dialog(): HTMLDialogElement {
  const el = document.querySelector<HTMLDialogElement>("dialog.system-prompt");
  if (el === null) throw new Error("no dialog");
  return el;
}

function open(name: string | null, body = BODY): void {
  component = mount(SystemPromptViewer, {
    target: document.body,
    props: { name, body, onclose },
  });
  flushSync();
}

beforeEach(() => {
  document.body.innerHTML = "";
  onclose = vi.fn();
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("SystemPromptViewer", () => {
  it("titles by the prompt's name and shows the exact snapshot as text in a <pre>", () => {
    open("Terse");
    expect(dialog().hasAttribute("open")).toBe(true);
    expect(dialog().getAttribute("aria-labelledby")).toBe("system-prompt-title");
    expect(document.getElementById("system-prompt-title")?.textContent).toBe(
      "System prompt — Terse",
    );
    const pre = dialog().querySelector("pre.body");
    expect(pre?.textContent).toBe(BODY);
    /* Not markdown: the asterisks stay literal, nothing became <strong>. */
    expect(pre?.querySelector("strong")).toBeNull();
    expect(location.pathname).toBe("/");
  });

  it("an unnamed prompt reads System prompt — for null and for an empty name", () => {
    open(null);
    expect(document.getElementById("system-prompt-title")?.textContent).toBe("System prompt");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    open("");
    expect(document.getElementById("system-prompt-title")?.textContent).toBe("System prompt");
  });

  it("Close reports once through the shell", () => {
    open("Terse");
    (dialog().querySelector('button[aria-label="Close"]') as HTMLButtonElement).click();
    flushSync();
    expect(dialog().hasAttribute("open")).toBe(false);
    expect(onclose).toHaveBeenCalledTimes(1);
  });
});
