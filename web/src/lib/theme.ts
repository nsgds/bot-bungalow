/* Colour schemes: a named list, grouped for display only — there is no
 * separate light/dark switch; each scheme is complete. Each is a token set
 * in styles/tokens.css — the default on :root, every other one under
 * [data-scheme="<id>"] — so applying one is setting that attribute on
 * <html>. The brand mark follows along: Sidebar inlines public/favicon.svg,
 * whose fills are var(--accent), var(--logo-body) and var(--logo-eye).
 * The registry here is the client's list; the server
 * only validates the id's SHAPE (^[a-z][a-z0-9-]{0,31}$), so an id it stores
 * that is not registered here falls back to the default client-side.
 *
 * Choice of record is user_settings.color_scheme (toggles.ts syncs it after
 * /api/me). Between page load and that sync the hint below keeps the last
 * applied scheme so public/prepaint.js can set the attribute before first
 * paint — no flash of the default on reload. */

/* Settings shows the schemes in three groups — the colourful light
 * ones, the colourful dark ones, and the monochrome pair as "High
 * contrast" (pure black and white, either way up; `dark` still says which
 * way, for native controls). */
export type SchemeGroup = "light" | "dark" | "contrast";

export const SCHEME_GROUPS: ReadonlyArray<{ id: SchemeGroup; label: string }> = [
  { id: "light", label: "Light" },
  { id: "dark", label: "Dark" },
  { id: "contrast", label: "High contrast" },
];

export interface Scheme {
  id: string;
  label: string;
  dark: boolean;
  group: SchemeGroup;
  /* Representative colours for the Settings swatches: the scheme's --bg,
   * --accent and --fg (theme.test.ts pins them to tokens.css), so a swatch
   * is drawn from its registry entry alone. */
  swatch: { bg: string; accent: string; fg: string };
}

export const DEFAULT_SCHEME_ID = "lavender-light";

export const SCHEMES: readonly Scheme[] = [
  {
    id: DEFAULT_SCHEME_ID,
    label: "Lavender Light",
    dark: false,
    group: "light",
    swatch: { bg: "#f3eef8", accent: "#8f60c4", fg: "#241f2e" },
  },
  {
    id: "lavender-dark",
    label: "Lavender Dark",
    dark: true,
    group: "dark",
    swatch: { bg: "#14121a", accent: "#b48cff", fg: "#e9e4f2" },
  },
  { id: "slate", label: "Slate", dark: true, group: "dark", swatch: { bg: "#1c1f24", accent: "#6fa8dc", fg: "#e6e9ed" } },
  { id: "paper", label: "Paper", dark: false, group: "light", swatch: { bg: "#f7f5f0", accent: "#3b7d6b", fg: "#2b2a26" } },
  /* The colourful four — a warm dark, a cool light, a soft light, a green
   * dark — then the monochrome pair. */
  { id: "ember", label: "Ember", dark: true, group: "dark", swatch: { bg: "#1b1512", accent: "#e8a33c", fg: "#f2e8df" } },
  { id: "tide", label: "Tide", dark: false, group: "light", swatch: { bg: "#eef6f5", accent: "#187a71", fg: "#12302e" } },
  { id: "rose", label: "Rose", dark: false, group: "light", swatch: { bg: "#fbf0f3", accent: "#c93b6e", fg: "#33161f" } },
  { id: "forest", label: "Forest", dark: true, group: "dark", swatch: { bg: "#111a14", accent: "#7fc46e", fg: "#e6efe6" } },
  { id: "bw", label: "Black & White", dark: false, group: "contrast", swatch: { bg: "#ffffff", accent: "#000000", fg: "#000000" } },
  { id: "bw-dark", label: "B&W Inverted", dark: true, group: "contrast", swatch: { bg: "#000000", accent: "#ffffff", fg: "#ffffff" } },
];

/* The pre-paint hint. UNSCOPED by design — one of the two pre-paint hints
 * exempt from the rule that every bungalow.* key is uid-scoped (the other
 * is sidebarState.ts's): a colour choice
 * carries nothing about a user or their content (the leak that rule closes
 * was drafts and defaults), and prepaint.js runs before any fetch can name
 * the uid. On a shared browser the next user sees the previous user's
 * colours for one paint, then the server's choice replaces it and rewrites
 * the hint. The key name is duplicated in public/prepaint.js (plain JS,
 * cannot import this) — theme.test.ts checks they agree. */
export const SCHEME_HINT_KEY = "bungalow.scheme";

export function isSchemeId(id: unknown): id is string {
  return typeof id === "string" && SCHEMES.some((scheme) => scheme.id === id);
}

/* A registered id stays; anything else (null, unknown, malformed) is the
 * default. */
export function resolveScheme(id: string | null | undefined): string {
  return isSchemeId(id) ? id : DEFAULT_SCHEME_ID;
}

/* The scheme currently on <html> (what the user sees), default when the
 * attribute is absent or names something unregistered. */
export function currentScheme(): string {
  return resolveScheme(document.documentElement.dataset.scheme);
}

/* Set the scheme on <html> and remember it in the hint. The default is the
 * ABSENCE of the attribute (its tokens live on :root), so applying it removes
 * data-scheme rather than naming it. Returns the id actually applied. */
export function applyScheme(id: string | null | undefined): string {
  const resolved = resolveScheme(id);
  const root = document.documentElement;
  if (resolved === DEFAULT_SCHEME_ID) delete root.dataset.scheme;
  else root.dataset.scheme = resolved;
  try {
    localStorage.setItem(SCHEME_HINT_KEY, resolved);
  } catch {
    /* storage unavailable — the next load paints the default first */
  }
  return resolved;
}
