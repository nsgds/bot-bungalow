/* Component-mount tests for the admin UI (Admin.svelte, the M3 parts of
 * AdminEndpoint.svelte) against a scripted global fetch, so the wire shapes
 * the server contract fixes are what is asserted: paths, methods, the JSON
 * Content-Type on every mutation, request bodies. On top of that, the UI
 * rules guarding them: the settings form refusing to enable a model
 * without a context length, the api_key keep/replace/clear semantics, the
 * merge table's badges flipping after a row upsert/delete without a
 * re-probing GET. The M3.5 reasoning struct editor, the verified badge and
 * the wizard are in AdminEndpoint.test.ts. The Modes section: Project
 * Mode's switch, saved on change, asking before it turns off.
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
  Modes,
  Prompt,
} from "./api";
import { ALWAYS_ON, noRuns } from "./adminModels";
import { reactive } from "./reactiveForTests.svelte";
import { relativeTime } from "./time";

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
import AdminEndpointHost from "./AdminEndpointHost.test.svelte";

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

const admin: Me = {
  uid: "u1",
  username: "root",
  is_admin: true,
  may_create_projects: true,
  modes: { project: true },
};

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
    tools: false,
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

/* M9.2a: the project-file limits are disk, their ceiling the hard cap (an
 * environment default above it is the one clamp); `storage` rides every
 * settings answer. */
const FILE_LIMITS = {
  project_file_max_mb: { value: 1024, saved: null, default: 1024, floor: 1, ceiling: 102400, source: "env", clamped: false },
  project_quota_mb: { value: 10240, saved: null, default: 10240, floor: 1, ceiling: 10485760, source: "env", clamped: false },
  min_free_disk_mb: { value: 20480, saved: null, default: 20480, floor: 4096, ceiling: 1048576, source: "env", clamped: false },
};
const SWEPT_AT = new Date(Date.now() - 12 * 60000).toISOString();
const STORAGE = {
  store_bytes: 3.2 * 1024 ** 3,
  cache_bytes: 1.1 * 1024 ** 3,
  cache_swept_at: SWEPT_AT as string | null,
  data_free_bytes: 959 * 1024 ** 3,
  low_disk: false,
  janitor_brake: false,
};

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

/* M16: the status chip shows only when the row is not "ok". */
function badgeOf(model: string): string {
  const chip = modelRow(model).querySelector(".chips .badge.new, .chips .badge.not_listed");
  return chip?.textContent?.trim() ?? "ok";
}

function mountAdmin(me: Me = admin, onmodes?: (modes: Modes) => void): void {
  component = mount(Admin, { target: document.body, props: { me, navigate, onmodes } });
}

