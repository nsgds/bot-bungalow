/* The project page's waiting sections: read from the waiting view of the
 * project's mail. Questions waiting (who asked whom — the names open those
 * chats — the first words, how long, a tag when one waits again; Open and
 * answer hands the chat and the question to the shell; Dismiss asks first,
 * then keeps the question, marked, its tag focused, and tells the page the
 * counts moved), Answers waiting (what came back and where it goes, with
 * Open), and Waiting on other chats (who is answering whom and what it
 * waits on, with Open where the next click is). A question's number only
 * where two from one chat wait in one chat; a chat's number only where two
 * chats share a title. Nothing shows while nothing waits. The api module
 * is scripted. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import { ApiError, type AnsweringRequest, type MailPiece, type MailWaitingList } from "./api";
import type { MentionChat } from "./mentions";
import source from "./ProjectWaiting.svelte?raw";

const state = vi.hoisted(() => ({
  asked: [] as string[],
  answers: [] as Array<Partial<MailWaitingList> | Error>,
  dismissed: [] as string[],
  dismissAnswer: null as (() => Promise<unknown>) | null,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      projects: {
        ...actual.api.projects,
        waiting: async (id: string) => {
          state.asked.push(id);
          const answer = state.answers.shift() ?? { view: "waiting", questions: [], answers: [], answering: [] };
          if (answer instanceof Error) throw answer;
          return structuredClone(answer);
        },
      },
      mail: {
        ...actual.api.mail,
        dismiss: async (id: string) => {
          state.dismissed.push(id);
          if (state.dismissAnswer !== null) return state.dismissAnswer();
          return { id, state: "dismissed" };
        },
      },
    },
  };
});

import ProjectWaiting from "./ProjectWaiting.svelte";

const PLANNER = { id: "c2", number: 2, title: "Planner" };
const RESEARCHER = { id: "c3", number: 3, title: "Researcher" };
const CRITIC = { id: "c4", number: 4, title: "Critic" };

function question(overrides: Partial<MailPiece> = {}): MailPiece {
  return {
    id: "q1",
    number: 7,
    kind: "request",
    state: "queued",
    hold: null,
    from: PLANNER,
    to: RESEARCHER,
    request_number: null,
    text: "\nWhich soil suits tomatoes?\nMore below.",
    text_chars: 40,
    created_at: "2026-09-30T10:00:00Z",
    queued_at: new Date(Date.now() - 5 * 60_000).toISOString(),
    ...overrides,
  };
}

function answer(overrides: Partial<MailPiece> = {}): MailPiece {
  return question({
    id: "a1",
    number: 9,
    kind: "answer",
    from: RESEARCHER,
    to: PLANNER,
    request_number: 7,
    text: "Loam, well drained.",
    queued_at: new Date(Date.now() - 2 * 60_000).toISOString(),
    ...overrides,
  });
}

function notice(reason: string, overrides: Partial<MailPiece> = {}): MailPiece {
  return question({
    id: `n-${reason}`,
    number: 11,
    kind: "notice",
    from: null,
    about: { ...RESEARCHER, id: null },
    to: PLANNER,
    request_number: 7,
    reason,
    text: "",
    ...overrides,
  });
}

function waiting(parts: Partial<MailWaitingList>): MailWaitingList {
  return { view: "waiting", questions: [], answers: [], answering: [], ...parts };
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
let answered: Array<[string, string]> = [];
let changed = 0;
let counts: number[] = [];

function show(chats: MentionChat[] | null = null): { load: () => Promise<void> } {
  navigated = [];
  answered = [];
  changed = 0;
  counts = [];
  const instance = mount(ProjectWaiting, {
    target: document.body,
    props: {
      projectId: "p1",
      chats,
      navigate: (path: string) => navigated.push(path),
      onanswer: (chatId: string, mailId: string) => answered.push([chatId, mailId]),
      onchanged: () => (changed += 1),
      oncount: (count: number) => counts.push(count),
    },
  }) as unknown as Record<string, unknown> & { load: () => Promise<void> };
  component = instance;
  flushSync();
  return instance;
}

function rows(section: string): HTMLElement[] {
  const heading = [...document.querySelectorAll("h3")].find((h) => h.textContent === section);
  return [...(heading?.closest("section")?.querySelectorAll<HTMLElement>(".waits-row") ?? [])];
}

function text(node: Element | null | undefined): string {
  return node?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

function button(row: HTMLElement, label: string): HTMLButtonElement {
  const found = [...row.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.trim() === label);
  if (found === undefined) throw new Error(`no ${label}`);
  return found;
}

beforeEach(() => {
  state.asked = [];
  state.answers = [];
  state.dismissed = [];
  state.dismissAnswer = null;
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  vi.restoreAllMocks();
});

describe("ProjectWaiting: questions waiting", () => {
  it("reads the project's waiting view and draws each question: who asked whom, its first words, how long", async () => {
    state.answers = [waiting({ questions: [question()] })];
    show();
    await until(() => rows("Questions waiting").length === 1, "the row");
    expect(state.asked).toEqual(["p1"]);
    const section = document.querySelector("section.waits-group")!;
    expect(section.getAttribute("aria-labelledby")).toBe("questions-waiting-title");
    expect(text(document.getElementById("questions-waiting-title"))).toBe("Questions waiting");
    const [row] = rows("Questions waiting");
    expect(text(row.querySelector(".waits-route"))).toBe("Planner → to Researcher · 5 min ago");
    expect([...row.querySelectorAll("a.waits-chat")].map((a) => a.getAttribute("href"))).toEqual(["/c/c2", "/c/c3"]);
    expect(row.querySelector(".waits-route [aria-hidden='true']")?.textContent).toBe(" → ");
    expect(text(row.querySelector(".waits-first"))).toBe("Which soil suits tomatoes?");
    /* A plain waiting question has no tag. */
    expect(row.querySelector(".waits-tag")).toBeNull();
    /* The names route in-app. */
    row.querySelector<HTMLAnchorElement>("a.waits-chat")!.click();
    expect(navigated).toEqual(["/c/c2"]);
  });

  it("Open and answer hands the shell the chat and the question; its name starts with what it shows, then says which", async () => {
    state.answers = [waiting({ questions: [question()] })];
    show();
    await until(() => rows("Questions waiting").length === 1, "the row");
    const open = button(rows("Questions waiting")[0], "Open and answer");
    expect(open.getAttribute("aria-label")).toBe("Open and answer Planner's question, in Researcher");
    /* Label in Name: every button's name starts with its visible text. */
    for (const each of rows("Questions waiting")[0].querySelectorAll("button")) {
      expect(each.getAttribute("aria-label")?.startsWith(each.textContent?.trim() ?? "?"), each.textContent ?? "").toBe(true);
    }
    expect(button(rows("Questions waiting")[0], "Dismiss").getAttribute("aria-label")).toBe(
      "Dismiss the question from Planner to Researcher",
    );
    open.click();
    expect(answered).toEqual([["c3", "q1"]]);
    expect(navigated).toEqual([]);
  });

  it("a question waiting again says why", async () => {
    state.answers = [waiting({ questions: [question({ hold: "returned" })] })];
    show();
    await until(() => rows("Questions waiting").length === 1, "the row");
    expect(text(rows("Questions waiting")[0].querySelector(".waits-tag"))).toBe(
      "Waiting again: the reply answering it was stopped or undone",
    );
  });

  it("Dismiss asks first, naming the asker and the chat it waits in; declined, nothing is sent", async () => {
    state.answers = [waiting({ questions: [question()] })];
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    show();
    await until(() => rows("Questions waiting").length === 1, "the row");
    button(rows("Questions waiting")[0], "Dismiss").click();
    expect(confirm).toHaveBeenCalledWith(
      "Dismiss Planner's question to Researcher? Planner will be told no answer will come.",
    );
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(state.dismissed).toEqual([]);
    expect(changed).toBe(0);
  });

  it("dismissed: the question stays, marked, with nothing to choose; its tag takes focus, the live region says so, the counts move", async () => {
    state.answers = [waiting({ questions: [question()] })];
    vi.spyOn(window, "confirm").mockReturnValue(true);
    show();
    await until(() => counts.at(-1) === 1, "the count");
    const dismiss = button(rows("Questions waiting")[0], "Dismiss");
    dismiss.focus();
    dismiss.click();
    await until(() => rows("Questions waiting")[0].querySelector(".waits-tag") !== null, "the mark");
    const [row] = rows("Questions waiting");
    expect(state.dismissed).toEqual(["q1"]);
    expect(text(row.querySelector(".waits-tag"))).toBe("Dismissed: Planner is told no answer will come");
    expect(row.querySelector("button")).toBeNull();
    await until(() => document.activeElement === row.querySelector(".waits-tag"), "focus on the tag");
    expect(document.querySelector("[aria-live='polite']")?.textContent).toBe(
      "Planner's question was dismissed; Planner will be told.",
    );
    expect(changed).toBe(1);
    expect(counts.at(-1)).toBe(0);
    /* Read again, the server's list stands. */
    expect(state.asked).toEqual(["p1"]);
  });

  it("while a Dismiss is out both choices are aria-disabled and do nothing", async () => {
    state.answers = [waiting({ questions: [question()] })];
    vi.spyOn(window, "confirm").mockReturnValue(true);
    let release: (value: unknown) => void = () => {};
    state.dismissAnswer = () => new Promise((resolve) => (release = resolve));
    show();
    await until(() => rows("Questions waiting").length === 1, "the row");
    const row = rows("Questions waiting")[0];
    button(row, "Dismiss").click();
    flushSync();
    const open = button(row, "Open and answer");
    const dismiss = button(row, "Dismiss");
    expect(open.getAttribute("aria-disabled")).toBe("true");
    expect(dismiss.getAttribute("aria-disabled")).toBe("true");
    open.click();
    dismiss.click();
    expect(answered).toEqual([]);
    expect(state.dismissed).toEqual(["q1"]);
    release({ id: "q1", state: "dismissed" });
    await until(() => rows("Questions waiting")[0].querySelector("button") === null, "settled");
  });

  it("a question no longer waiting (409) is read again, and said", async () => {
    state.answers = [waiting({ questions: [question()] }), waiting({})];
    vi.spyOn(window, "confirm").mockReturnValue(true);
    state.dismissAnswer = async () => {
      throw new ApiError(409, { error: "not_waiting", state: "delivered" });
    };
    show();
    await until(() => rows("Questions waiting").length === 1, "the row");
    button(rows("Questions waiting")[0], "Dismiss").click();
    await until(() => state.asked.length === 2, "the re-read");
    await until(() => document.querySelector(".waits-group") === null, "the list gone");
    expect(document.querySelector("[aria-live='polite']")?.textContent).toBe("Planner's question was no longer waiting.");
    expect(changed).toBe(1);
  });

  it("any other failure says so on the row and keeps the question offered", async () => {
    state.answers = [waiting({ questions: [question()] })];
    vi.spyOn(window, "confirm").mockReturnValue(true);
    state.dismissAnswer = async () => {
      throw new ApiError(502, "bad gateway");
    };
    show();
    await until(() => rows("Questions waiting").length === 1, "the row");
    button(rows("Questions waiting")[0], "Dismiss").click();
    await until(() => rows("Questions waiting")[0].querySelector(".waits-row-error") !== null, "the error");
    const row = rows("Questions waiting")[0];
    expect(row.querySelector(".waits-row-error")?.getAttribute("role")).toBe("alert");
    expect(text(row.querySelector(".waits-row-error"))).toBe("Couldn't dismiss Planner's question; try again.");
    expect(button(row, "Dismiss").getAttribute("aria-disabled")).toBeNull();
    expect(changed).toBe(0);
  });

  it("a question's number shows only where two from one chat wait in the same chat", async () => {
    state.answers = [
      waiting({
        questions: [
          question(),
          question({ id: "q2", number: 8 }),
          question({ id: "q3", number: 12, to: CRITIC }),
        ],
      }),
    ];
    show();
    await until(() => rows("Questions waiting").length === 3, "the rows");
    const routes = rows("Questions waiting").map((row) => text(row.querySelector(".waits-route")).replace(/ · \d+ min ago$/, ""));
    expect(routes).toEqual([
      "Planner → to Researcher · question 7",
      "Planner → to Researcher · question 8",
      "Planner → to Critic",
    ]);
    expect(button(rows("Questions waiting")[0], "Open and answer").getAttribute("aria-label")).toBe(
      "Open and answer question 7 from Planner, in Researcher",
    );
    expect(button(rows("Questions waiting")[0], "Dismiss").getAttribute("aria-label")).toBe(
      "Dismiss question 7 from Planner to Researcher",
    );
    expect(button(rows("Questions waiting")[2], "Open and answer").getAttribute("aria-label")).toBe(
      "Open and answer Planner's question, in Critic",
    );
    /* The confirm names which question, and where. */
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    button(rows("Questions waiting")[1], "Dismiss").click();
    button(rows("Questions waiting")[2], "Dismiss").click();
    expect(confirm.mock.calls.map((call) => call[0])).toEqual([
      "Dismiss question 8 from Planner to Researcher? Planner will be told no answer will come.",
      "Dismiss Planner's question to Critic? Planner will be told no answer will come.",
    ]);
  });

  it("a chat's number shows only beside a title two chats share", async () => {
    state.answers = [waiting({ questions: [question({ to: { id: "c5", number: 5, title: "Planner" } })] })];
    show([
      { id: "c2", title: "Planner", project_number: 2 },
      { id: "c5", title: "Planner", project_number: 5 },
    ] as MentionChat[]);
    await until(() => rows("Questions waiting").length === 1, "the row");
    expect(text(rows("Questions waiting")[0].querySelector(".waits-route"))).toMatch(/^Planner #2 → to Planner #5 · /);
  });
});

