/* Backend timestamps are UTC; ISO strings without an explicit offset must not
 * be parsed as local time. */
export function parseTimestamp(iso: string): Date {
  return new Date(/[zZ]$|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`);
}

export function localTimeLabel(iso: string): string {
  return parseTimestamp(iso).toLocaleString();
}

/* The elapsed timer used to measure the server-issued
 * generating_since against the raw client clock, so a skewed device showed a
 * wrong (or frozen) elapsed time. The correction is one measured offset:
 * server Date response header minus the client clock when the response
 * landed. Coarse by nature — the header has 1s resolution and includes
 * transit latency — which is plenty for a mm:ss display. */
let skewMs = 0;

/* Feed a response's Date header (api.ts does this for JSON API responses);
 * a missing or unparseable header keeps the previous measurement. */
export function noteServerDate(header: string | null): void {
  if (header === null) return;
  const parsed = Date.parse(header);
  if (Number.isNaN(parsed)) return;
  skewMs = parsed - Date.now();
}

/* The client's estimate of the server's current clock (epoch ms) — compare
 * server-issued timestamps like generating_since against this, not against
 * Date.now(). Before any measurement the skew is 0, i.e. the pre-M1.9
 * behavior. */
export function serverNow(): number {
  return Date.now() + skewMs;
}

/* M3 date separators. The transcript groups messages by the viewer's LOCAL
 * calendar day — the same timezone every rendered time uses — so two UTC
 * timestamps either side of local midnight fall on different days as the
 * viewer sees them. */
function localDayKey(date: Date): string {
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${date.getFullYear()}-${month}-${day}`;
}

export function dayKey(iso: string): string {
  return localDayKey(parseTimestamp(iso));
}

export function isSameLocalDay(a: string, b: string): boolean {
  return dayKey(a) === dayKey(b);
}

/* "Today", "Yesterday", or a long local date; the year is spelled out only
 * when it differs from `now`'s. `now` is a parameter so tests can pin the
 * reference day (and the Dec 31 → Jan 1 boundary) without faking the clock. */
export function separatorLabel(iso: string, now: Date = new Date()): string {
  const date = parseTimestamp(iso);
  const key = localDayKey(date);
  if (key === localDayKey(now)) return "Today";
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
  if (key === localDayKey(yesterday)) return "Yesterday";
  return date.toLocaleDateString(undefined, {
    weekday: "long",
    day: "numeric",
    month: "long",
    ...(date.getFullYear() === now.getFullYear() ? {} : { year: "numeric" }),
  });
}

/* A short "when" for a list row: "just now", "5 min ago", "3 h ago",
 * "Yesterday", a weekday within the week, else the local date (with the
 * year when it is not `now`'s). `now` defaults to the server's clock. */
export function relativeTime(iso: string, now: Date = new Date(serverNow())): string {
  const then = parseTimestamp(iso);
  const minutes = Math.floor((now.getTime() - then.getTime()) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  if (localDayKey(then) === localDayKey(now)) return `${Math.floor(minutes / 60)} h ago`;
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
  if (then >= yesterday) return "Yesterday";
  const weekAgo = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 6);
  if (then >= weekAgo) return then.toLocaleDateString(undefined, { weekday: "short" });
  return then.toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    ...(then.getFullYear() === now.getFullYear() ? {} : { year: "numeric" }),
  });
}
