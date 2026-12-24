/* Composer toggle defaults and the rest of user_settings: the colour scheme
 * and the streaming default are SERVER state (GET/PUT /api/settings) so
 * devices agree. localStorage keeps the uid-scoped mirror
 * (`bungalow.toggleDefaults.<uid>`): it seeds the first paint before the
 * server answers and is the
 * fallback while the server cannot be reached. A user flip in the composer
 * mirrors at once and PUTs debounced (a flip still pending when the page
 * hides is flushed with keepalive); the Settings page PUTs at once. Since
 * M1.5 an OPEN conversation's toggles are per-conversation memory
 * (conversations.composer_prefs, riding the draft PUT); these defaults seed
 * only the new-chat composer and conversations that never saved prefs.
 *
 * The reasoning control is NOT a toggle here. Its level is the
 * composer's own state, seeded from the pinned model's `reasoning.default`
 * (GET /api/models for a new chat, the detail's effective `reasoning_level`
 * for an open one) — a default cannot mean the same thing across shapes, so
 * it is neither mirrored to localStorage nor PUT to /api/settings. A mirror
 * written before M3.5 still carries a `reasoning` field: it is ignored on
 * read and dropped by the next write.
 *
 * Every bungalow.* localStorage key here is uid-scoped —
 * `${base}.${uid}` — because a shared browser behind one SSO gate serves
 * several users from one origin, and unscoped keys leaked one user's unsent
 * draft and defaults to the next. The uid comes from /api/me, memoized here
 * (the app's own boot fetch lives in App.svelte, out of this module's
 * reach). An older unscoped key is migrate-read once — claimed by the
 * first uid to read it after the upgrade — then removed. The only unscoped
 * keys in the app are the two pre-paint hints — the colour scheme
 * (theme.ts) and the sidebar width (sidebarState.ts) — each explained where
 * it lives. */

import { api, type ComposerPrefs, type UserSettings } from "./api";
import { applyFont, applyTextSize, DEFAULT_FONT_ID, DEFAULT_TEXT_SIZE_ID } from "./text";
import { applyScheme, DEFAULT_SCHEME_ID } from "./theme";

export type { UserSettings } from "./api";

export interface Toggles {
  stream: boolean;
}

const KEY = "bungalow.toggleDefaults";
/* Written once the pre-M3 mirror has been reconciled with the server in
 * this browser (reconcileMirror). */
const RECONCILED_KEY = "bungalow.settingsReconciled";
/* A composer flip's PUT waits this long for further flips. */
const FLUSH_MS = 500;

/* Streaming defaults on — it is the pleasant path and the relay is the
 * primary flow. (M5.2 retired "Longer responses" with the second output
 * cap; a stored mirror's `long_response` is simply not read.) */
export const DEFAULT_TOGGLES: Toggles = {
  stream: true,
};

/* null until the memoized /api/me resolves (or after it failed). */
let cachedUid: string | null = null;
let uidPromise: Promise<string | null> | null = null;

/* The server's last echo (GET or PUT); null until the first GET succeeds. */
let serverSettings: UserSettings | null = null;
/* This session's own edits, layered over whatever the server says: a
 * swatch clicked while the boot GET is still in flight must not be reverted
 * when it lands, and a flip made while the server is unreachable must ride
 * the next PUT. */
let localEdits: Partial<UserSettings> = {};
let settingsPromise: Promise<UserSettings | null> | null = null;
let flushTimer: ReturnType<typeof setTimeout> | null = null;
/* PUTs carry the full row, so two in flight could land out of order and the
 * older body would win: they are chained. */
let putChain: Promise<void> = Promise.resolve();

/* Resolve (and memoize) the uid that scopes every storage key. Failure is
 * not cached — a later call retries — and yields null, in which case reads
 * return nothing and writes are dropped: with no identity, falling back to
 * unscoped keys would recreate the shared-browser leak. */
function storageUid(): Promise<string | null> {
  uidPromise ??= api.me().then(
    (me) => {
      cachedUid = me.uid;
      return me.uid;
    },
    () => {
      uidPromise = null;
      return null;
    },
  );
  return uidPromise;
}

