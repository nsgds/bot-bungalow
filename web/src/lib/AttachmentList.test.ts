/* A message's attachments made from project files: the base name wherever
 * a name shows (the path attached under is the title), and one muted line
 * only under an out-of-date attachment ("A newer version exists · Open in
 * Files", routed in-app on a plain click) or one whose file was deleted —
 * nothing under a current one, nor under an upload that owns its bytes.
 * The viewers opened from here get the attachment's version line. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { Attachment, AttachmentProject, PageRef } from "./api";

const state = vi.hoisted(() => ({
  textCalls: [] as string[],
  fileGets: [] as string[],
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      attachments: {
        ...actual.api.attachments,
        text: async (id: string) => {
          state.textCalls.push(id);
          return "the text";
        },
      },
      files: {
        ...actual.api.files,
        get: async (projectId: string, fileId: string) => {
          state.fileGets.push(`${projectId}/${fileId}`);
          throw new Error("offline");
        },
      },
    },
  };
});

import AttachmentList from "./AttachmentList.svelte";

type Row = Attachment & { pages?: PageRef[] };

const squash = (el: Element | null | undefined) => el?.textContent?.replace(/\s+/g, " ").trim() ?? null;

function project(overrides: Partial<AttachmentProject> = {}): AttachmentProject {
  return { project_id: "p1", file_id: "f1", number: 3, latest: 3, newer: false, ...overrides };
}

function row(id: string, kind: Attachment["kind"], filename: string, extra: Partial<Row> = {}): Row {
  return {
    id,
    kind,
    filename,
    mime: kind === "image" ? "image/png" : kind === "document" ? "application/pdf" : "text/plain",
    size: 2048,
    source_id: null,
    page: null,
    ...extra,
  };
}

function pagesOf(docId: string, n: number): Row[] {
  return Array.from({ length: n }, (_, i) =>
    row(`${docId}-p${i + 1}`, "image", `report p${i + 1}.png`, { source_id: docId, page: i + 1, project: null }),
  );
}

let component: Record<string, unknown> | null = null;

function show(attachments: Row[], onnavigate?: (route: unknown) => void): void {
  component = mount(AttachmentList, { target: document.body, props: { attachments, onnavigate } });
  flushSync();
}

/* Whether the component took the click (a later listener stops jsdom's
 * navigation, which it doesn't implement). */
function clickTaken(el: Element, init: MouseEventInit = {}): boolean {
  let taken = false;
  const after = (event: Event) => {
    taken = event.defaultPrevented;
    event.preventDefault();
  };
  document.addEventListener("click", after);
  el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...init }));
  document.removeEventListener("click", after);
  return taken;
}

async function settle(): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, 0));
  flushSync();
}

