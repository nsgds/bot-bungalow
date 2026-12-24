import DOMPurify from "dompurify";
import { Marked, marked, type TokenizerAndRendererExtension } from "marked";
import { mentionLabel, mentionParts, type MentionChat } from "./mentions";
import { build } from "./router";
import "./math";

/* Model output is untrusted HTML-wise: everything rendered via {@html} must
 * pass through here.
 *
 * The profile is tightened beyond DOMPurify's defaults,
 * which kept enough HTML for model output to render a working password form
 * and a position:fixed overlay covering the app's own chrome. Forbidden:
 * form-control elements (nothing in the transcript UI wants one; the cost is
 * GFM task-list checkboxes, whose text still renders) and CSS injection via
 * the style attribute or a style element.
 *
 * `hidden` is forbidden too. It keeps text off screen while leaving
 * it in textContent, which is what the code-block copy button reads
 * (copy.ts) — a hidden span inside a fence would put text on the clipboard
 * the transcript never showed. Dropping the attribute makes the text render
 * instead, closing that channel. A closed <details> is the same channel
 * through the UA stylesheet, so `details` and `summary` go the same way:
 * the elements are dropped, their text stays and renders. */
const FORBID_TAGS = [
  "form",
  "input",
  "button",
  "textarea",
  "select",
  "option",
  "optgroup",
  "label",
  "fieldset",
  "legend",
  "style",
  "details",
  "summary",
];
const FORBID_ATTR = ["style", "hidden"];

/* Two attribute rules the allowlists cannot express (M8.4). `class` is
 * kept on MathML elements (Temml's layout classes) and on the renderer's
 * own markers — `language-*` from a fence, `math-src` from the math
 * extension — and dropped everywhere else: with the math stylesheet
 * loaded, model HTML could otherwise claim an unscoped Temml class (one
 * paints an absolutely positioned rectangle in currentColor). MathML
 * length attributes are dropped past MATH_MAX_LENGTH: Temml caps what it
 * emits (math.ts), but raw MathML in model output reaches here directly. */
