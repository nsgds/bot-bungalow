/* Sidebar's gear icon: the outer body's subpath starts at m4.35 so
 * the gear is centred on its own hole at (8, 8) — the M3 value 5.6 sat the
 * body 1.25 units right of the hole, visibly lopsided. The token is pinned,
 * and the body's traced extent is checked for a centre of (8, 8) so a later
 * coordinate edit cannot quietly reintroduce the offset.
 * The brand mark is public/favicon.svg inlined (a raw import), so its
 * var() fills follow the colour scheme — an <img> would paint the fallbacks. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import Sidebar from "./Sidebar.svelte";
import source from "./Sidebar.svelte?raw";
import { noteServerDate, serverNow } from "./time";
import { setUploadStatus, uploadLine } from "./uploadStatus.svelte";
import { applyEvent, clearActivity, setViewing } from "./projectFeed.svelte";
import type { FeedEvent } from "./api";

/* jsdom has no matchMedia; Sidebar's drawer-layout effect needs one. */
Object.defineProperty(window, "matchMedia", {
  configurable: true,
  value: (media: string) => ({
    media,
    matches: false,
    addEventListener: () => {},
    removeEventListener: () => {},
  }),
});

let component: Record<string, unknown> | null = null;

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  clearActivity();
  setViewing(null);
});

/* The body subpath (after the hole's Z) uses relative m/l/h only; trace it
 * from the hole's start point (8, 5.2), where Z leaves the pen. */
function bodyExtent(d: string): { cx: number; cy: number; points: number } {
  const body = d.slice(d.indexOf("Zm") + 1);
  const tokens = body.match(/[a-z]|-?\d*\.?\d+/gi) ?? [];
  let x = 8;
  let y = 5.2;
  let cmd = "";
  const xs: number[] = [];
  const ys: number[] = [];
  for (let i = 0; i < tokens.length; ) {
    if (/[a-z]/i.test(tokens[i])) {
      cmd = tokens[i++];
      if (cmd === "z") break;
      continue;
    }
    if (cmd === "h") {
      x += Number(tokens[i++]);
    } else {
      x += Number(tokens[i++]);
      y += Number(tokens[i++]);
      if (cmd === "m") cmd = "l";
    }
    xs.push(x);
    ys.push(y);
  }
  return {
    cx: (Math.min(...xs) + Math.max(...xs)) / 2,
    cy: (Math.min(...ys) + Math.max(...ys)) / 2,
    points: xs.length,
  };
}

describe("Sidebar gear icon", () => {
  it("draws the body centred on the hole: subpath m4.35 2.8, extent centre (8, 8)", () => {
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
      },
    });
    flushSync();
    const d = document.querySelector(".gear svg path")?.getAttribute("d") ?? "";
    expect(d.startsWith("M8 5.2a2.8 2.8 0 1 0 0 5.6 2.8 2.8 0 0 0 0-5.6Zm4.35 2.8")).toBe(true);
    const { cx, cy, points } = bodyExtent(d);
    expect(points).toBe(26);
    expect(cx).toBeCloseTo(8, 6);
    expect(cy).toBeCloseTo(8, 6);
  });
});

describe("Sidebar brand mark", () => {
  it("inlines the favicon svg with var() fills, no <img>, hidden from AT", () => {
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
      },
    });
    flushSync();
    expect(document.querySelector('.brand img[src="/favicon.svg"]')).toBeNull();
    expect(document.querySelector(".brand img")).toBeNull();
    const svg = document.querySelector(".brand svg");
    if (svg === null) throw new Error("no inline svg in the brand link");
    const fills = Array.from(svg.querySelectorAll("[fill]")).map(
      (node) => node.getAttribute("fill") ?? "",
    );
    expect(fills.some((fill) => fill.startsWith("var(--accent"))).toBe(true);
    expect(fills.some((fill) => fill.startsWith("var(--logo-body"))).toBe(true);
    /* The wordmark beside it names the app; the mark is decorative. */
    expect(svg.closest('[aria-hidden="true"]')).not.toBeNull();
    /* Inline, the file's <title> would be a tooltip: dropped. */
    expect(svg.querySelector("title")).toBeNull();
    expect(document.querySelector(".brand")?.textContent?.trim()).toBe("Bot Bungalow");
  });
});

