/* How the client words questions between chats: a waiting question's
 * label (its number only where two from one chat wait) and tag, whether it
 * can still be answered, the app's notices (by what they say, the chat
 * they are about from `about` or else `from`), a question's chip as its
 * sender sees it, the line under a reply that answered one, and the words
 * around the composer — the answers waiting line, the strip, the "answers
 * have arrived" line, Dismiss's confirm, and what Stop and Undo say about
 * questions. Titles only; a chat's number only where two chats share a
 * title. */
import { describe, expect, it } from "vitest";
import type { AnsweringRequest, MailPiece, Message, UndoMail } from "./api";
import {
  answerable,
  answeredLines,
  failureReason,
  labelParts,
  noticeLabel,
  noticeSentence,
  numberedQuestions,
  questionLabel,
  questionTag,
  sentLabel,
  sentState,
} from "./mail";
import {
  answerLaterNotice,
  answerStripText,
  arrivedLine,
  askedFor,
  closingSentences,
  dismissQuestion,
  hasUndoMail,
  mailDoesNotFit,
  REQUEST_UNAVAILABLE_NOTICE,
  stopMailSentences,
  stopQuestionSentence,
  undoMailSentences,
  waitingLine,
} from "./mailNotices";
import type { MentionChat } from "./mentions";

function piece(overrides: Partial<MailPiece> = {}): MailPiece {
  return {
    id: "m1",
    number: 12,
    kind: "request",
    state: "queued",
    hold: null,
    from: { id: "c2", number: 2, title: "Planner" },
    to: { id: "c3", number: 3, title: "Researcher" },
    request_number: null,
    text: "Which plumber did we pick?",
    text_chars: 26,
    created_at: "2026-09-30T10:00:00Z",
    ...overrides,
  };
}

const party = (number: number, title: string, id: string | null = `c${number}`) => ({ id, number, title });

const CHATS: MentionChat[] = [
  { id: "c2", title: "Planner", project_number: 2 },
  { id: "c3", title: "Researcher", project_number: 3 },
  { id: "c4", title: "Critic", project_number: 4 },
];

/* Two chats called "Planner". */
const CLASH: MentionChat[] = [...CHATS, { id: "c5", title: "Planner", project_number: 5 }];

describe("a waiting question's label and number", () => {
  it("'Question from' with no number; the number only when asked for", () => {
    expect(questionLabel(piece(), false)).toBe("Question from");
    expect(questionLabel(piece(), true)).toBe("Question 12 from");
  });

  it("numbered only where two or more from one chat still wait", () => {
    const pieces = [
      piece({ id: "a" }),
      piece({ id: "b", number: 14 }),
      piece({ id: "c", number: 15, from: party(4, "Critic") }),
      /* Dismissed: no longer waiting, so it makes no pair. */
      piece({ id: "d", number: 16, from: party(4, "Critic"), state: "dismissed" }),
    ];
    expect([...numberedQuestions(pieces)].sort()).toEqual(["a", "b"]);
    expect(numberedQuestions([piece()]).size).toBe(0);
    /* A deleted asker is told apart by its number. */
    const gone = [piece({ id: "x", from: party(7, "Old", null) }), piece({ id: "y", from: party(8, "Old", null) })];
    expect(numberedQuestions(gone).size).toBe(0);
  });

  it("the label's parts per kind; a request uses the question wording", () => {
    expect(labelParts(piece())).toEqual({ before: "Question from ", party: party(2, "Planner"), after: "" });
    expect(labelParts(piece(), true).before).toBe("Question 12 from ");
    expect(labelParts(piece({ kind: "answer" })).before).toBe("Answer from ");
    expect(labelParts(piece({ kind: "note" })).before).toBe("Note from ");
  });
});

