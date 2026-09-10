/* M2 composer-side attachments: the pure helpers in attachments.ts, then the
 * real Composer mounted into jsdom against a scripted api.attachments.upload
 * — accept list following `vision`, sendable gated on in-flight uploads,
 * chip removal, the server's failure detail landing inline on the chip —
 * and NewChat driven through its model <select>: a switch aborts in-flight
 * uploads, drops images a non-vision model cannot take (with a notice), and
 * the create path hands the attachment ids to oncreated. Component tests
 * live here rather than per component by the M2 build's file-ownership
 * split. M4: AttachmentList mounted — a text chip is a button opening the
 * read-only viewer (download link inside), a thumbnail still links to the
 * bytes. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, tick, unmount } from "svelte";
import { ApiError, type UploadResult } from "./api";
import {
  acceptList,
  describeUploadError,
  filesFrom,
  formatSize,
  formatTokens,
  isFileDrag,
  isLargeForContext,
  MAX_ATTACHMENTS,
  partitionForModel,
  slotsLeft,
} from "./attachments";

const state = vi.hoisted(() => ({
  uploads: [] as Array<{
    args: unknown[];
    resolve: (result: unknown) => void;
    reject: (cause: unknown) => void;
  }>,
  /* The viewer's fetch — ids asked for, and what it resolves with. */
  textCalls: [] as string[],
  textResult: "",
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      conversations: {
        ...actual.api.conversations,
        create: async (endpoint_id: string, model: string) => ({
          id: "c1",
          endpoint_id,
          model,
          title: "New chat",
          created_at: "2026-09-02T00:00:00Z",
          updated_at: "2026-09-02T00:00:00Z",
        }),
      },
      attachments: {
        /* Each call parks until the test settles it; the signal is honoured
         * so a chip's cancel × rejects with an AbortError like fetch would. */
        upload: (...args: unknown[]) =>
          new Promise((resolve, reject) => {
            const signal = args[3] as AbortSignal | undefined;
            signal?.addEventListener("abort", () =>
              reject(new DOMException("The operation was aborted.", "AbortError")),
            );
            state.uploads.push({ args, resolve, reject });
          }),
        text: async (id: string) => {
          state.textCalls.push(id);
          return state.textResult;
        },
      },
    },
  };
});

vi.mock("./toggles", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./toggles")>();
  return {
    ...actual,
    /* No /api/me, no storage: keep the composer's seed synchronous. */
    loadToggles: () => ({ ...actual.DEFAULT_TOGGLES }),
    loadStoredToggles: async () => ({ ...actual.DEFAULT_TOGGLES }),
    saveToggles: () => {},
    readScopedItem: async () => null,
    writeScopedItem: async () => {},
  };
});

import AttachmentList from "./AttachmentList.svelte";
import Composer from "./Composer.svelte";
import NewChat from "./NewChat.svelte";
import type { ModelOption } from "./api";

function upload(overrides: Partial<UploadResult> = {}): UploadResult {
  return {
    id: "a1",
    kind: "text",
    filename: "notes.txt",
    mime: "text/plain",
    size: 3,
    token_estimate: 1,
    context_length: 8192,
    ...overrides,
  };
}

describe("acceptList", () => {
  it("offers text types to every model and images only with vision", () => {
    const text = acceptList(false);
    expect(text).toContain("text/*");
    expect(text).toContain(".md");
    expect(text).not.toContain("image/");
    const withImages = acceptList(true);
    expect(withImages).toContain("image/*");
    expect(withImages).toContain("text/*");
  });
});

