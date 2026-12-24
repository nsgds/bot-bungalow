/* NewChat's system-prompt picker, mounted against a scripted ./api and
 * an in-memory uid-scoped store: a preset fills the preview with its exact
 * text; editing forks it into a one-off custom marked "edited"; "save to my
 * prompts" POSTs the prompt BEFORE the conversation, which pins the
 * snapshot; None pins nothing. M3.5: a new chat starts at None — the M3
 * last-used memory is gone and a stored key is ignored and removed — and
 * the "Prompt text" block renders once a prompt is chosen. M3.5 phase B: the
 * picker lists live models only, the reasoning control re-seeds from the
 * picked option's default on every change, and the level chosen rides
 * `oncreated` explicitly. The list is refetched on mount and on
 * visibilitychange → visible, and a model's `live: null` (an inconclusive
 * probe) counts as shown on first sight but keeps the model's previous
 * shown/hidden state on a later refetch. On a project's page files are
 * attached for the picked model, and a switch to a model without vision
 * drops image chips, which stay in the project's files. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { Conversation, ModelOption, Prompt, SystemPromptSnapshot } from "./api";

const state = vi.hoisted(() => ({
  calls: [] as string[],
  createCalls: [] as Array<{ endpoint_id: string; model: string; system_prompt: unknown }>,
  /* The title argument of each conversations.create, in order. */
  createTitles: [] as Array<string | null>,
  promptCreateCalls: [] as Array<{ name: string; body: string }>,
  listFails: false,
  /* The next conversations.create rejects (a model disabled meanwhile). */
  createFailsOnce: false,
  store: new Map<string, string>(),
  /* What api.models resolves with, one list per call (the last one
   * repeats); empty = the refetch fails and the current list stands. */
  modelsResults: [] as ModelOption[][],
  modelsCalls: 0,
  /* The project_id argument of each conversations.create. */
  createProjects: [] as Array<string | null>,
  /* Each files.attach: project, file, version and target. */
  attachCalls: [] as Array<{ projectId: string; fileId: string; versionId: string; target: unknown }>,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  const preset: Prompt = {
    id: "p1",
    name: "Terse",
    body: "Be terse.\n  Keep indentation.",
    shared: true,
    updated_at: "2026-09-02T00:00:00Z",
  };
  const own: Prompt = {
    id: "u1",
    name: "Mine",
    body: "My own prompt.",
    shared: false,
    updated_at: "2026-09-02T00:00:00Z",
  };
  return {
    ...actual,
    api: {
      ...actual.api,
      models: async (): Promise<ModelOption[]> => {
        state.modelsCalls += 1;
        if (state.modelsResults.length === 0) throw new actual.ApiError(500, "boom");
        const index = Math.min(state.modelsCalls - 1, state.modelsResults.length - 1);
        return structuredClone(state.modelsResults[index]);
      },
      prompts: {
        ...actual.api.prompts,
        list: async () => {
          if (state.listFails) throw new actual.ApiError(500, "boom");
          return { presets: [preset], mine: [own] };
        },
        create: async (name: string, body: string): Promise<Prompt> => {
          state.calls.push("prompts.create");
          state.promptCreateCalls.push({ name, body });
          return { id: "u2", name, body, shared: false, updated_at: "2026-09-02T00:00:00Z" };
        },
      },
      files: {
        ...actual.api.files,
        list: async () => ({
          folder: { id: null, name: null, path: [] },
          project_entries: 3,
          entries: ["notes.md", "photo.png", "scan.png"].map((name) => ({
            id: `f-${name}`,
            kind: "file",
            name,
            parent_id: null,
            created_at: "",
            updated_at: "",
            size: 4,
            version_count: 1,
            latest: {
              id: `v-${name}`,
              number: 1,
              size: 4,
              action: "uploaded",
              restored_from: null,
              created_at: "",
              reader: name.endsWith(".png") ? "image" : "text",
              reader_note: null,
              format: null,
              text_encoding: null,
              text_chars: 4,
              pdf_pages: null,
              image_width: null,
              image_height: null,
              same_as_current: true,
              frees_bytes: 0,
            },
          })),
        }),
        attach: async (projectId: string, fileId: string, versionId: string, target: unknown) => {
          state.attachCalls.push({ projectId, fileId, versionId, target });
          const name = fileId.slice(2);
          return {
            id: `a-${name}`,
            kind: name.endsWith(".png") ? "image" : "text",
            filename: `pics/${name}`,
            mime: name.endsWith(".png") ? "image/png" : "text/plain",
            size: 4,
            source_id: null,
            page: null,
            token_estimate: name.endsWith(".png") ? 1024 : 1,
            context_length: 32768,
            project: { project_id: projectId, file_id: fileId, number: 1, latest: 1, newer: false },
          };
        },
      },
      conversations: {
        ...actual.api.conversations,
        create: async (
          endpoint_id: string,
          model: string,
          system_prompt: SystemPromptSnapshot | null = null,
          title: string | null = null,
          project_id: string | null = null,
        ): Promise<Conversation> => {
          state.calls.push("conversations.create");
          state.createCalls.push({ endpoint_id, model, system_prompt });
          state.createTitles.push(title);
          state.createProjects.push(project_id);
          if (state.createFailsOnce) {
            state.createFailsOnce = false;
            throw new actual.ApiError(422, "model disabled", { detail: "model disabled" });
          }
          return {
            id: "c1",
            endpoint_id,
            model,
            title: "New chat",
            system_prompt_name: system_prompt?.name ?? null,
            project_id,
            project_number: project_id === null ? null : 1,
            created_at: "2026-09-02T00:00:00Z",
            updated_at: "2026-09-02T00:00:00Z",
          };
        },
      },
    },
  };
});

vi.mock("./toggles", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./toggles")>();
  return {
    ...actual,
    loadToggles: () => ({ ...actual.DEFAULT_TOGGLES }),
    loadStoredToggles: async () => ({ ...actual.DEFAULT_TOGGLES }),
    saveToggles: () => {},
    readScopedItem: async (base: string) => state.store.get(base) ?? null,
    writeScopedItem: async (base: string, value: string | null) => {
      if (value === null) state.store.delete(base);
      else state.store.set(base, value);
    },
  };
});

import NewChat, { resetPickerMemory } from "./NewChat.svelte";
import { forgetUnsent } from "./unsentMemory";

const MODEL: ModelOption = {
  endpoint_id: "e1",
  endpoint_name: "E",
  model: "m1",
  display_name: "Model One",
  vision: false,
  live: true,
  reasoning: { shape: "none", levels: ["on"], default: "on" },
};
/* One model per shape, plus an enabled-but-down one. */
const DIAL: ModelOption = {
  ...MODEL,
  model: "dial",
  display_name: "Dial",
  reasoning: { shape: "dial", levels: ["low", "medium", "high"], default: "medium" },
};
const SWITCH: ModelOption = {
  ...MODEL,
  model: "sw",
  display_name: "Switch",
  reasoning: { shape: "switch", levels: ["off", "on"], default: "on" },
};
const DOWN: ModelOption = { ...SWITCH, model: "down", display_name: "Down", live: false };

let component: Record<string, unknown> | null = null;
let oncreated = vi.fn();

async function until(cond: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < 400; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

async function settle(): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, 25));
}

