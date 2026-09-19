/* The server-synced composer defaults: GET /api/settings once /api/me
 * resolves, the uid-scoped localStorage mirror as first-paint seed and
 * offline fallback, the debounced full-row PUT on a composer flip, the
 * one-time promotion of a pre-M3 mirror, and the boot GET never reverting
 * a scheme picked while it was in flight. The row carries the colour scheme
 * and the streaming default; the mirror carries the one toggle (`stream`)
 * — an older mirror's
 * `reasoning` field is ignored, never promoted, and dropped by the next
 * write; composer_prefs carry the reasoning level only when the caller
 * passes one. Module state (memoized uid and settings) is per import, so
 * every test loads a fresh module. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ComposerPrefs, UserSettings } from "./api";

const state = vi.hoisted(() => ({
  me: { uid: "u1", username: "u1", is_admin: false } as {
    uid: string;
    username: string;
    is_admin: boolean;
  } | null,
  /* "fail" = the GET rejects (network). */
  settings: "fail" as UserSettings | "fail",
  /* Set by a test to hold the GET open. */
  gate: null as Promise<void> | null,
  getCalls: 0,
  putCalls: [] as UserSettings[],
  putOpts: [] as Array<{ keepalive?: boolean }>,
  putFails: false,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      me: async () => {
        if (state.me === null) throw new actual.ApiError(401, "unauthenticated");
        return { ...state.me };
      },
      settings: {
        get: async (): Promise<UserSettings> => {
          state.getCalls += 1;
          if (state.gate !== null) await state.gate;
          if (state.settings === "fail") throw new TypeError("network");
          return { ...state.settings };
        },
        put: async (
          next: UserSettings,
          opts: { keepalive?: boolean } = {},
        ): Promise<UserSettings> => {
          state.putCalls.push({ ...next });
          state.putOpts.push({ ...opts });
          if (state.putFails) throw new actual.ApiError(500, "boom");
          state.settings = { ...next };
          return { ...next };
        },
      },
    },
  };
});

const ROW: UserSettings = {
  color_scheme: "slate",
  font: "mali",
  text_size: "l",
  default_streaming: false,
};
const SHIPPED: UserSettings = {
  color_scheme: "lavender-light",
  font: "system",
  text_size: "m",
  default_streaming: true,
};
const MIRROR_KEY = "bungalow.toggleDefaults.u1";

async function load() {
  vi.resetModules();
  return import("./toggles");
}

