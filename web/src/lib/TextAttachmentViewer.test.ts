/* The text-attachment viewer: fetches the stored bytes through
 * api.attachments.text and renders them as TEXT in a <pre> — markup in the
 * file stays literal — with the filename, the size and the download link
 * inside the dialog; loading and error states in place. A .md/.markdown
 * name opens rendered (sanitized like a reply) with a Rendered/Source
 * switch; every other name gets the <pre> and no switch. A project
 * attachment's version line tops the body: where its version stands, "Open
 * it in Files" when a newer one exists, and where the file is now after a
 * move or rename. The api module is scripted; jsdom's missing showModal
 * falls back to the `open` attribute. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import { ApiError, type AttachmentProject, type FileEntry, type PathStep } from "./api";
import { MARKDOWN_RENDER_MAX_CHARS } from "./attachments";

const state = vi.hoisted(() => ({
  calls: [] as string[],
  settle: { resolve: (_text: string) => {}, reject: (_cause: unknown) => {} },
  fileGets: [] as string[],
  file: null as null | ((projectId: string, fileId: string) => Promise<{ entry: FileEntry; path: PathStep[] }>),
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      attachments: {
        ...actual.api.attachments,
        /* Parks until the test settles it, so the loading state is observable. */
        text: (id: string) =>
          new Promise<string>((resolve, reject) => {
            state.calls.push(id);
            state.settle = { resolve, reject };
          }),
      },
      files: {
        ...actual.api.files,
        get: (projectId: string, fileId: string) => {
          state.fileGets.push(`${projectId}/${fileId}`);
          return state.file === null ? Promise.reject(new Error("unscripted")) : state.file(projectId, fileId);
        },
      },
    },
  };
});

import TextAttachmentViewer from "./TextAttachmentViewer.svelte";

let component: Record<string, unknown> | null = null;
let onclose = vi.fn();

function dialog(): HTMLDialogElement {
  const el = document.querySelector<HTMLDialogElement>("dialog.attachment");
  if (el === null) throw new Error("no dialog");
  return el;
}

function open(props: Record<string, unknown>): void {
  component = mount(TextAttachmentViewer, {
    target: document.body,
    props: { onclose, ...props },
  });
  flushSync();
}

async function settle(): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, 0));
  flushSync();
}

