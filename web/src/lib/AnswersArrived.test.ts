/* The line for a question this chat is answering once what it asked other
 * chats has come back: it says whether the reply sent with it goes back
 * as the answer, Send now and Answer with a note… hand the question over
 * once (never while busy; "Send with a note…" when it still waits on
 * another chat), and Show is a disclosure over what arrived, drawn as the
 * transcript will draw it. */
import { afterEach, describe, expect, it } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { AnsweringRequest, MailPiece } from "./api";
import { reactive } from "./reactiveForTests.svelte";
import source from "./AnswersArrived.svelte?raw";
import AnswersArrived from "./AnswersArrived.svelte";

function piece(overrides: Partial<MailPiece> = {}): MailPiece {
  return {
    id: "a1",
    number: 30,
    kind: "answer",
    state: "queued",
    hold: null,
    from: { id: "c4", number: 4, title: "Critic" },
    to: { id: "c3", number: 3, title: "Researcher" },
    request_number: 21,
    text: "Use the Tuesday one.",
    text_chars: 20,
    created_at: "2026-09-30T10:00:00Z",
    ...overrides,
  };
}

function entry(overrides: Partial<AnsweringRequest> = {}): AnsweringRequest {
  return {
    request: piece({
      id: "r1",
      number: 12,
      kind: "request",
      state: "read",
      from: { id: "c5", number: 5, title: "Scribe" },
      request_number: null,
      text: "Which plumber?",
    }),
    closing: [piece()],
    open: [],
    ...overrides,
  };
}

let component: Record<string, unknown> | null = null;
let calls: { sent: string[]; noted: Array<[string, boolean]> };

function show(initial: AnsweringRequest, extra: Record<string, unknown> = {}): { busy: boolean } {
  const holder = reactive({ busy: false });
  calls = { sent: [], noted: [] };
  component = mount(AnswersArrived, {
    target: document.body,
    props: {
      ...extra,
      entry: initial,
      get busy() {
        return holder.busy;
      },
      onsendnow: (item: AnsweringRequest) => calls.sent.push(item.request.id),
      onnote: (item: AnsweringRequest, answers: boolean) => calls.noted.push([item.request.id, answers]),
    },
  });
  flushSync();
  return holder;
}

function text(node: Element | null | undefined): string {
  return node?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

function button(name: string): HTMLButtonElement {
  return document.querySelector<HTMLButtonElement>(`.arrived-${name}`)!;
}

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("AnswersArrived", () => {
  it("says the reply sent with it goes back as the answer; Send now and Answer with a note… hand it over once", () => {
    show(entry());
    expect(text(document.querySelector(".arrived-line"))).toBe(
      "The answer this chat asked for has arrived. The reply you send with it goes to Scribe as its answer.",
    );
    expect(button("send").textContent).toBe("Send now");
    expect(button("send").getAttribute("aria-label")).toBe("Send now, for the question from Scribe");
    expect(button("note").textContent).toBe("Answer with a note…");
    button("send").click();
    button("note").click();
    expect(calls).toEqual({ sent: ["r1"], noted: [["r1", true]] });
  });

  it("still waiting on another chat: says so, and the note is not the answer yet", () => {
    show(entry({ open: [piece({ id: "s1", number: 31, kind: "request", state: "queued", to: { id: "c2", number: 2, title: "Planner" } })] }));
    expect(text(document.querySelector(".arrived-line"))).toBe(
      "An answer this chat asked for has arrived. Scribe's question still waits for Planner.",
    );
    expect(button("note").textContent).toBe("Send with a note…");
    button("note").click();
    expect(calls.noted).toEqual([["r1", false]]);
  });

  it("while busy both choices are aria-disabled and do nothing", () => {
    const holder = show(entry());
    holder.busy = true;
    flushSync();
    expect(button("send").getAttribute("aria-disabled")).toBe("true");
    expect(button("note").getAttribute("aria-disabled")).toBe("true");
    button("send").click();
    button("note").click();
    expect(calls).toEqual({ sent: [], noted: [] });
  });

  it("Show is a disclosure over what arrived, closed at first, each drawn as the transcript will", () => {
    show(entry());
    const toggle = button("toggle");
    const list = document.getElementById(toggle.getAttribute("aria-controls")!)!;
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(list.hidden).toBe(true);
    toggle.click();
    flushSync();
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(toggle.textContent).toBe("Hide");
    expect(list.hidden).toBe(false);
    expect([...list.querySelectorAll(".mail-label")].map(text)).toEqual(["Answer from Critic"]);
    expect([...list.querySelectorAll(".mail-body")].map(text)).toEqual(["Use the Tuesday one."]);
  });

  it("nothing arrived and nothing to wait for: no Show", () => {
    show(entry({ closing: [] }));
    expect(text(document.querySelector(".arrived-line"))).toBe("The reply you send now goes to Scribe as its answer.");
    expect(document.querySelector(".arrived-toggle")).toBeNull();
  });

  it("Send now and the note are described by the page's one sentence (`hint`), saying none of their own", () => {
    show(entry(), { hint: "page-hint" });
    expect(button("send").getAttribute("aria-describedby")).toBe("page-hint");
    expect(button("note").getAttribute("aria-describedby")).toBe("page-hint");
    expect(document.body.textContent).not.toContain("can read files");
    unmount(component!);
    document.body.innerHTML = "";
    /* Control: no sentence on the page. */
    show(entry());
    expect(button("send").hasAttribute("aria-describedby")).toBe(false);
  });

  it("CSP and house rules: no style attribute, rem sizes, aria-disabled not disabled", () => {
    expect(source).not.toMatch(/\sstyle=/);
    expect(source).not.toMatch(/font-size:\s*[\d.]+px/);
    expect(source).not.toMatch(/\sdisabled=/);
  });
});
