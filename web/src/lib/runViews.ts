/* Which landed runs the admin has looked at: the row reads "Report
 * ready" / "Result ready" until the panel has shown the result, then
 * "Report" / "Result" — and that must survive navigation, because the run
 * itself does (its result is stored server-side and restored on load). A
 * per-browser record in uid-scoped localStorage, like every other
 * bungalow.* key; keyed on the result's `ran_at`, so a new
 * run of the same model is unseen again without anyone clearing anything.
 * Bounded: an entry per (endpoint, kind, model), replaced on each new run. */

export const RUN_VIEWS_KEY = "bungalow.viewedRuns";

export type RunKind = "wizard" | "probe";

type Views = Record<string, string>;

function slot(endpointId: string, kind: RunKind, model: string): string {
  return `${endpointId} ${kind} ${model}`;
}

function read(uid: string): Views {
  try {
    const raw = localStorage.getItem(`${RUN_VIEWS_KEY}.${uid}`);
    if (raw === null) return {};
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return {};
    const views: Views = {};
    for (const [key, value] of Object.entries(parsed)) {
      if (typeof value === "string") views[key] = value;
    }
    return views;
  } catch {
    return {};
  }
}

function write(uid: string, views: Views): void {
  try {
    localStorage.setItem(`${RUN_VIEWS_KEY}.${uid}`, JSON.stringify(views));
  } catch {
    /* storage unavailable: "Report ready" comes back after a reload, no worse */
  }
}

/* Whether the result with this `ran_at` has been shown already. */
export function runViewed(
  uid: string,
  endpointId: string,
  kind: RunKind,
  model: string,
  ranAt: string,
): boolean {
  return read(uid)[slot(endpointId, kind, model)] === ranAt;
}

export function markRunViewed(
  uid: string,
  endpointId: string,
  kind: RunKind,
  model: string,
  ranAt: string,
): void {
  const views = read(uid);
  views[slot(endpointId, kind, model)] = ranAt;
  write(uid, views);
}
