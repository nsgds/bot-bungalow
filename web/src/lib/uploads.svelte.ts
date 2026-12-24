/* The project upload queue: a module-level store, so uploads keep going
 * while the user is on another page (the sidebar card shows their line).
 * Loaded with the project page.
 *
 * A batch is one drop or one picker selection. It is planned before a byte
 * is sent: GET /api/storage (low disk refuses it, files over the per-file
 * cap fail), POST …/files/check for every name (split to stay under the
 * server's batch and body caps; a name with a lone surrogate is refused
 * first, on its own), the entry caps, then the new folders are
 * created one request at a time, parents first. Files then go one at a
 * time per tab, FIFO across projects. A name already taken waits in the
 * conflict strip for Replace / Keep both / Skip, and never holds up the
 * files behind it; "apply to all" covers the rest of that batch only,
 * including a 409 that races in later. A 429 (another upload of this
 * person's in flight, from another tab or device) waits its Retry-After and
 * sends again, for as long as the page is open. The composer's drops ride
 * the same queue as `first` batches, taken before the others. */

import {
  api,
  ApiError,
  uploadProjectFile,
  type CheckPlan,
  type Entry,
  type FileEntry,
  type FilePlan,
  type DirPlan,
  type Storage,
  type UploadConflictPolicy,
  type UploadOutcome,
} from "./api";
import { describeUploadError, formatSize } from "./attachments";
import type { Refusal, WalkedFile } from "./folderWalk";
import { describeApiError } from "./format";
import { setUploadStatus, uploadStatus } from "./uploadStatus.svelte";

export type UploadState =
  | "queued"
  | "conflict"
  | "uploading"
  | "finishing"
  | "waiting"
  | "done"
  | "skipped"
  | "failed"
  | "cancelled";

/* `file`: taken by a file (Replace is offered); `folder`: a file whose name
 * a folder has; `dir`: a dropped folder whose name a file has. */
export type ConflictKind = "file" | "folder" | "dir";

export type ConflictChoice = "replace" | "keep_both" | "skip";

export interface UploadItem {
  key: string;
  projectId: string;
  batchId: string;
  kind: "file" | "dir";
  /* Where it goes: the folder a file lands in, or a dropped folder's parent. */
  folderId: string | null;
  folderLabel: string;
  name: string;
  file: File | null;
  size: number;
  state: UploadState;
  loaded: number;
  onConflict: UploadConflictPolicy;
  existing?: Entry;
  conflictKind?: ConflictKind;
  error?: string;
  /* False for a refusal a retry cannot change (over the per-file cap). */
  retryable?: boolean;
  outcome?: UploadOutcome["outcome"];
  /* What it became, once done. */
  entry?: FileEntry;
  /* Cancel all or a project delete reached it while finishing. */
  abandoned?: boolean;
  /* A dropped folder in conflict: what is inside it, relative to it. */
  subtree?: Source;
}

export interface UploadBatch {
  id: string;
  projectId: string;
  targetLabel: string;
  planning: boolean;
  cancelled: boolean;
  applyAll: ConflictChoice | null;
  refused: Refusal[];
  /* The batch as a whole: refused before sending, or what it did. */
  notice: string | null;
  warning: string | null;
  foldersCreated: number;
  topFolders: string[];
  /* Its files go before other batches' (a composer's drop). */
  first: boolean;
}

export interface Source {
  dirs: string[];
  files: WalkedFile[];
  refused?: Refusal[];
}

const ACTIVE: ReadonlySet<UploadState> = new Set(["queued", "uploading", "finishing", "waiting"]);
const PENDING: ReadonlySet<UploadState> = new Set([...ACTIVE, "conflict"]);
const SETTLED: ReadonlySet<UploadState> = new Set(["done", "skipped", "failed", "cancelled"]);

/* A files/check request closes at the server's batch cap or at this much
 * JSON, whichever comes first (the server caps bodies at 256 KB). */
const CHECK_BODY_MAX = 200 * 1024;
const DEFAULT_RETRY_S = 5;
const REFRESH_MS = 300;

const items = $state<UploadItem[]>([]);
const batches = $state<UploadBatch[]>([]);
/* Bumped (debounced) when a project's files changed under an open page. */
const revisions = $state<Record<string, number>>({});

let nextKey = 0;
const newKey = (prefix: string) => `${prefix}${++nextKey}`;

