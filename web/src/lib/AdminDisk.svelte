<script lang="ts">
  import { onDestroy, onMount, tick } from "svelte";
  import {
    api,
    ApiError,
    type CleanupMode,
    type CleanupPreview,
    type CleanupResult,
    type DiskFigures,
    type DiskUser,
    type JanitorRun,
    type Me,
    type StrayReview,
  } from "./api";
  import { formatSize } from "./attachments";
  import { describeApiError, detailMessage, isPlainObject } from "./format";
  import { relativeTime } from "./time";

  /* '/admin/disk': space by person (sizes only), the app-wide figures, the
   * two inactivity cleanups and the janitor's tools. The server 403s every
   * route for non-admins; the check here only avoids a page that would fail.
   * Every action button is aria-disabled while any action runs, never
   * disabled: a browser drops focus from a control the moment it is. */
  let { me }: { me: Me } = $props();

  const MODES: CleanupMode[] = ["simple", "project"];
  const DEBOUNCE_MS = 300;
  const DEFAULT_DAYS = 90;
  const MAX_DAYS = 3650;
  const MAX_PEOPLE = 500;

  let disk = $state<DiskFigures | null>(null);
  let loadError = $state<string | null>(null);
  let refreshError = $state<string | null>(null);
  let destroyed = false;

  type Busy = CleanupMode | "janitor" | "cache" | "strays";
  let busy = $state<Busy | null>(null);

  let cacheOutcome = $state<string | null>(null);
  let cacheError = $state<string | null>(null);
  let janitorOutcome = $state<string | null>(null);
  let janitorError = $state<string | null>(null);

  let strays = $state<StrayReview | null>(null);
  let straysAsked = 0;
  let straysError = $state<string | null>(null);
  let strayOutcome = $state<string | null>(null);
  let strayError = $state<string | null>(null);
  let straysHeading = $state<HTMLElement | null>(null);

  interface CleanupForm {
    chosen: string[];
    days: string;
    /* A preview is due or out: the visible line says so, the live one
     * keeps the last settled value. */
    pending: boolean;
    /* The last settled answer and what it was asked for; the confirm and
     * the cleanup use exactly these. */
    preview: (CleanupPreview & { uids: string[]; days: number }) | null;
    line: string;
    /* What the live region says: `line` once it has settled. */
    live: string;
    outcome: string | null;
    error: string | null;
  }

  function newForm(): CleanupForm {
    return {
      chosen: [],
      days: String(DEFAULT_DAYS),
      pending: false,
      preview: null,
      line: "Choose at least one person.",
      live: "Choose at least one person.",
      outcome: null,
      error: null,
    };
  }

  let forms = $state<Record<CleanupMode, CleanupForm>>({ simple: newForm(), project: newForm() });
  /* Bumped by every change: an answer to an older request is dropped. */
  const asked: Record<CleanupMode, number> = { simple: 0, project: 0 };
  const timers: Record<CleanupMode, ReturnType<typeof setTimeout> | undefined> = {
    simple: undefined,
    project: undefined,
  };

  const WORDS: Record<CleanupMode, { title: string; button: string; one: string; many: string; counts: string }> = {
    simple: {
      title: "Clean up Simple Mode",
      button: "Delete idle chats…",
      one: "chat",
      many: "chats",
      counts: "Messages sent and answered, and renaming, count; opening a chat doesn't.",
    },
    project: {
      title: "Clean up Project Mode",
      button: "Delete idle projects…",
      one: "project",
      many: "projects",
      counts:
        "Messages in any of its chats, renaming it or its chats, deleting a chat, and any change to its files (upload, move, rename, delete, restore, new folder) count; opening, previewing and downloading don't.",
    },
  };

  onMount(() => {
    if (me.is_admin) void load();
  });

  onDestroy(() => {
    destroyed = true;
    for (const mode of MODES) clearTimeout(timers[mode]);
  });

  async function load(): Promise<void> {
    try {
      disk = await api.admin.disk.get();
    } catch (cause) {
      loadError = describeApiError(cause, "Could not load the disk figures");
      return;
    }
    if (disk.app.janitor_brake) void loadStrays();
  }

  /* After every action: the figures again, selections pruned to the people
   * still listed (a pruned form asks again), and the strays while paused.
   * Nothing here moves focus. */
  async function refresh(): Promise<void> {
    let fresh: DiskFigures;
    try {
      fresh = await api.admin.disk.get();
    } catch (cause) {
      if (!destroyed) refreshError = describeApiError(cause, "Could not refresh the figures");
      return;
    }
    if (destroyed) return;
    refreshError = null;
    disk = fresh;
    const listed = new Set(fresh.users.map((user) => user.uid));
    for (const mode of MODES) {
      const kept = forms[mode].chosen.filter((uid) => listed.has(uid));
      if (kept.length !== forms[mode].chosen.length) {
        forms[mode].chosen = kept;
        schedule(mode);
      }
    }
    if (fresh.app.janitor_brake) void loadStrays();
    else strays = null;
  }

  async function loadStrays(): Promise<void> {
    const mine = ++straysAsked;
    try {
      const review = await api.admin.disk.strays();
      if (mine !== straysAsked || destroyed) return;
      strays = review;
      straysError = null;
    } catch (cause) {
      if (mine === straysAsked && !destroyed) {
        straysError = describeApiError(cause, "Could not count the stray files");
      }
    }
  }

  function plural(count: number, one: string, many: string): string {
    return `${count} ${count === 1 ? one : many}`;
  }

  /* "a", "a and b", "a, b and c". */
  function listed(parts: string[]): string {
    if (parts.length <= 1) return parts.join("");
    return `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`;
  }

  /* Usernames two listed people share, which then show their uid. */
  const sharedNames = $derived.by(() => {
    const seen = new Set<string>();
    const shared = new Set<string>();
    for (const user of disk?.users ?? []) {
      if (seen.has(user.username)) shared.add(user.username);
      seen.add(user.username);
    }
    return shared;
  });

  function nameOf(uid: string): string {
    const user = disk?.users.find((row) => row.uid === uid);
    if (user === undefined) return uid;
    return sharedNames.has(user.username) ? `${user.username} (${user.uid})` : user.username;
  }

  /* Only people with something matched; past three, "and N others". */
  function whose(uids: string[]): string {
    const names = uids.map(nameOf);
    if (names.length <= 3) return listed(names);
    const rest = names.length - 3;
    return `${names.slice(0, 3).join(", ")} and ${plural(rest, "other", "others")}`;
  }

  function cacheLine(app: DiskFigures["app"]): string {
    return app.cache_measured_at === null
      ? "not measured yet"
      : `${formatSize(app.cache_bytes)} (measured ${relativeTime(app.cache_measured_at)})`;
  }

  function copiesLine(app: DiskFigures["app"]): string {
    return app.copies_bytes === null ? "not measured yet" : formatSize(app.copies_bytes);
  }

  function figureLine(preview: CleanupPreview): string {
    return preview.count === 0 ? "Nothing matches." : `Frees about ${formatSize(preview.bytes)}.`;
  }

  function parseDays(raw: string): number | null {
    const text = raw.trim();
    if (!/^\d+$/.test(text)) return null;
    const days = Number(text);
    return days >= 1 && days <= MAX_DAYS ? days : null;
  }

  /* The selected uids in the table's order. */
  function chosenInOrder(mode: CleanupMode): string[] {
    const chosen = new Set(forms[mode].chosen);
    return (disk?.users ?? []).filter((user) => chosen.has(user.uid)).map((user) => user.uid);
  }

  /* Any change to a form: its figure is asked again once the changes stop.
   * A line that needs no asking shows at once but is announced only then. */
  function schedule(mode: CleanupMode): void {
    const form = forms[mode];
    asked[mode] += 1;
    clearTimeout(timers[mode]);
    const days = parseDays(form.days);
    const mine = asked[mode];
    const settle = (line: string) => {
      form.pending = false;
      form.preview = null;
      form.line = line;
      timers[mode] = setTimeout(() => {
        if (mine === asked[mode]) form.live = line;
      }, DEBOUNCE_MS);
    };
    if (form.chosen.length === 0) return settle("Choose at least one person.");
    if (form.chosen.length > MAX_PEOPLE) return settle(`Choose at most ${MAX_PEOPLE} people at a time.`);
    if (days === null) return settle(`Enter a number of days from 1 to ${MAX_DAYS}.`);
    form.pending = true;
    const uids = chosenInOrder(mode);
    timers[mode] = setTimeout(() => void askPreview(mode, mine, uids, days), DEBOUNCE_MS);
  }

  async function askPreview(mode: CleanupMode, mine: number, uids: string[], days: number): Promise<void> {
    let answer: CleanupPreview;
    try {
      answer = await api.admin.disk.preview(mode, uids, days);
    } catch (cause) {
      if (mine !== asked[mode] || destroyed) return;
      forms[mode].pending = false;
      forms[mode].preview = null;
      forms[mode].line = describeApiError(cause, "Could not work out what this frees");
      forms[mode].live = forms[mode].line;
      return;
    }
    if (mine !== asked[mode] || destroyed) return;
    forms[mode].pending = false;
    forms[mode].preview = { ...answer, uids, days };
    forms[mode].line = figureLine(answer);
    forms[mode].live = forms[mode].line;
  }

  function edited(mode: CleanupMode): void {
    forms[mode].outcome = null;
    forms[mode].error = null;
    schedule(mode);
  }

  function toggle(mode: CleanupMode, uid: string, on: boolean): void {
    const rest = forms[mode].chosen.filter((chosen) => chosen !== uid);
    forms[mode].chosen = on ? [...rest, uid] : rest;
    edited(mode);
  }

  function chooseAll(mode: CleanupMode, all: boolean): void {
    forms[mode].chosen = all ? (disk?.users ?? []).map((user) => user.uid) : [];
    edited(mode);
  }

  function setDays(mode: CleanupMode, raw: string): void {
    forms[mode].days = raw;
    edited(mode);
  }

  function canDelete(mode: CleanupMode): boolean {
    const form = forms[mode];
    return busy === null && !form.pending && form.preview !== null && form.preview.count > 0;
  }

  function question(mode: CleanupMode, preview: NonNullable<CleanupForm["preview"]>): string {
    const words = WORDS[mode];
    const count = preview.count;
    const people = preview.uids_matched.length > 0 ? preview.uids_matched : preview.uids;
    const inThem = mode === "project" ? `, with every chat and file in ${count === 1 ? "it" : "them"}` : "";
    const idle = count === 1 ? "It has had no interaction" : "None has had any interaction";
    return (
      `Delete ${plural(count, words.one, words.many)} belonging to ${whose(people)}${inThem}? ` +
      `${idle} in ${plural(preview.days, "day", "days")} or more. ` +
      `This frees about ${formatSize(preview.bytes)} and can't be undone.`
    );
  }

  function report(mode: CleanupMode, result: CleanupResult): string {
    const words = WORDS[mode];
    const parts: string[] = [];
    if (result.deleted === 0) {
      parts.push("Nothing was deleted.");
    } else {
      parts.push(`Deleted ${plural(result.deleted, words.one, words.many)}.`);
      const previews =
        result.preview_bytes > 0 ? ` plus ${formatSize(result.preview_bytes)} of previews` : "";
      parts.push(`Freed about ${formatSize(result.bytes_freed)}${previews}.`);
    }
    if (result.kept_in_use === 1) parts.push("1 was in use and was kept.");
    else if (result.kept_in_use > 1) parts.push(`${result.kept_in_use} were in use and were kept.`);
    return parts.join(" ");
  }

  /* A structured refusal: `detail: {error, message, figures?}`. */
  function refusalOf(cause: unknown): { error: string; message: string | null; figures: unknown } | null {
    if (!(cause instanceof ApiError) || !isPlainObject(cause.detail)) return null;
    const detail = cause.detail;
    if (typeof detail.error !== "string") return null;
    return { error: detail.error, message: detailMessage(detail), figures: detail.figures };
  }

  function isPreview(value: unknown): value is CleanupPreview {
    return (
      isPlainObject(value) &&
      typeof value.cutoff === "string" &&
      typeof value.count === "number" &&
      typeof value.bytes === "number" &&
      Array.isArray(value.uids_matched)
    );
  }

  async function runCleanup(mode: CleanupMode): Promise<void> {
    const form = forms[mode];
    const preview = form.preview;
    if (!canDelete(mode) || preview === null) return;
    form.outcome = null;
    form.error = null;
    if (!confirm(question(mode, preview))) return;
    busy = mode;
    let changed = false;
    try {
      const result = await api.admin.disk.cleanup(mode, preview.uids, preview.cutoff, preview.count);
      form.outcome = report(mode, result);
    } catch (cause) {
      const refusal = refusalOf(cause);
      const figures = refusal?.error === "changed" ? refusal.figures : null;
      if (isPreview(figures)) {
        /* Never retried: the admin confirms the new figures themselves. */
        changed = true;
        asked[mode] += 1;
        clearTimeout(timers[mode]);
        form.pending = false;
        form.preview = { ...figures, uids: preview.uids, days: preview.days };
        form.line = figureLine(figures);
        form.live = form.line;
        form.error = `${refusal?.message ?? "More matches than when you confirmed."} The figures are updated: check them and delete again.`;
      } else {
        form.error = describeApiError(cause, "The cleanup failed");
      }
    } finally {
      busy = null;
    }
    for (const each of MODES) if (!(changed && each === mode)) schedule(each);
    await refresh();
  }

  function janitorLine(run: JanitorRun): string {
    const jobs = run.report;
    const parts: string[] = [];
    const add = (job: { count: number; bytes: number }, one: string, many: string) => {
      if (job.count > 0) parts.push(`${plural(job.count, one, many)} (${formatSize(job.bytes)})`);
    };
    add(jobs.unsent_uploads, "unsent upload", "unsent uploads");
    add(jobs.partial_files, "temporary file", "temporary files");
    add(jobs.abandoned_uploads, "abandoned upload", "abandoned uploads");
    add(jobs.strays_removed, "stray file", "stray files");
    add(
      {
        count: jobs.previews_removed.count + jobs.previews_evicted.count,
        bytes: jobs.previews_removed.bytes + jobs.previews_evicted.bytes,
      },
      "preview",
      "previews",
    );
    add(jobs.copies_removed, "unused attachment copy", "unused attachment copies");
    const line = parts.length === 0 ? "Nothing to remove." : `Removed ${listed(parts)}.`;
    if (jobs.strays_held.count === 0) return line;
    const held = plural(jobs.strays_held.count, "stray file", "stray files");
    return `${line} Kept ${held} (${formatSize(jobs.strays_held.bytes)}): the hourly cleanup has paused itself.`;
  }

  async function runJanitor(): Promise<void> {
    if (busy !== null) return;
    janitorOutcome = null;
    janitorError = null;
    busy = "janitor";
    try {
      janitorOutcome = janitorLine(await api.admin.disk.janitor());
    } catch (cause) {
      janitorError = describeApiError(cause, "The cleanup did not run");
    } finally {
      busy = null;
    }
    await refresh();
  }

  async function clearCache(): Promise<void> {
    if (busy !== null || disk === null) return;
    cacheOutcome = null;
    cacheError = null;
    busy = "cache";
    try {
      const result = await api.admin.disk.clearCache();
      disk.app.cache_bytes = result.cache_bytes;
      cacheOutcome =
        result.removed_bytes > 0 ? `Removed ${formatSize(result.removed_bytes)} of previews.` : "Nothing to remove.";
    } catch (cause) {
      cacheError = describeApiError(cause, "Could not clear the preview cache");
    } finally {
      busy = null;
    }
    await refresh();
  }

  function isStrayFigures(value: unknown): value is Pick<StrayReview, "files" | "bytes" | "all_files"> {
    return (
      isPlainObject(value) &&
      typeof value.files === "number" &&
      typeof value.bytes === "number" &&
      typeof value.all_files === "number"
    );
  }

  async function removeStrays(): Promise<void> {
    if (busy !== null || strays === null || strays.files === 0) return;
    const { files, bytes } = strays;
    strayOutcome = null;
    strayError = null;
    if (
      !confirm(
        `Remove ${plural(files, "stored file", "stored files")} (${formatSize(bytes)}) that no database row names? This can't be undone.`,
      )
    ) {
      return;
    }
    busy = "strays";
    try {
      const result = await api.admin.disk.removeStrays(files, bytes);
      strayOutcome = `Removed ${plural(result.removed, "file", "files")} (${formatSize(result.bytes)}).`;
    } catch (cause) {
      const refusal = refusalOf(cause);
      if (refusal?.error === "changed" && isStrayFigures(refusal.figures)) {
        strays = { paused: true, ...refusal.figures };
        strayError = `${refusal.message ?? "The stray files have changed."} The figures are updated: check them and remove again.`;
      } else {
        strayError = describeApiError(cause, "Could not remove the stray files");
      }
    } finally {
      busy = null;
    }
    await refresh();
    /* The button goes with the pause (the section stays for what it said):
     * focus it held goes to the heading. */
    await tick();
    if (document.activeElement === null || document.activeElement === document.body) {
      straysHeading?.focus({ preventScroll: true });
    }
  }
