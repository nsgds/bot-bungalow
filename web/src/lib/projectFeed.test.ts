/* The activity feed's store, against a scripted stream.
 *
 * Pinned here: the snapshot replaces what is shown, read in feed.py's own
 * names only (the design's other names are not read); each delta moves only
 * what it names (a reply starting and ending, whose it is and whom an
 * automatic one is for, a chat's marks whole, the queue, a project's pauses
 * and needs-you whole, files); what is new is the server's word, never
 * guessed from a turn's outcome, and never where the owner is looking; the
 * routes' answers about pauses apply at once; a deleted project goes; idle
 * entries go; the words the rows, the cards, the mode menu and the status
 * voice say. The connection: one stream, its snapshot first; a drop clears
 * what it showed and reconnects with backoff (reset once a connection
 * proves itself, never by a snapshot alone); a resync on a healthy
 * connection reconnects at once and keeps what is shown until the new
 * snapshot; Project Mode off and a server without the feed are never
 * retried; a return to the tab, or a refresh asked for, reconnects without
 * clearing; closing aborts and forgets. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type FeedEvent } from "./api";

const state = vi.hoisted(() => ({
  streams: [] as Array<{
    push: (item: unknown) => void;
    signal: AbortSignal | undefined;
    heard: (ping: boolean) => void;
  }>,
  filesChanged: [] as string[],
  refuse: null as Error | null,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    activityStream: (signal?: AbortSignal, heard: (ping: boolean) => void = () => {}) => {
      const queue: unknown[] = [];
      let wake: (() => void) | null = null;
      const push = (item: unknown) => {
        queue.push(item);
        wake?.();
      };
      signal?.addEventListener("abort", () => push(new DOMException("aborted", "AbortError")));
      state.streams.push({ push, signal, heard });
      const refuse = state.refuse;
      return (async function* () {
        if (refuse !== null) throw refuse;
        for (;;) {
          while (queue.length === 0) await new Promise<void>((resolve) => (wake = resolve));
          wake = null;
          const item = queue.shift();
          if (item === null) return;
          if (item instanceof Error || item instanceof DOMException) throw item;
          yield item as FeedEvent;
        }
      })();
    },
  };
});

vi.mock("./uploads.svelte", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./uploads.svelte")>();
  return { ...actual, filesChanged: (projectId: string) => state.filesChanged.push(projectId) };
});

import {
  activity,
  activityAnnouncement,
  applyChainAnswer,
  applyEvent,
  applyProjectAnswer,
  chatMark,
  clearActivity,
  deliverFeedEvent,
  feedOpen,
  forgetProject,
  holderText,
  keyHeldUntil,
  liveWaiting,
  markSeen,
  markWords,
  modeActivity,
  modeActivityText,
  normalizeSnapshot,
  onFeedEvent,
  projectLine,
  RECONNECT_MIN_MS,
  refreshFeed,
  setViewing,
  startFeed,
  stopFeed,
  viewing,
  waitCause,
} from "./projectFeed.svelte";

const PLANNER = { id: "c1", number: 1, title: "Planner" };
const RESEARCHER = { id: "c2", number: 2, title: "Researcher" };

function snapshot(extra: Record<string, unknown> = {}): FeedEvent {
  return { type: "snapshot", projects: {}, chats: {}, ...extra } as FeedEvent;
}

function started(chat: string, origin: "user" | "auto" = "auto", extra: Record<string, unknown> = {}): FeedEvent {
  return {
    type: "turn_started",
    project: "p1",
    chat,
    origin,
    for: origin === "auto" ? { ...PLANNER, kind: "answering" } : null,
    generation_id: `g-${chat}`,
    ...extra,
  } as FeedEvent;
}

function ended(chat: string, outcome = "done"): FeedEvent {
  return { type: "turn_ended", project: "p1", chat, outcome };
}

/* A chat's marks, whole, as the server re-reads them. */
function marks(chat: string, unread: boolean, requests = 0, answers = 0): FeedEvent {
  return { type: "chat", project: "p1", chat, unread, waiting_requests: requests, waiting_answers: answers };
}

function pauses(project: string, extra: Record<string, unknown> = {}): FeedEvent {
  return { type: "project", project, auto_paused: null, paused: [], needs_you: 0, ...extra } as FeedEvent;
}

const BUDGET = { chain: "k1", reason: "budget", first_words: "Plan it", used: 10, budget: 10, changes: 3, changes_allowed: 32, seconds: 600, hidden: false, more: 10 };

