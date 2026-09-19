/* Body face and text size: two named lists, applied like the colour scheme
 * — an attribute on <html> (data-font, data-size) that styles/fonts.css
 * turns into `--font-body` and the root font size — with an unscoped
 * pre-paint hint each so public/prepaint.js can set the attributes before
 * first paint. The choice of record is user_settings.font / text_size
 * (toggles.ts syncs them after /api/me). The server validates only the
 * ids' SHAPE; an id it stores that is not registered here falls back to
 * the default client-side, as a scheme does.
 *
 * Every shipped face is a self-hosted woff2 under public/fonts/ with its
 * OFL text beside it; a @font-face fetches nothing until an element uses
 * the family, so a chat page downloads the chosen face — and the code
 * face, on the first code block — and nothing else (the Settings page,
 * showing every sample in its own face, fetches them all once). Code
 * (`code`, `pre`, `kbd`, `samp`) is always `--font-mono`, JetBrains Mono,
 * whatever the body face. */

export interface Font {
  id: string;
  label: string;
  /* For the Settings sample beside the label. */
  style: "sans" | "serif" | "hand" | "mono";
}

export const DEFAULT_FONT_ID = "system";

export const FONTS: readonly Font[] = [
  { id: DEFAULT_FONT_ID, label: "System", style: "sans" },
  { id: "system-serif", label: "System serif", style: "serif" },
  { id: "inter", label: "Inter", style: "sans" },
  { id: "lexend", label: "Lexend", style: "sans" },
  { id: "source-serif", label: "Source Serif", style: "serif" },
  { id: "mali", label: "Mali", style: "hand" },
  { id: "delius", label: "Delius", style: "hand" },
  { id: "playwrite", label: "Playwrite", style: "hand" },
  { id: "marck-script", label: "Marck Script", style: "hand" },
  { id: "jetbrains-mono", label: "JetBrains Mono", style: "mono" },
];

export interface TextSize {
  id: string;
  label: string;
  /* The root font size as a percentage of the browser's default. */
  percent: number;
}

export const DEFAULT_TEXT_SIZE_ID = "m";

export const TEXT_SIZES: readonly TextSize[] = [
  { id: "s", label: "Small", percent: 87.5 },
  { id: DEFAULT_TEXT_SIZE_ID, label: "Medium", percent: 100 },
  { id: "l", label: "Large", percent: 112.5 },
  { id: "xl", label: "Extra large", percent: 125 },
];

/* Unscoped like the scheme's hint, for the same reason (theme.ts). The key
 * names are duplicated in public/prepaint.js; text.test.ts checks. */
export const FONT_HINT_KEY = "bungalow.font";
export const SIZE_HINT_KEY = "bungalow.size";

export function isFontId(id: unknown): id is string {
  return typeof id === "string" && FONTS.some((font) => font.id === id);
}

export function isTextSizeId(id: unknown): id is string {
  return typeof id === "string" && TEXT_SIZES.some((size) => size.id === id);
}

export function resolveFont(id: string | null | undefined): string {
  return isFontId(id) ? id : DEFAULT_FONT_ID;
}

export function resolveTextSize(id: string | null | undefined): string {
  return isTextSizeId(id) ? id : DEFAULT_TEXT_SIZE_ID;
}

export function currentFont(): string {
  return resolveFont(document.documentElement.dataset.font);
}

export function currentTextSize(): string {
  return resolveTextSize(document.documentElement.dataset.size);
}

function remember(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    /* storage unavailable — the next load paints the default first */
  }
}

/* The default is the ABSENCE of the attribute, as for the scheme. */
export function applyFont(id: string | null | undefined): string {
  const resolved = resolveFont(id);
  const root = document.documentElement;
  if (resolved === DEFAULT_FONT_ID) delete root.dataset.font;
  else root.dataset.font = resolved;
  remember(FONT_HINT_KEY, resolved);
  return resolved;
}

export function applyTextSize(id: string | null | undefined): string {
  const resolved = resolveTextSize(id);
  const root = document.documentElement;
  if (resolved === DEFAULT_TEXT_SIZE_ID) delete root.dataset.size;
  else root.dataset.size = resolved;
  remember(SIZE_HINT_KEY, resolved);
  return resolved;
}
