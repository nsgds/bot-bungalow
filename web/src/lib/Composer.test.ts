/* The composer's reasoning control follows the model's shape —
 * `switch` renders a "Reasoning" checkbox over off/on, `dial` a select over
 * the row's levels with the default selected (aria-label "Reasoning effort",
 * visible text "Reasoning" AFTER the control since M4), `none` (and a gone
 * row) nothing at all. The real Composer is mounted into jsdom;
 * its props object is a Svelte state proxy so the $bindable level can be
 * read back after a change, the way a parent's bind: would see it. The
 * level is per-model state: unlike Streaming it must
 * never be persisted as an account default. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
// @ts-expect-error -- svelte/internal/client is untyped
import { proxy } from "svelte/internal/client";
import type { ReasoningConfig } from "./api";

const state = vi.hoisted(() => ({ saved: [] as unknown[] }));

vi.mock("./toggles", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./toggles")>();
  return {
    ...actual,
    /* No /api/me, no storage: a synchronous seed and a recording save. */
    loadToggles: () => ({ stream: true }),
    saveToggles: (toggles: unknown) => {
      state.saved.push(toggles);
    },
  };
});

import Composer from "./Composer.svelte";

const SWITCH: ReasoningConfig = { shape: "switch", levels: ["off", "on"], default: "off" };
const DIAL: ReasoningConfig = { shape: "dial", levels: ["low", "medium", "high"], default: "medium" };
const ALWAYS_ON: ReasoningConfig = { shape: "none", levels: ["on"], default: "on" };

interface Props {
  onsend: () => void;
  reasoning: ReasoningConfig | null;
  reasoningLevel: string | null;
  busy?: boolean;
}

let component: Record<string, unknown> | null = null;

/* The proxy makes the props reactive AND bindable: Svelte's prop runtime
 * writes a $bindable back into a state-proxied props object, so
 * `props.reasoningLevel` is what a parent's bind:reasoningLevel would hold. */
function mountComposer(props: Omit<Props, "onsend"> & Partial<Pick<Props, "onsend">>): Props {
  const bound: Props = proxy({ onsend: vi.fn(), ...props });
  component = mount(Composer, { target: document.body, props: bound });
  flushSync();
  return bound;
}

function checkboxes(): HTMLInputElement[] {
  return Array.from(document.querySelectorAll<HTMLInputElement>('.toggles input[type="checkbox"]'));
}

