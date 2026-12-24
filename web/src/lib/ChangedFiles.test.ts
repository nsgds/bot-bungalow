/* The callout at the top of a reply that changed files: a labelled group
 * (never a landmark: a long chat has one per reply),
 * one line per file, "Changed …" or "Created …" by its first change with
 * its version ("v4", said in words to a screen reader), at most three then
 * "and N more" (which opens the fold), Show changes as the reply's net
 * change (the version before the reply first wrote the file to its last
 * version), none for a created file, a file deleted since named with
 * nothing to open (keyed by its version once its id is gone), each link's
 * accessible name saying its file, Open routing in the app; Undo only when
 * given, inert while Undo asks; the running reply's plain lines; plain
 * text; no style attribute (the CSP). */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import ChangedFiles from "./ChangedFiles.svelte";
import type { TurnFile } from "./turns";

let component: Record<string, unknown> | null = null;

function turnFile(overrides: Partial<TurnFile> & Pick<TurnFile, "fileId" | "path">): TurnFile {
  return {
    key: overrides.fileId ?? `v:${overrides.versionId ?? overrides.path}`,
    created: false,
    gone: false,
    baseVersionId: `${overrides.fileId}-base`,
    versionId: `${overrides.fileId}-v9`,
    number: 9,
    ...overrides,
  };
}

function show(files: TurnFile[], extra: Record<string, unknown> = {}): { onmore: ReturnType<typeof vi.fn>; onnavigate: ReturnType<typeof vi.fn> } {
  const onmore = vi.fn();
  const onnavigate = vi.fn();
  component = mount(ChangedFiles, { target: document.body, props: { projectId: "p1", files, onmore, onnavigate, ...extra } });
  flushSync();
  return { onmore, onnavigate };
}

function lines(): string[] {
  return [...document.querySelectorAll(".changed-files li")].map((li) => {
    const clone = li.cloneNode(true) as HTMLElement;
    clone.querySelectorAll(".sr-only").forEach((node) => node.remove());
    return clone.textContent?.replace(/\s+/g, " ").trim() ?? "";
  });
}

beforeEach(() => {
  document.body.innerHTML = "";
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
});