export const uploads = {
  get items(): readonly UploadItem[] {
    return items;
  },
  get batches(): readonly UploadBatch[] {
    return batches;
  },
};

export function uploadRevision(projectId: string): number {
  return revisions[projectId] ?? 0;
}

export function isActive(item: UploadItem): boolean {
  return ACTIVE.has(item.state);
}

export function isSettled(item: UploadItem): boolean {
  return SETTLED.has(item.state);
}

export function itemsOf(batchId: string): UploadItem[] {
  return items.filter((item) => item.batchId === batchId);
}

/* Uploads a project delete would cancel: sending, queued, waiting or
 * waiting on a decision. */
export function pendingCount(projectId: string): number {
  return items.filter((item) => item.projectId === projectId && PENDING.has(item.state)).length;
}

export interface BatchCounts {
  total: number;
  settled: number;
  uploaded: number;
  skipped: number;
  failed: number;
  cancelled: number;
  conflicts: number;
  active: number;
  notUploaded: number;
  bytesTotal: number;
  bytesSent: number;
}

export function batchCounts(batch: UploadBatch): BatchCounts {
  const rows = itemsOf(batch.id);
  const count = (state: UploadState) => rows.filter((item) => item.state === state).length;
  return {
    total: rows.length,
    settled: rows.filter(isSettled).length,
    uploaded: count("done"),
    skipped: count("skipped"),
    failed: count("failed"),
    cancelled: count("cancelled"),
    conflicts: count("conflict"),
    active: rows.filter(isActive).length,
    notUploaded: batch.refused.length,
    bytesTotal: rows.reduce((sum, item) => sum + (item.kind === "file" ? item.size : 0), 0),
    bytesSent: rows.reduce(
      (sum, item) =>
        sum +
        (item.state === "done"
          ? item.size
          : item.state === "uploading" || item.state === "finishing"
            ? item.loaded
            : 0),
      0,
    ),
  };
}

/* Planning, sending or waiting on a decision. */
export function batchBusy(batch: UploadBatch): boolean {
  return batch.planning || itemsOf(batch.id).some((item) => PENDING.has(item.state));
}

/* A path under the folder `label` names, in the breadcrumb's words
 * (fileWords.folderLabel): "All files › docs" and "sub/a.md" make
 * "All files › docs › sub › a.md". */
function joinLabel(label: string, path: string): string {
  return path === "" ? label : [label, ...path.split("/")].join(" › ");
}

function parentOf(path: string): string {
  const cut = path.lastIndexOf("/");
  return cut < 0 ? "" : path.slice(0, cut);
}

function baseOf(path: string): string {
  return path.slice(path.lastIndexOf("/") + 1);
}

function within(path: string, dir: string): boolean {
  return path === dir || path.startsWith(`${dir}/`);
}

const REASONS: Record<string, string> = {
  empty: "The name is empty",
  dot: "The name can't be . or ..",
  slash: "Names can't contain / or \\",
  too_long: "The name is longer than 255 characters",
  bad_character: "The name has a character that can't be stored",
  invisible: "The name is only invisible characters",
  no_free_name: "No free name was left to keep both",
  too_deep: "Folders nested too deeply",
};

function reasonText(reason: string | undefined): string {
  return (reason !== undefined && REASONS[reason]) || "This name can't be used";
}

const BLOCKED_REASON = "Inside a folder that can't be uploaded";

/* False for a lone surrogate, which some filesystems allow in a name: the
 * server refuses a whole request carrying one. */
function storable(text: string): boolean {
  if ("isWellFormed" in String.prototype) {
    return (text as unknown as { isWellFormed(): boolean }).isWellFormed();
  }
  return !/\p{Cs}/u.test(text);
}

/* ---- side effects of every change: the sidebar line and the unload guard */

function onBeforeUnload(event: BeforeUnloadEvent): void {
  event.preventDefault();
  event.returnValue = "";
}

let guarded = false;

function touch(): void {
  const byProject = new Map<string, UploadItem[]>();
  for (const item of items) {
    const rows = byProject.get(item.projectId) ?? [];
    rows.push(item);
    byProject.set(item.projectId, rows);
  }
  const projects = new Set([...byProject.keys(), ...Object.keys(uploadStatus)]);
  for (const projectId of projects) {
    const rows = byProject.get(projectId) ?? [];
    const active = rows.filter(isActive).length;
    const decisions = rows.filter((item) => item.state === "conflict").length;
    const failed = rows.filter((item) => item.state === "failed").length;
    setUploadStatus(
      projectId,
      active + decisions + failed === 0
        ? null
        : { total: rows.length, done: rows.filter(isSettled).length, active, decisions, failed },
    );
  }
  const busy = items.some((item) => PENDING.has(item.state)) || batches.some((b) => b.planning);
  if (busy && !guarded) window.addEventListener("beforeunload", onBeforeUnload);
  if (!busy && guarded) window.removeEventListener("beforeunload", onBeforeUnload);
  guarded = busy;
}

