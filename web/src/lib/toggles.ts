/* Composer toggle defaults, persisted in localStorage. user_settings (M3)
 * will make these server-synced; until then flipping a toggle in the composer
 * IS setting the global default. Since M1.5 an OPEN conversation's toggles
 * are per-conversation memory (conversations.composer_prefs, riding the
 * draft PUT); localStorage only seeds the new-chat composer and conversations
 * that never saved prefs.
 *
 * M1.9 (audit D5): every bungalow.* localStorage key is uid-scoped —
 * `${base}.${uid}` — because a shared browser behind one SSO gate serves
 * several users from one origin, and unscoped keys leaked one user's unsent
 * draft and defaults to the next. The uid comes from /api/me, memoized here
 * (the app's own boot fetch lives in App.svelte, out of this module's
 * reach). A pre-M1.9 unscoped key is migrate-read once — claimed by the
 * first uid to read it after the upgrade — then removed. */

import { api, type ComposerPrefs } from "./api";

export interface Toggles {
  reasoning: boolean;
  stream: boolean;
  long_response: boolean;
}

const KEY = "bungalow.toggleDefaults";

/* Allow-longer-responses is off out of the box (it raises the output cap,
 * so opt-in); streaming defaults on — it is the pleasant path and the
 * relay is the primary flow. */
export const DEFAULT_TOGGLES: Toggles = {
  reasoning: false,
  stream: true,
  long_response: false,
};

/* null until the memoized /api/me resolves (or after it failed). */
let cachedUid: string | null = null;
let uidPromise: Promise<string | null> | null = null;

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

/* uid-scoped localStorage for the other bungalow.* keys (NewChat's draft and
 * last-used model). Async because the uid is. */
export async function readScopedItem(base: string): Promise<string | null> {
  const uid = await storageUid();
  return uid === null ? null : readSync(base, uid);
}

/* value === null removes the key. */
export async function writeScopedItem(base: string, value: string | null): Promise<void> {
  const uid = await storageUid();
  if (uid === null) return;
  try {
    if (value === null) localStorage.removeItem(`${base}.${uid}`);
    else localStorage.setItem(`${base}.${uid}`, value);
  } catch {
    /* storage unavailable */
  }
}

/* Per-field fallback: stored defaults are user state, but a missing or
 * non-boolean field must degrade to the hard default, never throw. */
function parseStoredToggles(raw: string | null): Toggles {
  if (raw === null) return { ...DEFAULT_TOGGLES };
  try {
    const parsed = JSON.parse(raw) as Partial<Record<keyof Toggles, unknown>>;
    return {
      reasoning: typeof parsed.reasoning === "boolean" ? parsed.reasoning : DEFAULT_TOGGLES.reasoning,
      stream: typeof parsed.stream === "boolean" ? parsed.stream : DEFAULT_TOGGLES.stream,
      long_response:
        typeof parsed.long_response === "boolean"
          ? parsed.long_response
          : DEFAULT_TOGGLES.long_response,
    };
  } catch {
    return { ...DEFAULT_TOGGLES };
  }
}

/* Synchronous tier, kept for Composer's $bindable default: reads the scoped
 * key once the uid is memoized (any await of loadStoredToggles does that);
 * before then it returns the hard defaults rather than another user's. */
export function loadToggles(): Toggles {
  if (cachedUid === null) return { ...DEFAULT_TOGGLES };
  return parseStoredToggles(readSync(KEY, cachedUid));
}

/* The uid-aware tier: what ChatView and NewChat seed from. */
export async function loadStoredToggles(): Promise<Toggles> {
  const uid = await storageUid();
  if (uid === null) return { ...DEFAULT_TOGGLES };
  return parseStoredToggles(readSync(KEY, uid));
}

export function saveToggles(toggles: Toggles): void {
  /* Uid not resolved yet (or /api/me failed): skip — persisting under an
   * unscoped key would recreate the leak, and a user flip this early is a
   * boot-race corner, not a flow. */
  if (cachedUid === null) return;
  try {
    localStorage.setItem(`${KEY}.${cachedUid}`, JSON.stringify(toggles));
  } catch {
    /* storage unavailable — defaults just won't persist */
  }
}

/* Toggles ↔ the wire shape (composer_prefs). Only the streaming key differs:
 * `stream` internally, `streaming` in the stored JSON (PLAN's data model). */
export function togglesToPrefs(toggles: Toggles): ComposerPrefs {
  return {
    reasoning: toggles.reasoning,
    streaming: toggles.stream,
    long_response: toggles.long_response,
  };
}

/* Per-field fallback: prefs are persisted user state, but a missing or
 * non-boolean field must degrade to the caller's seed, never throw. */
export function prefsToToggles(prefs: ComposerPrefs | null | undefined, seed: Toggles): Toggles {
  if (typeof prefs !== "object" || prefs === null) return { ...seed };
  const raw = prefs as Partial<Record<keyof ComposerPrefs, unknown>>;
  return {
    reasoning: typeof raw.reasoning === "boolean" ? raw.reasoning : seed.reasoning,
    stream: typeof raw.streaming === "boolean" ? raw.streaming : seed.stream,
    long_response:
      typeof raw.long_response === "boolean" ? raw.long_response : seed.long_response,
  };
}
