/* The math extension end to end through renderMarkdown (the sanitizer
 * boundary), before and after the engine loads: delimiters, pandoc's
 * single-dollar rule, escapes, code precedence, bad TeX, and that nothing a
 * formula produces loosens the profile (no style attribute, no link). */
import { afterEach, describe, expect, it, vi } from "vitest";
import { hasMath, loadMath } from "./math";
import { mathEngine } from "./mathEngine.svelte";
import { renderMarkdown } from "./markdown";

function dom(html: string): HTMLElement {
  const root = document.createElement("div");
  root.innerHTML = html;
  return root;
}

afterEach(() => {
  mathEngine.render = null;
});

describe("hasMath", () => {
  it("is any opener: a dollar, \\( or \\[", () => {
    expect(hasMath("costs $5")).toBe(true);
    expect(hasMath("a \\(x\\)")).toBe(true);
    expect(hasMath("\\[x\\]")).toBe(true);
    expect(hasMath("plain prose, (parens) [brackets]")).toBe(false);
  });
});

describe("math before the engine loads", () => {
  it("renders every delimited formula as its source text, escaped, and nothing else changes", () => {
    const html = renderMarkdown("a $x<y$ b\n\n$$\n\\sum_i x_i\n$$\n\nc \\(z\\)");
    const root = dom(html);
    const sources = Array.from(root.querySelectorAll(".math-src"), (n) => n.textContent);
    expect(sources).toEqual(["$x<y$", "$$\n\\sum_i x_i\n$$", "\\(z\\)"]);
    expect(root.querySelector("math")).toBeNull();
    expect(root.querySelector("p.math-src")).not.toBeNull();
    expect(html).not.toContain("<y");
  });
});

