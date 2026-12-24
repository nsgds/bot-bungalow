/* The before/after view against a scripted fetch: both sides from the
 * text route, added and removed lines as <ins>/<del> with hidden labels
 * and both line numbers, unchanged runs folded into disclosures, a new
 * file all added, and every refusal — the earlier version deleted (with an
 * edit's own texts as the fallback), this one deleted, a side that isn't
 * text, a side cut short and past the diff's bounds (both with downloads),
 * no change, line endings only, and a failed load with Try again. Then
 * ChangesDialog loading it as its own chunk. No style attribute; rem. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, unmount } from "svelte";
import ChangesDialog from "./ChangesDialog.svelte";
import DiffView from "./DiffView.svelte";
import source from "./DiffView.svelte?raw";

type Reply = { status?: number; body?: unknown };
let replies: Map<string, Reply> = new Map();
let fetched: string[] = [];
let component: Record<string, unknown> | null = null;
const BASE = "/api/projects/p1/files/f1/versions";

function serve(id: string, text: string, truncated = false): void {
  replies.set(`${BASE}/${id}/text`, { body: { text, truncated, chars_total: text.length } });
}

function refuse(id: string, reply: Reply): void {
  replies.set(`${BASE}/${id}/text`, reply);
}

beforeEach(() => {
  replies = new Map();
  fetched = [];
  document.body.innerHTML = "";
  vi.stubGlobal("fetch", async (path: string) => {
    fetched.push(path);
    const out = replies.get(path) ?? { status: 404, body: { detail: "version not found" } };
    const status = out.status ?? 200;
    return {
      ok: status >= 200 && status < 300,
      status,
      statusText: String(status),
      headers: { get: () => null },
      json: async () => out.body ?? null,
    } as unknown as Response;
  });
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  vi.unstubAllGlobals();
});

async function show(props: {
  fromVersionId: string | null;
  toVersionId: string;
  fallback?: { old: string; new: string } | null;
}): Promise<void> {
  component = mount(DiffView, { target: document.body, props: { projectId: "p1", fileId: "f1", ...props } });
  await vi.waitFor(() => expect(document.querySelector('.diff-view [role="status"]')).toBeNull());
}

const state = () => document.querySelector(".diff-view .state")?.textContent?.trim();
const rows = () =>
  [...document.querySelectorAll(".diff-line")].map((row) => {
    const [old, next] = [...row.querySelectorAll(".no")].map((cell) => cell.textContent);
    const sign = row.querySelector(".sign")?.textContent ?? "";
    const code = row.querySelector(".code")!.cloneNode(true) as HTMLElement;
    code.querySelectorAll(".sr-only").forEach((node) => node.remove());
    return `${old ?? ""}|${next ?? ""}|${sign}|${code.textContent}`;
  });
const lines = (n: number, word = "line") => Array.from({ length: n }, (_, i) => `${word} ${i + 1}\n`).join("");

describe("DiffView", () => {
  it("fetches both sides; an edit shows its lines with context, removed then added, both numbers", async () => {
    serve("v1", lines(12));
    serve("v2", lines(12).replace("line 6\n", "line six\n"));
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(fetched.sort()).toEqual([`${BASE}/v1/text`, `${BASE}/v2/text`]);
    expect(document.querySelector(".diff-summary")?.textContent).toBe("1 line added, 1 removed.");
    expect(rows()).toEqual([
      "3|3||line 3",
      "4|4||line 4",
      "5|5||line 5",
      "6||−|line 6",
      "|6|+|line six",
      "7|7||line 7",
      "8|8||line 8",
      "9|9||line 9",
    ]);
    /* The meaning never rests on the tint: <ins>/<del>, labelled for a screen reader. */
    const del = document.querySelector("del.diff-line.del")!;
    const ins = document.querySelector("ins.diff-line.add")!;
    expect(del.querySelector(".sr-only")?.textContent).toBe("removed: ");
    expect(ins.querySelector(".sr-only")?.textContent).toBe("added: ");
    expect(document.querySelector(".diff")?.getAttribute("aria-label")).toBe("Changes, line by line");
  });

  it("unchanged runs away from the change are disclosures: N unchanged lines, opened and closed in place", async () => {
    serve("v1", lines(12));
    serve("v2", lines(12).replace("line 6\n", "line six\n"));
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    const gaps = [...document.querySelectorAll<HTMLButtonElement>("button.diff-gap")];
    expect(gaps.map((gap) => gap.textContent?.replace(/\s+/g, " ").trim())).toEqual(["▸ 2 unchanged lines", "▸ 3 unchanged lines"]);
    expect(gaps.map((gap) => gap.getAttribute("aria-expanded"))).toEqual(["false", "false"]);
    gaps[0].click();
    flushSync();
    expect(gaps[0].getAttribute("aria-expanded")).toBe("true");
    expect(rows().slice(0, 3)).toEqual(["1|1||line 1", "2|2||line 2", "3|3||line 3"]);
    /* The button stays where it was, so focus does too. */
    expect(document.querySelector("button.diff-gap")).toBe(gaps[0]);
    gaps[0].click();
    flushSync();
    expect(rows()[0]).toBe("3|3||line 3");
  });

  it("a new file (no earlier version) is all added, fetching only the one side", async () => {
    serve("v1", "alpha\nbeta\n");
    await show({ fromVersionId: null, toVersionId: "v1" });
    expect(fetched).toEqual([`${BASE}/v1/text`]);
    expect(document.querySelector(".diff-summary")?.textContent).toBe("New file: 2 lines.");
    expect(rows()).toEqual(["|1|+|alpha", "|2|+|beta"]);
  });

  it("a line is text: markup stays literal", async () => {
    serve("v1", "a\n");
    serve("v2", "a\n<b>bold</b> <img src=x onerror=alert(1)>\n");
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(document.querySelector(".diff b, .diff img")).toBeNull();
    expect(rows()[1]).toBe("|2|+|<b>bold</b> <img src=x onerror=alert(1)>");
  });

  it("a missing final line break is said on the line that lacks it", async () => {
    serve("v1", "a\nb");
    serve("v2", "a\nb\n");
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(rows()).toEqual(["1|1||a", "2||−|b (no line break at the end)", "|2|+|b"]);
  });

  it("the earlier version deleted says so; an edit's own texts are shown in its place, unnumbered", async () => {
    refuse("v1", { status: 404, body: { detail: "version not found" } });
    serve("v2", "x\n");
    await show({ fromVersionId: "v1", toVersionId: "v2", fallback: { old: "the old line", new: "the new line" } });
    expect(state()).toBe("The earlier version was deleted.");
    expect(document.querySelector(".diff-summary")?.textContent).toBe("What this edit replaced, and with what:");
    expect(document.querySelector(".diff")?.classList.contains("plain")).toBe(true);
    expect(document.querySelectorAll(".diff .no")).toHaveLength(0);
    expect(rows()).toEqual(["||−|the old line", "||+|the new line"]);
    /* Without them, the sentence alone. */
    unmount(component!);
    component = null;
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(state()).toBe("The earlier version was deleted.");
    expect(document.querySelector(".diff")).toBeNull();
  });

  it("this version deleted, or a side that isn't text, says so", async () => {
    serve("v1", "x\n");
    refuse("v2", { status: 404, body: { detail: "version not found" } });
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(state()).toBe("This version was deleted.");
    unmount(component!);
    component = null;
    refuse("v1", { status: 422, body: { detail: { error: "no_preview", message: "No preview.", reader: "pdf" } } });
    serve("v2", "x\n");
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(state()).toBe("Changes can be shown for text files only.");
  });

  it("a side cut short is too large to compare, with both downloads", async () => {
    serve("v1", "x\n", true);
    serve("v2", "y\n");
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(state()).toBe("Too large to compare here.");
    expect([...document.querySelectorAll<HTMLAnchorElement>(".downloads a")].map((a) => [a.textContent, a.getAttribute("href"), a.hasAttribute("download")])).toEqual([
      ["Download the earlier version", `${BASE}/v1/download`, true],
      ["Download the later version", `${BASE}/v2/download`, true],
    ]);
    expect(document.querySelector(".diff")).toBeNull();
  });

  it("the later side cut short is too large to compare too, never the first megabyte diffed as the whole", async () => {
    serve("v1", "x\n");
    serve("v2", "x\ny\n", true);
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(state()).toBe("Too large to compare here.");
    expect([...document.querySelectorAll(".downloads a")].map((a) => a.textContent)).toEqual([
      "Download the earlier version",
      "Download the later version",
    ]);
    expect(document.querySelector(".diff")).toBeNull();
  });

  it("a later text without a final line break says so on its added last line", async () => {
    serve("v1", "a\n");
    serve("v2", "a\nb");
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(rows()).toEqual(["1|1||a", "|2|+|b (no line break at the end)"]);
  });

  it("a change that only removes lines says how many", async () => {
    serve("v1", "a\nb\nc\n");
    serve("v2", "a\n");
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(document.querySelector(".diff-summary")?.textContent).toBe("2 lines removed.");
  });

  it("past the diff's bounds: too many changes to show line by line, with the downloads", async () => {
    serve("v1", lines(6000, "old"));
    serve("v2", lines(6000, "new"));
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(state()).toBe("Too many changes to show line by line.");
    expect(document.querySelectorAll(".downloads a")).toHaveLength(2);
  });

  it("the same text, and line endings only, each say so", async () => {
    serve("v1", "a\nb\n");
    serve("v2", "a\nb\n");
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(state()).toBe("No changes: both versions hold the same text.");
    unmount(component!);
    component = null;
    serve("v2", "a\r\nb\r\n");
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(state()).toBe("Only line endings changed.");
  });

  it("a failed load says so, and Try again asks again", async () => {
    refuse("v1", { status: 500, body: { detail: "boom" } });
    serve("v2", "b\n");
    await show({ fromVersionId: "v1", toVersionId: "v2" });
    expect(document.querySelector('.diff-view [role="alert"]')?.textContent).toBe("The versions couldn't be loaded to compare them.");
    serve("v1", "a\n");
    document.querySelector<HTMLButtonElement>(".diff-view button.retry")!.click();
    await vi.waitFor(() => expect(document.querySelector(".diff-summary")?.textContent).toBe("1 line added, 1 removed."));
    expect(fetched.filter((path) => path.endsWith("/v1/text"))).toHaveLength(2);
  });

  it("the tints come from the tokens, with --fg on them; no style attribute; rem sizes", () => {
    const styles = source.slice(source.indexOf("<style>"));
    expect(styles).toMatch(/\.diff-line\.add \{\s*background: var\(--accent-tint\);\s*color: var\(--fg\);/);
    expect(styles).toMatch(/\.diff-line\.del \{\s*background: var\(--danger-tint\);\s*color: var\(--fg\);/);
    /* <ins>/<del> are not underlined or struck through: the sign and label say it. */
    expect(styles).toMatch(/\.diff-line \{[^}]*text-decoration: none;/);
    expect(source).not.toMatch(/\sstyle=/);
    expect(styles.replace(/\b1px\b/g, "")).not.toMatch(/\dpx/);
  });
});

