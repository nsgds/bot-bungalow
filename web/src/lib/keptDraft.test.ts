import { afterEach, describe, expect, it } from "vitest";
import { holdsLines, longerThan, mergeDrafts, parseKept, purgeKept } from "./keptDraft";

const DAY = 24 * 60 * 60 * 1000;

describe("mergeDrafts", () => {
  it.each([
    ["only they changed", "a", "a b", "a", "a b"],
    ["only we changed", "a", "a", "a c", "a c"],
    ["the same change", "a", "b", "b", "b"],
    ["one line each, apart", "1\n2\n3", "1x\n2\n3", "1\n2\n3y", "1x\n2\n3y"],
    ["next to each other", "1\n2", "1x\n2", "1\n2y", "1x\n2y"],
    ["they deleted a line we left alone", "1\n2\n3", "1\n3", "1\n2\n3y", "1\n3y"],
    ["the same line: both stay, theirs first", "start", "start and more", "start.", "start and more\nstart."],
    ["ours goes on from theirs", "", "hello wor", "hello world", "hello world"],
    ["theirs goes on from ours", "", "hello world", "hello wor", "hello world"],
    ["they sent or cleared it", "hello", "", "hello, and", "hello, and"],
    ["we cleared it", "hello", "hello, and", "", "hello, and"],
    ["both added at the end", "1", "1\ntheirs", "1\nours", "1\ntheirs\nours"],
    ["both started from nothing", "", "theirs", "ours", "theirs\nours"],
  ])("%s", (_name, base, theirs, ours, merged) => {
    expect(mergeDrafts(base, theirs, ours)).toBe(merged);
  });

  it("two pages typing in turns lose nothing and don't pile up", () => {
    let server = "";
    const pages = [
      { seen: "", text: "" },
      { seen: "", text: "" },
    ];
    for (let turn = 0; turn < 200; turn++) {
      const page = pages[turn % 2];
      const mine = turn % 2 === 0 ? "A" : "B";
      const at = page.text.lastIndexOf(mine);
      page.text = at < 0 ? `${page.text}${page.text === "" ? "" : "\n"}${mine}` : `${page.text.slice(0, at + 1)}${mine}${page.text.slice(at + 1)}`;
      page.text = mergeDrafts(page.seen, server, page.text);
      page.seen = server = page.text;
    }
    expect(server.split("\n").sort()).toEqual(["A".repeat(100), "B".repeat(100)]);
  });
});

it("holdsLines wants whole lines; longerThan counts characters", () => {
  expect(holdsLines("gothic\nx", "go")).toBe(false);
  expect(holdsLines("a\n go \nb", "go")).toBe(true);
  expect(longerThan("😀😀", 2)).toBe(false);
  expect(longerThan("😀😀😀", 2)).toBe(true);
});

it("parseKept reads every form a page has kept", () => {
  expect(parseKept("plain old")).toEqual({ text: "plain old", files: [] });
  expect(parseKept('{"text":"a","files":["f",1]}')).toEqual({ text: "a", files: ["f"] });
  const kept = { text: "a", files: [], seen: "", at: 5, project: null };
  expect(parseKept(JSON.stringify(kept))).toEqual(kept);
});

describe("purgeKept", () => {
  afterEach(() => localStorage.clear());
  const NOW = 100 * DAY;
  const keep = (chat: string, uid: string, at: number, project: string | null): void =>
    localStorage.setItem(`bungalow.unsent.${chat}.${uid}`, JSON.stringify({ text: "t", files: [], seen: "", at, project }));
  const left = (): string[] =>
    Array.from({ length: localStorage.length }, (_, at) => localStorage.key(at) as string).sort();

  it("drops what is over 30 days old, of this person only", () => {
    keep("old", "me", NOW - 31 * DAY, null);
    keep("new", "me", NOW - 29 * DAY, null);
    keep("old", "you", NOW - 31 * DAY, null);
    localStorage.setItem("bungalow.unsent.legacy.me", "no time on it");
    localStorage.setItem("bungalow.other.me", "x");
    purgeKept("me", NOW);
    expect(left()).toEqual([
      "bungalow.other.me",
      "bungalow.unsent.legacy.me",
      "bungalow.unsent.new.me",
      "bungalow.unsent.old.you",
    ]);
  });

  it("an older page's copy gets its time now; an id that only ends like this one is left alone", () => {
    localStorage.setItem("bungalow.unsent.c1.me", "plain old");
    keep("c2", "john.me", NOW - 90 * DAY, null);
    purgeKept("me", NOW, { project: null, chats: [] });
    expect(parseKept(localStorage.getItem("bungalow.unsent.c1.me")!)).toEqual({ text: "plain old", files: [], at: NOW });
    expect(left()).toEqual(["bungalow.unsent.c1.me", "bungalow.unsent.c2.john.me"]);
    purgeKept("me", NOW + 31 * DAY);
    expect(left()).toEqual(["bungalow.unsent.c2.john.me"]);
  });

  it("drops those of chats and projects that are gone, never by another list", () => {
    keep("gone", "me", NOW - DAY, null);
    keep("here", "me", NOW - DAY, null);
    keep("justmade", "me", NOW - 1000, null);
    keep("inproject", "me", NOW - DAY, "p1");
    keep("goneproject", "me", NOW - DAY, "p2");
    purgeKept("me", NOW, { project: null, chats: ["here"] });
    expect(left()).toEqual(
      ["goneproject", "here", "inproject", "justmade"].map((chat) => `bungalow.unsent.${chat}.me`),
    );
    purgeKept("me", NOW, { projects: ["p1"] });
    purgeKept("me", NOW, { project: "p1", chats: [] });
    expect(left()).toEqual(["here", "justmade"].map((chat) => `bungalow.unsent.${chat}.me`));
  });
});
