// @vitest-environment node
/* Block segmentation is pure logic (marked.lexer needs no DOM). The two
 * invariants under test are the streaming interaction contract:
 *   1. no text lost:   closed.join("") + tail === the LF-normalized source
 *      (the source verbatim when it is already LF-only), at every call —
 *      including on the constructs the 2026-08-29 audit proved broke the
 *      pre-M1.9 raw-length-sum offsets (D3): link-reference definitions,
 *      which marked consumes without emitting a token, and CRLF, which its
 *      lexer normalizes away;
 *   2. frozen blocks:  a closed block, once emitted at an index, never
 *      changes as the stream grows (that is what keeps finished DOM nodes —
 *      and any selection in them — stable across chunks). */

import { describe, expect, it } from "vitest";
import { advanceSegments, openFenceTail, segmentBlocks, type Segments } from "./blocks";

function reassembled(segments: Segments): string {
  return segments.closed.join("") + segments.tail;
}

describe("segmentBlocks with display math (M8.4)", () => {
  it("a $$ block with an interior blank line is ONE closed block", () => {
    const source = "intro\n\n$$\na\n\n+ b\n$$\n\nafter\n\ntail";
    const segments = segmentBlocks(source);
    expect(segments.closed).toEqual(["intro\n\n", "$$\na\n\n+ b\n$$\n\n", "after\n\n"]);
    expect(segments.tail).toBe("tail");
    expect(reassembled(segments)).toBe(source);
  });

  it("an unclosed $$ stays in the tail as it grows, and closes into one block", () => {
    let segments = segmentBlocks("intro\n\n$$\na\n\n");
    expect(segments.closed).toEqual(["intro\n\n"]);
    expect(segments.tail).toBe("$$\na\n\n");
    segments = advanceSegments(segments, "intro\n\n$$\na\n\n+ b\n$$\n\nnext");
    expect(segments.closed).toEqual(["intro\n\n", "$$\na\n\n+ b\n$$\n\n"]);
    expect(segments.tail).toBe("next");
  });

  it("a \\[ block behaves the same", () => {
    const segments = segmentBlocks("\\[\nx\n\ny\n\\]\n\nafter");
    expect(segments.closed).toEqual(["\\[\nx\n\ny\n\\]\n\n"]);
    expect(segments.tail).toBe("after");
  });
});

describe("segmentBlocks", () => {
  it("returns empty segments for empty input", () => {
    expect(segmentBlocks("")).toEqual({ closed: [], tail: "" });
  });

  it("keeps a single unterminated paragraph fully open", () => {
    const segments = segmentBlocks("streaming tex");
    expect(segments.closed).toEqual([]);
    expect(segments.tail).toBe("streaming tex");
  });

  it("closes paragraphs separated by blank lines, keeping the last open", () => {
    const segments = segmentBlocks("one\n\ntwo\n\nthree");
    expect(segments.closed).toEqual(["one\n\n", "two\n\n"]);
    expect(segments.tail).toBe("three");
  });

  it("never splits a fenced code block at its interior blank lines", () => {
    const source = "```\nfirst\n\nsecond\n```\n\nafter";
    const segments = segmentBlocks(source);
    expect(segments.closed).toHaveLength(1);
    expect(segments.closed[0]).toContain("first\n\nsecond");
    expect(segments.tail).toBe("after");
    expect(reassembled(segments)).toBe(source);
  });

  it("keeps an unclosed fence in the tail", () => {
    const source = "intro\n\n```js\nlet x = 1;\n\nstill inside";
    const segments = segmentBlocks(source);
    expect(segments.closed).toEqual(["intro\n\n"]);
    expect(segments.tail).toBe("```js\nlet x = 1;\n\nstill inside");
  });

  it("treats a heading as its own closable block", () => {
    const segments = segmentBlocks("# Title\n\nbody text");
    expect(segments.closed).toEqual(["# Title\n\n"]);
    expect(segments.tail).toBe("body text");
  });

  it("keeps a growing table in the open tail", () => {
    const source = "intro\n\n| a | b |\n|---|---|\n| 1 | 2 |";
    const segments = segmentBlocks(source);
    expect(segments.closed).toEqual(["intro\n\n"]);
    expect(segments.tail).toBe("| a | b |\n|---|---|\n| 1 | 2 |");
  });

  it("always reassembles to the source", () => {
    const sources = [
      "plain",
      "a\n\nb",
      "- one\n- two\n\n- three",
      "> quote\n> more\n\nafter",
      "```\ncode\n```",
      "text with\nno blank\nlines at all",
      "# h\n\n```py\nx\n```\n\ntail",
    ];
    for (const source of sources) {
      expect(reassembled(segmentBlocks(source))).toBe(source);
    }
  });
});