</script>

{#snippet who(user: DiskUser)}
  <span class="who">
    <span class="name">{user.username}</span>
    {#if sharedNames.has(user.username)}<span class="meta">{user.uid}</span>{/if}
  </span>
{/snippet}

{#snippet cleanupForm(mode: CleanupMode, figures: DiskFigures)}
  {@const form = forms[mode]}
  {@const words = WORDS[mode]}
  {@const locked = busy !== null}
  <form
    class="cleanup {mode}"
    aria-labelledby="cleanup-{mode}-title"
    onsubmit={(event) => event.preventDefault()}
  >
    <h2 id="cleanup-{mode}-title">{words.title}</h2>
    <fieldset class="people" disabled={locked}>
      <legend>People</legend>
      {#if figures.users.length === 0}
        <p class="hint">Nobody has anything stored.</p>
      {:else}
        <div class="choose">
          <button type="button" class="secondary small" onclick={() => chooseAll(mode, true)}>All</button>
          <button type="button" class="secondary small" onclick={() => chooseAll(mode, false)}>None</button>
        </div>
        <div class="boxes">
          {#each figures.users as user (user.uid)}
            <label class="check person">
              <input
                type="checkbox"
                name="{mode}-person"
                value={user.uid}
                checked={form.chosen.includes(user.uid)}
                onchange={(event) => toggle(mode, user.uid, event.currentTarget.checked)}
              />
              {@render who(user)}
            </label>
          {/each}
        </div>
      {/if}
    </fieldset>
    <label class="days">
      <span>No interaction in at least</span>
      <input
        type="number"
        inputmode="numeric"
        name="{mode}-days"
        min="1"
        max={MAX_DAYS}
        step="1"
        value={form.days}
        disabled={locked}
        oninput={(event) => setDays(mode, event.currentTarget.value)}
      />
      <span>days</span>
    </label>
    <p class="hint">{words.counts}</p>
    {#if mode === "project" && !me.modes.project}
      <p class="hint">Project Mode is off; its data stays until deleted here.</p>
    {/if}
    <p class="figure" aria-hidden="true">{form.pending ? "Checking…" : form.line}</p>
    <p class="sr-only figure-live" id="cleanup-{mode}-figure" aria-live="polite">{form.live}</p>
    <div class="actions">
      <button
        type="button"
        class="danger"
        aria-describedby="cleanup-{mode}-figure"
        aria-disabled={canDelete(mode) ? undefined : "true"}
        onclick={() => void runCleanup(mode)}>{busy === mode ? "Deleting…" : words.button}</button
      >
    </div>
    {#if form.error !== null}<p class="error" role="alert">{form.error}</p>{/if}
    <p class="status" role="status">{form.outcome ?? ""}</p>
  </form>
{/snippet}

<div class="page forms admin-disk">
  <div class="inner">
    {#if !me.is_admin}
      <p class="hint">Admins only.</p>
    {:else if loadError !== null}
      <p class="error" role="alert">{loadError}</p>
    {:else if disk === null}
      <p class="hint">Loading…</p>
    {:else}
      {@const app = disk.app}
      {#if refreshError !== null}<p class="error" role="alert">{refreshError}</p>{/if}
      <section class="data-disk" aria-labelledby="disk-title">
        <h2 id="disk-title">Data disk</h2>
        <p class="line">
          Free on the data disk: {formatSize(app.data_free_bytes)} · uploads stop below {formatSize(
            app.min_free_bytes,
          )}
        </p>
        {#if app.low_disk}
          <p class="notice">
            Low disk: uploads and new previews are refused until space is freed or the floor is lowered.
          </p>
        {/if}
        <div class="row">
          <p class="line cache">Preview cache: {cacheLine(app)}</p>
          <button
            type="button"
            class="secondary small"
            aria-disabled={busy !== null ? "true" : undefined}
            onclick={() => void clearCache()}>{busy === "cache" ? "Clearing…" : "Clear preview cache"}</button
          >
        </div>
        {#if cacheError !== null}<p class="error" role="alert">{cacheError}</p>{/if}
        <p class="status cache-outcome" role="status">{cacheOutcome ?? ""}</p>
        <p class="line copies">
          Attachment copies: {copiesLine(app)} — made for chats, not counted in anyone's space
        </p>
        <p class="line database">
          Database file: {formatSize(app.database_bytes)} — chat text lives here; it keeps its size when
          chats are deleted and reuses the space.
        </p>
        <div class="row">
          <button
            type="button"
            class="secondary"
            aria-disabled={busy !== null ? "true" : undefined}
            aria-describedby="janitor-hint"
            onclick={() => void runJanitor()}>{busy === "janitor" ? "Running…" : "Run cleanup now"}</button
          >
        </div>
        <p class="hint" id="janitor-hint">
          The same cleanup runs every hour. It removes uploads not sent within a day, leftovers of
          interrupted uploads, stored files no database row names (unless it has paused itself),
          previews of deleted files, idle ones and any over the cache's budget, and attachment copies
          no chat uses any more.
        </p>
        {#if janitorError !== null}<p class="error" role="alert">{janitorError}</p>{/if}
        <p class="status janitor-outcome" role="status">{janitorOutcome ?? ""}</p>
      </section>

      {#if app.janitor_brake || strayOutcome !== null || strayError !== null}
        <section class="strays" aria-labelledby="strays-title">
          <h2 id="strays-title" tabindex="-1" bind:this={straysHeading}>Stray files</h2>
          {#if app.janitor_brake}
            {#if straysError !== null}
              <p class="error" role="alert">{straysError}</p>
            {:else if strays === null}
              <p class="hint">Loading…</p>
            {:else if strays.paused}
              <p class="notice">
                The hourly cleanup has paused itself: {strays.files} of {plural(
                  strays.all_files,
                  "stored file",
                  "stored files",
                )} ({formatSize(strays.bytes)}) {strays.files === 1 ? "has" : "have"} no database row.
              </p>
              <p class="hint">
                This happens when the database was restored without its files, or replaced. If so,
                restore the matching database instead.
              </p>
              {#if strays.files > 0}
                <div class="actions">
                  <button
                    type="button"
                    class="danger"
                    aria-disabled={busy !== null ? "true" : undefined}
                    onclick={() => void removeStrays()}
                    >{busy === "strays"
                      ? "Removing…"
                      : `Remove ${plural(strays.files, "file", "files")} (${formatSize(strays.bytes)})…`}</button
                  >
                </div>
              {/if}
            {/if}
          {/if}
          {#if strayError !== null}<p class="error" role="alert">{strayError}</p>{/if}
          <p class="status stray-outcome" role="status">{strayOutcome ?? ""}</p>
        </section>
      {/if}

      <section class="space" aria-labelledby="space-title">
        <h2 id="space-title">Space by person</h2>
        {#if disk.users.length === 0}
          <p class="hint">Nobody has anything stored.</p>
        {:else}
          <table aria-labelledby="space-title" aria-describedby="space-caption">
            <caption id="space-caption" class="hint">
              Simple Mode: files attached to chats, and uploads not sent yet. Project Mode: project
              files (identical files counted once) and files attached in project chats. Chat text is in
              the database file.
            </caption>
            <thead>
              <tr>
                <th scope="col">Person</th>
                <th scope="col" class="num">Simple Mode</th>
                <th scope="col" class="num">Project Mode</th>
                <th scope="col" class="num">Total</th>
              </tr>
            </thead>
            <tbody>
              {#each disk.users as user (user.uid)}
                <tr>
                  <th scope="row" class="person">{@render who(user)}</th>
                  <td class="num">{formatSize(user.simple_bytes)}</td>
                  <td class="num">{formatSize(user.project_bytes)}</td>
                  <td class="num">{formatSize(user.simple_bytes + user.project_bytes)}</td>
                </tr>
              {/each}
            </tbody>
            <tfoot>
              <tr>
                <th scope="row">Total</th>
                <td class="num">{formatSize(disk.total.simple_bytes)}</td>
                <td class="num">{formatSize(disk.total.project_bytes)}</td>
                <td class="num">{formatSize(disk.total.simple_bytes + disk.total.project_bytes)}</td>
              </tr>
            </tfoot>
          </table>
          {#if disk.others > 0}
            <p class="hint others">and {plural(disk.others, "other", "others")} with nothing stored</p>
          {/if}
        {/if}
      </section>

      <div class="cleanups">
        {@render cleanupForm("simple", disk)}
        {@render cleanupForm("project", disk)}
      </div>
    {/if}
  </div>
</div>

<style>
  .page {
    position: relative;
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    padding: 1rem;
    box-sizing: border-box;
  }

  .inner {
    max-width: 52rem;
    margin: 0 auto;
  }

  section {
    margin-bottom: 2rem;
  }

  h2 {
    margin: 0 0 0.35rem;
    font-size: 1.05rem;
  }

  h2:focus {
    outline: none;
  }

  .line {
    margin: 0.25rem 0 0.5rem;
    font-size: 0.9rem;
  }

  .row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem 0.75rem;
  }

  .row .line {
    margin: 0;
  }

  .hint {
    margin: 0.35rem 0 0.6rem;
  }

  .notice {
    margin: 0 0 0.75rem;
    padding: 0.5rem 0.75rem;
    border-radius: 0.5rem;
    background: var(--danger-tint);
    color: var(--fg);
    font-size: 0.9rem;
  }

  .status {
    margin: 0.35rem 0 0.5rem;
    font-size: 0.85rem;
    color: var(--accent-text);
  }

  .status:empty {
    margin: 0;
  }

  .error {
    margin: 0.5rem 0;
    font-size: 0.9rem;
  }

  .actions {
    display: flex;
    align-items: center;
    gap: 0.6rem;
  }

  button[aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }

  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.9rem;
  }

  caption {
    caption-side: top;
    text-align: left;
  }

  th,
  td {
    padding: 0.4rem 0.5rem;
    border-bottom: 1px solid var(--border);
    text-align: left;
    vertical-align: top;
  }

  thead th {
    font-size: 0.8rem;
  }

  tbody th {
    font-weight: 400;
  }

  tfoot :is(th, td) {
    font-weight: 600;
    border-bottom: 0;
  }

  .num {
    text-align: right;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }

  thead .num {
    white-space: normal;
  }

  /* A phone at the larger text sizes: a size may break before its unit. */
  @media (max-width: 480px) {
    th,
    td {
      padding-inline: 0.3rem;
    }

    td.num {
      white-space: normal;
    }
  }

  .who {
    display: flex;
    flex-direction: column;
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .meta {
    font-size: 0.75rem;
    color: var(--fg-dim);
  }

  .others {
    margin-top: 0.5rem;
  }

  .cleanups {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(22rem, 100%), 1fr));
    gap: 1rem;
    margin-bottom: 2rem;
  }

  .cleanup {
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
    min-width: 0;
    padding: 0.85rem;
    border: 1px solid var(--border);
    border-radius: 0.6rem;
    background: var(--bg-elev);
  }

  .cleanup .hint {
    margin: 0;
  }

  fieldset {
    margin: 0 0 0.25rem;
    padding: 0.4rem 0.75rem 0.6rem;
    min-width: 0;
    border: 1px solid var(--border);
    border-radius: 0.5rem;
  }

  legend {
    padding: 0 0.3rem;
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--fg-dim);
  }

  .choose {
    display: flex;
    gap: 0.4rem;
    margin-bottom: 0.5rem;
  }

  .boxes {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(min(9rem, 100%), 1fr));
    gap: 0.4rem 0.75rem;
  }

  label.person {
    align-items: flex-start;
    min-width: 0;
  }

  .person input {
    margin-top: 0.15rem;
  }

  .days {
    flex-direction: row;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem;
    font-size: 0.85rem;
    font-weight: 500;
    color: var(--fg);
  }

  .days input {
    width: 5.5rem;
  }

  .figure {
    margin: 0.25rem 0;
    font-size: 0.9rem;
    font-weight: 600;
  }

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }
</style>