describe("Sidebar desktop collapse", () => {
  const conversations = [
    { id: "c1", title: "First", model: "m", endpoint_id: "e", created_at: "2026-09-08T00:00:00Z", updated_at: "2026-09-08T00:00:00Z" },
    { id: "c2", title: "Second", model: "m", endpoint_id: "e", created_at: "2026-09-08T00:00:00Z", updated_at: "2026-09-08T00:00:00Z" },
  ];
  function mountWith(collapsed: boolean, drawer = false) {
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: (media: string) => ({ media, matches: drawer, addEventListener: () => {}, removeEventListener: () => {} }),
    });
    component = mount(Sidebar, {
      target: document.body,
      props: {
        conversations: conversations as never,
        activeId: "c1",
        username: "someone",
        open: false,
        collapsed,
        onselect: () => {},
        onnew: () => {},
        onsettings: () => {},
        ondelete: () => {},
      },
    });
    flushSync();
    return document.querySelector<HTMLElement>(".sidebar")!;
  }

  it("collapsed on desktop hides the whole aside: `hidden`, not inert, not a transform", () => {
    const aside = mountWith(true);
    /* display: none (see the source check below): nothing hidden stays
     * focusable or announced — the M1.9 D7 defect cannot recur here. */
    expect(aside.hasAttribute("hidden")).toBe(true);
    expect(aside.id).toBe("sidebar");
    expect(Boolean((aside as HTMLElement & { inert?: boolean }).inert) || aside.hasAttribute("inert")).toBe(false);
    expect(aside.getAttribute("aria-hidden")).toBeNull();
    expect(aside.getAttribute("style") ?? "").not.toContain("transform");
    expect(aside.querySelectorAll("[hidden]")).toHaveLength(0);
  });

  it("expanded on desktop shows everything (the control), and the drawer layout ignores the flag", () => {
    const aside = mountWith(false);
    expect(aside.hasAttribute("hidden")).toBe(false);
    expect(aside.querySelectorAll(".delete")).toHaveLength(2);
    expect(aside.querySelector(".list .title")?.textContent?.trim()).toBe("First");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    /* Below the breakpoint: collapsed=true hides nothing; the drawer keys on
     * `open` — closed here, so off-canvas as before (inert + aria-hidden). */
    const drawer = mountWith(true, true);
    expect(drawer.hasAttribute("hidden")).toBe(false);
    /* jsdom reflects `inert` as a property, not an attribute. */
    expect((drawer as HTMLElement & { inert?: boolean }).inert || drawer.hasAttribute("inert")).toBe(true);
    expect(drawer.getAttribute("aria-hidden")).toBe("true");
  });

  it("the Hide button sits beside the logo, outside its link, and asks to collapse in both layouts", () => {
    for (const drawer of [false, true]) {
      const oncollapse = vi.fn();
      Object.defineProperty(window, "matchMedia", {
        configurable: true,
        value: (media: string) => ({ media, matches: drawer, addEventListener: () => {}, removeEventListener: () => {} }),
      });
      component = mount(Sidebar, {
        target: document.body,
        props: {
          conversations: conversations as never,
          activeId: null,
          username: "someone",
          open: drawer,
          onselect: () => {},
          onnew: () => {},
          onsettings: () => {},
          ondelete: () => {},
          oncollapse,
        },
      });
      flushSync();
      const hide = document.querySelector<HTMLButtonElement>(".brand-row > button.sidebar-hide")!;
      expect(hide.getAttribute("aria-label")).toBe("Hide sidebar");
      expect(hide.getAttribute("aria-controls")).toBe("sidebar");
      expect(hide.closest(".brand")).toBeNull();
      expect(document.querySelector(".brand")?.textContent?.trim()).toBe("Bot Bungalow");
      hide.click();
      expect(oncollapse).toHaveBeenCalledTimes(1);
      unmount(component);
      component = null;
      document.body.innerHTML = "";
    }
  });

  it("focusToggle puts focus on the Hide button", () => {
    mountWith(false);
    (component as unknown as { focusToggle: () => void }).focusToggle();
    expect(document.activeElement?.classList.contains("sidebar-hide")).toBe(true);
  });

  it("the source keeps `hidden` from losing to the aside's own display rule", () => {
    expect(source.replace(/\/\*[\s\S]*?\*\//g, "")).toMatch(/\.sidebar\[hidden\] \{\s*display: none;\s*\}/);
  });
});

