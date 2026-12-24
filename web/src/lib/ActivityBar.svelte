<script lang="ts">
  /* A project's automatic replies, under the top bar while one of its pages
   * is open: who is answering whom (both chats linked), how far the
   * replies that followed the user's message have come and for how long,
   * how many wait and why, how many questions need the user, and Stop for
   * the whole project behind a native confirm naming what it does. Below
   * it, a banner per pause with its way on: Allow / Let them continue or
   * Leave paused for a run that used its replies or file changes, Resume
   * after a restart, Project Mode off or the project's Stop. Leave paused
   * hides a banner on every device; "N paused · Show" brings it back here.
   * Nothing shows while the project has nothing automatic to say.
   *
   * Transitions are voiced by the shell's live region (it outlives this
   * bar; see activityAnnouncement). Buttons in use are aria-disabled and do
   * nothing; focus stays in the bar, or goes to the shell's (`onfocuslost`)
   * when an action took the bar away. */
  import { onDestroy, onMount, tick } from "svelte";
  import { api, ApiError, isProjectModeOff, noteProjectModeOff, type Conversation, type PausedChain } from "./api";
  import {
    elapsedText,
    needsYouText,
    pauseBanner,
    progressText,
    PROJECT_STOPPED_BANNER,
    projectStopQuestion,
    queueText,
  } from "./activityWords";
  import { nameText, partyName } from "./mail";
  import { activity, applyChainAnswer, applyProjectAnswer, refreshFeed } from "./projectFeed.svelte";
  import { build, plainLeftClick, type Route } from "./router";
  import { parseTimestamp, serverNow } from "./time";
  import { readScopedItem, writeScopedItem } from "./toggles";

  let {
    projectId,
    projectName = null,
    chats = null,
    onnavigate,
    onfocuslost = () => {},
  }: {
    projectId: string;
    projectName?: string | null;
    /* The project's chats (the shell's list), to name them by their titles. */
    chats?: readonly Conversation[] | null;
    onnavigate: (route: Route) => void;
    /* An action took the bar away with focus in it: the shell takes focus. */
    onfocuslost?: () => void;
  } = $props();

  /* Shown once per user, the first time a reply runs here. */
  const HINT_KEY = "bungalow.autoHint";
  /* A 409: the state moved on meanwhile (another device acted). */
  const MOVED_NOTE = "That had already changed — showing it as it is now.";

  const entry = $derived(activity.projects[projectId]);
  const running = $derived(entry?.running ?? null);

  let now = $state(serverNow());
  let clock: ReturnType<typeof setInterval> | null = null;
  $effect(() => {
    if (running === null) return;
    now = serverNow();
    clock = setInterval(() => (now = serverNow()), 15_000);
    return () => {
      if (clock !== null) clearInterval(clock);
      clock = null;
    };
  });

  let busy = $state<Record<string, boolean>>({});
  let error = $state<string | null>(null);
  let note = $state<string | null>(null);
  let showHidden = $state(false);
  let bar = $state<HTMLElement | undefined>(undefined);
  let hintSeen = $state<boolean | null>(null);
  let hintShown = $state(false);
  let disposed = false;

  onMount(() => {
    void readScopedItem(HINT_KEY).then((value) => {
      if (!disposed) hintSeen = value === "1";
    });
  });
  onDestroy(() => (disposed = true));

  $effect(() => {
    if (running === null || hintSeen !== false || hintShown) return;
    hintShown = true;
    hintSeen = true;
    void writeScopedItem(HINT_KEY, "1");
  });

  function chatName(chatId: string, title: string | null | undefined): string {
    const listed = chats?.find((chat) => chat.id === chatId);
    return nameText(partyName({ id: chatId, number: listed?.project_number ?? null, title: listed?.title ?? title ?? null }, chats));
  }

  const runningName = $derived(running === null ? null : chatName(running.chat, running.title));
  const forName = $derived(
    running?.for == null || (running.for.title === null && running.for.number === null)
      ? null
      : nameText(partyName(running.for, chats)),
  );
  const continuing = $derived(running?.for?.kind === "continuing");
  const progress = $derived(running === null ? null : progressText(running.used, running.budget));
  const elapsed = $derived.by(() => {
    if (running === null) return null;
    const since = parseTimestamp(running.since).getTime();
    return Number.isNaN(since) ? null : elapsedText(since, now);
  });

  interface Banner {
    key: string;
    text: string;
    go: string;
    /* `allow` / `resume` a run (each of `chains`), or `project`: Resume the
     * project's automatic replies. */
    action: "allow" | "resume" | "project";
    chains: string[];
  }

  /* One banner per run paused on its replies or file changes; the runs a
   * restart, Project Mode off or the key leaving paused share one each,
   * Resumed together. */
  const shownChains = $derived((entry?.paused ?? []).filter((chain) => showHidden || chain.hidden !== true));
  const hiddenCount = $derived(showHidden ? 0 : (entry?.paused ?? []).filter((chain) => chain.hidden === true).length);
  const banners = $derived.by((): Banner[] => {
    const out: Banner[] = [];
    if (entry?.auto_paused != null) {
      out.push({ key: "project", text: PROJECT_STOPPED_BANNER, go: "Resume", action: "project", chains: [] });
    }
    const grouped = new Map<string, Banner>();
    for (const chain of shownChains) {
      const banner = pauseBanner(chain);
      if (chain.reason === "restart" || chain.reason === "mode_off" || chain.reason === "key") {
        const group = grouped.get(chain.reason);
        if (group !== undefined) {
          group.chains.push(chain.chain);
          continue;
        }
        const made: Banner = { key: chain.reason, ...banner, chains: [chain.chain] };
        grouped.set(chain.reason, made);
        out.push(made);
        continue;
      }
      out.push({ key: chain.chain, ...banner, chains: [chain.chain] });
    }
    return out;
  });

  const queued = $derived(entry?.queued ?? 0);
  const needsYou = $derived(entry?.needs_you ?? 0);
  const stoppable = $derived(entry !== undefined && entry.auto_paused === null && (running !== null || queued > 0));
  const lineShown = $derived(running !== null || queued > 0 || needsYou > 0 || hiddenCount > 0);
  const shown = $derived(entry !== undefined && (lineShown || banners.length > 0));

  function go(event: MouseEvent, route: Route): void {
    if (!plainLeftClick(event)) return;
    event.preventDefault();
    onnavigate(route);
  }

  type Acted = { done: true; answer: unknown } | { done: false };

  /* An action's request. A refusal that the state already moved on (409)
   * applies nothing here: the feed is read afresh, and the bar says so.
   * Project Mode off turns the page. */
  async function act(key: string, run: () => Promise<unknown>, failed: string): Promise<Acted> {
    if (busy[key]) return { done: false };
    busy[key] = true;
    error = null;
    note = null;
    try {
      return { done: true, answer: await run() };
    } catch (cause) {
      if (isProjectModeOff(cause)) {
        noteProjectModeOff();
      } else if (cause instanceof ApiError && cause.status === 409) {
        note = MOVED_NOTE;
        refreshFeed();
      } else {
        error = failed;
      }
      return { done: false };
    } finally {
      busy[key] = false;
    }
  }

  /* The way on of the banner `key` (its first button). */
  function bannerButton(key: string): HTMLElement | null {
    const found = [...(bar?.querySelectorAll<HTMLElement>("[data-banner]") ?? [])].find((node) => node.dataset.banner === key);
    return found?.querySelector<HTMLElement>(".activity-go") ?? null;
  }

  /* After the render: focus on the banner `key`'s way on; or, the control
   * that had it gone, on the bar — or the shell's, when the bar went too. */
  function keepFocus(key: string | null = null): void {
    const lost = onfocuslost;
    void tick().then(() => {
      const target = key === null ? null : bannerButton(key);
      if (target !== null) {
        target.focus();
        return;
      }
      const active = document.activeElement;
      if (active !== null && active !== document.body && active.isConnected) return;
      if (bar?.isConnected) bar.focus();
      else lost();
    });
  }

  async function stopAll(): Promise<void> {
    if (busy.stop) return;
    const question = projectStopQuestion(
      projectName ?? "this project",
      running === null ? null : { self: runningName ?? "The chat", for: running.for, forName },
    );
    if (!confirm(question)) return;
    const acted = await act("stop", () => api.projects.automatic.stop(projectId), "Couldn't stop automatic replies; try again.");
    if (acted.done) applyProjectAnswer(projectId, { auto_paused: "stopped" });
    /* The Stop went with what it stopped: the banner's Resume takes focus. */
    keepFocus(acted.done ? "project" : null);
  }

  async function proceed(banner: Banner): Promise<void> {
    if (banner.action === "project") {
      const acted = await act(banner.key, () => api.projects.automatic.resume(projectId), "Couldn't resume automatic replies; try again.");
      if (acted.done) applyProjectAnswer(projectId, acted.answer);
    } else {
      const call = banner.action === "allow" ? api.projects.chains.allow : api.projects.chains.resume;
      const acted = await act(
        banner.key,
        () => Promise.all(banner.chains.map((chain) => call(projectId, chain))),
        "Couldn't let them continue; try again.",
      );
      if (acted.done) for (const answer of acted.answer as unknown[]) applyChainAnswer(projectId, answer);
    }
    keepFocus();
  }

  async function leave(banner: Banner): Promise<void> {
    const acted = await act(
      `${banner.key}:leave`,
      () => Promise.all(banner.chains.map((chain) => api.projects.chains.hide(projectId, chain))),
      "Couldn't hide that; try again.",
    );
    if (acted.done) {
      for (const answer of acted.answer as unknown[]) applyChainAnswer(projectId, answer);
      showHidden = false;
    }
    keepFocus();
  }

  /* The banners left paused come back; focus on the first one's way on. */
  function showAll(): void {
    const before = new Set(banners.map((banner) => banner.key));
    showHidden = true;
    keepFocus(banners.find((banner) => !before.has(banner.key))?.key ?? null);
  }

  function hideable(banner: Banner): boolean {
    return banner.action !== "project";
  }

  function pausedChain(key: string): PausedChain | undefined {
    return entry?.paused.find((chain) => chain.chain === key);
  }
