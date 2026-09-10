/* The viewed-runs record: per browser, uid-scoped, keyed on the
 * result's ran_at so a new run is unseen without anyone clearing anything,
 * and tolerant of storage that is missing or holds junk. */
import { beforeEach, describe, expect, it } from "vitest";
import { markRunViewed, RUN_VIEWS_KEY, runViewed } from "./runViews";

describe("runViews", () => {
  beforeEach(() => localStorage.clear());

  it("nothing is viewed until marked; marking is exact on ran_at", () => {
    expect(runViewed("u1", "e1", "wizard", "m", "t1")).toBe(false);
    markRunViewed("u1", "e1", "wizard", "m", "t1");
    expect(runViewed("u1", "e1", "wizard", "m", "t1")).toBe(true);
    /* A later run of the same model is unseen again. */
    expect(runViewed("u1", "e1", "wizard", "m", "t2")).toBe(false);
    /* Marking the later one replaces the entry — one per (endpoint, kind, model). */
    markRunViewed("u1", "e1", "wizard", "m", "t2");
    expect(runViewed("u1", "e1", "wizard", "m", "t1")).toBe(false);
    expect(Object.keys(JSON.parse(localStorage.getItem(`${RUN_VIEWS_KEY}.u1`)!))).toHaveLength(1);
  });

  it("is scoped by uid, endpoint, kind and model", () => {
    markRunViewed("u1", "e1", "wizard", "m", "t1");
    expect(runViewed("u2", "e1", "wizard", "m", "t1")).toBe(false);
    expect(runViewed("u1", "e2", "wizard", "m", "t1")).toBe(false);
    expect(runViewed("u1", "e1", "probe", "m", "t1")).toBe(false);
    expect(runViewed("u1", "e1", "wizard", "n", "t1")).toBe(false);
    /* The key is uid-scoped like every other bungalow.* key (D5). */
    expect(localStorage.getItem(RUN_VIEWS_KEY)).toBeNull();
    expect(localStorage.getItem(`${RUN_VIEWS_KEY}.u1`)).not.toBeNull();
  });

  it("junk in storage reads as nothing viewed and is replaced on the next mark", () => {
    localStorage.setItem(`${RUN_VIEWS_KEY}.u1`, "not json");
    expect(runViewed("u1", "e1", "wizard", "m", "t1")).toBe(false);
    localStorage.setItem(`${RUN_VIEWS_KEY}.u1`, JSON.stringify(["t1"]));
    expect(runViewed("u1", "e1", "wizard", "m", "t1")).toBe(false);
    localStorage.setItem(`${RUN_VIEWS_KEY}.u1`, JSON.stringify({ "e1 wizard m": 5 }));
    expect(runViewed("u1", "e1", "wizard", "m", "t1")).toBe(false);
    markRunViewed("u1", "e1", "wizard", "m", "t1");
    expect(JSON.parse(localStorage.getItem(`${RUN_VIEWS_KEY}.u1`)!)).toEqual({ "e1 wizard m": "t1" });
  });
});
