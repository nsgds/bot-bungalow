/* The desktop sidebar's collapsed state: the uid-scoped key is the
 * truth, the unscoped hint mirrors it for prepaint, and the hint's key and
 * attribute are the ones prepaint.js reads and sets. */
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const scoped: Record<string, string> = {};
let uid: string | null = "u1";
vi.mock("./toggles", () => ({
  scopedUid: async () => uid,
  readScopedItem: async (base: string) => (uid === null ? null : (scoped[base] ?? null)),
  writeScopedItem: async (base: string, value: string | null) => {
    if (value === null) delete scoped[base];
    else scoped[base] = value;
  },
}));

import {
  COLLAPSED,
  SIDEBAR_ATTR,
  SIDEBAR_HINT_KEY,
  SIDEBAR_KEY,
  applySidebarHint,
  initialCollapsed,
  loadCollapsed,
  saveCollapsed,
} from "./sidebarState";

const HERE = dirname(fileURLToPath(import.meta.url));
const PREPAINT = readFileSync(resolve(HERE, "../../public/prepaint.js"), "utf8");

beforeEach(() => {
  uid = "u1";
  localStorage.clear();
  document.documentElement.removeAttribute(SIDEBAR_ATTR);
  for (const key of Object.keys(scoped)) delete scoped[key];
});
afterEach(() => {
  document.documentElement.removeAttribute(SIDEBAR_ATTR);
});

describe("sidebar collapse storage", () => {
  it("prepaint.js reads the same hint key and sets the same attribute", () => {
    expect(PREPAINT).toContain(`localStorage.getItem("${SIDEBAR_HINT_KEY}") === "${COLLAPSED}"`);
    expect(PREPAINT).toContain(`setAttribute("${SIDEBAR_ATTR}", "${COLLAPSED}")`);
  });

  it("the hint and the attribute move together, and the initial state reads the attribute", () => {
    expect(initialCollapsed()).toBe(false);
    applySidebarHint(true);
    expect(document.documentElement.getAttribute(SIDEBAR_ATTR)).toBe(COLLAPSED);
    expect(localStorage.getItem(SIDEBAR_HINT_KEY)).toBe(COLLAPSED);
    expect(initialCollapsed()).toBe(true);
    applySidebarHint(false);
    expect(document.documentElement.hasAttribute(SIDEBAR_ATTR)).toBe(false);
    expect(localStorage.getItem(SIDEBAR_HINT_KEY)).toBeNull();
  });

  it("the truth is the uid-scoped key: saved as '1', absent when expanded, never the hint", async () => {
    expect(await loadCollapsed()).toBe(false);
    await saveCollapsed(true);
    expect(scoped[SIDEBAR_KEY]).toBe("1");
    expect(await loadCollapsed()).toBe(true);
    await saveCollapsed(false);
    expect(SIDEBAR_KEY in scoped).toBe(false);
    /* A hint left by another user of this browser does not stick. */
    localStorage.setItem(SIDEBAR_HINT_KEY, COLLAPSED);
    expect(await loadCollapsed()).toBe(false);
  });

  it("no identity is 'unknown', not 'expanded': the caller keeps what it has", async () => {
    scoped[SIDEBAR_KEY] = "1";
    uid = null;
    expect(await loadCollapsed()).toBeNull();
    uid = "u1";
    expect(await loadCollapsed()).toBe(true);
  });
});
