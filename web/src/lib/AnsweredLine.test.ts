/* The line under a reply that answered a question from another chat:
 * where the answer went, with the chat that asked to open in the app, or
 * why none went; nothing at all for a reply that answered none. */
import { afterEach, describe, expect, it } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { MailPiece } from "./api";
import source from "./AnsweredLine.svelte?raw";
import AnsweredLine from "./AnsweredLine.svelte";

function piece(overrides: Partial<MailPiece> = {}): MailPiece {
  return {
    id: "q1",
    number: 12,
    kind: "request",
    state: "answered",
    hold: null,
    from: { id: "c2", number: 2, title: "Planner" },
    to: { id: "c3", number: 3, title: "Researcher" },
    request_number: null,
    text: "Which plumber?",
    text_chars: 14,
    created_at: "2026-09-30T10:00:00Z",
    ...overrides,
  };
}

const ANSWER = piece({
  id: "ans",
  number: 20,
  kind: "answer",
  state: "queued",
  from: { id: "c3", number: 3, title: "Researcher" },
  to: { id: "c2", number: 2, title: "Planner" },
  request_number: 12,
});

let component: Record<string, unknown> | null = null;

function show(props: Record<string, unknown>): void {
  component = mount(AnsweredLine, { target: document.body, props });
  flushSync();
}

function lines(): string[] {
  return [...document.querySelectorAll(".answered-line")].map(
    (node) => node.textContent?.replace(/\s+/g, " ").trim() ?? "",
  );
}

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("AnsweredLine", () => {
  it("Sent to Planner as its answer · Open Planner, the link in-app", () => {
    const routes: unknown[] = [];
    show({ answers: [ANSWER], carried: [piece()], onnavigate: (route: unknown) => routes.push(route) });
    expect(lines()).toEqual(["Sent to Planner as its answer · Open Planner"]);
    const link = document.querySelector<HTMLAnchorElement>(".answered-open")!;
    expect(link.getAttribute("href")).toBe("/c/c2");
    link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(routes).toEqual([{ kind: "chat", id: "c2" }]);
  });

  it("a question waiting on the answers the reply asked for says so", () => {
    show({ answers: [], carried: [piece({ state: "read" })] });
    expect(lines()).toEqual(["Planner's question waits for the answers this reply asked for · Open Planner"]);
  });

  it("the asker deleted: no link", () => {
    show({ answers: [{ ...ANSWER, state: "withdrawn", to: { id: null, number: 2, title: "Planner" } }], carried: [] });
    expect(lines()).toEqual(["Planner was deleted before its answer arrived"]);
    expect(document.querySelector(".answered-open")).toBeNull();
  });

  it("nothing for a reply that answered none, or a question a later reply answered", () => {
    show({ answers: [], carried: [] });
    expect(document.querySelector(".answered-lines")).toBeNull();
    unmount(component!);
    document.body.innerHTML = "";
    show({ answers: [], carried: [piece()] });
    expect(document.querySelector(".answered-lines")).toBeNull();
  });

  it("CSP and house rules: no style attribute, rem sizes", () => {
    expect(source).not.toMatch(/\sstyle=/);
    expect(source).not.toMatch(/font-size:\s*[\d.]+px/);
  });
});
