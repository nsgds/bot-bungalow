/* A project chat's messages where the shell shows the chat itself: its
 * row's static waiting count, and the delete confirm's sentences — titles
 * only, a chat's number where two chats share a title. */
import { describe, expect, it } from "vitest";
import type { MailPiece } from "./api";
import { DELETE_CHAT_QUESTION, DELETE_CHAT_UNCHECKED, deleteChatQuestion, rowWaiting } from "./chatMail";
import type { MentionChat } from "./mentions";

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

describe("rowWaiting", () => {
  it("nothing waiting, or no count from the server, is null", () => {
    expect(rowWaiting({})).toBeNull();
    expect(rowWaiting({ waiting_requests: 0, waiting_answers: 0 })).toBeNull();
    expect(rowWaiting({ waiting_requests: -1, waiting_answers: Number.NaN })).toBeNull();
    expect(rowWaiting({ waiting_requests: "2" as unknown as number })).toBeNull();
  });

  it("counts questions to answer and answers waiting, each in its words", () => {
    expect(rowWaiting({ waiting_requests: 1 })).toEqual({ total: 1, parts: ["1 question to answer"] });
    expect(rowWaiting({ waiting_answers: 1 })).toEqual({ total: 1, parts: ["1 answer waiting"] });
    expect(rowWaiting({ waiting_requests: 2, waiting_answers: 3 })).toEqual({
      total: 5,
      parts: ["2 questions to answer", "3 answers waiting"],
    });
  });
});

describe("deleteChatQuestion", () => {
  it("nothing to name keeps the plain question", () => {
    expect(deleteChatQuestion("Beds", { unsent: [], asked: [], questions: [], waiting: [] }, null)).toBe(DELETE_CHAT_QUESTION);
    expect(deleteChatQuestion("Beds", null, null)).toBe(DELETE_CHAT_QUESTION);
    expect(deleteChatQuestion("Beds", {}, null)).toBe(DELETE_CHAT_QUESTION);
    expect(DELETE_CHAT_QUESTION).toBe("Delete this conversation?");
    expect(DELETE_CHAT_UNCHECKED).toBe(
      "Delete this conversation? What it would do to messages between this project's chats couldn't be checked.",
    );
  });

  it("questions to it: its askers are told", () => {
    const to = { id: "c1", number: 1, title: "Beds" };
    expect(deleteChatQuestion("Beds", { questions: [piece({ to })] }, null)).toBe(
      "Delete “Beds”? Planner's question to it won't be answered; Planner will be told.",
    );
    expect(deleteChatQuestion("Beds", { questions: [piece({ to }), piece({ id: "m2", to })] }, null)).toBe(
      "Delete “Beds”? Planner's 2 questions to it won't be answered; Planner will be told.",
    );
    expect(deleteChatQuestion("Beds", { questions: [piece({ to }), piece({ id: "m2", from: CRITIC, to })] }, null)).toBe(
      "Delete “Beds”? The questions from Planner and Critic to it won't be answered; those chats will be told.",
    );
  });

  it("its questions others started on are taken back; what it sent and what waits for it are named", () => {
    const beds = { id: "c1", number: 1, title: "Beds" };
    expect(
      deleteChatQuestion(
        "Beds",
        {
          asked: [piece({ from: beds, to: RESEARCHER, state: "read" })],
          unsent: [piece({ kind: "note", from: beds, to: CRITIC }), piece({ id: "m9", kind: "note", from: beds, to: RESEARCHER })],
          waiting: [piece({ kind: "answer", from: RESEARCHER, to: beds })],
        },
        null,
      ),
    ).toBe(
      "Delete “Beds”? Its question to Researcher is taken back, though Researcher has started answering it." +
        " Its 2 notes to Critic and Researcher won't arrive." +
        " The answer from Researcher waiting for it won't be read.",
    );
    expect(
      deleteChatQuestion(
        "Beds",
        {
          asked: [piece({ to: RESEARCHER }), piece({ id: "m2", to: CRITIC })],
          unsent: [piece({ kind: "request", to: CRITIC })],
          waiting: [piece({ kind: "notice", from: null }), piece({ id: "m3", kind: "note" })],
        },
        null,
      ),
    ).toBe(
      "Delete “Beds”? Its questions to Researcher and Critic are taken back, though those chats have started answering them." +
        " Its question to Critic won't arrive." +
        " The 2 messages waiting for it won't be read.",
    );
    expect(deleteChatQuestion("Beds", { asked: [piece(), piece({ id: "m2" })] }, null)).toBe(
      "Delete “Beds”? Its 2 questions to Researcher are taken back, though Researcher has started answering them.",
    );
  });

  it("a title two chats share carries its number", () => {
    const chats = [
      { id: "c2", title: "Planner", project_number: 2 },
      { id: "c9", title: "Planner", project_number: 9 },
    ] as MentionChat[];
    expect(deleteChatQuestion("Beds", { questions: [piece()] }, chats)).toBe(
      "Delete “Beds”? Planner #2's question to it won't be answered; Planner #2 will be told.",
    );
  });
});
