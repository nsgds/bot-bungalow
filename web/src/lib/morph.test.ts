/* morph() is the M2 nested-fence fix: the live markdown tail is patched in
 * place instead of swapped by {@html}, so a scrollable <pre>/<table> nested
 * in a list item or blockquote keeps its DOM node across chunks. Node
 * IDENTITY is the acceptance criterion — a scrollbar drag or wheel/touch
 * momentum is bound to the element, so restoring scrollLeft onto a fresh
 * node (the M1.5 approach) brought the position back but not the gesture.
 * jsdom does store scrollLeft writes, so the read-back is a secondary check
 * only; every case also asserts the patched DOM equals a from-scratch parse
 * of the same HTML, which is what catches a stale node left by positional
 * patching. The inputs are renderMarkdown() output — the input morph is
 * designed for (Markdown.svelte is its one call site as of M2). */
import { describe, expect, it } from "vitest";
import { renderMarkdown } from "./markdown";
import { morph } from "./morph";

function parsedFresh(html: string): string {
  const probe = document.createElement("div");
  probe.innerHTML = html;
  return probe.innerHTML;
}

/* Morph `source` into `container` and check the result against a fresh parse. */
function render(container: HTMLElement, source: string): void {
  const html = renderMarkdown(source);
  morph(container, html);
  expect(container.innerHTML).toBe(parsedFresh(html));
}

function mountSource(source: string): HTMLElement {
  const container = document.createElement("div");
  render(container, source);
  return container;
}

/* A fence open INSIDE a list item: not the top-level tail, so openFenceTail
 * cannot route it to StreamCode — the case that took the re-render path. */
const LIST_FENCE = "- item\n\n  ```js\n  let x = 1;\n";
const LIST_FENCE_MORE = "  let y = 2;\n";

describe("morph keeps scrollable nested nodes across chunks", () => {
  it("(a) a <pre> inside a list item survives the fence growing", () => {
    const container = mountSource(LIST_FENCE);
    const pre = container.querySelector("pre");
    const code = pre?.querySelector("code");
    if (!pre || !code) throw new Error("expected a <pre><code> to render");
    // Control: the construct under test really is the nested one.
    expect(pre.closest("li")).not.toBeNull();
    expect(code.textContent).toBe("let x = 1;\n");
    pre.scrollLeft = 40;

    render(container, LIST_FENCE + LIST_FENCE_MORE);

    const pre2 = container.querySelector("pre");
    expect(pre2).toBe(pre);
    expect(pre2?.querySelector("code")).toBe(code);
    expect(pre.scrollLeft).toBe(40);
    expect(code.textContent).toBe("let x = 1;\nlet y = 2;\n");
  });

  it("(a') a <pre> inside a blockquote survives the fence growing", () => {
    const container = mountSource("> quote\n>\n> ```\n> code\n");
    const pre = container.querySelector("pre");
    if (!pre) throw new Error("expected a <pre> to render");
    expect(pre.closest("blockquote")).not.toBeNull();
    pre.scrollLeft = 25;

    render(container, "> quote\n>\n> ```\n> code\n> more\n");

    expect(container.querySelector("pre")).toBe(pre);
    expect(pre.scrollLeft).toBe(25);
    expect(pre.textContent).toBe("code\nmore\n");
  });

  it("(a'') the <pre> is the same node through every chunk of a streamed fence", () => {
    const opener = "- item\n\n  ```js\n";
    const body = "  let x = 1;\n  let y = 2;\n  let z = 3;\n";
    const container = mountSource(opener);
    const pre = container.querySelector("pre");
    if (!pre) throw new Error("expected a <pre> to render");
    for (let end = 3; end <= body.length; end += 3) {
      render(container, opener + body.slice(0, end));
      expect(container.querySelector("pre")).toBe(pre);
    }
    expect(pre.textContent).toBe("let x = 1;\nlet y = 2;\nlet z = 3;\n");
  });

  it("(b) a <table> survives gaining a row", () => {
    const header = "| a | b |\n|---|---|\n| 1 | 2 |\n";
    const container = mountSource(header);
    const table = container.querySelector("table");
    const tbody = table?.querySelector("tbody");
    if (!table || !tbody) throw new Error("expected a <table><tbody> to render");
    expect(table.querySelectorAll("tbody tr")).toHaveLength(1);
    table.scrollLeft = 60;

    render(container, header + "| 3 | 4 |\n");

    expect(container.querySelector("table")).toBe(table);
    expect(table.querySelector("tbody")).toBe(tbody);
    expect(table.scrollLeft).toBe(60);
    expect(table.querySelectorAll("tbody tr")).toHaveLength(2);
    expect(table.textContent).toContain("4");
  });
});