const refreshTimers = new Map<string, ReturnType<typeof setTimeout>>();

/* A project's files changed under whatever shows them (an upload landed,
 * or a chat's reply wrote or took back a change): its open file views
 * refresh, debounced. */
export function filesChanged(projectId: string): void {
  clearTimeout(refreshTimers.get(projectId));
  refreshTimers.set(
    projectId,
    setTimeout(() => {
      refreshTimers.delete(projectId);
      revisions[projectId] = (revisions[projectId] ?? 0) + 1;
    }, REFRESH_MS),
  );
}

/* ---- planning ----------------------------------------------------------- */

/* Splits the names into files/check requests under both caps and joins the
 * answers back in request order. Each path is resolved on its own, so a
 * split never changes an answer. */
async function checkAll(
  projectId: string,
  folderId: string | null,
  dirs: string[],
  files: Array<{ dir: string; name: string }>,
  batchMax: number,
): Promise<CheckPlan> {
  const encoder = new TextEncoder();
  const size = (value: unknown) => encoder.encode(JSON.stringify(value)).length;
  const base = size({ folder_id: folderId, dirs: [], files: [] });
  const chunks: Array<{ dirs: string[]; files: Array<{ dir: string; name: string }> }> = [];
  let chunk = { dirs: [] as string[], files: [] as Array<{ dir: string; name: string }> };
  let bytes = base;
  const add = (kind: "dirs" | "files", value: string | { dir: string; name: string }) => {
    const cost = size(value) + 1;
    const count = chunk.dirs.length + chunk.files.length;
    if (count > 0 && (count >= batchMax || bytes + cost > CHECK_BODY_MAX)) {
      chunks.push(chunk);
      chunk = { dirs: [], files: [] };
      bytes = base;
    }
    if (kind === "dirs") chunk.dirs.push(value as string);
    else chunk.files.push(value as { dir: string; name: string });
    bytes += cost;
  };
  for (const dir of dirs) add("dirs", dir);
  for (const file of files) add("files", file);
  if (chunk.dirs.length + chunk.files.length > 0) chunks.push(chunk);
  const plan: CheckPlan = { dirs: [], files: [], new_entries: 0, project_entries: 0 };
  for (const [index, part] of chunks.entries()) {
    const answer = await api.files.check(projectId, { folderId, ...part });
    plan.dirs.push(...answer.dirs);
    plan.files.push(...answer.files);
    plan.new_entries += answer.new_entries;
    if (index === 0) plan.project_entries = answer.project_entries;
  }
  return plan;
}

function capRefusal(storage: Storage, plan: CheckPlan): string | null {
  const inProject = plan.project_entries + plan.new_entries;
  if (inProject > storage.project_entries_max) {
    return (
      `This would make ${inProject.toLocaleString("en-US")} items; a project holds at most ` +
      `${storage.project_entries_max.toLocaleString("en-US")}.`
    );
  }
  const forPerson = storage.person_entries + plan.new_entries;
  if (forPerson > storage.person_entries_max) {
    return (
      `This would make ${forPerson.toLocaleString("en-US")} items across your projects; ` +
      `you can have at most ${storage.person_entries_max.toLocaleString("en-US")}.`
    );
  }
  return null;
}

function addItem(item: Omit<UploadItem, "key" | "loaded">): UploadItem {
  items.push({ ...item, key: newKey("u"), loaded: 0 });
  return items[items.length - 1];
}

/* Plans `source` into the folder `target` and queues what it can. Throws
 * nothing: a refusal lands on the batch (or on `dirItem`, a dropped folder
 * being kept alongside a file of its name). Cancel all, or the × on
 * `dirItem`, stops it at the next step: nothing more is made or queued. */
