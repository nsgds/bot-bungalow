/* A draft the server doesn't hold (yet): two versions of one brought
 * together, and the copy kept in this browser until a save lands. */

/* Whether `text` holds `part` as whole lines, so a short message ("go")
 * is never taken as held by a line that merely begins with it. */
export function holdsLines(text: string, part: string): boolean {
  const wanted = part.trim().split("\n").map((line) => line.trim());
  if (wanted.join("") === "") return true;
  const lines = text.split("\n").map((line) => line.trim());
  for (let at = 0; at + wanted.length <= lines.length; at++) {
    if (wanted.every((line, offset) => lines[at + offset] === line)) return true;
  }
  return false;
}

/* One edit of `base`: its lines [from, to) became `lines`. */
interface Edit {
  from: number;
  to: number;
  lines: string[];
}

function editOf(base: string[], next: string[]): Edit {
  const most = Math.min(base.length, next.length);
  let head = 0;
  while (head < most && base[head] === next[head]) head++;
  let tail = 0;
  while (tail < most - head && base[base.length - 1 - tail] === next[next.length - 1 - tail]) tail++;
  return { from: head, to: base.length - tail, lines: next.slice(head, next.length - tail) };
}

const linesOf = (text: string): string[] => (text === "" ? [] : text.split("\n"));

/* Both versions of a draft that was `base`: edits in different places are
 * both made; in the same place both texts stay, theirs first, unless one
 * holds the other. Nothing typed on either side goes. */
export function mergeDrafts(base: string, theirs: string, ours: string): string {
  if (theirs === ours || theirs === base) return ours;
  if (ours === base) return theirs;
  const lines = linesOf(base);
  const a = editOf(lines, linesOf(theirs));
  const b = editOf(lines, linesOf(ours));
  const apart = a.to < b.from || b.to < a.from || (a.to === b.from) !== (b.to === a.from);
  if (apart) {
    const [first, second] = a.from < b.from || (a.from === b.from && a.to <= b.from) ? [a, b] : [b, a];
    return [
      ...lines.slice(0, first.from),
      ...first.lines,
      ...lines.slice(first.to, second.from),
      ...second.lines,
      ...lines.slice(second.to),
    ].join("\n");
  }
  const from = Math.min(a.from, b.from);
  const to = Math.max(a.to, b.to);
  const part = (edit: Edit): string =>
    [...lines.slice(from, edit.from), ...edit.lines, ...lines.slice(edit.to, to)].join("\n");
  const [there, here] = [part(a), part(b)];
  let middle: string[];
  if (here.trim() === "" || holdsLines(there, here) || there.startsWith(here)) middle = [there];
  else if (there.trim() === "" || holdsLines(here, there) || here.startsWith(there)) middle = [here];
  else middle = [there, here];
  return [...lines.slice(0, from), ...middle, ...lines.slice(to)].join("\n");
}

/* Longer than the server stores; it counts characters, not UTF-16 units. */
export function longerThan(text: string, most: number): boolean {
  return text.length > most && [...text].length > most;
}

export interface KeptDraft {
  text: string;
  /* The names of the files it had attached: the chips aren't kept. */
  files: string[];
  /* The saved draft it was typed on; absent in what older pages kept. */
  seen?: string;
  /* What saves that got no answer had sent: this page's own, if stored. */
  sent?: string[];
  /* When, by the server's clock (ms). */
  at?: number;
  project?: string | null;
}

const KEPT_FOR_MS = 30 * 24 * 60 * 60 * 1000;
/* A chat made since a list was read isn't in it. */
const LIST_GRACE_MS = 60 * 60 * 1000;

export function parseKept(stored: string): KeptDraft {
  try {
    const parsed = JSON.parse(stored) as Partial<Record<keyof KeptDraft, unknown>> | null;
    if (typeof parsed === "object" && parsed !== null && typeof parsed.text === "string" && Array.isArray(parsed.files)) {
      return {
        text: parsed.text,
        files: parsed.files.filter((name): name is string => typeof name === "string"),
        ...(typeof parsed.seen === "string" ? { seen: parsed.seen } : {}),
        ...(Array.isArray(parsed.sent)
          ? { sent: parsed.sent.filter((text): text is string => typeof text === "string") }
          : {}),
        ...(typeof parsed.at === "number" ? { at: parsed.at } : {}),
        ...(typeof parsed.project === "string" || parsed.project === null ? { project: parsed.project } : {}),
      };
    }
  } catch {
    /* the plain form */
  }
  return { text: stored, files: [] };
}

export function keptTooLong(kept: KeptDraft, now: number): boolean {
  return kept.at !== undefined && now - kept.at > KEPT_FOR_MS;
}

const KEPT = "bungalow.unsent.";

/* `uid`'s kept copies past their time go, and those of chats that are gone:
 * `chats` is a whole list, of the Simple chats (`project` null) or of one
 * project's; `projects` the ids of every project there is. */
export function purgeKept(
  uid: string,
  now: number,
  known: { project?: string | null; chats?: readonly string[]; projects?: readonly string[] } = {},
): void {
  try {
    const keys = Array.from({ length: localStorage.length }, (_, at) => localStorage.key(at));
    for (const key of keys) {
      if (key === null || !key.startsWith(KEPT) || !key.endsWith(`.${uid}`)) continue;
      const chat = key.slice(KEPT.length, key.length - uid.length - 1);
      if (chat.includes(".")) continue; // another person's, whose id ends like this one
      const kept = parseKept(localStorage.getItem(key) ?? "");
      if (kept.at === undefined) {
        /* An older page's: its time starts now. */
        localStorage.setItem(key, JSON.stringify({ ...kept, at: now }));
        continue;
      }
      const settled = kept.at !== undefined && now - kept.at > LIST_GRACE_MS;
      const gone =
        (known.chats !== undefined && kept.project === known.project && !known.chats.includes(chat)) ||
        (known.projects !== undefined && typeof kept.project === "string" && !known.projects.includes(kept.project));
      if (keptTooLong(kept, now) || (settled && gone)) localStorage.removeItem(key);
    }
  } catch {
    /* storage unavailable: nothing is there */
  }
}
