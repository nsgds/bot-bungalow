/* The before/after view's line diff: splitting and line endings, the
 * trimmed head and tail, Myers on small cases (checked against a brute
 * LCS), line numbers, a missing final line break, the bounds, and the
 * grouping into context and gaps. */
import { describe, expect, it } from "vitest";
import { blocksOf, compareTexts, DIFF_CONTEXT, lineDiff, splitLines, type DiffLine } from "./diff";

const side = (text: string) => splitLines(text);
const lines = (n: number, prefix = "line") => Array.from({ length: n }, (_, i) => `${prefix} ${i + 1}`);
const text = (items: string[]) => items.map((item) => `${item}\n`).join("");

/* The diff rendered as "-a", "+b", " c" for comparison. */
function script(out: DiffLine[] | null): string[] {
  if (out === null) throw new Error("too many");
  return out.map((line) => `${line.kind === "add" ? "+" : line.kind === "del" ? "-" : " "}${line.text}`);
}

/* The longest common subsequence's length, the slow way. */
function lcs(a: string[], b: string[]): number {
  const table = Array.from({ length: a.length + 1 }, () => new Array<number>(b.length + 1).fill(0));
  for (let i = 1; i <= a.length; i++) {
    for (let j = 1; j <= b.length; j++) {
      table[i][j] = a[i - 1] === b[j - 1] ? table[i - 1][j - 1] + 1 : Math.max(table[i - 1][j], table[i][j - 1]);
    }
  }
  return table[a.length][b.length];
}

describe("splitLines", () => {
  it("drops the empty piece after a final line break and says whether there was one", () => {
    expect(splitLines("a\nb\n")).toEqual({ lines: ["a", "b"], eol: true });
    expect(splitLines("a\nb")).toEqual({ lines: ["a", "b"], eol: false });
    expect(splitLines("")).toEqual({ lines: [], eol: true });
    expect(splitLines("\n")).toEqual({ lines: [""], eol: true });
    expect(splitLines("a\n\n")).toEqual({ lines: ["a", ""], eol: true });
  });
});

describe("compareTexts", () => {
  it("equal texts are the same; texts equal once \\r\\n is \\n differ in line endings only", () => {
    expect(compareTexts("a\nb\n", "a\nb\n")).toEqual({ kind: "same" });
    expect(compareTexts("a\r\nb\r\n", "a\nb\n")).toEqual({ kind: "line_endings" });
  });

  it("an edit in the middle: the trimmed head and tail are context, one line removed, one added", () => {
    const before = text(lines(20));
    const after = before.replace("line 10\n", "line ten\n");
    const result = compareTexts(before, after);
    if (result.kind !== "diff") throw new Error(result.kind);
    expect([result.added, result.removed]).toEqual([1, 1]);
    const shown = result.blocks.flatMap((block) => (block.kind === "lines" ? block.lines : []));
    expect(script(shown)).toEqual([" line 7", " line 8", " line 9", "-line 10", "+line ten", " line 11", " line 12", " line 13"]);
    /* The unchanged runs either side are gaps. */
    expect(result.blocks.map((block) => block.kind)).toEqual(["gap", "lines", "gap"]);
    expect(result.blocks[0].lines.map((line) => line.old)).toEqual([1, 2, 3, 4, 5, 6]);
  });

  it("line numbers follow each side: after an added line the later text's numbers run one ahead", () => {
    const out = lineDiff(side("a\nb\nc\n"), side("a\nx\nb\nc\n"));
    expect(out?.map((line) => [line.kind, line.old, line.new])).toEqual([
      ["same", 1, 1],
      ["add", null, 2],
      ["same", 2, 3],
      ["same", 3, 4],
    ]);
  });

  it("a new file (no earlier version) is all added", () => {
    const result = compareTexts(null, "one\ntwo\n");
    if (result.kind !== "diff") throw new Error(result.kind);
    expect([result.added, result.removed]).toEqual([2, 0]);
    expect(script(result.blocks[0].lines)).toEqual(["+one", "+two"]);
  });

  it("emptied: every line removed", () => {
    const result = compareTexts("one\ntwo\n", "");
    if (result.kind !== "diff") throw new Error(result.kind);
    expect([result.added, result.removed]).toEqual([0, 2]);
  });

  it("a final line break added or removed shows on the last line, marked on the side that lacks it", () => {
    const out = lineDiff(side("a\nb"), side("a\nb\n"));
    expect(script(out)).toEqual([" a", "-b", "+b"]);
    expect(out?.[1].noEol).toBe(true);
    expect(out?.[2].noEol).toBeUndefined();
    /* Both lacking it: the same last line, marked. */
    const both = lineDiff(side("a\nb"), side("x\nb"));
    expect(script(both)).toEqual(["-a", "+x", " b"]);
    expect(both?.[2].noEol).toBe(true);
  });

  it("an added last line without a line break is marked: a model's write often ends so", () => {
    const out = lineDiff(side("a\n"), side("a\nb"));
    expect(script(out)).toEqual([" a", "+b"]);
    expect(out?.[0].noEol).toBeUndefined();
    expect(out?.[1].noEol).toBe(true);
    const created = compareTexts(null, "x\ny");
    if (created.kind !== "diff") throw new Error(created.kind);
    expect(created.blocks[0].lines.map((line) => line.noEol ?? false)).toEqual([false, true]);
  });

  it("past the line bound or the edit bound it is too many, never a stall", () => {
    const many = lines(30);
    expect(compareTexts(text(many), text(lines(30, "other")), 20, 2000)).toEqual({ kind: "too_many" });
    expect(compareTexts(text(many), text(lines(30, "other")), 100, 10)).toEqual({ kind: "too_many" });
    /* The trimmed head and tail don't count toward the line bound. */
    const long = lines(50);
    const edited = [...long.slice(0, 25), "changed", ...long.slice(26)];
    expect(compareTexts(text(long), text(edited), 5, 10).kind).toBe("diff");
    /* A new file past the line bound, too. */
    expect(compareTexts(null, text(lines(30)), 20, 2000)).toEqual({ kind: "too_many" });
  });

  it("the edit bound holds when every change is on one side: a new file, an append, a deletion", () => {
    expect(compareTexts(null, text(lines(2001)))).toEqual({ kind: "too_many" });
    expect(compareTexts(null, text(lines(2000))).kind).toBe("diff");
    expect(compareTexts("a\n", `a\n${text(lines(2001))}`)).toEqual({ kind: "too_many" });
    expect(compareTexts(`a\n${text(lines(2001))}`, "a\n")).toEqual({ kind: "too_many" });
    expect(compareTexts(`a\n${text(lines(2000))}`, "a\n").kind).toBe("diff");
  });
});