describe("ChangedFiles", () => {
  it("a line per file with its version: changed ones with Show changes and Open, created ones with Open only", () => {
    show([
      turnFile({ fileId: "a", path: "notes/plan.md" }),
      turnFile({ fileId: "n", path: "notes/ideas.md", created: true, baseVersionId: null, number: 1 }),
    ]);
    expect(lines()).toEqual(["Changed notes/plan.md v9 · Show changes · Open", "Created notes/ideas.md v1 · Open"]);
    const region = document.querySelector(".changed-files")!;
    expect(document.getElementById(region.getAttribute("aria-labelledby")!)?.textContent?.trim()).toBe("Files this reply changed");
    expect([region.tagName, region.getAttribute("role")]).toEqual(["DIV", "group"]);
    expect(document.querySelector("section, [role='region']")).toBeNull();
    /* The short version is hidden; its words are read instead. */
    expect([...region.querySelectorAll(".version")].every((node) => node.getAttribute("aria-hidden") === "true")).toBe(true);
    expect([...region.querySelectorAll(".sr-only")].map((node) => node.textContent)).toEqual([
      ", version 9",
      " to notes/plan.md",
      " notes/plan.md",
      ", version 1",
      " notes/ideas.md",
    ]);
    /* Each Open says which file to a screen reader. */
    expect([...region.querySelectorAll("a")].map((a) => a.textContent)).toEqual(["Open notes/plan.md", "Open notes/ideas.md"]);
    expect(region.querySelector("a")?.getAttribute("href")).toBe("/p/p1/files/a");
  });

  it("at most three lines, then 'and N more', which opens the fold", () => {
    const { onmore } = show(["a", "b", "c", "d", "e"].map((id) => turnFile({ fileId: id, path: `${id}.md` })));
    expect(lines()).toEqual([
      "Changed a.md v9 · Show changes · Open",
      "Changed b.md v9 · Show changes · Open",
      "Changed c.md v9 · Show changes · Open",
      "and 2 more",
    ]);
    [...document.querySelectorAll<HTMLButtonElement>(".changed-files button")].find((b) => b.textContent === "and 2 more")!.click();
    expect(onmore).toHaveBeenCalledTimes(1);
  });

  it("a path's hidden characters are markers, in the lines and while the reply runs", () => {
    show([turnFile({ fileId: "a", path: "notes/a\u202Egpj.md" })]);
    expect(lines()[0]).toBe("Changed notes/a⟨U+202E⟩gpj.md v9 · Show changes · Open");
    expect(document.querySelectorAll(".changed-files .hidden-mark")).toHaveLength(1);
    unmount(component!);
    component = null;
    show([], { live: [{ key: "a", text: "Created notes/b\u200B.md" }] });
    expect(lines()).toEqual(["Created notes/b⟨U+200B⟩.md"]);
    expect(document.querySelectorAll(".changed-files .hidden-mark")).toHaveLength(1);
  });

  it("three files: no 'more'", () => {
    show(["a", "b", "c"].map((id) => turnFile({ fileId: id, path: `${id}.md` })));
    expect(lines()).toHaveLength(3);
  });

  it("a file deleted since says so, with nothing to open", () => {
    show([turnFile({ fileId: "a", path: "notes/plan.md", gone: true })]);
    expect(lines()).toEqual(["Changed notes/plan.md v9 (deleted since)"]);
    expect(document.querySelector(".changed-files a, .changed-files button")).toBeNull();
  });

  it("two deleted files whose ids are gone are two lines, keyed by their versions, with nothing to open", () => {
    show([
      turnFile({ fileId: null, key: "v:x-v2", versionId: "x-v2", path: "old/x.md", gone: true }),
      turnFile({ fileId: null, key: "v:y-v1", versionId: "y-v1", path: "old/y.md", gone: true, created: true }),
    ]);
    expect(lines()).toEqual(["Changed old/x.md v9 (deleted since)", "Created old/y.md v9 (deleted since)"]);
    expect(document.querySelector(".changed-files a, .changed-files button")).toBeNull();
  });

  it("each Show changes says which file to a screen reader, so several in one list differ", () => {
    show([turnFile({ fileId: "a", path: "notes/plan.md" }), turnFile({ fileId: "b", path: "notes/todo.md" })]);
    const names = [...document.querySelectorAll<HTMLButtonElement>(".changed-files button")].map((b) => b.textContent);
    expect(names).toEqual(["Show changes to notes/plan.md", "Show changes to notes/todo.md"]);
  });

  it("Show changes is the reply's net change: its base to its last version, one view however many writes", () => {
    show([turnFile({ fileId: "a", path: "notes/plan.md", baseVersionId: "v1", versionId: "v6", number: 6 })]);
    document.querySelector<HTMLButtonElement>(".changed-files button")!.click();
    flushSync();
    const dialog = document.querySelector("dialog.changes")!;
    expect(dialog.querySelector("h2")?.textContent).toBe("What the reply changed in plan.md");
    expect(dialog.querySelector<HTMLElement>(".changes-body")!.dataset).toMatchObject({ project: "p1", file: "a", from: "v1", to: "v6" });
    dialog.querySelector<HTMLButtonElement>("button.close")!.click();
    flushSync();
    expect(document.querySelector("dialog.changes")).toBeNull();
  });

  it("Open routes in the app on a plain click", () => {
    const { onnavigate } = show([turnFile({ fileId: "a", path: "notes/plan.md" })]);
    const link = document.querySelector<HTMLAnchorElement>(".changed-files a")!;
    link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(onnavigate).toHaveBeenCalledWith({ kind: "project", id: "p1", file: "a" });
  });

  it("a path is text: markup stays literal; long paths may wrap at their folders", () => {
    show([turnFile({ fileId: "a", path: "a/<b>x</b>.md" })]);
    expect(document.querySelector(".changed-files b")).toBeNull();
    expect(lines()[0]).toContain("a/<b>x</b>.md");
    expect(document.querySelectorAll(".changed-files bdi wbr").length).toBeGreaterThan(0);
  });

  it("Undo only when given: the reply's own Undo, named for it, inert while Undo asks", () => {
    show([turnFile({ fileId: "a", path: "notes/plan.md" })]);
    expect(document.querySelector(".callout-undo")).toBeNull();
    unmount(component!);
    const onundo = vi.fn();
    show([turnFile({ fileId: "a", path: "notes/plan.md" })], { onundo });
    const undo = document.querySelector<HTMLButtonElement>(".changed-files button.callout-undo")!;
    expect(undo.textContent).toBe("Undo this reply");
    expect(undo.closest(".callout-head")).not.toBeNull();
    undo.click();
    expect(onundo).toHaveBeenCalledTimes(1);
    unmount(component!);
    const busy = vi.fn();
    show([turnFile({ fileId: "a", path: "notes/plan.md" })], { onundo: busy, undoBusy: true });
    const inert = document.querySelector<HTMLButtonElement>(".callout-undo")!;
    expect(inert.getAttribute("aria-disabled")).toBe("true");
    expect(inert.disabled).toBe(false);
    inert.click();
    expect(busy).not.toHaveBeenCalled();
  });

  it("while the reply runs: the server's lines, first changed first, at most three then the rest counted, nothing to open, no Undo", () => {
    show([], {
      live: [
        { key: "a", text: "Edited notes/plan.md (+2 −0) → version 5" },
        { key: "b", text: "Created notes/<b>new</b>.md" },
        { key: "c", text: "Extended c.md → version 2" },
        { key: "d", text: "Rewrote d.md → version 3" },
      ],
      onundo: vi.fn(),
    });
    const region = document.querySelector(".changed-files.live")!;
    expect(region.getAttribute("role")).toBe("group");
    expect(document.getElementById(region.getAttribute("aria-labelledby")!)?.textContent?.trim()).toBe(
      "Files this reply has changed so far",
    );
    expect(lines()).toEqual([
      "Edited notes/plan.md (+2 −0) → version 5",
      "Created notes/<b>new</b>.md",
      "Extended c.md → version 2",
      "and 1 more",
    ]);
    expect(region.querySelector("a, button, b")).toBeNull();
  });

  it("each callout's region is named by its own title", () => {
    show([turnFile({ fileId: "a", path: "a.md" })]);
    const first = document.querySelector(".changed-files")!.getAttribute("aria-labelledby");
    const second = mount(ChangedFiles, { target: document.body, props: { projectId: "p1", files: [turnFile({ fileId: "b", path: "b.md" })] } });
    flushSync();
    const ids = [...document.querySelectorAll(".changed-files")].map((node) => node.getAttribute("aria-labelledby"));
    unmount(second);
    expect(ids).toHaveLength(2);
    expect(ids[0]).toBe(first);
    expect(new Set(ids).size).toBe(2);
  });

  it("no style attribute; rem sizes", async () => {
    const source = (await import("./ChangedFiles.svelte?raw")).default;
    expect(source).not.toMatch(/\sstyle=/);
    expect(source.slice(source.indexOf("<style>")).replace(/1px/g, "")).not.toMatch(/\dpx/);
  });
});
