<script lang="ts">
  /* A project's page ('/p/<id>', and '/p/<id>/files/<fid>' with a file
   * open): its files, its chats, a new chat, and deletion. Loaded as its own
   * chunk. The name is renamed in the shell's header; the chats are the
   * shell's (the same list the sidebar shows).
   *
   * Files and Chats are tabs. Both panels stay mounted, so switching tabs
   * keeps a folder, a viewer and the scroll; showing Files (once the
   * remembered tab is known) marks its files seen. The upload queue sits
   * above both. The Chats tab names the models its chats use, shows what
   * waits for the user between its chats (its label counts it) and each
   * chat's static waiting count. */
  import { onDestroy, onMount, tick, untrack } from "svelte";
  import {
    api,
    ApiError,
    type Conversation,
    type ModelOption,
    type Project,
    type ProjectDeleteSummary,
  } from "./api";
  import { formatSize } from "./attachments";
  import FileBrowser from "./FileBrowser.svelte";
  import ProjectWaiting from "./ProjectWaiting.svelte";
  import RecentNotes from "./RecentNotes.svelte";
  import { describeApiError } from "./format";
  import { sharedTitles, titleShared } from "./mentions";
  import { rowWaiting } from "./chatMail";
  import { chatMark, liveWaiting, markWords } from "./projectFeed.svelte";
  import { build, plainLeftClick } from "./router";
  import { relativeTime } from "./time";
  import { readScopedItem, writeScopedItem } from "./toggles";
  import UploadQueue from "./UploadQueue.svelte";
  import { cancelProject, pendingCount } from "./uploads.svelte";

  let {
    projectId,
    file = null,
    chats = null,
    chatsFailed = false,
    navigate,
    onloaded = () => {},
    ondeleted = () => {},
    onanswer = () => {},
    onmailchanged = () => {},
  }: {
    projectId: string;
    /* The open file's id (the URL's), or null. */
    file?: string | null;
    /* Newest first; null while they load. */
    chats?: Conversation[] | null;
    chatsFailed?: boolean;
    navigate: (path: string, mode?: "push" | "replace") => void;
    /* The project as this page's own GET found it. */
    onloaded?: (project: Project) => void;
    ondeleted?: (projectId: string) => void;
    /* Open and answer: open the chat and answer the question there. */
    onanswer?: (chatId: string, mailId: string) => void;
    /* A question dismissed here: the chats' waiting counts moved. */
    onmailchanged?: () => void;
  } = $props();

  type Tab = "files" | "chats";
  const TABS: Tab[] = ["files", "chats"];
  const TAB_LABELS: Record<Tab, string> = { files: "Files", chats: "Chats" };
  const tabKey = untrack(() => `bungalow.projectTab.project.${projectId}`);

  let project = $state<Project | null>(null);
  let loadError = $state<string | null>(null);
  let error = $state<string | null>(null);
  let deleting = $state(false);
  let root = $state<HTMLElement | null>(null);
  let tabButtons = $state<Record<Tab, HTMLElement | null>>({ files: null, chats: null });
  let browser = $state<{ closeViewer: (options?: { focus?: boolean }) => Promise<void> } | null>(
    null,
  );
  let recentNotes = $state<{ load: () => Promise<void> } | null>(null);
  let waiting = $state<{ load: () => Promise<void> } | null>(null);
  /* The clicks waiting between the project's chats (the Chats tab's label). */
  let waitingCount = $state(0);
  /* Files first; the remembered tab replaces it unless the user got there
   * first or a file is open. */
  let tab = $state<Tab>("files");
  let tabChosen = false;
  /* The tab shown is known (the remembered one read, a choice made, or a
   * file open): showing Files marks its files seen, so not before. */
  let tabSettled = $state(untrack(() => file !== null));
  /* The enabled models, fetched once there is a chat to name; ids stand in
   * for them when the fetch fails. */
  let models = $state<ModelOption[] | null>(null);
  let modelsFailed = $state(false);
  let modelsAsked = false;
  /* A delete's confirm waits on a GET; a page left meanwhile must not ask. */
  let destroyed = false;
  onDestroy(() => {
    destroyed = true;
  });

  onMount(() => {
    void load();
    void readScopedItem(tabKey).then((stored) => {
      if (destroyed) return;
      if (!tabChosen && file === null && (stored === "files" || stored === "chats")) tab = stored;
      tabSettled = true;
    });
  });

  $effect(() => {
    if (modelsAsked || chats === null || chats.length === 0) return;
    modelsAsked = true;
    api.models().then(
      (found) => {
        if (!destroyed) models = found;
      },
      () => {
        if (!destroyed) modelsFailed = true;
      },
    );
  });

  /* A title two chats share shows its number. */
  const shared = $derived(sharedTitles(chats ?? []));

  /* Each model once, by its display name (a model no longer listed by its
   * id); a name two endpoints share carries its endpoint's. Those whose
   * chats read the project's files themselves are marked, and those whose
   * chats change them too. */
  type FileUse = 0 | 1 | 2;
  const FILE_USE: Record<FileUse, string | null> = { 0: null, 1: "(reads files)", 2: "(reads and changes files)" };
  const modelsUsed = $derived.by((): Array<{ label: string; files: string | null }> | null => {
    if (chats === null || chats.length === 0 || (models === null && !modelsFailed)) return null;
    const used = new Map<string, { name: string; endpoint: string; use: FileUse }>();
    for (const chat of chats) {
      const key = JSON.stringify([chat.endpoint_id, chat.model]);
      if (used.has(key)) continue;
      const option = models?.find((o) => o.endpoint_id === chat.endpoint_id && o.model === chat.model);
      used.set(key, {
        name: option?.display_name ?? chat.model,
        endpoint: option?.endpoint_name ?? chat.endpoint_id,
        use: option?.tools !== true ? 0 : option.tool_writes === true ? 2 : 1,
      });
    }
    const all = [...used.values()];
    const byLabel = new Map<string, FileUse>();
    for (const { name, endpoint, use } of all) {
      const label = all.filter((other) => other.name === name).length > 1 ? `${name} — ${endpoint}` : name;
      byLabel.set(label, Math.max(byLabel.get(label) ?? 0, use) as FileUse);
    }
    return [...byLabel]
      .map(([label, use]) => ({ label, files: FILE_USE[use] }))
      .sort((a, b) => a.label.localeCompare(b.label));
  });

  /* A file opened (a deep link, Forward) shows in Files; nothing is saved. */
  $effect(() => {
    if (file !== null)
      untrack(() => {
        tab = "files";
        tabSettled = true;
      });
  });

  async function load(): Promise<void> {
    try {
      const found = await api.projects.get(projectId);
      if (destroyed) return;
      project = found;
      onloaded(found);
    } catch (cause) {
      if (destroyed) return;
      if (cause instanceof ApiError && cause.status === 404) {
        loadError = "This project doesn't exist, or isn't yours.";
        gone();
      } else {
        loadError = describeApiError(cause, "Could not load this project");
      }
    }
  }

  /* Deleted elsewhere: its queue no longer shows, so nothing could answer a
   * conflict still waiting there, which would hold the unload guard. */
  function gone(): void {
    cancelProject(projectId);
  }

  /* Where focus goes when the upload queue's last batch is dismissed. */
  function afterQueue(): HTMLElement | null {
    return tabButtons[tab];
  }

  function go(event: MouseEvent, path: string): void {
    if (!plainLeftClick(event)) return;
    event.preventDefault();
    navigate(path);
  }

  /* Chats with a file open closes it: Back must not close a viewer that
   * cannot be seen. */
  function select(next: Tab, focus = false): void {
    tabChosen = true;
    tabSettled = true;
    if (next === "chats" && file !== null) void browser?.closeViewer({ focus: false });
    /* Notes sent, and what waits, since the page opened show when Chats is
     * chosen again. */
    if (next === "chats" && tab !== "chats") {
      void recentNotes?.load();
      void waiting?.load();
    }
    tab = next;
    void writeScopedItem(tabKey, next);
    if (focus) void tick().then(() => tabButtons[next]?.focus());
  }

  function onTabKey(event: KeyboardEvent): void {
    const at = TABS.indexOf(tab);
    const target =
      event.key === "ArrowRight"
        ? TABS[(at + 1) % TABS.length]
        : event.key === "ArrowLeft"
          ? TABS[(at - 1 + TABS.length) % TABS.length]
          : event.key === "Home"
            ? TABS[0]
            : event.key === "End"
              ? TABS[TABS.length - 1]
              : null;
    if (target === null) return;
    event.preventDefault();
    select(target, true);
  }

  const count = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

  function deleteQuestion(current: Project, summary: ProjectDeleteSummary, uploads: number): string {
    const chatWords = count(current.chat_count, "chat", "chats");
    let question =
      summary.files === 0
        ? `Delete “${current.name}” and its ${chatWords}?`
        : `Delete “${current.name}” with its ${chatWords} and ${count(summary.files, "file", "files")}` +
          `${summary.bytes_freed > 0 ? ` (${formatSize(summary.bytes_freed)})` : ""}?`;
    question += " This can't be undone.";
    if (uploads > 0) {
      question += ` ${count(uploads, "upload", "uploads")} in progress will be cancelled.`;
    }
    return question;
  }

  /* The confirm names the project as it is now: a rename in the header, a
   * chat or a file added or deleted since this page loaded counts. Its
   * uploads are cancelled only once the delete is confirmed. */
  async function remove(): Promise<void> {
    if (project === null || deleting) return;
    deleting = true;
    let current: Project;
    let summary: ProjectDeleteSummary;
    try {
      [current, summary] = await Promise.all([
        api.projects.get(projectId),
        api.projects.deleteSummary(projectId),
      ]);
    } catch (cause) {
      deleting = false;
      if (destroyed) return;
      if (cause instanceof ApiError && cause.status === 404) {
        gone();
        ondeleted(projectId);
        return;
      }
      error = describeApiError(cause, "Could not delete the project");
      return;
    }
    if (destroyed) return;
    if (!confirm(deleteQuestion(current, summary, pendingCount(projectId)))) {
      deleting = false;
      return;
    }
    cancelProject(projectId);
    try {
      await api.projects.remove(projectId);
    } catch (cause) {
      error = describeApiError(cause, "Could not delete the project");
      deleting = false;
      return;
    }
    /* The viewer's entry goes first, so the shell's step back to the
     * Projects home starts from the page's own entry. */
    if (file !== null && !destroyed) await browser?.closeViewer({ focus: false });
    ondeleted(projectId);
  }