async function planInto(
  batch: UploadBatch,
  target: { id: string | null; label: string },
  source: Source,
  dirItem: UploadItem | null = null,
): Promise<void> {
  const stopped = () => batch.cancelled || dirItem?.state === "cancelled";
  const refuse = (message: string) => {
    if (dirItem === null) batch.notice = message;
    else Object.assign(dirItem, { state: "failed", error: message, retryable: false });
  };
  let storage: Storage;
  try {
    storage = await api.storage();
  } catch (cause) {
    refuse(describeApiError(cause, "Could not start the upload"));
    return;
  }
  if (stopped()) return;
  if (storage.low_disk) {
    refuse("The server is low on disk space, so uploads are paused. Ask your admin.");
    return;
  }
  /* Refused one by one before files/check, which would refuse them all. */
  const unstorable: Refusal[] = [];
  const keep = (path: string): boolean => {
    if (storable(path)) return true;
    const reason = storable(parentOf(path)) ? reasonText("bad_character") : BLOCKED_REASON;
    unstorable.push({ path: joinLabel(target.label, path), reason });
    return false;
  };
  const dirs = source.dirs.filter(keep);
  const files = source.files.filter((entry) => keep(entry.path));
  const oversized = files.filter((entry) => entry.file.size > storage.file_max_bytes);
  const sendable = files.filter((entry) => entry.file.size <= storage.file_max_bytes);
  let plan: CheckPlan;
  try {
    plan = await checkAll(
      batch.projectId,
      target.id,
      dirs,
      sendable.map((entry) => ({ dir: entry.dir, name: baseOf(entry.path) })),
      Math.max(1, storage.batch_max),
    );
  } catch (cause) {
    refuse(describeApiError(cause, "Could not check the names"));
    return;
  }
  if (stopped()) return;
  const refusal = capRefusal(storage, plan);
  if (refusal !== null) {
    refuse(refusal);
    return;
  }
  const incoming = sendable.reduce(
    (sum, entry, index) => sum + (plan.files[index]?.state === "new" ? entry.file.size : 0),
    0,
  );
  const left = Math.max(0, storage.quota_bytes - storage.used_bytes);
  if (incoming > left) {
    batch.warning =
      `These files add ${formatSize(incoming)} and ${formatSize(left)} of your space is left, ` +
      "so some may be refused.";
  }
  batch.refused.push(
    ...(source.refused ?? []).map((refusal) => ({ ...refusal, path: joinLabel(target.label, refusal.path) })),
    ...unstorable,
  );
  for (const entry of oversized) {
    addItem({
      projectId: batch.projectId,
      batchId: batch.id,
      kind: "file",
      folderId: null,
      folderLabel: joinLabel(target.label, entry.dir),
      name: baseOf(entry.path),
      file: entry.file,
      size: entry.file.size,
      state: "failed",
      onConflict: "ask",
      error: `Over the ${formatSize(storage.file_max_bytes)} limit`,
      retryable: false,
    });
  }
  await applyPlan(batch, stopped, target, dirs, sendable, plan.dirs, plan.files);
}