function mountEndpoint(
  endpointId = "e1",
  me: Me = admin,
  onname?: (id: string, name: string | null) => void,
): void {
  component = mount(AdminEndpoint, {
    target: document.body,
    props: { me, navigate, endpointId, onname },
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
      ...FILE_LIMITS,
    };
    const memory = { limit_bytes: 2 * 1024 ** 3, source: "cgroup", send_budget_bytes: 668 * 1024 ** 2, max_image_bytes: 111 * 1024 ** 2 };
    on("GET", /^\/api\/admin\/settings$/, () => ({ body: { limits, memory, storage: STORAGE } }));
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
      return { body: { limits, memory, storage: STORAGE } };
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

  it("a failed integrity check at start shows the banner at the top; a clean one or an older server's answer, none", async () => {
    const LIMITS = {
      max_upload_mb: { value: 20, saved: null, default: 20, floor: 1, ceiling: 64, source: "env", clamped: false },
      pdf_max_pages: { value: 20, saved: null, default: 20, floor: 4, ceiling: 64, source: "env", clamped: false },
      ...FILE_LIMITS,
    };
    const MEMORY = { limit_bytes: 4 * 1024 ** 3, source: "cgroup", send_budget_bytes: 64 * 1024 ** 2, max_image_bytes: 10 * 1024 ** 2 };
    const CHECKED = "2026-10-04T06:30:00Z";
    const cases: Array<[Record<string, unknown>, boolean]> = [
      [{ integrity: { ok: false, problems: 3, checked_at: CHECKED } }, true],
      [{ integrity: { ok: true, problems: 0, checked_at: CHECKED } }, false],
      [{}, false],
    ];
    for (const [extra, shown] of cases) {
      routes = [];
      on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
      on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
      on("GET", /^\/api\/admin\/settings$/, () => ({ body: { limits: LIMITS, memory: MEMORY, storage: STORAGE, ...extra } }));
      mountAdmin();
      await until(() => document.querySelector("form.limits") !== null, "the limits form");
      const banner = document.querySelector(".integrity");
      expect(banner !== null, JSON.stringify(extra)).toBe(shown);
      if (banner !== null) {
        expect(banner.getAttribute("role")).toBe("alert");
        expect(banner.querySelector("button")).toBeNull();
        /* At the top of the page, before every section. */
        expect(document.querySelector(".inner")?.firstElementChild).toBe(banner);
        expect(banner.textContent?.replace(/\s+/g, " ").trim()).toBe(
          `The database failed its integrity check when Bungalow started (${new Date(CHECKED).toLocaleString()}; 3 problems found). ` +
            "Bungalow is running, but some data may be damaged. " +
            "Restore the latest good snapshot: stop the app, remove bungalow.db-wal and bungalow.db-shm, restore the " +
            "snapshot with its file copies, then start the app. The server log has the details. " +
            'See "Backup and restore" in the README.',
        );
      }
      unmount(component!);
      component = null;
      document.body.innerHTML = "";
    }
  });

  it("a clamped value says what was saved, what is in force and the ceiling (M8.8)", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/settings$/, () => ({
      body: {
        limits: {
          max_upload_mb: { value: 64, saved: 100, default: 20, floor: 1, ceiling: 64, source: "admin", clamped: true },
          pdf_max_pages: { value: 16, saved: null, default: 20, floor: 4, ceiling: 16, source: "env", clamped: true },
          ...FILE_LIMITS,
        },
        memory: { limit_bytes: 1536 * 1024 ** 2, source: "host", send_budget_bytes: 64 * 1024 ** 2, max_image_bytes: 10 * 1024 ** 2 },
        storage: STORAGE,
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
    on("PUT", /^\/api\/admin\/settings$/, (call) => ({ body: { limits: { max_upload_mb: { value: 64, saved: 64, default: 20, floor: 1, ceiling: 64, source: "admin", clamped: false }, pdf_max_pages: { value: 16, saved: null, default: 20, floor: 4, ceiling: 16, source: "env", clamped: true }, ...FILE_LIMITS }, memory: { limit_bytes: 1536 * 1024 ** 2, source: "host", send_budget_bytes: 64 * 1024 ** 2, max_image_bytes: 10 * 1024 ** 2 }, storage: STORAGE } }));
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

  it("Project files: three MB fields with GB beside them, the store's figures, and a Save of only this section's edits (M9.2a)", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    let limits: Record<string, { value: number; saved: number | null; default: number; floor: number; ceiling: number; source: string; clamped: boolean }> = {
      max_upload_mb: { value: 20, saved: null, default: 20, floor: 1, ceiling: 128, source: "env", clamped: false },
      pdf_max_pages: { value: 20, saved: null, default: 20, floor: 4, ceiling: 32, source: "env", clamped: false },
      ...structuredClone(FILE_LIMITS),
    };
    const memory = { limit_bytes: 4 * 1024 ** 3, source: "cgroup", send_budget_bytes: 828 * 1024 ** 2, max_image_bytes: 111 * 1024 ** 2 };
    on("GET", /^\/api\/admin\/settings$/, () => ({ body: { limits, memory, storage: STORAGE } }));
    on("PUT", /^\/api\/admin\/settings$/, (call) => {
      for (const [key, value] of Object.entries(call.body as Record<string, number | null>)) {
        const entry = limits[key];
        limits = {
          ...limits,
          [key]: value === null ? { ...entry, value: entry.default, saved: null, source: "env" } : { ...entry, value, saved: value, source: "admin" },
        };
      }
      return { body: { limits, memory, storage: { ...STORAGE, store_bytes: 4 * 1024 ** 3 } } };
    });
    mountAdmin();
    await until(() => document.querySelector("form.limits.files") !== null, "the project files form");
    const section = document.querySelector("section.project-files")!;
    expect(section.querySelector("h2")?.textContent).toBe("Project files");
    const form = (name: string) => document.querySelector<HTMLFormElement>(`form.limits.${name}`)!;
    const names = (name: string) => [...form(name).querySelectorAll("input")].map((el) => el.name);
    expect(names("uploads")).toEqual(["max_upload_mb", "pdf_max_pages"]);
    expect(names("files")).toEqual(["project_file_max_mb", "project_quota_mb", "min_free_disk_mb"]);
    const input = (name: string) => form("files").querySelector<HTMLInputElement>(`input[name="${name}"]`)!;
    const label = (name: string) => input(name).closest("label")!;
    const rowText = (name: string) => label(name).textContent?.replace(/\s+/g, " ").trim();
    const gb = (name: string) => label(name).querySelector(".gb")?.textContent?.trim();
    expect([input("project_file_max_mb").value, input("project_quota_mb").value, input("min_free_disk_mb").value]).toEqual(["1024", "10240", "20480"]);
    expect([gb("project_file_max_mb"), gb("project_quota_mb"), gb("min_free_disk_mb")]).toEqual(["= 1 GB", "= 10 GB", "= 20 GB"]);
    expect(rowText("project_file_max_mb")).toMatch(/^Largest file .*the default · up to 102400 \(100 GB\)$/);
    expect(rowText("project_quota_mb")).toMatch(/^Storage per person /);
    expect(rowText("min_free_disk_mb")).toMatch(/^Keep free on the data disk .*up to 1048576 \(1024 GB\)$/);
    expect([input("min_free_disk_mb").getAttribute("min"), input("min_free_disk_mb").getAttribute("max")]).toEqual(["4096", "1048576"]);
    /* The hints say what the disk keys do, never the memory wording. */
    const hints = [...form("files").querySelectorAll(".field-hint")].map((el) => el.textContent ?? "");
    expect(hints).toHaveLength(3);
    expect(hints[0]).toContain("streamed to disk");
    expect(hints.some((hint) => hint.includes("container's memory"))).toBe(false);
    /* App-wide totals only; the floor in force beside the free space. */
    const storage = [...section.querySelectorAll(".storage")].map((el) => el.textContent?.replace(/\s+/g, " ").trim());
    expect(storage).toEqual([
      `Stored across all users: 3.2 GB · Preview cache: 1.1 GB (measured ${relativeTime(SWEPT_AT)})`,
      "Free on the data disk: 959 GB · uploads stop below 20 GB",
    ]);
    expect(section.querySelector(".notice")).toBeNull();
    /* The GB figure follows the typing; under a GB it says nothing. */
    setValue("project_quota_mb", "51200", form("files"));
    expect(gb("project_quota_mb")).toBe("= 50 GB");
    setValue("project_quota_mb", "500", form("files"));
    expect(gb("project_quota_mb")).toBe("");
    setValue("project_quota_mb", "51200", form("files"));
    /* An unsaved edit in the other section stays out of this Save. */
    setValue("max_upload_mb", "50", form("uploads"));
    form("files").querySelector<HTMLButtonElement>("button[type=submit]")!.click();
    await until(() => calls.some((c) => c.method === "PUT"), "the PUT");
    expect(calls.filter((c) => c.method === "PUT")[0].body).toEqual({ project_quota_mb: 51200 });
    await until(() => form("files").querySelector(".status")?.textContent === "Saved", "saved");
    expect(form("uploads").querySelector(".status")).toBeNull();
    expect(rowText("project_quota_mb")).toContain("set here · default 10240 (10 GB)");
    /* The PUT's answer carries the figures too. */
    expect(section.querySelector(".storage")?.textContent).toContain("Stored across all users: 4 GB");
    form("uploads").querySelector<HTMLButtonElement>("button[type=submit]")!.click();
    await until(() => calls.filter((c) => c.method === "PUT").length === 2, "the second PUT");
    expect(calls.filter((c) => c.method === "PUT")[1].body).toEqual({ max_upload_mb: 50 });
    await until(() => form("uploads").querySelector(".status")?.textContent === "Saved", "saved uploads");
    /* Use default in this section clears its key alone; each one names its field. */
    expect(buttonByText("Use default", form("files")).getAttribute("aria-label")).toBe("Use default: Storage per person");
    buttonByText("Use default", form("files")).click();
    await until(() => calls.filter((c) => c.method === "PUT").length === 3, "the reset PUT");
    expect(calls.filter((c) => c.method === "PUT")[2].body).toEqual({ project_quota_mb: null });
    await until(() => input("project_quota_mb").value === "10240", "the default back");
    /* A non-number stops this section's Save and says so here only. */
    setValue("min_free_disk_mb", "plenty", form("files"));
    form("files").querySelector<HTMLButtonElement>("button[type=submit]")!.click();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(calls.filter((c) => c.method === "PUT")).toHaveLength(3);
    expect(form("files").querySelector(".error")?.textContent).toBe("Keep free on the data disk must be a whole number.");
    expect(form("uploads").querySelector(".error")).toBeNull();
  });

  it("Project files: the preview cache is not measured before the janitor's first sweep; a disk key's clamp names its ceiling, not memory", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/settings$/, () => ({
      body: {
        limits: {
          max_upload_mb: { value: 20, saved: null, default: 20, floor: 1, ceiling: 128, source: "env", clamped: false },
          pdf_max_pages: { value: 20, saved: null, default: 20, floor: 4, ceiling: 32, source: "env", clamped: false },
          ...FILE_LIMITS,
          project_file_max_mb: { value: 102400, saved: null, default: 204800, floor: 1, ceiling: 102400, source: "env", clamped: true },
          min_free_disk_mb: { value: 4096, saved: null, default: 0, floor: 4096, ceiling: 1048576, source: "env", clamped: true },
        },
        memory: { limit_bytes: 4 * 1024 ** 3, source: "cgroup", send_budget_bytes: 828 * 1024 ** 2, max_image_bytes: 111 * 1024 ** 2 },
        storage: { ...STORAGE, cache_bytes: 0, cache_swept_at: null },
      },
    }));
    mountAdmin();
    await until(() => document.querySelector("form.limits.files") !== null, "the project files form");
    expect(document.querySelector("section.project-files .storage")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Stored across all users: 3.2 GB · Preview cache: not measured yet",
    );
    const notes = Array.from(document.querySelectorAll("form.limits.files .field-hint.clamped"), (n) =>
      n.textContent?.replace(/\s+/g, " ").trim(),
    );
    expect(notes).toEqual([
      "The default is 204800, in force 102400: the most allowed is 102400.",
      "The default is 0, in force 4096: the least allowed is 4096.",
    ]);
    /* Raised to its floor, the field holds a value its own min accepts, so the section can save. */
    const floorInput = document.querySelectorAll<HTMLInputElement>("form.limits.files input")[2];
    expect(floorInput.value).toBe("4096");
    expect(floorInput.checkValidity()).toBe(true);
  });

  it("Project files says when the disk is low and when the janitor has paused itself (M9.2a)", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/settings$/, () => ({
      body: {
        limits: {
          max_upload_mb: { value: 20, saved: null, default: 20, floor: 1, ceiling: 128, source: "env", clamped: false },
          pdf_max_pages: { value: 20, saved: null, default: 20, floor: 4, ceiling: 32, source: "env", clamped: false },
          ...FILE_LIMITS,
        },
        memory: { limit_bytes: 4 * 1024 ** 3, source: "cgroup", send_budget_bytes: 828 * 1024 ** 2, max_image_bytes: 111 * 1024 ** 2 },
        storage: { ...STORAGE, data_free_bytes: 12 * 1024 ** 3, low_disk: true, janitor_brake: true },
      },
    }));
    mountAdmin();
    await until(() => document.querySelector("form.limits.files") !== null, "the project files form");
    const notices = [...document.querySelectorAll("section.project-files .notice")].map((el) =>
      el.textContent?.replace(/\s+/g, " ").trim(),
    );
    expect(notices).toEqual([
      "Low disk: uploads and new previews are refused until space is freed or the floor is lowered.",
      "Janitor paused: stored files without a database row. Review them on the Disk page.",
    ]);
    expect(text()).toContain("Free on the data disk: 12 GB · uploads stop below 20 GB");
    /* The Disk page is linked from the notice, routed in-app. */
    const link = document.querySelectorAll("section.project-files .notice")[1].querySelector<HTMLAnchorElement>("a")!;
    expect([link.textContent, link.getAttribute("href")]).toEqual(["Disk page", "/admin/disk"]);
    link.click();
    expect(navigate).toHaveBeenLastCalledWith("/admin/disk");
  });

  it("Project files links to the Disk page, whatever the limits did; a modified click is the browser's", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/settings$/, () => ({ status: 502, body: null }));
    mountAdmin();
    await until(() => text().includes("Could not load the limits"), "the limits' failure");
    const link = document.querySelector<HTMLAnchorElement>("section.project-files .section-head a")!;
    expect(link.textContent?.replace(/\s+/g, " ").trim()).toBe("Disk and cleanup ›");
    expect(link.getAttribute("href")).toBe("/admin/disk");
    expect(link.querySelector('[aria-hidden="true"]')?.textContent).toBe("›");
    /* Recorded at the document, after the app's handler, then stopped there (jsdom can't navigate). */
    let leftToBrowser = false;
    const record = (event: Event) => {
      leftToBrowser = !event.defaultPrevented;
      event.preventDefault();
    };
    document.addEventListener("click", record);
    link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, ctrlKey: true }));
    document.removeEventListener("click", record);
    expect(leftToBrowser).toBe(true);
    expect(navigate).not.toHaveBeenCalled();
    link.click();
    expect(navigate).toHaveBeenCalledWith("/admin/disk");
  });

  it("Project chats: the tool step limit in its own section under Project files, saved alone", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    let limits: Record<string, { value: number; saved: number | null; default: number; floor: number; ceiling: number; source: string; clamped: boolean }> = {
      max_upload_mb: { value: 20, saved: null, default: 20, floor: 1, ceiling: 128, source: "env", clamped: false },
      pdf_max_pages: { value: 20, saved: null, default: 20, floor: 4, ceiling: 32, source: "env", clamped: false },
      ...structuredClone(FILE_LIMITS),
      max_tool_steps: { value: 20, saved: null, default: 20, floor: 1, ceiling: 50, source: "env", clamped: false },
    };
    const memory = { limit_bytes: 4 * 1024 ** 3, source: "cgroup", send_budget_bytes: 828 * 1024 ** 2, max_image_bytes: 111 * 1024 ** 2 };
    on("GET", /^\/api\/admin\/settings$/, () => ({ body: { limits, memory, storage: STORAGE } }));
    on("PUT", /^\/api\/admin\/settings$/, (call) => {
      for (const [key, value] of Object.entries(call.body as Record<string, number | null>)) {
        const entry = limits[key];
        limits = {
          ...limits,
          [key]: value === null ? { ...entry, value: entry.default, saved: null, source: "env" } : { ...entry, value, saved: value, source: "admin" },
        };
      }
      return { body: { limits, memory, storage: STORAGE } };
    });
    mountAdmin();
    await until(() => document.querySelector("form.limits.chats") !== null, "the project chats form");
    const section = document.querySelector("section.project-chats")!;
    expect(section.querySelector("h2")?.textContent).toBe("Project chats");
    expect(section.previousElementSibling?.classList.contains("project-files")).toBe(true);
    const form = (name: string) => document.querySelector<HTMLFormElement>(`form.limits.${name}`)!;
    expect([...form("chats").querySelectorAll("input")].map((el) => el.name)).toEqual(["max_tool_steps"]);
    /* The step limit is in no other section. */
    expect(form("files").querySelector('input[name="max_tool_steps"]')).toBeNull();
    expect(form("uploads").querySelector('input[name="max_tool_steps"]')).toBeNull();
    const input = form("chats").querySelector<HTMLInputElement>('input[name="max_tool_steps"]')!;
    const label = input.closest("label")!;
    expect(label.textContent?.replace(/\s+/g, " ").trim()).toMatch(/^Tool steps per reply steps the default · up to 50$/);
    expect([input.value, input.getAttribute("min"), input.getAttribute("max")]).toEqual(["20", "1", "50"]);
    expect(form("chats").querySelector(".gb")).toBeNull();
    expect(form("chats").querySelector(".field-hint")?.textContent).toBe(
      "Applies while Project Mode is on. A reply that needs more steps is stopped and removed, and the message goes back to the composer.",
    );
    /* An unsaved edit elsewhere stays out of this section's Save. */
    setValue("max_upload_mb", "50", form("uploads"));
    setValue("max_tool_steps", "8", form("chats"));
    form("chats").querySelector<HTMLButtonElement>("button[type=submit]")!.click();
    await until(() => calls.some((c) => c.method === "PUT"), "the PUT");
    expect(calls.filter((c) => c.method === "PUT")[0].body).toEqual({ max_tool_steps: 8 });
    await until(() => form("chats").querySelector(".status")?.textContent === "Saved", "saved");
    expect(form("uploads").querySelector(".status")).toBeNull();
    expect(label.textContent).toContain("set here · default 20");
    buttonByText("Use default", form("chats")).click();
    await until(() => calls.filter((c) => c.method === "PUT").length === 2, "the reset PUT");
    expect(calls.filter((c) => c.method === "PUT")[1].body).toEqual({ max_tool_steps: null });
    await until(() => input.value === "20", "the default back");
  });

  it("Project chats: the change limit beside the step limit, 1 to 200 from the server, saved alone", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    let limits: Record<string, { value: number; saved: number | null; default: number; floor: number; ceiling: number; source: string; clamped: boolean }> = {
      max_upload_mb: { value: 20, saved: null, default: 20, floor: 1, ceiling: 128, source: "env", clamped: false },
      pdf_max_pages: { value: 20, saved: null, default: 20, floor: 4, ceiling: 32, source: "env", clamped: false },
      ...structuredClone(FILE_LIMITS),
      max_tool_steps: { value: 20, saved: null, default: 20, floor: 1, ceiling: 50, source: "env", clamped: false },
      max_file_changes: { value: 32, saved: null, default: 32, floor: 1, ceiling: 200, source: "env", clamped: false },
    };
    const memory = { limit_bytes: 4 * 1024 ** 3, source: "cgroup", send_budget_bytes: 828 * 1024 ** 2, max_image_bytes: 111 * 1024 ** 2 };
    on("GET", /^\/api\/admin\/settings$/, () => ({ body: { limits, memory, storage: STORAGE } }));
    on("PUT", /^\/api\/admin\/settings$/, (call) => {
      for (const [key, value] of Object.entries(call.body as Record<string, number | null>)) {
        const entry = limits[key];
        limits = {
          ...limits,
          [key]: value === null ? { ...entry, value: entry.default, saved: null, source: "env" } : { ...entry, value, saved: value, source: "admin" },
        };
      }
      return { body: { limits, memory, storage: STORAGE } };
    });
    mountAdmin();
    await until(() => document.querySelector("form.limits.chats") !== null, "the project chats form");
    const form = (name: string) => document.querySelector<HTMLFormElement>(`form.limits.${name}`)!;
    expect([...form("chats").querySelectorAll("input")].map((el) => el.name)).toEqual(["max_tool_steps", "max_file_changes"]);
    expect(form("files").querySelector('input[name="max_file_changes"]')).toBeNull();
    const input = form("chats").querySelector<HTMLInputElement>('input[name="max_file_changes"]')!;
    expect(input.closest("label")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "File changes per reply changes the default · up to 200",
    );
    expect([input.value, input.getAttribute("min"), input.getAttribute("max")]).toEqual(["32", "1", "200"]);
    expect([...form("chats").querySelectorAll(".field-hint")].map((hint) => hint.textContent)[1]).toBe(
      "Past the limit the model is told to finish. If it tries to change more anyway, its reply ends there and the files it changed are kept.",
    );
    expect(document.querySelector("section.project-chats > p.hint")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "A step is one model request that reads or changes the project's files or messages its other chats; a reply takes the steps it needs, then answers. The environment sets the defaults; a value saved here applies from the next reply, no restart needed.",
    );
    setValue("max_file_changes", "64", form("chats"));
    form("chats").querySelector<HTMLButtonElement>("button[type=submit]")!.click();
    await until(() => calls.some((c) => c.method === "PUT"), "the PUT");
    expect(calls.filter((c) => c.method === "PUT")[0].body).toEqual({ max_file_changes: 64 });
    await until(() => form("chats").querySelector(".status")?.textContent === "Saved", "saved");
    buttonByText("Use default", form("chats")).click();
    await until(() => calls.filter((c) => c.method === "PUT").length === 2, "the reset PUT");
    expect(calls.filter((c) => c.method === "PUT")[1].body).toEqual({ max_file_changes: null });
    await until(() => input.value === "32", "the default back");
  });

  it("Project chats: the message limit beside the step and change limits, 1 to 64 from the server, default 8, saved alone", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    let limits: Record<string, { value: number; saved: number | null; default: number; floor: number; ceiling: number; source: string; clamped: boolean }> = {
      max_upload_mb: { value: 20, saved: null, default: 20, floor: 1, ceiling: 128, source: "env", clamped: false },
      pdf_max_pages: { value: 20, saved: null, default: 20, floor: 4, ceiling: 32, source: "env", clamped: false },
      ...structuredClone(FILE_LIMITS),
      max_tool_steps: { value: 20, saved: null, default: 20, floor: 1, ceiling: 50, source: "env", clamped: false },
      max_file_changes: { value: 32, saved: null, default: 32, floor: 1, ceiling: 200, source: "env", clamped: false },
      max_messages: { value: 8, saved: null, default: 8, floor: 1, ceiling: 64, source: "env", clamped: false },
    };
    const memory = { limit_bytes: 4 * 1024 ** 3, source: "cgroup", send_budget_bytes: 828 * 1024 ** 2, max_image_bytes: 111 * 1024 ** 2 };
    on("GET", /^\/api\/admin\/settings$/, () => ({ body: { limits, memory, storage: STORAGE } }));
    on("PUT", /^\/api\/admin\/settings$/, (call) => {
      for (const [key, value] of Object.entries(call.body as Record<string, number | null>)) {
        const entry = limits[key];
        limits = {
          ...limits,
          [key]: value === null ? { ...entry, value: entry.default, saved: null, source: "env" } : { ...entry, value, saved: value, source: "admin" },
        };
      }
      return { body: { limits, memory, storage: STORAGE } };
    });
    mountAdmin();
    await until(() => document.querySelector("form.limits.chats") !== null, "the project chats form");
    const form = (name: string) => document.querySelector<HTMLFormElement>(`form.limits.${name}`)!;
    expect([...form("chats").querySelectorAll("input")].map((el) => el.name)).toEqual([
      "max_tool_steps",
      "max_file_changes",
      "max_messages",
    ]);
    const input = form("chats").querySelector<HTMLInputElement>('input[name="max_messages"]')!;
    expect(input.closest("label")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Messages per reply messages the default · up to 64",
    );
    expect([input.value, input.getAttribute("min"), input.getAttribute("max")]).toEqual(["8", "1", "64"]);
    expect([...form("chats").querySelectorAll(".field-hint")].map((hint) => hint.textContent)[2]).toBe(
      "Notes and questions one reply may send to the project's other chats. Past the limit a further one is refused and the reply carries on.",
    );
    setValue("max_messages", "16", form("chats"));
    form("chats").querySelector<HTMLButtonElement>("button[type=submit]")!.click();
    await until(() => calls.some((c) => c.method === "PUT"), "the PUT");
    expect(calls.filter((c) => c.method === "PUT")[0].body).toEqual({ max_messages: 16 });
    await until(() => input.value === "16", "saved");
  });

  it("Project chats: automatic replies in a row (1–100) and at once (0–8), saved like the rest", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    let limits: Record<string, { value: number; saved: number | null; default: number; floor: number; ceiling: number; source: string; clamped: boolean }> = {
      max_upload_mb: { value: 20, saved: null, default: 20, floor: 1, ceiling: 128, source: "env", clamped: false },
      pdf_max_pages: { value: 20, saved: null, default: 20, floor: 4, ceiling: 32, source: "env", clamped: false },
      ...structuredClone(FILE_LIMITS),
      max_tool_steps: { value: 20, saved: null, default: 20, floor: 1, ceiling: 50, source: "env", clamped: false },
      max_file_changes: { value: 32, saved: null, default: 32, floor: 1, ceiling: 200, source: "env", clamped: false },
      max_messages: { value: 8, saved: null, default: 8, floor: 1, ceiling: 64, source: "env", clamped: false },
      hop_budget: { value: 10, saved: null, default: 10, floor: 1, ceiling: 100, source: "env", clamped: false },
      auto_cap: { value: 1, saved: null, default: 1, floor: 0, ceiling: 8, source: "env", clamped: false },
    };
    const memory = { limit_bytes: 4 * 1024 ** 3, source: "cgroup", send_budget_bytes: 828 * 1024 ** 2, max_image_bytes: 111 * 1024 ** 2 };
    on("GET", /^\/api\/admin\/settings$/, () => ({ body: { limits, memory, storage: STORAGE } }));
    on("PUT", /^\/api\/admin\/settings$/, (call) => {
      for (const [key, value] of Object.entries(call.body as Record<string, number | null>)) {
        const entry = limits[key];
        limits = {
          ...limits,
          [key]: value === null ? { ...entry, value: entry.default, saved: null, source: "env" } : { ...entry, value, saved: value, source: "admin" },
        };
      }
      return { body: { limits, memory, storage: STORAGE } };
    });
    mountAdmin();
    await until(() => document.querySelector("form.limits.chats") !== null, "the project chats form");
    const form = (name: string) => document.querySelector<HTMLFormElement>(`form.limits.${name}`)!;
    expect([...form("chats").querySelectorAll("input")].map((el) => el.name)).toEqual([
      "max_tool_steps",
      "max_file_changes",
      "max_messages",
      "hop_budget",
      "auto_cap",
    ]);
    const replies = form("chats").querySelector<HTMLInputElement>('input[name="hop_budget"]')!;
    const atOnce = form("chats").querySelector<HTMLInputElement>('input[name="auto_cap"]')!;
    expect(replies.closest("label")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Automatic replies in a row replies the default · up to 100",
    );
    expect(atOnce.closest("label")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Automatic replies at once replies the default · up to 8",
    );
    expect([replies.value, replies.getAttribute("min"), replies.getAttribute("max")]).toEqual(["10", "1", "100"]);
    expect([atOnce.value, atOnce.getAttribute("min"), atOnce.getAttribute("max")]).toEqual(["1", "0", "8"]);
    const hints = [...form("chats").querySelectorAll(".field-hint")].map((hint) => hint.textContent ?? "");
    expect(hints[3]).toBe(
      "How many times chats may answer each other automatically after one message of a person's before the replies pause and ask them to continue. Continuing allows this many more.",
    );
    expect(hints[4]).toBe(
      "Across the whole server; each project runs one at a time, and people's own messages always go first. 0 puts every automatic reply on hold: one already running finishes, the rest wait until this is raised, and people can still answer and send as usual. To hold only one project's, use Stop automatic replies on its page.",
    );
    for (const hint of hints) expect(hint).not.toMatch(/\bchain\b|\binbox\b|\b0 holds\b/i);
    setValue("auto_cap", "3", form("chats"));
    form("chats").querySelector<HTMLButtonElement>("button[type=submit]")!.click();
    await until(() => calls.some((c) => c.method === "PUT"), "the PUT");
    expect(calls.filter((c) => c.method === "PUT")[0].body).toEqual({ auto_cap: 3 });
    await until(() => atOnce.value === "3", "saved");
    await until(() => form("chats").querySelector(".status")?.textContent === "Saved", "the first save");
    /* 0, the report's floor, holds every automatic reply: saved like any other value. */
    setValue("auto_cap", "0", form("chats"));
    form("chats").querySelector<HTMLButtonElement>("button[type=submit]")!.click();
    await until(() => calls.filter((c) => c.method === "PUT").length === 2, "the second PUT");
    expect(calls.filter((c) => c.method === "PUT")[1].body).toEqual({ auto_cap: 0 });
    await until(() => form("chats").querySelector(".status")?.textContent === "Saved", "saved");
    expect(atOnce.value).toBe("0");
    expect(form("chats").querySelector(".error")).toBeNull();
    expect(atOnce.closest("label")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Automatic replies at once replies set here · default 1 Use default · up to 8",
    );
  });

  it("Project chats shows no empty form when the server serves no step limit", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/prompts$/, () => ({ body: [] }));
    on("GET", /^\/api\/admin\/settings$/, () => ({
      body: {
        limits: {
          max_upload_mb: { value: 20, saved: null, default: 20, floor: 1, ceiling: 128, source: "env", clamped: false },
          pdf_max_pages: { value: 20, saved: null, default: 20, floor: 4, ceiling: 32, source: "env", clamped: false },
          ...FILE_LIMITS,
        },
        memory: { limit_bytes: 4 * 1024 ** 3, source: "cgroup", send_budget_bytes: 828 * 1024 ** 2, max_image_bytes: 111 * 1024 ** 2 },
        storage: STORAGE,
      },
    }));
    mountAdmin();
    await until(() => document.querySelector("form.limits.files") !== null, "the limits");
    expect(document.querySelector("section.project-chats h2")?.textContent).toBe("Project chats");
    expect(document.querySelector("form.limits.chats")).toBeNull();
  });

  it("has no links row or heading of its own: the shell's trail titles it", async () => {
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ body: [] }));
    mountAdmin();
    await until(() => text().includes("Endpoints"), "the Endpoints section");
    expect(document.querySelector("nav")).toBeNull();
    expect(document.querySelector("h1")).toBeNull();
    expect(text()).not.toContain("← Chat");
  });

  describe("Modes", () => {
    const CONFIRM =
      "Turn Project Mode off? Nobody will be able to open their projects until it's back on. Nothing is deleted. A reply that is reading project files is stopped and its message returned to the chat. Automatic replies stop, and wait for Resume when it's back on.";

    function projectSwitch(): HTMLInputElement {
      const input = document.querySelector<HTMLInputElement>('section.modes input[role="switch"]');
      if (input === null) throw new Error("no Project Mode switch");
      return input;
    }

    function outcomeLine(): string | null {
      return document.querySelector('section.modes [role="status"]')?.textContent?.trim() ?? null;
    }

    function serve(project: boolean, put: Handler = (call) => ({ body: call.body })): void {
      on("GET", /^\/api\/admin\/modes$/, () => ({ body: { project } }));
      on("PUT", /^\/api\/admin\/modes$/, put);
    }

    it("comes first: Simple Mode always on, and Project Mode's switch as the server has it", async () => {
      serve(false);
      mountAdmin();
      await until(() => document.querySelector('input[role="switch"]') !== null, "the switch");
      expect([...document.querySelectorAll(".inner > section h2")].map((h) => h.textContent)).toEqual([
        "Modes",
        "Endpoints",
        "Uploads",
        "Project files",
        "Project chats",
        "Shared prompt presets",
      ]);
      const section = document.querySelector("section.modes")!;
      expect(section.textContent).toContain("Simple Mode — Always on.");
      const input = projectSwitch();
      expect(input.type).toBe("checkbox");
      expect(input.checked).toBe(false);
      expect(input.closest("label")?.textContent?.trim()).toBe("Project Mode");
      const hint = document.getElementById(input.getAttribute("aria-describedby")!);
      expect(hint?.textContent?.replace(/\s+/g, " ").trim()).toBe(
        "Projects with their own files and chats. Turned off, it disappears for everyone and its pages won't open; nothing is deleted, and turning it back on brings everything back.",
      );
      expect(outcomeLine()).toBeNull();
      expect(callsTo("GET", "/api/admin/modes")).toHaveLength(1);
    });

    it("M16: while it is off, the project limit forms are replaced by one line; storage and the Disk link stay", async () => {
      serve(false);
      on("GET", /^\/api\/admin\/settings$/, () => ({
        body: {
          limits: {
            max_upload_mb: { value: 20, saved: null, default: 20, floor: 1, ceiling: 128, source: "env", clamped: false },
            pdf_max_pages: { value: 20, saved: null, default: 20, floor: 4, ceiling: 32, source: "env", clamped: false },
            ...FILE_LIMITS,
          },
          memory: { limit_bytes: 4 * 1024 ** 3, source: "cgroup", send_budget_bytes: 828 * 1024 ** 2, max_image_bytes: 111 * 1024 ** 2 },
          storage: STORAGE,
        },
      }));
      on("PUT", /^\/api\/admin\/modes$/, (call) => ({ body: call.body }));
      mountAdmin();
      await until(() => document.querySelector("section.project-files .mode-off") !== null, "the off line");
      for (const name of ["project-files", "project-chats"]) {
        expect(document.querySelector(`section.${name} .mode-off`)?.textContent).toBe(
          "Project Mode is off; these limits apply when it is on.",
        );
      }
      expect(document.querySelector("form.limits.files")).toBeNull();
      expect(document.querySelector("form.limits.uploads")).not.toBeNull();
      expect(document.querySelector("section.project-files .storage")).not.toBeNull();
      expect(document.querySelector("section.project-files .section-head a")).not.toBeNull();
      projectSwitch().click();
      await until(() => document.querySelector("form.limits.files") !== null, "the forms back once it is on");
      expect(document.querySelector(".mode-off")).toBeNull();
    });

    it("turning it on saves at once, without asking: the PUT, the outcome line, onmodes", async () => {
      serve(false);
      const ask = vi.fn(() => true);
      vi.stubGlobal("confirm", ask);
      const onmodes = vi.fn();
      mountAdmin(admin, onmodes);
      await until(() => document.querySelector('input[role="switch"]') !== null, "the switch");
      projectSwitch().click();
      flushSync();
      await until(() => outcomeLine() === "Project Mode is on.", "the outcome");
      const puts = callsTo("PUT", "/api/admin/modes");
      expect(puts.map((call) => call.body)).toEqual([{ project: true }]);
      expect(puts[0].headers["Content-Type"]).toBe("application/json");
      expect(ask).not.toHaveBeenCalled();
      /* Its first read tells the shell too, then the save. */
      expect(onmodes.mock.calls).toEqual([[{ project: false }], [{ project: true }]]);
      expect(projectSwitch().checked).toBe(true);
      expect(projectSwitch().disabled).toBe(false);
    });

    it("keeps focus while it saves: aria-disabled, never disabled, a press meanwhile changing nothing", async () => {
      let release: () => void = () => {};
      const held = new Promise<void>((resolve) => (release = resolve));
      serve(false, async (call) => {
        await held;
        return { body: call.body };
      });
      mountAdmin();
      await until(() => document.querySelector('input[role="switch"]') !== null, "the switch");
      const input = projectSwitch();
      input.focus();
      input.click();
      flushSync();
      expect([input.getAttribute("aria-disabled"), input.disabled]).toEqual(["true", false]);
      input.click();
      flushSync();
      expect(input.checked).toBe(true);
      release();
      await until(() => outcomeLine() === "Project Mode is on.", "the outcome");
      expect(callsTo("PUT", "/api/admin/modes")).toHaveLength(1);
      expect(document.activeElement).toBe(input);
      expect(input.hasAttribute("aria-disabled")).toBe(false);
    });

    it("follows the shell's mode when it changes later (a refusal elsewhere), not what it held at first", async () => {
      serve(true);
      const me = reactive({ ...admin, modes: { project: false } });
      mountAdmin(me);
      /* Its own read wins over the shell's stale "off". */
      await until(() => document.querySelector<HTMLInputElement>('input[role="switch"]')?.checked === true, "on");
      me.modes = { project: false };
      flushSync();
      expect(projectSwitch().checked).toBe(true);
      me.modes = { project: true };
      flushSync();
      me.modes = { project: false };
      flushSync();
      expect(projectSwitch().checked).toBe(false);
    });

    it("turning it off asks first: Cancel sends nothing and leaves it on; OK saves, says so and tells the shell", async () => {
      serve(true);
      const answers = [false, true];
      const ask = vi.fn((_message: string) => answers.shift()!);
      vi.stubGlobal("confirm", ask);
      const onmodes = vi.fn();
      mountAdmin(admin, onmodes);
      await until(
        () => document.querySelector<HTMLInputElement>('input[role="switch"]')?.checked === true,
        "the switch, on",
      );
      projectSwitch().click();
      flushSync();
      expect(ask.mock.calls).toEqual([[CONFIRM]]);
      expect(projectSwitch().checked).toBe(true);
      await new Promise((resolve) => setTimeout(resolve, 10));
      expect(callsTo("PUT", "/api/admin/modes")).toHaveLength(0);
      /* Only its first read reached the shell. */
      expect(onmodes.mock.calls).toEqual([[{ project: true }]]);
      expect(outcomeLine()).toBeNull();

      projectSwitch().click();
      flushSync();
      await until(() => outcomeLine() === "Project Mode is off.", "the outcome");
      expect(ask).toHaveBeenCalledTimes(2);
      expect(callsTo("PUT", "/api/admin/modes").map((call) => call.body)).toEqual([{ project: false }]);
      expect(projectSwitch().checked).toBe(false);
      expect(onmodes.mock.calls).toEqual([[{ project: true }], [{ project: false }]]);
    });

    it("a refused save says why and puts the switch back, telling the shell nothing", async () => {
      serve(false, () => ({ status: 403, body: { detail: "admin only" } }));
      const onmodes = vi.fn();
      mountAdmin(admin, onmodes);
      await until(() => document.querySelector('input[role="switch"]') !== null, "the switch");
      projectSwitch().click();
      flushSync();
      await until(() => document.querySelector("section.modes .error") !== null, "the error");
      expect(document.querySelector("section.modes .error")?.textContent).toBe(
        "Could not change Project Mode: admin only.",
      );
      expect(projectSwitch().checked).toBe(false);
      expect(outcomeLine()).toBeNull();
      /* Only its first read reached the shell. */
      expect(onmodes.mock.calls).toEqual([[{ project: false }]]);
    });

    it("a GET that fails says so in place of the switch", async () => {
      on("GET", /^\/api\/admin\/modes$/, () => ({ status: 502, body: { detail: "bad gateway" } }));
      mountAdmin();
      await until(() => document.querySelector("section.modes .error") !== null, "the error");
      expect(document.querySelector("section.modes .error")?.textContent).toBe(
        "Could not load the modes: bad gateway.",
      );
      expect(document.querySelector('input[role="switch"]')).toBeNull();
      expect(document.querySelector("section.modes")?.textContent).toContain("Simple Mode — Always on.");
    });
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
    const onname = vi.fn();
    mountEndpoint("e1", admin, onname);
    await until(() => document.querySelectorAll("tr.model").length === 3, "the model table");

    /* The name is the shell's header title, not the page's own. */
    expect(onname).toHaveBeenLastCalledWith("e1", "Local vLLM");
    expect(document.querySelector("h1")).toBeNull();
    expect(document.querySelector("nav")).toBeNull();
    expect(text().startsWith("Reachable — 2 models listed.")).toBe(true);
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
      tools: false,
      tool_pictures: false,
      /* A new row's blank cap is OMITTED — the server fills a quarter of the window. */
      display_name: "Alpha",
      ...ALWAYS_ON,
    });
    expect(modelRow("alpha").querySelector(".badge.off")).toBeNull();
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

    buttonByText("Edit", modelRow("beta")).click();
    flushSync();
    buttonByText("Delete row", document.querySelector("form.model-form")!).click();
    await until(() => badgeOf("beta") === "new", "beta's badge to fall back to new");
    const [del] = callsTo("DELETE", "/api/admin/endpoints/e1/models/beta");
    expect(del.headers["Content-Type"]).toBe("application/json");
    expect(modelRow("beta").textContent).not.toContain("Beta");

    buttonByText("Edit", modelRow("gamma")).click();
    flushSync();
    buttonByText("Delete row", document.querySelector("form.model-form")!).click();
    await until(() => document.querySelectorAll("tr.model").length === 2, "gamma's row to vanish");
    expect(() => modelRow("gamma")).toThrow();
    expect(callsTo("GET", "/api/admin/endpoints/e1")).toHaveLength(1);
  });

  it("reports its name for the header on load, after a save that renames, and null when not found", async () => {
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: detailA() }));
    on("PUT", /^\/api\/admin\/endpoints\/e1$/, (call) => ({
      body: { ...endpointA, ...(call.body as object), api_key: null },
    }));
    const onname = vi.fn();
    mountEndpoint("e1", admin, onname);
    await until(() => document.querySelector('input[name="name"]') !== null, "the endpoint form");
    expect(onname).toHaveBeenLastCalledWith("e1", "Local vLLM");
    setValue("name", "Box");
    buttonByText("Save endpoint").click();
    await until(() => text().includes("Saved."), "the save");
    expect(onname).toHaveBeenLastCalledWith("e1", "Box");
    unmount(component!);
    component = null;
    document.body.innerHTML = "";

    on("GET", /^\/api\/admin\/endpoints\/nope$/, () => ({ status: 404, body: { detail: "no such endpoint" } }));
    const missing = vi.fn();
    mountEndpoint("nope", admin, missing);
    await until(() => text().includes("Endpoint not found"), "the not-found state");
    expect(missing).toHaveBeenLastCalledWith("nope", null);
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

  it("the key field's Show toggle reveals only what is typed, and is hidden again after a save and on another endpoint", async () => {
    on("GET", /^\/api\/admin\/endpoints\/e[12]$/, () => ({ body: detailA() }));
    on("PUT", /^\/api\/admin\/endpoints\/e1$/, (call) => ({
      body: { ...endpointA, ...(call.body as object), api_key: "****wxyz" },
    }));
    mountEndpoint();
    await until(() => document.querySelector('input[name="name"]') !== null, "the endpoint form");
    const toggle = () => document.querySelector<HTMLButtonElement>('button[aria-label="Show api key"], button[aria-label="Hide api key"]')!;
    expect(field<HTMLInputElement>("api_key").value).toBe("");
    expect(field<HTMLInputElement>("api_key").type).toBe("password");
    expect(field<HTMLInputElement>("api_key").getAttribute("spellcheck")).toBe("false");
    setValue("api_key", "sk-new-wxyz");
    toggle().click();
    flushSync();
    expect(field<HTMLInputElement>("api_key").type).toBe("text");
    buttonByText("Save endpoint").click();
    await until(() => field<HTMLInputElement>("api_key").value === "", "the key field to clear");
    expect(field<HTMLInputElement>("api_key").type).toBe("password");
    expect(toggle().getAttribute("aria-pressed")).toBe("false");
    field<HTMLInputElement>("clear_api_key").click();
    flushSync();
    expect(toggle().disabled).toBe(true);
  });

  it("the key field starts hidden on another endpoint, even shown empty before", async () => {
    on("GET", /^\/api\/admin\/endpoints\/e[12]$/, () => ({ body: detailA() }));
    component = mount(AdminEndpointHost, { target: document.body, props: { me: admin, navigate } });
    await until(() => document.querySelector('input[name="api_key"]') !== null, "the endpoint form");
    document.querySelector<HTMLButtonElement>('button[aria-label="Show api key"]')!.click();
    flushSync();
    expect(field<HTMLInputElement>("api_key").type).toBe("text");
    (component as { go: (id: string) => void }).go("e2");
    await until(() => callsTo("GET", "/api/admin/endpoints/e2").length === 1, "the other endpoint");
    await until(() => document.querySelector('input[name="api_key"]') !== null, "its form");
    expect(field<HTMLInputElement>("api_key").type).toBe("password");
  });

  it("M16 delete endpoint: the confirm says what is erased when chats use it; declined sends nothing; a 204 navigates back", async () => {
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: { ...detailA(), chats: 3 } }));
    on("DELETE", /^\/api\/admin\/endpoints\/e1$/, () => ({ status: 204 }));
    const ask = vi.fn(() => false);
    vi.stubGlobal("confirm", ask);
    mountEndpoint();
    await until(() => document.querySelector('input[name="name"]') !== null, "the endpoint form");
    buttonByText("Delete endpoint").click();
    await until(() => ask.mock.calls.length === 1, "the confirm");
    expect(ask).toHaveBeenCalledWith(
      '3 chats use the endpoint "Local vLLM". Removing it erases its address, key, and every model\'s settings and measurements. There is no undo. The chats stay readable and can continue on another model.',
    );
    expect(callsTo("DELETE", "/api/admin/endpoints/e1")).toHaveLength(0);
    ask.mockReturnValue(true);
    buttonByText("Delete endpoint").click();
    await until(() => navigate.mock.calls.length === 1, "navigation back");
    expect(navigate).toHaveBeenCalledWith("/admin");
  });

  it("M16 delete endpoint: unused, the confirm is the plain one", async () => {
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: { ...detailA(), chats: 0 } }));
    const ask = vi.fn(() => false);
    vi.stubGlobal("confirm", ask);
    mountEndpoint();
    await until(() => document.querySelector('input[name="name"]') !== null, "the endpoint form");
    buttonByText("Delete endpoint").click();
    await until(() => ask.mock.calls.length === 1, "the confirm");
    expect(ask).toHaveBeenCalledWith('Delete the endpoint "Local vLLM" and its model settings?');
  });

  it("M16 delete endpoint: the confirm counts chats made after the page loaded", async () => {
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: { ...detailA(), chats: 0 } }));
    on("GET", /^\/api\/admin\/endpoints$/, () => ({
      body: [{ ...detailA(), id: "e2", chats: 9 }, { ...detailA(), chats: 2 }],
    }));
    const ask = vi.fn((_message?: string) => false);
    vi.stubGlobal("confirm", ask);
    mountEndpoint();
    await until(() => document.querySelector('input[name="name"]') !== null, "the endpoint form");
    buttonByText("Delete endpoint").click();
    await until(() => ask.mock.calls.length === 1, "the confirm");
    expect(String(ask.mock.calls[0][0])).toMatch(/^2 chats use the endpoint "Local vLLM"/);
  });

  it("M16 delete endpoint: a failed recount falls back to the loaded count", async () => {
    on("GET", /^\/api\/admin\/endpoints\/e1$/, () => ({ body: { ...detailA(), chats: 4 } }));
    on("GET", /^\/api\/admin\/endpoints$/, () => ({ status: 500, body: { detail: "boom" } }));
    const ask = vi.fn((_message?: string) => false);
    vi.stubGlobal("confirm", ask);
    mountEndpoint();
    await until(() => document.querySelector('input[name="name"]') !== null, "the endpoint form");
    buttonByText("Delete endpoint").click();
    await until(() => ask.mock.calls.length === 1, "the confirm");
    expect(String(ask.mock.calls[0][0])).toMatch(/^4 chats use/);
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