function setVisibility(value: "visible" | "hidden"): void {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => value });
  document.dispatchEvent(new Event("visibilitychange"));
}

async function flush(): Promise<void> {
  for (let i = 0; i < 30; i++) await Promise.resolve();
}

beforeEach(() => {
  state.streams = [];
  state.filesChanged = [];
  state.refuse = null;
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "visible" });
  viewing.visible = true;
  setViewing(null);
  clearActivity();
});

afterEach(() => {
  stopFeed();
  vi.useRealTimers();
});

describe("the snapshot", () => {
  it("reads every cause the feed sends, held among them; one it doesn't know is none", () => {
    expect(["project", "server", "held"].map(waitCause)).toEqual(["project", "server", "held"]);
    expect(["Held", "hold", "", null, undefined, 0].map(waitCause)).toEqual([null, null, null, null, null, null]);
    const next = normalizeSnapshot({
      projects: {
        p1: { running: null, queued: 3, cause: "held", paused: [], auto_paused: null, needs_you: 0 },
        p2: { running: null, queued: 1, cause: "on_hold", paused: [], auto_paused: null, needs_you: 0 },
      },
      chats: {},
    });
    expect(next.projects.p1).toMatchObject({ queued: 3, cause: "held" });
    expect(next.projects.p2).toMatchObject({ queued: 1, cause: null });
  });

  it("is read in the feed's names, every field made safe", () => {
    const next = normalizeSnapshot({
      projects: {
        p1: {
          running: {
            chat: "c2",
            title: "Researcher",
            generation_id: "g1",
            for: { ...PLANNER, kind: "answering" },
            work: "answering",
            reply: { n: 3, of: 10 },
            since: "2026-09-30T00:00:00Z",
          },
          queued: 2,
          cause: "project",
          auto_paused: null,
          paused: [BUDGET],
          needs_you: 1,
        },
        p2: { queued: -4, cause: "elsewhere", paused: "no", needs_you: "x" },
      },
      chats: {
        c2: {
          project: "p1",
          busy: "auto",
          generation_id: "g1",
          kind: "send",
          for: { ...PLANNER, kind: "continuing" },
          work: "continuing",
          since: "t",
          unread: false,
          waiting_requests: 1,
          waiting_answers: 2,
        },
        c3: { project: "p1", busy: "nobody", for: PLANNER, unread: true },
        c4: { project: null, busy: "user" },
      },
    });
    expect(next.projects.p1.running).toEqual({
      chat: "c2",
      title: "Researcher",
      generation_id: "g1",
      for: { ...PLANNER, kind: "answering" },
      used: 3,
      budget: 10,
      since: "2026-09-30T00:00:00Z",
    });
    expect(next.projects.p1.paused).toEqual([BUDGET]);
    expect(next.projects.p1.needs_you).toBe(1);
    expect(next.projects.p2).toEqual({ running: null, queued: 0, cause: null, paused: [], auto_paused: null, needs_you: 0, key_until: null });
    expect(next.chats.c2).toEqual({
      project: "p1",
      busy: "auto",
      kind: "send",
      generation_id: "g1",
      for: { ...PLANNER, kind: "continuing" },
      unread: false,
      waiting_requests: 1,
      waiting_answers: 2,
    });
    /* Only an automatic reply is for anyone. */
    expect(next.chats.c3).toMatchObject({ busy: null, for: null, unread: true });
    /* A Simple chat has no project. */
    expect(next.chats.c4).toMatchObject({ project: null, busy: "user" });
  });

  it("the kind of a busy chat's reply rides in `for`, or as `work` beside it", () => {
    const next = normalizeSnapshot({
      projects: {},
      chats: {
        c2: { project: "p1", busy: "auto", for: PLANNER, work: "continuing", unread: false },
        c3: { project: "p1", busy: "auto", for: { ...PLANNER, kind: "answering" }, work: null, unread: false },
      },
    });
    expect(next.chats.c2.for).toEqual({ ...PLANNER, kind: "continuing" });
    expect(next.chats.c3.for).toEqual({ ...PLANNER, kind: "answering" });
  });

  it("reads nothing under the design's other names: lists, nested chats, paused_chains, waiting_messages, used/budget, a chat as an object, a count as unread", () => {
    const next = normalizeSnapshot({
      projects: [{ project: "p9", queued: 1 }],
      chats: [{ id: "c9", project: "p1", unread: true }],
    } as unknown as Record<string, unknown>);
    expect(next).toEqual({ projects: {}, chats: {} });
    const old = normalizeSnapshot({
      projects: {
        p1: {
          running: { chat: { id: "c2", number: 2, title: "Researcher" }, for: PLANNER, used: 3, budget: 10, since: "t" },
          paused_chains: [BUDGET],
          chats: { c5: { busy: "auto" } },
        },
        p2: { running: { chat: "c2", for: PLANNER, used: 3, budget: 10, since: "t" } },
      },
      chats: { c2: { project: "p1", unread: 3, waiting_messages: 2 } },
    });
    expect(old.projects.p1).toEqual({ running: null, queued: 0, cause: null, paused: [], auto_paused: null, needs_you: 0, key_until: null });
    expect(old.projects.p2.running).toMatchObject({ chat: "c2", used: 0, budget: 0 });
    expect(old.chats.c5).toBeUndefined();
    expect(old.chats.c2).toMatchObject({ unread: false, waiting_answers: 0 });
  });

  it("replaces what was shown, whole, and marks the store ready", () => {
    applyEvent(snapshot({ chats: { c1: { project: "p1", unread: true } }, projects: { p1: { queued: 1 } } }));
    expect(activity.ready).toBe(true);
    applyEvent(snapshot({ chats: { c2: { project: "p1", busy: "user" } } }));
    expect(Object.keys(activity.chats)).toEqual(["c2"]);
    expect(activity.projects).toEqual({});
  });

  it("never marks the chat being looked at as new", () => {
    setViewing("c1");
    applyEvent(snapshot({ chats: { c1: { project: "p1", unread: true } } }));
    expect(activity.chats.c1).toBeUndefined();
    expect(chatMark("c1")).toBeNull();
  });
});