beforeEach(() => {
  document.body.innerHTML = "";
  onclose = vi.fn();
  state.calls = [];
  state.fileGets = [];
  state.file = null;
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("TextAttachmentViewer", () => {
  it("shows Loading, then the bytes as text (markup literal), name, size and the download link", async () => {
    open({ id: "a/1", filename: "notes.txt", size: 1536 });
    expect(state.calls).toEqual(["a/1"]);
    expect(dialog().hasAttribute("open")).toBe(true);
    expect(document.getElementById("attachment-title")?.textContent).toBe("notes.txt");
    expect(dialog().querySelector(".meta")?.textContent).toBe("1.5 KB");
    expect(dialog().querySelector('.state[role="status"]')?.textContent).toBe("Loading…");
    expect(dialog().querySelector("pre.text")).toBeNull();
    /* The download link is in the header, beside Close, from the start. */
    const link = dialog().querySelector<HTMLAnchorElement>("header a.download");
    expect(link?.getAttribute("href")).toBe("/api/attachments/a%2F1");
    expect(link?.getAttribute("download")).toBe("notes.txt");
    expect(link?.querySelector("svg")).not.toBeNull();
    expect(link?.textContent).toContain("Download");

    state.settle.resolve("<b>bold</b>\n  indented <script>x</script>");
    await settle();
    const pre = dialog().querySelector("pre.text");
    expect(pre?.textContent).toBe("<b>bold</b>\n  indented <script>x</script>");
    /* A text node, not parsed HTML. */
    expect(pre?.querySelector("b, script")).toBeNull();
    expect(dialog().querySelector(".state")).toBeNull();
  });

  it("a 404 renders the error state, the download link still offered", async () => {
    open({ id: "gone", filename: "old.txt", size: 10 });
    state.settle.reject(new ApiError(404, "Not Found", { detail: "Not Found" }));
    await settle();
    expect(dialog().querySelector('.state[role="alert"]')?.textContent).toBe(
      "This attachment is no longer available.",
    );
    expect(dialog().querySelector("pre.text")).toBeNull();
    expect(dialog().querySelector("a.download")).not.toBeNull();
  });

  it("a 415 (image) shows the fetch's reason; other failures the generic lines", async () => {
    open({ id: "img" });
    state.settle.reject(new ApiError(415, "This attachment is an image.", null));
    await settle();
    expect(dialog().querySelector('.state[role="alert"]')?.textContent).toBe(
      "This attachment is an image.",
    );
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    open({ id: "x" });
    state.settle.reject(new ApiError(500, "boom", null));
    await settle();
    expect(dialog().querySelector('.state[role="alert"]')?.textContent).toBe(
      "Could not load this attachment (HTTP 500).",
    );
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    open({ id: "y" });
    state.settle.reject(new TypeError("Failed to fetch"));
    await settle();
    expect(dialog().querySelector('.state[role="alert"]')?.textContent).toBe(
      "Could not load this attachment: network error.",
    );
  });

  it("a .txt file has no view switch, whatever its content looks like", async () => {
    open({ id: "t", filename: "notes.txt", size: 20 });
    state.settle.resolve("# not a heading\n\n**not bold**");
    await settle();
    expect(dialog().querySelector(".view")).toBeNull();
    expect(dialog().querySelector("pre.text")?.textContent).toBe("# not a heading\n\n**not bold**");
    expect(dialog().querySelector(".md")).toBeNull();
  });

  it("a .md file opens Rendered — sanitized like a reply — and the switch shows Source", async () => {
    open({ id: "m", filename: "README.md", size: 64 });
    const buttons = dialog().querySelectorAll<HTMLButtonElement>(".view button.chip");
    expect(Array.from(buttons, (b) => b.textContent?.trim())).toEqual(["Rendered", "Source"]);
    expect(buttons[0].getAttribute("aria-pressed")).toBe("true");
    expect(buttons[1].getAttribute("aria-pressed")).toBe("false");
    /* The size line and the switch share one row. */
    expect(dialog().querySelector(".bar .meta")?.textContent).toBe("64 B");
    expect(dialog().querySelector(".bar .view")).not.toBeNull();
    /* The switch is there during Loading, the body is not yet. */
    expect(dialog().querySelector(".md")).toBeNull();

    state.settle.resolve(
      "# Title\n\n<script>x()</script><b onclick=\"y()\">b</b>\n\n```js\nconst a = 1;\n```",
    );
    await settle();
    const md = dialog().querySelector(".rendered .md");
    expect(md?.querySelector("h1")?.textContent).toBe("Title");
    expect(md?.querySelector("script")).toBeNull();
    const b = md?.querySelector("b");
    expect(b?.textContent).toBe("b");
    expect(b?.hasAttribute("onclick")).toBe(false);
    /* The rendered fence carries the transcript's copy button. */
    expect(md?.querySelector("pre > code")?.textContent).toBe("const a = 1;\n");
    expect(md?.querySelector("pre .copy-code")).not.toBeNull();
    expect(dialog().querySelector("pre.text")).toBeNull();

    buttons[1].click();
    flushSync();
    expect(buttons[0].getAttribute("aria-pressed")).toBe("false");
    expect(buttons[1].getAttribute("aria-pressed")).toBe("true");
    expect(dialog().querySelector(".md")).toBeNull();
    const pre = dialog().querySelector("pre.text");
    expect(pre?.textContent).toBe(
      "# Title\n\n<script>x()</script><b onclick=\"y()\">b</b>\n\n```js\nconst a = 1;\n```",
    );
    expect(pre?.querySelector("b, script")).toBeNull();

    buttons[0].click();
    flushSync();
    expect(dialog().querySelector(".rendered .md h1")?.textContent).toBe("Title");
    expect(dialog().querySelector("pre.text")).toBeNull();
  });

  it("the name check is the shared helper: .markdown and upper-case .MD get the switch too", () => {
    open({ id: "m3", filename: "notes.markdown", size: 5 });
    expect(dialog().querySelector(".view button[aria-pressed='true']")?.textContent?.trim()).toBe(
      "Rendered",
    );
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    open({ id: "m4", filename: "README.MD", size: 5 });
    expect(dialog().querySelector(".view")).not.toBeNull();
  });

  it("switching views fetches nothing new; a fresh open starts Rendered again", async () => {
    open({ id: "m5", filename: "a.md", size: 5 });
    state.settle.resolve("*x*");
    await settle();
    const buttons = dialog().querySelectorAll<HTMLButtonElement>(".view button.chip");
    buttons[1].click();
    flushSync();
    expect(dialog().querySelector("pre.text")?.textContent).toBe("*x*");
    buttons[0].click();
    flushSync();
    expect(dialog().querySelector(".md em")?.textContent).toBe("x");
    expect(state.calls).toEqual(["m5"]);
    /* Source chosen, then closed: the next open of the same file is Rendered. */
    buttons[1].click();
    flushSync();
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    open({ id: "m5", filename: "a.md", size: 5 });
    expect(dialog().querySelector(".view button[aria-pressed='true']")?.textContent?.trim()).toBe(
      "Rendered",
    );
  });

  it("a .md file past the render ceiling opens as Source; Rendered is one press away", async () => {
    open({ id: "big", filename: "big.md", size: 300000 });
    state.settle.resolve("# H\n" + "x".repeat(MARKDOWN_RENDER_MAX_CHARS));
    await settle();
    const buttons = dialog().querySelectorAll<HTMLButtonElement>(".view button.chip");
    expect(buttons[1].getAttribute("aria-pressed")).toBe("true");
    expect(dialog().querySelector("pre.text")).not.toBeNull();
    expect(dialog().querySelector(".md")).toBeNull();
    buttons[0].click();
    flushSync();
    expect(dialog().querySelector(".rendered .md h1")?.textContent).toBe("H");
  });

  it("a .md file's error state shows in place of either view", async () => {
    open({ id: "m2", filename: "gone.md", size: 5 });
    state.settle.reject(new ApiError(404, "Not Found", { detail: "Not Found" }));
    await settle();
    expect(dialog().querySelector('.state[role="alert"]')?.textContent).toBe(
      "This attachment is no longer available.",
    );
    expect(dialog().querySelector(".md")).toBeNull();
    expect(dialog().querySelector("pre.text")).toBeNull();
    expect(dialog().querySelector(".view")).not.toBeNull();
  });

  it("an id-only stub is titled Attachment, with no size line and no download filename", () => {
    open({ id: "stub1" });
    expect(document.getElementById("attachment-title")?.textContent).toBe("Attachment");
    expect(dialog().querySelector(".meta")).toBeNull();
    expect(dialog().querySelector(".bar")).toBeNull();
    expect(dialog().querySelector(".view")).toBeNull();
    const link = dialog().querySelector<HTMLAnchorElement>("a.download");
    expect(link?.getAttribute("href")).toBe("/api/attachments/stub1");
    expect(link?.hasAttribute("download")).toBe(false);
  });

  it("Close reports once; a fetch landing after the close writes nothing", async () => {
    open({ id: "a1", filename: "n.txt", size: 1 });
    (dialog().querySelector('button[aria-label="Close"]') as HTMLButtonElement).click();
    flushSync();
    expect(onclose).toHaveBeenCalledTimes(1);
    unmount(component!);
    component = null;
    state.settle.resolve("late");
    await settle();
    expect(document.querySelector("pre.text")).toBeNull();
  });

  describe("a project attachment", () => {
    const project = (overrides: Partial<AttachmentProject> = {}): AttachmentProject => ({
      project_id: "p1",
      file_id: "f1",
      number: 3,
      latest: 3,
      newer: false,
      ...overrides,
    });
    const line = () => dialog().querySelector(".version-line");
    const squash = (el: Element | null | undefined) => el?.textContent?.replace(/\s+/g, " ").trim() ?? null;
    const fileAt = (folders: string[], name: string) => async () => ({
      entry: { id: "f1", name } as FileEntry,
      path: folders.map((folder, i) => ({ id: `d${i}`, name: folder })),
    });
    function reopen(props: Record<string, unknown>): void {
      if (component !== null) unmount(component);
      component = null;
      document.body.innerHTML = "";
      open(props);
    }

    it("the path in the header, the base name as the download's, and the version line above the body", () => {
      open({ id: "a1", filename: "notes/decisions.md", size: 10, project: project() });
      expect(document.getElementById("attachment-title")?.textContent).toBe("notes/decisions.md");
      expect(dialog().querySelector("a.download")?.getAttribute("download")).toBe("decisions.md");
      expect(dialog().querySelector("a.download")?.getAttribute("href")).toBe("/api/attachments/a1");
      const shown = line()!;
      expect(shown.compareDocumentPosition(dialog().querySelector(".state")!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(shown.closest("header")).toBeNull();
    });

    it("the five version lines: current, current at version 1, newer (with Open it in Files), the same content, deleted", () => {
      open({ id: "a1", filename: "a.md", size: 1, project: project() });
      expect(squash(line())).toBe("Sent as version 3, the current version.");
      expect(line()?.querySelector("a")).toBeNull();
      expect(line()?.classList.contains("newer")).toBe(false);
      reopen({ id: "a1", filename: "a.md", size: 1, project: project({ number: 1, latest: 1 }) });
      expect(squash(line())).toBe("Sent as version 1, the current version.");
      reopen({ id: "a1", filename: "a.md", size: 1, project: project({ latest: 5, newer: true }) });
      expect(squash(line())).toBe("A newer version exists (version 5). Open it in Files");
      expect(line()?.querySelector("a")?.getAttribute("href")).toBe("/p/p1/files/f1");
      expect(line()?.classList.contains("newer")).toBe(true);
      reopen({ id: "a1", filename: "a.md", size: 1, project: project({ latest: 5, newer: false }) });
      expect(squash(line())).toBe("The current version (5) has the same content.");
      expect(line()?.querySelector("a")).toBeNull();
      state.fileGets = [];
      reopen({ id: "a1", filename: "a.md", size: 1, project: project({ file_id: null, latest: null }) });
      expect(squash(line())).toBe(
        "The file has since been deleted from the project; this chat keeps the copy it was sent.",
      );
      expect(line()?.querySelector("a")).toBeNull();
      /* Nothing to look up for a deleted file. */
      expect(state.fileGets).toEqual([]);
    });

    it("one GET of the file on open adds where it is now after a move or a rename; the same path adds nothing", async () => {
      state.file = fileAt(["docs"], "decisions.md");
      open({ id: "a1", filename: "notes/decisions.md", size: 1, project: project() });
      expect(state.fileGets).toEqual(["p1/f1"]);
      expect(line()?.querySelector(".now")).toBeNull();
      await settle();
      expect(squash(line()?.querySelector(".now"))).toBe("Now “docs/decisions.md”.");
      state.file = fileAt(["notes"], "choices.md");
      reopen({ id: "a1", filename: "notes/decisions.md", size: 1, project: project({ latest: 4, newer: true }) });
      await settle();
      expect(squash(line())).toBe("A newer version exists (version 4). Open it in Files Now “notes/choices.md”.");
      state.file = fileAt(["notes"], "decisions.md");
      reopen({ id: "a1", filename: "notes/decisions.md", size: 1, project: project() });
      await settle();
      expect(line()?.querySelector(".now")).toBeNull();
      /* A label shortened at attach compares by its tail. */
      state.file = fileAt(["a", "b", "c"], "d.md");
      reopen({ id: "a1", filename: "…/c/d.md", size: 1, project: project() });
      await settle();
      expect(line()?.querySelector(".now")).toBeNull();
      state.file = fileAt(["a", "x"], "d.md");
      reopen({ id: "a1", filename: "…/c/d.md", size: 1, project: project() });
      await settle();
      expect(squash(line()?.querySelector(".now"))).toBe("Now “a/x/d.md”.");
    });

    it("a failed GET of the file adds nothing", async () => {
      state.file = async () => {
        throw new ApiError(404, "file not found", { detail: "file not found" });
      };
      open({ id: "a1", filename: "notes/decisions.md", size: 1, project: project({ latest: 4, newer: true }) });
      await settle();
      expect(squash(line())).toBe("A newer version exists (version 4). Open it in Files");
      expect(line()?.querySelector(".now")).toBeNull();
    });

    it("Open it in Files closes the viewer, then navigates; a modified click is the browser's", () => {
      const order: string[] = [];
      const onnavigate = vi.fn(() => order.push("navigate"));
      onclose = vi.fn(() => order.push("close"));
      open({ id: "a1", filename: "a.md", size: 1, project: project({ latest: 4, newer: true }), onnavigate });
      const link = line()!.querySelector<HTMLAnchorElement>("a")!;
      const taken = (init: MouseEventInit) => {
        let prevented = false;
        const after = (event: Event) => {
          prevented = event.defaultPrevented;
          event.preventDefault();
        };
        document.addEventListener("click", after);
        link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...init }));
        document.removeEventListener("click", after);
        return prevented;
      };
      expect(taken({ ctrlKey: true })).toBe(false);
      expect(order).toEqual([]);
      expect(taken({})).toBe(true);
      expect(order).toEqual(["close", "navigate"]);
      expect(onnavigate).toHaveBeenCalledWith({ kind: "project", id: "p1", file: "f1" });
    });

    it("no version line for an upload that owns its bytes, nor an id-only stub", () => {
      open({ id: "s1", filename: "notes.txt", size: 1, project: null });
      expect(line()).toBeNull();
      reopen({ id: "stub" });
      expect(line()).toBeNull();
      expect(state.fileGets).toEqual([]);
    });
  });
});
