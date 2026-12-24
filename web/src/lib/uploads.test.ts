/* The upload queue against a scripted server: fetch answers /api/storage,
 * files/check and folder creation; a fake XMLHttpRequest stands in for the
 * uploads themselves, answered by each test. Pinned: one upload at a time,
 * the plan from files/check (new, merge, conflict, invalid, blocked) and
 * its split under both caps, names it can't carry refused before it, the
 * batch-wide refusals, the conflict choices and "apply to all" (Replace
 * only over files, the batch only, a later 409 included), a dropped folder
 * kept alongside a file, 429 waiting out its Retry-After, cancelling (never
 * a finishing upload, which ends cancelled unless stored; a kept folder's
 * row stops its plan), a project deleted elsewhere, the unload guard and
 * the sidebar's status. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CheckPlan, Entry, FileEntry, FolderEntry, Storage } from "./api";
import type { WalkedFile } from "./folderWalk";

type Uploads = typeof import("./uploads.svelte");
type Status = typeof import("./uploadStatus.svelte");

let uploads: Uploads;
let status: Status;

const STORAGE: Storage = {
  used_bytes: 0,
  quota_bytes: 10 * 1024 ** 3,
  file_max_bytes: 1024 ** 3,
  low_disk: false,
  person_entries: 0,
  person_entries_max: 50000,
  project_entries_max: 5000,
  depth_max: 16,
  batch_max: 500,
};

interface CheckBody {
  folder_id: string | null;
  dirs: string[];
  files: Array<{ dir: string; name: string }>;
}

let storage: Storage;
let checks: CheckBody[] = [];
let mkdirs: Array<{ parent_id: string | null; name: string; on_conflict: string }> = [];
/* Answers a files/check request; the default says everything is new. */
let plan: (body: CheckBody) => CheckPlan;
let folderCount = 0;
/* Holds a fetch until the returned promise settles; null lets it through. */
let hold: (path: string, body: { name?: string; on_conflict?: string } | null) => Promise<void> | null;

function allNew(body: CheckBody): CheckPlan {
  return {
    dirs: body.dirs.map(() => ({ state: "new" as const })),
    files: body.files.map(() => ({ state: "new" as const })),
    new_entries: body.dirs.length + body.files.length,
    project_entries: 10,
  };
}

function folder(id: string, name: string): FolderEntry {
  return {
    id,
    kind: "folder",
    name,
    parent_id: null,
    created_at: "2026-09-20T00:00:00Z",
    updated_at: "2026-09-20T00:00:00Z",
    child_count: 0,
  };
}

function existingFile(id: string, name: string): FileEntry {
  return {
    id,
    kind: "file",
    name,
    parent_id: null,
    created_at: "2026-09-20T00:00:00Z",
    updated_at: "2026-09-20T00:00:00Z",
    size: 2150,
    version_count: 1,
    latest: {} as FileEntry["latest"],
  };
}

class FakeXHR {
  static all: FakeXHR[] = [];
  url = "";
  headers: Record<string, string> = {};
  body: unknown;
  responseType = "";
  status = 0;
  statusText = "";
  responseText = "";
  responseHeaders: Record<string, string> = {};
  aborted = false;
  upload: { onprogress?: (event: ProgressEvent) => void; onload?: () => void } = {};
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  ontimeout: (() => void) | null = null;
  onabort: (() => void) | null = null;
  constructor() {
    FakeXHR.all.push(this);
  }
  open(_method: string, url: string): void {
    this.url = url;
  }
  setRequestHeader(name: string, value: string): void {
    this.headers[name.toLowerCase()] = value;
  }
  getResponseHeader(name: string): string | null {
    return this.responseHeaders[name.toLowerCase()] ?? null;
  }
  send(body: unknown): void {
    this.body = body;
  }
  abort(): void {
    this.aborted = true;
    this.onabort?.();
  }
  get name(): string {
    return decodeURIComponent(this.headers["x-bungalow-filename"]);
  }
  get query(): URLSearchParams {
    return new URL(this.url, "http://x").searchParams;
  }
  respond(status: number, body: unknown, headers: Record<string, string> = {}): void {
    this.status = status;
    this.responseText = JSON.stringify(body);
    this.responseHeaders = headers;
    this.onload?.();
  }
  ok(outcome = "created"): void {
    this.upload.onload?.();
    this.respond(201, { outcome, deduped: false, entry: existingFile(`f-${this.name}`, this.name) });
  }
}

function sent(): FakeXHR[] {
  return FakeXHR.all;
}

function live(): FakeXHR | undefined {
  return FakeXHR.all.find((xhr) => xhr.status === 0 && !xhr.aborted);
}

function file(name: string, size = 3): File {
  return new File(["x".repeat(size)], name);
}

function loose(...files: File[]): { dirs: string[]; files: WalkedFile[] } {
  return { dirs: [], files: files.map((f) => ({ path: f.name, dir: "", file: f })) };
}

function gate(): { wait: Promise<void>; open: () => void } {
  let open: () => void = () => {};
  const wait = new Promise<void>((resolve) => (open = resolve));
  return { wait, open };
}

function states(): Array<[string, string]> {
  return uploads.uploads.items.map((item) => [item.name, item.state]);
}

async function enqueue(source: { dirs: string[]; files: WalkedFile[] }, projectId = "p1") {
  return uploads.enqueueBatch({ projectId, folderId: null, folderLabel: "All files", source });
}

