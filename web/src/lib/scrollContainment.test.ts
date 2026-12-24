import { describe, expect, it } from "vitest";
import activityBar from "./ActivityBar.svelte?raw";
import chatView from "./ChatView.svelte?raw";
import diffView from "./DiffView.svelte?raw";
import projectWaiting from "./ProjectWaiting.svelte?raw";
import recentNotes from "./RecentNotes.svelte?raw";
import sidebar from "./Sidebar.svelte?raw";
import waitingMail from "./WaitingMail.svelte?raw";
import waitingQuestions from "./WaitingQuestions.svelte?raw";

// A scroller only clips an absolutely positioned descendant (the
// screen-reader-only text) when it is that descendant's containing block;
// otherwise the text keeps its place in the scrolled content and stretches
// the page (on a phone, the chat scrolled below the whole app).
function rule(source: string, selector: string): string {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return source.match(new RegExp(`\\n  ${escaped} \\{([^}]*)\\}`))?.[1] ?? "";
}

describe("scrollers contain their screen-reader-only text", () => {
  it("the transcript scroller is a positioned box", () => {
    const body = rule(chatView, ".scroll");
    expect(body).toMatch(/overflow-y:\s*auto/);
    expect(body).toMatch(/position:\s*relative/);
  });

  it("the waiting notes' list is a positioned box", () => {
    const body = rule(waitingMail, ".waiting-list");
    expect(body).toMatch(/overflow-y:\s*auto/);
    expect(body).toMatch(/position:\s*relative/);
  });

  it("Recent notes' list, which holds a hidden word per row, is a positioned box", () => {
    const body = rule(recentNotes, ".note-list");
    expect(body).toMatch(/overflow-y:\s*auto/);
    expect(body).toMatch(/position:\s*relative/);
    expect(recentNotes).toContain('class="sr-only"');
  });

  it("the project page's waiting lists, which hold a hidden word per question, are a positioned box", () => {
    const body = rule(projectWaiting, ".waits-list");
    expect(body).toMatch(/overflow-y:\s*auto/);
    expect(body).toMatch(/position:\s*relative/);
    expect(projectWaiting).toContain('class="sr-only"');
  });

  it("the questions waiting above the composer scroll in a positioned box", () => {
    const body = rule(waitingQuestions, ".questions-list");
    expect(body).toMatch(/overflow-y:\s*auto/);
    expect(body).toMatch(/position:\s*relative/);
  });

  it("the sidebar's list, whose project chat rows hold a hidden waiting count, is a positioned box", () => {
    const body = rule(sidebar, ".list");
    expect(body).toMatch(/overflow-y:\s*auto/);
    expect(body).toMatch(/position:\s*relative/);
    expect(sidebar).toContain('class="sr-only"');
  });

  it("the activity bar, which scrolls when banners pile up and holds its status line, is a positioned box", () => {
    const body = rule(activityBar, ".activity-bar");
    expect(body).toMatch(/overflow-y:\s*auto/);
    expect(body).toMatch(/position:\s*relative/);
    expect(activityBar).toContain('class="sr-only"');
  });

  it("what waits above the composer scrolls as one positioned box, capped", () => {
    const body = rule(chatView, ".bottom > .waiting-stack");
    expect(body).toMatch(/overflow-y:\s*auto/);
    expect(body).toMatch(/position:\s*relative/);
    expect(body).toMatch(/max-height:\s*min\(30dvh, 20rem\)/);
  });

  it("the before/after view's scroller is a positioned box", () => {
    const body = rule(diffView, ".diff");
    expect(body).toMatch(/overflow:\s*auto/);
    expect(body).toMatch(/position:\s*relative/);
  });
});

/* A phone's screen: the transcript keeps a floor however much waits above
 * the composer, and the activity bar a cap that counts its padding and
 * border. The stack around the waiting lists is their one cap at every
 * width: a cap of their own would never bind inside it. */
describe("on a short screen the transcript keeps its room", () => {
  it("the transcript's box has a floor above zero", () => {
    const body = rule(chatView, ".scroll-wrap");
    const floor = /min-height:\s*([^;]+);/.exec(body)?.[1]?.trim();
    expect(floor).toBe("min(30dvh, 14rem)");
  });

  it("the composer's column gives way only in what waits: the stack shrinks, nothing else does", () => {
    const bottom = rule(chatView, ".bottom");
    expect(bottom).toMatch(/display:\s*flex/);
    expect(bottom).toMatch(/flex-direction:\s*column/);
    expect(bottom).toMatch(/min-height:\s*0/);
    expect(rule(chatView, ".bottom > :global(*)")).toMatch(/flex-shrink:\s*0/);
    const stack = rule(chatView, ".bottom > .waiting-stack");
    expect(stack).toMatch(/flex-shrink:\s*1/);
    expect(stack).toMatch(/min-height:\s*0/);
    /* The stack is the column's own child, so the shrink reaches it. */
    expect(chatView).toMatch(/<div class="column bottom">[\s\S]*?\n {6}\{#if projectId !== null\}[\s\S]*?\n {8}<div class="waiting-stack">/);
  });

  it("the activity bar is capped by the screen and in rem, padding and border included (12rem on a phone, not 12rem and its padding)", () => {
    const body = rule(activityBar, ".activity-bar");
    expect(body).toMatch(/max-height:\s*min\(25dvh, 12rem\)/);
    expect(body).toMatch(/box-sizing:\s*border-box/);
  });

  it("the waiting lists have no cap of their own at any width: the stack's is the one", () => {
    for (const source of [waitingQuestions, waitingMail]) {
      expect(source).not.toMatch(/max-height/);
      expect(source).not.toMatch(/@media/);
    }
  });
});