describe("formatSize / formatTokens", () => {
  it("uses binary units with at most one decimal", () => {
    expect(formatSize(0)).toBe("0 B");
    expect(formatSize(512)).toBe("512 B");
    expect(formatSize(1024)).toBe("1 KB");
    expect(formatSize(1536)).toBe("1.5 KB");
    expect(formatSize(3 * 1024 * 1024)).toBe("3 MB");
    expect(formatSize(20.5 * 1024 * 1024)).toBe("20.5 MB");
  });

  it("marks token counts as estimates and pluralises", () => {
    expect(formatTokens(1)).toBe("~1 token");
    expect(formatTokens(999)).toBe("~999 tokens");
    expect(formatTokens(1234)).toMatch(/^~1[,.\s ]?234 tokens$/);
  });
});

describe("isLargeForContext", () => {
  it("trips past half the window, never for images (null estimate)", () => {
    expect(isLargeForContext({ token_estimate: 4097, context_length: 8192 })).toBe(true);
    expect(isLargeForContext({ token_estimate: 4096, context_length: 8192 })).toBe(false);
    expect(isLargeForContext({ token_estimate: null, context_length: 8192 })).toBe(false);
    expect(isLargeForContext({ token_estimate: 10, context_length: 0 })).toBe(false);
  });
});

describe("describeUploadError", () => {
  it("passes a server-authored 413/415/422 detail through verbatim", () => {
    for (const [status, detail] of [
      [413, "File is larger than the 20 MB limit."],
      [415, "HEIC images can't be decoded here — convert to JPEG or PNG first."],
      [422, "This model can't see images"],
      [422, "notes.txt is about 9000 tokens; this model has 8192 minus 4096 reserved."],
    ] as const) {
      expect(describeUploadError(new ApiError(status, detail, { detail }))).toBe(detail);
    }
  });

  it("uses a generic line when there is no JSON body (proxy 413) or the detail is structured", () => {
    /* A proxy's 413 arrives as an HTML page: body null, detail = statusText. */
    expect(describeUploadError(new ApiError(413, "Request Entity Too Large", null))).toBe(
      "File is too large.",
    );
    expect(describeUploadError(new ApiError(415, "", null))).toBe("Unsupported file type.");
    /* Pydantic validation errors carry an array, not prose. */
    expect(
      describeUploadError(new ApiError(422, [{ loc: ["body", "model"] }], { detail: [] })),
    ).toBe("The server rejected this file.");
    expect(describeUploadError(new ApiError(404, "Not Found", { detail: "Not Found" }))).toBe(
      "Not Found",
    );
    expect(describeUploadError(new ApiError(404, "Not Found", null))).toBe(
      "This model is no longer available.",
    );
    expect(describeUploadError(new ApiError(403, "Forbidden", null))).toBe(
      "Upload failed (HTTP 403).",
    );
  });

  it("names aborts and network failures", () => {
    expect(describeUploadError(new DOMException("aborted", "AbortError"))).toBe(
      "Upload cancelled.",
    );
    expect(describeUploadError(new TypeError("Failed to fetch"))).toBe(
      "Upload failed: network error.",
    );
  });
});

describe("filesFrom", () => {
  const a = new File(["a"], "a.txt", { type: "text/plain" });
  const b = new File(["b"], "b.png", { type: "image/png" });

  it("prefers `files`, falls back to file items, tolerates null", () => {
    expect(filesFrom(null)).toEqual([]);
    expect(filesFrom(undefined)).toEqual([]);
    expect(filesFrom({ files: [a, b] })).toEqual([a, b]);
    const items = [
      { kind: "string", getAsFile: () => null },
      { kind: "file", getAsFile: () => b },
      { kind: "file", getAsFile: () => null },
    ] as unknown as DataTransferItem[];
    expect(filesFrom({ files: [], items })).toEqual([b]);
    expect(filesFrom({ files: null, items })).toEqual([b]);
  });
});

describe("partitionForModel", () => {
  it("drops images for a model without vision and keeps text everywhere", () => {
    const text = upload({ id: "t", kind: "text" });
    const image = upload({ id: "i", kind: "image", token_estimate: null });
    expect(partitionForModel([text, image], false)).toEqual({ kept: [text], dropped: [image] });
    expect(partitionForModel([text, image], true)).toEqual({
      kept: [text, image],
      dropped: [],
    });
  });
});