describe("the deltas", () => {
  beforeEach(() => applyEvent(snapshot()));

  it("an automatic reply starting: the chat is busy for its asker and the project runs it, named by its title", () => {
    applyEvent(started("c2", "auto", { title: "Researcher", work: "answering", reply: { n: 3, of: 10 }, since: "2026-09-30T01:00:00Z" }));
    expect(activity.chats.c2).toMatchObject({
      project: "p1",
      busy: "auto",
      generation_id: "g-c2",
      for: { title: "Planner", kind: "answering" },
    });
    expect(activity.projects.p1.running).toMatchObject({
      chat: "c2",
      title: "Researcher",
      used: 3,
      budget: 10,
      since: "2026-09-30T01:00:00Z",
    });
    expect(chatMark("c2")).toEqual({ busy: "auto", kind: null, for: { ...PLANNER, kind: "answering" }, unread: false });
  });

  it("turn_started with work and reply beside `for`; a Compact reads as compacting", () => {
    applyEvent(started("c2", "auto", { for: PLANNER, work: "continuing", reply: { n: 2, of: 10 }, since: "s" }));
    expect(activity.chats.c2.for).toEqual({ ...PLANNER, kind: "continuing" });
    expect(activity.projects.p1.running).toMatchObject({ used: 2, budget: 10, since: "s" });
    expect(markWords(chatMark("c2"))).toBe("reading an answer");
    applyEvent(started("c3", "user", { kind: "compaction" }));
    expect(markWords(chatMark("c3"))).toBe("compacting");
    applyEvent(ended("c3", "compacted"));
    expect(activity.chats.c3).toBeUndefined();
  });

  it("the user's reply starting (another device's send): busy, for nobody, and no project run", () => {
    applyEvent(started("c1", "user"));
    expect(activity.chats.c1).toMatchObject({ busy: "user", for: null });
    expect(activity.projects.p1).toBeUndefined();
  });

  it("what is new is the server's word (its chat event after the turn), never guessed from the outcome", () => {
    applyEvent(started("c2"));
    applyEvent(ended("c2"));
    /* A landing alone marks nothing: the server's re-read says. */
    expect(activity.chats.c2).toBeUndefined();
    expect(activity.projects.p1).toBeUndefined();
    applyEvent(marks("c2", true));
    expect(chatMark("c2")).toEqual({ busy: null, kind: null, for: null, unread: true });
    /* A turn that ended on something else (a kept end reads as done too) is
     * the server's to say either way. */
    applyEvent(started("c3"));
    applyEvent(ended("c3", "cancelled"));
    expect(activity.chats.c3).toBeUndefined();
  });

  it("a chat's marks whole: set as they come, never new where the owner is looking", () => {
    applyEvent(marks("c1", true, 1, 2));
    expect(activity.chats.c1).toMatchObject({ unread: true, waiting_requests: 1, waiting_answers: 2 });
    applyEvent(marks("c1", false));
    expect(activity.chats.c1).toBeUndefined();
    setViewing("c1");
    applyEvent(marks("c1", true, 0, 1));
    expect(activity.chats.c1).toMatchObject({ unread: false, waiting_answers: 1 });
    /* Open but hidden, it is new. */
    viewing.visible = false;
    applyEvent(marks("c1", true, 0, 1));
    expect(activity.chats.c1.unread).toBe(true);
    viewing.visible = true;
    expect(chatMark("c1")).toBeNull();
    markSeen("c1");
    expect(activity.chats.c1).toMatchObject({ unread: false, waiting_answers: 1 });
    /* Busy stays as the turn events left it. */
    applyEvent(started("c1"));
    applyEvent(marks("c1", false));
    expect(activity.chats.c1?.busy).toBe("auto");
  });

  it("the end of one chat's reply leaves another's run alone", () => {
    applyEvent(started("c2"));
    applyEvent(ended("c3"));
    expect(activity.projects.p1.running?.chat).toBe("c2");
  });

  it("the queue, and its cause only while something waits", () => {
    applyEvent({ type: "queue", project: "p1", queued: 2, cause: "server" });
    expect(activity.projects.p1).toMatchObject({ queued: 2, cause: "server" });
    applyEvent({ type: "queue", project: "p1", queued: 0, cause: "server" });
    expect(activity.projects.p1).toBeUndefined();
    /* Kept for its pause, the project waits on nothing: no cause. */
    applyEvent(pauses("p1", { auto_paused: "stopped" }));
    applyEvent({ type: "queue", project: "p1", queued: 0, cause: "server" });
    expect(activity.projects.p1).toMatchObject({ queued: 0, cause: null });
  });

  it("the queue held by the server's setting of 0, and back to a limit reached", () => {
    applyEvent({ type: "queue", project: "p1", queued: 2, cause: "held" });
    expect(activity.projects.p1).toMatchObject({ queued: 2, cause: "held" });
    applyEvent({ type: "queue", project: "p1", queued: 2, cause: "server" });
    expect(activity.projects.p1).toMatchObject({ queued: 2, cause: "server" });
    applyEvent({ type: "queue", project: "p1", queued: 2, cause: "paused" } as unknown as FeedEvent);
    expect(activity.projects.p1).toMatchObject({ queued: 2, cause: null });
  });

  it("a project's pauses and needs-you whole, with what Allow adds", () => {
    applyEvent(pauses("p1", { auto_paused: "stopped", paused: [BUDGET, { ...BUDGET, chain: "k2", reason: "restart", more: null }], needs_you: 2 }));
    expect(activity.projects.p1).toMatchObject({ auto_paused: "stopped", needs_you: 2 });
    const { more: _more, ...restart } = { ...BUDGET, chain: "k2", reason: "restart" };
    expect(activity.projects.p1.paused).toEqual([BUDGET, restart]);
    expect(projectLine("p1")).toBe("paused, needs you · 2 need you");
    applyEvent(pauses("p1"));
    expect(activity.projects.p1).toBeUndefined();
    /* The design's name for the list is not the feed's. */
    applyEvent({ type: "project", project: "p1", auto_paused: null, paused_chains: [BUDGET], needs_you: 0 } as unknown as FeedEvent);
    expect(activity.projects.p1).toBeUndefined();
  });

  it("an encrypted project's key on the server keeps its entry, and its time reads as a local time", () => {
    const until = new Date();
    until.setHours(14, 32, 0, 0);
    applyEvent(pauses("p1", { key_until: until.toISOString() }));
    expect(activity.projects.p1.key_until).toBe(until.toISOString());
    expect(keyHeldUntil("p1")).toBe(until.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }));
    expect(keyHeldUntil("p2")).toBeNull();
    applyEvent(pauses("p1", { key_until: "not a time" }));
    expect(keyHeldUntil("p1")).toBeNull();
    applyEvent(pauses("p1", { key_until: null }));
    expect(activity.projects.p1).toBeUndefined();
    const next = normalizeSnapshot({ projects: { p3: { key_until: until.toISOString() } }, chats: {} });
    expect(next.projects.p3.key_until).toBe(until.toISOString());
  });

  it("needs-you comes only with the project's pauses, never from other events", () => {
    applyEvent({ type: "queue", project: "p1", queued: 1, cause: null, needs_you: 2 } as FeedEvent);
    expect(activity.projects.p1.needs_you).toBe(0);
    applyEvent({ ...(started("c2") as object), needs_you: 3 } as unknown as FeedEvent);
    expect(activity.projects.p1.needs_you).toBe(0);
    applyEvent(pauses("p1", { needs_you: 1 }));
    expect(activity.projects.p1.needs_you).toBe(1);
  });

  it("the design's other events are not the feed's: mail, paused, resumed move nothing", () => {
    applyEvent({ type: "mail", project: "p1", chat: "c1", waiting_requests: 1, waiting_messages: 1 } as unknown as FeedEvent);
    applyEvent({ type: "paused", project: "p1", reason: "stopped" } as unknown as FeedEvent);
    applyEvent({ type: "paused", project: "p1", chain: "k1", reason: "budget" } as unknown as FeedEvent);
    expect(activity.chats).toEqual({});
    expect(activity.projects).toEqual({});
  });

  it("files changed: the project's open file views refresh", () => {
    applyEvent({ type: "files", project: "p1" });
    applyEvent({ type: "files", project: "p2", files: ["f1", "f2"] });
    expect(state.filesChanged).toEqual(["p1", "p2"]);
  });

  it("a Simple chat's reply (no project) marks the chat and touches no project", () => {
    applyEvent(started("s1", "user", { project: null }));
    expect(activity.chats.s1).toMatchObject({ project: null, busy: "user" });
    applyEvent({ type: "turn_ended", project: null, chat: "s1", outcome: "done" });
    expect(activity.chats.s1).toBeUndefined();
    applyEvent({ type: "chat", project: null, chat: "s1", unread: true, waiting_requests: 0, waiting_answers: 0 });
    expect(activity.chats.s1).toMatchObject({ project: null, busy: null, unread: true });
    expect(activity.projects).toEqual({});
  });

  it("listeners are told each event after it is applied", () => {
    const seen: Array<[string, boolean]> = [];
    const stop = onFeedEvent((event) => seen.push([event.type, activity.chats.c2?.busy === "auto"]));
    deliverFeedEvent(started("c2"));
    stop();
    deliverFeedEvent(ended("c2"));
    expect(seen).toEqual([["turn_started", true]]);
  });
});