describe("DiffView given texts (a proposed change)", () => {
  const cp = (...points: number[]) => String.fromCodePoint(...points);
  const RLO = cp(0x202e);
  const LRI = cp(0x2066);
  const PDI = cp(0x2069);
  const ZWSP = cp(0x200b);
  const ZWJ = cp(0x200d);

  function given(texts: { before: string | null; after: string; beforeCut?: boolean }): void {
    component = mount(DiffView, { target: document.body, props: { texts } });
    flushSync();
  }

  it("past the diff's bounds: says so, then the text applying it would leave, whole; nothing to download", () => {
    given({ before: null, after: lines(2500, "new") });
    expect(state()).toBe("Too many changes to show line by line.");
    expect(document.querySelector(".diff-summary")?.textContent).toBe("What the file would hold once this is applied:");
    expect(document.querySelector(".whole")?.textContent).toBe(lines(2500, "new"));
    expect(document.querySelectorAll(".downloads, .downloads a")).toHaveLength(0);
    expect(fetched).toEqual([]);
  });

  it("the whole text draws its first 500 hidden characters as boxes and the rest as marker text", () => {
    const after = `${cp(0x200b).repeat(600)}end\n`;
    given({ before: "first part\n", after, beforeCut: true });
    const whole = document.querySelector(".whole")!;
    expect(whole.querySelectorAll(".hidden-mark")).toHaveLength(500);
    expect(whole.textContent).toBe(`${"⟨U+200B⟩".repeat(600)}end\n`);
  });

  it("the file as it is read only in part: too large to compare, and the text applying it would leave, whole", () => {
    given({ before: "first part\n", after: "summary\n", beforeCut: true });
    expect(state()).toBe("Too large to compare here.");
    expect(document.querySelector(".diff")).toBeNull();
    expect(document.querySelector(".whole")?.textContent).toBe("summary\n");
    /* Control: the same texts, not cut, are compared. */
    unmount(component!);
    component = null;
    given({ before: "first part\n", after: "summary\n" });
    expect(document.querySelector(".whole")).toBeNull();
    expect(rows()).toEqual(["1||−|first part", "|1|+|summary"]);
  });

  it("a bidi control or zero-width character is a marker, never live in the line; an emoji's joiner stays; each line is isolated", () => {
    given({ before: "x = 1\n", after: `x = 1 ${RLO}${LRI}// ok${PDI} y${ZWSP}z\nfamily 👨${ZWJ}👩\n` });
    const added = [...document.querySelectorAll("ins.diff-line .code")];
    const first = added[0].cloneNode(true) as HTMLElement;
    first.querySelectorAll(".sr-only").forEach((node) => node.remove());
    expect(first.textContent).toBe("x = 1 ⟨U+202E⟩⟨U+2066⟩// ok⟨U+2069⟩ y⟨U+200B⟩z");
    expect([...first.querySelectorAll(".hidden-mark")].map((node) => node.textContent)).toEqual([
      "⟨U+202E⟩",
      "⟨U+2066⟩",
      "⟨U+2069⟩",
      "⟨U+200B⟩",
    ]);
    expect(first.textContent).not.toContain(RLO);
    expect(added[1].textContent).toContain(`👨${ZWJ}👩`);
    expect(added[1].querySelector(".hidden-mark")).toBeNull();
    const styles = source.slice(source.indexOf("<style>"));
    expect(styles).toMatch(/\.code \{[^}]*unicode-bidi: isolate;/);
    /* The whole text past the bounds is marked too. */
    unmount(component!);
    component = null;
    given({ before: "a\n", after: `${RLO}b\n`, beforeCut: true });
    expect(document.querySelector(".whole")?.textContent).toBe("⟨U+202E⟩b\n");
  });
});

