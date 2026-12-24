/* @-mentions in a project composer. The message box keeps focus, a plain
 * textbox that autocompletes: @ at a word start opens the lazy picker (a
 * listbox of the project's other chats, the box pointing at the active row,
 * which is scrolled into view), the arrows move, Tab and Enter pick only
 * while it lists, Escape closes it keeping the text (until that @ is gone),
 * Ctrl/Cmd+Enter sends without picking, and an IME's keys do nothing. The
 * header and the match count are voiced as it opens. A pick splices
 * `@[#N Title] ` in. A chat that can't message gets the explanation and no
 * list. Under the box, "Mentions:" reads the tokens as names. The real Composer is mounted into jsdom with state-proxied
 * props, so `value` reads back as a parent's bind would. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
// @ts-expect-error -- svelte/internal/client is untyped
import { proxy } from "svelte/internal/client";
import type { MentionChat, MentionContext } from "./mentions";

vi.mock("./toggles", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./toggles")>();
  return { ...actual, loadToggles: () => ({ stream: true }), saveToggles: () => {} };
});

import Composer from "./Composer.svelte";

const CHATS: MentionChat[] = [
  { id: "c4", project_number: 4, title: "Critic" },
  { id: "c3", project_number: 3, title: "Researcher" },
  { id: "c2", project_number: 2, title: "Planner" },
  { id: "c1", project_number: 1, title: "Scribe" },
];

interface Props {
  value: string;
  onsend: () => void;
  mentions: MentionContext | null;
  busy?: boolean;
}

let component: Record<string, unknown> | null = null;

function mountComposer(mentions: Partial<MentionContext> | null, value = ""): Props {
  const context: MentionContext | null =
    mentions === null ? null : { chats: CHATS, self: "c2", messaging: "on", refresh: vi.fn(), ...mentions };
  const props: Props = proxy({ value, onsend: vi.fn(), mentions: context, busy: false });
  component = mount(Composer, { target: document.body, props });
  flushSync();
  return props;
}

function box(): HTMLTextAreaElement {
  const el = document.querySelector<HTMLTextAreaElement>("textarea");
  if (el === null) throw new Error("no textarea");
  return el;
}

function typeAt(text: string, caret = text.length): void {
  const el = box();
  el.focus();
  el.value = text;
  el.setSelectionRange(caret, caret);
  el.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

function press(key: string, init: KeyboardEventInit = {}): KeyboardEvent {
  const event = new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true, ...init });
  box().dispatchEvent(event);
  flushSync();
  return event;
}

function listbox(): HTMLElement | null {
  return document.querySelector<HTMLElement>('[role="listbox"]');
}

function options(): HTMLElement[] {
  return [...document.querySelectorAll<HTMLElement>('[role="option"]')];
}

function rowTexts(): string[] {
  return options().map((row) => row.textContent?.replace(/\s+/g, " ").trim() ?? "");
}

function picker(): HTMLElement | null {
  return document.querySelector<HTMLElement>(".mention-picker");
}

function live(): string {
  return document.querySelector(".composer [aria-live]")?.textContent ?? "";
}

function echo(): string | null {
  return document.querySelector(".mention-echo")?.textContent?.replace(/\s+/g, " ").trim() ?? null;
}

async function opened(): Promise<void> {
  await vi.waitFor(() => expect(listbox()).not.toBeNull());
  flushSync();
}

/* Long enough for the lazy picker to have drawn, had it opened. */
async function settled(): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, 30));
  flushSync();
}

const HEADER = "This chat's model sees the mention and decides what to send.";