describe("advanceSegments (incremental feed)", () => {
  function feed(source: string, step = 1): Segments[] {
    const states: Segments[] = [];
    let current: Segments = { closed: [], tail: "" };
    for (let end = step; end < source.length + step; end += step) {
      current = advanceSegments(current, source.slice(0, Math.min(end, source.length)));
      states.push(current);
    }
    return states;
  }

  const DOC =
    "# Heading\n\nFirst paragraph with **bold** text.\n\n" +
    "```python\ndef f():\n\n    return 1\n```\n\n" +
    "- item one\n- item two\n\nFinal paragraph.";

  it("never loses text at any step", () => {
    for (const state of feed(DOC, 3)) {
      const seen = reassembled(state);
      expect(DOC.startsWith(seen)).toBe(true);
    }
  });

  it("never changes an already-closed block (the frozen contract)", () => {
    let previous: string[] = [];
    for (const state of feed(DOC, 1)) {
      expect(state.closed.slice(0, previous.length)).toEqual(previous);
      previous = state.closed;
    }
  });

  it("converges to the same segmentation as a one-shot parse", () => {
    const states = feed(DOC, 1);
    const final = states[states.length - 1];
    expect(reassembled(final)).toBe(DOC);
    // Closed blocks cover everything the one-shot lex would close.
    const oneShot = segmentBlocks(DOC);
    expect(final.closed.join("")).toBe(oneShot.closed.join(""));
  });

  it("closes a paragraph as soon as the blank line and next block arrive", () => {
    let segments: Segments = { closed: [], tail: "" };
    segments = advanceSegments(segments, "hello");
    expect(segments.closed).toEqual([]);
    segments = advanceSegments(segments, "hello\n\n");
    segments = advanceSegments(segments, "hello\n\nworld");
    expect(segments.closed).toEqual(["hello\n\n"]);
    expect(segments.tail).toBe("world");
  });

  it("lets the tail re-type without touching closed blocks (setext heading)", () => {
    let segments: Segments = { closed: [], tail: "" };
    segments = advanceSegments(segments, "done\n\nTitle\n");
    expect(segments.closed).toEqual(["done\n\n"]);
    segments = advanceSegments(segments, "done\n\nTitle\n===");
    expect(segments.closed).toEqual(["done\n\n"]);
    expect(segments.tail).toBe("Title\n===");
  });

  it("keeps a list growing in the tail instead of splitting it", () => {
    let segments: Segments = { closed: [], tail: "" };
    segments = advanceSegments(segments, "- a\n");
    segments = advanceSegments(segments, "- a\n- b\n");
    segments = advanceSegments(segments, "- a\n- b\n- c");
    expect(segments.closed).toEqual([]);
    expect(segments.tail).toBe("- a\n- b\n- c");
  });

  it("does not close a list at a blank line — loose lists continue through it", () => {
    // "- a\n\n" + "- b" relexes as ONE loose list; closing at the blank line
    // would freeze a split list.
    let segments: Segments = { closed: [], tail: "" };
    segments = advanceSegments(segments, "- a\n\n");
    expect(segments.closed).toEqual([]);
    segments = advanceSegments(segments, "- a\n\n- b");
    expect(segments.closed).toEqual([]);
    expect(segments.tail).toBe("- a\n\n- b");
    // A non-list block finally closes it.
    segments = advanceSegments(segments, "- a\n\n- b\n\nafter");
    expect(segments.closed.join("")).toBe("- a\n\n- b\n\n");
    expect(segments.tail).toBe("after");
  });

  it("holds the frozen invariant across varied constructs", () => {
    const docs = [
      "- a\n\n- b\n\n1. x\n\n2. y\n\nend",
      "> quote\n\n> another\n\ntail",
      "intro\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\nafter the table",
      "Title\n=====\n\nSetext body\n\n---\n\nmore",
      "\n\nleading blanks\n\nthen text",
    ];
    for (const doc of docs) {
      let previous: Segments = { closed: [], tail: "" };
      for (let end = 1; end <= doc.length; end++) {
        const next = advanceSegments(previous, doc.slice(0, end));
        expect(next.closed.slice(0, previous.closed.length)).toEqual(previous.closed);
        expect(reassembled(next)).toBe(doc.slice(0, end));
        previous = next;
      }
    }
  });

  it("freezes wins over relex when boundaries would disagree", () => {
    // Fabricated pathological prev whose boundary no relex reproduces.
    const prev: Segments = { closed: ["one\n\ntw"], tail: "" };
    const next = advanceSegments(prev, "one\n\ntwo\n\nthree");
    expect(next.closed).toEqual(["one\n\ntw"]);
    expect(next.tail).toBe("o\n\nthree");
    expect(reassembled(next)).toBe("one\n\ntwo\n\nthree");
  });

  it("frozen-wins guard: a relex block straddling the frozen boundary is refused", () => {
    /* Pins the `offset === frozenLength` guard itself. The frozen boundary
     * (7 chars, "one\n\ntw") falls INSIDE the relex's second block
     * ("two\n\n", offsets 5..10), so the boundary walk overshoots (10 ≠ 7)
     * with relex blocks still unconsumed — exactly the state where the guard
     * must refuse them all. The audit's mutation (guard → `if (true)`) would
     * push "three\n\n" after the frozen block, duplicating and dropping text;
     * this test goes red under that mutation (verified by running it). */
    const prev: Segments = { closed: ["one\n\ntw"], tail: "" };
    const source = "one\n\ntwo\n\nthree\n\nfour";
    const next = advanceSegments(prev, source);
    expect(next.closed).toEqual(["one\n\ntw"]);
    expect(next.tail).toBe("o\n\nthree\n\nfour");
    expect(reassembled(next)).toBe(source);
  });
});