function labelOf(input: HTMLInputElement): string {
  return input.closest("label")?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

function reasoningCheckbox(): HTMLInputElement | null {
  return checkboxes().find((input) => labelOf(input) === "Reasoning") ?? null;
}

function effortSelect(): HTMLSelectElement | null {
  return document.querySelector<HTMLSelectElement>('select[aria-label="Reasoning effort"]');
}

function togglesText(): string {
  return document.querySelector(".toggles")?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

beforeEach(() => {
  document.body.innerHTML = "";
  state.saved = [];
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("Composer reasoning control", () => {
  it("switch: a Reasoning checkbox bound to off/on, never persisted as a default", () => {
    const props = mountComposer({ reasoning: SWITCH, reasoningLevel: "off" });
    const box = reasoningCheckbox();
    if (box === null) throw new Error("no Reasoning checkbox");
    expect(box.checked).toBe(false);
    expect(effortSelect()).toBeNull();
    /* Reasoning + Streaming (M5.2 retired Longer responses with the second cap). */
    expect(checkboxes().map(labelOf)).toEqual(["Reasoning", "Streaming"]);

    box.click();
    flushSync();
    expect(props.reasoningLevel).toBe("on");
    expect(box.checked).toBe(true);
    box.click();
    flushSync();
    expect(props.reasoningLevel).toBe("off");
    expect(box.checked).toBe(false);
    /* The level is per-model state: no account-default save. */
    expect(state.saved).toEqual([]);

    /* Control: a Streaming flip IS persisted, and carries no reasoning key. */
    const streaming = checkboxes().find((input) => labelOf(input) === "Streaming");
    if (streaming === undefined) throw new Error("no Streaming checkbox");
    streaming.click();
    flushSync();
    expect(state.saved).toEqual([{ stream: false }]);
  });

  it("switch: seeded at on renders checked", () => {
    mountComposer({ reasoning: SWITCH, reasoningLevel: "on" });
    expect(reasoningCheckbox()?.checked).toBe(true);
  });

  it("dial: a Reasoning effort select over the levels, in order, with the default selected", () => {
    const props = mountComposer({ reasoning: DIAL, reasoningLevel: null });
    const select = effortSelect();
    if (select === null) throw new Error("no effort select");
    expect(Array.from(select.options).map((option) => option.value)).toEqual([
      "low",
      "medium",
      "high",
    ]);
    /* Unseeded (null) shows the row's default without writing anything. */
    expect(select.value).toBe("medium");
    expect(props.reasoningLevel).toBeNull();
    expect(reasoningCheckbox()).toBeNull();
    /* Control THEN label — the select is the label's first child and the
     * visible text is the short "Reasoning"; the fuller name is aria only. */
    const label = select.closest("label");
    if (label === null) throw new Error("select not inside its label");
    expect(label.firstElementChild).toBe(select);
    /* The label's OWN text (the options' text is the select's). */
    const ownText = Array.from(label.childNodes)
      .filter((node) => node.nodeType === Node.TEXT_NODE)
      .map((node) => node.textContent)
      .join("")
      .replace(/\s+/g, " ")
      .trim();
    expect(ownText).toBe("Reasoning");
    expect(label.lastChild?.nodeType).toBe(Node.TEXT_NODE);
    expect(label.lastChild?.textContent?.trim()).toBe("Reasoning");

    select.value = "low";
    select.dispatchEvent(new Event("change", { bubbles: true }));
    flushSync();
    expect(props.reasoningLevel).toBe("low");
    expect(select.value).toBe("low");
    expect(state.saved).toEqual([]);
  });

  it("dial: a seeded level is the one selected; a level the row lacks shows the default", () => {
    mountComposer({ reasoning: DIAL, reasoningLevel: "high" });
    expect(effortSelect()?.value).toBe("high");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    /* A stale level (a reclassified row): the default, never a blank select. */
    mountComposer({ reasoning: DIAL, reasoningLevel: "on" });
    expect(effortSelect()?.value).toBe("medium");
  });

  it("none and a gone row: no reasoning control at all", () => {
    mountComposer({ reasoning: ALWAYS_ON, reasoningLevel: "on" });
    expect(reasoningCheckbox()).toBeNull();
    expect(effortSelect()).toBeNull();
    expect(checkboxes().map(labelOf)).toEqual(["Streaming"]);
    expect(togglesText()).not.toContain("Reasoning");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    mountComposer({ reasoning: null, reasoningLevel: null });
    expect(reasoningCheckbox()).toBeNull();
    expect(effortSelect()).toBeNull();
    expect(togglesText()).not.toContain("Reasoning");
  });

  it("the control follows a config change (the new-chat picker switching models)", () => {
    const props = mountComposer({ reasoning: DIAL, reasoningLevel: "high" });
    expect(effortSelect()).not.toBeNull();
    props.reasoning = SWITCH;
    props.reasoningLevel = "off";
    flushSync();
    expect(effortSelect()).toBeNull();
    expect(reasoningCheckbox()?.checked).toBe(false);
    props.reasoning = ALWAYS_ON;
    props.reasoningLevel = "on";
    flushSync();
    expect(reasoningCheckbox()).toBeNull();
    expect(effortSelect()).toBeNull();
  });

  it("has no Longer responses toggle (M5.2: one output cap, nothing to select)", () => {
    mountComposer({ reasoning: null, reasoningLevel: null });
    expect(togglesText()).not.toContain("Longer responses");
    expect(togglesText()).not.toContain("Allow longer");
    expect(checkboxes().map(labelOf)).toEqual(["Streaming"]);
  });

  it("waits out a generation like the other toggles", () => {
    mountComposer({ reasoning: DIAL, reasoningLevel: "medium", busy: true });
    expect(effortSelect()?.disabled).toBe(true);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    mountComposer({ reasoning: SWITCH, reasoningLevel: "off", busy: true });
    expect(reasoningCheckbox()?.disabled).toBe(true);
  });
});

describe("Composer attach button", () => {
  it("draws the paperclip as an inline SVG, not an emoji; the aria-label stays", () => {
    mountComposer({ reasoning: null, reasoningLevel: null });
    const button = document.querySelector<HTMLButtonElement>('button[aria-label="Attach files"]');
    if (button === null) throw new Error("no attach button");
    expect(button.querySelector('svg[data-icon="paperclip"][aria-hidden="true"]')).not.toBeNull();
    expect(button.textContent?.trim()).toBe("");
    expect(button.innerHTML).not.toContain("\u{1F4CE}");
  });
});

describe("Enter", () => {
  function textarea(): HTMLTextAreaElement {
    const el = document.querySelector<HTMLTextAreaElement>("textarea");
    if (!el) throw new Error("no textarea");
    return el;
  }

  function type(text: string): void {
    const el = textarea();
    el.value = text;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
  }

  function press(init: KeyboardEventInit): KeyboardEvent {
    const event = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true, ...init });
    textarea().dispatchEvent(event);
    flushSync();
    return event;
  }

  it("a bare Enter inserts a newline and never sends", () => {
    const props = mountComposer({ reasoning: null, reasoningLevel: null });
    type("hello");
    const event = press({});
    expect(props.onsend).not.toHaveBeenCalled();
    /* Not prevented: the textarea keeps its default, the newline. */
    expect(event.defaultPrevented).toBe(false);
    expect(press({ shiftKey: true }).defaultPrevented).toBe(false);
    expect(props.onsend).not.toHaveBeenCalled();
  });

  it("Ctrl+Enter and Cmd+Enter send when there is something to send", () => {
    const props = mountComposer({ reasoning: null, reasoningLevel: null });
    /* Empty: the chord is swallowed but nothing is sent. */
    expect(press({ ctrlKey: true }).defaultPrevented).toBe(true);
    expect(props.onsend).not.toHaveBeenCalled();
    type("hello");
    expect(press({ ctrlKey: true }).defaultPrevented).toBe(true);
    expect(props.onsend).toHaveBeenCalledTimes(1);
    press({ metaKey: true });
    expect(props.onsend).toHaveBeenCalledTimes(2);
    /* Mid-composition (an IME's Enter) is never a send. */
    press({ ctrlKey: true, isComposing: true });
    expect(props.onsend).toHaveBeenCalledTimes(2);
  });
});
