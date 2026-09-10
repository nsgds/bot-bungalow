/* Copy-to-clipboard for the transcript's copy buttons: the whole
 * assistant message (raw markdown) and each rendered code block.
 *
 * navigator.clipboard exists only in secure contexts (https, localhost) and
 * writeText can still be refused by permissions or an embedded webview, so
 * copyText wraps both cases into an outcome the button shows for COPIED_MS
 * (the try/catch is what turns a refused write into a label rather than an
 * unhandled rejection). No execCommand fallback: the deployment contract
 * already puts the app behind TLS, and the deprecated path fails in the same
 * contexts anyway. Nothing here logs or retains the text. */

export type CopyOutcome = "copied" | "unavailable";

export const COPIED_MS = 1500;

export const COPY_LABEL: Record<"idle" | CopyOutcome, string> = {
  idle: "Copy",
  copied: "Copied",
  unavailable: "Copy unavailable",
};

/* The code-block button's accessible names (its visible label is CSS). */
const CODE_LABEL: Record<"idle" | CopyOutcome, string> = {
  idle: "Copy code",
  copied: "Copied",
  unavailable: "Copy unavailable",
};

export async function copyText(text: string): Promise<CopyOutcome> {
  const clipboard = globalThis.navigator?.clipboard;
  if (clipboard === undefined || typeof clipboard.writeText !== "function") return "unavailable";
  try {
    await clipboard.writeText(text);
    return "copied";
  } catch {
    return "unavailable";
  }
}

/* The code a <pre> holds (the <code> child when marked emitted one), minus
 * the single trailing newline marked puts before </code>. */
export function codeTextOf(pre: HTMLElement): string {
  const text = (pre.querySelector("code") ?? pre).textContent ?? "";
  return text.endsWith("\n") ? text.slice(0, -1) : text;
}

/* Give every <pre> under `root` a copy button, once. Called after each static
 * markdown render (Markdown.svelte's non-live path): the button lives INSIDE
 * the <pre>, appended, because the element is Svelte-owned {@html} output —
 * Svelte tracks its top-level nodes by identity, so wrapping a top-level
 * <pre> would strand the old node in that bookkeeping and leak DOM on the
 * next render. It carries NO text node: the visible label is CSS `::after`
 * content keyed on data-state (Markdown.svelte), so the <pre>'s textContent
 * and a drag-selection across the block stay code only; aria-label carries
 * the same wording for assistive tech. Nothing from the rendered (already
 * sanitized) HTML is re-parsed — plain createElement. */
export function attachCodeCopyButtons(root: ParentNode): void {
  for (const pre of Array.from(root.querySelectorAll<HTMLElement>("pre"))) {
    if (pre.querySelector(":scope > .copy-code") !== null) continue;
    const button = pre.ownerDocument.createElement("button");
    button.type = "button";
    button.className = "copy-code";
    button.setAttribute("aria-label", CODE_LABEL.idle);
    let timer: ReturnType<typeof setTimeout> | null = null;
    button.addEventListener("click", async () => {
      const outcome = await copyText(codeTextOf(pre));
      button.setAttribute("aria-label", CODE_LABEL[outcome]);
      button.dataset.state = outcome;
      if (timer !== null) clearTimeout(timer);
      timer = setTimeout(() => {
        button.setAttribute("aria-label", CODE_LABEL.idle);
        delete button.dataset.state;
        timer = null;
      }, COPIED_MS);
    });
    pre.appendChild(button);
  }
}