function promptSelect(): HTMLSelectElement {
  const select = document.querySelector<HTMLSelectElement>("#prompt-select");
  if (select === null) throw new Error("no prompt select");
  return select;
}

function preview(): HTMLTextAreaElement {
  const textarea = document.querySelector<HTMLTextAreaElement>("#prompt-text");
  if (textarea === null) throw new Error("no preview");
  return textarea;
}

/* The M3.5 conditional block: label + textarea, both or neither. */
function previewBlockRendered(): boolean {
  const head = document.querySelector(".preview-head") !== null;
  const textarea = document.querySelector("#prompt-text") !== null;
  if (head !== textarea) throw new Error("preview head and textarea out of step");
  return head;
}

function choose(value: string): void {
  const select = promptSelect();
  select.value = value;
  select.dispatchEvent(new Event("change", { bubbles: true }));
  flushSync();
}

function editPreview(text: string): void {
  const textarea = preview();
  textarea.value = text;
  textarea.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

function typeMessage(text: string): void {
  const textarea = document.querySelector<HTMLTextAreaElement>(".composer textarea");
  if (textarea === null) throw new Error("no composer textarea");
  textarea.value = text;
  textarea.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

function sendButton(): HTMLButtonElement {
  const button = document.querySelector<HTMLButtonElement>("button.send");
  if (button === null) throw new Error("no send button");
  return button;
}

function badge(): string | null {
  return document.querySelector(".badge")?.textContent?.trim() ?? null;
}

function modelSelect(): HTMLSelectElement {
  const select = document.querySelector<HTMLSelectElement>("#model-select");
  if (select === null) throw new Error("no model select");
  return select;
}

function switchModel(key: string): void {
  const select = modelSelect();
  select.value = key;
  select.dispatchEvent(new Event("change", { bubbles: true }));
  flushSync();
}

function effortSelect(): HTMLSelectElement | null {
  return document.querySelector<HTMLSelectElement>('select[aria-label="Reasoning effort"]');
}

function reasoningCheckbox(): HTMLInputElement | null {
  for (const input of document.querySelectorAll<HTMLInputElement>('.toggles input[type="checkbox"]')) {
    if (input.closest("label")?.textContent?.trim() === "Reasoning") return input;
  }
  return null;
}

function setEffort(level: string): void {
  const select = effortSelect();
  if (select === null) throw new Error("no effort select");
  select.value = level;
  select.dispatchEvent(new Event("change", { bubbles: true }));
  flushSync();
}

/* Mount with the given models and wait for the preselect to unlock the
 * composer (the stored-model restore is async). */
async function mountWithModels(models: ModelOption[]): Promise<void> {
  component = mount(NewChat, {
    target: document.body,
    props: { models, isAdmin: false, oncreated },
  });
  await until(() => document.querySelector("button.send") !== null, "the composer");
  await until(
    () => !(document.querySelector<HTMLTextAreaElement>(".composer textarea")?.disabled ?? true),
    "the first live model to preselect",
  );
  await settle();
}

/* Mount and wait for the library to be listed and the composer to unlock. */
async function mountNewChat(): Promise<void> {
  component = mount(NewChat, {
    target: document.body,
    props: { models: [MODEL], isAdmin: false, oncreated },
  });
  await until(
    () => document.querySelector('#prompt-select option[value="preset:p1"]') !== null,
    "the presets group",
  );
  await until(() => document.querySelector("button.send") !== null, "the composer");
  await settle();
}

beforeEach(() => {
  resetPickerMemory();
  document.body.innerHTML = "";
  state.calls = [];
  state.createCalls = [];
  state.createTitles = [];
  state.promptCreateCalls = [];
  state.listFails = false;
  state.createFailsOnce = false;
  state.store.clear();
  state.modelsResults = [];
  state.modelsCalls = 0;
  state.createProjects = [];
  state.attachCalls = [];
  oncreated = vi.fn();
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("NewChat prompt picker", () => {
  it("lists None / Presets / My prompts / Write custom…, and a preset fills the preview exactly", async () => {
    await mountNewChat();
    const groups = Array.from(promptSelect().querySelectorAll("optgroup")).map((g) => g.label);
    expect(groups).toEqual(["Presets", "My prompts"]);
    const options = Array.from(promptSelect().options).map((o) => o.value);
    expect(options).toEqual(["", "preset:p1", "mine:u1", "custom"]);
    expect(promptSelect().value).toBe("");
    expect(previewBlockRendered()).toBe(false);

    choose("preset:p1");
    expect(preview().value).toBe("Be terse.\n  Keep indentation.");
    expect(badge()).toBeNull();
    choose("mine:u1");
    expect(preview().value).toBe("My own prompt.");
  });

  it("editing a preset's text forks it into a one-off custom marked edited; re-selecting restores", async () => {
    await mountNewChat();
    choose("preset:p1");
    editPreview("Be terse.\n  Keep indentation.\nAnd kind.");
    expect(promptSelect().value).toBe("custom");
    expect(badge()).toBe("edited — from Terse");
    /* The save controls appear for a custom; the default name says edited. */
    const name = document.querySelector<HTMLInputElement>('input[aria-label="Prompt name"]');
    expect(name?.placeholder).toBe("Terse (edited)");

    typeMessage("hello");
    sendButton().click();
    /* The handover runs after the create resolves and the memory is written. */
    await until(() => oncreated.mock.calls.length === 1, "the handover");
    expect(state.createCalls[0]).toEqual({
      endpoint_id: "e1",
      model: "m1",
      system_prompt: { name: "Terse (edited)", body: "Be terse.\n  Keep indentation.\nAnd kind." },
    });
    /* Not saved: no prompt POST; and not remembered either. */
    expect(state.promptCreateCalls).toHaveLength(0);
    expect(state.store.has("bungalow.lastPrompt")).toBe(false);
    expect(oncreated).toHaveBeenCalledTimes(1);
    expect(oncreated.mock.calls[0][1]).toBe("hello");
  });

  it("a typed title goes to the create trimmed; a blank one leaves it to the first message", async () => {
    await mountNewChat();
    const field = document.querySelector<HTMLInputElement>("#title-input");
    expect(field?.maxLength).toBe(60);
    field!.value = "  Soup ideas  ";
    field!.dispatchEvent(new Event("input", { bubbles: true }));
    typeMessage("hello");
    sendButton().click();
    await until(() => oncreated.mock.calls.length === 1, "the handover");
    expect(state.createTitles).toEqual(["Soup ideas"]);

    if (component !== null) unmount(component);
    component = null;
    document.body.innerHTML = "";
    state.createTitles = [];
    await mountNewChat();
    const blank = document.querySelector<HTMLInputElement>("#title-input");
    blank!.value = "   ";
    blank!.dispatchEvent(new Event("input", { bubbles: true }));
    typeMessage("hello");
    sendButton().click();
    await until(() => state.createTitles.length === 1, "the second create");
    expect(state.createTitles).toEqual([null]);
  });

  it("the typed title survives leaving the page, like the draft, and clears once created", async () => {
    state.store.set("bungalow.newChatTitle", "Kept from before");
    await mountNewChat();
    const field = () => document.querySelector<HTMLInputElement>("#title-input")!;
    await until(() => field().value === "Kept from before", "the restored title");
    field().value = "Soup ideas";
    field().dispatchEvent(new Event("input", { bubbles: true }));
    await until(() => state.store.get("bungalow.newChatTitle") === "Soup ideas", "the stored title");
    field().value = "   ";
    field().dispatchEvent(new Event("input", { bubbles: true }));
    await until(() => !state.store.has("bungalow.newChatTitle"), "a blank title stored as nothing");
    field().value = "Soup ideas";
    field().dispatchEvent(new Event("input", { bubbles: true }));
    typeMessage("hello");
    sendButton().click();
    await until(() => oncreated.mock.calls.length === 1, "the handover");
    await new Promise((resolve) => setTimeout(resolve, 400)); // past the write debounce
    expect(state.store.has("bungalow.newChatTitle")).toBe(false);
    expect(state.createTitles).toEqual(["Soup ideas"]);
  });

  it("a send that is refused keeps the typed message and title at once, before the debounce", async () => {
    state.createFailsOnce = true;
    await mountNewChat();
    const field = () => document.querySelector<HTMLInputElement>("#title-input")!;
    await until(() => field() !== null, "the title field");
    field().value = "Kept";
    field().dispatchEvent(new Event("input", { bubbles: true }));
    typeMessage("typed just now");
    sendButton().click();
    await until(() => state.createTitles.length === 1, "the refused create");
    expect(state.store.get("bungalow.newChatDraft")).toBe("typed just now");
    expect(state.store.get("bungalow.newChatTitle")).toBe("Kept");
  });

  it("re-selecting the preset after an edit restores its text and clears the mark", async () => {
    await mountNewChat();
    choose("preset:p1");
    editPreview("changed");
    expect(badge()).toBe("edited — from Terse");
    choose("preset:p1");
    expect(preview().value).toBe("Be terse.\n  Keep indentation.");
    expect(badge()).toBeNull();
    expect(promptSelect().value).toBe("preset:p1");
  });

  it("save to my prompts: POSTs the prompt first, then creates the conversation with the snapshot", async () => {
    await mountNewChat();
    choose("custom");
    expect(badge()).toBe("custom");
    editPreview("Answer in haiku.");
    const save = document.querySelector<HTMLInputElement>(".save input");
    if (save === null) throw new Error("no save checkbox");
    save.click();
    flushSync();
    const name = document.querySelector<HTMLInputElement>('input[aria-label="Prompt name"]');
    if (name === null) throw new Error("no name field");
    name.value = "  Haiku  ";
    name.dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
    typeMessage("hello");
    sendButton().click();
    await until(() => oncreated.mock.calls.length === 1, "the handover");
    expect(state.calls).toEqual(["prompts.create", "conversations.create"]);
    expect(state.promptCreateCalls[0]).toEqual({ name: "Haiku", body: "Answer in haiku." });
    expect(state.createCalls[0].system_prompt).toEqual({ name: "Haiku", body: "Answer in haiku." });
    /* The saved row is in the library, not in a last-used memory. */
    expect(state.store.has("bungalow.lastPrompt")).toBe(false);
  });

  it("prompt saved but conversation refused: the retry pins the saved row and POSTs no second copy", async () => {
    state.createFailsOnce = true;
    await mountNewChat();
    choose("custom");
    editPreview("Answer in haiku.");
    (document.querySelector<HTMLInputElement>(".save input") as HTMLInputElement).click();
    flushSync();
    const name = document.querySelector<HTMLInputElement>('input[aria-label="Prompt name"]');
    if (name === null) throw new Error("no name field");
    name.value = "Haiku";
    name.dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
    typeMessage("hello");
    sendButton().click();
    await until(() => document.querySelector(".notice") !== null, "the refusal");
    expect(document.querySelector(".notice")?.textContent).toContain("Could not start the conversation");
    expect(state.calls).toEqual(["prompts.create", "conversations.create"]);
    expect(oncreated).not.toHaveBeenCalled();
    /* The picker moved onto the saved row: listed under My prompts, selected,
     * the exact text still previewed, the save controls gone. */
    expect(promptSelect().value).toBe("mine:u2");
    expect(
      Array.from(promptSelect().querySelectorAll('optgroup[label="My prompts"] option')).map(
        (o) => o.textContent,
      ),
    ).toEqual(["Haiku", "Mine"]);
    expect(preview().value).toBe("Answer in haiku.");
    expect(document.querySelector(".save input")).toBeNull();

    sendButton().click();
    await until(() => oncreated.mock.calls.length === 1, "the handover on retry");
    expect(state.calls).toEqual(["prompts.create", "conversations.create", "conversations.create"]);
    expect(state.promptCreateCalls).toHaveLength(1);
    expect(state.createCalls[1].system_prompt).toEqual({ name: "Haiku", body: "Answer in haiku." });
    expect(state.store.has("bungalow.lastPrompt")).toBe(false);
  });

  it("save to my prompts without a name blocks the send, with no request made", async () => {
    await mountNewChat();
    choose("custom");
    editPreview("Answer in haiku.");
    (document.querySelector<HTMLInputElement>(".save input") as HTMLInputElement).click();
    flushSync();
    typeMessage("hello");
    sendButton().click();
    await until(() => document.querySelector(".notice") !== null, "the refusal");
    expect(document.querySelector(".notice")?.textContent).toContain("Name the prompt");
    expect(state.calls).toEqual([]);
    expect(oncreated).not.toHaveBeenCalled();
  });

  it("None pins nothing (control): create is called with a null snapshot", async () => {
    await mountNewChat();
    typeMessage("hello");
    sendButton().click();
    await until(() => oncreated.mock.calls.length === 1, "the handover");
    expect(state.createCalls[0].system_prompt).toBeNull();
    expect(state.store.has("bungalow.lastPrompt")).toBe(false);
  });

  /* A pinned prompt is a heavier inheritance than the model, so it does
   * not carry into the next chat. */
  it("a library choice is not carried into the next chat: the next mount starts at None", async () => {
    await mountNewChat();
    choose("preset:p1");
    typeMessage("hello");
    sendButton().click();
    await until(() => oncreated.mock.calls.length === 1, "the handover");
    expect(state.createCalls[0].system_prompt).toEqual({
      name: "Terse",
      body: "Be terse.\n  Keep indentation.",
    });
    expect(state.store.has("bungalow.lastPrompt")).toBe(false);
    /* The model memory stays. */
    expect(state.store.get("bungalow.lastModel")).toBe("e1::m1");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    await mountNewChat();
    expect(promptSelect().value).toBe("");
    expect(previewBlockRendered()).toBe(false);
  });

  it("a stored M3 last-prompt key naming a live row is ignored and removed", async () => {
    state.store.set("bungalow.lastPrompt", JSON.stringify({ kind: "preset", id: "p1" }));
    await mountNewChat();
    expect(promptSelect().value).toBe("");
    expect(previewBlockRendered()).toBe(false);
    expect(state.store.has("bungalow.lastPrompt")).toBe(false);
    /* The picker still works from None. */
    choose("preset:p1");
    expect(preview().value).toBe("Be terse.\n  Keep indentation.");
  });

  it("a stored M3 custom (full text) is neither shown nor kept", async () => {
    state.store.set(
      "bungalow.lastPrompt",
      JSON.stringify({ kind: "custom", name: "Old", body: "leftover custom text" }),
    );
    await mountNewChat();
    expect(promptSelect().value).toBe("");
    expect(previewBlockRendered()).toBe(false);
    expect(document.body.textContent).not.toContain("leftover custom text");
    expect(state.store.has("bungalow.lastPrompt")).toBe(false);
    /* A fresh custom starts empty. */
    choose("custom");
    expect(preview().value).toBe("");
  });

  /* Under None an empty "Prompt text" box implied a prompt was
   * in play. */
  it("the Prompt text block appears once a prompt is chosen and goes with None", async () => {
    await mountNewChat();
    expect(previewBlockRendered()).toBe(false);
    choose("preset:p1");
    expect(previewBlockRendered()).toBe(true);
    expect(document.querySelector(".preview-head label")?.textContent).toBe("Prompt text");
    expect(preview().value).toBe("Be terse.\n  Keep indentation.");
    choose("");
    expect(previewBlockRendered()).toBe(false);
    expect(document.querySelector(".save-row")).toBeNull();
    choose("custom");
    expect(previewBlockRendered()).toBe(true);
    expect(badge()).toBe("custom");
    expect(document.querySelector(".save-row")).not.toBeNull();
    /* Text typed under custom survives a peek at a library row and back. */
    editPreview("Answer in haiku.");
    choose("mine:u1");
    expect(preview().value).toBe("My own prompt.");
    choose("custom");
    expect(preview().value).toBe("Answer in haiku.");
  });

  it("the admin empty state links to the admin panel; a user's says ask your admin", async () => {
    const navigate = vi.fn();
    component = mount(NewChat, {
      target: document.body,
      props: { models: [], isAdmin: true, oncreated, navigate },
    });
    flushSync();
    const link = document.querySelector<HTMLAnchorElement>('.hint a[href="/admin"]');
    if (link === null) throw new Error("no admin link");
    expect(document.querySelector(".hint")?.textContent).toContain("open the admin panel");
    expect(document.body.textContent).not.toContain("README");
    const click = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    link.dispatchEvent(click);
    expect(click.defaultPrevented).toBe(true);
    expect(navigate).toHaveBeenCalledWith("/admin");
    /* A modified click is the browser's (a new tab through the SPA fallback). */
    const modified = new MouseEvent("click", { bubbles: true, cancelable: true, ctrlKey: true });
    document.body.addEventListener("click", (event) => event.preventDefault(), { once: true });
    link.dispatchEvent(modified);
    expect(navigate).toHaveBeenCalledTimes(1);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";

    component = mount(NewChat, {
      target: document.body,
      props: { models: [], isAdmin: false, oncreated },
    });
    flushSync();
    expect(document.querySelector(".hint a")).toBeNull();
    expect(document.querySelector(".hint")?.textContent).toContain("ask your admin");
  });

  it("a failed library list still offers None and Write custom", async () => {
    state.listFails = true;
    component = mount(NewChat, {
      target: document.body,
      props: { models: [MODEL], isAdmin: false, oncreated },
    });
    await until(() => document.querySelector("#prompt-select") !== null, "the select");
    await settle();
    const options = Array.from(promptSelect().options).map((o) => o.value);
    expect(options).toEqual(["", "custom"]);
    expect(previewBlockRendered()).toBe(false);
    choose("custom");
    editPreview("typed as a custom");
    expect(promptSelect().value).toBe("custom");
    expect(preview().value).toBe("typed as a custom");
  });
});

/* The reasoning control follows the picked model, and the
 * picker no longer offers what cannot be picked. */
describe("NewChat reasoning control and live-only picker", () => {
  it("hides enabled-but-down models from the picker", async () => {
    await mountWithModels([DIAL, SWITCH, DOWN]);
    expect(Array.from(modelSelect().options).map((o) => o.value)).toEqual(["e1::dial", "e1::sw"]);
    expect(document.body.textContent).not.toContain("Down");
    expect(document.body.textContent).not.toContain("unavailable");
    /* The first live one is preselected. */
    expect(modelSelect().value).toBe("e1::dial");
  });

  it("with every model down the picker is empty and says so; the composer stays locked", async () => {
    component = mount(NewChat, {
      target: document.body,
      props: { models: [DOWN], isAdmin: false, oncreated },
    });
    await until(() => document.querySelector("#model-select") !== null, "the picker");
    await settle();
    expect(modelSelect().options).toHaveLength(0);
    expect(document.body.textContent).toContain("All models are currently unavailable.");
    expect(document.querySelector<HTMLTextAreaElement>(".composer textarea")?.disabled).toBe(true);
    expect(effortSelect()).toBeNull();
    expect(reasoningCheckbox()).toBeNull();
  });

  it("re-seeds the level from the picked option's default on every picker change", async () => {
    await mountWithModels([DIAL, SWITCH]);
    /* The preselect seeded the dial at its default. */
    expect(effortSelect()?.value).toBe("medium");
    expect(reasoningCheckbox()).toBeNull();
    setEffort("high");
    expect(effortSelect()?.value).toBe("high");

    switchModel("e1::sw");
    await settle();
    expect(effortSelect()).toBeNull();
    /* The switch model's default is on. */
    expect(reasoningCheckbox()?.checked).toBe(true);
    reasoningCheckbox()!.click();
    flushSync();
    expect(reasoningCheckbox()?.checked).toBe(false);

    /* Back to the dial: its default again, not the "high" chosen before. */
    switchModel("e1::dial");
    await settle();
    expect(reasoningCheckbox()).toBeNull();
    expect(effortSelect()?.value).toBe("medium");
  });

  it("the level chosen rides oncreated as its fourth argument", async () => {
    await mountWithModels([DIAL, SWITCH]);
    setEffort("high");
    typeMessage("hello");
    sendButton().click();
    await until(() => oncreated.mock.calls.length === 1, "the handover");
    expect(oncreated.mock.calls[0][1]).toBe("hello");
    expect(oncreated.mock.calls[0][2]).toEqual([]);
    expect(oncreated.mock.calls[0][3]).toBe("high");
  });

  it("a switch unticked hands over off; a none model hands over its single level", async () => {
    await mountWithModels([SWITCH, MODEL]);
    expect(reasoningCheckbox()?.checked).toBe(true);
    reasoningCheckbox()!.click();
    flushSync();
    typeMessage("hello");
    sendButton().click();
    await until(() => oncreated.mock.calls.length === 1, "the handover");
    expect(oncreated.mock.calls[0][3]).toBe("off");

    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    oncreated = vi.fn();
    await mountWithModels([MODEL]);
    /* No control for a none row… */
    expect(reasoningCheckbox()).toBeNull();
    expect(effortSelect()).toBeNull();
    typeMessage("hello");
    sendButton().click();
    await until(() => oncreated.mock.calls.length === 1, "the handover");
    /* …but its one level still rides the first send. */
    expect(oncreated.mock.calls[0][3]).toBe("on");
  });
});

/* The model list is live data, not a boot snapshot. */
describe("NewChat model list refetch", () => {
  function setVisibility(value: "visible" | "hidden"): void {
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => value });
  }

  afterEach(() => {
    delete (document as { visibilityState?: unknown }).visibilityState;
  });

  function optionValues(): string[] {
    return Array.from(modelSelect().options).map((o) => o.value);
  }

  it("refetches on mount: a model enabled since boot appears without a reload", async () => {
    state.modelsResults = [[DIAL, SWITCH]];
    await mountWithModels([DIAL]);
    await until(() => optionValues().length === 2, "the refetched list");
    expect(state.modelsCalls).toBe(1);
    expect(optionValues()).toEqual(["e1::dial", "e1::sw"]);
    /* The preselect from the boot list stands. */
    expect(modelSelect().value).toBe("e1::dial");
  });

  it("refetches when the tab becomes visible; a hidden change does not", async () => {
    state.modelsResults = [[DIAL, SWITCH], [DIAL, SWITCH, MODEL]];
    await mountWithModels([DIAL]);
    await until(() => optionValues().length === 2, "the mount refetch");
    setVisibility("hidden");
    document.dispatchEvent(new Event("visibilitychange"));
    await settle();
    expect(state.modelsCalls).toBe(1);
    setVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    await until(() => state.modelsCalls === 2, "the visibility refetch");
    await until(() => optionValues().length === 3, "the third model");
    expect(optionValues()).toEqual(["e1::dial", "e1::sw", "e1::m1"]);
  });

  it("a failed refetch keeps the current list", async () => {
    state.modelsResults = [];
    await mountWithModels([DIAL, SWITCH]);
    await until(() => state.modelsCalls === 1, "the failed refetch");
    await settle();
    expect(optionValues()).toEqual(["e1::dial", "e1::sw"]);
  });

  it("live null: shown on first sight, keeps the previous state on later refetches", async () => {
    const dialNull = { ...DIAL, live: null };
    const switchNull = { ...SWITCH, live: null };
    /* Boot: the dial's probe was inconclusive (shown), the switch is down. */
    state.modelsResults = [[dialNull, switchNull]];
    await mountWithModels([dialNull, { ...SWITCH, live: false }]);
    await until(() => state.modelsCalls === 1, "the mount refetch");
    await settle();
    /* Both inconclusive now: each keeps what it was. */
    expect(optionValues()).toEqual(["e1::dial"]);
    expect(document.body.textContent).not.toContain("unavailable");

    /* Definitive answers flip both. */
    state.modelsResults = [[dialNull, switchNull], [{ ...DIAL, live: false }, { ...SWITCH, live: true }]];
    setVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    await until(() => state.modelsCalls === 2, "the second refetch");
    await until(() => optionValues().join() === "e1::sw", "the flipped list");

    /* Inconclusive again: nothing moves — the dial stays hidden, the switch shown. */
    state.modelsResults.push([dialNull, switchNull]);
    document.dispatchEvent(new Event("visibilitychange"));
    await until(() => state.modelsCalls === 3, "the third refetch");
    await settle();
    expect(optionValues()).toEqual(["e1::sw"]);
  });

  it("a remount starts from the latest refetched list, not the older boot list", async () => {
    const dialNull = { ...DIAL, live: null };
    const switchNull = { ...SWITCH, live: null };
    /* First visit: the refetch says the dial is down. */
    state.modelsResults = [[{ ...DIAL, live: false }, SWITCH]];
    await mountWithModels([DIAL, SWITCH]);
    await until(() => optionValues().join() === "e1::sw", "the dial hidden");
    unmount(component!);
    document.body.innerHTML = "";
    /* Second visit: the shell's boot list still says live, and the new
     * refetch is inconclusive — the dial must stay hidden. */
    state.modelsResults = [[dialNull, switchNull]];
    await mountWithModels([DIAL, SWITCH]);
    await until(() => state.modelsCalls === 2, "the second refetch");
    await settle();
    expect(optionValues()).toEqual(["e1::sw"]);
  });

  it("a refetch that hides the picked model falls back to the first live one", async () => {
    state.modelsResults = [[DIAL, SWITCH], [{ ...DIAL, live: false }, SWITCH]];
    await mountWithModels([DIAL, SWITCH]);
    expect(modelSelect().value).toBe("e1::dial");
    setVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    await until(() => state.modelsCalls === 2, "the refetch");
    await until(() => modelSelect().value === "e1::sw", "the fallback pick");
    expect(optionValues()).toEqual(["e1::sw"]);
    expect(document.querySelector<HTMLTextAreaElement>(".composer textarea")?.disabled).toBe(false);
    /* The control re-seeded for the switch model. */
    expect(reasoningCheckbox()?.checked).toBe(true);
  });

  it("a hidden model that comes back keeps a user's pick in place", async () => {
    state.modelsResults = [[DIAL, SWITCH], [DIAL, SWITCH, MODEL]];
    await mountWithModels([DIAL, SWITCH]);
    switchModel("e1::sw");
    await settle();
    setVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    await until(() => state.modelsCalls === 2, "the refetch");
    await until(() => optionValues().length === 3, "the grown list");
    expect(modelSelect().value).toBe("e1::sw");
  });
});

describe("NewChat in a project", () => {
  async function mountInProject(extra: Record<string, unknown> = {}, navigate = vi.fn()): Promise<typeof navigate> {
    state.modelsResults = [[MODEL, DIAL, SWITCH]];
    component = mount(NewChat, {
      target: document.body,
      props: { models: [MODEL, DIAL, SWITCH], isAdmin: false, oncreated, navigate, projectId: "p1", ...extra },
    });
    await until(() => document.querySelector("button.send") !== null, "the composer");
    await settle();
    return navigate;
  }

  const kept = () => [...state.store].filter(([key]) => /Draft|Title/.test(key));

  for (const encrypted of [true, null]) {
    it(`unsent text of ${encrypted ? "an encrypted project" : "a project not known yet"} stays out of the browser's storage`, async () => {
      await mountInProject({ encrypted });
      typeMessage("a secret");
      const title = document.querySelector<HTMLInputElement>("#title-input")!;
      title.value = "Secret title";
      title.dispatchEvent(new Event("input", { bubbles: true }));
      await new Promise((resolve) => setTimeout(resolve, 400));
      expect(kept()).toEqual([]);
      /* Refused at the send too, which saves at once. */
      state.createFailsOnce = true;
      sendButton().click();
      await until(() => state.createTitles.length === 1, "the refused create");
      expect(kept()).toEqual([]);
      /* This tab still has it when the page is opened again, until the lock. */
      unmount(component!);
      component = null;
      await mountInProject({ encrypted });
      expect(document.querySelector<HTMLTextAreaElement>(".composer textarea")!.value).toBe("a secret");
      unmount(component!);
      component = null;
      forgetUnsent("p1");
      await mountInProject({ encrypted });
      expect(document.querySelector<HTMLTextAreaElement>(".composer textarea")!.value).toBe("");
    });
  }

  it("control: a plain project's is kept in the browser", async () => {
    await mountInProject({ encrypted: false });
    typeMessage("ordinary");
    await until(() => kept().length > 0, "the save");
    expect(kept()).toEqual([["bungalow.newChatDraft.project.p1", "ordinary"]]);
  });

  it("offers the same picker as a Simple chat — nothing layered above the prompt", async () => {
    await mountInProject();
    expect(document.querySelector("pre.layer")).toBeNull();
    expect(document.querySelector('label[for="prompt-select"]')?.textContent).toBe("System prompt");
  });

  it("creates the chat in the project and keeps the model, draft and title per project", async () => {
    state.store.set("bungalow.lastModel", "e1::sw");
    state.store.set("bungalow.lastModel.project.p1", "e1::dial");
    state.store.set("bungalow.newChatDraft", "a Simple draft");
    state.store.set("bungalow.newChatDraft.project.p1", "the project draft");
    await mountInProject({ encrypted: false });
    expect(modelSelect().value).toBe("e1::dial");
    expect(document.querySelector<HTMLTextAreaElement>(".composer textarea")!.value).toBe(
      "the project draft",
    );
    const title = document.querySelector<HTMLInputElement>("#title-input")!;
    title.value = "Beds";
    title.dispatchEvent(new Event("input", { bubbles: true }));
    await until(
      () => state.store.get("bungalow.newChatTitle.project.p1") === "Beds",
      "the per-project title",
    );
    switchModel("e1::m1");
    sendButton().click();
    await until(() => oncreated.mock.calls.length === 1, "the handover");
    expect(state.createProjects).toEqual(["p1"]);
    expect(state.store.get("bungalow.lastModel.project.p1")).toBe("e1::m1");
    expect(state.store.get("bungalow.lastModel")).toBe("e1::sw");
    expect(state.store.get("bungalow.newChatDraft")).toBe("a Simple draft");
    expect(state.store.has("bungalow.newChatDraft.project.p1")).toBe(false);
  });

  it("a project without its own last model falls back to the user's", async () => {
    state.store.set("bungalow.lastModel", "e1::dial");
    await mountInProject();
    expect(modelSelect().value).toBe("e1::dial");
  });

  it("a project whose remembered model is no longer offered falls back to the user's", async () => {
    state.store.set("bungalow.lastModel", "e1::sw");
    state.store.set("bungalow.lastModel.project.p1", "e1::gone");
    await mountInProject();
    expect(modelSelect().value).toBe("e1::sw");
  });

  const VISION: ModelOption = { ...MODEL, model: "vis", display_name: "Vision", vision: true };

  /* Through the paperclip's menu and the picker, as a person would. */
  async function attachFromProject(...names: string[]): Promise<void> {
    const before = document.querySelectorAll(".composer .chip").length;
    document.querySelector<HTMLButtonElement>('button[aria-label="Attach files"]')!.click();
    flushSync();
    [...document.querySelectorAll<HTMLButtonElement>(".attach-menu .menu button")][1].click();
    flushSync();
    await until(() => document.querySelectorAll(".picker-row").length === 3, "the picker's files");
    for (const row of document.querySelectorAll<HTMLElement>(".picker-row")) {
      if (names.includes(row.querySelector(".name")?.textContent ?? "")) row.querySelector<HTMLInputElement>("input")!.click();
    }
    flushSync();
    [...document.querySelectorAll<HTMLButtonElement>(".project-picker button")]
      .find((button) => button.textContent?.startsWith("Attach "))!
      .click();
    await until(() => document.querySelectorAll(".composer .chip").length === before + names.length, "the chips");
  }

  it("attaches project files for the picked model, and the first send hands their ids over", async () => {
    state.store.set("bungalow.lastModel.project.p1", "e1::vis");
    state.modelsResults = [[VISION, MODEL]];
    component = mount(NewChat, {
      target: document.body,
      props: { models: [VISION, MODEL], isAdmin: false, oncreated, projectId: "p1" },
    });
    await until(() => document.querySelector("button.send") !== null, "the composer");
    await settle();
    expect(modelSelect().value).toBe("e1::vis");
    await attachFromProject("notes.md", "photo.png");
    expect(state.attachCalls).toEqual([
      { projectId: "p1", fileId: "f-notes.md", versionId: "v-notes.md", target: { endpoint_id: "e1", model: "vis" } },
      { projectId: "p1", fileId: "f-photo.png", versionId: "v-photo.png", target: { endpoint_id: "e1", model: "vis" } },
    ]);
    sendButton().click();
    await until(() => oncreated.mock.calls.length === 1, "the handover");
    expect(oncreated.mock.calls[0][2]).toEqual(["a-notes.md", "a-photo.png"]);
    expect(state.createProjects).toEqual(["p1"]);
  });

  it("the project picker prices pictures at the picked model's own cost, else at the floor", async () => {
    const COSTLY: ModelOption = { ...VISION, model: "costly", display_name: "Costly", picture_tokens: 3700 };
    state.store.set("bungalow.lastModel.project.p1", "e1::costly");
    state.modelsResults = [[COSTLY, VISION]];
    component = mount(NewChat, {
      target: document.body,
      props: { models: [COSTLY, VISION], isAdmin: false, oncreated, projectId: "p1" },
    });
    await until(() => document.querySelector("button.send") !== null, "the composer");
    await settle();
    const costs = async (): Promise<string[]> => {
      document.querySelector<HTMLButtonElement>('button[aria-label="Attach files"]')!.click();
      flushSync();
      [...document.querySelectorAll<HTMLButtonElement>(".attach-menu .menu button")][1].click();
      flushSync();
      await until(() => document.querySelectorAll(".picker-row").length === 3, "the picker's files");
      const lines = [...document.querySelectorAll(".picker-row .cost")].map((line) => line.textContent ?? "");
      [...document.querySelectorAll<HTMLButtonElement>(".project-picker button")].find((b) => b.textContent === "Cancel")!.click();
      await until(() => document.querySelector(".project-picker") === null, "the picker to close");
      return lines;
    };
    expect(await costs()).toEqual(["Text · 4 B · ~1 token", "Image · 4 B · ~3,700 tokens", "Image · 4 B · ~3,700 tokens"]);
    switchModel("e1::vis");
    await settle();
    expect(await costs()).toEqual(["Text · 4 B · ~1 token", "Image · 4 B · ~1,024 tokens", "Image · 4 B · ~1,024 tokens"]);
  });

  it("a switch to a model without vision drops project images, which stay in the project's files", async () => {
    state.store.set("bungalow.lastModel.project.p1", "e1::vis");
    state.modelsResults = [[VISION, MODEL]];
    component = mount(NewChat, {
      target: document.body,
      props: { models: [VISION, MODEL], isAdmin: false, oncreated, projectId: "p1" },
    });
    await until(() => document.querySelector("button.send") !== null, "the composer");
    await settle();
    await attachFromProject("notes.md", "photo.png");
    switchModel("e1::m1");
    await settle();
    expect(document.querySelector(".notice.info span")?.textContent).toBe(
      "Removed photo.png — this model can't see images. It stays in the project's files.",
    );
    expect([...document.querySelectorAll(".composer .chip .name")].map((name) => name.textContent)).toEqual(["notes.md"]);
    switchModel("e1::vis");
    await settle();
    await attachFromProject("photo.png", "scan.png");
    switchModel("e1::m1");
    await settle();
    expect(document.querySelector(".notice.info span")?.textContent).toBe(
      "Removed 2 images — this model can't see images. They stay in the project's files.",
    );
  });

  it("says under the model picker whether the picked model reads the project's files itself", async () => {
    const READS: ModelOption = { ...MODEL, model: "reads", display_name: "Reader", tools: true };
    const PLAIN: ModelOption = { ...MODEL, tools: false };
    state.store.set("bungalow.lastModel.project.p1", "e1::reads");
    state.modelsResults = [[READS, PLAIN]];
    component = mount(NewChat, {
      target: document.body,
      props: { models: [READS, PLAIN], isAdmin: false, oncreated, projectId: "p1" },
    });
    await until(() => document.querySelector("button.send") !== null, "the composer");
    await settle();
    const hint = () => document.querySelector("#model-tools-hint")?.textContent ?? null;
    expect(modelSelect().value).toBe("e1::reads");
    expect(hint()).toBe("Reads this project's files on its own.");
    /* The picker is described by it, and it sits right under the picker. */
    expect(modelSelect().getAttribute("aria-describedby")).toBe("model-tools-hint");
    expect(modelSelect().nextElementSibling?.id).toBe("model-tools-hint");
    switchModel("e1::m1");
    expect(hint()).toBe("Can't read files on its own; attach them with the paperclip.");
    switchModel("e1::reads");
    expect(hint()).toBe("Reads this project's files on its own.");
  });

  it("says the picked model also sees pictures when its tools may show them, and not when its row lacks tools or vision", async () => {
    const SEES: ModelOption = { ...MODEL, model: "sees", display_name: "Seer", vision: true, tools: true, tool_pictures: true };
    const READS: ModelOption = { ...MODEL, model: "reads", display_name: "Reader", vision: true, tools: true, tool_pictures: false };
    /* Pictures set on a row without vision: view_file isn't offered. */
    const BLIND: ModelOption = { ...MODEL, model: "blind", display_name: "Blind", vision: false, tools: true, tool_pictures: true };
    /* Pictures set on a row without tools: no tools are offered, so none. */
    const PLAIN: ModelOption = { ...MODEL, vision: true, tools: false, tool_pictures: true };
    state.store.set("bungalow.lastModel.project.p1", "e1::sees");
    state.modelsResults = [[SEES, READS, BLIND, PLAIN]];
    component = mount(NewChat, {
      target: document.body,
      props: { models: [SEES, READS, BLIND, PLAIN], isAdmin: false, oncreated, projectId: "p1" },
    });
    await until(() => document.querySelector("button.send") !== null, "the composer");
    await settle();
    const hint = () => document.querySelector("#model-tools-hint")?.textContent ?? null;
    expect(modelSelect().value).toBe("e1::sees");
    expect(hint()).toBe("Reads this project's files and sees pictures.");
    expect(modelSelect().getAttribute("aria-describedby")).toBe("model-tools-hint");
    switchModel("e1::reads");
    expect(hint()).toBe("Reads this project's files on its own.");
    switchModel("e1::blind");
    expect(hint()).toBe("Reads this project's files on its own.");
    switchModel("e1::m1");
    expect(hint()).toBe("Can't read files on its own; attach them with the paperclip.");
  });

  it("says the picked model also changes the project's files when its server reports reply length, with and without pictures", async () => {
    const WRITES: ModelOption = { ...MODEL, model: "writes", display_name: "Writer", tools: true, tool_writes: true };
    const SEES: ModelOption = { ...MODEL, model: "sees", display_name: "Seer", vision: true, tools: true, tool_pictures: true, tool_writes: true };
    /* No usage on its endpoint: it reads only. */
    const READS: ModelOption = { ...MODEL, model: "reads", display_name: "Reader", tools: true, tool_writes: false };
    /* tool_writes without tools: nothing is offered, so the paperclip. */
    const PLAIN: ModelOption = { ...MODEL, tools: false, tool_writes: true };
    state.store.set("bungalow.lastModel.project.p1", "e1::writes");
    state.modelsResults = [[WRITES, SEES, READS, PLAIN]];
    component = mount(NewChat, {
      target: document.body,
      props: { models: [WRITES, SEES, READS, PLAIN], isAdmin: false, oncreated, projectId: "p1" },
    });
    await until(() => document.querySelector("button.send") !== null, "the composer");
    await settle();
    const hint = () => document.querySelector("#model-tools-hint")?.textContent ?? null;
    expect(modelSelect().value).toBe("e1::writes");
    expect(hint()).toBe("Reads and changes this project's files on its own.");
    switchModel("e1::sees");
    expect(hint()).toBe("Reads and changes this project's files, and sees pictures.");
    switchModel("e1::reads");
    expect(hint()).toBe("Reads this project's files on its own.");
    switchModel("e1::m1");
    expect(hint()).toBe("Can't read files on its own; attach them with the paperclip.");
  });

  it("says nothing about files when the model list doesn't say, or in a Simple chat (controls)", async () => {
    const UNSAID: ModelOption = { ...MODEL };
    delete UNSAID.tools;
    state.modelsResults = [[UNSAID]];
    component = mount(NewChat, {
      target: document.body,
      props: { models: [UNSAID], isAdmin: false, oncreated, projectId: "p1" },
    });
    await until(() => document.querySelector("button.send") !== null, "the composer");
    await settle();
    expect(document.querySelector("#model-tools-hint")).toBeNull();
    expect(modelSelect().hasAttribute("aria-describedby")).toBe(false);
    unmount(component);
    component = null;
    document.body.innerHTML = "";
    const READS: ModelOption = { ...MODEL, tools: true };
    state.modelsResults = [[READS]];
    component = mount(NewChat, {
      target: document.body,
      props: { models: [READS], isAdmin: false, oncreated },
    });
    await until(() => document.querySelector("button.send") !== null, "the composer");
    await settle();
    expect(document.querySelector("#model-tools-hint")).toBeNull();
    expect(document.body.textContent).not.toContain("files on its own");
  });

  it("a project's first message may mention its chats: the picker lists the shell's list, asks for it afresh, and follows the picked model", async () => {
    const WRITES: ModelOption = { ...MODEL, model: "writes", display_name: "Writer", tools: true, tool_writes: true };
    const READS: ModelOption = { ...MODEL, model: "reads", display_name: "Reader", tools: true, tool_writes: false };
    const chat = (id: string, number: number, title: string): Conversation => ({
      id,
      endpoint_id: "e1",
      model: "m1",
      title,
      system_prompt_name: null,
      project_id: "p1",
      project_number: number,
      created_at: "",
      updated_at: "",
    });
    const refresh = vi.fn();
    state.store.set("bungalow.lastModel.project.p1", "e1::writes");
    state.modelsResults = [[WRITES, READS]];
    component = mount(NewChat, {
      target: document.body,
      props: {
        models: [WRITES, READS],
        isAdmin: false,
        oncreated,
        projectId: "p1",
        chats: [chat("c2", 2, "Researcher"), chat("c1", 1, "Planner")],
        onrefreshchats: refresh,
      },
    });
    await until(() => document.querySelector("button.send") !== null, "the composer");
    await settle();
    const open = async () => {
      const box = document.querySelector<HTMLTextAreaElement>(".composer textarea")!;
      box.focus();
      box.value = "";
      box.dispatchEvent(new Event("input", { bubbles: true }));
      flushSync();
      box.value = "@";
      box.setSelectionRange(1, 1);
      box.dispatchEvent(new Event("input", { bubbles: true }));
      flushSync();
      await until(() => document.querySelector(".mention-picker") !== null, "the picker");
    };
    await open();
    await until(() => document.querySelector('[role="listbox"]') !== null, "the list");
    /* No chat is left out: the new chat isn't one yet. */
    expect([...document.querySelectorAll('[role="option"]')].map((row) => row.textContent?.trim())).toEqual([
      "Researcher",
      "Planner",
    ]);
    expect(refresh).toHaveBeenCalledTimes(1);
    /* A model whose endpoint reports no usage reads files but can't message. */
    switchModel("e1::reads");
    await settle();
    await open();
    expect(document.querySelector(".mention-head")?.textContent).toBe(
      "This chat can't message other chats (its model's tools can't send messages). A mention here is just text.",
    );
    expect(document.querySelector('[role="listbox"]')).toBeNull();
  });

  it("a project's chat list that failed to load: the picker says so, not that there is no other chat", async () => {
    const WRITES: ModelOption = { ...MODEL, model: "writes", display_name: "Writer", tools: true, tool_writes: true };
    state.store.set("bungalow.lastModel.project.p1", "e1::writes");
    state.modelsResults = [[WRITES]];
    component = mount(NewChat, {
      target: document.body,
      props: { models: [WRITES], isAdmin: false, oncreated, projectId: "p1", chats: null, chatsFailed: true },
    });
    await until(() => document.querySelector("button.send") !== null, "the composer");
    await settle();
    const box = document.querySelector<HTMLTextAreaElement>(".composer textarea")!;
    box.focus();
    box.value = "@";
    box.setSelectionRange(1, 1);
    box.dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
    await until(() => document.querySelector(".mention-picker") !== null, "the picker");
    await until(() => document.querySelector(".mention-more") !== null, "its line");
    expect(document.querySelector(".mention-more")?.textContent?.trim()).toBe(
      "This project's chats couldn't be loaded; try again in a moment.",
    );
  });

  it("a Simple new chat has no picker: an @ is only text (control)", async () => {
    await mountNewChat();
    const box = document.querySelector<HTMLTextAreaElement>(".composer textarea")!;
    expect(box.hasAttribute("role")).toBe(false);
    box.focus();
    box.value = "@";
    box.setSelectionRange(1, 1);
    box.dispatchEvent(new Event("input", { bubbles: true }));
    await settle();
    expect(document.querySelector(".mention-picker")).toBeNull();
  });

  it("a Simple new chat creates a Simple chat (control)", async () => {
    await mountNewChat();
    typeMessage("hello");
    sendButton().click();
    await until(() => oncreated.mock.calls.length === 1, "the handover");
    expect(state.createProjects).toEqual([null]);
  });
});

describe("M15: the model picker grouped by endpoint", () => {
  const OTHER: ModelOption = { ...MODEL, endpoint_id: "e2", endpoint_name: "Router", model: "big", display_name: "Big" };
  const OTHER2: ModelOption = { ...OTHER, model: "small", display_name: "Small" };

  function setVisibility(value: "visible" | "hidden"): void {
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => value });
  }

  afterEach(() => {
    delete (document as { visibilityState?: unknown }).visibilityState;
  });

  function groups(): Array<[string, string[]]> {
    return Array.from(modelSelect().querySelectorAll("optgroup")).map((group) => [
      group.label,
      Array.from(group.querySelectorAll("option")).map((option) => `${option.value}=${option.textContent}`),
    ]);
  }

  it("two endpoints: a group each in the list's order, each option its name alone; the last-used choice preselected", async () => {
    state.store.set("bungalow.lastModel", "e2::small");
    state.modelsResults = [[OTHER, OTHER2, MODEL, DIAL]];
    await mountWithModels([OTHER, OTHER2, MODEL, DIAL]);
    expect(groups()).toEqual([
      ["Router", ["e2::big=Big", "e2::small=Small"]],
      ["E", ["e1::m1=Model One", "e1::dial=Dial"]],
    ]);
    expect(modelSelect().querySelectorAll(":scope > option")).toHaveLength(0);
    expect(modelSelect().value).toBe("e2::small");
  });

  it("control: one endpoint has no group, and its options are the names alone", async () => {
    await mountWithModels([MODEL, DIAL]);
    expect(groups()).toEqual([]);
    expect(Array.from(modelSelect().options).map((option) => option.textContent)).toEqual(["Model One", "Dial"]);
  });

  it("an endpoint whose models are all hidden has no group (the other, then alone, has none either)", async () => {
    const down = { ...OTHER, live: false };
    state.modelsResults = [[down, MODEL, DIAL]];
    await mountWithModels([down, MODEL, DIAL]);
    await settle();
    expect(groups()).toEqual([]);
    expect(Array.from(modelSelect().options).map((option) => option.value)).toEqual(["e1::m1", "e1::dial"]);
  });

  it("an inconclusive refetch keeps each model's last state inside its group", async () => {
    state.modelsResults = [
      [OTHER, { ...OTHER2, live: false }, MODEL],
      [{ ...OTHER, live: null }, { ...OTHER2, live: null }, { ...MODEL, live: null }],
    ];
    await mountWithModels([OTHER, OTHER2, MODEL]);
    await until(() => state.modelsCalls === 1, "the mount refetch");
    await settle();
    const before = groups();
    expect(before).toEqual([
      ["Router", ["e2::big=Big"]],
      ["E", ["e1::m1=Model One"]],
    ]);
    setVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    await until(() => state.modelsCalls === 2, "the inconclusive refetch");
    await settle();
    expect(groups()).toEqual(before);
  });

  it("in an encrypted project: a paperclip, and saving a prompt warns it leaves the project readable", async () => {
    component = mount(NewChat, {
      target: document.body,
      props: { models: [MODEL], isAdmin: false, oncreated, projectId: "p1", encrypted: true },
    });
    await until(() => document.querySelector("button.send") !== null, "the composer");
    await settle();
    expect(document.querySelector('button[aria-label="Attach files"]')).not.toBeNull();
    choose("custom");
    expect(document.querySelector(".save-warning")).toBeNull();
    document.querySelector<HTMLInputElement>(".save input")!.click();
    flushSync();
    expect(document.querySelector(".save-warning")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "My prompts aren't encrypted: the prompt is saved there readable, outside this project.",
    );
  });
});

describe("the model list on its way", () => {
  it("says so; one that failed offers to ask again", () => {
    const asked = vi.fn();
    const props = { models: null, isAdmin: false, oncreated, onretrymodels: asked };
    component = mount(NewChat, { target: document.body, props });
    flushSync();
    expect(document.body.textContent).toContain("Loading models…");
    /* The message can be written meanwhile, not sent. */
    const box = document.querySelector<HTMLTextAreaElement>(".composer textarea")!;
    expect(box.disabled).toBe(false);
    box.value = "already typing";
    box.dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
    expect(document.querySelector<HTMLButtonElement>("button.send")!.disabled).toBe(true);
    unmount(component);
    component = mount(NewChat, { target: document.body, props: { ...props, modelsFailed: true } });
    flushSync();
    expect(document.body.textContent).toContain("Could not load the models.");
    [...document.querySelectorAll("button")].find((b) => b.textContent === "Try again")!.click();
    expect(asked).toHaveBeenCalledOnce();
  });
});
