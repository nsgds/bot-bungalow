/* A stored tool call's chip: the result's summary in a <bdi>, opening to
 * the call's arguments (pretty-printed; a malformed call's own text) and
 * the result as plain text — markup in a result stays literal. A clipped
 * result shows its preview, then the full text fetched once on the first
 * open, or a line saying it couldn't be loaded. Classes only, never a
 * style attribute (the CSP). The api module is scripted. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import { TOOL_PREVIEW_CHARS, type Attachment, type MailPiece, type Message, type ToolCall } from "./api";
import type { MentionChat } from "./mentions";

const state = vi.hoisted(() => ({
  calls: [] as string[],
  settle: { resolve: (_content: string) => {}, reject: (_cause: unknown) => {} },
  stepCalls: [] as string[],
  stepAnswer: null as null | { id: string; tool_calls: ToolCall[] } | Error,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      conversations: {
        ...actual.api.conversations,
        /* Parks until the test settles it, so the preview can be seen meanwhile. */
        getToolResult: (id: string, messageId: string) =>
          new Promise<{ id: string; content: string }>((resolve, reject) => {
            state.calls.push(`${id}/${messageId}`);
            state.settle = { resolve: (content) => resolve({ id: messageId, content }), reject };
          }),
        getStepCalls: async (id: string, messageId: string) => {
          state.stepCalls.push(`${id}/${messageId}`);
          if (state.stepAnswer instanceof Error) throw state.stepAnswer;
          if (state.stepAnswer === null) throw new Error("no answer scripted");
          return state.stepAnswer;
        },
      },
    },
  };
});

import ToolChip from "./ToolChip.svelte";

let component: Record<string, unknown> | null = null;

function toolRow(overrides: Partial<Message> = {}): Message {
  return {
    id: "t1",
    role: "tool",
    content: "line one\nline two",
    attachments: [],
    reasoning: null,
    reasoning_level: null,
    reasoning_enabled: false,
    streamed: true,
    long_response: false,
    prompt_tokens: null,
    created_at: "2026-09-28T00:00:00Z",
    turn_id: "u1",
    tool_call_id: "c1",
    tool_name: "read_file",
    tool_status: "ok",
    tool_summary: "Read notes/a.md, lines 1-2 of 2",
    content_chars: 17,
    ...overrides,
  };
}

const CALL: ToolCall = { id: "c1", name: "read_file", arguments: '{"path":"notes/a.md","limit":2}' };

function show(
  call: ToolCall | null,
  result: Message | null,
  onnavigate?: (route: unknown) => void,
  extra: { projectId?: string | null; stepId?: string | null } = {},
): void {
  component = mount(ToolChip, {
    target: document.body,
    props: { conversationId: "c1", call, result, onnavigate, projectId: "p1", stepId: "s1", ...extra },
  });
  flushSync();
}

function head(): HTMLButtonElement {
  const button = document.querySelector<HTMLButtonElement>(".tool-chip button.chip-head");
  if (button === null) throw new Error("no chip button");
  return button;
}

function texts(): string[] {
  return [...document.querySelectorAll(".chip-text")].map((node) => node.textContent ?? "");
}

async function settle(): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, 0));
  flushSync();
}

beforeEach(() => {
  document.body.innerHTML = "";
  state.calls = [];
  state.stepCalls = [];
  state.stepAnswer = null;
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  vi.unstubAllGlobals();
});

