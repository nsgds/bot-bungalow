/* The TeX renderer once loaded, as reactive state: renderMarkdown reads it,
 * so every rendered block re-evaluates when the lazy chunk lands and the
 * formulas it showed as source text become MathML. Split from math.ts so the
 * marked extension stays a plain module. */

/* null: the TeX did not parse — the caller shows the source instead. */
export type MathRender = (tex: string, display: boolean) => string | null;

/* failed (M8.12): the chunk did not load; the browser memoises a failed
 * dynamic import for the page's life, so only a reload can retry — the
 * source text says so. */
export const mathEngine = $state<{ render: MathRender | null; failed: boolean }>({
  render: null,
  failed: false,
});
