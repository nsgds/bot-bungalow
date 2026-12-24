/* Small presentation helpers shared by the user pages and the admin pages
 * (Settings, NewChat, PromptEditor, Admin, AdminEndpoint): one prompt-list
 * order, one excerpt, one wording for a failed API call. Kept out of
 * adminModels.ts so the admin chunk stays admin-only. */

import { ApiError } from "./api";

export function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/* One line for a failed call. Server-authored string details ("no such
 * endpoint", "conversations still reference this endpoint") are shown
 * as-is; a structured refusal's `message` is a whole sentence written to be
 * shown, so it stands alone; a pydantic 422 is flattened to "field:
 * message"; a body-less failure (a proxy's HTML error page) names the
 * status. */
export function describeApiError(cause: unknown, what: string): string {
  if (cause instanceof ApiError) {
    const detail = cause.detail;
    if (typeof detail === "string" && detail !== "" && cause.body !== null) {
      return `${what}: ${detail.replace(/\.$/, "")}.`;
    }
    const message = detailMessage(detail);
    if (message !== null) return message;
    if (Array.isArray(detail)) {
      const parts = detail.map((item: unknown) => {
        const entry = isPlainObject(item) ? item : {};
        const loc = Array.isArray(entry.loc)
          ? entry.loc.filter((part) => part !== "body").join(".")
          : "";
        const msg = typeof entry.msg === "string" ? entry.msg : "invalid";
        return loc === "" ? msg : `${loc}: ${msg}`;
      });
      return `${what}: ${parts.join("; ")}.`;
    }
    return `${what} (HTTP ${cause.status}).`;
  }
  return `${what}: network error.`;
}

/* The sentence of a structured refusal (`detail: {error, message, …}`). */
export function detailMessage(detail: unknown): string | null {
  if (!isPlainObject(detail)) return null;
  return typeof detail.message === "string" && detail.message !== "" ? detail.message : null;
}

/* First line of a prompt body, bounded, for list rows. */
export function promptExcerpt(body: string, max = 100): string {
  const line = body.trim().split(/\r?\n/, 1)[0] ?? "";
  return line.length > max ? `${line.slice(0, max - 1)}…` : line;
}

/* Code-unit order, which is what SQLite's default BINARY collation gives
 * the server-sorted lists (GET /api/prompts, /api/admin/prompts): a row a
 * page adds client-side lands where the next reload would put it —
 * uppercase before lowercase, not locale order. */
export function sortByName<T extends { name: string }>(items: T[]): T[] {
  return [...items].sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
}