describe("source-anchored offsets (regression)", () => {
  /* The audit's exact breaking constructs: marked emits NO token for a
   * link-reference definition (and its trailing blank line), and normalizes
   * CRLF away — so any offset summed from token raw lengths drifts. Offsets
   * are now located in the (LF-normalized) source itself. */

  const lf = (s: string) => s.replace(/\r\n|\r/g, "\n");
  const REFDEF_MID = "Intro para.\n\n[1]: https://e.com\n\nSee [x][1].\n\nEnd.";
  const REFDEF_START = "[1]: https://e.com\n\nSee [x][1].\n\nEnd.";

  function feedAsserting(doc: string, step: number): Segments {
    let segments: Segments = { closed: [], tail: "" };
    for (let end = step; ; end += step) {
      const fed = doc.slice(0, Math.min(end, doc.length));
      const next = advanceSegments(segments, fed);
      // Frozen contract, then losslessness, at EVERY step.
      expect(next.closed.slice(0, segments.closed.length)).toEqual(segments.closed);
      expect(reassembled(next)).toBe(lf(fed));
      segments = next;
      if (fed.length === doc.length) return segments;
    }
  }

  it("refdef mid-document, one-shot: lossless, refdef rides with the block it precedes", () => {
    const segments = segmentBlocks(REFDEF_MID);
    expect(reassembled(segments)).toBe(REFDEF_MID);
    expect(segments.closed).toEqual(["Intro para.\n\n", "[1]: https://e.com\n\nSee [x][1].\n\n"]);
    expect(segments.tail).toBe("End.");
  });

  it("refdef at document start, one-shot: lossless", () => {
    const segments = segmentBlocks(REFDEF_START);
    expect(reassembled(segments)).toBe(REFDEF_START);
    expect(segments.closed).toEqual(["[1]: https://e.com\n\nSee [x][1].\n\n"]);
    expect(segments.tail).toBe("End.");
  });

  it("refdef mid-document, streamed: no duplicated paragraph, no stray fragment", () => {
    // The audit's D3 reproduction: pre-M1.9 this duplicated a paragraph and
    // left a stray "e.com" fragment.
    const final = feedAsserting(REFDEF_MID, 1);
    const text = reassembled(final);
    expect(text).toBe(REFDEF_MID);
    expect(text.match(/Intro para\./g)).toHaveLength(1);
    expect(text.match(/See \[x\]\[1\]\./g)).toHaveLength(1);
    expect(text.match(/e\.com/g)).toHaveLength(1);
  });

  it("CRLF source, one-shot: reassembles to the LF-normalized source (the lexer's view)", () => {
    const crlf = "one\r\n\r\ntwo\r\n\r\nthree";
    const segments = segmentBlocks(crlf);
    expect(segments.closed).toEqual(["one\n\n", "two\n\n"]);
    expect(segments.tail).toBe("three");
    expect(reassembled(segments)).toBe(lf(crlf));
  });

  it("CRLF stream, split anywhere including mid-\\r\\n: frozen + lossless at every step", () => {
    feedAsserting("alpha\r\n\r\nbeta\r\n\r\ngamma\r\n\r\ndelta", 1);
  });

  it("holds the invariant at every step across 1/3/7/15/40-char chunks (the audit's fuzz)", () => {
    const docs = [
      REFDEF_MID,
      REFDEF_START,
      // CRLF throughout, including inside a fence.
      "one\r\n\r\ntwo\r\n\r\n```js\r\ncode();\r\n```\r\n\r\ndone",
      // Two refdefs up front, then references, list, table.
      "[a]: /x\n\n[b]: /y\n\npara [1][a] and [2][b]\n\n- l1\n- l2\n\n| a |\n|---|\n| 1 |\n\nfin",
      // A paragraph that relexes into a tokenless refdef once its URL
      // arrives — exercises the frozen-wins guard on a realistic stream.
      "Intro.\n\nmiddle text\n\n[1]: https://e.com\n\ntail para",
      "# Heading\n\nFirst paragraph with **bold** text.\n\n" +
        "```python\ndef f():\n\n    return 1\n```\n\n- item one\n- item two\n\nFinal paragraph.",
    ];
    for (const doc of docs) {
      for (const step of [1, 3, 7, 15, 40]) {
        const final = feedAsserting(doc, step);
        expect(reassembled(final)).toBe(lf(doc));
      }
    }
  });
});

