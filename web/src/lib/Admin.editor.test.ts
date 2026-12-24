/* Admin.svelte's preset editor with the REAL PromptEditor (Admin.test.ts
 * stubs it): PromptEditor seeds its fields once at mount, so the parent must
 * key it on the row being edited — unkeyed, Edit on preset B while A's
 * editor was open kept A's text in the form and Save wrote it over B. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { Me, Prompt } from "./api";
import Admin from "./Admin.svelte";

interface Call {
  method: string;
  path: string;
  body: unknown;
}

const admin: Me = {
  uid: "u1",
  username: "root",
  is_admin: true,
  may_create_projects: true,
  modes: { project: true },
};
const alpha: Prompt = {
  id: "pa",
  name: "Alpha",
  body: "aaa",
  shared: true,
  updated_at: "2026-09-01T00:00:00Z",
};
const beta: Prompt = {
  id: "pb",
  name: "Beta",
  body: "bbb",
  shared: true,
  updated_at: "2026-09-01T00:00:00Z",
};

const calls: Call[] = [];
let component: Record<string, unknown> | null = null;

function reply(status: number, body: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: String(status),
    headers: { get: () => null },
    json: async () => body,
  } as unknown as Response;
}

async function until(cond: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < 400; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

function editorForm(): HTMLFormElement {
  const form = document.querySelector<HTMLFormElement>(".editor form");
  if (form === null) throw new Error("no editor form");
  return form;
}

function nameInput(): HTMLInputElement {
  return editorForm().querySelector("input") as HTMLInputElement;
}

function bodyInput(): HTMLTextAreaElement {
  return editorForm().querySelector("textarea") as HTMLTextAreaElement;
}

function setValue(element: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  element.value = value;
  element.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

function click(selector: string): void {
  const element = document.querySelector<HTMLElement>(selector);
  if (element === null) throw new Error(`no element for ${selector}`);
  element.click();
  flushSync();
}

beforeEach(() => {
  calls.length = 0;
  document.body.innerHTML = "";
  vi.stubGlobal("fetch", async (path: string, init: RequestInit = {}) => {
    const method = (init.method ?? "GET").toUpperCase();
    const body = typeof init.body === "string" ? JSON.parse(init.body) : null;
    calls.push({ method, path, body });
    if (method === "GET" && path === "/api/admin/endpoints") return reply(200, []);
    if (method === "GET" && path === "/api/admin/prompts") return reply(200, [alpha, beta]);
    const put = path.match(/^\/api\/admin\/prompts\/(pa|pb)$/);
    if (method === "PUT" && put !== null) {
      const row = put[1] === "pa" ? alpha : beta;
      return reply(200, { ...row, ...(body as object) });
    }
    return reply(500, { detail: `unrouted ${method} ${path}` });
  });
  component = mount(Admin, { target: document.body, props: { me: admin, navigate: vi.fn() } });
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

describe("Admin preset editor (real PromptEditor)", () => {
  it("Edit on another preset while one is open reseeds the form, and Save writes that preset", async () => {
    await until(() => document.querySelector('button[aria-label="Edit Beta"]') !== null, "the list");

    click('button[aria-label="Edit Alpha"]');
    expect(nameInput().value).toBe("Alpha");
    expect(bodyInput().value).toBe("aaa");
    /* An uncommitted edit to Alpha must not survive into Beta's form. */
    setValue(nameInput(), "Alpha, half-renamed");

    click('button[aria-label="Edit Beta"]');
    expect(nameInput().value).toBe("Beta");
    expect(bodyInput().value).toBe("bbb");

    setValue(nameInput(), "Beta v2");
    click(".editor button.primary");
    await until(() => calls.some((call) => call.method === "PUT"), "the PUT");
    const puts = calls.filter((call) => call.method === "PUT");
    expect(puts).toHaveLength(1);
    expect(puts[0].path).toBe("/api/admin/prompts/pb");
    expect(puts[0].body).toEqual({ name: "Beta v2", body: "bbb" });
    /* Alpha was not touched. */
    expect(calls.some((call) => call.path === "/api/admin/prompts/pa")).toBe(false);
    await until(() => document.querySelector(".editor") === null, "the editor to close");
    expect(document.body.textContent).toContain("Beta v2");
    expect(document.body.textContent).toContain("Alpha");
    expect(document.body.textContent).not.toContain("half-renamed");
  });

  it("row buttons name their preset for assistive tech", async () => {
    await until(() => document.querySelector('button[aria-label="Edit Beta"]') !== null, "the list");
    const labels = [...document.querySelectorAll(".preset button")].map((button) =>
      button.getAttribute("aria-label"),
    );
    expect(labels).toEqual(["Edit Alpha", "Delete Alpha", "Edit Beta", "Delete Beta"]);
    for (const button of document.querySelectorAll(".preset button")) {
      expect(button.getAttribute("type")).toBe("button");
    }
  });
});