describe("whether a question can still be answered, and its tag", () => {
  it("answerable only while queued, and never a note asked before requests existed", () => {
    expect(answerable(piece())).toBe(true);
    expect(answerable(piece({ hold: "returned" }))).toBe(true);
    for (const state of ["pending", "delivered", "read", "answered", "dismissed", "withdrawn"] as const) {
      expect(answerable(piece({ state }))).toBe(false);
    }
    expect(answerable(piece({ kind: "note", asked: true }))).toBe(false);
    expect(answerable(piece({ asked: true }))).toBe(false);
  });

  it("a plain waiting question has no tag; every other case says why", () => {
    expect(questionTag(piece(), CHATS)).toBeNull();
    expect(questionTag(piece({ hold: "returned" }), CHATS)).toBe(
      "Waiting again: the reply answering it was stopped or undone",
    );
    expect(questionTag(piece({ hold: "failed:model_unavailable" }), CHATS)).toBe(
      "Couldn't be answered automatically: its model was unavailable",
    );
    expect(questionTag(piece({ hold: "failed:later_code" }), CHATS)).toBe("Couldn't be answered automatically");
    expect(questionTag(piece({ hold: "failed:upstream_failed" }), CHATS)).toBe(
      "Couldn't be answered automatically: its model stopped with an error partway through its reply",
    );
    /* An answer that kept trying to change files, which a reply carrying the question can't. */
    expect(questionTag(piece({ hold: "failed:relayed_read_only" }), CHATS)).toBe(
      "Couldn't be answered automatically: it kept trying to change files, which an automatic reply can only propose",
    );
    /* Stop gave up on it: said as what the user did, and that the asker knows. */
    expect(questionTag(piece({ hold: "failed:stopped" }), CHATS)).toBe("Its automatic answer was stopped, and Planner was told");
    expect(questionTag(piece({ state: "dismissed" }), CHATS)).toBe("Dismissed: Planner is told no answer will come");
    expect(questionTag(piece({ state: "withdrawn", from: party(2, "Planner", null) }), CHATS)).toBe(
      "Planner was deleted, so it needs no answer",
    );
    expect(questionTag(piece({ state: "withdrawn", reason: "sender_deleted" }), CHATS)).toBe(
      "Planner was deleted, so it needs no answer",
    );
    expect(questionTag(piece({ state: "withdrawn", reason: "undo" }), CHATS)).toBe("Planner took it back");
    expect(questionTag(piece({ state: "answered" }), CHATS)).toBe("Answered");
    expect(questionTag(piece({ state: "delivered" }), CHATS)).toBe("Being answered");
    expect(questionTag(piece({ state: "read" }), CHATS)).toBe("Being answered");
    expect(questionTag(piece({ from: party(2, "Planner", null) }), CHATS)).toBe("Planner was deleted");
    expect(questionTag(piece({ state: "later" as MailPiece["state"] }), CHATS)).toBeNull();
  });

  it("the asker's number shows only where two chats share its title", () => {
    expect(questionTag(piece({ state: "dismissed" }), CLASH)).toBe(
      "Dismissed: Planner #2 is told no answer will come",
    );
    expect(questionTag(piece({ state: "dismissed" }), CHATS)).not.toContain("#");
  });

  it("failure reasons by code only; an unknown code has none", () => {
    expect(failureReason("out_of_room")).toBe("it ran out of room");
    expect(failureReason("unheard_of")).toBeNull();
    expect(failureReason(null)).toBeNull();
  });
});

