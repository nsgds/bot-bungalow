// @vitest-environment node
/* The helpers shared by the user and admin pages: one error wording, one
 * prompt excerpt, and a name order that matches the server's (SQLite BINARY
 * collation = code-unit order), so a row a page adds client-side sits where
 * the next reload puts it. */
import { describe, expect, it } from "vitest";
import { ApiError } from "./api";
import { describeApiError, isPlainObject, promptExcerpt, sortByName } from "./format";

describe("describeApiError", () => {
  it("server detail verbatim, pydantic flattened, status otherwise, network last", () => {
    expect(describeApiError(new ApiError(404, "no such endpoint", { detail: "x" }), "Nope")).toBe(
      "Nope: no such endpoint.",
    );
    expect(
      describeApiError(
        new ApiError(422, [{ loc: ["body", "base_url"], msg: "Value error, unparseable" }], {}),
        "Nope",
      ),
    ).toBe("Nope: base_url: Value error, unparseable.");
    /* A proxy's HTML error page: statusText detail, no JSON body. */
    expect(describeApiError(new ApiError(502, "Bad Gateway"), "Nope")).toBe("Nope (HTTP 502).");
    expect(describeApiError(new TypeError("fetch failed"), "Nope")).toBe("Nope: network error.");
  });

  it("a structured refusal's message stands alone; without one it falls back to the status", () => {
    const detail = {
      error: "name_conflict",
      message: "Something with that name is already here.",
      existing: { id: "e1" },
    };
    expect(describeApiError(new ApiError(409, detail, { detail }), "Could not rename")).toBe(
      "Something with that name is already here.",
    );
    /* Controls: no message, a non-string message, an empty one. */
    expect(describeApiError(new ApiError(409, { error: "x" }, {}), "Nope")).toBe("Nope (HTTP 409).");
    expect(describeApiError(new ApiError(409, { message: 3 }, {}), "Nope")).toBe("Nope (HTTP 409).");
    expect(describeApiError(new ApiError(409, { message: "" }, {}), "Nope")).toBe("Nope (HTTP 409).");
  });
});

describe("promptExcerpt", () => {
  it("takes the first line, bounded", () => {
    expect(promptExcerpt("  Be terse.\nAlways.")).toBe("Be terse.");
    expect(promptExcerpt("x".repeat(120), 10)).toBe("xxxxxxxxx…");
    expect(promptExcerpt("")).toBe("");
  });
});

describe("sortByName", () => {
  it("is by name, non-mutating", () => {
    const items = [{ name: "b" }, { name: "a" }];
    expect(sortByName(items).map((item) => item.name)).toEqual(["a", "b"]);
    expect(items.map((item) => item.name)).toEqual(["b", "a"]);
  });

  it("matches the server's BINARY order on mixed case: uppercase first, not locale order", () => {
    const names = ["banana", "Cherry", "apple", "Apple"].map((name) => ({ name }));
    expect(sortByName(names).map((item) => item.name)).toEqual(["Apple", "Cherry", "apple", "banana"]);
    /* Control: locale order would interleave them. */
    expect(["banana", "Cherry", "apple"].sort((a, b) => a.localeCompare(b))).toEqual([
      "apple",
      "banana",
      "Cherry",
    ]);
  });
});

describe("isPlainObject", () => {
  it("objects only — not arrays, null or scalars", () => {
    expect(isPlainObject({})).toBe(true);
    expect(isPlainObject({ a: 1 })).toBe(true);
    expect(isPlainObject([])).toBe(false);
    expect(isPlainObject(null)).toBe(false);
    expect(isPlainObject("x")).toBe(false);
  });
});
