/* The activity bar, from the feed's store, against scripted routes.
 *
 * Pinned here: nothing shows while the project has nothing automatic to
 * say; who is answering whom (both linked), "reply 3 of 10", the time so
 * far (never voiced), the queue and why, the questions that need the user
 * (a link to the project page); the project-wide Stop behind a native
 * confirm naming what it does, and nothing sent on Cancel; a banner per
 * pause — Allow N more / Let them continue with N more / Leave paused, one
 * Resume for everything a restart paused, Resume after the project's Stop —
 * each calling its route and updating the bar at once from its answer;
 * Leave paused keeps "N paused · Show"; a refusal that the state already
 * moved (409) applies nothing, re-reads the feed and says so, any other
 * failure is said; buttons in use do nothing; keyboard focus never falls to
 * the page (Stop hands it to Resume, Show to the first banner back, an
 * action that took the bar away to the shell); the first run says it keeps
 * going if the page is closed, once. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import { ApiError, type Conversation, type FeedEvent } from "./api";

const state = vi.hoisted(() => ({
  calls: [] as string[],
  failure: null as Error | null,
  hold: null as Promise<void> | null,
  hint: null as string | null,
  written: [] as Array<[string, string | null]>,
  refreshes: 0,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  const call = (name: string, answer: unknown) => async () => {
    state.calls.push(name);
    if (state.hold !== null) await state.hold;
    if (state.failure !== null) throw state.failure;
    return answer;
  };
  /* What the routes answer: a run as the feed's `paused` lists it. */
  const run = (chain: string, fields: Record<string, unknown>) => ({
    chain,
    reason: "budget",
    first_words: "Plan the garden",
    used: 10,
    budget: 10,
    changes: 0,
    changes_allowed: 32,
    seconds: 0,
    hidden: false,
    more: 10,
    ...fields,
  });
  return {
    ...actual,
    api: {
      ...actual.api,
      projects: {
        ...actual.api.projects,
        automatic: {
          stop: (id: string) => call(`stop ${id}`, { auto_paused: "stopped", stopped: ["g1"] })(),
          resume: (id: string) => call(`resume ${id}`, { auto_paused: null, resumed: [] })(),
        },
        chains: {
          allow: (id: string, chain: string) => call(`allow ${id} ${chain}`, run(chain, { reason: null, budget: 20 }))(),
          resume: (id: string, chain: string) => call(`resume ${id} ${chain}`, run(chain, { reason: null }))(),
          hide: (id: string, chain: string) => call(`hide ${id} ${chain}`, run(chain, { hidden: true }))(),
        },
      },
    },
  };
});

vi.mock("./projectFeed.svelte", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./projectFeed.svelte")>();
  return {
    ...actual,
    refreshFeed: () => {
      state.refreshes += 1;
    },
  };
});

vi.mock("./toggles", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./toggles")>();
  return {
    ...actual,
    readScopedItem: async () => state.hint,
    writeScopedItem: async (key: string, value: string | null) => {
      state.written.push([key, value]);
    },
  };
});

import ActivityBar from "./ActivityBar.svelte";
import { activity, clearActivity, deliverFeedEvent } from "./projectFeed.svelte";
import type { Route } from "./router";

const CHATS = [
  { id: "c1", title: "Researcher", project_number: 1 },
  { id: "c2", title: "Planner", project_number: 2 },
] as Conversation[];

function snapshot(project: Record<string, unknown>): FeedEvent {
  return {
    type: "snapshot",
    projects: {
      p1: { running: null, queued: 0, cause: null, paused: [], auto_paused: null, needs_you: 0, ...project },
    },
    chats: {},
  } as unknown as FeedEvent;
}

const RUNNING = {
  chat: "c1",
  title: "Researcher",
  generation_id: "g1",
  for: { id: "c2", number: 2, title: "Planner", kind: "answering" },
  work: "answering",
  reply: { n: 3, of: 10 },
  since: new Date(Date.now() - 4 * 60_000 - 5_000).toISOString(),
};

function budgetPause(overrides: Record<string, unknown> = {}) {
  return { chain: "k1", reason: "budget", first_words: "Plan the garden", used: 10, budget: 10, more: 10, hidden: false, ...overrides };
}

