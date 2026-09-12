/* The colour-scheme registry and its two application paths: theme.ts's
 * applyScheme (the app, after /api/me) and public/prepaint.js (before first
 * paint, plain JS that cannot import theme.ts) — the key name and the id
 * shape are duplicated between them, so both are pinned here against
 * tokens.css and each other. */
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  applyScheme,
  currentScheme,
  DEFAULT_SCHEME_ID,
  isSchemeId,
  resolveScheme,
  SCHEME_HINT_KEY,
  SCHEMES,
} from "./theme";

/* Paths via fileURLToPath: under the jsdom environment `URL` is jsdom's,
 * which Node's fs does not accept. */
const HERE = dirname(fileURLToPath(import.meta.url));
const TOKENS = readFileSync(resolve(HERE, "../styles/tokens.css"), "utf8");
const PREPAINT = readFileSync(resolve(HERE, "../../public/prepaint.js"), "utf8");
const FAVICON = readFileSync(resolve(HERE, "../../public/favicon.svg"), "utf8");
const TOKEN_NAMES = [
  "--scheme",
  "--bg",
  "--bg-elev",
  "--bg-hover",
  "--fg",
  "--fg-dim",
  "--accent",
  "--accent-text",
  "--accent-tint",
  "--border",
  "--on-accent",
  "--danger",
  "--danger-tint",
  "--logo-body",
];

/* The CSS block for one scheme: `:root` for the default, the attribute
 * selector otherwise. */
