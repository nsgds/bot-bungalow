/* Characters that change how a line reads without showing themselves, cut
 * out of a text as markers ("⟨U+202E⟩") so a line on screen is its bytes:
 * the bidi controls, zero-width and other default-ignorable characters,
 * variation selectors and tag characters. A joiner between two non-ASCII
 * characters (emoji, Indic and Persian scripts), an emoji's own
 * presentation selector and the tag run of the three flags that have one stay
 * as they are. Pure. */

const HIDDEN =
  /[\u00AD\u034F\u061C\u115F\u1160\u17B4\u17B5\u180E\u200B-\u200F\u202A-\u202E\u2060-\u206F\u3164\uFE00-\uFE0F\uFEFF\uFFA0\uFFF9-\uFFFB\u{1D173}-\u{1D17A}\u{E0000}-\u{E007F}\u{E0100}-\u{E01EF}]/gu;

const ANY = new RegExp(HIDDEN.source, "u");
const JOINERS = new Set([0x200c, 0x200d]);
const PRESENTATION = new Set([0xfe0e, 0xfe0f]);
const EMOJI = /^[\p{Emoji}\p{Extended_Pictographic}]$/u;
const KEYCAP = 0x20e3;
const BLACK_FLAG = 0x1f3f4;

/* The three flags there are (England, Scotland, Wales), as the tag characters
 * after the black flag. Any other run draws as a plain flag, or as nothing,
 * whatever it says. */
const FLAG_TAGS = ["gbeng", "gbsct", "gbwls"].map((name) =>
  String.fromCodePoint(...[...name].map((letter) => 0xe0000 + letter.charCodeAt(0)), 0xe007f),
);
const LONGEST_FLAG = 6;

export interface TextPart {
  text: string;
  /* A marker standing for one hidden character. */
  mark: boolean;
}

const isTag = (cp: number) => cp >= 0xe0020 && cp <= 0xe007f;

function codePointBefore(text: string, at: number): number | undefined {
  if (at <= 0) return undefined;
  const low = text.charCodeAt(at - 1);
  if (at >= 2 && low >= 0xdc00 && low <= 0xdfff) {
    const high = text.charCodeAt(at - 2);
    if (high >= 0xd800 && high <= 0xdbff) return text.codePointAt(at - 2);
  }
  return low;
}

/* U+FE0E/U+FE0F right after an emoji; after a digit, # or * only in a
 * keycap ("1️⃣"). */
function presents(text: string, at: number): boolean {
  const before = codePointBefore(text, at);
  if (before === undefined || !EMOJI.test(String.fromCodePoint(before))) return false;
  return before > 0x7f || text.codePointAt(at + 1) === KEYCAP;
}

function kept(text: string, at: number, cp: number): boolean {
  if (PRESENTATION.has(cp)) return presents(text, at);
  if (JOINERS.has(cp)) {
    const before = codePointBefore(text, at);
    const after = text.codePointAt(at + 1);
    return before !== undefined && after !== undefined && before > 0x7f && after > 0x7f;
  }
  if (isTag(cp)) {
    let back = at;
    for (;;) {
      const before = codePointBefore(text, back);
      if (before === BLACK_FLAG) break;
      if (before === undefined || !isTag(before) || at - back > 2 * LONGEST_FLAG) return false;
      back -= 2;
    }
    return FLAG_TAGS.some((tags) => text.startsWith(tags, back) && at < back + tags.length);
  }
  return false;
}

export function markerOf(cp: number): string {
  return `⟨U+${cp.toString(16).toUpperCase().padStart(4, "0")}⟩`;
}

/* At most `maxMarks` markers are parts of their own; past them the rest is
 * one plain part with its markers written inline, so a text full of hidden
 * characters never makes a part for each. */
export function revealHidden(text: string, maxMarks = Infinity): TextPart[] {
  if (!ANY.test(text)) return [{ text, mark: false }];
  const parts: TextPart[] = [];
  let from = 0;
  let marks = 0;
  let rest: string[] | null = null;
  for (const match of text.matchAll(HIDDEN)) {
    const at = match.index;
    const cp = match[0].codePointAt(0)!;
    if (kept(text, at, cp)) continue;
    if (rest === null && marks >= maxMarks) rest = [];
    if (rest !== null) {
      rest.push(text.slice(from, at), markerOf(cp));
    } else {
      if (at > from) parts.push({ text: text.slice(from, at), mark: false });
      parts.push({ text: markerOf(cp), mark: true });
      marks += 1;
    }
    from = at + match[0].length;
  }
  if (rest !== null) {
    rest.push(text.slice(from));
    parts.push({ text: rest.join(""), mark: false });
  } else if (from < text.length) {
    parts.push({ text: text.slice(from), mark: false });
  }
  return parts;
}

/* The same, as one string (markers inline), where only text fits: a title. */
export function revealedString(text: string): string {
  return revealHidden(text)
    .map((part) => part.text)
    .join("");
}