describe("slotsLeft", () => {
  it("counts ready chips, in-flight uploads and reserved ids against the cap, never negative", () => {
    expect(slotsLeft(0, 0, 0)).toBe(MAX_ATTACHMENTS);
    expect(slotsLeft(2, 1, 1)).toBe(MAX_ATTACHMENTS - 4);
    expect(slotsLeft(3, 2, 3)).toBe(0);
    /* Reserved alone fills the cap: carried stubs are real attachment_ids. */
    expect(slotsLeft(0, 0, MAX_ATTACHMENTS)).toBe(0);
    expect(slotsLeft(MAX_ATTACHMENTS, 1, 0)).toBe(0);
  });
});

describe("isFileDrag", () => {
  it("is true for a Files type (dragover) or populated files (drop), false for text/links/null", () => {
    const transfer = (value: Partial<DataTransfer>) => value as DataTransfer;
    expect(isFileDrag(transfer({ types: ["Files"], files: [] as unknown as FileList }))).toBe(true);
    expect(
      isFileDrag(transfer({ types: [], files: [new File(["x"], "x.txt")] as unknown as FileList })),
    ).toBe(true);
    expect(isFileDrag(transfer({ types: ["text/plain", "text/uri-list"] }))).toBe(false);
    expect(isFileDrag(transfer({}))).toBe(false);
    expect(isFileDrag(null)).toBe(false);
    expect(isFileDrag(undefined)).toBe(false);
  });
});

/* ---- Composer, mounted -------------------------------------------------- */

let component: Record<string, unknown> | null = null;

function mountComposer(props: Record<string, unknown> = {}) {
  component = mount(Composer, {
    target: document.body,
    props: {
      onsend: vi.fn(),
      uploadTarget: { endpoint_id: "e1", model: "m1" },
      vision: true,
      ...props,
    },
  });
  flushSync();
}

function fileInput(): HTMLInputElement {
  const input = document.querySelector<HTMLInputElement>('input[type="file"]');
  if (input === null) throw new Error("no file input");
  return input;
}

function sendButton(): HTMLButtonElement {
  const button = document.querySelector<HTMLButtonElement>("button.send");
  if (button === null) throw new Error("no send button");
  return button;
}

function attachButton(): HTMLButtonElement {
  const button = document.querySelector<HTMLButtonElement>('button[aria-label="Attach files"]');
  if (button === null) throw new Error("no attach button");
  return button;
}