describe("what the routes answer, and a deleted project", () => {
  beforeEach(() => applyEvent(snapshot()));

  it("a paused run's answer: still paused, as the server gave it; running again, gone", () => {
    applyEvent(pauses("p1", { paused: [BUDGET, { ...BUDGET, chain: "k2" }] }));
    /* Leave paused: the run's answer, hidden. */
    applyChainAnswer("p1", { ...BUDGET, hidden: true });
    expect(activity.projects.p1.paused[0]).toEqual({ ...BUDGET, hidden: true });
    /* An answer without `more` keeps what Allow adds (the server's limit). */
    const { more: _more, ...plain } = BUDGET;
    applyChainAnswer("p1", { ...plain, hidden: true });
    expect(activity.projects.p1.paused[0].more).toBe(10);
    /* Allow: running again. */
    applyChainAnswer("p1", { ...BUDGET, reason: null, budget: 20 });
    expect(activity.projects.p1.paused.map((chain) => chain.chain)).toEqual(["k2"]);
    applyChainAnswer("p1", { ...BUDGET, chain: "k2", reason: null });
    expect(activity.projects.p1).toBeUndefined();
    /* Nothing to go on: nothing moves, nothing is made up. */
    applyChainAnswer("p1", {});
    applyChainAnswer("p1", null);
    applyChainAnswer("p1", { chain: "k9", first_words: "Plan" });
    expect(activity.projects.p1).toBeUndefined();
  });

  it("the project-wide Stop and Resume answers", () => {
    applyEvent(pauses("p1", { paused: [{ ...BUDGET, reason: "restart" }, { ...BUDGET, chain: "k2" }] }));
    applyProjectAnswer("p1", { auto_paused: "stopped", stopped: ["g1"] });
    expect(activity.projects.p1.auto_paused).toBe("stopped");
    applyProjectAnswer("p1", { auto_paused: null, resumed: ["k1"] });
    expect(activity.projects.p1.auto_paused).toBeNull();
    /* A run paused at its limits needs its own Allow. */
    expect(activity.projects.p1.paused.map((chain) => chain.chain)).toEqual(["k2"]);
    applyProjectAnswer("p1", {});
    expect(activity.projects.p1.paused).toHaveLength(1);
  });

  it("a deleted project's entries go, and its chats' with them; other projects' stay", () => {
    applyEvent(pauses("p1", { auto_paused: "stopped", needs_you: 1 }));
    applyEvent(marks("c1", true));
    applyEvent({ type: "chat", project: "p2", chat: "c7", unread: true, waiting_requests: 0, waiting_answers: 0 });
    expect(modeActivity().paused).toBe(1);
    forgetProject("p1");
    expect(activity.projects.p1).toBeUndefined();
    expect(activity.chats.c1).toBeUndefined();
    expect(activity.chats.c7).toMatchObject({ unread: true });
    expect(modeActivity()).toEqual({ running: 0, paused: 0, needsYou: 0, total: 0 });
  });
});

