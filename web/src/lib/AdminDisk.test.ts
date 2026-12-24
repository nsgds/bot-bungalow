/* The Disk page (AdminDisk.svelte) against a scripted global fetch: the
 * figures it shows (sizes only, the people with nothing counted), each
 * cleanup form's live figure (debounced, a stale answer dropped), the
 * confirm's wording and the body the cleanup sends, the report, the
 * refusals, and the janitor's tools — Clear preview cache, Run cleanup now
 * and the stray review, which exists only while the janitor is paused. The
 * attachment copies made for chats are a figure of their own, in no
 * person's space and untouched by Clear preview cache. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import type { CleanupPreview, DiskFigures, JanitorRun, Me } from "./api";
import { formatSize } from "./attachments";
import { relativeTime } from "./time";
import AdminDisk from "./AdminDisk.svelte";
import source from "./AdminDisk.svelte?raw";

const MB = 1024 ** 2;
const GB = 1024 ** 3;

/* ---- scripted fetch --------------------------------------------------------- */

interface Call {
  method: string;
  path: string;
  body: unknown;
}
interface Reply {
  status?: number;
  body?: unknown;
}
type Handler = (call: Call) => Reply | Promise<Reply>;

const calls: Call[] = [];
let routes: Array<{ method: string; path: string; handler: Handler }> = [];

function on(method: string, path: string, handler: Handler): void {
  routes = [{ method, path, handler }, ...routes.filter((r) => !(r.method === method && r.path === path))];
}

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

const PREVIEW = "/api/admin/disk/cleanup/preview";
const CLEANUP = "/api/admin/disk/cleanup";

/* ---- fixtures ---------------------------------------------------------------- */

const admin: Me = {
  uid: "root",
  username: "root",
  is_admin: true,
  may_create_projects: true,
  modes: { project: true },
};

const MEASURED = new Date(Date.now() - 12 * 60000).toISOString();

function figures(users?: DiskFigures["users"], app: Partial<DiskFigures["app"]> = {}, others = 19): DiskFigures {
  const rows = users ?? [
    { uid: "u-alice", username: "alice", simple_bytes: 1.2 * GB, project_bytes: 2 * GB },
    { uid: "u-bob", username: "bob", simple_bytes: 300 * MB, project_bytes: 0 },
    { uid: "u-carol", username: "carol", simple_bytes: 0, project_bytes: 12 * MB },
  ];
  return {
    users: rows,
    total: {
      simple_bytes: rows.reduce((sum, row) => sum + row.simple_bytes, 0),
      project_bytes: rows.reduce((sum, row) => sum + row.project_bytes, 0),
    },
    others,
    app: {
      data_free_bytes: 959 * GB,
      min_free_bytes: 20 * GB,
      low_disk: false,
      cache_bytes: 1.1 * GB,
      cache_measured_at: MEASURED,
      copies_bytes: 120 * MB,
      database_bytes: 2 * GB,
      janitor_brake: false,
      strays: null,
      ...app,
    },
  };
}

function preview(count: number, bytes: number, uids_matched: string[]): CleanupPreview {
  return { cutoff: "2026-06-29T12:00:00.000000+00:00", count, bytes, uids_matched };
}

function janitorRun(report: Partial<JanitorRun["report"]> = {}, paused = false): JanitorRun {
  const none = { count: 0, bytes: 0 };
  return {
    report: {
      unsent_uploads: none,
      partial_files: none,
      abandoned_uploads: none,
      strays_removed: none,
      strays_held: none,
      previews_removed: none,
      previews_evicted: none,
      copies_removed: none,
      ...report,
    },
    cache_bytes: 0,
    paused,
  };
}

function refusal(status: number, error: string, message: string, extra: Record<string, unknown> = {}): Reply {
  return { status, body: { detail: { error, message, ...extra } } };
}

/* ---- DOM helpers ------------------------------------------------------------- */

let component: Record<string, unknown> | null = null;

