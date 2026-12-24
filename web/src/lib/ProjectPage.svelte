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
  import { mayLeave } from "./leaveGuard";
  import { onDestroy, onMount, tick, untrack } from "svelte";
  import {
    api,
    ApiError,
    BACKGROUND,
    type Conversation,
    type ModelOption,
    type Project,
    type ProjectDeleteSummary,
  } from "./api";
  import { formatSize } from "./attachments";
  import FileBrowser from "./FileBrowser.svelte";
  import Icon from "./Icon.svelte";
  import PasswordInput from "./PasswordInput.svelte";
  import ProjectWaiting from "./ProjectWaiting.svelte";
  import RecentNotes from "./RecentNotes.svelte";
  import { describeApiError } from "./format";
  import { sharedTitles, titleShared } from "./mentions";
  import { rowWaiting } from "./chatMail";
  import { chatMark, keyHeldUntil, liveWaiting, markWords, onFeedEvent } from "./projectFeed.svelte";
  import { build, plainLeftClick, type PageRequest } from "./router";
  import { parseTimestamp, relativeTime, serverNow } from "./time";
  import { readScopedItem, writeScopedItem } from "./toggles";
  import { editHeld, lockPressed, unlockedAgain } from "./unsentMemory";
  import UploadQueue from "./UploadQueue.svelte";
  import { cancelProject, droppedAtLock, pendingCount } from "./uploads.svelte";

  let {
    projectId,
    file = null,
    chats = null,
    chatsFailed = false,
    navigate,
    onloaded = () => {},
    onkeychanged = () => {},
    lockNotice = 0,
    ondeleted = () => {},
    onanswer = () => {},
    onmailchanged = () => {},
    request = null,
    onrequestdone = () => {},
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
    /* Unlocked or locked here (or found locked): the shell takes the row as
     * it is now and reads the chats again. */
    onkeychanged?: (project: Project) => void;
    /* Bumped by the shell at every 423 about this project. */
    lockNotice?: number;
    ondeleted?: (projectId: string) => void;
    /* Open and answer: open the chat and answer the question there. */
    onanswer?: (chatId: string, mailId: string) => void;
    /* A question dismissed here: the chats' waiting counts moved. */
    onmailchanged?: () => void;
    /* The sidebar's ask: a tab, and for `waiting` the Waiting list. */
    request?: PageRequest | null;
    onrequestdone?: (seq: number) => void;
  } = $props();

  type Tab = "files" | "chats";
  const ALL_TABS: Tab[] = ["files", "chats"];
  const TAB_LABELS: Record<Tab, string> = { files: "Files", chats: "Chats" };
  const tabKey = untrack(() => `bungalow.projectTab.project.${projectId}`);

  let project = $state<Project | null>(null);
  let loadError = $state<string | null>(null);
  let missing = $state(false);
  let error = $state<string | null>(null);
  let deleting = $state(false);
  let root = $state<HTMLElement | null>(null);
  let tabButtons = $state<Record<Tab, HTMLElement | null>>({ files: null, chats: null });
  let browser = $state<{
    closeViewer: (options?: { focus?: boolean; force?: boolean }) => Promise<void>;
  } | null>(null);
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

  async function load(init: RequestInit = {}): Promise<void> {
    try {
      const found = await api.projects.get(projectId, init);
      if (destroyed) return;
      const wasLocked = project?.locked;
      /* Locked before its time: someone pressed Lock. */
      if (found.locked && wasLocked === false && unlockLeft(project) > 0) lockPressed(projectId);
      else if (found.locked === false) unlockedAgain(projectId);
      if (found.locked === false) delete droppedAtLock[projectId];
      project = found;
      loadError = null;
      editKept = false;
      /* Handed over by the viewer as it goes. */
      if (found.locked) void tick().then(() => (editKept = editHeld(projectId)));
      onloaded(found);
      if (wasLocked !== undefined && wasLocked !== found.locked) onkeychanged(found);
    } catch (cause) {
      if (destroyed) return;
      if (cause instanceof ApiError && cause.status === 404) {
        loadError = "This project doesn't exist, or isn't yours.";
        missing = true;
        gone();
      } else if (project === null) {
        /* A refresh that fails leaves the page, and what is typed on it. */
        loadError = describeApiError(cause, "Could not load this project");
      }
    }
  }

  let editKept = $state(false);
  function unlockLeft(row: Project | null): number {
    const ends = [row?.unlock_idle_at, row?.unlock_ends_at].flatMap((at) =>
      at == null ? [] : [parseTimestamp(at).getTime()],
    );
    return ends.length === 0 ? 0 : Math.min(...ends) - serverNow();
  }
  const stopFeed = onFeedEvent((event) => {
    if (event.type !== "locked" || event.project !== projectId) return;
    lockPressed(projectId);
    editKept = false;
  });
  onDestroy(() => {
    stopFeed();
    /* Left, however: nothing is held for it, by the viewer going after it either. */
    lockPressed(projectId);
  });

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

  /* A request is taken once, as a click on its tab would be (a file open
   * asks to leave first; declined, nothing happens). With `waiting`, the
   * list's first heading takes focus once it has loaded, or the Chats tab
   * when nothing waits any more. */
  let requestTaken = 0;
  $effect(() => {
    const asked = request;
    if (asked === null || asked.projectId !== projectId || asked.seq === requestTaken) return;
    requestTaken = asked.seq;
    untrack(() => takeRequest(asked));
  });

  function takeRequest(asked: PageRequest): void {
    select(asked.tab);
    if (asked.waiting && tab === "chats") waitingAsk = asked;
    else onrequestdone(asked.seq);
  }

  /* Asked as the page mounts, the list is bound only after the request's
   * effect has run. */
  let waitingAsk = $state<PageRequest | null>(null);
  $effect(() => {
    const asked = waitingAsk;
    const list = waiting;
    if (asked === null || list === null) return;
    waitingAsk = null;
    untrack(() => void focusWaiting(asked, list));
  });

  async function focusWaiting(asked: PageRequest, list: { load: () => Promise<void> }): Promise<void> {
    await list.load();
    await tick();
    if (destroyed) return;
    const heading = root?.querySelector<HTMLElement>(".project-waiting h3");
    if (heading) {
      heading.tabIndex = -1;
      heading.scrollIntoView?.({ block: "start" });
      heading.focus({ preventScroll: true });
    } else {
      tabButtons.chats?.focus();
    }
    onrequestdone(asked.seq);
  }

  /* Chats with a file open closes it: Back must not close a viewer that
   * cannot be seen. */
  function select(next: Tab, focus = false): void {
    if (next === "chats" && file !== null && !mayLeave()) return;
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
    const at = ALL_TABS.indexOf(tab);
    const target =
      event.key === "ArrowRight"
        ? ALL_TABS[(at + 1) % ALL_TABS.length]
        : event.key === "ArrowLeft"
          ? ALL_TABS[(at - 1 + ALL_TABS.length) % ALL_TABS.length]
          : event.key === "Home"
            ? ALL_TABS[0]
            : event.key === "End"
              ? ALL_TABS[ALL_TABS.length - 1]
              : null;
    if (target === null) return;
    event.preventDefault();
    select(target, true);
  }

  /* Unlocked here: read again each minute (an unlock that ended elsewhere,
   * or by time, shows), and at each 423 the shell saw. */
  const KEY_REFRESH_MS = 60_000;
  $effect(() => {
    if (project?.encrypted !== true || project.locked) return;
    const timer = setInterval(() => void load(BACKGROUND), KEY_REFRESH_MS);
    return () => clearInterval(timer);
  });
  let noticeSeen = untrack(() => lockNotice);
  $effect(() => {
    if (lockNotice === noticeSeen) return;
    noticeSeen = lockNotice;
    untrack(() => void load(BACKGROUND));
  });

  let password = $state("");
  let unlocking = $state(false);
  let keyError = $state<string | null>(null);

  function keyRefusal(cause: unknown, fallback: string): string {
    if (cause instanceof ApiError) {
      const code = (cause.body as { detail?: { error?: unknown } } | null)?.detail?.error;
      if (code === "wrong_password") return "That password isn't right.";
      if (code === "too_many_attempts") return "Too many tries. Wait a minute, then try again.";
    }
    return describeApiError(cause, fallback);
  }

  async function unlock(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (unlocking || password === "") return;
    unlocking = true;
    keyError = null;
    try {
      await api.projects.unlock(projectId, password);
      password = "";
      await load();
    } catch (cause) {
      if (!destroyed) keyError = keyRefusal(cause, "Could not unlock the project");
    } finally {
      unlocking = false;
    }
  }

  let locking = $state(false);
  async function lockNow(): Promise<void> {
    if (locking || !mayLeave()) return;
    locking = true;
    keyError = null;
    try {
      await api.projects.lock(projectId);
      lockPressed(projectId);
      await load();
    } catch (cause) {
      if (!destroyed) keyError = describeApiError(cause, "Could not lock the project");
    } finally {
      locking = false;
    }
  }

  const PASSWORD_MIN = 12;
  let changing = $state(false);
  let oldPassword = $state("");
  let newPassword = $state("");
  let confirmNew = $state("");
  let changeBusy = $state(false);
  let changeError = $state<string | null>(null);
  let changed = $state(false);
  const changeProblem = $derived.by((): string | null => {
    if (newPassword.length < PASSWORD_MIN) return `The new password needs at least ${PASSWORD_MIN} characters.`;
    if (confirmNew !== newPassword) return "The new passwords don't match.";
    return null;
  });

  function startChange(): void {
    changing = true;
    changed = false;
    changeError = null;
    oldPassword = newPassword = confirmNew = "";
  }

  async function changePassword(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (changeBusy || oldPassword === "" || changeProblem !== null) return;
    changeBusy = true;
    changeError = null;
    try {
      await api.projects.changePassword(projectId, oldPassword, newPassword);
      oldPassword = newPassword = confirmNew = "";
      changing = false;
      changed = true;
      await load();
    } catch (cause) {
      if (!destroyed) changeError = keyRefusal(cause, "Could not change the password");
    } finally {
      changeBusy = false;
    }
  }

  /* The earlier of the two ends, as a local time (with the day when not today). */
  function untilText(current: Project): string | null {
    const ends = [current.unlock_idle_at, current.unlock_ends_at]
      .filter((at): at is string => typeof at === "string")
      .map((at) => new Date(at));
    if (ends.length === 0) return null;
    const at = new Date(Math.min(...ends.map((d) => d.getTime())));
    const time = at.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    return at.toDateString() === new Date().toDateString()
      ? time
      : `${at.toLocaleDateString([], { weekday: "short" })} ${time}`;
  }

  const count = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

  function deleteQuestion(current: Project, summary: ProjectDeleteSummary, uploads: number): string {
    const chatWords = count(current.chat_count, "chat", "chats");
    const label = current.name === null ? "this locked project" : `“${current.name}”`;
    let question =
      summary.files === 0
        ? `Delete ${label} and its ${chatWords}?`
        : `Delete ${label} with its ${chatWords} and ${count(summary.files, "file", "files")}` +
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
    if (file !== null && !destroyed) await browser?.closeViewer({ focus: false, force: true });
    ondeleted(projectId);
  }
