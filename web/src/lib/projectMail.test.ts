/* The project page's wording for what waits between its chats: the waiting
 * view read defensively, its count, a question's number, and the sentences
 * of each section — titles only, a chat's number where two chats share a
 * title. */
import { describe, expect, it } from "vitest";
import type { MailPiece } from "./api";
import type { MentionChat } from "./mentions";
import {
  answerSentence,
  answeringOpens,
  answeringSentence,
  numberedPairs,
  waitingCount,
  waitingView,
} from "./projectMail";

const PLANNER = { id: "c2", number: 2, title: "Planner" };
const RESEARCHER = { id: "c3", number: 3, title: "Researcher" };
const CRITIC = { id: "c4", number: 4, title: "Critic" };

function piece(overrides: Partial<MailPiece> = {}): MailPiece {
  return {
    id: "m1",
    number: 7,
    kind: "request",
    state: "queued",
    hold: null,
    from: PLANNER,
    to: RESEARCHER,
    request_number: null,
    text: "What soil?",
    text_chars: 10,
    created_at: "2026-09-30T10:00:00Z",
    ...overrides,
  };
}

describe("waitingView and waitingCount", () => {
  it("reads missing or junk lists as empty", () => {
    expect(waitingView(null)).toEqual({ questions: [], answers: [], answering: [] });
    expect(waitingView({ questions: "x" as unknown as MailPiece[] })).toEqual({ questions: [], answers: [], answering: [] });
    expect(
      waitingView({ answering: [null, { request: piece() }] as unknown as never[] }).answering.map((entry) => entry.request.id),
    ).toEqual(["m1"]);
  });

  it("drops closing answers and reminders from the waiting answers; keeps only questions among the questions", () => {
    const closing = piece({ id: "a2", kind: "answer" });
    const view = waitingView({
      questions: [piece(), piece({ id: "n1", kind: "note" })],
      answers: [piece({ id: "a1", kind: "answer" }), closing, piece({ id: "r1", kind: "notice", reason: "reminder" })],
      answering: [{ request: piece({ id: "q5", state: "read" }), closing: [closing], open: [] }],
    });
    expect(view.questions.map((p) => p.id)).toEqual(["m1"]);
    expect(view.answers.map((p) => p.id)).toEqual(["a1"]);
    expect(waitingCount(view)).toBe(3);
  });

  it("a dismissed question, and one waiting on another chat, don't count", () => {
    const view = waitingView({
      questions: [piece({ state: "dismissed" })],
      answering: [{ request: piece({ id: "q5", state: "read" }), closing: [], open: [piece({ id: "s1", to: CRITIC })] }],
    });
    expect(waitingCount(view)).toBe(0);
  });
});

describe("numberedPairs", () => {
  it("numbers two waiting from one chat in one chat, and only those", () => {
    const set = numberedPairs([
      piece(),
      piece({ id: "m2" }),
      piece({ id: "m3", to: CRITIC }),
      piece({ id: "m4", from: CRITIC }),
      piece({ id: "m5", to: CRITIC, state: "dismissed" }),
    ]);
    expect([...set].sort()).toEqual(["m1", "m2"]);
  });
});

describe("answerSentence and answeringSentence", () => {
  const notice = (reason: string, about: MailPiece["about"] = { ...RESEARCHER, id: null }) =>
    piece({ kind: "notice", from: null, about, to: PLANNER, reason, text: "" });

  it("words answers and notices from the project's side", () => {
    expect(answerSentence(piece({ kind: "answer", from: RESEARCHER, to: PLANNER }), null)).toBe(
      "Researcher answered Planner's question",
    );
    expect(answerSentence(notice("dismissed"), null)).toBe("Planner's question to Researcher was dismissed");
    expect(answerSentence(notice("recipient_deleted"), null)).toBe(
      "Researcher was deleted before answering Planner's question",
    );
    expect(answerSentence(notice("failed:out_of_room"), null)).toBe(
      "Researcher couldn't answer Planner's question: it ran out of room",
    );
    expect(answerSentence(notice("taken_back"), null)).toBe("Researcher's answer to Planner's question was taken back");
    expect(answerSentence(notice("new_reason"), null)).toBe("An update about Planner's question to Researcher");
    expect(answerSentence(notice("new_reason", null), null)).toBe("An update about Planner's question");
    /* A server that puts the notice's chat in `from`. */
    expect(answerSentence(piece({ kind: "notice", from: RESEARCHER, to: PLANNER, reason: "dismissed" }), null)).toBe(
      "Planner's question to Researcher was dismissed",
    );
  });

  it("names a chat by its number only where two chats share its title", () => {
    const chats = [
      { id: "c2", title: "Planner", project_number: 2 },
      { id: "c9", title: "Planner", project_number: 9 },
      { id: "c3", title: "Researcher", project_number: 3 },
    ] as MentionChat[];
    expect(answerSentence(piece({ kind: "answer", from: RESEARCHER, to: PLANNER }), chats)).toBe(
      "Researcher answered Planner #2's question",
    );
  });

  it("says what a question being answered waits on, or that it can be answered now", () => {
    const request = piece({ state: "read" });
    expect(answeringSentence({ request, closing: [], open: [piece({ to: CRITIC })] }, null)).toBe(
      "Researcher is answering Planner's question — waiting on Critic",
    );
    expect(answeringSentence({ request, closing: [piece({ kind: "answer" })], open: [] }, null)).toBe(
      "Researcher is answering Planner's question — the answers it asked for have arrived",
    );
    expect(answeringSentence({ request, closing: [piece({ kind: "notice" })], open: [] }, null)).toBe(
      "Researcher is answering Planner's question — the questions it asked closed without an answer",
    );
    expect(answeringSentence({ request, closing: [], open: [] }, null)).toBe(
      "Researcher is answering Planner's question — nothing it asked for is still open",
    );
  });

  it("opens the chat answering once ready, else each chat waited on (live ones, once each, at most three)", () => {
    const request = piece({ state: "read" });
    expect(answeringOpens({ request, closing: [], open: [] }, null)).toEqual([{ id: "c3", name: "Researcher" }]);
    const others = [
      piece({ to: CRITIC }),
      piece({ to: CRITIC }),
      piece({ to: { id: null, number: 5, title: "Gone" } }),
      piece({ to: PLANNER }),
      piece({ to: { id: "c6", number: 6, title: "Scribe" } }),
      piece({ to: { id: "c7", number: 7, title: "Editor" } }),
    ];
    expect(answeringOpens({ request, closing: [], open: others }, null).map((open) => open.name)).toEqual([
      "Critic",
      "Planner",
      "Scribe",
    ]);
  });
});
