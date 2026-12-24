/* The messages from other chats waiting for a chat's next message: one
 * quiet line counting them, whose Show (a disclosure) lists each as the
 * transcript will draw it, with Don't send. Don't send goes once however
 * often it is pressed, hands focus to the next Don't send (or to the page
 * when none is left), is voiced, and a note that no longer waited (409)
 * sends the page to refetch, focus then going to the next Don't send (or
 * the page) unless it has moved on; a failure in transit says so and keeps
 * the note. The api module is scripted. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import { ApiError, type MailPiece } from "./api";
import { reactive } from "./reactiveForTests.svelte";
import source from "./WaitingMail.svelte?raw";

interface Gate {
  promise: Promise<void>;
  release: () => void;
}

const state = vi.hoisted(() => ({
  dismissed: [] as string[],
  answer: null as null | Error,
  gate: null as null | Promise<void>,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      mail: {
        ...actual.api.mail,
        dismiss: async (id: string) => {
          state.dismissed.push(id);
          if (state.gate !== null) await state.gate;
          if (state.answer !== null) throw state.answer;
          return { id, state: "dismissed" };
        },
      },
    },
  };
});

import WaitingMail from "./WaitingMail.svelte";

function gate(): Gate {
  let release: () => void = () => {};
  const promise = new Promise<void>((resolve) => (release = resolve));
  return { promise, release };
}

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

async function until(cond: () => boolean, what: string, timeoutMs = 2000): Promise<void> {
  for (let i = 0; i < timeoutMs / 5; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

let component: Record<string, unknown> | null = null;
let calls: { dismissed: string[]; changed: number; emptied: number };

/* The page's side: it drops what the server kept back; `refetch` is what
 * its refetch finds waiting, landing a tick later. */
