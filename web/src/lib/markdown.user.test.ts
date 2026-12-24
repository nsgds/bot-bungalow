/* renderUserMarkdown (M15): what the signed-in user typed, formatted. Raw
 * HTML must render as the characters typed: the corpus below is checked
 * against an allowlist of elements, and each case's typed text must be
 * visible. The controls show the model-output renderer treating the same
 * input as HTML. */

import { describe, expect, it } from "vitest";
import { renderMarkdown, renderUserMarkdown } from "./markdown";
import type { MentionChat } from "./mentions";

const ALLOWED = new Set([
  "P", "BR", "STRONG", "EM", "DEL", "CODE", "PRE", "A", "UL", "OL", "LI", "BLOCKQUOTE",
  "H1", "H2", "H3", "H4", "H5", "H6", "HR", "TABLE", "THEAD", "TBODY", "TR", "TH", "TD", "BDI",
]);

function dom(html: string): HTMLElement {
  const root = document.createElement("div");
  root.innerHTML = html;
  return root;
}

function tags(root: HTMLElement): string[] {
  return [...root.querySelectorAll("*")].map((el) => el.tagName);
}

const CORPUS: Array<[string, string, string]> = [
  ["script", 'hi <script>alert("x")</script>', "<script>"],
  ["img onerror", '<img src=x onerror="alert(1)">', "<img src=x"],
  ["iframe", '<iframe src="https://example.com"></iframe>', "<iframe"],
  ["svg", '<svg onload="alert(1)"><circle r="5"/></svg>', "<svg"],
  ["math", "<math><mi>x</mi></math>", "<math>"],
  ["style", "<style>body{display:none}</style>", "<style>"],
  ["details", "<details open><summary>s</summary>secret</details>", "<details"],
  ["comment", "a <!-- hidden --> b", "<!-- hidden -->"],
  ["xml declaration", '<?xml version="1.0"?>', "<?xml"],
  ["unclosed tag", "<b>bold and <i>italic", "<b>bold"],
  ["html in link text", "[<b>x</b>](https://example.com)", "<b>x</b>"],
  ["table cell", "| a | b |\n|---|---|\n| <b>x</b> | <img src=x> |", "<b>x</b>"],
  ["heading", "# <u>title</u>", "<u>title</u>"],
  ["list item", "- <em>item</em>", "<em>item</em>"],
  ["block html", "<div>\nblock\n</div>", "<div>"],
  ["raw javascript link", '<a href="javascript:alert(1)">x</a>', '<a href="javascript:'],
  ["doctype", "<!DOCTYPE html>", "<!DOCTYPE html>"],
  ["cdata", "<![CDATA[ <b>x</b> ]]>", "<![CDATA["],
];

describe("renderUserMarkdown: raw HTML is text", () => {
  it.each(CORPUS)("%s renders as the characters typed", (_, source, typed) => {
    const root = dom(renderUserMarkdown(source));
    const bad = tags(root).filter((tag) => !ALLOWED.has(tag));
    expect(bad).toEqual([]);
    expect(root.textContent).toContain(typed);
  });

  it("control — the model-output renderer turns the same input into elements", () => {
    const made = CORPUS.filter(([, source]) => tags(dom(renderMarkdown(source))).some((tag) => !ALLOWED.has(tag)));
    expect(made.length).toBeGreaterThan(5);
  });

  it.each([
    ["inline", "[click](javascript:alert(1))"],
    ["reference", "[x]\n\n[x]: <javascript:alert(1)>"],
  ])("a javascript: link is not a link (%s)", (_, source) => {
    const root = dom(renderUserMarkdown(source));
    for (const a of root.querySelectorAll("a")) expect(a.getAttribute("href") ?? "").not.toMatch(/javascript:/i);
  });

  it("a markdown image renders as in model output; an onerror cannot ride on it", () => {
    const source = '![a cat](https://example.com/cat.png "t") ![x](x" onerror="alert(1))';
    const root = dom(renderUserMarkdown(source));
    const imgs = [...root.querySelectorAll("img")];
    expect(imgs[0]?.getAttribute("src")).toBe("https://example.com/cat.png");
    expect(imgs.every((img) => !img.hasAttribute("onerror"))).toBe(true);
    expect(tags(dom(renderMarkdown(source))).filter((tag) => tag === "IMG").length).toBe(imgs.length);
  });

  it("markdown still formats", () => {
    const root = dom(renderUserMarkdown("**bold** and `code`\n\n- one\n- two"));
    expect(root.querySelector("strong")?.textContent).toBe("bold");
    expect(root.querySelector("code")?.textContent).toBe("code");
    expect(root.querySelectorAll("li").length).toBe(2);
  });

  it("a single newline is a line break in user text, and not in model output", () => {
    expect(dom(renderUserMarkdown("one\ntwo")).querySelector("br")).not.toBeNull();
    expect(dom(renderMarkdown("one\ntwo")).querySelector("br")).toBeNull();
  });

  it("dollar signs are not math in user text; model output keeps math", () => {
    expect(renderUserMarkdown("$5 or $10, and $x^2$")).not.toContain("math-src");
    expect(renderMarkdown("see $x$")).toContain('class="math-src"');
  });

  it("past the delimiter cap, the text is shown as written", () => {
    const root = dom(renderUserMarkdown("*a ".repeat(5000)));
    expect(root.querySelector("pre.plain-text")).not.toBeNull();
  });
});

