/* Component-mount tests for the admin UI (Admin.svelte, the M3 parts of
 * AdminEndpoint.svelte) against a scripted global fetch, so the wire shapes
 * the server contract fixes are what is asserted: paths, methods, the JSON
 * Content-Type on every mutation, request bodies. On top of that, the UI
 * rules guarding them: the settings form refusing to enable a model
 * without a context length, the api_key keep/replace/clear semantics, the
 * merge table's badges flipping after a row upsert/delete without a
 * re-probing GET. The M3.5 reasoning struct editor, the verified badge and
 * the wizard are in AdminEndpoint.test.ts.
 *
 * PromptEditor is another component's contract: it is stubbed with a
 * hand-written Svelte 5 component function that records its props, so the
 * save/cancel callbacks are driven directly. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type {
  AdminEndpoint as AdminEndpointRow,
  AdminEndpointDetail,
  Me,
  ModelSettings,
  Prompt,
} from "./api";
import { ALWAYS_ON, noRuns } from "./adminModels";

const editor = vi.hoisted(() => ({
  props: null as null | {
    prompt: { name: string; body: string } | null;
    onsave: (name: string, body: string) => unknown;
    oncancel: () => void;
  },
}));

/* One node built through the runtime's own template factory (so the block
 * that mounted it can tear it down) plus a record of the props. The internal
 * module ships no types; these two functions are all that is used. */
interface Runtime {
  from_html: (html: string) => () => Node;
  append: (anchor: Node, dom: Node) => void;
}

vi.mock("./PromptEditor.svelte", async () => {
  // @ts-expect-error -- svelte/internal/client is untyped
  const runtime: Runtime = await import("svelte/internal/client");
  const root = runtime.from_html('<div class="prompt-editor-stub"></div>');
  return {
    default: (anchor: Node, props: NonNullable<typeof editor.props>) => {
      editor.props = props;
      runtime.append(anchor, root());
    },
  };
});

import Admin from "./Admin.svelte";
import AdminEndpoint from "./AdminEndpoint.svelte";

/* ---- scripted fetch --------------------------------------------------------- */

interface Call {
  method: string;
  path: string;
  headers: Record<string, string>;
  body: unknown;
}
interface Reply {
  status?: number;
  body?: unknown;
}
type Handler = (call: Call, match: RegExpMatchArray) => Reply | Promise<Reply>;

const calls: Call[] = [];
let routes: Array<{ method: string; pattern: RegExp; handler: Handler }> = [];

function on(method: string, pattern: RegExp, handler: Handler): void {
  routes.push({ method, pattern, handler });
}

/* Partial Response, like api.test.ts builds: enough for request(). */
function reply(out: Reply): Response {
  const status = out.status ?? 200;
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: String(status),
    headers: { get: () => null },
    json: async () => out.body ?? null,
  } as unknown as Response;
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve: (value: T) => void = () => {};
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}

function callsTo(method: string, path: string): Call[] {
  return calls.filter((call) => call.method === method && call.path === path);
}

/* ---- fixtures ---------------------------------------------------------------- */

const admin: Me = { uid: "u1", username: "root", is_admin: true };

const endpointA: AdminEndpointRow = {
  id: "e1",
  name: "Local vLLM",
  base_url: "http://vllm:8000",
  api_key: "****abcd",
  output_cap_param: "max_tokens",
  send_include_usage: true,
  created_at: "2026-09-01T00:00:00Z",
};
const endpointB: AdminEndpointRow = {
  ...endpointA,
  id: "e2",
  name: "Remote",
  base_url: "https://api.example.test",
  api_key: null,
};

function row(model: string, extra: Partial<ModelSettings> = {}): ModelSettings {
  return {
    id: `s-${model}`,
    endpoint_id: "e1",
    model,
    enabled: false,
    context_length: 32768,
    vision: false,
    max_output_tokens: 4096,
    display_name: null,
    ...ALWAYS_ON,
    verified: { status: "unverified", unmeasured: [], ran_at: null },
    ...extra,
  };
}

