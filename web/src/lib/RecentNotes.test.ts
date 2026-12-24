/* The project page's Recent notes: read from the recent view of the
 * project's mail, each row who sent it to whom (the names open those
 * chats; a deleted chat reads so, unlinked), its first line, when, and
 * where it stands — waiting, read, or why it wasn't delivered, with the
 * asked wording. Nothing shows before a note has been sent; a failed first
 * read says so; a later read keeps the rows shown until it lands. The api
 * module is scripted. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import { ApiError, type MailPiece } from "./api";
import type { MentionChat } from "./mentions";
import source from "./RecentNotes.svelte?raw";

const state = vi.hoisted(() => ({
  asked: [] as Array<{ id: string; view: string }>,
  answers: [] as Array<MailPiece[] | Error>,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      projects: {
        ...actual.api.projects,
        mail: async (id: string, view: string) => {
          state.asked.push({ id, view });
          const answer = state.answers.shift() ?? [];
          if (answer instanceof Error) throw answer;
          return { view, mail: structuredClone(answer) };
        },
      },
    },
  };
});

import RecentNotes from "./RecentNotes.svelte";

function piece(overrides: Partial<MailPiece> = {}): MailPiece {
  return {
    id: "m1",
    number: 12,
    kind: "note",
    state: "queued",
    hold: null,
    from: { id: "c2", number: 2, title: "Planner" },
    to: { id: "c3", number: 3, title: "Researcher" },
    request_number: null,
    text: "\nThe plan is in notes/plan.md.\nMore below.",
    text_chars: 40,
    created_at: "2026-09-29T10:00:00Z",
    queued_at: new Date(Date.now() - 5 * 60_000).toISOString(),
    ...overrides,
  };
}

async function until(cond: () => boolean, what: string, timeoutMs = 2000): Promise<void> {
  for (let i = 0; i < timeoutMs / 5; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

let component: Record<string, unknown> | null = null;
let navigated: string[] = [];

function show(chats: MentionChat[] | null = null): { load: () => Promise<void> } {
  navigated = [];
  const instance = mount(RecentNotes, {
    target: document.body,
    props: { projectId: "p1", chats, navigate: (path: string) => navigated.push(path) },
  }) as unknown as Record<string, unknown> & { load: () => Promise<void> };
  component = instance;
  flushSync();
  return instance;
}

function rows(): HTMLElement[] {
  return [...document.querySelectorAll<HTMLElement>(".note-row")];
}

function text(node: Element | null | undefined): string {
  return node?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

beforeEach(() => {
  state.asked = [];
  state.answers = [];
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("RecentNotes", () => {
  it("reads the project's recent view and draws each note: who to whom, its first line, when, where it stands", async () => {
    state.answers = [
      [
        piece(),
        piece({
          id: "m2",
          state: "read",
          from: { id: "c3", number: 3, title: "Researcher" },
          to: { id: "c2", number: 2, title: "Planner" },
          text: "Done.",
        }),
      ],
    ];
    show();
    await until(() => rows().length === 2, "the rows");
    expect(state.asked).toEqual([{ id: "p1", view: "recent" }]);
    const section = document.querySelector("section.recent-notes")!;
    expect(section.getAttribute("aria-labelledby")).toBe("recent-notes-title");
    expect(text(document.getElementById("recent-notes-title"))).toBe("Recent notes");
    const [first, second] = rows();
    expect(text(first.querySelector(".note-route"))).toBe("Planner → to Researcher · 5 min ago");
    /* The arrow is for the eye; the words are for the ear. */
    expect(first.querySelector('.note-route [aria-hidden="true"]')?.textContent).toBe(" → ");
    expect(first.querySelector(".note-route .sr-only")?.textContent).toBe(" to ");
    expect(text(first.querySelector(".note-first"))).toBe("The plan is in notes/plan.md.");
    expect(text(first.querySelector(".note-standing"))).toBe("waiting");
    expect(text(second.querySelector(".note-standing"))).toBe("read");
    expect(text(second.querySelector(".note-first"))).toBe("Done.");
  });

  it("the names open their chats in the app; a deleted chat reads so, unlinked", async () => {
    state.answers = [[piece({ to: { id: null, number: 3, title: "Researcher" }, state: "withdrawn" })]];
    show();
    await until(() => rows().length === 1, "the row");
    const links = [...rows()[0].querySelectorAll<HTMLAnchorElement>("a.note-chat")];
    expect(links.map((link) => [link.textContent, link.getAttribute("href")])).toEqual([["Planner", "/c/c2"]]);
    expect(text(rows()[0].querySelector(".note-route"))).toContain("Researcher (deleted)");
    expect(text(rows()[0].querySelector(".note-standing"))).toBe("not delivered (chat deleted)");
    links[0].dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(navigated).toEqual(["/c/c2"]);
    /* A modified click is the browser's. */
    const modified = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ctrlKey: true });
    links[0].addEventListener("click", (event) => event.preventDefault(), { once: true });
    links[0].dispatchEvent(modified);
    expect(navigated).toEqual(["/c/c2"]);
  });

  it("a note sent asking for an answer says it went as a note; Don't send and titles two chats share read so", async () => {
    state.answers = [
      [
        piece({ asked: true }),
        piece({ id: "m2", state: "dismissed", to: { id: "c7", number: 7, title: "Researcher" } }),
      ],
    ];
    show([
      { id: "c2", project_number: 2, title: "Planner" },
      { id: "c3", project_number: 3, title: "Researcher" },
      { id: "c7", project_number: 7, title: "Researcher" },
    ]);
    await until(() => rows().length === 2, "the rows");
    expect(text(rows()[0].querySelector(".note-standing"))).toBe(
      "waiting (asked for an answer before answers existed, so it can't be answered; ask again for one)",
    );
    expect(text(rows()[0].querySelector(".note-route"))).toMatch(/^Planner → to Researcher #3 · /);
    expect(text(rows()[1].querySelector(".note-route"))).toMatch(/^Planner → to Researcher #7 · /);
    expect(text(rows()[1].querySelector(".note-standing"))).toBe("not delivered (you chose Don't send)");
  });

  it("nothing shows before a note was sent; a failed first read says so; a later read keeps the rows", async () => {
    state.answers = [[]];
    show();
    await until(() => state.asked.length === 1, "the read");
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(document.querySelector(".recent-notes")).toBeNull();
    expect(document.querySelector(".notes-error")).toBeNull();
    unmount(component!);
    document.body.innerHTML = "";
    state.answers = [new ApiError(500, "boom")];
    show();
    await until(() => document.querySelector(".notes-error") !== null, "the error");
    expect(text(document.querySelector(".notes-error"))).toBe("Recent notes couldn't be loaded.");
    unmount(component!);
    document.body.innerHTML = "";
    state.answers = [[piece()], new ApiError(500, "boom"), [piece(), piece({ id: "m2", text: "New one." })]];
    const view = show();
    await until(() => rows().length === 1, "the first read");
    await view.load();
    expect(rows()).toHaveLength(1);
    expect(document.querySelector(".notes-error")).toBeNull();
    await view.load();
    await until(() => rows().length === 2, "the refreshed rows");
  });

  it("Project Mode off is the shell's to say: nothing here", async () => {
    state.answers = [new ApiError(403, { error: "project_mode_off" })];
    show();
    await until(() => state.asked.length === 1, "the read");
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(document.querySelector(".notes-error")).toBeNull();
  });

  it("CSP and house rules: no style attribute, rem sizes, a positioned scroller round the hidden words", () => {
    expect(source).not.toMatch(/\sstyle=/);
    expect(source).not.toMatch(/font-size:\s*[\d.]+px/);
    expect(source).toMatch(/\.note-list \{[^}]*position: relative;[^}]*overflow-y: auto;/);
    /* Not the house's de-emphasis class names. */
    expect(source).not.toMatch(/class="(note|meta|status|state|detail)"/);
  });
});