async function until(cond: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < 400; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

function mirror(): unknown {
  const raw = localStorage.getItem(MIRROR_KEY);
  return raw === null ? null : JSON.parse(raw);
}

beforeEach(() => {
  localStorage.clear();
  delete document.documentElement.dataset.scheme;
  state.me = { uid: "u1", username: "u1", is_admin: false };
  state.settings = "fail";
  state.gate = null;
  state.getCalls = 0;
  state.putCalls = [];
  state.putOpts = [];
  state.putFails = false;
});

afterEach(() => {
  vi.useRealTimers();
  localStorage.clear();
  delete document.documentElement.dataset.scheme;
});

describe("boot sync", () => {
  it("loadStoredToggles returns the server's defaults, mirrors them, applies the scheme", async () => {
    state.settings = { ...ROW };
    const toggles = await load();
    expect(toggles.loadToggles()).toEqual(toggles.DEFAULT_TOGGLES);
    const seeded = await toggles.loadStoredToggles();
    expect(seeded).toEqual({ stream: false });
    expect(mirror()).toEqual(seeded);
    /* The synchronous tier now reads the mirror. */
    expect(toggles.loadToggles()).toEqual(seeded);
    expect(document.documentElement.dataset.scheme).toBe("slate");
    expect(localStorage.getItem("bungalow.scheme")).toBe("slate");
    expect(toggles.currentSettings()).toEqual(ROW);
    /* One GET per page load. */
    await toggles.loadStoredToggles();
    await toggles.loadSettings();
    expect(state.getCalls).toBe(1);
    expect(state.putCalls).toEqual([]);
  });

  it("a GET failure is not memoized: the mirror seeds, the next call retries", async () => {
    localStorage.setItem(MIRROR_KEY, JSON.stringify({ stream: true }));
    const toggles = await load();
    expect(await toggles.loadStoredToggles()).toEqual({ stream: true });
    expect(document.documentElement.hasAttribute("data-scheme")).toBe(false);
    expect(toggles.currentSettings()).toBeNull();
    state.settings = { ...ROW };
    expect(await toggles.loadStoredToggles()).toEqual({ stream: false });
    expect(state.getCalls).toBe(2);
  });

  it("without identity nothing is read or written", async () => {
    state.me = null;
    state.settings = { ...ROW };
    const toggles = await load();
    expect(await toggles.loadStoredToggles()).toEqual(toggles.DEFAULT_TOGGLES);
    toggles.saveToggles({ stream: true });
    expect(state.getCalls).toBe(0);
    expect(localStorage.length).toBe(0);
  });
});

describe("a composer flip", () => {
  it("mirrors at once and PUTs the full row once, debounced", async () => {
    state.settings = { ...ROW };
    const toggles = await load();
    await toggles.loadStoredToggles();
    vi.useFakeTimers();
    toggles.saveToggles({ stream: false });
    toggles.saveToggles({ stream: true });
    expect(mirror()).toEqual({ stream: true });
    expect(state.putCalls).toEqual([]);
    await vi.advanceTimersByTimeAsync(499);
    expect(state.putCalls).toEqual([]);
    await vi.advanceTimersByTimeAsync(1);
    vi.useRealTimers();
    await until(() => state.putCalls.length === 1, "the debounced PUT");
    expect(state.putCalls[0]).toEqual({
      color_scheme: "slate",
      font: "mali",
      text_size: "l",
      default_streaming: true,
    });
    expect(await toggles.loadStoredToggles()).toEqual({ stream: true });
  });

  it("is in the row every consumer reads before its PUT lands, and a Settings save built on that row keeps it", async () => {
    /* The Settings page seeds from currentSettings()/loadSettings() and PUTs
     * the full row; a snapshot taken at boot would show the flip undone and
     * the next save would revert it on the server. */
    state.settings = { ...SHIPPED };
    const toggles = await load();
    await toggles.loadStoredToggles();
    vi.useFakeTimers();
    toggles.saveToggles({ stream: false });
    expect(state.putCalls).toEqual([]); // still inside the debounce window
    expect(toggles.currentSettings()?.default_streaming).toBe(false);
    expect((await toggles.loadSettings())?.default_streaming).toBe(false);
    expect(await toggles.loadStoredToggles()).toEqual({ stream: false });
    const saved = await toggles.saveSettings({
      ...toggles.currentSettings()!,
      color_scheme: "paper",
    });
    expect(saved).toEqual({ ...SHIPPED, color_scheme: "paper", default_streaming: false });
    expect(state.putCalls[0]).toEqual({
      ...SHIPPED,
      color_scheme: "paper",
      font: "system",
      text_size: "m",
      default_streaming: false,
    });
    /* The debounced flush that follows carries the same row, never a revert. */
    await vi.advanceTimersByTimeAsync(500);
    vi.useRealTimers();
    await new Promise((resolve) => setTimeout(resolve, 20));
    for (const put of state.putCalls) expect(put.default_streaming).toBe(false);
    expect(state.putOpts.every((opts) => opts.keepalive !== true)).toBe(true);
  });

  it("a flip still pending when the page hides is flushed at once, with keepalive", async () => {
    state.settings = { ...ROW };
    const toggles = await load();
    await toggles.loadStoredToggles();
    localStorage.setItem("bungalow.settingsReconciled.u1", "1"); // a reconciled browser
    vi.useFakeTimers();
    toggles.saveToggles({ ...toggles.settingsToToggles(ROW), stream: true });
    await vi.advanceTimersByTimeAsync(100); // inside the 500 ms window
    expect(state.putCalls).toEqual([]);
    window.dispatchEvent(new Event("pagehide"));
    vi.useRealTimers();
    await until(() => state.putCalls.length === 1, "the unload flush");
    expect(state.putCalls[0]).toEqual({ ...ROW, default_streaming: true });
    expect(state.putOpts[0]).toEqual({ keepalive: true });
    /* The debounce timer was cancelled: no second PUT follows. */
    await new Promise((resolve) => setTimeout(resolve, 600));
    expect(state.putCalls).toHaveLength(1);

    /* visibilitychange → hidden is the other last moment. */
    vi.useFakeTimers();
    toggles.saveToggles({ ...toggles.settingsToToggles(ROW), stream: true });
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "hidden" });
    document.dispatchEvent(new Event("visibilitychange"));
    delete (document as { visibilityState?: unknown }).visibilityState;
    vi.useRealTimers();
    await until(() => state.putCalls.length === 2, "the second unload flush");
    expect(state.putCalls[1]).toEqual({
      ...ROW,
      default_streaming: true,
    });
    expect(state.putOpts[1]).toEqual({ keepalive: true });
    /* Nothing pending: the events are no-ops. */
    window.dispatchEvent(new Event("pagehide"));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(state.putCalls).toHaveLength(2);
  });

  it("while the server is unreachable the flip waits in the mirror; a later flip carries it", async () => {
    const toggles = await load();
    await toggles.loadStoredToggles();
    vi.useFakeTimers();
    toggles.saveToggles({ stream: true });
    await vi.advanceTimersByTimeAsync(500);
    vi.useRealTimers();
    /* The flush retried the GET (2 calls), which failed: no blind PUT. */
    await until(() => state.getCalls === 2, "the flush's GET retry");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(state.putCalls).toEqual([]);
    expect(mirror()).toEqual({ stream: true });

    state.settings = { ...ROW };
    vi.useFakeTimers();
    toggles.saveToggles({ stream: true });
    await vi.advanceTimersByTimeAsync(500);
    vi.useRealTimers();
    await until(() => state.putCalls.length === 1, "the PUT once the GET succeeds");
    expect(state.putCalls[0]).toEqual({
      color_scheme: "slate",
      font: "mali",
      text_size: "l",
      default_streaming: true,
    });
  });
});

