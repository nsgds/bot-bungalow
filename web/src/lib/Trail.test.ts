/* The header's trail: a Breadcrumb nav of the current page's ancestors as
 * links built by the router, separators hidden from AT, plain clicks routed
 * in-app and modified ones left to the browser, the flex weights that keep
 * the title whole (jsdom lays nothing out, so they are read from the
 * source), and only the nearest ancestor on a phone — at the drawer's own
 * breakpoint. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import Trail from "./Trail.svelte";
import source from "./Trail.svelte?raw";
import { DRAWER_QUERY } from "./sidebarState";

/* jsdom has no matchMedia; the trail listens for the phone breakpoint. */
Object.defineProperty(window, "matchMedia", {
  configurable: true,
  value: (media: string) => ({
    media,
    matches: false,
    addEventListener: () => {},
    removeEventListener: () => {},
  }),
});

let component: Record<string, unknown> | null = null;

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

function mountTrail() {
  const onnavigate = vi.fn();
  component = mount(Trail, {
    target: document.body,
    props: {
      crumbs: [
        { label: "Projects", route: { kind: "projects" } },
        { label: "Garden", route: { kind: "project", id: "p 1" } },
      ],
      onnavigate,
    },
  });
  flushSync();
  return onnavigate;
}

describe("Trail", () => {
  it("is a Breadcrumb nav with one item per ancestor, linked by the router", () => {
    mountTrail();
    const nav = document.querySelector("nav.trail")!;
    expect(nav.getAttribute("aria-label")).toBe("Breadcrumb");
    const items = [...nav.querySelectorAll("ol > li")];
    expect(items).toHaveLength(2);
    expect(items.map((li) => [li.querySelector("a")?.textContent, li.querySelector("a")?.getAttribute("href")])).toEqual([
      ["Projects", "/p"],
      ["Garden", "/p/p%201"],
    ]);
    expect(items[1].querySelector("a")?.getAttribute("title")).toBe("Garden");
    for (const sep of nav.querySelectorAll(".trail-sep")) {
      expect(sep.getAttribute("aria-hidden")).toBe("true");
      expect(sep.textContent).toBe("›");
    }
  });

  it("routes a plain click in-app and leaves a modified one to the browser", () => {
    const onnavigate = mountTrail();
    const link = document.querySelectorAll<HTMLAnchorElement>(".trail-link")[1];
    const plain = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    link.dispatchEvent(plain);
    expect(plain.defaultPrevented).toBe(true);
    expect(onnavigate).toHaveBeenCalledWith({ kind: "project", id: "p 1" });
    onnavigate.mockClear();
    /* A hash href: jsdom follows an unprevented click only that far. */
    link.setAttribute("href", "#modified");
    const modified = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ctrlKey: true });
    link.dispatchEvent(modified);
    expect(modified.defaultPrevented).toBe(false);
    expect(onnavigate).not.toHaveBeenCalled();
  });

  it("gives up its width before the title, whose least share would cut it short, down to a stub", () => {
    const style = source.slice(source.indexOf("<style>"));
    const rule = style.match(/\.trail \{([^}]*)\}/)![1];
    const shrink = Number(rule.match(/flex: 0 (\d+) auto;/)![1]);
    /* Measured live: at 1000 a title with room for all of it lost a few
     * letters to the sub-pixel share it was left. */
    expect(shrink).toBeGreaterThanOrEqual(100000);
    expect(style).toMatch(/li:not\(:last-child\) \{\s*flex-shrink: 100;\s*min-width: 2\.5rem;\s*\}/);
  });

  it("hands focus on a far step to the nearest when the phone rule hides it", () => {
    mountTrail();
    const [far, near] = document.querySelectorAll<HTMLAnchorElement>(".trail-link");
    const blur = (link: HTMLElement, relatedTarget: HTMLElement | null = null) =>
      link.dispatchEvent(new FocusEvent("focusout", { bubbles: true, relatedTarget }));
    /* Still shown: a blur to nowhere (a press on the page) is left alone. */
    far.focus();
    blur(far);
    expect(document.activeElement).toBe(far);
    /* Hidden (Chromium blurs it before any resize event): the nearest. */
    far.closest("li")!.style.display = "none";
    blur(far);
    expect(document.activeElement).toBe(near);
    /* Focus moving somewhere else is left alone. */
    far.focus();
    blur(far, near);
    expect(document.activeElement).toBe(far);
  });

  it("never pads a short trail: its stub is capped at the width of the steps shown, re-measured on a face or size change", async () => {
    /* jsdom lays nothing out: each link and separator claims a width here. */
    let text = 60;
    const scroll = Object.getOwnPropertyDescriptor(Element.prototype, "scrollWidth")!;
    Object.defineProperty(Element.prototype, "scrollWidth", {
      configurable: true,
      get(this: Element) {
        return this.classList.contains("trail-sep") ? 7 : text;
      },
    });
    try {
      mountTrail();
      const style = source.slice(source.indexOf("<style>"));
      expect(style).toMatch(/min-width: min\(7rem, 25%, var\(--trail-natural, 0px\)\);/);
      const natural = () => document.querySelector<HTMLElement>("nav.trail")!.style.getPropertyValue("--trail-natural");
      /* Two steps, each a link and a separator, a pixel over each (whole
       * pixels round either way). */
      expect(natural()).toBe(`${2 * (60 + 1 + 7 + 1)}px`);
      text = 70;
      document.documentElement.setAttribute("data-font", "lexend");
      await Promise.resolve();
      flushSync();
      expect(natural()).toBe(`${2 * (70 + 1 + 7 + 1)}px`);
      text = 50;
      document.documentElement.setAttribute("data-size", "l");
      await Promise.resolve();
      flushSync();
      expect(natural()).toBe(`${2 * (50 + 1 + 7 + 1)}px`);
    } finally {
      Object.defineProperty(Element.prototype, "scrollWidth", scroll);
      document.documentElement.removeAttribute("data-font");
      document.documentElement.removeAttribute("data-size");
    }
  });

  it("shows only the nearest ancestor on a phone, at the drawer's breakpoint", () => {
    const style = source.slice(source.indexOf("<style>"));
    const phone = style.match(/@media ([^{]+) \{\s*li:not\(:last-child\) \{\s*display: none;\s*\}/);
    expect(phone).not.toBeNull();
    expect(phone![1].trim()).toBe(DRAWER_QUERY);
  });
});
