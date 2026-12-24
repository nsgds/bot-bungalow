/* Pure helpers behind the composer's attachment chips: picker accept
 * lists, size/token formatting, upload-error → chip message, and the
 * file-extraction / model-switch partitioning the components share. No DOM,
 * no fetch — everything here is unit-testable in isolation. */

import { ApiError, type AttachTarget, type Attachment, type PageRef, type UploadResult } from "./api";
import { detailMessage } from "./format";

/* The model an upload is validated against (endpoint_id + model name an
 * enabled model_settings row). */
export interface UploadTarget {
  endpoint_id: string;
  model: string;
}

/* A project chat's composer (or a project's new-chat page): files are
 * saved into the project and attached for `target`. */
export interface ProjectAttach {
  projectId: string;
  target: AttachTarget;
}

/* Server cap on attachment_ids per message (422 beyond it); the composer
 * refuses further picks at the same number instead of failing at send. */
export const MAX_ATTACHMENTS = 8;

/* Picks the composer may still take: the cap less the ready chips, the
 * uploads in flight and `reserved` — ids that ride the next send from
 * outside the composer (ChatView's carried stubs), which the server counts
 * against the same cap. Clamped at zero. */
export function slotsLeft(ready: number, inFlight: number, reserved: number): number {
  return Math.max(0, MAX_ATTACHMENTS - ready - inFlight - reserved);
}

/* Whether a text attachment's display name marks it as markdown — what
 * the viewer's Rendered/Source switch keys on. A display decision only:
 * the server stores every text attachment as text/plain and the model gets
 * the bytes either way. */
export function isMarkdownName(filename: string | null | undefined): boolean {
  return /\.(md|markdown)$/i.test((filename ?? "").trim());
}

/* Above this many characters a markdown attachment opens as Source: the
 * render (parse, sanitize, thousands of nodes laid out) runs on every open
 * and every switch, and the upload cap alone admits files of hundreds of
 * KB. Rendered stays one press away. */
export const MARKDOWN_RENDER_MAX_CHARS = 200_000;

/* Whether a drag carries files. During dragover browsers expose only
 * `types` ("Files"); `files` fills in at drop — so both are consulted. A
 * text or link drag is not a file drag. */
export function isFileDrag(transfer: DataTransfer | null | undefined): boolean {
  if (!transfer) return false;
  if (Array.from(transfer.types ?? []).includes("Files")) return true;
  return (transfer.files?.length ?? 0) > 0;
}

/* Picker HINTS only: the server sniffs bytes and ignores extension and
 * Content-Type, so a wrong pick fails at upload with the server's reason
 * rather than being filtered here (drag-drop and paste bypass `accept`
 * anyway). Text: MIME wildcards plus the extensions spelled out for pickers
 * that ignore `text/*`. Images: `image/*` rather than a PNG/JPEG list —
 * iOS converts HEIC to JPEG on the way out when the accept covers images
 * generically, which is exactly the file the server would otherwise 415. */
const TEXT_ACCEPT = [
  "text/*",
  "application/json",
  "application/xml",
  "application/x-yaml",
  ".txt",
  ".md",
  ".markdown",
  ".csv",
  ".tsv",
  ".json",
  ".yaml",
  ".yml",
  ".xml",
  ".toml",
  ".ini",
  ".cfg",
  ".log",
  ".py",
  ".js",
  ".ts",
  ".tsx",
  ".jsx",
  ".svelte",
  ".html",
  ".css",
  ".sh",
  ".sql",
  ".c",
  ".h",
  ".cpp",
  ".rs",
  ".go",
  ".java",
  ".rb",
  ".php",
].join(",");
const IMAGE_ACCEPT = "image/*";
/* PDFs render to page images (M8.6), so they need vision like images do. */
const PDF_ACCEPT = "application/pdf,.pdf";

export function acceptList(vision: boolean): string {
  return vision ? `${IMAGE_ACCEPT},${PDF_ACCEPT},${TEXT_ACCEPT}` : TEXT_ACCEPT;
}