describe("Sidebar modes and projects", () => {
  const chat = (id: string, title: string, project_id: string | null = null) => ({
    id,
    title,
    model: "m",
    endpoint_id: "e",
    system_prompt_name: null,
    project_id,
    project_number: project_id === null ? null : 1,
    created_at: "2026-09-08T00:00:00Z",
    updated_at: "2026-09-08T00:00:00Z",
  });
  const project = (id: string, name: string, chats: number) => ({
    id,
    name,
    created_at: "2026-09-08T00:00:00Z",
    updated_at: "2026-09-08T00:00:00Z",
    /* Minutes, not hours: "N h ago" turns into "Yesterday" just after midnight. */
    last_active: new Date(Date.now() - 5.5 * 60_000).toISOString(),
    chat_count: chats,
  });

  function mountSidebar(props: Record<string, unknown> = {}) {
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: (media: string) => ({ media, matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
    });
    const calls: Array<[string, unknown?]> = [];
    component = mount(Sidebar, {
      target: document.body,
      props: {
        conversations: [chat("c1", "Simple one")] as never,
        activeId: null,
        username: "someone",
        open: false,
        onselect: (id: string) => calls.push(["select", id]),
        onnew: () => calls.push(["new"]),
        onsettings: () => {},
        ondelete: (id: string) => calls.push(["delete", id]),
        mode: "simple",
        showModes: true,
        onmode: (mode: string) => calls.push(["mode", mode]),
        projects: [project("p1", "Garden", 3), project("p2", "Kitchen", 1)] as never,
        canCreateProjects: true,
        onopenproject: (id: string) => calls.push(["project", id]),
        oncreateproject: async (name: string) => {
          calls.push(["create", name]);
          if (name === "bad") throw new Error("Could not create the project — try again.");
        },
        onnewprojectchat: (id: string) => calls.push(["newchat", id]),
        ...props,
      },
    });
    flushSync();
    return { aside: document.querySelector<HTMLElement>(".sidebar")!, calls };
  }

  it("no switcher without Project Mode: Simple Mode's list whatever the mode says", () => {
    const { aside } = mountSidebar({ showModes: false, mode: "project" });
    expect(aside.querySelector(".mode-button")).toBeNull();
    expect(aside.classList.contains("project-mode")).toBe(false);
    expect(aside.querySelector(".list .title")?.textContent?.trim()).toBe("Simple one");
  });

  it("the switcher shows the mode and reports a pick; the logo follows the mode", () => {
    const { aside, calls } = mountSidebar();
    const button = aside.querySelector<HTMLButtonElement>(".mode-button")!;
    expect(button.getAttribute("aria-label")).toBe("Mode: Simple Mode");
    expect(button.textContent?.trim()).toBe("Simple Mode");
    expect(button.getAttribute("aria-expanded")).toBe("false");
    expect(aside.querySelector(".mode-menu")).toBeNull();
    expect(aside.querySelector(".brand")?.getAttribute("href")).toBe("/");
    aside.querySelector<HTMLAnchorElement>(".brand")!.click();
    button.click();
    flushSync();
    expect(button.getAttribute("aria-expanded")).toBe("true");
    const options = [...aside.querySelectorAll<HTMLButtonElement>(".mode-option")];
    expect(options.map((o) => [o.textContent?.trim(), o.getAttribute("aria-current")])).toEqual([
      ["Simple Mode", "true"],
      ["Project Mode", null],
    ]);
    expect(calls).toEqual([["new"]]);
    options[1].click();
    flushSync();
    expect(calls).toEqual([["new"], ["mode", "project"]]);
    expect(aside.querySelector(".mode-menu")).toBeNull();
  });

  it("the switcher's keys only move focus: nothing navigates until an option is activated", () => {
    const { aside, calls } = mountSidebar();
    const button = aside.querySelector<HTMLButtonElement>(".mode-button")!;
    for (const key of ["ArrowDown", "ArrowUp", "ArrowDown"]) {
      button.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }));
    }
    flushSync();
    expect(calls).toEqual([]);
    button.click();
    flushSync();
    const option = aside.querySelector<HTMLButtonElement>(".mode-option")!;
    option.focus();
    option.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    flushSync();
    expect(aside.querySelector(".mode-menu")).toBeNull();
    expect(document.activeElement).toBe(button);
    expect(calls).toEqual([]);
  });

  it("Escape closes the menu from its button, and from anywhere once it was opened by mouse", () => {
    const { aside, calls } = mountSidebar();
    const button = aside.querySelector<HTMLButtonElement>(".mode-button")!;
    button.focus();
    button.click();
    flushSync();
    button.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    flushSync();
    expect(aside.querySelector(".mode-menu")).toBeNull();
    expect(button.getAttribute("aria-expanded")).toBe("false");
    expect(document.activeElement).toBe(button);
    /* Safari never focuses a clicked button: focus is on <body>. */
    button.blur();
    button.click();
    flushSync();
    expect(document.activeElement).toBe(document.body);
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    flushSync();
    expect(aside.querySelector(".mode-menu")).toBeNull();
    expect(document.activeElement).toBe(document.body);
    expect(calls).toEqual([]);
  });

  it("a press inside the menu that blurs to nowhere (Safari) keeps it open, and the pick lands", () => {
    const { aside, calls } = mountSidebar();
    const button = aside.querySelector<HTMLButtonElement>(".mode-button")!;
    button.focus();
    button.click();
    flushSync();
    const option = aside.querySelectorAll<HTMLButtonElement>(".mode-option")[1];
    option.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    button.blur();
    flushSync();
    expect(aside.querySelector(".mode-menu")).not.toBeNull();
    option.click();
    flushSync();
    expect(calls).toEqual([["mode", "project"]]);
  });

  it("the chats are grouped by the server's day, the clock their times use", () => {
    /* The device runs two days fast. */
    noteServerDate(new Date(Date.now() - 48 * 3600_000).toUTCString());
    try {
      const now = new Date(serverNow()).toISOString();
      const { aside } = mountSidebar({ conversations: [{ ...chat("c1", "Fresh"), updated_at: now }] });
      expect(aside.querySelector(".list h2")?.textContent).toBe("Today");
    } finally {
      noteServerDate(new Date(Date.now()).toUTCString());
    }
  });

  it("the switcher's menu closes on a press outside it, and when focus leaves it", () => {
    const { aside } = mountSidebar();
    const button = aside.querySelector<HTMLButtonElement>(".mode-button")!;
    button.click();
    flushSync();
    aside.querySelector<HTMLElement>(".list")!.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    flushSync();
    expect(aside.querySelector(".mode-menu")).toBeNull();
    button.click();
    flushSync();
    aside.querySelector(".mode-menu")!.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    flushSync();
    expect(aside.querySelector(".mode-menu")).not.toBeNull();
    button.focus();
    aside.querySelector<HTMLAnchorElement>(".list .title")!.focus();
    flushSync();
    expect(aside.querySelector(".mode-menu")).toBeNull();
  });

  it("the project list says Loading… before its first answer and says so when it failed", () => {
    mountSidebar({ mode: "project", projects: [], projectsStatus: "loading" });
    expect(document.querySelector(".list .empty")?.textContent).toBe("Loading…");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    mountSidebar({ mode: "project", projects: [], projectsStatus: "failed" });
    expect(document.querySelector(".list .empty")?.textContent).toBe("Your projects couldn't be loaded.");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    mountSidebar({ mode: "project", projects: [], projectsStatus: "ready" });
    expect(document.querySelector(".list .empty")?.textContent).toBe("No projects yet");
  });

  it("a project card carries its uploads' one line, live, and none without uploads", () => {
    const { aside } = mountSidebar({ mode: "project" });
    const line = (id: string) =>
      aside.querySelector(`.project-card[href="/p/${id}"] .card-uploads`)?.textContent ?? null;
    expect(line("p1")).toBeNull();
    setUploadStatus("p1", { total: 12, done: 2, active: 10, decisions: 0, failed: 0 });
    flushSync();
    expect(line("p1")).toBe("Uploading 3 of 12");
    expect(line("p2")).toBeNull();
    setUploadStatus("p1", { total: 12, done: 2, active: 8, decisions: 2, failed: 0 });
    flushSync();
    expect(line("p1")).toBe("2 need a decision");
    setUploadStatus("p1", { total: 12, done: 12, active: 0, decisions: 0, failed: 1 });
    flushSync();
    expect(line("p1")).toBe("1 failed");
    setUploadStatus("p1", null);
    flushSync();
    expect(line("p1")).toBeNull();
  });

  it("words the upload line: a decision first, then progress, then failures", () => {
    const status = (extra: object) => ({ total: 3, done: 0, active: 0, decisions: 0, failed: 0, ...extra });
    expect(uploadLine(undefined)).toBeNull();
    expect(uploadLine(status({}))).toBeNull();
    expect(uploadLine(status({ decisions: 1, active: 2, failed: 1 }))).toBe("1 needs a decision");
    expect(uploadLine(status({ active: 2, failed: 1, done: 1 }))).toBe("Uploading 2 of 3");
    expect(uploadLine(status({ active: 1, done: 3 }))).toBe("Uploading 3 of 3");
    expect(uploadLine(status({ failed: 2, done: 3 }))).toBe("2 failed");
  });

  it("Project Mode tints the sidebar and lists projects as cards; the logo goes to the projects", () => {
    const { aside, calls } = mountSidebar({ mode: "project", activeProjectId: "p2" });
    expect(aside.classList.contains("project-mode")).toBe(true);
    expect(aside.querySelector(".brand")?.getAttribute("href")).toBe("/p");
    const cards = [...aside.querySelectorAll<HTMLAnchorElement>(".project-card")];
    expect(cards.map((c) => [c.querySelector(".name-text")?.textContent, c.getAttribute("href")])).toEqual([
      ["Garden", "/p/p1"],
      ["Kitchen", "/p/p2"],
    ]);
    expect(cards.map((c) => c.querySelector(".card-meta")?.textContent)).toEqual([
      "3 chats · 5 min ago",
      "1 chat · 5 min ago",
    ]);
    expect(cards[1].getAttribute("aria-current")).toBe("page");
    expect(aside.querySelector(".row")).toBeNull(); // cards, not chat rows
    cards[0].click();
    aside.querySelector<HTMLAnchorElement>(".brand")!.click();
    expect(calls).toEqual([["project", "p1"], ["mode", "project"]]);
  });

  it("New project is typed inline: Enter creates, a refusal is shown, Escape returns focus", async () => {
    const { aside, calls } = mountSidebar({ mode: "project" });
    aside.querySelector<HTMLButtonElement>('.new[aria-label="New project"]')!.click();
    await vi.waitFor(() => expect(aside.querySelector(".new-project input")).not.toBeNull());
    const input = aside.querySelector<HTMLInputElement>(".new-project input")!;
    expect(document.activeElement).toBe(input);
    input.value = "bad";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    aside.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await vi.waitFor(() =>
      expect(aside.querySelector(".name-error")?.textContent).toBe(
        "Could not create the project — try again.",
      ),
    );
    input.value = "  Porch  ";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    aside.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await vi.waitFor(() => expect(aside.querySelector(".new-project")).toBeNull());
    expect(calls).toEqual([
      ["create", "bad"],
      ["create", "Porch"],
    ]);
    aside.querySelector<HTMLButtonElement>('.new[aria-label="New project"]')!.click();
    await vi.waitFor(() => expect(aside.querySelector(".new-project input")).not.toBeNull());
    aside
      .querySelector(".new-project input")!
      .dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    flushSync();
    expect(aside.querySelector(".new-project")).toBeNull();
    await vi.waitFor(() =>
      expect(document.activeElement).toBe(aside.querySelector('.new[aria-label="New project"]')),
    );
  });

  it("a project card counts the files a chat changed since the owner last looked, after its other lines; none says nothing", () => {
    const { aside } = mountSidebar({
      mode: "project",
      projects: [
        { ...project("p1", "Garden", 3), files_changed_unseen: 3 },
        { ...project("p2", "Kitchen", 1), files_changed_unseen: 0 },
      ] as never,
    });
    const cards = [...aside.querySelectorAll<HTMLAnchorElement>(".project-card")];
    expect(cards.map((card) => card.querySelector(".card-files")?.textContent ?? null)).toEqual([
      "3 files changed by a chat since you last looked",
      null,
    ]);
    expect(cards[0].lastElementChild?.classList.contains("card-files")).toBe(true);
  });

  it("no New project button for a user outside the projects group", () => {
    const { aside } = mountSidebar({ mode: "project", canCreateProjects: false });
    expect(aside.querySelector(".new")).toBeNull();
    expect(aside.querySelectorAll(".project-card")).toHaveLength(2);
  });

  it("in a project: the way back to all projects, its name, New chat in it, its chats", () => {
    const { aside, calls } = mountSidebar({
      mode: "project",
      activeId: "c7",
      drilled: { id: "p1", name: "Garden", chats: [chat("c7", "Beds", "p1"), chat("c8", "Soil", "p1")] },
    });
    const back = aside.querySelector<HTMLAnchorElement>(".back")!;
    expect(back.getAttribute("href")).toBe("/p");
    expect(aside.querySelector(".project-name")?.textContent?.trim()).toBe("Garden");
    expect(aside.querySelector(".project-name")?.getAttribute("href")).toBe("/p/p1");
    /* A chat of it is open, not its page. */
    expect(aside.querySelector(".project-name")?.getAttribute("aria-current")).toBeNull();
    const rows = [...aside.querySelectorAll(".list .title")].map((row) => row.textContent?.trim());
    expect(rows).toEqual(["Beds", "Soil"]);
    expect(aside.querySelector(".row.active .title")?.textContent?.trim()).toBe("Beds");
    aside.querySelector<HTMLButtonElement>('.new[aria-label="New chat in Garden"]')!.click();
    aside.querySelector<HTMLButtonElement>(".list .delete")!.click();
    back.click();
    expect(calls).toEqual([["newchat", "p1"], ["delete", "c7"], ["mode", "project"]]);
  });

  it("a project's chats: the number beside a title two of them share, and only there", () => {
    const numbered = (id: string, title: string, number: number) => ({ ...chat(id, title, "p1"), project_number: number });
    const { aside } = mountSidebar({
      mode: "project",
      activeId: "c5",
      drilled: {
        id: "p1",
        name: "Garden",
        chats: [numbered("c5", "Plan", 5), numbered("c2", "plan", 2), numbered("c3", "Soil", 3)],
      },
    });
    const rows = [...aside.querySelectorAll<HTMLAnchorElement>(".list .title")];
    expect(rows.map((row) => row.textContent?.replace(/\s+/g, " ").trim())).toEqual(["Plan #5", "plan #2", "Soil"]);
    expect(rows.map((row) => row.querySelector(".chat-number")?.textContent ?? null)).toEqual(["#5", "#2", null]);
    expect(rows[0].getAttribute("title")).toBe("Plan #5");
    expect(rows[2].getAttribute("title")).toBe("Soil");
    /* The title still clips on its own, the number kept whole. */
    expect(rows[0].querySelector(".title-text")?.textContent).toBe("Plan");
  });

  it("a project's chats: a static waiting count beside what waits, spoken inside the link and in its tooltip", () => {
    const { aside } = mountSidebar({
      mode: "project",
      activeId: "c5",
      drilled: {
        id: "p1",
        name: "Garden",
        chats: [
          { ...chat("c5", "Plan", "p1"), waiting_requests: 2, waiting_answers: 1 },
          { ...chat("c6", "Soil", "p1"), waiting_answers: 1 },
          chat("c7", "Paths", "p1"),
        ],
      },
    });
    const rows = [...aside.querySelectorAll<HTMLAnchorElement>(".list .title")];
    const pills = rows.map((row) => row.querySelector(".row-waiting"));
    expect(pills.map((pill) => pill?.textContent?.trim() ?? null)).toEqual(["3", "1", null]);
    /* The pill is a mark; the words are the link's own. */
    expect(pills[0]?.getAttribute("aria-hidden")).toBe("true");
    expect(pills[0]?.querySelector("svg")).not.toBeNull();
    expect(rows.map((row) => row.querySelector(".sr-only")?.textContent ?? null)).toEqual([
      ", 2 questions to answer and 1 answer waiting",
      ", 1 answer waiting",
      null,
    ]);
    expect(rows.map((row) => row.getAttribute("title"))).toEqual([
      "Plan · 2 questions to answer · 1 answer waiting",
      "Soil · 1 answer waiting",
      "Paths",
    ]);
    /* The list scrolls, so it is the hidden words' containing block. */
    expect(source).toMatch(/\n  \.list \{[^}]*position: relative;[^}]*overflow-y: auto;/);
  });

  it("control: Simple chats of one title get no number", () => {
    const { aside } = mountSidebar({ conversations: [chat("s1", "Notes"), chat("s2", "Notes")] });
    expect(aside.querySelectorAll(".chat-number")).toHaveLength(0);
    expect([...aside.querySelectorAll(".list .title")].map((row) => row.textContent?.trim())).toEqual(["Notes", "Notes"]);
  });

  it("on the project's own page its name is the current page", () => {
    const { aside } = mountSidebar({
      mode: "project",
      activeProjectId: "p1",
      drilled: { id: "p1", name: "Garden", chats: [] },
    });
    const name = aside.querySelector(".project-name")!;
    expect(name.getAttribute("aria-current")).toBe("page");
    expect(name.classList.contains("active")).toBe(true);
  });

  it("a project's chats loading, none yet, and failed to load", () => {
    mountSidebar({ mode: "project", drilled: { id: "p1", name: "Garden", chats: null } });
    expect(document.querySelector(".list .empty")?.textContent).toBe("Loading…");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    mountSidebar({ mode: "project", drilled: { id: "p1", name: "Garden", chats: [] } });
    expect(document.querySelector(".list .empty")?.textContent).toBe("No chats yet");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    mountSidebar({ mode: "project", drilled: { id: "p1", name: "Garden", chats: [], failed: true } });
    expect(document.querySelector(".list .empty")?.textContent).toBe(
      "This project's chats couldn't be loaded.",
    );
  });
});

