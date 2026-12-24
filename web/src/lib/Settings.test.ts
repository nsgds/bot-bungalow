/* Settings page mounted into jsdom against a scripted ./api: a swatch click
 * applies the scheme at once and PUTs the full row; a defaults checkbox
 * PUTs; creating a prompt goes through PromptEditor to api.prompts.create;
 * edit/delete; the admin link only for admins. The Defaults section offers
 * Streaming only — there is no Reasoning default and no longer-responses
 * default.
 * toggles.ts memoizes per import, so every test mounts against a fresh
 * module graph. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Prompt, UserSettings } from "./api";

const state = vi.hoisted(() => ({
  settings: {
    color_scheme: "lavender-light",
    font: "system",
    text_size: "m",
    default_streaming: true,
  } as UserSettings,
  putCalls: [] as UserSettings[],
  mine: [] as Prompt[],
  createCalls: [] as Array<[string, string]>,
  updateCalls: [] as Array<[string, string, string]>,
  removeCalls: [] as string[],
  createFails: false,
  getFails: false,
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      me: async () => ({
        uid: "u1",
        username: "u1",
        is_admin: true,
        may_create_projects: true,
        modes: { project: true },
      }),
      settings: {
        get: async () => {
          if (state.getFails) throw new actual.ApiError(502, "down", null);
          return { ...state.settings };
        },
        put: async (next: UserSettings) => {
          state.putCalls.push({ ...next });
          state.settings = { ...next };
          return { ...next };
        },
      },
      prompts: {
        list: async () => ({ presets: [], mine: state.mine.map((row) => ({ ...row })) }),
        create: async (name: string, body: string): Promise<Prompt> => {
          state.createCalls.push([name, body]);
          if (state.createFails) throw new actual.ApiError(422, "body too long");
          const row: Prompt = {
            id: `p${state.createCalls.length}`,
            name,
            body,
            shared: false,
            updated_at: "2026-09-02T10:00:00Z",
          };
          state.mine.push(row);
          return { ...row };
        },
        update: async (id: string, name: string, body: string): Promise<Prompt> => {
          state.updateCalls.push([id, name, body]);
          const row = state.mine.find((entry) => entry.id === id);
          if (row === undefined) throw new actual.ApiError(404, "not found");
          row.name = name;
          row.body = body;
          return { ...row };
        },
        remove: async (id: string) => {
          state.removeCalls.push(id);
          state.mine = state.mine.filter((entry) => entry.id !== id);
        },
      },
    },
  };
});

/* The svelte runtime is inlined under vitest, so after vi.resetModules() it
 * must come from the same fresh graph as the component — a `mount` imported
 * statically would be a second runtime copy (effect_orphan). */
let svelte: typeof import("svelte");
let component: Record<string, unknown> | null = null;

function flushSync(): void {
  svelte.flushSync();
}

