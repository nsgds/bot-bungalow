/* Pure helpers behind the composer's attachment chips: picker accept
 * lists, size/token formatting, upload-error → chip message, and the
 * file-extraction / model-switch partitioning the components share. No DOM,
 * no fetch — everything here is unit-testable in isolation. */

import { ApiError, type Attachment, type PageRef, type UploadResult } from "./api";

/* The model an upload is validated against (endpoint_id + model name an
 * enabled model_settings row). */
export interface UploadTarget {
  endpoint_id: string;
  model: string;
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

/* Binary units, one decimal at most ("512 B", "1.5 KB", "3 MB"). */
export function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${trimZero((bytes / 1024).toFixed(1))} KB`;
  return `${trimZero((bytes / (1024 * 1024)).toFixed(1))} MB`;
}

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

/* Upload failure → the chip's inline message. A server-authored detail
 * (JSON body present) passes through verbatim: the 413/415/422 messages
 * are written to be shown. Without a JSON body — a proxy-issued 413, an
 * HTML error page — `detail` is only the statusText, so the generic line
 * per status applies. 404 = the model row vanished between pick and
 * upload (or was disabled). */
export function describeUploadError(cause: unknown): string {
  if (cause instanceof ApiError) {
    if (typeof cause.detail === "string" && cause.detail !== "" && cause.body !== null) {
      return cause.detail;
    }
    switch (cause.status) {
      case 413:
        return "File is too large.";
      case 415:
        return "Unsupported file type.";
      case 408:
        return "Upload stalled — nothing arrived for a while. Try again.";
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
        filename: `${row.filename} p${ref.page}`,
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