describe("pre-M3 mirror promotion", () => {
  it("a mirror that differs from the shipped defaults seeds a server still at the defaults, once", async () => {
    localStorage.setItem(MIRROR_KEY, JSON.stringify({ stream: false }));
    state.settings = { ...SHIPPED };
    let toggles = await load();
    expect(await toggles.loadStoredToggles()).toEqual({ stream: false });
    expect(state.putCalls).toEqual([{ ...SHIPPED, default_streaming: false }]);
    expect(localStorage.getItem("bungalow.settingsReconciled.u1")).toBe("1");

    /* A later load in the same browser: the server is authoritative even
     * if it reports the defaults again. */
    state.settings = { ...SHIPPED };
    state.putCalls = [];
    toggles = await load();
    expect(await toggles.loadStoredToggles()).toEqual(toggles.DEFAULT_TOGGLES);
    expect(state.putCalls).toEqual([]);
  });

  it("control: a server row that is not the shipped defaults wins over the mirror", async () => {
    localStorage.setItem(MIRROR_KEY, JSON.stringify({ stream: true }));
    state.settings = { ...ROW }; // streaming OFF on the server: not the shipped default
    const toggles = await load();
    expect(await toggles.loadStoredToggles()).toEqual({ stream: false });
    expect(state.putCalls).toEqual([]);
    expect(mirror()).toEqual({ stream: false });
  });

  it("a failed promotion PUT keeps the choice in effect and the mirror intact for a retry", async () => {
    const mirrored = { stream: false };
    localStorage.setItem(MIRROR_KEY, JSON.stringify(mirrored));
    state.settings = { ...SHIPPED };
    state.putFails = true;
    let toggles = await load();
    expect(await toggles.loadStoredToggles()).toEqual(mirrored);
    expect(state.putCalls.length).toBe(1);
    expect(localStorage.getItem("bungalow.settingsReconciled.u1")).toBeNull();
    expect(mirror()).toEqual(mirrored);
    /* A composer flip now carries the choice; the server accepts. */
    state.putFails = false;
    vi.useFakeTimers();
    toggles.saveToggles({ ...mirrored });
    await vi.advanceTimersByTimeAsync(500);
    vi.useRealTimers();
    await until(() => state.putCalls.length === 2, "the flip's PUT");
    expect(state.putCalls[1]).toEqual({
      ...SHIPPED,
      default_streaming: false,
    });
    /* The next load promotes the mirror (the server is at the defaults again
     * in this scripted case) and sets the marker. */
    state.settings = { ...SHIPPED };
    state.putCalls = [];
    toggles = await load();
    expect(await toggles.loadStoredToggles()).toEqual({ ...mirrored });
    expect(state.putCalls.length).toBe(1);
    expect(localStorage.getItem("bungalow.settingsReconciled.u1")).toBe("1");
  });
});

describe("a row from an older server (M8.5)", () => {
  it("fills a missing font/text_size with the defaults and applies them", async () => {
    state.settings = { color_scheme: "slate", default_streaming: true } as UserSettings;
    document.documentElement.dataset.font = "mali";
    document.documentElement.dataset.size = "xl";
    const toggles = await load();
    const row = await toggles.loadSettings();
    expect(row).toEqual({
      color_scheme: "slate",
      font: "system",
      text_size: "m",
      default_streaming: true,
    });
    expect(document.documentElement.hasAttribute("data-font")).toBe(false);
    expect(document.documentElement.hasAttribute("data-size")).toBe(false);
    expect(document.documentElement.dataset.scheme).toBe("slate");
  });
});