beforeEach(() => {
  document.body.innerHTML = "";
  state.textCalls = [];
  state.fileGets = [];
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("AttachmentList: project attachments", () => {
  it("the base name in all five places, the path it was attached under as the title", () => {
    show(
      [
        row("d1", "document", "docs/q3/report.pdf", { project: project({ file_id: "f-doc" }) }),
        ...pagesOf("d1", 2),
        row("i1", "image", "photos/cat.png", { project: project({ file_id: "f-img" }) }),
        row("t1", "text", "notes/decisions.md", { project: project({ latest: 5, newer: true }) }),
      ],
      () => {},
    );
    const card = document.querySelector(".document")!;
    const docChip = card.querySelector<HTMLButtonElement>("button.chip")!;
    expect(squash(docChip.querySelector(".name"))).toBe("report.pdf");
    expect(docChip.getAttribute("title")).toBe("docs/q3/report.pdf");
    expect(card.querySelector(".strip")?.getAttribute("aria-label")).toBe("Pages of report.pdf");
    const thumb = document.querySelector<HTMLAnchorElement>("a.thumb")!;
    expect(thumb.querySelector("img")?.getAttribute("alt")).toBe("cat.png");
    expect(thumb.getAttribute("title")).toBe("photos/cat.png");
    const textChip = [...document.querySelectorAll<HTMLButtonElement>("button.chip")].find(
      (chip) => chip !== docChip,
    )!;
    expect(squash(textChip)).toBe("decisions.md · 2 KB");
    expect(textChip.getAttribute("title")).toBe("notes/decisions.md");
    /* The caption's link names its file for a list of links. */
    const link = document.querySelector<HTMLAnchorElement>(".caption a")!;
    expect(squash(link)).toBe("Open in Files: decisions.md");
    expect(squash(link.querySelector(".sr-only"))).toBe(": decisions.md");
    /* No path anywhere in the visible names. */
    expect([...document.querySelectorAll(".name")].map((name) => name.textContent)).toEqual([
      "report.pdf",
      "decisions.md",
    ]);
  });

  it("a caption only under an out-of-date or deleted one; nothing under a current one or the same content again", () => {
    show([
      row("cur", "text", "a/current.md", { project: project() }),
      row("same", "text", "a/restored.md", { project: project({ latest: 5, newer: false }) }),
      row("new", "text", "a/replaced.md", { project: project({ file_id: "f-new", latest: 5, newer: true }) }),
      row("del", "image", "a/gone.png", { project: project({ file_id: null, latest: null, newer: false }) }),
      row("doc", "document", "a/old.pdf", { project: project({ file_id: "f-pdf", latest: 2, number: 1, newer: true }) }),
      ...pagesOf("doc", 1),
    ]);
    const captions = [...document.querySelectorAll(".caption")];
    expect(captions.map(squash)).toEqual([
      "A newer version exists · Open in Files: old.pdf",
      "A newer version exists · Open in Files: replaced.md",
      "Deleted from the project",
    ]);
    /* Each sits with its own attachment. */
    const holder = (name: string) =>
      [...document.querySelectorAll(".captioned, .document")].find((el) => el.querySelector(`[title="${name}"]`));
    expect(squash(holder("a/replaced.md")?.querySelector(".caption"))).toContain("replaced.md");
    expect(squash(holder("a/gone.png")?.querySelector(".caption"))).toBe("Deleted from the project");
    expect(holder("a/gone.png")?.querySelector(".caption a")).toBeNull();
    expect(document.querySelector('.document [title="a/old.pdf"]')?.closest(".document")?.querySelector(".caption")).not.toBeNull();
    /* A current one, or one whose later version has the same bytes, stays bare. */
    for (const name of ["a/current.md", "a/restored.md"]) {
      const chip = document.querySelector(`[title="${name}"]`)!;
      expect(chip.closest(".captioned")).toBeNull();
      expect(chip.parentElement?.classList.contains("attachments")).toBe(true);
    }
  });

  it("an upload that owns its bytes (project null, or a shape without it) gets no caption and no wrapper", () => {
    show([
      row("s1", "text", "notes.txt", { project: null }),
      row("s2", "image", "cat.png"),
    ]);
    expect(document.querySelector(".caption")).toBeNull();
    expect(document.querySelector(".captioned")).toBeNull();
    expect([...document.querySelector(".attachments")!.children].map((el) => el.tagName)).toEqual(["BUTTON", "A"]);
  });

  it("Open in Files links to the file on the project page; a plain click routes in-app, a modified one is the browser's", () => {
    const onnavigate = vi.fn();
    show([row("t1", "text", "notes/a.md", { project: project({ project_id: "p 1", file_id: "f/1", latest: 4, newer: true }) })], onnavigate);
    const link = document.querySelector<HTMLAnchorElement>(".caption a")!;
    expect(link.getAttribute("href")).toBe("/p/p%201/files/f%2F1");
    expect(clickTaken(link)).toBe(true);
    expect(onnavigate).toHaveBeenCalledWith({ kind: "project", id: "p 1", file: "f/1" });
    for (const init of [{ ctrlKey: true }, { metaKey: true }, { shiftKey: true }, { altKey: true }, { button: 1 }]) {
      expect(clickTaken(link, init), JSON.stringify(init)).toBe(false);
    }
    expect(onnavigate).toHaveBeenCalledTimes(1);
  });

  it("without the shell's navigation a plain click is the browser's too", () => {
    show([row("t1", "text", "notes/a.md", { project: project({ latest: 4, newer: true }) })]);
    expect(clickTaken(document.querySelector(".caption a")!)).toBe(false);
  });

  it("the text viewer opened from a project chip shows its version line and the path in its header", async () => {
    show([row("t1", "text", "notes/decisions.md", { project: project({ latest: 5, newer: true }) })]);
    document.querySelector<HTMLButtonElement>("button.chip")!.click();
    flushSync();
    const dialog = document.querySelector("dialog.attachment")!;
    expect(document.getElementById("attachment-title")?.textContent).toBe("notes/decisions.md");
    expect(squash(dialog.querySelector(".version-line"))).toBe("A newer version exists (version 5). Open it in Files");
    expect(dialog.querySelector("a.download")?.getAttribute("download")).toBe("decisions.md");
    await settle();
    expect(state.textCalls).toEqual(["t1"]);
    expect(state.fileGets).toEqual(["p1/f1"]);
  });

  it("the PDF viewer opened from a project card shows the document's version line; a Simple one none", () => {
    show([
      row("d1", "document", "docs/report.pdf", { project: project({ file_id: null, latest: null }) }),
      ...pagesOf("d1", 2),
    ]);
    document.querySelector<HTMLButtonElement>(".document button.chip")!.click();
    flushSync();
    expect(squash(document.querySelector("dialog.pdf .version-line"))).toBe(
      "The file has since been deleted from the project; this chat keeps the copy it was sent.",
    );
    expect(state.fileGets).toEqual([]);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    show([row("d2", "document", "deck.pdf", { project: null }), ...pagesOf("d2", 1)]);
    document.querySelector<HTMLButtonElement>(".document button.chip")!.click();
    flushSync();
    expect(document.querySelector("dialog.pdf")).not.toBeNull();
    expect(document.querySelector("dialog.pdf .version-line")).toBeNull();
  });

  it("Open it in Files in a viewer closes the viewer and navigates to the file", () => {
    const onnavigate = vi.fn();
    show([row("t1", "text", "notes/a.md", { project: project({ latest: 4, newer: true }) })], onnavigate);
    document.querySelector<HTMLButtonElement>("button.chip")!.click();
    flushSync();
    expect(clickTaken(document.querySelector("dialog.attachment .version-line a")!)).toBe(true);
    flushSync();
    expect(document.querySelector("dialog.attachment")).toBeNull();
    expect(onnavigate).toHaveBeenCalledTimes(1);
    expect(onnavigate).toHaveBeenCalledWith({ kind: "project", id: "p1", file: "f1" });
  });

  it("styles: the caption is small dim text with an accent link, and nothing inline", async () => {
    const source = (await import("./AttachmentList.svelte?raw")).default;
    const styles = source.slice(source.indexOf("<style>"));
    expect(styles).toMatch(/\.caption \{[^}]*font-size: 0\.75rem;[^}]*color: var\(--fg-dim\);/);
    expect(styles).toMatch(/\.caption a \{\s*color: var\(--accent-text\);/);
    expect(source).not.toMatch(/\sstyle=/);
  });
});

describe("AttachmentList: a tool's pages of a PDF", () => {
  function toolPages(docId: string, numbers: number[]): Row[] {
    return numbers.map((n) =>
      row(`${docId}-p${n}`, "image", `report p${n}.png`, { source_id: docId, page: n, project: null, origin: "tool" }),
    );
  }

  const readout = () => document.querySelector("dialog.pdf .readout")?.textContent;

  function reopenFrom(el: Element): void {
    const close = document.querySelector<HTMLButtonElement>('dialog.pdf button[aria-label="Close"]');
    close?.click();
    flushSync();
    (el as HTMLButtonElement).click();
    flushSync();
  }

  it("the card says which pages, and each part opens at its own page number", () => {
    show([
      row("d1", "document", "docs/report.pdf", { project: project(), origin: "tool", page_total: 200 }),
      ...toolPages("d1", [5, 6, 7, 8, 9, 10]),
    ]);
    const card = document.querySelector(".document")!;
    const chip = card.querySelector<HTMLButtonElement>("button.chip")!;
    expect(squash(chip)).toBe("report.pdf · pages 5–10 of 200");
    const strip = [...card.querySelectorAll<HTMLButtonElement>(".strip .page")];
    expect(strip.map((page) => page.title)).toEqual(["Page 5", "Page 6", "Page 7", "Page 8"]);
    expect(strip.map((page) => page.querySelector("img")?.getAttribute("src"))).toEqual([
      "/api/attachments/d1-p5",
      "/api/attachments/d1-p6",
      "/api/attachments/d1-p7",
      "/api/attachments/d1-p8",
    ]);
    chip.click();
    flushSync();
    expect(readout()).toBe("Page 5 of 200");
    reopenFrom(strip[2]);
    expect(readout()).toBe("Page 7 of 200");
    const more = card.querySelector<HTMLButtonElement>(".strip .more")!;
    expect(squash(more)).toBe("+2 more");
    reopenFrom(more);
    expect(readout()).toBe("Page 9 of 200");
  });

  it("pages 1–4 of a longer PDF never read as the whole of it, count known or not", () => {
    show([row("d1", "document", "report.pdf", { origin: "tool", page_total: 200 }), ...toolPages("d1", [1, 2, 3, 4])]);
    expect(squash(document.querySelector(".document button.chip"))).toBe("report.pdf · pages 1–4 of 200");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    show([row("d1", "document", "report.pdf", { origin: "tool" }), ...toolPages("d1", [1, 2, 3, 4])]);
    expect(squash(document.querySelector(".document button.chip"))).toBe("report.pdf · pages 1–4");
    document.querySelector<HTMLButtonElement>(".document button.chip")!.click();
    flushSync();
    expect(readout()).toBe("Page 1");
  });

  it("an attached PDF's card and viewer are as they were (control)", () => {
    show([row("d1", "document", "report.pdf"), ...pagesOf("d1", 6)]);
    const card = document.querySelector(".document")!;
    expect(squash(card.querySelector("button.chip"))).toBe("report.pdf · 6 pages");
    card.querySelector<HTMLButtonElement>("button.chip")!.click();
    flushSync();
    expect(readout()).toBe("Page 1 of 6");
    expect(document.querySelector("dialog.pdf .partial")).toBeNull();
    reopenFrom(card.querySelector(".strip .more")!);
    expect(readout()).toBe("Page 5 of 6");
  });
});
