import { beforeEach, describe, expect, it } from "vitest";
import { forgetUnsent, holdUnsent, purgeNewChats, purgeUnsent, readUnsent } from "./unsentMemory";

beforeEach(() => localStorage.clear());

const keys = (): string[] =>
  Array.from({ length: localStorage.length }, (_, at) => localStorage.key(at)!).sort();

describe("unsent text of encrypted projects", () => {
  it("is held in memory, by project, until that project locks", () => {
    holdUnsent("a", "p1", "one");
    holdUnsent("b", "p2", "two");
    forgetUnsent("p1");
    expect([readUnsent("a"), readUnsent("b")]).toEqual([null, "two"]);
    holdUnsent("b", "p2", null);
    expect(readUnsent("b")).toBeNull();
    expect(keys()).toEqual([]);
  });

  it("clears what earlier versions stored: this user's new-chat text of every project not known plain", () => {
    for (const key of [
      "bungalow.newChatDraft.project.enc.alice",
      "bungalow.newChatTitle.project.enc.alice",
      "bungalow.newChatDraft.project.gone.alice",
      "bungalow.newChatDraft.project.plain.alice",
      "bungalow.newChatDraft.project.theirs.bob",
      "bungalow.newChatDraft.alice",
      "bungalow.lastModel.project.enc.alice",
    ]) {
      localStorage.setItem(key, "x");
    }
    purgeNewChats("alice", ["plain"]);
    expect(keys()).toEqual([
      "bungalow.lastModel.project.enc.alice",
      "bungalow.newChatDraft.alice",
      "bungalow.newChatDraft.project.plain.alice",
      "bungalow.newChatDraft.project.theirs.bob",
    ]);
  });

  it("clears the text kept for an encrypted project's chats, and no other chat's", () => {
    localStorage.setItem("bungalow.unsent.c1.alice", "x");
    localStorage.setItem("bungalow.unsent.c10.alice", "x");
    purgeUnsent(["c1"]);
    expect(keys()).toEqual(["bungalow.unsent.c10.alice"]);
  });
});