const MATHML_NS = "http://www.w3.org/1998/Math/MathML";
const OWN_CLASSES = /^(?:math-src|language-[\w.+#-]+)$/;
const MATH_LENGTH_ATTRS = new Set([
  "width",
  "height",
  "depth",
  "lspace",
  "rspace",
  "voffset",
  "linethickness",
  "mathsize",
  "minsize",
  "maxsize",
]);
/* M8.12: the cap is in em, whatever the unit — `49em` was 49 times the
 * root size under a unit-blind number cap. Twenty matches Temml's own
 * maxSize (math.ts); a unit not listed is dropped rather than guessed. */
const MATH_MAX_EM = 20;
const EM_PER_UNIT: Record<string, number> = {
  "": 1,
  em: 1,
  rem: 1,
  ex: 0.5,
  ch: 0.5,
  px: 1 / 16,
  pt: 1 / 12,
  pc: 1,
  "%": 1 / 100,
  cm: 2.36,
  mm: 0.236,
  in: 6,
};
const MATH_LENGTH = /^\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?)\s*([a-z%]*)\s*$/i;
/* Nesting depth: each level shrinks or grows the script size by the
 * scriptsizemultiplier; -30 grew glyphs to thousands of pixels. */
const MATH_MAX_SCRIPTLEVEL = 3;

/* A length in em, or null when the value is not one the cap can reckon. */
function mathLengthEm(value: string): number | null {
  const match = MATH_LENGTH.exec(value);
  if (match === null) return null;
  const factor = EM_PER_UNIT[match[2].toLowerCase()];
  if (factor === undefined) return null;
  const em = Math.abs(parseFloat(match[1])) * factor;
  return Number.isFinite(em) ? em : null;
}

export function mathLengthAllowed(value: string, scale = 1): boolean {
  const em = mathLengthEm(value);
  return em !== null && em * scale <= MATH_MAX_EM;
}

/* Sizes compound (M8.12 review): em resolves against the element's own
 * font size, `mathsize` multiplies it, and each negative script level
 * grows it by 1/0.71 — a 20 em space under a 20 em mathsize under three
 * nested -3 levels was two hundred thousand pixels. So the cap is on the
 * EFFECTIVE size: the product of every surviving mathsize and the
 * cumulative script level from the root down to, and including, the
 * element (DOMPurify sanitises parents before children, so what a parent
 * still carries is what survived). */
const SCRIPT_GROWTH = 1 / 0.71;
const SCRIPTLEVEL = /^\s*([+-]?)(\d+)\s*$/;

function ownScale(ownMathsize: string | null): number {
  if (ownMathsize === null) return 1;
  const em = mathLengthEm(ownMathsize);
  return em === null ? 1 : em;
}

function scriptLevelOf(value: string | null, parentLevel: number): number {
  const match = SCRIPTLEVEL.exec(value ?? "");
  if (match === null) return parentLevel;
  const steps = parseInt(match[2], 10);
  return match[1] === "" ? steps : match[1] === "-" ? parentLevel - steps : parentLevel + steps;
}

/* The scale at `node` from every MathML ancestor (not the node itself). */
function ancestorScale(node: Element): { scale: number; level: number } {
  const chain: Element[] = [];
  for (let el = node.parentElement; el && el.namespaceURI === MATHML_NS; el = el.parentElement) {
    chain.unshift(el);
  }
  let scale = 1;
  let level = 0;
  for (const el of chain) {
    scale *= ownScale(el.getAttribute("mathsize"));
    level = scriptLevelOf(el.getAttribute("scriptlevel"), level);
  }
  return { scale: scale * Math.pow(SCRIPT_GROWTH, Math.max(0, -level)), level };
}

/* True only inside renderUserMarkdown's sanitise call: the mention link's
 * class and chat id are the user-text renderer's own, and model output can
 * never carry them (a forged in-app link). */
let userPass = false;

DOMPurify.addHook("uponSanitizeAttribute", (node, data) => {
  const math = node.namespaceURI === MATHML_NS;
  if (data.attrName === "data-chat-id") {
    if (!userPass) data.keepAttr = false;
    return;
  }
  if (data.attrName === "class") {
    if (userPass && data.attrValue === "mention" && node.nodeName === "A") return;
    if (!math && !OWN_CLASSES.test(data.attrValue)) data.keepAttr = false;
    return;
  }
  if (!math) return;
  const above = ancestorScale(node);
  if (data.attrName === "mathsize") {
    const em = mathLengthEm(data.attrValue);
    if (em === null || em * above.scale > MATH_MAX_EM) data.keepAttr = false;
    return;
  }
  if (data.attrName === "scriptlevel") {
    const level = scriptLevelOf(data.attrValue, above.level);
    if (!SCRIPTLEVEL.test(data.attrValue) || Math.abs(level) > MATH_MAX_SCRIPTLEVEL) {
      data.keepAttr = false;
    }
    return;
  }
  if (MATH_LENGTH_ATTRS.has(data.attrName)) {
    // The element's own mathsize (if it survives) scales its lengths too;
    // read what the element carries now — a dropped one reads as none.
    const own = ownScale(node.getAttribute("mathsize"));
    if (!mathLengthAllowed(data.attrValue, above.scale * own)) data.keepAttr = false;
  }
});

/* marked's emphasis and link scans are quadratic in unmatched openers:
 * 32 KB of `*a ` took thirty seconds to render once (M8.12 review). Past
 * this many delimiter characters outside code, the text is shown as
 * written — on every path, live or static. */
export const MARKDOWN_MAX_DELIMITERS = 4000;
const DELIMITERS = /[*_[\]]/g;

export function plainHtml(text: string): string {
  const escaped = text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  return `<pre class="plain-text">${escaped}</pre>`;
}

export function tooManyDelimiters(source: string): boolean {
  const outsideCode = source.replace(/```[\s\S]*?(```|$)/g, "").replace(/`[^`\n]*`/g, "");
  return (outsideCode.match(DELIMITERS)?.length ?? 0) > MARKDOWN_MAX_DELIMITERS;
}

/* Quotes and lists nested on one line: the parser takes a second at a
 * thousand levels and overflows the stack at a few thousand, and a model
 * stuck on one character writes them. One pass; a rule ("- - - -") nests
 * nothing. */
export const MARKDOWN_MAX_NESTING = 100;

export function nestedTooDeep(source: string): boolean {
  let levels = 0;
  let indent = 0;
  let leading = true;
  let rule = true;
  let fence = ""; // a code block nests nothing
  for (let at = 0; at <= source.length; at++) {
    const char = source[at] ?? "\n";
    if (leading && (char === "`" || char === "~") && source.startsWith(char.repeat(3), at)) {
      if (fence === "") fence = char;
      else if (fence === char) fence = "";
      leading = false;
    }
    if (fence !== "" && char !== "\n") {
      rule = true;
      if (char !== " " && char !== "\t") leading = false;
      continue;
    }
    if (char === "\n") {
      if (!rule && levels > MARKDOWN_MAX_NESTING) return true;
      levels = indent = 0;
      leading = rule = true;
    } else if (char === " " || char === "\t") {
      if (leading && levels === 0) indent += char === "\t" ? 4 : 1;
    } else if (char !== " " && char !== "\t" && char !== "\r") {
      if (char !== "-" && char !== "*") rule = false;
      if (!leading) continue;
      const next = source[at + 1];
      const spaced = next === " " || next === "\t";
      const marker = char === ">" || ("-*+.)".includes(char) && spaced);
      /* The first one counts what it is set in by: two columns a level. */
      if (marker) levels += levels === 0 ? 1 + Math.floor(indent / 2) : 1;
      else if (char < "0" || char > "9") leading = false;
    }
  }
  return false;
}

