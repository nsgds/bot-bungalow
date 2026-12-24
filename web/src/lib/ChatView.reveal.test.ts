/* jsdom computes no :hover, so the hover-reveal rules are pinned in the
 * source: a tools row of its own (Undo beside a reply-less user bubble, or
 * after a fold) must appear with the element before it, with itself, and on
 * keyboard focus — not only inside an assistant message. */
import { describe, expect, it } from "vitest";
import SOURCE from "./ChatView.svelte?raw";

const HOVER_BLOCK = /@media \(hover: hover\) \{\s*\.tool \{[\s\S]*?\n {2}\}/.exec(SOURCE)?.[0] ?? "";

describe("tool buttons on hover devices", () => {
  it("are hidden until revealed (control: the block exists)", () => {
    expect(HOVER_BLOCK).toContain("opacity: 0");
    expect(HOVER_BLOCK).toContain(".assistant-msg:hover .tool");
  });

  it("a tools row of its own is revealed by its neighbour, itself and focus", () => {
    expect(HOVER_BLOCK).toContain(":global(*):hover + .msg-tools .tool");
    expect(HOVER_BLOCK).toContain(".msg-tools:hover .tool");
    expect(HOVER_BLOCK).toContain(".msg-tools:focus-within .tool");
  });
});
