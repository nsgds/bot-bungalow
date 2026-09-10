/* The text-attachment viewer: fetches the stored bytes through
 * api.attachments.text and renders them as TEXT in a <pre> — markup in the
 * file stays literal — with the filename, the size and the download link
 * inside the dialog; loading and error states in place. The api module is
 * scripted; jsdom's missing showModal falls back to the `open` attribute. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import { ApiError } from "./api";

const state = vi.hoisted(() => ({
  calls: [] as string[],
  settle: { resolve: (_text: string) => {}, reject: (_cause: unknown) => {} },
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

  it("an id-only stub is titled Attachment, with no size line and no download filename", () => {
    open({ id: "stub1" });
    expect(document.getElementById("attachment-title")?.textContent).toBe("Attachment");
    expect(dialog().querySelector(".meta")).toBeNull();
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
});
