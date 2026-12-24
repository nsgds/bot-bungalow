/* Project Mode's home: the projects as cards (name, chat count, last
 * activity, the files a chat changed since the owner last looked), New
 * project typed inline (a refusal shown, Escape back to the button), and
 * the empty states. */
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
  const oncreate = vi.fn(async (name: string) => {
    if (name === "bad") throw new Error("Could not create the project: at most 100 projects per user.");
  });
  component = mount(ProjectsHome, {
    target: document.body,
    props: { projects: [], canCreate: true, onopen, oncreate, ...props },
  });
  flushSync();
  return { onopen, oncreate };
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

  it("New project is typed inline: a refusal is shown, Escape returns to the button", async () => {
    const { oncreate } = mountHome({});
    expect(document.querySelector(".empty")?.textContent?.trim()).toBe("No projects yet.");
    const newButton = [...document.querySelectorAll("button")].find((b) => b.textContent?.trim() === "New project")!;
    newButton.click();
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector(".create input")));
    const input = document.querySelector<HTMLInputElement>(".create input")!;
    input.value = "bad";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    document.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await vi.waitFor(() =>
      expect(document.querySelector(".error")?.textContent).toBe(
        "Could not create the project: at most 100 projects per user.",
      ),
    );
    input.value = "  Porch ";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    document.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await vi.waitFor(() => expect(document.querySelector(".create")).toBeNull());
    expect(oncreate.mock.calls.map((call) => call[0])).toEqual(["bad", "Porch"]);
    [...document.querySelectorAll("button")].find((b) => b.textContent?.trim() === "New project")!.click();
    await vi.waitFor(() => expect(document.querySelector(".create input")).not.toBeNull());
    document
      .querySelector(".create input")!
      .dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    await vi.waitFor(() =>
      expect(document.activeElement?.textContent?.trim()).toBe("New project"),
    );
  });

  it("says nothing about projects until the list is known", () => {
    mountHome({ projects: null, canCreate: false });
    expect(document.querySelector(".loading")?.textContent).toBe("Loading…");
    expect(document.querySelector(".empty")).toBeNull();
    expect(document.querySelectorAll("button").length).toBe(0);
  });

  it("a list that failed says so rather than claiming there are none", () => {
    mountHome({ projects: [], failed: true });
    expect(document.querySelector(".error")?.textContent).toBe("Your projects couldn't be loaded.");
    expect(document.querySelector(".empty")).toBeNull();
    expect(document.querySelector(".loading")).toBeNull();
    expect([...document.querySelectorAll("button")].map((b) => b.textContent?.trim())).toEqual([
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
    expect([...document.querySelectorAll("button")].length).toBe(0);
    expect(document.querySelector(".empty")?.textContent?.trim()).toBe(
      "No projects yet — creating them isn't enabled for you.",
    );
  });
});