function trimZero(text: string): string {
  return text.endsWith(".0") ? text.slice(0, -2) : text;
}

/* Binary units, one decimal at most ("512 B", "1.5 KB", "3 MB", "2.3 GB"). */
export function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 ** 2) return `${trimZero((bytes / 1024).toFixed(1))} KB`;
  if (bytes < 1024 ** 3) return `${trimZero((bytes / 1024 ** 2).toFixed(1))} MB`;
  return `${trimZero((bytes / 1024 ** 3).toFixed(1))} GB`;
}

/* What one picture counts for when the model's own cost isn't known: the
 * server's floor (IMAGE_TOKEN_ESTIMATE). */
export const PICTURE_TOKENS_FLOOR = 1024;

/* The server's estimate is ceil(chars/4) — rough by design, hence the "~". */
export function formatTokens(estimate: number): string {
  return `~${estimate.toLocaleString()} token${estimate === 1 ? "" : "s"}`;
}

/* The composer's "large for this model's context" line: more than half the
 * window. Images carry no estimate (null) and do not trip it. */
export function isLargeForContext(
  upload: Pick<UploadResult, "token_estimate" | "context_length">,
): boolean {
  return (
    upload.token_estimate !== null &&
    upload.context_length > 0 &&
    upload.token_estimate * 2 > upload.context_length
  );
}

/* Upload failure → the chip's (or the upload queue's) inline message. A
 * server-authored detail (JSON body present) passes through verbatim: the
 * string details and a structured refusal's `message` are written to be
 * shown. Without a JSON body — a proxy-issued 413, an HTML error page —
 * `detail` is only the statusText, so the generic line per status applies.
 * 404 = the model row vanished between pick and upload (or was disabled). */
export function describeUploadError(cause: unknown): string {
  if (cause instanceof ApiError) {
    if (typeof cause.detail === "string" && cause.detail !== "" && cause.body !== null) {
      return cause.detail;
    }
    const message = cause.body === null ? null : detailMessage(cause.detail);
    if (message !== null) return message;
    switch (cause.status) {
      case 413:
        return "File is too large.";
      case 415:
        return "Unsupported file type.";
      case 408:
        return "Upload stalled — nothing arrived for a while. Try again.";
      case 411:
        return "The upload's size didn't reach the server. Try again.";
      case 429:
        return "Another upload of yours is still running. Try again when it's done.";
      case 507:
        return "There isn't room to store this file.";
      case 422:
        return "The server rejected this file.";
      case 404:
        return "This model is no longer available.";
      default:
        return `Upload failed (HTTP ${cause.status}).`;
    }
  }
  if (cause instanceof DOMException && cause.name === "AbortError") return "Upload cancelled.";
  return "Upload failed: network error.";
}

/* Files out of a picker input, a paste (clipboardData) or a drop
 * (dataTransfer). `files` wins when populated; `items` is the fallback for
 * clipboards that expose a pasted image only as a file item. */
export function filesFrom(
  source:
    | { files?: ArrayLike<File> | null; items?: ArrayLike<DataTransferItem> | null }
    | null
    | undefined,
): File[] {
  if (!source) return [];
  const direct = Array.from(source.files ?? []);
  if (direct.length > 0) return direct;
  const out: File[] = [];
  for (const item of Array.from(source.items ?? [])) {
    if (item.kind !== "file") continue;
    const file = item.getAsFile();
    if (file !== null) out.push(file);
  }
  return out;
}

/* Whether a clipboard that holds files too is pasted as its text: a copy
 * from a word processor or a spreadsheet brings a picture of the same words.
 * Not when the text only names the files (copied in a file manager) or a
 * picture's address (copied from a web page). */