describe("ToolChip", () => {
  it("collapsed: the summary in a <bdi>, a disclosure button, nothing else", () => {
    show(CALL, toolRow());
    expect(head().getAttribute("aria-expanded")).toBe("false");
    expect(head().querySelector("bdi")?.textContent).toBe("Read notes/a.md, lines 1-2 of 2");
    expect(document.querySelector(".chip-body")).toBeNull();
  });

  it("a long path in the summary may wrap at its folders: a break chance after each slash, the text unchanged", () => {
    show(CALL, toolRow({ tool_summary: "Read Archive/2025/q1/meeting-notes.md, lines 1-200 of 1,234" }));
    const bdi = head().querySelector("bdi")!;
    expect(bdi.textContent).toBe("Read Archive/2025/q1/meeting-notes.md, lines 1-200 of 1,234");
    expect(bdi.querySelectorAll("wbr")).toHaveLength(3);
    /* Each break chance comes right after a slash. */
    const marked = bdi.innerHTML.replace(/<!---->/g, "").replace(/<wbr>/g, "|");
    expect(marked).toBe("Read Archive/|2025/|q1/|meeting-notes.md, lines 1-200 of 1,234");
  });

  it("open: the arguments pretty-printed and the result, as text; no fetch for a whole result", async () => {
    show(CALL, toolRow());
    head().click();
    flushSync();
    expect(head().getAttribute("aria-expanded")).toBe("true");
    expect([...document.querySelectorAll(".chip-label")].map((node) => node.textContent)).toEqual([
      "Arguments",
      "Result",
    ]);
    expect(texts()).toEqual(['{\n  "path": "notes/a.md",\n  "limit": 2\n}', "line one\nline two"]);
    await settle();
    expect(state.calls).toEqual([]);
  });

  it("a malformed call shows what the model wrote, never the replayed {}", () => {
    show({ id: "c1", name: "read_file", arguments: "{}", raw_arguments: '{"path": "a.md"' }, toolRow());
    head().click();
    flushSync();
    expect(texts()[0]).toBe('{"path": "a.md"');
  });

  it("a clipped result: the preview first, then the full text fetched once", async () => {
    const preview = "x".repeat(TOOL_PREVIEW_CHARS);
    show(CALL, toolRow({ content: preview, content_chars: 40_000 }));
    head().click();
    flushSync();
    expect(state.calls).toEqual(["c1/t1"]);
    expect(texts()[1]).toBe(preview);
    expect(document.querySelector(".chip-note")?.textContent).toBe("Loading the full result…");
    state.settle.resolve("the whole result");
    await settle();
    expect(texts()[1]).toBe("the whole result");
    expect(document.querySelector(".chip-note")).toBeNull();
    /* Closed and opened again: no second request. */
    head().click();
    flushSync();
    head().click();
    flushSync();
    expect(state.calls).toEqual(["c1/t1"]);
    expect(texts()[1]).toBe("the whole result");
  });

  it("clipped is counted in code points: an emoji-heavy preview still fetches; a whole one does not", async () => {
    const preview = "😀".repeat(TOOL_PREVIEW_CHARS);
    expect(preview.length).toBe(2 * TOOL_PREVIEW_CHARS);
    show(CALL, toolRow({ content: preview, content_chars: TOOL_PREVIEW_CHARS + 100 }));
    head().click();
    flushSync();
    expect(state.calls).toEqual(["c1/t1"]);
    expect(document.querySelector(".chip-note")?.textContent).toBe("Loading the full result…");
    if (component !== null) unmount(component);
    component = null;
    document.body.innerHTML = "";
    state.calls = [];
    /* Control: a result the preview holds whole, emoji and all. */
    const whole = "😀".repeat(1500);
    show(CALL, toolRow({ content: whole, content_chars: 1500 }));
    head().click();
    flushSync();
    await settle();
    expect(state.calls).toEqual([]);
    expect(texts()[1]).toBe(whole);
  });

  it("a failed fetch keeps the preview and says so", async () => {
    show(CALL, toolRow({ content: "short preview", content_chars: 9000 }));
    head().click();
    flushSync();
    state.settle.reject(new Error("offline"));
    await settle();
    expect(texts()[1]).toBe("short preview");
    expect(document.querySelector(".chip-note")?.textContent).toBe("Couldn't load the full result.");
  });

  it("a result is plain text: markup stays literal, never Markdown or HTML", () => {
    show(CALL, toolRow({ content: "<b>bold</b> **not bold** <img src=x>", tool_summary: "<i>odd</i> name" }));
    head().click();
    flushSync();
    expect(texts()[1]).toBe("<b>bold</b> **not bold** <img src=x>");
    expect(document.querySelector(".tool-chip b, .tool-chip img, .tool-chip strong, .tool-chip i")).toBeNull();
    expect(head().querySelector("bdi")?.textContent).toBe("<i>odd</i> name");
  });

  it("an error result reads quieter; classes only, no style attribute", () => {
    show(CALL, toolRow({ tool_status: "error", tool_summary: "Couldn't read notes/b.md: not found" }));
    head().click();
    flushSync();
    expect(document.querySelector(".tool-chip")?.classList.contains("error")).toBe(true);
    expect(document.querySelector(".tool-chip [style], .tool-chip[style]")).toBeNull();
  });

  it("a write the reply had proposed already: no failure, in the server's words, opening to what it would have written", () => {
    const REPEATED = "Already proposed: not changed";
    show(
      { id: "c1", name: "write_file", arguments: '{"path":"notes/plan.md","content":"VOID"}' },
      toolRow({
        tool_name: "write_file",
        tool_status: "error",
        tool_summary: REPEATED,
        content: "Already proposed; nothing was changed.",
        content_chars: 38,
        change: null,
        proposal: null,
        proposal_duplicate: true,
      }),
    );
    const chip = document.querySelector(".tool-chip")!;
    expect(chip.classList.contains("error")).toBe(false);
    expect(head().querySelector("bdi")?.textContent).toBe(REPEATED);
    head().click();
    flushSync();
    /* Nothing was written: no version, nothing to compare or open; the
     * proposed text and the result are there to read. */
    expect(chip.querySelector(".chip-change, .chip-link")).toBeNull();
    expect(chip.querySelector(".chip-path")?.textContent?.trim()).toBe("notes/plan.md");
    expect(texts()).toEqual(["VOID", "Already proposed; nothing was changed."]);
  });

  it("with no stored result the call's name stands in, and only the arguments show", () => {
    show(CALL, null);
    expect(head().textContent).toContain("read_file");
    head().click();
    flushSync();
    expect([...document.querySelectorAll(".chip-label")].map((node) => node.textContent)).toEqual(["Arguments"]);
  });
});

