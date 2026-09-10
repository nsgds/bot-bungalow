/* CapParamChips: the one copy of the widget both admin pages use — the
 * chips write the bound value, and aria-pressed follows it, so a page that
 * mounts it inherits the behaviour instead of a second copy of the markup. */
import { afterEach, describe, expect, it } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import CapParamChips from "./CapParamChips.svelte";
import { CAP_PARAM_NAMES } from "./adminModels";

let component: Record<string, unknown> | null = null;

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

function chips(): HTMLButtonElement[] {
  return [...document.querySelectorAll<HTMLButtonElement>(".chip")];
}

describe("CapParamChips", () => {
  it("names every known parameter and marks the one the field holds", () => {
    component = mount(CapParamChips, { target: document.body, props: { value: "max_tokens" } });
    flushSync();
    expect(chips().map((chip) => chip.textContent?.trim())).toEqual([...CAP_PARAM_NAMES]);
    expect(chips().map((chip) => chip.getAttribute("aria-pressed"))).toEqual(["true", "false"]);

    /* A click writes the bound value — here observed through the pressed
     * state; the two pages' tests pin that the field itself is filled. */
    chips()[1].click();
    flushSync();
    expect(chips().map((chip) => chip.getAttribute("aria-pressed"))).toEqual(["false", "true"]);
  });

  it("presses nothing for free text the list does not know", () => {
    component = mount(CapParamChips, { target: document.body, props: { value: " max_output " } });
    flushSync();
    expect(chips().map((chip) => chip.getAttribute("aria-pressed"))).toEqual(["false", "false"]);
  });
});
