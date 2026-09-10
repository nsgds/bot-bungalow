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
 * shown/hidden state on a later refetch. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { Conversation, ModelOption, Prompt, SystemPromptSnapshot } from "./api";

const state = vi.hoisted(() => ({
  calls: [] as string[],
  createCalls: [] as Array<{ endpoint_id: string; model: string; system_prompt: unknown }>,
  promptCreateCalls: [] as Array<{ name: string; body: string }>,
  listFails: false,
  /* The next conversations.create rejects (a model disabled meanwhile). */
  createFailsOnce: false,
  store: new Map<string, string>(),
  /* What api.models resolves with, one list per call (the last one
   * repeats); empty = the refetch fails and the current list stands. */
  modelsResults: [] as ModelOption[][],
  modelsCalls: 0,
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
      conversations: {
        ...actual.api.conversations,
        create: async (
          endpoint_id: string,
          model: string,
          system_prompt: SystemPromptSnapshot | null = null,
        ): Promise<Conversation> => {
          state.calls.push("conversations.create");
          state.createCalls.push({ endpoint_id, model, system_prompt });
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

import NewChat from "./NewChat.svelte";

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
  document.body.innerHTML = "";
  state.calls = [];
  state.createCalls = [];
  state.promptCreateCalls = [];
  state.listFails = false;
  state.createFailsOnce = false;
  state.store.clear();
  state.modelsResults = [];
  state.modelsCalls = 0;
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