function block(id: string): string {
  const selector = id === DEFAULT_SCHEME_ID ? ":root" : `[data-scheme="${id}"]`;
  const start = TOKENS.indexOf(`${selector} {`);
  if (start < 0) throw new Error(`no token block for ${id}`);
  /* Comments stripped: the contrast notes name tokens too. */
  return TOKENS.slice(start, TOKENS.indexOf("}", start)).replace(/\/\*[\s\S]*?\*\//g, "");
}

function token(css: string, name: string): string | null {
  const match = new RegExp(`^\\s*${name}: ([^;]+);`, "m").exec(css);
  return match === null ? null : match[1].trim();
}

beforeEach(() => {
  localStorage.clear();
  delete document.documentElement.dataset.scheme;
});

afterEach(() => {
  localStorage.clear();
  delete document.documentElement.dataset.scheme;
});

describe("SCHEMES registry", () => {
  it("ships exactly the ten schemes, the default first (M6.1: five light, five dark)", () => {
    expect(SCHEMES.map((scheme) => scheme.id)).toEqual([
      "lavender-light",
      "lavender-dark",
      "slate",
      "paper",
      "ember",
      "tide",
      "rose",
      "forest",
      "bw",
      "bw-dark",
    ]);
    expect(SCHEMES[0].id).toBe(DEFAULT_SCHEME_ID);
    expect(SCHEMES.map((scheme) => scheme.dark)).toEqual([
      false,
      true,
      true,
      false,
      true,
      false,
      false,
      true,
      false,
      true,
    ]);
    /* The monochrome pair, by their Settings labels; Grayscale is gone. */
    expect(SCHEMES.filter((scheme) => scheme.id === "bw")[0].label).toBe("Black & White");
    expect(SCHEMES.filter((scheme) => scheme.id === "bw-dark")[0].label).toBe("B&W Inverted");
    expect(SCHEMES.some((scheme) => scheme.id === "grayscale")).toBe(false);
    expect(TOKENS).not.toContain('[data-scheme="grayscale"]');
  });

  it("every id matches the server's shape rule and prepaint's copy of it", () => {
    for (const scheme of SCHEMES) expect(scheme.id).toMatch(/^[a-z][a-z0-9-]{0,31}$/);
    expect(PREPAINT).toContain("/^[a-z][a-z0-9-]{0,31}$/");
    expect(PREPAINT).toContain(`"${SCHEME_HINT_KEY}"`);
    expect(PREPAINT).toContain(`"${DEFAULT_SCHEME_ID}"`);
  });

  it("each scheme has a complete token block in tokens.css, --scheme matching `dark`", () => {
    for (const scheme of SCHEMES) {
      const css = block(scheme.id);
      for (const name of TOKEN_NAMES) expect(token(css, name), `${scheme.id} ${name}`).not.toBeNull();
      expect(token(css, "--scheme")).toBe(scheme.dark ? "dark" : "light");
      expect(token(css, "--bg")).toBe(scheme.swatch.bg);
      expect(token(css, "--accent")).toBe(scheme.swatch.accent);
      expect(token(css, "--fg")).toBe(scheme.swatch.fg);
    }
  });

  it("the two monochrome schemes are achromatic: every colour token has equal channels", () => {
    for (const id of ["bw", "bw-dark"]) {
      const css = block(id);
      for (const name of TOKEN_NAMES.filter((n) => n !== "--scheme")) {
        const value = token(css, name) ?? "";
        expect(value, `${id} ${name}`).toMatch(/^#([0-9a-f]{2})\1\1$/);
      }
    }
    expect(token(block("bw"), "--bg")).toBe("#ffffff");
    expect(token(block("bw"), "--fg")).toBe("#000000");
    expect(token(block("bw"), "--accent")).toBe("#000000");
    expect(token(block("bw"), "--on-accent")).toBe("#ffffff");
  });

  it("M5.10/M6.1: the monochrome pair is TRUE black and white, mirrored, and shares one token-written layer", () => {
    for (const name of TOKEN_NAMES.filter((n) => n !== "--scheme")) {
      const light = token(block("bw"), name);
      const dark = token(block("bw-dark"), name);
      expect(light, name).toMatch(/^#(000000|ffffff)$/);
      /* The inverted scheme is the exact mirror. */
      expect(dark, name).toBe(light === "#000000" ? "#ffffff" : "#000000");
    }
    expect(token(block("bw"), "--scheme")).toBe("light");
    expect(token(block("bw-dark"), "--scheme")).toBe("dark");
    /* The layer is loaded, scoped to BOTH schemes on every rule, and names
     * no colour at all — it is written in var(--fg) / var(--bg). */
    const layer = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8");
    const body = layer.replace(/\/\*[\s\S]*?\*\//g, "");
    const rules = body.match(/[^{}]+\{/g) ?? [];
    expect(rules.length).toBeGreaterThan(10);
    for (const rule of rules) {
      expect(rule.trim(), rule).toMatch(/^html:is\(\[data-scheme="bw"\], \[data-scheme="bw-dark"\]\)/);
    }
    expect(body).not.toMatch(/#[0-9a-fA-F]{3,6}\b/);
    expect(body).not.toMatch(/rgba?\(/);
    expect(body).toContain("var(--fg)");
    expect(body).toContain("var(--bg)");
    /* The spinner's ring and its accent edge are both --fg here, so the
     * rotation needs a cutout; disabled controls are dithered through a
     * checkerboard mask rather than faded to a grey. */
    expect(body).toMatch(/\.spinner \{\s*border-top-color: transparent;/);
    expect(body).toContain("mask-image: repeating-conic-gradient(var(--fg) 0 25%, transparent 0 50%)");
    expect(body).toContain("mask-size: 2px 2px");
    expect(readFileSync(resolve(HERE, "../main.ts"), "utf8")).toContain('import "./styles/bw.css"');
  });

  /* WCAG relative luminance and contrast ratio, from the hex tokens. */
  function luminance(hex: string): number {
    const channel = (i: number) => {
      const c = parseInt(hex.slice(i, i + 2), 16) / 255;
      return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    };
    return 0.2126 * channel(1) + 0.7152 * channel(3) + 0.0722 * channel(5);
  }
  function contrast(a: string, b: string): number {
    const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
    return (hi + 0.05) / (lo + 0.05);
  }

  it("M6.1: every scheme clears WCAG AA text contrast — COMPUTED from the tokens, not recorded", () => {
    /* (foreground, background) pairs that carry text somewhere in the app. */
    const pairs: Array<[string, string]> = [
      ["--fg", "--bg"],
      ["--fg-dim", "--bg"],
      ["--accent-text", "--bg"],
      ["--danger", "--bg"],
      ["--fg", "--bg-elev"],
      ["--fg", "--bg-hover"],
      ["--fg", "--accent-tint"],
      ["--fg", "--danger-tint"],
      ["--on-accent", "--accent"],
    ];
    for (const scheme of SCHEMES) {
      const css = block(scheme.id);
      for (const [fg, bg] of pairs) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${fg} on ${bg} = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(4.5);
      }
      /* --logo-body is not checked: the mark is a logotype, which WCAG
       * exempts from 1.4.3 and 1.4.11 (the default's brand pink is 2.6:1 on
       * its background by design); the registry test above keeps it
       * distinct from the accent, which is what makes the mark two-tone. */
      /* And `dark` in the registry agrees with the tokens. */
      expect(token(css, "--scheme"), scheme.id).toBe(scheme.dark ? "dark" : "light");
      expect(luminance(token(css, "--bg")!) < 0.5, `${scheme.id} bg luminance`).toBe(scheme.dark);
    }
  });

  it("--logo-body differs from --accent in every scheme but the monochrome pair", () => {
    for (const scheme of SCHEMES) {
      const css = block(scheme.id);
      const body = token(css, "--logo-body");
      expect(body, scheme.id).toMatch(/^#[0-9a-f]{6}$/);
      if (scheme.id === "bw") expect(body).toBe("#000000");
      else if (scheme.id === "bw-dark") expect(body).toBe("#ffffff");
      else expect(body).not.toBe(token(css, "--accent"));
    }
    /* The default's body is the mark's own colour, so an <img> load (which
     * paints the fallbacks) and the inlined mark agree under the default. */
    expect(token(block(DEFAULT_SCHEME_ID), "--logo-body")).toBe("#ff4fb8");
  });
});

describe("public/favicon.svg (the mark follows the scheme, M4)", () => {
  it("fills are var() references whose fallbacks are the default scheme's colours", () => {
    const fills = Array.from(FAVICON.matchAll(/fill="([^"]+)"/g), (m: RegExpMatchArray) => m[1]);
    expect(fills).toContain(`var(--accent, ${token(block(DEFAULT_SCHEME_ID), "--accent")})`);
    expect(fills).toContain(`var(--logo-body, ${token(block(DEFAULT_SCHEME_ID), "--logo-body")})`);
    /* The eyes are `var(--logo-eye, #ffffff)` — the surface the
     * inlined mark sits on (tokens.css sets --logo-eye to var(--bg-elev)
     * once, in :root, and no scheme overrides it), so they read as holes;
     * white in the tab icon where the fallback rules. */
    expect(fills.filter((fill) => fill === "var(--logo-eye, #ffffff)")).toHaveLength(2);
    expect(token(TOKENS.slice(TOKENS.indexOf(":root {"), TOKENS.indexOf("}", TOKENS.indexOf(":root {"))), "--logo-eye")).toBe("var(--bg-elev)");
    expect((TOKENS.match(/--logo-eye:/g) ?? []).length).toBe(1);
    /* Nothing is coloured by a literal. */
    expect(fills.filter((fill) => fill.startsWith("#"))).toHaveLength(0);
  });

  it("no double hyphen inside a comment (XML forbids it; the file would not decode)", () => {
    const comments = Array.from(
      FAVICON.matchAll(/<!--([\s\S]*?)-->/g),
      (m: RegExpMatchArray) => m[1],
    );
    expect(comments.length).toBeGreaterThan(0);
    for (const text of comments) expect(text).not.toContain("--");
    /* And the var() names live in attribute values only. */
    const outsideComments = FAVICON.replace(/<!--[\s\S]*?-->/g, "");
    const hyphenated = outsideComments.match(/--[a-z-]+/g) ?? [];
    expect(new Set(hyphenated)).toEqual(new Set(["--accent", "--logo-body", "--logo-eye"]));
  });
});

describe("resolveScheme / isSchemeId", () => {
  it("keeps a registered id and falls back to the default otherwise", () => {
    expect(resolveScheme("slate")).toBe("slate");
    expect(resolveScheme("lavender-light")).toBe(DEFAULT_SCHEME_ID);
    expect(resolveScheme("no-such-scheme")).toBe(DEFAULT_SCHEME_ID);
    expect(resolveScheme("")).toBe(DEFAULT_SCHEME_ID);
    expect(resolveScheme(null)).toBe(DEFAULT_SCHEME_ID);
    expect(resolveScheme(undefined)).toBe(DEFAULT_SCHEME_ID);
    expect(isSchemeId("paper")).toBe(true);
    expect(isSchemeId(42)).toBe(false);
  });
});

describe("applyScheme", () => {
  it("sets data-scheme and writes the unscoped hint", () => {
    expect(applyScheme("slate")).toBe("slate");
    expect(document.documentElement.dataset.scheme).toBe("slate");
    expect(localStorage.getItem(SCHEME_HINT_KEY)).toBe("slate");
    expect(currentScheme()).toBe("slate");
  });

  it("the default is the absence of the attribute", () => {
    applyScheme("paper");
    expect(applyScheme(DEFAULT_SCHEME_ID)).toBe(DEFAULT_SCHEME_ID);
    expect(document.documentElement.hasAttribute("data-scheme")).toBe(false);
    expect(localStorage.getItem(SCHEME_HINT_KEY)).toBe(DEFAULT_SCHEME_ID);
    expect(currentScheme()).toBe(DEFAULT_SCHEME_ID);
  });

  it("an unknown id (a server row from a newer client) falls back to the default", () => {
    applyScheme("slate");
    expect(applyScheme("aurora")).toBe(DEFAULT_SCHEME_ID);
    expect(document.documentElement.hasAttribute("data-scheme")).toBe(false);
    expect(localStorage.getItem(SCHEME_HINT_KEY)).toBe(DEFAULT_SCHEME_ID);
  });

  it("currentScheme ignores an attribute that names nothing registered", () => {
    document.documentElement.dataset.scheme = "aurora";
    expect(currentScheme()).toBe(DEFAULT_SCHEME_ID);
  });
});

describe("public/prepaint.js", () => {
  /* Evaluated as the browser would: a classic script against the jsdom
   * window's localStorage and document. */
  function run(): void {
    new Function("window", "document", "localStorage", PREPAINT)(window, document, localStorage);
  }

  it("applies the hinted scheme before the app runs", () => {
    localStorage.setItem(SCHEME_HINT_KEY, "paper");
    run();
    expect(document.documentElement.getAttribute("data-scheme")).toBe("paper");
  });

  it("leaves the default alone: no hint, the default id, or a malformed value", () => {
    run();
    expect(document.documentElement.hasAttribute("data-scheme")).toBe(false);
    localStorage.setItem(SCHEME_HINT_KEY, DEFAULT_SCHEME_ID);
    run();
    expect(document.documentElement.hasAttribute("data-scheme")).toBe(false);
    localStorage.setItem(SCHEME_HINT_KEY, 'x"><script>');
    run();
    expect(document.documentElement.hasAttribute("data-scheme")).toBe(false);
  });
});
