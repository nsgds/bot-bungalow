/* A line diff of two versions of a text file, for the before/after view
 * (pure: no DOM, no fetch; imported only by DiffView, so it rides that
 * lazy chunk). Both sides are split on \n after \r\n is normalised; texts
 * equal after that differ in line endings only. The common head and tail
 * are trimmed (an edit's change is exactly what is left), and a Myers
 * O(ND) diff runs on the middle, bounded: past DIFF_MAX_LINES a side or
 * DIFF_MAX_EDITS changed lines it is "too many" rather than a stall. The
 * result is grouped for display: DIFF_CONTEXT unchanged lines around each
 * change, longer unchanged runs folded into gaps. */

export const DIFF_MAX_LINES = 5000;
export const DIFF_MAX_EDITS = 2000;
export const DIFF_CONTEXT = 3;

export interface DiffLine {
  kind: "same" | "add" | "del";
  text: string;
  /* 1-based line numbers in the earlier and later text; null on the side
   * the line isn't in. */
  old: number | null;
  new: number | null;
  /* The last line of a side whose text doesn't end with a line break. */
  noEol?: true;
}

export type DiffBlock = { kind: "lines"; lines: DiffLine[] } | { kind: "gap"; lines: DiffLine[] };

export type DiffResult =
  | { kind: "same" }
  | { kind: "line_endings" }
  | { kind: "too_many" }
  | { kind: "diff"; added: number; removed: number; blocks: DiffBlock[] };

interface Side {
  lines: string[];
  /* Whether the text ends with a line break (an empty text does, vacuously). */
  eol: boolean;
}

export function normalise(text: string): string {
  return text.replace(/\r\n/g, "\n");
}

export function splitLines(text: string): Side {
  if (text === "") return { lines: [], eol: true };
  const lines = text.split("\n");
  const eol = lines[lines.length - 1] === "";
  if (eol) lines.pop();
  return { lines, eol };
}

const SAME = 0;
const DEL = 1;
const ADD = 2;

/* Each distinct line as a small integer, so the search compares numbers.
 * A side's last line without a line break gets its own key: it differs
 * from the same text with one. */
function intern(side: Side, table: Map<string, number>): Int32Array {
  const out = new Int32Array(side.lines.length);
  side.lines.forEach((line, index) => {
    const key = !side.eol && index === side.lines.length - 1 ? `${line}\u0000` : line;
    let id = table.get(key);
    if (id === undefined) {
      id = table.size;
      table.set(key, id);
    }
    out[index] = id;
  });
  return out;
}

/* Myers' greedy forward search, keeping each round's V slice (k from
 * -d-1 to d+1) for the walk back. Null past `maxEdits`. */
function shortestEdit(a: Int32Array, b: Int32Array, maxEdits: number): Int32Array[] | null {
  const n = a.length;
  const m = b.length;
  const max = n + m;
  const offset = max + 1;
  const v = new Int32Array(2 * max + 3);
  const trace: Int32Array[] = [];
  for (let d = 0; d <= Math.min(max, maxEdits); d++) {
    trace.push(v.slice(offset - d - 1, offset + d + 2));
    for (let k = -d; k <= d; k += 2) {
      let x = k === -d || (k !== d && v[offset + k - 1] < v[offset + k + 1]) ? v[offset + k + 1] : v[offset + k - 1] + 1;
      let y = x - k;
      while (x < n && y < m && a[x] === b[y]) {
        x += 1;
        y += 1;
      }
      v[offset + k] = x;
      if (x >= n && y >= m) return trace;
    }
  }
  return null;
}

/* The edit script, in order: SAME, DEL (a line of `a`) or ADD (of `b`). */
function editScript(a: Int32Array, b: Int32Array, maxEdits: number): number[] | null {
  const trace = shortestEdit(a, b, maxEdits);
  if (trace === null) return null;
  const ops: number[] = [];
  let x = a.length;
  let y = b.length;
  for (let d = trace.length - 1; d >= 0; d--) {
    const round = trace[d];
    const at = (k: number) => round[k + d + 1];
    const k = x - y;
    const prevK = k === -d || (k !== d && at(k - 1) < at(k + 1)) ? k + 1 : k - 1;
    const prevX = at(prevK);
    const prevY = prevX - prevK;
    while (x > prevX && y > prevY) {
      ops.push(SAME);
      x -= 1;
      y -= 1;
    }
    if (d > 0) ops.push(x === prevX ? ADD : DEL);
    x = prevX;
    y = prevY;
  }
  return ops.reverse();
}

/* Every line of both sides in order, or null when the changed middle is
 * past the bounds. */
