/* The user's own changes to a project's files from this tab (a rename,
 * move, delete, hand edit, restore, version delete, or the files-seen
 * mark): a per-project counter the drilled sidebar's Recent files watch.
 * Apart from uploadRevision, so the file browser, which refreshes itself
 * after its own actions, doesn't refresh twice. */

const revisions = $state<Record<string, number>>({});

export function filesEdited(projectId: string): void {
  revisions[projectId] = (revisions[projectId] ?? 0) + 1;
}

export function fileEditRevision(projectId: string): number {
  return revisions[projectId] ?? 0;
}

/* The call's result, once it has succeeded and been counted. */
export async function edited<T>(projectId: string, call: Promise<T>): Promise<T> {
  const result = await call;
  filesEdited(projectId);
  return result;
}