describe("what the pages say", () => {
  beforeEach(() => applyEvent(snapshot()));

  it("a row's words: answering, reading an answer, replying, new activity", () => {
    expect(markWords(null)).toBeNull();
    expect(markWords({ busy: "auto", for: { ...PLANNER, kind: "answering" }, unread: false })).toBe("answering");
    expect(markWords({ busy: "auto", for: { ...RESEARCHER, kind: "continuing" }, unread: true })).toBe("reading an answer");
    expect(markWords({ busy: "user", for: null, unread: false })).toBe("replying");
    expect(markWords({ busy: null, for: null, unread: true })).toBe("new activity");
  });

  it("who holds a chat: whose question, or whose answer; a shared title carries its number", () => {
    expect(holderText({ ...PLANNER, kind: "answering" })).toBe("Answering Planner's question");
    expect(holderText({ ...RESEARCHER, kind: "continuing" })).toBe("Reading Researcher's answer");
    expect(holderText(null)).toBe("Answering a question");
    expect(holderText({ id: null, number: null, title: null, kind: "continuing" })).toBe("Reading an answer");
    const chats = [
      { id: "c1", title: "Planner", project_number: 1 },
      { id: "c5", title: "Planner", project_number: 5 },
    ];
    expect(holderText({ ...PLANNER, kind: "answering" }, chats)).toBe("Answering Planner #1's question");
  });

  it("live waiting counts once a snapshot landed (none where no entry), the list's before", () => {
    const row = { id: "c1", waiting_requests: 2, waiting_answers: 1 };
    clearActivity();
    expect(liveWaiting(row)).toBe(row);
    applyEvent(snapshot());
    expect(liveWaiting(row)).toEqual({ waiting_requests: 0, waiting_answers: 0 });
    applyEvent(marks("c1", false, 1, 3));
    expect(liveWaiting(row)).toEqual({ waiting_requests: 1, waiting_answers: 3 });
  });

  it("a project card's line: who answers, how many wait, paused, needs you", () => {
    expect(projectLine("p1")).toBeNull();
    applyEvent(started("c2"));
    expect(projectLine("p1")).toBe("Answering Planner's question");
    applyEvent(
      snapshot({
        projects: {
          p1: { running: { chat: "c2", title: "Researcher", for: PLANNER, reply: { n: 1, of: 10 }, since: "t" }, queued: 2 },
        },
      }),
    );
    expect(projectLine("p1")).toBe("Researcher is answering · 2 waiting");
    /* A later start in the same chat keeps the name the snapshot gave. */
    applyEvent(started("c2"));
    expect(projectLine("p1")).toBe("Researcher is answering · 2 waiting");
    applyEvent(ended("c2"));
    applyEvent({ type: "queue", project: "p1", queued: 0, cause: null });
    applyEvent(pauses("p1", { paused: [BUDGET], needs_you: 1 }));
    expect(projectLine("p1")).toBe("paused, needs you · 1 needs you");
    applyEvent(pauses("p1", { paused: [BUDGET], needs_you: 3 }));
    expect(projectLine("p1")).toContain("3 need you");
  });

  it("the mode menu's counts across projects", () => {
    expect(modeActivityText(modeActivity())).toBeNull();
    applyEvent(started("c2"));
    applyEvent(pauses("p2", { auto_paused: "stopped" }));
    applyEvent(pauses("p3", { needs_you: 2 }));
    const counts = modeActivity();
    expect(counts).toEqual({ running: 1, paused: 1, needsYou: 2, total: 4 });
    expect(modeActivityText(counts)).toBe("1 running · 1 paused · 2 need you");
  });

  it("the status voice: who is answering whom, and whether paused or stopped; never the clock", () => {
    expect(activityAnnouncement(null)).toBe("");
    expect(activityAnnouncement("p1")).toBe("");
    applyEvent(started("c2", "auto", { title: "Researcher" }));
    expect(activityAnnouncement("p1")).toBe("Researcher is answering Planner.");
    const listed = [
      { id: "c2", title: "Scout", project_number: 2 },
      { id: "c1", title: "Planner", project_number: 1 },
    ];
    /* The shell's list names the chats where it can. */
    expect(activityAnnouncement("p1", listed)).toBe("Scout is answering Planner.");
    applyEvent(started("c2", "auto", { title: "Researcher", for: RESEARCHER, work: "continuing" }));
    expect(activityAnnouncement("p1")).toBe("Researcher is reading Researcher's answer.");
    applyEvent(started("c2", "auto", { title: "Researcher", for: null }));
    expect(activityAnnouncement("p1")).toBe("Researcher is replying automatically.");
    applyEvent(pauses("p1", { paused: [BUDGET] }));
    expect(activityAnnouncement("p1")).toBe("Researcher is replying automatically. Automatic replies paused.");
    applyEvent(ended("c2"));
    applyEvent(pauses("p1", { auto_paused: "stopped", paused: [BUDGET] }));
    expect(activityAnnouncement("p1")).toBe("Automatic replies are stopped in this project.");
  });
});