async function applyPlan(
  batch: UploadBatch,
  stopped: () => boolean,
  target: { id: string | null; label: string },
  dirs: string[],
  files: WalkedFile[],
  dirPlans: DirPlan[],
  filePlans: FilePlan[],
): Promise<void> {
  /* Every folder of the drop ends up here (its id), in `conflicted`, or
   * in neither (it can't be created, nor anything inside it). */
  const folderIds = new Map<string, string | null>([["", target.id]]);
  const conflicted: string[] = [];
  const conflictOf = (path: string) => conflicted.find((dir) => within(path, dir)) ?? null;
  const labelOf = (path: string) => joinLabel(target.label, path);
  const order = dirs
    .map((dir, index) => ({ dir, index }))
    .sort((a, b) => a.dir.split("/").length - b.dir.split("/").length);
  for (const { dir, index } of order) {
    if (stopped()) return;
    const plan = dirPlans[index] ?? { state: "invalid" };
    if (conflictOf(dir) !== null || !folderIds.has(parentOf(dir))) continue;
    if (plan.state === "exists" && plan.existing !== undefined) {
      folderIds.set(dir, plan.existing.id);
    } else if (plan.state === "new") {
      try {
        const folder = await api.files.mkdir(
          batch.projectId,
          folderIds.get(parentOf(dir)) ?? null,
          baseOf(dir),
          "merge",
        );
        folderIds.set(dir, folder.id);
        batch.foldersCreated += 1;
        if (!dir.includes("/")) batch.topFolders.push(folder.name);
        filesChanged(batch.projectId);
      } catch (cause) {
        batch.refused.push({
          path: labelOf(dir),
          reason: describeApiError(cause, "The folder couldn't be created"),
        });
      }
    } else if (plan.state === "conflict") {
      conflicted.push(dir);
      addItem({
        projectId: batch.projectId,
        batchId: batch.id,
        kind: "dir",
        folderId: folderIds.get(parentOf(dir)) ?? null,
        folderLabel: labelOf(parentOf(dir)),
        name: baseOf(dir),
        file: null,
        size: 0,
        state: "conflict",
        onConflict: "ask",
        existing: plan.existing,
        conflictKind: "dir",
        subtree: {
          dirs: dirs.filter((path) => path !== dir && within(path, dir)).map((path) => path.slice(dir.length + 1)),
          files: files
            .filter((entry) => within(entry.dir, dir))
            .map((entry) => ({
              ...entry,
              path: entry.path.slice(dir.length + 1),
              dir: entry.dir === dir ? "" : entry.dir.slice(dir.length + 1),
            })),
        },
      });
    } else {
      batch.refused.push({
        path: labelOf(dir),
        reason: plan.state === "blocked" ? BLOCKED_REASON : reasonText(plan.reason),
      });
    }
  }
  for (const [index, entry] of files.entries()) {
    if (stopped()) return;
    const plan = filePlans[index] ?? { state: "invalid" };
    if (conflictOf(entry.dir) !== null) continue;
    const common = {
      projectId: batch.projectId,
      batchId: batch.id,
      kind: "file" as const,
      folderId: folderIds.get(entry.dir) ?? null,
      folderLabel: labelOf(entry.dir),
      name: baseOf(entry.path),
      file: entry.file,
      size: entry.file.size,
      onConflict: "ask" as const,
    };
    if ((plan.state === "new" || plan.state === "conflict") && !folderIds.has(entry.dir)) {
      batch.refused.push({ path: labelOf(entry.path), reason: "Its folder couldn't be created" });
    } else if (plan.state === "new") {
      addItem({ ...common, state: "queued" });
    } else if (plan.state === "conflict") {
      const item = addItem({
        ...common,
        state: "conflict",
        existing: plan.existing,
        conflictKind: plan.existing?.kind === "folder" ? "folder" : "file",
      });
      followStanding(item);
    } else {
      batch.refused.push({
        path: labelOf(entry.path),
        reason: plan.state === "blocked" ? BLOCKED_REASON : reasonText(plan.reason),
      });
    }
  }
  for (const item of items) {
    if (item.batchId === batch.id && item.kind === "dir" && item.state === "conflict") {
      followStanding(item);
    }
  }
}

/* Starts a batch: one drop or one picker selection into one folder.
 * `onStart` gets the batch before planning begins. */
export async function enqueueBatch(input: {
  projectId: string;
  folderId: string | null;
  folderLabel: string;
  source: Source;
  first?: boolean;
  onStart?: (batch: UploadBatch) => void;
}): Promise<UploadBatch> {
  batches.push({
    id: newKey("b"),
    projectId: input.projectId,
    targetLabel: input.folderLabel,
    planning: true,
    cancelled: false,
    applyAll: null,
    refused: [],
    notice: null,
    warning: null,
    foldersCreated: 0,
    topFolders: [],
    first: input.first === true,
  });
  const batch = batches[batches.length - 1];
  touch();
  input.onStart?.(batch);
  try {
    await planInto(batch, { id: input.folderId, label: input.folderLabel }, input.source);
  } finally {
    batch.planning = false;
    const files = itemsOf(batch.id).length;
    if (batch.notice === null && files === 0 && batch.foldersCreated > 0) {
      const count = batch.foldersCreated;
      batch.notice =
        batch.topFolders.length === 1
          ? `Created folder “${batch.topFolders[0]}”${count > 1 ? ` (${count} folders)` : ""}`
          : `Created ${count} folders`;
    }
    touch();
    void pump();
  }
  return batch;
}

/* ---- conflicts ------------------------------------------------------------ */

function allowed(item: UploadItem, choice: ConflictChoice): boolean {
  return choice !== "replace" || item.conflictKind === "file";
}

function followStanding(item: UploadItem): void {
  const standing = batches.find((batch) => batch.id === item.batchId)?.applyAll ?? null;
  if (standing !== null && allowed(item, standing)) choose(item, standing);
}

