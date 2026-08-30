import DOMPurify from "dompurify";
import { marked } from "marked";

/* Model output is untrusted HTML-wise: everything rendered via {@html} must
 * pass through here.
 *
 * M1.9 (audit D6): the profile is tightened beyond DOMPurify's defaults,
 * which kept enough HTML for model output to render a working password form
 * and a position:fixed overlay covering the app's own chrome. Forbidden:
 * form-control elements (nothing in the transcript UI wants one; the cost is
 * GFM task-list checkboxes, whose text still renders) and CSS injection via
 * the style attribute or a style element. */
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
const FORBID_ATTR = ["style"];

export function renderMarkdown(source: string): string {
  const html = marked.parse(source, { async: false, gfm: true });
  return DOMPurify.sanitize(html, { FORBID_TAGS, FORBID_ATTR });
}
