<script module lang="ts">
  /* The app's modes, in the order the switcher lists them. */
  export type AppMode = "simple" | "project";
  export const MODE_LABELS: Record<AppMode, string> = {
    simple: "Simple Mode",
    project: "Project Mode",
  };
  export const MODES = Object.keys(MODE_LABELS) as AppMode[];
</script>

<script lang="ts">
  import { tick } from "svelte";
  import type { Conversation, Project } from "./api";
  import { changedFilesLine } from "./fileWords";
  import Icon from "./Icon.svelte";
  import { sharedTitles, titleShared } from "./mentions";
  import { rowWaiting } from "./chatMail";
  import { build, plainLeftClick } from "./router";
  import { DRAWER_QUERY } from "./sidebarState";
  import { parseTimestamp, relativeTime, serverNow } from "./time";
  import { uploadLine, uploadStatus } from "./uploadStatus.svelte";
  import {
    chatMark,
    liveWaiting,
    markWords,
    modeActivity,
    modeActivityText,
    projectLine,
  } from "./projectFeed.svelte";
  import logo from "../../public/favicon.svg?raw";

  /* The mark is INLINED so its var() fills follow the colour scheme —
   * custom properties do not reach an <img>-loaded SVG (the tab icon still
   * paints the file's fallbacks). Same file, so the two cannot drift. The
   * file's <title> is dropped: inline it would be a hover tooltip, and the
   * adjacent text names the app; the comment is dropped as bundle weight. */
  const mark = logo
    .replace(/<title>[\s\S]*?<\/title>/, "")
    .replace(/<!--[\s\S]*?-->/g, "");

  let {
    conversations,
    activeId,
    username,
    open,
    collapsed = false,
    onselect,
    onnew,
    onsettings,
    ondelete,
    mode = "simple",
    showModes = false,
    onmode = () => {},
    oncollapse = () => {},
    projects = [],
    projectsStatus = "ready",
    drilled = null,
    activeProjectId = null,
    canCreateProjects = false,
    onopenproject = () => {},
    oncreateproject = async () => {},
    onnewprojectchat = () => {},
  }: {
    conversations: Conversation[];
    /* From the route: the open conversation's id, null on any other page. */
    activeId: string | null;
    username: string;
    open: boolean;
    /* The desktop collapse: the aside hidden entirely. A SEPARATE flag
     * from `open`: on desktop `open === false` already means "the static
     * sidebar", and below the drawer breakpoint this flag is ignored. */
    collapsed?: boolean;
    onselect: (id: string) => void;
    onnew: () => void;
    onsettings: () => void;
    ondelete: (id: string) => void;
    /* The app's mode (the shell keeps it); the list, New and the logo
     * follow it. */
    mode?: AppMode;
    /* The switcher shows only to a user who may create projects or owns
     * any; otherwise the app is Simple Mode. */
    showModes?: boolean;
    /* Picking a mode, or the logo: the shell goes to that mode's home. */
    onmode?: (mode: AppMode) => void;
    /* The Hide button beside the logo: collapse on desktop, close the drawer. */
    oncollapse?: () => void;
    projects?: Project[];
    /* The project list's first GET: pending, answered, or failed. */
    projectsStatus?: "loading" | "ready" | "failed";
    /* The project whose pages are open: its chats (null while they load),
     * newest first; `failed` when they could not be loaded. Null shows the
     * project list. */
    drilled?: { id: string; name: string; chats: Conversation[] | null; failed?: boolean } | null;
    /* The project whose page (or new-chat page) is open. */
    activeProjectId?: string | null;
    canCreateProjects?: boolean;
    onopenproject?: (id: string) => void;
    /* Resolves once the project exists (the shell navigates to it); a
     * rejection's message is shown beside the name field. */
    oncreateproject?: (name: string) => Promise<void>;
    onnewprojectchat?: (id: string) => void;
  } = $props();

  /* The server's project NAME_MAX_CHARS. */
  const PROJECT_NAME_MAX = 80;
  let naming = $state(false);
  let projectName = $state("");
  let nameError = $state<string | null>(null);
  let creating = $state(false);
  let nameInput = $state<HTMLInputElement | null>(null);
  let aside = $state<HTMLElement | null>(null);
  let modesOpen = $state(false);
  let modePicker = $state<HTMLElement | null>(null);
  let modeButton = $state<HTMLButtonElement | null>(null);
  let hideButton = $state<HTMLButtonElement | null>(null);

  /* The shell puts focus here when it shows the sidebar. */
  export function focusToggle(): void {
    hideButton?.focus();
  }

  const shownMode = $derived<AppMode>(showModes ? mode : "simple");

  /* A control that unmounts while focused would drop focus to <body>; put
   * it on what took its place. */
  async function refocus(pick: () => HTMLElement | null | undefined): Promise<void> {
    await tick();
    pick()?.focus();
  }

  async function startNaming(): Promise<void> {
    naming = true;
    projectName = "";
    nameError = null;
    await tick();
    nameInput?.focus();
  }

  function stopNaming(fromKeyboard = false): void {
    naming = false;
    nameError = null;
    if (fromKeyboard) {
      void refocus(() => aside?.querySelector<HTMLElement>('.new[aria-label="New project"]'));
    }
  }

  async function createProject(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    const name = projectName.trim();
    if (name === "" || creating) return;
    creating = true;
    nameError = null;
    try {
      await oncreateproject(name);
      naming = false;
    } catch (cause) {
      nameError = cause instanceof Error ? cause.message : "Could not create the project";
    } finally {
      creating = false;
    }
  }

  function onNameKey(event: KeyboardEvent): void {
    if (event.key === "Escape") {
      event.preventDefault();
      stopNaming(true);
    }
  }

  /* The mode picker is a disclosure, not a <select>: a closed select changes
   * value on an arrow key, and a change here navigates. */
  function pickMode(option: AppMode): void {
    modesOpen = false;
    onmode(option);
    /* Unless the navigation moved focus, keep it on the picker. */
    void refocus(() =>
      document.activeElement === null || document.activeElement === document.body ? modeButton : null,
    );
  }

  function closeModes(refocusButton: boolean): void {
    modesOpen = false;
    if (refocusButton) modeButton?.focus();
  }

  /* On the document, not the buttons: Safari (and Firefox on macOS) never
   * focus a clicked button, so a mouse-opened menu has no focus inside it. */
  $effect(() => {
    if (!modesOpen) return;
    const onPointer = (event: PointerEvent) => {
      if (!modePicker?.contains(event.target as Node)) closeModes(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      closeModes(modePicker?.contains(document.activeElement) ?? false);
    };
    /* Focus arriving anywhere outside (Tab, Shift+Tab — from <body> too, in
     * Safari). Focus going nowhere is a press, judged above, or a window
     * switch. */
    const onFocus = (event: FocusEvent) => {
      if (!modePicker?.contains(event.target as Node)) closeModes(false);
    };
    window.addEventListener("pointerdown", onPointer);
    document.addEventListener("keydown", onKey);
    document.addEventListener("focusin", onFocus);
    return () => {
      window.removeEventListener("pointerdown", onPointer);
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("focusin", onFocus);
    };
  });

  /* A picker that goes away (the drawer closing or going off-canvas, the
   * sidebar hidden, the modes withdrawn) takes its menu with it — and its
   * listeners, which would otherwise eat the next Escape. */
  $effect(() => {
    if (offCanvas || hidden || !showModes) modesOpen = false;
  });

  function chatCount(count: number): string {
    return count === 1 ? "1 chat" : `${count} chats`;
  }

  /* Rows, brand and gear are real links (deep-linkable, middle-click
   * and modified clicks open a new tab through the server's SPA fallback);
   * a plain left click routes in-app without a reload. */
  function link(event: MouseEvent, go: () => void): void {
    if (!plainLeftClick(event)) return;
    event.preventDefault();
    go();
  }

  /* Below the breakpoint the closed drawer is hidden by a
   * transform, which leaves its controls (Delete among them) tab- and
   * AT-reachable while invisible — so it gets inert + aria-hidden while
   * off-canvas. Off-canvas means drawer layout AND closed: on desktop the
   * same element is the static sidebar and must stay interactive even though
   * `open` is false there. Keep the query in sync with the CSS breakpoint
   * below. */
  let drawerLayout = $state(window.matchMedia(DRAWER_QUERY).matches);

  $effect(() => {
    const query = window.matchMedia(DRAWER_QUERY);
    drawerLayout = query.matches;
    const onChange = (event: MediaQueryListEvent) => (drawerLayout = event.matches);
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  });

  const offCanvas = $derived(drawerLayout && !open);
  /* Hidden on desktop: the `hidden` attribute (display: none — out of the
   * tab order and the accessibility tree by construction), never a
   * transform: the M1.9 D7 defect was a transform-hidden drawer whose
   * Delete buttons stayed reachable. */
  const hidden = $derived(!drawerLayout && collapsed);
  const homeHref = $derived(build(shownMode === "project" ? { kind: "projects" } : { kind: "new" }));

  type Group = { label: string; items: Conversation[] };

  function grouped(rows: Conversation[]): Group[] {
    /* The clock relativeTime reads, so a row's group and its "when" agree. */
    const now = new Date(serverNow());
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1).getTime();
    const buckets: Group[] = [
      { label: "Today", items: [] },
      { label: "Yesterday", items: [] },
      { label: "Earlier", items: [] },
    ];
    for (const conversation of rows) {
      const t = parseTimestamp(conversation.updated_at).getTime();
      const bucket = t >= today ? buckets[0] : t >= yesterday ? buckets[1] : buckets[2];
      bucket.items.push(conversation);
    }
    return buckets.filter((bucket) => bucket.items.length > 0);
  }

  /* Automatic work across the user's projects, for the mode picker: a
   * count on its button and the words beside Project Mode in its menu. */
  const modeCounts = $derived(showModes ? modeActivity() : null);
  const modeWords = $derived(modeCounts === null ? null : modeActivityText(modeCounts));

  const groups = $derived(grouped(conversations));
  const drilledGroups = $derived(drilled?.chats ? grouped(drilled.chats) : []);
  /* A project's chats: a title two of them share shows its number. */
  const drilledShared = $derived(sharedTitles(drilled?.chats ?? []));