describe("ProjectWaiting: answers waiting", () => {
  it("an answer says who answered whose question, its first line, and where it goes, with Open", async () => {
    state.answers = [waiting({ answers: [answer()] })];
    show();
    await until(() => rows("Answers waiting").length === 1, "the row");
    const [row] = rows("Answers waiting");
    expect(text(row.querySelector(".waits-route"))).toBe("Researcher answered Planner's question · 2 min ago");
    expect(text(row.querySelector(".waits-first"))).toBe("Loam, well drained.");
    expect(text(row.querySelector(".waits-tag"))).toBe("Goes with Planner's next message");
    const open = row.querySelector<HTMLAnchorElement>("a.waits-open")!;
    expect(text(open)).toBe("Open Planner");
    expect(open.getAttribute("href")).toBe("/c/c2");
    open.click();
    expect(navigated).toEqual(["/c/c2"]);
  });

  it("the app's notices say what became of the question, from the project's side", async () => {
    state.answers = [
      waiting({
        answers: [
          notice("dismissed"),
          notice("recipient_deleted"),
          notice("failed:model_unavailable"),
          notice("something_new"),
        ],
      }),
    ];
    show();
    await until(() => rows("Answers waiting").length === 4, "the rows");
    expect(rows("Answers waiting").map((row) => text(row.querySelector(".waits-route")).replace(/ · \d+ min ago$/, ""))).toEqual([
      "Planner's question to Researcher was dismissed",
      "Researcher was deleted before answering Planner's question",
      "Researcher couldn't answer Planner's question: its model was unavailable",
      "An update about Planner's question to Researcher",
    ]);
    /* A notice has no body to quote. */
    expect(rows("Answers waiting").every((row) => row.querySelector(".waits-first") === null)).toBe(true);
  });

  it("an answer that closes a question a chat is answering shows with that question, never among the answers", async () => {
    const closing = answer({ id: "a2", from: CRITIC, to: RESEARCHER });
    state.answers = [
      waiting({
        answers: [answer(), closing],
        answering: [{ request: question({ state: "read" }), closing: [closing], open: [] }],
      }),
    ];
    show();
    await until(() => rows("Waiting on other chats").length === 1, "the rows");
    expect(rows("Answers waiting").map((row) => row.dataset.mailId)).toEqual(["a1"]);
    expect(counts.at(-1)).toBe(2);
  });
});