</script>

{#if shown}
  <section class="activity-bar" aria-label="Automatic replies" tabindex="-1" bind:this={bar}>
    <p class="sr-only" role="status">{note ?? ""}</p>
    {#if lineShown}
      <p class="activity-line">
        {#if running !== null && runningName !== null}
          <span class="spinner activity-spin" aria-hidden="true"></span>
          <span class="activity-who">
            <a class="activity-chat" href={build({ kind: "chat", id: running.chat })} onclick={(event) => go(event, { kind: "chat", id: running.chat })}
              >{runningName}</a
            >
            {#if forName === null}
              is replying automatically
            {:else}
              is {continuing ? "reading" : "answering"}
              {#if running.for?.id != null}
                {@const target = running.for.id}
                <a class="activity-chat" href={build({ kind: "chat", id: target })} onclick={(event) => go(event, { kind: "chat", id: target })}
                  >{forName}</a
                >{continuing ? "'s answer" : ""}
              {:else}
                {forName}{continuing ? "'s answer" : ""}
              {/if}
            {/if}
          </span>
          {#if progress !== null}
            <span class="activity-meta">· {progress}</span>
          {/if}
          {#if elapsed !== null}
            <span class="activity-meta" aria-hidden="true">· {elapsed}</span>
          {/if}
        {/if}
        {#if queued > 0}
          <span class="activity-meta">{running !== null ? "· " : ""}{queueText(queued, entry?.cause ?? null, running !== null)}</span>
        {/if}
        {#if needsYou > 0}
          <a
            class="activity-needs"
            href={build({ kind: "project", id: projectId })}
            onclick={(event) => go(event, { kind: "project", id: projectId })}>{needsYouText(needsYou)}</a
          >
        {/if}
        {#if hiddenCount > 0}
          <button type="button" class="activity-show" onclick={showAll}>{hiddenCount} paused · Show</button>
        {/if}
        {#if stoppable}
          <button
            type="button"
            class="activity-stop"
            aria-disabled={busy.stop ? "true" : undefined}
            onclick={() => void stopAll()}>{busy.stop ? "Stopping…" : "Stop automatic replies"}</button
          >
        {/if}
      </p>
      {#if hintShown && running !== null}
        <p class="activity-hint">Keeps going if you close this page.</p>
      {/if}
    {/if}
    {#each banners as banner (banner.key)}
      <div class="activity-banner" role="group" aria-label="Paused automatic replies" data-banner={banner.key}>
        <span class="activity-banner-text">{banner.text}</span>
        <span class="activity-actions">
          <button
            type="button"
            class="activity-go"
            aria-disabled={busy[banner.key] ? "true" : undefined}
            onclick={() => void proceed(banner)}>{banner.go}</button
          >
          {#if hideable(banner) && !banner.chains.every((chain) => pausedChain(chain)?.hidden === true)}
            <button
              type="button"
              class="activity-leave"
              aria-disabled={busy[`${banner.key}:leave`] ? "true" : undefined}
              onclick={() => void leave(banner)}>Leave paused</button
            >
          {/if}
        </span>
      </div>
    {/each}
    {#if note !== null}
      <p class="activity-note" aria-hidden="true">{note}</p>
    {/if}
    {#if error !== null}
      <p class="activity-error" role="alert">{error}</p>
    {/if}
  </section>
{/if}

<style>
  /* Positioned: it scrolls when banners pile up, and holds .sr-only text. */
  .activity-bar {
    position: relative;
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
    /* The cap counts its padding and border, so the bar is never taller. */
    box-sizing: border-box;
    max-height: min(25dvh, 12rem);
    overflow-y: auto;
    padding: 0.45rem 1rem;
    border-bottom: 1px solid var(--border);
    background: var(--bg-elev);
    font-size: 0.85rem;
  }

  .activity-bar:focus {
    outline: none;
  }

  .activity-line {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.25rem 0.45rem;
    margin: 0;
    color: var(--fg);
  }

  .activity-spin {
    flex-shrink: 0;
    width: 0.75rem;
    height: 0.75rem;
    box-sizing: border-box;
    border: 2px solid var(--border);
    border-top-color: var(--accent-text);
    border-radius: 50%;
    animation: activity-spin 0.8s linear infinite;
  }

  @keyframes activity-spin {
    to {
      transform: rotate(360deg);
    }
  }

  .activity-chat {
    color: var(--accent-text);
    font-weight: 600;
    text-decoration: none;
  }

  .activity-chat:hover {
    text-decoration: underline;
  }

  .activity-meta {
    color: var(--fg-dim);
  }

  .activity-needs {
    color: var(--accent-text);
    font-weight: 600;
  }

  .activity-show {
    background: none;
    border: 0;
    padding: 0;
    font: inherit;
    color: var(--accent-text);
    text-decoration: underline;
    cursor: pointer;
  }

  .activity-stop,
  .activity-leave {
    font: inherit;
    font-size: 0.8rem;
    color: var(--fg);
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 0.2rem 0.6rem;
    cursor: pointer;
  }

  .activity-stop {
    margin-left: auto;
  }

  .activity-stop:hover,
  .activity-leave:hover {
    background: var(--bg-hover);
  }

  .activity-hint {
    margin: 0;
    color: var(--fg-dim);
  }

  .activity-banner {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.35rem 0.75rem;
    padding: 0.4rem 0.65rem;
    border: 1px solid;
    border-color: var(--accent);
    border-radius: 8px;
    background: var(--bg);
  }

  .activity-banner-text {
    flex: 1 1 16rem;
    color: var(--fg);
  }

  .activity-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
  }

  .activity-go {
    font: inherit;
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--on-accent);
    background: var(--accent);
    border: 1px solid var(--accent);
    border-radius: 6px;
    padding: 0.2rem 0.65rem;
    cursor: pointer;
  }

  .activity-go:hover {
    opacity: 0.9;
  }

  :is(.activity-stop, .activity-leave, .activity-go)[aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }

  .activity-note {
    margin: 0;
    color: var(--fg-dim);
  }

  .activity-error {
    margin: 0;
    color: var(--danger);
  }

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  @media (prefers-reduced-motion: reduce) {
    .activity-spin {
      animation: none;
    }
  }
</style>