function detailA(): AdminEndpointDetail {
  return {
    ...endpointA,
    reachable: true,
    models: [
      { model: "alpha", status: "new", enabled: false, settings: null, runs: noRuns() },
      {
        model: "beta",
        status: "ok",
        enabled: true,
        settings: row("beta", { enabled: true, display_name: "Beta" }),
        runs: noRuns(),
      },
      { model: "gamma", status: "not_listed", enabled: false, settings: row("gamma", { vision: true }), runs: noRuns() },
    ],
  };
}

/* ---- DOM helpers ------------------------------------------------------------- */

let component: Record<string, unknown> | null = null;
let navigate = vi.fn<(path: string) => void>();

async function until(cond: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < 400; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

function text(): string {
  return document.body.textContent ?? "";
}

function buttonByText(label: string, root: ParentNode = document): HTMLButtonElement {
  const button = [...root.querySelectorAll("button")].find(
    (candidate) => candidate.textContent?.trim() === label,
  );
  if (button === undefined) throw new Error(`no button "${label}"`);
  return button;
}

function field<T extends HTMLElement>(name: string, root: ParentNode = document): T {
  const element = root.querySelector<T>(`[name="${name}"]`);
  if (element === null) throw new Error(`no field ${name}`);
  return element;
}

function setValue(name: string, value: string, root: ParentNode = document): void {
  const input = field<HTMLInputElement | HTMLTextAreaElement>(name, root);
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

function modelRow(model: string): HTMLTableRowElement {
  const tr = [...document.querySelectorAll<HTMLTableRowElement>("tr.model")].find(
    (candidate) => candidate.querySelector(".id")?.textContent?.trim() === model,
  );
  if (tr === undefined) throw new Error(`no row for ${model}`);
  return tr;
}

function badgeOf(model: string): string {
  return modelRow(model).querySelector(".badge")?.textContent?.trim() ?? "";
}

function mountAdmin(me: Me = admin): void {
  component = mount(Admin, { target: document.body, props: { me, navigate } });
}

function mountEndpoint(endpointId = "e1", me: Me = admin): void {
  component = mount(AdminEndpoint, {
    target: document.body,
    props: { me, navigate, endpointId },
  });
}

beforeEach(() => {
  calls.length = 0;
  routes = [];
  editor.props = null;
  navigate = vi.fn();
  document.body.innerHTML = "";
  /* The viewed-runs record is per browser and would leak a fixture's
   * ran_at from one test to the next (the same report reads "Report" instead
   * of "Report ready"). */
  localStorage.clear();
  vi.stubGlobal("fetch", async (path: string, init: RequestInit = {}) => {
    const method = (init.method ?? "GET").toUpperCase();
    const call: Call = {
      method,
      path,
      headers: (init.headers as Record<string, string> | undefined) ?? {},
      body: typeof init.body === "string" ? JSON.parse(init.body) : null,
    };
    calls.push(call);
    for (const route of routes) {
      if (route.method !== method) continue;
      const match = path.match(route.pattern);
      if (match === null) continue;
      return reply(await route.handler(call, match));
    }
    return reply({ status: 500, body: { detail: `unrouted ${method} ${path}` } });
  });
  vi.stubGlobal("confirm", () => true);
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

/* ---- Admin ('/admin') -------------------------------------------------------- */

describe("Admin", () => {
  it("lists endpoints, then fills each row's reachability and counts lazily", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [endpointA, endpointB] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: detailA() }));
    const held = deferred<Reply>();
    on("GET", /^\/api\/admin\/endpoints\/e2$/, () => held.promise);

    mountAdmin();
    await until(() => text().includes("Reachable · 2 listed · 1 enabled"), "e1's summary");
    /* e2's GET is still parked: the list did not wait on it. */
    expect(text()).toContain("Checking…");
    held.resolve({
      body: {
        ...endpointB,
        reachable: false,
        models: [{ model: "m", status: "not_listed", enabled: true, settings: row("m", { enabled: true }), runs: noRuns() }],
      },
    });
    await until(() => text().includes("Unreachable · 1 enabled of 1 configured"), "e2's summary");

    const link = document.querySelector<HTMLAnchorElement>('a[href="/admin/endpoints/e1"]');
    expect(link).not.toBeNull();
    link!.click();
    expect(navigate).toHaveBeenCalledWith("/admin/endpoints/e1");
  });

  it("the create form validates before POSTing, then navigates to the new endpoint", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    on("POST", /^\/api\/admin\/endpoints$/, () => ({
      status: 201,
      body: { ...endpointA, id: "e9", name: "New" },
    }));

    mountAdmin();
    await until(() => text().includes("No endpoints yet"), "the empty state");
    buttonByText("+ Add endpoint").click();
    flushSync();

    buttonByText("Create").click();
    flushSync();
    expect(text()).toContain("Name is required.");
    expect(text()).toContain("Base URL is required.");
    expect(callsTo("POST", "/api/admin/endpoints")).toHaveLength(0);

    setValue("name", "New");
    setValue("base_url", "http://host:8000/v1");
    buttonByText("Create").click();
    flushSync();
    expect(text()).toContain("Leave off the /v1 suffix");
    expect(callsTo("POST", "/api/admin/endpoints")).toHaveLength(0);

    setValue("base_url", "http://host:8000");
    buttonByText("Create").click();
    await until(() => navigate.mock.calls.length === 1, "navigation to the new endpoint");
    const [post] = callsTo("POST", "/api/admin/endpoints");
    expect(post.headers["Content-Type"]).toBe("application/json");
    /* No reasoning fragments on the endpoint — the config is per model. */
    expect(post.body).toEqual({
      name: "New",
      base_url: "http://host:8000",
      api_key: null,
      output_cap_param: "max_tokens",
      send_include_usage: true,
    });
    expect(navigate).toHaveBeenCalledWith("/admin/endpoints/e9");
  });

  it("the create form's cap-parameter chips fill the field; unknown text stays free", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    mountAdmin();
    await until(() => text().includes("No endpoints yet"), "the empty state");
    buttonByText("+ Add endpoint").click();
    flushSync();

    expect(document.querySelector("datalist")).toBeNull();
    const chips = () => [...document.querySelectorAll<HTMLButtonElement>(".chip")];
    expect(chips().map((chip) => chip.textContent?.trim())).toEqual([
      "max_tokens",
      "max_completion_tokens",
    ]);
    expect(chips().map((chip) => chip.getAttribute("aria-pressed"))).toEqual(["true", "false"]);
    chips()[1].click();
    flushSync();
    expect(field<HTMLInputElement>("output_cap_param").value).toBe("max_completion_tokens");
    expect(chips().map((chip) => chip.getAttribute("aria-pressed"))).toEqual(["false", "true"]);
    setValue("output_cap_param", "n_predict");
    flushSync();
    expect(chips().map((chip) => chip.getAttribute("aria-pressed"))).toEqual(["false", "false"]);
    expect(field<HTMLInputElement>("output_cap_param").value).toBe("n_predict");
  });

  it("manages shared presets through PromptEditor's callbacks", async () => {
    const p1: Prompt = {
      id: "p1",
      name: "Concise",
      body: "Be concise.\nAlways.",
      shared: true,
      updated_at: "2026-09-01T00:00:00Z",
    };
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [p1] }));
    on("POST", /^\/api\/admin\/prompts$/, (call) => ({
      status: 201,
      body: { id: "p2", shared: true, updated_at: "2026-09-02T00:00:00Z", ...(call.body as object) },
    }));
    on("PUT", /^\/api\/admin\/prompts\/p1$/, (call) => ({ body: { ...p1, ...(call.body as object) } }));
    on("DELETE", /^\/api\/admin\/prompts\/p1$/, () => ({ status: 204 }));

    mountAdmin();
    await until(() => text().includes("Concise"), "the preset list");
    /* The list shows the first line of the body, not the whole text. */
    expect(text()).toContain("Be concise.");
    expect(text()).not.toContain("Always.");
    expect(document.querySelector(".editor")).toBeNull();

    buttonByText("+ New preset").click();
    flushSync();
    expect(document.querySelector(".editor .prompt-editor-stub")).not.toBeNull();
    expect(editor.props?.prompt).toBeNull();
    await editor.props!.onsave("Terse", "Be terse.");
    await until(() => text().includes("Terse"), "the created preset");
    const [post] = callsTo("POST", "/api/admin/prompts");
    expect(post.headers["Content-Type"]).toBe("application/json");
    expect(post.body).toEqual({ name: "Terse", body: "Be terse." });
    expect(document.querySelector(".editor")).toBeNull();

    /* Edit the first row (sorted by name: Concise, Terse). */
    buttonByText("Edit", document.querySelector(".preset")!).click();
    flushSync();
    expect(editor.props?.prompt).toEqual({ name: "Concise", body: "Be concise.\nAlways." });
    await editor.props!.onsave("Concise v2", "Be concise.");
    await until(() => text().includes("Concise v2"), "the renamed preset");
    const [put] = callsTo("PUT", "/api/admin/prompts/p1");
    expect(put.headers["Content-Type"]).toBe("application/json");
    expect(put.body).toEqual({ name: "Concise v2", body: "Be concise." });

    /* Cancel closes without a request. */
    buttonByText("+ New preset").click();
    flushSync();
    editor.props!.oncancel();
    flushSync();
    expect(document.querySelector(".editor")).toBeNull();

    const before = calls.length;
    buttonByText("Delete", document.querySelector(".preset")!).click();
    await until(() => !text().includes("Concise v2"), "the deleted preset to vanish");
    const [del] = callsTo("DELETE", "/api/admin/prompts/p1");
    expect(del.headers["Content-Type"]).toBe("application/json");
    expect(calls.length).toBe(before + 1);
    expect(text()).toContain("Terse");
  });

  it("the Uploads section shows the effective caps with their source; Save PUTs only what changed; Use default clears (M8.7)", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    let limits: Record<string, { value: number; saved: number | null; default: number; floor: number; ceiling: number; source: string; clamped: boolean }> = {
      max_upload_mb: { value: 20, saved: null, default: 20, floor: 1, ceiling: 128, source: "env", clamped: false },
      pdf_max_pages: { value: 8, saved: 8, default: 20, floor: 4, ceiling: 32, source: "admin", clamped: false },
    };
    const memory = { limit_bytes: 2 * 1024 ** 3, source: "cgroup", send_budget_bytes: 668 * 1024 ** 2, max_image_bytes: 111 * 1024 ** 2 };
    on("GET", /^\/api\/admin\/settings$/, () => ({ body: { limits, memory } }));
    on("PUT", /^\/api\/admin\/settings$/, (call) => {
      const body = call.body as Record<string, number | null>;
      for (const [key, value] of Object.entries(body)) {
        const entry = limits[key];
        limits = {
          ...limits,
          [key]:
            value === null
              ? { ...entry, value: entry.default, saved: null, source: "env", clamped: false }
              : { ...entry, value: Math.min(value, entry.ceiling), saved: value, source: "admin", clamped: value > entry.ceiling },
        };
      }
      return { body: { limits, memory } };
    });
    mountAdmin();
    await until(() => document.querySelector("form.limits") !== null, "the limits form");
    const input = (name: string) => document.querySelector<HTMLInputElement>(`form.limits input[name="${name}"]`)!;
    expect(input("max_upload_mb").value).toBe("20");
    expect(input("pdf_max_pages").value).toBe("8");
    const rowText = (name: string) => input(name).closest("label")?.textContent?.replace(/\s+/g, " ").trim();
    expect(rowText("max_upload_mb")).toContain("the default");
    expect(rowText("max_upload_mb")).toContain("up to 128");
    expect(rowText("pdf_max_pages")).toContain("set here · default 20");
    expect(rowText("pdf_max_pages")).toContain("up to 32");
    expect(rowText("pdf_max_pages")).toContain("Use default");
    /* The ceilings are the inputs' max, and the memory they came from is shown. */
    expect(input("max_upload_mb").getAttribute("max")).toBe("128");
    expect(input("pdf_max_pages").getAttribute("max")).toBe("32");
    expect(input("max_upload_mb").getAttribute("min")).toBe("1");
    expect(input("pdf_max_pages").getAttribute("min")).toBe("4");
    expect(text()).toContain("Container memory: 2.0 GB (the container's limit).");
    /* M8.10: what the envelope leaves sends, as image bytes per conversation. */
    expect(text()).toContain("Sends: up to 111 MB of images per conversation");
    expect(document.querySelector(".field-hint.clamped")).toBeNull();
    /* Change one field: the PUT carries that key alone. */
    input("max_upload_mb").value = "50";
    input("max_upload_mb").dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
    (document.querySelector("form.limits button[type=submit]") as HTMLButtonElement).click();
    await until(() => calls.some((c) => c.method === "PUT"), "the PUT");
    expect(calls.filter((c) => c.method === "PUT")[0].body).toEqual({ max_upload_mb: 50 });
    await until(() => text().includes("Saved"), "the saved status");
    expect(rowText("max_upload_mb")).toContain("set here · default 20");
    /* Use default on the page cap clears it: a null for that key. */
    const reset = Array.from(document.querySelectorAll<HTMLButtonElement>("form.limits button.link")).find((b) =>
      b.closest("label")?.textContent?.includes("PDF pages"),
    )!;
    reset.click();
    await until(() => calls.filter((c) => c.method === "PUT").length === 2, "the second PUT");
    expect(calls.filter((c) => c.method === "PUT")[1].body).toEqual({ pdf_max_pages: null });
    await until(() => input("pdf_max_pages").value === "20", "the default back");
    expect(rowText("pdf_max_pages")).toContain("the default");
    /* A non-number never reaches the server. */
    input("max_upload_mb").value = "lots";
    input("max_upload_mb").dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
    (document.querySelector("form.limits button[type=submit]") as HTMLButtonElement).click();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(calls.filter((c) => c.method === "PUT").length).toBe(2);
    expect(text()).toContain("Largest upload must be a whole number.");
    /* Typing the old value back and saving clears the error and says so;
     * nothing is PUT. */
    input("max_upload_mb").value = "50";
    input("max_upload_mb").dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
    (document.querySelector("form.limits button[type=submit]") as HTMLButtonElement).click();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(text()).not.toContain("must be a whole number");
    expect(text()).toContain("Nothing changed.");
    expect(calls.filter((c) => c.method === "PUT").length).toBe(2);
    /* An unsaved edit to one cap survives Use default on the other; Saved
     * retires on the next keystroke. */
    input("max_upload_mb").value = "77";
    input("max_upload_mb").dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
    expect(text()).not.toContain("Saved");
    (document.querySelector("form.limits button[type=submit]") as HTMLButtonElement).click();
    await until(() => calls.filter((c) => c.method === "PUT").length === 3, "the third PUT");
    await until(() => text().includes("Saved"), "saved again");
    input("pdf_max_pages").value = "9";
    input("pdf_max_pages").dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
    const resetMb = Array.from(document.querySelectorAll<HTMLButtonElement>("form.limits button.link")).find((b) =>
      b.closest("label")?.textContent?.includes("Largest upload"),
    )!;
    resetMb.click();
    await until(() => calls.filter((c) => c.method === "PUT").length === 4, "the reset PUT");
    expect(calls.filter((c) => c.method === "PUT")[3].body).toEqual({ max_upload_mb: null });
    await until(() => input("max_upload_mb").value === "20", "the default back");
    expect(input("pdf_max_pages").value).toBe("9");
    /* …and is still an edit: the next Save sends it (M8.13). */
    (document.querySelector("form.limits button[type=submit]") as HTMLButtonElement).click();
    await until(() => calls.filter((c) => c.method === "PUT").length === 5, "the fifth PUT");
    expect(calls.filter((c) => c.method === "PUT")[4].body).toEqual({ pdf_max_pages: 9 });
  });

  it("a clamped value says what was saved, what is in force and the ceiling (M8.8)", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/settings$/, () => ({
      body: {
        limits: {
          max_upload_mb: { value: 64, saved: 100, default: 20, floor: 1, ceiling: 64, source: "admin", clamped: true },
          pdf_max_pages: { value: 16, saved: null, default: 20, floor: 4, ceiling: 16, source: "env", clamped: true },
        },
        memory: { limit_bytes: 1536 * 1024 ** 2, source: "host", send_budget_bytes: 64 * 1024 ** 2, max_image_bytes: 10 * 1024 ** 2 },
      },
    }));
    mountAdmin();
    await until(() => document.querySelector("form.limits") !== null, "the limits form");
    const notes = Array.from(document.querySelectorAll(".field-hint.clamped"), (n) => n.textContent?.replace(/\s+/g, " ").trim());
    expect(notes).toEqual([
      "Saved 100, in force 64: the container's memory allows up to 64.",
      "The default is 20, in force 16: the container's memory allows up to 16.",
    ]);
    expect(document.querySelector<HTMLInputElement>('input[name="max_upload_mb"]')?.value).toBe("64");
    expect(document.querySelector<HTMLInputElement>('input[name="max_upload_mb"]')?.getAttribute("max")).toBe("64");
    /* M8.13: Save with no edit writes nothing — the saved 100 stays on file
     * to come back when the container grows — and says so, without a stale
     * "Saved" beside it. */
    on("PUT", /^\/api\/admin\/settings$/, (call) => ({ body: { limits: { max_upload_mb: { value: 64, saved: 64, default: 20, floor: 1, ceiling: 64, source: "admin", clamped: false }, pdf_max_pages: { value: 16, saved: null, default: 20, floor: 4, ceiling: 16, source: "env", clamped: true } }, memory: { limit_bytes: 1536 * 1024 ** 2, source: "host", send_budget_bytes: 64 * 1024 ** 2, max_image_bytes: 10 * 1024 ** 2 } } }));
    (document.querySelector("form.limits button[type=submit]") as HTMLButtonElement).click();
    await until(() => text().includes("Nothing changed."), "the no-op note");
    expect(calls.filter((c) => c.method === "PUT")).toHaveLength(0);
    expect(document.querySelectorAll(".actions .status").length).toBe(1);
    /* Typing the in-force value is an edit: 64 goes over the stale 100. */
    const field = document.querySelector<HTMLInputElement>('input[name="max_upload_mb"]')!;
    field.value = "64";
    field.dispatchEvent(new Event("input", { bubbles: true }));
    flushSync();
    (document.querySelector("form.limits button[type=submit]") as HTMLButtonElement).click();
    await until(() => calls.some((c) => c.method === "PUT"), "the PUT");
    expect(calls.filter((c) => c.method === "PUT")[0].body).toEqual({ max_upload_mb: 64 });
    /* A fallback source says so, and a fraction shows one decimal. */
    expect(text()).toContain("Container memory: 1.5 GB (a quarter of the host, no container limit set).");
    expect(text()).toContain("Sends: up to 10 MB of images per conversation");
    /* The clamp note also reads "Saved 100…", so look at the status slot. */
    const statuses = () => Array.from(document.querySelectorAll(".actions .status"), (n) => n.textContent?.trim());
    await until(() => statuses().includes("Saved"), "saved");
    /* A no-op Save after a real one retires "Saved": the two never show
     * together. */
    (document.querySelector("form.limits button[type=submit]") as HTMLButtonElement).click();
    await until(() => text().includes("Nothing changed."), "the second no-op note");
    expect(calls.filter((c) => c.method === "PUT")).toHaveLength(1);
    expect(statuses()).toEqual(["Nothing changed."]);
  });

  it("renders nothing admin-only, and fetches nothing, for a non-admin", async () => {
    mountAdmin({ ...admin, is_admin: false });
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(text()).toContain("Admins only.");
    expect(calls).toHaveLength(0);
  });
});