function typeText(text: string) {
  const textarea = document.querySelector("textarea");
  if (textarea === null) throw new Error("no textarea");
  textarea.value = text;
  textarea.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

/* jsdom's input.files is read-only; a defined array-like stands in for the
 * FileList the picker would populate. Delegated `change` needs bubbles. */
function pick(...files: File[]) {
  const input = fileInput();
  Object.defineProperty(input, "files", { value: files, configurable: true });
  input.dispatchEvent(new Event("change", { bubbles: true }));
  flushSync();
}

function chips(): string[] {
  return Array.from(document.querySelectorAll("li.chip")).map(
    (node) => node.textContent?.replace(/\s+/g, " ").trim() ?? "",
  );
}

async function settle() {
  await Promise.resolve();
  await tick();
  flushSync();
}

beforeEach(() => {
  document.body.innerHTML = "";
  state.uploads = [];
  state.textCalls = [];
  state.textResult = "";
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("Composer attachments (mounted)", () => {
  it("the hidden picker's accept list follows vision", () => {
    mountComposer({ vision: false });
    expect(fileInput().hidden).toBe(true);
    expect(fileInput().multiple).toBe(true);
    expect(fileInput().accept).not.toContain("image/");
    expect(fileInput().accept).toContain("text/*");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    mountComposer({ vision: true });
    expect(fileInput().accept).toContain("image/*");
  });

  it("the attach button is a labelled button, disabled without an upload target", () => {
    mountComposer({ uploadTarget: null });
    expect(attachButton().tagName).toBe("BUTTON");
    expect(attachButton().disabled).toBe(true);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    mountComposer();
    expect(attachButton().disabled).toBe(false);
  });

  it("a pick uploads immediately to the target and blocks send until it lands", async () => {
    mountComposer();
    typeText("hello");
    expect(sendButton().disabled).toBe(false);

    pick(new File(["abc"], "notes.txt", { type: "text/plain" }));
    expect(state.uploads).toHaveLength(1);
    const [file, endpointId, model, signal] = state.uploads[0].args;
    expect((file as File).name).toBe("notes.txt");
    expect(endpointId).toBe("e1");
    expect(model).toBe("m1");
    expect(signal).toBeInstanceOf(AbortSignal);
    /* Pending chip, and the picker reset so the same file can be re-picked. */
    expect(document.querySelector("li.chip.pending")?.textContent).toContain("notes.txt");
    expect(chips()[0]).toContain("Uploading");
    expect(fileInput().value).toBe("");
    expect(sendButton().disabled).toBe(true);

    state.uploads[0].resolve(upload({ size: 3, token_estimate: 1 }));
    await settle();
    expect(document.querySelector("li.chip.pending")).toBeNull();
    expect(chips()).toHaveLength(1);
    expect(chips()[0]).toContain("notes.txt");
    expect(chips()[0]).toContain("3 B");
    expect(chips()[0]).toContain("~1 token");
    expect(sendButton().disabled).toBe(false);
  });

  it("attachments alone make the message sendable; removing the chip un-sends it", async () => {
    mountComposer();
    expect(sendButton().disabled).toBe(true);
    pick(new File(["abc"], "notes.txt", { type: "text/plain" }));
    state.uploads[0].resolve(upload());
    await settle();
    expect(sendButton().disabled).toBe(false);

    const remove = document.querySelector<HTMLButtonElement>(
      'button[aria-label="Remove notes.txt"]',
    );
    expect(remove).not.toBeNull();
    remove!.click();
    flushSync();
    expect(chips()).toEqual([]);
    expect(sendButton().disabled).toBe(true);
  });

  it("images get a thumbnail from attachmentUrl and no token count", async () => {
    mountComposer();
    pick(new File(["png"], "photo.png", { type: "image/png" }));
    state.uploads[0].resolve(
      upload({ id: "img1", kind: "image", filename: "photo.png", mime: "image/png", size: 2048, token_estimate: null }),
    );
    await settle();
    const thumb = document.querySelector<HTMLImageElement>("li.chip img.thumb");
    expect(thumb?.getAttribute("src")).toBe("/api/attachments/img1");
    expect(chips()[0]).toContain("2 KB");
    expect(chips()[0]).not.toContain("token");
  });

  it("a failed upload shows the server's message on the chip until dismissed", async () => {
    mountComposer();
    typeText("hello");
    pick(new File(["png"], "photo.png", { type: "image/png" }));
    const detail = "This model can't see images";
    state.uploads[0].reject(new ApiError(422, detail, { detail }));
    await settle();
    const failed = document.querySelector("li.chip.failed");
    expect(failed?.textContent).toContain("photo.png");
    expect(failed?.textContent).toContain(detail);
    /* A failed chip is not in flight: sending the text alone stays possible. */
    expect(sendButton().disabled).toBe(false);

    document.querySelector<HTMLButtonElement>('li.chip.failed button[aria-label="Dismiss"]')!.click();
    flushSync();
    expect(document.querySelector("li.chip.failed")).toBeNull();
  });

  it("the × on a pending chip aborts the upload and drops the chip", async () => {
    mountComposer();
    pick(new File(["abc"], "notes.txt", { type: "text/plain" }));
    const signal = state.uploads[0].args[3] as AbortSignal;
    document
      .querySelector<HTMLButtonElement>('button[aria-label="Cancel upload of notes.txt"]')!
      .click();
    expect(signal.aborted).toBe(true);
    await settle();
    expect(chips()).toEqual([]);
    expect(sendButton().disabled).toBe(true);
  });

  it("warns when a text upload takes more than half the model's context", async () => {
    mountComposer();
    pick(new File(["x"], "big.md", { type: "text/markdown" }));
    state.uploads[0].resolve(
      upload({ id: "big", filename: "big.md", token_estimate: 5000, context_length: 8192 }),
    );
    await settle();
    expect(document.querySelector(".warn")?.textContent).toContain(
      "big.md is large for this model's context",
    );
  });

  it("refuses picks beyond the per-message cap with an inline chip, not a request", async () => {
    mountComposer();
    const files = Array.from(
      { length: MAX_ATTACHMENTS + 1 },
      (_, i) => new File(["x"], `f${i}.txt`, { type: "text/plain" }),
    );
    pick(...files);
    expect(state.uploads).toHaveLength(MAX_ATTACHMENTS);
    const failed = document.querySelectorAll("li.chip.failed");
    expect(failed).toHaveLength(1);
    expect(failed[0].textContent).toContain(`At most ${MAX_ATTACHMENTS} attachments`);
  });

  it("reservedSlots count toward the cap: ids riding the send from outside the composer", async () => {
    mountComposer({ reservedSlots: MAX_ATTACHMENTS - 1 });
    pick(
      new File(["a"], "a.txt", { type: "text/plain" }),
      new File(["b"], "b.txt", { type: "text/plain" }),
    );
    /* One slot left: the first pick uploads, the second is refused at pick. */
    expect(state.uploads).toHaveLength(1);
    expect((state.uploads[0].args[0] as File).name).toBe("a.txt");
    const failed = document.querySelectorAll("li.chip.failed");
    expect(failed).toHaveLength(1);
    expect(failed[0].textContent).toContain(`At most ${MAX_ATTACHMENTS} attachments`);
  });

  it("control: with no reserved slots the same two picks both upload", async () => {
    mountComposer({ reservedSlots: 0 });
    pick(
      new File(["a"], "a.txt", { type: "text/plain" }),
      new File(["b"], "b.txt", { type: "text/plain" }),
    );
    expect(state.uploads).toHaveLength(2);
    expect(document.querySelectorAll("li.chip.failed")).toHaveLength(0);
  });

  it("drop and paste feed the same upload path", async () => {
    mountComposer();
    const dropped = new File(["d"], "dropped.txt", { type: "text/plain" });
    const drop = new Event("drop", { bubbles: true, cancelable: true });
    Object.defineProperty(drop, "dataTransfer", { value: { files: [dropped] } });
    document.querySelector(".composer")!.dispatchEvent(drop);
    flushSync();
    expect(drop.defaultPrevented).toBe(true);
    expect(state.uploads).toHaveLength(1);
    expect((state.uploads[0].args[0] as File).name).toBe("dropped.txt");

    const pasted = new File(["p"], "image.png", { type: "image/png" });
    const paste = new Event("paste", { bubbles: true, cancelable: true });
    Object.defineProperty(paste, "clipboardData", { value: { files: [pasted] } });
    document.querySelector("textarea")!.dispatchEvent(paste);
    flushSync();
    expect(paste.defaultPrevented).toBe(true);
    expect(state.uploads).toHaveLength(2);
    expect((state.uploads[1].args[0] as File).name).toBe("image.png");

    /* A text-only paste is left to the textarea. */
    const textPaste = new Event("paste", { bubbles: true, cancelable: true });
    Object.defineProperty(textPaste, "clipboardData", { value: { files: [], items: [] } });
    document.querySelector("textarea")!.dispatchEvent(textPaste);
    expect(textPaste.defaultPrevented).toBe(false);
    expect(state.uploads).toHaveLength(2);
  });

});

/* ---- NewChat, mounted: the model switch and the create hand-off --------- */

const VISION: ModelOption = {
  endpoint_id: "e1",
  endpoint_name: "E",
  model: "vis",
  display_name: "Vision",
  vision: true,
  live: true,
  /* A bare row is the Always-on preset — no control, one level. */
  reasoning: { shape: "none", levels: ["on"], default: "on" },
};
const BLIND: ModelOption = { ...VISION, model: "blind", display_name: "Blind", vision: false };

async function until(cond: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < 400; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

function modelSelect(): HTMLSelectElement {
  const select = document.querySelector<HTMLSelectElement>("select#model-select");
  if (select === null) throw new Error("no model select");
  return select;
}

async function mountNewChat(oncreated = vi.fn()) {
  component = mount(NewChat, {
    target: document.body,
    props: { models: [VISION, BLIND], isAdmin: false, oncreated },
  });
  /* The preselect waits on the (mocked) storage restore. jsdom reports the
   * first option as the select's value before any selection, so gate on the
   * preselect's EFFECT — the composer unlocking — not on the select. */
  await until(() => !attachButton().disabled, "the first live model to preselect");
  expect(modelSelect().value).toBe("e1::vis");
  flushSync();
  return oncreated;
}

function switchModel(key: string) {
  const select = modelSelect();
  select.value = key;
  select.dispatchEvent(new Event("change", { bubbles: true }));
  flushSync();
}

describe("NewChat attachments (mounted)", () => {
  it("uploads target the selected model and the accept list follows its vision flag", async () => {
    await mountNewChat();
    expect(attachButton().disabled).toBe(false);
    expect(fileInput().accept).toContain("image/*");
    pick(new File(["abc"], "notes.txt", { type: "text/plain" }));
    expect(state.uploads[0].args[1]).toBe("e1");
    expect(state.uploads[0].args[2]).toBe("vis");
    switchModel("e1::blind");
    expect(fileInput().accept).not.toContain("image/");
  });

  it("switching models aborts in-flight uploads and drops images the new model cannot take", async () => {
    await mountNewChat();
    pick(new File(["png"], "photo.png", { type: "image/png" }));
    state.uploads[0].resolve(
      upload({ id: "img1", kind: "image", filename: "photo.png", mime: "image/png", token_estimate: null }),
    );
    pick(new File(["abc"], "notes.txt", { type: "text/plain" }));
    state.uploads[1].resolve(upload({ id: "t1", filename: "notes.txt" }));
    await settle();
    expect(chips()).toHaveLength(2);
    /* A third pick still in flight when the model changes. */
    pick(new File(["x"], "late.txt", { type: "text/plain" }));
    const lateSignal = state.uploads[2].args[3] as AbortSignal;
    expect(lateSignal.aborted).toBe(false);

    switchModel("e1::blind");
    await settle();
    /* Control for the abort: the switch, not the pick, aborted it. */
    expect(lateSignal.aborted).toBe(true);
    expect(chips()).toHaveLength(1);
    expect(chips()[0]).toContain("notes.txt");
    expect(document.body.textContent).toContain("Removed photo.png — this model can't see images.");

    /* Switching back to a vision model neither restores nor re-warns. */
    switchModel("e1::vis");
    await settle();
    expect(chips()).toHaveLength(1);
  });

  it("a same-vision switch keeps everything (the drop is about capability, not the switch)", async () => {
    await mountNewChat();
    pick(new File(["abc"], "notes.txt", { type: "text/plain" }));
    state.uploads[0].resolve(upload({ id: "t1", filename: "notes.txt" }));
    await settle();
    switchModel("e1::blind");
    await settle();
    expect(chips()).toHaveLength(1);
    expect(document.body.textContent).not.toContain("Removed");
  });

  it("creating the conversation hands the attachment ids to oncreated", async () => {
    const oncreated = await mountNewChat();
    /* Attachments alone: content "" is allowed alongside a non-empty list. */
    pick(new File(["abc"], "notes.txt", { type: "text/plain" }));
    state.uploads[0].resolve(upload({ id: "t1", filename: "notes.txt" }));
    await settle();
    expect(sendButton().disabled).toBe(false);
    sendButton().click();
    await until(() => oncreated.mock.calls.length === 1, "oncreated");
    expect(oncreated).toHaveBeenCalledWith(
      expect.objectContaining({ id: "c1", endpoint_id: "e1", model: "vis" }),
      "",
      ["t1"],
      "on" /* M3.5: the picked option's default level rides the first send */,
    );
  });
});

/* ---- AttachmentList, mounted: the text chip opens the viewer ------- */

const IMAGE_ROW = {
  id: "img1",
  kind: "image" as const,
  filename: "cat.png",
  mime: "image/png",
  size: 4096,
};
const TEXT_ROW = {
  id: "t/1",
  kind: "text" as const,
  filename: "notes.txt",
  mime: "text/plain",
  size: 1536,
};

function mountList(): void {
  component = mount(AttachmentList, {
    target: document.body,
    props: { attachments: [IMAGE_ROW, TEXT_ROW] },
  });
  flushSync();
}

describe("AttachmentList (mounted, M4)", () => {
  it("a text chip is a button with the file icon, no download link; an image stays a thumbnail", () => {
    mountList();
    const chip = document.querySelector<HTMLButtonElement>("button.chip");
    expect(chip).not.toBeNull();
    expect(chip?.textContent?.replace(/\s+/g, " ").trim()).toBe("notes.txt · 1.5 KB");
    expect(chip?.querySelector("svg")).not.toBeNull();
    /* The chip itself neither links nor downloads. */
    expect(document.querySelector("a.chip")).toBeNull();
    expect(document.querySelector("a[download]")).toBeNull();
    const thumb = document.querySelector<HTMLAnchorElement>("a.thumb");
    expect(thumb?.getAttribute("href")).toBe("/api/attachments/img1");
    expect(thumb?.getAttribute("target")).toBe("_blank");
    expect(thumb?.querySelector("img")?.getAttribute("src")).toBe("/api/attachments/img1");
    /* Nothing fetched until a chip is clicked. */
    expect(state.textCalls).toEqual([]);
    expect(document.querySelector("dialog")).toBeNull();
  });

  it("the chip opens the viewer: fetched text, name, size, download link inside; Close unmounts", async () => {
    state.textResult = "line one\n<i>literal</i>";
    mountList();
    (document.querySelector("button.chip") as HTMLButtonElement).click();
    flushSync();
    const dialog = document.querySelector<HTMLDialogElement>("dialog.attachment");
    expect(dialog).not.toBeNull();
    expect(dialog?.hasAttribute("open")).toBe(true);
    expect(state.textCalls).toEqual(["t/1"]);
    expect(document.getElementById("attachment-title")?.textContent).toBe("notes.txt");
    expect(dialog?.querySelector(".meta")?.textContent).toBe("1.5 KB");
    const link = dialog?.querySelector<HTMLAnchorElement>("a.download");
    expect(link?.getAttribute("href")).toBe("/api/attachments/t%2F1");
    expect(link?.getAttribute("download")).toBe("notes.txt");
    await settle();
    const pre = dialog?.querySelector("pre.text");
    expect(pre?.textContent).toBe("line one\n<i>literal</i>");
    expect(pre?.querySelector("i")).toBeNull();
    (dialog?.querySelector('button[aria-label="Close"]') as HTMLButtonElement).click();
    flushSync();
    expect(document.querySelector("dialog.attachment")).toBeNull();
  });
});
