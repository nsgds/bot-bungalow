<script lang="ts">
  import { onMount } from "svelte";
  import { api, type Conversation, type Me, type ModelOption } from "./lib/api";
  import ChatView from "./lib/ChatView.svelte";
  import NewChat from "./lib/NewChat.svelte";
  import Sidebar from "./lib/Sidebar.svelte";

  type View = { kind: "new" } | { kind: "chat"; id: string; pendingSend?: string };

  let me = $state<Me | null>(null);
  let models = $state<ModelOption[] | null>(null);
  let conversations = $state<Conversation[]>([]);
  let view = $state<View>({ kind: "new" });
  let drawerOpen = $state(false);
  let loadError = $state<string | null>(null);

  onMount(() => {
    void init();
  });

  async function init() {
    try {
      [me, models, conversations] = await Promise.all([
        api.me(),
        api.models(),
        api.conversations.list(),
      ]);
    } catch (cause) {
      loadError = cause instanceof Error ? cause.message : String(cause);
    }
  }

  async function refreshConversations() {
    try {
      conversations = await api.conversations.list();
    } catch {
      /* sidebar staleness is tolerable; the next action retries */
    }
  }

  function open(id: string) {
    view = { kind: "chat", id };
    drawerOpen = false;
  }

  function startNew() {
    view = { kind: "new" };
    drawerOpen = false;
  }

  function oncreated(conversation: Conversation, pendingSend: string) {
    conversations = [conversation, ...conversations];
    view = { kind: "chat", id: conversation.id, pendingSend };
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
    if (view.kind === "chat" && view.id === id) view = { kind: "new" };
  }

  const current = $derived(
    view.kind === "chat"
      ? (conversations.find((conversation) => conversation.id === view.id) ?? null)
      : null,
  );
  const modelLabel = $derived.by(() => {
    if (current === null) return null;
    const option = models?.find(
      (option) => option.endpoint_id === current.endpoint_id && option.model === current.model,
    );
    return option?.display_name ?? current.model;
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
      onselect={open}
      onnew={startNew}
      ondelete={remove}
    />
    {#if drawerOpen}
      <button class="backdrop" aria-label="Close menu" onclick={() => (drawerOpen = false)}
      ></button>
    {/if}
    <section class="pane">
      <header class="topbar">
        <button
          class="menu"
          aria-label="Toggle conversation list"
          onclick={() => (drawerOpen = !drawerOpen)}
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
        <h1>{view.kind === "new" ? "New chat" : (current?.title ?? "Conversation")}</h1>
        {#if modelLabel !== null}
          <span class="chip">{modelLabel}</span>
        {/if}
      </header>
      {#if view.kind === "new"}
        <NewChat {models} isAdmin={me?.is_admin ?? false} {oncreated} />
      {:else}
        {#key view.id}
          <ChatView id={view.id} pendingSend={view.pendingSend} onupdated={refreshConversations} />
        {/key}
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

  .menu {
    display: none;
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
    .menu {
      display: inline-flex;
    }
  }
</style>