export function renderMarkdown(source: string): string {
  if (tooManyDelimiters(source) || nestedTooDeep(source)) return plainHtml(source);
  try {
    const html = marked.parse(source, { async: false, gfm: true });
    return plainPre(DOMPurify.sanitize(html, { FORBID_TAGS, FORBID_ATTR, RETURN_DOM_FRAGMENT: true }));
  } catch {
    return plainHtml(source); // one message the parser can't take never costs the chat
  }
}

/* A <pre> keeps its text alone (in its <code>, when it has one). A fence
 * never holds markup, so any inside is raw HTML from the model, and there is
 * always one more element that keeps text off screen while the block's copy
 * button takes it (a closed <dialog>, <datalist>, <rp>, a popover): as text,
 * what is copied is what is drawn. */
function plainPre(fragment: DocumentFragment): string {
  for (const pre of fragment.querySelectorAll("pre")) {
    if (pre.childElementCount === 0) continue;
    const code = pre.querySelector("code");
    if (code !== null && code.parentNode === pre && pre.childNodes.length === 1) {
      if (code.childElementCount > 0) code.textContent = code.textContent;
      continue;
    }
    const text = pre.textContent;
    if (code === null) pre.textContent = text;
    else {
      const only = code.cloneNode(false) as Element;
      only.textContent = text;
      pre.replaceChildren(only);
    }
  }
  const holder = document.createElement("div");
  holder.append(fragment);
  return holder.innerHTML;
}

function escapeHtml(text: string): string {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

/* What the signed-in user typed, formatted (M15). Its own Marked instance,
 * so nothing here reaches model output and the math extension (registered
 * on the global instance) does not reach user text: `$` is common in what
 * people type. Raw HTML renders as the characters typed, single newlines
 * are kept, and in a project chat a mention token is the same link
 * MentionText draws. The result still passes the model-output profile. */
let mentionChats: readonly MentionChat[] | null = null;

const mention: TokenizerAndRendererExtension = {
  name: "mention",
  level: "inline",
  start: (src) => src.indexOf("@[#"),
  tokenizer(src) {
    const match = /^@\[#(\d+)([^\]\n]*)\]/.exec(src);
    return match ? { type: "mention", raw: match[0] } : undefined;
  },
  renderer(token) {
    const part = mentionParts(token.raw, mentionChats)[0];
    if (part === undefined || part.kind !== "mention") return escapeHtml(token.raw);
    const label = `<bdi>${escapeHtml(mentionLabel(part))}</bdi>`;
    if (part.id === null) return label;
    const href = escapeHtml(build({ kind: "chat", id: part.id }));
    return `<a class="mention" href="${href}" data-chat-id="${escapeHtml(part.id)}">${label}</a>`;
  },
};

const plainMarked = new Marked({
  gfm: true,
  breaks: true,
  renderer: { html: (token) => escapeHtml(token.text) },
});
const mentionMarked = new Marked({
  gfm: true,
  breaks: true,
  renderer: { html: (token) => escapeHtml(token.text) },
  extensions: [mention],
});

export function renderUserMarkdown(source: string, chats: readonly MentionChat[] | null = null, mentions = false): string {
  if (tooManyDelimiters(source) || nestedTooDeep(source)) return plainHtml(source);
  mentionChats = chats;
  try {
    const html = (mentions ? mentionMarked : plainMarked).parse(source, { async: false }) as string;
    userPass = true;
    return DOMPurify.sanitize(html, { FORBID_TAGS, FORBID_ATTR });
  } catch {
    return plainHtml(source);
  } finally {
    userPass = false;
    mentionChats = null;
  }
}
