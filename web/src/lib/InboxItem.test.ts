/* One question from another chat waiting for the user: drawn as the
 * transcript draws it (the asker a link, the body plain text), with
 * Answer, Answer with a note… and Dismiss. Answer and Answer with a note…
 * hand the question to the page once and never while busy; Dismiss asks
 * first in a native confirm naming the asker, goes once however often it
 * is pressed, then the question stays marked with nothing to choose and
 * focus on what happened; a question that no longer waited (409) sends the
 * page to refetch and is voiced; a failure in transit says so and keeps
 * the choices. Its number shows only when asked for. The api module is
 * scripted. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import { ApiError, type MailPiece } from "./api";
import { reactive } from "./reactiveForTests.svelte";
import source from "./InboxItem.svelte?raw";

const state = vi.hoisted(() => ({
  dismissed: [] as string[],
  answer: null as null | Error,
  gate: null as null | Promise<void>,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      mail: {
        ...actual.api.mail,
        dismiss: async (id: string) => {
          state.dismissed.push(id);
          if (state.gate !== null) await state.gate;
          if (state.answer !== null) throw state.answer;
          return { id, state: "dismissed", closed_at: "2026-09-30T11:00:00Z" };
        },
      },
    },
  };
});

import InboxItem from "./InboxItem.svelte";

function piece(overrides: Partial<MailPiece> = {}): MailPiece {
  return {
    id: "q1",
    number: 12,
    kind: "request",
    state: "queued",
    hold: null,
    from: { id: "c2", number: 2, title: "Planner" },
    to: { id: "c3", number: 3, title: "Researcher" },
    request_number: null,
    text: "Which plumber did we pick? <b>not markup</b>",
    text_chars: 44,
    created_at: "2026-09-30T10:00:00Z",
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
let calls: { answered: string[]; noted: string[]; dismissed: MailPiece[]; changed: number; spoken: string[] };
const realConfirm = globalThis.confirm;
let asked: string[] = [];
let confirmAnswer = true;

function show(initial: MailPiece, props: Record<string, unknown> = {}): { piece: MailPiece; busy: boolean } {
  const holder = reactive({ piece: initial, busy: false });
  calls = { answered: [], noted: [], dismissed: [], changed: 0, spoken: [] };
  component = mount(InboxItem, {
    target: document.body,
    props: {
      get piece() {
        return holder.piece;
      },
      get busy() {
        return holder.busy;
      },
      chats: [
        { id: "c2", title: "Planner", project_number: 2 },
        { id: "c3", title: "Researcher", project_number: 3 },
      ],
      onanswer: (item: MailPiece) => calls.answered.push(item.id),
      onnote: (item: MailPiece) => calls.noted.push(item.id),
      ondismissed: (item: MailPiece) => {
        calls.dismissed.push(item);
        holder.piece = item;
      },
      onchanged: async () => {
        calls.changed += 1;
      },
      onannounce: (text: string) => calls.spoken.push(text),
      ...props,
    },
  });
  flushSync();
  return holder;
}

function button(name: string): HTMLButtonElement {
  return document.querySelector<HTMLButtonElement>(`.inbox-${name}`)!;
}

function text(node: Element | null | undefined): string {
  return node?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

beforeEach(() => {
  state.dismissed = [];
  state.answer = null;
  state.gate = null;
  asked = [];
  confirmAnswer = true;
  globalThis.confirm = (question?: string) => {
    asked.push(question ?? "");
    return confirmAnswer;
  };
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  globalThis.confirm = realConfirm;
});

describe("InboxItem", () => {
  it("the question as the transcript draws it, the asker a link, the body plain text, three choices", () => {
    show(piece());
    expect(text(document.querySelector(".mail-label"))).toBe("Question from Planner");
    expect(document.querySelector(".mail-from")?.getAttribute("href")).toBe("/c/c2");
    const body = document.querySelector(".mail-body")!;
    expect(body.textContent).toBe("Which plumber did we pick? <b>not markup</b>");
    expect(body.querySelector("b")).toBeNull();
    expect([...document.querySelectorAll(".inbox-actions button")].map((el) => el.textContent)).toEqual([
      "Answer",
      "Answer with a note…",
      "Dismiss",
    ]);
    expect(button("answer").getAttribute("aria-label")).toBe("Answer the question from Planner");
    expect(button("note").getAttribute("aria-label")).toBe("Answer with a note: the question from Planner");
    expect(button("dismiss").getAttribute("aria-label")).toBe("Dismiss the question from Planner");
    expect(document.querySelector(".inbox-tag")).toBeNull();
  });

  it("no number unless two from one chat wait; with one, the label and names carry it", () => {
    show(piece());
    expect(text(document.body)).not.toMatch(/12|#2/);
    unmount(component!);
    document.body.innerHTML = "";
    show(piece(), { numbered: true });
    expect(text(document.querySelector(".mail-label"))).toBe("Question 12 from Planner");
    expect(button("answer").getAttribute("aria-label")).toBe("Answer question 12 from Planner");
  });

  it("Answer and Answer with a note… hand the question over once each", () => {
    show(piece());
    button("answer").click();
    button("note").click();
    expect(calls.answered).toEqual(["q1"]);
    expect(calls.noted).toEqual(["q1"]);
    expect(state.dismissed).toEqual([]);
  });

  it("while busy the answering choices are aria-disabled and do nothing; Dismiss still works", async () => {
    const holder = show(piece());
    holder.busy = true;
    flushSync();
    expect(button("answer").getAttribute("aria-disabled")).toBe("true");
    expect(button("note").getAttribute("aria-disabled")).toBe("true");
    expect(button("answer").hasAttribute("disabled")).toBe(false);
    button("answer").click();
    button("note").click();
    expect(calls).toMatchObject({ answered: [], noted: [] });
    expect(button("dismiss").getAttribute("aria-disabled")).toBeNull();
    button("dismiss").click();
    await until(() => calls.dismissed.length === 1, "dismissed");
  });

  it("Dismiss asks first, naming the asker; declined, nothing is sent", () => {
    confirmAnswer = false;
    show(piece());
    button("dismiss").click();
    expect(asked).toEqual(["Dismiss Planner's question? Planner will be told no answer will come."]);
    expect(state.dismissed).toEqual([]);
    expect(button("answer")).not.toBeNull();
  });

  it("with two from one chat waiting, Dismiss's confirm says which question", () => {
    confirmAnswer = false;
    show(piece(), { numbered: true });
    button("dismiss").click();
    expect(asked).toEqual(["Dismiss question 12 from Planner? Planner will be told no answer will come."]);
    expect(state.dismissed).toEqual([]);
  });

  it("Dismiss goes once while it is out, then the question stays marked with focus on what happened", async () => {
    let release: () => void = () => {};
    state.gate = new Promise<void>((resolve) => (release = resolve));
    show(piece());
    button("dismiss").focus();
    button("dismiss").click();
    flushSync();
    expect(button("dismiss").getAttribute("aria-disabled")).toBe("true");
    expect(button("answer").getAttribute("aria-disabled")).toBe("true");
    button("dismiss").click();
    button("answer").click();
    expect(state.dismissed).toEqual(["q1"]);
    expect(calls.answered).toEqual([]);
    release();
    await until(() => calls.dismissed.length === 1, "the page told");
    expect(calls.dismissed[0]).toMatchObject({ id: "q1", state: "dismissed", text: piece().text });
    await until(() => document.activeElement === document.querySelector(".inbox-tag"), "focus on the tag");
    expect(text(document.querySelector(".inbox-tag"))).toBe("Dismissed: Planner is told no answer will come");
    expect(document.querySelector(".inbox-actions")).toBeNull();
    /* Still visible: the question itself stays. */
    expect(text(document.querySelector(".mail-body"))).toContain("Which plumber");
    expect(calls.spoken).toEqual(["Planner's question was dismissed; Planner will be told."]);
  });

  it("a question that no longer waited (409): the page refetches, and it is voiced", async () => {
    state.answer = new ApiError(409, { error: "not_waiting", state: "delivered" });
    show(piece());
    button("dismiss").click();
    await until(() => calls.changed === 1, "the refetch asked");
    expect(calls.dismissed).toEqual([]);
    expect(calls.spoken).toEqual(["Planner's question was no longer waiting."]);
    expect(document.querySelector(".inbox-error")).toBeNull();
  });

  it("a question gone altogether (404) is taken as no longer waiting, never as a failure", async () => {
    state.answer = new ApiError(404, "mail not found");
    show(piece());
    button("dismiss").click();
    await until(() => calls.changed === 1, "the refetch asked");
    expect(calls.spoken).toEqual(["Planner's question was no longer waiting."]);
    expect(document.querySelector(".inbox-error")).toBeNull();
  });

  it("Project Mode turned off meanwhile: nothing said here, no refetch (the page turns into the off page)", async () => {
    state.answer = new ApiError(403, { error: "project_mode_off", message: "Project Mode is turned off." });
    show(piece());
    button("dismiss").click();
    await until(() => state.dismissed.length === 1, "the request");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(document.querySelector(".inbox-error")).toBeNull();
    expect(calls).toMatchObject({ changed: 0, spoken: [], dismissed: [] });
  });

  it("a failure in transit says so in an alert and keeps the choices", async () => {
    state.answer = new TypeError("Failed to fetch");
    show(piece());
    button("dismiss").click();
    await until(() => document.querySelector(".inbox-error") !== null, "the alert");
    const alert = document.querySelector(".inbox-error")!;
    expect(alert.getAttribute("role")).toBe("alert");
    expect(alert.textContent).toBe("Couldn't dismiss Planner's question; try again.");
    expect(button("dismiss").getAttribute("aria-disabled")).toBeNull();
    expect(calls.dismissed).toEqual([]);
  });

  it("a question that waits again, or can no longer be answered, says why", () => {
    show(piece({ hold: "returned" }));
    expect(text(document.querySelector(".inbox-tag"))).toBe(
      "Waiting again: the reply answering it was stopped or undone",
    );
    expect(button("answer")).not.toBeNull();
    unmount(component!);
    document.body.innerHTML = "";
    show(piece({ state: "withdrawn", from: { id: null, number: 2, title: "Planner" } }));
    expect(text(document.querySelector(".inbox-tag"))).toBe("Planner was deleted, so it needs no answer");
    expect(document.querySelector(".inbox-actions")).toBeNull();
    expect(text(document.querySelector(".mail-label"))).toBe("Question from Planner (deleted)");
  });

  it("never says inbox or chain, in any state, on screen or in a name", () => {
    for (const variant of [
      piece(),
      piece({ hold: "returned" }),
      piece({ state: "dismissed" }),
      piece({ state: "withdrawn" }),
      piece({ state: "answered" }),
    ]) {
      show(variant, { numbered: true });
      const said = [
        text(document.body),
        ...[...document.querySelectorAll("[aria-label]")].map((el) => el.getAttribute("aria-label") ?? ""),
      ].join(" ");
      expect(said).not.toMatch(/inbox|chain|take the chat/i);
      unmount(component!);
      component = null;
      document.body.innerHTML = "";
    }
  });

  it("the answering buttons are described by the page's one sentence (`hint`), saying none of their own; Dismiss isn't", () => {
    show(piece(), { hint: "page-hint" });
    expect(button("answer").getAttribute("aria-describedby")).toBe("page-hint");
    expect(button("note").getAttribute("aria-describedby")).toBe("page-hint");
    expect(button("dismiss").hasAttribute("aria-describedby")).toBe(false);
    expect(document.body.textContent).not.toContain("can read files");
    unmount(component!);
    document.body.innerHTML = "";
    /* Control: no sentence on the page. */
    show(piece());
    expect(button("answer").hasAttribute("aria-describedby")).toBe(false);
  });

  it("CSP and house rules: no style attribute, rem sizes, aria-disabled not disabled", () => {
    expect(source).not.toMatch(/\sstyle=/);
    expect(source).not.toMatch(/font-size:\s*[\d.]+px/);
    expect(source).not.toMatch(/\sdisabled=/);
  });
});
