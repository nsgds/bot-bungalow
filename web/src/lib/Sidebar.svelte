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
  import { tick, untrack } from "svelte";
  import { api, type Conversation, type Project, type RecentFile } from "./api";
  import { fileEditRevision } from "./fileEdits.svelte";
  import { changedFilesLine } from "./fileWords";
  import Icon from "./Icon.svelte";
  import { sharedTitles, titleShared } from "./mentions";
  import { rowWaiting } from "./chatMail";
  import { build, plainLeftClick } from "./router";
  import { DRAWER_QUERY, loadFolded, OPEN_SECTIONS, saveFolded, type DrilledSections } from "./sidebarState";
  import { parseTimestamp, relativeTime, serverNow } from "./time";
  import { uploadLine, uploadStatus } from "./uploadStatus.svelte";
  import { uploadRevision } from "./uploads.svelte";
  import {
    chatMark,
    keyHeldUntil,
    liveWaiting,
    markWords,
    modeActivity,
    modeActivityText,
    projectLine,
    projectWaiting,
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
    onnewprojectchat = () => {},
    onprojectpage = () => {},
    onnewproject = () => {},
    onopenfile = () => {},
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
    drilled?: {
      id: string;
      name: string;
      chats: Conversation[] | null;
      failed?: boolean;
      /* Locked, its chats and files can't be read. */
      encrypted?: boolean;
      locked?: boolean;
    } | null;
    /* The project whose page (or new-chat page) is open. */
    activeProjectId?: string | null;
    canCreateProjects?: boolean;
    onopenproject?: (id: string) => void;
    onnewprojectchat?: (id: string) => void;
    /* The project's page on a tab: All files, or the waiting line (Chats,
     * at its Waiting list). */
    onprojectpage?: (id: string, tab: "files" | "chats", waiting?: boolean) => void;
    /* New project, from the list or the switcher: its page. */
    onnewproject?: () => void;
    /* A Recent files row: the file in its project's viewer. */
    onopenfile?: (projectId: string, fileId: string) => void;
  } = $props();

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
  /* ---- the drilled project ------------------------------------------- */

  const CHATS_SHOWN = 5;
  const RECENT_FILES = 6;
  let showOlder = $state(false);
  let folded = $state<DrilledSections>({ ...OPEN_SECTIONS });
  let projectsOpen = $state(false);
  let projectPicker = $state<HTMLElement | null>(null);
  let projectButton = $state<HTMLButtonElement | null>(null);
  let recent = $state<RecentFile[] | null>(null);
  let recentFailed = $state(false);

  let foldedLoaded = $state(false);
  void loadFolded().then((stored) => {
    folded = stored;
    foldedLoaded = true;
  });

  function fold(section: keyof DrilledSections): void {
    folded = { ...folded, [section]: !folded[section] };
    void saveFolded(folded);
  }

  const drilledId = $derived(drilled?.id ?? null);
  /* Another project: its older chats start hidden and its menu shut. */
  $effect(() => {
    void drilledId;
    untrack(() => {
      showOlder = false;
      projectsOpen = false;
    });
  });

  const olderCount = $derived(Math.max(0, (drilled?.chats?.length ?? 0) - CHATS_SHOWN));
  /* The open chat is never among the hidden. */
  const activeHidden = $derived(
    activeId !== null && (drilled?.chats ?? []).findIndex((chat) => chat.id === activeId) >= CHATS_SHOWN,
  );
  const allChats = $derived(showOlder || activeHidden);
  const drilledGroups = $derived(
    drilled?.chats ? grouped(allChats ? drilled.chats : drilled.chats.slice(0, CHATS_SHOWN)) : [],
  );
  const waitingTotal = $derived(drilled === null ? 0 : projectWaiting(drilled.id, drilled.chats));

  /* Recent files are fetched only while the section can be seen: one
   * request at a time, a burst of changes (a turn's writes, a hand edit and
   * the browser's refresh after it) folded into the next. A failed
   * background refetch keeps what is shown; the Retry line is for a first
   * load. */
  const RECENT_DEBOUNCE_MS = 250;
  const recentVisible = $derived(
    foldedLoaded && drilledId !== null && drilled?.locked !== true && !folded.files && !offCanvas && !hidden,
  );
  const recentKey = $derived(
    drilledId === null ? null : `${drilledId}:${uploadRevision(drilledId)}:${fileEditRevision(drilledId)}`,
  );
  let recentFor: string | null = null;
  let recentLoaded: string | null = null;
  let recentBusy = false;
  let recentAgain = false;
  let recentTimer: ReturnType<typeof setTimeout> | undefined;

  async function loadRecent(): Promise<void> {
    clearTimeout(recentTimer);
    if (recentBusy) {
      recentAgain = true;
      return;
    }
    const projectId = drilledId;
    const key = recentKey;
    if (projectId === null || key === null) return;
    recentBusy = true;
    let files: RecentFile[] | null = null;
    try {
      files = await api.files.recent(projectId, RECENT_FILES);
    } catch {
      /* below */
    }
    recentBusy = false;
    if (sidebarGone) return;
    if (projectId === drilledId) {
      if (files !== null) {
        recent = files;
        recentFailed = false;
      } else if (recent === null) {
        recentFailed = true;
      }
      recentLoaded = key;
    }
    if (recentAgain || (recentVisible && recentKey !== recentLoaded)) {
      recentAgain = false;
      if (recentVisible && recentKey !== recentLoaded) void loadRecent();
    }
  }

  function retryRecent(): void {
    recentFailed = false;
    recentLoaded = null;
    void loadRecent();
  }

  $effect(() => {
    const projectId = drilledId;
    const key = recentKey;
    const visible = recentVisible;
    untrack(() => {
      if (projectId !== recentFor) {
        recentFor = projectId;
        recent = null;
        recentFailed = false;
        recentLoaded = null;
        clearTimeout(recentTimer);
        if (projectId !== null && visible) void loadRecent();
        return;
      }
      if (!visible || key === recentLoaded) return;
      clearTimeout(recentTimer);
      if (recentLoaded === null && recent === null) void loadRecent();
      else recentTimer = setTimeout(() => void loadRecent(), RECENT_DEBOUNCE_MS);
    });
  });

  let sidebarGone = false;
  $effect(() => () => {
    sidebarGone = true;
    clearTimeout(recentTimer);
  });

  function pickProject(go: () => void): void {
    projectsOpen = false;
    go();
  }

  function closeProjects(refocusButton: boolean): void {
    projectsOpen = false;
    if (refocusButton) projectButton?.focus();
  }

  /* As the mode picker's: on the document, so a mouse-opened menu closes. */
  $effect(() => {
    if (!projectsOpen) return;
    const onPointer = (event: PointerEvent) => {
      if (!projectPicker?.contains(event.target as Node)) closeProjects(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      closeProjects(projectPicker?.contains(document.activeElement) ?? false);
    };
    const onFocus = (event: FocusEvent) => {
      if (!projectPicker?.contains(event.target as Node)) closeProjects(false);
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

  $effect(() => {
    if (offCanvas || hidden || drilled === null) projectsOpen = false;
  });

  /* The current project, then the most recently active others (the
   * list's order); "All projects" reaches the rest. */
  const SWITCHER_OTHERS = 8;
  const switcherProjects = $derived.by(() => {
    if (drilled === null) return [];
    const others = projects.filter((project) => project.id !== drilled.id).slice(0, SWITCHER_OTHERS);
    return [
      { id: drilled.id, name: drilled.name, encrypted: drilled.encrypted === true },
      ...others.map((p) => ({ id: p.id, name: p.name ?? "Locked project", encrypted: p.encrypted === true })),
    ];
  });
  const moreProjects = $derived(projects.length > SWITCHER_OTHERS + 1);

  /* What the hidden older chats carry: one unread, and what waits in them. */
  const hiddenMarks = $derived.by(() => {
    const hiddenRows = allChats || drilled?.chats == null ? [] : drilled.chats.slice(CHATS_SHOWN);
    return marksOf(hiddenRows);
  });
  /* The same for the whole list, for the folded Chats header. */
  const allMarks = $derived(marksOf(drilled?.chats ?? []));

  function marksOf(rows: Conversation[]): { unread: boolean; waiting: number } {
    let unread = false;
    let waiting = 0;
    for (const row of rows) {
      if (chatMark(row.id)?.unread) unread = true;
      waiting += rowWaiting(liveWaiting(row))?.total ?? 0;
    }
    return { unread, waiting };
  }

  function marksWords(marks: { unread: boolean; waiting: number }): string {
    const parts: string[] = [];
    if (marks.unread) parts.push("new activity");
    if (marks.waiting > 0) parts.push(`${marks.waiting} waiting`);
    return parts.length === 0 ? "" : `, ${parts.join(", ")}`;
  }

  function waitingWords(count: number): string {
    return `${count} waiting for you`;
  }

  function parentLabel(path: string): string {
    return path === "" ? "" : path.split("/").at(-1) ?? "";
  }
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
      <button class="new" aria-label="New project" onclick={onnewproject}>
        <span aria-hidden="true">+</span><span class="new-label">&nbsp;New project</span>
      </button>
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
          <span class="card-name"
            ><Icon name={project.encrypted ? "lock" : "folder"} /><span class="name-text"
              >{project.name ?? "Locked project"}</span
            ></span
          >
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
    <div class="drill" bind:this={projectPicker}>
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
        ><Icon name={drilled.encrypted ? "lock" : "folder"} /><span class="name-text">{drilled.name}</span
        >{#if keyHeldUntil(drilled.id) !== null}<span
            class="key-held"
            title="Key on the server for automatic replies until {keyHeldUntil(drilled.id)}"
            ><Icon name="key" /><span class="sr-only"
              >Key on the server for automatic replies until {keyHeldUntil(drilled.id)}</span
            ></span
          >{/if}</a
      >
      <button
        type="button"
        class="switch"
        bind:this={projectButton}
        aria-label="Switch project"
        title="Switch project"
        aria-expanded={projectsOpen}
        aria-controls="project-menu"
        onclick={() => (projectsOpen = !projectsOpen)}
      >
        <svg class="chevron" viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">
          <path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" />
        </svg>
      </button>
      {#if projectsOpen}
        <ul class="mode-menu project-menu" id="project-menu">
          {#each switcherProjects as option (option.id)}
            {@const waits = projectWaiting(option.id)}
            <li>
              <a
                class="mode-option"
                href={build({ kind: "project", id: option.id })}
                aria-current={option.id === drilled.id ? "true" : undefined}
                onclick={(event) => link(event, () => pickProject(() => onopenproject(option.id)))}
              >
                <Icon name={option.encrypted ? "lock" : "folder"} />
                <span class="mode-label switch-name">{option.name}</span>
                {#if waits > 0}
                  <span class="row-waiting" aria-hidden="true"><Icon name="mail" />{waits}</span>
                  <span class="sr-only">{`, ${waitingWords(waits)}`}</span>
                {/if}
                {#if option.id === drilled.id}
                  <svg class="check" viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">
                    <path d="M3.5 8.5l3 3 6-7" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" />
                  </svg>
                {/if}
              </a>
            </li>
          {/each}
          {#if projectsStatus === "loading"}
            <li class="switch-note">Loading…</li>
          {:else if projectsStatus === "failed"}
            <li class="switch-note">Your projects couldn't be loaded.</li>
          {/if}
          <li class="switch-rule" aria-hidden="true"></li>
          <li>
            <a
              class="mode-option switch-link"
              href={build({ kind: "projects" })}
              onclick={(event) => link(event, () => pickProject(() => onmode("project")))}
              >{moreProjects ? `All projects (${projects.length})` : "All projects"}</a
            >
          </li>
          {#if canCreateProjects}
            <li>
              <a
                class="mode-option switch-link"
                href={build({ kind: "projects-new" })}
                onclick={(event) => link(event, () => pickProject(onnewproject))}>+ New project</a
              >
            </li>
          {/if}
        </ul>
      {/if}
    </div>
    {#if !drilled.locked}
      <button
        class="new"
        aria-label={`New chat in ${drilled.name}`}
        onclick={() => onnewprojectchat(drilled!.id)}
      >
        <span aria-hidden="true">+</span><span class="new-label">&nbsp;New chat</span>
      </button>
    {/if}
    <nav class="list">
      {#if waitingTotal > 0}
        <a
          class="waiting-line"
          href={build({ kind: "project", id: drilled.id })}
          onclick={(event) => link(event, () => onprojectpage(drilled!.id, "chats", true))}
          ><Icon name="mail" /><span class="waiting-words">{waitingWords(waitingTotal)}</span><span
            class="waiting-show"
            >Show ›</span
          ></a
        >
      {/if}
      <div class="section-head">
        <button type="button" class="fold" aria-expanded={!folded.chats} onclick={() => fold("chats")}>
          <svg class="fold-mark" viewBox="0 0 16 16" width="10" height="10" aria-hidden="true">
            <path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
          Chats{#if drilled.chats !== null && !drilled.locked}<span class="sr-only">{", "}</span><span class="section-count">{drilled.chats.length}</span>{/if}
          {#if folded.chats}
            {#if allMarks.unread}<span class="row-unread" aria-hidden="true"></span>{/if}
            {#if allMarks.waiting > 0}<span class="row-waiting" aria-hidden="true"><Icon name="mail" />{allMarks.waiting}</span>{/if}
            {#if activeId !== null && drilled.chats?.some((chat) => chat.id === activeId)}<span
                class="open-inside"
                aria-hidden="true"
              ></span>{/if}
            <span class="sr-only"
              >{marksWords(allMarks)}{activeId !== null && drilled.chats?.some((chat) => chat.id === activeId)
                ? ", open chat inside"
                : ""}</span
            >
          {/if}
        </button>
      </div>
      {#if !folded.chats && drilled.locked}
        <p class="empty">Unlock the project to see its chats.</p>
      {:else if !folded.chats}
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
          {#if olderCount > 0 && !allChats}
            <button type="button" class="more" onclick={() => (showOlder = true)}
              >Show {olderCount} older{#if hiddenMarks.unread}<span class="row-unread" aria-hidden="true"
                ></span>{/if}{#if hiddenMarks.waiting > 0}<span class="row-waiting" aria-hidden="true"
                  ><Icon name="mail" />{hiddenMarks.waiting}</span
                >{/if}<span class="sr-only">{marksWords(hiddenMarks)}</span></button
            >
          {:else if olderCount > 0 && showOlder && !activeHidden}
            <button type="button" class="more" onclick={() => (showOlder = false)}>Show fewer</button>
          {/if}
        {/if}
      {/if}
      {#if !drilled.locked}
      <div class="section-head">
        <button type="button" class="fold" aria-expanded={!folded.files} onclick={() => fold("files")}>
          <svg class="fold-mark" viewBox="0 0 16 16" width="10" height="10" aria-hidden="true">
            <path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
          Recent files
        </button>
        <a
          class="all-files"
          href={build({ kind: "project", id: drilled.id })}
          onclick={(event) => link(event, () => onprojectpage(drilled!.id, "files"))}>All files →</a
        >
      </div>
      {#if foldedLoaded && !folded.files}
        {#if recent === null}
          {#if recentFailed}
            <p class="empty">
              Recent files couldn't be loaded. <button type="button" class="retry" onclick={retryRecent}>Retry</button>
            </p>
          {:else}
            <p class="empty">Loading…</p>
          {/if}
        {:else if recent.length === 0}
          <p class="empty">No files yet</p>
        {:else}
          {#each recent as file (file.id)}
            <div class="row">
              <a
                class="title file-title"
                href={build({ kind: "project", id: drilled.id, file: file.id })}
                title={file.path === "" ? file.name : `${file.path}/${file.name}`}
                onclick={(event) => link(event, () => onopenfile(drilled!.id, file.id))}
              >
                <Icon name="file" /><span class="title-text">{file.name}</span>{#if file.path !== ""}<span
                    class="file-folder">{parentLabel(file.path)}</span
                  >{/if}{#if file.changed_unseen}<span class="changed-mark" aria-hidden="true"></span><span
                    class="sr-only">, changed by a chat since you last looked</span
                  >{:else}<span class="file-when">{relativeTime(file.latest.created_at)}</span>{/if}
              </a>
            </div>
          {/each}
        {/if}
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

  .key-held {
    flex-shrink: 0;
    margin-left: 0.25rem;
    color: var(--fg-dim);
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

  /* ---- the drilled project (M19) ---- */
  .drill {
    position: relative;
  }

  .switch {
    flex-shrink: 0;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 1.9rem;
    height: 1.9rem;
    padding: 0;
    border: 0;
    border-radius: 6px;
    background: none;
    color: var(--fg-dim);
    cursor: pointer;
  }

  .switch:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .switch[aria-expanded="true"] .chevron {
    transform: rotate(180deg);
  }

  .project-menu {
    max-height: min(24rem, 60vh);
    overflow-y: auto;
  }

  .project-menu .mode-option {
    text-decoration: none;
    font-weight: 400;
  }

  .project-menu .mode-option[aria-current="true"] {
    font-weight: 600;
  }

  .switch-name {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .project-menu .switch-link {
    color: var(--accent-text);
  }

  .switch-note {
    padding: 0.4rem 0.55rem;
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  .switch-rule {
    height: 1px;
    margin: 0.25rem 0.3rem;
    background: var(--border);
  }

  .waiting-line {
    display: flex;
    align-items: center;
    gap: 0.45rem;
    margin: 0.5rem 0 0.15rem;
    padding: 0.5rem 0.65rem;
    border-radius: 8px;
    background: var(--accent);
    color: var(--on-accent);
    font-size: 0.88rem;
    font-weight: 600;
    text-decoration: none;
  }

  .waiting-words {
    flex: 1;
    min-width: 0;
  }

  .waiting-show {
    font-weight: 400;
    font-size: 0.82rem;
  }

  .section-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    margin: 0.7rem 0.1rem 0.15rem;
  }

  .fold {
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
    padding: 0.2rem 0.3rem;
    border: 0;
    border-radius: 6px;
    background: none;
    color: var(--fg-dim);
    font: inherit;
    font-size: 0.7rem;
    font-weight: 600;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    cursor: pointer;
  }

  .fold:hover {
    background: var(--bg-hover);
  }

  .fold[aria-expanded="false"] .fold-mark {
    transform: rotate(-90deg);
  }

  .section-count {
    font-weight: 500;
    letter-spacing: 0;
  }

  .fold .row-waiting {
    margin-left: 0.1rem;
    text-transform: none;
    letter-spacing: 0;
  }

  .open-inside {
    width: 0.45rem;
    height: 0.45rem;
    border: 1.5px solid var(--accent-text);
    border-radius: 50%;
  }

  .all-files {
    font-size: 0.8rem;
    color: var(--accent-text);
    text-decoration: none;
  }

  .all-files:hover {
    text-decoration: underline;
  }

  .more {
    display: flex;
    align-items: center;
    gap: 0.4rem;
    width: 100%;
    margin: 0.1rem 0;
    padding: 0.4rem 0.6rem;
    border: 0;
    border-radius: 8px;
    background: none;
    color: var(--accent-text);
    font: inherit;
    font-size: 0.85rem;
    text-align: left;
    cursor: pointer;
  }

  .more:hover {
    background: var(--bg-hover);
  }

  .retry {
    border: 0;
    padding: 0;
    background: none;
    color: var(--accent-text);
    font: inherit;
    text-decoration: underline;
    cursor: pointer;
  }

  .file-title {
    align-items: center;
  }

  .file-title :global(.icon) {
    flex-shrink: 0;
    color: var(--fg-dim);
  }

  .file-folder {
    flex-shrink: 1;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-size: 0.78rem;
    color: var(--fg-dim);
  }

  .file-when {
    flex-shrink: 0;
    margin-left: auto;
    font-size: 0.75rem;
    color: var(--fg-dim);
  }

  .changed-mark {
    flex-shrink: 0;
    margin-left: auto;
    width: 0.5rem;
    height: 0.5rem;
    border-radius: 50%;
    background: var(--accent-text);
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
