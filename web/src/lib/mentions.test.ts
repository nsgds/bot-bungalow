/* The mention token and its helpers: a title made safe to sit in a token,
 * the @ being typed at the caret, the picker's filter, the splice, the
 * split of sent text into its mentions, and a chat's messaging. */
import { describe, expect, it } from "vitest";
import type { ToolDefinition } from "./api";
import {
  cantMessageText,
  chatTitle,
  filterChats,
  matchCount,
  mentionLabel,
  mentionParts,
  mentionQueryAt,
  mentionsIn,
  mentionTitle,
  mentionToken,
  messagingOf,
  messagingOfModel,
  sharedTitles,
  spliceMention,
  type MentionChat,
} from "./mentions";

const CHATS: MentionChat[] = [
  { id: "c4", project_number: 4, title: "Critic" },
  { id: "c3", project_number: 3, title: "Researcher" },
  { id: "c2", project_number: 2, title: "Planner" },
  { id: "c1", project_number: 1, title: "Scribe" },
];

function tool(name: string): ToolDefinition {
  return { type: "function", function: { name, description: "", parameters: {} } };
}

describe("mentionTitle / mentionToken", () => {
  it("keeps a plain title as it is", () => {
    expect(mentionTitle("Researcher")).toBe("Researcher");
    expect(mentionToken(CHATS[1])).toBe("@[#3 Researcher]");
  });

  it("controls and separators become spaces; format characters, brackets and backticks go; quotes stay", () => {
    expect(mentionTitle("Line\none\ttwo three")).toBe("Line one two three");
    expect(mentionTitle("a‮b​c﻿")).toBe("abc");
    expect(mentionTitle("[draft] `code` ]x[")).toBe("draft code x");
    expect(mentionTitle('“Plan” "B"')).toBe('“Plan” "B"');
  });

  it("collapses whitespace and clips to 60 code points", () => {
    expect(mentionTitle("  a   b  ")).toBe("a b");
    const long = "😀".repeat(70);
    expect([...mentionTitle(long)]).toHaveLength(60);
  });

  it("always parses back: a title with ] or a newline can't end the token early", () => {
    const token = mentionToken({ id: "x", project_number: 12, title: "a]b\n@[#9 c]" })!;
    expect(token).toBe("@[#12 ab @#9 c]");
    const parts = mentionParts(`hi ${token}!`, null);
    expect(parts.map((part) => part.kind)).toEqual(["text", "mention", "text"]);
    expect(parts[1]).toMatchObject({ number: 12 });
  });

  it("a title that cleans to nothing gives the number alone; a chat without a number, no token", () => {
    expect(mentionToken({ id: "x", project_number: 5, title: "[]" })).toBe("@[#5]");
    expect(mentionToken({ id: "x", project_number: null, title: "Loose" })).toBeNull();
  });
});

describe("mentionQueryAt", () => {
  it("the @ before the caret and the text after it", () => {
    expect(mentionQueryAt("@", 1)).toEqual({ at: 0, query: "" });
    expect(mentionQueryAt("ask @res", 8)).toEqual({ at: 4, query: "res" });
    expect(mentionQueryAt("ask @research now", 8)).toEqual({ at: 4, query: "res" });
    expect(mentionQueryAt("ask @new con", 12)).toEqual({ at: 4, query: "new con" });
  });

  it("only at a word start: the text's start, after whitespace or an opening bracket", () => {
    expect(mentionQueryAt("me@x.com", 8)).toBeNull();
    expect(mentionQueryAt("a\n@b", 4)).toEqual({ at: 2, query: "b" });
    expect(mentionQueryAt("(@b", 3)).toEqual({ at: 1, query: "b" });
    expect(mentionQueryAt("[@b", 3)).toEqual({ at: 1, query: "b" });
    expect(mentionQueryAt("{@b", 3)).toEqual({ at: 1, query: "b" });
    expect(mentionQueryAt("x@b", 3)).toBeNull();
  });

  it("none after a leading space, a newline, a bracket or another @, nor past a title's length", () => {
    expect(mentionQueryAt("@ b", 3)).toBeNull();
    expect(mentionQueryAt("@a\nb", 4)).toBeNull();
    expect(mentionQueryAt("@[#3 Researcher]", 16)).toBeNull();
    expect(mentionQueryAt("@a]", 3)).toBeNull();
    expect(mentionQueryAt("@a@b", 4)).toBeNull();
    expect(mentionQueryAt(`@${"a".repeat(60)}`, 61)).not.toBeNull();
    expect(mentionQueryAt(`@${"a".repeat(61)}`, 62)).toBeNull();
    expect(mentionQueryAt("no at here", 10)).toBeNull();
  });
});

describe("filterChats", () => {
  it("all but this chat for an empty query, in the list's order", () => {
    expect(filterChats(CHATS, "", "c2").map((chat) => chat.id)).toEqual(["c4", "c3", "c1"]);
    expect(filterChats(CHATS, "", null)).toHaveLength(4);
  });

  it("a substring of the title, ignoring case and width", () => {
    expect(filterChats(CHATS, "RE", null).map((chat) => chat.title)).toEqual(["Researcher"]);
    expect(filterChats(CHATS, "ｃｒｉｔ", null).map((chat) => chat.title)).toEqual(["Critic"]);
    expect(filterChats(CHATS, "cr", null).map((chat) => chat.title)).toEqual(["Critic", "Scribe"]);
  });

  it("a number, with or without #, by its leading digits", () => {
    const many = [...CHATS, { id: "c12", project_number: 12, title: "Twelve" }];
    expect(filterChats(many, "#1", null).map((chat) => chat.id)).toEqual(["c1", "c12"]);
    expect(filterChats(many, "12", null).map((chat) => chat.id)).toEqual(["c12"]);
  });

  it("never a chat without a number", () => {
    expect(filterChats([{ id: "x", project_number: null, title: "Loose" }], "", null)).toEqual([]);
  });
});