describe("the app's notices", () => {
  const notice = (overrides: Partial<MailPiece>) =>
    piece({ kind: "notice", from: null, text: "", request_number: 12, to: party(2, "Planner"), ...overrides });

  it("names the chat the question went to, from `about`", () => {
    const dismissed = notice({ reason: "dismissed", about: party(3, "Researcher") });
    expect(noticeLabel(dismissed, CHATS)).toBe("About this chat's question to Researcher");
    expect(noticeSentence(dismissed, CHATS)).toBe("It was dismissed there, so no answer will come.");
    const deleted = notice({ reason: "recipient_deleted", about: party(3, "Researcher", null) });
    expect(noticeSentence(deleted, CHATS)).toBe("Researcher was deleted before answering.");
  });

  it("a server that puts that chat in `from` reads the same", () => {
    const dismissed = notice({ reason: "dismissed", from: party(3, "Researcher") });
    expect(noticeLabel(dismissed, CHATS)).toBe("About this chat's question to Researcher");
    expect(labelParts(dismissed).party).toEqual(party(3, "Researcher"));
  });

  it("a reminder restates the question from the chat that asked", () => {
    const reminder = notice({ reason: "reminder", about: party(2, "Planner"), text: "Which plumber?" });
    expect(noticeLabel(reminder, CHATS)).toBe("Reminder: the question from Planner still waits for this chat's answer");
    expect(noticeSentence(reminder, CHATS)).toBe("Its text, from before this chat was summarized:");
  });

  it("taken back and failure codes; an unknown reason leaves the text to speak", () => {
    expect(noticeSentence(notice({ reason: "taken_back", about: party(3, "Researcher") }), CHATS)).toBe(
      "Researcher's answer was taken back; what this chat did with it stands.",
    );
    expect(noticeSentence(notice({ reason: "model_unavailable", about: party(3, "Researcher") }), CHATS)).toBe(
      "Researcher couldn't answer: its model was unavailable.",
    );
    expect(noticeSentence(notice({ reason: "failed:out_of_room", about: party(3, "Researcher", null) }), CHATS)).toBe(
      "Researcher couldn't answer: it ran out of room.",
    );
    expect(noticeSentence(notice({ reason: "failed:relayed_read_only", about: party(3, "Researcher") }), CHATS)).toBe(
      "Researcher couldn't answer: it kept trying to change files, which an automatic reply can only propose.",
    );
    expect(noticeSentence(notice({ reason: "something_new" }), CHATS)).toBeNull();
    /* No chat named at all: the app's own. */
    expect(noticeLabel(notice({ reason: "something_new" }), CHATS)).toBe("From the app");
  });
});

describe("a question's chip, as the chat that asked sees it", () => {
  it("'Asked Researcher' with where its answer is", () => {
    expect(sentLabel(piece({ state: "pending" }), CHATS)).toBe("Asked Researcher · sent when this reply finishes");
    /* Answered automatically; held back for the user, it waits for them. */
    expect(sentLabel(piece(), CHATS)).toBe("Asked Researcher · waiting to be answered");
    expect(sentLabel(piece({ hold: "failed:stopped" }), CHATS)).toBe("Asked Researcher · waiting for you to answer there");
    expect(sentLabel(piece({ hold: "returned" }), CHATS)).toBe("Asked Researcher · waiting for you to answer there");
    expect(sentLabel(piece({ state: "delivered" }), CHATS)).toBe("Asked Researcher · being answered");
    expect(sentLabel(piece({ state: "read" }), CHATS)).toBe("Asked Researcher · being answered");
    expect(sentLabel(piece({ state: "answered" }), CHATS)).toBe("Asked Researcher · answered");
    expect(sentLabel(piece({ state: "dismissed" }), CHATS)).toBe(
      "Asked Researcher · not answered (you dismissed it there)",
    );
    expect(sentLabel(piece({ state: "withdrawn", reason: "recipient_deleted" }), CHATS)).toBe(
      "Asked Researcher · not answered (chat deleted)",
    );
    expect(sentLabel(piece({ state: "withdrawn" }), CHATS)).toBe("Asked Researcher · withdrawn");
    expect(sentState({ ...piece(), state: "later" as MailPiece["state"] })).toBeNull();
  });

  it("control: a note, and a note that asked before requests existed, keep their wording", () => {
    expect(sentLabel(piece({ kind: "note" }), CHATS)).toBe("Sent to Researcher · waiting");
    expect(sentLabel(piece({ kind: "note", asked: true }), CHATS)).toBe(
      "Sent to Researcher (asked for an answer before answers existed, so it can't be answered; ask again for one) · waiting",
    );
  });
});

