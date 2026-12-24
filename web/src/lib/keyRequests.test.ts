import { afterEach, describe, expect, it, vi } from "vitest";
import { api, keyRequested } from "./api";

afterEach(() => vi.unstubAllGlobals());

describe("an unlock or password change on its way", () => {
  it.each([
    ["unlock", () => api.projects.unlock("p1", "a long password")],
    ["change", () => api.projects.changePassword("p1", "a long password", "another password")],
  ])("%s: its project is held until the answer, whatever it is", async (_name, ask) => {
    for (const status of [200, 403]) {
      let answer: (response: Response) => void = () => {};
      vi.stubGlobal("fetch", () => new Promise<Response>((resolve) => (answer = resolve)));
      const asked = ask().catch(() => null);
      expect([keyRequested("p1"), keyRequested("p2")]).toEqual([true, false]);
      answer(new Response("{}", { status, headers: { "Content-Type": "application/json" } }));
      await asked;
      expect(keyRequested("p1")).toBe(false);
    }
  });
});
