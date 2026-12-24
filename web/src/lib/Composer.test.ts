/* The composer's reasoning control follows the model's shape —
 * `switch` renders a "Reasoning" checkbox over off/on, `dial` a select over
 * the row's levels with the default selected (aria-label "Reasoning effort",
 * visible text "Reasoning" AFTER the control since M4), `none` (and a gone
 * row) nothing at all. The real Composer is mounted into jsdom;
 * its props object is a Svelte state proxy so the $bindable level can be
 * read back after a change, the way a parent's bind: would see it. The
 * level is per-model state: unlike Streaming it must
 * never be persisted as an account default.
 *
 * In a project chat the paperclip is a menu (From this device, From
 * project files); drops, pastes and device picks become project files in
 * Uploads/ through the Files page's upload queue and are then attached,
 * with the clash strip, the chip states (ready, saved, failed), the live
 * region's events and the focus handoffs pinned below. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
// @ts-expect-error -- svelte/internal/client is untyped
import { proxy } from "svelte/internal/client";
import type {
  CheckPlan,
  FileEntry,
  FileVersion,
  FolderEntry,
  FolderListing,
  ReasoningConfig,
  UploadResult,
} from "./api";
import { relativeTime } from "./time";

const state = vi.hoisted(() => ({ saved: [] as unknown[] }));

vi.mock("./toggles", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./toggles")>();
  return {
    ...actual,
    /* No /api/me, no storage: a synchronous seed and a recording save. */
    loadToggles: () => ({ stream: true }),
    saveToggles: (toggles: unknown) => {
      state.saved.push(toggles);
    },
  };
});

import Composer from "./Composer.svelte";
import * as queue from "./uploads.svelte";

const SWITCH: ReasoningConfig = { shape: "switch", levels: ["off", "on"], default: "off" };
const DIAL: ReasoningConfig = { shape: "dial", levels: ["low", "medium", "high"], default: "medium" };
const ALWAYS_ON: ReasoningConfig = { shape: "none", levels: ["on"], default: "on" };

interface Props {
  onsend: () => void;
  reasoning: ReasoningConfig | null;
  reasoningLevel: string | null;
  busy?: boolean;
  automatic?: string | null;
  oncancel?: () => void;
  value?: string;
}

let component: Record<string, unknown> | null = null;

/* The proxy makes the props reactive AND bindable: Svelte's prop runtime
 * writes a $bindable back into a state-proxied props object, so
 * `props.reasoningLevel` is what a parent's bind:reasoningLevel would hold. */
function mountComposer(props: Omit<Props, "onsend"> & Partial<Pick<Props, "onsend">>): Props {
  const bound: Props = proxy({ onsend: vi.fn(), ...props });
  component = mount(Composer, { target: document.body, props: bound });
  flushSync();
  return bound;
}

function checkboxes(): HTMLInputElement[] {
  return Array.from(document.querySelectorAll<HTMLInputElement>('.toggles input[type="checkbox"]'));
}