describe("the line under a reply that answered a question", () => {
  const answer = (overrides: Partial<MailPiece> = {}) =>
    piece({
      id: "ans",
      number: 20,
      kind: "answer",
      state: "queued",
      from: party(3, "Researcher"),
      to: party(2, "Planner"),
      request_number: 12,
      ...overrides,
    });

  it("where the answer went, with the chat that asked to open", () => {
    expect(answeredLines([answer()], [piece({ state: "answered" })], CHATS)).toEqual([
      { key: "ans", text: "Sent to Planner as its answer", open: { id: "c2", name: "Planner" } },
    ]);
  });

  it("the asker deleted, or its question taken back since", () => {
    expect(answeredLines([answer({ to: party(2, "Planner", null), state: "withdrawn" })], [], CHATS)).toEqual([
      { key: "ans", text: "Planner was deleted before its answer arrived", open: null },
    ]);
    expect(answeredLines([answer({ state: "withdrawn" })], [], CHATS)[0].text).toBe(
      "Planner's question was taken back, so the answer wasn't sent",
    );
  });

  it("a question still waiting on the answers the reply asked for", () => {
    expect(answeredLines([], [piece({ state: "read" })], CHATS)).toEqual([
      {
        key: "m1",
        text: "Planner's question waits for the answers this reply asked for",
        open: { id: "c2", name: "Planner" },
      },
    ]);
  });

  it("a carried question withdrawn: by its asker, or its asker deleted", () => {
    expect(answeredLines([], [piece({ state: "withdrawn" })], CHATS)[0].text).toBe(
      "Planner's question was taken back, so this reply wasn't sent as its answer",
    );
    expect(answeredLines([], [piece({ state: "withdrawn", from: party(2, "Planner", null) })], CHATS)).toEqual([
      { key: "m1", text: "Planner was deleted, so this reply wasn't sent as its answer", open: null },
    ]);
  });

  it("the server's own list of questions this reply left waiting wins over what it carried", () => {
    /* A reply that carried only answers, and asked again: the question it continues waits. */
    expect(answeredLines([], [], CHATS, [piece({ state: "read" })])).toEqual([
      {
        key: "m1",
        text: "Planner's question waits for the answers this reply asked for",
        open: { id: "c2", name: "Planner" },
      },
    ]);
    /* It carried the question, but it was a later reply that asked: nothing here. */
    expect(answeredLines([], [piece({ state: "read" })], CHATS, [])).toEqual([]);
    /* Control: a carried question taken back still says so. */
    expect(answeredLines([], [piece({ state: "withdrawn" })], CHATS, [])[0].text).toBe(
      "Planner's question was taken back, so this reply wasn't sent as its answer",
    );
  });

  it("nothing for a question a later reply answered, one still being answered, or a note", () => {
    expect(answeredLines([], [piece({ state: "answered" })], CHATS)).toEqual([]);
    expect(answeredLines([], [piece({ state: "delivered" })], CHATS)).toEqual([]);
    expect(answeredLines([], [piece({ kind: "note", state: "read" })], CHATS)).toEqual([]);
  });

  it("titles only: a number only where two chats share the title", () => {
    expect(answeredLines([answer()], [], CHATS)[0].text).toBe("Sent to Planner as its answer");
    expect(answeredLines([answer()], [], CLASH)[0].text).toBe("Sent to Planner #2 as its answer");
  });
});

