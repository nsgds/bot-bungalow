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
    /* A project's chat list clips its corners and the header's trail its
     * links: their rings are inset, in B&W and (from their own stylesheets)
     * the colour schemes. */
    expect(body).toMatch(
      /:is\(\.turn-nav \.turn, h1 \.title, \.chat-list a, \.trail-link\):focus-visible \{\s*outline-offset: -3px !important;/,
    );
    expect(readFileSync(resolve(HERE, "./ProjectPage.svelte"), "utf8")).toMatch(
      /\.chat-list a:focus-visible \{\s*outline-offset: -2px;/,
    );
    expect(readFileSync(resolve(HERE, "./Trail.svelte"), "utf8")).toMatch(
      /\.trail-link:focus-visible \{\s*outline-offset: -2px;/,
    );
    /* No shadows: every floating surface is listed, the mode menu and a
     * file row's "⋯" menu included. */
    expect(body).toMatch(
      /:is\(dialog\.panel, dialog, \.menu, \.mode-menu, \.turn-nav, \.entry-menu\) \{\s*box-shadow: none;/,
    );
    expect(readFileSync(resolve(HERE, "./FileBrowser.svelte"), "utf8")).toMatch(/\.entry-menu \{[^}]*box-shadow:/);
    expect(readFileSync(resolve(HERE, "../main.ts"), "utf8")).toContain('import "./styles/bw.css"');
  });

  it("M9.2a: the file store's colour cues have monochrome twins", () => {
    const body = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = (selector: string) => {
      const at = body.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      return body.slice(at, body.indexOf("}", at));
    };
    /* The selected project tab: an inner rule and weight, not the accent. */
    expect(rule('.tabs .tab[aria-selected="true"]')).toMatch(/box-shadow: inset 0 -2px 0 var\(--fg\);\s*font-weight: 700;/);
    /* Progress: a hollow track, a solid fill. */
    expect(rule(".upload-queue .bar")).toMatch(/background: var\(--bg\);\s*outline: 1px solid var\(--fg\);/);
    expect(rule(".upload-queue .fill")).toContain("background: var(--fg);");
    /* The conflict strip, the old-version banner and the version shown: outlined. */
    expect(
      rule(":is(.upload-queue .strip, .move-picker .strip, .file-viewer .banner, .file-viewer .version.shown)"),
    ).toContain("outline: 2px solid var(--fg);");
    /* The drop zone: dashed on paper. */
    expect(rule(".drop-overlay")).toMatch(/border: 2px dashed var\(--fg\);\s*background: var\(--bg\);/);
    /* Badges are outlined as marks; a stored-only one is dashed. */
    expect(body).toMatch(/\.badge,\n/);
    expect(rule(".badge.stored")).toContain("outline-style: dashed;");
    expect(rule('.entry .more[aria-expanded="true"]')).toContain("outline: 2px solid var(--fg);");
    expect(rule(".card-uploads")).toContain("font-weight: 600;");
    /* The queue's and the browser's plain lines are not the tinted notice. */
    expect(rule(":is(.upload-queue .notice, .file-browser .notice)")).toContain("outline: none;");
    /* Each rule comes after the lists it overrides (equal specificity). */
    expect(body.indexOf(".badge.stored {")).toBeGreaterThan(body.indexOf(".chip.prompt"));
    expect(body.indexOf(":is(.upload-queue .notice")).toBeGreaterThan(body.indexOf(".chip.prompt"));
  });

  it("M9.4: a selected row is an inner rule; Move here and the viewer's busy buttons are never faded, their focus ring inset", () => {
    const body = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = (selector: string) => {
      const at = body.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      return body.slice(at, body.indexOf("}", at));
    };
    expect(rule(".file-browser .entry.selected")).toContain("box-shadow: inset 4px 0 0 var(--fg);");
    const moveHere = rule(':is(.move-picker .primary, .file-viewer .danger, .file-viewer .secondary, .selection-bar button, .admin-disk button, .project-picker .primary)[aria-disabled="true"]');
    expect(moveHere).toContain("opacity: 1;");
    expect(moveHere).toContain("mask-image: repeating-conic-gradient(var(--fg) 0 25%, transparent 0 50%);");
    /* Focusable while masked: the mask would clip the house's outer ring. */
    const focused = rule(':is(.move-picker .primary, .file-viewer .danger, .file-viewer .secondary, .selection-bar button, .admin-disk button, .project-picker .primary)[aria-disabled="true"]:focus-visible');
    expect(focused).toContain("outline-offset: -3px !important;");
    expect(focused).toContain("box-shadow: none !important;");
  });

  it("the move picker's tree: the chosen row a rule, not a tint; rows that can't be chosen dithered, never faded; the ring on the row", () => {
    const body = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = (selector: string) => {
      const at = body.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      return body.slice(at, body.indexOf("}", at));
    };
    const chosen = rule(".move-picker .node.selected");
    expect(chosen).toContain("box-shadow: inset 4px 0 0 var(--fg);");
    expect(chosen).toContain("outline: 1px solid var(--fg);");
    expect(chosen).toContain("background: var(--bg);");
    expect(rule(".move-picker .node:hover:not(.blocked, .selected)")).toContain("outline: 2px solid var(--fg);");
    expect(rule(".move-picker .node:has(input:focus-visible)")).toContain("outline: 2px solid var(--fg);");
    const blocked = rule(".move-picker .tree label.node.blocked");
    expect(blocked).toContain("font-weight: 300;");
    expect(blocked).toContain("mask-image: repeating-conic-gradient(var(--fg) 0 25%, transparent 0 50%);");
    expect(blocked).not.toContain("opacity");
    /* A row is primary text, not a dim form caption: after the list that
     * lightens `.forms label` (equal specificity). */
    expect(rule(".move-picker .tree label.node")).toContain("font-weight: 400;");
    expect(body.indexOf(".move-picker .tree label.node {")).toBeGreaterThan(body.indexOf(".forms label:not(.check)"));
    expect(rule(".move-picker .tag")).toContain("font-weight: 300;");
    expect(body).not.toContain(".move-picker .folder");
    /* The colour schemes: a tint with an inner rule, bold for the current
     * folder, and a ring on the row whose radio has focus. */
    const picker = readFileSync(resolve(HERE, "./MovePicker.svelte"), "utf8");
    expect(picker).toMatch(/\.node\.selected \{\s*background: var\(--accent-tint\);\s*box-shadow: inset 3px 0 0 var\(--accent\);/);
    expect(picker).toMatch(/\.node\.current \.name \{\s*font-weight: 700;/);
    expect(picker).toMatch(/\.node:has\(input:focus-visible\) \{\s*outline: 2px solid var\(--accent-text\);/);
    /* Forced colours: rows that can't be chosen in the system's disabled
     * colour, the chosen one outlined in Highlight. */
    expect(picker).toMatch(/@media \(forced-colors: active\) \{\s*\.node\.blocked \{\s*color: GrayText;\s*\}\s*\.node\.selected \{\s*outline: 2px solid Highlight;/);
  });

  it("project files in chats: the menu, the strip, the chips, the picker, the caption and the version line have monochrome twins", () => {
    const body = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = (selector: string) => {
      const at = body.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      return body.slice(at, body.indexOf("}", at));
    };
    const after = (selector: string, list: string) =>
      expect(body.indexOf(`${selector} {`), selector).toBeGreaterThan(body.indexOf(list));
    /* The menu's no-vision line lighter, like every dim line; the menu has no shadow. */
    expect(rule(".attach-menu .item-hint")).toMatch(/font-weight: 300;\s*font-size: 0\.94em;/);
    expect(body).toMatch(/:is\(dialog\.panel, dialog, \.menu,/);
    /* The composer's strip is outlined like the queue's. */
    expect(rule(".strip.attach-strip")).toContain("outline: 2px solid var(--fg);");
    /* A chip's progress: hollow track, solid fill; "a newer version exists" heavier. */
    expect(rule(".project-chip .bar")).toMatch(/background: var\(--bg\);\s*outline: 1px solid var\(--fg\);/);
    expect(rule(".project-chip .fill")).toContain("background: var(--fg);");
    expect(rule(".chips .newer")).toContain("font-weight: 600;");
    /* The saved chip: a border and its sentence at full weight — never the
     * failed chip's outline, never a tint. */
    const saved = rule(".chips .chip-saved");
    expect(saved).toContain("border-color: var(--fg);");
    expect(saved).not.toMatch(/outline|background/);
    expect(rule(".chips .chip-saved .meta.note")).toContain("font-weight: 400;");
    expect(body).not.toMatch(/\.chip-saved[^{]*\{[^}]*outline/);
    /* The picker: rows and reasons primary, the cost and lines lighter; a
     * row that can't be taken dashed and lighter, never faded. */
    expect(rule(".project-picker .rows .picker-row label")).toContain("font-weight: 400;");
    expect(rule(".project-picker li.picker-row .why")).toContain("font-weight: 400;");
    expect(rule(":is(.project-picker .cost, .project-picker .line:not(.error))")).toContain("font-weight: 300;");
    const blocked = rule(".project-picker .picker-row.blocked");
    expect(blocked).toContain("outline: 1px dashed var(--fg);");
    expect(blocked).not.toContain("opacity");
    expect(rule(".project-picker .rows .picker-row.blocked label")).toContain("font-weight: 300;");
    /* Equal specificity with the de-emphasis list: each comes after it. */
    for (const selector of [
      ".chips .chip-saved .meta.note",
      ".project-picker .rows .picker-row label",
      ".project-picker li.picker-row .why",
    ]) {
      after(selector, ".forms label:not(.check)");
    }
    /* Attach with nothing picked: dithered, its ring inset (the M9.4 rule). */
    expect(body).toContain(".project-picker .primary)[aria-disabled=\"true\"] {");
    expect(body).toContain(".project-picker .primary)[aria-disabled=\"true\"]:focus-visible {");
    /* The transcript's caption lighter, its link not; an out-of-date
     * version line outlined; where the file is now lighter. */
    expect(rule(".attachments .caption")).toContain("font-weight: 300;");
    expect(rule(".attachments .caption a")).toContain("font-weight: 400;");
    expect(rule(".version-line.newer")).toContain("outline: 2px solid var(--fg);");
    expect(rule(".version-line .now")).toContain("font-weight: 300;");
    /* The class names are the components' own. */
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const composer = read("./Composer.svelte");
    for (const name of ['class="attach-menu"', 'class="item-hint"', 'class="attach-strip"', "class:chip-saved=", 'class="chip project-chip"', 'class="newer"', 'class="meta note"']) {
      expect(composer, name).toContain(name);
    }
    const picker = read("./ProjectFilePicker.svelte");
    for (const name of ['class="project-picker forms"', 'class="rows"', 'class="picker-row"', "class:blocked=", 'class="cost"', 'class="why"', 'class="line"']) {
      expect(picker, name).toContain(name);
    }
    expect(read("./ConflictStrip.svelte")).toContain('class="strip forms {extra}"');
    expect(read("./AttachmentList.svelte")).toContain('<div class="attachments">');
    expect(read("./AttachmentList.svelte")).toContain('<p class="caption">');
    expect(read("./VersionLine.svelte")).toMatch(/class="version-line" class:newer=/);
    expect(read("./VersionLine.svelte")).toContain('<p class="now">');
  });

  it("file tools in project chats: the fold, the chips, the step count, the viewer's lines and the Tools warning have monochrome twins", () => {
    const body = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = (selector: string) => {
      const at = body.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      return body.slice(at, body.indexOf("}", at));
    };
    /* Dim text lighter, never grey: the fold line, the live chips, the step count. */
    expect(rule(":is(.fold-toggle, .live-chip, .generating .steps)")).toContain("font-weight: 300;");
    /* The steps' rule and a stored call's border are --fg; no tint anywhere. */
    expect(rule(".fold-steps")).toContain("border-left-color: var(--fg);");
    expect(rule(".tool-chip")).toContain("border-color: var(--fg);");
    expect(rule(".tool-chip .chip-body")).toContain("border-top-color: var(--fg);");
    /* A failed call: the house dashed rule and lighter text, never faded. */
    const failed = rule(".tool-chip.error");
    expect(failed).toContain("border-style: dashed;");
    expect(failed).not.toMatch(/opacity|background/);
    expect(rule(":is(.tool-chip.error .chip-head, .tool-chip .arrow, .chip-label, .chip-note)")).toContain("font-weight: 300;");
    expect(rule(".live-chip.error")).toContain("border-left-style: dashed;");
    expect(rule(".system-prompt :is(.intro, .none)")).toContain("font-weight: 300;");
    /* The warning is heavier, after the list that lightens every .hint. */
    expect(rule(".model-form p.hint.tools-warning")).toContain("font-weight: 600;");
    expect(body.indexOf(".model-form p.hint.tools-warning {")).toBeGreaterThan(body.indexOf(".forms label:not(.check)"));
    /* The class names are the components' own, and nothing fades a failed call. */
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const chip = read("./ToolChip.svelte");
    for (const name of ['class="tool-chip"', "class:error={isError}", 'class="chip-head"', 'class="arrow"', 'class="chip-body"', 'class="chip-label"', 'class="chip-note"']) {
      expect(chip, name).toContain(name);
    }
    expect(chip).not.toContain("opacity");
    const chat = read("./ChatView.svelte");
    for (const name of ['class="tool-fold"', 'class="fold-toggle"', 'class="fold-steps"', 'class="live-chip"', "class:error=", 'class="steps"', 'class="generating"']) {
      expect(chat, name).toContain(name);
    }
    const viewer = read("./SystemPromptViewer.svelte");
    expect(viewer).toContain('<p class="intro">');
    expect(viewer).toContain('<p class="none">');
    expect(viewer).toContain('name="system-prompt"');
    const endpoint = read("./AdminEndpoint.svelte");
    expect(endpoint).toContain('class="hint tools-warning"');
    expect(endpoint).toContain('class="fields model-form"');
  });

  it("pictures from project files: the Tool pictures warning, an unmeasured cost and the viewer's pages line have monochrome twins", () => {
    const body = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = (selector: string) => {
      const at = body.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      return body.slice(at, body.indexOf("}", at));
    };
    /* Heavier, after the list that lightens every .hint (equal specificity). */
    expect(rule(".model-form p.hint.pictures-warning")).toContain("font-weight: 600;");
    expect(body.indexOf(".model-form p.hint.pictures-warning {")).toBeGreaterThan(body.indexOf(".forms label:not(.check)"));
    /* A measured cost is the badges' solid mark; an unmeasured one dashed. */
    expect(rule(".badge.cost.unmeasured")).toContain("outline-style: dashed;");
    expect(body.indexOf(".badge.cost.unmeasured {")).toBeGreaterThan(body.indexOf(".chip.prompt"));
    expect(rule(".pdf .partial")).toContain("font-weight: 300;");
    /* The class names are the components' own. */
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const endpoint = read("./AdminEndpoint.svelte");
    expect(endpoint).toContain('class="hint pictures-warning"');
    expect(endpoint).toContain('class="badge cost"');
    expect(endpoint).toContain("class:unmeasured=");
    expect(read("./PdfViewer.svelte")).toContain('<p class="partial">');
    expect(read("./PdfViewer.svelte")).toContain('name="pdf"');
    expect(read("./ToolChip.svelte")).toContain('<div class="chip-label">Pictures</div>');
  });

  it("the Tool pictures warning, its cost badge and the viewer's pages line clear AA on their surfaces — read from the components", () => {
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const tokenIn = (source: string, selector: string, property: string): string => {
      const styles = source.slice(source.indexOf("<style>"));
      const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const block = new RegExp(`\\n\\s*${escaped} \\{([^}]*)\\}`).exec(styles)?.[1];
      expect(block, `${selector} in its component`).toBeDefined();
      const value = new RegExp(`(?:^|\\n)\\s*${property}: var\\((--[a-z-]+)\\);`).exec(block!)?.[1];
      expect(value, `${selector} ${property}`).toBeDefined();
      return value!;
    };
    const endpoint = read("./AdminEndpoint.svelte");
    const viewer = read("./PdfViewer.svelte");
    const form = tokenIn(endpoint, ".model-form", "background");
    const sheet = tokenIn(read("./Dialog.svelte"), ".dialog", "background");
    const pairs: Array<[string, string, string]> = [
      ["pictures warning", tokenIn(endpoint, ".hint.pictures-warning", "color"), form],
      ["cost badge", tokenIn(endpoint, ".badge", "color"), tokenIn(endpoint, ".badge", "background")],
      ["viewer's pages line", tokenIn(viewer, ".state,\n  .partial", "color"), sheet],
    ];
    for (const scheme of SCHEMES) {
      const css = block(scheme.id);
      for (const [what, fg, bg] of pairs) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${what} (${fg} on ${bg}) = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(4.5);
      }
    }
  });

  it("M9.4: checkboxes keep the browser's focus ring under forms.css (computed, not grepped)", () => {
    const style = document.createElement("style");
    style.textContent = readFileSync(resolve(HERE, "../styles/forms.css"), "utf8");
    document.head.append(style);
    /* The three the Files panel has, inside the project page's `.forms`. */
    document.body.innerHTML = `<div class="project forms">
      <label class="check select-all"><span class="box"><input type="checkbox" /></span> Select all</label>
      <label class="pick"><input type="checkbox" aria-label="Select a.md" /></label>
      <div class="move-picker"><label class="check"><input type="checkbox" /> Do the same</label></div>
      <input type="text" aria-label="Name" />
    </div>`;
    try {
      const boxes = [...document.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
      expect(boxes).toHaveLength(3);
      for (const box of boxes) {
        box.focus();
        expect(getComputedStyle(box).outline, box.outerHTML).not.toMatch(/^none/);
      }
      /* Control: a text field's ring is still traded for its border. */
      const text = document.querySelector<HTMLInputElement>('input[type="text"]')!;
      text.focus();
      expect(getComputedStyle(text).outline).toBe("none");
    } finally {
      style.remove();
      document.body.innerHTML = "";
    }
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
      /* The sidebar's labels, and a project card's meta and icon. */
      ["--fg-dim", "--bg-elev"],
      ["--accent-text", "--bg-elev"],
      ["--fg", "--bg-hover"],
      /* A hovered row's "when" (a project's chat list, and others). */
      ["--fg-dim", "--bg-hover"],
      ["--fg", "--accent-tint"],
      /* Project Mode's sidebar is the tint: its dim and accent text sit on it. */
      ["--fg-dim", "--accent-tint"],
      ["--accent-text", "--accent-tint"],
      ["--fg", "--danger-tint"],
      ["--on-accent", "--accent"],
      /* M9.2a: a failed upload row on its batch card, and Delete in a file
       * row's menu, idle and hovered; a hovered breadcrumb. */
      ["--danger", "--bg-elev"],
      ["--danger", "--bg-hover"],
      ["--accent-text", "--bg-hover"],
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

  it("the transcript's caption, the saved chip and the version line clear AA on the surfaces they sit on — read from the components", () => {
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    /* The token a component's own rule gives a property. */
    const tokenIn = (source: string, selector: string, property: string): string => {
      const styles = source.slice(source.indexOf("<style>"));
      const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const block = new RegExp(`\\n\\s*${escaped} \\{([^}]*)\\}`).exec(styles)?.[1];
      expect(block, `${selector} in its component`).toBeDefined();
      const value = new RegExp(`(?:^|\\n)\\s*${property}: var\\((--[a-z-]+)\\);`).exec(block!)?.[1];
      expect(value, `${selector} ${property}`).toBeDefined();
      return value!;
    };
    const list = read("./AttachmentList.svelte");
    const chat = read("./ChatView.svelte");
    const composer = read("./Composer.svelte");
    const version = read("./VersionLine.svelte");
    const dialog = read("./Dialog.svelte");
    /* The caption sits in the user's bubble; the saved chip has no fill of
     * its own (the chip's); the version line is its own surface. */
    const bubble = tokenIn(chat, ".user-msg", "background");
    expect(new RegExp(`\\.project-chip\\.failed,\\s*\\.chip-saved \\{[^}]*\\}`).exec(composer)?.[0]).not.toMatch(/background/);
    const chip = tokenIn(composer, ".chip", "background");
    const line = tokenIn(version, ".version-line", "background");
    const pairs: Array<[string, string, string]> = [
      ["caption", tokenIn(list, ".caption", "color"), bubble],
      ["caption link", tokenIn(list, ".caption a", "color"), bubble],
      ["saved chip", tokenIn(composer, ".meta.note", "color"), chip],
      ["version line", tokenIn(dialog, ".dialog", "color"), line],
      ["version line link", tokenIn(version, "a", "color"), line],
      ["version line: now", tokenIn(version, ".now", "color"), line],
    ];
    for (const scheme of SCHEMES) {
      const css = block(scheme.id);
      for (const [what, fg, bg] of pairs) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${what} (${fg} on ${bg}) = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(4.5);
      }
    }
  });

  it("the tool chips, the fold, the live chips, the step count, the viewer's lines, the new-chat hint and the Tools warning clear AA on their surfaces — read from the components", () => {
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const tokenIn = (source: string, selector: string, property: string): string => {
      const styles = source.slice(source.indexOf("<style>"));
      const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const block = new RegExp(`\\n\\s*${escaped} \\{([^}]*)\\}`).exec(styles)?.[1];
      expect(block, `${selector} in its component`).toBeDefined();
      const value = new RegExp(`(?:^|\\n)\\s*${property}: var\\((--[a-z-]+)\\);`).exec(block!)?.[1];
      expect(value, `${selector} ${property}`).toBeDefined();
      return value!;
    };
    const chip = read("./ToolChip.svelte");
    const chat = read("./ChatView.svelte");
    const viewer = read("./SystemPromptViewer.svelte");
    const dialog = read("./Dialog.svelte");
    const newChat = read("./NewChat.svelte");
    const endpoint = read("./AdminEndpoint.svelte");
    /* The transcript, the indicator and the new-chat page sit on the page itself. */
    const page = tokenIn(read("../App.svelte"), ":global(body)", "background");
    const card = tokenIn(chip, ".tool-chip", "background");
    const sheet = tokenIn(dialog, ".dialog", "background");
    const form = tokenIn(endpoint, ".model-form", "background");
    const pairs: Array<[string, string, string]> = [
      ["chip summary", tokenIn(chip, ".chip-head", "color"), card],
      ["failed chip summary", tokenIn(chip, ".tool-chip.error .chip-head", "color"), card],
      ["chip labels", tokenIn(chip, ".chip-label", "color"), card],
      ["chip note", tokenIn(chip, ".chip-note", "color"), card],
      ["fold line", tokenIn(chat, ".fold-toggle", "color"), page],
      ["fold line, hovered", tokenIn(chat, ".fold-toggle:hover", "color"), tokenIn(chat, ".fold-toggle:hover", "background")],
      ["live chip", tokenIn(chat, ".live-chip", "color"), page],
      ["step count", tokenIn(chat, ".steps", "color"), page],
      ["viewer's lines", tokenIn(viewer, ".intro,\n  .none", "color"), sheet],
      ["new-chat hint", tokenIn(newChat, ".hint", "color"), page],
      ["Tools warning", tokenIn(endpoint, ".hint.tools-warning", "color"), form],
    ];
    for (const scheme of SCHEMES) {
      const css = block(scheme.id);
      for (const [what, fg, bg] of pairs) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${what} (${fg} on ${bg}) = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(4.5);
      }
    }
  });

  it("model writes: the files callout, a call not run yet, the before/after view and the preview have monochrome twins", () => {
    const body = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = (selector: string) => {
      const at = body.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      return body.slice(at, body.indexOf("}", at));
    };
    /* The callout: paper inside a --fg rule, its versions lighter, its Undo
     * in use dashed and dithered, never faded. */
    const callout = rule(".changed-files");
    expect(callout).toContain("background: var(--bg);");
    expect(callout).toContain("border-color: var(--fg);");
    expect(rule(".changed-files .version")).toContain("font-weight: 300;");
    expect(rule(".callout-undo:hover")).toContain("outline: 2px solid var(--fg);");
    const undoInUse = rule('.callout-undo[aria-disabled="true"]');
    expect(undoInUse).toContain("opacity: 1;");
    expect(undoInUse).toContain("outline: 1px dashed var(--fg);");
    expect(undoInUse).toContain("mask-image: repeating-conic-gradient");
    expect(rule('.callout-undo[aria-disabled="true"]:focus-visible')).toContain("outline-offset: -3px !important;");
    /* Not run yet is quieter, never the failed call's dashed border. */
    const deferred = rule(".tool-chip.deferred .chip-head");
    expect(deferred).toContain("font-weight: 300;");
    expect(deferred).not.toMatch(/dashed|opacity/);
    expect(body).not.toMatch(/\.tool-chip\.deferred \{[^}]*dashed/);
    /* Added and removed lines: a solid and a dashed rule, heavier and lighter, on paper. */
    const added = rule(".diff-line.add");
    expect(added).toContain("background: var(--bg);");
    expect(added).toContain("border-left: 0.2rem solid var(--fg);");
    expect(added).toContain("font-weight: 600;");
    const removed = rule(".diff-line.del");
    expect(removed).toContain("background: var(--bg);");
    expect(removed).toContain("border-left: 0.2rem dashed var(--fg);");
    expect(removed).toContain("font-weight: 300;");
    expect(rule(":is(.diff .no, .diff-summary, .changes-note)")).toContain("font-weight: 300;");
    expect(rule(".diff-gap")).toMatch(/background: var\(--bg\);\s*border-block-color: var\(--fg\);\s*font-weight: 300;/);
    /* Lines already covered by the house lists keep their shared class names. */
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const frame = read("./PreviewFrame.svelte");
    expect(frame).toContain('<p class="hint preview-hint">');
    expect(frame).toContain('<p class="hint preview-note">');
    expect(read("./TextBody.svelte")).toContain('<p class="state too-large">');
    expect(read("./FileViewer.svelte")).toContain('<div class="banner newer">');
    expect(body).toContain(".file-viewer .banner,");
    expect(read("./AdminEndpoint.svelte")).toContain('<p class="hint usage-hint">');
    const chat = read("./ChatView.svelte");
    expect(chat).toContain('class="notice quiet earlier"');
    expect(chat).toMatch(/\.live-chip\.deferred \{\s*font-style: italic;/);
    /* The class names are the components' own. */
    const diff = read("./DiffView.svelte");
    for (const name of ['class="diff-line add"', 'class="diff-line del"', 'class="diff-line same"', 'class="no"', 'class="diff-summary"', 'class="diff-gap"']) {
      expect(diff, name).toContain(name);
    }
    for (const name of ['class="changed-files"', 'class="line-link"', 'class="version"', 'class="callout-undo"']) {
      expect(read("./ChangedFiles.svelte"), name).toContain(name);
    }
    expect(read("./ToolChip.svelte")).toContain("class:deferred={isDeferred}");
    expect(read("./ChangesDialog.svelte")).toContain('class="changes-note"');
  });

  it("model writes: the before/after view, the preview's lines, the files callout, the write chips and the viewer's chat links clear AA on their surfaces — read from the components", () => {
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const tokenIn = (source: string, selector: string, property: string): string => {
      const styles = source.slice(source.indexOf("<style>"));
      const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const block = new RegExp(`\\n\\s*${escaped} \\{([^}]*)\\}`).exec(styles)?.[1];
      expect(block, `${selector} in its component`).toBeDefined();
      const value = new RegExp(`(?:^|\\n)\\s*${property}: var\\((--[a-z-]+)\\);`).exec(block!)?.[1];
      expect(value, `${selector} ${property}`).toBeDefined();
      return value!;
    };
    const diff = read("./DiffView.svelte");
    const frame = read("./PreviewFrame.svelte");
    const changed = read("./ChangedFiles.svelte");
    const chip = read("./ToolChip.svelte");
    const viewer = read("./FileViewer.svelte");
    const dialog = read("./ChangesDialog.svelte");
    /* The view sits in the dialog's sheet or on the page (the file viewer). */
    const page = tokenIn(read("../App.svelte"), ":global(body)", "background");
    const sheet = tokenIn(read("./Dialog.svelte"), ".dialog", "background");
    const pane = tokenIn(diff, ".diff", "background");
    const card = tokenIn(chip, ".tool-chip", "background");
    const callout = tokenIn(changed, ".changed-files", "background");
    const pairs: Array<[string, string, string]> = [
      ["added line", tokenIn(diff, ".diff-line.add", "color"), tokenIn(diff, ".diff-line.add", "background")],
      ["removed line", tokenIn(diff, ".diff-line.del", "color"), tokenIn(diff, ".diff-line.del", "background")],
      ["unchanged line", tokenIn(diff, ".diff", "color"), pane],
      ["line numbers", tokenIn(diff, ".no", "color"), pane],
      ["folded run", tokenIn(diff, ".diff-gap", "color"), tokenIn(diff, ".diff-gap", "background")],
      ["folded run, hovered", tokenIn(diff, ".diff-gap:hover", "color"), tokenIn(diff, ".diff-gap:hover", "background")],
      ["summary in the dialog", tokenIn(diff, ".diff-summary", "color"), sheet],
      ["summary in the viewer", tokenIn(diff, ".diff-summary", "color"), page],
      ["downloads in the dialog", tokenIn(diff, ".downloads a", "color"), sheet],
      ["state line in the dialog", tokenIn(diff, ".state", "color"), sheet],
      ["dialog's loading line", tokenIn(dialog, ".changes-note", "color"), sheet],
      ["preview's lines", tokenIn(frame, ".hint", "color"), page],
      ["the files callout's words", tokenIn(changed, ".changed-files", "color"), callout],
      ["its links", tokenIn(changed, ".line-link", "color"), callout],
      ["its versions", tokenIn(changed, ".version", "color"), callout],
      ["its Undo", tokenIn(changed, ".callout-undo", "color"), callout],
      ["its Undo, hovered", tokenIn(changed, ".callout-undo", "color"), tokenIn(changed, ".callout-undo:hover", "background")],
      ["a call not run yet", tokenIn(chip, ".tool-chip.deferred .chip-head", "color"), card],
      ["a chip's links", tokenIn(chip, ".chip-link", "color"), card],
      ["a chat's name in the viewer", tokenIn(viewer, ".chat-link", "color"), page],
      ["a chat's name on the version shown", tokenIn(viewer, ".chat-link", "color"), tokenIn(viewer, ".version.shown", "background")],
      ["a chat's name in the banner", tokenIn(viewer, ".chat-link", "color"), tokenIn(viewer, ".banner", "background")],
    ];
    for (const scheme of SCHEMES) {
      const css = block(scheme.id);
      for (const [what, fg, bg] of pairs) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${what} (${fg} on ${bg}) = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(4.5);
      }
    }
  });

  it("proposed changes: the callout, each line, Apply and Apply all, on the callout and on a chip, and the change's view clear AA in every scheme — read from the components", () => {
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const tokenIn = (source: string, selector: string, property: string): string => {
      const styles = source.slice(source.indexOf("<style>"));
      const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const block = new RegExp(`\\n\\s*${escaped} \\{([^}]*)\\}`).exec(styles)?.[1];
      expect(block, `${selector} in its component`).toBeDefined();
      const value = new RegExp(`(?:^|\\n)\\s*${property}: var\\((--[a-z-]+)\\);`).exec(block!)?.[1];
      expect(value, `${selector} ${property}`).toBeDefined();
      return value!;
    };
    const callout = read("./ProposedChanges.svelte");
    const line = read("./ProposalLine.svelte");
    const dialog = read("./ProposalDialog.svelte");
    const surface = tokenIn(callout, ".proposed-changes", "background");
    const card = tokenIn(read("./ToolChip.svelte"), ".tool-chip", "background");
    const sheet = tokenIn(read("./Dialog.svelte"), ".dialog", "background");
    const pairs: Array<[string, string, string]> = [
      ["the callout's words", tokenIn(callout, ".proposed-changes", "color"), surface],
      ["Apply all", tokenIn(callout, ".apply-all", "color"), surface],
      ["Apply all, hovered", tokenIn(callout, ".apply-all", "color"), tokenIn(callout, ".apply-all:hover", "background")],
      ["and N more", tokenIn(callout, ".line-link", "color"), surface],
      ["dialog's notes", tokenIn(dialog, ".proposal-note", "color"), sheet],
      ["dialog's errors", tokenIn(dialog, ".proposal-note.error", "color"), sheet],
      ["dialog's Apply", tokenIn(dialog, ".proposal-apply", "color"), sheet],
      ["dialog's Apply, hovered", tokenIn(dialog, ".proposal-apply", "color"), tokenIn(dialog, ".proposal-apply:hover", "background")],
    ];
    for (const [where, bg] of [
      ["on the callout", surface],
      ["on a chip", card],
    ] as const) {
      pairs.push(
        [`a line's links ${where}`, tokenIn(line, ".line-link", "color"), bg],
        [`its Apply ${where}`, tokenIn(line, ".proposal-apply", "color"), bg],
        [`why it can't ${where}`, tokenIn(line, ".proposal-said", "color"), bg],
        [`a refusal ${where}`, tokenIn(line, ".proposal-said.error", "color"), bg],
      );
    }
    pairs.push(["its Apply, hovered", tokenIn(line, ".proposal-apply", "color"), tokenIn(line, ".proposal-apply:hover", "background")]);
    for (const scheme of SCHEMES) {
      const css = block(scheme.id);
      for (const [what, fg, bg] of pairs) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${what} (${fg} on ${bg}) = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(4.5);
      }
    }
  });

  it("proposed changes have monochrome twins: the callout on paper, Apply heavier and in use dashed and dithered, never faded", () => {
    const body = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = (selector: string) => {
      const at = body.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      return body.slice(at, body.indexOf("}", at));
    };
    const callout = rule(".proposed-changes");
    expect(callout).toContain("background: var(--bg);");
    expect(callout).toContain("border-color: var(--fg);");
    expect(rule(":is(.apply-all, .proposal-apply)")).toContain("font-weight: 600;");
    expect(rule(":is(.apply-all, .proposal-apply):hover")).toContain("outline: 2px solid var(--fg);");
    const inUse = rule(':is(.apply-all, .proposal-apply)[aria-disabled="true"]');
    expect(inUse).toContain("opacity: 1;");
    expect(inUse).toContain("outline: 1px dashed var(--fg);");
    expect(inUse).toContain("mask-image: repeating-conic-gradient");
    expect(rule(':is(.apply-all, .proposal-apply)[aria-disabled="true"]:focus-visible')).toContain("outline-offset: -3px !important;");
    expect(rule(":is(.proposal-said, .proposal-note)")).toContain("font-weight: 300;");
    expect(rule(":is(.proposal-said.error, .proposal-note.error)")).toContain("font-weight: 600;");
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    expect(read("./ProposedChanges.svelte")).toContain('class="proposed-changes"');
    expect(read("./ProposedChanges.svelte")).toContain('class="apply-all"');
    expect(read("./ProposalLine.svelte")).toContain('class="proposal-apply"');
    expect(read("./ProposalLine.svelte")).toContain('class="proposal-said"');
    expect(read("./ProposalDialog.svelte")).toContain('class="proposal-apply"');
    expect(read("./ProposalDialog.svelte")).toContain('class="proposal-note"');
  });

  it("messages between chats: the mail blocks, mentions, the picker, the waiting line and Recent notes have monochrome twins", () => {
    const body = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = (selector: string) => {
      const at = body.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      return body.slice(at, body.indexOf("}", at));
    };
    /* Dim text lighter, never grey. */
    const lighter = rule(
      ":is(\n    .mail-label,\n    .mail-more,\n    .mention-echo,\n    .mention-head,\n    .mention-more,\n    .mention-number,\n    .chat-number,\n    .waiting-line,\n    .waiting-hint,\n    .dont-send,\n    .note-when,\n    .note-standing\n  )",
    );
    expect(lighter).toContain("font-weight: 300;");
    /* Surfaces are paper with a --fg rule; the picker casts no shadow. */
    expect(rule(".mail-block")).toMatch(/background: var\(--bg\);\s*border-color: var\(--fg\);/);
    expect(rule(".mention-picker")).toMatch(/box-shadow: none;\s*border-color: var\(--fg\);/);
    /* The picker's active row: an inner rule and an outline, never a fill. */
    const active = rule(".mention-option.active");
    expect(active).toContain("background: var(--bg);");
    expect(active).toContain("box-shadow: inset 4px 0 0 var(--fg);");
    expect(active).toContain("outline: 1px solid var(--fg);");
    expect(rule(".mention-chip")).toContain("border-color: var(--fg);");
    expect(rule(".waiting-list")).toContain("border-left-color: var(--fg);");
    /* Errors heavier, never faded. */
    const errors = rule(":is(.waiting-error, .notes-error)");
    expect(errors).toContain("font-weight: 600;");
    expect(errors).not.toContain("opacity");
    /* The class names are the components' own. */
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const block = read("./MailBlock.svelte");
    for (const name of ['class="mail-block"', 'class="mail-label"', 'class="mail-from"', 'class="mail-more"', 'class="mail-link"']) {
      expect(block, name).toContain(name);
    }
    expect(read("./MentionText.svelte")).toContain('class="mention"');
    const composer = read("./Composer.svelte");
    expect(composer).toContain('class="mention-echo"');
    expect(composer).toContain('class="mention-chip"');
    const picker = read("./MentionPicker.svelte");
    for (const name of ['class="mention-picker"', 'class="mention-head"', 'class="mention-more"', 'class="mention-option"', "class:active=", 'class="mention-number"']) {
      expect(picker, name).toContain(name);
    }
    const waiting = read("./WaitingMail.svelte");
    for (const name of ['class="waiting-line"', 'class="waiting-list"', 'class="waiting-hint"', 'class="dont-send"', 'class="waiting-error"']) {
      expect(waiting, name).toContain(name);
    }
    const notes = read("./RecentNotes.svelte");
    for (const name of ['class="note-when"', 'class="note-standing"', 'class="notes-error"', 'class="note-chat"']) {
      expect(notes, name).toContain(name);
    }
    expect(read("./Sidebar.svelte")).toContain('class="chat-number"');
    expect(read("./ProjectPage.svelte")).toContain('class="chat-number"');
  });

  it("messages between chats clear AA on their surfaces in every scheme — read from the components", () => {
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const tokenIn = (source: string, selector: string, property: string): string => {
      const styles = source.slice(source.indexOf("<style>"));
      const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const block = new RegExp(`\\n\\s*${escaped} \\{([^}]*)\\}`).exec(styles)?.[1];
      expect(block, `${selector} in its component`).toBeDefined();
      const value = new RegExp(`(?:^|\\n)\\s*${property}: var\\((--[a-z-]+)\\);`).exec(block!)?.[1];
      expect(value, `${selector} ${property}`).toBeDefined();
      return value!;
    };
    const mail = read("./MailBlock.svelte");
    const mention = read("./MentionText.svelte");
    const composer = read("./Composer.svelte");
    const picker = read("./MentionPicker.svelte");
    const waiting = read("./WaitingMail.svelte");
    const notes = read("./RecentNotes.svelte");
    const sidebar = read("./Sidebar.svelte");
    const projectPage = read("./ProjectPage.svelte");
    /* The waiting line, the composer's lines and Recent notes sit on the
     * page; a mail block in the user's bubble (its own surface) and in the
     * waiting list; a mention in the bubble. */
    const page = tokenIn(read("../App.svelte"), ":global(body)", "background");
    const bubble = tokenIn(read("./ChatView.svelte"), ".user-msg", "background");
    const card = tokenIn(mail, ".mail-block", "background");
    const sheet = tokenIn(picker, ".mention-picker", "background");
    const pairs: Array<[string, string, string]> = [
      ["a carried message's body", tokenIn(mail, ".mail-block", "color"), card],
      ["its label", tokenIn(mail, ".mail-label", "color"), card],
      ["its sender's link", tokenIn(mail, ".mail-from,\n  .mail-link", "color"), card],
      ["its shown-in-part line", tokenIn(mail, ".mail-more", "color"), card],
      ["a mention in the bubble", tokenIn(mention, ".mention", "color"), bubble],
      ["the mentions line", tokenIn(composer, ".mention-echo", "color"), page],
      ["a mentions chip", tokenIn(composer, ".mention-chip", "color"), tokenIn(composer, ".mention-chip", "background")],
      ["the picker's header", tokenIn(picker, ".mention-head,\n  .mention-more", "color"), sheet],
      ["the picker's rows", tokenIn(picker, ".mention-picker", "color"), sheet],
      ["the active row", tokenIn(picker, ".mention-picker", "color"), tokenIn(picker, ".mention-option.active", "background")],
      ["a shared title's number, active", tokenIn(picker, ".mention-number", "color"), tokenIn(picker, ".mention-option.active", "background")],
      ["the waiting line", tokenIn(waiting, ".waiting-line", "color"), page],
      ["its Show", tokenIn(waiting, ".waiting-toggle", "color"), page],
      ["Don't send", tokenIn(waiting, ".dont-send", "color"), page],
      ["Don't send, hovered", tokenIn(waiting, ".dont-send:hover", "color"), tokenIn(waiting, ".dont-send:hover", "background")],
      ["the waiting hint", tokenIn(waiting, ".waiting-hint", "color"), page],
      ["the waiting alert", tokenIn(waiting, ".waiting-error", "color"), page],
      ["a recent note's route", tokenIn(notes, ".note-route", "color"), page],
      ["its chat links", tokenIn(notes, ".note-chat", "color"), page],
      ["its time", tokenIn(notes, ".note-when", "color"), page],
      ["its first line", tokenIn(notes, ".note-first", "color"), page],
      ["where it stands", tokenIn(notes, ".note-standing", "color"), page],
      ["Recent notes' alert", tokenIn(notes, ".notes-error", "color"), page],
      ["a shared title's number in the sidebar", tokenIn(sidebar, ".chat-number", "color"), tokenIn(sidebar, ".sidebar.project-mode", "background")],
      ["…on its current or hovered row", tokenIn(sidebar, ".chat-number", "color"), tokenIn(sidebar, ".sidebar", "background")],
      ["a shared title's number in the Chats list", tokenIn(projectPage, ".chat-number", "color"), page],
      ["…hovered", tokenIn(projectPage, ".chat-number", "color"), tokenIn(projectPage, ".chat-list a:hover", "background")],
    ];
    for (const scheme of SCHEMES) {
      const css = block(scheme.id);
      for (const [what, fg, bg] of pairs) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${what} (${fg} on ${bg}) = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(4.5);
      }
    }
  });

  it("questions between chats: the question blocks, the answers-arrived line, the strip, the line under a reply and the project page's waiting lists have monochrome twins", () => {
    const body = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = (selector: string) => {
      const at = body.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      return body.slice(at, body.indexOf("}", at));
    };
    /* Accent borders are a full outline; a question no longer answerable is dashed, never faded. */
    expect(rule(":is(.inbox-item, .arrived, .answer-strip, .waits-list)")).toMatch(/outline: 2px solid var\(--fg\);\s*outline-offset: -2px;/);
    const closed = rule(".inbox-item.closed");
    expect(closed).toContain("outline: none;");
    expect(closed).toContain("border-style: dashed;");
    expect(closed).not.toContain("opacity");
    expect(rule(".inbox-item.noting")).toContain("box-shadow: inset 4px 0 0 var(--fg);");
    /* Dim text lighter, links at full weight, the first choices heavier, errors heavier. */
    expect(rule(":is(.inbox-tag, .answered-line, .waits-when, .waits-tag)")).toContain("font-weight: 300;");
    expect(rule(":is(.answered-open, .waits-chat, .waits-open)")).toContain("font-weight: 400;");
    expect(rule(":is(.inbox-answer, .arrived-send, .waiting-send, .waits-answer)")).toContain("font-weight: 600;");
    const errors = rule(":is(.inbox-error, .waits-error, .waits-row-error)");
    expect(errors).toContain("font-weight: 600;");
    expect(errors).not.toContain("opacity");
    expect(rule(".arrived-list ul")).toContain("border-left-color: var(--fg);");
    /* Buttons in use: dashed and dithered, never a fade; an inset ring. */
    const busy = rule(":is(.inbox-actions button, .arrived-actions button, .waiting-send, .waits-actions button)[aria-disabled=\"true\"]");
    expect(busy).toContain("opacity: 1;");
    expect(busy).toContain("outline: 1px dashed var(--fg);");
    expect(busy).toContain("mask-image: repeating-conic-gradient(var(--fg) 0 25%, transparent 0 50%);");
    expect(rule(":is(.inbox-actions button, .arrived-actions button, .waiting-send, .waits-actions button)[aria-disabled=\"true\"]:focus-visible")).toContain(
      "outline-offset: -3px !important;",
    );
    /* The class names are the components' own. */
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const inbox = read("./InboxItem.svelte");
    for (const name of ['class="inbox-item"', "class:closed=", "class:noting", 'class="inbox-tag"', 'class="inbox-error"', 'class="inbox-actions"', 'class="inbox-answer"']) {
      expect(inbox, name).toContain(name);
    }
    const arrived = read("./AnswersArrived.svelte");
    for (const name of ['class="arrived"', 'class="arrived-actions"', 'class="arrived-send"', 'class="arrived-list"']) {
      expect(arrived, name).toContain(name);
    }
    const answered = read("./AnsweredLine.svelte");
    for (const name of ['class="answered-line"', 'class="answered-open"']) expect(answered, name).toContain(name);
    expect(read("./ChatView.svelte")).toContain('class="answer-strip"');
    expect(read("./WaitingMail.svelte")).toContain('class="waiting-send"');
    const waits = read("./ProjectWaiting.svelte");
    for (const name of ['class="waits-list"', 'class="waits-when"', 'class="waits-tag"', 'class="waits-chat"', 'class="waits-open"', 'class="waits-answer"', 'class="waits-error"', 'class="waits-row-error"', 'class="waits-actions"']) {
      expect(waits, name).toContain(name);
    }
    /* In the other schemes a button in use fades, like the house's other busy buttons. */
    for (const [source, selector] of [
      [inbox, '.inbox-actions button[aria-disabled="true"]'],
      [arrived, '.arrived-actions button[aria-disabled="true"]'],
      [read("./WaitingMail.svelte"), '.waiting-send[aria-disabled="true"]'],
      [waits, '.waits-actions button[aria-disabled="true"]'],
    ] as const) {
      const styles = source.slice(source.indexOf("<style>"));
      const at = styles.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      expect(styles.slice(at, styles.indexOf("}", at)), selector).toContain("opacity: 0.6;");
    }
  });

  it("questions between chats clear AA on their surfaces in every scheme — read from the components", () => {
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const tokenIn = (source: string, selector: string, property: string): string => {
      const styles = source.slice(source.indexOf("<style>"));
      const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const block = new RegExp(`\\n\\s*${escaped} \\{([^}]*)\\}`).exec(styles)?.[1];
      expect(block, `${selector} in its component`).toBeDefined();
      const value = new RegExp(`(?:^|\\n)\\s*${property}: var\\((--[a-z-]+)\\);`).exec(block!)?.[1];
      expect(value, `${selector} ${property}`).toBeDefined();
      return value!;
    };
    const inbox = read("./InboxItem.svelte");
    const arrived = read("./AnswersArrived.svelte");
    const answered = read("./AnsweredLine.svelte");
    const chat = read("./ChatView.svelte");
    const waitingMail = read("./WaitingMail.svelte");
    const waits = read("./ProjectWaiting.svelte");
    const projectPage = read("./ProjectPage.svelte");
    const sidebar = read("./Sidebar.svelte");
    /* The line under a reply, the strip, Send now and the project page's
     * lists sit on the page; a question block and the answers-arrived line
     * on their own surface. */
    const page = tokenIn(read("../App.svelte"), ":global(body)", "background");
    const questionCard = tokenIn(inbox, ".inbox-item", "background");
    const line = tokenIn(arrived, ".arrived", "background");
    const pairs: Array<[string, string, string]> = [
      ["a question's tag", tokenIn(inbox, ".inbox-tag", "color"), questionCard],
      ["its alert", tokenIn(inbox, ".inbox-error", "color"), questionCard],
      ["its choices", tokenIn(inbox, ".inbox-actions button", "color"), questionCard],
      ["its Answer", tokenIn(inbox, ".inbox-actions .inbox-answer", "color"), questionCard],
      ["its choices, hovered", tokenIn(inbox, ".inbox-actions button", "color"), tokenIn(inbox, ".inbox-actions button:hover", "background")],
      ["its Answer, hovered", tokenIn(inbox, ".inbox-actions .inbox-answer", "color"), tokenIn(inbox, ".inbox-actions button:hover", "background")],
      ["the answers-arrived line's choices", tokenIn(arrived, ".arrived-actions button", "color"), line],
      ["its Send now", tokenIn(arrived, ".arrived-actions .arrived-send", "color"), line],
      ["its Show", tokenIn(arrived, ".arrived-actions .arrived-toggle", "color"), line],
      ["its Send now, hovered", tokenIn(arrived, ".arrived-actions .arrived-send", "color"), tokenIn(arrived, ".arrived-actions button:hover", "background")],
      ["the line under an answering reply", tokenIn(answered, ".answered-line", "color"), page],
      ["its Open", tokenIn(answered, ".answered-open", "color"), page],
      ["the strip's Cancel", tokenIn(chat, ".answer-cancel", "color"), page],
      ["the waiting line's Send now", tokenIn(waitingMail, ".waiting-send", "color"), page],
      ["…hovered", tokenIn(waitingMail, ".waiting-send", "color"), tokenIn(waitingMail, ".waiting-send:hover", "background")],
      ["a waiting row", tokenIn(waits, ".waits-route", "color"), page],
      ["its chat links and Open", tokenIn(waits, ".waits-chat,\n  .waits-open", "color"), page],
      ["its time", tokenIn(waits, ".waits-when", "color"), page],
      ["its first words", tokenIn(waits, ".waits-first", "color"), page],
      ["its tag", tokenIn(waits, ".waits-tag", "color"), page],
      ["its alerts", tokenIn(waits, ".waits-row-error,\n  .waits-error", "color"), page],
      ["its choices", tokenIn(waits, ".waits-actions button", "color"), page],
      ["its Open and answer", tokenIn(waits, ".waits-actions .waits-answer", "color"), page],
      ["its Open and answer, hovered", tokenIn(waits, ".waits-actions .waits-answer", "color"), tokenIn(waits, ".waits-actions button:hover", "background")],
      ["a chat row's waiting count", tokenIn(projectPage, ".chat-waiting", "color"), page],
      ["…hovered", tokenIn(projectPage, ".chat-waiting", "color"), tokenIn(projectPage, ".chat-list a:hover", "background")],
      ["a sidebar row's waiting count", tokenIn(sidebar, ".row-waiting", "color"), tokenIn(sidebar, ".sidebar.project-mode", "background")],
      ["…on its current or hovered row", tokenIn(sidebar, ".row-waiting", "color"), tokenIn(sidebar, ".sidebar", "background")],
    ];
    for (const scheme of SCHEMES) {
      const css = block(scheme.id);
      for (const [what, fg, bg] of pairs) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${what} (${fg} on ${bg}) = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(4.5);
      }
    }
  });

  it("the live view: a row's spinner and dot, a card's activity line and the mode picker's count clear their contrast — read from the components", () => {
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const tokenIn = (source: string, selector: string, property: string): string => {
      const styles = source.slice(source.indexOf("<style>"));
      const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const block = new RegExp(`\\n\\s*${escaped} \\{([^}]*)\\}`).exec(styles)?.[1];
      expect(block, `${selector} in its component`).toBeDefined();
      const value = new RegExp(`(?:^|\\n)\\s*${property}: var\\((--[a-z-]+)\\);`).exec(block!)?.[1];
      expect(value, `${selector} ${property}`).toBeDefined();
      return value!;
    };
    const sidebar = read("./Sidebar.svelte");
    const projectPage = read("./ProjectPage.svelte");
    const page = tokenIn(read("../App.svelte"), ":global(body)", "background");
    const tint = tokenIn(sidebar, ".sidebar.project-mode", "background");
    const elevated = tokenIn(sidebar, ".sidebar", "background");
    const card = tokenIn(sidebar, ".project-card", "background");
    const menu = tokenIn(sidebar, ".mode-menu", "background");
    /* Text at AA. */
    const text: Array<[string, string, string]> = [
      ["a card's activity line", tokenIn(sidebar, ".card-activity", "color"), card],
      ["the mode button's count", tokenIn(sidebar, ".mode-count", "color"), tokenIn(sidebar, ".mode-count", "background")],
      ["the menu's words beside Project Mode", tokenIn(sidebar, ".mode-activity", "color"), menu],
      ["…on a hovered option", tokenIn(sidebar, ".mode-activity", "color"), tokenIn(sidebar, ".mode-option:hover", "background")],
    ];
    /* Marks at the 3:1 of a graphical object, on every surface a row sits on. */
    const marks: Array<[string, string, string]> = [
      ["a sidebar row's dot, on the tint", tokenIn(sidebar, ".row-unread", "background"), tint],
      ["…on a current or hovered row", tokenIn(sidebar, ".row-unread", "background"), elevated],
      ["…on Simple Mode's current row", tokenIn(sidebar, ".row-unread", "background"), tokenIn(sidebar, ".row.active", "background")],
      ["a sidebar row's spinner arc, on the tint", tokenIn(sidebar, ".row-busy", "border-top-color"), tint],
      ["…on a current or hovered row", tokenIn(sidebar, ".row-busy", "border-top-color"), elevated],
      ["a Chats list row's dot", tokenIn(projectPage, ".chat-unread", "background"), page],
      ["…hovered", tokenIn(projectPage, ".chat-unread", "background"), tokenIn(projectPage, ".chat-list a:hover", "background")],
      ["a Chats list row's spinner arc", tokenIn(projectPage, ".chat-busy", "border-top-color"), page],
    ];
    for (const scheme of SCHEMES) {
      const css = block(scheme.id);
      for (const [what, fg, bg] of text) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${what} (${fg} on ${bg}) = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(4.5);
      }
      for (const [what, fg, bg] of marks) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${what} (${fg} on ${bg}) = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(3);
      }
    }
  });

  it("the live view has monochrome twins: the card line heavier, the menu's words lighter, the spinners ringed", () => {
    const body = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = (selector: string) => {
      const at = body.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      return body.slice(at, body.indexOf("}", at));
    };
    expect(rule(".card-activity")).toContain("font-weight: 600;");
    expect(rule(".mode-activity")).toContain("font-weight: 300;");
    /* The global ring rule gives every .spinner its gap; the row marks carry the class. */
    expect(rule(".spinner")).toContain("border-top-color: transparent;");
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    expect(read("./Sidebar.svelte")).toContain('class="spinner row-busy"');
    expect(read("./ProjectPage.svelte")).toContain('class="spinner chat-busy"');
  });

  it("automatic replies: the bubble's label, the wait line, why Send waits and the activity bar clear their contrast — read from the components", () => {
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const tokenIn = (source: string, selector: string, property: string): string => {
      const styles = source.slice(source.indexOf("<style>"));
      const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const block = new RegExp(`\\n\\s*${escaped} \\{([^}]*)\\}`).exec(styles)?.[1];
      expect(block, `${selector} in its component`).toBeDefined();
      const value = new RegExp(`(?:^|\\n)\\s*${property}: var\\((--[a-z-]+)\\);`).exec(block!)?.[1];
      expect(value, `${selector} ${property}`).toBeDefined();
      return value!;
    };
    const chat = read("./ChatView.svelte");
    const composer = read("./Composer.svelte");
    const barSource = read("./ActivityBar.svelte");
    const page = tokenIn(read("../App.svelte"), ":global(body)", "background");
    const bubble = tokenIn(chat, ".user-msg.auto", "background");
    const bar = tokenIn(barSource, ".activity-bar", "background");
    const banner = tokenIn(barSource, ".activity-banner", "background");
    const text: Array<[string, string, string]> = [
      ["the automatic bubble's label", tokenIn(chat, ".auto-label", "color"), bubble],
      ["the third wait line", tokenIn(chat, ".auto-wait", "color"), page],
      ["why Send waits", tokenIn(composer, ".hold-hint", "color"), page],
      ["the bar's line", tokenIn(barSource, ".activity-line", "color"), bar],
      ["its chats", tokenIn(barSource, ".activity-chat", "color"), bar],
      ["its figures", tokenIn(barSource, ".activity-meta", "color"), bar],
      ["its needs-you link", tokenIn(barSource, ".activity-needs", "color"), bar],
      ["its Show", tokenIn(barSource, ".activity-show", "color"), bar],
      ["its first-run line", tokenIn(barSource, ".activity-hint", "color"), bar],
      ["its note that the state had moved", tokenIn(barSource, ".activity-note", "color"), bar],
      ["its alert", tokenIn(barSource, ".activity-error", "color"), bar],
      ["its Stop and Leave paused", tokenIn(barSource, ".activity-stop,\n  .activity-leave", "color"), tokenIn(barSource, ".activity-stop,\n  .activity-leave", "background")],
      ["…hovered", tokenIn(barSource, ".activity-stop,\n  .activity-leave", "color"), tokenIn(barSource, ".activity-stop:hover,\n  .activity-leave:hover", "background")],
      ["a banner's words", tokenIn(barSource, ".activity-banner-text", "color"), banner],
      ["a banner's way on", tokenIn(barSource, ".activity-go", "color"), tokenIn(barSource, ".activity-go", "background")],
    ];
    const marks: Array<[string, string, string]> = [
      ["the bar's spinner arc", tokenIn(barSource, ".activity-spin", "border-top-color"), bar],
      ["a banner's edge", tokenIn(barSource, ".activity-banner", "border-color"), bar],
    ];
    for (const scheme of SCHEMES) {
      const css = block(scheme.id);
      for (const [what, fg, bg] of text) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${what} (${fg} on ${bg}) = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(4.5);
      }
      for (const [what, fg, bg] of marks) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${what} (${fg} on ${bg}) = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(3);
      }
    }
  });

  it("automatic replies have monochrome twins: a dashed bubble, lighter dim text, outlined banners, a greyed Send dithered, never faded", () => {
    const body = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = (selector: string) => {
      const at = body.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      return body.slice(at, body.indexOf("}", at));
    };
    expect(rule(".user-msg.auto")).toContain("outline-style: dashed;");
    expect(rule(":is(.auto-label, .auto-wait, .hold-hint, .activity-meta, .activity-hint, .activity-note)")).toContain("font-weight: 300;");
    expect(rule(".activity-banner")).toContain("outline: 2px solid var(--fg);");
    expect(rule(":is(.activity-chat, .activity-needs, .activity-show, .activity-error)")).toContain("font-weight: 600;");
    expect(rule(".activity-go:hover")).toContain("background: var(--bg);");
    const greyed = rule(':is(.send, .activity-stop, .activity-leave, .activity-go)[aria-disabled="true"]');
    expect(greyed).toContain("opacity: 1;");
    expect(greyed).toContain("mask-image: repeating-conic-gradient");
    expect(greyed).toContain("outline: 1px dashed var(--fg);");
    /* The bar's spinner carries .spinner, so the ring rule gives it its gap. */
    expect(readFileSync(resolve(HERE, "./ActivityBar.svelte"), "utf8")).toContain('class="spinner activity-spin"');
  });

  it("the relayed-text sentence, a changed file's mark and a card's changed-files line clear their contrast — read from the components", () => {
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    const tokenIn = (source: string, selector: string, property: string): string => {
      const styles = source.slice(source.indexOf("<style>"));
      const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const block = new RegExp(`\\n\\s*${escaped} \\{([^}]*)\\}`).exec(styles)?.[1];
      expect(block, `${selector} in its component`).toBeDefined();
      const value = new RegExp(`(?:^|\\n)\\s*${property}: var\\((--[a-z-]+)\\);`).exec(block!)?.[1];
      expect(value, `${selector} ${property}`).toBeDefined();
      return value!;
    };
    const home = read("./ProjectsHome.svelte");
    const sidebar = read("./Sidebar.svelte");
    const browser = read("./FileBrowser.svelte");
    const page = tokenIn(read("../App.svelte"), ":global(body)", "background");
    const text: Array<[string, string, string]> = [
      ["under what waits", tokenIn(read("./ChatView.svelte"), ".relayed-hint", "color"), page],
      ["a Projects card's changed-files line", tokenIn(home, ".card-files", "color"), tokenIn(home, ".card", "background")],
      ["a sidebar card's", tokenIn(sidebar, ".card-files", "color"), tokenIn(sidebar, ".project-card", "background")],
    ];
    const marks: Array<[string, string, string]> = [
      ["a changed file's mark", tokenIn(browser, ".changed-mark", "background"), page],
      ["…on a hovered row", tokenIn(browser, ".changed-mark", "background"), tokenIn(browser, ".name-link:hover", "background")],
    ];
    for (const scheme of SCHEMES) {
      const css = block(scheme.id);
      for (const [what, fg, bg] of text) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${what} (${fg} on ${bg}) = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(4.5);
      }
      for (const [what, fg, bg] of marks) {
        const ratio = contrast(token(css, fg)!, token(css, bg)!);
        expect(ratio, `${scheme.id}: ${what} (${fg} on ${bg}) = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(3);
      }
    }
  });

  it("the relayed-text sentence is lighter and a card's changed-files line heavier in the monochrome pair", () => {
    const body = readFileSync(resolve(HERE, "../styles/bw.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = (selector: string) => {
      const at = body.indexOf(`${selector} {`);
      expect(at, selector).toBeGreaterThan(-1);
      return body.slice(at, body.indexOf("}", at));
    };
    expect(rule(".relayed-hint")).toContain("font-weight: 300;");
    expect(rule(".card-files")).toContain("font-weight: 600;");
    const read = (name: string) => readFileSync(resolve(HERE, name), "utf8");
    expect(read("./ChatView.svelte")).toContain('class="relayed-hint"');
    expect(read("./ProjectsHome.svelte")).toContain('class="card-files"');
    expect(read("./Sidebar.svelte")).toContain('class="card-files"');
    expect(read("./FileBrowser.svelte")).toContain('class="changed-mark"');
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