describe("ProjectWaiting: waiting on other chats", () => {
  const entry = (parts: Partial<AnsweringRequest>): AnsweringRequest => ({
    request: question({ state: "read" }),
    closing: [],
    open: [],
    ...parts,
  });

  it("who is answering whom and what it waits on, with Open on each chat waited on", async () => {
    state.answers = [
      waiting({
        answering: [
          entry({
            open: [
              question({ id: "s1", from: RESEARCHER, to: CRITIC }),
              question({ id: "s2", from: RESEARCHER, to: PLANNER }),
            ],
          }),
        ],
      }),
    ];
    show();
    await until(() => rows("Waiting on other chats").length === 1, "the row");
    const [row] = rows("Waiting on other chats");
    expect(text(row.querySelector(".waits-route"))).toBe(
      "Researcher is answering Planner's question — waiting on Critic and Planner",
    );
    expect(text(row.querySelector(".waits-first"))).toBe("Which soil suits tomatoes?");
    expect([...row.querySelectorAll("a.waits-open")].map((a) => [text(a), a.getAttribute("href")])).toEqual([
      ["Open Critic", "/c/c4"],
      ["Open Planner", "/c/c2"],
    ]);
    /* Its click is the other chat's: not counted here. */
    expect(counts.at(-1)).toBe(0);
  });

  it("once its answers are in, Open goes to the chat answering, and it counts", async () => {
    state.answers = [
      waiting({
        answering: [
          entry({ closing: [answer({ id: "a2", from: CRITIC, to: RESEARCHER })] }),
          entry({
            request: question({ id: "q9", state: "read", from: CRITIC }),
            closing: [notice("dismissed", { id: "n9", to: RESEARCHER, about: CRITIC })],
          }),
          entry({ request: question({ id: "q10", state: "read", from: CRITIC, to: PLANNER }) }),
        ],
      }),
    ];
    show();
    await until(() => rows("Waiting on other chats").length === 3, "the rows");
    expect(rows("Waiting on other chats").map((row) => text(row.querySelector(".waits-route")))).toEqual([
      "Researcher is answering Planner's question — the answers it asked for have arrived",
      "Researcher is answering Critic's question — the questions it asked closed without an answer",
      "Planner is answering Critic's question — nothing it asked for is still open",
    ]);
    expect(rows("Waiting on other chats").map((row) => text(row.querySelector("a.waits-open")))).toEqual([
      "Open Researcher",
      "Open Researcher",
      "Open Planner",
    ]);
    expect(counts.at(-1)).toBe(3);
  });
});