async function until(cond: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < 400; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

function swatch(label: string): HTMLButtonElement {
  const button = Array.from(document.querySelectorAll<HTMLButtonElement>("button.swatch")).find(
    (node) => node.textContent?.trim() === label,
  );
  if (button === undefined) throw new Error(`no swatch ${label}`);
  return button;
}

function byText<T extends HTMLElement>(selector: string, text: string): T {
  const node = Array.from(document.querySelectorAll<T>(selector)).find(
    (candidate) => candidate.textContent?.trim() === text,
  );
  if (node === undefined) throw new Error(`no ${selector} with text ${text}`);
  return node;
}

function setValue(element: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  element.value = value;
  element.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

/* A fresh module graph (toggles.ts memoizes per import); returns its
 * toggles module so a test can act on the session before the page mounts. */
async function freshGraph(): Promise<typeof import("./toggles")> {
  vi.resetModules();
  svelte = await import("svelte");
  return import("./toggles");
}

async function mountSettings(isAdmin = true, fresh = true): Promise<ReturnType<typeof vi.fn>> {
  if (fresh) await freshGraph();
  const { default: Settings } = await import("./Settings.svelte");
  const navigate = vi.fn();
  component = svelte.mount(Settings, {
    target: document.body,
    props: {
      me: { uid: "u1", username: "u1", is_admin: isAdmin, may_create_projects: true, modes: { project: true } },
      navigate,
    },
  });
  /* Swatches unlock once the settings GET lands. */
  await until(() => swatch("Slate").disabled === false, "the settings to load");
  return navigate;
}

beforeEach(() => {
  document.body.innerHTML = "";
  localStorage.clear();
  delete document.documentElement.dataset.scheme;
  state.settings = {
    color_scheme: "lavender-light",
    font: "system",
    text_size: "m",
    default_streaming: true,
  };
  state.putCalls = [];
  state.mine = [];
  state.createCalls = [];
  state.updateCalls = [];
  state.removeCalls = [];
  state.createFails = false;
});

afterEach(() => {
  if (component !== null) svelte.unmount(component);
  component = null;
  document.body.innerHTML = "";
  localStorage.clear();
  delete document.documentElement.dataset.scheme;
});

describe("Appearance", () => {
  it("renders the ten swatches in three labelled groups with the server's choice checked", async () => {
    state.settings.color_scheme = "paper";
    await mountSettings();
    /* Grouped: Light, Dark, High contrast — each its own radiogroup named by
     * its heading; registry order within a group. */
    const groups = Array.from(document.querySelectorAll('.swatches[role="radiogroup"]')).map((group) => ({
      label: document.getElementById(group.getAttribute("aria-labelledby") ?? "")?.textContent?.trim(),
      swatches: Array.from(group.querySelectorAll("button.swatch")).map((node) => node.textContent?.trim()),
    }));
    expect(groups).toEqual([
      { label: "Light", swatches: ["Lavender Light", "Paper", "Tide", "Rose"] },
      { label: "Dark", swatches: ["Lavender Dark", "Slate", "Ember", "Forest"] },
      { label: "High contrast", swatches: ["Black & White", "B&W Inverted"] },
    ]);
    expect(swatch("Paper").getAttribute("aria-checked")).toBe("true");
    expect(swatch("Slate").getAttribute("aria-checked")).toBe("false");
    /* The boot sync applied the server's scheme. */
    expect(document.documentElement.dataset.scheme).toBe("paper");
  });

  it("a swatch click applies the scheme immediately and PUTs the full row", async () => {
    await mountSettings();
    swatch("Slate").click();
    flushSync();
    expect(document.documentElement.dataset.scheme).toBe("slate");
    expect(localStorage.getItem("bungalow.scheme")).toBe("slate");
    expect(swatch("Slate").getAttribute("aria-checked")).toBe("true");
    await until(() => state.putCalls.length === 1, "the PUT");
    expect(state.putCalls[0]).toEqual({
      color_scheme: "slate",
      font: "system",
      text_size: "m",
      default_streaming: true,
    });
    await until(
      () => document.querySelector(".status")?.textContent?.trim() === "Saved",
      "the saved status",
    );
    /* Back to the default removes the attribute. */
    swatch("Lavender Light").click();
    flushSync();
    expect(document.documentElement.hasAttribute("data-scheme")).toBe(false);
    await until(() => state.putCalls.length === 2, "the second PUT");
    expect(state.putCalls[1].color_scheme).toBe("lavender-light");
  });
});

describe("Text (M8.5)", () => {
  function radio(group: string, label: string): HTMLButtonElement {
    const button = Array.from(
      document.querySelectorAll<HTMLButtonElement>(`[aria-labelledby="${group}"] button`),
    ).find((node) =>
      Array.from(node.querySelectorAll("span")).some((span) => span.textContent?.trim() === label),
    );
    if (button === undefined) throw new Error(`no ${group} ${label}`);
    return button;
  }

  it("renders the four sizes and the ten faces, the server's choice checked and applied", async () => {
    state.settings.font = "lexend";
    state.settings.text_size = "l";
    await mountSettings();
    const sizes = Array.from(document.querySelectorAll('[aria-labelledby="size-group"] button')).map(
      (node) => node.textContent?.replace(/\s+/g, " ").trim(),
    );
    expect(sizes).toEqual(["Aa Small", "Aa Medium", "Aa Large", "Aa Extra large"]);
    const fonts = Array.from(document.querySelectorAll('[aria-labelledby="font-group"] button'));
    expect(fonts.map((node) => node.querySelector(".font-name")?.textContent)).toEqual([
      "System",
      "System serif",
      "Inter",
      "Lexend",
      "Source Serif",
      "Mali",
      "Delius",
      "Playwrite",
      "Marck Script",
      "JetBrains Mono",
    ]);
    /* Each sample is drawn in its own face through the class fonts.css
     * pairs with data-font; no inline style anywhere. */
    expect(fonts.every((node) => /(^| )font-[a-z-]+( |$)/.test(node.className))).toBe(true);
    expect(document.querySelector('[aria-labelledby="font-group"] [style]')).toBeNull();
    expect(radio("size-group", "Large").getAttribute("aria-checked")).toBe("true");
    expect(radio("size-group", "Medium").getAttribute("aria-checked")).toBe("false");
    expect(radio("font-group", "Lexend").getAttribute("aria-checked")).toBe("true");
    /* The boot sync applied the server's choice. */
    expect(document.documentElement.dataset.font).toBe("lexend");
    expect(document.documentElement.dataset.size).toBe("l");
  });

  it("a face or size click applies at once, writes its hint and PUTs the full row; the default removes the attribute", async () => {
    await mountSettings();
    radio("font-group", "Mali").click();
    flushSync();
    expect(document.documentElement.dataset.font).toBe("mali");
    expect(localStorage.getItem("bungalow.font")).toBe("mali");
    expect(radio("font-group", "Mali").getAttribute("aria-checked")).toBe("true");
    await until(() => state.putCalls.length === 1, "the PUT");
    expect(state.putCalls[0]).toEqual({
      color_scheme: "lavender-light",
      font: "mali",
      text_size: "m",
      default_streaming: true,
    });
    radio("size-group", "Extra large").click();
    flushSync();
    expect(document.documentElement.dataset.size).toBe("xl");
    expect(localStorage.getItem("bungalow.size")).toBe("xl");
    await until(() => state.putCalls.length === 2, "the second PUT");
    expect(state.putCalls[1]).toEqual({
      color_scheme: "lavender-light",
      font: "mali",
      text_size: "xl",
      default_streaming: true,
    });
    radio("font-group", "System").click();
    radio("size-group", "Medium").click();
    flushSync();
    expect(document.documentElement.hasAttribute("data-font")).toBe(false);
    expect(document.documentElement.hasAttribute("data-size")).toBe(false);
    await until(() => state.putCalls.length === 4, "the last PUTs");
    expect(state.putCalls[3]).toEqual({
      color_scheme: "lavender-light",
      font: "system",
      text_size: "m",
      default_streaming: true,
    });
  });
});

describe("a retired id (M8.5)", () => {
  it("a stored face or size this build no longer ships shows the default checked", async () => {
    state.settings.font = "no-such-face";
    state.settings.text_size = "xxl";
    await mountSettings();
    expect(document.documentElement.hasAttribute("data-font")).toBe(false);
    expect(document.querySelector('[aria-labelledby="font-group"] [aria-checked="true"] .font-name')?.textContent).toBe("System");
    expect(document.querySelector('[aria-labelledby="size-group"] [aria-checked="true"]')?.textContent?.replace(/\s+/g, " ").trim()).toBe("Aa Medium");
  });
});

describe("offline seed (M8.5)", () => {
  it("with the server unreachable, the page shows what is on <html>: scheme, face and size", async () => {
    state.getFails = true;
    try {
      document.documentElement.dataset.scheme = "paper";
      document.documentElement.dataset.font = "lexend";
      document.documentElement.dataset.size = "s";
      await mountSettings();
      await until(() => document.querySelector(".notice, .error, [role=\"alert\"]") !== null, "the notice");
      expect(swatch("Paper").getAttribute("aria-checked")).toBe("true");
      const checked = (group: string) =>
        document.querySelector(`[aria-labelledby="${group}"] [aria-checked="true"] .font-name, [aria-labelledby="${group}"] [aria-checked="true"] span:last-child`)?.textContent;
      expect(checked("font-group")).toBe("Lexend");
      expect(checked("size-group")).toBe("Small");
    } finally {
      state.getFails = false;
      delete document.documentElement.dataset.scheme;
      delete document.documentElement.dataset.font;
      delete document.documentElement.dataset.size;
    }
  });
});

describe("Defaults", () => {
  it("shows a composer flip made earlier in the session, and a later save keeps it", async () => {
    /* The flip's debounced PUT has not gone out yet when the page opens: the
     * page must still show it, and a swatch click must PUT a row that
     * carries it — a boot-time snapshot would have shown Streaming on and
     * written that back over the flip. */
    const toggles = await freshGraph();
    await toggles.loadStoredToggles();
    vi.useFakeTimers();
    toggles.saveToggles({ stream: false }); // the flip: streaming OFF (shipped default is on)
    vi.useRealTimers();
    expect(state.putCalls).toEqual([]);
    await mountSettings(true, false);
    const streaming = byText<HTMLLabelElement>("label.check", "Streaming").querySelector("input");
    expect(streaming?.checked).toBe(false);
    swatch("Slate").click();
    flushSync();
    await until(() => state.putCalls.length >= 1, "the PUT");
    expect(state.putCalls[0]).toEqual({
      color_scheme: "slate",
      font: "system",
      text_size: "m",
      default_streaming: false,
    });
    await new Promise((resolve) => setTimeout(resolve, 600));
    for (const put of state.putCalls) expect(put.default_streaming).toBe(false);
    expect(streaming?.checked).toBe(false);
  });

  it("a checkbox flip PUTs the full row with that field changed", async () => {
    await mountSettings();
    const streaming = byText<HTMLLabelElement>("label.check", "Streaming").querySelector("input");
    if (streaming === null) throw new Error("no checkbox");
    expect(streaming.checked).toBe(true);
    streaming.click();
    flushSync();
    await until(() => state.putCalls.length === 1, "the PUT");
    expect(state.putCalls[0]).toEqual({
      color_scheme: "lavender-light",
      font: "system",
      text_size: "m",
      default_streaming: false,
    });
    /* The mirror the composer seeds from followed. */
    expect(JSON.parse(localStorage.getItem("bungalow.toggleDefaults.u1") ?? "null")).toEqual({
      stream: false,
    });
  });

  it("offers Streaming only — Reasoning has no user default, Longer responses is gone", async () => {
    await mountSettings();
    const labels = Array.from(document.querySelectorAll("label.check")).map((node) =>
      node.textContent?.trim(),
    );
    expect(labels).toEqual(["Streaming"]);
    /* The hint says where reasoning starts instead (source-wrapped text,
     * so whitespace is collapsed before matching). */
    expect(document.body.textContent?.replace(/\s+/g, " ")).toContain(
      "starts at the model's own default level",
    );
    swatch("Slate").click();
    flushSync();
    await until(() => state.putCalls.length === 1, "the PUT");
    /* Exactly the four keys: one more would be a 422. */
    expect(Object.keys(state.putCalls[0]).sort()).toEqual([
      "color_scheme",
      "default_streaming",
      "font",
      "text_size",
    ]);
  });
});

describe("My prompts", () => {
  it("creating a prompt goes through PromptEditor to api.prompts.create and lists it", async () => {
    await mountSettings();
    expect(document.body.textContent).toContain("No prompts yet.");
    byText<HTMLButtonElement>("button", "New prompt").click();
    flushSync();
    const form = document.querySelector<HTMLFormElement>('form[aria-label="New prompt"]');
    if (form === null) throw new Error("no editor");
    const save = byText<HTMLButtonElement>("button", "Save");
    expect(save.disabled).toBe(true);
    setValue(form.querySelector("input")!, "  Terse  ");
    expect(save.disabled).toBe(true);
    setValue(form.querySelector("textarea")!, "Answer in one line.\n  Keep  spacing.");
    /* The preview is the exact text. */
    expect(form.querySelector("pre")?.textContent).toBe("Answer in one line.\n  Keep  spacing.");
    expect(save.disabled).toBe(false);
    save.click();
    await until(() => state.createCalls.length === 1, "the create call");
    expect(state.createCalls[0]).toEqual(["Terse", "Answer in one line.\n  Keep  spacing."]);
    await until(() => document.querySelector("form") === null, "the editor to close");
    expect(document.querySelector(".prompt-name")?.textContent).toBe("Terse");
    expect(document.body.textContent).not.toContain("No prompts yet.");
  });

  it("a rejected save stays open with the error shown", async () => {
    state.createFails = true;
    await mountSettings();
    byText<HTMLButtonElement>("button", "New prompt").click();
    flushSync();
    const form = document.querySelector<HTMLFormElement>("form")!;
    setValue(form.querySelector("input")!, "X");
    setValue(form.querySelector("textarea")!, "Y");
    byText<HTMLButtonElement>("button", "Save").click();
    await until(() => document.querySelector("form .error") !== null, "the inline error");
    expect(document.querySelector("form .error")?.textContent).toContain("HTTP 422");
    expect(document.querySelector("form")).not.toBeNull();
  });

  it("edit and delete existing prompts", async () => {
    state.mine = [
      { id: "p1", name: "Alpha", body: "aaa", shared: false, updated_at: "2026-09-01T00:00:00Z" },
      { id: "p2", name: "Beta", body: "bbb", shared: false, updated_at: "2026-09-01T00:00:00Z" },
    ];
    await mountSettings();
    await until(() => document.querySelectorAll(".prompt").length === 2, "the list");
    document.querySelector<HTMLButtonElement>('button[aria-label="Edit Beta"]')!.click();
    flushSync();
    const form = document.querySelector<HTMLFormElement>('form[aria-label="Edit prompt"]');
    if (form === null) throw new Error("no editor");
    expect(form.querySelector("input")?.value).toBe("Beta");
    expect(form.querySelector("textarea")?.value).toBe("bbb");
    setValue(form.querySelector("input")!, "Aardvark");
    byText<HTMLButtonElement>("button", "Save").click();
    await until(() => state.updateCalls.length === 1, "the update call");
    expect(state.updateCalls[0]).toEqual(["p2", "Aardvark", "bbb"]);
    await until(() => document.querySelector("form") === null, "the editor to close");
    /* Re-sorted by name, like the server's list. */
    expect(
      Array.from(document.querySelectorAll(".prompt-name")).map((node) => node.textContent),
    ).toEqual(["Aardvark", "Alpha"]);

    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    document.querySelector<HTMLButtonElement>('button[aria-label="Delete Alpha"]')!.click();
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(state.removeCalls).toEqual([]);
    confirmSpy.mockReturnValue(true);
    document.querySelector<HTMLButtonElement>('button[aria-label="Delete Alpha"]')!.click();
    await until(() => state.removeCalls.length === 1, "the delete call");
    expect(state.removeCalls[0]).toBe("p1");
    await until(() => document.querySelectorAll(".prompt").length === 1, "the row to go");
    confirmSpy.mockRestore();
  });
});

describe("Admin link", () => {
  it("shows for admins and routes in-app on a plain click; absent otherwise", async () => {
    const navigate = await mountSettings(true);
    const link = document.querySelector<HTMLAnchorElement>("a.admin");
    if (link === null) throw new Error("no admin link");
    expect(link.getAttribute("href")).toBe("/admin");
    const click = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    link.dispatchEvent(click);
    expect(click.defaultPrevented).toBe(true);
    expect(navigate).toHaveBeenCalledWith("/admin");
    /* A modified click is left to the browser. Observed from a bubbling
     * listener (after the anchor's own handler) that then cancels it itself,
     * since jsdom cannot navigate. */
    const modified = new MouseEvent("click", { bubbles: true, cancelable: true, ctrlKey: true });
    let leftAlone: boolean | null = null;
    document.body.addEventListener(
      "click",
      (event) => {
        leftAlone = !event.defaultPrevented;
        event.preventDefault();
      },
      { once: true },
    );
    link.dispatchEvent(modified);
    expect(leftAlone).toBe(true);
    expect(navigate).toHaveBeenCalledTimes(1);
    svelte.unmount(component!);
    component = null;
    document.body.innerHTML = "";

    await mountSettings(false);
    expect(document.querySelector("a.admin")).toBeNull();
  });
});