describe("the words around the composer", () => {
  it("answers waiting name who answered", () => {
    const answer = (id: string, from = party(3, "Researcher")) => piece({ id, kind: "answer", from });
    expect(waitingLine([answer("a")], CHATS)).toBe("Researcher answered; the answer goes with your next message");
    expect(waitingLine([answer("a"), answer("b")], CHATS)).toBe(
      "Researcher answered 2 questions; the answers go with your next message",
    );
    expect(waitingLine([answer("a"), answer("b", party(4, "Critic"))], CHATS)).toBe(
      "Researcher and Critic answered; their answers go with your next message",
    );
  });

  it("the app's notices are updates; a mix is counted as messages", () => {
    const notice = piece({ kind: "notice", from: null });
    expect(waitingLine([notice], CHATS)).toBe("1 update about this chat's questions will go with your next message");
    expect(waitingLine([notice, { ...notice, id: "n2" }], CHATS)).toBe(
      "2 updates about this chat's questions will go with your next message",
    );
    expect(waitingLine([notice, piece({ id: "a", kind: "answer" })], CHATS)).toBe(
      "2 messages will go with your next message",
    );
    /* Control: notes alone keep their wording. */
    expect(waitingLine([piece({ kind: "note" })], CHATS)).toBe(
      "1 note from another chat will go with your next message",
    );
  });

  it("Dismiss's confirm names the asker; the refusal's notice", () => {
    expect(dismissQuestion("Planner")).toBe("Dismiss Planner's question? Planner will be told no answer will come.");
    expect(REQUEST_UNAVAILABLE_NOTICE).toBe("That question was withdrawn or already answered.");
  });

  it("Dismiss's confirm says which question where two from one chat wait, and to which chat where asked", () => {
    expect(dismissQuestion("Planner", { number: 12 })).toBe(
      "Dismiss question 12 from Planner? Planner will be told no answer will come.",
    );
    expect(dismissQuestion("Planner", { to: "Researcher" })).toBe(
      "Dismiss Planner's question to Researcher? Planner will be told no answer will come.",
    );
    expect(dismissQuestion("Planner", { number: 12, to: "Researcher" })).toBe(
      "Dismiss question 12 from Planner to Researcher? Planner will be told no answer will come.",
    );
    /* Control: no number and no chat say neither. */
    expect(dismissQuestion("Planner", { number: null, to: null })).toBe(dismissQuestion("Planner"));
  });

  it("Open and answer onto a chat already replying says the question waits, unanswered", () => {
    expect(answerLaterNotice("Planner")).toBe(
      "This chat was already replying, so Planner's question wasn't answered. Answer it here once the reply ends.",
    );
  });

  it("a question whose needs don't fit is worded as the question, never as notes", () => {
    expect(mailDoesNotFit(1, { asker: "Planner", arrived: false })).toBe(
      "Planner's question doesn't fit in this chat's window, so nothing was sent. Compact to make room.",
    );
    expect(mailDoesNotFit(1, { asker: "Planner", arrived: true })).toBe(
      "What arrived for Planner's question doesn't fit in this chat's window, so nothing was sent. Compact to make room.",
    );
    expect(mailDoesNotFit(2, { asker: null, arrived: null })).toBe(
      "The question this message answers, or what arrived for it, doesn't fit in this chat's window, so nothing was sent. Compact to make room.",
    );
    /* Control: waiting messages alone keep their two ways out. */
    expect(mailDoesNotFit(1)).toContain("or use Don't send");
    expect(mailDoesNotFit(1, { asker: "Planner", arrived: false })).not.toMatch(/note|Don't send/);
  });

  it("the strip says whether the next message is the answer", () => {
    expect(answerStripText("Planner", true)).toBe("Your next message answers Planner's question");
    expect(answerStripText("Planner", false)).toBe(
      "Your next message goes with the answers that arrived for Planner's question",
    );
  });

  it("Stop names the questions a reply was answering; they wait here again", () => {
    expect(stopQuestionSentence([])).toBe("");
    expect(stopQuestionSentence(["Planner"])).toBe("Planner's question will wait here again.");
    expect(stopQuestionSentence(["Planner", "Critic"])).toBe("The questions from Planner and Critic will wait here again.");
  });

  it("Stop words what else came with the message by its kind, and what it sent", () => {
    expect(stopMailSentences(0, 1, true, [{ kind: "answer" }])).toBe(
      "The answer from another chat that came with your message will wait for your next message again.",
    );
    expect(stopMailSentences(0, 2, true, [{ kind: "notice" }, { kind: "notice" }])).toBe(
      "The 2 updates about this chat's questions that came with your message will wait for your next message again.",
    );
    expect(stopMailSentences(0, 2, true, [{ kind: "notice" }, { kind: "answer" }])).toBe(
      "The 2 messages that came with your message will wait for your next message again.",
    );
    expect(stopMailSentences(1, 0, true, [], { one: "question", many: "questions" })).toBe(
      "The question it sent to another chat won't be sent.",
    );
    expect(stopMailSentences(2, 0, true, [], { one: "message", many: "messages" })).toBe(
      "The messages it sent to other chats won't be sent.",
    );
    /* Control: notes by default. */
    expect(stopMailSentences(0, 2)).toBe(
      "The 2 notes from other chats that came with your message will wait for your next message again.",
    );
  });
});

describe("the answers have arrived line", () => {
  const entry = (overrides: Partial<AnsweringRequest> = {}): AnsweringRequest => ({
    request: piece({ id: "r1", state: "read", from: party(5, "Scribe", "c5"), to: party(3, "Researcher") }),
    closing: [piece({ id: "a1", kind: "answer", from: party(4, "Critic"), request_number: 30 })],
    open: [],
    ...overrides,
  });

  it("nothing left to wait for: the reply sent with them is the answer", () => {
    expect(arrivedLine(entry(), CHATS)).toEqual({
      text: "The answer this chat asked for has arrived. The reply you send with it goes to Scribe as its answer.",
      answers: true,
    });
    const two = entry({
      closing: [
        piece({ id: "a1", kind: "answer", from: party(4, "Critic") }),
        piece({ id: "a2", kind: "answer", from: party(2, "Planner") }),
      ],
    });
    expect(arrivedLine(two, CHATS).text).toBe(
      "The answers this chat asked for have arrived. The reply you send with them goes to Scribe as its answer.",
    );
  });

  it("a question it asked closed without an answer: the reply is still the answer", () => {
    const closed = entry({ closing: [piece({ id: "n1", kind: "notice", from: null, reason: "dismissed" })] });
    expect(arrivedLine(closed, CHATS)).toEqual({
      text: "The question this chat asked closed without an answer. The reply you send now goes to Scribe as its answer.",
      answers: true,
    });
  });

  it("still waiting on another chat: said, and the reply is not the answer yet", () => {
    const partial = entry({ open: [piece({ id: "s1", number: 31, to: party(2, "Planner") })] });
    expect(arrivedLine(partial, CHATS)).toEqual({
      text: "An answer this chat asked for has arrived. Scribe's question still waits for Planner.",
      answers: false,
    });
  });

  it("nothing arrived and nothing to wait for: ready to be answered", () => {
    expect(arrivedLine(entry({ closing: [] }), CHATS)).toEqual({
      text: "The reply you send now goes to Scribe as its answer.",
      answers: true,
    });
  });
});

describe("what Undo says about questions", () => {
  const mail = (overrides: Partial<UndoMail>): UndoMail => ({ withdrawn: [], kept: [], returned: [], ...overrides });
  const planner = party(2, "Planner");
  const researcher = party(3, "Researcher");
  const critic = party(4, "Critic");
  /* Researcher answered Planner's question 12 with this reply. */
  const asked = piece({ id: "r12", number: 12, state: "answered", from: planner, to: researcher });
  const itsAnswer = piece({ id: "ans", kind: "answer", from: researcher, to: planner, request_id: "r12", request_number: 12 });
  /* Critic's answer to Researcher's own question 30, asked for Planner's. */
  const closing = piece({ id: "c1", kind: "answer", from: critic, to: researcher, request_id: "s30", request_number: 30 });
  const reminder = piece({ id: "rem", kind: "notice", from: null, about: planner, reason: "reminder", state: "read" });

  it("a question the turn answered, its answer withdrawn, waits here again — read from the answered group", () => {
    const back = mail({ withdrawn: [itsAnswer], answered: [asked] });
    expect(undoMailSentences(back, CHATS)).toBe("Its answer to Planner won't be sent. Planner's question will wait here again.");
    expect(undoMailSentences(back, CHATS, true)).toBe("Its answer to Planner won't be sent. Planner's question waits here again.");
    /* Matched by number and chat from a server without request_id. */
    const older = mail({ withdrawn: [{ ...itsAnswer, request_id: undefined }], answered: [asked] });
    expect(undoMailSentences(older, CHATS)).toBe(undoMailSentences(back, CHATS));
    /* Control: its answer already with Planner, the question stays answered. */
    expect(undoMailSentences(mail({ kept: [{ ...itsAnswer, state: "read" }], answered: [asked] }), CHATS)).toBe(
      "Planner already has its answer, so it stays.",
    );
    expect(hasUndoMail(mail({ answered: [asked] }))).toBe(true);
  });

  it("answers that closed a question it is answering wait with that question again, never for the next message", () => {
    const sendNow = mail({
      withdrawn: [itsAnswer],
      answered: [asked],
      returned: [{ ...closing, closing_for: { id: "r12", number: 12, from: null } }, reminder],
    });
    expect(undoMailSentences(sendNow, CHATS)).toBe(
      "Its answer to Planner won't be sent. Planner's question will wait here again. The answer from Critic that came with your message will wait with Planner's question again.",
    );
    expect(undoMailSentences(sendNow, CHATS, true)).toContain(
      "The answer from Critic that came with your message waits with Planner's question again.",
    );
    /* A question id this page knows another way; one it doesn't know at all. */
    const later = mail({ returned: [{ ...closing, closing_for: { id: "r12", number: 12, from: null } }] });
    expect(undoMailSentences(later, CHATS, false, { questionOf: (id) => (id === "r12" ? asked : undefined) })).toBe(
      "The answer from Critic that came with your message will wait with Planner's question again.",
    );
    expect(undoMailSentences(later, CHATS)).toBe(
      "The answer from Critic that came with your message will wait with the question this chat is answering again.",
    );
    /* The server names the asker, so an unknown question is still named. */
    const named = mail({ returned: [{ ...closing, closing_for: { id: "r12", number: 12, from: planner } }] });
    expect(undoMailSentences(named, CHATS)).toBe(
      "The answer from Critic that came with your message will wait with Planner's question again.",
    );
    /* Unmarked, but this page knows the question it closed. */
    expect(undoMailSentences(mail({ returned: [closing] }), CHATS, false, { closingOf: () => asked })).toBe(
      "The answer from Critic that came with your message will wait with Planner's question again.",
    );
    /* Control: an ordinary answer waits for the next message. */
    expect(undoMailSentences(mail({ returned: [closing] }), CHATS)).toBe(
      "The answer from Critic that came with your message will wait for your next message again.",
    );
  });

  it("a reminder is never named: Undo withdraws it", () => {
    expect(undoMailSentences(mail({ returned: [reminder] }), CHATS)).toBe("");
    expect(undoMailSentences(mail({ returned: [reminder, closing] }), CHATS)).toBe(
      "The answer from Critic that came with your message will wait for your next message again.",
    );
  });

  it("the app's updates are named as the app's", () => {
    const update = piece({ id: "n1", kind: "notice", from: null, about: critic, reason: "dismissed", state: "read" });
    expect(undoMailSentences(mail({ returned: [update] }), CHATS)).toBe(
      "The update from the app that came with your message will wait for your next message again.",
    );
    expect(undoMailSentences(mail({ returned: [update, closing] }), CHATS)).toBe(
      "The 2 messages from the app and Critic that came with your message will wait for your next message again.",
    );
  });

  it("replies waiting here about questions the turn asked are withdrawn too; an answered question is said so", () => {
    const mine = piece({ id: "s30", number: 30, state: "answered", from: researcher, to: critic });
    const reply = { ...closing, state: "queued" as const };
    expect(undoMailSentences(mail({ kept: [mine], replies: [reply] }), CHATS)).toBe(
      "Critic already answered its question. The answer from Critic waiting here will be withdrawn too.",
    );
    expect(undoMailSentences(mail({ kept: [mine], replies: [reply] }), CHATS, true)).toBe(
      "Critic already answered its question. The answer from Critic waiting here was withdrawn too.",
    );
    const update = piece({ id: "n1", kind: "notice", from: null, about: critic, reason: "dismissed" });
    expect(undoMailSentences(mail({ replies: [update] }), CHATS)).toBe(
      "The update about its question waiting here will be withdrawn too.",
    );
    expect(undoMailSentences(mail({ replies: [update, reply] }), CHATS)).toBe(
      "The 2 messages about its questions waiting here will be withdrawn too.",
    );
    expect(hasUndoMail(mail({ replies: [reply] }))).toBe(true);
  });

  it("a question it asked that another chat is answering is taken back, wherever the server lists it", () => {
    const beingAnswered = piece({ state: "read", from: researcher, to: critic });
    expect(undoMailSentences(mail({ kept: [beingAnswered] }), CHATS)).toBe(
      "Its question to Critic will be taken back, so no answer will come.",
    );
  });

  it("a question the turn answered waits here again, not for the next message", () => {
    const back = mail({ returned: [piece({ state: "read" })] });
    expect(undoMailSentences(back, CHATS)).toBe("Planner's question will wait here again.");
    expect(undoMailSentences(back, CHATS, true)).toBe("Planner's question waits here again.");
    const two = mail({ returned: [piece(), piece({ id: "m2", from: party(4, "Critic") })] });
    expect(undoMailSentences(two, CHATS)).toBe("The questions from Planner and Critic will wait here again.");
  });

  it("its answer still waiting at the asker won't be sent; one already there stays", () => {
    const answer = piece({ id: "ans", kind: "answer", from: party(3, "Researcher"), to: party(2, "Planner") });
    expect(undoMailSentences(mail({ withdrawn: [answer] }), CHATS)).toBe("Its answer to Planner won't be sent.");
    expect(undoMailSentences(mail({ kept: [{ ...answer, state: "read" }] }), CHATS)).toBe(
      "Planner already has its answer, so it stays.",
    );
  });

  it("a question it asked that another chat is answering is taken back", () => {
    const asked = piece({ state: "delivered", from: party(2, "Planner"), to: party(3, "Researcher") });
    expect(undoMailSentences(mail({ withdrawn: [asked] }), CHATS)).toBe(
      "Its question to Researcher will be taken back, so no answer will come.",
    );
    expect(undoMailSentences(mail({ withdrawn: [asked] }), CHATS, true)).toBe(
      "Its question to Researcher was taken back, so no answer will come.",
    );
    /* Control: one not carried yet simply won't be sent. */
    expect(undoMailSentences(mail({ withdrawn: [piece({ from: party(2, "Planner") })] }), CHATS)).toBe(
      "Its question to Researcher won't be sent.",
    );
  });
});

describe("which question a question this chat sent was asked for", () => {
  function row(overrides: Partial<Message> & Pick<Message, "id" | "role">): Message {
    return {
      content: "",
      reasoning: null,
      reasoning_enabled: false,
      reasoning_level: null,
      streamed: true,
      long_response: false,
      attachments: [],
      prompt_tokens: null,
      created_at: "2026-09-30T00:00:00Z",
      ...overrides,
    };
  }

  it("a turn that left a question waiting asked every question it sent for it; notes and other turns don't count", () => {
    const researcher = party(3, "Researcher");
    const waiting = piece({ id: "r1", state: "read", from: party(5, "Scribe"), to: researcher });
    const call = (id: string) => [{ id, name: "send_message", arguments: "{}" }];
    const rows: Message[] = [
      row({ id: "u1", role: "user", turn_id: "u1", left_waiting: [waiting] }),
      row({ id: "s1", role: "assistant", turn_id: "u1", tool_calls: call("k1") }),
      row({ id: "t1", role: "tool", turn_id: "u1", tool_call_id: "k1", sent: piece({ id: "sub1", from: researcher, to: party(4, "Critic") }) }),
      row({ id: "t2", role: "tool", turn_id: "u1", tool_call_id: "k1", sent: piece({ id: "note1", kind: "note", from: researcher }) }),
      row({ id: "a1", role: "assistant", turn_id: "u1", content: "Asked." }),
      row({ id: "u2", role: "user", turn_id: "u2", content: "And ask Planner" }),
      row({ id: "s2", role: "assistant", turn_id: "u2", tool_calls: call("k2") }),
      row({ id: "t3", role: "tool", turn_id: "u2", tool_call_id: "k2", sent: piece({ id: "sub2", from: researcher }) }),
    ];
    const found = askedFor(rows);
    expect([...found.keys()]).toEqual(["sub1"]);
    expect(found.get("sub1")?.id).toBe("r1");
  });

  it("the sentence for what closed it, grouped by question; the app's updates by the app", () => {
    const scribe = piece({ id: "r1", state: "read", from: party(5, "Scribe") });
    const answer = piece({ id: "c1", kind: "answer", from: party(4, "Critic") });
    const update = piece({ id: "n1", kind: "notice", from: null, reason: "dismissed" });
    expect(closingSentences([], CHATS)).toBe("");
    expect(closingSentences([{ piece: answer, question: scribe }, { piece: update, question: scribe }], CHATS)).toBe(
      "The 2 messages from Critic and the app that came with your message will wait with Scribe's question again.",
    );
    expect(closingSentences([{ piece: update, question: scribe }], CHATS, true)).toBe(
      "The update from the app that came with your message waits with Scribe's question again.",
    );
  });
});
