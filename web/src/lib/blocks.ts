/* Incremental block-level markdown segmentation for the streaming render path.
 *
 * The interaction contract: completed blocks become frozen DOM nodes that are
 * never re-rendered; only the open tail block updates per chunk (so selecting
 * finished text during a stream is stable). These helpers are the pure logic
 * behind that — the tokenizer decides block boundaries (so fences, lists, and
 * tables are never split mid-construct), and `advanceSegments` enforces the
 * freeze: a closed block, once emitted at an index, never changes.
 *
 * Lossless invariant, scoped (M1.9, audit D3/T5): for any single call,
 * closed.join("") + tail === the source with line endings normalized to LF —
 * i.e. the source verbatim when it is already LF-only. It holds by
 * construction: both entry points normalize once (mirroring the lexer's own
 * preprocessing), and every closed block is a contiguous slice of that
 * normalized source with the tail as the remainder. Block boundaries are
 * located in the source itself, not summed from token metadata — marked
 * consumes some text without emitting a token (link-reference definitions),
 * so raw-length sums drift (the pre-M1.9 bug). The invariant says nothing
 * about WHERE boundaries fall: a relex disagreeing with the frozen prefix
 * leaves text in the tail (frozen wins), and cross-block constructs can
 * render slightly differently than a whole-document pass; the final
 * re-render on `done` heals both.
 */

import { marked } from "marked";

export interface Segments {
  closed: string[];
  tail: string;
}

/* The same replacement marked.lexer applies before tokenizing (\r\n and lone
 * \r → \n), applied at both entry points so offsets into `source` and the
 * lexer's view of it describe the same string. Idempotent, and append-stable
 * across calls: a chunk boundary splitting \r\n leaves a dangling \r that
 * normalizes to the same \n the completed pair does, so segments computed
 * from the shorter source are still prefix slices of the grown one. */
function normalizeNewlines(source: string): string {
  return source.replace(/\r\n|\r/g, "\n");
}

/* Split markdown into closed blocks + the open tail. The tail starts at the
 * last NON-space token: appending text can extend or re-type that token
 * (paragraph → setext heading, unclosed fence growing), but never one before
 * it — an earlier block was terminated by the line that started a later one.
 * A trailing blank-line `space` token is NOT a terminator and must stay in
 * the tail: a list ("- a\n\n" + "- b") continues straight through it, and
 * marked then relexes the whole thing as one token. Interior `space` tokens
 * merge into the preceding closed block, so boundaries stay identical across
 * relexes and no empty render nodes appear. */
export function segmentBlocks(source: string): Segments {
  source = normalizeNewlines(source);
  if (source === "") return { closed: [], tail: "" };
  let tokens: { type: string; raw: string }[];
  try {
    tokens = marked.lexer(source);
  } catch {
    return { closed: [], tail: source };
  }
  let lastSolid = -1;
  for (let i = 0; i < tokens.length; i++) {
    if (tokens[i].type !== "space") lastSolid = i;
  }
  if (lastSolid <= 0) return { closed: [], tail: source };
  const closed: string[] = [];
  let offset = 0;
  for (let i = 0; i < lastSolid; i++) {
    const raw = tokens[i].raw;
    if (raw === "") continue;
    /* Anchor each boundary in the ACTUAL source: the lexer consumes text it
     * emits no token for (a link-reference definition plus its trailing
     * blank line), so token raws are ordered substrings of the normalized
     * source but not a partition of it. Searching from the running offset
     * walks that order and carries consumed-but-tokenless text into the
     * closed block that follows it — which also lets a refdef render its
     * references within that block. */
    const start = source.indexOf(raw, offset);
    if (start === -1) break; // no anchor (lexer view diverged): leave the rest in the tail
    const piece = source.slice(offset, start + raw.length);
    offset = start + raw.length;
    if (tokens[i].type === "space" && closed.length > 0) {
      closed[closed.length - 1] += piece;
    } else {
      closed.push(piece);
    }
  }
  return { closed, tail: source.slice(offset) };
}

/* Re-segment a grown source WITHOUT ever changing an already-closed block.
 * `source` must extend prev's text (streams are append-only; normalization
 * preserves that even when a chunk boundary splits \r\n). New closed blocks
 * are accepted only when the fresh lex agrees exactly with the frozen prefix
 * boundary; if it disagrees (e.g. text that closed as a paragraph relexes
 * into a tokenless refdef, moving every later boundary), everything past the
 * frozen prefix stays in the tail — frozen wins over pretty. Defense in
 * depth on top of the by-construction invariant above: it keeps a
 * boundary-shifting relex from re-emitting or skipping frozen text. */
export function advanceSegments(prev: Segments, source: string): Segments {
  source = normalizeNewlines(source);
  const frozenLength = prev.closed.reduce((total, block) => total + block.length, 0);
  const next = segmentBlocks(source);
  const closed = [...prev.closed];
  let offset = 0;
  let index = 0;
  while (index < next.closed.length && offset < frozenLength) {
    offset += next.closed[index].length;
    index += 1;
  }
  if (offset === frozenLength) {
    for (; index < next.closed.length; index++) closed.push(next.closed[index]);
  }
  const closedLength = closed.reduce((total, block) => total + block.length, 0);
  return { closed, tail: source.slice(closedLength) };
}

export interface OpenFence {
  lang: string;
  code: string;
}

/* First line of a fence per CommonMark: up to 3 spaces' indent, ≥3 backticks
 * or tildes, then the info string (no backticks allowed in a backtick
 * fence's). */
const FENCE_OPENER = /^ {0,3}(`{3,}|~{3,})([^\n]*)\n([\s\S]*)$/;

/* Is the tail an OPEN fenced code block? If so, return the info-string
 * language and the raw code so far — the mid-stream horizontal-scroll path
 * (M1.5): an open fence renders as one long-lived <pre><code> that text is
 * APPENDED into (StreamCode.svelte), never re-rendered, so the user's
 * horizontal scroll survives every chunk.
 *
 * Append-only guarantee: `code` is exactly the text after the opener line,
 * so while the fence stays open each source append maps 1:1 onto a code
 * append. Returns null until the opener line is complete (a partial info
 * string may still grow — treating it as open would re-type the language
 * mid-stream) and null again once a closing fence line arrives (the block is
 * finished; normal rendering takes over). */
export function openFenceTail(tail: string): OpenFence | null {
  const match = FENCE_OPENER.exec(tail);
  if (match === null) return null;
  const [, fence, info, code] = match;
  if (fence.startsWith("`") && info.includes("`")) return null;
  const closer = new RegExp(`^ {0,3}${fence[0]}{${fence.length},}[ \\t]*$`, "m");
  if (closer.test(code)) return null;
  const lang = info.trim().split(/\s+/)[0] ?? "";
  return { lang: /^[\w.+#-]+$/.test(lang) ? lang : "", code };
}
