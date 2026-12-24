/* The static preview of a project's web pages and drawings, as the file
 * viewer decides it (pure: no DOM, no fetch). The file's current name
 * decides, as on the server: .html/.htm is a page, .svg a drawing. The
 * server serves at most PREVIEW_MAX_BYTES of the text as UTF-8; a frame
 * can't read the status of a refusal, so a version that might be past it
 * gets no Preview here at all. */

import { filePreviewUrl, type FileVersion } from "./api";

export type PreviewKind = "html" | "svg";

export interface PreviewTarget {
  kind: PreviewKind;
  url: string;
  name: string;
  /* False: too large to preview; the viewer says so and shows the source. */
  fits: boolean;
}

/* routes/files.py PREVIEW_MAX_BYTES (the text preview's 1 MiB). */
export const PREVIEW_MAX_BYTES = 1024 ** 2;

const KINDS: Record<string, PreviewKind> = { ".html": "html", ".htm": "html", ".svg": "svg" };

export function previewKind(name: string | null | undefined): PreviewKind | null {
  if (typeof name !== "string") return null;
  const dot = name.lastIndexOf(".");
  if (dot <= 0) return null;
  const suffix = name.slice(dot);
  return /^[\x20-\x7e]*$/.test(suffix) ? (KINDS[suffix.toLowerCase()] ?? null) : null;
}

/* The most the version can be as UTF-8: its size, less a UTF-8 BOM; a
 * UTF-16 character of 2 bytes can take 3. */
export function previewFits(version: Pick<FileVersion, "size" | "text_encoding">): boolean {
  const bytes =
    version.text_encoding === "utf-16"
      ? Math.ceil(version.size * 1.5)
      : version.text_encoding === "utf-8-bom"
        ? version.size - 3
        : version.size;
  return bytes <= PREVIEW_MAX_BYTES;
}

export function previewOf(
  projectId: string,
  fileId: string,
  name: string,
  version: Pick<FileVersion, "id" | "reader" | "size" | "text_encoding">,
): PreviewTarget | null {
  const kind = previewKind(name);
  if (kind === null || version.reader !== "text") return null;
  return { kind, url: filePreviewUrl(projectId, fileId, version.id), name, fits: previewFits(version) };
}

/* A page that relies on what the preview leaves out: a script, or a
 * stylesheet it links. */
export function leavesOut(source: string): boolean {
  if (/<script\b/i.test(source)) return true;
  return /<link\b[^>]*\brel\s*=\s*(?:"[^"]*stylesheet[^"]*"|'[^']*stylesheet[^']*'|[^\s>]*stylesheet)/i.test(source);
}