describe("math with the engine loaded", () => {
  it("renders inline, paren, display-dollar and bracket forms as MathML", async () => {
    await loadMath();
    expect(mathEngine.render).not.toBeNull();
    const root = dom(
      renderMarkdown("a $x \\rightarrow y$ b \\(z^2\\)\n\n$$\n\\frac{a}{b}\n$$\n\n\\[\n\\sqrt{2}\n\\]\n\ninline display $$\\int f$$ here"),
    );
    const maths = root.querySelectorAll("math");
    expect(maths.length).toBe(5);
    expect(maths[0].getAttribute("display")).toBeNull();
    expect(maths[0].textContent).toBe("x→y");
    expect(maths[1].textContent).toBe("z2");
    expect(maths[2].getAttribute("display")).toBe("block");
    expect(maths[2].querySelector("mfrac")).not.toBeNull();
    expect(maths[3].getAttribute("display")).toBe("block");
    expect(maths[3].querySelector("msqrt")).not.toBeNull();
    expect(maths[4].getAttribute("display")).toBe("block");
    expect(root.querySelector(".math-src")).toBeNull();
  });

  it("a display block with an interior blank line is one formula, not two paragraphs", async () => {
    await loadMath();
    const root = dom(renderMarkdown("$$\na\n\n+ b\n$$"));
    expect(root.querySelectorAll("math").length).toBe(1);
    expect(root.querySelectorAll("p").length).toBe(0);
    expect(root.querySelector("math")?.textContent).toBe("a+b");
  });

  it("prices stay prose under pandoc's rule; \\$ is a literal dollar", async () => {
    await loadMath();
    expect(dom(renderMarkdown("costs $5 and $10 total")).querySelector("math")).toBeNull();
    expect(dom(renderMarkdown("costs $5, then $6.")).querySelector("math")).toBeNull();
    expect(dom(renderMarkdown("US$ 5 and 100$")).querySelector("math")).toBeNull();
    const escaped = dom(renderMarkdown("pay \\$5 for $x$"));
    expect(escaped.querySelector("math")?.textContent).toBe("x");
    expect(escaped.textContent).toContain("pay $5 for ");
    /* The closer may not be followed by a digit, the opener not by a space. */
    expect(dom(renderMarkdown("$ x$ and $x $")).querySelector("math")).toBeNull();
    expect(dom(renderMarkdown("$x$2")).querySelector("math")).toBeNull();
    expect(dom(renderMarkdown("$x$ 2")).querySelector("math")?.textContent).toBe("x");
    /* M8.12: a closer glued to a letter is prose too — shell variables and
     * word-joined pairs, not formulas. */
    for (const prose of ["set $HOME/$PATH first", "$foo-$bar", "$A,$B", "$Ünïcode/$Ünï"]) {
      expect(dom(renderMarkdown(prose)).querySelector("math"), prose).toBeNull();
    }
    expect(dom(renderMarkdown("the $n$-th term")).querySelector("math")?.textContent).toBe("n");
    expect(dom(renderMarkdown("$x$, then $y$.")).querySelectorAll("math").length).toBe(2);
  });

  it("M8.12: a failed chunk load flags the source text with a reload hint", async () => {
    await loadMath();
    const engine = mathEngine.render;
    mathEngine.render = null;
    mathEngine.failed = true;
    try {
      const span = dom(renderMarkdown("see $x$")).querySelector("span.math-src");
      expect(span?.getAttribute("title")).toMatch(/reload the page/);
    } finally {
      mathEngine.failed = false;
      mathEngine.render = engine;
    }
    expect(dom(renderMarkdown("see $x$")).querySelector("math")?.textContent).toBe("x");
  });

  it("M8.12: the loader itself sets `failed` when the chunk does not load", async () => {
    await loadMath();
    const engine = mathEngine.render;
    mathEngine.render = null;
    vi.doMock("temml", () => {
      throw new Error("chunk failed");
    });
    try {
      await expect(loadMath()).rejects.toThrow();
      expect(mathEngine.failed).toBe(true);
      expect(dom(renderMarkdown("see $x$")).querySelector("span.math-src")?.getAttribute("title")).toMatch(
        /reload the page/,
      );
    } finally {
      vi.doUnmock("temml");
      mathEngine.failed = false;
      mathEngine.render = engine;
    }
    expect(dom(renderMarkdown("see $x$")).querySelector("math")?.textContent).toBe("x");
  });

  it("code spans and fences keep their dollars; math never swallows a backtick", async () => {
    await loadMath();
    const root = dom(renderMarkdown("`$x$` and $5 then `$a$` end\n\n```\n$$\nnot math\n$$\n```"));
    expect(root.querySelector("math")).toBeNull();
    expect(Array.from(root.querySelectorAll("code"), (c) => c.textContent)).toEqual([
      "$x$",
      "$a$",
      "$$\nnot math\n$$\n",
    ]);
  });

  it("TeX that does not parse renders as its source text", async () => {
    await loadMath();
    const root = dom(renderMarkdown("see $\\frac{$ here"));
    expect(root.querySelector("math")).toBeNull();
    expect(root.querySelector(".math-src")?.textContent).toBe("$\\frac{$");
    expect(root.textContent).not.toContain("ParseError");
  });

  it("nothing a formula emits loosens the profile: no style attribute, no link, no script", async () => {
    await loadMath();
    const html = renderMarkdown(
      "$\\href{javascript:alert(1)}{x}$ $\\color{red}{y}$ $\\text{<script>z()</script>}$\n\n$$\n\\begin{pmatrix} a & b \\\\ c & d \\end{pmatrix}\n$$",
    );
    const root = dom(html);
    expect(html).not.toContain(" style=");
    expect(root.querySelector("a, [href], script")).toBeNull();
    /* \href needs trust, which is off: Temml refuses it, so it shows as
     * source text — a text node, never an attribute. */
    expect(root.querySelector(".math-src")?.textContent).toBe("$\\href{javascript:alert(1)}{x}$");
    expect(root.querySelectorAll("math").length).toBe(3);
    expect(root.querySelector("mtable")).not.toBeNull();
    expect(root.querySelector("mtext")?.textContent).toBe("<script>z()</script>");
  });

  it("\\boxed keeps its frame as a class, not a style; oversized lengths are dropped", async () => {
    await loadMath();
    const boxed = dom(renderMarkdown("$\\boxed{x+1}$"));
    expect(boxed.querySelector("math .tml-boxed")).not.toBeNull();
    expect(boxed.querySelector("[style]")).toBeNull();
    /* Temml caps what it emits (20 em); the sanitizer drops anything past
     * 50 in a MathML length attribute, which raw MathML in a reply reaches. */
    const capped = dom(renderMarkdown("$\\rule{1em}{99999em}$"));
    expect(capped.querySelector("mspace")?.getAttribute("height")).toBe("20em");
    const raw = dom(renderMarkdown('<math><mspace height="99999em" width="2em"></mspace></math>'));
    expect(raw.querySelector("mspace")?.hasAttribute("height")).toBe(false);
    expect(raw.querySelector("mspace")?.getAttribute("width")).toBe("2em");
  });

  it("loadMath resolves at once when the engine is already there", async () => {
    await loadMath();
    const engine = mathEngine.render;
    await loadMath();
    expect(mathEngine.render).toBe(engine);
  });
});