describe("openFenceTail (mid-stream horizontal scroll, M1.5)", () => {
  it("detects an open backtick fence with its language and code so far", () => {
    expect(openFenceTail("```python\ndef f():\n    return 1\n")).toEqual({
      lang: "python",
      code: "def f():\n    return 1\n",
    });
  });

  it("detects an open tilde fence", () => {
    expect(openFenceTail("~~~\nplain\n")).toEqual({ lang: "", code: "plain\n" });
  });

  it("returns null for plain text, lists, and tables", () => {
    expect(openFenceTail("just a paragraph")).toBeNull();
    expect(openFenceTail("- a\n- b")).toBeNull();
    expect(openFenceTail("| a |\n|---|\n| 1 |")).toBeNull();
  });

  it("returns null until the opener line is complete (the language may still grow)", () => {
    expect(openFenceTail("```py")).toBeNull();
    expect(openFenceTail("```py\n")).toEqual({ lang: "py", code: "" });
  });

  it("returns null once the closing fence arrives — normal rendering takes over", () => {
    expect(openFenceTail("```\ncode\n```")).toBeNull();
    expect(openFenceTail("```\ncode\n```\n")).toBeNull();
    expect(openFenceTail("```js\ncode\n   ``` ")).toBeNull(); // indented closer + trailing spaces
  });

  it("requires the closer to match the opener's char and length", () => {
    // A 3-backtick line inside a 4-backtick fence is CONTENT, not a closer.
    expect(openFenceTail("````\n```\ninner\n")).toEqual({ lang: "", code: "```\ninner\n" });
    // A tilde fence is not closed by backticks.
    expect(openFenceTail("~~~\n```\n")).toEqual({ lang: "", code: "```\n" });
    // But a longer closer than the opener does close.
    expect(openFenceTail("```\ncode\n`````")).toBeNull();
  });

  it("rejects a backtick info string containing backticks (not a fence)", () => {
    expect(openFenceTail("```py`x\ncode\n")).toBeNull();
  });

  it("sanitizes an unusable info string to no language", () => {
    expect(openFenceTail('```a b"c\ncode\n')).toEqual({ lang: "a", code: "code\n" });
    expect(openFenceTail('```"quoted"\ncode\n')?.lang).toBe("");
  });

  it("grows append-only while the fence stays open (the <code>-append contract)", () => {
    // Deltas as a stream would produce them; while open, each code result
    // must extend the previous by exactly the appended source — that is what
    // lets StreamCode append text nodes instead of re-rendering.
    const deltas = ["```", "js\n", "const x", " = 1;\n", "if (x) {\n", "}\n"];
    let source = "";
    let previous: string | null = null;
    for (const delta of deltas) {
      source += delta;
      const fence = openFenceTail(source);
      if (fence === null) {
        expect(previous).toBeNull(); // only before the opener line completes
        continue;
      }
      if (previous !== null) {
        expect(fence.code.startsWith(previous)).toBe(true);
      }
      expect(fence.lang).toBe("js");
      previous = fence.code;
    }
    expect(previous).toBe("const x = 1;\nif (x) {\n}\n");
  });
});
