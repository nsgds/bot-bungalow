/* What a drop or a picker becomes before the upload queue sees it: folders
 * parents first (empty ones kept), files with their folder, system files
 * left out of folder walks only, the depth and entry caps, what can't be
 * read refused on its own, and the drop fallback that tells a disguised
 * folder from a real empty file. */
import { beforeAll, describe, expect, it } from "vitest";
import {
  collectDrop,
  dropFallback,
  FOLDER_DROP_REASON,
  picked,
  SYSTEM_FILE_REASON,
  TOO_DEEP_REASON,
  UNREADABLE_REASON,
  walk,
} from "./folderWalk";

interface FakeDir {
  name: string;
  children: Array<FakeDir | string>;
}

let readCalls = 0;

/* jsdom's Blob has no arrayBuffer(); browsers' does. */
beforeAll(() => {
  if (typeof Blob.prototype.arrayBuffer === "function") return;
  Blob.prototype.arrayBuffer = function (this: Blob) {
    return new Promise<ArrayBuffer>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result as ArrayBuffer);
      reader.onerror = () => reject(reader.error);
      reader.readAsArrayBuffer(this);
    });
  };
});

/* A directory entry whose reader answers in batches of `batch`, then an
 * empty batch, as Chromium's does. */
function entry(node: FakeDir | string, batch = 100): FileSystemEntry {
  if (typeof node === "string") {
    return {
      name: node,
      isFile: true,
      isDirectory: false,
      file: (done: (file: File) => void) => done(new File([node], node)),
    } as unknown as FileSystemEntry;
  }
  return {
    name: node.name,
    isFile: false,
    isDirectory: true,
    createReader: () => {
      let at = 0;
      return {
        readEntries: (done: (entries: FileSystemEntry[]) => void) => {
          readCalls += 1;
          const slice = node.children.slice(at, at + batch).map((child) => entry(child, batch));
          at += batch;
          setTimeout(() => done(slice), 0);
        },
      };
    },
  } as unknown as FileSystemEntry;
}

function nested(depth: number): FakeDir {
  let node: FakeDir = { name: `d${depth}`, children: ["leaf.txt"] };
  for (let i = depth - 1; i >= 1; i--) node = { name: `d${i}`, children: [node] };
  return node;
}

describe("walk", () => {
  it("lists folders parents first, keeps empty ones, and files with their folder", async () => {
    const tree: FakeDir = {
      name: "docs",
      children: ["a.md", { name: "empty", children: [] }, { name: "sub", children: ["b.md"] }],
    };
    const result = await walk([entry(tree), entry("loose.txt")]);
    expect(result.dirs).toEqual(["docs", "docs/empty", "docs/sub"]);
    expect(result.files.map((file) => [file.path, file.dir, file.file.name])).toEqual([
      ["docs/a.md", "docs", "a.md"],
      ["docs/sub/b.md", "docs/sub", "b.md"],
      ["loose.txt", "", "loose.txt"],
    ]);
    expect(result.refused).toEqual([]);
    expect(result.truncated).toBe(false);
  });

  it("reads a folder in batches until an empty one", async () => {
    readCalls = 0;
    const names = Array.from({ length: 250 }, (_, i) => `f${i}.txt`);
    const result = await walk([entry({ name: "big", children: names }, 100)]);
    expect(result.files).toHaveLength(250);
    expect(readCalls).toBe(4); /* 100, 100, 50, then the empty batch */
  });

  it("refuses a folder past the depth cap, without walking into it", async () => {
    const result = await walk([entry(nested(3))], { maxDepth: 2 });
    expect(result.dirs).toEqual(["d1", "d1/d2"]);
    expect(result.files).toEqual([]);
    expect(result.refused).toEqual([{ path: "d1/d2/d3", reason: TOO_DEEP_REASON }]);
    const control = await walk([entry(nested(3))], { maxDepth: 3 });
    expect(control.files.map((file) => file.path)).toEqual(["d1/d2/d3/leaf.txt"]);
  });

  it("stops at the entry cap and says so", async () => {
    const names = Array.from({ length: 10 }, (_, i) => `f${i}.txt`);
    const result = await walk([entry({ name: "big", children: names })], { maxEntries: 5 });
    expect(result.truncated).toBe(true);
    expect(result.dirs.length + result.files.length).toBe(5);
    const control = await walk([entry({ name: "big", children: names })], { maxEntries: 11 });
    expect(control.truncated).toBe(false);
  });

  it("leaves system files out of folders, whatever their case, but not a loose one", async () => {
    const tree: FakeDir = { name: "docs", children: [".DS_Store", "THUMBS.DB", "Desktop.ini", "a.md"] };
    const result = await walk([entry(tree), entry(".DS_Store")]);
    expect(result.files.map((file) => file.path)).toEqual(["docs/a.md", ".DS_Store"]);
    expect(result.refused).toEqual([
      { path: "docs/.DS_Store", reason: SYSTEM_FILE_REASON },
      { path: "docs/THUMBS.DB", reason: SYSTEM_FILE_REASON },
      { path: "docs/Desktop.ini", reason: SYSTEM_FILE_REASON },
    ]);
  });

  it("refuses a folder or file it can't read on its own, and walks the rest", async () => {
    const unreadable = (name: string, afterBatches = 0): FileSystemEntry => {
      let reads = 0;
      return {
        name,
        isFile: false,
        isDirectory: true,
        createReader: () => ({
          readEntries: (done: (entries: FileSystemEntry[]) => void, fail: (error: DOMException) => void) => {
            if (reads++ < afterBatches) setTimeout(() => done([entry("early.txt")]), 0);
            else setTimeout(() => fail(new DOMException("denied", "NotReadableError")), 0);
          },
        }),
      } as unknown as FileSystemEntry;
    };
    const gone = {
      name: "gone.txt",
      isFile: true,
      isDirectory: false,
      file: (_done: (file: File) => void, fail: (error: DOMException) => void) =>
        fail(new DOMException("gone", "NotFoundError")),
    } as unknown as FileSystemEntry;
    const tree = entry({ name: "docs", children: ["a.md"] });
    const result = await walk([entry("ok.md"), unreadable("secret"), gone, unreadable("half", 1), tree]);
    expect(result.files.map((file) => file.path)).toEqual(["ok.md", "half/early.txt", "docs/a.md"]);
    /* A folder unread from the start isn't made; one read in part keeps what was read. */
    expect(result.dirs).toEqual(["half", "docs"]);
    expect(result.refused).toEqual([
      { path: "secret", reason: UNREADABLE_REASON },
      { path: "gone.txt", reason: UNREADABLE_REASON },
      { path: "half", reason: UNREADABLE_REASON },
    ]);
  });
});