</script>

<div class="project forms" bind:this={root}>
  {#if loadError !== null}
    <p class="load-error error">{loadError}</p>
    {#if !missing}
      <p><button type="button" class="secondary" onclick={() => void load()}>Try again</button></p>
    {/if}
  {:else if project === null}
    <p class="hint loading">Loading…</p>
  {:else}
    <div class="inner">
      {#if project.encrypted}
        <section class="key" aria-label="Encryption">
          {#if project.locked}
            <h2 class="key-title"><Icon name="lock" /> {project.name === null ? "Locked project" : "Locked"}</h2>
            <p class="hint">
              This project is encrypted. Enter its password to open it in this browser.
            </p>
            {#if (droppedAtLock[projectId] ?? 0) > 0}
              <p class="hint uploads-dropped" role="status">
                {droppedAtLock[projectId] === 1 ? "1 upload was" : `${droppedAtLock[projectId]} uploads were`} dropped when
                the project locked.
              </p>
            {/if}
            {#if editKept}
              <p class="hint edit-held" role="status">
                Your unsaved file changes are kept until you leave or reload this page.
              </p>
            {/if}
            <form class="unlock" onsubmit={(event) => void unlock(event)}>
              <PasswordInput
                bind:value={password}
                label="Password"
                autocomplete="current-password"
                maxlength={1024}
                disabled={unlocking}
              />
              <button type="submit" class="primary" disabled={unlocking || password === ""}
                >{unlocking ? "Unlocking…" : "Unlock"}</button
              >
            </form>
          {:else}
            <div class="key-bar">
              <span class="key-badge"><Icon name="lock" /> Encrypted</span>
              {#if untilText(project) !== null}
                <span class="hint">Unlocked until {untilText(project)}</span>
              {/if}
              {#if keyHeldUntil(project.id) !== null}
                <span class="hint key-held"
                  ><Icon name="key" /> Key on the server for automatic replies until {keyHeldUntil(project.id)}</span
                >
              {/if}
              <button type="button" class="secondary" disabled={locking} onclick={() => void lockNow()}
                >{locking ? "Locking…" : "Lock"}</button
              >
              {#if !changing}
                <button type="button" class="secondary" onclick={startChange}>Change password</button>
              {/if}
            </div>
            {#if changed}
              <p class="hint" role="status">Password changed. Other browsers need the new one.</p>
            {/if}
            {#if changing}
              <form class="change" onsubmit={(event) => void changePassword(event)}>
                <PasswordInput
                  bind:value={oldPassword}
                  label="Current password"
                  autocomplete="current-password"
                  maxlength={1024}
                  disabled={changeBusy}
                />
                <PasswordInput
                  bind:value={newPassword}
                  label="New password"
                  autocomplete="new-password"
                  maxlength={1024}
                  disabled={changeBusy}
                />
                <PasswordInput
                  bind:value={confirmNew}
                  label="Confirm new password"
                  autocomplete="new-password"
                  maxlength={1024}
                  disabled={changeBusy}
                />
                <div class="change-actions">
                  <button
                    type="submit"
                    class="primary"
                    disabled={changeBusy || oldPassword === "" || changeProblem !== null}
                    >{changeBusy ? "Changing…" : "Change password"}</button
                  >
                  <button type="button" class="secondary" disabled={changeBusy} onclick={() => (changing = false)}
                    >Cancel</button
                  >
                </div>
                {#if changeProblem !== null && newPassword !== ""}
                  <p class="hint">{changeProblem}</p>
                {/if}
                {#if changeError !== null}
                  <p class="error" role="alert">{changeError}</p>
                {/if}
              </form>
            {/if}
          {/if}
          {#if keyError !== null}
            <p class="error" role="alert">{keyError}</p>
          {/if}
        </section>
      {/if}
      {#if !project.locked}
        <UploadQueue {projectId} after={afterQueue} />
      {/if}

      {#if !project.locked}
      <div class="tabs" role="tablist" aria-label="Project">
        {#each ALL_TABS as name (name)}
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
            holdEdits={project.encrypted === true}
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

      {/if}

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

  .key {
    display: flex;
    flex-direction: column;
    gap: 0.6rem;
  }

  .key-title {
    display: flex;
    align-items: center;
    gap: 0.4rem;
    margin: 0;
  }

  .key-held {
    display: inline-flex;
    align-items: center;
    gap: 0.25rem;
  }

  .key-bar,
  .unlock,
  .change,
  .change-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem;
  }

  .key-badge {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    font-weight: 600;
  }

  .change .hint,
  .change .error,
  .change-actions {
    flex-basis: 100%;
    margin: 0;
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
