/* The system-prompt viewer: the pinned prompt, read-only, in the
 * shared Dialog — titled by the prompt's name, the exact snapshot in a
 * <pre> (plain text, never markdown), closed through the shell. A project
 * chat's viewer adds a Tools section under the prompt: the definitions the
 * next request carries, as text, or what it means that there are none.
 * jsdom has no showModal, so the shell's `open`-attribute fallback renders
 * it. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { ToolDefinition } from "./api";
import SystemPromptViewer, { systemPromptLabel } from "./SystemPromptViewer.svelte";
import source from "./SystemPromptViewer.svelte?raw";

const BODY = "You are **terse**.\n\n  Keep indentation.";

/* Two of the definitions as the server sends them: sorted keys, one long
 * description line each, and markup-looking text that must stay text. */
const TOOLS: ToolDefinition[] = [
  {
    function: {
      description:
        "List the files and folders in this chat's project, the files the user keeps with it. Paths start at the project root, like notes/plan.md; folders end with /.",
      name: "list_files",
      parameters: {
        additionalProperties: false,
        properties: { path: { description: "A folder to list, like notes/.", type: "string" } },
        type: "object",
      },
    },
    type: "function",
  },
  {
    function: {
      description: "Read lines from a text file in this project. <b>not bold</b>",
      name: "read_file",
      parameters: {
        additionalProperties: false,
        properties: { path: { description: "The file's path.", type: "string" } },
        required: ["path"],
        type: "object",
      },
    },
    type: "function",
  },
];
const TOLD =
  "What it is told about the file tools, exactly as sent (spaced out here for reading). The model's own software may add instructions of its own.";
const NO_USAGE = "it can't change them (the server it runs on doesn't report reply length; an admin can turn that on).";
const tool = (name: string): ToolDefinition => ({
  function: {
    description: `The ${name} tool.`,
    name,
    parameters: { additionalProperties: false, properties: { path: { type: "string" } }, required: ["path"], type: "object" },
  },
  type: "function",
});
const WRITES = ["write_file", "edit_file", "append_file"].map(tool);
const NO_TOOLS =
  "None. This chat's model isn't set up for tool calls, so it can't read the project's files on its own — attach them instead.";

let component: Record<string, unknown> | null = null;
let onclose = vi.fn();

function dialog(): HTMLDialogElement {
  const el = document.querySelector<HTMLDialogElement>("dialog.system-prompt");
  if (el === null) throw new Error("no dialog");
  return el;
}

function open(
  name: string | null,
  body: string | null = BODY,
  extra: { tools?: ToolDefinition[] | null; project?: boolean; hadTools?: boolean; encrypted?: boolean } = {},
): void {
  component = mount(SystemPromptViewer, {
    target: document.body,
    props: { name, body, onclose, ...extra },
  });
  flushSync();
}

function reopen(...args: Parameters<typeof open>): void {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
  open(...args);
}

function title(): string | null | undefined {
  return document.getElementById("system-prompt-title")?.textContent;
}

function squash(text: string | null | undefined): string {
  return (text ?? "").replace(/\s+/g, " ").trim();
}

