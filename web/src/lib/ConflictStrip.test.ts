/* The name-clash strip both hosts share (the Files page's queue, pinned
 * through the real store in UploadQueue.test.ts, and the composer, in
 * Composer.test.ts): the question in the breadcrumb's words, Replace only
 * for a file over a file, "Do the same for the other N" with the caveat
 * when Replace covers only some, a host's own line, and the choice handed
 * back with the item it answers. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
// @ts-expect-error -- svelte/internal/client is untyped
import { proxy } from "svelte/internal/client";
import type { Entry } from "./api";
import ConflictStrip from "./ConflictStrip.svelte";
import type { ConflictKind, UploadItem } from "./uploads.svelte";

let component: Record<string, unknown> | null = null;

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

function existing(name: string, kind: "file" | "folder"): Entry {
  return kind === "file"
    ? ({ id: `e-${name}`, kind, name, parent_id: null, created_at: "", updated_at: new Date().toISOString(), size: 2150, version_count: 1, latest: {} } as unknown as Entry)
    : ({ id: `e-${name}`, kind, name, parent_id: null, created_at: "", updated_at: "", child_count: 0 } as Entry);
}

function clash(name: string, conflictKind: ConflictKind, folderLabel = "All files › Uploads"): UploadItem {
  return {
    key: `u-${name}`,
    projectId: "p1",
    batchId: "b1",
    kind: conflictKind === "dir" ? "dir" : "file",
    folderId: null,
    folderLabel,
    name,
    file: null,
    size: 4,
    state: "conflict",
    loaded: 0,
    onConflict: "ask",
    existing: existing(name, conflictKind === "folder" ? "folder" : "file"),
    conflictKind,
  };
}

function mountStrip(props: Record<string, unknown>) {
  const bound = proxy({ onchoose: vi.fn(), ...props });
  component = mount(ConflictStrip, { target: document.body, props: bound });
  flushSync();
  return bound as { onchoose: ReturnType<typeof vi.fn>; doSame?: boolean };
}

function buttons(): string[] {
  return [...document.querySelectorAll(".strip button")].map((button) => button.textContent?.trim() ?? "");
}

describe("ConflictStrip", () => {
  it("asks about the first clash, labelled by its sentence; Replace for a file over a file", () => {
    const first = clash("notes.md", "file");
    const props = mountStrip({ conflicts: [first] });
    const strip = document.querySelector(".strip")!;
    expect(strip.getAttribute("role")).toBe("group");
    const question = strip.querySelector("p")!;
    expect(strip.getAttribute("aria-labelledby")).toBe(question.id);
    expect(question.getAttribute("tabindex")).toBe("-1");
    expect(question.textContent).toMatch(/^“notes\.md” already exists in All files › Uploads \(2\.1 KB, /);
    expect(buttons()).toEqual(["Replace", "Keep both", "Skip"]);
    expect(strip.querySelector("label")).toBeNull();
    (strip.querySelectorAll("button")[1] as HTMLButtonElement).click();
    expect(props.onchoose).toHaveBeenCalledWith(first, "keep_both");
  });

  it("a folder of that name, or a file where a dropped folder goes: Keep both and Skip only", () => {
    mountStrip({ conflicts: [clash("notes.md", "folder")] });
    expect(document.querySelector(".strip p")?.textContent).toBe(
      "A folder named “notes.md” already exists in All files › Uploads.",
    );
    expect(buttons()).toEqual(["Keep both", "Skip"]);
    unmount(component!);
    component = null;
    mountStrip({ conflicts: [clash("Uploads", "dir", "All files")] });
    expect(document.querySelector(".strip p")?.textContent).toBe("A file named “Uploads” already exists in All files.");
    expect(buttons()).toEqual(["Keep both", "Skip"]);
  });

  it("with more waiting: the box, bound, and the caveat when Replace covers only some", () => {
    const props = mountStrip({
      conflicts: [clash("a.md", "file"), clash("b.md", "file"), clash("notes", "folder")],
      doSame: undefined,
    });
    expect(document.querySelector(".strip label")?.textContent?.trim()).toBe("Do the same for the other 2");
    expect(document.querySelector(".strip .hint")?.textContent).toBe(
      "Replace applies only to the 1 file that matches a file; Keep both and Skip apply to all 2.",
    );
    document.querySelector<HTMLInputElement>(".strip input[type=checkbox]")!.click();
    flushSync();
    expect(props.doSame).toBe(true);
  });

  it("a host's own line under the choices, and the host's class", () => {
    mountStrip({
      conflicts: [clash("notes.md", "file")],
      hint: "Skip attaches nothing.",
      class: "attach-strip",
    });
    expect(document.querySelector(".strip.attach-strip .hint.host")?.textContent).toBe("Skip attaches nothing.");
  });
});