/* The live view: a reply running in a chat is a spinner, activity since the
 * owner last saw it a dot, both marks with their words inside the link;
 * the waiting counts follow the feed once it has a snapshot; a project card
 * says what its automatic work is doing; the mode picker counts it in both
 * views. */
describe("Sidebar live marks", () => {
  const chat = (id: string, title: string, extra: Record<string, unknown> = {}) => ({
    id,
    title,
    model: "m",
    endpoint_id: "e",
    system_prompt_name: null,
    project_id: "p1",
    project_number: 1,
    created_at: "2026-09-08T00:00:00Z",
    updated_at: "2026-09-08T00:00:00Z",
    ...extra,
  });
  const project = (id: string, name: string) => ({
    id,
    name,
    created_at: "2026-09-08T00:00:00Z",
    updated_at: "2026-09-08T00:00:00Z",
    last_active: new Date(Date.now() - 5.5 * 60_000).toISOString(),
    chat_count: 2,
  });
  const PLANNER = { id: "c1", number: 1, title: "Planner" };

  function mountSidebar(props: Record<string, unknown> = {}) {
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
        projects: [project("p1", "Garden"), project("p2", "Kitchen")] as never,
        drilled: {
          id: "p1",
          name: "Garden",
          chats: [chat("c1", "Planner", { waiting_requests: 1 }), chat("c2", "Researcher"), chat("c3", "Critic")],
        },
        ...props,
      },
    });
    flushSync();
    return document.querySelector<HTMLElement>(".sidebar")!;
  }

  function feed(event: Record<string, unknown>): void {
    applyEvent(event as FeedEvent);
    flushSync();
  }

  function rows(aside: HTMLElement): HTMLAnchorElement[] {
    return [...aside.querySelectorAll<HTMLAnchorElement>(".list .title")];
  }

  it("a spinner on a chat replying, a dot on one with news, each with its words; nothing elsewhere", () => {
    const aside = mountSidebar();
    feed({ type: "snapshot", projects: {}, chats: { c3: { project: "p1", unread: true } } });
    feed({ type: "turn_started", project: "p1", chat: "c2", origin: "auto", for: { ...PLANNER, kind: "answering" }, generation_id: "g1" });
    const [planner, researcher, critic] = rows(aside);
    expect(planner.querySelector(".row-busy, .row-unread")).toBeNull();
    const spinner = researcher.querySelector(".row-busy")!;
    expect(spinner.getAttribute("aria-hidden")).toBe("true");
    expect(spinner.classList.contains("spinner")).toBe(true);
    expect(researcher.querySelector(".row-unread")).toBeNull();
    expect(researcher.querySelector(".sr-only")?.textContent).toBe(", answering");
    expect(researcher.textContent).toContain("Researcher, answering");
    const dot = critic.querySelector(".row-unread")!;
    expect(dot.getAttribute("aria-hidden")).toBe("true");
    expect(critic.querySelector(".sr-only")?.textContent).toBe(", new activity");
    /* Never a status region per row. */
    expect(aside.querySelectorAll(".list [role='status']")).toHaveLength(0);
    /* The reply ends: the spinner goes, and the news shows once the server says so. */
    feed({ type: "turn_ended", project: "p1", chat: "c2", outcome: "done" });
    expect(researcher.querySelector(".row-busy")).toBeNull();
    feed({ type: "chat", project: "p1", chat: "c2", unread: true, waiting_requests: 0, waiting_answers: 0 });
    expect(researcher.querySelector(".row-unread")).not.toBeNull();
  });

  it("another device's send reads as replying; the open, visible chat never shows a dot", () => {
    setViewing("c2");
    const aside = mountSidebar({ activeId: "c2" });
    feed({ type: "snapshot", projects: {}, chats: { c2: { project: "p1", unread: true }, c1: { project: "p1", busy: "user" } } });
    const [planner, researcher] = rows(aside);
    expect(planner.querySelector(".sr-only")?.textContent).toBe(", replying");
    expect(researcher.querySelector(".row-unread")).toBeNull();
  });

  it("the waiting count follows the feed once it has a snapshot, the list's before", () => {
    const aside = mountSidebar();
    const pill = () => rows(aside)[0].querySelector(".row-waiting")?.textContent?.trim() ?? null;
    expect(pill()).toBe("1");
    feed({ type: "snapshot", projects: {}, chats: {} });
    expect(pill()).toBeNull();
    feed({ type: "chat", project: "p1", chat: "c1", unread: false, waiting_requests: 2, waiting_answers: 1 });
    expect(pill()).toBe("3");
    expect(rows(aside)[0].textContent).toContain("2 questions to answer and 1 answer waiting");
    clearActivity();
    flushSync();
    expect(pill()).toBe("1");
  });

  it("a project card says what its automatic work is doing", () => {
    const aside = mountSidebar({ drilled: null });
    const line = (name: string) =>
      [...aside.querySelectorAll(".project-card")]
        .find((card) => card.textContent?.includes(name))
        ?.querySelector(".card-activity")?.textContent ?? null;
    expect(line("Garden")).toBeNull();
    feed({
      type: "snapshot",
      projects: {
        p1: {
          running: { chat: "c2", title: "Researcher", for: PLANNER, reply: { n: 3, of: 10 }, since: "2026-09-30T00:00:00Z" },
          queued: 2,
        },
        p2: { needs_you: 1 },
      },
      chats: {},
    });
    expect(line("Garden")).toBe("Researcher is answering · 2 waiting");
    expect(line("Kitchen")).toBe("1 needs you");
    feed({
      type: "project",
      project: "p1",
      auto_paused: null,
      paused: [{ chain: "k1", reason: "budget", first_words: "Plan it", used: 10, budget: 10, more: 10 }],
      needs_you: 0,
    });
    expect(line("Garden")).toBe("Researcher is answering · 2 waiting · paused, needs you");
  });

  it("the mode picker counts automatic work in both views, and says it in words", () => {
    const aside = mountSidebar({ mode: "simple", drilled: null, conversations: [] });
    const button = aside.querySelector<HTMLButtonElement>(".mode-button")!;
    expect(button.querySelector(".mode-count")).toBeNull();
    expect(button.getAttribute("aria-label")).toBe("Mode: Simple Mode");
    feed({
      type: "snapshot",
      projects: { p1: { running: { chat: "c2", for: PLANNER, reply: { n: 1, of: 10 }, since: "t" } }, p2: { needs_you: 1 } },
      chats: {},
    });
    const badge = button.querySelector(".mode-count")!;
    expect(badge.textContent).toBe("2");
    expect(badge.getAttribute("aria-hidden")).toBe("true");
    expect(button.getAttribute("aria-label")).toBe("Mode: Simple Mode · Projects: 1 running · 1 needs you");
    button.click();
    flushSync();
    const projectOption = [...aside.querySelectorAll(".mode-option")].find((option) =>
      option.textContent?.includes("Project Mode"),
    )!;
    expect(projectOption.querySelector(".mode-activity")?.textContent).toBe(" · 1 running · 1 needs you");
    const simpleOption = [...aside.querySelectorAll(".mode-option")].find((option) =>
      option.textContent?.includes("Simple Mode"),
    )!;
    expect(simpleOption.querySelector(".mode-activity")).toBeNull();
  });

  it("a Simple chat's row takes its marks too (another device's send, a reply it hasn't seen)", () => {
    const aside = mountSidebar({
      mode: "simple",
      drilled: null,
      conversations: [chat("s1", "Recipes", { project_id: null, project_number: null }), chat("s2", "Taxes", { project_id: null, project_number: null })],
    });
    feed({ type: "snapshot", projects: {}, chats: { s2: { project: null, unread: true } } });
    feed({ type: "turn_started", project: null, chat: "s1", origin: "user", for: null, generation_id: "g1", kind: "send" });
    expect(rows(aside).map((row) => row.textContent?.trim())).toEqual(["Recipes, replying", "Taxes, new activity"]);
    expect(aside.querySelector(".mode-count")).toBeNull();
  });

  it("no mark, count or line without the switcher (Project Mode isn't the user's)", () => {
    const aside = mountSidebar({ showModes: false, drilled: null });
    feed({ type: "snapshot", projects: { p1: { needs_you: 2 } }, chats: {} });
    expect(aside.querySelector(".mode-count")).toBeNull();
  });

  it("the marks are sized in rem, still under reduced motion, and carry no style attribute", () => {
    expect(source).not.toMatch(/\sstyle=/);
    expect(source).toMatch(/\.row-busy \{[^}]*width: 0\.7rem;[^}]*animation: row-spin/);
    expect(source).toMatch(/\.row-unread \{[^}]*width: 0\.5rem;/);
    expect(source).toMatch(/@media \(prefers-reduced-motion: reduce\) \{[\s\S]*\.row-busy \{\s*animation: none;/);
  });
});