describe("the connection", () => {
  it("opens one stream; its snapshot and deltas land; closing aborts and forgets", async () => {
    startFeed();
    startFeed();
    expect(state.streams).toHaveLength(1);
    expect(feedOpen()).toBe(true);
    state.streams[0].push(snapshot({ chats: { c1: { project: "p1", unread: true } } }));
    state.streams[0].push(started("c2"));
    await vi.waitFor(() => expect(activity.chats.c2?.busy).toBe("auto"));
    expect(activity.chats.c1.unread).toBe(true);
    stopFeed();
    expect(state.streams[0].signal?.aborted).toBe(true);
    expect(activity.ready).toBe(false);
    expect(activity.chats).toEqual({});
    expect(feedOpen()).toBe(false);
  });

  it("a dropped stream clears what it showed and reconnects with backoff; a connection that lived resets it", async () => {
    vi.useFakeTimers();
    startFeed();
    state.streams[0].push(snapshot({ chats: { c2: { project: "p1", busy: "auto", for: PLANNER } } }));
    await flush();
    expect(chatMark("c2")?.busy).toBe("auto");
    state.streams[0].push(null);
    await flush();
    /* No spinner outlives its news. */
    expect(chatMark("c2")).toBeNull();
    expect(state.streams).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(RECONNECT_MIN_MS);
    expect(state.streams).toHaveLength(2);
    /* No snapshot on that one: the next wait doubles. */
    state.streams[1].push(new ApiError(502, "bad gateway"));
    await flush();
    await vi.advanceTimersByTimeAsync(RECONNECT_MIN_MS);
    expect(state.streams).toHaveLength(2);
    await vi.advanceTimersByTimeAsync(RECONNECT_MIN_MS);
    expect(state.streams).toHaveLength(3);
    state.streams[2].push(snapshot());
    await flush();
    /* Past the floor, it proved itself: the next wait is the first again. */
    await vi.advanceTimersByTimeAsync(2_000);
    state.streams[2].push(null);
    await flush();
    await vi.advanceTimersByTimeAsync(RECONNECT_MIN_MS);
    expect(state.streams).toHaveLength(4);
  });

  it("a snapshot alone resets nothing: one followed at once by resync, again and again, backs off further each time", async () => {
    vi.useFakeTimers();
    startFeed();
    const waits: number[] = [];
    for (let round = 0; round < 4; round++) {
      state.streams[round].push(snapshot({ chats: { c1: { project: "p1", unread: true } } }));
      state.streams[round].push({ type: "resync" });
      await flush();
      let waited = 0;
      while (state.streams.length === round + 1) {
        await vi.advanceTimersByTimeAsync(250);
        waited += 250;
      }
      waits.push(waited);
    }
    expect(waits).toEqual([1_000, 2_000, 4_000, 8_000]);
  });

  it("a delta after the snapshot proves the connection: the next wait is the first again", async () => {
    vi.useFakeTimers();
    startFeed();
    state.streams[0].push(snapshot());
    state.streams[0].push({ type: "resync" });
    await flush();
    await vi.advanceTimersByTimeAsync(RECONNECT_MIN_MS);
    expect(state.streams).toHaveLength(2);
    state.streams[1].push(snapshot());
    state.streams[1].push(started("c2"));
    state.streams[1].push(null);
    await flush();
    await vi.advanceTimersByTimeAsync(RECONNECT_MIN_MS);
    expect(state.streams).toHaveLength(3);
  });

  it("resync on a healthy connection reconnects at once, showing the old until the new snapshot", async () => {
    vi.useFakeTimers();
    startFeed();
    state.streams[0].push(snapshot({ chats: { c1: { project: "p1", unread: true } } }));
    await flush();
    await vi.advanceTimersByTimeAsync(5_000);
    state.streams[0].push({ type: "resync" });
    await flush();
    expect(state.streams).toHaveLength(2);
    expect(activity.chats.c1?.unread).toBe(true);
    state.streams[1].push(snapshot());
    await flush();
    expect(activity.chats.c1).toBeUndefined();
  });

  it("resync on a connection just opened backs off instead: a server dropping us can't spin", async () => {
    vi.useFakeTimers();
    startFeed();
    state.streams[0].push(snapshot());
    state.streams[0].push({ type: "resync" });
    await flush();
    expect(state.streams).toHaveLength(1);
    expect(activity.ready).toBe(false);
    await vi.advanceTimersByTimeAsync(RECONNECT_MIN_MS);
    expect(state.streams).toHaveLength(2);
  });

  it("a stream gone silent is opened again at once, the marks kept for that attempt; unanswered, they clear", async () => {
    vi.useFakeTimers();
    startFeed();
    state.streams[0].heard(true);
    state.streams[0].push(snapshot({ chats: { c2: { project: "p1", busy: "auto", for: PLANNER } } }));
    await flush();
    await vi.advanceTimersByTimeAsync(44_000);
    expect(state.streams).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(7_000);
    expect(state.streams[0].signal?.aborted).toBe(true);
    expect(state.streams).toHaveLength(2);
    expect(chatMark("c2")?.busy).toBe("auto");
    /* That one went out on a dead connection too. */
    await vi.advanceTimersByTimeAsync(16_000);
    expect(chatMark("c2")).toBeNull();
    expect(state.streams).toHaveLength(3);
    state.streams[2].heard(true);
    state.streams[2].push(snapshot({ chats: { c1: { project: "p1", unread: true } } }));
    await flush();
    expect(activity.chats.c1?.unread).toBe(true);
  });

  it("a healthy one, however quiet, is never closed", async () => {
    vi.useFakeTimers();
    startFeed();
    state.streams[0].heard(true);
    state.streams[0].push(snapshot());
    for (let n = 0; n < 12; n++) {
      await vi.advanceTimersByTimeAsync(20_000);
      state.streams[0].heard(true);
    }
    expect(state.streams).toHaveLength(1);
    expect(state.streams[0].signal?.aborted).toBe(false);
  });

  it("Project Mode off, or no feed on this server: never retried", async () => {
    vi.useFakeTimers();
    state.refuse = new ApiError(403, { error: "project_mode_off" });
    startFeed();
    await flush();
    await vi.advanceTimersByTimeAsync(120_000);
    expect(state.streams).toHaveLength(1);
    stopFeed();
    state.refuse = new ApiError(404, "Not Found");
    startFeed();
    await flush();
    await vi.advanceTimersByTimeAsync(120_000);
    expect(state.streams).toHaveLength(2);
  });

  it("a refresh asked for (an action found the state moved) reconnects at once, without clearing", async () => {
    refreshFeed();
    expect(state.streams).toHaveLength(0);
    startFeed();
    state.streams[0].push(snapshot({ projects: { p1: { auto_paused: "stopped" } } }));
    await vi.waitFor(() => expect(activity.projects.p1?.auto_paused).toBe("stopped"));
    refreshFeed();
    expect(state.streams).toHaveLength(2);
    expect(state.streams[0].signal?.aborted).toBe(true);
    expect(activity.projects.p1?.auto_paused).toBe("stopped");
    state.streams[1].push(snapshot());
    await vi.waitFor(() => expect(activity.projects.p1).toBeUndefined());
  });

  it("a return to the tab reconnects without clearing, and the open chat reads as seen", async () => {
    startFeed();
    state.streams[0].push(snapshot({ chats: { c1: { project: "p1", unread: true }, c2: { project: "p1", unread: true } } }));
    await vi.waitFor(() => expect(activity.ready).toBe(true));
    setViewing("c1");
    setVisibility("hidden");
    expect(viewing.visible).toBe(false);
    expect(state.streams).toHaveLength(1);
    setVisibility("visible");
    expect(state.streams).toHaveLength(2);
    expect(state.streams[0].signal?.aborted).toBe(true);
    expect(activity.ready).toBe(true);
    expect(activity.chats.c1).toBeUndefined();
    expect(activity.chats.c2.unread).toBe(true);
  });
});