describe("ToolChip: the pictures a call showed", () => {
  const VIEW: ToolCall = { id: "c1", name: "view_file", arguments: '{"path":"docs/report.pdf","pages":"5-8"}' };

  function picture(id: string, extra: Partial<Attachment> = {}): Attachment {
    return { id, kind: "image", filename: "report.pdf", mime: "image/png", size: 1, source_id: null, page: null, origin: "tool", ...extra };
  }

  function pdfView(numbers: number[], total: number | null = 200): Attachment[] {
    return [
      picture("d1", { kind: "document", filename: "docs/report.pdf", mime: "application/pdf", project: null, page_total: total }),
      ...numbers.map((n) => picture(`p${n}`, { filename: `report.pdf p${n}`, source_id: "d1", page: n })),
    ];
  }

  function viewRow(attachments: Attachment[], overrides: Partial<Message> = {}): Message {
    return toolRow({
      tool_name: "view_file",
      tool_summary: "Viewed docs/report.pdf, pages 5–8 of 200",
      content: "docs/report.pdf, version 2, pages 5–8 of 200 (pictures follow, in order)",
      content_chars: 72,
      attachments,
      ...overrides,
    });
  }

  const images = () => [...document.querySelectorAll<HTMLImageElement>(".tool-chip img")];

  it("closed, nothing is loaded; opened, the pages come after the result, lazily, from the attachment route", () => {
    show(VIEW, viewRow(pdfView([5, 6, 7, 8])));
    expect(head().querySelector("bdi")?.textContent).toBe("Viewed docs/report.pdf, pages 5–8 of 200");
    expect(images()).toHaveLength(0);
    head().click();
    flushSync();
    expect([...document.querySelectorAll(".chip-label")].map((node) => node.textContent)).toEqual([
      "Arguments",
      "Result",
      "Pictures",
    ]);
    expect(images().map((img) => img.getAttribute("src"))).toEqual([
      "/api/attachments/p5",
      "/api/attachments/p6",
      "/api/attachments/p7",
      "/api/attachments/p8",
    ]);
    expect(images().every((img) => img.getAttribute("loading") === "lazy")).toBe(true);
    const card = document.querySelector(".chip-pictures .document button.chip");
    expect(card?.textContent?.replace(/\s+/g, " ").trim()).toBe("report.pdf · pages 5–8 of 200");
    /* Closed again: the pictures go with the body. */
    head().click();
    flushSync();
    expect(images()).toHaveLength(0);
  });

  it("a page opens the viewer at its own number of the PDF's count", () => {
    show(VIEW, viewRow(pdfView([5, 6, 7, 8])));
    head().click();
    flushSync();
    document.querySelectorAll<HTMLButtonElement>(".chip-pictures .strip .page")[1].click();
    flushSync();
    expect(document.querySelector("dialog.pdf .readout")?.textContent).toBe("Page 6 of 200");
  });

  it("an image is one thumbnail linking to its picture, held to the strip's height", async () => {
    show(
      { ...VIEW, arguments: '{"path":"photos/cat.png"}' },
      viewRow([picture("i1", { filename: "photos/cat.png" })], { tool_summary: "Viewed photos/cat.png" }),
    );
    head().click();
    flushSync();
    const thumb = document.querySelector<HTMLAnchorElement>(".chip-pictures a.thumb")!;
    expect(thumb.getAttribute("href")).toBe("/api/attachments/i1");
    expect(thumb.querySelector("img")?.getAttribute("alt")).toBe("cat.png");
    const source = (await import("./ToolChip.svelte?raw")).default;
    expect(source.slice(source.indexOf("<style>"))).toMatch(/\.chip-pictures :global\(\.thumb img\) \{\s*max-height: 5\.5rem;/);
  });

  it("a newer version's caption routes through the shell's navigation", () => {
    const onnavigate = vi.fn();
    const project = { project_id: "p1", file_id: "f1", number: 1, latest: 2, newer: true };
    show(VIEW, viewRow([picture("i1", { filename: "photos/cat.png", project })]), onnavigate);
    head().click();
    flushSync();
    const link = document.querySelector<HTMLAnchorElement>(".chip-pictures .caption a")!;
    link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(onnavigate).toHaveBeenCalledWith({ kind: "project", id: "p1", file: "f1" });
  });

  it("a result without pictures has no Pictures section (control)", () => {
    show(CALL, toolRow());
    head().click();
    flushSync();
    expect(document.querySelector(".chip-pictures")).toBeNull();
    expect([...document.querySelectorAll(".chip-label")].map((node) => node.textContent)).toEqual(["Arguments", "Result"]);
  });
});

describe("ToolChip: a call that changed a file", () => {
  const EDIT: ToolCall = {
    id: "c1",
    name: "edit_file",
    arguments: JSON.stringify({ path: "notes/a.md", old_text: "the old line", new_text: "the <b>new</b> line" }),
  };

  function change(overrides: Partial<NonNullable<Message["change"]>> = {}): NonNullable<Message["change"]> {
    return {
      file_id: "f1",
      path: "notes/a.md",
      version_id: "v4",
      number: 4,
      parent_version_id: "v3",
      turn_base_version_id: "v1",
      action: "edited",
      latest_number: 4,
      gone: false,
      version_gone: false,
      undone: false,
      ...overrides,
    };
  }

  function writeRow(overrides: Partial<Message> = {}): Message {
    return toolRow({
      tool_name: "edit_file",
      tool_summary: "Edited notes/a.md (+1 −1) → version 4",
      content: "Edited notes/a.md (version 4): 1 replacement, 1 line added, 1 removed.",
      content_chars: 70,
      change: change(),
      ...overrides,
    });
  }

  const changeLine = () => document.querySelector(".chip-change")?.textContent?.replace(/\s+/g, " ").trim() ?? "";
  const buttons = () => [...document.querySelectorAll<HTMLButtonElement>(".chip-body button")].map((b) => b.textContent?.trim());

  it("the head is the server's summary; opened, the version it wrote, Show changes and Open in Files", () => {
    show(EDIT, writeRow());
    expect(head().querySelector("bdi")?.textContent).toBe("Edited notes/a.md (+1 −1) → version 4");
    expect(head().textContent).not.toContain("`");
    head().click();
    flushSync();
    expect(changeLine()).toBe("Edited notes/a.md (version 4) · Show changes · Open in Files");
    expect(document.querySelector(".chip-change a")?.getAttribute("href")).toBe("/p/p1/files/f1");
  });

  it("an edit's arguments read as text: the path, what it replaced and with what; markup stays literal", () => {
    show(EDIT, writeRow());
    head().click();
    flushSync();
    expect([...document.querySelectorAll(".chip-label")].map((node) => node.textContent)).toEqual([
      "Arguments",
      "Replaced",
      "With",
      "Result",
    ]);
    expect(document.querySelector(".chip-path")?.textContent).toBe("notes/a.md");
    expect(texts().slice(0, 2)).toEqual(["the old line", "the <b>new</b> line"]);
    expect(document.querySelector(".tool-chip b")).toBeNull();
    /* Never the pretty-printed JSON. */
    expect(texts().join()).not.toContain('"old_text"');
  });

  it("a message's recipient as the model named it shows hidden characters as markers", () => {
    show(
      { id: "c1", name: "send_message", arguments: JSON.stringify({ to: "Re\u202Esearcher", text: "hi" }) },
      toolRow({ tool_name: "send_message" }),
    );
    head().click();
    flushSync();
    const to = [...document.querySelectorAll(".chip-path")].find((node) => node.textContent?.startsWith("To "));
    expect(to?.textContent?.replace(/\s+/g, " ").trim()).toBe("To Re⟨U+202E⟩searcher");
    expect(to?.querySelector(".hidden-mark")?.textContent).toBe("⟨U+202E⟩");
  });

  it("bidi and invisible characters in the arguments and paths show as markers, never raw; an emoji stays", () => {
    const rlo = "admin\u202Etxt.exe\u202C done";
    const shownRlo = "admin⟨U+202E⟩txt.exe⟨U+202C⟩ done";
    const edit: ToolCall = {
      id: "c1",
      name: "edit_file",
      arguments: JSON.stringify({ path: "notes/a\u200B.md", old_text: rlo, new_text: "ok 👍\uFE0F" }),
    };
    show(edit, writeRow({ tool_summary: "Edited notes/a\u3164.md → version 4", change: change({ path: "notes/a\u3164.md" }) }));
    expect(head().querySelector("bdi")?.textContent).toBe("Edited notes/a⟨U+3164⟩.md → version 4");
    head().click();
    flushSync();
    expect(document.querySelector(".chip-path")?.textContent).toBe("notes/a⟨U+200B⟩.md");
    expect(changeLine()).toContain("notes/a⟨U+3164⟩.md (version 4)");
    expect(texts().slice(0, 2)).toEqual([shownRlo, "ok 👍\uFE0F"]);
    const marks = [...document.querySelectorAll(".chip-body .hidden-mark")].map((node) => node.textContent);
    expect(marks).toEqual(["⟨U+3164⟩", "⟨U+200B⟩", "⟨U+202E⟩", "⟨U+202C⟩"]);
    unmount(component!);
    component = null;

    show({ id: "c1", name: "write_file", arguments: JSON.stringify({ path: "a.md", content: rlo }) }, writeRow({ tool_name: "write_file" }));
    head().click();
    flushSync();
    expect(texts()[0]).toBe(shownRlo);
    unmount(component!);
    component = null;

    show({ id: "c1", name: "read_file", arguments: "{}", raw_arguments: `{"path": "${rlo}"` }, toolRow());
    head().click();
    flushSync();
    expect(texts()[0]).toBe(`{"path": "${shownRlo}"`);
  });

  it("Show changes opens that call's change: the version it was made from to the one it wrote", () => {
    show(EDIT, writeRow());
    head().click();
    flushSync();
    [...document.querySelectorAll<HTMLButtonElement>(".chip-change button")].find((b) => b.textContent === "Show changes")!.click();
    flushSync();
    const dialog = document.querySelector("dialog.changes");
    expect(dialog).not.toBeNull();
    expect(dialog?.querySelector("h2")?.textContent).toBe("Changes in a.md, version 4");
    const note = dialog!.querySelector<HTMLElement>(".changes-body")!;
    expect(note.dataset).toMatchObject({ project: "p1", file: "f1", from: "v3", to: "v4", fallback: "edit" });
  });

  it("a new file's change runs from nothing", () => {
    const write: ToolCall = { id: "c1", name: "write_file", arguments: JSON.stringify({ path: "ideas.md", content: "hi" }) };
    show(
      write,
      writeRow({ tool_name: "write_file", tool_summary: "Created ideas.md", change: change({ action: "created", parent_version_id: null, turn_base_version_id: null, path: "ideas.md", number: 1 }) }),
    );
    head().click();
    flushSync();
    expect(changeLine()).toBe("Created ideas.md (version 1) · Show changes · Open in Files");
    [...document.querySelectorAll<HTMLButtonElement>(".chip-change button")][0].click();
    flushSync();
    expect(document.querySelector<HTMLElement>("dialog.changes .changes-body")?.dataset.from).toBe("");
  });

  it("Open in Files routes in the app on a plain click", () => {
    const onnavigate = vi.fn();
    show(EDIT, writeRow(), onnavigate);
    head().click();
    flushSync();
    document.querySelector(".chip-change a")!.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    expect(onnavigate).toHaveBeenCalledWith({ kind: "project", id: "p1", file: "f1" });
  });

  it("captions: the file deleted (nothing to open), that version deleted (nothing to compare), a newer version", () => {
    show(EDIT, writeRow({ change: change({ gone: true }) }));
    head().click();
    flushSync();
    expect(document.querySelector(".chip-body .chip-note")?.textContent).toBe("The file was deleted");
    expect(changeLine()).toBe("Edited notes/a.md (version 4)");
    unmount(component!);
    document.body.innerHTML = "";
    show(EDIT, writeRow({ change: change({ version_gone: true, latest_number: 6 }) }));
    head().click();
    flushSync();
    expect(document.querySelector(".chip-body .chip-note")?.textContent).toBe("That version was deleted");
    expect(changeLine()).toBe("Edited notes/a.md (version 4) · Open in Files");
    unmount(component!);
    document.body.innerHTML = "";
    show(EDIT, writeRow({ change: change({ latest_number: 6 }) }));
    head().click();
    flushSync();
    expect(document.querySelector(".chip-body .chip-note")?.textContent).toBe("A newer version exists");
    /* Control: the version it wrote is still the latest, so no caption. */
    unmount(component!);
    document.body.innerHTML = "";
    show(EDIT, writeRow({ change: change({ latest_number: 4 }) }));
    head().click();
    flushSync();
    expect(document.querySelector(".chip-body .chip-note")).toBeNull();
  });

  it("a deleted file whose id is gone (a sent attachment keeps its version): named, nothing to open or compare", () => {
    show(EDIT, writeRow({ change: change({ file_id: null, gone: true, version_gone: true, latest_number: null }) }));
    head().click();
    flushSync();
    expect(changeLine()).toBe("Edited notes/a.md (version 4)");
    expect(document.querySelector(".chip-body .chip-note")?.textContent).toBe("The file was deleted");
  });

  it("an edit of every occurrence says so, from a whole call and from a clipped one", () => {
    const every: ToolCall = { ...EDIT, arguments: JSON.stringify({ path: "notes/a.md", old_text: "a", new_text: "b", replace_all: true }) };
    show(every, writeRow());
    head().click();
    flushSync();
    expect([...document.querySelectorAll(".chip-label")].map((node) => node.textContent)).toContain("Replaced (every occurrence)");
    unmount(component!);
    document.body.innerHTML = "";
    const whole = `{"path":"notes/a.md","replace_all":true,"old_text":"${"a".repeat(TOOL_PREVIEW_CHARS)}","new_text":"b"}`;
    show({ ...EDIT, arguments: whole.slice(0, TOOL_PREVIEW_CHARS), arguments_chars: whole.length }, writeRow());
    head().click();
    flushSync();
    expect([...document.querySelectorAll(".chip-label")].map((node) => node.textContent)).toContain("Replaced (every occurrence)");
  });

  it("a clipped edit's Show changes never compares the part as the edit: the call comes whole first", async () => {
    const side = (word: string) => Array.from({ length: 30 }, (_, i) => `${word} line ${i + 1} ${"x".repeat(40)}`).join("\n");
    const whole = JSON.stringify({ path: "notes/a.md", old_text: side("old"), new_text: side("new") });
    const cut: ToolCall = { ...EDIT, arguments: whole.slice(0, TOOL_PREVIEW_CHARS), arguments_chars: [...whole].length };
    /* The version it was made from is gone; the one it wrote is there. */
    vi.stubGlobal("fetch", async (path: string) => {
      const found = path.endsWith("/v4/text");
      return {
        ok: found,
        status: found ? 200 : 404,
        statusText: found ? "OK" : "Not Found",
        headers: { get: () => null },
        json: async () => (found ? { text: "x\n", truncated: false, chars_total: 2 } : { detail: "version not found" }),
      } as unknown as Response;
    });
    state.stepAnswer = { id: "s1", tool_calls: [{ ...EDIT, arguments: whole }] };
    show(cut, writeRow());
    head().click();
    flushSync();
    /* The chip says its texts are a part. */
    expect([...document.querySelectorAll(".chip-body .chip-note")].map((note) => note.textContent).join(" ")).toContain(
      "Shown in part: about",
    );
    [...document.querySelectorAll<HTMLButtonElement>(".chip-change button")].find((b) => b.textContent === "Show changes")!.click();
    flushSync();
    const body = document.querySelector<HTMLElement>("dialog.changes .changes-body")!;
    expect(body.dataset.fallback).toBeUndefined();
    await settle();
    expect(state.stepCalls).toEqual(["c1/s1"]);
    expect(body.dataset.fallback).toBe("edit");
    await vi.waitFor(() => expect(document.querySelectorAll("dialog.changes .diff-line")).toHaveLength(60));
    const added = [...document.querySelectorAll("dialog.changes ins.diff-line")];
    expect(added).toHaveLength(30);
    expect(added[29].textContent).toContain(`new line 30 ${"x".repeat(40)}`);
  });

  it("a long write shows its first part and its size; Show all fetches the step row and shows it whole", async () => {
    const content = "x".repeat(TOOL_PREVIEW_CHARS) + "THE-END";
    const whole = JSON.stringify({ path: "big.md", content });
    const call: ToolCall = {
      id: "c1",
      name: "write_file",
      arguments: whole.slice(0, TOOL_PREVIEW_CHARS),
      arguments_chars: [...whole].length,
    };
    show(call, writeRow({ tool_name: "write_file", tool_summary: "Rewrote big.md → version 4", change: change({ action: "written", path: "big.md" }) }));
    head().click();
    flushSync();
    expect(document.querySelector(".chip-path")?.textContent).toBe("big.md");
    expect(texts()[0]).not.toContain("THE-END");
    expect(document.querySelector(".chip-text + .chip-note")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Shown in part: about 2k characters in all. Show all",
    );
    state.stepAnswer = { id: "s1", tool_calls: [{ ...call, arguments: whole, arguments_chars: undefined }] };
    [...document.querySelectorAll<HTMLButtonElement>(".chip-body button")].find((b) => b.textContent === "Show all")!.click();
    await settle();
    expect(state.stepCalls).toEqual(["c1/s1"]);
    expect(texts()[0]).toBe(content);
    expect(buttons()).not.toContain("Show all");
  });

  it("a write within the preview needs no Show all; a failed fetch says so", async () => {
    const small: ToolCall = { id: "c1", name: "append_file", arguments: JSON.stringify({ path: "log.md", text: "one more line" }) };
    show(small, writeRow({ tool_name: "append_file", tool_summary: "Extended log.md → version 7", change: change({ action: "appended", path: "log.md", number: 7 }) }));
    head().click();
    flushSync();
    expect(texts()[0]).toBe("one more line");
    expect(buttons()).not.toContain("Show all");
    unmount(component!);
    document.body.innerHTML = "";
    const cut: ToolCall = { id: "c1", name: "write_file", arguments: '{"path":"a.md","content":"abc', arguments_chars: 9000 };
    show(cut, writeRow({ tool_name: "write_file" }));
    head().click();
    flushSync();
    state.stepAnswer = new Error("offline");
    [...document.querySelectorAll<HTMLButtonElement>(".chip-body button")].find((b) => b.textContent === "Show all")!.click();
    await settle();
    expect(texts()[0]).toBe("abc");
    expect([...document.querySelectorAll(".chip-note")].map((n) => n.textContent)).toContain("Couldn't load the whole call.");
  });

  it("a deferred call reads muted and says it runs next step, once, never as a failure", () => {
    const DEFERRED = "Not run: this step changed files; call it again in the next step, so it sees the changes.";
    show(CALL, toolRow({ tool_status: "deferred", tool_summary: "Not run yet: runs in the next step", content: DEFERRED }));
    const chip = document.querySelector(".tool-chip")!;
    expect(chip.classList.contains("deferred")).toBe(true);
    expect(chip.classList.contains("error")).toBe(false);
    expect(head().textContent?.replace(/\s+/g, " ").trim()).toBe("▸ Not run yet: runs in the next step");
    /* A summary that doesn't say it gets the note beside it. */
    unmount(component!);
    document.body.innerHTML = "";
    show(CALL, toolRow({ tool_status: "deferred", tool_summary: "Read notes/a.md", content: DEFERRED }));
    expect(head().textContent?.replace(/\s+/g, " ").trim()).toBe("▸ Read notes/a.md Not run yet: runs in the next step");
  });

  it("no style attribute anywhere in the component", async () => {
    const source = (await import("./ToolChip.svelte?raw")).default;
    expect(source).not.toMatch(/\sstyle=/);
    const dialog = (await import("./ChangesDialog.svelte?raw")).default;
    expect(dialog).not.toMatch(/\sstyle=/);
  });
});

/* ---- messages to other chats ------------------------------------------------ */

describe("ToolChip: a message sent to another chat", () => {
  const SEND: ToolCall = {
    id: "c1",
    name: "send_message",
    arguments: '{"to":"#3","text":"The plan is in notes/plan.md.\\n<b>not bold</b>"}',
  };

  function sent(overrides: Partial<MailPiece> = {}): MailPiece {
    return {
      id: "m1",
      number: 12,
      kind: "note",
      state: "queued",
      hold: null,
      from: { id: "c2", number: 2, title: "Planner" },
      to: { id: "c3", number: 3, title: "Researcher" },
      request_number: null,
      text: "The plan is in notes/plan.md.",
      text_chars: 29,
      created_at: "2026-09-29T10:00:00Z",
      ...overrides,
    };
  }

  function sendRow(piece: MailPiece | null, overrides: Partial<Message> = {}): Message {
    return toolRow({
      tool_name: "send_message",
      tool_summary: "Note 12 to #3 “Researcher”: sent when this reply finishes.",
      content: "Note 12 to #3 “Researcher”: sent when this reply finishes. Researcher will see it the next time it runs.",
      content_chars: 103,
      sent: piece,
      ...overrides,
    });
  }

  function showSend(
    call: ToolCall | null,
    result: Message | null,
    extra: { chats?: MentionChat[] | null; onnavigate?: (route: unknown) => void } = {},
  ): void {
    component = mount(ToolChip, {
      target: document.body,
      props: { conversationId: "c2", call, result, projectId: "p1", stepId: "s1", ...extra },
    });
    flushSync();
  }

  function summary(): string {
    return head().querySelector("bdi")?.textContent ?? "";
  }

  it("reads Sent to the chat's title, then where the message stands", () => {
    showSend(SEND, sendRow(sent()));
    expect(summary()).toBe("Sent to Researcher · waiting");
    const cases: Array<[Partial<MailPiece>, string]> = [
      [{ state: "pending" }, "Sent to Researcher · sent when this reply finishes"],
      [{ state: "delivered" }, "Sent to Researcher · waiting"],
      [{ state: "read" }, "Sent to Researcher · read"],
      [{ state: "dismissed" }, "Sent to Researcher · not delivered (you chose Don't send)"],
      [{ state: "withdrawn", reason: "recipient_deleted" }, "Sent to Researcher · not delivered (chat deleted)"],
      [{ state: "withdrawn", to: { id: null, number: 3, title: "Researcher" } }, "Sent to Researcher · not delivered (chat deleted)"],
      [{ state: "withdrawn", reason: "undo" }, "Sent to Researcher · withdrawn"],
    ];
    for (const [overrides, text] of cases) {
      unmount(component!);
      showSend(SEND, sendRow(sent(overrides)));
      expect(summary(), JSON.stringify(overrides)).toBe(text);
    }
  });

  it("a note that asked for an answer says it went as a note", () => {
    const asked: ToolCall = { ...SEND, arguments: '{"to":"#3","text":"Which file?","wants_reply":true}' };
    showSend(asked, sendRow(sent({ asked: true })));
    expect(summary()).toBe("Sent to Researcher (asked for an answer before answers existed, so it can't be answered; ask again for one) · waiting");
    head().click();
    flushSync();
    expect(document.querySelector(".chip-body")?.textContent).toContain(
      "It asked for an answer before answers existed, so it went as a note and can't be answered. Ask again to get an answer.",
    );
  });

  it("a question reads Asked the chat, with where its answer is, and never says it went as a note", () => {
    const asking: ToolCall = { ...SEND, arguments: '{"to":"#3","text":"Which file?","wants_reply":true}' };
    showSend(asking, sendRow(sent({ kind: "request" })));
    expect(summary()).toBe("Asked Researcher · waiting to be answered");
    head().click();
    flushSync();
    expect(document.querySelector(".chip-body")?.textContent).not.toContain("before answers existed");
    expect(document.querySelector(".chip-body .chip-path")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "To Researcher · Open",
    );
    for (const [state, text] of [
      ["delivered", "Asked Researcher · being answered"],
      ["answered", "Asked Researcher · answered"],
      ["dismissed", "Asked Researcher · not answered (you dismissed it there)"],
    ] as const) {
      unmount(component!);
      showSend(asking, sendRow(sent({ kind: "request", state })));
      expect(summary()).toBe(text);
    }
  });

  it("the number beside a title two chats share", () => {
    showSend(SEND, sendRow(sent()), {
      chats: [
        { id: "c3", project_number: 3, title: "Researcher" },
        { id: "c5", project_number: 5, title: "Researcher" },
      ],
    });
    expect(summary()).toBe("Sent to Researcher #3 · waiting");
  });

  it("opens to whom, a link to that chat, and the message as plain text; then the result", () => {
    const onnavigate = vi.fn();
    showSend(SEND, sendRow(sent()), { onnavigate });
    head().click();
    flushSync();
    const to = document.querySelector(".chip-body .chip-path")!;
    expect(to.textContent?.replace(/\s+/g, " ").trim()).toBe("To Researcher · Open");
    const link = to.querySelector<HTMLAnchorElement>("a")!;
    expect(link.getAttribute("href")).toBe("/c/c3");
    expect(link.getAttribute("aria-label")).toBe("Open Researcher");
    link.click();
    expect(onnavigate).toHaveBeenCalledWith({ kind: "chat", id: "c3" });
    const labels = [...document.querySelectorAll(".chip-label")].map((node) => node.textContent);
    expect(labels).toEqual(["Message", "Result"]);
    expect(texts()[0]).toBe("The plan is in notes/plan.md.\n<b>not bold</b>");
    expect(document.querySelector(".chip-body b")).toBeNull();
    expect(texts()[1]).toContain("Researcher will see it the next time it runs.");
    /* Never the call's JSON. */
    expect(document.querySelector(".chip-body")?.textContent).not.toContain('"to"');
  });

  it("a chat deleted since is named, unlinked", () => {
    showSend(SEND, sendRow(sent({ state: "read", to: { id: null, number: 3, title: "Researcher" } })));
    head().click();
    flushSync();
    const to = document.querySelector(".chip-body .chip-path")!;
    expect(to.textContent?.replace(/\s+/g, " ").trim()).toBe("To Researcher (deleted)");
    expect(to.querySelector("a")).toBeNull();
  });

  it("a message the detail clipped shows its first part, and Show all fetches the call whole", async () => {
    const whole = JSON.stringify({ to: "#3", text: "x".repeat(3000) });
    const clipped: ToolCall = { ...SEND, arguments: whole.slice(0, TOOL_PREVIEW_CHARS), arguments_chars: whole.length };
    state.stepAnswer = { id: "s1", tool_calls: [{ ...SEND, arguments: whole }] };
    showSend(clipped, sendRow(sent()));
    head().click();
    flushSync();
    expect(texts()[0].length).toBeLessThan(TOOL_PREVIEW_CHARS);
    const button = [...document.querySelectorAll("button")].find((node) => node.textContent === "Show all")!;
    button.click();
    await settle();
    await vi.waitFor(() => expect(texts()[0]).toBe("x".repeat(3000)));
    expect(state.stepCalls).toEqual(["c2/s1"]);
  });

  it("a send that failed reads the server's summary, and names what the model wrote", () => {
    const failed = sendRow(null, {
      tool_status: "error",
      tool_summary: "No chat is called “Reserch”",
      content: "No chat is called “Reserch”. Chats here: #3 “Researcher”.",
    });
    showSend({ ...SEND, arguments: '{"to":"Reserch","text":"hi"}' }, failed);
    expect(summary()).toBe("No chat is called “Reserch”");
    expect(document.querySelector(".tool-chip")?.classList.contains("error")).toBe(true);
    head().click();
    flushSync();
    expect(document.querySelector(".chip-body .chip-path")?.textContent?.trim()).toBe("To Reserch");
    expect(document.querySelector(".chip-body")?.textContent).not.toContain("went as a note");
  });

  it("a row whose call wasn't stored still says whom it went to", () => {
    showSend(null, sendRow(sent({ state: "read" })));
    expect(summary()).toBe("Sent to Researcher · read");
    head().click();
    flushSync();
    expect(document.querySelector(".chip-body .chip-path")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "To Researcher · Open",
    );
    expect([...document.querySelectorAll(".chip-label")].map((node) => node.textContent)).toEqual(["Result"]);
  });

  it("an older server's row, with nothing sent on it, keeps its summary", () => {
    showSend(SEND, sendRow(null));
    expect(summary()).toBe("Note 12 to #3 “Researcher”: sent when this reply finishes.");
  });

  it("list_chats: its summary, and no empty arguments to show", () => {
    const list: ToolCall = { id: "c1", name: "list_chats", arguments: "{}" };
    showSend(
      list,
      toolRow({
        tool_name: "list_chats",
        tool_summary: "Listed 3 chats",
        content: "#2 “Planner” (this chat) · tools: yes · can send messages: yes",
      }),
    );
    expect(summary()).toBe("Listed 3 chats");
    head().click();
    flushSync();
    expect([...document.querySelectorAll(".chip-label")].map((node) => node.textContent)).toEqual(["Result"]);
    expect(texts()).toEqual(["#2 “Planner” (this chat) · tools: yes · can send messages: yes"]);
  });
});
