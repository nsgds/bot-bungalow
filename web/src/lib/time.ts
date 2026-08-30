/* Backend timestamps are UTC; ISO strings without an explicit offset must not
 * be parsed as local time. */
export function parseTimestamp(iso: string): Date {
  return new Date(/[zZ]$|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`);
}

export function localTimeLabel(iso: string): string {
  return parseTimestamp(iso).toLocaleString();
}

/* M1.9 (audit D9): the elapsed timer used to measure the server-issued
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