describe("spliceMention", () => {
  it("replaces @query with the token and a space, the caret after them", () => {
    const text = "Ask @re";
    expect(spliceMention(text, { at: 4, query: "re" }, 7, CHATS[1])).toEqual({
      text: "Ask @[#3 Researcher] ",
      caret: 21,
    });
  });

  it("reuses a space already after the caret, keeping the rest", () => {
    expect(spliceMention("@re now", { at: 0, query: "re" }, 3, CHATS[1])).toEqual({
      text: "@[#3 Researcher] now",
      caret: 17,
    });
    expect(spliceMention("@re\nnext", { at: 0, query: "re" }, 3, CHATS[1]).text).toBe("@[#3 Researcher] \nnext");
  });
});

describe("mentionParts / mentionsIn / mentionLabel", () => {
  it("a known number reads its chat's current title and links it; a stale title in the text is harmless", () => {
    const parts = mentionParts("see @[#3 Old name], ok", CHATS);
    expect(parts).toEqual([
      { kind: "text", text: "see " },
      { kind: "mention", token: "@[#3 Old name]", number: 3, title: "Researcher", id: "c3", deleted: false, clash: false },
      { kind: "text", text: ", ok" },
    ]);
    expect(mentionLabel(parts[1] as Extract<(typeof parts)[number], { kind: "mention" }>)).toBe("@Researcher");
  });

  it("a number not in a known list is a deleted chat, named from the text", () => {
    const [part] = mentionParts("@[#8 Gone]", CHATS);
    expect(part).toMatchObject({ kind: "mention", title: "Gone", id: null, deleted: true });
    expect(mentionsIn("@[#8 Gone]", CHATS).map(mentionLabel)).toEqual(["@Gone (deleted)"]);
    expect(mentionsIn("@[#8]", CHATS).map(mentionLabel)).toEqual(["@#8 (deleted)"]);
  });

  it("with the list unknown, a mention reads its own title, neither linked nor deleted", () => {
    const [part] = mentionParts("@[#3 Researcher]", null);
    expect(part).toMatchObject({ title: "Researcher", id: null, deleted: false, clash: false });
  });

  it("a title two chats share gets the number beside it", () => {
    const chats = [...CHATS, { id: "c9", project_number: 9, title: "planner" }];
    expect(mentionsIn("@[#2 x] @[#9 y]", chats).map(mentionLabel)).toEqual(["@Planner #2", "@planner #9"]);
  });

  it("each chat once, in the order first mentioned; not a token without its bracket or with a newline", () => {
    expect(mentionsIn("@[#1 a] @[#3 b] @[#1 c]", CHATS).map((part) => part.number)).toEqual([1, 3]);
    expect(mentionParts("@[#3 Research\ner] @[3 x] @#3", CHATS).every((part) => part.kind === "text")).toBe(true);
  });

  it("text with no mention is one text part, and empty text none", () => {
    expect(mentionParts("plain", CHATS)).toEqual([{ kind: "text", text: "plain" }]);
    expect(mentionParts("", CHATS)).toEqual([]);
  });
});

describe("titles and wording", () => {
  it("sharedTitles folds case; chatTitle falls back to the number", () => {
    expect([...sharedTitles([...CHATS, { id: "x", project_number: 9, title: " CRITIC " }])]).toEqual(["critic"]);
    expect(chatTitle({ id: "x", project_number: 6, title: "  " })).toBe("#6");
  });

  it("the counts and the can't-message sentences", () => {
    expect(matchCount(0)).toBe("No chat matches.");
    expect(matchCount(1)).toBe("1 chat matches.");
    expect(matchCount(2)).toBe("2 chats match.");
    expect(cantMessageText("no_tools")).toBe(
      "This chat can't message other chats (its model has no tools). A mention here is just text.",
    );
    expect(cantMessageText("off")).toBe(
      "This chat can't message other chats (its model's tools can't send messages). A mention here is just text.",
    );
  });
});

describe("messaging", () => {
  it("an open chat's, from the tools its next request carries", () => {
    expect(messagingOf(null)).toBe("no_tools");
    expect(messagingOf(undefined)).toBe("no_tools");
    expect(messagingOf([])).toBe("no_tools");
    expect(messagingOf([tool("read_file"), tool("list_files")])).toBe("off");
    expect(messagingOf([tool("read_file"), tool("write_file"), tool("list_chats"), tool("send_message")])).toBe("on");
  });

  it("a new chat's, from the model picked: the message tools come with the write tools", () => {
    expect(messagingOfModel(null)).toBe("no_tools");
    expect(messagingOfModel({ tools: false })).toBe("no_tools");
    expect(messagingOfModel({ tools: true, tool_writes: false })).toBe("off");
    expect(messagingOfModel({ tools: true, tool_writes: true })).toBe("on");
  });
});
