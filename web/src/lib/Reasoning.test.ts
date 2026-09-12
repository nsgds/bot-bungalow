/* Reasoning.svelte renders its body through Markdown's `live` path while
 * tokens arrive, so a code block inside the trace keeps its DOM node — and
 * the horizontal scroll bound to it — across chunks, exactly as the reply's
 * tail does. The static path is the control that shows the difference.
 * Mounted through svelte/legacy's class wrapper so $set is observable
 * synchronously (see Markdown.live.test.ts). */
import { afterEach, describe, expect, it } from "vitest";
import { flushSync } from "svelte";
import { createClassComponent } from "svelte/legacy";
import Reasoning from "./Reasoning.svelte";

interface Props {
  text: string;
  live?: boolean;
  startedAt?: number | null;
}

interface Handle {
  $set(props: Partial<Props>): void;
  $destroy(): void;
}

const FENCE = "Working it out:\n\n```js\nconst wide = 1;\n";
const CHUNKS = ["const wider = 2;\n", "const widest = 3;\n"];

let component: Handle | null = null;

function mountReasoning(props: Props): Handle {
  const handle = createClassComponent({ component: Reasoning, target: document.body, props });
  flushSync();
  component = handle;
  return handle;
}

function expand(): void {
  document.querySelector<HTMLButtonElement>(".reasoning .head")?.click();
  flushSync();
}

function currentPre(): HTMLPreElement {
  const pre = document.querySelector<HTMLPreElement>(".reasoning .body pre");
  if (!pre) throw new Error("expected a <pre> inside the reasoning body");
  return pre;
}

afterEach(() => {
  component?.$destroy();
  component = null;
  document.body.innerHTML = "";
});

describe("Reasoning while streaming", () => {
  it("keeps a code block's node (and its scroll) across chunks when live", () => {
    const handle = mountReasoning({ text: FENCE, live: true, startedAt: Date.now() });
    expand();
    const pre = currentPre();
    pre.scrollLeft = 40;
    let text = FENCE;
    for (const chunk of CHUNKS) {
      text += chunk;
      handle.$set({ text });
      flushSync();
      expect(currentPre()).toBe(pre);
      expect(pre.scrollLeft).toBe(40);
    }
    expect(pre.textContent).toBe("const wide = 1;\nconst wider = 2;\nconst widest = 3;\n");
  });

  it("control: the finished (static) rendering swaps the node on a change", () => {
    const handle = mountReasoning({ text: FENCE, live: false });
    expand();
    const pre = currentPre();
    handle.$set({ text: FENCE + CHUNKS[0] });
    flushSync();
    expect(currentPre()).not.toBe(pre);
    expect(pre.isConnected).toBe(false);
  });
});
