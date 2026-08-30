/* Pins the M1.9 client-resync contract (audit D2/T2): a `cancelled` or
 * `error` terminal must refetch the message list, exactly as `done` does.
 * The audit's scenario: a client that loaded mid-generation holds the
 * in-flight user message as a sent row; the server-side rollback then
 * deletes that row — pre-fix the client only hand-patched pendingUser/live,
 * so the DOM kept showing a bubble the server had no record of, next to the
 * same text refilled into the composer. These tests mount the real ChatView
 * against a scripted ./api module and assert the phantom row disappears. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount, unmount } from "svelte";
import type { ConversationDetail, StreamEvent } from "./api";

const state = vi.hoisted(() => ({
  /* Consumed one per api.conversations.get call; the last one repeats. */
  details: [] as ConversationDetail[],
  getCalls: 0,
  /* One scripted reattach stream per test: events before the gate arrive
   * immediately; the terminal is held until release() so the test can
   * observe the mid-generation DOM first. */
  preGate: [] as StreamEvent[],
  terminal: null as StreamEvent | null,
  release: () => {},
  gate: Promise.resolve(),
}));

vi.mock("./api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      conversations: {
        ...actual.api.conversations,
        get: async (): Promise<ConversationDetail> => {
          const index = Math.min(state.getCalls, state.details.length - 1);
          state.getCalls += 1;
          return structuredClone(state.details[index]);
        },
        availability: async () => ({ available: true, reason: null }),
        cancel: async () => ({ cancelled: true }),
      },
    },
    reattachStream: (): AsyncGenerator<StreamEvent, void, void> =>
      (async function* () {
        for (const event of state.preGate) yield event;
        await state.gate;
        if (state.terminal !== null) yield state.terminal;
      })(),
    sendMessage: vi.fn(),
    saveDraft: vi.fn(async () => ({ draft: null, composer_prefs: null })),
  };
});

vi.mock("./toggles", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./toggles")>();
  return {
    ...actual,
    /* Keep the loaders synchronous-deterministic: no /api/me, no storage. */
    loadToggles: () => ({ ...actual.DEFAULT_TOGGLES }),
    loadStoredToggles: async () => ({ ...actual.DEFAULT_TOGGLES }),
    saveToggles: () => {},
  };
});

import ChatView from "./ChatView.svelte";

const PROBE = "phantom probe text";

function detail(overrides: Partial<ConversationDetail>): ConversationDetail {
  return {
    id: "c1",
    endpoint_id: "e1",
    model: "test-model",
    title: "t",
    created_at: "2026-08-29T00:00:00Z",
    updated_at: "2026-08-29T00:00:00Z",
    messages: [],
    draft: null,
    composer_prefs: null,
    generating: false,
    ...overrides,
  };
}

/* Loaded mid-generation: the in-flight user message is a SENT row. */
function midGenerationDetail(): ConversationDetail {
  return detail({
    generating: true,
    generating_since: "2026-08-29T00:00:00Z",
    messages: [
      {
        id: "m1",
        role: "user",
        content: PROBE,
        reasoning: null,
        reasoning_enabled: false,
        streamed: true,
        long_response: false,
        created_at: "2026-08-29T00:00:00Z",
      },
    ],
  });
}

/* After the rollback: the row is gone; the text is the server draft. */
function rolledBackDetail(): ConversationDetail {
  return detail({ messages: [], draft: PROBE });
}

async function until(cond: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < 400; i++) {
    if (cond()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${what}`);
}

function userBubbles(): string[] {
  return Array.from(document.querySelectorAll(".user-msg")).map(
    (node) => node.textContent?.trim() ?? "",
  );
}

let component: Record<string, unknown> | null = null;

async function mountMidGeneration(terminal: StreamEvent): Promise<void> {
  state.details = [midGenerationDetail(), rolledBackDetail()];
  state.getCalls = 0;
  state.preGate = [{ type: "content", text: "partial answer " }];
  state.terminal = terminal;
  state.gate = new Promise((resolve) => (state.release = resolve));
  component = mount(ChatView, {
    target: document.body,
    props: { id: "c1", onupdated: () => {} },
  });
  /* Mid-generation state on screen: the user row rendered from the fetch. */
  await until(() => userBubbles().includes(PROBE), "the in-flight user row to render");
  expect(state.getCalls).toBe(1);
}

beforeEach(() => {
  document.body.innerHTML = "";
});

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

describe("terminal-event resync (audit D2)", () => {
  it("cancelled: the rolled-back user row vanishes and the composer refills", async () => {
    await mountMidGeneration({ type: "cancelled", draft: PROBE });
    state.release();
    await until(() => !userBubbles().includes(PROBE), "the phantom row to disappear");
    /* The resync refetched (init + post-terminal), not a hand-patch. */
    expect(state.getCalls).toBe(2);
    /* The text lives ONLY in the composer now. */
    const textarea = document.querySelector("textarea");
    expect(textarea?.value).toBe(PROBE);
    expect(document.body.textContent).toContain("Cancelled — your message is back");
  });

  it("error: the rolled-back user row vanishes and the composer refills", async () => {
    await mountMidGeneration({
      type: "error",
      error: "upstream_rejected",
      status: 500,
      detail: "upstream rejected the request",
      draft: PROBE,
    });
    state.release();
    await until(() => !userBubbles().includes(PROBE), "the phantom row to disappear");
    expect(state.getCalls).toBe(2);
    const textarea = document.querySelector("textarea");
    expect(textarea?.value).toBe(PROBE);
  });

  it("control: a done terminal still refetches (the pre-existing contract)", async () => {
    const done: StreamEvent = {
      type: "done",
      content: "partial answer done",
      reasoning: null,
      finish_reason: "stop",
    };
    state.details = [midGenerationDetail(), rolledBackDetail()];
    state.getCalls = 0;
    state.preGate = [];
    state.terminal = done;
    state.gate = Promise.resolve();
    component = mount(ChatView, {
      target: document.body,
      props: { id: "c1", onupdated: () => {} },
    });
    await until(() => state.getCalls >= 2, "finalizeDone's refetch");
  });
});