function readSync(base: string, uid: string): string | null {
  try {
    const key = `${base}.${uid}`;
    const scoped = localStorage.getItem(key);
    if (scoped !== null) return scoped;
    /* Pre-M1.9 unscoped key: migrate-read once, then remove so it cannot
     * surface for the next uid in this browser. */
    const legacy = localStorage.getItem(base);
    if (legacy !== null) {
      localStorage.setItem(key, legacy);
      localStorage.removeItem(base);
    }
    return legacy;
  } catch {
    return null;
  }
}

function writeSync(base: string, uid: string, value: string): void {
  try {
    localStorage.setItem(`${base}.${uid}`, value);
  } catch {
    /* storage unavailable — the mirror just won't persist */
  }
}

/* Whether a scoped read can mean anything: the uid, or null when identity
 * failed (M5.5 — a caller that must tell "no key" from "no identity"). */
export function scopedUid(): Promise<string | null> {
  return storageUid();
}

/* uid-scoped localStorage for the other bungalow.* keys (NewChat's draft,
 * title and last-used model). Async because the uid is. */
export async function readScopedItem(base: string): Promise<string | null> {
  const uid = await storageUid();
  return uid === null ? null : readSync(base, uid);
}

/* value === null removes the key. */
/* False when the browser didn't take it (storage full or switched off). */
export async function writeScopedItem(base: string, value: string | null): Promise<boolean> {
  const uid = await storageUid();
  if (uid === null) return false;
  try {
    if (value === null) localStorage.removeItem(`${base}.${uid}`);
    else localStorage.setItem(`${base}.${uid}`, value);
    return true;
  } catch {
    return false;
  }
}

/* Per-field fallback: stored defaults are user state, but a missing or
 * non-boolean field must degrade to the hard default, never throw. Only
 * the surviving field is read — a pre-M3.5 mirror's `reasoning` and a
 * pre-M5.2 one's `long_response` are simply not looked at. */
function parseStoredToggles(raw: string | null): Toggles {
  if (raw === null) return { ...DEFAULT_TOGGLES };
  try {
    const parsed = JSON.parse(raw) as Partial<Record<keyof Toggles, unknown>>;
    return {
      stream: typeof parsed.stream === "boolean" ? parsed.stream : DEFAULT_TOGGLES.stream,
    };
  } catch {
    return { ...DEFAULT_TOGGLES };
  }
}

/* Same per-field fallback for the server's row (a future field or a shim
 * returning something odd must not break the composer). */
function parseSettings(raw: unknown): UserSettings {
  const record = (typeof raw === "object" && raw !== null ? raw : {}) as Partial<
    Record<keyof UserSettings, unknown>
  >;
  return {
    color_scheme:
      typeof record.color_scheme === "string" ? record.color_scheme : DEFAULT_SCHEME_ID,
    font: typeof record.font === "string" ? record.font : DEFAULT_FONT_ID,
    text_size: typeof record.text_size === "string" ? record.text_size : DEFAULT_TEXT_SIZE_ID,
    default_streaming:
      typeof record.default_streaming === "boolean"
        ? record.default_streaming
        : DEFAULT_TOGGLES.stream,
  };
}

/* Toggles ↔ the settings row. Only the naming differs (`default_` prefix,
 * `streaming` for `stream`, as in composer_prefs); the appearance ids ride
 * along untouched. */
export function settingsToToggles(settings: UserSettings): Toggles {
  return { stream: settings.default_streaming };
}

export type Appearance = Pick<UserSettings, "color_scheme" | "font" | "text_size">;

export function togglesToSettings(toggles: Toggles, appearance: Appearance): UserSettings {
  return {
    color_scheme: appearance.color_scheme,
    font: appearance.font,
    text_size: appearance.text_size,
    default_streaming: toggles.stream,
  };
}

function applyAppearance(settings: Appearance): void {
  applyScheme(settings.color_scheme);
  applyFont(settings.font);
  applyTextSize(settings.text_size);
}

function sameToggles(a: Toggles, b: Toggles): boolean {
  return a.stream === b.stream;
}

function effectiveSettings(): UserSettings | null {
  return serverSettings === null ? null : { ...serverSettings, ...localEdits };
}