function focused(): string {
  const active = document.activeElement;
  if (active === null || active === document.body) return "body";
  return text(active) || active.className;
}

async function until(cond: () => boolean, what: string, timeoutMs = 2000): Promise<void> {
  for (let i = 0; i < timeoutMs / 5; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

function text(node: Element | null | undefined): string {
  return node?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

function bar(): HTMLElement | null {
  return document.querySelector<HTMLElement>(".activity-bar");
}

function button(label: string): HTMLButtonElement | null {
  return [...document.querySelectorAll<HTMLButtonElement>(".activity-bar button")].find((el) => text(el) === label) ?? null;
}

let component: Record<string, unknown> | null = null;
let routes: Route[] = [];
let asked: string[] = [];
let answer = true;
let lost = 0;
const realConfirm = globalThis.confirm;

function mountBar(props: Record<string, unknown> = {}): void {
  component = mount(ActivityBar, {
    target: document.body,
    props: {
      projectId: "p1",
      projectName: "Garden",
      chats: CHATS,
      onnavigate: (route: Route) => routes.push(route),
      onfocuslost: () => (lost += 1),
      ...props,
    },
  });
  flushSync();
}

beforeEach(() => {
  document.body.innerHTML = "";
  state.calls = [];
  state.failure = null;
  state.hold = null;
  state.hint = "1";
  state.written = [];
  state.refreshes = 0;
  routes = [];
  asked = [];
  answer = true;
  lost = 0;
  clearActivity();
  globalThis.confirm = (question?: string) => {
    asked.push(question ?? "");
    return answer;
  };
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  clearActivity();
  globalThis.confirm = realConfirm;
});

describe("the activity bar", () => {
  it("nothing shows while the project has nothing automatic to say", () => {
    mountBar();
    expect(bar()).toBeNull();
    deliverFeedEvent(snapshot({}));
    flushSync();
    expect(bar()).toBeNull();
    /* Another project's work is not this one's, even when it is all there is. */
    deliverFeedEvent({ type: "snapshot", projects: {}, chats: {} } as unknown as FeedEvent);
    deliverFeedEvent({ type: "queue", project: "p9", queued: 2, cause: "server" });
    flushSync();
    expect(activity.projects.p9?.queued).toBe(2);
    expect(bar()).toBeNull();
  });

  it("who is answering whom, both linked; reply 3 of 10; the time so far, never voiced; the queue", () => {
    mountBar();
    deliverFeedEvent(snapshot({ running: RUNNING, queued: 2, cause: "project" }));
    flushSync();
    const line = document.querySelector(".activity-line")!;
    expect(text(line)).toBe("Researcher is answering Planner · reply 3 of 10 · 4 min so far · 2 queued Stop automatic replies");
    const links = [...line.querySelectorAll<HTMLAnchorElement>("a.activity-chat")];
    expect(links.map((link) => [text(link), link.getAttribute("href")])).toEqual([
      ["Researcher", "/c/c1"],
      ["Planner", "/c/c2"],
    ]);
    links[1].dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(routes).toEqual([{ kind: "chat", id: "c2" }]);
    const elapsed = [...line.querySelectorAll(".activity-meta")].find((el) => text(el).includes("so far"))!;
    expect(elapsed.getAttribute("aria-hidden")).toBe("true");
    /* Transitions are voiced by the shell's region, which outlives the bar:
     * the bar's own holds only what an action found, and is there empty
     * before it says anything. */
    const status = document.querySelector('.activity-bar .sr-only[role="status"]')!;
    expect(status).not.toBeNull();
    expect(text(status)).toBe("");
    expect(line.querySelector(".spinner")?.getAttribute("aria-hidden")).toBe("true");
  });

  it("reading an answer, and waiting with nothing running (why it waits)", () => {
    mountBar();
    deliverFeedEvent(snapshot({ running: { ...RUNNING, for: { ...RUNNING.for, kind: "continuing" } } }));
    flushSync();
    expect(text(document.querySelector(".activity-who"))).toBe("Researcher is reading Planner's answer");
    deliverFeedEvent(snapshot({ queued: 1, cause: "server" }));
    flushSync();
    expect(text(document.querySelector(".activity-line"))).toBe(
      "1 waiting for another automatic reply elsewhere on this server Stop automatic replies",
    );
  });

  it("held by the server's setting: why, with nothing running; with the reply that was running, only queued", () => {
    mountBar();
    deliverFeedEvent(snapshot({ queued: 2, cause: "held" }));
    flushSync();
    expect(text(document.querySelector(".activity-line"))).toBe(
      "2 waiting: automatic replies are on hold on this server Stop automatic replies",
    );
    deliverFeedEvent(snapshot({ running: RUNNING, queued: 2, cause: "held" }));
    flushSync();
    expect(text(document.querySelector(".activity-line"))).toBe(
      "Researcher is answering Planner · reply 3 of 10 · 4 min so far · 2 queued Stop automatic replies",
    );
  });

  it("questions that need the user link to the project page", () => {
    mountBar();
    deliverFeedEvent(snapshot({ needs_you: 2 }));
    flushSync();
    const link = document.querySelector<HTMLAnchorElement>("a.activity-needs")!;
    expect(text(link)).toBe("2 need you");
    expect(link.getAttribute("href")).toBe("/p/p1");
    link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(routes).toEqual([{ kind: "project", id: "p1" }]);
    /* Nothing runs or waits: nothing to stop. */
    expect(button("Stop automatic replies")).toBeNull();
  });

  it("the project-wide Stop asks first, naming what it does; Cancel sends nothing", async () => {
    mountBar();
    deliverFeedEvent(snapshot({ running: RUNNING, queued: 2, cause: "project" }));
    flushSync();
    answer = false;
    button("Stop automatic replies")!.click();
    expect(asked).toEqual([
      "Stop automatic replies in “Garden”? Researcher's answer in progress is discarded; Planner is told Researcher couldn't answer, and the question stays in Researcher for you to answer. Nothing else starts here until you Resume. Your own messages aren't affected.",
    ]);
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(state.calls).toEqual([]);
    answer = true;
    button("Stop automatic replies")!.click();
    await until(() => state.calls.length === 1, "the stop");
    expect(state.calls).toEqual(["stop p1"]);
    await until(() => activity.projects.p1?.auto_paused === "stopped", "the bar updated");
    flushSync();
    expect(text(document.querySelector(".activity-banner"))).toBe(
      "Automatic replies are stopped in this project. Your own messages aren't affected. Resume",
    );
    expect(button("Stop automatic replies")).toBeNull();
  });

  it("Stop in use does nothing a second time", async () => {
    let release: () => void = () => {};
    state.hold = new Promise((resolve) => (release = resolve));
    mountBar();
    deliverFeedEvent(snapshot({ running: RUNNING }));
    flushSync();
    button("Stop automatic replies")!.click();
    await until(() => state.calls.length === 1, "the stop");
    flushSync();
    const busy = button("Stopping…")!;
    expect(busy.getAttribute("aria-disabled")).toBe("true");
    busy.click();
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(state.calls).toHaveLength(1);
    expect(asked).toHaveLength(1);
    release();
    await until(() => activity.projects.p1?.auto_paused === "stopped", "stopped");
  });

  it("after the project's Stop: Resume", async () => {
    mountBar();
    deliverFeedEvent(snapshot({ auto_paused: "stopped", queued: 0 }));
    flushSync();
    button("Resume")!.click();
    await until(() => state.calls.length === 1, "the resume");
    expect(state.calls).toEqual(["resume p1"]);
    await until(() => bar() === null, "the bar gone");
  });

  it("a run that used its replies: Allow 10 more lets it continue", async () => {
    mountBar();
    deliverFeedEvent(snapshot({ paused: [budgetPause({ seconds: 725, changes: 14 })] }));
    flushSync();
    expect(text(document.querySelector(".activity-banner-text"))).toBe(
      "Automatic replies paused — the replies that followed “Plan the garden” have run 10 times (about 12 minutes of model time, 14 file changes).",
    );
    button("Allow 10 more")!.click();
    await until(() => state.calls.length === 1, "the allow");
    expect(state.calls).toEqual(["allow p1 k1"]);
    await until(() => bar() === null, "the banner gone");
  });

  it("a run that used its file changes: Let them continue with 32 more", async () => {
    mountBar();
    deliverFeedEvent(
      snapshot({ paused: [budgetPause({ reason: "changes", more: 32, changes: 32, changes_allowed: 32 })] }),
    );
    flushSync();
    expect(text(document.querySelector(".activity-banner-text"))).toBe(
      "Automatic replies paused — the replies that followed “Plan the garden” have used their 32 file changes.",
    );
    button("Let them continue with 32 more")!.click();
    await until(() => state.calls.length === 1, "the allow");
    expect(state.calls).toEqual(["allow p1 k1"]);
  });

  it("Leave paused hides the banner, and N paused · Show brings it back", async () => {
    mountBar();
    deliverFeedEvent(snapshot({ paused: [budgetPause()] }));
    flushSync();
    button("Leave paused")!.click();
    await until(() => state.calls.length === 1, "the hide");
    expect(state.calls).toEqual(["hide p1 k1"]);
    await until(() => document.querySelector(".activity-banner") === null, "the banner hidden");
    flushSync();
    const show = button("1 paused · Show")!;
    expect(show).not.toBeNull();
    show.click();
    flushSync();
    expect(text(document.querySelector(".activity-banner-text"))).toMatch(/have run 10 times\.$/);
    /* Already left paused: only the way on is offered. */
    expect(button("Allow 10 more")).not.toBeNull();
    expect(button("Leave paused")).toBeNull();
    /* Hidden on another device: the same. */
    unmount(component!);
    component = null;
    clearActivity();
    mountBar();
    deliverFeedEvent(snapshot({ paused: [budgetPause({ hidden: true })] }));
    flushSync();
    expect(document.querySelector(".activity-banner")).toBeNull();
    expect(button("1 paused · Show")).not.toBeNull();
  });

  it("everything a restart (or the key leaving) paused shares one banner and one Resume", async () => {
    mountBar();
    deliverFeedEvent(
      snapshot({
        paused: [
          budgetPause({ chain: "k1", reason: "restart" }),
          budgetPause({ chain: "k2", reason: "restart" }),
          budgetPause({ chain: "k3", reason: "mode_off" }),
          budgetPause({ chain: "k4", reason: "key", first_words: "" }),
          budgetPause({ chain: "k5", reason: "key", first_words: "" }),
        ],
      }),
    );
    flushSync();
    expect([...document.querySelectorAll(".activity-banner-text")].map(text)).toEqual([
      "Automatic replies paused by a restart.",
      "Automatic replies paused while Project Mode was off.",
      "Automatic replies paused — the project's key is no longer on the server. Resume to continue (for up to 30 minutes).",
    ]);
    button("Resume")!.click();
    await until(() => state.calls.length === 2, "both resumed");
    expect(state.calls.sort()).toEqual(["resume p1 k1", "resume p1 k2"]);
    await until(() => document.querySelectorAll(".activity-banner").length === 2, "two banners left");
  });

  it("a failure is said; a refusal that the state already moved (409) applies nothing, re-reads the feed, and says so", async () => {
    mountBar();
    deliverFeedEvent(snapshot({ paused: [budgetPause()] }));
    flushSync();
    state.failure = new ApiError(500, { error: "internal" });
    button("Allow 10 more")!.click();
    await until(() => document.querySelector(".activity-error") !== null, "the error");
    expect(text(document.querySelector('.activity-error[role="alert"]'))).toBe("Couldn't let them continue; try again.");
    expect(document.querySelector(".activity-banner")).not.toBeNull();
    expect(state.refreshes).toBe(0);
    state.failure = new ApiError(409, { error: "not_paused", paused: "changes" });
    button("Allow 10 more")!.click();
    await until(() => state.refreshes === 1, "the feed read afresh");
    flushSync();
    /* Not taken as done: the banner stays until the feed says otherwise. */
    expect(activity.projects.p1?.paused.map((chain) => chain.chain)).toEqual(["k1"]);
    expect(document.querySelector(".activity-banner")).not.toBeNull();
    expect(document.querySelector(".activity-error")).toBeNull();
    const said = "That had already changed — showing it as it is now.";
    expect(text(document.querySelector('.activity-bar .sr-only[role="status"]'))).toBe(said);
    expect(text(document.querySelector(".activity-note"))).toBe(said);
  });

  it("Leave paused refused (409: resumed on another device meanwhile) makes up no pause", async () => {
    mountBar();
    deliverFeedEvent(snapshot({ paused: [budgetPause()], needs_you: 1 }));
    flushSync();
    let release: () => void = () => {};
    state.hold = new Promise((resolve) => (release = resolve));
    button("Leave paused")!.click();
    await until(() => state.calls.length === 1, "the hide");
    /* Another device pressed Allow: the feed says nothing is paused. */
    deliverFeedEvent({ type: "project", project: "p1", auto_paused: null, paused: [], needs_you: 1 });
    state.failure = new ApiError(409, { error: "not_paused", paused: null });
    release();
    await until(() => state.refreshes === 1, "the feed read afresh");
    flushSync();
    expect(activity.projects.p1.paused).toEqual([]);
    expect(button("1 paused · Show")).toBeNull();
    expect(document.querySelector(".activity-banner")).toBeNull();
  });

  it("a Stop, then Resume: focus goes from Stop to the banner's Resume, never to the page", async () => {
    mountBar();
    deliverFeedEvent(snapshot({ running: RUNNING, queued: 1, cause: "project" }));
    flushSync();
    const stop = button("Stop automatic replies")!;
    stop.focus();
    stop.click();
    await until(() => activity.projects.p1?.auto_paused === "stopped", "stopped");
    await until(() => focused() !== "body" && focused() !== "Stop automatic replies", "focus moved");
    expect(document.activeElement).toBe(button("Resume"));
  });

  it("an action that took the whole bar away hands focus to the shell", async () => {
    mountBar();
    deliverFeedEvent(snapshot({ auto_paused: "stopped" }));
    flushSync();
    const resume = button("Resume")!;
    resume.focus();
    resume.click();
    await until(() => bar() === null, "the bar gone");
    await until(() => lost === 1, "the shell told");
    /* Allow on the only pause: the same. */
    lost = 0;
    deliverFeedEvent(snapshot({ paused: [budgetPause()] }));
    flushSync();
    button("Allow 10 more")!.focus();
    button("Allow 10 more")!.click();
    await until(() => bar() === null, "the bar gone");
    await until(() => lost === 1, "the shell told");
  });

  it("a banner that went while the bar stays keeps focus in the bar; Show hands it to the first banner back", async () => {
    mountBar();
    deliverFeedEvent(snapshot({ paused: [budgetPause(), budgetPause({ chain: "k2", reason: "changes", more: 32 })], queued: 1 }));
    flushSync();
    const leave = document.querySelector<HTMLButtonElement>('[data-banner="k1"] .activity-leave')!;
    leave.focus();
    leave.click();
    await until(() => activity.projects.p1.paused[0].hidden === true, "hidden");
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(document.activeElement).toBe(bar());
    expect(lost).toBe(0);
    const show = button("1 paused · Show")!;
    show.focus();
    show.click();
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(document.activeElement).toBe(button("Allow 10 more"));
  });

  it("the first run says it keeps going if the page is closed, once per user", async () => {
    state.hint = null;
    mountBar();
    await new Promise((resolve) => setTimeout(resolve, 10));
    deliverFeedEvent(snapshot({ running: RUNNING }));
    await until(() => document.querySelector(".activity-hint") !== null, "the hint");
    expect(text(document.querySelector(".activity-hint"))).toBe("Keeps going if you close this page.");
    expect(state.written).toEqual([["bungalow.autoHint", "1"]]);
    unmount(component!);
    component = null;
    state.hint = "1";
    mountBar();
    await new Promise((resolve) => setTimeout(resolve, 10));
    flushSync();
    expect(document.querySelector(".activity-hint")).toBeNull();
  });
});