/* ---- AdminEndpoint ('/admin/endpoints/<id>') ---------------------------------- */

describe("AdminEndpoint", () => {
  it("renders the discovery merge with badges and no endpoint-level fragments", async () => {
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: detailA() }));
    mountEndpoint();
    await until(() => document.querySelectorAll("tr.model").length === 3, "the model table");

    expect(text()).toContain("Local vLLM");
    expect(text()).toContain("Reachable — 2 models listed.");
    expect(badgeOf("alpha")).toBe("new");
    expect(badgeOf("beta")).toBe("ok");
    expect(badgeOf("gamma")).toBe("not listed");
    expect(modelRow("beta").textContent).toContain("Beta");
    expect(modelRow("beta").textContent).toContain("32,768");
    expect(modelRow("alpha").textContent).toContain("—");
    expect(document.querySelector('[name="reasoning_on_json"]')).toBeNull();
    expect(text()).not.toContain("Unconfigured");
  });

  it("the settings form refuses to enable a model without a context length, then PUTs the row (Always on by default) and flips new → ok", async () => {
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: detailA() }));
    on("PUT", /^\/api\/admin\/endpoints\/e1\/models\/alpha$/, (call) => ({
      body: { ...row("alpha"), ...(call.body as object) },
    }));
    mountEndpoint();
    await until(() => document.querySelectorAll("tr.model").length === 3, "the model table");

    buttonByText("Configure", modelRow("alpha")).click();
    flushSync();
    const form = document.querySelector<HTMLFormElement>("form.model-form");
    expect(form).not.toBeNull();
    const enabled = field<HTMLInputElement>("enabled", form!);
    expect(enabled.disabled).toBe(true);

    buttonByText("Save model", form!).click();
    flushSync();
    expect(text()).toContain("Context length is required");
    expect(callsTo("PUT", "/api/admin/endpoints/e1/models/alpha")).toHaveLength(0);

    setValue("context_length", "8192", form!);
    expect(enabled.disabled).toBe(false);
    enabled.click();
    flushSync();
    setValue("display_name", "Alpha", form!);
    buttonByText("Save model", form!).click();
    await until(() => badgeOf("alpha") === "ok", "alpha's badge to flip to ok");

    const [put] = callsTo("PUT", "/api/admin/endpoints/e1/models/alpha");
    expect(put.headers["Content-Type"]).toBe("application/json");
    expect(put.body).toEqual({
      enabled: true,
      context_length: 8192,
      vision: false,
      /* A new row's blank cap is OMITTED — the server fills a quarter of the window. */
      display_name: "Alpha",
      ...ALWAYS_ON,
    });
    expect(modelRow("alpha").textContent).toContain("yes");
    expect(modelRow("alpha").textContent).toContain("Alpha");
    expect(modelRow("alpha").textContent).toContain("always on");
    expect(document.querySelector("form.model-form")).toBeNull();
    /* Not a refetch: the merge was re-derived client-side. */
    expect(callsTo("GET", "/api/admin/endpoints/e1")).toHaveLength(1);
  });

  it("editing an existing row seeds the form from it, including its struct", async () => {
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({
      body: {
        ...detailA(),
        models: [
          {
            model: "beta",
            status: "ok",
            enabled: true,
            settings: row("beta", {
              enabled: true,
              reasoning_shape: "switch",
              reasoning_levels: ["off", "on"],
              reasoning_default: "on",
              reasoning_fragments: {
                off: { chat_template_kwargs: { enable_thinking: false } },
                on: { chat_template_kwargs: { enable_thinking: true } },
              },
              resend_reasoning: true,
            }),
            runs: noRuns(),
          },
        ],
      },
    }));
    mountEndpoint();
    await until(() => document.querySelectorAll("tr.model").length === 1, "the model table");

    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    const form = document.querySelector<HTMLFormElement>("form.model-form")!;
    expect(field<HTMLInputElement>("context_length", form).value).toBe("32768");
    expect(field<HTMLInputElement>("enabled", form).checked).toBe(true);
    expect(field<HTMLSelectElement>("reasoning_shape", form).value).toBe("switch");
    expect(field<HTMLInputElement>("reasoning_levels", form).value).toBe("off, on");
    expect(field<HTMLSelectElement>("reasoning_default", form).value).toBe("on");
    expect(field<HTMLTextAreaElement>("fragment_off", form).value).toBe(
      '{"chat_template_kwargs":{"enable_thinking":false}}',
    );
    expect(field<HTMLInputElement>("resend_reasoning", form).checked).toBe(true);
  });

  it("deleting a settings row re-derives the merge: ok → new, not listed → gone", async () => {
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: detailA() }));
    on("DELETE", /^\/api\/admin\/endpoints\/e1\/models\/(beta|gamma)$/, () => ({ status: 204 }));
    mountEndpoint();
    await until(() => document.querySelectorAll("tr.model").length === 3, "the model table");

    /* A model without a row has nothing to delete; the wizard needs no row. */
    expect([...modelRow("alpha").querySelectorAll("button")].map((b) => b.textContent?.trim())).toEqual(
      ["Configure", "Run wizard"],
    );

    buttonByText("Delete row", modelRow("beta")).click();
    await until(() => badgeOf("beta") === "new", "beta's badge to fall back to new");
    const [del] = callsTo("DELETE", "/api/admin/endpoints/e1/models/beta");
    expect(del.headers["Content-Type"]).toBe("application/json");
    expect(modelRow("beta").textContent).not.toContain("Beta");

    buttonByText("Delete row", modelRow("gamma")).click();
    await until(() => document.querySelectorAll("tr.model").length === 2, "gamma's row to vanish");
    expect(() => modelRow("gamma")).toThrow();
    expect(callsTo("GET", "/api/admin/endpoints/e1")).toHaveLength(1);
  });

  it("saves the endpoint with the api_key keep / replace / clear semantics", async () => {
    let stored: string | null = "abcd";
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: detailA() }));
    on("PUT", /^\/api\/admin\/endpoints\/e1$/, (call) => {
      const body = call.body as { api_key: string | null };
      if (body.api_key === "") stored = null;
      else if (body.api_key !== null) stored = body.api_key.slice(-4);
      return {
        body: { ...endpointA, ...body, api_key: stored === null ? null : `****${stored}` },
      };
    });
    mountEndpoint();
    await until(() => document.querySelector('input[name="name"]') !== null, "the endpoint form");
    expect(field<HTMLInputElement>("name").value).toBe("Local vLLM");
    const key = field<HTMLInputElement>("api_key");
    expect(key.value).toBe("");
    expect(key.placeholder).toContain("****abcd");

    buttonByText("Save endpoint").click();
    await until(() => text().includes("Saved."), "the first save");
    expect(callsTo("PUT", "/api/admin/endpoints/e1")[0].body).toEqual({
      name: "Local vLLM",
      base_url: "http://vllm:8000",
      api_key: null,
      output_cap_param: "max_tokens",
      send_include_usage: true,
    });

    setValue("api_key", "sk-new-wxyz");
    buttonByText("Save endpoint").click();
    await until(() => callsTo("PUT", "/api/admin/endpoints/e1").length === 2, "the second save");
    expect(callsTo("PUT", "/api/admin/endpoints/e1")[1].body).toMatchObject({ api_key: "sk-new-wxyz" });
    /* The typed key is not kept around after it was sent. */
    await until(() => field<HTMLInputElement>("api_key").value === "", "the key field to clear");
    expect(field<HTMLInputElement>("api_key").placeholder).toContain("****wxyz");

    field<HTMLInputElement>("clear_api_key").click();
    flushSync();
    expect(field<HTMLInputElement>("api_key").disabled).toBe(true);
    buttonByText("Save endpoint").click();
    await until(() => callsTo("PUT", "/api/admin/endpoints/e1").length === 3, "the third save");
    expect(callsTo("PUT", "/api/admin/endpoints/e1")[2].body).toMatchObject({ api_key: "" });
    await until(() => field<HTMLInputElement>("api_key").placeholder === "none stored", "no key");
    expect(document.querySelector('[name="clear_api_key"]')).toBeNull();
  });

  it("delete endpoint: a 409 explains the pinned conversations; a 204 navigates back", async () => {
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: detailA() }));
    let conflict = true;
    on("DELETE", /^\/api\/admin\/endpoints\/e1$/, () =>
      conflict
        ? { status: 409, body: { detail: "conversations still reference this endpoint" } }
        : { status: 204 },
    );
    mountEndpoint();
    await until(() => document.querySelector('input[name="name"]') !== null, "the endpoint form");
    buttonByText("Delete endpoint").click();
    await until(() => text().includes("Conversations still pin"), "the 409 wording");
    expect(navigate).not.toHaveBeenCalled();
    conflict = false;
    buttonByText("Delete endpoint").click();
    await until(() => navigate.mock.calls.length === 1, "navigation back");
    expect(navigate).toHaveBeenCalledWith("/admin");
  });

  it("an unknown id shows the not-found state; a non-admin fetches nothing", async () => {
    on("GET", /^\/api\/admin\/endpoints\/nope$/, () => ({
      status: 404,
      body: { detail: "no such endpoint" },
    }));
    mountEndpoint("nope");
    await until(() => text().includes("Endpoint not found"), "the not-found state");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";
    calls.length = 0;

    mountEndpoint("e1", { ...admin, is_admin: false });
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(text()).toContain("Admins only.");
    expect(calls).toHaveLength(0);
  });
});
