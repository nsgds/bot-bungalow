/* The composer's side of attaching project files, loaded once a project
 * composer mounts (with the upload queue it rides): what a drop may send
 * (attachments.planDrop) goes into `Uploads/` at the project's top as a
 * `first` batch of the Files page's queue; a stored version is then
 * attached, after the checks the client can make on its own. */

import { api, ApiError, type AttachTarget, type FileEntry, type UploadResult } from "./api";
import type { DropFile } from "./attachments";
import { ALL_FILES, attachRefusal, readerRefusal } from "./fileWords";
import { enqueueBatch, type UploadBatch } from "./uploads.svelte";

export { default as ConflictStrip } from "./ConflictStrip.svelte";
export {
  batchBusy,
  cancel,
  dismiss,
  resolve,
  retry,
  uploads,
  type ConflictChoice,
  type UploadBatch,
  type UploadItem,
} from "./uploads.svelte";

/* A chat has no current folder: its files land here. */
const UPLOADS = "Uploads";

/* The accepted files as one `first` batch of the queue, into `Uploads/`
 * (made when missing; a file of that name is asked about like any clash).
 * `onStart` gets the batch before its names are checked. */
export function dropIntoUploads(
  projectId: string,
  files: DropFile[],
  onStart?: (batch: UploadBatch) => void,
): Promise<UploadBatch> {
  return enqueueBatch({
    projectId,
    folderId: null,
    folderLabel: ALL_FILES,
    source: {
      dirs: [UPLOADS],
      files: files.map(({ file, name }) => ({ file, dir: UPLOADS, path: `${UPLOADS}/${name}` })),
    },
    first: true,
    onStart,
  });
}

/* `refused`: nothing attached, and nothing is wrong (the reader, the
 * model, the numbers); `failed`: the request didn't get an answer. */
export type AttachOutcome =
  | { kind: "ready"; result: UploadResult }
  | { kind: "refused"; reason: string }
  | { kind: "failed"; reason: string };

/* Attaches a file's latest version for `target`. What no model, or this
 * model, can read is refused without a request. */
export async function attachVersion(
  projectId: string,
  entry: FileEntry,
  target: AttachTarget,
  vision: boolean,
): Promise<AttachOutcome> {
  const refusal = readerRefusal(entry.latest, vision);
  if (refusal !== null) return { kind: "refused", reason: refusal };
  try {
    return { kind: "ready", result: await api.files.attach(projectId, entry.id, entry.latest.id, target) };
  } catch (cause) {
    const answered = cause instanceof ApiError && (cause.status < 500 || cause.status === 507);
    return { kind: answered ? "refused" : "failed", reason: attachRefusal(cause) };
  }
}
