/* The words around the composer for messages between chats: the waiting
 * line, the sentences Stop's and Undo's questions (and Undo's notice) add,
 * and a recent note's first line. Titles only; a number goes beside a
 * title two chats share. */
import { describe, expect, it } from "vitest";
import type { MailPiece, UndoMail } from "./api";
import {
  firstLine,
  FIRST_LINE_MAX,
  hasUndoMail,
  MAIL_UNAVAILABLE_NOTICE,
  mailDoesNotFit,
  mailNoun,
  namesList,
  stopMailSentences,
  undoMailSentences,
  waitingLine,
} from "./mailNotices";
import type { MentionChat } from "./mentions";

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
    text: "The plan is in notes/plan.md.",
    text_chars: 29,
    created_at: "2026-09-29T10:00:00Z",
    ...overrides,
  };
}

const to = (number: number, title: string) => ({ id: `c${number}`, number, title });

describe("mailNoun", () => {
  it("names one kind, and messages for a mix or an unknown kind", () => {
    expect(mailNoun([piece()])).toEqual({ one: "note", many: "notes" });
    expect(mailNoun([piece({ kind: "request" })])).toEqual({ one: "question", many: "questions" });
    expect(mailNoun([piece({ kind: "answer" })])).toEqual({ one: "answer", many: "answers" });
    expect(mailNoun([piece({ kind: "notice" })]).many).toBe("messages");
    expect(mailNoun([piece(), piece({ kind: "answer" })]).many).toBe("messages");
    expect(mailNoun([]).many).toBe("messages");
  });
});

describe("namesList", () => {
  it("each name once, joined; past three, a count", () => {
    expect(namesList([])).toBe("");
    expect(namesList(["Researcher"])).toBe("Researcher");
    expect(namesList(["Researcher", "Researcher"])).toBe("Researcher");
    expect(namesList(["Researcher", "Critic"])).toBe("Researcher and Critic");
    expect(namesList(["Researcher", "Critic", "Scribe"])).toBe("Researcher, Critic and Scribe");
    expect(namesList(["A", "B", "C", "D"])).toBe("4 chats");
  });
});

describe("waitingLine", () => {
  it("counts what waits, from other chats", () => {
    expect(waitingLine([piece()])).toBe("1 note from another chat will go with your next message");
    expect(waitingLine([piece(), piece({ id: "m2" })])).toBe(
      "2 notes from other chats will go with your next message",
    );
    expect(waitingLine([piece(), piece({ id: "m2", kind: "answer" })])).toBe(
      "2 messages from other chats will go with your next message",
    );
  });
});

describe("stopMailSentences", () => {
  it("says what a stopped reply's notes do: those it sent never go, those it carried wait again", () => {
    expect(stopMailSentences(0, 0)).toBe("");
    expect(stopMailSentences(1, 0)).toBe("The note it sent to another chat won't be sent.");
    expect(stopMailSentences(3, 0)).toBe("The notes it sent to other chats won't be sent.");
    expect(stopMailSentences(0, 1)).toBe(
      "The note from another chat that came with your message will wait for your next message again.",
    );
    expect(stopMailSentences(2, 2)).toBe(
      "The notes it sent to other chats won't be sent. The 2 notes from other chats that came with your message will wait for your next message again.",
    );
  });

  it("a count the server didn't give is not stated", () => {
    expect(stopMailSentences(0, 3, false)).toBe(
      "The notes from other chats that came with your message will wait for your next message again.",
    );
    expect(stopMailSentences(0, 3, false)).not.toMatch(/\d/);
    expect(stopMailSentences(0, 0, false)).toBe("");
  });
});

describe("the refusals of a send of waiting notes alone", () => {
  it("too big to go: says nothing was sent and names both ways out; went meanwhile: says so", () => {
    expect(mailDoesNotFit(1)).toBe(
      "The message from another chat waiting here doesn't fit in this chat's window, so nothing was sent. Compact to make room, or use Don't send.",
    );
    expect(mailDoesNotFit(4)).toBe(
      "The messages from other chats waiting here don't fit in this chat's window, so nothing was sent. Compact to make room, or use Don't send.",
    );
    expect(MAIL_UNAVAILABLE_NOTICE).toBe("The messages from other chats waiting here went meanwhile — nothing was sent.");
  });
});