describe("lineDiff (Myers)", () => {
  const cases: Array<[string[], string[]]> = [
    [["a", "b", "c"], ["a", "x", "c"]],
    [["a", "b", "c", "a", "b", "b", "a"], ["c", "b", "a", "b", "a", "c"]],
    [[], ["x"]],
    [["x"], []],
    [["a", "b"], ["b", "a"]],
    [["a", "a", "a"], ["a", "a"]],
    [["p", "q", "r", "s"], ["q", "p", "s", "r", "t"]],
    [["1", "2", "3", "4", "5", "6"], ["1", "3", "2", "4", "6", "5", "7"]],
  ];

  it.each(cases)("%j → %j: a shortest script that rebuilds both sides", (a, b) => {
    const out = lineDiff({ lines: a, eol: true }, { lines: b, eol: true })!;
    expect(out.filter((line) => line.kind !== "add").map((line) => line.text)).toEqual(a);
    expect(out.filter((line) => line.kind !== "del").map((line) => line.text)).toEqual(b);
    /* Shortest: the unchanged lines are a longest common subsequence. */
    expect(out.filter((line) => line.kind === "same")).toHaveLength(lcs(a, b));
  });

  it("a changed line reads as removed, then added", () => {
    expect(script(lineDiff(side("a\nb\nc\n"), side("a\nx\nc\n")))).toEqual([" a", "-b", "+x", " c"]);
  });

  it("random edits: always a valid shortest script", () => {
    let seed = 7;
    const next = () => (seed = (seed * 1103515245 + 12345) % 2147483648) % 7;
    for (let round = 0; round < 40; round++) {
      const a = Array.from({ length: 12 + next() }, () => String(next()));
      const b = Array.from({ length: 10 + next() }, () => String(next()));
      const out = lineDiff({ lines: a, eol: true }, { lines: b, eol: true })!;
      expect(out.filter((line) => line.kind !== "add").map((line) => line.text)).toEqual(a);
      expect(out.filter((line) => line.kind !== "del").map((line) => line.text)).toEqual(b);
      expect(out.filter((line) => line.kind === "same")).toHaveLength(lcs(a, b));
    }
  });
});

describe("blocksOf", () => {
  const same = (n: number): DiffLine => ({ kind: "same", text: `s${n}`, old: n, new: n });
  const add = (n: number): DiffLine => ({ kind: "add", text: `a${n}`, old: null, new: n });

  it("keeps the context either side of each change and folds the rest into gaps", () => {
    const input = [...[1, 2, 3, 4, 5].map(same), add(6), ...[7, 8, 9, 10, 11, 12, 13, 14, 15].map(same), add(16), same(17)];
    const blocks = blocksOf(input);
    expect(blocks.map((block) => [block.kind, block.lines.map((line) => line.text).join(",")])).toEqual([
      ["gap", "s1,s2"],
      ["lines", "s3,s4,s5,a6,s7,s8,s9"],
      ["gap", "s10,s11,s12"],
      ["lines", "s13,s14,s15,a16,s17"],
    ]);
  });

  it("a gap is never one line: a run one longer than the context stays whole", () => {
    const input = [...Array.from({ length: DIFF_CONTEXT + 1 }, (_, i) => same(i + 1)), add(9)];
    expect(blocksOf(input).map((block) => block.kind)).toEqual(["lines"]);
    const between = [add(1), ...Array.from({ length: 2 * DIFF_CONTEXT + 1 }, (_, i) => same(i + 2)), add(20)];
    expect(blocksOf(between).map((block) => block.kind)).toEqual(["lines"]);
  });
});
