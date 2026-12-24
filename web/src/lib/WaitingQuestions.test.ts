/* The questions this chat has to answer, above the composer: a block per
 * question waiting here, numbered only where two from one chat wait; a
 * line for each question it is answering whose answers arrived (or that
 * has nothing left to wait for), none for one still waiting on another
 * chat; the strip's target handed to the page with the asker's name and
 * whether the reply is the answer; a Dismiss voiced in the live region;
 * focus a removed question held goes to the next question's first choice,
 * or the page places it. The api module is scripted. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import { ApiError, type AnsweringRequest, type MailPiece } from "./api";
import type { NoteTarget } from "./mailNotices";
import { reactive } from "./reactiveForTests.svelte";
import source from "./WaitingQuestions.svelte?raw";

const state = vi.hoisted(() => ({ answer: null as null | Error }));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      mail: {
        ...actual.api.mail,
        dismiss: async (id: string) => {
          if (state.answer !== null) throw state.answer;
          return { id, state: "dismissed" };
        },
      },
    },
  };
});

import WaitingQuestions from "./WaitingQuestions.svelte";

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
    text: "Which plumber?",
    text_chars: 14,
    created_at: "2026-09-30T10:00:00Z",
    ...overrides,
  };
}

function answeringEntry(overrides: Partial<AnsweringRequest> = {}): AnsweringRequest {
  return {
    request: piece({ id: "r1", number: 9, state: "read", from: { id: "c5", number: 5, title: "Scribe" } }),
    closing: [piece({ id: "a1", kind: "answer", from: { id: "c4", number: 4, title: "Critic" }, request_number: 8 })],
    open: [],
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
let calls: { answered: string[]; sent: string[]; noted: NoteTarget[]; dismissed: string[]; emptied: number };

function show(
  pieces: MailPiece[],
  answering: AnsweringRequest[] = [],
  refetch: MailPiece[] | null = null,
): { pieces: MailPiece[] } {
  const holder = reactive({ pieces });
  calls = { answered: [], sent: [], noted: [], dismissed: [], emptied: 0 };
  component = mount(WaitingQuestions, {
    target: document.body,
    props: {
      get pieces() {
        return holder.pieces;
      },
      answering,
      onanswer: (item: MailPiece) => calls.answered.push(item.id),
      onsendnow: (item: AnsweringRequest) => calls.sent.push(item.request.id),
      onnote: (target: NoteTarget) => calls.noted.push(target),
      ondismissed: (item: MailPiece) => {
        calls.dismissed.push(item.id);
        holder.pieces = holder.pieces.map((row) => (row.id === item.id ? item : row));
      },
      onchanged: async () => {
        if (refetch === null) return;
        await new Promise((resolve) => setTimeout(resolve, 10));
        holder.pieces = refetch;
      },
      onemptied: () => (calls.emptied += 1),
    },
  });
  flushSync();
  return holder;
}

function labels(): string[] {
  return [...document.querySelectorAll(".inbox-item .mail-label")].map(
    (node) => node.textContent?.replace(/\s+/g, " ").trim() ?? "",
  );
}

const realConfirm = globalThis.confirm;

beforeEach(() => {
  state.answer = null;
  globalThis.confirm = () => true;
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  globalThis.confirm = realConfirm;
});

describe("WaitingQuestions", () => {
  it("a block per question; numbers only where two from one chat wait", () => {
    show([
      piece(),
      piece({ id: "q2", number: 14 }),
      piece({ id: "q3", number: 15, from: { id: "c4", number: 4, title: "Critic" } }),
    ]);
    expect(labels()).toEqual(["Question 12 from Planner", "Question 14 from Planner", "Question from Critic"]);
    expect(document.querySelector("ul")?.getAttribute("aria-label")).toBe("Questions waiting for an answer here");
  });

  it("control: one question from each chat — no numbers at all", () => {
    show([piece(), piece({ id: "q3", number: 15, from: { id: "c4", number: 4, title: "Critic" } })]);
    expect(labels()).toEqual(["Question from Planner", "Question from Critic"]);
  });

  it("Answer with a note… hands the page the asker's name and that the reply is the answer", () => {
    show([piece()], [answeringEntry({ open: [piece({ id: "s1", number: 31, to: { id: "c2", number: 2, title: "Planner" } })] })]);
    document.querySelector<HTMLButtonElement>(".inbox-note")!.click();
    document.querySelector<HTMLButtonElement>(".arrived-note")!.click();
    document.querySelector<HTMLButtonElement>(".inbox-answer")!.click();
    document.querySelector<HTMLButtonElement>(".arrived-send")!.click();
    expect(calls.noted).toEqual([
      { id: "q1", asker: "Planner", answers: true },
      { id: "r1", asker: "Scribe", answers: false },
    ]);
    expect(calls.answered).toEqual(["q1"]);
    expect(calls.sent).toEqual(["r1"]);
  });

  it("a question still waiting on another chat with nothing arrived shows no line", () => {
    show([], [answeringEntry({ closing: [], open: [piece({ id: "s1", number: 31, to: { id: "c4", number: 4, title: "Critic" } })] })]);
    expect(document.querySelector(".arrived")).toBeNull();
    expect(document.querySelector(".questions-list")).toBeNull();
    /* The live region stays, so a last Dismiss is still voiced. */
    expect(document.querySelector('[aria-live="polite"]')).not.toBeNull();
  });

  it("a Dismiss is voiced; the question stays, marked", async () => {
    show([piece()]);
    document.querySelector<HTMLButtonElement>(".inbox-dismiss")!.click();
    await until(() => calls.dismissed.length === 1, "dismissed");
    await until(() => document.querySelector(".inbox-tag") !== null, "marked");
    expect(document.querySelector('[aria-live="polite"]')?.textContent).toBe(
      "Planner's question was dismissed; Planner will be told.",
    );
    expect(labels()).toEqual(["Question from Planner"]);
  });

  it("a 409 whose refetch removes the question focus was on: focus goes to the next question, or the page", async () => {
    state.answer = new ApiError(409, { error: "not_waiting", state: "delivered" });
    const second = piece({ id: "q3", number: 15, from: { id: "c4", number: 4, title: "Critic" } });
    show([piece(), second], [], [second]);
    const dismiss = document.querySelector<HTMLButtonElement>(".inbox-dismiss")!;
    dismiss.focus();
    dismiss.click();
    await until(() => document.querySelectorAll(".inbox-item").length === 1, "the refetch landed");
    await until(() => document.activeElement === document.querySelector(".inbox-answer"), "focus on the next");
    expect(document.querySelector('[aria-live="polite"]')?.textContent).toBe(
      "Planner's question was no longer waiting.",
    );
    unmount(component!);
    document.body.innerHTML = "";
    show([piece()], [], []);
    const only = document.querySelector<HTMLButtonElement>(".inbox-dismiss")!;
    only.focus();
    only.click();
    await until(() => calls.emptied === 1, "the page asked to place focus");
  });

  it("CSP and house rules: no style attribute, a positioned scroller", () => {
    expect(source).not.toMatch(/\sstyle=/);
    expect(source).toMatch(/\.questions-list \{[^}]*position: relative;[^}]*overflow-y: auto;/);
  });
});