describe("collectDrop", () => {
  it("takes every entry at once; without entries it hands over the plain files", () => {
    const one = entry("a.txt");
    const two = entry({ name: "docs", children: [] });
    const withEntries = collectDrop({
      items: [
        { kind: "file", webkitGetAsEntry: () => one },
        { kind: "string", webkitGetAsEntry: () => null },
        { kind: "file", webkitGetAsEntry: () => two },
      ],
      files: [new File(["x"], "ignored")],
    } as unknown as DataTransfer);
    expect(withEntries.entries).toEqual([one, two]);
    expect(withEntries.files).toEqual([]);
    const file = new File(["x"], "plain.txt");
    const without = collectDrop({
      items: [{ kind: "file", webkitGetAsEntry: () => null }],
      files: [file],
    } as unknown as DataTransfer);
    expect(without).toEqual({ entries: [], files: [file] });
  });
});

describe("dropFallback", () => {
  it("moves a folder (its read fails) to refused and keeps a real zero-byte file", async () => {
    const empty = new File([], "empty.txt");
    const real = new File(["hi"], "hi.txt");
    const folder = new File([], "docs");
    Object.defineProperty(folder, "slice", {
      value: () => ({ arrayBuffer: () => Promise.reject(new DOMException("nope", "NotFoundError")) }),
    });
    const result = await dropFallback([empty, folder, real]);
    expect(result.files.map((file) => [file.path, file.dir])).toEqual([
      ["empty.txt", ""],
      ["hi.txt", ""],
    ]);
    expect(result.refused).toEqual([{ path: "docs", reason: FOLDER_DROP_REASON }]);
  });
});

describe("picked", () => {
  function withPath(name: string, path: string): File {
    const file = new File(["x"], name);
    Object.defineProperty(file, "webkitRelativePath", { value: path });
    return file;
  }

  it("derives a folder picker's folders from the relative paths, parents first", () => {
    const result = picked(
      [
        withPath("a.md", "docs/sub/a.md"),
        withPath("b.md", "docs/b.md"),
        withPath("c.md", "docs/other/c.md"),
        withPath(".DS_Store", "docs/.DS_Store"),
      ],
      true,
    );
    expect(result.dirs).toEqual(["docs", "docs/sub", "docs/other"]);
    expect(result.files.map((file) => [file.path, file.dir])).toEqual([
      ["docs/sub/a.md", "docs/sub"],
      ["docs/b.md", "docs"],
      ["docs/other/c.md", "docs/other"],
    ]);
    expect(result.refused).toEqual([{ path: "docs/.DS_Store", reason: SYSTEM_FILE_REASON }]);
  });

  it("an explicit pick uploads a system file, and ignores any relative path", () => {
    const result = picked([withPath(".DS_Store", "x/.DS_Store"), new File(["x"], "a.md")], false);
    expect(result.dirs).toEqual([]);
    expect(result.files.map((file) => [file.path, file.dir])).toEqual([
      [".DS_Store", ""],
      ["a.md", ""],
    ]);
    expect(result.refused).toEqual([]);
  });
});
