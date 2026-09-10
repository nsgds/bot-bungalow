/* Sidebar's gear icon: the outer body's subpath starts at m4.35 so
 * the gear is centred on its own hole at (8, 8) — the M3 value 5.6 sat the
 * body 1.25 units right of the hole, visibly lopsided. The token is pinned,
 * and the body's traced extent is checked for a centre of (8, 8) so a later
 * coordinate edit cannot quietly reintroduce the offset.
 * The brand mark is public/favicon.svg inlined (a raw import), so its
 * var() fills follow the colour scheme — an <img> would paint the fallbacks. */
import { afterEach, describe, expect, it } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import Sidebar from "./Sidebar.svelte";

/* jsdom has no matchMedia; Sidebar's drawer-layout effect needs one. */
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

/* The body subpath (after the hole's Z) uses relative m/l/h only; trace it
 * from the hole's start point (8, 5.2), where Z leaves the pen. */
function bodyExtent(d: string): { cx: number; cy: number; points: number } {
  const body = d.slice(d.indexOf("Zm") + 1);
  const tokens = body.match(/[a-z]|-?\d*\.?\d+/gi) ?? [];
  let x = 8;
  let y = 5.2;
  let cmd = "";
  const xs: number[] = [];
  const ys: number[] = [];
  for (let i = 0; i < tokens.length; ) {
    if (/[a-z]/i.test(tokens[i])) {
      cmd = tokens[i++];
      if (cmd === "z") break;
      continue;
    }
    if (cmd === "h") {
      x += Number(tokens[i++]);
    } else {
      x += Number(tokens[i++]);
      y += Number(tokens[i++]);
      if (cmd === "m") cmd = "l";
    }
    xs.push(x);
    ys.push(y);
  }
  return {
    cx: (Math.min(...xs) + Math.max(...xs)) / 2,
    cy: (Math.min(...ys) + Math.max(...ys)) / 2,
    points: xs.length,
  };
}

describe("Sidebar gear icon", () => {
  it("draws the body centred on the hole: subpath m4.35 2.8, extent centre (8, 8)", () => {
    component = mount(Sidebar, {
      target: document.body,
      props: {
        conversations: [],
        activeId: null,
        username: "someone",
        open: false,
        onselect: () => {},
        onnew: () => {},
        onsettings: () => {},
        ondelete: () => {},
      },
    });
    flushSync();
    const d = document.querySelector(".gear svg path")?.getAttribute("d") ?? "";
    expect(d.startsWith("M8 5.2a2.8 2.8 0 1 0 0 5.6 2.8 2.8 0 0 0 0-5.6Zm4.35 2.8")).toBe(true);
    const { cx, cy, points } = bodyExtent(d);
    expect(points).toBe(26);
    expect(cx).toBeCloseTo(8, 6);
    expect(cy).toBeCloseTo(8, 6);
  });
});

describe("Sidebar brand mark", () => {
  it("inlines the favicon svg with var() fills, no <img>, hidden from AT", () => {
    component = mount(Sidebar, {
      target: document.body,
      props: {
        conversations: [],
        activeId: null,
        username: "someone",
        open: false,
        onselect: () => {},
        onnew: () => {},
        onsettings: () => {},
        ondelete: () => {},
      },
    });
    flushSync();
    expect(document.querySelector('.brand img[src="/favicon.svg"]')).toBeNull();
    expect(document.querySelector(".brand img")).toBeNull();
    const svg = document.querySelector(".brand svg");
    if (svg === null) throw new Error("no inline svg in the brand link");
    const fills = Array.from(svg.querySelectorAll("[fill]")).map(
      (node) => node.getAttribute("fill") ?? "",
    );
    expect(fills.some((fill) => fill.startsWith("var(--accent"))).toBe(true);
    expect(fills.some((fill) => fill.startsWith("var(--logo-body"))).toBe(true);
    /* The wordmark beside it names the app; the mark is decorative. */
    expect(svg.closest('[aria-hidden="true"]')).not.toBeNull();
    /* Inline, the file's <title> would be a tooltip: dropped. */
    expect(svg.querySelector("title")).toBeNull();
    expect(document.querySelector(".brand")?.textContent?.trim()).toBe("Bot Bungalow");
  });
});