describe("renderUserMarkdown: mentions", () => {
  const chats: MentionChat[] = [{ id: "c1", project_number: 3, title: "Critic" }];

  it("a mention is a link to the chat with its current title", () => {
    const root = dom(renderUserMarkdown("ask @[#3 Old name] please", chats, true));
    const a = root.querySelector("a.mention");
    expect(a?.getAttribute("data-chat-id")).toBe("c1");
    expect(a?.textContent).toBe("@Critic");
  });

  it("a mention of a deleted chat reads as deleted, unlinked", () => {
    const root = dom(renderUserMarkdown("ask @[#9 Gone]", chats, true));
    expect(root.querySelector("a")).toBeNull();
    expect(root.textContent).toContain("(deleted)");
  });

  it("without mentions on (a Simple chat) the token is text", () => {
    const root = dom(renderUserMarkdown("ask @[#3 Old name]", chats, false));
    expect(root.querySelector("a")).toBeNull();
    expect(root.textContent).toContain("@[#3 Old name]");
  });

  it("model output cannot forge a mention link", () => {
    const forged = '<a class="mention" href="/c/c1" data-chat-id="c1">@Critic</a>';
    const a = dom(renderMarkdown(forged)).querySelector("a");
    expect(a?.getAttribute("data-chat-id") ?? null).toBeNull();
    expect(a?.classList.contains("mention") ?? false).toBe(false);
  });

  it.each([
    ["an image", "<img src=x onerror=alert(1)>"],
    ["a forged mention", '"><a class="mention" data-chat-id="c2">'],
  ])("a chat title holding %s is the label's text (titles are often the model's)", (_, title) => {
    const root = dom(renderUserMarkdown("ask @[#3 x]", [{ id: "c1", project_number: 3, title }], true));
    expect(tags(root).filter((tag) => !ALLOWED.has(tag))).toEqual([]);
    expect(root.querySelectorAll("a")).toHaveLength(1);
    expect(root.querySelector("a.mention bdi")?.textContent).toBe(`@${title}`);
    expect(root.querySelector("[data-chat-id]")?.getAttribute("data-chat-id")).toBe("c1");
  });

  it("a token inside a code span or block stays text", () => {
    const root = dom(renderUserMarkdown("`@[#3 x]`\n\n```\n@[#3 x]\n```", chats, true));
    expect(root.querySelector("a")).toBeNull();
    expect([...root.querySelectorAll("code")].map((code) => code.textContent?.trim())).toEqual(["@[#3 x]", "@[#3 x]"]);
  });

  it("user-typed raw HTML cannot forge one either", () => {
    const root = dom(renderUserMarkdown('<a class="mention" data-chat-id="c1" href="/c/c1">x</a>', chats, true));
    expect(root.querySelector("a")).toBeNull();
  });
});