describe("a pre-M3.5 mirror (M3.5: reasoning is no longer a toggle)", () => {
  it("its reasoning field is ignored on read and dropped by the next write", async () => {
    localStorage.setItem(
      MIRROR_KEY,
      JSON.stringify({ reasoning: true, stream: false }),
    );
    const toggles = await load();
    /* Server unreachable: the mirror seeds — minus the field, on both tiers. */
    expect(await toggles.loadStoredToggles()).toEqual({ stream: false });
    expect(toggles.loadToggles()).toEqual({ stream: false });
    expect(state.putCalls).toEqual([]);
    /* A flip rewrites the mirror without it. */
    vi.useFakeTimers();
    toggles.saveToggles({ stream: false });
    vi.useRealTimers();
    expect(mirror()).toEqual({ stream: false });
  });

  it("a mirror that differs from the shipped defaults only by `reasoning` promotes nothing", async () => {
    /* Pre-M3.5 a "Reasoning on" preference lived here. The field no longer
     * exists server-side (a PUT carrying it would be a 422), so the mirror
     * counts as the defaults: no promotion, the marker set, the mirror
     * rewritten clean. */
    localStorage.setItem(
      MIRROR_KEY,
      JSON.stringify({ reasoning: true, stream: true }),
    );
    state.settings = { ...SHIPPED };
    const toggles = await load();
    expect(await toggles.loadStoredToggles()).toEqual(toggles.DEFAULT_TOGGLES);
    expect(state.putCalls).toEqual([]);
    expect(mirror()).toEqual({ stream: true });
    expect(localStorage.getItem("bungalow.settingsReconciled.u1")).toBe("1");
  });

  it("no PUT carries default_reasoning", async () => {
    state.settings = { ...ROW };
    const toggles = await load();
    await toggles.loadStoredToggles();
    await toggles.saveSettings({ ...ROW, color_scheme: "paper" });
    vi.useFakeTimers();
    toggles.saveToggles({ stream: true });
    await vi.advanceTimersByTimeAsync(500);
    vi.useRealTimers();
    await until(() => state.putCalls.length === 2, "the flip's PUT");
    for (const put of state.putCalls) {
      expect(Object.keys(put).sort()).toEqual([
        "color_scheme",
        "default_streaming",
        "font",
        "text_size",
      ]);
    }
  });
});

describe("composer_prefs mapping", () => {
  it("togglesToPrefs carries reasoning_level only when passed (null included); prefsToToggles reads the booleans alone", async () => {
    const toggles = await load();
    expect(toggles.togglesToPrefs({ stream: false })).toEqual({
      streaming: false,
    });
    expect(toggles.togglesToPrefs({ stream: true }, "high")).toEqual({
      reasoning_level: "high",
      streaming: true,
    });
    /* null is a value on the wire ("the row's default"), not an omission. */
    expect(toggles.togglesToPrefs({ stream: true }, null)).toEqual({
      reasoning_level: null,
      streaming: true,
    });
    const seed = { stream: true };
    expect(
      toggles.prefsToToggles({ reasoning_level: "low", streaming: false }, seed),
    ).toEqual({ stream: false });
    /* A pre-M3.5 stored object (a `reasoning` boolean, no long_response)
     * degrades per field to the seed and never throws. */
    expect(
      toggles.prefsToToggles({ reasoning: true, streaming: false } as unknown as ComposerPrefs, seed),
    ).toEqual({ stream: false });
    expect(toggles.prefsToToggles(null, seed)).toEqual(seed);
    expect(toggles.prefsToToggles(undefined, seed)).toEqual(seed);
  });
});

describe("saveSettings", () => {
  it("applies the scheme at once, PUTs, and a boot GET landing later does not revert it", async () => {
    let release = () => {};
    state.gate = new Promise<void>((resolve) => (release = resolve));
    state.settings = { ...ROW };
    const toggles = await load();
    const boot = toggles.loadSettings();
    await until(() => state.getCalls === 1, "the boot GET to start");
    const saved = toggles.saveSettings({ ...ROW, color_scheme: "paper" });
    await until(() => document.documentElement.dataset.scheme === "paper", "the scheme to apply");
    expect(localStorage.getItem("bungalow.scheme")).toBe("paper");
    expect((await saved).color_scheme).toBe("paper");
    expect(state.putCalls).toEqual([{ ...ROW, color_scheme: "paper" }]);
    release();
    expect((await boot)?.color_scheme).toBe("paper");
    expect(document.documentElement.dataset.scheme).toBe("paper");
    expect(toggles.currentSettings()?.color_scheme).toBe("paper");
  });

  it("rejects on a failed PUT and keeps the intent for the next one", async () => {
    state.settings = { ...ROW };
    const toggles = await load();
    await toggles.loadSettings();
    state.putFails = true;
    await expect(
      toggles.saveSettings({ ...ROW, default_streaming: true }),
    ).rejects.toBeInstanceOf(Error);
    /* The intent stays in effect locally for the retry that follows. */
    expect(toggles.currentSettings()?.default_streaming).toBe(true);
    state.putFails = false;
    const saved = await toggles.saveSettings({
      ...ROW,
      color_scheme: "paper",
    });
    expect(saved).toEqual({ ...ROW, color_scheme: "paper" });
    expect(state.putCalls.length).toBe(2);
  });
});
