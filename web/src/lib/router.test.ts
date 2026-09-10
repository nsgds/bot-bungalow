// @vitest-environment node
/* The path <-> Route mapping App.svelte's history wiring relies on: every
 * route round-trips through build() and parse(), ids survive percent-
 * encoding, and paths that are not ours (or are malformed) parse to null
 * rather than to a route with a mangled id. */
import { describe, expect, it } from "vitest";
import {
  build,
  isAdminRoute,
  panelOf,
  parse,
  plainLeftClick,
  samePanel,
  sameRoute,
  type Route,
} from "./router";

const ROUTES: Array<[Route, string]> = [
  [{ kind: "new" }, "/"],
  [{ kind: "chat", id: "abc123" }, "/c/abc123"],
  [{ kind: "settings" }, "/settings"],
  [{ kind: "admin" }, "/admin"],
  [{ kind: "admin-endpoint", id: "e1" }, "/admin/endpoints/e1"],
  [
    { kind: "admin-endpoint", id: "e1", panel: { kind: "wizard", model: "m/1" } },
    "/admin/endpoints/e1/wizard/m%2F1",
  ],
  [
    { kind: "admin-endpoint", id: "e1", panel: { kind: "probe", model: "gemma" } },
    "/admin/endpoints/e1/probe/gemma",
  ],
];

describe("build/parse", () => {
  it("round-trips every route", () => {
    for (const [route, path] of ROUTES) {
      expect(build(route)).toBe(path);
      expect(parse(path)).toEqual(route);
      expect(parse(build(route))).toEqual(route);
    }
  });

  it("percent-encodes ids on the way out and decodes them on the way in", () => {
    const id = "a b/c?d#e%f";
    const path = build({ kind: "chat", id });
    expect(path).toBe(`/c/${encodeURIComponent(id)}`);
    expect(path.slice(3)).not.toContain("/");
    expect(parse(path)).toEqual({ kind: "chat", id });
    const endpoint = build({ kind: "admin-endpoint", id });
    expect(parse(endpoint)).toEqual({ kind: "admin-endpoint", id });
  });

  it("ignores query and hash, tolerates one trailing slash", () => {
    expect(parse("/settings?x=1")).toEqual({ kind: "settings" });
    expect(parse("/c/abc#frag")).toEqual({ kind: "chat", id: "abc" });
    expect(parse("/admin/")).toEqual({ kind: "admin" });
    expect(parse("/c/abc/")).toEqual({ kind: "chat", id: "abc" });
    expect(parse("/?q")).toEqual({ kind: "new" });
  });

  it("returns null for paths that are not ours", () => {
    for (const path of [
      "/nope",
      "/c",
      "/c/",
      "/c//x",
      "/c/x/y",
      "/settings/x",
      "/admin/endpoints",
      "/admin/endpoints/e1/x",
      "/admin/x/e1",
      "/api/me",
      "/C/abc",
      "relative",
      "",
    ]) {
      expect(parse(path), path).toBeNull();
    }
  });

  it("returns null for malformed percent-encoding rather than a mangled id", () => {
    expect(parse("/c/%E0%A4%A")).toBeNull();
    expect(parse("/c/%zz")).toBeNull();
  });
});

describe("isAdminRoute / sameRoute", () => {
  it("flags exactly the two admin routes", () => {
    const flags = ROUTES.map(([route]) => isAdminRoute(route));
    expect(flags).toEqual([false, false, false, true, true, true, true]);
  });

  it("ignores the panel suffix — opening or closing a panel is the same route", () => {
    const bare: Route = { kind: "admin-endpoint", id: "e1" };
    const open: Route = { kind: "admin-endpoint", id: "e1", panel: { kind: "wizard", model: "m" } };
    expect(sameRoute(bare, open)).toBe(true);
    expect(panelOf(bare)).toBeNull();
    expect(panelOf(open)).toEqual({ kind: "wizard", model: "m" });
    expect(panelOf({ kind: "admin" })).toBeNull();
    expect(samePanel(null, null)).toBe(true);
    expect(samePanel(panelOf(open), { kind: "wizard", model: "m" })).toBe(true);
    expect(samePanel(panelOf(open), { kind: "probe", model: "m" })).toBe(false);
    expect(samePanel(panelOf(open), null)).toBe(false);
    /* Only the two panel kinds parse; four segments never do. */
    expect(parse("/admin/endpoints/e1/report/m")).toBeNull();
    expect(parse("/admin/endpoints/e1/wizard")).toBeNull();
  });

  it("compares kind and id", () => {
    expect(sameRoute({ kind: "chat", id: "a" }, { kind: "chat", id: "a" })).toBe(true);
    expect(sameRoute({ kind: "chat", id: "a" }, { kind: "chat", id: "b" })).toBe(false);
    expect(sameRoute({ kind: "chat", id: "a" }, { kind: "admin-endpoint", id: "a" })).toBe(false);
    expect(sameRoute({ kind: "new" }, { kind: "new" })).toBe(true);
    expect(sameRoute({ kind: "settings" }, { kind: "admin" })).toBe(false);
  });
});

describe("plainLeftClick", () => {
  it("accepts only an unmodified primary click (the rest is the browser's new tab)", () => {
    const plain = { button: 0, metaKey: false, ctrlKey: false, shiftKey: false, altKey: false };
    expect(plainLeftClick(plain as MouseEvent)).toBe(true);
    expect(plainLeftClick({ ...plain, button: 1 } as MouseEvent)).toBe(false);
    expect(plainLeftClick({ ...plain, button: 2 } as MouseEvent)).toBe(false);
    expect(plainLeftClick({ ...plain, ctrlKey: true } as MouseEvent)).toBe(false);
    expect(plainLeftClick({ ...plain, metaKey: true } as MouseEvent)).toBe(false);
    expect(plainLeftClick({ ...plain, shiftKey: true } as MouseEvent)).toBe(false);
    expect(plainLeftClick({ ...plain, altKey: true } as MouseEvent)).toBe(false);
  });
});