/* What the app currently believes the row is (server echo + this session's
 * edits, a composer flip still waiting for its debounced PUT included);
 * null until the first GET succeeds. Synchronous: the Settings page seeds
 * from it and builds each PUT on it, so a stale page copy cannot revert an
 * earlier flip. */
export function currentSettings(): UserSettings | null {
  return effectiveSettings();
}

function mirrorToggles(uid: string, settings: UserSettings): void {
  writeSync(KEY, uid, JSON.stringify(settingsToToggles(settings)));
}

/* Pre-M3 the mirror key WAS the user's chosen defaults (only a composer
 * flip ever wrote it), so the first successful sync in this browser
 * promotes a mirror that differs from the shipped defaults to the server —
 * but only while the server still reports the shipped defaults. The wire
 * cannot tell "no row" from "a row equal to the defaults", so that one
 * case — an explicit server row equal to the defaults beside an older local
 * choice — goes to the local choice, once; the marker then retires this
 * branch in this browser for good. A failed PUT leaves the marker unset
 * and layers the mirror as session edits instead, so the choice stays in
 * effect here, rides the next PUT, and survives in the mirror for the next
 * load's retry (the caller rewrites the mirror from the effective row).
 * A pre-M3.5 mirror that differs only in its `reasoning` field is not a
 * difference: that field no longer exists and promotes nothing. */
async function reconcileMirror(uid: string, fetched: UserSettings): Promise<UserSettings> {
  if (readSync(RECONCILED_KEY, uid) !== null) return fetched;
  const mirror = parseStoredToggles(readSync(KEY, uid));
  let result = fetched;
  if (
    !sameToggles(mirror, DEFAULT_TOGGLES) &&
    sameToggles(settingsToToggles(fetched), DEFAULT_TOGGLES)
  ) {
    const promoted = togglesToSettings(mirror, fetched);
    try {
      result = parseSettings(await api.settings.put(promoted));
    } catch {
      const { color_scheme: _scheme, font: _font, text_size: _size, ...defaults } = promoted;
      localEdits = { ...defaults, ...localEdits };
      return fetched;
    }
  }
  writeSync(RECONCILED_KEY, uid, "1");
  return result;
}

async function fetchSettings(): Promise<UserSettings | null> {
  const uid = await storageUid();
  if (uid === null) return null;
  let fetched: UserSettings;
  try {
    fetched = parseSettings(await api.settings.get());
  } catch {
    return null;
  }
  serverSettings = await reconcileMirror(uid, fetched);
  const effective = { ...serverSettings, ...localEdits };
  mirrorToggles(uid, effective);
  applyAppearance(effective);
  return effective;
}

/* The boot sync: one GET per page load (memoized while it succeeds; a
 * failure is not cached, so a later caller retries), run after /api/me. On
 * success it applies the row's appearance (scheme, face, size) — rewriting the pre-paint
 * hint — and refreshes the toggle mirror; this session's own edits stay
 * layered on top. Every composer mount (loadStoredToggles) and the Settings
 * page call it, so a page that shows neither must call it itself for the
 * scheme to sync on that load. Resolves to the row as it stands when the
 * caller's await returns — not a snapshot taken at fetch time, so a flip
 * made since the boot GET is in it. Null when the uid or the GET failed. */
export function loadSettings(): Promise<UserSettings | null> {
  settingsPromise ??= fetchSettings().then((result) => {
    if (result === null) settingsPromise = null;
    return result;
  });
  return settingsPromise.then((result) => (result === null ? null : effectiveSettings()));
}

/* Synchronous tier, kept for Composer's $bindable default: reads the mirror
 * once the uid is memoized (any await of loadStoredToggles does that);
 * before then it returns the hard defaults rather than another user's. */
export function loadToggles(): Toggles {
  if (cachedUid === null) return { ...DEFAULT_TOGGLES };
  return parseStoredToggles(readSync(KEY, cachedUid));
}

/* The uid-aware tier: what ChatView and NewChat seed from. The server's
 * defaults when the sync succeeded, else the mirror, else the hard
 * defaults. */