describe("ProjectWaiting: the whole", () => {
  it("nothing shows while nothing waits, and the count is 0", async () => {
    show();
    await until(() => state.asked.length === 1, "the read");
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(document.querySelector(".waits-group")).toBeNull();
    expect(document.querySelector(".waits-error")).toBeNull();
    expect(counts.at(-1)).toBe(0);
  });

  it("counts every click waiting: questions to answer, answers, and questions whose answers are in", async () => {
    state.answers = [
      waiting({
        questions: [question(), question({ id: "q2", number: 8, to: CRITIC })],
        answers: [answer()],
        answering: [{ request: question({ id: "q5", state: "read" }), closing: [], open: [] }],
      }),
    ];
    show();
    await until(() => counts.at(-1) === 4, "the count");
    const headings = [...document.querySelectorAll("h3")].map((h) => h.textContent);
    expect(headings).toEqual(["Questions waiting", "Answers waiting", "Waiting on other chats"]);
  });

  it("a failed first read says so; Project Mode off says nothing; a later read keeps the rows until it lands", async () => {
    state.answers = [new ApiError(502, "bad gateway")];
    show();
    await until(() => document.querySelector(".waits-error") !== null, "the error");
    expect(text(document.querySelector(".waits-error"))).toBe("What's waiting in this project couldn't be loaded.");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";

    state.answers = [new ApiError(403, { error: "project_mode_off", message: "off" })];
    show();
    await until(() => state.asked.length === 2, "the read");
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(document.querySelector(".waits-error")).toBeNull();
    unmount(component!);
    component = null;
    document.body.innerHTML = "";

    state.answers = [waiting({ questions: [question()] })];
    const again = show();
    await until(() => rows("Questions waiting").length === 1, "the row");
    let release: () => void = () => {};
    const gate = new Promise<void>((resolve) => (release = resolve));
    state.answers = [waiting({ questions: [question(), question({ id: "q2", to: CRITIC })] })];
    const reading = (async () => {
      await gate;
      await again.load();
    })();
    expect(rows("Questions waiting")).toHaveLength(1);
    release();
    await reading;
    flushSync();
    expect(rows("Questions waiting")).toHaveLength(2);
  });

  it("a missing list in the server's answer reads as empty", async () => {
    state.answers = [{ view: "waiting", questions: [question()] } as Partial<MailWaitingList>];
    show();
    await until(() => rows("Questions waiting").length === 1, "the row");
    expect(document.querySelectorAll(".waits-group")).toHaveLength(1);
  });

  it("no style attribute, sizes in rem, and a positioned scroller", () => {
    expect(source).not.toMatch(/\sstyle=/);
    const styles = source.slice(source.indexOf("<style>"));
    expect(styles).not.toMatch(/(font-size|padding|margin|gap|max-height):[^;]*\d+px/);
    expect(styles).toMatch(/\.waits-list \{[^}]*position: relative;[^}]*overflow-y: auto;/);
  });
});
