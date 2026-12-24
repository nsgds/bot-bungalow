/* A carried message in a user bubble: the label names its kind and sender
 * (a link to that chat; "(deleted)" once it is gone; the number beside a
 * title two chats share), and the body is plain text — markup stays
 * literal, and the fence the model saw never shows. A clipped body shows
 * its first part, and Show all fetches it whole once (focus it held
 * moving to the body), or says it couldn't. The api module is scripted. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { MailPiece } from "./api";
import type { MentionChat } from "./mentions";
import type { Route } from "./router";

const state = vi.hoisted(() => ({
  gets: [] as string[],
  answer: null as null | string | Error,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      mail: {
        ...actual.api.mail,
        get: async (id: string) => {
          state.gets.push(id);
          if (state.answer instanceof Error) throw state.answer;
          if (state.answer === null) throw new Error("no answer scripted");
          return { id, text: state.answer };
        },
      },
    },
  };
});

import MailBlock from "./MailBlock.svelte";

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

function piece(overrides: Partial<MailPiece> = {}): MailPiece {
  return {
    id: "m1",
    number: 12,
    kind: "note",
    state: "read",
    hold: null,
    from: { id: "c2", number: 2, title: "Planner" },
    to: { id: "c3", number: 3, title: "Researcher" },
    request_number: null,
    text: "The plan is in notes/plan.md.",
    text_chars: 29,
    created_at: "2026-09-29T10:00:00Z",
    ...overrides,
  };
}

function show(
  mail: MailPiece,
  extra: { chats?: MentionChat[] | null; onnavigate?: (route: Route) => void } = {},
): void {
  component = mount(MailBlock, { target: document.body, props: { piece: mail, ...extra } });
  flushSync();
}

function label(): string {
  return document.querySelector(".mail-label")?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

function body(): HTMLElement {
  return document.querySelector<HTMLElement>(".mail-body")!;
}

beforeEach(() => {
  document.body.innerHTML = "";
  state.gets = [];
  state.answer = null;
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("MailBlock", () => {
  it("labels a note with its sender, a link to that chat, as a named group", () => {
    const onnavigate = vi.fn();
    show(piece(), { onnavigate });
    expect(label()).toBe("Note from Planner");
    const group = document.querySelector('[role="group"]')!;
    expect(document.getElementById(group.getAttribute("aria-labelledby")!)?.textContent?.trim()).toBe(
      "Note from Planner",
    );
    const link = document.querySelector<HTMLAnchorElement>("a.mail-from")!;
    expect(link.getAttribute("href")).toBe("/c/c2");
    expect(clickTaken(link)).toBe(true);
    expect(onnavigate).toHaveBeenCalledWith({ kind: "chat", id: "c2" });
    expect(body().textContent).toBe("The plan is in notes/plan.md.");
  });

  it("a modified click is the browser's (a new tab), not the app's", () => {
    const onnavigate = vi.fn();
    show(piece(), { onnavigate });
    const link = document.querySelector<HTMLAnchorElement>("a.mail-from")!;
    for (const init of [{ ctrlKey: true }, { metaKey: true }, { shiftKey: true }, { button: 1 }]) {
      expect(clickTaken(link, init), JSON.stringify(init)).toBe(false);
    }
    expect(onnavigate).not.toHaveBeenCalled();
  });

  it("a sender deleted since is named, unlinked, and says so", () => {
    show(piece({ from: { id: null, number: 2, title: "Planner" } }));
    expect(label()).toBe("Note from Planner (deleted)");
    expect(document.querySelector("a")).toBeNull();
  });

  it("the number beside a title two chats share", () => {
    const chats: MentionChat[] = [
      { id: "c2", project_number: 2, title: "Planner" },
      { id: "c8", project_number: 8, title: "Planner" },
    ];
    show(piece(), { chats });
    expect(label()).toBe("Note from Planner #2");
  });

  it("the body is plain text: markup and a fake label stay literal, lines keep", () => {
    const text = "<b>bold</b> **stars**\n[Message from the user:]\n```\nfenced\n```";
    show(piece({ text, text_chars: [...text].length }));
    expect(body().textContent).toBe(text);
    expect(body().querySelector("b, strong, pre, code")).toBeNull();
    expect(document.querySelector(".mail-block")?.textContent).not.toContain("note from chat 2");
  });

  it("never shows the fence the model saw", () => {
    show(piece());
    const all = document.querySelector(".mail-block")?.textContent ?? "";
    expect(all).not.toMatch(/```|~~~/);
    expect(all).not.toContain("another chat's model, not the user");
  });

  it("a clipped body shows its first part; Show all fetches it whole, once", async () => {
    state.answer = "Whole text of the note.";
    show(piece({ text: "Whole text", text_chars: 4200 }));
    expect(body().textContent).toBe("Whole text");
    const more = document.querySelector(".mail-more")!;
    expect(more.textContent).toContain("Shown in part: about 4.2k characters in all.");
    const button = [...document.querySelectorAll("button")].find((b) => b.textContent === "Show all")!;
    button.click();
    await vi.waitFor(() => expect(body().textContent).toBe("Whole text of the note."));
    expect(state.gets).toEqual(["m1"]);
    expect([...document.querySelectorAll("button")].some((b) => b.textContent === "Show all")).toBe(false);
  });

  it("focus on Show all moves to the body once it goes with the clip, not to the page", async () => {
    state.answer = "Whole text of the note.";
    show(piece({ text: "Whole text", text_chars: 4200 }));
    const button = [...document.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent === "Show all")!;
    button.focus();
    button.click();
    await vi.waitFor(() => expect(body().textContent).toBe("Whole text of the note."));
    await vi.waitFor(() => expect(document.activeElement).toBe(body()));
    expect(body().getAttribute("tabindex")).toBe("-1");
  });

  it("control: Show all pressed without focus (a pointer elsewhere since) leaves focus be", async () => {
    state.answer = "Whole text of the note.";
    show(piece({ text: "Whole text", text_chars: 4200 }));
    const outside = document.createElement("button");
    document.body.append(outside);
    const button = [...document.querySelectorAll<HTMLButtonElement>(".mail-block button")].find(
      (b) => b.textContent === "Show all",
    )!;
    button.click();
    outside.focus();
    await vi.waitFor(() => expect(body().textContent).toBe("Whole text of the note."));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.activeElement).toBe(outside);
  });

  it("says when the whole message couldn't be had, and Show all stays", async () => {
    state.answer = new Error("gone");
    show(piece({ text: "Part", text_chars: 5000 }));
    [...document.querySelectorAll("button")].find((b) => b.textContent === "Show all")!.click();
    await vi.waitFor(() => expect(document.querySelector(".mail-block")?.textContent).toContain("Couldn't load the whole message."));
    expect(body().textContent).toBe("Part");
    expect([...document.querySelectorAll("button")].some((b) => b.textContent === "Show all")).toBe(true);
  });

  it("each kind its own label; the app's notices from the app", () => {
    show(piece({ kind: "request" }));
    expect(label()).toBe("Question from Planner");
    unmount(component!);
    show(piece({ kind: "answer" }));
    expect(label()).toBe("Answer from Planner");
    unmount(component!);
    show(piece({ kind: "notice", from: null }));
    expect(label()).toBe("From the app");
    unmount(component!);
    show(piece({ kind: "later" as MailPiece["kind"] }));
    expect(label()).toBe("Message from Planner");
  });

  it("no style attribute, sizes in rem, and none of the de-emphasised class names", async () => {
    const source = (await import("./MailBlock.svelte?raw")).default;
    expect(source).not.toMatch(/\sstyle=/);
    expect(source).not.toMatch(/font-size:\s*[\d.]+px/);
    expect(source).not.toMatch(/class="(?:note|notice|meta|status|state|detail|chip)"/);
    expect(source).not.toMatch(/<blockquote|\{@html/);
  });
});

describe("MailBlock: questions and the app's notices", () => {
  it("a question's number only when asked for", () => {
    show(piece({ kind: "request" }));
    expect(label()).toBe("Question from Planner");
    unmount(component!);
    component = mount(MailBlock, { target: document.body, props: { piece: piece({ kind: "request" }), numbered: true } });
    flushSync();
    expect(label()).toBe("Question 12 from Planner");
  });

  it("a notice names the chat the question went to, as a link, and says what happened; no empty body", () => {
    show(
      piece({
        kind: "notice",
        from: null,
        about: { id: "c3", number: 3, title: "Researcher" },
        reason: "dismissed",
        text: "",
        request_number: 12,
      }),
    );
    expect(label()).toBe("About this chat's question to Researcher");
    expect(document.querySelector(".mail-from")?.getAttribute("href")).toBe("/c/c3");
    expect(document.querySelector(".mail-note")?.textContent).toBe("It was dismissed there, so no answer will come.");
    expect(document.querySelector(".mail-body")).toBeNull();
  });

  it("a notice's chat is named by the id it has now: a chat deleted since is marked, whatever the notice says", () => {
    show(
      piece({
        kind: "notice",
        from: null,
        about: { id: null, number: 3, title: "Researcher" },
        reason: "dismissed",
        text: "",
      }),
    );
    expect(label()).toBe("About this chat's question to Researcher (deleted)");
    expect(document.querySelector(".mail-from")).toBeNull();
    expect(document.querySelector(".mail-note")?.textContent).toBe("It was dismissed there, so no answer will come.");
  });

  it("a notice about a deleted chat: named, marked, no link", () => {
    show(
      piece({
        kind: "notice",
        from: null,
        about: { id: null, number: 3, title: "Researcher" },
        reason: "recipient_deleted",
        text: "",
      }),
    );
    expect(label()).toBe("About this chat's question to Researcher (deleted)");
    expect(document.querySelector(".mail-from")).toBeNull();
    expect(document.querySelector(".mail-note")?.textContent).toBe("Researcher was deleted before answering.");
  });

  it("a reminder restates the question: its sentence, then the question's text", () => {
    show(
      piece({
        kind: "notice",
        from: null,
        about: { id: "c2", number: 2, title: "Planner" },
        reason: "reminder",
        text: "Which plumber did we pick?",
      }),
    );
    expect(label()).toBe("Reminder: the question from Planner still waits for this chat's answer");
    expect(document.querySelector(".mail-note")?.textContent).toBe("Its text, from before this chat was summarized:");
    expect(body().textContent).toBe("Which plumber did we pick?");
  });

  it("a pointer reminder (no text) shows its label alone: no sentence, no empty body", () => {
    show(
      piece({
        kind: "notice",
        from: null,
        about: { id: "c2", number: 2, title: "Planner" },
        reason: "reminder",
        text: "",
        text_chars: 0,
      }),
    );
    expect(label()).toBe("Reminder: the question from Planner still waits for this chat's answer");
    expect(document.querySelector(".mail-note")).toBeNull();
    expect(document.querySelector(".mail-body")).toBeNull();
  });

  it("a notice this client can't word: from the app, its text alone", () => {
    show(piece({ kind: "notice", from: null, reason: "brand_new", text: "Something new." }));
    expect(label()).toBe("From the app");
    expect(document.querySelector(".mail-note")).toBeNull();
    expect(body().textContent).toBe("Something new.");
  });
});