export async function loadStoredToggles(): Promise<Toggles> {
  await loadSettings();
  const effective = effectiveSettings();
  if (effective !== null) return settingsToToggles(effective);
  const uid = await storageUid();
  if (uid === null) return { ...DEFAULT_TOGGLES };
  return parseStoredToggles(readSync(KEY, uid));
}

/* A composer flip: mirror now, PUT debounced. */
export function saveToggles(toggles: Toggles): void {
  /* Uid not resolved yet (or /api/me failed): skip — persisting under an
   * unscoped key would recreate the leak, and a user flip this early is a
   * boot-race corner, not a flow. */
  if (cachedUid === null) return;
  localEdits = { ...localEdits, default_streaming: toggles.stream };
  writeSync(KEY, cachedUid, JSON.stringify(toggles));
  if (flushTimer !== null) clearTimeout(flushTimer);
  flushTimer = setTimeout(() => {
    flushTimer = null;
    putChain = putChain.then(() => flushEdits(false));
  }, FLUSH_MS);
}

/* The full row goes on the wire, so the server's copy must be known first —
 * a blind PUT would reset the fields this session never touched. The GET is
 * retried here when boot's failed; if it fails again the flip stays in the
 * mirror and localEdits for the next attempt. `keepalive` is for the
 * page-hide flush below: the request outlives its page. */
async function flushEdits(keepalive: boolean): Promise<void> {
  const base = await loadSettings();
  if (base === null) return;
  try {
    serverSettings = parseSettings(
      await api.settings.put({ ...base, ...localEdits }, { keepalive }),
    );
  } catch {
    /* localEdits keeps the intent; the next flip or Settings save retries */
  }
}

/* A flip made inside the debounce window before the tab closes would
 * otherwise live only in this browser's mirror — and the mirror yields to
 * the server's row on the next load once reconciled, so the flip would be
 * gone for good. `pagehide` and `visibilitychange`→hidden are the last
 * reliable moments; the PUT goes out with keepalive. Registered once per
 * module, and only where a document exists. */
function flushPending(): void {
  if (flushTimer === null) return;
  clearTimeout(flushTimer);
  flushTimer = null;
  putChain = putChain.then(() => flushEdits(true));
}

if (typeof document !== "undefined") {
  window.addEventListener("pagehide", flushPending);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") flushPending();
  });
}

/* The Settings page path: applies at once (appearance on <html>, toggle mirror)
 * and PUTs the given full row without a debounce. Rejects on failure — the
 * page reports it — with the intent still layered for the next PUT. */
export async function saveSettings(next: UserSettings): Promise<UserSettings> {
  localEdits = { ...next };
  applyAppearance(next);
  const uid = await storageUid();
  if (uid !== null) mirrorToggles(uid, next);
  const put = putChain.then(async () => {
    serverSettings = parseSettings(await api.settings.put(next));
  });
  putChain = put.catch(() => undefined);
  await put;
  return effectiveSettings() ?? next;
}

/* Toggles → the wire shape (composer_prefs). The streaming key differs
 * (`stream` internally, `streaming` in the stored JSON — the wire name is
 * fixed by the stored composer_prefs schema); the reasoning level
 * is the composer's separate state and
 * rides along when the caller passes it — a string level, or null for "the
 * row's default". Left undefined, the key is omitted, which the server
 * reads the same way as null. */
export function togglesToPrefs(toggles: Toggles, reasoningLevel?: string | null): ComposerPrefs {
  const prefs: ComposerPrefs = { streaming: toggles.stream };
  if (reasoningLevel !== undefined) prefs.reasoning_level = reasoningLevel;
  return prefs;
}

/* Per-field fallback: prefs are persisted user state, but a missing or
 * non-boolean field must degrade to the caller's seed, never throw. The
 * reasoning level is not read here: the detail's `reasoning_level` is the
 * server-resolved effective level (stale ones already replaced by the
 * default), so the composer seeds from that instead. */
export function prefsToToggles(prefs: ComposerPrefs | null | undefined, seed: Toggles): Toggles {
  if (typeof prefs !== "object" || prefs === null) return { ...seed };
  const raw = prefs as Partial<Record<keyof ComposerPrefs, unknown>>;
  return {
    stream: typeof raw.streaming === "boolean" ? raw.streaming : seed.stream,
  };
}