describe("Sidebar desktop collapse", () => {
  const conversations = [
    { id: "c1", title: "First", model: "m", endpoint_id: "e", created_at: "2026-09-08T00:00:00Z", updated_at: "2026-09-08T00:00:00Z" },
    { id: "c2", title: "Second", model: "m", endpoint_id: "e", created_at: "2026-09-08T00:00:00Z", updated_at: "2026-09-08T00:00:00Z" },
  ];
  function mountWith(collapsed: boolean, drawer = false) {
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: (media: string) => ({ media, matches: drawer, addEventListener: () => {}, removeEventListener: () => {} }),
    });
    component = mount(Sidebar, {
      target: document.body,
      props: {
        conversations: conversations as never,
        activeId: "c1",
        username: "someone",
        open: false,
        collapsed,
        onselect: () => {},
        onnew: () => {},
        onsettings: () => {},
        ondelete: () => {},
      },
    });
    flushSync();
    return document.querySelector<HTMLElement>(".sidebar")!;
  }

  it("collapsed on desktop is an icon rail: the list, its Delete buttons and the labels are hidden, the rail's controls are not", () => {
    const aside = mountWith(true);
    expect(aside.classList.contains("rail")).toBe(true);
    /* `hidden` (display: none), never a transform: nothing hidden stays
     * focusable or announced — the M1.9 D7 defect cannot recur here. */
    expect(aside.querySelector("nav.list")?.hasAttribute("hidden")).toBe(true);
    for (const del of aside.querySelectorAll(".delete")) {
      expect(del.closest("[hidden]")).not.toBeNull();
    }
    expect(aside.querySelector(".brand-name")?.hasAttribute("hidden")).toBe(true);
    expect(aside.querySelector(".new-label")?.hasAttribute("hidden")).toBe(true);
    expect(aside.querySelector(".user")?.hasAttribute("hidden")).toBe(true);
    /* The rail itself is NOT inert or aria-hidden: brand, New and Settings work. */
    expect(Boolean((aside as HTMLElement & { inert?: boolean }).inert) || aside.hasAttribute("inert")).toBe(false);
    expect(aside.getAttribute("aria-hidden")).toBeNull();
    expect(aside.querySelector(".brand")?.getAttribute("aria-label")).toBe("Bot Bungalow — new chat");
    expect(aside.querySelector<HTMLButtonElement>(".new")?.getAttribute("aria-label")).toBe("New conversation");
    expect(aside.querySelector(".new")?.closest("[hidden]")).toBeNull();
    expect(aside.querySelector(".gear")?.closest("[hidden]")).toBeNull();
  });

  it("expanded on desktop shows everything (the control), and the drawer layout ignores the flag", () => {
    const aside = mountWith(false);
    expect(aside.classList.contains("rail")).toBe(false);
    expect(aside.querySelector("nav.list")?.hasAttribute("hidden")).toBe(false);
    expect(aside.querySelectorAll(".delete")).toHaveLength(2);
    expect(aside.querySelector(".delete")?.closest("[hidden]")).toBeNull();
    expect(aside.querySelector(".brand")?.hasAttribute("aria-label")).toBe(false);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    /* Below the breakpoint: collapsed=true is not a rail; the drawer keys on
     * `open` — closed here, so off-canvas as before (inert + aria-hidden). */
    const drawer = mountWith(true, true);
    expect(drawer.classList.contains("rail")).toBe(false);
    expect(drawer.querySelector("nav.list")?.hasAttribute("hidden")).toBe(false);
    /* jsdom reflects `inert` as a property, not an attribute. */
    expect((drawer as HTMLElement & { inert?: boolean }).inert || drawer.hasAttribute("inert")).toBe(true);
    expect(drawer.getAttribute("aria-hidden")).toBe("true");
  });
});
