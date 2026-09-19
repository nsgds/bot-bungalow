/* TeX math in markdown: a marked extension (registered once here, on the
 * shared instance both renderMarkdown and blocks.ts's lexer use) plus the
 * lazy loader for Temml, which turns TeX into MathML the browser renders
 * natively. The sanitizer profile and the CSP stay as they are: the few
 * inline styles Temml emits are stripped downstream like any other (see
 * BOXED_STYLE for the one remapped). Until the chunk lands a formula
 * renders as its own source
 * text; the engine is reactive state (mathEngine.svelte.ts), so the swap
 * happens on the next evaluation with no re-fetch.
 *
 * Delimiters: `$$…$$` and `\[…\]` on their own lines are display blocks —
 * one block token, so the streaming segmenter never splits one at a blank
 * line; `$$…$$` inside a paragraph is display too; `\(…\)` and `$…$` are
 * inline. Single dollars follow pandoc's rule so prices stay prose: the
 * opener is not followed by whitespace, the closer is not preceded by it
 * and not followed by a digit ("$5 and $10" is text). `\$` is a literal
 * dollar (marked's escape, which runs after these at a backslash). Code
 * spans and fences win by position: a tokenizer only fires at its own
 * opener, and a code construct that starts first consumes what it spans;
 * single-dollar math also refuses a backtick inside, so a price before a
 * code span cannot swallow it. TeX that fails to parse renders as its
 * source text, never as an error message. */

import { marked, type TokenizerAndRendererExtension, type Tokens } from "marked";
import { mathEngine } from "./mathEngine.svelte";

interface MathToken extends Tokens.Generic {
  type: "mathBlock" | "mathInline";
  raw: string;
  tex: string;
  display: boolean;
}

const BLOCK_START = /^ {0,3}(?:\$\$|\\\[)/m;
const BLOCK_DOLLAR = /^ {0,3}\$\$([\s\S]+?)\$\$[ \t]*(?:\n|$)/;
const BLOCK_BRACKET = /^ {0,3}\\\[([\s\S]+?)\\\][ \t]*(?:\n|$)/;
const INLINE_START = /(?<!\\)\$|\\\(/;
const INLINE_PAREN = /^\\\(([\s\S]+?)\\\)/;
const INLINE_DOUBLE = /^\$\$([\s\S]+?)\$\$/;
/* The closer may not be followed by a digit (pandoc) nor, M8.12, by a
 * letter: `$HOME/$PATH`, `$foo-$bar` and `$A,$B` are prose, `$x$ and`
 * still math; `$n$th` is the price, written `$n$-th` by convention. */
const INLINE_DOLLAR =
  /^\$(?![\s$])((?:[^$\\\n`]|\\[\s\S]|\n(?!\n))+?)(?<![\s\\])\$(?![\d\p{L}])/u;

/* Cheap pre-check before loading the engine: a delimiter opener anywhere. */
export function hasMath(source: string): boolean {
  return /\$|\\[([]/.test(source);
}

function escapeHtml(text: string): string {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/* Rendered MathML when the engine is here and the TeX parses; the
 * delimited source as text otherwise (a block keeps its own line). */
function render(token: MathToken): string {
  const engine = mathEngine.render;
  if (engine !== null) {
    const html = engine(token.tex, token.display);
    if (html !== null) return html;
  }
  const hint = mathEngine.failed ? ' title="The math renderer did not load; reload the page."' : "";
  return token.type === "mathBlock"
    ? `<p class="math-src"${hint}>${escapeHtml(token.raw.trim())}</p>`
    : `<span class="math-src"${hint}>${escapeHtml(token.raw)}</span>`;
}

const blockMath: TokenizerAndRendererExtension = {
  name: "mathBlock",
  level: "block",
  start: (src) => BLOCK_START.exec(src)?.index,
  tokenizer(src): MathToken | undefined {
    const match = BLOCK_DOLLAR.exec(src) ?? BLOCK_BRACKET.exec(src);
    if (!match) return undefined;
    return { type: "mathBlock", raw: match[0], tex: match[1].trim(), display: true };
  },
  renderer: (token) => render(token as MathToken),
};

const inlineMath: TokenizerAndRendererExtension = {
  name: "mathInline",
  level: "inline",
  start: (src) => {
    const index = src.search(INLINE_START);
    return index === -1 ? undefined : index;
  },
  tokenizer(src): MathToken | undefined {
    const paren = INLINE_PAREN.exec(src);
    if (paren) return { type: "mathInline", raw: paren[0], tex: paren[1].trim(), display: false };
    const double = INLINE_DOUBLE.exec(src);
    if (double) return { type: "mathInline", raw: double[0], tex: double[1].trim(), display: true };
    const single = INLINE_DOLLAR.exec(src);
    if (single) return { type: "mathInline", raw: single[0], tex: single[1], display: false };
    return undefined;
  },
  renderer: (token) => render(token as MathToken),
};

marked.use({ extensions: [blockMath, inlineMath] });

/* Temml's cap on user-specified lengths (\rule, \hspace, \genfrac …), in
 * em, width and height: past it a formula is a scroll-wrecking rectangle. */
const MAX_SIZE_EM: [number, number] = [20, 20];
/* The one inline style worth keeping: \boxed's frame. Every inline style
 * is stripped downstream (sanitizer and CSP alike), so it becomes a class
 * math.css draws. Colour, \raisebox and align widths are lost, accepted. */
const BOXED_STYLE = / style="padding:3pt;border:1px solid;?"/g;

let loading: Promise<void> | null = null;

/* Load Temml, its stylesheet and math.css (whose font-face fetches the
 * math font on the first formula painted) once; concurrent callers share
 * the promise.
 * A failed load leaves the source-text rendering, flagged (M8.12): the
 * browser memoises the failed import, so a retry without a reload rejects
 * at once. */
export function loadMath(): Promise<void> {
  if (mathEngine.render !== null) return Promise.resolve();
  if (loading === null) {
    loading = Promise.all([
      import("temml"),
      import("temml/dist/Temml-Local.css"),
      import("./math.css"),
    ])
      .then(([temml]) => {
        mathEngine.render = (tex, display) => {
          try {
            return temml.default
              .renderToString(tex, { displayMode: display, throwOnError: true, maxSize: MAX_SIZE_EM })
              .replace(BOXED_STYLE, ' class="tml-boxed"');
          } catch {
            return null;
          }
        };
      })
      .catch((error: unknown) => {
        mathEngine.failed = true;
        throw error;
      })
      .finally(() => {
        loading = null;
      });
  }
  return loading;
}

/* Markdown.svelte's hook: start the load when a source first shows a
 * delimiter. Errors are swallowed here; the next source retries. */
export function ensureMath(source: string): void {
  if (mathEngine.render !== null || !hasMath(source)) return;
  void loadMath().catch(() => undefined);
}