beforeEach(() => {
  document.body.innerHTML = "";
  onclose = vi.fn();
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("SystemPromptViewer", () => {
  it("titles by the prompt's name and shows the exact snapshot as text in a <pre>", () => {
    open("Terse");
    expect(dialog().hasAttribute("open")).toBe(true);
    expect(dialog().getAttribute("aria-labelledby")).toBe("system-prompt-title");
    expect(document.getElementById("system-prompt-title")?.textContent).toBe(
      "System prompt — Terse",
    );
    const pre = dialog().querySelector("pre.body");
    expect(pre?.textContent).toBe(BODY);
    /* Not markdown: the asterisks stay literal, nothing became <strong>. */
    expect(pre?.querySelector("strong")).toBeNull();
    expect(location.pathname).toBe("/");
  });

  it("an unnamed prompt reads System prompt — for null and for an empty name", () => {
    open(null);
    expect(document.getElementById("system-prompt-title")?.textContent).toBe("System prompt");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    open("");
    expect(document.getElementById("system-prompt-title")?.textContent).toBe("System prompt");
  });

  it("Close reports once through the shell", () => {
    open("Terse");
    (dialog().querySelector('button[aria-label="Close"]') as HTMLButtonElement).click();
    flushSync();
    expect(dialog().hasAttribute("open")).toBe(false);
    expect(onclose).toHaveBeenCalledTimes(1);
  });

  it("a Simple chat's viewer is the prompt alone: no headings, no Tools section (control)", () => {
    open("Terse");
    expect(dialog().querySelectorAll("h3")).toHaveLength(0);
    expect(dialog().querySelector("pre.tools")).toBeNull();
    expect(dialog().textContent).not.toContain("Tools");
  });
});

describe("the tools in a project chat's viewer", () => {
  it("the label names the tools in a project chat, with the prompt's name or without one", () => {
    expect(systemPromptLabel("Garden helper", true)).toBe("System prompt — Garden helper, and tools");
    expect(systemPromptLabel(null, true)).toBe("System prompt and tools");
    expect(systemPromptLabel("", true)).toBe("System prompt and tools");
    /* Otherwise today's label, which is also the default. */
    expect(systemPromptLabel("Garden helper")).toBe("System prompt — Garden helper");
    expect(systemPromptLabel("Garden helper", false)).toBe("System prompt — Garden helper");
    expect(systemPromptLabel(null)).toBe("System prompt");
    open("Garden helper", BODY, { tools: TOOLS, project: true });
    expect(title()).toBe("System prompt — Garden helper, and tools");
  });

  it("the prompt stays byte-for-byte under its heading, then Tools: the definitions exactly as sent, spaced out, as text", () => {
    open("Terse", BODY, { tools: TOOLS, project: true });
    const headings = [...dialog().querySelectorAll("h3")].map((h) => h.textContent);
    expect(headings).toEqual(["This chat's prompt", "Tools"]);
    expect(dialog().querySelector("pre.body")?.textContent).toBe(BODY);
    /* Read tools only: the server doesn't report reply length, so it can't change files. */
    expect(squash(dialog().querySelector(".intro")?.textContent)).toBe(
      `This chat's model reads the project's files; ${NO_USAGE} ${TOLD}`,
    );
    const pre = dialog().querySelector("pre.tools")!;
    expect(pre.textContent).toBe(JSON.stringify(TOOLS, null, 2));
    /* Parsed back, it is the array itself — nothing added, nothing dropped. */
    expect(JSON.parse(pre.textContent ?? "")).toEqual(TOOLS);
    /* Text, never rendered: the tag in a description stays literal. */
    expect(pre.querySelector("b")).toBeNull();
    expect(pre.textContent).toContain("<b>not bold</b>");
    expect(dialog().textContent).not.toContain("None.");
  });

  it("with view_file among the tools, the intro says the model sees pictures of the files, naming the tool", () => {
    const VIEW: ToolDefinition = {
      function: {
        description: "Look at an image or at pages of a PDF in this project.",
        name: "view_file",
        parameters: { additionalProperties: false, properties: { path: { type: "string" } }, required: ["path"], type: "object" },
      },
      type: "function",
    };
    open("Terse", BODY, { tools: [...TOOLS, VIEW], project: true });
    const intro = dialog().querySelector(".intro")!;
    expect(squash(intro.textContent)).toBe(
      `This chat's model reads the project's files and sees pictures of them (view_file); ${NO_USAGE} ${TOLD}`,
    );
    expect(intro.querySelector("code")?.textContent).toBe("view_file");
    expect(JSON.parse(dialog().querySelector("pre.tools")?.textContent ?? "")).toEqual([...TOOLS, VIEW]);
    /* Without it the sentence says nothing of pictures. */
    reopen("Terse", BODY, { tools: TOOLS, project: true });
    expect(squash(dialog().querySelector(".intro")?.textContent)).toBe(`This chat's model reads the project's files; ${NO_USAGE} ${TOLD}`);
    expect(dialog().textContent).not.toContain("pictures");
    /* With the write tools too: reads and changes, and sees pictures. */
    reopen("Terse", BODY, { tools: [...TOOLS, VIEW, ...WRITES], project: true });
    expect(squash(dialog().querySelector(".intro")?.textContent)).toBe(
      `This chat's model reads and changes the project's files, and sees pictures of them (view_file). ${TOLD}`,
    );
  });

  it("with the write tools among them, the intro says the model reads and changes the files, and nothing about reply length", () => {
    open("Terse", BODY, { tools: [...TOOLS, ...WRITES], project: true });
    expect(squash(dialog().querySelector(".intro")?.textContent)).toBe(`This chat's model reads and changes the project's files. ${TOLD}`);
    expect(dialog().textContent).not.toContain("reply length");
    /* One write tool is enough to say so (the offer is all three or none). */
    reopen("Terse", BODY, { tools: [...TOOLS, tool("edit_file")], project: true });
    expect(squash(dialog().querySelector(".intro")?.textContent)).toMatch(/^This chat's model reads and changes the project's files\. /);
  });

  it("a project chat without its own prompt says so, and still shows its tools", () => {
    open(null, null, { tools: TOOLS, project: true });
    expect(title()).toBe("System prompt and tools");
    expect(dialog().querySelector("pre.body")).toBeNull();
    expect(squash(dialog().querySelector(".none")?.textContent)).toBe(
      "This chat sends no system prompt of its own.",
    );
    expect(dialog().querySelector("pre.tools")?.textContent).toBe(JSON.stringify(TOOLS, null, 2));
  });

  it("no tools: what that means, and that earlier reads go as text when the chat has made some", () => {
    open("Terse", BODY, { tools: null, project: true });
    expect(title()).toBe("System prompt — Terse, and tools");
    expect(dialog().querySelector("pre.body")?.textContent).toBe(BODY);
    expect(dialog().querySelector("pre.tools")).toBeNull();
    const none = () => [...dialog().querySelectorAll(".none")].map((node) => squash(node.textContent));
    expect(none()).toEqual([NO_TOOLS]);
    reopen("Terse", BODY, { tools: null, project: true, hadTools: true });
    expect(none()).toEqual([`${NO_TOOLS} Earlier file reads are sent to it as text.`]);
    /* An empty list is no tools too. */
    reopen(null, null, { tools: [], project: true });
    expect(none()).toEqual(["This chat sends no system prompt of its own.", NO_TOOLS]);
  });

  it("one scroll container holds both sections, each at its natural height and wrapping", () => {
    open("Terse", BODY, { tools: TOOLS, project: true });
    const content = dialog().querySelector(".content")!;
    expect(content.querySelector("pre.body")).not.toBeNull();
    expect(content.querySelector("pre.tools")).not.toBeNull();
    const styles = source.slice(source.indexOf("<style>"));
    const rule = (selector: string) => {
      const match = new RegExp(`\\n\\s*${selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")} \\{([^}]*)\\}`).exec(styles);
      expect(match, selector).not.toBeNull();
      return match![1];
    };
    /* Exactly one scroller, and it is the wrapper — not either <pre>, which
     * would split a phone's sheet into two half-height scroll areas. */
    expect(styles.match(/overflow(-y)?: auto/g)).toHaveLength(1);
    expect(rule(".content")).toMatch(/flex: 1;\s*min-height: 0;\s*overflow-y: auto;/);
    const pres = rule(".body,\n  .tools");
    expect(pres).not.toMatch(/overflow(-x|-y)?:|flex: 1/);
    expect(pres).toContain("white-space: pre-wrap;");
    expect(pres).toContain("overflow-wrap: anywhere;");
    /* No inline style anywhere (CSP style-src 'self'). */
    expect(dialog().querySelectorAll("[style]")).toHaveLength(0);
  });
});