function labelOf(input: HTMLInputElement): string {
  return input.closest("label")?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

function reasoningCheckbox(): HTMLInputElement | null {
  return checkboxes().find((input) => labelOf(input) === "Reasoning") ?? null;
}

function effortSelect(): HTMLSelectElement | null {
  return document.querySelector<HTMLSelectElement>('select[aria-label="Reasoning effort"]');
}

function togglesText(): string {
  return document.querySelector(".toggles")?.textContent?.replace(/\s+/g, " ").trim() ?? "";
}

beforeEach(() => {
  document.body.innerHTML = "";
  state.saved = [];
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("Composer reasoning control", () => {
  it("switch: a Reasoning checkbox bound to off/on, never persisted as a default", () => {
    const props = mountComposer({ reasoning: SWITCH, reasoningLevel: "off" });
    const box = reasoningCheckbox();
    if (box === null) throw new Error("no Reasoning checkbox");
    expect(box.checked).toBe(false);
    expect(effortSelect()).toBeNull();
    /* Reasoning + Streaming (M5.2 retired Longer responses with the second cap). */
    expect(checkboxes().map(labelOf)).toEqual(["Reasoning", "Streaming"]);

    box.click();
    flushSync();
    expect(props.reasoningLevel).toBe("on");
    expect(box.checked).toBe(true);
    box.click();
    flushSync();
    expect(props.reasoningLevel).toBe("off");
    expect(box.checked).toBe(false);
    /* The level is per-model state: no account-default save. */
    expect(state.saved).toEqual([]);

    /* Control: a Streaming flip IS persisted, and carries no reasoning key. */
    const streaming = checkboxes().find((input) => labelOf(input) === "Streaming");
    if (streaming === undefined) throw new Error("no Streaming checkbox");
    streaming.click();
    flushSync();
    expect(state.saved).toEqual([{ stream: false }]);
  });

  it("switch: seeded at on renders checked", () => {
    mountComposer({ reasoning: SWITCH, reasoningLevel: "on" });
    expect(reasoningCheckbox()?.checked).toBe(true);
  });

  it("dial: a Reasoning effort select over the levels, in order, with the default selected", () => {
    const props = mountComposer({ reasoning: DIAL, reasoningLevel: null });
    const select = effortSelect();
    if (select === null) throw new Error("no effort select");
    expect(Array.from(select.options).map((option) => option.value)).toEqual([
      "low",
      "medium",
      "high",
    ]);
    /* Unseeded (null) shows the row's default without writing anything. */
    expect(select.value).toBe("medium");
    expect(props.reasoningLevel).toBeNull();
    expect(reasoningCheckbox()).toBeNull();
    /* Control THEN label — the select is the label's first child and the
     * visible text is the short "Reasoning"; the fuller name is aria only. */
    const label = select.closest("label");
    if (label === null) throw new Error("select not inside its label");
    expect(label.firstElementChild).toBe(select);
    /* The label's OWN text (the options' text is the select's). */
    const ownText = Array.from(label.childNodes)
      .filter((node) => node.nodeType === Node.TEXT_NODE)
      .map((node) => node.textContent)
      .join("")
      .replace(/\s+/g, " ")
      .trim();
    expect(ownText).toBe("Reasoning");
    expect(label.lastChild?.nodeType).toBe(Node.TEXT_NODE);
    expect(label.lastChild?.textContent?.trim()).toBe("Reasoning");

    select.value = "low";
    select.dispatchEvent(new Event("change", { bubbles: true }));
    flushSync();
    expect(props.reasoningLevel).toBe("low");
    expect(select.value).toBe("low");
    expect(state.saved).toEqual([]);
  });

  it("dial: a seeded level is the one selected; a level the row lacks shows the default", () => {
    mountComposer({ reasoning: DIAL, reasoningLevel: "high" });
    expect(effortSelect()?.value).toBe("high");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    /* A stale level (a reclassified row): the default, never a blank select. */
    mountComposer({ reasoning: DIAL, reasoningLevel: "on" });
    expect(effortSelect()?.value).toBe("medium");
  });

  it("none and a gone row: no reasoning control at all", () => {
    mountComposer({ reasoning: ALWAYS_ON, reasoningLevel: "on" });
    expect(reasoningCheckbox()).toBeNull();
    expect(effortSelect()).toBeNull();
    expect(checkboxes().map(labelOf)).toEqual(["Streaming"]);
    expect(togglesText()).not.toContain("Reasoning");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    mountComposer({ reasoning: null, reasoningLevel: null });
    expect(reasoningCheckbox()).toBeNull();
    expect(effortSelect()).toBeNull();
    expect(togglesText()).not.toContain("Reasoning");
  });

  it("the control follows a config change (the new-chat picker switching models)", () => {
    const props = mountComposer({ reasoning: DIAL, reasoningLevel: "high" });
    expect(effortSelect()).not.toBeNull();
    props.reasoning = SWITCH;
    props.reasoningLevel = "off";
    flushSync();
    expect(effortSelect()).toBeNull();
    expect(reasoningCheckbox()?.checked).toBe(false);
    props.reasoning = ALWAYS_ON;
    props.reasoningLevel = "on";
    flushSync();
    expect(reasoningCheckbox()).toBeNull();
    expect(effortSelect()).toBeNull();
  });

  it("has no Longer responses toggle (M5.2: one output cap, nothing to select)", () => {
    mountComposer({ reasoning: null, reasoningLevel: null });
    expect(togglesText()).not.toContain("Longer responses");
    expect(togglesText()).not.toContain("Allow longer");
    expect(checkboxes().map(labelOf)).toEqual(["Streaming"]);
  });

  it("waits out a generation like the other toggles", () => {
    mountComposer({ reasoning: DIAL, reasoningLevel: "medium", busy: true });
    expect(effortSelect()?.disabled).toBe(true);
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    mountComposer({ reasoning: SWITCH, reasoningLevel: "off", busy: true });
    expect(reasoningCheckbox()?.disabled).toBe(true);
  });
});

describe("Composer attach button", () => {
  it("draws the paperclip as an inline SVG, not an emoji; the aria-label stays", () => {
    mountComposer({ reasoning: null, reasoningLevel: null });
    const button = document.querySelector<HTMLButtonElement>('button[aria-label="Attach files"]');
    if (button === null) throw new Error("no attach button");
    expect(button.querySelector('svg[data-icon="paperclip"][aria-hidden="true"]')).not.toBeNull();
    expect(button.textContent?.trim()).toBe("");
    expect(button.innerHTML).not.toContain("\u{1F4CE}");
  });
});

describe("Enter", () => {
  function textarea(): HTMLTextAreaElement {
    const el = document.querySelector<HTMLTextAreaElement>("textarea");
    if (!el) throw new Error("no textarea");
    return el;
  }

  function type(text: string): void {
    const el = textarea();
    el.value = text;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
  }

  function press(init: KeyboardEventInit): KeyboardEvent {
    const event = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true, ...init });
    textarea().dispatchEvent(event);
    flushSync();
    return event;
  }

  it("a bare Enter inserts a newline and never sends", () => {
    const props = mountComposer({ reasoning: null, reasoningLevel: null });
    type("hello");
    const event = press({});
    expect(props.onsend).not.toHaveBeenCalled();
    /* Not prevented: the textarea keeps its default, the newline. */
    expect(event.defaultPrevented).toBe(false);
    expect(press({ shiftKey: true }).defaultPrevented).toBe(false);
    expect(props.onsend).not.toHaveBeenCalled();
  });

  it("Ctrl+Enter and Cmd+Enter send when there is something to send", () => {
    const props = mountComposer({ reasoning: null, reasoningLevel: null });
    /* Empty: the chord is swallowed but nothing is sent. */
    expect(press({ ctrlKey: true }).defaultPrevented).toBe(true);
    expect(props.onsend).not.toHaveBeenCalled();
    type("hello");
    expect(press({ ctrlKey: true }).defaultPrevented).toBe(true);
    expect(props.onsend).toHaveBeenCalledTimes(1);
    press({ metaKey: true });
    expect(props.onsend).toHaveBeenCalledTimes(2);
    /* Mid-composition (an IME's Enter) is never a send. */
    press({ ctrlKey: true, isComposing: true });
    expect(props.onsend).toHaveBeenCalledTimes(2);
  });
});

describe("while an automatic reply holds the chat", () => {
  const HINT = "Answering Planner's question — Stop it to send your message.";

  function textarea(): HTMLTextAreaElement {
    return document.querySelector<HTMLTextAreaElement>("textarea")!;
  }

  function type(text: string): void {
    textarea().value = text;
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
  }

  it("the box stays open for typing; Send stays, greyed and saying why, with Stop beside it", () => {
    const props = mountComposer({ reasoning: SWITCH, reasoningLevel: "off", busy: true, automatic: HINT, oncancel: vi.fn() });
    expect(textarea().disabled).toBe(false);
    expect(textarea().placeholder).toBe("Message");
    expect(reasoningCheckbox()?.disabled).toBe(false);
    const send = document.querySelector<HTMLButtonElement>("button.send:not(.cancel)")!;
    expect(send.textContent?.trim()).toBe("Send");
    /* Greyed but focusable: aria-disabled, never the disabled attribute. */
    expect(send.getAttribute("aria-disabled")).toBe("true");
    expect(send.disabled).toBe(false);
    const hint = document.getElementById(send.getAttribute("aria-describedby")!);
    expect(hint?.textContent).toBe(HINT);
    expect(hint?.classList.contains("hold-hint")).toBe(true);
    const stop = document.querySelector<HTMLButtonElement>("button.send.cancel")!;
    expect(stop.textContent?.trim()).toBe("Stop");
    stop.click();
    expect(props.oncancel).toHaveBeenCalledTimes(1);
  });

  it("nothing sends: not the greyed button, not Ctrl+Enter", () => {
    const props = mountComposer({ reasoning: null, reasoningLevel: null, busy: true, automatic: HINT, oncancel: vi.fn() });
    type("Ask Planner too");
    document.querySelector<HTMLButtonElement>("button.send:not(.cancel)")!.click();
    const chord = new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true });
    textarea().dispatchEvent(chord);
    flushSync();
    expect(props.onsend).not.toHaveBeenCalled();
    expect(textarea().value).toBe("Ask Planner too");
  });

  it("control: the user's own reply locks the box, and Send turns into Stop", () => {
    mountComposer({ reasoning: null, reasoningLevel: null, busy: true, automatic: null, oncancel: vi.fn() });
    expect(textarea().disabled).toBe(true);
    expect(document.querySelector("button.send:not(.cancel)")).toBeNull();
    expect(document.querySelector(".hold-hint")).toBeNull();
  });

  it("once the automatic reply ends, Send works again", () => {
    const props = mountComposer({ reasoning: null, reasoningLevel: null, busy: true, automatic: HINT, oncancel: vi.fn() });
    type("Ask Planner too");
    props.busy = false;
    props.automatic = null;
    flushSync();
    const send = document.querySelector<HTMLButtonElement>("button.send")!;
    expect(send.getAttribute("aria-disabled")).toBeNull();
    send.click();
    expect(props.onsend).toHaveBeenCalledTimes(1);
  });
});

/* ---- a project chat ------------------------------------------------------- */

/* The project composer against a scripted server, through the real upload
 * queue (emptied after each test): fetch answers storage, files/check,
 * folder creation, the attach POST and the picker's listing; a fake XHR
 * stands in for the uploads, answered by each test. */