</script>

{#snippet chatRows(rowGroups: Group[], shared: ReadonlySet<string> | null = null)}
  {#each rowGroups as group (group.label)}
    <h2>{group.label}</h2>
    {#each group.items as conversation (conversation.id)}
      {@const number =
        shared !== null && typeof conversation.project_number === "number" && titleShared(shared, conversation.title)
          ? conversation.project_number
          : null}
      {@const named = number === null ? conversation.title : `${conversation.title} #${number}`}
      {@const waits = rowWaiting(liveWaiting(conversation))}
      {@const mark = chatMark(conversation.id)}
      {@const marked = markWords(mark)}
      <div class="row" class:active={conversation.id === activeId}>
        <a
          class="title"
          href={build({ kind: "chat", id: conversation.id })}
          title={waits === null ? named : `${named} · ${waits.parts.join(" · ")}`}
          aria-current={conversation.id === activeId ? "page" : undefined}
          onclick={(event) => link(event, () => onselect(conversation.id))}
        >
          {#if mark?.busy != null}<span class="spinner row-busy" aria-hidden="true"></span
            >{:else if mark?.unread}<span class="row-unread" aria-hidden="true"></span>{/if}<span
            class="title-text">{conversation.title}</span
          >{#if number !== null}{" "}<span class="chat-number">#{number}</span>{/if}{#if marked !== null}<span
              class="sr-only">{`, ${marked}`}</span
            >{/if}{#if waits !== null}<span class="row-waiting" aria-hidden="true"><Icon name="mail" />{waits.total}</span
            ><span class="sr-only">{`, ${waits.parts.join(" and ")}`}</span>{/if}
        </a>
        <button
          class="delete"
          aria-label="Delete conversation"
          onclick={(event) => {
            event.stopPropagation();
            ondelete(conversation.id);
          }}
        >
          <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
            <path
              d="M6.5 2h3M3 4.5h10M4.7 4.5l.6 8.6a1 1 0 0 0 1 .9h3.4a1 1 0 0 0 1-.9l.6-8.6"
              fill="none"
              stroke="currentColor"
              stroke-width="1.3"
              stroke-linecap="round"
            />
          </svg>
        </button>
      </div>
    {/each}
  {/each}
{/snippet}

<aside
  bind:this={aside}
  id="sidebar"
  class="sidebar"
  class:open
  class:project-mode={shownMode === "project"}
  {hidden}
  inert={offCanvas}
  aria-hidden={offCanvas ? "true" : undefined}
>
  <div class="brand-row">
    <a
      class="brand"
      href={homeHref}
      onclick={(event) => link(event, () => (shownMode === "project" ? onmode("project") : onnew()))}
    >
      <span class="mark" aria-hidden="true">{@html mark}</span>
      <span class="brand-name">Bot Bungalow</span>
    </a>
    <button
      type="button"
      class="sidebar-hide"
      bind:this={hideButton}
      aria-label="Hide sidebar"
      title="Hide sidebar"
      aria-controls="sidebar"
      onclick={oncollapse}
    >
      <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
        <path
          d="M10 3L5 8l5 5M13 3v10"
          fill="none"
          stroke="currentColor"
          stroke-width="1.5"
          stroke-linecap="round"
          stroke-linejoin="round"
        />
      </svg>
    </button>
  </div>
  {#if showModes}
    <div class="mode-picker" bind:this={modePicker}>
      <button
        type="button"
        class="mode-button"
        bind:this={modeButton}
        aria-label={modeWords === null
          ? `Mode: ${MODE_LABELS[shownMode]}`
          : `Mode: ${MODE_LABELS[shownMode]} · Projects: ${modeWords}`}
        aria-expanded={modesOpen}
        aria-controls="mode-menu"
        onclick={() => (modesOpen = !modesOpen)}
      >
        <Icon name={shownMode === "project" ? "folder" : "chat"} />
        <span class="mode-label">{MODE_LABELS[shownMode]}</span>
        {#if modeCounts !== null && modeCounts.total > 0}
          <span class="mode-count" aria-hidden="true">{modeCounts.total}</span>
        {/if}
        <svg class="chevron" viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">
          <path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" />
        </svg>
      </button>
      {#if modesOpen}
        <ul class="mode-menu" id="mode-menu">
          {#each MODES as option (option)}
            <li>
              <button
                type="button"
                class="mode-option"
                aria-current={shownMode === option ? "true" : undefined}
                onclick={() => pickMode(option)}
              >
                <Icon name={option === "project" ? "folder" : "chat"} />
                <span class="mode-label"
                  >{MODE_LABELS[option]}{#if option === "project" && modeWords !== null}<span class="mode-activity"
                      >{` · ${modeWords}`}</span
                    >{/if}</span
                >
                {#if shownMode === option}
                  <svg class="check" viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">
                    <path d="M3.5 8.5l3 3 6-7" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" />
                  </svg>
                {/if}
              </button>
            </li>
          {/each}
        </ul>
      {/if}
    </div>
  {/if}
  {#if shownMode === "simple"}
    <button class="new" aria-label="New conversation" onclick={onnew}>
      <span aria-hidden="true">+</span><span class="new-label">&nbsp;New</span>
    </button>
    <nav class="list">
      {@render chatRows(groups)}
      {#if conversations.length === 0}
        <p class="empty">No conversations yet</p>
      {/if}
    </nav>
  {:else if drilled === null}
    {#if canCreateProjects}
      {#if naming}
        <form class="new-project" onsubmit={createProject}>
          <input
            bind:this={nameInput}
            bind:value={projectName}
            aria-label="Project name"
            placeholder="Project name"
            maxlength={PROJECT_NAME_MAX}
            disabled={creating}
            onkeydown={onNameKey}
            onblur={() => {
              if (projectName.trim() === "" && !creating) stopNaming();
            }}
          />
          {#if nameError !== null}
            <p class="name-error" role="alert">{nameError}</p>
          {/if}
        </form>
      {:else}
        <button class="new" aria-label="New project" onclick={() => void startNaming()}>
          <span aria-hidden="true">+</span><span class="new-label">&nbsp;New project</span>
        </button>
      {/if}
    {/if}
    <nav class="list projects">
      {#each projects as project (project.id)}
        <a
          class="project-card"
          class:active={project.id === activeProjectId}
          href={build({ kind: "project", id: project.id })}
          aria-current={project.id === activeProjectId ? "page" : undefined}
          onclick={(event) => link(event, () => onopenproject(project.id))}
        >
          <span class="card-name"><Icon name="folder" /><span class="name-text">{project.name}</span></span>
          <span class="card-meta">{chatCount(project.chat_count)} · {relativeTime(project.last_active)}</span>
          {#if projectLine(project.id) !== null}
            <span class="card-activity">{projectLine(project.id)}</span>
          {/if}
          {#if uploadLine(uploadStatus[project.id]) !== null}
            <span class="card-uploads">{uploadLine(uploadStatus[project.id])}</span>
          {/if}
          {#if changedFilesLine(project) !== null}
            <span class="card-files"
              >{changedFilesLine(project)}<span class="sr-only">{" by a chat since you last looked"}</span></span
            >
          {/if}
        </a>
      {/each}
      {#if projectsStatus === "loading"}
        <p class="empty">Loading…</p>
      {:else if projectsStatus === "failed"}
        <p class="empty">Your projects couldn't be loaded.</p>
      {:else if projects.length === 0}
        <p class="empty">No projects yet</p>
      {/if}
    </nav>
  {:else}
    <div class="drill">
      <a
        class="back"
        href={build({ kind: "projects" })}
        aria-label="All projects"
        title="All projects"
        onclick={(event) => link(event, () => onmode("project"))}
      >
        <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
          <path d="M10 3L5 8l5 5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" />
        </svg>
      </a>
      <a
        class="project-name"
        class:active={drilled.id === activeProjectId}
        aria-current={drilled.id === activeProjectId ? "page" : undefined}
        href={build({ kind: "project", id: drilled.id })}
        title={drilled.name}
        onclick={(event) => link(event, () => onopenproject(drilled!.id))}
        ><Icon name="folder" /><span class="name-text">{drilled.name}</span></a
      >
    </div>
    <button
      class="new"
      aria-label={`New chat in ${drilled.name}`}
      onclick={() => onnewprojectchat(drilled!.id)}
    >
      <span aria-hidden="true">+</span><span class="new-label">&nbsp;New chat</span>
    </button>
    <nav class="list">
      {#if drilled.failed}
        <p class="empty">This project's chats couldn't be loaded.</p>
      {/if}
      {#if drilled.chats === null}
        <p class="empty">Loading…</p>
      {:else}
        {@render chatRows(drilledGroups, drilledShared)}
        {#if drilled.chats.length === 0 && !drilled.failed}
          <p class="empty">No chats yet</p>
        {/if}
      {/if}
    </nav>
  {/if}
  <footer>
    <span class="user">{username}</span>
    <a class="gear" href="/settings" aria-label="Settings" onclick={(event) => link(event, onsettings)}>
      <!-- Hole then body, both centred on (8, 8): the body's subpath starts
           at m4.35 (M3.5; the M3 5.6 sat it 1.25 units right of the hole). -->
      <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
        <path
          d="M8 5.2a2.8 2.8 0 1 0 0 5.6 2.8 2.8 0 0 0 0-5.6Zm4.35 2.8-.1-1.2 1.3-1-1.3-2.3-1.6.5-1-.7-.3-1.6h-2.7l-.3 1.6-1 .7-1.6-.5-1.3 2.3 1.3 1-.1 1.2.1 1.2-1.3 1 1.3 2.3 1.6-.5 1 .7.3 1.6h2.7l.3-1.6 1-.7 1.6.5 1.3-2.3-1.3-1z"
          fill="none"
          stroke="currentColor"
          stroke-width="1.2"
          stroke-linejoin="round"
        />
      </svg>
    </a>
  </footer>
</aside>

<style>
  .sidebar {
    display: flex;
    flex-direction: column;
    width: 17rem;
    flex-shrink: 0;
    background: var(--bg-elev);
    border-right: 1px solid var(--border);
  }

  /* `hidden` on an element with its own `display` rule needs the reminder. */
  .sidebar[hidden] {
    display: none;
  }

  .brand-row {
    display: flex;
    align-items: center;
    gap: 0.25rem;
    padding: 0.85rem 0.5rem 0.75rem 0.75rem;
    border-bottom: 1px solid var(--border);
  }

  /* Decorative here — the adjacent text already names the app, so the mark
   * is aria-hidden rather than duplicating it for screen readers. */
  .brand {
    flex: 1;
    min-width: 0;
    display: flex;
    align-items: center;
    gap: 0.65rem;
    text-decoration: none;
  }

  .sidebar-hide {
    flex-shrink: 0;
    display: inline-flex;
    padding: 0.35rem;
    border: 0;
    border-radius: 6px;
    background: none;
    color: var(--fg-dim);
    cursor: pointer;
  }

  .sidebar-hide:hover {
    color: var(--fg);
    background: var(--bg-hover);
  }

  /* The svg arrives through {@html}, outside the scoping hash: :global. */
  .mark {
    display: inline-flex;
    flex-shrink: 0;
  }

  .mark :global(svg) {
    width: 30px;
    height: 30px;
    display: block;
  }

  .brand span {
    font-size: 1.03rem;
    font-weight: 640;
    letter-spacing: -0.015em;
    color: var(--accent-text);
  }

  /* Project Mode's sidebar: the scheme's accent tint, so the mode reads at
   * a glance; its rows and cards stay on the elevated surface. */
  .sidebar.project-mode {
    background: var(--accent-tint);
  }

  /* --bg-hover is all but the tint itself; hover and the current state
   * take the elevated surface instead. */
  .sidebar.project-mode :is(
      .row.active,
      .row:hover,
      .back:hover,
      .project-name:hover,
      .sidebar-hide:hover,
      .gear:hover
    ) {
    background: var(--bg-elev);
  }

  .mode-picker {
    position: relative;
    margin: 0.6rem 0.75rem 0;
  }

  .mode-button,
  .mode-option {
    box-sizing: border-box;
    display: flex;
    align-items: center;
    gap: 0.45rem;
    width: 100%;
    padding: 0.4rem 0.55rem;
    border: 0;
    background: none;
    color: var(--fg);
    font: inherit;
    font-size: 0.9rem;
    text-align: left;
    cursor: pointer;
  }

  .mode-button {
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg-elev);
    font-weight: 600;
  }

  .mode-button :global(.icon),
  .mode-option :global(.icon) {
    color: var(--accent-text);
  }

  .mode-label {
    flex: 1;
    min-width: 0;
  }

  .chevron,
  .check {
    flex-shrink: 0;
    color: var(--fg-dim);
  }

  .mode-button[aria-expanded="true"] .chevron {
    transform: rotate(180deg);
  }

  .mode-menu {
    position: absolute;
    top: calc(100% + 0.25rem);
    left: 0;
    right: 0;
    z-index: 5;
    margin: 0;
    padding: 0.25rem;
    list-style: none;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg-elev);
    box-shadow: 0 2px 8px rgb(0 0 0 / 18%);
  }

  .mode-option {
    border-radius: 6px;
  }

  .mode-option:hover {
    background: var(--bg-hover);
  }

  .mode-option[aria-current="true"] {
    font-weight: 600;
  }

  .mode-option[aria-current="true"] .check {
    color: var(--accent-text);
  }

  .new-project {
    margin: 0.75rem;
  }

  .new-project input {
    box-sizing: border-box;
    width: 100%;
    padding: 0.45rem 0.6rem;
    border: 1px solid var(--accent);
    border-radius: 8px;
    background: var(--bg);
    color: var(--fg);
    font: inherit;
  }

  .name-error {
    margin: 0.3rem 0 0;
    font-size: 0.8rem;
    color: var(--danger);
  }

  .drill {
    display: flex;
    align-items: center;
    gap: 0.25rem;
    margin: 0.6rem 0.5rem 0;
  }

  .back {
    display: inline-flex;
    flex-shrink: 0;
    padding: 0.35rem;
    border-radius: 6px;
    color: var(--fg-dim);
  }

  .back:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .project-name {
    flex: 1;
    min-width: 0;
    display: flex;
    align-items: center;
    gap: 0.4rem;
    padding: 0.3rem 0.4rem;
    border-radius: 6px;
    color: var(--fg);
    font-weight: 600;
    text-decoration: none;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .project-name:hover {
    background: var(--bg-hover);
  }

  .project-name.active {
    color: var(--accent-text);
  }

  .projects {
    display: flex;
    flex-direction: column;
    gap: 0.45rem;
    padding-top: 0.2rem;
  }

  /* A project is a card, not a row: it stands apart from the chat lists. */
  .project-card {
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
    padding: 0.55rem 0.7rem;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--bg-elev);
    color: var(--fg);
    text-decoration: none;
  }

  .project-card:hover {
    border-color: var(--accent);
  }

  .project-card.active {
    border-color: var(--accent);
    box-shadow: inset 3px 0 0 var(--accent);
  }

  .card-name {
    display: flex;
    align-items: center;
    gap: 0.45rem;
    min-width: 0;
    font-size: 0.95rem;
    font-weight: 600;
  }

  .card-name :global(.icon),
  .project-name :global(.icon) {
    color: var(--accent-text);
  }

  .name-text {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .card-meta {
    font-size: 0.78rem;
    color: var(--fg-dim);
  }

  .card-uploads {
    font-size: 0.78rem;
    color: var(--accent-text);
  }

  /* A project's automatic work, beside its uploads. */
  .card-activity {
    font-size: 0.78rem;
    color: var(--accent-text);
  }

  /* Files a chat changed since the owner last looked at them. */
  .card-files {
    font-size: 0.78rem;
    color: var(--accent-text);
  }

  .mode-count {
    flex-shrink: 0;
    min-width: 1.1rem;
    padding: 0 0.3rem;
    box-sizing: border-box;
    border-radius: 999px;
    background: var(--accent);
    color: var(--on-accent);
    font-size: 0.72rem;
    font-weight: 600;
    line-height: 1.1rem;
    text-align: center;
  }

  .mode-activity {
    font-size: 0.8rem;
    font-weight: 400;
    color: var(--fg-dim);
  }

  .new {
    margin: 0.75rem;
    padding: 0.5rem;
    background: var(--accent);
    color: var(--on-accent);
    border: 0;
    border-radius: 8px;
    font: inherit;
    font-weight: 600;
    cursor: pointer;
  }

  /* Positioned: it scrolls, and a row's hidden waiting count must stay inside. */
  .list {
    position: relative;
    flex: 1;
    overflow-y: auto;
    padding: 0 0.5rem 0.5rem;
  }

  h2 {
    margin: 0.7rem 0.4rem 0.25rem;
    font-size: 0.7rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--fg-dim);
  }

  .row {
    display: flex;
    align-items: center;
    border-radius: 8px;
  }

  .row:hover {
    background: var(--bg-hover);
  }

  .row.active {
    background: var(--accent-tint);
  }

  .title {
    flex: 1;
    min-width: 0;
    display: flex;
    align-items: baseline;
    gap: 0.3rem;
    text-align: left;
    text-decoration: none;
    background: none;
    border: 0;
    color: var(--fg);
    font: inherit;
    font-size: 0.9rem;
    padding: 0.45rem 0.5rem;
    border-radius: 8px;
    cursor: pointer;
    white-space: nowrap;
  }

  .title-text {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* Beside a title two of the project's chats share. */
  .chat-number {
    flex-shrink: 0;
    font-size: 0.8rem;
    font-weight: 400;
    color: var(--fg-dim);
  }

  /* A reply running in the chat, or activity since it was last seen. */
  .row-busy {
    flex-shrink: 0;
    align-self: center;
    width: 0.7rem;
    height: 0.7rem;
    box-sizing: border-box;
    border: 2px solid var(--border);
    border-top-color: var(--accent-text);
    border-radius: 50%;
    animation: row-spin 0.8s linear infinite;
  }

  @keyframes row-spin {
    to {
      transform: rotate(360deg);
    }
  }

  .row-unread {
    flex-shrink: 0;
    align-self: center;
    width: 0.5rem;
    height: 0.5rem;
    border-radius: 50%;
    background: var(--accent-text);
  }

  /* What waits for the user in a project chat: live from the feed, else
   * the list's static count. */
  .row-waiting {
    flex-shrink: 0;
    margin-left: auto;
    display: inline-flex;
    align-items: center;
    gap: 0.2rem;
    font-size: 0.78rem;
    font-weight: 600;
    color: var(--accent-text);
  }

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  .row.active .title {
    color: var(--accent-text);
    font-weight: 600;
  }

  .delete {
    background: none;
    border: 0;
    color: var(--fg-dim);
    padding: 0.35rem;
    margin-right: 0.25rem;
    border-radius: 6px;
    cursor: pointer;
    visibility: hidden;
  }

  .row:hover .delete,
  .row:focus-within .delete,
  .row.active .delete {
    visibility: visible;
  }

  .delete:hover {
    color: var(--danger);
    background: var(--danger-tint);
  }

  .empty {
    margin: 0.7rem 0.4rem;
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  footer {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    padding: 0.45rem 0.5rem 0.45rem 0.9rem;
    border-top: 1px solid var(--border);
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  .user {
    flex: 1;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .gear {
    flex-shrink: 0;
    display: inline-flex;
    padding: 0.35rem;
    border-radius: 6px;
    color: var(--fg-dim);
  }

  .gear:hover {
    color: var(--fg);
    background: var(--bg-hover);
  }

  @media (max-width: 760px) {
    .sidebar {
      position: fixed;
      inset: 0 auto 0 0;
      z-index: 30;
      transform: translateX(-100%);
      transition: transform 0.2s ease;
    }

    /* Focusability fallback under the inert/aria-hidden pair: the build
     * target (Vite's 'modules' floor) predates
     * `inert` support, and on such browsers the transform-hidden drawer's
     * controls stayed tab-reachable. visibility:hidden removes the subtree
     * from the tab order wherever a descendant doesn't re-declare
     * visibility — which is why the .delete touch rule below is scoped to
     * the OPEN drawer. The delayed visibility transition sits on the closed
     * state only: closing hides after the 0.2s slide-out; opening picks up
     * the base rule's transition, so the flip to visible is immediate. */
    .sidebar:not(.open) {
      visibility: hidden;
      transition: transform 0.2s ease, visibility 0s 0.2s;
    }

    /* A descendant that re-declares visibility rejoins the tab order despite
     * the hidden ancestor — and the desktop hover/focus-within/active rules
     * above do exactly that (the ACTIVE row's delete is visible with no
     * hover). Equal specificity, later in the cascade: this wins while
     * closed. */
    .sidebar:not(.open) .delete {
      visibility: hidden;
    }

    .sidebar.open {
      transform: translateX(0);
    }

    /* Touch has no hover; keep the affordance reachable — while open only,
     * or its re-declared visibility would rejoin the closed drawer's Delete
     * buttons to the tab order. */
    .sidebar.open .delete {
      visibility: visible;
    }
  }

  /* After the drawer rules, which it must override. */
  @media (prefers-reduced-motion: reduce) {
    .sidebar,
    .sidebar:not(.open) {
      transition: none;
    }

    .row-busy {
      animation: none;
    }
  }
</style>
