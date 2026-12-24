import { afterEach, describe, expect, it, vi } from "vitest";
import { clearLeaveGuard, leaveGuarded, mayLeave, setLeaveGuard, type LeaveGuard } from "./leaveGuard";

describe("leaveGuard", () => {
  let guard: LeaveGuard | null = null;
  afterEach(() => {
    if (guard !== null) clearLeaveGuard(guard);
    guard = null;
    vi.unstubAllGlobals();
  });

  function guarding(text: { value: string }, dirty = true): string[] {
    const asked: string[] = [];
    guard = { dirty: () => dirty, message: () => "Discard?", state: () => text.value };
    setLeaveGuard(guard);
    return asked;
  }

  function replying(asked: string[], reply: () => boolean): void {
    vi.stubGlobal("confirm", (question: string) => {
      asked.push(question);
      return reply();
    });
  }

  it("asks once per navigation, stays registered, and asks again once the text changes", () => {
    const text = { value: "mine" };
    const asked = guarding(text);
    replying(asked, () => true);
    expect(mayLeave()).toBe(true);
    expect(mayLeave()).toBe(true);
    expect(asked).toHaveLength(1);
    expect(leaveGuarded()).toBe(true);
    text.value = "mine, more";
    expect(mayLeave()).toBe(true);
    expect(asked).toHaveLength(2);
  });

  it("declining asks every time; a blocked confirm declines", () => {
    const asked = guarding({ value: "mine" });
    replying(asked, () => false);
    expect(mayLeave()).toBe(false);
    expect(mayLeave()).toBe(false);
    expect(asked).toHaveLength(2);
    vi.stubGlobal("confirm", () => {
      throw new Error("blocked");
    });
    expect(mayLeave()).toBe(false);
  });

  it("a clean editor asks nothing; a new guard or clearing forgets an answer", () => {
    const text = { value: "mine" };
    let asked = guarding(text, false);
    replying(asked, () => true);
    expect(mayLeave()).toBe(true);
    expect(asked).toHaveLength(0);

    asked = guarding(text);
    replying(asked, () => true);
    mayLeave();
    const answered = guard!;
    asked = guarding(text);
    replying(asked, () => false);
    expect(mayLeave()).toBe(false);
    clearLeaveGuard(answered);
    expect(leaveGuarded()).toBe(true);
    clearLeaveGuard(guard!);
    expect(leaveGuarded()).toBe(false);
    expect(mayLeave()).toBe(true);
  });
});