beforeEach(async () => {
  vi.resetModules();
  uploads = await import("./uploads.svelte");
  status = await import("./uploadStatus.svelte");
  storage = structuredClone(STORAGE);
  checks = [];
  mkdirs = [];
  folderCount = 0;
  plan = allNew;
  hold = () => null;
  FakeXHR.all = [];
  vi.stubGlobal("XMLHttpRequest", FakeXHR);
  vi.stubGlobal("fetch", async (path: string, init: RequestInit = {}) => {
    const body = init.body ? JSON.parse(String(init.body)) : null;
    await hold(path, body);
    let answer: unknown = null;
    if (path === "/api/storage") answer = structuredClone(storage);
    else if (path.endsWith("/files/check")) {
      checks.push(body);
      /* As the server does: a lone surrogate anywhere refuses the whole request. */
      const strings: string[] = [...body.dirs, ...body.files.flatMap((f: { dir: string; name: string }) => [f.dir, f.name])];
      if (strings.some((value) => /\p{Cs}/u.test(value))) {
        const detail = { error: "bad_character", message: "The request contains a character that can't be stored." };
        return { ok: false, status: 422, statusText: "422", headers: { get: () => null }, json: async () => ({ detail }) };
      }
      answer = plan(body);
    } else if (path.endsWith("/folders") && init.method === "POST") {
      mkdirs.push(body);
      if (body.name === "boom") {
        const detail = { error: "too_deep", message: "Folders can't go deeper here.", max: 16 };
        return { ok: false, status: 422, statusText: "422", headers: { get: () => null }, json: async () => ({ detail }) };
      }
      const name = body.on_conflict === "keep_both" ? `${body.name} (2)` : body.name;
      answer = folder(`d${++folderCount}`, name);
    } else {
      return { ok: false, status: 404, statusText: "404", headers: { get: () => null }, json: async () => ({ detail: "no route" }) };
    }
    return {
      ok: true,
      status: 200,
      statusText: "200",
      headers: { get: () => null },
      json: async () => answer,
    } as unknown as Response;
  });
});