function choose(item: UploadItem, choice: ConflictChoice): void {
  if (choice === "skip") {
    item.state = "skipped";
    return;
  }
  if (item.kind === "dir") {
    void keepFolder(item);
    return;
  }
  item.onConflict = choice;
  item.state = "queued";
}

/* A dropped folder kept alongside the file that has its name: created as
 * "docs (2)", and its contents planned into it afresh. */
async function keepFolder(item: UploadItem): Promise<void> {
  const batch = batches.find((row) => row.id === item.batchId);
  if (batch === undefined) return;
  item.state = "uploading";
  touch();
  try {
    const folder = await api.files.mkdir(item.projectId, item.folderId, item.name, "keep_both");
    batch.foldersCreated += 1;
    filesChanged(item.projectId);
    if (item.state === "uploading") {
      const label = joinLabel(item.folderLabel, folder.name);
      await planInto(batch, { id: folder.id, label }, item.subtree ?? { dirs: [], files: [] }, item);
    }
    if (item.state === "uploading") Object.assign(item, { state: "done", outcome: "kept_both" });
  } catch (cause) {
    if (item.state === "uploading") Object.assign(item, failure(cause, false));
  }
  touch();
  void pump();
}

/* Replace is only for a file over a file; with apply to all it covers only
 * those, and the other conflicts stay for their own choice. */
export function resolve(key: string, choice: ConflictChoice, applyToAll = false): void {
  const item = items.find((row) => row.key === key);
  if (item === undefined || item.state !== "conflict" || !allowed(item, choice)) return;
  const batch = batches.find((row) => row.id === item.batchId);
  choose(item, choice);
  if (applyToAll && batch !== undefined) {
    batch.applyAll = choice;
    for (const other of items) {
      if (other.batchId === batch.id && other.state === "conflict" && allowed(other, choice)) {
        choose(other, choice);
      }
    }
  }
  touch();
  void pump();
}

/* ---- sending ---------------------------------------------------------------- */

let running = false;
let current: { key: string; abort: () => void } | null = null;
let wake: (() => void) | null = null;

function sleep(ms: number): Promise<void> {
  return new Promise((done) => {
    const timer = setTimeout(finish, ms);
    function finish() {
      clearTimeout(timer);
      wake = null;
      done();
    }
    wake = finish;
  });
}

function queued(item: UploadItem): boolean {
  return item.kind === "file" && item.state === "queued";
}

function inFirstBatch(item: UploadItem): boolean {
  return batches.some((batch) => batch.id === item.batchId && batch.first);
}

async function pump(): Promise<void> {
  if (running) return;
  running = true;
  try {
    for (;;) {
      const next = items.find((item) => queued(item) && inFirstBatch(item)) ?? items.find(queued);
      if (next === undefined) break;
      await send(next);
    }
  } finally {
    running = false;
  }
}

/* Its target folder was moved into another by a merge, or deleted: a
 * retry would go nowhere. */
const FOLDER_GONE = "The folder it was going into no longer exists.";

function failure(cause: unknown, retryable: boolean): Pick<UploadItem, "state" | "error" | "retryable"> {
  if (cause instanceof ApiError && cause.status === 404 && cause.detail === "folder not found") {
    return { state: "failed", error: FOLDER_GONE, retryable: false };
  }
  return { state: "failed", error: describeUploadError(cause), retryable };
}

function conflictEntry(cause: unknown): Entry | null {
  if (!(cause instanceof ApiError) || cause.status !== 409) return null;
  const detail = cause.detail as { error?: unknown; existing?: Entry } | null;
  if (detail === null || typeof detail !== "object") return null;
  if (detail.error !== "name_conflict" && detail.error !== "kind_conflict") return null;
  return detail.existing ?? null;
}

