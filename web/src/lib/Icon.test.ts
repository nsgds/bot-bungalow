/* Icon: the inline-SVG replacement for emoji glyphs. Every name renders
 * an aria-hidden svg drawn in currentColor, and the glyphs are distinct
 * paths — a name falling through to the wrong branch would show the wrong
 * picture with no other symptom. */
import { afterEach, describe, expect, it } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import Icon from "./Icon.svelte";
import source from "./Icon.svelte?raw";

const NAMES = [
  "paperclip",
  "file",
  "close",
  "download",
  "chat",
  "folder",
  "upload",
  "new-folder",
  "trash",
  "history",
  "pencil",
  "move",
  "mail",
  "chevron-up",
  "chevron-down",
  "to-bottom",
  "lock",
  "key",
  "eye",
  "eye-off",
] as const;

let component: Record<string, unknown> | null = null;

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

function render(name: (typeof NAMES)[number]): SVGSVGElement {
  component = mount(Icon, { target: document.body, props: { name } });
  flushSync();
  const svg = document.querySelector("svg");
  if (svg === null) throw new Error(`no svg for ${name}`);
  return svg;
}

function paths(svg: SVGSVGElement): string[] {
  return Array.from(svg.querySelectorAll("path")).map((path) => path.getAttribute("d") ?? "");
}

describe("Icon", () => {
  it("tests every name of the type, twenty of them", () => {
    const start = source.indexOf("export type IconName");
    const union = source.slice(start, source.indexOf(";", start));
    expect([...union.matchAll(/"([a-z-]+)"/g)].map((match) => match[1])).toEqual([...NAMES]);
    expect(NAMES).toHaveLength(20);
  });

  for (const name of NAMES) {
    it(`renders ${name} as an aria-hidden currentColor svg`, () => {
      const svg = render(name);
      expect(svg.getAttribute("aria-hidden")).toBe("true");
      expect(svg.getAttribute("data-icon")).toBe(name);
      expect(svg.getAttribute("stroke")).toBe("currentColor");
      expect(svg.getAttribute("fill")).toBe("none");
      expect(paths(svg).length).toBeGreaterThan(0);
      for (const d of paths(svg)) expect(d).not.toBe("");
      /* No text content: the glyph is geometry, never a character. */
      expect(svg.textContent?.trim()).toBe("");
    });
  }

  it("draws a different picture for each name", () => {
    const seen = new Set<string>();
    for (const name of NAMES) {
      seen.add(paths(render(name)).join("|"));
      unmount(component!);
      component = null;
      document.body.innerHTML = "";
    }
    expect(seen.size).toBe(NAMES.length);
  });
});