afterEach(() => {
  for (const item of uploads.uploads.items) uploads.cancel(item.key);
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("sending", () => {
  it("sends one file at a time, with progress, then Finishing… until the answer", async () => {
    await enqueue(loose(file("a.md", 10), file("b.md")));
    expect(sent()).toHaveLength(1);
    const first = sent()[0];
    expect(first.name).toBe("a.md");
    expect(first.query.get("on_conflict")).toBe("ask");
    expect(first.query.has("folder_id")).toBe(false);
    expect(states()).toEqual([
      ["a.md", "uploading"],
      ["b.md", "queued"],
    ]);
    first.upload.onprogress!({ loaded: 4, total: 10, lengthComputable: true } as ProgressEvent);
    expect(uploads.uploads.items[0].loaded).toBe(4);
    first.upload.onload!();
    expect(uploads.uploads.items[0].state).toBe("finishing");
    expect(sent()).toHaveLength(1);
    first.respond(201, { outcome: "created", entry: existingFile("f1", "a.md") });
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    expect(states()[0]).toEqual(["a.md", "done"]);
    expect(sent()[1].name).toBe("b.md");
    sent()[1].ok();
    await vi.waitFor(() => expect(states()[1]).toEqual(["b.md", "done"]));
  });

  it("goes FIFO across projects", async () => {
    await enqueue(loose(file("a.md")), "p1");
    await enqueue(loose(file("b.md")), "p2");
    sent()[0].ok();
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    expect(sent()[1].url).toContain("/api/projects/p2/files");
  });
});

describe("the composer's batches", () => {
  it("a done item keeps the entry it became", async () => {
    await enqueue(loose(file("a.md")));
    sent()[0].ok();
    await vi.waitFor(() => expect(states()).toEqual([["a.md", "done"]]));
    expect(uploads.uploads.items[0].entry?.id).toBe("f-a.md");
    expect(uploads.uploads.items[0].entry?.name).toBe("a.md");
  });

  it("onStart gets the batch before its names are checked", async () => {
    const storage = gate();
    hold = (path) => (path === "/api/storage" ? storage.wait : null);
    const seen: Array<{ planning: boolean; first: boolean; checks: number }> = [];
    const done = uploads.enqueueBatch({
      projectId: "p1",
      folderId: null,
      folderLabel: "All files",
      source: loose(file("a.md")),
      first: true,
      onStart: (batch) => seen.push({ planning: batch.planning, first: batch.first, checks: checks.length }),
    });
    expect(seen).toEqual([{ planning: true, first: true, checks: 0 }]);
    expect(uploads.uploads.batches[0].planning).toBe(true);
    storage.open();
    await done;
    expect(checks).toHaveLength(1);
  });

  it("a first batch's files go before an earlier batch's still queued; ordinary batches stay FIFO", async () => {
    await enqueue(loose(file("a.md"), file("b.md")));
    expect(sent().map((xhr) => xhr.name)).toEqual(["a.md"]);
    await uploads.enqueueBatch({
      projectId: "p1",
      folderId: null,
      folderLabel: "All files",
      source: loose(file("c.md")),
      first: true,
    });
    await enqueue(loose(file("d.md")));
    expect(uploads.uploads.batches.map((batch) => batch.first)).toEqual([false, true, false]);
    sent()[0].ok();
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    expect(sent()[1].name).toBe("c.md");
    sent()[1].ok();
    await vi.waitFor(() => expect(sent()).toHaveLength(3));
    expect(sent()[2].name).toBe("b.md");
    sent()[2].ok();
    await vi.waitFor(() => expect(sent()).toHaveLength(4));
    expect(sent()[3].name).toBe("d.md");
  });
});

describe("planning", () => {
  it("creates new folders parents first, merges into an existing one, and routes files by folder", async () => {
    plan = (body) => ({
      dirs: body.dirs.map((dir) =>
        dir === "docs" ? { state: "exists" as const, existing: folder("old", "docs") } : { state: "new" as const },
      ),
      files: body.files.map(() => ({ state: "new" as const })),
      new_entries: 3,
      project_entries: 10,
    });
    await uploads.enqueueBatch({
      projectId: "p1",
      folderId: "top",
      folderLabel: "All files › top",
      source: {
        dirs: ["docs", "docs/sub", "docs/sub/deep"],
        files: [
          { path: "docs/a.md", dir: "docs", file: file("a.md") },
          { path: "docs/sub/deep/b.md", dir: "docs/sub/deep", file: file("b.md") },
        ],
      },
    });
    expect(checks).toEqual([
      {
        folder_id: "top",
        dirs: ["docs", "docs/sub", "docs/sub/deep"],
        files: [
          { dir: "docs", name: "a.md" },
          { dir: "docs/sub/deep", name: "b.md" },
        ],
      },
    ]);
    expect(mkdirs).toEqual([
      { parent_id: "old", name: "sub", on_conflict: "merge" },
      { parent_id: "d1", name: "deep", on_conflict: "merge" },
    ]);
    expect(sent()[0].query.get("folder_id")).toBe("old");
    expect(uploads.uploads.items.map((item) => item.folderLabel)).toEqual([
      "All files › top › docs",
      "All files › top › docs › sub › deep",
    ]);
    sent()[0].ok();
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    expect(sent()[1].query.get("folder_id")).toBe("d2");
  });

  it("holds conflicts for a choice, lists invalid and blocked names, and never holds up the rest", async () => {
    plan = (body) => ({
      dirs: body.dirs.map((dir) =>
        dir === "bad" ? { state: "invalid" as const, reason: "too_deep" } : { state: "blocked" as const },
      ),
      files: body.files.map((f) =>
        f.name === "taken.md"
          ? { state: "conflict" as const, existing: existingFile("e1", "taken.md") }
          : f.name === "​"
            ? { state: "invalid" as const, reason: "invisible" }
            : f.dir === ""
              ? { state: "new" as const }
              : { state: "blocked" as const },
      ),
      new_entries: 1,
      project_entries: 10,
    });
    const batch = await enqueue({
      dirs: ["bad", "bad/inner"],
      files: [
        { path: "taken.md", dir: "", file: file("taken.md") },
        { path: "​", dir: "", file: file("​") },
        { path: "bad/x.md", dir: "bad", file: file("x.md") },
        { path: "ok.md", dir: "", file: file("ok.md") },
      ],
    });
    expect(states()).toEqual([
      ["taken.md", "conflict"],
      ["ok.md", "uploading"],
    ]);
    expect(uploads.uploads.items[0].conflictKind).toBe("file");
    expect(uploads.uploads.items[0].existing?.id).toBe("e1");
    expect(batch.refused).toEqual([
      { path: "All files › bad", reason: "Folders nested too deeply" },
      { path: "All files › ​", reason: "The name is only invisible characters" },
      { path: "All files › bad › x.md", reason: "Inside a folder that can't be uploaded" },
    ]);
    expect(mkdirs).toEqual([]);
  });

  it("names what the walk left out from the target, in the breadcrumb's words", async () => {
    const batch = await uploads.enqueueBatch({
      projectId: "p1",
      folderId: "top",
      folderLabel: "All files › top",
      source: {
        dirs: ["docs"],
        files: [{ path: "docs/a.md", dir: "docs", file: file("a.md") }],
        refused: [{ path: "docs/.DS_Store", reason: "System file, not uploaded" }],
      },
    });
    expect(batch.refused).toEqual([{ path: "All files › top › docs › .DS_Store", reason: "System file, not uploaded" }]);
  });

  it("a folder that can't be created leaves out what is inside it, and says why", async () => {
    const batch = await enqueue({
      dirs: ["boom", "boom/sub", "ok"],
      files: [
        { path: "boom/a.md", dir: "boom", file: file("a.md") },
        { path: "boom/sub/b.md", dir: "boom/sub", file: file("b.md") },
        { path: "ok/c.md", dir: "ok", file: file("c.md") },
      ],
    });
    expect(mkdirs.map((body) => body.name)).toEqual(["boom", "ok"]);
    expect(states()).toEqual([["c.md", "uploading"]]);
    expect(batch.refused).toEqual([
      { path: "All files › boom", reason: "Folders can't go deeper here." },
      { path: "All files › boom › a.md", reason: "Its folder couldn't be created" },
      { path: "All files › boom › sub › b.md", reason: "Its folder couldn't be created" },
    ]);
  });

  it("refuses the whole batch past an entry cap, counting only what is new", async () => {
    storage.project_entries_max = 12;
    plan = (body) => ({ ...allNew(body), new_entries: 2, project_entries: 10 });
    const fits = await enqueue(loose(file("a.md"), file("b.md"), file("c.md")));
    expect(fits.notice).toBeNull();
    expect(sent()).toHaveLength(1);
    plan = (body) => ({ ...allNew(body), new_entries: 3, project_entries: 10 });
    const over = await enqueue(loose(file("d.md"), file("e.md"), file("f.md")));
    expect(over.notice).toBe("This would make 13 items; a project holds at most 12.");
    expect(uploads.itemsOf(over.id)).toEqual([]);
    storage.project_entries_max = 5000;
    storage.person_entries = 49999;
    const person = await enqueue(loose(file("g.md"), file("h.md"), file("i.md")));
    expect(person.notice).toBe(
      "This would make 50,002 items across your projects; you can have at most 50,000.",
    );
  });

  it("refuses the batch on low disk, fails files over the per-file cap, and warns past the quota", async () => {
    storage.low_disk = true;
    const low = await enqueue(loose(file("a.md")));
    expect(low.notice).toBe("The server is low on disk space, so uploads are paused. Ask your admin.");
    expect(checks).toEqual([]);
    storage.low_disk = false;
    storage.file_max_bytes = 5;
    storage.quota_bytes = 8;
    storage.used_bytes = 4;
    const batch = await enqueue(loose(file("big.bin", 6), file("ok.md", 5)));
    expect(checks[0].files).toEqual([{ dir: "", name: "ok.md" }]);
    const big = uploads.uploads.items.find((item) => item.name === "big.bin")!;
    expect([big.state, big.error, big.retryable]).toEqual(["failed", "Over the 5 B limit", false]);
    uploads.retry(big.key);
    expect(big.state).toBe("failed");
    expect(batch.warning).toBe(
      "These files add 5 B and 4 B of your space is left, so some may be refused.",
    );
  });

  it("names with a lone surrogate are refused on their own before files/check; the rest is checked and sent", async () => {
    const own = Object.getOwnPropertyDescriptor(String.prototype, "isWellFormed");
    const isWellFormed = vi.fn(function (this: string) {
      return !/\p{Cs}/u.test(this);
    });
    const bad = "bad\uD800";
    try {
      for (const native of [false, true]) {
        if (native) Object.defineProperty(String.prototype, "isWellFormed", { value: isWellFormed, configurable: true, writable: true });
        else delete (String.prototype as { isWellFormed?: unknown }).isWellFormed;
        const batch = await enqueue({
          dirs: ["ok", bad, `${bad}/sub`],
          files: [
            { path: "ok/a.md", dir: "ok", file: file("a.md") },
            { path: `${bad}/b.md`, dir: bad, file: file("b.md") },
            { path: `${bad}/sub/c.md`, dir: `${bad}/sub`, file: file("c.md") },
            { path: "x\uDC00.md", dir: "", file: file("x.md") },
            { path: "y.md", dir: "", file: file("y.md") },
          ],
        });
        expect(checks.at(-1)).toEqual({
          folder_id: null,
          dirs: ["ok"],
          files: [
            { dir: "ok", name: "a.md" },
            { dir: "", name: "y.md" },
          ],
        });
        expect(batch.notice).toBeNull();
        const character = "The name has a character that can't be stored";
        const inside = "Inside a folder that can't be uploaded";
        expect(batch.refused).toEqual([
          { path: `All files › ${bad}`, reason: character },
          { path: `All files › ${bad} › sub`, reason: inside },
          { path: `All files › ${bad} › b.md`, reason: inside },
          { path: `All files › ${bad} › sub › c.md`, reason: inside },
          { path: "All files › x\uDC00.md", reason: character },
        ]);
        expect(uploads.itemsOf(batch.id).map((item) => [item.name, item.folderLabel])).toEqual([
          ["a.md", "All files › ok"],
          ["y.md", "All files"],
        ]);
        uploads.cancelBatch(batch.id);
      }
      expect(isWellFormed).toHaveBeenCalled();
    } finally {
      if (own === undefined) delete (String.prototype as { isWellFormed?: unknown }).isWellFormed;
      else Object.defineProperty(String.prototype, "isWellFormed", own);
    }
  });

  it("a batch that only creates folders says so", async () => {
    const one = await enqueue({ dirs: ["docs", "docs/a", "docs/b"], files: [] });
    expect(one.notice).toBe("Created folder “docs” (3 folders)");
    const two = await enqueue({ dirs: ["x", "y"], files: [] });
    expect(two.notice).toBe("Created 2 folders");
    const single = await enqueue({ dirs: ["solo"], files: [] });
    expect(single.notice).toBe("Created folder “solo”");
  });

  it("splits files/check at the batch cap, and at 200 KB with long CJK names", async () => {
    storage.batch_max = 3;
    await enqueue({ dirs: ["a", "b"], files: [0, 1, 2, 3].map((i) => ({ path: `f${i}`, dir: "", file: file(`f${i}`) })) });
    expect(checks.map((body) => [body.dirs, body.files.map((f) => f.name)])).toEqual([
      [["a", "b"], ["f0"]],
      [[], ["f1", "f2", "f3"]],
    ]);
    checks = [];
    storage.batch_max = 500;
    await enqueue({ dirs: [], files: Array.from({ length: 501 }, (_, i) => ({ path: `n${i}`, dir: "", file: file(`n${i}`) })) });
    expect(checks.map((body) => body.files.length)).toEqual([500, 1]);
    checks = [];
    const long = "漢".repeat(250);
    const many = Array.from({ length: 400 }, (_, i) => ({
      path: `${long}${i}`,
      dir: long,
      file: file(`${long}${i}`),
    }));
    await enqueue({ dirs: [long], files: many });
    expect(checks.length).toBeGreaterThan(1);
    const encoder = new TextEncoder();
    for (const body of checks) {
      expect(encoder.encode(JSON.stringify(body)).length).toBeLessThanOrEqual(200 * 1024);
      expect(body.dirs.length + body.files.length).toBeLessThanOrEqual(500);
    }
    expect(checks.flatMap((body) => body.files).length).toBe(400);
    expect(checks.flatMap((body) => body.files)[399].name).toBe(`${long}399`);
  });
});

describe("conflicts", () => {
  function conflicted(names: Record<string, Entry>): (body: CheckBody) => CheckPlan {
    return (body) => ({
      dirs: body.dirs.map((dir) =>
        names[dir] ? { state: "conflict" as const, existing: names[dir] } : { state: "new" as const },
      ),
      files: body.files.map((f) =>
        f.dir === "" && names[f.name]
          ? { state: "conflict" as const, existing: names[f.name] }
          : f.dir !== "" && names[f.dir]
            ? { state: "blocked" as const }
            : { state: "new" as const },
      ),
      new_entries: 0,
      project_entries: 10,
    });
  }

  it("Skip sends nothing; Keep both and Replace send with their policy", async () => {
    plan = conflicted({
      "a.md": existingFile("e1", "a.md"),
      "b.md": existingFile("e2", "b.md"),
      "c.md": existingFile("e3", "c.md"),
    });
    await enqueue(loose(file("a.md"), file("b.md"), file("c.md")));
    expect(sent()).toHaveLength(0);
    const [a, b, c] = uploads.uploads.items;
    uploads.resolve(a.key, "skip");
    expect(a.state).toBe("skipped");
    expect(sent()).toHaveLength(0);
    uploads.resolve(b.key, "keep_both");
    await vi.waitFor(() => expect(sent()).toHaveLength(1));
    expect(sent()[0].query.get("on_conflict")).toBe("keep_both");
    uploads.resolve(c.key, "replace");
    sent()[0].ok("kept_both");
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    expect(sent()[1].query.get("on_conflict")).toBe("replace");
  });

  it("apply to all: Replace covers only files over files, and only this batch", async () => {
    plan = conflicted({
      "a.md": existingFile("e1", "a.md"),
      "b.md": existingFile("e2", "b.md"),
      "notes": folder("e3", "notes"),
      docs: existingFile("e4", "docs"),
    });
    await enqueue({
      dirs: ["docs"],
      files: [
        { path: "a.md", dir: "", file: file("a.md") },
        { path: "notes", dir: "", file: file("notes") },
        { path: "b.md", dir: "", file: file("b.md") },
        { path: "docs/in.md", dir: "docs", file: file("in.md") },
      ],
    });
    const other = await enqueue(loose(file("a.md")));
    const byName = (name: string, batch?: string) =>
      uploads.uploads.items.find((item) => item.name === name && (batch === undefined || item.batchId === batch))!;
    const first = byName("a.md", uploads.uploads.items[0].batchId);
    expect(byName("notes").conflictKind).toBe("folder");
    expect(byName("docs").conflictKind).toBe("dir");
    /* Replace is not offered over a folder, and asked for anyway does nothing. */
    uploads.resolve(byName("notes").key, "replace");
    expect(byName("notes").state).toBe("conflict");
    uploads.resolve(first.key, "replace", true);
    expect(first.state).not.toBe("conflict");
    expect(byName("b.md").state).toBe("queued");
    expect(byName("b.md").onConflict).toBe("replace");
    expect(byName("notes").state).toBe("conflict");
    expect(byName("docs").state).toBe("conflict");
    expect(uploads.itemsOf(other.id)[0].state).toBe("conflict");
  });

  it("apply to all: Skip and Keep both cover every kind in the batch", async () => {
    plan = conflicted({ "a.md": existingFile("e1", "a.md"), notes: folder("e3", "notes"), docs: existingFile("e4", "docs") });
    const source = () => ({
      dirs: ["docs"],
      files: [
        { path: "a.md", dir: "", file: file("a.md") },
        { path: "notes", dir: "", file: file("notes") },
      ],
    });
    const skipped = await enqueue(source());
    uploads.resolve(uploads.itemsOf(skipped.id)[0].key, "skip", true);
    expect(uploads.itemsOf(skipped.id).map((item) => item.state)).toEqual(["skipped", "skipped", "skipped"]);
    expect(sent()).toHaveLength(0);
    const kept = await enqueue(source());
    uploads.resolve(uploads.itemsOf(kept.id)[0].key, "keep_both", true);
    await vi.waitFor(() => expect(mkdirs).toContainEqual({ parent_id: null, name: "docs", on_conflict: "keep_both" }));
    const rows = uploads.itemsOf(kept.id);
    expect(rows.find((item) => item.name === "notes")?.onConflict).toBe("keep_both");
    expect(rows.every((item) => item.state !== "conflict")).toBe(true);
  });

  it("a 409 that races in later follows the batch's standing choice", async () => {
    plan = conflicted({ "a.md": existingFile("e1", "a.md") });
    await enqueue(loose(file("a.md"), file("late.md")));
    const [a, late] = uploads.uploads.items;
    uploads.resolve(a.key, "keep_both", true);
    await vi.waitFor(() => expect(sent()).toHaveLength(1));
    expect(sent()[0].name).toBe("late.md");
    const detail = { error: "name_conflict", message: "Taken.", existing: existingFile("e9", "late.md") };
    sent()[0].respond(409, { detail });
    await vi.waitFor(() => expect(late.state).toBe("queued"));
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    expect(sent()[1].name).toBe("a.md");
    sent()[1].ok();
    await vi.waitFor(() => expect(sent()).toHaveLength(3));
    expect([sent()[2].name, sent()[2].query.get("on_conflict")]).toEqual(["late.md", "keep_both"]);
    expect(late.state).toBe("uploading");
  });

  it("a 409 on a finishing upload Cancel all left alone ends it cancelled: the standing choice never sends it again", async () => {
    for (const choice of ["keep_both", "replace"] as const) {
      plan = conflicted({ "a.md": existingFile("e1", "a.md") });
      const batch = await enqueue(loose(file("a.md"), file("late.md")));
      const [a, late] = uploads.itemsOf(batch.id);
      uploads.resolve(a.key, choice, true);
      const xhr = live()!;
      expect(xhr.name).toBe("late.md");
      xhr.upload.onload!();
      uploads.cancelBatch(batch.id);
      expect([a.state, late.state]).toEqual(["cancelled", "finishing"]);
      const before = sent().length;
      xhr.respond(409, { detail: { error: "name_conflict", message: "Taken.", existing: existingFile("e9", "late.md") } });
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(late.state).toBe("cancelled");
      expect(sent()).toHaveLength(before);
      expect(uploads.batchBusy(batch)).toBe(false);
    }
  });

  it("a race 409 with no standing choice waits in the strip with what holds the name", async () => {
    await enqueue(loose(file("late.md")));
    const detail = { error: "kind_conflict", message: "A folder.", existing: folder("e9", "late.md") };
    sent()[0].respond(409, { detail });
    await vi.waitFor(() => expect(uploads.uploads.items[0].state).toBe("conflict"));
    expect(uploads.uploads.items[0].conflictKind).toBe("folder");
  });

  it("a dropped folder kept alongside a file becomes “docs (2)”, its contents planned into it", async () => {
    plan = conflicted({ docs: existingFile("e4", "docs") });
    await enqueue({
      dirs: ["docs", "docs/sub"],
      files: [
        { path: "docs/a.md", dir: "docs", file: file("a.md") },
        { path: "docs/sub/b.md", dir: "docs/sub", file: file("b.md") },
      ],
    });
    expect(states()).toEqual([["docs", "conflict"]]);
    expect(checks).toHaveLength(1);
    plan = allNew;
    uploads.resolve(uploads.uploads.items[0].key, "keep_both");
    await vi.waitFor(() => expect(sent()).toHaveLength(1));
    expect(mkdirs).toEqual([
      { parent_id: null, name: "docs", on_conflict: "keep_both" },
      { parent_id: "d1", name: "sub", on_conflict: "merge" },
    ]);
    expect(checks[1]).toEqual({
      folder_id: "d1",
      dirs: ["sub"],
      files: [
        { dir: "", name: "a.md" },
        { dir: "sub", name: "b.md" },
      ],
    });
    const docs = uploads.uploads.items[0];
    expect([docs.state, docs.outcome]).toEqual(["done", "kept_both"]);
    expect(uploads.uploads.items.slice(1).map((item) => [item.name, item.folderLabel])).toEqual([
      ["a.md", "All files › docs (2)"],
      ["b.md", "All files › docs (2) › sub"],
    ]);
    expect(sent()[0].query.get("folder_id")).toBe("d1");
  });

  it("the × on a folder being kept stops it: nothing inside is made or sent", async () => {
    const source = () => ({
      dirs: ["docs", "docs/sub"],
      files: [{ path: "docs/sub/a.md", dir: "docs/sub", file: file("a.md") }],
    });
    /* Cancelled while its "docs (2)" is being made. */
    plan = conflicted({ docs: existingFile("e4", "docs") });
    const first = await enqueue(source());
    plan = allNew;
    const made = gate();
    hold = (path, body) => (path.endsWith("/folders") && body?.on_conflict === "keep_both" ? made.wait : null);
    const docs = uploads.itemsOf(first.id)[0];
    uploads.resolve(docs.key, "keep_both");
    expect(docs.state).toBe("uploading");
    uploads.cancel(docs.key);
    made.open();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(mkdirs).toEqual([{ parent_id: null, name: "docs", on_conflict: "keep_both" }]);
    expect(checks).toHaveLength(1);
    expect(uploads.itemsOf(first.id).map((item) => [item.name, item.state])).toEqual([["docs", "cancelled"]]);
    /* Cancelled while its contents are checked. */
    plan = conflicted({ docs: existingFile("e4", "docs") });
    const second = await enqueue(source());
    plan = allNew;
    const checked = gate();
    let checking = false;
    hold = (path) => (path.endsWith("/files/check") ? ((checking = true), checked.wait) : null);
    const again = uploads.itemsOf(second.id)[0];
    uploads.resolve(again.key, "keep_both");
    await vi.waitFor(() => expect(checking).toBe(true));
    uploads.cancel(again.key);
    checked.open();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(mkdirs.filter((body) => body.on_conflict === "merge")).toEqual([]);
    expect(uploads.itemsOf(second.id).map((item) => [item.name, item.state])).toEqual([["docs", "cancelled"]]);
    expect(sent()).toHaveLength(0);
    /* Cancelled while its subfolders are made: the rest are not, nor its files. */
    plan = conflicted({ docs: existingFile("e4", "docs") });
    const third = await enqueue({
      dirs: ["docs", "docs/sub1", "docs/sub2"],
      files: [{ path: "docs/sub2/a.md", dir: "docs/sub2", file: file("a.md") }],
    });
    plan = allNew;
    const sub = gate();
    let making = false;
    hold = (path, body) => (path.endsWith("/folders") && body?.name === "sub1" ? ((making = true), sub.wait) : null);
    const kept = uploads.itemsOf(third.id)[0];
    const before = mkdirs.length;
    uploads.resolve(kept.key, "keep_both");
    await vi.waitFor(() => expect(making).toBe(true));
    uploads.cancel(kept.key);
    sub.open();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(mkdirs.slice(before).map((body) => body.name)).toEqual(["docs", "sub1"]);
    expect(uploads.itemsOf(third.id).map((item) => [item.name, item.state])).toEqual([["docs", "cancelled"]]);
    expect(sent()).toHaveLength(0);
  });

  it("a standing Replace passes over a later 409 from a folder: that one waits in the strip, sent once", async () => {
    plan = conflicted({ "a.md": existingFile("e1", "a.md") });
    await enqueue(loose(file("a.md"), file("late.md")));
    const [a, late] = uploads.uploads.items;
    uploads.resolve(a.key, "replace", true);
    await vi.waitFor(() => expect(sent()).toHaveLength(1));
    expect(sent()[0].name).toBe("late.md");
    const detail = { error: "kind_conflict", message: "A folder has that name.", existing: folder("e9", "late.md") };
    sent()[0].respond(409, { detail });
    await vi.waitFor(() => expect(late.state).toBe("conflict"));
    expect([late.conflictKind, late.onConflict]).toEqual(["folder", "ask"]);
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    expect(sent()[1].name).toBe("a.md");
    sent()[1].ok("replaced");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(sent().filter((xhr) => xhr.name === "late.md")).toHaveLength(1);
    expect(late.state).toBe("conflict");
  });
});

describe("waiting, cancelling, and what the rest of the app sees", () => {
  it("a 429 waits its Retry-After and sends again, as often as it takes, without asking storage", async () => {
    vi.useFakeTimers();
    const enqueued = enqueue(loose(file("a.md")));
    await vi.advanceTimersByTimeAsync(0);
    await enqueued;
    const storageCalls = () => checks.length;
    const before = storageCalls();
    for (let round = 0; round < 3; round++) {
      live()!.respond(429, { detail: { error: "uploads_busy", message: "Busy." } }, { "retry-after": "7" });
      await vi.advanceTimersByTimeAsync(0);
      expect(uploads.uploads.items[0].state).toBe("waiting");
      await vi.advanceTimersByTimeAsync(6900);
      expect(sent()).toHaveLength(round + 1);
      await vi.advanceTimersByTimeAsync(200);
      expect(sent()).toHaveLength(round + 2);
      expect(uploads.uploads.items[0].state).toBe("uploading");
    }
    /* No Retry-After: five seconds. */
    live()!.respond(429, { detail: { error: "uploads_busy", message: "Busy." } });
    await vi.advanceTimersByTimeAsync(4900);
    expect(sent()).toHaveLength(4);
    await vi.advanceTimersByTimeAsync(200);
    expect(sent()).toHaveLength(5);
    expect(storageCalls()).toBe(before);
  });

  it("cancel aborts the upload in flight, or drops a waiting one without sending", async () => {
    await enqueue(loose(file("a.md"), file("b.md")));
    const [a, b] = uploads.uploads.items;
    uploads.cancel(a.key);
    expect(sent()[0].aborted).toBe(true);
    expect(a.state).toBe("cancelled");
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    vi.useFakeTimers();
    sent()[1].respond(429, { detail: { error: "uploads_busy", message: "Busy." } }, { "retry-after": "60" });
    await vi.advanceTimersByTimeAsync(0);
    expect(b.state).toBe("waiting");
    uploads.cancel(b.key);
    await vi.advanceTimersByTimeAsync(120000);
    expect(b.state).toBe("cancelled");
    expect(sent()).toHaveLength(2);
    uploads.retry(b.key);
    await vi.advanceTimersByTimeAsync(0);
    expect(sent()).toHaveLength(3);
  });

  it("Cancel all leaves a finishing upload to its answer: stored, it counts as uploaded and the listing hears", async () => {
    const batch = await enqueue(loose(file("a.md"), file("b.md")));
    const [a, b] = uploads.uploads.items;
    sent()[0].upload.onload!();
    expect(a.state).toBe("finishing");
    uploads.cancelBatch(batch.id);
    expect(sent()[0].aborted).toBe(false);
    expect([a.state, b.state]).toEqual(["finishing", "cancelled"]);
    sent()[0].respond(201, { outcome: "created", entry: existingFile("f1", "a.md") });
    await vi.waitFor(() => expect(a.state).toBe("done"));
    expect(uploads.batchCounts(batch)).toMatchObject({ uploaded: 1, cancelled: 1 });
    await vi.waitFor(() => expect(uploads.uploadRevision("p1")).toBe(1));
    /* A project delete leaves one alone the same way. */
    await enqueue(loose(file("c.md")));
    sent()[1].upload.onload!();
    uploads.cancelProject("p1");
    expect(sent()[1].aborted).toBe(false);
    expect(uploads.uploads.items.at(-1)?.state).toBe("finishing");
  });

  it("left alone by Cancel all, a finishing upload answered 429 ends cancelled without waiting or sending again", async () => {
    const batch = await enqueue(loose(file("a.md")));
    const [a] = uploads.uploads.items;
    sent()[0].upload.onload!();
    uploads.cancelBatch(batch.id);
    vi.useFakeTimers();
    sent()[0].respond(429, { detail: { error: "uploads_busy", message: "Busy." } }, { "retry-after": "1" });
    await vi.advanceTimersByTimeAsync(0);
    expect(a.state).toBe("cancelled");
    await vi.advanceTimersByTimeAsync(2000);
    expect(sent()).toHaveLength(1);
  });

  it("left alone by a project delete, a finishing upload answered 409 leaves no question or unload guard behind", async () => {
    const removes = vi.spyOn(window, "removeEventListener");
    await enqueue(loose(file("a.md")));
    sent()[0].upload.onload!();
    uploads.cancelProject("p1");
    expect(uploads.pendingCount("p1")).toBe(1);
    sent()[0].respond(409, { detail: { error: "name_conflict", message: "Taken.", existing: existingFile("e9", "a.md") } });
    await vi.waitFor(() => expect(uploads.pendingCount("p1")).toBe(0));
    expect(states()).toEqual([["a.md", "cancelled"]]);
    expect(removes.mock.calls.some(([type]) => type === "beforeunload")).toBe(true);
  });

  it("a failed file retried after Cancel all is the user's again: a 409 asks about it", async () => {
    const batch = await enqueue(loose(file("a.md"), file("b.md")));
    const [a, b] = uploads.uploads.items;
    sent()[0].respond(500, { detail: "boom" });
    await vi.waitFor(() => expect(a.state).toBe("failed"));
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    sent()[1].upload.onload!();
    uploads.cancelBatch(batch.id);
    sent()[1].respond(500, { detail: "boom" });
    await vi.waitFor(() => expect(b.state).toBe("cancelled"));
    uploads.retry(a.key);
    uploads.retry(b.key);
    await vi.waitFor(() => expect(sent()).toHaveLength(3));
    sent()[2].respond(409, { detail: { error: "name_conflict", message: "Taken.", existing: existingFile("e9", "a.md") } });
    await vi.waitFor(() => expect(a.state).toBe("conflict"));
    await vi.waitFor(() => expect(sent()).toHaveLength(4));
    sent()[3].upload.onload!();
    sent()[3].respond(409, { detail: { error: "name_conflict", message: "Taken.", existing: existingFile("e8", "b.md") } });
    await vi.waitFor(() => expect(b.state).toBe("conflict"));
  });

  it("an upload whose folder is gone (merged into another by a move, or deleted) fails in words, with no Retry", async () => {
    await enqueue(loose(file("a.md"), file("b.md")));
    sent()[0].upload.onload!();
    sent()[0].respond(404, { detail: "folder not found" });
    await vi.waitFor(() => expect(states()[0]).toEqual(["a.md", "failed"]));
    const gone = uploads.uploads.items[0];
    expect([gone.error, gone.retryable]).toEqual(["The folder it was going into no longer exists.", false]);
    uploads.retry(gone.key);
    expect(uploads.uploads.items[0].state).toBe("failed");
    /* Another failure can still be retried. */
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    sent()[1].respond(500, { detail: "boom" });
    await vi.waitFor(() => expect(states()[1]).toEqual(["b.md", "failed"]));
    expect(uploads.uploads.items[1].retryable).toBe(true);
  });

  it("an upload refused because the project is gone cancels the rest of it, decisions too", async () => {
    const removes = vi.spyOn(window, "removeEventListener");
    plan = (body) => ({
      ...allNew(body),
      files: body.files.map((f) =>
        f.name === "c.md" ? { state: "conflict" as const, existing: existingFile("e", "c.md") } : { state: "new" as const },
      ),
    });
    await enqueue(loose(file("a.md"), file("b.md"), file("c.md")));
    await enqueue(loose(file("d.md")), "p2");
    expect(uploads.pendingCount("p1")).toBe(3);
    sent()[0].respond(404, { detail: "project not found" });
    await vi.waitFor(() => expect(uploads.pendingCount("p1")).toBe(0));
    expect(states().filter(([name]) => name !== "d.md")).toEqual([
      ["a.md", "cancelled"],
      ["b.md", "cancelled"],
      ["c.md", "cancelled"],
    ]);
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    expect(sent()[1].url).toContain("/p2/");
    sent()[1].ok();
    await vi.waitFor(() => expect(uploads.pendingCount("p2")).toBe(0));
    expect(removes.mock.calls.some(([type]) => type === "beforeunload")).toBe(true);
  });

  it("cancelProject stops that project's uploads and leaves another's", async () => {
    plan = (body) => ({ ...allNew(body), files: body.files.map((f) => (f.name === "c.md" ? { state: "conflict" as const, existing: existingFile("e", "c.md") } : { state: "new" as const })) });
    await enqueue(loose(file("a.md"), file("b.md"), file("c.md")), "p1");
    await enqueue(loose(file("d.md")), "p2");
    expect(uploads.pendingCount("p1")).toBe(3);
    uploads.cancelProject("p1");
    expect(uploads.pendingCount("p1")).toBe(0);
    expect(sent()[0].aborted).toBe(true);
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    expect(sent()[1].url).toContain("/p2/");
    expect(uploads.pendingCount("p2")).toBe(1);
  });

  it("guards unload while anything is queued, sending or waiting on a decision, and not once idle", async () => {
    const adds = vi.spyOn(window, "addEventListener");
    const removes = vi.spyOn(window, "removeEventListener");
    const guarded = () =>
      adds.mock.calls.filter(([type]) => type === "beforeunload").length -
      removes.mock.calls.filter(([type]) => type === "beforeunload").length;
    plan = (body) => ({ ...allNew(body), files: body.files.map(() => ({ state: "conflict" as const, existing: existingFile("e", "a.md") })) });
    await enqueue(loose(file("a.md")));
    expect(uploads.uploads.items[0].state).toBe("conflict");
    expect(guarded()).toBe(1);
    const handler = adds.mock.calls.find(([type]) => type === "beforeunload")![1] as (event: Event) => void;
    const event = new Event("beforeunload", { cancelable: true }) as BeforeUnloadEvent;
    handler(event);
    expect(event.defaultPrevented).toBe(true);
    uploads.resolve(uploads.uploads.items[0].key, "skip");
    expect(guarded()).toBe(0);
  });

  it("keeps the sidebar's status: uploading, decisions, failures, and nothing once dismissed", async () => {
    plan = (body) => ({ ...allNew(body), files: body.files.map((f) => (f.name === "c.md" ? { state: "conflict" as const, existing: existingFile("e", "c.md") } : { state: "new" as const })) });
    const batch = await enqueue(loose(file("a.md"), file("b.md"), file("c.md")));
    expect(status.uploadStatus.p1).toEqual({ total: 3, done: 0, active: 2, decisions: 1, failed: 0 });
    expect(status.uploadLine(status.uploadStatus.p1)).toBe("1 needs a decision");
    uploads.resolve(uploads.uploads.items[2].key, "skip");
    expect(status.uploadLine(status.uploadStatus.p1)).toBe("Uploading 2 of 3");
    sent()[0].respond(500, { detail: "boom" });
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    sent()[1].ok();
    await vi.waitFor(() => expect(status.uploadStatus.p1?.active).toBe(0));
    expect(status.uploadLine(status.uploadStatus.p1)).toBe("1 failed");
    uploads.dismiss(batch.id);
    expect(status.uploadStatus.p1).toBeUndefined();
    expect(uploads.uploads.batches).toEqual([]);
  });

  it("bumps the project's revision, debounced, once files land", async () => {
    await enqueue(loose(file("a.md"), file("b.md")));
    expect(uploads.uploadRevision("p1")).toBe(0);
    sent()[0].ok();
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    sent()[1].ok();
    await vi.waitFor(() => expect(uploads.uploadRevision("p1")).toBe(1));
    await new Promise((resolve) => setTimeout(resolve, 350));
    expect(uploads.uploadRevision("p1")).toBe(1);
  });
});
