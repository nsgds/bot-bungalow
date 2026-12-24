/* M19: every way the user changes a project's files from this tab tells
 * the drilled sidebar's Recent files (filesEdited), counted once the call
 * succeeds. Each method of api.files and api.projects is classified here;
 * one added without a class fails, so a new write can't slip past. Chat
 * writes, Undo and an applied proposal reach the section through the
 * feed's `files` event instead (uploadRevision), pinned last. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "./api";
import { edited, fileEditRevision, filesEdited } from "./fileEdits.svelte";
import { applyEvent, clearActivity } from "./projectFeed.svelte";
import { uploadRevision } from "./uploads.svelte";
import type { FeedEvent } from "./api";

type Class = { fires: boolean; why: string };

const FILES: Record<string, Class> = {
  list: { fires: false, why: "a read" },
  folders: { fires: false, why: "a read" },
  mkdir: { fires: false, why: "an empty folder changes no file" },
  check: { fires: false, why: "a dry run" },
  recent: { fires: false, why: "the section's own read" },
  get: { fires: false, why: "a read" },
  rename: { fires: true, why: "a file's name in the list" },
  remove: { fires: true, why: "a file gone" },
  deleteSummary: { fires: false, why: "a read" },
  deleteSummaryMany: { fires: false, why: "a read" },
  removeMany: { fires: true, why: "files gone" },
  move: { fires: true, why: "a file's folder in the list" },
  versions: { fires: false, why: "a read" },
  restore: { fires: true, why: "a new version" },
  editText: { fires: true, why: "a new version" },
  removeVersion: { fires: true, why: "the newest version can go" },
  olderVersionsSummary: { fires: false, why: "a read" },
  removeOlderVersions: { fires: true, why: "versions gone" },
  text: { fires: false, why: "a read" },
  pages: { fires: false, why: "a read" },
  attach: { fires: false, why: "a copy into a message, the file unchanged" },
};

const PROJECTS: Record<string, Class> = {
  list: { fires: false, why: "a read" },
  create: { fires: false, why: "a new project has no files" },
  unlock: { fires: false, why: "the project's key, not its files" },
  lock: { fires: false, why: "the project's key, not its files" },
  changePassword: { fires: false, why: "the project's key, not its files" },
  get: { fires: false, why: "a read" },
  rename: { fires: false, why: "the project's name, not its files" },
  remove: { fires: false, why: "the project and its sidebar go" },
  conversations: { fires: false, why: "a read" },
  deleteSummary: { fires: false, why: "a read" },
  filesSeen: { fires: true, why: "clears the changed marks" },
  mail: { fires: false, why: "a read" },
  waiting: { fires: false, why: "a read" },
  activity: { fires: false, why: "the feed" },
  automatic: { fires: false, why: "automatic replies, not files" },
  chains: { fires: false, why: "message chains, not files" },
};

const fetchMock = vi.fn(async () => new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } }));

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  clearActivity();
});

async function bumps(call: () => unknown): Promise<boolean> {
  const before = fileEditRevision("p1");
  try {
    await call();
  } catch {
    /* the class is about a success; a refusal here is the stub's shape */
  }
  return fileEditRevision("p1") !== before;
}

describe("filesEdited", () => {
  it("every method of api.files and api.projects has a class", () => {
    expect(Object.keys(api.files).sort()).toEqual(Object.keys(FILES).sort());
    expect(Object.keys(api.projects).sort()).toEqual(Object.keys(PROJECTS).sort());
  });

  for (const [name, cls] of Object.entries(FILES)) {
    it(`api.files.${name} ${cls.fires ? "fires" : "needn't"}: ${cls.why}`, async () => {
      const method = (api.files as Record<string, unknown>)[name] as (...args: unknown[]) => unknown;
      const fired = await bumps(() => method("p1", "x1", "x2", { ids: [], to: null }));
      expect(fired).toBe(cls.fires);
    });
  }

  for (const [name, cls] of Object.entries(PROJECTS)) {
    it(`api.projects.${name} ${cls.fires ? "fires" : "needn't"}: ${cls.why}`, async () => {
      const value = (api.projects as Record<string, unknown>)[name];
      if (typeof value !== "function") {
        expect(cls.fires).toBe(false);
        return;
      }
      const fired = await bumps(() => (value as (...args: unknown[]) => unknown)("p1", "x1"));
      expect(fired).toBe(cls.fires);
    });
  }

  it("a files-seen mark that moved nothing counts nothing", async () => {
    const stamp = "2026-12-20T00:00:00Z";
    fetchMock.mockImplementationOnce(
      async () => new Response(JSON.stringify({ files_seen_at: stamp, previous: stamp }), { status: 200, headers: { "Content-Type": "application/json" } }),
    );
    expect(await bumps(() => api.projects.filesSeen("p1"))).toBe(false);
    fetchMock.mockImplementationOnce(
      async () => new Response(JSON.stringify({ files_seen_at: stamp, previous: null }), { status: 200, headers: { "Content-Type": "application/json" } }),
    );
    expect(await bumps(() => api.projects.filesSeen("p1"))).toBe(true);
  });

  it("a refused call counts nothing", async () => {
    fetchMock.mockImplementationOnce(async () => new Response('{"detail":"no"}', { status: 409 }));
    const before = fileEditRevision("p1");
    await expect(edited("p1", api.files.rename("p1", "f1", "x"))).rejects.toBeTruthy();
    expect(fileEditRevision("p1")).toBe(before);
    filesEdited("p1");
    expect(fileEditRevision("p1")).toBe(before + 1);
  });

  it("a chat's writes, its Undo and an applied proposal arrive as the feed's files event, not here", async () => {
    vi.useFakeTimers();
    try {
      const shared = uploadRevision("p1");
      const own = fileEditRevision("p1");
      applyEvent({ type: "files", project: "p1" } as FeedEvent);
      vi.advanceTimersByTime(1000);
      expect(uploadRevision("p1")).toBe(shared + 1);
      expect(fileEditRevision("p1")).toBe(own);
    } finally {
      vi.useRealTimers();
    }
  });
});
