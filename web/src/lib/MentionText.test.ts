/* A sent message's mentions as links: the chat's current title opening
 * that chat, the number beside a title two chats share, "(deleted)" for a
 * chat that is gone, and the rest of the text as typed. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { MentionChat } from "./mentions";
import MentionText from "./MentionText.svelte";
import type { Route } from "./router";

const CHATS: MentionChat[] = [
  { id: "c3", project_number: 3, title: "Researcher" },
  { id: "c2", project_number: 2, title: "Planner" },
];

let component: Record<string, unknown> | null = null;

/* Whether the component took a click (the app navigates); the browser's
 * default is prevented after, as jsdom can't navigate. */
function clickTaken(el: Element, init: MouseEventInit = {}): boolean {
  let taken = false;
  const after = (event: Event) => {
    taken = event.defaultPrevented;
    event.preventDefault();
  };
  document.addEventListener("click", after);
  el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...init }));
  document.removeEventListener("click", after);
  return taken;
}

function show(text: string, chats: MentionChat[] | null, onnavigate?: (route: Route) => void): HTMLElement {
  const host = document.createElement("div");
  document.body.append(host);
  component = mount(MentionText, { target: host, props: { text, chats, onnavigate } });
  flushSync();
  return host;
}

beforeEach(() => {
  document.body.innerHTML = "";
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("MentionText", () => {
  it("a mention reads the chat's current title and opens it in the app", () => {
    const onnavigate = vi.fn();
    const host = show("Ask @[#3 Old name] about\nthe plan", CHATS, onnavigate);
    expect(host.textContent).toBe("Ask @Researcher about\nthe plan");
    const link = host.querySelector<HTMLAnchorElement>("a.mention")!;
    expect(link.textContent).toBe("@Researcher");
    expect(link.getAttribute("href")).toBe("/c/c3");
    expect(clickTaken(link)).toBe(true);
    expect(onnavigate).toHaveBeenCalledWith({ kind: "chat", id: "c3" });
  });

  it("a modified click is left to the browser", () => {
    const onnavigate = vi.fn();
    const host = show("@[#3 x]", CHATS, onnavigate);
    const link = host.querySelector("a")!;
    for (const init of [{ ctrlKey: true }, { metaKey: true }, { shiftKey: true }, { button: 1 }]) {
      expect(clickTaken(link, init), JSON.stringify(init)).toBe(false);
    }
    expect(onnavigate).not.toHaveBeenCalled();
  });

  it("a chat deleted since reads its title from the text, unlinked", () => {
    const host = show("see @[#9 Critic]", CHATS);
    expect(host.textContent).toBe("see @Critic (deleted)");
    expect(host.querySelector("a")).toBeNull();
  });

  it("with the list unknown, a mention reads its own title, unlinked and not called deleted", () => {
    const host = show("@[#3 Researcher]", null);
    expect(host.textContent).toBe("@Researcher");
    expect(host.querySelector("a")).toBeNull();
  });

  it("the number beside a title two chats share", () => {
    const host = show("@[#2 Planner]", [...CHATS, { id: "c7", project_number: 7, title: "Planner" }]);
    expect(host.querySelector("a")?.textContent).toBe("@Planner #2");
  });

  it("text without a mention is the text, markup literal", () => {
    const host = show("<i>me@x.com</i> @[3 x]", CHATS);
    expect(host.textContent).toBe("<i>me@x.com</i> @[3 x]");
    expect(host.querySelector("i, a")).toBeNull();
  });

  it("no style attribute; sizes in rem", async () => {
    const source = (await import("./MentionText.svelte?raw")).default;
    expect(source).not.toMatch(/\sstyle=/);
    expect(source).not.toMatch(/font-size:\s*[\d.]+px/);
  });
});
