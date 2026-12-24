/* The signed-in user's activity across all their projects, live: which
 * chats have a reply running (the user's own from any device, or an
 * automatic one) and for whom, which have something new since the owner
 * last saw them, what waits in each, and each project's automatic work
 * (the reply running, how many wait and why, pauses, what needs the user).
 * The shell opens it whenever Project Mode is on for the user, in either
 * view; the sidebar, the project page, the mode menu and the open chat
 * read it. Kept in the main bundle and small, like uploadStatus.
 *
 * One connection per tab: fetch + parseSSE with an AbortController (the
 * house transport), a snapshot as its first frame, then deltas. A dropped
 * connection clears what it showed (no spinner outlives its news) and
 * reconnects with backoff; `resync` and a return to the tab reconnect at
 * once, the new snapshot replacing the old in one step. */

import {
  activityStream,
  ApiError,
  isProjectModeOff,
  type ActivitySnapshot,
  type AutoFor,
  type ChatActivity,
  type Conversation,
  type FeedEvent,
  type PausedChain,
  type ProjectActivity,
  type RunningReply,
  type WaitCause,
} from "./api";
import { nameText, partyName, possessive } from "./mail";
import type { MentionChat } from "./mentions";
import { watchSilence } from "./silence";
import { serverNow } from "./time";
import { filesChanged } from "./uploads.svelte";

export const activity = $state<{
  /* A snapshot has landed on the live connection: absent entries are idle. */
  ready: boolean;
  projects: Record<string, ProjectActivity>;
  chats: Record<string, ChatActivity>;
}>({ ready: false, projects: {}, chats: {} });

/* The chat open on this page and whether the page is visible: its
 * activity is being seen, so it never reads as new here. */
export const viewing = $state<{ chat: string | null; visible: boolean }>({
  chat: null,
  visible: typeof document === "undefined" || document.visibilityState !== "hidden",
});

export function setViewing(chat: string | null): void {
  viewing.chat = chat;
}

function seenHere(chat: string): boolean {
  return viewing.chat === chat && viewing.visible;
}

/* The open chat reported itself seen. */
export function markSeen(chat: string): void {
  const entry = activity.chats[chat];
  if (entry === undefined || !entry.unread) return;
  entry.unread = false;
  prune(chat);
}

/* ---- the wire, made safe ------------------------------------------------- */

/* The feed's vocabulary is bungalow/feed.py's; nothing else is read. */

function object(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
}

function count(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? Math.floor(value) : 0;
}

