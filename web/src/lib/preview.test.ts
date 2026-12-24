/* Which project files get a static preview (the name decides, as on the
 * server), whether a version fits the route's 1 MB of UTF-8, and when a
 * page relies on what the preview leaves out. */
import { describe, expect, it } from "vitest";
import { leavesOut, PREVIEW_MAX_BYTES, previewFits, previewKind, previewOf } from "./preview";

describe("previewKind", () => {
  it("pages and drawings by their name's ending, any case; nothing else", () => {
    expect(previewKind("site/index.html")).toBe("html");
    expect(previewKind("PAGE.HTM")).toBe("html");
    expect(previewKind("logo.Svg")).toBe("svg");
    for (const name of ["notes.md", "page.xhtml", "html", ".html", "index.html.txt", "a.svgz", "", null, undefined]) {
      expect(previewKind(name), String(name)).toBeNull();
    }
    /* A non-ASCII ending is never lower-cased into one (the server's rule). */
    expect(previewKind("x.İTML")).toBeNull();
  });
});

describe("previewFits", () => {
  it("the most the version can be as UTF-8 against the route's 1 MB", () => {
    expect(previewFits({ size: PREVIEW_MAX_BYTES, text_encoding: "utf-8" })).toBe(true);
    expect(previewFits({ size: PREVIEW_MAX_BYTES + 1, text_encoding: "utf-8" })).toBe(false);
    /* The BOM is dropped. */
    expect(previewFits({ size: PREVIEW_MAX_BYTES + 3, text_encoding: "utf-8-bom" })).toBe(true);
    /* Two UTF-16 bytes can be three UTF-8 ones. */
    expect(previewFits({ size: 699_050, text_encoding: "utf-16" })).toBe(true);
    expect(previewFits({ size: 699_052, text_encoding: "utf-16" })).toBe(false);
    /* UTF-32 never grows. */
    expect(previewFits({ size: PREVIEW_MAX_BYTES, text_encoding: "utf-32" })).toBe(true);
  });
});

describe("previewOf", () => {
  const text = { id: "v3", reader: "text" as const, size: 100, text_encoding: "utf-8" };

  it("a text version of a page or drawing, with the route's URL for that version", () => {
    expect(previewOf("p1", "f1", "index.html", text)).toEqual({
      kind: "html",
      url: "/api/projects/p1/files/f1/versions/v3/preview",
      name: "index.html",
      fits: true,
    });
    expect(previewOf("p1", "f1", "big.svg", { ...text, size: 2 * PREVIEW_MAX_BYTES })?.fits).toBe(false);
  });

  it("none for another name or a version that isn't text", () => {
    expect(previewOf("p1", "f1", "notes.md", text)).toBeNull();
    expect(previewOf("p1", "f1", "index.html", { ...text, reader: "stored" })).toBeNull();
  });
});

describe("leavesOut", () => {
  it("a script or a linked stylesheet, any case and quoting; a plain page doesn't", () => {
    expect(leavesOut("<p>hi</p><SCRIPT>x()</SCRIPT>")).toBe(true);
    expect(leavesOut('<link rel="stylesheet" href="a.css">')).toBe(true);
    expect(leavesOut("<LINK href='a.css' REL='Alternate StyleSheet'>")).toBe(true);
    expect(leavesOut("<link rel=stylesheet href=a.css>")).toBe(true);
    expect(leavesOut("<style>p { color: red }</style><p style='x'>styled inline</p>")).toBe(false);
    expect(leavesOut('<link rel="icon" href="a.png"><p>the word stylesheet</p>')).toBe(false);
    expect(leavesOut("<noscript>no</noscript>")).toBe(false);
  });
});