</script>

<div class="project forms" bind:this={root}>
  {#if loadError !== null}
    <p class="load-error error">{loadError}</p>
  {:else if project === null}
    <p class="hint loading">Loading…</p>
  {:else}
    <div class="inner">
      <UploadQueue {projectId} after={afterQueue} />

      <div class="tabs" role="tablist" aria-label="Project">
        {#each TABS as name (name)}
          <!-- Files is FileBrowser's focus target when no row can take it. -->
          <button
            type="button"
            role="tab"
            id="tab-{name}"
            class="tab"
            bind:this={tabButtons[name]}
            aria-selected={tab === name}
            aria-controls="panel-{name}"
            tabindex={tab === name ? 0 : -1}
            onclick={() => select(name)}
            onkeydown={onTabKey}
            >{TAB_LABELS[name]}{#if name === "chats" && waitingCount > 0}<span class="tab-count"
                >{` · ${waitingCount} waiting`}</span
              >{/if}</button
          >
        {/each}
      </div>

      <div class="grid">
        <div
          id="panel-files"
          class="panel files"
          class:inactive={tab !== "files"}
          role="tabpanel"
          aria-labelledby="tab-files"
        >
          <h2>Files</h2>
          <FileBrowser
            bind:this={browser}
            {projectId}
            {file}
            {navigate}
            heading={tabButtons.files}
            shown={tabSettled && tab === "files"}
          />
        </div>

        <div
          id="panel-chats"
          class="panel chats"
          class:inactive={tab !== "chats"}
          role="tabpanel"
          aria-labelledby="tab-chats"
        >
          <h2>Chats</h2>
          <div class="top">
            <a
              class="primary new-chat"
              href={build({ kind: "project-new", id: projectId })}
              onclick={(event) => go(event, build({ kind: "project-new", id: projectId }))}>New chat</a
            >
            {#if chats !== null}
              <span class="hint">{chats.length === 1 ? "1 chat" : `${chats.length} chats`}</span>
            {/if}
          </div>
          {#if chatsFailed}
            <p class="error">This project's chats couldn't be loaded.</p>
          {/if}
          <ProjectWaiting
            bind:this={waiting}
            {projectId}
            {chats}
            {navigate}
            {onanswer}
            onchanged={onmailchanged}
            oncount={(count) => (waitingCount = count)}
          />
          <RecentNotes bind:this={recentNotes} {projectId} {chats} {navigate} />
          {#if chats === null}
            <p class="hint">Loading…</p>
          {:else if chats.length === 0}
            {#if !chatsFailed}
              <p class="hint">No chats yet — start one with New chat.</p>
            {/if}
          {:else}
            {#if modelsUsed !== null}
              <p class="hint models-used">
                Models used here: {#each modelsUsed as used, index (used.label)}{index > 0
                    ? ", "
                    : ""}{used.label}{#if used.files !== null}{" "}<span class="reads-files">{used.files}</span
                    >{/if}{/each}.
              </p>
            {/if}
            <ul class="chat-list">
              {#each chats as chat (chat.id)}
                {@const waits = rowWaiting(liveWaiting(chat))}
                {@const mark = chatMark(chat.id)}
                {@const marked = markWords(mark)}
                <li>
                  <a
                    href={build({ kind: "chat", id: chat.id })}
                    onclick={(event) => go(event, build({ kind: "chat", id: chat.id }))}
                  >
                    <span class="chat-name"
                      >{#if mark?.busy != null}<span class="spinner chat-busy" aria-hidden="true"></span
                        >{:else if mark?.unread}<span class="chat-unread" aria-hidden="true"></span>{/if}<span
                        class="chat-title">{chat.title}</span
                      >{#if typeof chat.project_number === "number" && titleShared(shared, chat.title)}{" "}<span
                          class="chat-number">#{chat.project_number}</span
                        >{/if}{#if marked !== null}<span class="sr-only">{`, ${marked}`}</span>{/if}</span
                    >
                    {#if waits !== null}
                      <span class="chat-waiting">{waits.parts.join(" · ")}</span>
                    {/if}
                    <span class="hint when">{relativeTime(chat.updated_at)}</span>
                  </a>
                </li>
              {/each}
            </ul>
          {/if}
        </div>
      </div>

      <!-- Not "delete": B&W outlines every .delete on hover (the sidebar's trash button). -->
      <section class="delete-project" aria-labelledby="delete-title">
        <h2 id="delete-title">Delete project</h2>
        <p class="hint">
          Deletes the project with every chat and file in it at once. There is no undo; only a
          backup can bring it back.
        </p>
        {#if error !== null}
          <p class="error" role="alert">{error}</p>
        {/if}
        <div>
          <button type="button" class="danger" disabled={deleting} onclick={() => void remove()}
            >{deleting ? "Deleting…" : "Delete project"}</button
          >
        </div>
      </section>
    </div>
  {/if}
</div>

<style>
  /* The page's scroll container, and the containing block of the visually
   * hidden headings (placed against the window, they would lengthen the
   * document under a tall upload queue). The stable gutter keeps tabs of
   * different heights from shifting the page sideways. */
  .project {
    position: relative;
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    scrollbar-gutter: stable;
  }

  .inner {
    max-width: 72rem;
    margin: 0 auto;
    padding: 1rem 1rem 2rem;
    box-sizing: border-box;
    display: flex;
    flex-direction: column;
    gap: 1.2rem;
  }

  .loading,
  .load-error {
    margin: 3rem auto;
    max-width: 28rem;
    padding: 0 1rem;
    text-align: center;
  }

  .tabs {
    display: flex;
    gap: 0.3rem;
    border-bottom: 1px solid var(--border);
  }

  .tab {
    padding: 0.45rem 0.9rem;
    border: 0;
    border-bottom: 2px solid transparent;
    background: none;
    color: var(--fg-dim);
    font: inherit;
    cursor: pointer;
  }

  .tab:hover {
    color: var(--fg);
  }

  .tab[aria-selected="true"] {
    color: var(--accent-text);
    border-bottom-color: var(--accent);
    font-weight: 600;
  }

  .grid {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 1.6rem;
    align-items: start;
  }

  .panel.inactive {
    display: none;
  }

  /* The tabs name the panels; the headings stay for heading navigation. */
  .panel > h2 {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  .top {
    display: flex;
    align-items: center;
    gap: 0.9rem;
  }

  .new-chat {
    display: inline-block;
    border-radius: 8px;
    text-decoration: none;
  }

  section,
  .panel {
    display: flex;
    flex-direction: column;
    gap: 0.6rem;
    min-width: 0;
  }

  h2 {
    margin: 0;
    font-size: 0.95rem;
    font-weight: 600;
  }

  .hint,
  .error {
    margin: 0;
  }

  .chat-list {
    list-style: none;
    margin: 0;
    padding: 0;
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow: hidden;
  }

  .chat-list li + li {
    border-top: 1px solid var(--border);
  }

  /* A waiting count that doesn't fit beside the title goes under it, with
   * the time. Positioned: a row's hidden words stay inside it. */
  .chat-list a {
    position: relative;
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 0.15rem 0.8rem;
    padding: 0.6rem 0.8rem;
    color: var(--fg);
    text-decoration: none;
  }

  .chat-list a:hover {
    background: var(--bg-hover);
  }

  /* The list clips its rounded corners, and an outer ring with them. */
  .chat-list a:focus-visible {
    outline-offset: -2px;
  }

  .chat-name {
    flex: 1 1 8rem;
    min-width: 0;
    display: flex;
    align-items: baseline;
    gap: 0.35rem;
  }

  .chat-title {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  /* Beside a title two of the project's chats share. */
  .chat-number {
    flex-shrink: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .when {
    flex-shrink: 0;
    font-size: 0.8rem;
  }

  /* A reply running in the chat, or activity since it was last seen. */
  .chat-busy {
    flex-shrink: 0;
    align-self: center;
    width: 0.7rem;
    height: 0.7rem;
    box-sizing: border-box;
    border: 2px solid var(--border);
    border-top-color: var(--accent-text);
    border-radius: 50%;
    animation: chat-spin 0.8s linear infinite;
  }

  @keyframes chat-spin {
    to {
      transform: rotate(360deg);
    }
  }

  .chat-unread {
    flex-shrink: 0;
    align-self: center;
    width: 0.5rem;
    height: 0.5rem;
    border-radius: 50%;
    background: var(--accent-text);
  }

  @media (prefers-reduced-motion: reduce) {
    .chat-busy {
      animation: none;
    }
  }

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  /* What waits for the user in the chat: live from the feed, else the
   * list's static count. */
  .chat-waiting {
    flex-shrink: 0;
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--accent-text);
  }

  .tab-count {
    font-weight: 400;
  }
</style>
