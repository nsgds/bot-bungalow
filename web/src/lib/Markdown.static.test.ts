/* Markdown.svelte's static path (M3; named .static like its .live twin — a
 * Markdown.test.ts would differ from markdown.test.ts only in case and
 * collide on a case-insensitive checkout): every rendered <pre> gets a copy
 * button, re-attached after each source change (the {@html} update replaces
 * the children), clicking it writes the block's code to the clipboard, and
 * the live path stays button-free. Mounted like Markdown.live.test.ts, via
 * svelte/legacy's class wrapper so $set is observable synchronously. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { flushSync } from "svelte";
import { createClassComponent } from "svelte/legacy";
import Markdown from "./Markdown.svelte";

interface Props {
  source: string;
  live?: boolean;
}

interface Handle {
  $set(props: Partial<Props>): void;
  $destroy(): void;
}

const ONE_FENCE = "Intro\n\n```js\nlet x = 1;\n```\n";
const TWO_FENCES = `${ONE_FENCE}\n\`\`\`py\nprint(2)\n\`\`\`\n`;

let component: Handle | null = null;

function mountMarkdown(props: Props): Handle {
  const handle = createClassComponent({ component: Markdown, target: document.body, props });
  flushSync();
  component = handle;
  return handle;
}

function buttons(): HTMLButtonElement[] {
  return Array.from(document.querySelectorAll<HTMLButtonElement>(".md pre > button.copy-code"));
}

afterEach(() => {
  if (component !== null) component.$destroy();
  component = null;
  document.body.innerHTML = "";
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
});

describe("Markdown static-mode copy buttons", () => {
  it("attaches one button per <pre>, and again after the source changes", () => {
    const handle = mountMarkdown({ source: ONE_FENCE });
    expect(buttons()).toHaveLength(1);
    /* No text node of its own: the <pre> still reads as code only. */
    expect(buttons()[0].textContent).toBe("");
    expect(document.querySelector(".md pre")?.textContent).toBe("let x = 1;\n");
    /* The prose paragraph is untouched. */
    expect(document.querySelector(".md p")?.textContent).toBe("Intro");
    handle.$set({ source: TWO_FENCES });
    flushSync();
    expect(buttons()).toHaveLength(2);
    expect(document.querySelectorAll(".md pre")).toHaveLength(2);
  });

  it("clicking the button copies that block's code, not the label or the trailing newline", async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    mountMarkdown({ source: TWO_FENCES });
    buttons()[1].click();
    await Promise.resolve();
    await Promise.resolve();
    expect(writeText).toHaveBeenCalledTimes(1);
    expect(writeText).toHaveBeenCalledWith("print(2)");
    /* The code node itself still reads as code only. */
    expect(document.querySelectorAll(".md pre > code")[1].textContent).toBe("print(2)\n");
  });

  it("live mode gets no buttons (control), and switching to static adds them", () => {
    const handle = mountMarkdown({ source: ONE_FENCE, live: true });
    expect(document.querySelector(".md pre")).not.toBeNull();
    expect(buttons()).toHaveLength(0);
    handle.$set({ live: false });
    flushSync();
    expect(buttons()).toHaveLength(1);
  });

  it("unmounts cleanly with the buttons inside Svelte-owned {@html} nodes", () => {
    const handle = mountMarkdown({ source: TWO_FENCES });
    expect(buttons()).toHaveLength(2);
    handle.$destroy();
    component = null;
    expect(document.querySelector(".md")).toBeNull();
    expect(document.body.innerHTML).toBe("");
  });
});
