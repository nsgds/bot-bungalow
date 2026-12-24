/* The static preview: a page in an <iframe> sandboxed with no tokens (never
 * scripts, never the app's origin), a drawing as an <img>, each on a light
 * surface; a drawing that fails to load says so; the line saying what the
 * preview leaves out, and the second when the page relies on it. No style
 * attribute (the CSP), rem sizes. */
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import PreviewFrame from "./PreviewFrame.svelte";
import source from "./PreviewFrame.svelte?raw";

let component: Record<string, unknown> | null = null;
const URL_ = "/api/projects/p1/files/f1/versions/v3/preview";

function show(props: { kind: "html" | "svg"; name?: string; source?: string | null }): void {
  component = mount(PreviewFrame, { target: document.body, props: { url: URL_, name: "index.html", ...props } });
  flushSync();
}

const hints = () => [...document.querySelectorAll(".hint")].map((hint) => hint.textContent?.replace(/\s+/g, " ").trim());

beforeEach(() => {
  document.body.innerHTML = "";
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
});

describe("PreviewFrame", () => {
  it("a page: an iframe with an empty sandbox — no scripts, no same origin — the route's URL and a title", () => {
    show({ kind: "html", source: "<p>hi</p>" });
    const frame = document.querySelector("iframe")!;
    expect(frame.getAttribute("sandbox")).toBe("");
    const tokens = frame.getAttribute("sandbox")!.split(/\s+/);
    expect(tokens).not.toContain("allow-scripts");
    expect(tokens).not.toContain("allow-same-origin");
    expect(frame.getAttribute("src")).toBe(URL_);
    expect(frame.getAttribute("title")).toBe("Preview of index.html");
    expect(frame.getAttribute("referrerpolicy")).toBe("no-referrer");
    expect(document.querySelector("img")).toBeNull();
    expect(hints()).toEqual(["Preview: the file alone — no scripts, and nothing from other files or the web."]);
  });

  it("the source pins it too: no sandbox token anywhere in the component", () => {
    expect(source).not.toMatch(/allow-(scripts|same-origin|popups|forms|top-navigation|modals|downloads)/);
    expect(source).toContain('sandbox=""');
  });

  it("a page with a script or a linked stylesheet says it may look plainer here", () => {
    show({ kind: "html", source: '<link rel="stylesheet" href="x.css"><p>hi</p>' });
    expect(hints()).toEqual([
      "Preview: the file alone — no scripts, and nothing from other files or the web.",
      "This page uses scripts or web styles, which the preview leaves out, so it may look plainer here than in a browser.",
    ]);
  });

  it("no second line while the source is still loading", () => {
    show({ kind: "html", source: null });
    expect(hints()).toHaveLength(1);
  });

  it("a drawing: an <img> of the route, its name as alt; a failed load says so", () => {
    show({ kind: "svg", name: "logo.svg", source: "<svg><script>x()</script></svg>" });
    const img = document.querySelector<HTMLImageElement>(".preview-drawing img")!;
    expect(img.getAttribute("src")).toBe(URL_);
    expect(img.getAttribute("alt")).toBe("logo.svg");
    expect(document.querySelector("iframe")).toBeNull();
    /* Image mode runs nothing: the page's note is for pages only. */
    expect(hints()).toHaveLength(1);
    img.dispatchEvent(new Event("error"));
    flushSync();
    expect(document.querySelector("img")).toBeNull();
    expect(document.querySelector('[role="alert"]')?.textContent).toBe("Preview needs an https:// address and a current browser. Use Source.");
  });

  it("both sit on a light surface; a fixed frame height by class; no style attribute; rem sizes", () => {
    const styles = source.slice(source.indexOf("<style>"));
    for (const selector of [".preview-frame", ".preview-drawing"]) {
      const block = new RegExp(`\\n\\s*\\${selector} \\{([^}]*)\\}`).exec(styles)?.[1] ?? "";
      expect(block, selector).toContain("color-scheme: light;");
      expect(block, selector).toContain("background: Canvas;");
    }
    expect(styles).toContain("height: min(70vh, 40rem);");
    expect(source).not.toMatch(/\sstyle=/);
    expect(styles.replace(/\b1px\b/g, "")).not.toMatch(/\dpx/);
  });
});
