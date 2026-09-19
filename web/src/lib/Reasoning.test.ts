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
  open?: boolean;
  ontoggle?: (open: boolean) => void;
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

describe("Reasoning open state", () => {
  it("controlled: `open` shows the body and a click only reports the flip", () => {
    const flips: boolean[] = [];
    const handle = mountReasoning({ text: FENCE, open: true, ontoggle: (v) => flips.push(v) });
    expect(document.querySelector(".reasoning .body")).not.toBeNull();
    expect(document.querySelector(".reasoning .head")?.getAttribute("aria-expanded")).toBe("true");
    document.querySelector<HTMLButtonElement>(".reasoning .head")!.click();
    flushSync();
    expect(flips).toEqual([false]);
    expect(document.querySelector(".reasoning .body")).not.toBeNull(); // the parent owns it
    handle.$set({ open: false });
    flushSync();
    expect(document.querySelector(".reasoning .body")).toBeNull();
  });

  it("uncontrolled: collapsed by default, a click opens it; `open` alone is the initial value", () => {
    mountReasoning({ text: FENCE });
    expect(document.querySelector(".reasoning .body")).toBeNull();
    document.querySelector<HTMLButtonElement>(".reasoning .head")!.click();
    flushSync();
    expect(document.querySelector(".reasoning .body")).not.toBeNull();
    component?.$destroy();
    component = null;
    document.body.innerHTML = "";
    mountReasoning({ text: FENCE, open: true });
    expect(document.querySelector(".reasoning .body")).not.toBeNull();
    document.querySelector<HTMLButtonElement>(".reasoning .head")!.click();
    flushSync();
    expect(document.querySelector(".reasoning .body")).toBeNull(); // still toggleable
  });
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

describe("Markdown live tail cap (M8.12)", () => {
  it("a live tail past the cap shows as text until it closes; a short one renders", () => {
    const open = "$" + "\\frac{a}{b".repeat(2000); // 20k chars of one unclosed formula
    mountReasoning({ text: open, live: true, open: true });
    const body = document.querySelector(".reasoning .body")!;
    expect(body.querySelector("pre.plain-text")).not.toBeNull();
    expect(body.querySelector("pre.plain-text")?.textContent?.startsWith("$\\frac")).toBe(true);
    expect(body.querySelector("math, span.math-src")).toBeNull();
    /* Control: under the cap the same tail renders as markdown. */
    component?.$destroy();
    component = null;
    document.body.innerHTML = "";
    mountReasoning({ text: "see $x$ and **bold**", live: true, open: true });
    const short = document.querySelector(".reasoning .body")!;
    expect(short.querySelector("pre.plain-text")).toBeNull();
    expect(short.querySelector("strong")?.textContent).toBe("bold");
  });
});
