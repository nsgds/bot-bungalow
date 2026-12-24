<script lang="ts">
  import { onMount, tick, untrack } from "svelte";
  import {
    api,
    ApiError,
    BACKGROUND,
    keyRequested,
    isProjectModeOff,
    lockedProjectOf,
    onProjectLocked,
    onProjectModeOff,
    type Conversation,
    type Me,
    type ModelOption,
    type Modes,
    type Project,
  } from "./lib/api";
  import { isFileDrag } from "./lib/attachments";
  import ChatView from "./lib/ChatView.svelte";
  import Icon from "./lib/Icon.svelte";
  import NewChat from "./lib/NewChat.svelte";
  import RenameTitle from "./lib/RenameTitle.svelte";
  import {
    build,
    fileOf,
    isAdminRoute,
    panelOf,
    parse,
    plainLeftClick,
    samePanel,
    sameRoute,
    type PageRequest,
    type Route,
  } from "./lib/router";
  import { mayLeave } from "./lib/leaveGuard";
  import Settings from "./lib/Settings.svelte";
  import Sidebar from "./lib/Sidebar.svelte";
  import Trail from "./lib/Trail.svelte";
  import {
    DRAWER_QUERY,
    applySidebarHint,
    initialCollapsed,
    loadCollapsed,
    saveCollapsed,
  } from "./lib/sidebarState";
  import { describeApiError } from "./lib/format";
  import { DELETE_CHAT_QUESTION, DELETE_CHAT_UNCHECKED, deleteChatQuestion } from "./lib/chatMail";
  import { loadSettings, readScopedItem, scopedUid, writeScopedItem } from "./lib/toggles";
  import { parseTimestamp, serverNow } from "./lib/time";
  import { purgeKept } from "./lib/keptDraft";
  import { forgetUnsent, purgeNewChats, purgeUnsent } from "./lib/unsentMemory";
  import { dropAtLock } from "./lib/uploads.svelte";
  import {
    activity,
    activityAnnouncement,
    forgetProject,
    onFeedEvent,
    startFeed,
    stopFeed,
  } from "./lib/projectFeed.svelte";
  import type { AppMode } from "./lib/Sidebar.svelte";

  /* The view IS the route (router.ts), plus what a route cannot carry:
   * pendingSend/pendingAttachments/pendingReasoningLevel — the first
   * message of a just-created conversation (text + uploaded attachment ids
   * + the reasoning level the new-chat composer showed, M3.5; null = the
   * model's default), handed to ChatView to send on mount — and
   * pendingAnswer, a question the project page's Open and answer has the
   * chat answer on mount. Never in the URL: Back or a reload only opens. */
  type View =
    | Exclude<Route, { kind: "chat" }>
    | {
        kind: "chat";
        id: string;
        pendingSend?: string;
        pendingAttachments?: string[];
        pendingReasoningLevel?: string | null;
        pendingAnswer?: string;
      };

  let me = $state<Me | null>(null);
  /* A request refused because Project Mode is off, before identity landed:
   * off, whatever that answer says. */
  let refusedEarly = $state(false);
  /* Refusals seen: an /api/me re-read asked before the latest cannot turn
   * the mode back on. */
  let refusals = 0;
  /* A chat the server refused as a project chat while the mode is off, its
   * row not held: the off page, never "not found". */
  let refusedChatId = $state<string | null>(null);
  /* Unknown until identity lands: the project pages render as they always
   * did, and a refusal says off. */
  const projectMode = $derived(me === null ? !refusedEarly : me.modes.project);
  let models = $state<ModelOption[] | null>(null);
  let modelsFailed = $state(false);
  /* Simple Mode's chats; a project's are in projectChats. */
  let conversations = $state<Conversation[]>([]);
  let projects = $state<Project[]>([]);
  /* The list's first GET: until it answers, "no projects" is not known. */
  let projectsStatus = $state<"loading" | "ready" | "failed">("loading");
  /* Every local change to `projects` bumps this: a list GET sent before one
   * would undo it (a created project gone, a rename reverted, a deleted one
   * back), so its answer is not applied. */
  let projectEdits = 0;
  let projectsAsked = 0;
  /* projectEdits when a project's page last opened (its GET goes out then). */
  let editsAtPageOpen = 0;
  function editProjects(next: Project[]): void {
    projectEdits += 1;
    projects = next;
  }
  /* The chats of the one project the page is in (its page, its new-chat
   * page, or one of its chats): the sidebar's drilled list, and where the
   * header finds an open project chat's row. */
  let projectChats = $state<{
    projectId: string;
    chats: Conversation[] | null;
    /* The chats GET failed: the project is gone (404), or no answer. */
    error?: "missing" | "failed";
    /* No answer has come yet: `chats` holds only what was added since (the
     * lists show them), not the project's list. */
    unknown?: true;
  } | null>(null);
  /* The mode the app is in. Every page that belongs to one sets it (the new
   * chat or a Simple chat: Simple; the Projects home, a project's pages or
   * one of its chats: Project); the pages that belong to neither (Settings,
   * Admin, not-found) keep it, and it is remembered per device and user for
   * a reload onto one of those. */
  let appMode = $state<AppMode>("simple");
  /* False until the first list lands; a chat id absent from an unloaded
   * list is not "not found" yet. */
  let listLoaded = $state(false);
  let view = $state<View>(parse(location.pathname) ?? { kind: "new" });
  /* A chat id the server was asked about and does not have (for this user).
   * Explicit state, not derived from the list: a later sidebar refresh must
   * not turn the open conversation into a not-found page. */
  let notFoundId = $state<string | null>(null);
  let drawerOpen = $state(false);
  /* The desktop sidebar hidden entirely. Starts from what prepaint painted
   * (so hydration changes nothing on screen); the user's own uid-scoped
   * choice replaces it once identity resolves, and every change writes it
   * back and rewrites the hint. Below the breakpoint (the same query
   * Sidebar keys its drawer on) the flag is ignored and show/hide open and
   * close the drawer. */
  let sidebarCollapsed = $state(initialCollapsed());
  /* A change made before the scoped read lands wins over it (the read's
   * continuation would otherwise revert the click and erase the hint). */
  let sidebarTouched = false;
  /* Read now: whether the top bar has a Show button depends on it from the
   * first render. */
  let drawerLayout = $state(window.matchMedia(DRAWER_QUERY).matches);
  $effect(() => {
    const query = window.matchMedia(DRAWER_QUERY);
    drawerLayout = query.matches;
    const onChange = (event: MediaQueryListEvent) =>
      keepFocus(() => {
        drawerLayout = event.matches;
        /* Widened past the breakpoint: no drawer, so no backdrop either. */
        if (!event.matches) drawerOpen = false;
      });
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  });

  /* Focus goes to the button that takes the pressed one's place: the
   * sidebar's Hide, or the top bar's Show. */
  function showSidebar(): void {
    if (drawerLayout) drawerOpen = true;
    else setCollapsed(false);
    void tick().then(() => sidebar?.focusToggle());
  }

  function hideSidebar(): void {
    if (drawerLayout) drawerOpen = false;
    else setCollapsed(true);
    void tick().then(() => showButton?.focus());
  }

  /* A change that takes away the control holding focus (a resize, or the
   * boot's read of the saved choice): focus in a sidebar now hidden or
   * off-canvas goes to Show, focus on a Show no longer shown to Hide. */
  function keepFocus(change: () => void): void {
    const active = document.activeElement;
    const inSidebar = active?.closest(".sidebar") != null;
    const onShow = active !== null && active === showButton;
    change();
    const sidebarGone = drawerLayout ? !drawerOpen : sidebarCollapsed;
    if (inSidebar && sidebarGone) void tick().then(() => showButton?.focus());
    else if (onShow && !drawerLayout && !sidebarCollapsed) {
      void tick().then(() => sidebar?.focusToggle());
    }
  }

  function setCollapsed(collapsed: boolean): void {
    sidebarTouched = true;
    sidebarCollapsed = collapsed;
    applySidebarHint(collapsed);
    void saveCollapsed(collapsed);
  }
  let loadError = $state<string | null>(null);
  /* The server was told no user: a login that ran out, or none set up. */
  let signInMissing = $state(false);
  let topbar = $state<HTMLElement | null>(null);
  let showButton = $state<HTMLButtonElement | null>(null);
  let sidebar = $state<{ focusToggle: () => void } | null>(null);

  /* The admin pages (and adminModels/WizardReport behind them) are loaded on
   * demand: Vite emits them as their own chunk, so non-admin users never
   * download them. The server's 403 stays the gate. */
  const loadAdmin = () => import("./lib/Admin.svelte");
  const loadAdminDisk = () => import("./lib/AdminDisk.svelte");
  const loadAdminEndpoint = () => import("./lib/AdminEndpoint.svelte");
  /* Project Mode's pages (the Projects home, a project's chats) are their
   * own chunks too. */
  const loadProjectPage = () => import("./lib/ProjectPage.svelte");
  /* The activity bar, fetched the first time a project of the user's has
   * something automatic to show on one of its pages. */
  const loadActivityBar = () => import("./lib/ActivityBar.svelte");
  const loadProjectsHome = () => import("./lib/ProjectsHome.svelte");
  const loadNewProjectPage = () => import("./lib/NewProjectPage.svelte");

  onMount(() => {
    window.addEventListener("dragover", guardFileDrag);
    window.addEventListener("drop", guardFileDrag);
    window.addEventListener("popstate", onPopState);
    document.addEventListener("visibilitychange", onVisibilityChange);
    const stopListening = onProjectModeOff(projectModeRefused);
    /* A path that is not ours lands on the new chat; the URL says so too. */
    if (parse(location.pathname) === null) history.replaceState(null, "", "/");
    void init();
    return () => {
      window.removeEventListener("dragover", guardFileDrag);
      window.removeEventListener("drop", guardFileDrag);
      window.removeEventListener("popstate", onPopState);
      document.removeEventListener("visibilitychange", onVisibilityChange);
      stopListening();
    };
  });

  /* The first refusal anywhere turns the mode off for the whole shell: a
   * project page or chat becomes the off page. */
  function projectModeRefused(): void {
    refusals += 1;
    if (me === null) refusedEarly = true;
    else setProjectMode(false);
  }

  /* An admin may have switched the mode while the tab was away. */
  function onVisibilityChange(): void {
    if (document.visibilityState !== "visible" || me === null) return;
    const seen = refusals;
    api.me().then(
      (identity) => {
        if (identity.modes.project && seen !== refusals) return;
        setProjectMode(identity.modes.project);
      },
      () => {
        /* the next return to the tab asks again */
      },
    );
  }

  function setProjectMode(on: boolean): void {
    if (me === null || me.modes.project === on) return;
    const hadFocus = document.activeElement !== null && document.activeElement !== document.body;
    me.modes = { ...me.modes, project: on };
    if (on) projectModeReturned();
    /* The page swapped under the user, either way: focus that went with it
     * (a composer, a file row, the off page's link, a project card) goes to
     * the top bar, whose heading names the page now shown. */
    void tick().then(() => {
      const active = document.activeElement;
      if (hadFocus && (active === null || active === document.body)) {
        topbar?.focus({ preventScroll: true });
      }
    });
  }

  /* Nothing of Project Mode was fetched while it was off: the list (left
   * "loading"), and the chats of the project the page is on. The Projects
   * home asks for its own list on arrival. */
  function projectModeReturned(): void {
    if (view.kind !== "projects") void refreshProjects();
    if (routeProjectId !== null) void loadProjectChats(routeProjectId);
    else if (view.kind === "chat" && current === null) void verifyExists(view.id);
  }

  /* A file dropped where nothing accepts it (transcript, sidebar, a
   * composer that is busy or disabled) is otherwise navigated to by the
   * browser, unloading the app and its un-debounced draft. The composer's
   * own handlers run first (target phase, before this bubbles) and cancel
   * the event when they take the drop, so `defaultPrevented` here means
   * "accepted elsewhere" and is left alone; every other file drag is
   * cancelled — dragover as well as drop, since an uncancelled dragover
   * skips the drop event entirely and goes straight to navigation. Text
   * and link drags are not touched. */
  function guardFileDrag(event: DragEvent): void {
    if (event.defaultPrevented || !isFileDrag(event.dataTransfer)) return;
    event.preventDefault();
    if (event.type === "dragover" && event.dataTransfer) event.dataTransfer.dropEffect = "none";
  }

  /* Asks every endpoint, so it takes as long as the slowest: nothing but the
   * new-chat picker waits for it. */
  async function loadModels(): Promise<void> {
    modelsFailed = false;
    try {
      models = await api.models();
    } catch {
      modelsFailed = models === null;
    }
  }

  async function init() {
    void loadModels();
    let identity: Me;
    try {
      [identity, conversations] = await Promise.all([api.me(), api.conversations.list()]);
    } catch (cause) {
      signInMissing = cause instanceof ApiError && cause.status === 401;
      loadError = cause instanceof Error ? cause.message : String(cause);
      return;
    }
    me = refusedEarly ? { ...identity, modes: { ...identity.modes, project: false } } : identity;
    listLoaded = true;
    void forgetKeptDrafts({ project: null, chats: conversations.map((row) => row.id) });
    /* The Projects home fetches its own on arrival. */
    if (projectMode && view.kind !== "projects") void refreshProjects();
    /* The remembered mode matters only on a page of neither mode. */
    void readScopedItem(MODE_KEY).then((stored) => {
      if (routeMode === null && (stored === "simple" || stored === "project")) appMode = stored;
    });
    /* The boot settings sync (colour scheme + toggle defaults). Composers
     * and the Settings page call it too; a cold load on /admin or the
     * not-found page mounts neither, and would paint the pre-paint hint
     * alone until the user reached one. Memoized, so this costs no second
     * GET on the other routes. */
    void loadSettings();
    /* The sidebar's collapse, this user's own: the hint painted
     * whoever used this browser last; the scoped key is the truth. */
    void loadCollapsed().then((collapsed) => {
      if (collapsed === null || sidebarTouched) return;
      keepFocus(() => {
        sidebarCollapsed = collapsed;
        applySidebarHint(collapsed);
      });
    });
    /* The boot URL was applied before identity was known. */
    if (isAdminRoute(view) && !identity.is_admin) apply({ kind: "new" }, "replace");
    else if (view.kind === "chat") void verifyExists(view.id);
  }

  function retryLoad(): void {
    loadError = null;
    void init();
  }

  async function refreshConversations() {
    try {
      conversations = await api.conversations.list();
    } catch {
      /* sidebar staleness is tolerable; the next action retries */
    }
    if (projectMode && projectChats !== null && projectChats.projectId === routeProjectId) {
      void loadProjectChats(projectChats.projectId);
      void refreshProjects();
    }
  }

  async function refreshProjects(init: RequestInit = {}): Promise<void> {
    const asked = ++projectsAsked;
    const edits = projectEdits;
    try {
      const rows = await api.projects.list(init);
      /* A later GET answers instead; one sent before a local change asks again. */
      if (asked !== projectsAsked) return;
      if (edits !== projectEdits) {
        void refreshProjects(init);
        return;
      }
      projects = rows;
      projectsStatus = "ready";
      void purgeOldText(rows);
      void forgetKeptDrafts({ projects: rows.map((row) => row.id) });
    } catch {
      /* as above, once a list is held */
      if (asked === projectsAsked && projectsStatus === "loading") projectsStatus = "failed";
    }
  }

  /* Each arrival on the Projects home refetches: its counts and times are
   * what the page is for, and a failed first load gets another try. */
  $effect(() => {
    if (view.kind !== "projects" || me === null || !projectMode) return;
    untrack(() => void refreshProjects());
  });

  async function loadProjectChats(projectId: string, init: RequestInit = {}): Promise<void> {
    if (projectChats?.projectId !== projectId) projectChats = { projectId, chats: null };
    /* An answer lands only while the page is still on this project, and
     * never over one found gone meanwhile (a GET out across its delete). */
    const lands = () => projectChats?.projectId === projectId && projectChats.error !== "missing";
    try {
      const chats = await api.projects.conversations(projectId, init);
      if (lands()) projectChats = { projectId, chats };
      void forgetKeptDrafts({ project: projectId, chats: chats.map((row) => row.id) });
    } catch (cause) {
      /* Locked: the 423 listener has set what shows. */
      if (!lands() || projectChats === null || lockedProjectOf(cause) !== null) return;
      const missing = cause instanceof ApiError && cause.status === 404;
      /* No answer keeps the rows already held (a refresh that failed must
       * not lose the open chat's row); only a 404 clears them. */
      projectChats = {
        projectId,
        chats: missing ? [] : (projectChats.chats ?? []),
        error: missing ? "missing" : "failed",
        ...(!missing && (projectChats.chats === null || projectChats.unknown === true) ? { unknown: true as const } : {}),
      };
      /* Gone (deleted elsewhere, or Back to a deleted one): the sidebar
       * shows the list, which no longer offers it; its page says so. */
      if (missing) editProjects(projects.filter((row) => row.id !== projectId));
    }
  }

  /* The @ picker opening in one of the project's composers: a chat made on
   * another device since the list loaded shows up. Only for the project
   * the page is in. */
  function refreshProjectChats(projectId: string | null): void {
    if (projectMode && projectId !== null && projectId === routeProjectId) void loadProjectChats(projectId);
  }

  /* The list a page's @ picker and mentions read: null while unknown (not
   * loaded yet, or never answered), so a mention never reads "(deleted)" and
   * the picker never says there is no other chat on a failed load. */
  function mentionChats(projectId: string | null): Conversation[] | null {
    if (projectId === null || projectChats?.projectId !== projectId || projectChats.unknown === true) return null;
    return projectChats.chats;
  }

  function mentionChatsFailed(projectId: string | null): boolean {
    return projectId !== null && projectChats?.projectId === projectId && projectChats.error === "failed";
  }

  /* The project the page belongs to: its page, its new-chat page, or the
   * open chat's project once its row is known. */
  const routeProjectId = $derived.by((): string | null => {
    if (view.kind === "project" || view.kind === "project-new") return view.id;
    if (view.kind === "chat") return current?.project_id ?? null;
    return null;
  });

  $effect(() => {
    const projectId = routeProjectId;
    if (projectMode && projectId !== null && projectChats?.projectId !== projectId) {
      void loadProjectChats(projectId);
    }
  });

  /* A deep link or Back may name a conversation the list does not hold:
   * created on another device since the list loaded, or not this user's.
   * One refetch settles which — only then is it "not found". */
  async function verifyExists(id: string) {
    if (!listLoaded) return;
    const held = () =>
      conversations.some((conversation) => conversation.id === id) ||
      (projectChats?.chats ?? []).some((conversation) => conversation.id === id);
    /* Each await can outlive the navigation that started it; a lookup for
     * a chat the user has left must not touch the lists or the page. */
    const stillOpen = () => view.kind === "chat" && view.id === id;
    if (!held()) await refreshConversations();
    if (!stillOpen()) return;
    if (!held()) {
      /* A project chat (a deep link, or Back into one) is in neither list:
       * its own row says which project to load. */
      try {
        const row = await api.conversations.meta(id);
        if (!stillOpen()) return;
        if (row.project_id !== null) {
          await loadProjectChats(row.project_id);
          if (!stillOpen()) return;
          if (!held() && projectChats?.projectId === row.project_id) {
            projectChats = { ...projectChats, chats: [row, ...(projectChats.chats ?? [])] };
          }
        } else {
          conversations = [row, ...conversations];
        }
      } catch (cause) {
        if (isProjectModeOff(cause)) {
          if (stillOpen()) refusedChatId = id;
          return;
        }
        /* Locked here: its project's page asks for the password. */
        const locked = lockedProjectOf(cause);
        if (locked !== null) {
          if (stillOpen()) apply({ kind: "project", id: locked }, "replace");
          return;
        }
        /* a 404 (or no answer): not found, as before the lookup existed */
      }
    }
    if (!stillOpen()) return;
    if (held()) {
      if (notFoundId === id) notFoundId = null;
    } else if (view.kind === "chat" && view.id === id) {
      notFoundId = id;
    }
  }

  /* Exposed on the component and passed to the page components: an in-app
   * navigation to any path router.ts understands (anything else is "/"). */
  export function navigate(path: string, mode: "push" | "replace" = "push"): void {
    apply(parse(path) ?? { kind: "new" }, mode);
  }

  /* The single place the view and the URL change together. Navigating to
   * where the app already is keeps the current view object: a rebuilt one
   * would not remount ChatView ({#key view.id} is unchanged) but WOULD flip
   * its pendingSend/pendingAttachments/pendingReasoningLevel props to
   * nothing mid-init(), losing a new chat's first message, its uploads and
   * its chosen level — and would push a duplicate history entry. An admin route for a non-admin becomes "/" — replacing
   * the URL whichever way it arrived (a refused address is not worth a Back
   * stop); the server enforces the same regardless of what the client
   * renders. */
  /* False when the person declined to leave unsaved work. */
  function apply(route: View, mode: "push" | "replace" | "none"): boolean {
    /* A person's own navigation checks for unsaved work first; a redirect
     * the app makes (replace, none) does not. */
    if (mode === "push" && !mayLeave()) return false;
    /* A one-shot request belongs to the navigation that made it. */
    pageRequest = null;
    let target = route;
    if (isAdminRoute(target) && me !== null && !me.is_admin) {
      target = { kind: "new" };
      mode = "replace";
    }
    const changed = !sameRoute(view, target);
    /* A panel opening or closing on the endpoint page, or a file on a
     * project page, changes the URL and the page's prop, not the view —
     * same route, no remount, and no focus move (the page manages its
     * own). */
    const subChanged =
      !changed && (!samePanel(panelOf(view), panelOf(target)) || fileOf(view) !== fileOf(target));
    if (changed || subChanged) view = target;
    if (changed && target.kind === "project") {
      editsAtPageOpen = projectEdits;
      /* Back on a project's page: its chats' waiting counts are read again
       * (a first visit loads them anyway). */
      if (projectMode && projectChats?.projectId === target.id && projectChats.error !== "missing") {
        void loadProjectChats(target.id);
      }
    }
    const path = build(target);
    /* The entry remembers where it was pushed from (see projectDeleted). */
    if (mode === "push" && location.pathname !== path) {
      history.pushState({ from: location.pathname }, "", path);
    }
    else if (mode === "replace" && location.pathname !== path) {
      history.replaceState(null, "", path);
    }
    const closingDrawer = drawerOpen;
    drawerOpen = false;
    if (target.kind === "chat") void verifyExists(target.id);
    /* An SPA navigation swaps the whole pane without the focus move a page
     * load gives: put focus on the top bar (its heading names the page), so
     * a keyboard or screen-reader user is not left on the link they left
     * behind. Only for a user-driven navigation that changed the view — the
     * initial resolve and a same-route click leave focus alone. */
    if (changed && mode !== "replace") {
      void tick().then(() => topbar?.focus({ preventScroll: true }));
    } else if (closingDrawer) {
      /* The drawer went inert: focus stranded in it (or dropped to <body>,
       * as a deleted row's button does) goes to the new page's top bar, or
       * to the top bar's Show on the same page; focus a panel took is left
       * alone. */
      void tick().then(() => {
        const active = document.activeElement;
        if (active === null || active === document.body || active.closest(".sidebar")) {
          (changed ? topbar : showButton)?.focus({ preventScroll: true });
        }
      });
    }
    return true;
  }

  /* The sidebar's waiting line and All files: the project's page on that
   * tab. Already there, the page takes the request itself (a file open
   * goes through its own leave checks). */
  let pageRequest = $state<PageRequest | null>(null);
  let pageRequests = 0;
  function openProjectPage(id: string, tab: "files" | "chats", waiting = false): void {
    const here = view.kind === "project" && view.id === id && !view.file;
    if (here) {
      drawerOpen = false;
    } else if (!apply({ kind: "project", id }, "push")) {
      return;
    }
    pageRequest = { projectId: id, tab, waiting, seq: ++pageRequests };
  }

  function newProject(): void {
    apply({ kind: "projects-new" }, "push");
  }

  /* Back to where the New project page was opened from, in the app; else
   * the Projects home in its place. */
  function leaveNewProject(): void {
    const from = (history.state as { from?: unknown } | null)?.from;
    if (typeof from === "string" && parse(from) !== null) history.back();
    else apply({ kind: "projects" }, "replace");
  }

  function onPopState(): void {
    /* Declined: the page stays, and so does its URL — re-pushed, which
     * drops any forward history. */
    if (!mayLeave()) {
      history.pushState(null, "", build(view));
      return;
    }
    const route = parse(location.pathname);
    if (route === null) apply({ kind: "new" }, "replace");
    else apply(route, "none");
  }

  function open(id: string) {
    apply({ kind: "chat", id }, "push");
  }

  function startNew() {
    apply({ kind: "new" }, "push");
  }

  /* The project page's Open and answer: the chat opens and answers there,
   * where the answer can be watched. */
  function openAndAnswer(chatId: string, mailId: string): void {
    apply({ kind: "chat", id: chatId, pendingAnswer: mailId }, "push");
  }

  function go(event: MouseEvent, route: Route): void {
    if (!plainLeftClick(event)) return;
    event.preventDefault();
    apply(route, "push");
  }

  async function createProject(name: string, password?: string): Promise<void> {
    let project: Project;
    try {
      project = await api.projects.create(name, password);
    } catch (cause) {
      throw new Error(
        cause instanceof ApiError && cause.status === 403
          ? "Creating projects isn't enabled for you."
          : describeApiError(cause, "Could not create the project"),
      );
    }
    editProjects([project, ...projects]);
    /* From the New project page, the form's entry gives way to the project. */
    apply({ kind: "project", id: project.id }, view.kind === "projects-new" ? "replace" : "push");
  }

  function projectRenamed(project: Project): void {
    editProjects(projects.map((row) => (row.id === project.id ? { ...row, ...project } : row)));
  }

  /* The project page's own GET, while that page is still open: a project
   * the list lacks (not loaded, or failed) joins it so the header can rename
   * it; a held row takes its fresh fields (a rename on another device) unless
   * a local change since the page opened would be undone. */
  function projectLoaded(project: Project): void {
    if (view.kind !== "project" || view.id !== project.id) return;
    if (!projects.some((row) => row.id === project.id)) {
      editProjects([project, ...projects]);
    } else if (projectEdits === editsAtPageOpen) {
      editProjects(projects.map((row) => (row.id === project.id ? { ...row, ...project } : row)));
    }
  }

  /* Whether a project is encrypted; null until the list says. */
  function projectEncrypted(projectId: string): boolean | null {
    const row = projects.find((project) => project.id === projectId);
    if (row !== undefined) return row.encrypted === true;
    return projectsStatus === "ready" ? false : null;
  }

  /* Unlocked or locked on its page: the row as the server has it now,
   * whatever was edited meanwhile, and its chats read again. */
  function projectKeyChanged(project: Project): void {
    editProjects(
      projects.some((row) => row.id === project.id)
        ? projects.map((row) => (row.id === project.id ? project : row))
        : [project, ...projects],
    );
    if (projectChats?.projectId === project.id) void loadProjectChats(project.id);
  }

  /* The project is gone with its chats. From its page (or one of its
   * chats): Project Mode's home — Simple Mode's, if that was the last
   * project of a user who may not create more — focus on the top bar. A
   * delete that lands after the user moved on leaves where they are
   * alone. */
  function projectDeleted(projectId: string): void {
    forgetProject(projectId);
    /* On it: its page, its new-chat page, or one of its chats (gone too). */
    const onIt =
      ((view.kind === "project" || view.kind === "project-new") && view.id === projectId) ||
      (view.kind === "chat" && current?.project_id === projectId);
    editProjects(projects.filter((row) => row.id !== projectId));
    /* Gone, not unloaded: the page may stay on it until Back lands, and an
     * unloaded project's chats would be fetched again. */
    if (onIt || projectChats?.projectId === projectId) {
      projectChats = { projectId, chats: [], error: "missing" };
    }
    if (!onIt) return;
    /* Opened from the Projects home: step back onto its entry, not a second
     * copy that the first Back would land on again. Without Project Mode
     * left, that entry is replaced with "/" when Back lands on it — which
     * needs the list loaded, or it would show the failure instead. */
    const from = (history.state as { from?: unknown } | null)?.from;
    const fromHome =
      view.kind === "project" && typeof from === "string" && parse(from)?.kind === "projects";
    if (fromHome && showModes) {
      apply({ kind: "projects" }, "none");
      history.back();
    } else if (fromHome && projectsStatus === "ready") {
      history.back();
    } else {
      apply(showModes ? { kind: "projects" } : { kind: "new" }, "replace");
    }
    void tick().then(() => topbar?.focus({ preventScroll: true }));
  }

  /* The level rides explicitly: the row exists only now, so there are no
   * composer_prefs yet for ChatView's own seed to find. */
  function oncreated(
    conversation: Conversation,
    pendingSend: string,
    pendingAttachmentIds: string[],
    pendingReasoningLevel: string | null = null,
  ) {
    if (conversation.project_id === null) {
      conversations = [conversation, ...conversations];
    } else if (projectChats?.projectId === conversation.project_id) {
      projectChats = { ...projectChats, chats: [conversation, ...(projectChats.chats ?? [])] };
      void refreshProjects();
    }
    view = {
      kind: "chat",
      id: conversation.id,
      pendingSend,
      pendingAttachments: pendingAttachmentIds,
      pendingReasoningLevel,
    };
    history.pushState(null, "", build(view));
  }

  /* Chats whose delete is being asked about: a second click waits for the first. */
  const removing = new Set<string>();

  /* A project chat's confirm names what deleting it does to messages
   * between its project's chats (the server's summary, read now, and only
   * while Project Mode is on: it is refused otherwise); a Simple chat's, or
   * one with nothing to name, is the plain question. null: Project Mode went
   * off meanwhile, and the page it turned to says why. */
  async function deleteQuestion(id: string): Promise<string | null> {
    const row =
      projectChats?.chats?.find((conversation) => conversation.id === id) ??
      conversations.find((conversation) => conversation.id === id);
    if (row === undefined || row.project_id === null || !projectMode) return DELETE_CHAT_QUESTION;
    try {
      const summary = await api.conversations.mailSummary(id);
      return deleteChatQuestion(row.title, summary, mentionChats(row.project_id));
    } catch (cause) {
      return isProjectModeOff(cause) ? null : DELETE_CHAT_UNCHECKED;
    }
  }

  async function remove(id: string) {
    if (removing.has(id)) return;
    removing.add(id);
    try {
      const question = await deleteQuestion(id);
      if (question === null || !confirm(question)) return;
      await removeConfirmed(id);
    } finally {
      removing.delete(id);
    }
  }

  async function removeConfirmed(id: string) {
    /* Read before the row leaves the lists: an open project chat goes back
     * to its project's page. */
    const projectId =
      projectChats?.chats?.find((conversation) => conversation.id === id)?.project_id ?? null;
    try {
      await api.conversations.remove(id);
    } catch (cause) {
      /* Project Mode off: the off page it turned to says why. */
      if (!isProjectModeOff(cause)) alert("Delete failed — try again.");
      return;
    }
    conversations = conversations.filter((conversation) => conversation.id !== id);
    if (projectChats !== null) {
      projectChats = {
        ...projectChats,
        chats: projectChats.chats?.filter((conversation) => conversation.id !== id) ?? null,
      };
    }
    if (projectId !== null) void refreshProjects();
    if (view.kind === "chat" && view.id === id) {
      apply(projectId === null ? { kind: "new" } : { kind: "project", id: projectId }, "replace");
    }
  }

  /* Header rename: PUT, then the sidebar row follows. The server
   * strips the title and 422s an empty one; RenameTitle sends neither. */
  async function rename(id: string, title: string): Promise<void> {
    const updated = await api.conversations.rename(id, title);
    conversations = conversations.map((conversation) =>
      conversation.id === id ? { ...conversation, ...updated } : conversation,
    );
    if (projectChats?.chats) {
      projectChats = {
        ...projectChats,
        chats: projectChats.chats.map((conversation) =>
          conversation.id === id ? { ...conversation, ...updated } : conversation,
        ),
      };
    }
  }

  async function renameProject(id: string, name: string): Promise<void> {
    projectRenamed(await api.projects.rename(id, name));
  }

  const current = $derived.by(() => {
    /* Captured: the `kind` narrowing does not survive into the find() callback. */
    const active = view;
    if (active.kind !== "chat") return null;
    return (
      conversations.find((conversation) => conversation.id === active.id) ??
      projectChats?.chats?.find((conversation) => conversation.id === active.id) ??
      null
    );
  });
  const currentProject = $derived(
    routeProjectId === null ? null : (projects.find((row) => row.id === routeProjectId) ?? null),
  );
  /* Project Mode, while on, is offered to a user who may create projects or
   * owns any. */
  const showModes = $derived(
    me !== null && projectMode && (me.may_create_projects || projects.length > 0),
  );
  const canCreateProjects = $derived(projectMode && (me?.may_create_projects ?? false));

  /* The activity feed is open whenever Project Mode is on for the user, in
   * either view (the mode menu counts in Simple Mode too). */
  const feedWanted = $derived(showModes);
  $effect(() => {
    if (!feedWanted) return;
    untrack(startFeed);
    return stopFeed;
  });

  /* A reply that landed in another chat of the project the sidebar lists
   * moves that chat up: the list is read again (the open chat's own
   * landing already does so). A project's files changing (or its Files
   * tab seen) reads the projects again for the cards' changed-files
   * counts, where cards show (the Projects home, the sidebar's list);
   * elsewhere it leaves them to be read when cards show next. */
  let listTimer: ReturnType<typeof setTimeout> | null = null;
  let projectsTimer: ReturnType<typeof setTimeout> | null = null;
  let projectsStale = false;
  onMount(() => {
    const stop = onFeedEvent((event) => {
      if (event.type === "files") {
        if (!projectMode) return;
        if (!cardsShown) {
          projectsStale = true;
          return;
        }
        if (projectsTimer !== null) clearTimeout(projectsTimer);
        projectsTimer = setTimeout(() => {
          projectsTimer = null;
          if (projectMode && cardsShown) void refreshProjects(BACKGROUND);
        }, LIST_REFRESH_MS);
        return;
      }
      if (event.type === "locked") {
        /* This browser may be the one that changed the password: its new
         * cookie lands with the response, after the event. */
        const projectId = event.project;
        setTimeout(() => {
          const row = projects.find((candidate) => candidate.id === projectId);
          if (row?.encrypted === true && row.locked !== true) void checkUnlock(projectId);
        }, LOCK_NOTICE_MS);
        return;
      }
      if (event.type !== "turn_ended" || event.outcome !== "done") return;
      if (view.kind === "chat" && view.id === event.chat) return;
      if (projectChats?.projectId !== event.project || projectChats.error === "missing") return;
      if (listTimer !== null) clearTimeout(listTimer);
      listTimer = setTimeout(() => {
        listTimer = null;
        if (projectMode && projectChats?.projectId === event.project) void loadProjectChats(event.project, BACKGROUND);
      }, LIST_REFRESH_MS);
    });
    return () => {
      stop();
      if (listTimer !== null) clearTimeout(listTimer);
      if (projectsTimer !== null) clearTimeout(projectsTimer);
    };
  });
  /* A 423 from anywhere: the project is locked in this browser. Its cards
   * lose their names; from one of its chats, its page shows the unlock form. */
  let lockNotice = $state(0);
  onMount(() =>
    onProjectLocked((projectId) => {
      /* Read first: emptying its chats drops the open chat's row, and with it the route. */
      const here = routeProjectId === projectId;
      const row = projects.find((candidate) => candidate.id === projectId);
      if (rechecking.has(projectId)) return;
      if (row?.encrypted === true && row.locked !== true) void lockedIfStill(projectId, here);
      else projectLocked(projectId, here);
    }),
  );

  /* A 423 for a project this tab holds unlocked may be stale (sent before an
   * unlock that has since landed): ask once before clearing anything. One
   * check per project at a time; 423s meanwhile, its own included, wait for it. */
  const rechecking = new Set<string>();
  async function lockedIfStill(projectId: string, here: boolean): Promise<void> {
    rechecking.add(projectId);
    let locked = true;
    try {
      locked = (await api.projects.get(projectId, BACKGROUND)).locked === true;
    } catch {
      /* a 423 or no answer: the lock is meant */
    } finally {
      rechecking.delete(projectId);
    }
    if (locked) projectLocked(projectId, here && routeProjectId === projectId);
  }

  /* An unlock that ended elsewhere, or by time, makes no 423 on a page that
   * asks for nothing. While a page of an unlocked encrypted project is open
   * the server is asked each minute, when the unlock is due to end, on a
   * return to the tab, and when the feed says it locked. Only a clear answer
   * locks: a lost connection does not. */
  const KEY_CHECK_MS = 60_000;
  const LOCK_NOTICE_MS = 1_000;
  async function checkUnlock(projectId: string): Promise<void> {
    /* This tab's own unlock or password change is on its way: its new cookie
     * comes with the answer, and asking with the old one would say locked. */
    if (rechecking.has(projectId) || keyRequested(projectId)) return;
    let row: Project | null = null;
    let locked = false;
    try {
      row = await api.projects.get(projectId, BACKGROUND);
      locked = row.locked === true;
    } catch (cause) {
      locked = cause instanceof ApiError && cause.status === 423;
    }
    if (locked) projectLocked(projectId, routeProjectId === projectId);
    else if (row) {
      const { unlock_idle_at, unlock_ends_at } = row;
      editProjects(projects.map((p) => (p.id === projectId ? { ...p, unlock_idle_at, unlock_ends_at } : p)));
    }
  }
  const openUnlocked = $derived(
    currentProject?.encrypted === true && currentProject.locked !== true ? currentProject.id : null,
  );
  const unlockDue = $derived.by((): number | null => {
    if (openUnlocked === null) return null;
    const ends = [currentProject?.unlock_idle_at, currentProject?.unlock_ends_at].flatMap((at) =>
      at == null ? [] : [parseTimestamp(at).getTime()],
    );
    return ends.length === 0 ? null : Math.min(...ends);
  });
  $effect(() => {
    const projectId = openUnlocked;
    if (projectId === null) return;
    const check = () => void checkUnlock(projectId);
    const shown = () => {
      if (document.visibilityState === "visible") check();
    };
    const timer = setInterval(check, KEY_CHECK_MS);
    document.addEventListener("visibilitychange", shown);
    window.addEventListener("pageshow", shown);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", shown);
      window.removeEventListener("pageshow", shown);
    };
  });
  $effect(() => {
    const projectId = openUnlocked;
    if (projectId === null || unlockDue === null) return;
    const wait = unlockDue - serverNow();
    /* Past already, or beyond the minute check's next turn: that one asks. */
    if (wait <= 0 || wait > KEY_CHECK_MS) return;
    const timer = setTimeout(() => void checkUnlock(projectId), wait + 500);
    return () => clearTimeout(timer);
  });
  /* Earlier versions kept unsent text of encrypted projects in this browser.
   * Asked only of a list the server just gave: one this tab has held a while
   * doesn't know a plain project made in another, whose text would go too. */
  async function purgeOldText(rows: readonly Project[]): Promise<void> {
    const uid = await scopedUid();
    if (uid === null) return;
    purgeNewChats(uid, rows.filter((row) => row.encrypted !== true).map((row) => row.id));
  }
  /* Unsaved drafts kept in this browser: those past their time, and those of
   * chats a list just read no longer has. */
  async function forgetKeptDrafts(known: Parameters<typeof purgeKept>[2]): Promise<void> {
    const uid = await scopedUid();
    if (uid !== null) purgeKept(uid, serverNow(), known);
  }
  $effect(() => {
    const listed = projectChats;
    if (listed?.chats && projectEncrypted(listed.projectId) === true) {
      purgeUnsent(listed.chats.map((chat) => chat.id));
    }
  });

  function projectLocked(projectId: string, here: boolean): void {
    editProjects(
      projects.map((row) =>
        row.id === projectId
          ? { ...row, locked: true, unlock_idle_at: null, unlock_ends_at: null }
          : row,
      ),
    );
    forgetUnsent(projectId);
    dropAtLock(projectId);
    if (projectChats?.projectId === projectId) projectChats = { projectId, chats: [] };
    if (here) {
      lockNotice += 1;
      if (view.kind !== "project") apply({ kind: "project", id: projectId }, "replace");
    }
  }

  /* A page of Project Mode while it is off; a chat is one by its row, or by
   * the server's refusal when the row is not held. */
  const offPage = $derived.by((): boolean => {
    if (projectMode) return false;
    switch (view.kind) {
      case "projects":
      case "projects-new":
      case "project":
      case "project-new":
        return true;
      case "chat":
        return (current !== null && current.project_id !== null) || refusedChatId === view.id;
      default:
        return false;
    }
  });
  const MODE_KEY = "bungalow.mode";
  const LIST_REFRESH_MS = 1_000;
  /* The mode the page belongs to; null for a page of neither (or a chat
   * whose row is not known yet). */
  const routeMode = $derived.by((): AppMode | null => {
    switch (view.kind) {
      case "new":
        return "simple";
      case "projects":
      case "projects-new":
      case "project":
      case "project-new":
        return "project";
      case "chat":
        return current === null ? null : current.project_id === null ? "simple" : "project";
      default:
        return null;
    }
  });
  /* Saved on every navigation to a page of one mode, not only when it
   * changes: another tab may have saved the other mode since. */
  $effect(() => {
    void view;
    const next = routeMode;
    if (next === null || offPage) return;
    appMode = next;
    void writeScopedItem(MODE_KEY, next);
  });
  const mode = $derived<AppMode>(showModes ? appMode : "simple");

  /* The Projects home for a user without Project Mode (typed, bookmarked,
   * or reached by Back) is Simple Mode's home, once the list says so. With
   * the mode off it is the off page instead. */
  $effect(() => {
    if (
      (view.kind === "projects" || view.kind === "projects-new") &&
      projectMode &&
      projectsStatus === "ready" &&
      !showModes
    ) {
      untrack(() => apply({ kind: "new" }, "replace"));
    }
  });

  /* Picking a mode goes to its home; so does the logo, in whichever mode. */
  function goHome(target: AppMode): void {
    apply(target === "project" ? { kind: "projects" } : { kind: "new" }, "push");
  }

  const drilled = $derived.by(() => {
    if (
      mode !== "project" ||
      routeProjectId === null ||
      projectChats?.projectId !== routeProjectId ||
      projectChats.error === "missing"
    ) {
      return null;
    }
    return {
      id: routeProjectId,
      name: currentProject === null ? "Project" : (currentProject.name ?? "Locked project"),
      chats: projectChats.chats,
      failed: projectChats.error === "failed",
      encrypted: currentProject?.encrypted === true,
      locked: currentProject?.locked === true,
    };
  });
  /* The projects' cards are on screen: the Projects home, or the sidebar's
   * list (Project Mode, no project open). */
  const cardsShown = $derived(view.kind === "projects" || (mode === "project" && drilled === null));
  $effect(() => {
    if (!cardsShown || me === null || !projectMode) return;
    untrack(() => {
      if (!projectsStale) return;
      projectsStale = false;
      /* The home reads its own on arrival. */
      if (view.kind !== "projects") void refreshProjects();
    });
  });
  const notFound = $derived(view.kind === "chat" && view.id === notFoundId);
  const modelLabel = $derived.by(() => {
    if (current === null) return null;
    const option = models?.find(
      (option) => option.endpoint_id === current.endpoint_id && option.model === current.model,
    );
    return option?.display_name ?? current.model;
  });
  /* The endpoint page reports its endpoint's name (null when it is not
   * found); only the open endpoint's is shown. */
  let endpointTitle = $state<{ id: string; name: string | null } | null>(null);

  const heading = $derived.by(() => {
    if (offPage) return "Project Mode is turned off";
    switch (view.kind) {
      case "new":
        return "New chat";
      case "chat":
        return notFound ? "Not found" : "Conversation";
      case "projects":
        return "Projects";
      case "projects-new":
        return "New project";
      case "project":
        return "Project";
      case "project-new":
        return "New chat";
      case "settings":
        return "Settings";
      case "admin":
        return "Admin";
      case "admin-disk":
        return "Disk";
      case "admin-endpoint":
        return endpointTitle?.id === view.id ? (endpointTitle.name ?? "Endpoint") : "Endpoint";
    }
  });

  /* The header's trail: the current page's ancestors. */
  const crumbs = $derived.by((): { label: string; route: Route }[] => {
    const projectsCrumb = { label: "Projects", route: { kind: "projects" } as Route };
    const inProject = (id: string) => [
      projectsCrumb,
      {
        label: currentProject === null ? "Project" : (currentProject.name ?? "Locked project"),
        route: { kind: "project", id } as Route,
      },
    ];
    const settingsCrumb = { label: "Settings", route: { kind: "settings" } as Route };
    if (offPage) return [];
    switch (view.kind) {
      case "project":
      case "projects-new":
        return [projectsCrumb];
      case "project-new":
        return inProject(view.id);
      case "chat":
        return current === null || notFound || current.project_id === null
          ? []
          : inProject(current.project_id);
      case "admin":
        return [settingsCrumb];
      case "admin-disk":
      case "admin-endpoint":
        return [settingsCrumb, { label: "Admin", route: { kind: "admin" } }];
      default:
        return [];
    }
  });
