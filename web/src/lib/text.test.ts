/* The body face and text size registries against what applies them:
 * styles/fonts.css (a rule per face and per size step, a @font-face per
 * shipped file), public/fonts (every file present, an OFL beside each
 * family), public/prepaint.js (the hint keys and the shape rule), and the
 * apply/resolve functions. Plus the premise the size setting rests on: no
 * font-size in the app is in px. */
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import {
  applyFont,
  applyTextSize,
  currentFont,
  currentTextSize,
  DEFAULT_FONT_ID,
  DEFAULT_TEXT_SIZE_ID,
  FONT_HINT_KEY,
  FONTS,
  isFontId,
  resolveFont,
  resolveTextSize,
  SIZE_HINT_KEY,
  TEXT_SIZES,
} from "./text";

const HERE = dirname(fileURLToPath(import.meta.url));
const FONTS_CSS = readFileSync(resolve(HERE, "../styles/fonts.css"), "utf8");
const PREPAINT = readFileSync(resolve(HERE, "../../public/prepaint.js"), "utf8");
const FONT_DIR = resolve(HERE, "../../public/fonts");
const ID_RULE = /^[a-z][a-z0-9-]{0,31}$/;

afterEach(() => {
  delete document.documentElement.dataset.font;
  delete document.documentElement.dataset.size;
  localStorage.clear();
});

