/* The text body's views: Rendered | Source for markdown, Preview | Source
 * for a web page or drawing (Preview first; too large to preview, Source
 * with a line saying so), Text | Changes for other text with a version
 * before it, Changes last after any of them, and nothing for plain text on
 * its own. The frame needs no text to show; Changes loads the before/after
 * view as its own chunk for the two versions given. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import TextBody from "./TextBody.svelte";
import type { PreviewTarget } from "./preview";

let component: Record<string, unknown> | null = null;
let fetched: string[] = [];
const PAGE: PreviewTarget = { kind: "html", url: "/api/projects/p1/files/f1/versions/v2/preview", name: "index.html", fits: true };
const CHANGES = { projectId: "p1", fileId: "f1", fromVersionId: "v1", toVersionId: "v2" };

function show(props: Record<string, unknown>): void {
  component = mount(TextBody, { target: document.body, props: { text: "one\n", markdown: false, ...props } });
  flushSync();
}

const chips = () =>
  [...document.querySelectorAll<HTMLButtonElement>(".view .chip")].map(
    (chip) => `${chip.textContent?.trim()}${chip.getAttribute("aria-pressed") === "true" ? "*" : ""}`,
  );
const chip = (label: string) =>
  [...document.querySelectorAll<HTMLButtonElement>(".view .chip")].find((b) => b.textContent?.trim() === label)!;

beforeEach(() => {
  fetched = [];
  document.body.innerHTML = "";
  vi.stubGlobal("fetch", async (path: string) => {
    fetched.push(path);
    const text = path.includes("/v1/") ? "one\n" : "one\ntwo\n";
    return {
      ok: true,
      status: 200,
      statusText: "200",
      headers: { get: () => null },
      json: async () => ({ text, truncated: false, chars_total: text.length }),
    } as unknown as Response;
  });
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  vi.unstubAllGlobals();
});

describe("TextBody views", () => {
  it("plain text on its own has no switch; with a version before it, Text | Changes, Text first", () => {
    show({});
    expect(document.querySelector(".view")).toBeNull();
    unmount(component!);
    show({ changes: CHANGES });
    expect(chips()).toEqual(["Text*", "Changes"]);
    expect(document.querySelector(".view")?.getAttribute("aria-label")).toBe("View as");
    expect(document.querySelector("pre.text")?.textContent).toBe("one\n");
  });

  it("markdown: Rendered | Source, then Changes", () => {
    show({ markdown: true, text: "# Hi", changes: CHANGES });
    expect(chips()).toEqual(["Rendered*", "Source", "Changes"]);
  });

  it("a page: Preview | Source, Preview first, the frame shown before the text has loaded; Source is the text", () => {
    show({ preview: PAGE, text: null });
    expect(chips()).toEqual(["Preview*", "Source"]);
    expect(document.querySelector("iframe")?.getAttribute("src")).toBe(PAGE.url);
    expect(document.querySelector('[role="status"]')).toBeNull();
    unmount(component!);
    show({ preview: PAGE, text: "<p>hi</p>", changes: CHANGES });
    expect(chips()).toEqual(["Preview*", "Source", "Changes"]);
    chip("Source").click();
    flushSync();
    expect(chips()).toEqual(["Preview", "Source*", "Changes"]);
    expect(document.querySelector("iframe")).toBeNull();
    expect(document.querySelector("pre.text")?.textContent).toBe("<p>hi</p>");
    expect(document.querySelector("pre.text p")).toBeNull();
  });

  it("a page too large to preview opens as its source and says so; no Preview to press", () => {
    show({ preview: { ...PAGE, fits: false }, text: "<p>big</p>" });
    expect(document.querySelector(".view")).toBeNull();
    expect(document.querySelector(".too-large")?.textContent).toBe("This file is too large to preview (over 1 MB); this is its source.");
    expect(document.querySelector("iframe")).toBeNull();
    unmount(component!);
    show({ preview: { ...PAGE, fits: false }, text: "<p>big</p>", changes: CHANGES });
    expect(chips()).toEqual(["Source*", "Changes"]);
  });

  it("Changes loads the before/after view for the version shown against the one before it", async () => {
    show({ changes: CHANGES });
    chip("Changes").click();
    flushSync();
    expect(chips()).toEqual(["Text", "Changes*"]);
    await vi.waitFor(() => expect(document.querySelector(".diff-summary")?.textContent).toBe("1 line added."));
    expect(fetched.sort()).toEqual(["/api/projects/p1/files/f1/versions/v1/text", "/api/projects/p1/files/f1/versions/v2/text"]);
    expect(document.querySelector("pre.text")).toBeNull();
    chip("Text").click();
    flushSync();
    expect(document.querySelector(".diff-view")).toBeNull();
    expect(document.querySelector("pre.text")?.textContent).toBe("one\n");
  });

  it("an error replaces the body, but Changes still compares (it loads its own texts)", async () => {
    show({ text: null, error: "Could not load the text.", changes: CHANGES });
    expect(document.querySelector('[role="alert"]')?.textContent).toBe("Could not load the text.");
    chip("Changes").click();
    await vi.waitFor(() => expect(document.querySelector(".diff-summary")).not.toBeNull());
  });
});