describe("Composer in a project chat", () => {
  type CheckBody = { folder_id: string | null; dirs: string[]; files: Array<{ dir: string; name: string }> };

  const THREE_DAYS_AGO = new Date(Date.now() - 3 * 86400000).toISOString();

  let mounted: Record<string, unknown> | null = null;
  let fetches: Array<{ path: string; method: string; body: Record<string, unknown> | null }>;
  let plan: (body: CheckBody) => CheckPlan;
  let attachReply: (fileId: string) => { status: number; body: unknown };
  /* Holds attach answers until released (null = answer at once). */
  let attachHold: Promise<void> | null;
  let readers: Record<string, Partial<FileVersion>>;
  let listings: Record<string, FolderListing>;
  let xhrs: ProjectXHR[];
  let heard: string[];
  let observer: MutationObserver | null = null;

  function version(name: string): FileVersion {
    return {
      id: `v-${name}`,
      number: 1,
      size: 4,
      action: "uploaded",
      restored_from: null,
      created_at: THREE_DAYS_AGO,
      reader: "text",
      reader_note: null,
      format: "Text",
      text_encoding: "utf-8",
      text_chars: 4,
      pdf_pages: null,
      image_width: null,
      image_height: null,
      same_as_current: true,
      frees_bytes: 0,
      ...readers[name],
    };
  }

  function fileEntry(name: string): FileEntry {
    return {
      id: `f-${name}`,
      kind: "file",
      name,
      parent_id: "d-Uploads",
      created_at: THREE_DAYS_AGO,
      updated_at: THREE_DAYS_AGO,
      size: 2150,
      version_count: 1,
      latest: version(name),
    };
  }

  function folderEntry(name: string): FolderEntry {
    return {
      id: `d-${name}`,
      kind: "folder",
      name,
      parent_id: null,
      created_at: THREE_DAYS_AGO,
      updated_at: THREE_DAYS_AGO,
      child_count: 0,
    };
  }

  function attached(name: string, extra: Partial<UploadResult> = {}): UploadResult {
    return {
      id: `a-${name}`,
      kind: "text",
      filename: `Uploads/${name}`,
      mime: "text/plain",
      size: 4,
      source_id: null,
      page: null,
      token_estimate: 1,
      context_length: 32768,
      project: { project_id: "p1", file_id: `f-${name}`, number: 1, latest: 1, newer: false },
      ...extra,
    };
  }

  class ProjectXHR {
    url = "";
    headers: Record<string, string> = {};
    status = 0;
    responseType = "";
    responseText = "";
    aborted = false;
    upload: { onprogress?: (event: ProgressEvent) => void; onload?: () => void } = {};
    onload: (() => void) | null = null;
    onerror: (() => void) | null = null;
    ontimeout: (() => void) | null = null;
    onabort: (() => void) | null = null;
    constructor() {
      xhrs.push(this);
    }
    open(_method: string, url: string): void {
      this.url = url;
    }
    setRequestHeader(name: string, value: string): void {
      this.headers[name.toLowerCase()] = value;
    }
    getResponseHeader(): string | null {
      return null;
    }
    send(): void {}
    abort(): void {
      this.aborted = true;
      this.onabort?.();
    }
    get name(): string {
      return decodeURIComponent(this.headers["x-bungalow-filename"]);
    }
    get folder(): string | null {
      return new URL(this.url, "http://x").searchParams.get("folder_id");
    }
    respond(status: number, body: unknown): void {
      this.status = status;
      this.responseText = JSON.stringify(body);
      this.onload?.();
    }
    ok(stored = this.name): void {
      this.upload.onload?.();
      this.respond(201, { outcome: "created", deduped: false, entry: fileEntry(stored) });
    }
  }

  beforeEach(() => {
    fetches = [];
    xhrs = [];
    readers = {};
    heard = [];
    listings = {};
    plan = (body) => ({
      dirs: body.dirs.map(() => ({ state: "exists" as const, existing: folderEntry("Uploads") })),
      files: body.files.map(() => ({ state: "new" as const })),
      new_entries: body.files.length,
      project_entries: 3,
    });
    attachReply = (fileId) => ({ status: 201, body: attached(fileId.slice(2)) });
    attachHold = null;
    vi.stubGlobal("XMLHttpRequest", ProjectXHR);
    vi.stubGlobal("fetch", async (path: string, init: RequestInit = {}) => {
      const method = (init.method ?? "GET").toUpperCase();
      const body = init.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : null;
      fetches.push({ path, method, body });
      const json = (status: number, value: unknown) =>
        ({
          ok: status < 400,
          status,
          statusText: String(status),
          headers: { get: () => null },
          json: async () => value,
        }) as unknown as Response;
      if (path === "/api/storage") {
        return json(200, {
          used_bytes: 0,
          quota_bytes: 1024 ** 3,
          file_max_bytes: 1024 ** 3,
          low_disk: false,
          person_entries: 0,
          person_entries_max: 50000,
          project_entries_max: 5000,
          depth_max: 16,
          batch_max: 500,
        });
      }
      if (path.endsWith("/files/check")) return json(200, plan(body as unknown as CheckBody));
      if (path.endsWith("/folders") && method === "POST") {
        const name = String(body?.name);
        return json(200, folderEntry(body?.on_conflict === "keep_both" ? `${name} (2)` : name));
      }
      const attach = /\/files\/([^/]+)\/versions\/[^/]+\/attach$/.exec(path);
      if (attach !== null) {
        if (attachHold !== null) await attachHold;
        const reply = attachReply(decodeURIComponent(attach[1]));
        return json(reply.status, reply.status < 400 ? reply.body : { detail: reply.body });
      }
      const listing = /\/folders\/([^/]+)$/.exec(path);
      if (listing !== null && listings[listing[1]] !== undefined) return json(200, listings[listing[1]]);
      return json(404, { detail: "no route" });
    });
  });

  afterEach(async () => {
    observer?.disconnect();
    observer = null;
    if (mounted !== null) unmount(mounted);
    mounted = null;
    for (const item of queue.uploads.items) queue.cancel(item.key);
    /* The pump hears its aborted upload, then every batch can go. */
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (const batch of [...queue.uploads.batches]) queue.dismiss(batch.id);
    expect(queue.uploads.batches).toHaveLength(0);
    document.body.innerHTML = "";
    vi.unstubAllGlobals();
  });

  interface ProjectProps {
    onsend: () => void;
    attachments: UploadResult[];
    vision: boolean;
    project: { projectId: string; target: { conversation_id: string } | { endpoint_id: string; model: string } } | null;
    value: string;
    uploadTarget: { endpoint_id: string; model: string } | null;
  }

  function mountProject(props: Partial<ProjectProps> = {}): ProjectProps {
    const bound: ProjectProps = proxy({
      onsend: vi.fn(),
      attachments: [],
      vision: false,
      project: { projectId: "p1", target: { conversation_id: "c1" } },
      value: "",
      /* As ChatView passes it: the Simple target is there, and unused. */
      uploadTarget: { endpoint_id: "e1", model: "m1" },
      reasoning: null,
      reasoningLevel: null,
      ...props,
    });
    mounted = mount(Composer, { target: document.body, props: bound as never });
    flushSync();
    /* Every announcement, to show none is progress. */
    const region = document.querySelector(".composer [aria-live]");
    if (region !== null) {
      observer = new MutationObserver((records) => {
        for (const record of records) if (record.oldValue) heard.push(record.oldValue);
        heard.push(region.textContent ?? "");
      });
      observer.observe(region, { childList: true, characterData: true, characterDataOldValue: true, subtree: true });
    }
    return bound;
  }

  function dropOn(files: File[], folders: string[] = []): void {
    const items = [
      ...folders.map((name) => ({ kind: "file", webkitGetAsEntry: () => ({ isDirectory: true, name }), getAsFile: () => null })),
      ...files.map((file) => ({
        kind: "file",
        webkitGetAsEntry: () => ({ isDirectory: false, name: file.name }),
        getAsFile: () => file,
      })),
    ];
    const event = new Event("drop", { bubbles: true, cancelable: true });
    Object.defineProperty(event, "dataTransfer", { value: { items, files, types: ["Files"] } });
    document.querySelector(".composer")!.dispatchEvent(event);
    flushSync();
  }

  function paste(files: File[]): void {
    const event = new Event("paste", { bubbles: true, cancelable: true });
    Object.defineProperty(event, "clipboardData", { value: { files, items: [], getData: () => "" } });
    document.querySelector("textarea")!.dispatchEvent(event);
    flushSync();
  }

  function file(name: string, size = 4): File {
    return new File(["x".repeat(size)], name);
  }

  function chips(): HTMLElement[] {
    return [...document.querySelectorAll<HTMLElement>(".chips li")];
  }

  function chipOf(name: string): HTMLElement | undefined {
    return chips().find((chip) => chip.querySelector(".name")?.textContent === name);
  }

  function live(): string {
    return document.querySelector(".composer [aria-live]")?.textContent ?? "";
  }

  function sendButton(): HTMLButtonElement {
    return document.querySelector<HTMLButtonElement>("button.send")!;
  }

  function attachButton(): HTMLButtonElement {
    return document.querySelector<HTMLButtonElement>('button[aria-label="Attach files"]')!;
  }

  function press(button: HTMLElement | null | undefined): void {
    if (!button) throw new Error("no such button");
    button.focus();
    button.click();
    flushSync();
  }

  function stripButton(label: string): HTMLButtonElement | undefined {
    return [...document.querySelectorAll<HTMLButtonElement>(".attach-strip button")].find(
      (button) => button.textContent?.trim() === label,
    );
  }

  function stripButtons(): string[] {
    return [...document.querySelectorAll(".attach-strip button")].map((button) => button.textContent?.trim() ?? "");
  }

  function attaches() {
    return fetches.filter((call) => call.path.endsWith("/attach"));
  }

  it("the paperclip is a menu: From this device (no accept; a described no-vision hint) and From project files", async () => {
    const props = mountProject();
    const button = attachButton();
    expect(button.querySelector('svg[data-icon="paperclip"]')).not.toBeNull();
    expect(document.querySelector('input[type="file"]')?.hasAttribute("accept")).toBe(false);
    expect(button.getAttribute("aria-expanded")).toBe("false");
    press(button);
    expect(button.getAttribute("aria-expanded")).toBe("true");
    const menu = document.getElementById(button.getAttribute("aria-controls") ?? "")!;
    expect(menu.closest(".attach-menu")).not.toBeNull();
    const items = [...menu.querySelectorAll<HTMLButtonElement>("button")];
    expect(items.map((item) => item.textContent?.trim())).toEqual(["From this device", "From project files"]);
    const hint = document.getElementById(items[0].getAttribute("aria-describedby") ?? "");
    expect(hint?.textContent).toBe("Images and PDFs can't be attached with this model.");
    /* Escape closes it and focus goes back to the button. */
    items[1].focus();
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    flushSync();
    expect(button.getAttribute("aria-expanded")).toBe("false");
    expect(document.getElementById(button.getAttribute("aria-controls") ?? "")).toBeNull();
    expect(document.activeElement).toBe(button);
    /* Focus leaving it closes it too. */
    press(button);
    document.querySelector("textarea")!.focus();
    flushSync();
    expect(button.getAttribute("aria-expanded")).toBe("false");
    /* A model that sees images: no hint. From this device opens the picker input. */
    props.vision = true;
    flushSync();
    press(button);
    const device = document.querySelector<HTMLButtonElement>(".attach-menu .menu button")!;
    expect(device.hasAttribute("aria-describedby")).toBe(false);
    const input = document.querySelector<HTMLInputElement>('input[type="file"]')!;
    const clicked = vi.spyOn(input, "click").mockImplementation(() => {});
    press(device);
    expect(clicked).toHaveBeenCalledTimes(1);
    expect(button.getAttribute("aria-expanded")).toBe("false");
    expect(document.activeElement).toBe(button);
  });

  it("a drop is planned into Uploads/ as a first batch, uploaded with progress, then attached for this chat — never the Simple upload", async () => {
    const props = mountProject();
    dropOn([file("notes.md")]);
    expect(chipOf("notes.md")?.querySelector(".meta")?.textContent).toBe("Preparing…");
    await vi.waitFor(() => expect(xhrs).toHaveLength(1));
    expect(fetches.find((call) => call.path.endsWith("/files/check"))).toEqual({
      path: "/api/projects/p1/files/check",
      method: "POST",
      body: { folder_id: null, dirs: ["Uploads"], files: [{ dir: "Uploads", name: "notes.md" }] },
    });
    expect(queue.uploads.batches.map((batch) => batch.first)).toEqual([true]);
    expect(xhrs[0].folder).toBe("d-Uploads");
    expect(sendButton().disabled).toBe(true);
    xhrs[0].upload.onprogress!({ loaded: 2, total: 4, lengthComputable: true } as ProgressEvent);
    flushSync();
    const bar = chipOf("notes.md")!.querySelector<HTMLElement>('[role="progressbar"]')!;
    expect(bar.getAttribute("aria-valuenow")).toBe("50");
    expect(bar.getAttribute("aria-label")).toBe("Uploading notes.md");
    expect(bar.querySelector<HTMLElement>(".fill")!.style.width).toBe("50%");
    expect(chipOf("notes.md")!.textContent).toContain("50%");
    expect(live()).toBe("Uploading notes.md to Uploads.");
    xhrs[0].ok();
    await vi.waitFor(() => expect(props.attachments).toHaveLength(1));
    expect(attaches()).toEqual([
      {
        path: "/api/projects/p1/files/f-notes.md/versions/v-notes.md/attach",
        method: "POST",
        body: { conversation_id: "c1" },
      },
    ]);
    expect(fetches.some((call) => call.path === "/api/attachments")).toBe(false);
    await vi.waitFor(() => expect(live()).toBe("notes.md attached."));
    expect(heard.length).toBeGreaterThan(0);
    for (const said of heard) expect(said).not.toMatch(/\d%/);
    /* The ready chip: the file's name, its path as the title, where it came from. */
    const chip = chipOf("notes.md")!;
    expect(chip.querySelector(".name")?.getAttribute("title")).toBe("Uploads/notes.md");
    expect(chip.querySelector('svg[data-icon="folder"]')).not.toBeNull();
    expect(chip.querySelector(".sr-only")?.textContent).toBe("From project files");
    /* Settled and attached: the batch leaves the queue, so the Files tab never lists it. */
    await vi.waitFor(() => expect(queue.uploads.batches).toHaveLength(0));
    props.value = "see attached";
    flushSync();
    expect(sendButton().disabled).toBe(false);
  });

  it("clashes are asked in one strip under the chips before their bytes go; the hint says what Skip does; focus moves on, then to the message", async () => {
    plan = (body) => ({
      dirs: [{ state: "exists" as const, existing: folderEntry("Uploads") }],
      files: body.files.map((f) =>
        f.name === "c.md"
          ? { state: "new" as const }
          : f.name === "notes"
            ? { state: "conflict" as const, existing: folderEntry("notes") }
            : { state: "conflict" as const, existing: fileEntry(f.name) },
      ),
      new_entries: 1,
      project_entries: 3,
    });
    mountProject();
    dropOn([file("a.md"), file("b.md"), file("notes"), file("c.md")]);
    await vi.waitFor(() => expect(document.querySelector(".attach-strip")).not.toBeNull());
    const question = () => document.querySelector<HTMLElement>(".attach-strip p");
    expect(question()?.textContent).toBe(
      `“a.md” already exists in All files › Uploads (2.1 KB, ${relativeTime(THREE_DAYS_AGO)}).`,
    );
    expect(stripButtons()).toEqual(["Replace", "Keep both", "Skip"]);
    expect(document.querySelector(".attach-strip label")?.textContent?.trim()).toBe("Do the same for the other 2");
    expect(document.querySelector(".attach-strip .hint.host")?.textContent).toBe(
      "Skip attaches nothing. To attach the “a.md” already in Uploads, use From project files.",
    );
    /* The strip sits under the chip list, not inside a chip. */
    expect(document.querySelector(".chips .attach-strip")).toBeNull();
    expect(chipOf("a.md")?.querySelector(".meta")?.textContent).toBe("Already in Uploads");
    await vi.waitFor(() => expect(heard.join(" ")).toContain("“a.md” already exists in Uploads."));
    /* Only the new file's bytes have gone. */
    expect(xhrs.map((xhr) => xhr.name)).toEqual(["c.md"]);
    expect(sendButton().disabled).toBe(true);
    press(stripButton("Keep both"));
    await vi.waitFor(() => expect(document.activeElement).toBe(question()));
    expect(question()?.textContent).toMatch(/^“b\.md” already exists/);
    expect(document.querySelector(".attach-strip .hint:not(.host)")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Replace doesn't apply to it; Keep both and Skip do.",
    );
    press(stripButton("Replace"));
    await vi.waitFor(() => expect(question()?.textContent).toBe("A folder named “notes” already exists in All files › Uploads."));
    expect(stripButtons()).toEqual(["Keep both", "Skip"]);
    expect(document.querySelector(".attach-strip .hint.host")?.textContent).toBe("Skip attaches nothing.");
    press(stripButton("Skip"));
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector("textarea")));
    expect(document.querySelector(".attach-strip")).toBeNull();
    /* Skip attaches nothing: its chip goes, and nothing asks to attach it. */
    expect(chipOf("notes")).toBeUndefined();
    const policies = queue.uploads.items.map((item) => [item.name, item.state, item.onConflict]);
    expect(policies).toEqual(
      expect.arrayContaining([
        ["a.md", expect.any(String), "keep_both"],
        ["b.md", expect.any(String), "replace"],
        ["notes", "skipped", "ask"],
      ]),
    );
    while (xhrs.some((xhr) => xhr.status === 0)) {
      xhrs.find((xhr) => xhr.status === 0)!.ok();
      await new Promise((resolve) => setTimeout(resolve, 0));
    }
    await vi.waitFor(() => expect(attaches()).toHaveLength(3));
    expect(attaches().some((call) => call.path.includes("f-notes"))).toBe(false);
  });

  it("Do the same for the other N answers the rest of the drop at once", async () => {
    plan = (body) => ({
      dirs: [{ state: "exists" as const, existing: folderEntry("Uploads") }],
      files: body.files.map((f) => ({ state: "conflict" as const, existing: fileEntry(f.name) })),
      new_entries: 0,
      project_entries: 3,
    });
    mountProject();
    dropOn([file("a.md"), file("b.md"), file("c.md")]);
    await vi.waitFor(() => expect(document.querySelector(".attach-strip")).not.toBeNull());
    document.querySelector<HTMLInputElement>(".attach-strip input[type=checkbox]")!.click();
    flushSync();
    press(stripButton("Skip"));
    await vi.waitFor(() => expect(document.querySelector(".attach-strip")).toBeNull());
    await vi.waitFor(() => expect(chips()).toHaveLength(0));
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector("textarea")));
    /* All three skipped: nothing sent, nothing attached, and the batch is gone. */
    expect(xhrs).toHaveLength(0);
    expect(attaches()).toHaveLength(0);
    await vi.waitFor(() => expect(queue.uploads.batches).toHaveLength(0));
  });

  it("a file named Uploads in the way is asked about like any clash: Keep both plans into “Uploads (2)” and attaches; Skip sends nothing", async () => {
    plan = (body) =>
      body.dirs.length > 0
        ? {
            dirs: body.dirs.map(() => ({ state: "conflict" as const, existing: fileEntry("Uploads") })),
            files: body.files.map(() => ({ state: "blocked" as const })),
            new_entries: 0,
            project_entries: 3,
          }
        : { dirs: [], files: body.files.map(() => ({ state: "new" as const })), new_entries: 1, project_entries: 3 };
    const props = mountProject();
    dropOn([file("notes.md")]);
    await vi.waitFor(() => expect(document.querySelector(".attach-strip")).not.toBeNull());
    expect(document.querySelector(".attach-strip p")?.textContent).toBe("A file named “Uploads” already exists in All files.");
    expect(stripButtons()).toEqual(["Keep both", "Skip"]);
    expect(document.querySelector(".attach-strip .hint.host")?.textContent).toBe("Skip attaches nothing.");
    expect(chipOf("notes.md")?.querySelector(".meta")?.textContent).toBe("Waiting for your choice");
    expect(sendButton().disabled).toBe(true);
    press(stripButton("Keep both"));
    await vi.waitFor(() => expect(xhrs).toHaveLength(1));
    expect(fetches.filter((call) => call.path.endsWith("/folders") && call.method === "POST").map((call) => call.body)).toEqual([
      { parent_id: null, name: "Uploads", on_conflict: "keep_both" },
    ]);
    expect(xhrs[0].folder).toBe("d-Uploads (2)");
    xhrs[0].ok();
    await vi.waitFor(() => expect(props.attachments.map((row) => row.id)).toEqual(["a-notes.md"]));

    unmount(mounted!);
    mounted = null;
    document.body.innerHTML = "";
    mountProject();
    dropOn([file("other.md")]);
    await vi.waitFor(() => expect(document.querySelector(".attach-strip")).not.toBeNull());
    press(stripButton("Skip"));
    await vi.waitFor(() => expect(chipOf("other.md")).toBeUndefined());
    expect(xhrs).toHaveLength(1);
    expect(attaches()).toHaveLength(1);
  });

  it("what can't be attached is still saved: a neutral chip and no attach request; an attach refusal is worded from its numbers", async () => {
    readers["data.zip"] = { reader: "stored", reader_note: "archive", format: "ZIP" };
    readers["photo.png"] = { reader: "image", format: "PNG" };
    attachReply = () => ({
      status: 422,
      body: { error: "too_big_for_model", tokens: 41200, room: 28672, context_length: 32768, reserved: 4096, message: "Too big." },
    });
    mountProject({ vision: false });
    dropOn([file("data.zip"), file("photo.png"), file("big.md")]);
    for (let n = 1; n <= 3; n++) {
      await vi.waitFor(() => expect(xhrs).toHaveLength(n));
      xhrs[n - 1].ok();
    }
    await vi.waitFor(() => expect(document.querySelectorAll(".chip-saved")).toHaveLength(3));
    const said = (name: string) => chipOf(name)?.querySelector(".meta")?.textContent;
    expect(said("data.zip")).toBe("Saved to Uploads — not attached: no model can read this kind of file.");
    expect(said("photo.png")).toBe("Saved to Uploads — not attached: this model can't see images.");
    expect(said("big.md")).toBe(
      "Saved to Uploads — not attached: too big for this model: about 41,200 tokens; it has room for 28,672 (a 32,768-token context less 4,096 for the reply).",
    );
    for (const name of ["data.zip", "photo.png", "big.md"]) {
      const chip = chipOf(name)!;
      expect(chip.classList.contains("failed")).toBe(false);
      /* The live region is the one voice; the chip's words are plain text. */
      expect(chip.querySelector('[role="status"], [role="alert"]')).toBeNull();
      expect(chip.querySelector(`button[aria-label="Dismiss ${name}"]`)).not.toBeNull();
      expect(chip.querySelector('svg[data-icon="folder"]')).not.toBeNull();
    }
    /* The reader and vision are judged here; only the text went to the server. */
    expect(attaches().map((call) => call.path)).toEqual(["/api/projects/p1/files/f-big.md/versions/v-big.md/attach"]);
    await vi.waitFor(() => expect(live()).toMatch(/^big\.md saved to Uploads, not attached: too big for this model/));
    await vi.waitFor(() => expect(queue.uploads.batches).toHaveLength(0));
    /* Dismiss hands focus to the next chip's ×. */
    press(chipOf("data.zip")!.querySelector<HTMLElement>(".x"));
    await vi.waitFor(() => expect(chipOf("data.zip")).toBeUndefined());
    await vi.waitFor(() => expect(document.activeElement).toBe(chipOf("photo.png")!.querySelector(".x")));
  });

  it("a stored name that differs is the one the chip names", async () => {
    readers["notes (2).md"] = { reader: "stored", reader_note: "binary" };
    mountProject();
    dropOn([file("notes.md")]);
    await vi.waitFor(() => expect(xhrs).toHaveLength(1));
    xhrs[0].ok("notes (2).md");
    await vi.waitFor(() => expect(document.querySelector(".chip-saved")).not.toBeNull());
    expect(chipOf("notes.md")?.querySelector(".meta")?.textContent).toBe(
      "Saved to Uploads as “notes (2).md” — not attached: no model can read this kind of file.",
    );
  });

  it("a failed upload is the red chip, with Retry while the queue can send it again", async () => {
    const props = mountProject();
    dropOn([file("notes.md")]);
    await vi.waitFor(() => expect(xhrs).toHaveLength(1));
    xhrs[0].respond(500, { detail: "The disk is on fire." });
    await vi.waitFor(() => expect(chipOf("notes.md")?.classList.contains("failed")).toBe(true));
    const chip = chipOf("notes.md")!;
    expect(chip.querySelector(".meta")?.textContent).toBe("The disk is on fire.");
    expect(chip.querySelector('[role="alert"], [role="status"]')).toBeNull();
    expect(chip.querySelector('button[aria-label="Dismiss notes.md"]')).not.toBeNull();
    expect(live()).toBe("notes.md couldn't be uploaded: the disk is on fire.");
    expect(sendButton().disabled).toBe(true);
    /* Kept in the queue while it can still be retried. */
    expect(queue.uploads.batches).toHaveLength(1);
    press(chip.querySelector<HTMLElement>('button[aria-label="Retry notes.md"]'));
    await vi.waitFor(() => expect(xhrs).toHaveLength(2));
    /* The Retry button went; focus is on the chip's × now. */
    await vi.waitFor(() =>
      expect(document.activeElement).toBe(chipOf("notes.md")!.querySelector('button[aria-label="Cancel upload of notes.md"]')),
    );
    xhrs[1].ok();
    await vi.waitFor(() => expect(props.attachments).toHaveLength(1));
  });

  it("a dropped folder is refused on its chip and nothing is planned; files past the cap are refused at the drop", async () => {
    const props = mountProject();
    dropOn([], ["docs"]);
    await vi.waitFor(() => expect(chipOf("docs")).not.toBeUndefined());
    const chip = chipOf("docs")!;
    expect(chip.classList.contains("failed")).toBe(true);
    expect(chip.querySelector(".meta")?.textContent).toBe(
      "Folders can't be dropped here. Upload them on the project's Files tab.",
    );
    expect(chip.querySelector('[role="alert"]')).toBeNull();
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(fetches.filter((call) => call.path !== "/api/storage")).toEqual([]);
    expect(queue.uploads.batches).toHaveLength(0);
    props.attachments = ["1", "2", "3", "4", "5", "6", "7"].map((n) => attached(`${n}.md`));
    flushSync();
    dropOn([file("a.md"), file("b.md")]);
    expect(chipOf("b.md")?.querySelector(".meta")?.textContent).toBe("At most 8 attachments per message.");
    await vi.waitFor(() => expect(fetches.some((call) => call.path.endsWith("/files/check"))).toBe(true));
    expect(fetches.find((call) => call.path.endsWith("/files/check"))?.body?.files).toEqual([
      { dir: "Uploads", name: "a.md" },
    ]);
  });

  it("× on a project chip only forgets it (the file stays), and hands focus on", async () => {
    const props = mountProject({ attachments: [attached("a.md"), attached("b.md")] });
    const label = (name: string) => `Remove ${name} from this message; the file stays in the project`;
    const first = document.querySelector<HTMLButtonElement>(`button[aria-label="${label("a.md")}"]`);
    expect(first?.getAttribute("title")).toBe(label("a.md"));
    press(first);
    await vi.waitFor(() => expect(props.attachments.map((row) => row.id)).toEqual(["a-b.md"]));
    await vi.waitFor(() =>
      expect(document.activeElement).toBe(document.querySelector(`button[aria-label="${label("b.md")}"]`)),
    );
    press(document.querySelector<HTMLButtonElement>(`button[aria-label="${label("b.md")}"]`));
    await vi.waitFor(() => expect(document.activeElement).toBe(attachButton()));
    expect(fetches.filter((call) => call.method === "DELETE")).toEqual([]);
  });

  it("a pasted image the browser named image.png gets a name of its own; a named paste, or a drop, keeps its name", async () => {
    mountProject();
    paste([file("image.png")]);
    await vi.waitFor(() => expect(fetches.filter((call) => call.path.endsWith("/files/check"))).toHaveLength(1));
    const names = () =>
      fetches
        .filter((call) => call.path.endsWith("/files/check"))
        .flatMap((call) => (call.body?.files as Array<{ name: string }>).map((f) => f.name));
    expect(names()[0]).toMatch(/^Pasted image \d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2}\.png$/);
    expect(chips()[0].querySelector(".name")?.textContent).toBe(names()[0]);
    paste([file("diagram.png")]);
    dropOn([file("image.png")]);
    await vi.waitFor(() => expect(names()).toHaveLength(3));
    expect(names().slice(1)).toEqual(["diagram.png", "image.png"]);
  });

  it("a target change never cancels an upload; the attach goes for the target in force when it runs", async () => {
    const props = mountProject({ project: { projectId: "p1", target: { endpoint_id: "e1", model: "m1" } } });
    dropOn([file("notes.md")]);
    await vi.waitFor(() => expect(xhrs).toHaveLength(1));
    props.project = { projectId: "p1", target: { endpoint_id: "e2", model: "m2" } };
    flushSync();
    expect(xhrs[0].aborted).toBe(false);
    xhrs[0].ok();
    await vi.waitFor(() => expect(attaches()).toHaveLength(1));
    expect(attaches()[0].body).toEqual({ endpoint_id: "e2", model: "m2" });
  });

  it("a ready chip says its version above the first, and that a newer one exists whenever it does", () => {
    mountProject({
      attachments: [
        attached("a.md", {
          filename: "notes/a.md",
          token_estimate: 10,
          project: { project_id: "p1", file_id: "f-a.md", number: 3, latest: 5, newer: true },
        }),
        attached("b.md"),
      ],
    });
    const meta = (name: string) => chipOf(name)?.querySelector(".meta")?.textContent?.replace(/\s+/g, " ").trim();
    expect(meta("a.md")).toBe("4 B · ~10 tokens · version 3 · a newer version exists");
    expect(chipOf("a.md")?.querySelector(".newer")?.getAttribute("title")).toBe(
      "Version 3 will be sent; version 5 is in Files.",
    );
    expect(chipOf("a.md")?.querySelector(".name")?.getAttribute("title")).toBe("notes/a.md");
    expect(meta("b.md")).toBe("4 B · ~1 token");
  });

  it("leaving mid-upload keeps it going into Uploads/, unattached; a settled batch leaves the queue", async () => {
    mountProject();
    dropOn([file("notes.md")]);
    await vi.waitFor(() => expect(xhrs).toHaveLength(1));
    unmount(mounted!);
    mounted = null;
    expect(queue.uploads.batches).toHaveLength(1);
    expect(xhrs[0].aborted).toBe(false);
    xhrs[0].ok();
    await vi.waitFor(() => expect(queue.uploads.items[0].state).toBe("done"));
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(attaches()).toHaveLength(0);

    document.body.innerHTML = "";
    mountProject();
    dropOn([file("late.md")]);
    await vi.waitFor(() => expect(xhrs).toHaveLength(2));
    xhrs[1].respond(500, { detail: "boom" });
    await vi.waitFor(() => expect(chipOf("late.md")?.classList.contains("failed")).toBe(true));
    expect(queue.uploads.batches).toHaveLength(2);
    unmount(mounted!);
    mounted = null;
    expect(queue.uploads.batches.map((batch) => itemsIn(batch.id))).toEqual([["notes.md"]]);
  });

  function itemsIn(batchId: string): string[] {
    return queue.uploads.items.filter((item) => item.batchId === batchId).map((item) => item.name);
  }

  it("From project files: the picker in place, Attach adds a chip per file and focuses the message; Cancel returns to the menu button", async () => {
    listings.root = {
      folder: { id: null, name: null, path: [] },
      project_entries: 2,
      entries: [fileEntry("a.md"), fileEntry("b.md")],
    };
    const props = mountProject();
    press(attachButton());
    press([...document.querySelectorAll<HTMLButtonElement>(".attach-menu .menu button")][1]);
    await vi.waitFor(() => expect(document.querySelector(".project-picker")).not.toBeNull());
    await vi.waitFor(() => expect(document.activeElement?.textContent).toBe("Attach from project files"));
    await vi.waitFor(() => expect(document.querySelectorAll(".picker-row")).toHaveLength(2));
    for (const box of document.querySelectorAll<HTMLInputElement>(".picker-row input")) box.click();
    flushSync();
    press([...document.querySelectorAll<HTMLButtonElement>(".project-picker button")].find((b) => b.textContent === "Attach 2"));
    expect(document.querySelector(".project-picker")).toBeNull();
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector("textarea")));
    await vi.waitFor(() => expect(props.attachments.map((row) => row.id)).toEqual(["a-a.md", "a-b.md"]));
    expect(attaches().map((call) => call.body)).toEqual([{ conversation_id: "c1" }, { conversation_id: "c1" }]);
    press(attachButton());
    press([...document.querySelectorAll<HTMLButtonElement>(".attach-menu .menu button")][1]);
    await vi.waitFor(() => expect(document.querySelector(".project-picker")).not.toBeNull());
    press([...document.querySelectorAll<HTMLButtonElement>(".project-picker button")].find((b) => b.textContent === "Cancel"));
    await vi.waitFor(() => expect(document.activeElement).toBe(attachButton()));
    expect(document.querySelector(".project-picker")).toBeNull();
  });

  it("a file gone before its attach says so on its chip", async () => {
    listings.root = { folder: { id: null, name: null, path: [] }, project_entries: 1, entries: [fileEntry("gone.md")] };
    attachReply = () => ({ status: 404, body: "file not found" });
    mountProject();
    press(attachButton());
    press([...document.querySelectorAll<HTMLButtonElement>(".attach-menu .menu button")][1]);
    await vi.waitFor(() => expect(document.querySelectorAll(".picker-row")).toHaveLength(1));
    document.querySelector<HTMLInputElement>(".picker-row input")!.click();
    flushSync();
    press([...document.querySelectorAll<HTMLButtonElement>(".project-picker button")].find((b) => b.textContent === "Attach 1"));
    await vi.waitFor(() =>
      expect(chipOf("gone.md")?.querySelector(".meta")?.textContent).toBe("Not attached: it's no longer in the project."),
    );
    expect(chipOf("gone.md")?.classList.contains("chip-saved")).toBe(true);
  });

  const ready = (count: number) => Array.from({ length: count }, (_, n) => attached(`r${n}.md`));

  it("Retry past the cap waits on its chip, saying why, until a slot is freed", async () => {
    const props = mountProject({ attachments: ready(6) });
    dropOn([file("a.md")]);
    await vi.waitFor(() => expect(xhrs).toHaveLength(1));
    xhrs[0].respond(500, { detail: "boom" });
    await vi.waitFor(() => expect(chipOf("a.md")?.classList.contains("failed")).toBe(true));
    dropOn([file("b.md"), file("c.md")]);
    for (let n = 2; n <= 3; n++) {
      await vi.waitFor(() => expect(xhrs).toHaveLength(n));
      xhrs[n - 1].ok();
    }
    await vi.waitFor(() => expect(props.attachments).toHaveLength(8));
    press(chipOf("a.md")!.querySelector<HTMLElement>('button[aria-label="Retry a.md"]'));
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(xhrs).toHaveLength(3);
    expect(chipOf("a.md")?.querySelector(".meta")?.textContent).toBe("At most 8 attachments per message.");
    expect(live()).toBe("a.md can't be retried yet: at most 8 attachments per message.");
    /* One chip goes: the Retry still there now sends it. */
    props.attachments = props.attachments.slice(1);
    flushSync();
    press(chipOf("a.md")!.querySelector<HTMLElement>('button[aria-label="Retry a.md"]'));
    await vi.waitFor(() => expect(xhrs).toHaveLength(4));
    xhrs[3].ok();
    await vi.waitFor(() => expect(props.attachments.map((row) => row.id)).toContain("a-a.md"));
    expect(props.attachments).toHaveLength(8);
  });

  it("picks the picker hands over past the slots left are refused on their chips", async () => {
    vi.doMock("./ProjectFilePicker.svelte", () => ({
      default: (_anchor: unknown, picker: { onattach: (entries: FileEntry[]) => void }) => {
        queueMicrotask(() => picker.onattach([fileEntry("p.md"), fileEntry("q.md"), fileEntry("s.md")]));
      },
    }));
    try {
      const props = mountProject({ attachments: ready(7) });
      press(attachButton());
      press([...document.querySelectorAll<HTMLButtonElement>(".attach-menu .menu button")][1]);
      await vi.waitFor(() => expect(props.attachments).toHaveLength(8));
      expect(attaches().map((call) => call.path)).toEqual(["/api/projects/p1/files/f-p.md/versions/v-p.md/attach"]);
      for (const name of ["q.md", "s.md"]) {
        expect(chipOf(name)?.classList.contains("failed")).toBe(true);
        expect(chipOf(name)?.querySelector(".meta")?.textContent).toBe("At most 8 attachments per message.");
      }
      expect(heard.join(" ")).toContain(
        "q.md not attached: at most 8 attachments per message. s.md not attached: at most 8 attachments per message.",
      );
    } finally {
      vi.doUnmock("./ProjectFilePicker.svelte");
    }
  });

  it("focus stays on a chip whose state changes: its × is kept while finishing, then the ready chip's × takes it", async () => {
    const props = mountProject();
    dropOn([file("notes.md")]);
    await vi.waitFor(() => expect(xhrs).toHaveLength(1));
    xhrs[0].respond(500, { detail: "boom" });
    await vi.waitFor(() => expect(chipOf("notes.md")?.classList.contains("failed")).toBe(true));
    press(chipOf("notes.md")!.querySelector<HTMLElement>('button[aria-label="Retry notes.md"]'));
    await vi.waitFor(() => expect(xhrs).toHaveLength(2));
    const cancel = () => chipOf("notes.md")?.querySelector<HTMLButtonElement>('button[aria-label="Cancel upload of notes.md"]');
    await vi.waitFor(() => expect(document.activeElement).toBe(cancel()));
    xhrs[1].upload.onload?.();
    flushSync();
    await vi.waitFor(() => expect(chipOf("notes.md")?.querySelector(".meta")?.textContent).toBe("Finishing…"));
    /* Past cancelling: the × stays, disabled, with focus on it. */
    expect(cancel()?.getAttribute("aria-disabled")).toBe("true");
    expect(document.activeElement).toBe(cancel());
    cancel()!.click();
    flushSync();
    expect(xhrs[1].aborted).toBe(false);
    expect(chipOf("notes.md")).not.toBeUndefined();
    xhrs[1].respond(201, { outcome: "created", deduped: false, entry: fileEntry("notes.md") });
    await vi.waitFor(() => expect(props.attachments).toHaveLength(1));
    const remove = 'button[aria-label="Remove notes.md from this message; the file stays in the project"]';
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector(remove)));
  });

  it("focus on an uploading chip's × moves to its Dismiss when it fails, or when it is saved but not attached", async () => {
    readers["data.zip"] = { reader: "stored", reader_note: "archive", format: "ZIP" };
    mountProject();
    dropOn([file("notes.md")]);
    await vi.waitFor(() => expect(xhrs).toHaveLength(1));
    const cancelOf = (name: string) =>
      chipOf(name)!.querySelector<HTMLButtonElement>(`button[aria-label="Cancel upload of ${name}"]`)!;
    await vi.waitFor(() => expect(cancelOf("notes.md")).not.toBeNull());
    cancelOf("notes.md").focus();
    xhrs[0].respond(500, { detail: "boom" });
    await vi.waitFor(() => expect(chipOf("notes.md")?.classList.contains("failed")).toBe(true));
    await vi.waitFor(() =>
      expect(document.activeElement).toBe(chipOf("notes.md")!.querySelector('button[aria-label="Dismiss notes.md"]')),
    );
    dropOn([file("data.zip")]);
    await vi.waitFor(() => expect(xhrs).toHaveLength(2));
    await vi.waitFor(() => expect(cancelOf("data.zip")).not.toBeNull());
    cancelOf("data.zip").focus();
    xhrs[1].ok();
    await vi.waitFor(() => expect(chipOf("data.zip")?.classList.contains("chip-saved")).toBe(true));
    await vi.waitFor(() =>
      expect(document.activeElement).toBe(chipOf("data.zip")!.querySelector('button[aria-label="Dismiss data.zip"]')),
    );
  });

  it("an attach running when the model changes is made again for the model in force", async () => {
    readers["scan.pdf"] = { reader: "pdf", format: "PDF", pdf_pages: 3 };
    listings.root = {
      folder: { id: null, name: null, path: [] },
      project_entries: 2,
      entries: [fileEntry("scan.pdf"), fileEntry("a.md")],
    };
    let release: () => void = () => {};
    attachHold = new Promise((resolve) => (release = resolve));
    const props = mountProject({ vision: true, project: { projectId: "p1", target: { endpoint_id: "e1", model: "sees" } } });
    const pick = async (name: string) => {
      press(attachButton());
      press([...document.querySelectorAll<HTMLButtonElement>(".attach-menu .menu button")][1]);
      await vi.waitFor(() => expect(document.querySelectorAll(".picker-row")).toHaveLength(2));
      [...document.querySelectorAll<HTMLElement>(".picker-row")]
        .find((row) => row.querySelector(".name")?.textContent === name)!
        .querySelector<HTMLInputElement>("input")!
        .click();
      flushSync();
      press([...document.querySelectorAll<HTMLButtonElement>(".project-picker button")].find((b) => b.textContent === "Attach 1"));
    };
    await pick("scan.pdf");
    await vi.waitFor(() => expect(attaches()).toHaveLength(1));
    /* A text-only model is picked while the strict render runs. */
    props.vision = false;
    props.project = { projectId: "p1", target: { endpoint_id: "e1", model: "blind" } };
    flushSync();
    release();
    await vi.waitFor(() =>
      expect(chipOf("scan.pdf")?.querySelector(".meta")?.textContent).toBe(
        "Not attached: this model can't see images, so it can't read PDF pages.",
      ),
    );
    expect(props.attachments).toEqual([]);
    expect(attaches()).toHaveLength(1);

    attachHold = new Promise((resolve) => (release = resolve));
    await pick("a.md");
    await vi.waitFor(() => expect(attaches()).toHaveLength(2));
    props.project = { projectId: "p1", target: { endpoint_id: "e2", model: "other" } };
    flushSync();
    release();
    await vi.waitFor(() => expect(props.attachments).toHaveLength(1));
    expect(attaches().map((call) => call.body)).toEqual([
      { endpoint_id: "e1", model: "sees" },
      { endpoint_id: "e1", model: "blind" },
      { endpoint_id: "e2", model: "other" },
    ]);
  });

  it("a name refused in a drop that made Uploads/ says its own reason, not the folder made", async () => {
    plan = (body) => ({
      dirs: body.dirs.map(() => ({ state: "new" as const })),
      files: body.files.map(() => ({ state: "invalid" as const, reason: "slash" })),
      new_entries: 1,
      project_entries: 3,
    });
    mountProject();
    dropOn([file("draft\\v2.md")]);
    await vi.waitFor(() => expect(chipOf("draft\\v2.md")?.classList.contains("failed")).toBe(true));
    expect(chipOf("draft\\v2.md")?.querySelector(".meta")?.textContent).toBe("Names can't contain / or \\");
    expect(live()).toBe("draft\\v2.md couldn't be uploaded: names can't contain / or \\");
  });

  it("a clash with a file named Uploads is announced once for the drop", async () => {
    plan = (body) => ({
      dirs: body.dirs.map(() => ({ state: "conflict" as const, existing: fileEntry("Uploads") })),
      files: body.files.map(() => ({ state: "blocked" as const })),
      new_entries: 0,
      project_entries: 3,
    });
    mountProject();
    dropOn([file("a.md"), file("b.md")]);
    await vi.waitFor(() => expect(document.querySelector(".attach-strip")).not.toBeNull());
    await vi.waitFor(() => expect(live()).toBe("A file named “Uploads” already exists in All files."));
    expect(heard.filter((said) => said.includes("already exists")).every((said) => said === live())).toBe(true);
  });
});

describe("Composer × in Simple Mode", () => {
  it("hands focus to the next chip's ×, else the paperclip", async () => {
    const row = (id: string): UploadResult => ({
      id,
      kind: "text",
      filename: `${id}.md`,
      mime: "text/plain",
      size: 4,
      source_id: null,
      page: null,
      token_estimate: 1,
      context_length: 1000,
    });
    const props = proxy({
      onsend: vi.fn(),
      reasoning: null,
      reasoningLevel: null,
      attachments: [row("a"), row("b")],
      uploadTarget: { endpoint_id: "e1", model: "m1" },
    });
    component = mount(Composer, { target: document.body, props });
    flushSync();
    expect(document.querySelector('input[type="file"]')?.getAttribute("accept")).toContain("text/*");
    const x = (name: string) => document.querySelector<HTMLButtonElement>(`button[aria-label="Remove ${name}"]`);
    x("a.md")!.focus();
    x("a.md")!.click();
    await vi.waitFor(() => expect(document.activeElement).toBe(x("b.md")));
    x("b.md")!.click();
    await vi.waitFor(() =>
      expect(document.activeElement).toBe(document.querySelector('button[aria-label="Attach files"]')),
    );
    expect(props.attachments).toEqual([]);
  });
});