async function until(cond: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < 400; i++) {
    if (cond()) return;
    await new Promise((r) => setTimeout(r, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

const pause = (ms: number) => new Promise((r) => setTimeout(r, ms));
const squash = (el: Element | null | undefined) => el?.textContent?.replace(/\s+/g, " ").trim() ?? null;

function form(mode: "simple" | "project"): HTMLFormElement {
  const el = document.querySelector<HTMLFormElement>(`form.cleanup.${mode}`);
  if (el === null) throw new Error(`no ${mode} form`);
  return el;
}

function box(mode: "simple" | "project", uid: string): HTMLInputElement {
  const el = form(mode).querySelector<HTMLInputElement>(`input[type="checkbox"][value="${uid}"]`);
  if (el === null) throw new Error(`no box for ${uid}`);
  return el;
}

function tick(mode: "simple" | "project", uid: string): void {
  box(mode, uid).click();
  flushSync();
}

function days(mode: "simple" | "project", value: string): void {
  const input = form(mode).querySelector<HTMLInputElement>('input[type="number"]')!;
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

/* What is shown, and what a screen reader was last told. */
function figure(mode: "simple" | "project"): string | null {
  return squash(form(mode).querySelector(".figure"));
}
function announced(mode: "simple" | "project"): string | null {
  return squash(form(mode).querySelector('[aria-live="polite"]'));
}

function deleteButton(mode: "simple" | "project"): HTMLButtonElement {
  return form(mode).querySelector<HTMLButtonElement>("button.danger")!;
}

function buttonByText(label: string, root: ParentNode = document): HTMLButtonElement {
  const button = [...root.querySelectorAll("button")].find((b) => b.textContent?.trim() === label);
  if (button === undefined) throw new Error(`no button "${label}"`);
  return button;
}

function status(root: ParentNode, selector = '[role="status"]'): string | null {
  return squash(root.querySelector(selector)) || null;
}

function mountPage(me: Me = admin): void {
  component = mount(AdminDisk, { target: document.body, props: { me } });
}

async function mountLoaded(me: Me = admin): Promise<void> {
  mountPage(me);
  await until(() => document.querySelector("form.cleanup.project") !== null, "the page");
}

let confirmAsk = vi.fn<(message: string) => boolean>(() => true);

beforeEach(() => {
  calls.length = 0;
  routes = [];
  document.body.innerHTML = "";
  vi.stubGlobal("fetch", async (path: string, init: RequestInit = {}) => {
    const method = (init.method ?? "GET").toUpperCase();
    const call: Call = { method, path, body: typeof init.body === "string" ? JSON.parse(init.body) : null };
    calls.push(call);
    const route = routes.find((r) => r.method === method && r.path === path);
    if (route === undefined) return reply({ status: 500, body: { detail: `unrouted ${method} ${path}` } });
    return reply(await route.handler(call));
  });
  confirmAsk = vi.fn<(message: string) => boolean>(() => true);
  vi.stubGlobal("confirm", confirmAsk);
  on("GET", "/api/admin/disk", () => ({ body: figures() }));
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

/* ---- the figures ---------------------------------------------------------------- */

describe("the figures", () => {
  it("the disk, the preview cache, the database file: app-wide lines", async () => {
    await mountLoaded();
    const disk = document.querySelector("section.data-disk")!;
    const lines = [...disk.querySelectorAll(".line")].map(squash);
    expect(lines).toEqual([
      "Free on the data disk: 959 GB · uploads stop below 20 GB",
      `Preview cache: 1.1 GB (measured ${relativeTime(MEASURED)})`,
      "Attachment copies: 120 MB — made for chats, not counted in anyone's space",
      "Database file: 2 GB — chat text lives here; it keeps its size when chats are deleted and reuses the space.",
    ]);
    expect(disk.querySelector(".notice")).toBeNull();
    expect(buttonByText("Clear preview cache", disk)).toBeTruthy();
    expect(buttonByText("Run cleanup now", disk).getAttribute("aria-describedby")).toBe("janitor-hint");
    expect(squash(document.getElementById("janitor-hint"))).toMatch(/^The same cleanup runs every hour\./);
  });

  it("before the cache is first measured it says so; a low disk has its notice", async () => {
    on("GET", "/api/admin/disk", () => ({ body: figures(undefined, { cache_measured_at: null, cache_bytes: 0, low_disk: true }) }));
    await mountLoaded();
    const disk = document.querySelector("section.data-disk")!;
    expect(squash(disk.querySelector(".cache"))).toBe("Preview cache: not measured yet");
    /* The copies are measured on their own. */
    expect(squash(disk.querySelector(".copies"))).toBe(
      "Attachment copies: 120 MB — made for chats, not counted in anyone's space",
    );
    expect(squash(disk.querySelector(".notice"))).toBe(
      "Low disk: uploads and new previews are refused until space is freed or the floor is lowered.",
    );
  });

  it("copies not measured yet say so, whatever the preview cache's figure", async () => {
    on("GET", "/api/admin/disk", () => ({ body: figures(undefined, { copies_bytes: null }) }));
    await mountLoaded();
    const disk = document.querySelector("section.data-disk")!;
    expect(squash(disk.querySelector(".cache"))).toMatch(/^Preview cache: 1\.1 GB \(measured /);
    expect(squash(disk.querySelector(".copies"))).toBe(
      "Attachment copies: not measured yet — made for chats, not counted in anyone's space",
    );
  });

  it("space by person: sizes only, in a captioned table with scoped headers, and the others line", async () => {
    await mountLoaded();
    const table = document.querySelector("section.space table")!;
    expect(squash(table.querySelector("caption"))).toBe(
      "Simple Mode: files attached to chats, and uploads not sent yet. Project Mode: project files (identical files counted once) and files attached in project chats. Chat text is in the database file.",
    );
    const heads = [...table.querySelectorAll("thead th")];
    expect(heads.map(squash)).toEqual(["Person", "Simple Mode", "Project Mode", "Total"]);
    expect(heads.every((th) => th.getAttribute("scope") === "col")).toBe(true);
    const rows = [...table.querySelectorAll("tbody tr")].map((tr) => [...tr.children].map(squash));
    expect(rows).toEqual([
      ["alice", "1.2 GB", "2 GB", "3.2 GB"],
      ["bob", "300 MB", "0 B", "300 MB"],
      ["carol", "0 B", "12 MB", "12 MB"],
    ]);
    expect([...table.querySelectorAll("tbody th")].every((th) => th.getAttribute("scope") === "row")).toBe(true);
    expect([...table.querySelectorAll("tfoot tr > *")].map(squash)).toEqual(["Total", "1.5 GB", "2 GB", "3.5 GB"]);
    /* Every figure is a size: no count, title or name leaks in. */
    for (const cell of table.querySelectorAll("td")) {
      expect(cell.textContent?.trim()).toMatch(/^\d+(\.\d)? (B|KB|MB|GB)$/);
      expect(cell.classList.contains("num")).toBe(true);
    }
    expect(squash(document.querySelector("section.space .others"))).toBe("and 19 others with nothing stored");
  });

  it("the others line is singular for one, absent for none; nobody listed says so", async () => {
    on("GET", "/api/admin/disk", () => ({ body: figures(undefined, {}, 1) }));
    await mountLoaded();
    expect(squash(document.querySelector("section.space .others"))).toBe("and 1 other with nothing stored");
    unmount(component!);
    component = null;
    on("GET", "/api/admin/disk", () => ({ body: figures(undefined, {}, 0) }));
    await mountLoaded();
    expect(document.querySelector("section.space .others")).toBeNull();
    unmount(component!);
    component = null;
    on("GET", "/api/admin/disk", () => ({ body: figures([], {}, 26) }));
    await mountLoaded();
    expect(document.querySelector("section.space table")).toBeNull();
    expect(squash(document.querySelector("section.space .hint"))).toBe("Nobody has anything stored.");
  });

  it("a username two people share shows the uid under it, in the table and the forms; a unique one doesn't", async () => {
    on("GET", "/api/admin/disk", () => ({
      body: figures([
        { uid: "u-a1", username: "alice", simple_bytes: 2 * MB, project_bytes: 0 },
        { uid: "u-a2", username: "alice", simple_bytes: 1 * MB, project_bytes: 0 },
        { uid: "u-bob", username: "bob", simple_bytes: 1 * MB, project_bytes: 0 },
      ]),
    }));
    await mountLoaded();
    const people = [...document.querySelectorAll("section.space tbody th")].map(squash);
    expect(people).toEqual(["alice u-a1", "alice u-a2", "bob"]);
    const label = (uid: string) => squash(box("simple", uid).closest("label"));
    expect([label("u-a1"), label("u-a2"), label("u-bob")]).toEqual(["alice u-a1", "alice u-a2", "bob"]);
  });

  it("a non-admin gets a line and no request", async () => {
    mountPage({ ...admin, is_admin: false });
    flushSync();
    expect(document.body.textContent).toContain("Admins only.");
    await pause(20);
    expect(calls).toHaveLength(0);
  });
});

/* ---- the cleanup forms ---------------------------------------------------------- */

describe("the cleanup forms", () => {
  it("each: a fieldset of people nobody picked, All and None, the days field at 90, what counts", async () => {
    await mountLoaded();
    for (const mode of ["simple", "project"] as const) {
      const root = form(mode);
      const title = document.getElementById(root.getAttribute("aria-labelledby")!);
      expect(title?.textContent).toBe(mode === "simple" ? "Clean up Simple Mode" : "Clean up Project Mode");
      const fieldset = root.querySelector("fieldset")!;
      expect(squash(fieldset.querySelector("legend"))).toBe("People");
      const boxes = [...fieldset.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
      expect(boxes.map((b) => b.value)).toEqual(["u-alice", "u-bob", "u-carol"]);
      expect(boxes.every((b) => !b.checked && b.closest("label.check") !== null)).toBe(true);
      const input = root.querySelector<HTMLInputElement>('input[type="number"]')!;
      expect([input.value, input.getAttribute("inputmode"), input.min, input.max]).toEqual(["90", "numeric", "1", "3650"]);
      expect(squash(input.closest("label"))).toBe("No interaction in at least days");
      expect(figure(mode)).toBe("Choose at least one person.");
      expect(deleteButton(mode).textContent).toBe(mode === "simple" ? "Delete idle chats…" : "Delete idle projects…");
      expect(deleteButton(mode).getAttribute("aria-disabled")).toBe("true");
    }
    expect(form("simple").textContent).toContain("Messages sent and answered, and renaming, count; opening a chat doesn't.");
    expect(form("project").textContent).toContain(
      "Messages in any of its chats, renaming it or its chats, deleting a chat, and any change to its files (upload, move, rename, delete, restore, new folder) count; opening, previewing and downloading don't.",
    );
    expect(document.body.textContent).not.toContain("Project Mode is off");
  });

  it("while Project Mode is off the Project form says its data stays", async () => {
    await mountLoaded({ ...admin, modes: { project: false } });
    expect(form("project").textContent).toContain("Project Mode is off; its data stays until deleted here.");
    expect(form("simple").textContent).not.toContain("Project Mode is off");
  });

  it("the live figure waits 300 ms after the last change and asks once, for the table's order", async () => {
    on("POST", PREVIEW, () => ({ body: preview(14, 1.2 * GB, ["u-alice", "u-carol"]) }));
    await mountLoaded();
    tick("simple", "u-carol");
    tick("simple", "u-bob");
    tick("simple", "u-alice");
    expect(figure("simple")).toBe("Checking…");
    /* Only the settled value is in the live region. */
    expect(announced("simple")).toBe("Choose at least one person.");
    await pause(150);
    tick("simple", "u-bob");
    await pause(200);
    expect(callsTo("POST", PREVIEW)).toHaveLength(0);
    await until(() => callsTo("POST", PREVIEW).length === 1, "the preview");
    expect(callsTo("POST", PREVIEW)[0].body).toEqual({ mode: "simple", uids: ["u-alice", "u-carol"], days: 90 });
    await until(() => figure("simple") === "Frees about 1.2 GB.", "the figure");
    expect(announced("simple")).toBe("Frees about 1.2 GB.");
    expect(deleteButton("simple").hasAttribute("aria-disabled")).toBe(false);
    await pause(350);
    expect(callsTo("POST", PREVIEW)).toHaveLength(1);
    /* The other form was not asked. */
    expect(figure("project")).toBe("Choose at least one person.");
  });

  it("an answer to an older request is dropped, whether it lands after the newer one or during the wait", async () => {
    const held: Array<ReturnType<typeof deferred<Reply>>> = [];
    on("POST", PREVIEW, () => {
      const next = deferred<Reply>();
      held.push(next);
      return next.promise;
    });
    await mountLoaded();
    tick("project", "u-alice");
    await until(() => held.length === 1, "the first preview");
    tick("project", "u-bob");
    await until(() => held.length === 2, "the second preview");
    held[1].resolve({ body: preview(3, 2 * GB, ["u-alice", "u-bob"]) });
    await until(() => figure("project") === "Frees about 2 GB.", "the newer answer");
    held[0].resolve({ body: preview(1, 5 * MB, ["u-alice"]) });
    await pause(30);
    expect(figure("project")).toBe("Frees about 2 GB.");
    expect(announced("project")).toBe("Frees about 2 GB.");

    /* A change made while an answer is out makes that answer stale at once. */
    days("project", "30");
    await until(() => held.length === 3, "the third preview");
    days("project", "31");
    held[2].resolve({ body: preview(9, 9 * GB, ["u-alice"]) });
    await pause(30);
    expect(figure("project")).toBe("Checking…");
    expect(announced("project")).toBe("Frees about 2 GB.");
    expect(deleteButton("project").getAttribute("aria-disabled")).toBe("true");
    await until(() => held.length === 4, "the fourth preview");
    expect(callsTo("POST", PREVIEW)[3].body).toEqual({ mode: "project", uids: ["u-alice", "u-bob"], days: 31 });
    held[3].resolve({ body: preview(0, 0, []) });
    await until(() => figure("project") === "Nothing matches.", "nothing matches");
    expect(announced("project")).toBe("Nothing matches.");
    expect(deleteButton("project").getAttribute("aria-disabled")).toBe("true");
  });

  it("All, None, and a days field out of range say so without asking", async () => {
    on("POST", PREVIEW, (call) => ({ body: preview(2, 3 * MB, (call.body as { uids: string[] }).uids) }));
    await mountLoaded();
    buttonByText("All", form("simple")).click();
    flushSync();
    expect(["u-alice", "u-bob", "u-carol"].every((uid) => box("simple", uid).checked)).toBe(true);
    await until(() => figure("simple") === "Frees about 3 MB.", "the figure");
    expect(callsTo("POST", PREVIEW).at(-1)?.body).toEqual({ mode: "simple", uids: ["u-alice", "u-bob", "u-carol"], days: 90 });
    const before = callsTo("POST", PREVIEW).length;
    for (const bad of ["0", "3651", ""]) {
      days("simple", bad);
      expect(figure("simple")).toBe("Enter a number of days from 1 to 3650.");
      expect(deleteButton("simple").getAttribute("aria-disabled")).toBe("true");
    }
    buttonByText("None", form("simple")).click();
    flushSync();
    expect(["u-alice", "u-bob", "u-carol"].some((uid) => box("simple", uid).checked)).toBe(false);
    expect(figure("simple")).toBe("Choose at least one person.");
    await pause(400);
    expect(callsTo("POST", PREVIEW)).toHaveLength(before);
  });

  it("a days field empty mid-edit shows its line at once but announces only a settled one", async () => {
    on("POST", PREVIEW, (call) => ({ body: preview(2, (call.body as { days: number }).days * MB, ["u-alice"]) }));
    await mountLoaded();
    tick("simple", "u-alice");
    await until(() => announced("simple") === "Frees about 90 MB.", "the first figure");
    const region = form("simple").querySelector('[aria-live="polite"]')!;
    const heard: Array<string | null> = [];
    const watch = new MutationObserver(() => heard.push(squash(region)));
    watch.observe(region, { childList: true, characterData: true, subtree: true });
    const range = "Enter a number of days from 1 to 3650.";
    for (const value of ["9", "", "3", "30"]) {
      days("simple", value);
      if (value === "") expect(figure("simple")).toBe(range);
      await pause(60);
    }
    await until(() => announced("simple") === "Frees about 30 MB.", "the settled figure");
    await pause(20);
    expect(heard).toEqual(["Frees about 30 MB."]);

    /* Left empty, it is announced once the changes stop. */
    heard.length = 0;
    days("simple", "");
    expect(figure("simple")).toBe(range);
    await pause(150);
    expect(announced("simple")).toBe("Frees about 30 MB.");
    await until(() => announced("simple") === range, "the settled range line");
    expect(heard).toEqual([range]);
    watch.disconnect();
  });

  it("a preview that fails is shown and announced at once, and Delete stays off", async () => {
    on("POST", PREVIEW, () => ({ status: 500, body: null }));
    await mountLoaded();
    tick("project", "u-bob");
    const line = "Could not work out what this frees (HTTP 500).";
    await until(() => figure("project") === line, "the failure");
    expect(announced("project")).toBe(line);
    expect(deleteButton("project").getAttribute("aria-disabled")).toBe("true");
  });

  it("an aria-disabled Delete does nothing: no confirm, no request", async () => {
    on("POST", PREVIEW, () => ({ body: preview(0, 0, []) }));
    await mountLoaded();
    deleteButton("simple").click();
    tick("simple", "u-bob");
    await until(() => figure("simple") === "Nothing matches.", "nothing matches");
    deleteButton("simple").click();
    await pause(20);
    expect(confirmAsk).not.toHaveBeenCalled();
    expect(callsTo("POST", CLEANUP)).toHaveLength(0);
  });
});

/* ---- confirm, run, report ------------------------------------------------------- */

describe("deleting", () => {
  /* Ticks `uids` (and sets the days), then waits for `answer` to settle. */
  async function settled(mode: "simple" | "project", answer: CleanupPreview, uids: string[], dayCount?: string) {
    on("POST", PREVIEW, () => ({ body: answer }));
    if (dayCount !== undefined) days(mode, dayCount);
    for (const uid of uids) tick(mode, uid);
    const line = answer.count === 0 ? "Nothing matches." : `Frees about ${formatSize(answer.bytes)}.`;
    await until(() => figure(mode) === line && announced(mode) === line, line);
  }

  it("Simple: the confirm names the count, the people matched, the days and the size; Cancel sends nothing", async () => {
    await mountLoaded();
    await settled("simple", preview(14, 1.2 * GB, ["u-alice", "u-bob"]), ["u-alice", "u-bob", "u-carol"]);
    confirmAsk.mockReturnValue(false);
    deleteButton("simple").click();
    expect(confirmAsk).toHaveBeenCalledWith(
      "Delete 14 chats belonging to alice and bob? None has had any interaction in 90 days or more. This frees about 1.2 GB and can't be undone.",
    );
    await pause(20);
    expect(callsTo("POST", CLEANUP)).toHaveLength(0);
  });

  it("Project: every chat and file in them; one project is 'it', one day singular", async () => {
    await mountLoaded();
    await settled("project", preview(3, 1.2 * GB, ["u-alice"]), ["u-alice"]);
    confirmAsk.mockReturnValue(false);
    deleteButton("project").click();
    expect(confirmAsk).toHaveBeenLastCalledWith(
      "Delete 3 projects belonging to alice, with every chat and file in them? None has had any interaction in 90 days or more. This frees about 1.2 GB and can't be undone.",
    );
    await settled("project", preview(1, 12 * MB, ["u-carol"]), ["u-carol"], "1");
    deleteButton("project").click();
    expect(confirmAsk).toHaveBeenLastCalledWith(
      "Delete 1 project belonging to carol, with every chat and file in it? It has had no interaction in 1 day or more. This frees about 12 MB and can't be undone.",
    );
    await settled("simple", preview(1, 40 * MB, ["u-bob"]), ["u-bob"], "7");
    deleteButton("simple").click();
    expect(confirmAsk).toHaveBeenLastCalledWith(
      "Delete 1 chat belonging to bob? It has had no interaction in 7 days or more. This frees about 40 MB and can't be undone.",
    );
  });

  it("past three names it counts the rest: 'and 1 other', 'and 2 others'; a shared username carries its uid", async () => {
    const users = ["ann", "ben", "cat", "dan", "eve"].map((name) => ({
      uid: `u-${name}`,
      username: name,
      simple_bytes: MB,
      project_bytes: 0,
    }));
    users.push({ uid: "u-ann2", username: "ann", simple_bytes: MB, project_bytes: 0 });
    on("GET", "/api/admin/disk", () => ({ body: figures(users) }));
    await mountLoaded();
    confirmAsk.mockReturnValue(false);
    await settled("simple", preview(9, 5 * MB, ["u-ann", "u-ben", "u-cat", "u-dan"]), ["u-ann"]);
    deleteButton("simple").click();
    expect(confirmAsk.mock.lastCall?.[0]).toContain("belonging to ann (u-ann), ben, cat and 1 other?");
    await settled("simple", preview(9, 5 * MB, ["u-ann", "u-ben", "u-cat", "u-dan", "u-eve"]), ["u-ben"]);
    deleteButton("simple").click();
    expect(confirmAsk.mock.lastCall?.[0]).toContain("belonging to ann (u-ann), ben, cat and 2 others?");
    await settled("simple", preview(9, 5 * MB, ["u-ann", "u-ben", "u-cat"]), ["u-cat"]);
    deleteButton("simple").click();
    expect(confirmAsk.mock.lastCall?.[0]).toContain("belonging to ann (u-ann), ben and cat?");
  });

  it("OK sends the preview's own cutoff and count; the report, then the figures and the live line again", async () => {
    await mountLoaded();
    await settled("simple", preview(14, 1.2 * GB, ["u-alice", "u-bob"]), ["u-bob", "u-alice"]);
    const answer = deferred<Reply>();
    on("POST", CLEANUP, () => answer.promise);
    const button = deleteButton("simple");
    button.focus();
    button.click();
    await until(() => callsTo("POST", CLEANUP).length === 1, "the cleanup");
    expect(callsTo("POST", CLEANUP)[0].body).toEqual({
      mode: "simple",
      uids: ["u-alice", "u-bob"],
      cutoff: "2026-06-29T12:00:00.000000+00:00",
      count: 14,
    });
    flushSync();
    /* One run holds both forms and every other action; focus stays put. */
    expect(button.textContent).toBe("Deleting…");
    expect(button.getAttribute("aria-disabled")).toBe("true");
    expect(document.activeElement).toBe(button);
    expect(deleteButton("project").getAttribute("aria-disabled")).toBe("true");
    expect(buttonByText("Run cleanup now").getAttribute("aria-disabled")).toBe("true");
    expect(buttonByText("Clear preview cache").getAttribute("aria-disabled")).toBe("true");
    for (const mode of ["simple", "project"] as const) {
      expect(form(mode).querySelector("fieldset")!.disabled).toBe(true);
      expect(form(mode).querySelector<HTMLInputElement>('input[type="number"]')!.disabled).toBe(true);
    }
    /* A second press meanwhile does nothing. */
    button.click();
    buttonByText("Run cleanup now").click();
    await pause(20);
    expect(callsTo("POST", CLEANUP)).toHaveLength(1);
    expect(callsTo("POST", "/api/admin/disk/janitor")).toHaveLength(0);

    const gets = callsTo("GET", "/api/admin/disk").length;
    on("POST", PREVIEW, () => ({ body: preview(0, 0, []) }));
    answer.resolve({ body: { deleted: 14, kept_in_use: 0, bytes_freed: 1.2 * GB, preview_bytes: 0 } });
    await until(() => status(form("simple")) !== null, "the report");
    expect(status(form("simple"))).toBe("Deleted 14 chats. Freed about 1.2 GB.");
    expect(button.textContent).toBe("Delete idle chats…");
    await until(() => callsTo("GET", "/api/admin/disk").length === gets + 1, "the figures again");
    await until(() => figure("simple") === "Nothing matches.", "the live line again");
    expect(button.getAttribute("aria-disabled")).toBe("true");
    expect(document.activeElement).toBe(button);
    expect(form("simple").querySelector("fieldset")!.disabled).toBe(false);
    /* The selection is kept for the people still listed. */
    expect(box("simple", "u-alice").checked && box("simple", "u-bob").checked).toBe(true);
  });

  it("the report adds what was kept in use and the previews measured, and never says 'Deleted 0'", async () => {
    await mountLoaded();
    const cases: Array<[Record<string, number>, string]> = [
      [
        { deleted: 3, kept_in_use: 1, bytes_freed: 1.2 * GB, preview_bytes: 80 * MB },
        "Deleted 3 projects. Freed about 1.2 GB plus 80 MB of previews. 1 was in use and was kept.",
      ],
      [{ deleted: 1, kept_in_use: 2, bytes_freed: 5 * MB, preview_bytes: 0 }, "Deleted 1 project. Freed about 5 MB. 2 were in use and were kept."],
      [{ deleted: 0, kept_in_use: 2, bytes_freed: 0, preview_bytes: 0 }, "Nothing was deleted. 2 were in use and were kept."],
    ];
    on("POST", PREVIEW, () => ({ body: preview(3, 1.2 * GB, ["u-alice"]) }));
    tick("project", "u-alice");
    for (const [result, line] of cases) {
      await until(
        () => figure("project") === "Frees about 1.2 GB." && !deleteButton("project").hasAttribute("aria-disabled"),
        "ready",
      );
      on("POST", CLEANUP, () => ({ body: result }));
      deleteButton("project").click();
      await until(() => status(form("project")) === line, line);
    }
  });

  it("409 changed: the figure is updated, nothing is resent, and the next press confirms the new figures", async () => {
    await mountLoaded();
    await settled("simple", preview(14, 1.2 * GB, ["u-alice"]), ["u-alice"]);
    const grown = { cutoff: "2026-06-29T12:00:00.000000+00:00", count: 20, bytes: 2 * GB, uids_matched: ["u-alice", "u-bob"] };
    on("POST", CLEANUP, () =>
      refusal(409, "changed", "More matches than the figures you confirmed.", { figures: grown }),
    );
    deleteButton("simple").click();
    await until(() => form("simple").querySelector('[role="alert"]') !== null, "the refusal");
    expect(squash(form("simple").querySelector('[role="alert"]'))).toBe(
      "More matches than the figures you confirmed. The figures are updated: check them and delete again.",
    );
    expect(figure("simple")).toBe("Frees about 2 GB.");
    expect(announced("simple")).toBe("Frees about 2 GB.");
    await pause(400);
    expect(callsTo("POST", CLEANUP)).toHaveLength(1);
    expect(figure("simple")).toBe("Frees about 2 GB.");
    on("POST", CLEANUP, () => ({ body: { deleted: 20, kept_in_use: 0, bytes_freed: 2 * GB, preview_bytes: 0 } }));
    deleteButton("simple").click();
    expect(confirmAsk).toHaveBeenLastCalledWith(
      "Delete 20 chats belonging to alice and bob? None has had any interaction in 90 days or more. This frees about 2 GB and can't be undone.",
    );
    await until(() => callsTo("POST", CLEANUP).length === 2, "the second cleanup");
    expect(callsTo("POST", CLEANUP)[1].body).toEqual({ mode: "simple", uids: ["u-alice"], cutoff: grown.cutoff, count: 20 });
  });

  it("409 busy and cleanup_running say their sentence; a failure mid-run says so and refetches", async () => {
    await mountLoaded();
    await settled("simple", preview(2, MB, ["u-bob"]), ["u-bob"]);
    const alert = () => squash(form("simple").querySelector('[role="alert"]'));
    on("POST", CLEANUP, () => refusal(409, "busy", "The cleanup is running; try again when it finishes."));
    deleteButton("simple").click();
    await until(() => alert() !== null, "busy");
    expect(alert()).toBe("The cleanup is running; try again when it finishes.");
    await until(() => !deleteButton("simple").hasAttribute("aria-disabled"), "ready again");
    on("POST", CLEANUP, () => refusal(409, "cleanup_running", "A cleanup is already running."));
    deleteButton("simple").click();
    await until(() => alert() === "A cleanup is already running.", "cleanup_running");
    await until(() => !deleteButton("simple").hasAttribute("aria-disabled"), "ready again");
    const gets = callsTo("GET", "/api/admin/disk").length;
    on("POST", CLEANUP, () => ({ status: 500, body: null }));
    deleteButton("simple").click();
    await until(() => alert() === "The cleanup failed (HTTP 500).", "the failure");
    await until(() => callsTo("GET", "/api/admin/disk").length === gets + 1, "the figures again");
    expect(status(form("simple"))).toBeNull();
  });
});

/* ---- the janitor's tools -------------------------------------------------------- */

describe("the janitor's tools", () => {
  it("Clear preview cache: no confirm, 'Clearing…', what was removed, the line updated; empty says so", async () => {
    await mountLoaded();
    const answer = deferred<Reply>();
    on("POST", "/api/admin/disk/cache/clear", () => answer.promise);
    const button = buttonByText("Clear preview cache");
    button.focus();
    button.click();
    flushSync();
    expect(button.textContent).toBe("Clearing…");
    expect(button.getAttribute("aria-disabled")).toBe("true");
    on("GET", "/api/admin/disk", () => ({ body: figures(undefined, { cache_bytes: 4 * MB, cache_measured_at: new Date().toISOString() }) }));
    answer.resolve({ body: { removed_bytes: 1.1 * GB, cache_bytes: 4 * MB } });
    const disk = () => document.querySelector("section.data-disk")!;
    await until(() => status(disk(), ".cache-outcome") !== null, "the outcome");
    expect(status(disk(), ".cache-outcome")).toBe("Removed 1.1 GB of previews.");
    expect(confirmAsk).not.toHaveBeenCalled();
    await until(() => squash(disk().querySelector(".cache")) === "Preview cache: 4 MB (measured just now)", "the line");
    expect(document.activeElement).toBe(button);
    on("POST", "/api/admin/disk/cache/clear", () => ({ body: { removed_bytes: 0, cache_bytes: 4 * MB } }));
    button.click();
    await until(() => status(disk(), ".cache-outcome") === "Nothing to remove.", "nothing to remove");
    expect(callsTo("POST", "/api/admin/disk/cache/clear")[0].body).toBeNull();
  });

  it("Run cleanup now: 'Running…', the report per job, then the figures; nothing removed says so", async () => {
    await mountLoaded();
    const answer = deferred<Reply>();
    on("POST", "/api/admin/disk/janitor", () => answer.promise);
    const button = buttonByText("Run cleanup now");
    button.focus();
    button.click();
    flushSync();
    expect(button.textContent).toBe("Running…");
    expect(button.getAttribute("aria-disabled")).toBe("true");
    expect(deleteButton("simple").getAttribute("aria-disabled")).toBe("true");
    const gets = callsTo("GET", "/api/admin/disk").length;
    answer.resolve({
      body: janitorRun({
        unsent_uploads: { count: 3, bytes: 12 * MB },
        abandoned_uploads: { count: 1, bytes: 400 * MB },
        previews_removed: { count: 20, bytes: 100 * MB },
        previews_evicted: { count: 5, bytes: 80 * MB },
      }),
    });
    const disk = () => document.querySelector("section.data-disk")!;
    await until(() => status(disk(), ".janitor-outcome") !== null, "the report");
    expect(status(disk(), ".janitor-outcome")).toBe(
      "Removed 3 unsent uploads (12 MB), 1 abandoned upload (400 MB) and 25 previews (180 MB).",
    );
    expect(button.textContent).toBe("Run cleanup now");
    await until(() => callsTo("GET", "/api/admin/disk").length === gets + 1, "the figures again");
    expect(document.activeElement).toBe(button);
    on("POST", "/api/admin/disk/janitor", () => ({ body: janitorRun() }));
    button.click();
    await until(() => status(disk(), ".janitor-outcome") === "Nothing to remove.", "nothing to remove");
    on("POST", "/api/admin/disk/janitor", () => ({
      body: janitorRun({ partial_files: { count: 1, bytes: 2 * MB }, strays_held: { count: 40, bytes: 3 * GB } }, true),
    }));
    button.click();
    await until(() => status(disk(), ".janitor-outcome")?.startsWith("Removed 1 temporary file") === true, "held strays");
    expect(status(disk(), ".janitor-outcome")).toBe(
      "Removed 1 temporary file (2 MB). Kept 40 stray files (3 GB): the hourly cleanup has paused itself.",
    );
  });

  it("attachment copies: the report names the unused ones removed, the hint says so, and Clear preview cache leaves their figure", async () => {
    await mountLoaded();
    expect(squash(document.getElementById("janitor-hint"))).toMatch(
      /previews of deleted files, idle ones and any over the cache's budget, and attachment copies no chat uses any more\.$/,
    );
    const disk = () => document.querySelector("section.data-disk")!;
    const run = buttonByText("Run cleanup now");
    on("POST", "/api/admin/disk/janitor", () => ({ body: janitorRun({ copies_removed: { count: 1, bytes: 30 * MB } }) }));
    run.click();
    await until(() => status(disk(), ".janitor-outcome") !== null, "the report");
    expect(status(disk(), ".janitor-outcome")).toBe("Removed 1 unused attachment copy (30 MB).");
    await until(() => !run.hasAttribute("aria-disabled"), "free again");
    on("POST", "/api/admin/disk/janitor", () => ({
      body: janitorRun({ previews_removed: { count: 2, bytes: 2 * MB }, copies_removed: { count: 3, bytes: 90 * MB } }),
    }));
    run.click();
    await until(() => status(disk(), ".janitor-outcome")?.includes("copies") === true, "the second report");
    expect(status(disk(), ".janitor-outcome")).toBe("Removed 2 previews (2 MB) and 3 unused attachment copies (90 MB).");
    await until(() => !run.hasAttribute("aria-disabled"), "free again");
    on("POST", "/api/admin/disk/cache/clear", () => ({ body: { removed_bytes: 1.1 * GB, cache_bytes: 0 } }));
    buttonByText("Clear preview cache").click();
    await until(() => status(disk(), ".cache-outcome") !== null, "the outcome");
    expect(status(disk(), ".cache-outcome")).toBe("Removed 1.1 GB of previews.");
    expect(squash(disk().querySelector(".copies"))).toBe(
      "Attachment copies: 120 MB — made for chats, not counted in anyone's space",
    );
  });

  it("409 busy on Run cleanup now and on Clear preview cache: the sentence, in an alert", async () => {
    await mountLoaded();
    on("POST", "/api/admin/disk/janitor", () => refusal(409, "busy", "The cleanup is running; try again when it finishes."));
    buttonByText("Run cleanup now").click();
    const alert = () => squash(document.querySelector('section.data-disk [role="alert"]'));
    await until(() => alert() !== null, "the refusal");
    expect(alert()).toBe("The cleanup is running; try again when it finishes.");
    expect(status(document.querySelector("section.data-disk")!, ".janitor-outcome")).toBeNull();
    await until(() => !buttonByText("Clear preview cache").hasAttribute("aria-disabled"), "free again");
    on("POST", "/api/admin/disk/cache/clear", () => refusal(409, "busy", "The cleanup is running; try again when it finishes."));
    buttonByText("Clear preview cache").click();
    await until(() => document.querySelectorAll('section.data-disk [role="alert"]').length === 2, "the second refusal");
  });

  it("the stray review exists only while the janitor is paused", async () => {
    await mountLoaded();
    await pause(20);
    expect(document.querySelector("section.strays")).toBeNull();
    expect(callsTo("GET", "/api/admin/disk/strays")).toHaveLength(0);
  });

  it("paused: fresh figures, the explanation, a confirm naming them, the removal pinned to them; the pause lifting leaves the report", async () => {
    on("GET", "/api/admin/disk", () => ({
      body: figures(undefined, { janitor_brake: true, strays: { files: 30, bytes: GB, all_files: 40 } }),
    }));
    on("GET", "/api/admin/disk/strays", () => ({ body: { paused: true, files: 12, bytes: 1.2 * GB, all_files: 40 } }));
    await mountLoaded();
    const section = () => document.querySelector("section.strays")!;
    await until(() => section()?.querySelector(".notice") !== null, "the stray figures");
    expect(squash(section().querySelector(".notice"))).toBe(
      "The hourly cleanup has paused itself: 12 of 40 stored files (1.2 GB) have no database row.",
    );
    expect(squash(section())).toContain(
      "This happens when the database was restored without its files, or replaced. If so, restore the matching database instead.",
    );
    const button = buttonByText("Remove 12 files (1.2 GB)…", section());
    confirmAsk.mockReturnValueOnce(false);
    button.click();
    expect(confirmAsk).toHaveBeenLastCalledWith(
      "Remove 12 stored files (1.2 GB) that no database row names? This can't be undone.",
    );
    await pause(20);
    expect(callsTo("POST", "/api/admin/disk/strays/delete")).toHaveLength(0);

    on("POST", "/api/admin/disk/strays/delete", () => ({ body: { removed: 12, bytes: 1.2 * GB } }));
    on("GET", "/api/admin/disk", () => ({ body: figures() }));
    button.focus();
    button.click();
    await until(() => status(section(), ".stray-outcome") !== null, "the report");
    expect(callsTo("POST", "/api/admin/disk/strays/delete")[0].body).toEqual({ files: 12, bytes: 1.2 * GB });
    expect(status(section(), ".stray-outcome")).toBe("Removed 12 files (1.2 GB).");
    await until(() => section().querySelector(".notice") === null, "the pause lifted");
    expect(section().querySelector("button")).toBeNull();
    /* The button went with the pause: focus is on the section's heading. */
    await until(() => document.activeElement === section().querySelector("h2"), "focus on the heading");
  });

  it("paused, one stray: singular wording; changed, not_paused and all_strays refusals say why", async () => {
    let review = { paused: true, files: 1, bytes: 3 * MB, all_files: 40 };
    on("GET", "/api/admin/disk", () => ({ body: figures(undefined, { janitor_brake: true, strays: review }) }));
    on("GET", "/api/admin/disk/strays", () => ({ body: review }));
    await mountLoaded();
    const section = () => document.querySelector("section.strays")!;
    await until(() => section()?.querySelector(".notice") !== null, "the stray figures");
    expect(squash(section().querySelector(".notice"))).toBe(
      "The hourly cleanup has paused itself: 1 of 40 stored files (3 MB) has no database row.",
    );
    on("POST", "/api/admin/disk/strays/delete", () =>
      refusal(409, "changed", "The files without a database row have changed.", {
        figures: { files: 2, bytes: 5 * MB, all_files: 41 },
      }),
    );
    review = { paused: true, files: 2, bytes: 5 * MB, all_files: 41 };
    buttonByText("Remove 1 file (3 MB)…", section()).click();
    expect(confirmAsk).toHaveBeenLastCalledWith("Remove 1 stored file (3 MB) that no database row names? This can't be undone.");
    const alert = () => squash(section().querySelector('[role="alert"]'));
    await until(() => alert() !== null, "changed");
    expect(alert()).toBe(
      "The files without a database row have changed. The figures are updated: check them and remove again.",
    );
    await until(() => squash(section().querySelector(".notice"))?.startsWith("The hourly cleanup has paused itself: 2 of 41") === true, "the new figures");
    expect(callsTo("POST", "/api/admin/disk/strays/delete")).toHaveLength(1);

    on("POST", "/api/admin/disk/strays/delete", () =>
      refusal(409, "all_strays", "Every stored file lacks a row: restore the matching database instead."),
    );
    buttonByText("Remove 2 files (5 MB)…", section()).click();
    await until(() => alert() === "Every stored file lacks a row: restore the matching database instead.", "all_strays");
    expect(callsTo("POST", "/api/admin/disk/strays/delete")[1].body).toEqual({ files: 2, bytes: 5 * MB });

    on("POST", "/api/admin/disk/strays/delete", () => refusal(409, "not_paused", "The janitor isn't paused."));
    on("GET", "/api/admin/disk", () => ({ body: figures() }));
    const button = buttonByText("Remove 2 files (5 MB)…", section());
    button.focus();
    button.click();
    await until(() => alert() === "The janitor isn't paused.", "not_paused");
    /* The pause is gone with its button; the refusal stays, focus on the heading. */
    await until(() => section().querySelector(".notice") === null, "the section without the pause");
    expect(alert()).toBe("The janitor isn't paused.");
    await until(() => document.activeElement === section().querySelector("h2"), "focus on the heading");
  });
});

/* ---- the source: what jsdom cannot show ----------------------------------------- */

describe("styling rules", () => {
  const styles = source.slice(source.indexOf("<style>"));

  it("no inline style (the CSP's style-src 'self'); sizes in rem, hairlines and pixel breakpoints aside", () => {
    expect(source).not.toMatch(/\sstyle=/);
    expect(styles.replace(/\b1px\b/g, "").replace(/@media \([^)]*\)/g, "")).not.toMatch(/\dpx/);
  });

  it("names wrap and numbers are right-aligned tabular digits; the forms stack when narrow", () => {
    expect(styles).toMatch(/\.who \{[^}]*overflow-wrap: anywhere;/);
    expect(styles).toMatch(/\.num \{[^}]*text-align: right;[^}]*font-variant-numeric: tabular-nums;/);
    expect(styles).toMatch(/\.cleanups \{[^}]*grid-template-columns: repeat\(auto-fit, minmax\(min\(22rem, 100%\), 1fr\)\);/);
  });

  /* At 390 px with Text size L or XL the four columns overflowed the page. */
  it("on a phone the table keeps four columns: cells pad less and a size may break before its unit", () => {
    const narrow = styles.match(/@media \(max-width: 480px\) \{([\s\S]*?)\n {2}\}/)?.[1] ?? "";
    expect(narrow).toMatch(/th,\s*td \{\s*padding-inline: 0\.3rem;\s*\}/);
    expect(narrow).toMatch(/td\.num \{\s*white-space: normal;\s*\}/);
    expect(formatSize(1023.9 * MB)).toBe("1023.9 MB");
  });

  /* B&W's dithered twin, keyed on the root's `admin-disk`, is pinned in theme.test.ts. */
  it("busy buttons fade in the colour schemes; the root carries the class bw.css keys them on", () => {
    expect(styles).toMatch(/button\[aria-disabled="true"\] \{\s*opacity: 0\.6;/);
    expect(source).toContain('class="page forms admin-disk"');
  });
});
