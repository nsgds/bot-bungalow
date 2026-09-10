import DOMPurify from "dompurify";
import { marked } from "marked";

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
 * instead, closing that channel (elements the UA stylesheet hides, such as
 * a closed <details>, are a separate question this profile does not
 * answer). */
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
];
const FORBID_ATTR = ["style", "hidden"];

export function renderMarkdown(source: string): string {
  const html = marked.parse(source, { async: false, gfm: true });
  return DOMPurify.sanitize(html, { FORBID_TAGS, FORBID_ATTR });
}