export function lineDiff(
  before: Side,
  after: Side,
  maxLines = DIFF_MAX_LINES,
  maxEdits = DIFF_MAX_EDITS,
): DiffLine[] | null {
  const table = new Map<string, number>();
  const a = intern(before, table);
  const b = intern(after, table);
  let head = 0;
  while (head < a.length && head < b.length && a[head] === b[head]) head += 1;
  let tail = 0;
  while (tail < a.length - head && tail < b.length - head && a[a.length - 1 - tail] === b[b.length - 1 - tail]) {
    tail += 1;
  }
  const midA = a.subarray(head, a.length - tail);
  const midB = b.subarray(head, b.length - tail);
  if (midA.length > maxLines || midB.length > maxLines) return null;
  /* One side empty: all added or all removed, no search to run, but the
   * same bound on changed lines. */
  const oneSided = midA.length === 0 || midB.length === 0;
  if (oneSided && midA.length + midB.length > maxEdits) return null;
  const ops = oneSided
    ? [...Array<number>(midA.length).fill(DEL), ...Array<number>(midB.length).fill(ADD)]
    : editScript(midA, midB, maxEdits);
  if (ops === null) return null;
  const out: DiffLine[] = [];
  const lastA = before.lines.length - 1;
  const lastB = after.lines.length - 1;
  const line = (kind: DiffLine["kind"], i: number | null, j: number | null): DiffLine => {
    const text = i !== null ? before.lines[i] : after.lines[j!];
    const item: DiffLine = { kind, text, old: i === null ? null : i + 1, new: j === null ? null : j + 1 };
    if ((i === lastA && !before.eol && kind !== "add") || (j === lastB && !after.eol && kind !== "del")) item.noEol = true;
    return item;
  };
  for (let i = 0; i < head; i++) out.push(line("same", i, i));
  let i = head;
  let j = head;
  for (const op of ops) {
    if (op === SAME) out.push(line("same", i++, j++));
    else if (op === DEL) out.push(line("del", i++, null));
    else out.push(line("add", null, j++));
  }
  for (let t = 0; t < tail; t++) out.push(line("same", i++, j++));
  return out;
}

/* Unchanged runs longer than the context around them become gaps: the
 * last `context` lines before the first change, the first after the last,
 * and `context` either side of a run between two. A gap is never a single
 * line (showing it costs no more than its button). */
export function blocksOf(lines: DiffLine[], context = DIFF_CONTEXT): DiffBlock[] {
  const blocks: DiffBlock[] = [];
  const push = (kind: DiffBlock["kind"], part: DiffLine[]) => {
    if (part.length === 0) return;
    const last = blocks[blocks.length - 1];
    if (kind === "lines" && last?.kind === "lines") last.lines.push(...part);
    else blocks.push({ kind, lines: part });
  };
  let start = 0;
  while (start < lines.length) {
    let end = start;
    const same = lines[start].kind === "same";
    while (end < lines.length && (lines[end].kind === "same") === same) end += 1;
    const run = lines.slice(start, end);
    if (!same) {
      push("lines", run);
    } else {
      const first = start === 0;
      const last = end === lines.length;
      const keepHead = first ? 0 : context;
      const keepTail = last ? 0 : context;
      if (run.length - keepHead - keepTail > 1) {
        push("lines", run.slice(0, keepHead));
        push("gap", run.slice(keepHead, run.length - keepTail));
        push("lines", run.slice(run.length - keepTail));
      } else {
        push("lines", run);
      }
    }
    start = end;
  }
  return blocks;
}

/* The comparison the view shows. `before` null: the file was new, so all
 * of `after` is added. */
export function compareTexts(
  before: string | null,
  after: string,
  maxLines = DIFF_MAX_LINES,
  maxEdits = DIFF_MAX_EDITS,
): DiffResult {
  if (before !== null) {
    if (before === after) return { kind: "same" };
    if (normalise(before) === normalise(after)) return { kind: "line_endings" };
  }
  const lines = lineDiff(splitLines(normalise(before ?? "")), splitLines(normalise(after)), maxLines, maxEdits);
  if (lines === null) return { kind: "too_many" };
  const added = lines.filter((line) => line.kind === "add").length;
  const removed = lines.filter((line) => line.kind === "del").length;
  return { kind: "diff", added, removed, blocks: blocksOf(lines) };
}

/* A change's size in lines, as compareTexts counts it, for a list. */
export type DiffStat = { kind: "lines"; added: number; removed: number } | { kind: "same" | "line_endings" | "too_many" };

export function diffStat(before: string | null, after: string): DiffStat {
  const result = compareTexts(before, after);
  return result.kind === "diff" ? { kind: "lines", added: result.added, removed: result.removed } : { kind: result.kind };
}
