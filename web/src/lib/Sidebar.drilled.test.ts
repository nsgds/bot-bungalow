/* M19: the drilled project's sidebar — the switcher beside the name, the
 * one-line "waiting for you", Chats capped with "Show N older", and Recent
 * files, which fetch only while they can be seen. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, tick, unmount } from "svelte";
import type { FeedEvent, RecentFile } from "./api";

const state = vi.hoisted(() => ({
  recentCalls: [] as string[],
  recent: [] as unknown[],
  fail: false,
  hold: null as null | Promise<void>,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      me: async () => ({ uid: "u1", username: "someone" }),
      files: {
        ...actual.api.files,
        recent: async (projectId: string) => {
          state.recentCalls.push(projectId);
          if (state.hold !== null) await state.hold;
          if (state.fail) throw new Error("offline");
          return state.recent;
        },
      },
    },
  };
});

import Sidebar from "./Sidebar.svelte";
import { filesEdited } from "./fileEdits.svelte";
import { filesChanged } from "./uploads.svelte";
import { applyEvent, clearActivity, setViewing } from "./projectFeed.svelte";

Object.defineProperty(window, "matchMedia", {
  configurable: true,
  value: (media: string) => ({ media, matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
});

let component: Record<string, unknown> | null = null;
let calls: Array<[string, ...unknown[]]> = [];

beforeEach(() => {
  state.recentCalls = [];
  state.recent = [file("f1", "ch03.md", "chapters", true), file("f2", "outline.md", "", false)];
  state.fail = false;
  state.hold = null;
  calls = [];
  localStorage.clear();
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  clearActivity();
  setViewing(null);
});

function chat(id: string, title: string, extra: Record<string, unknown> = {}) {
  return {
    id,
    title,
    model: "m",
    endpoint_id: "e",
    system_prompt_name: null,
    project_id: "p1",
    project_number: Number(id.slice(1)),
    created_at: "2026-09-08T00:00:00Z",
    updated_at: "2026-09-08T00:00:00Z",
    ...extra,
  };
}

function project(id: string, name: string) {
  return {
    id,
    name,
    created_at: "2026-09-08T00:00:00Z",
    updated_at: "2026-09-08T00:00:00Z",
    last_active: "2026-09-08T00:00:00Z",
    chat_count: 1,
  };
}

function file(id: string, name: string, path: string, changed: boolean): RecentFile {
  return {
    id,
    kind: "file",
    name,
    parent_id: path === "" ? null : "d1",
    created_at: "2026-09-08T00:00:00Z",
    updated_at: "2026-09-08T00:00:00Z",
    size: 1,
    version_count: 1,
    changed_unseen: changed,
    path,
    latest: { id: `${id}v`, number: 1, size: 1, action: "uploaded", restored_from: null, created_at: "2026-09-08T00:00:00Z" },
  } as unknown as RecentFile;
}

const SEVEN = [1, 2, 3, 4, 5, 6, 7].map((n) => chat(`c${n}`, `Chat ${n}`));

async function settle(ms = 0): Promise<void> {
  for (let i = 0; i < 3; i++) {
    await new Promise((resolve) => setTimeout(resolve, ms));
    await tick();
    flushSync();
  }
}

async function mountDrilled(props: Record<string, unknown> = {}): Promise<HTMLElement> {
  component = mount(Sidebar, {
    target: document.body,
    props: {
      conversations: [],
      activeId: null,
      username: "someone",
      open: false,
      onselect: () => {},
      onnew: () => {},
      onsettings: () => {},
      ondelete: () => {},
      mode: "project",
      showModes: true,
      onmode: (mode: string) => calls.push(["mode", mode]),
      projects: [project("p1", "Garden"), project("p2", "Kitchen")] as never,
      canCreateProjects: true,
      drilled: { id: "p1", name: "Garden", chats: [chat("c1", "Planner"), chat("c2", "Researcher")] },
      onopenproject: (id: string) => calls.push(["project", id]),
      onprojectpage: (id: string, tab: string, waiting?: boolean) => calls.push(["page", id, tab, waiting]),
      onnewproject: () => calls.push(["newproject"]),
      onopenfile: (id: string, fileId: string) => calls.push(["file", id, fileId]),
      ...props,
    },
  });
  flushSync();
  await settle();
  return document.querySelector<HTMLElement>(".sidebar")!;
}

function feed(event: Record<string, unknown>): void {
  applyEvent(event as FeedEvent);
  flushSync();
}

function chatTitles(aside: HTMLElement): string[] {
  return [...aside.querySelectorAll(".list .title:not(.file-title) .title-text")].map((node) => node.textContent ?? "");
}

function click(node: Element | null): void {
  (node as HTMLElement).dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
  flushSync();
}

describe("the project switcher", () => {
  it("the name stays a link to the page; the caret opens the list, current first and ticked", async () => {
    const aside = await mountDrilled();
    const name = aside.querySelector<HTMLAnchorElement>(".project-name")!;
    expect(name.getAttribute("href")).toBe("/p/p1");
    const caret = aside.querySelector<HTMLButtonElement>("button.switch")!;
    expect(caret.getAttribute("aria-label")).toBe("Switch project");
    expect(caret.getAttribute("aria-expanded")).toBe("false");
    click(caret);
    expect(caret.getAttribute("aria-expanded")).toBe("true");
    const links = [...aside.querySelectorAll<HTMLAnchorElement>("#project-menu a")];
    expect(links.map((a) => a.textContent?.trim())).toEqual(["Garden", "Kitchen", "All projects", "+ New project"]);
    expect(links[0].getAttribute("aria-current")).toBe("true");
    expect(links[0].querySelector(".check")).not.toBeNull();
    expect(links[1].getAttribute("aria-current")).toBeNull();
    click(links[1]);
    expect(calls).toContainEqual(["project", "p2"]);
    expect(aside.querySelector("#project-menu")).toBeNull();
  });

  it("a key mark beside the name while the project's automatic replies hold its key", async () => {
    const aside = await mountDrilled({ drilled: { id: "p1", name: "Garden", encrypted: true, chats: [] } });
    const name = aside.querySelector<HTMLAnchorElement>(".project-name")!;
    expect(name.querySelector(".key-held")).toBeNull();
    const held = new Date(Date.now() + 20 * 60_000);
    feed({ type: "project", project: "p1", auto_paused: null, paused: [], needs_you: 0, key_until: held.toISOString() });
    const time = held.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    const mark = name.querySelector(".key-held");
    expect(mark?.getAttribute("title")).toBe(`Key on the server for automatic replies until ${time}`);
    expect(mark?.querySelector("[data-icon='key']")).not.toBeNull();
    feed({ type: "project", project: "p1", auto_paused: null, paused: [], needs_you: 0, key_until: null });
    expect(name.querySelector(".key-held")).toBeNull();
  });

  it("the current project, eight others, then All projects (N); New project only for a creator", async () => {
    const many = Array.from({ length: 12 }, (_, n) => project(`p${n + 1}`, `Project ${n + 1}`));
    const aside = await mountDrilled({ projects: many, canCreateProjects: false });
    click(aside.querySelector("button.switch"));
    const names = [...aside.querySelectorAll("#project-menu a")].map((a) => a.textContent?.trim());
    expect(names).toHaveLength(1 + 8 + 1);
    expect(names[0]).toBe("Garden");
    expect(names.at(-1)).toBe("All projects (12)");
    expect(names).not.toContain("+ New project");
  });

  it("Escape closes it and gives focus back to the caret; a press outside closes it", async () => {
    const aside = await mountDrilled();
    const caret = aside.querySelector<HTMLButtonElement>("button.switch")!;
    click(caret);
    aside.querySelector<HTMLAnchorElement>("#project-menu a")!.focus();
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    flushSync();
    expect(aside.querySelector("#project-menu")).toBeNull();
    expect(document.activeElement).toBe(caret);
    click(caret);
    document.body.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    flushSync();
    expect(aside.querySelector("#project-menu")).toBeNull();
  });

  it("counts other projects' waiting clicks only once the feed has a snapshot", async () => {
    const aside = await mountDrilled();
    click(aside.querySelector("button.switch"));
    expect(aside.querySelector("#project-menu .row-waiting")).toBeNull();
    feed({ type: "snapshot", projects: {}, chats: { k1: { project: "p2", waiting_requests: 2, waiting_answers: 1 } } });
    const kitchen = [...aside.querySelectorAll("#project-menu a")][1];
    expect(kitchen.querySelector(".row-waiting")?.textContent).toBe("3");
    expect(kitchen.querySelector(".sr-only")?.textContent).toBe(", 3 waiting for you");
  });

  it("New project hands over to the shell; the list says when projects are still loading", async () => {
    const aside = await mountDrilled({ projectsStatus: "loading", projects: [] });
    click(aside.querySelector("button.switch"));
    expect(aside.querySelector("#project-menu .switch-note")?.textContent).toBe("Loading…");
    const link = [...aside.querySelectorAll("#project-menu a")].find((a) => a.textContent?.includes("New project"))!;
    expect(link.getAttribute("href")).toBe("/p/new");
    click(link);
    expect(calls).toContainEqual(["newproject"]);
  });
});

describe("the waiting line", () => {
  it("absent while nothing waits; the rows' counts before the feed, the feed's after; opens the page's list", async () => {
    const aside = await mountDrilled();
    expect(aside.querySelector(".waiting-line")).toBeNull();
    component && unmount(component);
    component = null;
    document.body.innerHTML = "";
    const again = await mountDrilled({
      drilled: {
        id: "p1",
        name: "Garden",
        chats: [chat("c1", "Planner", { waiting_requests: 1 }), chat("c2", "Researcher", { waiting_answers: 2 })],
      },
    });
    expect(again.querySelector(".waiting-line .waiting-words")?.textContent).toBe("3 waiting for you");
    feed({ type: "snapshot", projects: {}, chats: { c1: { project: "p1", waiting_requests: 1 } } });
    expect(again.querySelector(".waiting-line .waiting-words")?.textContent).toBe("1 waiting for you");
    click(again.querySelector(".waiting-line"));
    expect(calls).toContainEqual(["page", "p1", "chats", true]);
    feed({ type: "snapshot", projects: {}, chats: {} });
    expect(again.querySelector(".waiting-line")).toBeNull();
  });
});

describe("Chats, capped", () => {
  it("five, then Show N older; Show fewer folds them again", async () => {
    const aside = await mountDrilled({ drilled: { id: "p1", name: "Garden", chats: SEVEN } });
    expect(chatTitles(aside)).toEqual(["Chat 1", "Chat 2", "Chat 3", "Chat 4", "Chat 5"]);
    const more = aside.querySelector<HTMLButtonElement>("button.more")!;
    expect(more.textContent?.trim()).toBe("Show 2 older");
    click(more);
    expect(chatTitles(aside)).toHaveLength(7);
    const fewer = aside.querySelector<HTMLButtonElement>("button.more")!;
    expect(fewer.textContent).toBe("Show fewer");
    click(fewer);
    expect(chatTitles(aside)).toHaveLength(5);
  });

  it("the open chat is never hidden, and while it is an older one there is no Show fewer", async () => {
    const aside = await mountDrilled({ activeId: "c7", drilled: { id: "p1", name: "Garden", chats: SEVEN } });
    expect(chatTitles(aside)).toHaveLength(7);
    expect(aside.querySelector("button.more")).toBeNull();
  });

  it("Show N older carries what the hidden chats carry: a dot, the waiting count, in words too", async () => {
    const chats = SEVEN.map((row) => (row.id === "c7" ? { ...row, waiting_requests: 2 } : row));
    const aside = await mountDrilled({ drilled: { id: "p1", name: "Garden", chats } });
    feed({ type: "snapshot", projects: {}, chats: { c6: { project: "p1", unread: true }, c7: { project: "p1", waiting_requests: 2 } } });
    const more = aside.querySelector<HTMLButtonElement>("button.more")!;
    expect(more.querySelector(".row-unread")).not.toBeNull();
    expect(more.querySelector(".row-waiting")?.textContent).toBe("2");
    expect(more.querySelector(".sr-only")?.textContent).toBe(", new activity, 2 waiting");
  });

  it("folding the section hides its rows; the header then says the open chat is inside, and it is remembered", async () => {
    const aside = await mountDrilled({ activeId: "c2" });
    const header = aside.querySelectorAll<HTMLButtonElement>("button.fold")[0];
    expect(header.getAttribute("aria-expanded")).toBe("true");
    click(header);
    expect(header.getAttribute("aria-expanded")).toBe("false");
    expect(chatTitles(aside)).toEqual([]);
    expect(header.querySelector(".open-inside")).not.toBeNull();
    const words = [...header.querySelectorAll(".sr-only")].map((node) => node.textContent);
    expect(words).toEqual([", ", ", open chat inside"]);
    expect(header.textContent).toContain("Chats, 2");
    await settle();
    expect(JSON.parse(localStorage.getItem("bungalow.projectSidebar.u1") ?? "null")).toEqual({ chats: true, files: false });
  });
});

describe("Recent files", () => {
  it("each file with its folder, a dot when a chat changed it since you looked, else when", async () => {
    const aside = await mountDrilled();
    expect(state.recentCalls).toEqual(["p1"]);
    const rows = [...aside.querySelectorAll<HTMLAnchorElement>(".file-title")];
    expect(rows.map((a) => a.querySelector(".title-text")?.textContent)).toEqual(["ch03.md", "outline.md"]);
    expect(rows[0].querySelector(".file-folder")?.textContent).toBe("chapters");
    expect(rows[0].querySelector(".changed-mark")).not.toBeNull();
    expect(rows[0].querySelector(".sr-only")?.textContent).toBe(", changed by a chat since you last looked");
    expect(rows[1].querySelector(".changed-mark")).toBeNull();
    expect(rows[1].querySelector(".file-when")).not.toBeNull();
    expect(rows[0].getAttribute("href")).toBe("/p/p1/files/f1");
    click(rows[0]);
    expect(calls).toContainEqual(["file", "p1", "f1"]);
    click(aside.querySelector(".all-files"));
    expect(calls).toContainEqual(["page", "p1", "files", undefined]);
  });

  it("No files yet; a first load that fails offers Retry", async () => {
    state.recent = [];
    let aside = await mountDrilled();
    expect(aside.textContent).toContain("No files yet");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    state.fail = true;
    aside = await mountDrilled();
    expect(aside.textContent).toContain("Recent files couldn't be loaded.");
    state.fail = false;
    state.recent = [file("f1", "ch03.md", "chapters", true), file("f2", "outline.md", "", false)];
    click(aside.querySelector("button.retry"));
    await settle();
    expect(aside.querySelectorAll(".file-title")).toHaveLength(2);
  });

  it("a burst of your own changes costs one more fetch; a failed refetch keeps the rows", async () => {
    const aside = await mountDrilled();
    filesEdited("p1");
    filesEdited("p1");
    filesEdited("p1");
    await settle(300);
    expect(state.recentCalls).toEqual(["p1", "p1"]);
    state.fail = true;
    filesEdited("p1");
    await settle(300);
    expect(state.recentCalls).toHaveLength(3);
    expect(aside.querySelectorAll(".file-title")).toHaveLength(2);
    expect(aside.textContent).not.toContain("couldn't be loaded");
  });

  it("a chat's or an upload's change (the shared files revision) refetches too", async () => {
    await mountDrilled();
    filesChanged("p1");
    await settle(350);
    await settle(300);
    expect(state.recentCalls).toEqual(["p1", "p1"]);
  });

  it("folded, nothing is fetched; unfolded after a change (a files-seen mark included), it catches up", async () => {
    const aside = await mountDrilled();
    const header = aside.querySelectorAll<HTMLButtonElement>("button.fold")[1];
    click(header);
    filesEdited("p1");
    await settle(300);
    expect(state.recentCalls).toEqual(["p1"]);
    click(header);
    await settle(300);
    expect(state.recentCalls).toEqual(["p1", "p1"]);
    click(header);
    click(header);
    await settle(300);
    expect(state.recentCalls).toEqual(["p1", "p1"]);
  });

  it("a change while a fetch is out waits for it, then fetches once more", async () => {
    let release = () => {};
    state.hold = new Promise<void>((resolve) => (release = resolve));
    await mountDrilled();
    filesEdited("p1");
    filesEdited("p1");
    await settle(300);
    expect(state.recentCalls).toEqual(["p1"]);
    state.hold = null;
    release();
    await settle(50);
    expect(state.recentCalls).toEqual(["p1", "p1"]);
  });

  it("an encrypted project: unlocked, Recent files; locked, no fetch, no chats and no New chat", async () => {
    const side = await mountDrilled({
      drilled: { id: "p1", name: "Garden", chats: [chat("c1", "Planner")], encrypted: true },
    });
    expect(side.textContent).toContain("Recent files");
    expect(state.recentCalls).toEqual(["p1"]);
    expect(side.querySelector('button[aria-label="New chat in Garden"]')).not.toBeNull();
    state.recentCalls = [];
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    const locked = await mountDrilled({
      drilled: { id: "p1", name: "Locked project", chats: [], encrypted: true, locked: true },
    });
    expect(locked.textContent).toContain("Unlock the project to see its chats.");
    expect(locked.textContent).not.toContain("No chats yet");
    expect(locked.querySelector(".section-count")).toBeNull();
    expect(locked.querySelector('button[aria-label="New chat in Locked project"]')).toBeNull();
    expect(state.recentCalls).toEqual([]);
  });
});
