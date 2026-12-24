/* Whether the desktop sidebar is hidden: a viewport preference — a
 * wide monitor wants the list, a laptop wants the room — so it is
 * per-device, in uid-scoped localStorage through toggles.ts's helpers,
 * never a server column (the server's user_settings are what should agree
 * across devices). Two keys, mirroring theme.ts:
 *
 * - `bungalow.sidebarCollapsed.<uid>` — the source of truth, uid-scoped like
 *   every other bungalow.* key (the app is multi-user and is
 *   reached through a shared browser);
 * - `bungalow.sidebar` — the UNSCOPED first-paint hint, the same deliberate
 *   D5 exception the colour scheme makes: a layout preference carries
 *   nothing about a user or their content, and public/prepaint.js runs
 *   before any fetch can name the uid. Without it the sidebar paints and
 *   then vanishes once the uid resolves. On a shared browser the next user
 *   sees the previous user's choice for one paint, then their own replaces
 *   it and rewrites the hint.
 *
 * The hint's value is the attribute prepaint sets on <html>
 * (`data-sidebar="collapsed"`). The attribute is a STATE CARRIER, not a CSS
 * hook: #app is empty until the bundle mounts, so nothing paints from it —
 * `initialCollapsed()` reads it at App init and the aside is created
 * already hidden, which is what makes the first frame right. The app keeps
 * attribute, hint and scoped key in step on every change. Below the drawer
 * breakpoint the flag is ignored — by Sidebar's `hidden`, not by CSS. */

import { readScopedItem, scopedUid, writeScopedItem } from "./toggles";

/* The drawer breakpoint, shared by Sidebar (its drawer) and App (Show and
 * Hide open and close the drawer below it); keep in sync with the CSS media
 * queries (Trail's phone rule among them). */
export const DRAWER_QUERY = "(max-width: 760px)";

export const SIDEBAR_KEY = "bungalow.sidebarCollapsed";
/* Duplicated in public/prepaint.js (plain JS, cannot import this);
 * sidebarState.test.ts checks they agree. */
export const SIDEBAR_HINT_KEY = "bungalow.sidebar";
export const SIDEBAR_ATTR = "data-sidebar";
export const COLLAPSED = "collapsed";

/* What prepaint already painted: the state to start from before the uid
 * resolves, so hydration changes nothing on screen. */
export function initialCollapsed(): boolean {
  return document.documentElement.getAttribute(SIDEBAR_ATTR) === COLLAPSED;
}

/* Attribute + hint, together: the attribute is what CSS and the next
 * prepaint agree on. */
export function applySidebarHint(collapsed: boolean): void {
  if (collapsed) document.documentElement.setAttribute(SIDEBAR_ATTR, COLLAPSED);
  else document.documentElement.removeAttribute(SIDEBAR_ATTR);
  try {
    if (collapsed) localStorage.setItem(SIDEBAR_HINT_KEY, COLLAPSED);
    else localStorage.removeItem(SIDEBAR_HINT_KEY);
  } catch {
    /* storage unavailable: the attribute still carries this page */
  }
}

/* The user's own choice, once the uid is known — or null when identity
 * could not be resolved (the caller then leaves what it has: a saved
 * choice must not be discarded, nor the hint erased, over one failed
 * fetch; a review's find). */
export async function loadCollapsed(): Promise<boolean | null> {
  if ((await scopedUid()) === null) return null;
  return (await readScopedItem(SIDEBAR_KEY)) === "1";
}

export async function saveCollapsed(collapsed: boolean): Promise<void> {
  await writeScopedItem(SIDEBAR_KEY, collapsed ? "1" : null);
}

/* Which of a drilled project's sidebar sections are folded: per device and
 * user, like the collapse above, with no first-paint hint (the drilled view
 * waits on a project load anyway). Both open by default. */
const SECTIONS_KEY = "bungalow.projectSidebar";

export type DrilledSections = { chats: boolean; files: boolean };

export const OPEN_SECTIONS: DrilledSections = { chats: false, files: false };

export async function loadFolded(): Promise<DrilledSections> {
  try {
    const raw = JSON.parse((await readScopedItem(SECTIONS_KEY)) ?? "null") as unknown;
    if (typeof raw !== "object" || raw === null) return { ...OPEN_SECTIONS };
    const stored = raw as Record<string, unknown>;
    return { chats: stored.chats === true, files: stored.files === true };
  } catch {
    return { ...OPEN_SECTIONS };
  }
}

export async function saveFolded(folded: DrilledSections): Promise<void> {
  await writeScopedItem(SECTIONS_KEY, folded.chats || folded.files ? JSON.stringify(folded) : null);
}
