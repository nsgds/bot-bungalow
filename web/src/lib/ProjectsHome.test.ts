/* Project Mode's home: the projects as cards (name, chat count, last
 * activity, the files a chat changed since the owner last looked), New
 * project as a link to its own page, and the empty states. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { Project } from "./api";
import ProjectsHome from "./ProjectsHome.svelte";

let component: Record<string, unknown> | null = null;

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

function project(id: string, name: string, chats: number): Project {
  return {
    id,
    name,
    created_at: "2026-09-20T00:00:00Z",
    updated_at: "2026-09-20T00:00:00Z",
    last_active: new Date(Date.now() - 5.5 * 60_000).toISOString(),
    chat_count: chats,
  };
}

function mountHome(props: Record<string, unknown>) {
  const onopen = vi.fn();
  const onnew = vi.fn();
  component = mount(ProjectsHome, {
    target: document.body,
    props: { projects: [], canCreate: true, onopen, onnew, ...props },
  });
  flushSync();
  return { onopen, onnew };
}

describe("ProjectsHome", () => {
  it("shows each project as a card linking to its page", () => {
    const { onopen } = mountHome({ projects: [project("p1", "Garden", 3), project("p2", "Kitchen", 1)] });
    const cards = [...document.querySelectorAll<HTMLAnchorElement>(".card")];
    expect(cards.map((c) => c.getAttribute("href"))).toEqual(["/p/p1", "/p/p2"]);
    expect(cards.map((c) => c.querySelector(".name-text")?.textContent)).toEqual(["Garden", "Kitchen"]);
    expect(cards.map((c) => c.querySelector(".card-meta")?.textContent?.split(" · ")[0])).toEqual([
      "3 chats",
      "1 chat",
    ]);
    cards[1].click();
    expect(onopen).toHaveBeenCalledWith("p2");
  });

  it("New project is a link to its own page", () => {
    const { onnew } = mountHome({});
    expect(document.querySelector(".empty")?.textContent?.trim()).toBe("No projects yet.");
    const link = document.querySelector<HTMLAnchorElement>(".new-link")!;
    expect(link.textContent?.trim()).toBe("New project");
    expect(link.getAttribute("href")).toBe("/p/new");
    expect(document.querySelector("form")).toBeNull();
    link.click();
    expect(onnew).toHaveBeenCalledOnce();
  });

  it("says nothing about projects until the list is known", () => {
    mountHome({ projects: null, canCreate: false });
    expect(document.querySelector(".loading")?.textContent).toBe("Loading…");
    expect(document.querySelector(".empty")).toBeNull();
    expect(document.querySelectorAll("button, .new-link").length).toBe(0);
  });

  it("a list that failed says so rather than claiming there are none", () => {
    mountHome({ projects: [], failed: true });
    expect(document.querySelector(".error")?.textContent).toBe("Your projects couldn't be loaded.");
    expect(document.querySelector(".empty")).toBeNull();
    expect(document.querySelector(".loading")).toBeNull();
    expect([...document.querySelectorAll(".new-link")].map((b) => b.textContent?.trim())).toEqual([
      "New project",
    ]);
  });

  it("a card's meta is its chat count and when it was last active", () => {
    mountHome({ projects: [project("p1", "Garden", 3)] });
    expect(document.querySelector(".card-meta")?.textContent).toBe("3 chats · 5 min ago");
  });

  it("a card counts the files a chat changed since the owner last looked; none, or an older server, says nothing", () => {
    mountHome({
      projects: [
        { ...project("p1", "Garden", 3), files_changed_unseen: 2 },
        { ...project("p2", "Kitchen", 1), files_changed_unseen: 1 },
        { ...project("p3", "Shed", 1), files_changed_unseen: 0 },
        project("p4", "Attic", 1),
      ],
    });
    const cards = [...document.querySelectorAll<HTMLElement>(".card")];
    const lines = cards.map((card) => card.querySelector(".card-files"));
    expect(lines.map((line) => line?.textContent ?? null)).toEqual([
      "2 files changed by a chat since you last looked",
      "1 file changed by a chat since you last looked",
      null,
      null,
    ]);
    /* Seen: "2 files changed"; the rest is for a screen reader. */
    const seen = lines[0]!.cloneNode(true) as HTMLElement;
    seen.querySelectorAll(".sr-only").forEach((node) => node.remove());
    expect(seen.textContent).toBe("2 files changed");
    expect(cards[0].querySelector(".card-files")?.previousElementSibling?.classList.contains("card-meta")).toBe(true);
  });

  it("a user who may not create projects gets no button and says why when empty", () => {
    mountHome({ canCreate: false });
    expect(document.querySelectorAll("button, .new-link").length).toBe(0);
    expect(document.querySelector(".empty")?.textContent?.trim()).toBe(
      "No projects yet — creating them isn't enabled for you.",
    );
  });

  it("a locked project's card shows its name and a lock; a sealed name reads Locked project", () => {
    mountHome({
      projects: [
        { ...project("p1", "Vault", 2), encrypted: true, locked: true },
        { ...project("p3", "", 2), name: null, encrypted: true, locked: true },
        project("p2", "Kitchen", 1),
      ],
    });
    const cards = [...document.querySelectorAll<HTMLAnchorElement>(".card")];
    expect(cards.map((c) => c.querySelector(".name-text")?.textContent)).toEqual([
      "Vault",
      "Locked project",
      "Kitchen",
    ]);
    expect(cards[0].querySelector("svg")).not.toBeNull();
  });
});

