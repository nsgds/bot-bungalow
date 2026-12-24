/* The upload queue's block per batch, driven through the real store
 * against a scripted server: progress rows with a CSP-safe fill, the
 * conflict strip (Replace only for a file over a file; the "do the same"
 * box, and which conflicts Replace covers), the live region's words, the
 * head while only a decision is left, the summary once everything
 * settles, Retry, the refused disclosure, and where focus goes after each
 * choice. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CheckPlan, FileEntry, FolderEntry } from "./api";
import type { WalkedFile } from "./folderWalk";
import { relativeTime } from "./time";

const THREE_DAYS_AGO = new Date(Date.now() - 3 * 86400000).toISOString();

type Svelte = typeof import("svelte");
type Uploads = typeof import("./uploads.svelte");

let svelte: Svelte;
let uploads: Uploads;
let UploadQueue: (typeof import("./UploadQueue.svelte"))["default"];
let component: Record<string, unknown> | null = null;
let plan: (body: { dirs: string[]; files: Array<{ dir: string; name: string }> }) => CheckPlan;
let fileMax: number;
const xhrs: FakeXHR[] = [];

class FakeXHR {
  url = "";
  headers: Record<string, string> = {};
  status = 0;
  responseType = "";
  responseText = "";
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
    this.onabort?.();
  }
  respond(status: number, body: unknown): void {
    this.status = status;
    this.responseText = JSON.stringify(body);
    this.onload?.();
  }
}

function fileEntry(name: string): FileEntry {
  return {
    id: `e-${name}`,
    kind: "file",
    name,
    parent_id: null,
    created_at: "2026-09-20T00:00:00Z",
    updated_at: THREE_DAYS_AGO,
    size: 2150,
    version_count: 3,
    latest: {} as FileEntry["latest"],
  };
}

function folderEntry(name: string): FolderEntry {
  return {
    id: `e-${name}`,
    kind: "folder",
    name,
    parent_id: null,
    created_at: "2026-09-20T00:00:00Z",
    updated_at: "2026-09-20T00:00:00Z",
    child_count: 1,
  };
}

function loose(...names: string[]): { dirs: string[]; files: WalkedFile[] } {
  return {
    dirs: [],
    files: names.map((name) => ({ path: name, dir: "", file: new File(["abcd"], name) })),
  };
}

beforeEach(async () => {
  vi.resetModules();
  svelte = await import("svelte");
  uploads = await import("./uploads.svelte");
  UploadQueue = (await import("./UploadQueue.svelte")).default;
  xhrs.length = 0;
  fileMax = 1024 ** 3;
  plan = (body) => ({
    dirs: body.dirs.map(() => ({ state: "new" as const })),
    files: body.files.map(() => ({ state: "new" as const })),
    new_entries: 0,
    project_entries: 0,
  });
  vi.stubGlobal("XMLHttpRequest", FakeXHR);
  vi.stubGlobal("fetch", async (path: string, init: RequestInit = {}) => {
    const body = init.body ? JSON.parse(String(init.body)) : null;
    const answer = path.endsWith("/files/check")
      ? plan(body)
      : path.endsWith("/folders")
        ? folderEntry(body.name)
        : {
            used_bytes: 0,
            quota_bytes: 1024 ** 3,
            file_max_bytes: fileMax,
            low_disk: false,
            person_entries: 0,
            person_entries_max: 50000,
            project_entries_max: 5000,
            depth_max: 16,
            batch_max: 500,
          };
    return { ok: true, status: 200, headers: { get: () => null }, json: async () => answer } as unknown as Response;
  });
});

afterEach(() => {
  for (const item of uploads.uploads.items) uploads.cancel(item.key);
  if (component !== null) svelte.unmount(component);
  component = null;
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
});

function mountQueue(projectId = "p1", after?: () => HTMLElement | null): void {
  component = svelte.mount(UploadQueue, { target: document.body, props: { projectId, after } });
  svelte.flushSync();
}

function head(): string | undefined {
  return document.querySelector(".batch .summary")?.textContent ?? undefined;
}

/* Conflicts by name: a folder for "notes", a file for any other listed. */
function conflicting(...names: string[]) {
  return (body: { dirs: string[]; files: Array<{ dir: string; name: string }> }): CheckPlan => ({
    dirs: [],
    files: body.files.map((f) =>
      !names.includes(f.name)
        ? { state: "new" as const }
        : f.name === "notes"
          ? { state: "conflict" as const, existing: folderEntry("notes") }
          : { state: "conflict" as const, existing: fileEntry(f.name) },
    ),
    new_entries: 0,
    project_entries: 0,
  });
}

