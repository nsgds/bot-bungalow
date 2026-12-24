/* Each project's upload state in one line's worth of numbers, written by the
 * upload queue (uploads.svelte.ts, in the project page's chunk) and read by
 * the sidebar's project cards, so an upload's progress stays in sight on
 * every page. Kept in the main bundle and tiny: the queue itself loads with
 * the project page. */

export interface ProjectUploadStatus {
  /* Files in the project's unfinished or undismissed batches. */
  total: number;
  /* Of those, how many are settled (uploaded, skipped, failed, cancelled). */
  done: number;
  /* Queued, sending, finishing or waiting. */
  active: number;
  /* Waiting on a Replace / Keep both / Skip choice. */
  decisions: number;
  failed: number;
}

export const uploadStatus = $state<Record<string, ProjectUploadStatus>>({});

/* null removes the project's line. */
export function setUploadStatus(projectId: string, status: ProjectUploadStatus | null): void {
  if (status === null) delete uploadStatus[projectId];
  else uploadStatus[projectId] = status;
}

/* "1 needs a decision"; the upload queue's head says it the same way. */
export function decisionLine(decisions: number): string {
  return `${decisions} ${decisions === 1 ? "needs" : "need"} a decision`;
}

/* A decision waits on the user wherever they are, so it outranks progress;
 * a failure shows once nothing else is going on. */
export function uploadLine(status: ProjectUploadStatus | undefined): string | null {
  if (status === undefined) return null;
  if (status.decisions > 0) return decisionLine(status.decisions);
  if (status.active > 0) return `Uploading ${Math.min(status.done + 1, status.total)} of ${status.total}`;
  if (status.failed > 0) return `${status.failed} failed`;
  return null;
}