async function send(item: UploadItem): Promise<void> {
  Object.assign(item, { state: "uploading", loaded: 0, error: undefined, abandoned: undefined });
  touch();
  for (;;) {
    const upload = uploadProjectFile({
      projectId: item.projectId,
      folderId: item.folderId,
      file: item.file!,
      name: item.name,
      onConflict: item.onConflict,
      onProgress: (loaded) => {
        if (item.state === "uploading") item.loaded = loaded;
      },
      onSent: () => {
        if (item.state === "uploading") Object.assign(item, { state: "finishing", loaded: item.size });
      },
    });
    current = { key: item.key, abort: upload.abort };
    try {
      const outcome = await upload.promise;
      Object.assign(item, { state: "done", outcome: outcome.outcome, entry: outcome.entry, loaded: item.size });
      filesChanged(item.projectId);
    } catch (cause) {
      if (item.state === "cancelled") break;
      /* Aborted, or abandoned while finishing: never sent again, waited on or asked about. */
      if (item.abandoned || (cause instanceof DOMException && cause.name === "AbortError")) {
        item.state = "cancelled";
        break;
      }
      if (cause instanceof ApiError && cause.status === 404 && cause.detail === "project not found") {
        /* Deleted elsewhere: nothing more of it can land, and nobody can
         * answer its conflicts, which would hold the unload guard. */
        item.state = "cancelled";
        cancelProject(item.projectId);
        break;
      }
      const existing = conflictEntry(cause);
      if (cause instanceof ApiError && cause.status === 409) {
        Object.assign(item, {
          state: "conflict",
          loaded: 0,
          existing: existing ?? undefined,
          conflictKind: existing?.kind === "folder" ? "folder" : "file",
        });
        followStanding(item);
        break;
      }
      if (cause instanceof ApiError && cause.status === 429) {
        Object.assign(item, { state: "waiting", loaded: 0 });
        current = { key: item.key, abort: () => wake?.() };
        touch();
        await sleep((cause.retryAfter ?? DEFAULT_RETRY_S) * 1000);
        if (item.state !== "waiting") break;
        item.state = "uploading";
        touch();
        continue;
      }
      Object.assign(item, failure(cause, true));
    }
    break;
  }
  current = null;
  touch();
}

/* ---- the user's other controls --------------------------------------------- */

/* A finishing upload is left to its answer (its row offers no ×): the
 * server has every byte, and an abort would not stop it storing them.
 * Stored, it is done; any other answer ends it cancelled. */
function stop(item: UploadItem): void {
  if (!PENDING.has(item.state)) return;
  if (item.state === "finishing") {
    item.abandoned = true;
    return;
  }
  item.state = "cancelled";
  if (current?.key === item.key) current.abort();
}

export function cancel(key: string): void {
  const item = items.find((row) => row.key === key);
  if (item === undefined) return;
  stop(item);
  touch();
}

export function cancelBatch(batchId: string): void {
  const batch = batches.find((row) => row.id === batchId);
  if (batch !== undefined) batch.cancelled = true;
  for (const item of items) if (item.batchId === batchId) stop(item);
  touch();
}

/* Everything of the project's still to go, before the project is deleted. */
export function cancelProject(projectId: string): void {
  for (const batch of batches) if (batch.projectId === projectId) batch.cancelled = true;
  for (const item of items) if (item.projectId === projectId) stop(item);
  touch();
}

/* How many uploads each project's last lock dropped; gone once it is open. */
export const droppedAtLock = $state<Record<string, number>>({});

/* The project locked: what was still to go is dropped, files, names and
 * all. One whose bytes the server has is left to its answer. */
export function dropAtLock(projectId: string): void {
  const dropped = items.filter(
    (item) => item.projectId === projectId && PENDING.has(item.state) && item.state !== "finishing",
  ).length;
  cancelProject(projectId);
  for (let i = items.length - 1; i >= 0; i--) {
    if (items[i].projectId === projectId && items[i].state !== "finishing") items.splice(i, 1);
  }
  for (let i = batches.length - 1; i >= 0; i--) {
    if (batches[i].projectId === projectId && itemsOf(batches[i].id).length === 0) batches.splice(i, 1);
  }
  if (dropped > 0) droppedAtLock[projectId] = (droppedAtLock[projectId] ?? 0) + dropped;
  touch();
}

export function retry(key: string): void {
  const item = items.find((row) => row.key === key);
  if (item === undefined || item.kind !== "file") return;
  if (item.state === "cancelled" || (item.state === "failed" && item.retryable !== false)) {
    Object.assign(item, { state: "queued", loaded: 0, error: undefined });
    touch();
    void pump();
  }
}

/* A finished batch leaves the queue. */
export function dismiss(batchId: string): void {
  const batch = batches.find((row) => row.id === batchId);
  if (batch === undefined || batchBusy(batch)) return;
  for (let i = items.length - 1; i >= 0; i--) if (items[i].batchId === batchId) items.splice(i, 1);
  batches.splice(
    batches.findIndex((row) => row.id === batchId),
    1,
  );
  touch();
}