describe("undoMailSentences", () => {
  const empty: UndoMail = { withdrawn: [], kept: [], returned: [] };

  it("an automatic answer the asker already has: it keeps it and is told; its question waits here again", () => {
    const answer = piece({ id: "a9", kind: "answer", state: "read", from: to(3, "Researcher"), to: to(2, "Planner") });
    const question = piece({ id: "r7", kind: "request", state: "queued", hold: "returned", from: to(2, "Planner") });
    const mail: UndoMail = { withdrawn: [], kept: [answer], returned: [question], answered: [{ ...question, state: "answered" }] };
    expect(undoMailSentences(mail, null, false, {}, true)).toBe(
      "Planner already has its answer: it keeps it and will be told you took it back. Planner's question will wait here again.",
    );
    expect(undoMailSentences(mail, null, true, {}, true)).toBe(
      "Planner keeps its answer and was told you took it back. Planner's question waits here again.",
    );
    /* Control: a user's own turn keeps today's words. */
    expect(undoMailSentences(mail, null, false)).toBe("Planner already has its answer, so it stays. Planner's question will wait here again.");
  });

  it("nothing for no answer or an empty one", () => {
    expect(undoMailSentences(null, null)).toBe("");
    expect(undoMailSentences(undefined, null)).toBe("");
    expect(undoMailSentences(empty, null)).toBe("");
    expect(hasUndoMail(empty)).toBe(false);
    expect(hasUndoMail(null)).toBe(false);
    expect(hasUndoMail({ ...empty, kept: [piece()] })).toBe(true);
  });

  it("withdrawn: its notes to whom won't be sent", () => {
    expect(undoMailSentences({ ...empty, withdrawn: [piece()] }, null)).toBe("Its note to Researcher won't be sent.");
    expect(undoMailSentences({ ...empty, withdrawn: [piece(), piece({ id: "m2" })] }, null)).toBe(
      "Its 2 notes to Researcher won't be sent.",
    );
    expect(
      undoMailSentences({ ...empty, withdrawn: [piece(), piece({ id: "m2", to: to(4, "Critic") })] }, null),
    ).toBe("Its 2 notes to Researcher and Critic won't be sent.");
  });

  it("kept: who already has them, so they stay", () => {
    expect(undoMailSentences({ ...empty, kept: [piece({ state: "read" })] }, null)).toBe(
      "Researcher already has its note, so it stays.",
    );
    expect(
      undoMailSentences(
        { ...empty, kept: [piece({ state: "read" }), piece({ id: "m2", state: "delivered", to: to(4, "Critic") })] },
        null,
      ),
    ).toBe("Researcher and Critic already have its 2 notes, so they stay.");
    expect(undoMailSentences({ ...empty, kept: [piece(), piece({ id: "m2" })] }, null)).toBe(
      "Researcher already has its 2 notes, so they stay.",
    );
  });

  it("returned: the notes that came with the message wait again — future in the question, present after", () => {
    const one: UndoMail = { ...empty, returned: [piece({ state: "read" })] };
    expect(undoMailSentences(one, null)).toBe(
      "The note from Planner that came with your message will wait for your next message again.",
    );
    expect(undoMailSentences(one, null, true)).toBe(
      "The note from Planner that came with your message waits for your next message again.",
    );
    const two: UndoMail = { ...empty, returned: [piece(), piece({ id: "m2", from: to(5, "Scribe") })] };
    expect(undoMailSentences(two, null, true)).toBe(
      "The 2 notes from Planner and Scribe that came with your message wait for your next message again.",
    );
  });

  it("all three in order; a title two chats share carries its number", () => {
    const chats: MentionChat[] = [
      { id: "c3", project_number: 3, title: "Researcher" },
      { id: "c7", project_number: 7, title: "Researcher" },
      { id: "c2", project_number: 2, title: "Planner" },
    ];
    expect(
      undoMailSentences(
        { withdrawn: [piece()], kept: [piece({ id: "m2", to: to(7, "Researcher") })], returned: [piece({ id: "m3" })] },
        chats,
      ),
    ).toBe(
      "Its note to Researcher #3 won't be sent. Researcher #7 already has its note, so it stays. The note from Planner that came with your message will wait for your next message again.",
    );
  });
});

describe("firstLine", () => {
  it("the first line with text, trimmed and clipped", () => {
    expect(firstLine("\n\n  Hello there  \nsecond")).toBe("Hello there");
    expect(firstLine("")).toBe("");
    const long = "x".repeat(FIRST_LINE_MAX + 20);
    expect([...firstLine(long)]).toHaveLength(FIRST_LINE_MAX);
    expect(firstLine(long).endsWith("…")).toBe(true);
    expect(firstLine("é".repeat(FIRST_LINE_MAX))).toBe("é".repeat(FIRST_LINE_MAX));
  });
});