describe("FONTS and fonts.css", () => {
  it("ships ten faces, the system default first, every id within the server's shape rule", () => {
    expect(FONTS.length).toBe(10);
    expect(FONTS[0].id).toBe(DEFAULT_FONT_ID);
    for (const font of FONTS) expect(font.id).toMatch(ID_RULE);
    expect(new Set(FONTS.map((font) => font.id)).size).toBe(FONTS.length);
  });

  it("every non-default face has a data-font rule paired with its sample class; the default has the class alone", () => {
    for (const font of FONTS) {
      const rule = new RegExp(`html\\[data-font="${font.id}"\\],\\s*\\.font-${font.id}\\s*\\{[^}]*--font-body:`);
      if (font.id === DEFAULT_FONT_ID) expect(FONTS_CSS).not.toMatch(rule);
      else expect(FONTS_CSS).toMatch(rule);
    }
    /* Under another face, the System sample must still show the system
     * stack rather than inherit the page's --font-body. */
    expect(FONTS_CSS).toMatch(/\n\.font-system\s*\{[^}]*--font-body:\s*system-ui/);
    expect(FONTS_CSS).not.toMatch(/html\[data-font="system"\]/);
  });

  it("every @font-face file is shipped, and each shipped family has its OFL text beside it", () => {
    const urls = Array.from(FONTS_CSS.matchAll(/url\("\/fonts\/([^"]+)"\)/g), (m: RegExpMatchArray) => m[1]);
    expect(urls.length).toBeGreaterThanOrEqual(9);
    for (const file of urls) expect(existsSync(resolve(FONT_DIR, file)), file).toBe(true);
    const licences = (readdirSync(FONT_DIR) as string[]).filter((name: string) => name.startsWith("OFL-"));
    /* Eight body/code families plus the math font. */
    expect(licences.length).toBe(9);
    for (const file of urls) {
      /* Static weights are suffixed -400/-700; a variable file is bare. */
      const family = file.replace(/(-[47]00)?\.woff2$/, "");
      expect(licences.some((name: string) => name === `OFL-${family}.txt`), family).toBe(true);
    }
  });

  it("every quoted family a face rule names has a @font-face", () => {
    const declared = new Set(
      Array.from(FONTS_CSS.matchAll(/@font-face\s*\{[^}]*font-family:\s*"([^"]+)"/g), (m: RegExpMatchArray) => m[1]),
    );
    const named = Array.from(
      FONTS_CSS.matchAll(/\.font-[a-z-]+\s*\{\s*--font-body:\s*"([^"]+)"/g),
      (m: RegExpMatchArray) => m[1],
    );
    expect(named.length).toBe(8);
    for (const family of named) expect(declared.has(family), family).toBe(true);
    expect(declared.has("JetBrains Mono")).toBe(true);
  });

  it("the size steps are the registry's percentages; the default sets nothing", () => {
    for (const size of TEXT_SIZES) {
      const rule = new RegExp(`html\\[data-size="${size.id}"\\]\\s*\\{\\s*font-size:\\s*${size.percent}%`);
      if (size.id === DEFAULT_TEXT_SIZE_ID) expect(FONTS_CSS).not.toMatch(rule);
      else expect(FONTS_CSS).toMatch(rule);
    }
    expect(TEXT_SIZES.map((size) => size.id)).toEqual(["s", "m", "l", "xl"]);
  });

  it("no font-size in the app is in px, so the root size scales all text", () => {
    const src = resolve(HERE, "..");
    const walk = (dir: string): string[] =>
      (readdirSync(dir, { withFileTypes: true }) as { isDirectory(): boolean; name: string }[]).flatMap((entry) =>
        entry.isDirectory() ? walk(resolve(dir, entry.name)) : [resolve(dir, entry.name)],
      );
    const offenders = walk(src)
      .filter((file) => /\.(svelte|css)$/.test(file))
      .filter((file) => /font-size:\s*[\d.]+px/.test(readFileSync(file, "utf8")));
    expect(offenders).toEqual([]);
  });

  it("prepaint.js reads the same hint keys and the same shape rule", () => {
    expect(PREPAINT).toContain(`"${FONT_HINT_KEY}"`);
    expect(PREPAINT).toContain(`"${SIZE_HINT_KEY}"`);
    expect(PREPAINT).toContain(`"${DEFAULT_FONT_ID}"`);
    expect(PREPAINT).toContain(`"${DEFAULT_TEXT_SIZE_ID}"`);
    expect(PREPAINT.match(/\/\^\[a-z\]\[a-z0-9-\]\{0,31\}\$\//g)?.length).toBe(3);
  });
});

describe("resolve / apply", () => {
  it("keeps a registered id and falls back to the default otherwise", () => {
    expect(resolveFont("mali")).toBe("mali");
    expect(resolveFont("no-such-face")).toBe(DEFAULT_FONT_ID);
    expect(resolveFont(null)).toBe(DEFAULT_FONT_ID);
    expect(isFontId(42)).toBe(false);
    expect(resolveTextSize("xl")).toBe("xl");
    expect(resolveTextSize("xxl")).toBe(DEFAULT_TEXT_SIZE_ID);
    expect(resolveTextSize(undefined)).toBe(DEFAULT_TEXT_SIZE_ID);
  });

  it("sets the attributes and writes the unscoped hints; the default is the absence of the attribute", () => {
    expect(applyFont("inter")).toBe("inter");
    expect(document.documentElement.dataset.font).toBe("inter");
    expect(localStorage.getItem(FONT_HINT_KEY)).toBe("inter");
    expect(currentFont()).toBe("inter");
    expect(applyFont("unknown")).toBe(DEFAULT_FONT_ID);
    expect(document.documentElement.hasAttribute("data-font")).toBe(false);
    expect(localStorage.getItem(FONT_HINT_KEY)).toBe(DEFAULT_FONT_ID);
    expect(applyTextSize("s")).toBe("s");
    expect(document.documentElement.dataset.size).toBe("s");
    expect(localStorage.getItem(SIZE_HINT_KEY)).toBe("s");
    expect(currentTextSize()).toBe("s");
    applyTextSize(DEFAULT_TEXT_SIZE_ID);
    expect(document.documentElement.hasAttribute("data-size")).toBe(false);
  });

  it("current* ignore an attribute naming nothing registered", () => {
    document.documentElement.dataset.font = "aurora";
    document.documentElement.dataset.size = "huge";
    expect(currentFont()).toBe(DEFAULT_FONT_ID);
    expect(currentTextSize()).toBe(DEFAULT_TEXT_SIZE_ID);
  });
});

describe("public/prepaint.js", () => {
  function run(): void {
    new Function("window", "document", "localStorage", PREPAINT)(window, document, localStorage);
  }

  it("applies hinted face and size before the app runs; defaults and malformed values set nothing", () => {
    localStorage.setItem(FONT_HINT_KEY, "mali");
    localStorage.setItem(SIZE_HINT_KEY, "xl");
    run();
    expect(document.documentElement.getAttribute("data-font")).toBe("mali");
    expect(document.documentElement.getAttribute("data-size")).toBe("xl");
    delete document.documentElement.dataset.font;
    delete document.documentElement.dataset.size;
    localStorage.setItem(FONT_HINT_KEY, DEFAULT_FONT_ID);
    localStorage.setItem(SIZE_HINT_KEY, 'x"><script>');
    run();
    expect(document.documentElement.hasAttribute("data-font")).toBe(false);
    expect(document.documentElement.hasAttribute("data-size")).toBe(false);
  });
});