export function pastesAsText(data: DataTransfer | null | undefined, files: readonly File[]): boolean {
  const text = data?.getData("text/plain").trim() ?? "";
  if (text === "") return false;
  if (/^https?:\/\/\S+$/i.test(text)) return false;
  const names = new Set(files.map((file) => file.name));
  /* A list of addresses may hold comments (`#`); so may anyone's notes, which
   * then name no file. */
  const lines = text.split("\n").map((line) => line.trim());
  const paths = lines.filter((line) => line !== "" && !line.startsWith("#"));
  const named = paths.length > 0 && paths.every((line) => {
    let path = line;
    if (/^file:\/\//i.test(path)) {
      try {
        path = decodeURIComponent(path);
      } catch {
        /* as it is */
      }
    }
    return names.has(path.slice(Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\")) + 1));
  });
  if (named) return false;
  const html = data?.getData("text/html") ?? "";
  if (html === "") return true;
  const body = new DOMParser().parseFromString(html, "text/html").body;
  return !(body.textContent?.trim() === "" && body.querySelectorAll("img").length === 1);
}

/* A drop split into its files and the names of any folders in it
 * (entries the browser marks as directories). Synchronous: a drop's items
 * are gone once its handler returns. Without items, every file counts. */
export function droppedItems(transfer: DataTransfer | null | undefined): { files: File[]; folders: string[] } {
  if (!transfer) return { files: [], folders: [] };
  const items = Array.from(transfer.items ?? []).filter((item) => item.kind === "file");
  if (items.length === 0) return { files: filesFrom(transfer), folders: [] };
  const files: File[] = [];
  const folders: string[] = [];
  for (const item of items) {
    const entry = item.webkitGetAsEntry?.() ?? null;
    if (entry?.isDirectory) {
      folders.push(entry.name);
      continue;
    }
    const file = item.getAsFile();
    if (file !== null) files.push(file);
  }
  return { files, folders };
}

/* The last segment of a project attachment's label ("notes/a.md" → "a.md");
 * a plain name is returned as it is. */
export function baseName(path: string): string {
  const cut = path.lastIndexOf("/");
  return cut < 0 || cut === path.length - 1 ? path : path.slice(cut + 1);
}

const GENERIC_PASTE = /^image\.(png|jpe?g|gif|webp|bmp|tiff?)$/i;

/* A pasted clipboard image the browser named generically ("image.png")
 * gets a name of its own, in local time, so pastes don't clash; null for a
 * file with a real name. */
export function pastedName(file: File, now: Date): string | null {
  const match = GENERIC_PASTE.exec(file.name);
  if (match === null) return null;
  const two = (n: number) => String(n).padStart(2, "0");
  const day = `${now.getFullYear()}-${two(now.getMonth() + 1)}-${two(now.getDate())}`;
  const time = `${two(now.getHours())}.${two(now.getMinutes())}.${two(now.getSeconds())}`;
  return `Pasted image ${day} ${time}.${match[1].toLowerCase()}`;
}

export const FOLDER_REFUSAL = "Folders can't be dropped here. Upload them on the project's Files tab.";
export const CAP_REFUSAL = `At most ${MAX_ATTACHMENTS} attachments per message.`;

/* A file for a project's Uploads/, under the name it is stored as. */
export interface DropFile {
  file: File;
  name: string;
}

/* What a drop, paste or device pick in a project chat can send, and what
 * it can't: folders are refused, then files past `slots`; a pasted image
 * the browser named generically is renamed. */
export function planDrop(input: {
  files: File[];
  folders?: string[];
  slots: number;
  pasted?: boolean;
  now?: Date;
}): { accepted: DropFile[]; refused: Array<{ name: string; size: number; reason: string }> } {
  const now = input.now ?? new Date();
  const refused = (input.folders ?? []).map((name) => ({ name, size: 0, reason: FOLDER_REFUSAL }));
  const accepted: DropFile[] = [];
  for (const file of input.files) {
    const name = (input.pasted ? pastedName(file, now) : null) ?? (file.name === "" ? "file" : file.name);
    if (accepted.length < input.slots) accepted.push({ file, name });
    else refused.push({ name, size: file.size, reason: CAP_REFUSAL });
  }
  return { accepted, refused };
}

/* Made from a project file's version (it owns no bytes). */
export function isProjectAttachment(attachment: Pick<Attachment, "project">): boolean {
  return attachment.project !== undefined && attachment.project !== null;
}

/* What survives a model switch: text files work with every model, images
 * need vision (the server enforces the same rule at send with a 422). */
export function partitionForModel(
  attachments: UploadResult[],
  vision: boolean,
): { kept: UploadResult[]; dropped: UploadResult[] } {
  const kept: UploadResult[] = [];
  const dropped: UploadResult[] = [];
  for (const attachment of attachments) {
    (vision || attachment.kind === "text" ? kept : dropped).push(attachment);
  }
  return { kept, dropped };
}

/* A PDF in the transcript: its document row and its pages, in order. The
 * pages come from the message's rows (`source_id`) or, for a not-yet-
 * refetched upload, from the upload shape's `pages` list. */
export interface DocumentGroup {
  document: Attachment;
  pages: Attachment[];
}

/* Split one message's attachments for display: documents with their pages
 * gathered, then everything else (a page whose document row is gone stays
 * a plain image; a page listed under a document is not repeated). */
export function groupAttachments(rows: Array<Attachment & { pages?: PageRef[] }>): {
  documents: DocumentGroup[];
  others: Attachment[];
} {
  const documents: DocumentGroup[] = [];
  const claimed = new Set<string>();
  for (const row of rows) {
    if (row.kind !== "document") continue;
    let pages: Attachment[] = rows
      .filter((candidate) => candidate.source_id === row.id)
      .sort((a, b) => (a.page ?? 0) - (b.page ?? 0));
    if (pages.length === 0 && row.pages !== undefined) {
      pages = row.pages.map((ref) => ({
        id: ref.id,
        kind: "image",
        filename: `${baseName(row.filename)} p${ref.page}`,
        mime: "image/png",
        size: 0,
        source_id: row.id,
        page: ref.page,
      }));
    }
    for (const page of pages) claimed.add(page.id);
    claimed.add(row.id);
    documents.push({ document: row, pages });
  }
  const others = rows.filter((row) => !claimed.has(row.id));
  return { documents, others };
}

/* "12 pages" / "1 page", for chips and cards. */
export function pageCount(n: number): string {
  return n === 1 ? "1 page" : `${n} pages`;
}

/* The real page numbers a group holds, in order (a page row without one
 * counts by its position). */
export function pageNumbers(pages: readonly Pick<Attachment, "page">[]): number[] {
  return pages.map((page, index) => page.page ?? index + 1);
}

/* Whether a group holds its whole PDF: pages 1..n, and n is the page count
 * when that is known. A tool's pages never claim it without the count. */
export function isCompletePageSet(group: DocumentGroup): boolean {
  const numbers = pageNumbers(group.pages);
  if (!numbers.every((n, index) => n === index + 1)) return false;
  const total = group.document.page_total;
  if (typeof total === "number") return total === numbers.length;
  return group.document.origin !== "tool";
}

/* "5–8", "1, 4, 9", "1–3, 7": runs of consecutive numbers joined. */
export function pageRanges(numbers: readonly number[]): string {
  const runs: string[] = [];
  let start = 0;
  for (let i = 1; i <= numbers.length; i++) {
    if (i < numbers.length && numbers[i] === numbers[i - 1] + 1) continue;
    const first = numbers[start];
    const last = numbers[i - 1];
    runs.push(first === last ? String(first) : `${first}–${last}`);
    start = i;
  }
  return runs.join(", ");
}

/* What a PDF card says it holds: "12 pages" for a whole PDF, otherwise
 * which pages — "pages 5–8 of 200", "page 3 of 200", or without the count
 * "pages 5–8". */
export function pageSetLabel(group: DocumentGroup): string {
  if (group.pages.length === 0 || isCompletePageSet(group)) return pageCount(group.pages.length);
  const numbers = pageNumbers(group.pages);
  const total = group.document.page_total;
  const of = typeof total === "number" ? ` of ${total.toLocaleString()}` : "";
  return `${numbers.length === 1 ? "page" : "pages"} ${pageRanges(numbers)}${of}`;
}