/* Focus the button, then press it, as a keyboard user does. */
function press(button: HTMLElement | null | undefined): void {
  if (!button) throw new Error("no such button");
  button.focus();
  button.click();
  svelte.flushSync();
}

function stripButton(label: string): HTMLButtonElement | undefined {
  return [...document.querySelectorAll<HTMLButtonElement>(".strip button")].find(
    (button) => button.textContent?.trim() === label,
  );
}

function buttons(): string[] {
  return [...document.querySelectorAll<HTMLButtonElement>(".strip button")].map(
    (button) => button.textContent?.trim() ?? "",
  );
}

function click(label: string): void {
  const button = [...document.querySelectorAll<HTMLButtonElement>("button")].find(
    (candidate) => candidate.textContent?.trim() === label,
  );
  if (button === undefined) throw new Error(`no button ${label}`);
  button.click();
  svelte.flushSync();
}

function live(): string {
  return document.querySelector("[aria-live]")?.textContent ?? "";
}

describe("UploadQueue", () => {
  it("shows the running batch with progress, a CSP-safe fill, and a per-row cancel", async () => {
    mountQueue();
    await uploads.enqueueBatch({ projectId: "p1", folderId: null, folderLabel: "All files › docs", source: loose("a.md", "b.md") });
    svelte.flushSync();
    expect(document.querySelector(".batch .summary")?.textContent).toBe(
      "Uploading 1 of 2 · 0 B of 8 B",
    );
    xhrs[0].upload.onprogress!({ loaded: 2, total: 4, lengthComputable: true } as ProgressEvent);
    svelte.flushSync();
    const bar = document.querySelector<HTMLElement>('[role="progressbar"]')!;
    expect(bar.getAttribute("aria-valuenow")).toBe("50");
    expect(bar.querySelector<HTMLElement>(".fill")!.style.width).toBe("50%");
    expect(bar.getAttribute("aria-label")).toBe("Uploading a.md");
    expect([...document.querySelectorAll(".rows .status")].map((s) => s.textContent)).toEqual(["", "Queued"]);
    xhrs[0].upload.onload!();
    svelte.flushSync();
    expect(document.querySelector(".rows .status")?.textContent).toBe("Finishing…");
    /* Nothing to cancel once the bytes are all sent. */
    expect(document.querySelector('button[aria-label="Cancel a.md"]')).toBeNull();
    expect(document.querySelector('button[aria-label="Cancel b.md"]')).not.toBeNull();
    expect(live()).toBe("Uploading 2 files into All files › docs.");
  });

  it("offers Replace only for a file over a file; a folder or a dropped folder gets Keep both and Skip", async () => {
    plan = (body) => ({
      dirs: body.dirs.map(() => ({ state: "conflict" as const, existing: fileEntry("docs") })),
      files: body.files.map((f) =>
        f.dir !== ""
          ? { state: "blocked" as const }
          : f.name === "notes"
            ? { state: "conflict" as const, existing: folderEntry("notes") }
            : { state: "conflict" as const, existing: fileEntry(f.name) },
      ),
      new_entries: 0,
      project_entries: 0,
    });
    mountQueue();
    await uploads.enqueueBatch({
      projectId: "p1",
      folderId: null,
      folderLabel: "All files",
      source: {
        dirs: ["docs"],
        files: [
          { path: "a.md", dir: "", file: new File(["x"], "a.md") },
          { path: "b.md", dir: "", file: new File(["x"], "b.md") },
          { path: "notes", dir: "", file: new File(["x"], "notes") },
          { path: "docs/in.md", dir: "docs", file: new File(["x"], "in.md") },
        ],
      },
    });
    svelte.flushSync();
    expect(document.querySelector(".strip")?.getAttribute("role")).toBe("group");
    expect(document.querySelector(".strip p")?.textContent).toBe("A file named “docs” already exists in All files.");
    expect(buttons()).toEqual(["Keep both", "Skip"]);
    expect(document.querySelector(".strip label")?.textContent?.trim()).toBe("Do the same for the other 3");
    expect(document.querySelector(".strip .hint")).toBeNull();
    expect(live()).toBe("4 files already exist.");
    click("Skip");
    expect(document.querySelector(".strip p")?.textContent).toBe(
      `“a.md” already exists in All files (2.1 KB, ${relativeTime(THREE_DAYS_AGO)}).`,
    );
    expect(buttons()).toEqual(["Replace", "Keep both", "Skip"]);
    expect(document.querySelector(".strip label")?.textContent?.trim()).toBe("Do the same for the other 2");
    expect(document.querySelector(".strip .hint")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Replace applies only to the 1 file that matches a file; Keep both and Skip apply to all 2.",
    );
    /* Replace with the box ticked takes both files; the folder case stays. */
    document.querySelector<HTMLInputElement>(".strip input[type=checkbox]")!.click();
    svelte.flushSync();
    click("Replace");
    expect(document.querySelector(".strip p")?.textContent).toBe(
      "A folder named “notes” already exists in All files.",
    );
    expect(buttons()).toEqual(["Keep both", "Skip"]);
    expect(document.querySelector(".strip label")).toBeNull();
    const replaced = uploads.uploads.items.filter((item) => item.onConflict === "replace");
    expect(replaced.map((item) => item.name)).toEqual(["a.md", "b.md"]);
  });

  it("with only files over files in conflict, the box needs no Replace caveat", async () => {
    plan = (body) => ({
      dirs: [],
      files: body.files.map((f) => ({ state: "conflict" as const, existing: fileEntry(f.name) })),
      new_entries: 0,
      project_entries: 0,
    });
    mountQueue();
    await uploads.enqueueBatch({ projectId: "p1", folderId: null, folderLabel: "All files", source: loose("a.md", "b.md", "c.md") });
    svelte.flushSync();
    expect(document.querySelector(".strip label")?.textContent?.trim()).toBe("Do the same for the other 2");
    expect(document.querySelector(".strip .hint")).toBeNull();
  });

  it("collapses to a summary with Retry and the refused paths, and Dismiss clears it", async () => {
    plan = (body) => ({
      dirs: [],
      files: body.files.map((f) =>
        f.name === "skip.md"
          ? { state: "conflict" as const, existing: fileEntry("skip.md") }
          : f.name === "."
            ? { state: "invalid" as const, reason: "dot" }
            : { state: "new" as const },
      ),
      new_entries: 0,
      project_entries: 0,
    });
    mountQueue();
    const refused = [{ path: "docs/.DS_Store", reason: "System file, not uploaded" }];
    await uploads.enqueueBatch({
      projectId: "p1",
      folderId: null,
      folderLabel: "All files",
      source: { ...loose("ok.md", "bad.md", "skip.md", "."), refused },
    });
    svelte.flushSync();
    click("Skip");
    xhrs[0].respond(201, { outcome: "created", entry: fileEntry("ok.md") });
    await vi.waitFor(() => expect(xhrs).toHaveLength(2));
    xhrs[1].respond(500, { detail: "The disk is on fire." });
    await vi.waitFor(() =>
      expect(document.querySelector(".batch .summary")?.textContent).toBe(
        "1 uploaded, 1 skipped, 1 failed, 2 not uploaded",
      ),
    );
    expect(live()).toBe("Upload finished: 1 uploaded, 1 skipped, 1 failed, 2 not uploaded.");
    expect(document.querySelector(".rows.failed .status")?.textContent).toBe("The disk is on fire.");
    expect(document.querySelector(".refused summary")?.textContent).toBe("2 not uploaded");
    expect([...document.querySelectorAll(".refused li")].map((li) => li.textContent)).toEqual([
      "All files › docs › .DS_Store — System file, not uploaded",
      "All files › . — The name can't be . or ..",
    ]);
    expect(document.querySelector('[role="progressbar"]')).toBeNull();
    /* Repeated buttons name what they act on; the visible word starts the name. */
    expect(document.querySelector('.rows.failed button[aria-label="Retry bad.md"]')?.textContent).toBe("Retry");
    expect(document.querySelector('.batch .head button[aria-label="Dismiss the upload into All files"]')).not.toBeNull();
    click("Retry");
    await vi.waitFor(() => expect(xhrs).toHaveLength(3));
    xhrs[2].respond(201, { outcome: "created", entry: fileEntry("bad.md") });
    await vi.waitFor(() =>
      expect(document.querySelector(".batch .summary")?.textContent).toBe(
        "2 uploaded, 1 skipped, 2 not uploaded",
      ),
    );
    click("Dismiss");
    expect(document.querySelector(".batch")).toBeNull();
    expect(document.querySelector("[aria-live]")).not.toBeNull();
  });

  it("Cancel all stops the batch; another project's batch is not shown", async () => {
    mountQueue("p1");
    await uploads.enqueueBatch({ projectId: "p2", folderId: null, folderLabel: "All files", source: loose("x.md") });
    svelte.flushSync();
    expect(document.querySelector(".batch")).toBeNull();
    await uploads.enqueueBatch({ projectId: "p1", folderId: null, folderLabel: "All files", source: loose("a.md", "b.md") });
    svelte.flushSync();
    expect(document.querySelector('button[aria-label="Cancel all uploads into All files"]')?.textContent).toBe("Cancel all");
    click("Cancel all");
    expect(document.querySelector(".batch .summary")?.textContent).toBe("2 cancelled");
  });

  it("a batch refused whole shows why", async () => {
    plan = (body) => ({
      dirs: [],
      files: body.files.map(() => ({ state: "new" as const })),
      new_entries: 6000,
      project_entries: 0,
    });
    mountQueue();
    await uploads.enqueueBatch({ projectId: "p1", folderId: null, folderLabel: "All files", source: loose("a.md") });
    svelte.flushSync();
    expect(document.querySelector(".batch .summary")?.textContent).toBe(
      "This would make 6,000 items; a project holds at most 5,000.",
    );
  });

  it("while only a decision is left, the head says so instead of uploading", async () => {
    plan = conflicting("b.md");
    mountQueue();
    await uploads.enqueueBatch({ projectId: "p1", folderId: null, folderLabel: "All files", source: loose("a.md", "b.md") });
    svelte.flushSync();
    expect(head()).toBe("Uploading 1 of 2 · 0 B of 8 B");
    xhrs[0].respond(201, { outcome: "created", entry: fileEntry("a.md") });
    await vi.waitFor(() => expect(head()).toBe("1 needs a decision"));
    expect(document.querySelectorAll(".rows.running li")).toHaveLength(0);
    /* A batch that is all conflicts has sent nothing to count. */
    plan = conflicting("c.md", "d.md");
    await uploads.enqueueBatch({ projectId: "p1", folderId: null, folderLabel: "All files", source: loose("c.md", "d.md") });
    svelte.flushSync();
    expect(document.querySelectorAll(".batch .summary")[1]?.textContent).toBe("2 need a decision");
  });

  it("the box's caveat never counts no files, and a box that hid is not in force", async () => {
    plan = conflicting("a.md", "notes");
    mountQueue();
    const batch = await uploads.enqueueBatch({
      projectId: "p1",
      folderId: null,
      folderLabel: "All files",
      source: loose("a.md", "notes", "c.md"),
    });
    svelte.flushSync();
    expect(document.querySelector(".strip label")?.textContent?.trim()).toBe("Do the same for the other 1");
    expect(document.querySelector(".strip .hint")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "Replace doesn't apply to it; Keep both and Skip do.",
    );
    document.querySelector<HTMLInputElement>(".strip input[type=checkbox]")!.click();
    svelte.flushSync();
    click("Replace");
    expect(document.querySelector(".strip label")).toBeNull();
    expect(batch.applyAll).toBe("replace");
    click("Skip");
    /* Skip was chosen for "notes" alone: the standing choice is still Replace. */
    expect(batch.applyAll).toBe("replace");
    /* So a folder that takes c.md's name meanwhile is asked about, not skipped. */
    xhrs[0].respond(409, { detail: { error: "kind_conflict", message: "A folder.", existing: folderEntry("c.md") } });
    await vi.waitFor(() =>
      expect(document.querySelector(".strip p")?.textContent).toBe("A folder named “c.md” already exists in All files."),
    );
    expect(uploads.uploads.items.find((item) => item.name === "c.md")?.state).toBe("conflict");
  });

  it("after a choice focus goes to the strip's next question, or the summary once it is gone", async () => {
    plan = conflicting("a.md", "b.md", "notes");
    mountQueue();
    await uploads.enqueueBatch({ projectId: "p1", folderId: null, folderLabel: "All files", source: loose("a.md", "b.md", "notes") });
    svelte.flushSync();
    const question = () => document.querySelector<HTMLElement>(".strip p");
    press(stripButton("Replace"));
    await vi.waitFor(() => expect(document.activeElement).toBe(question()));
    expect(question()?.textContent).toMatch(/^“b\.md” already exists/);
    expect(question()?.getAttribute("tabindex")).toBe("-1");
    /* The next is a folder, whose strip has no Replace. */
    press(stripButton("Replace"));
    expect(question()?.textContent).toBe("A folder named “notes” already exists in All files.");
    await vi.waitFor(() => expect(document.activeElement).toBe(question()));
    press(stripButton("Skip"));
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector(".batch .summary")));
    expect(document.querySelector(".strip")).toBeNull();
  });

  it("Cancel all hands focus to Dismiss; Dismiss to the next batch, then to what follows the queue", async () => {
    const outside = document.createElement("button");
    document.body.append(outside);
    mountQueue("p1", () => outside);
    await uploads.enqueueBatch({ projectId: "p1", folderId: null, folderLabel: "All files", source: loose("a.md") });
    await uploads.enqueueBatch({ projectId: "p1", folderId: "d1", folderLabel: "All files › docs", source: loose("b.md") });
    svelte.flushSync();
    const [first, second] = [...document.querySelectorAll<HTMLElement>(".batch")];
    press(first.querySelector<HTMLButtonElement>(".head button"));
    await vi.waitFor(() => expect(document.activeElement?.getAttribute("aria-label")).toBe("Dismiss the upload into All files"));
    press(document.activeElement as HTMLElement);
    await vi.waitFor(() => expect(document.activeElement).toBe(second.querySelector(".summary")));
    press(second.querySelector<HTMLButtonElement>(".head button"));
    await vi.waitFor(() => expect(document.activeElement?.textContent).toBe("Dismiss"));
    press(document.activeElement as HTMLElement);
    await vi.waitFor(() => expect(document.activeElement).toBe(outside));
    expect(document.querySelector(".batch")).toBeNull();
  });

  it("a row's × hands focus to the row that takes its place; Retry to the summary", async () => {
    mountQueue();
    await uploads.enqueueBatch({ projectId: "p1", folderId: null, folderLabel: "All files", source: loose("a.md", "b.md", "c.md") });
    svelte.flushSync();
    press(document.querySelector<HTMLButtonElement>('button[aria-label="Cancel a.md"]'));
    await vi.waitFor(() => expect(document.activeElement?.getAttribute("aria-label")).toBe("Cancel b.md"));
    await vi.waitFor(() => expect(xhrs).toHaveLength(2));
    xhrs[1].respond(500, { detail: "boom" });
    await vi.waitFor(() => expect(xhrs).toHaveLength(3));
    xhrs[2].respond(201, { outcome: "created", entry: fileEntry("c.md") });
    await vi.waitFor(() => expect(document.querySelector('button[aria-label="Retry b.md"]')).not.toBeNull());
    press(document.querySelector<HTMLButtonElement>('button[aria-label="Retry b.md"]'));
    await vi.waitFor(() => expect(document.activeElement).toBe(document.querySelector(".batch .summary")));
  });

  it("a row's × passes focus by the buttons, past a finishing row above that has none", async () => {
    mountQueue();
    await uploads.enqueueBatch({ projectId: "p1", folderId: null, folderLabel: "All files", source: loose("a.md", "b.md", "c.md", "d.md") });
    svelte.flushSync();
    xhrs[0].upload.onload!();
    svelte.flushSync();
    expect(document.querySelector('button[aria-label="Cancel a.md"]')).toBeNull();
    press(document.querySelector<HTMLButtonElement>('button[aria-label="Cancel b.md"]'));
    await vi.waitFor(() => expect(document.activeElement?.getAttribute("aria-label")).toBe("Cancel c.md"));
    press(document.querySelector<HTMLButtonElement>('button[aria-label="Cancel d.md"]'));
    await vi.waitFor(() => expect(document.activeElement?.getAttribute("aria-label")).toBe("Cancel c.md"));
  });

  it("Retry passes focus by the buttons, past a failed row above that can't be retried", async () => {
    fileMax = 10;
    mountQueue();
    const big = { path: "big.md", dir: "", file: new File(["x".repeat(100)], "big.md") };
    await uploads.enqueueBatch({
      projectId: "p1",
      folderId: null,
      folderLabel: "All files",
      source: { dirs: [], files: [big, ...loose("x.md", "y.md", "z.md").files] },
    });
    for (let sent = 1; sent <= 3; sent++) {
      await vi.waitFor(() => expect(xhrs).toHaveLength(sent));
      xhrs[sent - 1].respond(500, { detail: "boom" });
    }
    await vi.waitFor(() => expect(document.querySelectorAll(".rows.failed li")).toHaveLength(4));
    expect(document.querySelector('button[aria-label="Retry big.md"]')).toBeNull();
    press(document.querySelector<HTMLButtonElement>('button[aria-label="Retry x.md"]'));
    await vi.waitFor(() => expect(document.activeElement?.getAttribute("aria-label")).toBe("Retry y.md"));
  });

  it("Cancel all over a finishing upload puts focus on the summary, which keeps it when the answer lands", async () => {
    mountQueue();
    await uploads.enqueueBatch({ projectId: "p1", folderId: null, folderLabel: "All files", source: loose("a.md", "b.md") });
    svelte.flushSync();
    xhrs[0].upload.onload!();
    svelte.flushSync();
    press(document.querySelector<HTMLButtonElement>('button[aria-label="Cancel all uploads into All files"]'));
    const summary = document.querySelector(".batch .summary");
    await vi.waitFor(() => expect(document.activeElement).toBe(summary));
    xhrs[0].respond(201, { outcome: "created", entry: fileEntry("a.md") });
    await vi.waitFor(() => expect(head()).toBe("1 uploaded, 1 cancelled"));
    expect(document.activeElement).toBe(summary);
    expect(document.querySelector(".batch .head button")?.textContent).toBe("Dismiss");
  });

  it("a dropped folder being kept shows as its folder being made, with no byte progress", async () => {
    plan = (body) => ({
      dirs: body.dirs.map(() => ({ state: "conflict" as const, existing: fileEntry("docs") })),
      files: body.files.map(() => ({ state: "blocked" as const })),
      new_entries: 0,
      project_entries: 0,
    });
    mountQueue();
    await uploads.enqueueBatch({
      projectId: "p1",
      folderId: null,
      folderLabel: "All files",
      source: { dirs: ["docs"], files: [{ path: "docs/in.md", dir: "docs", file: new File(["x"], "in.md") }] },
    });
    svelte.flushSync();
    let release: () => void = () => {};
    const made = new Promise<void>((resolve) => (release = resolve));
    const fetch = globalThis.fetch;
    vi.stubGlobal("fetch", async (path: string, init: RequestInit = {}) => {
      if (path.endsWith("/folders")) await made;
      return fetch(path, init);
    });
    click("Keep both");
    await vi.waitFor(() => expect(document.querySelector(".rows.running li")).not.toBeNull());
    const row = document.querySelector(".rows.running li")!;
    expect(row.querySelector('[role="progressbar"]')).toBeNull();
    expect(row.querySelector(".status")?.textContent).toBe("Creating the folder…");
    expect(row.querySelector('button[aria-label="Cancel docs"]')).not.toBeNull();
    release();
  });
});
