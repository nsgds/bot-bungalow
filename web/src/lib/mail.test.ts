/* How the client words a message between chats: where one a reply sent
 * stands (its chip's line), a carried one's label, a clipped body, and a
 * send_message call's arguments, whole or cut off. */
import { describe, expect, it } from "vitest";
import type { MailPiece } from "./api";
import {
  ASKED_NOTE,
  kindLabel,
  mailClipped,
  messageArguments,
  nameText,
  partyName,
  sentLabel,
  sentState,
  wasAsked,
} from "./mail";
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

describe("sentState", () => {
  it("each state as the sender sees it", () => {
    expect(sentState(piece({ state: "pending" }))).toBe("sent when this reply finishes");
    expect(sentState(piece({ state: "queued" }))).toBe("waiting");
    expect(sentState(piece({ state: "delivered" }))).toBe("waiting");
    expect(sentState(piece({ state: "read" }))).toBe("read");
    expect(sentState(piece({ state: "answered" }))).toBe("answered");
    expect(sentState(piece({ state: "dismissed" }))).toBe("not delivered (you chose Don't send)");
  });

  it("withdrawn: not delivered when its chat was deleted, by the reason or by the gone chat", () => {
    expect(sentState(piece({ state: "withdrawn", reason: "recipient_deleted" }))).toBe("not delivered (chat deleted)");
    expect(sentState(piece({ state: "withdrawn", to: { id: null, number: 3, title: "Researcher" } }))).toBe(
      "not delivered (chat deleted)",
    );
    expect(sentState(piece({ state: "withdrawn", reason: "stop" }))).toBe("withdrawn");
    expect(sentState(piece({ state: "withdrawn" }))).toBe("withdrawn");
  });

  it("a read note whose chat was deleted since was still read", () => {
    expect(sentState(piece({ state: "read", to: { id: null, number: 3, title: "Researcher" } }))).toBe("read");
  });

  it("nothing for a state this client doesn't know", () => {
    expect(sentState(piece({ state: "later" as MailPiece["state"] }))).toBeNull();
  });
});

describe("sentLabel", () => {
  it("Sent to the title, then the state", () => {
    expect(sentLabel(piece(), null)).toBe("Sent to Researcher · waiting");
    expect(sentLabel(piece({ state: "read" }), null)).toBe("Sent to Researcher · read");
    expect(sentLabel(piece({ state: "later" as MailPiece["state"] }), null)).toBe("Sent to Researcher");
  });

  it("says a note that asked for an answer went as a note", () => {
    expect(ASKED_NOTE).toBe("asked for an answer before answers existed, so it can't be answered; ask again for one");
    expect(sentLabel(piece({ asked: true }), null)).toBe(
      "Sent to Researcher (asked for an answer before answers existed, so it can't be answered; ask again for one) · waiting",
    );
    expect(sentLabel(piece({ asked: false }), null)).toBe("Sent to Researcher · waiting");
    expect(wasAsked(piece({ asked: 1 as unknown as boolean }))).toBe(true);
    expect(wasAsked(piece({ asked: null }))).toBe(false);
  });

  it("the number only where two chats share the title", () => {
    const chats: MentionChat[] = [
      { id: "c3", project_number: 3, title: "Researcher" },
      { id: "c7", project_number: 7, title: "researcher" },
    ];
    expect(sentLabel(piece(), chats)).toBe("Sent to Researcher #3 · waiting");
    expect(sentLabel(piece(), [chats[0]])).toBe("Sent to Researcher · waiting");
  });
});

describe("partyName / kindLabel", () => {
  it("the snapshot title, the chat to open, and whether it was deleted", () => {
    expect(partyName({ id: "c2", number: 2, title: "Planner" }, null)).toEqual({
      title: "Planner",
      number: 2,
      clash: false,
      id: "c2",
      deleted: false,
    });
    expect(partyName({ id: null, number: 2, title: "Planner" }, null)).toMatchObject({ id: null, deleted: true });
    expect(nameText(partyName({ id: "c2", number: 2, title: "  " }, null))).toBe("#2");
    expect(nameText(partyName(null, null))).toBe("another chat");
    expect(partyName(null, null).deleted).toBe(false);
  });

  it("a label per kind", () => {
    expect(kindLabel("note")).toBe("Note from");
    expect(kindLabel("request")).toBe("Question from");
    expect(kindLabel("answer")).toBe("Answer from");
    expect(kindLabel("notice")).toBe("Message from");
  });
});

describe("mailClipped", () => {
  it("by code points, as the server counts", () => {
    expect(mailClipped({ text: "abc", text_chars: 3 })).toBe(false);
    expect(mailClipped({ text: "abc", text_chars: 4000 })).toBe(true);
    expect(mailClipped({ text: "😀😀", text_chars: 2 })).toBe(false);
  });
});

describe("messageArguments", () => {
  it("reads a whole call", () => {
    expect(
      messageArguments({ id: "a", name: "send_message", arguments: '{"to":"#3","text":"Hi\\nthere","wants_reply":true}' }),
    ).toEqual({ to: "#3", text: "Hi\nthere", wantsReply: true });
    expect(messageArguments({ id: "a", name: "send_message", arguments: '{"to":"Critic","text":"x"}' })).toEqual({
      to: "Critic",
      text: "x",
      wantsReply: false,
    });
  });

  it("reads a call the detail cut off, member by member", () => {
    expect(
      messageArguments({ id: "a", name: "send_message", arguments: '{"text":"a long note that goes on', arguments_chars: 9000 }),
    ).toEqual({ to: null, text: "a long note that goes on", wantsReply: false });
    expect(
      messageArguments({ id: "a", name: "send_message", arguments: '{"to":"#3","wants_reply":true,"text":"cut', arguments_chars: 9000 }),
    ).toEqual({ to: "#3", text: "cut", wantsReply: true });
  });

  it("a malformed call reads as nothing", () => {
    expect(messageArguments({ id: "a", name: "send_message", arguments: "{}" })).toEqual({
      to: null,
      text: null,
      wantsReply: false,
    });
  });
});
