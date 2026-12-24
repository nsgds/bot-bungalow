/* What a drop or a picker hands the upload queue: the folders (relative
 * paths from the drop target, parents first, empty ones kept), the files
 * with the folder each goes into, and what was left out and why. No
 * requests here; the queue checks names against the store. */

export interface WalkedFile {
  /* "docs/sub/a.md"; a loose file is just its name. */
  path: string;
  /* The folder it goes into, relative to the drop target ("" = the target). */
  dir: string;
  file: File;
}

export interface Refusal {
  path: string;
  reason: string;
}

export interface WalkResult {
  dirs: string[];
  files: WalkedFile[];
  refused: Refusal[];
  /* The walk stopped at `maxEntries`: the batch is refused whole. */
  truncated: boolean;
}

/* Skipped in folder walks only: picked or dropped on its own, it uploads. */
const SYSTEM_FILES = new Set([".ds_store", "thumbs.db", "desktop.ini"]);
export const SYSTEM_FILE_REASON = "System file, not uploaded";
export const FOLDER_DROP_REASON =
  "Folders can't be dropped here in this browser. Use Upload folder.";
export const TOO_DEEP_REASON = "Folders nested too deeply";
export const UNREADABLE_REASON = "Couldn't be read";

export function isSystemFile(name: string): boolean {
  return SYSTEM_FILES.has(name.toLowerCase());
}

export interface Drop {
  /* The drop's entries, when the browser offers them. */
  entries: FileSystemEntry[];
  /* Otherwise its plain files, which may include folders in disguise. */
  files: File[];
}

/* Synchronous on purpose: a drop's items are invalidated once its handler
 * returns, so every entry is taken before the first await. */
export function collectDrop(transfer: DataTransfer): Drop {
  const entries: FileSystemEntry[] = [];
  for (const item of Array.from(transfer.items ?? [])) {
    if (item.kind !== "file") continue;
    const entry = item.webkitGetAsEntry?.() ?? null;
    if (entry !== null) entries.push(entry);
  }
  return { entries, files: entries.length > 0 ? [] : Array.from(transfer.files ?? []) };
}

function readBatch(reader: FileSystemDirectoryReader): Promise<FileSystemEntry[]> {
  return new Promise((resolve, reject) => reader.readEntries(resolve, reject));
}

function fileOf(entry: FileSystemFileEntry): Promise<File> {
  return new Promise((resolve, reject) => entry.file(resolve, reject));
}

function join(dir: string, name: string): string {
  return dir === "" ? name : `${dir}/${name}`;
}

/* Walks dropped entries depth first, so a folder precedes its contents.
 * readEntries answers in batches (Chromium: 100 at a time) until an empty
 * one. A folder deeper than `maxDepth` is refused with what is inside it.
 * A folder or file the browser can't read is refused on its own (a folder
 * read before it failed keeps what was read); the rest of the drop goes on. */
export async function walk(
  entries: FileSystemEntry[],
  options: { maxDepth?: number; maxEntries?: number } = {},
): Promise<WalkResult> {
  const maxDepth = options.maxDepth ?? 16;
  const maxEntries = options.maxEntries ?? Infinity;
  const result: WalkResult = { dirs: [], files: [], refused: [], truncated: false };
  const full = () => result.dirs.length + result.files.length >= maxEntries;

  async function visit(entry: FileSystemEntry, dir: string, depth: number): Promise<void> {
    if (result.truncated) return;
    const path = join(dir, entry.name);
    if (entry.isDirectory) {
      if (depth > maxDepth) {
        result.refused.push({ path, reason: TOO_DEEP_REASON });
        return;
      }
      if (full()) {
        result.truncated = true;
        return;
      }
      result.dirs.push(path);
      let read = false;
      try {
        const reader = (entry as FileSystemDirectoryEntry).createReader();
        for (;;) {
          const batch = await readBatch(reader);
          read = true;
          if (batch.length === 0) break;
          for (const child of batch) await visit(child, path, depth + 1);
          if (result.truncated) return;
        }
      } catch {
        if (!read) result.dirs.splice(result.dirs.indexOf(path), 1);
        result.refused.push({ path, reason: UNREADABLE_REASON });
      }
      return;
    }
    if (dir !== "" && isSystemFile(entry.name)) {
      result.refused.push({ path, reason: SYSTEM_FILE_REASON });
      return;
    }
    if (full()) {
      result.truncated = true;
      return;
    }
    try {
      result.files.push({ path, dir, file: await fileOf(entry as FileSystemFileEntry) });
    } catch {
      result.refused.push({ path, reason: UNREADABLE_REASON });
    }
  }

  for (const entry of entries) await visit(entry, "", 1);
  return result;
}

/* A drop without entries: a dropped folder arrives as a File whose read
 * fails, so each is probed with a one-byte read. An empty file reads fine. */
export async function dropFallback(files: File[]): Promise<WalkResult> {
  const result: WalkResult = { dirs: [], files: [], refused: [], truncated: false };
  for (const file of files) {
    try {
      await file.slice(0, 1).arrayBuffer();
      result.files.push({ path: file.name, dir: "", file });
    } catch {
      result.refused.push({ path: file.name, reason: FOLDER_DROP_REASON });
    }
  }
  return result;
}

/* Files from a picker. From a folder picker each carries its
 * webkitRelativePath, which names every folder with a file in it; empty
 * folders never arrive that way. */
export function picked(files: File[], folder: boolean): WalkResult {
  const result: WalkResult = { dirs: [], files: [], refused: [], truncated: false };
  const seen = new Set<string>();
  for (const file of files) {
    const path = folder && file.webkitRelativePath ? file.webkitRelativePath : file.name;
    const parts = path.split("/");
    const dir = parts.slice(0, -1).join("/");
    for (let i = 1; i < parts.length; i++) {
      const ancestor = parts.slice(0, i).join("/");
      if (!seen.has(ancestor)) {
        seen.add(ancestor);
        result.dirs.push(ancestor);
      }
    }
    if (folder && isSystemFile(file.name)) {
      result.refused.push({ path, reason: SYSTEM_FILE_REASON });
      continue;
    }
    result.files.push({ path, dir, file });
  }
  return result;
}