function show(initial: MailPiece[], refetch: MailPiece[] | null = null): { pieces: MailPiece[] } {
  const holder = reactive({ pieces: initial });
  calls = { dismissed: [], changed: 0, emptied: 0 };
  component = mount(WaitingMail, {
    target: document.body,
    props: {
      get pieces() {
        return holder.pieces;
      },
      ondismissed: (gone: MailPiece) => {
        calls.dismissed.push(gone.id);
        holder.pieces = holder.pieces.filter((item) => item.id !== gone.id);
      },
      onchanged: async () => {
        calls.changed += 1;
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

function line(): string {
  return document.querySelector(".waiting-line")?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

function toggle(): HTMLButtonElement {
  return document.querySelector<HTMLButtonElement>(".waiting-toggle")!;
}

function dontSends(): HTMLButtonElement[] {
  return [...document.querySelectorAll<HTMLButtonElement>(".dont-send")];
}

function spoken(): string {
  return document.querySelector('[aria-live="polite"]')?.textContent ?? "";
}

beforeEach(() => {
  state.dismissed = [];
  state.answer = null;
  state.gate = null;
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("WaitingMail", () => {
  it("one line counting what waits; Show is a disclosure over the list, closed at first", () => {
    show([piece(), piece({ id: "m2", from: { id: "c5", number: 5, title: "Scribe" }, text: "Second." })]);
    expect(line()).toBe("2 notes from other chats will go with your next message Show");
    const button = toggle();
    const list = document.getElementById(button.getAttribute("aria-controls")!)!;
    expect(button.getAttribute("aria-expanded")).toBe("false");
    expect(button.getAttribute("aria-label")).toBe("Show the notes");
    expect(list.hidden).toBe(true);
    button.click();
    flushSync();
    expect(button.getAttribute("aria-expanded")).toBe("true");
    expect(button.textContent).toBe("Hide");
    expect(button.getAttribute("aria-label")).toBe("Hide the notes");
    expect(list.hidden).toBe(false);
    expect(list.querySelector("ul")?.getAttribute("aria-label")).toBe("Notes waiting for your next message");
    /* Each as the transcript draws it, oldest first, then how to pass them on. */
    expect([...list.querySelectorAll(".mail-label")].map((node) => node.textContent?.trim())).toEqual([
      "Note from Planner",
      "Note from Scribe",
    ]);
    expect([...list.querySelectorAll(".mail-body")].map((node) => node.textContent)).toEqual([
      "The plan is in notes/plan.md.",
      "Second.",
    ]);
    expect(list.querySelector(".waiting-hint")?.textContent).toBe(
      "Send with nothing typed to pass them on as they are.",
    );
    expect(dontSends().map((el) => el.getAttribute("aria-label"))).toEqual([
      "Don't send the note from Planner",
      "Don't send the note from Scribe",
    ]);
    expect(dontSends().every((el) => el.textContent === "Don't send")).toBe(true);
  });

  it("one note reads in the singular; nothing waiting draws nothing but the live region", () => {
    show([piece()]);
    expect(line()).toBe("1 note from another chat will go with your next message Show");
    unmount(component!);
    document.body.innerHTML = "";
    show([]);
    expect(document.querySelector(".waiting-line")).toBeNull();
    expect(document.querySelector('[aria-live="polite"]')).not.toBeNull();
  });

  it("Don't send goes once, however often pressed while it is out, then is voiced and focus moves on", async () => {
    const g = gate();
    state.gate = g.promise;
    show([piece(), piece({ id: "m2", from: { id: "c5", number: 5, title: "Scribe" } })]);
    toggle().click();
    flushSync();
    const first = dontSends()[0];
    first.focus();
    first.click();
    flushSync();
    expect(first.getAttribute("aria-disabled")).toBe("true");
    first.click();
    first.click();
    expect(state.dismissed).toEqual(["m1"]);
    g.release();
    await until(() => calls.dismissed.length === 1, "the page told");
    await until(() => document.activeElement === dontSends()[0], "focus on the next");
    expect(dontSends()).toHaveLength(1);
    expect(dontSends()[0].getAttribute("aria-label")).toBe("Don't send the note from Scribe");
    expect(dontSends()[0].getAttribute("aria-disabled")).toBeNull();
    expect(spoken()).toBe("The note from Planner won't be sent.");
    expect(line()).toBe("1 note from another chat will go with your next message Hide");
  });

  it("the last one gone with focus on it: the page places focus", async () => {
    show([piece()]);
    toggle().click();
    flushSync();
    dontSends()[0].focus();
    dontSends()[0].click();
    await until(() => calls.emptied === 1, "the page asked to place focus");
    expect(document.querySelector(".waiting-line")).toBeNull();
    expect(spoken()).toBe("The note from Planner won't be sent.");
    /* Control: focus elsewhere, nothing asked. */
    unmount(component!);
    document.body.innerHTML = "";
    show([piece()]);
    toggle().click();
    flushSync();
    dontSends()[0].click();
    await until(() => calls.dismissed.length === 1, "dismissed");
    expect(calls.emptied).toBe(0);
  });

  it("a note that no longer waited (409): the page refetches, and it is voiced", async () => {
    state.answer = new ApiError(409, { error: "not_waiting", state: "delivered" });
    show([piece()]);
    toggle().click();
    flushSync();
    dontSends()[0].click();
    await until(() => calls.changed === 1, "the refetch asked");
    expect(calls.dismissed).toEqual([]);
    expect(spoken()).toBe("The note from Planner was no longer waiting.");
    expect(document.querySelector(".waiting-error")).toBeNull();
    expect(dontSends()[0].getAttribute("aria-disabled")).toBeNull();
  });

  it("after a 409 the refetch removes the row focus was on: focus goes to the next Don't send, or the page places it", async () => {
    state.answer = new ApiError(409, { error: "not_waiting", state: "delivered" });
    const second = piece({ id: "m2", from: { id: "c5", number: 5, title: "Scribe" } });
    show([piece(), second], [second]);
    toggle().click();
    flushSync();
    dontSends()[0].focus();
    dontSends()[0].click();
    await until(() => dontSends().length === 1, "the refetch landed");
    await until(() => document.activeElement === dontSends()[0], "focus on the next");
    expect(dontSends()[0].getAttribute("aria-label")).toBe("Don't send the note from Scribe");
    /* The last one: the page's call. */
    unmount(component!);
    document.body.innerHTML = "";
    show([piece()], []);
    toggle().click();
    flushSync();
    dontSends()[0].focus();
    dontSends()[0].click();
    await until(() => calls.emptied === 1, "the page asked to place focus");
    expect(document.querySelector(".waiting-line")).toBeNull();
  });

  it("control: a 409 with focus elsewhere, moved on meanwhile, leaves it there", async () => {
    state.answer = new ApiError(409, { error: "not_waiting", state: "delivered" });
    const outside = document.createElement("button");
    document.body.append(outside);
    show([piece()], []);
    toggle().click();
    flushSync();
    dontSends()[0].focus();
    dontSends()[0].click();
    outside.focus();
    await until(() => document.querySelector(".waiting-line") === null, "the refetch landed");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(calls.emptied).toBe(0);
    expect(document.activeElement).toBe(outside);
  });

  it("a failure in transit keeps the note and says so in an alert", async () => {
    state.answer = new TypeError("Failed to fetch");
    show([piece()]);
    toggle().click();
    flushSync();
    dontSends()[0].click();
    await until(() => document.querySelector(".waiting-error") !== null, "the alert");
    const alert = document.querySelector(".waiting-error")!;
    expect(alert.getAttribute("role")).toBe("alert");
    expect(alert.textContent).toBe("Couldn't keep the note from Planner back; try again.");
    expect(calls).toEqual({ dismissed: [], changed: 0, emptied: 0 });
    expect(dontSends()).toHaveLength(1);
  });

  it("Send now passes what waits on with nothing typed, once per press, never while busy; absent without the page's say", () => {
    let sent = 0;
    const holder = reactive({ busy: false });
    calls = { dismissed: [], changed: 0, emptied: 0 };
    component = mount(WaitingMail, {
      target: document.body,
      props: {
        pieces: [piece()],
        get sendBusy() {
          return holder.busy;
        },
        onsendnow: () => (sent += 1),
        ondismissed: () => {},
        onchanged: () => {},
      },
    });
    flushSync();
    const button = document.querySelector<HTMLButtonElement>(".waiting-send")!;
    expect(button.textContent).toBe("Send now");
    expect(button.getAttribute("aria-label")).toBe("Send now, the notes with nothing typed");
    expect(line()).toBe("1 note from another chat will go with your next message Show Send now");
    button.click();
    expect(sent).toBe(1);
    holder.busy = true;
    flushSync();
    expect(button.getAttribute("aria-disabled")).toBe("true");
    button.click();
    expect(sent).toBe(1);
    unmount(component);
    document.body.innerHTML = "";
    show([piece()]);
    expect(document.querySelector(".waiting-send")).toBeNull();
  });

  it("Send now is described by the page's one sentence (`hint`), saying none of its own", () => {
    calls = { dismissed: [], changed: 0, emptied: 0 };
    component = mount(WaitingMail, {
      target: document.body,
      props: { pieces: [piece()], hint: "page-hint", onsendnow: () => {}, ondismissed: () => {}, onchanged: () => {} },
    });
    flushSync();
    expect(document.querySelector(".waiting-send")?.getAttribute("aria-describedby")).toBe("page-hint");
    expect(document.body.textContent).not.toContain("can read files");
    unmount(component);
    document.body.innerHTML = "";
    /* Control: no sentence on the page. */
    component = mount(WaitingMail, {
      target: document.body,
      props: { pieces: [piece()], onsendnow: () => {}, ondismissed: () => {}, onchanged: () => {} },
    });
    flushSync();
    expect(document.querySelector(".waiting-send")?.hasAttribute("aria-describedby")).toBe(false);
  });

  it("answers waiting name who answered", () => {
    show([piece({ kind: "answer", from: { id: "c4", number: 4, title: "Researcher" } })]);
    expect(line()).toBe("Researcher answered; the answer goes with your next message Show");
    toggle().click();
    flushSync();
    expect(dontSends()[0].getAttribute("aria-label")).toBe("Don't send the answer from Researcher");
  });

  it("CSP and house rules: no style attribute, rem sizes, a positioned scroller, aria-disabled not disabled", () => {
    expect(source).not.toMatch(/\sstyle=/);
    expect(source).not.toMatch(/font-size:\s*[\d.]+px/);
    expect(source).toMatch(/\.waiting-list \{[^}]*position: relative;[^}]*overflow-y: auto;/);
    expect(source).not.toMatch(/\sdisabled=/);
    expect(source).toContain('<Icon name="mail" />');
  });
});