describe("morph patches structure", () => {
  it("(c) a paragraph re-typed into a heading is replaced, not patched", () => {
    const container = mountSource("Title");
    const p = container.firstElementChild;
    expect(p?.tagName).toBe("P");

    render(container, "Title\n=====");

    const heading = container.firstElementChild;
    expect(heading?.tagName).toBe("H1");
    expect(heading).not.toBe(p);
    expect(p?.isConnected).toBe(false);
    expect(heading?.textContent).toBe("Title");
  });

  it("(d) a text-only change keeps the element and its text node, updating data", () => {
    const container = mountSource("hello wor");
    const p = container.firstElementChild;
    const text = p?.firstChild;
    if (!p || !text) throw new Error("expected <p>text</p>");
    expect(text.nodeType).toBe(Node.TEXT_NODE);

    render(container, "hello world");

    expect(container.firstElementChild).toBe(p);
    expect(p.firstChild).toBe(text);
    expect(text.textContent).toBe("hello world");
  });

  it("(e) shrinking removes the surplus nodes and keeps the shared prefix", () => {
    const container = mountSource("a\n\nb\n\nc");
    const first = container.firstElementChild;
    expect(container.querySelectorAll("p")).toHaveLength(3);

    render(container, "a");

    expect(container.querySelectorAll("p")).toHaveLength(1);
    expect(container.firstElementChild).toBe(first);
  });

  it("syncs attributes on a kept element: changed values set, missing ones removed", () => {
    const container = mountSource("[docs](https://example.com/1)\n\n```js\nx\n```");
    const link = container.querySelector("a");
    const code = container.querySelector("pre code");
    if (!link || !code) throw new Error("expected <a> and <pre><code>");
    expect(code.getAttribute("class")).toBe("language-js");

    render(container, "[docs](https://example.com/12)\n\n```\nx\n```");

    expect(container.querySelector("a")).toBe(link);
    expect(link.getAttribute("href")).toBe("https://example.com/12");
    expect(container.querySelector("pre code")).toBe(code);
    expect(code.hasAttribute("class")).toBe(false);
  });

  it("starts from an empty container and reaches an empty one again", () => {
    const container = document.createElement("div");
    render(container, "one\n\ntwo");
    expect(container.childNodes.length).toBeGreaterThan(0);
    render(container, "");
    expect(container.childNodes).toHaveLength(0);
  });
});

/* Attribute namespaces and <template> contents: the two gaps in the module's
 * fresh-parse equality. Raw HTML goes straight into morph() here —
 * markdown never generates these attributes, so renderMarkdown cannot
 * produce the input, and the hazard is the DOM call, not the pipeline. */
describe("morph attribute namespaces", () => {
  it("syncs colon-named null-namespace attributes (xml:space, a:b) without throwing", () => {
    const container = document.createElement("div");
    morph(container, '<p xml:space="preserve" a:b="1">x</p>');
    const p = container.firstElementChild;
    if (p === null) throw new Error("expected <p>");
    expect(p.getAttribute("xml:space")).toBe("preserve");
    expect(p.getAttribute("a:b")).toBe("1");
    /* Control: the parser left these in the null namespace, and the NS
     * setter really does reject a prefixed name there — the old failure. */
    expect(p.getAttributeNode("xml:space")?.namespaceURI).toBeNull();
    expect(() => p.setAttributeNS(null, "xml:space", "x")).toThrow();

    morph(container, '<p xml:space="default" a:b="2">x</p>');
    expect(container.firstElementChild).toBe(p);
    expect(p.getAttribute("xml:space")).toBe("default");
    expect(p.getAttribute("a:b")).toBe("2");

    morph(container, "<p>x</p>");
    expect(container.firstElementChild).toBe(p);
    expect(p.hasAttribute("xml:space")).toBe(false);
    expect(p.hasAttribute("a:b")).toBe(false);
    expect(container.innerHTML).toBe(parsedFresh("<p>x</p>"));
  });

  it("keeps namespaced attributes namespaced (SVG xlink:href): one attribute, updated in place", () => {
    const XLINK = "http://www.w3.org/1999/xlink";
    const container = document.createElement("div");
    morph(container, '<svg><a xlink:href="#one"></a></svg>');
    const a = container.querySelector("a");
    if (a === null) throw new Error("expected <a> inside <svg>");
    /* Control: the parser put it in the xlink namespace. */
    expect(a.getAttributeNS(XLINK, "href")).toBe("#one");

    morph(container, '<svg><a xlink:href="#two"></a></svg>');
    expect(container.querySelector("a")).toBe(a);
    expect(a.getAttributeNS(XLINK, "href")).toBe("#two");
    /* A plain setAttribute would have added a second, null-namespace copy. */
    expect(a.attributes).toHaveLength(1);

    morph(container, "<svg><a></a></svg>");
    expect(a.hasAttributeNS(XLINK, "href")).toBe(false);
    expect(a.attributes).toHaveLength(0);
  });
});

describe("morph patches <template> contents", () => {
  it("a kept <template> has its .content patched, not its (empty) childNodes", () => {
    const container = document.createElement("div");
    morph(container, "<template><p>one</p></template><p>after</p>");
    const template = container.querySelector("template");
    if (template === null) throw new Error("expected <template>");
    /* Control: the children live in .content, which a childNodes walk misses. */
    expect(template.childNodes).toHaveLength(0);
    expect(template.content.textContent).toBe("one");

    morph(container, "<template><p>two</p><p>three</p></template><p>after</p>");
    expect(container.querySelector("template")).toBe(template);
    expect(template.content.textContent).toBe("twothree");
    expect(container.innerHTML).toBe(
      parsedFresh("<template><p>two</p><p>three</p></template><p>after</p>"),
    );

    morph(container, "<template></template><p>after</p>");
    expect(template.content.childNodes).toHaveLength(0);
  });

  it("control: the sanitizer lets <template> through, so the case is reachable from model output", () => {
    const html = renderMarkdown("<template><p>hidden</p></template>\n");
    expect(html).toContain("<template>");
  });
});