</script>

{#if signInMissing}
  <div class="fatal">
    <p><strong>Bot Bungalow doesn't know who you are.</strong></p>
    <p>If you were signed in, reload the page to sign in again.</p>
    <p>
      Setting it up? It has no login of its own. For yourself on this computer, start it with
      <code>BUNGALOW_SINGLE_USER=yourname</code>. For several people, put it behind a proxy that signs them in:
      see "Reverse-proxy auth" in the README.
    </p>
  </div>
{:else if loadError !== null}
  <div class="fatal">
    <p>Failed to load: {loadError}</p>
    <button type="button" class="secondary" onclick={retryLoad}>Try again</button>
  </div>
{:else}
  <div class="app">
    <Sidebar
      {conversations}
      activeId={view.kind === "chat" ? view.id : null}
      username={me?.username ?? ""}
      open={drawerOpen}
      collapsed={sidebarCollapsed}
      onselect={open}
      onnew={startNew}
      onsettings={() => navigate("/settings")}
      ondelete={remove}
      {mode}
      {showModes}
      onmode={goHome}
      oncollapse={hideSidebar}
      bind:this={sidebar}
      {projects}
      {projectsStatus}
      {drilled}
      activeProjectId={view.kind === "project" || view.kind === "project-new" ? view.id : null}
      {canCreateProjects}
      onopenproject={(id) => apply({ kind: "project", id }, "push")}
      onnewprojectchat={(id) => apply({ kind: "project-new", id }, "push")}
      onprojectpage={openProjectPage}
      onnewproject={newProject}
      onopenfile={(id, file) => apply({ kind: "project", id, file }, "push")}
    />
    {#if drawerOpen}
      <!-- A pointer target; the drawer's own Hide is the keyboard path. -->
      <button class="backdrop" aria-label="Hide sidebar" tabindex="-1" onclick={hideSidebar}
      ></button>
    {/if}
    <section class="pane">
      <!-- tabindex=-1: focusable by script (apply()), not in the tab order -->
      <header class="topbar" tabindex="-1" bind:this={topbar}>
        {#if drawerLayout || sidebarCollapsed}
          <button
            bind:this={showButton}
            class="sidebar-show"
            aria-label="Show sidebar"
            title="Show sidebar"
            aria-controls="sidebar"
            onclick={showSidebar}
          >
            <svg viewBox="0 0 16 16" width="18" height="18" aria-hidden="true">
              <path
                d="M2 4h12M2 8h12M2 12h12"
                stroke="currentColor"
                stroke-width="1.5"
                stroke-linecap="round"
              />
            </svg>
          </button>
        {/if}
        {#if crumbs.length > 0}
          <Trail {crumbs} onnavigate={(route) => apply(route, "push")} />
        {/if}
        {#if offPage}
          <h1>{heading}</h1>
        {:else if current !== null && !notFound}
          {#key current.id}
            <RenameTitle id={current.id} title={current.title} onsave={rename} />
          {/key}
          {#if modelLabel !== null}
            <span class="chip model" title={modelLabel}>{modelLabel}</span>
          {/if}
          {#if current.system_prompt_name !== null}
            <span class="chip prompt" title="System prompt">▸ {current.system_prompt_name}</span>
          {/if}
        {:else if view.kind === "project" && currentProject !== null}
          {@const project = currentProject}
          {#if project.locked || project.name === null}
            <h1>{project.name ?? "Locked project"}</h1>
          {:else}
            {#key project.id}
              <RenameTitle id={project.id} title={project.name} kind="project" onsave={renameProject} />
            {/key}
          {/if}
          {#if project.encrypted}
            <span class="chip" title="Encrypted project"><Icon name="lock" /><span class="sr-only">Encrypted</span></span>
          {/if}
        {:else}
          <h1>{heading}</h1>
        {/if}
      </header>
      {#if routeProjectId !== null && showModes && !offPage && activity.projects[routeProjectId] !== undefined}
        {@const barProject = routeProjectId}
        <!-- The project's automatic replies, while one of its pages is open. -->
        {#await loadActivityBar() then activityBar}
          <activityBar.default
            projectId={barProject}
            projectName={currentProject?.name ?? null}
            chats={mentionChats(barProject)}
            onnavigate={(route: Route) => apply(route, "push")}
            onfocuslost={() => topbar?.focus({ preventScroll: true })}
          />
        {/await}
      {/if}
      {#if routeProjectId !== null && showModes && !offPage}
        <!-- The project's automatic replies, voiced: mounted with its pages,
             so a change is voiced even as the bar above appears. -->
        <p class="sr-only activity-voice" role="status">{activityAnnouncement(routeProjectId, mentionChats(routeProjectId))}</p>
      {/if}
      {#if offPage}
        <div class="off-page forms">
          <p>
            An admin has turned Project Mode off, so projects and their chats can't be opened.
            Nothing was deleted. A reply already being written finishes in the background, unless
            it was reading the project's files: that one was stopped, and your message will be
            back in the chat's composer when Project Mode is on again.
          </p>
          <div class="off-links">
            <a
              class="primary"
              href={build({ kind: "new" })}
              onclick={(event) => go(event, { kind: "new" })}>Go to Simple Mode</a
            >
            {#if me?.is_admin}
              <a
                class="secondary"
                href={build({ kind: "admin" })}
                onclick={(event) => go(event, { kind: "admin" })}>Turn it back on in Admin</a
              >
            {/if}
          </div>
        </div>
      {:else if view.kind === "new"}
        <NewChat
          {models}
          {modelsFailed}
          onretrymodels={() => void loadModels()}
          isAdmin={me?.is_admin ?? false}
          {oncreated}
          {navigate}
        />
      {:else if view.kind === "project-new"}
        {@const newChatProject = view.id}
        {#key view.id}
          <NewChat
            {models}
            {modelsFailed}
            onretrymodels={() => void loadModels()}
            isAdmin={me?.is_admin ?? false}
            {oncreated}
            {navigate}
            projectId={view.id}
            encrypted={projectEncrypted(newChatProject)}
            chats={mentionChats(view.id)}
            chatsFailed={mentionChatsFailed(view.id)}
            onrefreshchats={() => refreshProjectChats(newChatProject)}
          />
        {/key}
      {:else if view.kind === "projects"}
        {#await loadProjectsHome() then projectsHome}
          <projectsHome.default
            projects={me === null || projectsStatus === "loading" ? null : projects}
            failed={projectsStatus === "failed"}
            canCreate={canCreateProjects}
            onopen={(id: string) => apply({ kind: "project", id }, "push")}
            onnew={newProject}
          />
        {/await}
      {:else if view.kind === "projects-new"}
        {#await loadNewProjectPage() then newProjectPage}
          <newProjectPage.default
            canCreate={canCreateProjects}
            mayEncrypt={me?.may_encrypt ?? false}
            oncreate={createProject}
            oncancel={leaveNewProject}
          />
        {/await}
      {:else if view.kind === "project"}
        {#await loadProjectPage() then projectPage}
          {#key view.id}
            <projectPage.default
              projectId={view.id}
              file={view.file ?? null}
              chats={projectChats?.projectId === view.id ? projectChats.chats : null}
              chatsFailed={projectChats?.projectId === view.id && projectChats.error === "failed"}
              {navigate}
              onloaded={projectLoaded}
              onkeychanged={projectKeyChanged}
              {lockNotice}
              ondeleted={projectDeleted}
              onanswer={openAndAnswer}
              onmailchanged={() => refreshProjectChats(view.kind === "project" ? view.id : null)}
              request={pageRequest}
              onrequestdone={(seq: number) => {
                if (pageRequest?.seq === seq) pageRequest = null;
              }}
            />
          {/key}
        {/await}
      {:else if view.kind === "chat"}
        {#if notFound}
          <div class="notfound forms">
            <p>This conversation doesn't exist, or isn't yours.</p>
            <button class="primary" onclick={startNew}>New chat</button>
          </div>
        {:else}
          {#key view.id}
            <ChatView
              id={view.id}
              encrypted={routeProjectId === null ? false : projectEncrypted(routeProjectId)}
              pendingSend={view.pendingSend}
              pendingAttachments={view.pendingAttachments}
              pendingReasoningLevel={view.pendingReasoningLevel}
              pendingAnswer={view.pendingAnswer}
              onupdated={refreshConversations}
              onnavigate={(route) => apply(route, "push")}
              isAdmin={me?.is_admin ?? false}
              chats={mentionChats(routeProjectId)}
              chatsFailed={mentionChatsFailed(routeProjectId)}
              onrefreshchats={() => refreshProjectChats(routeProjectId)}
            />
          {/key}
        {/if}
      {:else if me === null}
        <!-- settings/admin pages take `me`; nothing renders until it lands -->
      {:else if view.kind === "settings"}
        <Settings {me} {navigate} />
      {:else if view.kind === "admin" && me.is_admin}
        {#await loadAdmin() then admin}
          <admin.default
            {me}
            {navigate}
            onmodes={(modes: Modes) => setProjectMode(modes.project)}
          />
        {/await}
      {:else if view.kind === "admin-disk" && me.is_admin}
        {#await loadAdminDisk() then adminDisk}
          <adminDisk.default {me} />
        {/await}
      {:else if view.kind === "admin-endpoint" && me.is_admin}
        {#await loadAdminEndpoint() then adminEndpoint}
          <adminEndpoint.default
            {me}
            {navigate}
            endpointId={view.id}
            panel={view.panel ?? null}
            onname={(id: string, name: string | null) => (endpointTitle = { id, name })}
          />
        {/await}
      {/if}
    </section>
  </div>
{/if}

<style>
  :global(body) {
    margin: 0;
    background: var(--bg);
    color: var(--fg);
    color-scheme: var(--scheme);
    font-family: var(--font-body);
  }

  .app {
    display: flex;
    height: 100dvh;
  }

  .pane {
    flex: 1;
    display: flex;
    flex-direction: column;
    min-width: 0;
  }

  /* The height of the Show button, so the header keeps its height whether
   * or not the button is there. */
  .topbar {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    min-height: calc(18px + 0.6rem);
    padding: 0.55rem 1rem;
    border-bottom: 1px solid var(--border);
  }

  /* Programmatic focus only (see apply): no ring on a click-driven move. */
  .topbar:focus {
    outline: none;
  }

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  .sidebar-show {
    display: inline-flex;
    align-items: center;
    background: none;
    border: 0;
    color: var(--fg);
    padding: 0.3rem;
    border-radius: 6px;
    cursor: pointer;
  }

  .sidebar-show:hover {
    background: var(--bg-hover);
  }

  h1 {
    margin: 0;
    font-size: 1rem;
    font-weight: 600;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .chip {
    flex-shrink: 0;
    font-size: 0.75rem;
    color: var(--fg-dim);
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 999px;
    padding: 0.1rem 0.55rem;
    white-space: nowrap;
  }

  /* M15: shown on a phone and in a project chat too; it gives way before
   * the title (the trail gives way first), down to a few letters. */
  .chip.model {
    flex-shrink: 10;
    min-width: 3.5rem;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .chip.prompt {
    flex-shrink: 1;
    min-width: 0;
    max-width: 14rem;
    overflow: hidden;
    text-overflow: ellipsis;
    color: var(--accent-text);
    background: var(--accent-tint);
    border-color: transparent;
  }

  /* Its button is styles/forms.css's .primary (the div carries `forms`). */
  .notfound,
  .off-page {
    margin: 3rem auto;
    max-width: 28rem;
    padding: 0 1rem;
    text-align: center;
    color: var(--fg-dim);
  }

  .off-links {
    display: flex;
    flex-wrap: wrap;
    justify-content: center;
    gap: 0.6rem;
  }

  .off-links a {
    border-radius: 8px;
    text-decoration: none;
  }

  .backdrop {
    position: fixed;
    inset: 0;
    z-index: 20;
    border: 0;
    background: var(--fg);
    opacity: 0.3;
  }

  .fatal {
    margin: 3rem auto;
    max-width: 28rem;
    padding: 0 1rem;
    text-align: center;
    color: var(--danger);
  }

  @media (max-width: 760px) {
    /* ChatView's prompt button names the prompt (M4; the M3 strip before
     * it); on a phone the chip only starves the title of width. */
    .chip.prompt {
      display: none;
    }
  }
</style>