beforeEach(() => {
  document.body.innerHTML = "";
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("the picker opens on @", () => {
  it("lists the project's other chats; the box stays a textbox and points at the first row", async () => {
    mountComposer({});
    const el = box();
    /* No role on a textarea (ARIA in HTML allows none), and nothing a
     * textbox doesn't support. */
    expect(el.hasAttribute("role")).toBe(false);
    expect(el.hasAttribute("aria-expanded")).toBe(false);
    expect(el.getAttribute("aria-autocomplete")).toBe("list");
    expect(el.hasAttribute("aria-controls")).toBe(false);
    expect(el.hasAttribute("aria-activedescendant")).toBe(false);
    typeAt("Ask @");
    await opened();
    /* This chat (Planner) is left out; the list's order is kept. */
    expect(rowTexts()).toEqual(["Critic", "Researcher", "Scribe"]);
    const list = listbox()!;
    expect(el.hasAttribute("aria-expanded")).toBe(false);
    expect(el.getAttribute("aria-controls")).toBe(list.id);
    expect(el.getAttribute("aria-activedescendant")).toBe(options()[0].id);
    expect(options().map((row) => row.getAttribute("aria-selected"))).toEqual(["true", "false", "false"]);
    expect(list.getAttribute("aria-label")).toBe("Chats to mention");
    /* One line says what a mention is, and the list points at it. */
    const head = document.getElementById(list.getAttribute("aria-describedby")!);
    expect(head?.textContent).toBe(HEADER);
    expect(document.activeElement).toBe(el);
    /* The list never takes focus, so its description is voiced as it
     * opens, with the count; narrowing says the count alone. */
    expect(live()).toBe(`${HEADER} 3 chats match.`);
    typeAt("Ask @i");
    expect(live()).toBe("2 chats match.");
  });

  it("narrows by title ignoring case, and by number", async () => {
    mountComposer({});
    typeAt("@RES");
    await opened();
    expect(rowTexts()).toEqual(["Researcher"]);
    expect(live()).toBe(`${HEADER} 1 chat matches.`);
    typeAt("@#1");
    expect(rowTexts()).toEqual(["Scribe"]);
    typeAt("@4");
    expect(rowTexts()).toEqual(["Critic"]);
    typeAt("@zzz");
    expect(listbox()).toBeNull();
    expect(picker()?.textContent).toContain("No chat matches.");
    expect(box().hasAttribute("aria-controls")).toBe(false);
    expect(box().hasAttribute("aria-activedescendant")).toBe(false);
    expect(live()).toBe("No chat matches.");
  });

  it("only at a word start: never inside me@x.com; after a space or an opening bracket", async () => {
    mountComposer({});
    /* The positive first, so the lazy picker has loaded and would show. */
    typeAt("see (@crit");
    await opened();
    expect(rowTexts()).toEqual(["Critic"]);
    typeAt("write to me@x");
    await settled();
    expect(picker()).toBeNull();
    expect(box().hasAttribute("aria-activedescendant")).toBe(false);
    typeAt("say @");
    await opened();
    expect(rowTexts()).toHaveLength(3);
  });

  it("a query with a space that matches nothing is plain text; one that matches stays open", async () => {
    mountComposer({ chats: [...CHATS, { id: "c5", project_number: 5, title: "New conversation" }] });
    typeAt("@new con");
    await opened();
    expect(rowTexts()).toEqual(["New conversation"]);
    typeAt("@new cat");
    expect(picker()).toBeNull();
    expect(box().hasAttribute("aria-controls")).toBe(false);
  });

  it("asks for the chat list afresh as it opens, once per opening", async () => {
    const props = mountComposer({});
    const refresh = props.mentions!.refresh as ReturnType<typeof vi.fn>;
    typeAt("@");
    await opened();
    typeAt("@r");
    expect(refresh).toHaveBeenCalledTimes(1);
    press("Escape");
    typeAt("@r @");
    expect(refresh).toHaveBeenCalledTimes(2);
  });

  it("says when the list hasn't come, and when there is no other chat", async () => {
    const props = mountComposer({ chats: null });
    typeAt("@");
    await vi.waitFor(() => expect(picker()).not.toBeNull());
    expect(picker()?.textContent).toContain("Loading the chats…");
    expect(live()).toBe(`${HEADER} Loading the chats…`);
    expect(listbox()).toBeNull();
    props.mentions = { ...props.mentions!, chats: [{ id: "c2", project_number: 2, title: "Planner" }] };
    flushSync();
    expect(picker()?.textContent).toContain("There are no other chats in this project yet.");
  });

  it("a list that failed to load says so, never that there is no other chat, and asks again as it opens", async () => {
    const props = mountComposer({ chats: null, failed: true });
    typeAt("@");
    await vi.waitFor(() => expect(picker()).not.toBeNull());
    const shown = picker()?.textContent ?? "";
    expect(shown).toContain("This project's chats couldn't be loaded; try again in a moment.");
    expect(shown).not.toContain("There are no other chats");
    expect(shown).not.toContain("No chat matches.");
    expect(live()).toBe(`${HEADER} This project's chats couldn't be loaded; try again in a moment.`);
    expect(props.mentions!.refresh).toHaveBeenCalledTimes(1);
    /* The retry lands: the rows. */
    props.mentions = { ...props.mentions!, chats: CHATS, failed: false };
    flushSync();
    await opened();
    expect(rowTexts()).toEqual(["Critic", "Researcher", "Scribe"]);
  });

  it("lists at most 50, saying how many match", async () => {
    const many = Array.from({ length: 60 }, (_, i) => ({ id: `m${i}`, project_number: i + 10, title: `Chat ${i}` }));
    mountComposer({ chats: many, self: null });
    typeAt("@");
    await opened();
    expect(options()).toHaveLength(50);
    expect(picker()?.textContent).toContain("Showing 50 of 60");
    expect(live()).toBe(`${HEADER} 60 chats match.`);
  });

  it("puts a chat's number beside a title two chats share", async () => {
    mountComposer({
      chats: [
        { id: "a", project_number: 7, title: "Notes" },
        { id: "b", project_number: 8, title: "notes" },
        { id: "c", project_number: 9, title: "Critic" },
      ],
      self: null,
    });
    typeAt("@");
    await opened();
    expect(rowTexts()).toEqual(["Notes #7", "notes #8", "Critic"]);
  });
});

describe("the picker's keys", () => {
  it("the active row is scrolled into view as the arrows move it (focus stays in the box)", async () => {
    const many = Array.from({ length: 20 }, (_, i) => ({ id: `m${i}`, project_number: i + 10, title: `Chat ${i}` }));
    const scrolled: Array<{ id: string; options: unknown }> = [];
    const had = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollIntoView");
    HTMLElement.prototype.scrollIntoView = function (this: HTMLElement, options?: unknown) {
      scrolled.push({ id: this.id, options });
    } as HTMLElement["scrollIntoView"];
    try {
      mountComposer({ chats: many, self: null });
      typeAt("@");
      await opened();
      scrolled.length = 0;
      for (let i = 0; i < 12; i++) press("ArrowDown");
      await vi.waitFor(() => expect(scrolled.at(-1)?.id).toBe(options()[12].id));
      expect(scrolled.at(-1)?.options).toEqual({ block: "nearest" });
      expect(box().getAttribute("aria-activedescendant")).toBe(options()[12].id);
      press("ArrowUp");
      press("ArrowUp");
      await vi.waitFor(() => expect(scrolled.at(-1)?.id).toBe(options()[10].id));
      /* Wrapping up from the first row goes to the last, out of sight. */
      for (let i = 0; i < 11; i++) press("ArrowUp");
      await vi.waitFor(() => expect(scrolled.at(-1)?.id).toBe(options()[19].id));
    } finally {
      if (had !== undefined) Object.defineProperty(HTMLElement.prototype, "scrollIntoView", had);
      else delete (HTMLElement.prototype as Partial<HTMLElement>).scrollIntoView;
    }
  });

  it("the arrows move the active row and wrap; the caret stays", async () => {
    mountComposer({});
    typeAt("@");
    await opened();
    const el = box();
    expect(press("ArrowDown").defaultPrevented).toBe(true);
    expect(el.getAttribute("aria-activedescendant")).toBe(options()[1].id);
    expect(options()[1].getAttribute("aria-selected")).toBe("true");
    press("ArrowDown");
    press("ArrowDown");
    expect(el.getAttribute("aria-activedescendant")).toBe(options()[0].id);
    expect(press("ArrowUp").defaultPrevented).toBe(true);
    expect(el.getAttribute("aria-activedescendant")).toBe(options()[2].id);
  });

  it("Enter picks while it lists: the token and a space replace @query, the caret after them", async () => {
    const props = mountComposer({}, "");
    typeAt("Ask @re and go", 7);
    await opened();
    expect(rowTexts()).toEqual(["Researcher"]);
    const event = press("Enter");
    expect(event.defaultPrevented).toBe(true);
    flushSync();
    expect(props.value).toBe("Ask @[#3 Researcher] and go");
    await vi.waitFor(() => expect(box().selectionStart).toBe("Ask @[#3 Researcher] ".length));
    expect(picker()).toBeNull();
    expect(box().hasAttribute("aria-activedescendant")).toBe(false);
    expect(live()).toBe("Mentioned Researcher.");
    expect(props.onsend).not.toHaveBeenCalled();
  });

  it("a space already after the caret is reused", async () => {
    const props = mountComposer({});
    typeAt("@cr now", 3);
    await opened();
    press("Enter");
    expect(props.value).toBe("@[#4 Critic] now");
    await vi.waitFor(() => expect(box().selectionStart).toBe("@[#4 Critic] ".length));
  });

  it("Tab picks the active row too; Shift+Tab moves on as ever", async () => {
    const props = mountComposer({});
    typeAt("@");
    await opened();
    expect(press("Tab", { shiftKey: true }).defaultPrevented).toBe(false);
    press("ArrowDown");
    expect(press("Tab").defaultPrevented).toBe(true);
    expect(props.value).toBe("@[#3 Researcher] ");
  });

  it("Escape closes it keeping what was typed; the same @ stays closed, a new one opens", async () => {
    const props = mountComposer({});
    typeAt("Hi @re");
    await opened();
    expect(press("Escape").defaultPrevented).toBe(true);
    expect(picker()).toBeNull();
    expect(props.value).toBe("Hi @re");
    typeAt("Hi @res");
    expect(picker()).toBeNull();
    /* Closed, Enter is a newline again. */
    expect(press("Enter").defaultPrevented).toBe(false);
    expect(props.value).toBe("Hi @res");
    typeAt("Hi @res and @");
    await opened();
    expect(rowTexts()).toHaveLength(3);
  });

  it("an @ closed with Escape is forgotten once it is gone: sent, or deleted and typed again", async () => {
    const props = mountComposer({});
    typeAt("@re");
    await opened();
    press("Escape");
    expect(picker()).toBeNull();
    /* Sent: the text empties. The next message's leading @ opens. */
    props.value = "";
    flushSync();
    typeAt("@");
    await opened();
    expect(rowTexts()).toHaveLength(3);
    press("Escape");
    expect(picker()).toBeNull();
    /* Deleted and typed again at the same place. */
    typeAt("");
    typeAt("@");
    await opened();
    expect(rowTexts()).toHaveLength(3);
  });

  it("a new @ typed right before a closed one opens, though the closed one is still there", async () => {
    mountComposer({});
    typeAt("@re");
    await opened();
    press("Escape");
    const el = box();
    el.value = "@@re";
    el.setSelectionRange(1, 1);
    el.dispatchEvent(new InputEvent("input", { data: "@", inputType: "insertText", bubbles: true }));
    flushSync();
    await opened();
    expect(rowTexts()).toHaveLength(3);
  });

  it("control: an @ closed with Escape stays closed while it is there", async () => {
    mountComposer({});
    typeAt("@re");
    await opened();
    press("Escape");
    typeAt("@res");
    await settled();
    expect(picker()).toBeNull();
    typeAt("@re");
    await settled();
    expect(picker()).toBeNull();
  });

  it("Enter is a newline and Tab moves on when nothing is listed", async () => {
    mountComposer({});
    typeAt("@zzz");
    await vi.waitFor(() => expect(picker()).not.toBeNull());
    expect(press("Enter").defaultPrevented).toBe(false);
    expect(press("Tab").defaultPrevented).toBe(false);
    expect(press("ArrowDown").defaultPrevented).toBe(false);
  });

  it("Ctrl/Cmd+Enter sends and closes it without picking", async () => {
    const props = mountComposer({});
    typeAt("Hello @re");
    await opened();
    expect(press("Enter", { ctrlKey: true }).defaultPrevented).toBe(true);
    expect(props.onsend).toHaveBeenCalledTimes(1);
    expect(props.value).toBe("Hello @re");
    expect(picker()).toBeNull();
    typeAt("Hello @re");
    await opened();
    press("Enter", { metaKey: true });
    expect(props.onsend).toHaveBeenCalledTimes(2);
    expect(props.value).toBe("Hello @re");
  });

  it("an IME's keys do nothing to it", async () => {
    const props = mountComposer({});
    typeAt("@re");
    await opened();
    expect(press("Enter", { isComposing: true }).defaultPrevented).toBe(false);
    expect(press("ArrowDown", { isComposing: true }).defaultPrevented).toBe(false);
    expect(press("Escape", { isComposing: true }).defaultPrevented).toBe(false);
    expect(props.value).toBe("@re");
    expect(listbox()).not.toBeNull();
  });

  it("a click picks a row; pointer down on it keeps focus in the box", async () => {
    const props = mountComposer({});
    typeAt("@");
    await opened();
    const row = options()[2];
    /* jsdom has no PointerEvent; the listener goes by the type. */
    const down = new MouseEvent("pointerdown", { bubbles: true, cancelable: true });
    row.dispatchEvent(down);
    expect(down.defaultPrevented).toBe(true);
    row.click();
    flushSync();
    expect(props.value).toBe("@[#1 Scribe] ");
    await vi.waitFor(() => expect(document.activeElement).toBe(box()));
  });

  it("closes when focus leaves the box, when the chat gets busy, and when the text changes under it", async () => {
    const props = mountComposer({});
    typeAt("@");
    await opened();
    box().blur();
    flushSync();
    expect(picker()).toBeNull();
    typeAt("@");
    await opened();
    props.busy = true;
    flushSync();
    expect(picker()).toBeNull();
    props.busy = false;
    flushSync();
    typeAt("@");
    await opened();
    props.value = "";
    flushSync();
    expect(picker()).toBeNull();
  });
});

describe("a chat that can't message", () => {
  it("no tools: the picker explains instead of listing, and the keys stay the box's", async () => {
    const props = mountComposer({ messaging: "no_tools" });
    typeAt("@re");
    await vi.waitFor(() => expect(picker()).not.toBeNull());
    expect(picker()?.textContent?.trim()).toBe(
      "This chat can't message other chats (its model has no tools). A mention here is just text.",
    );
    expect(listbox()).toBeNull();
    /* No list can appear: the box doesn't say it autocompletes. */
    const el = box();
    expect(el.hasAttribute("role")).toBe(false);
    expect(el.hasAttribute("aria-autocomplete")).toBe(false);
    expect(el.hasAttribute("aria-controls")).toBe(false);
    expect(el.hasAttribute("aria-expanded")).toBe(false);
    expect(live()).toBe("This chat can't message other chats (its model has no tools). A mention here is just text.");
    expect(press("Enter").defaultPrevented).toBe(false);
    expect(props.value).toBe("@re");
  });

  it("tools that can't send: says so in its own words", async () => {
    mountComposer({ messaging: "off" });
    typeAt("@");
    await vi.waitFor(() => expect(picker()).not.toBeNull());
    expect(picker()?.textContent).toContain("(its model's tools can't send messages)");
    expect(listbox()).toBeNull();
  });
});

describe("the Mentions: line", () => {
  it("reads the tokens as names: the current title, #N beside a shared title, (deleted)", () => {
    mountComposer(
      {
        chats: [...CHATS, { id: "c9", project_number: 9, title: "Planner" }],
      },
      "@[#3 Old name] and @[#2 Planner], @[#8 Gone] and @[#3 again]",
    );
    expect(echo()).toBe("Mentions: @Researcher @Planner #2 @Gone (deleted)");
  });

  it("is absent with no token, and follows the text as it changes", () => {
    const props = mountComposer({}, "no tokens, just me@x.com");
    expect(echo()).toBeNull();
    props.value = "for @[#1 Scribe]";
    flushSync();
    expect(echo()).toBe("Mentions: @Scribe");
  });
});

describe("a Simple composer", () => {
  it("has no picker, no autocomplete and no Mentions: line", async () => {
    mountComposer(null, "@[#3 Researcher]");
    const el = box();
    expect(el.hasAttribute("role")).toBe(false);
    expect(el.hasAttribute("aria-expanded")).toBe(false);
    expect(el.hasAttribute("aria-autocomplete")).toBe(false);
    typeAt("@");
    await settled();
    expect(picker()).toBeNull();
    expect(live()).toBe("");
    expect(echo()).toBeNull();
    expect(press("Enter").defaultPrevented).toBe(false);
  });
});

describe("the picker's source", () => {
  it("is its own chunk: imported lazily, never statically", async () => {
    const source = (await import("./Composer.svelte?raw")).default;
    expect(source).toMatch(/import\("\.\/MentionPicker\.svelte"\)/);
    expect(source).not.toMatch(/^\s*import\s+\w+\s+from\s+"\.\/MentionPicker\.svelte"/m);
  });

  it("has no style attribute, and its sizes are in rem", async () => {
    const source = (await import("./MentionPicker.svelte?raw")).default;
    expect(source).not.toMatch(/\sstyle=/);
    expect(source).not.toMatch(/font-size:\s*[\d.]+px/);
    const composer = (await import("./Composer.svelte?raw")).default;
    expect(composer).not.toMatch(/\sstyle=/);
  });
});
