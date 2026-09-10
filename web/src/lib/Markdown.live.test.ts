/* Markdown.svelte's `live` prop: with live the component patches the
 * sanitized HTML into its .md div in place (morph.ts) instead of {@html}, so
 * a <pre> nested in a list item keeps its DOM node as the streamed source
 * grows — the identity a scroll gesture is bound to. The default path stays
 * {@html}; its node swap is the control that shows the test can tell the two
 * apart. Mounted through svelte/legacy's class wrapper because a plain .ts
 * test has no runes to make mount() props reactive; flushSync makes each
 * $set observable synchronously. */
import { afterEach, describe, expect, it } from "vitest";
import { flushSync } from "svelte";
import { createClassComponent } from "svelte/legacy";
import Markdown from "./Markdown.svelte";
import { renderMarkdown } from "./markdown";

interface Props {
  source: string;
  live?: boolean;
}

interface Handle {
  $set(props: Partial<Props>): void;
  $destroy(): void;
}

const LIST_FENCE = "- item\n\n  ```js\n  let x = 1;\n";
const CHUNKS = ["  let y = 2;\n", "  let z = 3;\n"];

let component: Handle | null = null;

function mountMarkdown(props: Props): Handle {
  const handle = createClassComponent({ component: Markdown, target: document.body, props });
  flushSync();
  component = handle;
  return handle;
}

function update(handle: Handle, props: Partial<Props>): void {
  handle.$set(props);
  flushSync();
}

function currentPre(): HTMLPreElement {
  const pre = document.querySelector("pre");
  if (!pre) throw new Error("expected a <pre> to be rendered");
  return pre;
}

afterEach(() => {
  if (component !== null) component.$destroy();
  component = null;
  document.body.innerHTML = "";
});

describe("Markdown live", () => {
  it("(f) keeps the nested <pre> node while a fenced block streams", () => {
    const handle = mountMarkdown({ source: LIST_FENCE, live: true });
    const pre = currentPre();
    expect(pre.closest("li")).not.toBeNull();
    expect(pre.closest(".md")).not.toBeNull();
    pre.scrollLeft = 40;

    let source = LIST_FENCE;
    for (const chunk of CHUNKS) {
      source += chunk;
      update(handle, { source });
      expect(currentPre()).toBe(pre);
      expect(pre.scrollLeft).toBe(40);
    }
    expect(pre.textContent).toBe("let x = 1;\nlet y = 2;\nlet z = 3;\n");
    /* Svelte must unmount cleanly around morph-owned children. */
    handle.$destroy();
    component = null;
    expect(document.querySelector(".md")).toBeNull();
  });

  it("control: the default {@html} path swaps the <pre> on the same growth", () => {
    const handle = mountMarkdown({ source: LIST_FENCE });
    const pre = currentPre();
    update(handle, { source: LIST_FENCE + CHUNKS[0] });
    expect(currentPre()).not.toBe(pre);
    expect(pre.isConnected).toBe(false);
  });

  it("renders the same HTML on both paths", () => {
    const source = "# Head\n\n- a\n- b\n\n| x | y |\n|---|---|\n| 1 | 2 |\n";
    mountMarkdown({ source, live: true });
    const liveHtml = document.querySelector(".md")?.innerHTML;
    component?.$destroy();
    component = null;
    document.body.innerHTML = "";
    mountMarkdown({ source });
    expect(liveHtml).toBe(document.querySelector(".md")?.innerHTML);
    /* Both render renderMarkdown's output, the single sanitization boundary. */
    const probe = document.createElement("div");
    probe.innerHTML = renderMarkdown(source);
    expect(liveHtml).toBe(probe.innerHTML);
  });

  it("switching live on at runtime starts patching from the first live render", () => {
    const handle = mountMarkdown({ source: LIST_FENCE });
    update(handle, { live: true });
    const pre = currentPre();
    expect(pre.textContent).toBe("let x = 1;\n");
    update(handle, { source: LIST_FENCE + CHUNKS[0] });
    expect(currentPre()).toBe(pre);
    update(handle, { live: false });
    expect(currentPre().textContent).toBe("let x = 1;\nlet y = 2;\n");
  });
});