function text(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function work(value: unknown): AutoFor["kind"] {
  return value === "continuing" || value === "answering" ? value : undefined;
}

/* Whom an automatic reply is for; its kind rides in it (`kind`), or beside
 * it (`work`). */
function autoFor(value: unknown, beside: unknown = undefined): AutoFor | null {
  const raw = object(value);
  if (raw === null) return null;
  const kind = work(raw.kind) ?? work(beside);
  return {
    id: text(raw.id),
    number: typeof raw.number === "number" ? raw.number : null,
    title: text(raw.title),
    ...(kind !== undefined ? { kind } : {}),
  };
}

/* A project's running reply (the snapshot's `running`, or a turn_started):
 * `reply: {n, of}` is its progress; a later word on the same chat keeps
 * what it doesn't repeat. */
function running(value: unknown, prior: RunningReply | null = null): RunningReply | null {
  const raw = object(value);
  const chat = text(raw?.chat);
  if (raw === null || chat === null) return null;
  const reply = object(raw.reply) ?? {};
  const same = prior?.chat === chat ? prior : null;
  const generation = text(raw.generation_id);
  return {
    chat,
    title: text(raw.title) ?? same?.title ?? null,
    ...(generation !== null ? { generation_id: generation } : {}),
    for: autoFor(raw.for, raw.work),
    used: typeof reply.n === "number" ? reply.n : (same?.used ?? 0),
    budget: typeof reply.of === "number" ? reply.of : (same?.budget ?? 0),
    since: text(raw.since) ?? same?.since ?? new Date(serverNow()).toISOString(),
  };
}

/* One entry of `paused` (or a run's route answer, the same shape). */
function pausedChain(raw: Record<string, unknown>): PausedChain | null {
  const chain = text(raw.chain);
  const reason = text(raw.reason);
  if (chain === null || reason === null) return null;
  const out: PausedChain = {
    chain,
    reason,
    first_words: text(raw.first_words) ?? "",
    used: count(raw.used),
    budget: count(raw.budget),
  };
  for (const key of ["changes", "changes_allowed", "seconds"] as const) {
    if (typeof raw[key] === "number") out[key] = raw[key];
  }
  if (typeof raw.hidden === "boolean") out.hidden = raw.hidden;
  const more = count(raw.more);
  if (more > 0) out.more = more;
  return out;
}

/* Why automatic work waits; a cause this client doesn't know reads as none. */
export function waitCause(value: unknown): WaitCause | null {
  return value === "project" || value === "server" || value === "held" ? value : null;
}

function pausedChains(value: unknown): PausedChain[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((chain) => {
    const raw = object(chain);
    return raw === null ? [] : (pausedChain(raw) ?? []);
  });
}

function projectActivity(value: unknown): ProjectActivity {
  const raw = object(value) ?? {};
  return {
    running: running(raw.running),
    queued: count(raw.queued),
    cause: waitCause(raw.cause),
    paused: pausedChains(raw.paused),
    auto_paused: text(raw.auto_paused),
    needs_you: count(raw.needs_you),
    key_until: text(raw.key_until),
  };
}

function replyKind(value: unknown): ChatActivity["kind"] {
  return value === "compaction" || value === "send" ? value : null;
}

function chatActivity(value: unknown): ChatActivity | null {
  const raw = object(value);
  if (raw === null) return null;
  const busy = raw.busy === "auto" || raw.busy === "user" ? raw.busy : null;
  return {
    project: text(raw.project),
    busy,
    kind: busy === null ? null : replyKind(raw.kind),
    generation_id: busy === null ? null : text(raw.generation_id),
    for: busy === "auto" ? autoFor(raw.for, raw.work) : null,
    unread: raw.unread === true,
    waiting_requests: count(raw.waiting_requests),
    waiting_answers: count(raw.waiting_answers),
  };
}

/* The snapshot as the store keeps it: projects and chats keyed by id. */
export function normalizeSnapshot(value: Record<string, unknown>): ActivitySnapshot {
  const projects: Record<string, ProjectActivity> = {};
  const chats: Record<string, ChatActivity> = {};
  for (const [id, row] of Object.entries(object(value.projects) ?? {})) projects[id] = projectActivity(row);
  for (const [id, row] of Object.entries(object(value.chats) ?? {})) {
    const normal = chatActivity(row);
    if (normal !== null) chats[id] = normal;
  }
  return { projects, chats };
}

/* Until when an encrypted project's key stays on the server for its
 * automatic replies, as a local time (with the day when not today); null
 * while it doesn't. */
export function keyHeldUntil(projectId: string): string | null {
  const at = activity.projects[projectId]?.key_until;
  if (typeof at !== "string") return null;
  const when = new Date(at);
  if (Number.isNaN(when.getTime())) return null;
  const time = when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return when.toDateString() === new Date().toDateString()
    ? time
    : `${when.toLocaleDateString([], { weekday: "short" })} ${time}`;
}

/* ---- the reducer ----------------------------------------------------------- */

function emptyProject(): ProjectActivity {
  return { running: null, queued: 0, cause: null, paused: [], auto_paused: null, needs_you: 0, key_until: null };
}

function project(id: string): ProjectActivity {
  activity.projects[id] ??= emptyProject();
  return activity.projects[id];
}

function chat(id: string, owner: string | null): ChatActivity {
  activity.chats[id] ??= {
    project: owner,
    busy: null,
    kind: null,
    generation_id: null,
    for: null,
    unread: false,
    waiting_requests: 0,
    waiting_answers: 0,
  };
  const entry = activity.chats[id];
  if (owner !== null) entry.project = owner;
  return entry;
}

/* Idle entries go, so the store grows with activity, never with chats. */
function prune(chatKey: string | null, projectKey: string | null = null): void {
  if (chatKey !== null) {
    const entry = activity.chats[chatKey];
    if (
      entry !== undefined &&
      entry.busy === null &&
      !entry.unread &&
      entry.waiting_requests === 0 &&
      entry.waiting_answers === 0
    ) {
      delete activity.chats[chatKey];
    }
  }
  if (projectKey !== null) {
    const entry = activity.projects[projectKey];
    if (
      entry !== undefined &&
      entry.running === null &&
      entry.queued === 0 &&
      entry.paused.length === 0 &&
      entry.auto_paused === null &&
      entry.needs_you === 0 &&
      entry.key_until === null
    ) {
      delete activity.projects[projectKey];
    }
  }
}

export function applyEvent(event: FeedEvent): void {
  const raw = event as unknown as Record<string, unknown>;
  switch (event.type) {
    case "snapshot": {
      const next = normalizeSnapshot(raw);
      for (const key of Object.keys(activity.projects)) if (!(key in next.projects)) delete activity.projects[key];
      for (const key of Object.keys(activity.chats)) if (!(key in next.chats)) delete activity.chats[key];
      Object.assign(activity.projects, next.projects);
      Object.assign(activity.chats, next.chats);
      if (viewing.chat !== null && viewing.visible && activity.chats[viewing.chat] !== undefined) {
        activity.chats[viewing.chat].unread = false;
        prune(viewing.chat);
      }
      activity.ready = true;
      return;
    }
    case "turn_started": {
      const entry = chat(event.chat, event.project);
      entry.busy = event.origin === "auto" ? "auto" : "user";
      entry.kind = replyKind(event.kind);
      entry.generation_id = text(event.generation_id);
      entry.for = entry.busy === "auto" ? autoFor(event.for, event.work) : null;
      if (entry.busy === "auto" && event.project !== null) {
        const owner = project(event.project);
        owner.running = running(raw, owner.running);
      }
      return;
    }
    case "turn_ended": {
      /* Whether it left something new is the server's word (its `chat`
       * event after the turn), never guessed from the outcome here. */
      const entry = activity.chats[event.chat];
      if (entry !== undefined) {
        entry.busy = null;
        entry.kind = null;
        entry.generation_id = null;
        entry.for = null;
      }
      const owner = event.project === null ? undefined : activity.projects[event.project];
      if (owner?.running?.chat === event.chat) owner.running = null;
      prune(event.chat, event.project);
      return;
    }
    case "chat": {
      const entry = chat(event.chat, event.project);
      entry.unread = event.unread === true && !seenHere(event.chat);
      entry.waiting_requests = count(event.waiting_requests);
      entry.waiting_answers = count(event.waiting_answers);
      prune(event.chat);
      return;
    }
    case "project": {
      const owner = project(event.project);
      owner.auto_paused = text(event.auto_paused);
      owner.paused = pausedChains(event.paused);
      owner.needs_you = count(event.needs_you);
      owner.key_until = text(event.key_until);
      prune(null, event.project);
      return;
    }
    case "queue": {
      const owner = project(event.project);
      owner.queued = count(event.queued);
      owner.cause = owner.queued > 0 ? waitCause(event.cause) : null;
      prune(null, event.project);
      return;
    }
    case "files":
      filesChanged(event.project);
      return;
    case "locked":
      /* The shell reads the project again. */
      return;
    case "resync":
      /* The connection loop reconnects; the snapshot replaces everything. */
      return;
  }
}

/* A paused run's route answered (allow, resume, hide: the run as the
 * feed's `paused` lists it): still paused, it shows as the server gave it;
 * running again (`reason` null), it goes. The feed's `project` event
 * confirms it. */
export function applyChainAnswer(projectKey: string, answer: unknown): void {
  const raw = object(answer);
  const chainKey = text(raw?.chain);
  if (raw === null || chainKey === null) return;
  const owner = activity.projects[projectKey];
  const at = owner?.paused.findIndex((item) => item.chain === chainKey) ?? -1;
  if (raw.reason === null) {
    if (owner !== undefined && at >= 0) owner.paused.splice(at, 1);
    prune(null, projectKey);
    return;
  }
  const next = pausedChain(raw);
  if (next === null) return;
  /* What Allow adds is the server's current limit, the same for every run. */
  if (!("more" in raw) && owner !== undefined && at >= 0 && owner.paused[at].more != null) {
    next.more = owner.paused[at].more;
  }
  const target = project(projectKey);
  if (at >= 0) target.paused[at] = next;
  else target.paused.push(next);
}

/* The project-wide Stop or Resume answered: `auto_paused` as it says, and
 * the runs a Resume took on (`resumed`) gone. */
export function applyProjectAnswer(projectKey: string, answer: unknown): void {
  const raw = object(answer);
  if (raw === null || !("auto_paused" in raw)) return;
  const stopped = text(raw.auto_paused);
  if (stopped !== null) {
    project(projectKey).auto_paused = stopped;
    return;
  }
  const owner = activity.projects[projectKey];
  if (owner === undefined) return;
  const resumed = new Set(Array.isArray(raw.resumed) ? raw.resumed.filter((key) => typeof key === "string") : []);
  owner.auto_paused = null;
  owner.paused = owner.paused.filter((item) => !resumed.has(item.chain));
  prune(null, projectKey);
}

/* A project the user deleted: what the feed showed for it and its chats
 * goes with it. */
export function forgetProject(projectKey: string): void {
  delete activity.projects[projectKey];
  for (const [key, entry] of Object.entries(activity.chats)) {
    if (entry.project === projectKey) delete activity.chats[key];
  }
}

/* Forget everything shown (the connection that showed it is gone). */
export function clearActivity(): void {
  for (const key of Object.keys(activity.projects)) delete activity.projects[key];
  for (const key of Object.keys(activity.chats)) delete activity.chats[key];
  activity.ready = false;
}

/* ---- listeners -------------------------------------------------------------- */

const listeners = new Set<(event: FeedEvent) => void>();

/* Told every event after the store applied it (a snapshot included).
 * Returns the unregister. */
export function onFeedEvent(listener: (event: FeedEvent) => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/* One event off the wire: applied, then told to every listener. */
export function deliverFeedEvent(event: FeedEvent): void {
  applyEvent(event);
  for (const listener of [...listeners]) {
    try {
      listener(event);
    } catch {
      /* one listener's fault is not the feed's */
    }
  }
}

/* ---- the connection ------------------------------------------------------------ */

/* Backoff after a connection ends by itself: 1 s, doubling, at most 30 s;
 * reset once a connection proves itself (a delta after its snapshot, or
 * living past RESYNC_FLOOR_MS), so a snapshot followed by a quick resync
 * still backs off. */
export const RECONNECT_MIN_MS = 1_000;
export const RECONNECT_MAX_MS = 30_000;
/* A resync on a connection younger than this backs off instead of
 * reconnecting at once, so a server that keeps dropping us can't spin. */
const RESYNC_FLOOR_MS = 2_000;

let started = false;
let controller: AbortController | null = null;
let retryTimer: ReturnType<typeof setTimeout> | null = null;
let attempt = 0;

function clearRetry(): void {
  if (retryTimer !== null) clearTimeout(retryTimer);
  retryTimer = null;
}

function retryLater(): void {
  clearRetry();
  const delay = Math.min(RECONNECT_MAX_MS, RECONNECT_MIN_MS * 2 ** attempt);
  attempt += 1;
  retryTimer = setTimeout(() => {
    retryTimer = null;
    void connect();
  }, delay);
}

async function connect(): Promise<void> {
  clearRetry();
  controller?.abort();
  const mine = new AbortController();
  controller = mine;
  const opened = Date.now();
  let ending: "closed" | "resync" | "refused" = "closed";
  let snapshotSeen = false;
  const silence = watchSilence(() => mine.abort(), true);
  try {
    for await (const event of activityStream(mine.signal, silence.heard)) {
      if (controller !== mine) return;
      if (event.type === "snapshot") snapshotSeen = true;
      else if (event.type !== "resync") attempt = 0;
      deliverFeedEvent(event);
      if (event.type === "resync") {
        ending = "resync";
        break;
      }
    }
  } catch (cause) {
    if (controller !== mine) return;
    /* Project Mode off (the shell is told and closes the feed), or no feed
     * on this server: nothing to retry. */
    if (isProjectModeOff(cause) || (cause instanceof ApiError && [401, 403, 404].includes(cause.status))) {
      ending = "refused";
    }
  } finally {
    silence.stop();
  }
  if (controller !== mine) return;
  mine.abort();
  controller = null;
  if (!started) return;
  if (snapshotSeen && Date.now() - opened >= RESYNC_FLOOR_MS) attempt = 0;
  /* Dropped on purpose by a healthy server: the next snapshot replaces
   * what is shown in one step. */
  if (ending === "resync" && Date.now() - opened >= RESYNC_FLOOR_MS) {
    void connect();
    return;
  }
  /* Dead without a word: opened again at once, the marks kept for that one
   * attempt. It is the next snapshot, or its silence, that changes them. */
  if (silence.ended && snapshotSeen) {
    void connect();
    return;
  }
  clearActivity();
  if (ending !== "refused") retryLater();
}

function onVisibility(): void {
  const visible = document.visibilityState !== "hidden";
  const returned = visible && !viewing.visible;
  viewing.visible = visible;
  if (!visible || !started) return;
  if (returned) {
    const chatKey = viewing.chat;
    if (chatKey !== null) markSeen(chatKey);
    /* Deltas may have been lost while away (a phone drops idle sockets
     * silently): a fresh connection's snapshot replaces what is shown. */
    attempt = 0;
    void connect();
  }
}

/* Reads everything again now (a fresh snapshot, replacing what is shown):
 * an action found that the state had already moved on. */
export function refreshFeed(): void {
  if (!started) return;
  attempt = 0;
  void connect();
}

/* Opens the feed (again, if it was closed). Idempotent while open. */
export function startFeed(): void {
  if (started) return;
  started = true;
  attempt = 0;
  viewing.visible = document.visibilityState !== "hidden";
  document.addEventListener("visibilitychange", onVisibility);
  void connect();
}

/* Closes it and forgets what it showed. */
export function stopFeed(): void {
  if (!started) return;
  started = false;
  document.removeEventListener("visibilitychange", onVisibility);
  clearRetry();
  controller?.abort();
  controller = null;
  clearActivity();
}

export function feedOpen(): boolean {
  return started;
}

/* ---- what the pages read ------------------------------------------------------- */

/* A chat row's mark: a reply running (and whose), or new activity; null
 * when neither. The chat open and visible here never reads as new. */
export function chatMark(chatKey: string): {
  busy: "user" | "auto" | null;
  kind?: ChatActivity["kind"];
  for: AutoFor | null;
  unread: boolean;
} | null {
  const entry = activity.chats[chatKey];
  if (entry === undefined) return null;
  const unread = entry.unread && !seenHere(chatKey);
  if (entry.busy === null && !unread) return null;
  return { busy: entry.busy, kind: entry.kind ?? null, for: entry.for, unread };
}

/* The words a row's mark stands for, after its title ("Planner, answering"). */
export function markWords(mark: ReturnType<typeof chatMark>): string | null {
  if (mark === null) return null;
  if (mark.busy === "auto") return mark.for?.kind === "continuing" ? "reading an answer" : "answering";
  if (mark.busy === "user") return mark.kind === "compaction" ? "compacting" : "replying";
  return mark.unread ? "new activity" : null;
}

/* What waits in a chat, live once the feed has a snapshot (an absent entry
 * waits on nothing), else the list's static counts. */
export function liveWaiting(
  row: Pick<Conversation, "id" | "waiting_requests" | "waiting_answers">,
): Pick<Conversation, "waiting_requests" | "waiting_answers"> {
  if (!activity.ready) return row;
  const entry = activity.chats[row.id];
  return { waiting_requests: entry?.waiting_requests ?? 0, waiting_answers: entry?.waiting_answers ?? 0 };
}

/* What waits for the user in one project: every chat's questions to
 * answer and answers waiting, live once the feed has a snapshot. Before
 * that, `rows` (the project's chat list, when known) gives the static
 * counts; without them, 0. */
export function projectWaiting(
  projectId: string,
  rows: readonly Pick<Conversation, "id" | "waiting_requests" | "waiting_answers">[] | null = null,
): number {
  if (activity.ready) {
    let total = 0;
    for (const entry of Object.values(activity.chats)) {
      if (entry.project === projectId) total += entry.waiting_requests + entry.waiting_answers;
    }
    return total;
  }
  let total = 0;
  for (const row of rows ?? []) total += count(row.waiting_requests) + count(row.waiting_answers);
  return total;
}

function forName(target: AutoFor | null, chats: readonly MentionChat[] | null): string | null {
  if (target === null || (target.title === null && target.number === null)) return null;
  return nameText(partyName(target, chats));
}

/* "Answering Planner's question" / "Reading Researcher's answer": who an
 * automatic reply is for, as its chat says it. */
export function holderText(target: AutoFor | null, chats: readonly MentionChat[] | null = null): string {
  const name = forName(target, chats);
  if (target?.kind === "continuing") return name === null ? "Reading an answer" : `Reading ${possessive(name)} answer`;
  return name === null ? "Answering a question" : `Answering ${possessive(name)} question`;
}

/* The status voice of a project's automatic replies, for the shell's
 * live region (mounted whenever one of the project's pages is open, so a
 * change is voiced even as the bar appears): who is answering whom, and
 * whether they are paused or stopped — never the clock. */
export function activityAnnouncement(projectKey: string | null, chats: readonly MentionChat[] | null = null): string {
  const entry = projectKey === null ? undefined : activity.projects[projectKey];
  if (entry === undefined) return "";
  const parts: string[] = [];
  const run = entry.running;
  if (run !== null) {
    const listed = chats?.find((row) => row.id === run.chat);
    const name = nameText(
      partyName({ id: run.chat, number: listed?.project_number ?? null, title: listed?.title ?? run.title ?? null }, chats),
    );
    const target = forName(run.for, chats);
    parts.push(
      target === null
        ? `${name} is replying automatically.`
        : run.for?.kind === "continuing"
          ? `${name} is reading ${possessive(target)} answer.`
          : `${name} is answering ${target}.`,
    );
  }
  if (entry.auto_paused !== null) parts.push("Automatic replies are stopped in this project.");
  else if (entry.paused.length > 0) parts.push("Automatic replies paused.");
  return parts.join(" ");
}

function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

/* A project card's activity line: the automatic reply running (named by
 * its chat when the feed names it, else by whom it is for), how many wait,
 * and whether anything is paused or needs the user; null when the project
 * has no automatic work. */
export function projectLine(projectKey: string): string | null {
  const entry = activity.projects[projectKey];
  if (entry === undefined) return null;
  const parts: string[] = [];
  if (entry.running !== null) {
    const name = entry.running.title ?? null;
    const continuing = entry.running.for?.kind === "continuing";
    parts.push(
      name === null ? holderText(entry.running.for) : `${name} is ${continuing ? "reading an answer" : "answering"}`,
    );
  }
  if (entry.queued > 0) parts.push(`${entry.queued} waiting`);
  if (entry.auto_paused !== null || entry.paused.length > 0) parts.push("paused, needs you");
  if (entry.needs_you > 0) parts.push(plural(entry.needs_you, "needs you", "need you"));
  return parts.length === 0 ? null : parts.join(" · ");
}

/* Across the user's projects, for the mode menu: projects with an
 * automatic reply running, projects paused, and questions that need the
 * user. */
export function modeActivity(): { running: number; paused: number; needsYou: number; total: number } {
  let runningCount = 0;
  let paused = 0;
  let needsYou = 0;
  for (const entry of Object.values(activity.projects)) {
    if (entry.running !== null) runningCount += 1;
    if (entry.auto_paused !== null || entry.paused.length > 0) paused += 1;
    needsYou += entry.needs_you;
  }
  return { running: runningCount, paused, needsYou, total: runningCount + paused + needsYou };
}

/* "1 running · 1 needs you"; null with nothing to say. */
export function modeActivityText(counts: ReturnType<typeof modeActivity>): string | null {
  const parts: string[] = [];
  if (counts.running > 0) parts.push(`${counts.running} running`);
  if (counts.paused > 0) parts.push(`${counts.paused} paused`);
  if (counts.needsYou > 0) parts.push(plural(counts.needsYou, "needs you", "need you"));
  return parts.length === 0 ? null : parts.join(" · ");
}
