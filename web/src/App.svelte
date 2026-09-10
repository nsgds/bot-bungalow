<script lang="ts">
  import { onMount, tick } from "svelte";
  import { api, type Conversation, type Me, type ModelOption } from "./lib/api";
  import { isFileDrag } from "./lib/attachments";
  import ChatView from "./lib/ChatView.svelte";
  import NewChat from "./lib/NewChat.svelte";
  import RenameTitle from "./lib/RenameTitle.svelte";
  import {
    build,
    isAdminRoute,
    panelOf,
    parse,
    samePanel,
    sameRoute,
    type Route,
  } from "./lib/router";
  import Settings from "./lib/Settings.svelte";
  import Sidebar from "./lib/Sidebar.svelte";
  import {
    DRAWER_QUERY,
    applySidebarHint,
    initialCollapsed,
    loadCollapsed,
    saveCollapsed,
  } from "./lib/sidebarState";
  import { loadSettings } from "./lib/toggles";

  /* The view IS the route (router.ts), plus what a route cannot carry:
   * pendingSend/pendingAttachments/pendingReasoningLevel — the first
   * message of a just-created conversation (text + uploaded attachment ids
   * + the reasoning level the new-chat composer showed, M3.5; null = the
   * model's default), handed to ChatView to send on mount. */
  type View =
    | Exclude<Route, { kind: "chat" }>
    | {
        kind: "chat";
        id: string;
        pendingSend?: string;
        pendingAttachments?: string[];
        pendingReasoningLevel?: string | null;
      };

  let me = $state<Me | null>(null);
  let models = $state<ModelOption[] | null>(null);
  let conversations = $state<Conversation[]>([]);
  /* False until the first list lands; a chat id absent from an unloaded
   * list is not "not found" yet. */
  let listLoaded = $state(false);
  let view = $state<View>(parse(location.pathname) ?? { kind: "new" });
  /* A chat id the server was asked about and does not have (for this user).
   * Explicit state, not derived from the list: a later sidebar refresh must
   * not turn the open conversation into a not-found page. */
  let notFoundId = $state<string | null>(null);
  let drawerOpen = $state(false);
  /* The desktop sidebar's collapse. Starts from what prepaint painted
   * (so hydration changes nothing on screen); the user's own uid-scoped
   * choice replaces it once identity resolves, and every flip writes it
   * back and rewrites the hint. Which the top-bar button toggles depends on
   * the layout: the drawer below the breakpoint, the rail above it — the
   * same query Sidebar keys its drawer on. */
  let sidebarCollapsed = $state(initialCollapsed());
  /* A flip made before the scoped read lands wins over it (the read's
   * continuation would otherwise revert the click and erase the hint). */
  let sidebarTouched = false;
  let drawerLayout = $state(false);
  $effect(() => {
    const query = window.matchMedia(DRAWER_QUERY);
    drawerLayout = query.matches;
    const onChange = (event: MediaQueryListEvent) => (drawerLayout = event.matches);
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  });

  function toggleSidebar(): void {
    if (drawerLayout) {
      drawerOpen = !drawerOpen;
      return;
    }
    sidebarTouched = true;
    sidebarCollapsed = !sidebarCollapsed;
    applySidebarHint(sidebarCollapsed);
    void saveCollapsed(sidebarCollapsed);
  }
  let loadError = $state<string | null>(null);
  let topbar = $state<HTMLElement | null>(null);

  /* The admin pages (and adminModels/WizardReport behind them) are loaded on
   * demand: Vite emits them as their own chunk, so non-admin users never
   * download them. The server's 403 stays the gate. */
  const loadAdmin = () => import("./lib/Admin.svelte");
  const loadAdminEndpoint = () => import("./lib/AdminEndpoint.svelte");

  onMount(() => {
    window.addEventListener("dragover", guardFileDrag);
    window.addEventListener("drop", guardFileDrag);
    window.addEventListener("popstate", onPopState);
    /* A path that is not ours lands on the new chat; the URL says so too. */
    if (parse(location.pathname) === null) history.replaceState(null, "", "/");
    void init();
    return () => {
      window.removeEventListener("dragover", guardFileDrag);
      window.removeEventListener("drop", guardFileDrag);
      window.removeEventListener("popstate", onPopState);
    };
  });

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

  async function init() {
    let identity: Me;
    try {
      [identity, models, conversations] = await Promise.all([
        api.me(),
        api.models(),
        api.conversations.list(),
      ]);
    } catch (cause) {
      loadError = cause instanceof Error ? cause.message : String(cause);
      return;
    }
    me = identity;
    listLoaded = true;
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
      sidebarCollapsed = collapsed;
      applySidebarHint(collapsed);
    });
    /* The boot URL was applied before identity was known. */
    if (isAdminRoute(view) && !identity.is_admin) apply({ kind: "new" }, "replace");
    else if (view.kind === "chat") void verifyExists(view.id);
  }

  async function refreshConversations() {
    try {
      conversations = await api.conversations.list();
    } catch {
      /* sidebar staleness is tolerable; the next action retries */
    }
  }

  /* A deep link or Back may name a conversation the list does not hold:
   * created on another device since the list loaded, or not this user's.
   * One refetch settles which — only then is it "not found". */
  async function verifyExists(id: string) {
    if (!listLoaded) return;
    const held = () => conversations.some((conversation) => conversation.id === id);
    if (!held()) await refreshConversations();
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
  function apply(route: Route, mode: "push" | "replace" | "none"): void {
    let target = route;
    if (isAdminRoute(target) && me !== null && !me.is_admin) {
      target = { kind: "new" };
      mode = "replace";
    }
    const changed = !sameRoute(view, target);
    /* A panel opening or closing on the endpoint page changes the URL
     * and the page's `panel` prop, not the view — same route, no remount,
     * and no focus move (the panel manages its own). */
    const panelChanged = !changed && !samePanel(panelOf(view), panelOf(target));
    if (changed || panelChanged) view = target;
    const path = build(target);
    if (mode === "push" && location.pathname !== path) history.pushState(null, "", path);
    else if (mode === "replace" && location.pathname !== path) {
      history.replaceState(null, "", path);
    }
    drawerOpen = false;
    if (target.kind === "chat") void verifyExists(target.id);
    /* An SPA navigation swaps the whole pane without the focus move a page
     * load gives: put focus on the top bar (its heading names the page), so
     * a keyboard or screen-reader user is not left on the link they left
     * behind. Only for a user-driven navigation that changed the view — the
     * initial resolve and a same-route click leave focus alone. */
    if (changed && mode !== "replace") {
      void tick().then(() => topbar?.focus({ preventScroll: true }));
    }
  }

  function onPopState(): void {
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

  /* The level rides explicitly: the row exists only now, so there are no
   * composer_prefs yet for ChatView's own seed to find. */
  function oncreated(
    conversation: Conversation,
    pendingSend: string,
    pendingAttachmentIds: string[],
    pendingReasoningLevel: string | null = null,
  ) {
    conversations = [conversation, ...conversations];
    view = {
      kind: "chat",
      id: conversation.id,
      pendingSend,
      pendingAttachments: pendingAttachmentIds,
      pendingReasoningLevel,
    };
    history.pushState(null, "", build(view));
  }

  async function remove(id: string) {
    if (!confirm("Delete this conversation?")) return;
    try {
      await api.conversations.remove(id);
    } catch {
      alert("Delete failed — try again.");
      return;
    }
    conversations = conversations.filter((conversation) => conversation.id !== id);
    if (view.kind === "chat" && view.id === id) apply({ kind: "new" }, "replace");
  }

  /* Header rename: PUT, then the sidebar row follows. The server
   * strips the title and 422s an empty one; RenameTitle sends neither. */
  async function rename(id: string, title: string): Promise<void> {
    const updated = await api.conversations.rename(id, title);
    conversations = conversations.map((conversation) =>
      conversation.id === id ? { ...conversation, ...updated } : conversation,
    );
  }

  const current = $derived.by(() => {
    /* Captured: the `kind` narrowing does not survive into the find() callback. */
    const active = view;
    if (active.kind !== "chat") return null;
    return conversations.find((conversation) => conversation.id === active.id) ?? null;
  });
  const notFound = $derived(view.kind === "chat" && view.id === notFoundId);
  const modelLabel = $derived.by(() => {
    if (current === null) return null;
    const option = models?.find(
      (option) => option.endpoint_id === current.endpoint_id && option.model === current.model,
    );
    return option?.display_name ?? current.model;
  });
  const heading = $derived.by(() => {
    switch (view.kind) {
      case "new":
        return "New chat";
      case "chat":
        return notFound ? "Not found" : "Conversation";
      case "settings":
        return "Settings";
      case "admin":
        return "Admin";
      case "admin-endpoint":
        return "Endpoint";
    }
  });
</script>

{#if loadError !== null}
  <div class="fatal">Failed to load: {loadError}</div>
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
    />
    {#if drawerOpen}
      <button class="backdrop" aria-label="Close menu" onclick={() => (drawerOpen = false)}
      ></button>
    {/if}
    <section class="pane">
      <!-- tabindex=-1: focusable by script (apply()), not in the tab order -->
      <header class="topbar" tabindex="-1" bind:this={topbar}>
        <button
          class="menu"
          aria-label="Toggle conversation list"
          aria-expanded={drawerLayout ? drawerOpen : !sidebarCollapsed}
          title={drawerLayout ? undefined : sidebarCollapsed ? "Show the conversation list" : "Hide the conversation list"}
          onclick={toggleSidebar}
        >
          <!-- M5.9: the glyph follows the state the aria already carries —
               three lines while the list is hidden (show it), a chevron
               pointing into the list while it shows (hide it); the drawer
               reads the same way. -->
          <svg viewBox="0 0 16 16" width="18" height="18" aria-hidden="true">
            {#if drawerLayout ? drawerOpen : !sidebarCollapsed}
              <path
                class="glyph-hide"
                d="M10 3L5 8l5 5M13 3v10"
                fill="none"
                stroke="currentColor"
                stroke-width="1.5"
                stroke-linecap="round"
                stroke-linejoin="round"
              />
            {:else}
              <path
                class="glyph-show"
                d="M2 4h12M2 8h12M2 12h12"
                stroke="currentColor"
                stroke-width="1.5"
                stroke-linecap="round"
              />
            {/if}
          </svg>
        </button>
        {#if current !== null && !notFound}
          <RenameTitle title={current.title} onsave={(title) => rename(current.id, title)} />
          {#if modelLabel !== null}
            <span class="chip">{modelLabel}</span>
          {/if}
          {#if current.system_prompt_name !== null}
            <span class="chip prompt" title="System prompt">▸ {current.system_prompt_name}</span>
          {/if}
        {:else}
          <h1>{heading}</h1>
        {/if}
      </header>
      {#if view.kind === "new"}
        <NewChat {models} isAdmin={me?.is_admin ?? false} {oncreated} {navigate} />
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
              pendingSend={view.pendingSend}
              pendingAttachments={view.pendingAttachments}
              pendingReasoningLevel={view.pendingReasoningLevel}
              onupdated={refreshConversations}
            />
          {/key}
        {/if}
      {:else if me === null}
        <!-- settings/admin pages take `me`; nothing renders until it lands -->
      {:else if view.kind === "settings"}
        <Settings {me} {navigate} />
      {:else if view.kind === "admin" && me.is_admin}
        {#await loadAdmin() then admin}
          <admin.default {me} {navigate} />
        {/await}
      {:else if view.kind === "admin-endpoint" && me.is_admin}
        {#await loadAdminEndpoint() then adminEndpoint}
          <adminEndpoint.default {me} {navigate} endpointId={view.id} panel={view.panel ?? null} />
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
    font-family:
      system-ui,
      -apple-system,
      sans-serif;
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

  .topbar {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    padding: 0.55rem 1rem;
    border-bottom: 1px solid var(--border);
  }

  /* Programmatic focus only (see apply): no ring on a click-driven move. */
  .topbar:focus {
    outline: none;
  }

  /* Shown on desktop too — the collapse toggle (the drawer toggle
   * below the breakpoint, as before). */
  .menu {
    display: inline-flex;
    align-items: center;
    background: none;
    border: 0;
    color: var(--fg);
    padding: 0.3rem;
    border-radius: 6px;
    cursor: pointer;
  }

  .menu:hover {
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
  .notfound {
    margin: 3rem auto;
    max-width: 28rem;
    padding: 0 1rem;
    text-align: center;
    color: var(--fg-dim);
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