describe("the lazy chunk", () => {
  it("the view and the diff are imported only dynamically, so neither is in the main bundle", () => {
    const sources = import.meta.glob(["../**/*.svelte", "../**/*.ts", "!../**/*.test.ts"], {
      query: "?raw",
      import: "default",
      eager: true,
    }) as Record<string, string>;
    const staticImport = /(?:^|\n)\s*import\b[^;]*?from\s+["']\.\/(?:DiffView\.svelte|diff)["']/;
    const named = (name: string) => Object.entries(sources).filter(([path]) => path.endsWith(`/${name}`));
    const statics = Object.entries(sources).filter(([path, text]) => !path.endsWith("/DiffView.svelte") && staticImport.test(text));
    expect(statics.map(([path]) => path)).toEqual([]);
    const dynamic = Object.entries(sources)
      .filter(([, text]) => text.includes('import("./DiffView.svelte")'))
      .map(([path]) => path.split("/").pop())
      .sort();
    expect(dynamic).toEqual(["ChangesDialog.svelte", "ProposalDialog.svelte", "TextBody.svelte"]);
    /* Control: the pattern sees the chunk's own static import of the diff. */
    expect(named("DiffView.svelte")).toHaveLength(1);
    expect(staticImport.test(named("DiffView.svelte")[0][1])).toBe(true);
  });
});

describe("ChangesDialog", () => {
  it("loads the before/after view as its own chunk, in the named dialog, for the versions given", async () => {
    serve("v3", "one\n");
    serve("v4", "one\ntwo\n");
    const onclose = vi.fn();
    component = mount(ChangesDialog, {
      target: document.body,
      props: { projectId: "p1", fileId: "f1", fromVersionId: "v3", toVersionId: "v4", title: "Changes in a.md, version 4", onclose },
    });
    flushSync();
    const dialog = document.querySelector("dialog.changes")!;
    expect(dialog.getAttribute("aria-labelledby")).toBe("changes-title");
    expect(dialog.querySelector("#changes-title")?.textContent).toBe("Changes in a.md, version 4");
    await vi.waitFor(() => expect(dialog.querySelector(".diff-summary")?.textContent).toBe("1 line added."));
    expect(rows()).toEqual(["1|1||one", "|2|+|two"]);
    dialog.querySelector<HTMLButtonElement>("button.close")!.click();
    expect(onclose).toHaveBeenCalledTimes(1);
  });

  it("passes an edit's texts through for when the earlier version is gone", async () => {
    serve("v4", "x\n");
    component = mount(ChangesDialog, {
      target: document.body,
      props: { projectId: "p1", fileId: "f1", fromVersionId: "v3", toVersionId: "v4", title: "t", fallback: { old: "a", new: "b" }, onclose: () => {} },
    });
    await vi.waitFor(() => expect(document.querySelector(".diff-view .state")?.textContent).toBe("The earlier version was deleted."));
    expect(rows()).toEqual(["||−|a", "||+|b"]);
  });
});
