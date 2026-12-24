<script lang="ts">
  /* "Move to…": a folder picker in place of the file list (FileBrowser
   * keeps the list mounted and hidden, as for the viewer). Not a dialog and
   * no URL: Back leaves the page, and nothing has moved until Move here
   * succeeds. Every folder of the project is shown at once as a tree under
   * All files, a native radio group: the checked row is the destination
   * (All files at first, wherever the items are), the folder they are in
   * now is bold and tagged, and a folder being moved is shown with all it
   * holds but can't be chosen.
   *
   * A move is all or nothing. A 409 lists the clashes: the tree gives way
   * to a strip asking one at a time, and the same request goes again with
   * every answer (`decisions`, keyed by the moved entry) and the standing
   * choices, which cover only a kind's clashes past the listed ones or past
   * `batchMax` answers (asked once per kind). Merging can find more names
   * inside, which come back in the next 409 to be asked. The strip's Cancel
   * sends nothing. */
  import { onDestroy, onMount, tick, untrack } from "svelte";
  import {
    api,
    ApiError,
    isMoveConflicts,
    type Entry,
    type MoveChoice,
    type MoveConflict,
    type MoveConflictKind,
    type MoveConflicts,
    type MoveCounts,
    type MoveRequest,
    type MoveResult,
    type PathStep,
    type ProjectFolder,
  } from "./api";
  import {
    ALL_FILES,
    conflictText,
    coverageHint,
    folderLabel,
    MERGE_HINT,
    moveClashLead,
    moveMoreLead,
    NAME_TAKEN,
    num,
    restQuestion,
  } from "./fileWords";
  import { describeApiError } from "./format";
  import Icon from "./Icon.svelte";

  let {
    projectId,
    items,
    from,
    batchMax = 500,
    revision = 0,
    onmoved,
    oncancel,
  }: {
    projectId: string;
    items: Entry[];
    /* The folder they are in, and its path (root excluded, itself included). */
    from: { id: string | null; path: PathStep[] };
    /* The server's cap on answers in one request. */
    batchMax?: number;
    /* The project's upload revision: a change refetches the tree. */
    revision?: number;
    onmoved: (result: MoveResult, destination: string) => void;
    oncancel: () => void;
  } = $props();

  const KINDS: MoveConflictKind[] = ["merge", "dir", "file", "folder"];
  const none = (): MoveCounts => ({ file: 0, folder: 0, dir: 0, merge: 0 });

  const title = untrack(() => (items.length === 1 ? `Move “${items[0].name}”` : `Move ${num(items.length)} items`));
  const moving = untrack(() => new Set(items.map((item) => item.id)));

  interface TreeNode {
    id: string;
    name: string;
    /* Root excluded, itself included. */
    path: PathStep[];
    /* Being moved, or inside a folder that is. */
    blocked: boolean;
    children: TreeNode[];
  }

  /* The folders reachable from the top, siblings in the server's order;
   * `levels` is the deepest one's depth. */
  function build(list: ProjectFolder[]): { top: TreeNode[]; nodes: Map<string, TreeNode>; levels: number } {
    const byParent = new Map<string | null, ProjectFolder[]>();
    for (const folder of list) {
      const siblings = byParent.get(folder.parent_id);
      if (siblings === undefined) byParent.set(folder.parent_id, [folder]);
      else siblings.push(folder);
    }
    const nodes = new Map<string, TreeNode>();
    const grow = (parent: string | null, path: PathStep[], blocked: boolean): TreeNode[] => {
      const level: TreeNode[] = [];
      for (const { id, name } of byParent.get(parent) ?? []) {
        if (nodes.has(id)) continue;
        const node: TreeNode = { id, name, path: [...path, { id, name }], blocked: blocked || moving.has(id), children: [] };
        nodes.set(id, node);
        level.push(node);
      }
      for (const node of level) node.children = grow(node.id, node.path, node.blocked);
      return level;
    };
    const top = grow(null, [], false);
    let levels = 0;
    for (const node of nodes.values()) levels = Math.max(levels, node.path.length);
    return { top, nodes, levels };
  }

  let root = $state<HTMLElement | null>(null);
  let heading = $state<HTMLElement | null>(null);
  let moveButton = $state<HTMLButtonElement | null>(null);
  /* The pinned action row's height: a row reached by keyboard scrolls clear of it. */
  let pickActions = $state<HTMLElement | null>(null);
  let actionsHeight = $state(0);
  $effect(() => {
    const element = pickActions;
    if (element === null) return;
    const measure = () => {
      const grew = element.offsetHeight > actionsHeight;
      actionsHeight = element.offsetHeight;
      /* After the new margin is applied, or the old one would be used. */
      if (grew && root?.querySelector(".tree")?.contains(document.activeElement)) {
        void tick().then(() => reveal(document.activeElement));
      }
    };
    measure();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    observer?.observe(element);
    return () => observer?.disconnect();
  });
  let newFolderButton = $state<HTMLButtonElement | null>(null);
  let folders = $state.raw<ProjectFolder[] | null>(null);
  /* The destination chosen; null is All files. */
  let selected = $state<string | null>(null);
  let listError = $state<string | null>(null);
  let naming = $state<{ value: string; error: string | null; busy: boolean } | null>(null);
  let error = $state<string | null>(null);
  let notice = $state<string | null>(null);
  let sending = $state(false);
  let destroyed = false;
  let listAsked = 0;
  /* A revision passed while a clash was asked: refetched once it isn't. */
  let stale = false;
  onDestroy(() => {
    destroyed = true;
  });

  /* One press of Move here, over as many 409s as it takes. */
  interface Attempt {
    to: string | null;
    toPath: PathStep[];
    label: string;
    decisions: Record<string, MoveChoice>;
    standing: Partial<Record<MoveConflictKind, MoveChoice>>;
    rounds: number;
  }
  let attempt = $state<Attempt | null>(null);

  /* One 409: its clashes asked in order, `at` the one shown; `rest` the
   * kind asked about as a whole once the list or the answers run out. */
  interface Round {
    lead: string;
    queue: MoveConflict[];
    counts: MoveCounts;
    answered: MoveCounts;
    at: number;
    rest: MoveConflictKind | null;
  }
  let round = $state<Round | null>(null);
  let doSame = $state(false);

  const tree = $derived(build(folders ?? []));
  const toPath = $derived(selected === null ? [] : (tree.nodes.get(selected)?.path ?? []));
  const atFrom = $derived(selected === from.id);
  const destination = $derived(folderLabel(toPath.map((step) => step.name)));
  /* What the pinned row shows, on one line: the destination's own name
   * last and whole where it fits, the steps before it shortened first (to
   * "… › parent" past two). Move here's description keeps the whole path. */
  const shortDestination = $derived.by((): { before: string; leaf: string } => {
    if (toPath.length === 0) return { before: "", leaf: ALL_FILES };
    const leaf = toPath[toPath.length - 1].name;
    const before =
      toPath.length > 2
        ? `… › ${toPath[toPath.length - 2].name}`
        : folderLabel(toPath.slice(0, -1).map((step) => step.name));
    return { before, leaf };
  });
  const current = $derived(round !== null && round.rest === null ? (round.queue[round.at] ?? null) : null);

  /* The clashes of a kind still unsettled this round: none once a standing
   * choice covers the kind. */
  function remaining(kind: MoveConflictKind): number {
    if (round === null || attempt?.standing[kind] !== undefined) return 0;
    return Math.max(0, round.counts[kind] - round.answered[kind]);
  }

  const others = $derived(current === null ? 0 : KINDS.reduce((sum, kind) => sum + remaining(kind), 0) - 1);
  const otherMerges = $derived(current === null ? 0 : remaining("merge") - (current.clash === "merge" ? 1 : 0));

  onMount(() => {
    heading?.focus();
    void load();
  });

  let seenRevision = untrack(() => revision);
  $effect(() => {
    const next = revision;
    if (next === seenRevision) return;
    seenRevision = next;
    untrack(() => {
      if (round === null) void load();
      else stale = true;
    });
  });

  /* The tree, a newer request winning. A chosen folder gone (or now inside
   * one being moved) falls back to All files, with a notice unless
   * something else already says so (`quiet`). */
  async function load(quiet = false): Promise<boolean> {
    const asked = ++listAsked;
    stale = false;
    try {
      const found = await api.files.folders(projectId);
      if (destroyed || asked !== listAsked) return false;
      const was = selected === null ? undefined : tree.nodes.get(selected);
      const focused = root?.querySelector(".tree")?.contains(document.activeElement) ?? false;
      folders = found;
      listError = null;
      const now = selected === null ? undefined : tree.nodes.get(selected);
      if (selected !== null && (now === undefined || now.blocked)) {
        selected = null;
        if (!quiet) {
          const name = was === undefined ? "That folder" : `“${was.name}”`;
          notice =
            now === undefined
              ? `${name} no longer exists; ${ALL_FILES} is selected instead.`
              : `${name} is now inside a folder being moved; ${ALL_FILES} is selected instead.`;
        }
        /* Its radio went with it: focus to All files, now the one chosen. */
        if (focused) {
          await tick();
          root?.querySelector<HTMLInputElement>('.tree input[value=""]')?.focus();
        }
      }
      return true;
    } catch (cause) {
      if (destroyed || asked !== listAsked) return false;
      listError = describeApiError(cause, "Could not list the folders");
      return false;
    }
  }

  /* A focused row scrolls clear of the pinned action row (its label keeps
   * the scroll margin): the radio that takes focus is too small to bring
   * the whole row into view by itself. */
  function reveal(target: EventTarget | null): void {
    const node = target instanceof HTMLElement ? target.closest<HTMLElement>(".node") : null;
    node?.scrollIntoView?.({ block: "nearest" });
  }

  /* Keyboard moves only (arrows, Home/End, Tab into the group): focus coming
   * back with the window, or a click, must not scroll the page. */
  const NAV_KEYS = new Set(["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End", "Tab"]);
  function onTreeKey(event: KeyboardEvent): void {
    if (NAV_KEYS.has(event.key)) reveal(document.activeElement);
  }

  function choose(id: string | null): void {
    selected = id;
    notice = null;
    error = null;
  }

  function cancel(): void {
    if (!sending) oncancel();
  }

  function onKey(event: KeyboardEvent): void {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    event.preventDefault();
    if (round !== null) void cancelStrip();
    else cancel();
  }

  /* ---- new folder -------------------------------------------------------------- */

  async function startNaming(): Promise<void> {
    naming = { value: "", error: null, busy: false };
    await tick();
    root?.querySelector<HTMLInputElement>(".new-folder input")?.focus();
  }

  function stopNaming(): void {
    naming = null;
    void tick().then(() => newFolderButton?.focus());
  }

  async function createFolder(): Promise<void> {
    if (naming === null || naming.busy) return;
    const name = naming.value.trim();
    if (name === "") {
      stopNaming();
      return;
    }
    naming.busy = true;
    try {
      const folder = await api.files.mkdir(projectId, selected, name);
      if (destroyed) return;
      naming = null;
      notice = null;
      error = null;
      /* Made but not listed (the refetch failed): shown until the next one. */
      if (!(await load()) && !destroyed && !tree.nodes.has(folder.id)) {
        folders = [...(folders ?? []), { id: folder.id, name: folder.name, parent_id: folder.parent_id }];
      }
      if (destroyed) return;
      if (tree.nodes.get(folder.id)?.blocked === false) selected = folder.id;
      await tick();
      moveButton?.focus();
    } catch (cause) {
      if (naming === null || destroyed) return;
      naming.busy = false;
      const gone = cause instanceof ApiError && cause.status === 404 && cause.detail === "folder not found";
      naming.error = gone
        ? "That folder no longer exists."
        : cause instanceof ApiError && cause.status === 409
          ? NAME_TAKEN
          : describeApiError(cause, "Could not create the folder");
      if (gone) void load(true);
      /* It was disabled while asking, which dropped focus. */
      await tick();
      root?.querySelector<HTMLInputElement>(".new-folder input")?.focus();
    }
  }

  function onNameKey(event: KeyboardEvent): void {
    if (event.key === "Enter") {
      event.preventDefault();
      void createFolder();
    } else if (event.key === "Escape") {
      event.preventDefault();
      stopNaming();
    }
  }

  /* ---- moving -------------------------------------------------------------------- */

  async function moveHere(): Promise<void> {
    if (sending || atFrom) return;
    error = null;
    notice = null;
    attempt = { to: selected, toPath, label: destination, decisions: {}, standing: {}, rounds: 0 };
    await send();
  }

  async function send(): Promise<void> {
    const sent = attempt;
    if (sent === null || sending) return;
    const body: MoveRequest = { ids: items.map((item) => item.id), to: sent.to };
    if (Object.keys(sent.standing).length > 0) body.on_conflict = { ...sent.standing };
    if (Object.keys(sent.decisions).length > 0) body.decisions = { ...sent.decisions };
    sending = true;
    let result: MoveResult;
    try {
      result = await api.files.move(projectId, body);
    } catch (cause) {
      sending = false;
      if (destroyed) return;
      if (!(isMoveConflicts(cause) && startRound(cause.detail))) void refused(cause);
      return;
    }
    /* Still Moving… until FileBrowser closes the picker. */
    if (!destroyed) onmoved(result, sent.label);
  }

  /* A refusal (422), a destination gone (404) or a failure: its sentence
   * under the tree, which stays and, when the server answered, is
   * refetched (the gone one falling back to All files). */
  async function refused(cause: unknown): Promise<void> {
    const gone = cause instanceof ApiError && cause.status === 404 && cause.detail === "folder not found";
    const answered = cause instanceof ApiError && [404, 409, 422].includes(cause.status);
    round = null;
    attempt = null;
    error = gone
      ? "That folder no longer exists."
      : isMoveConflicts(cause)
        ? cause.detail.message
        : describeApiError(cause, "Could not move them");
    await tick();
    moveButton?.focus();
    if (answered || stale) void load(gone);
  }

  /* False when there is nothing to ask (then it's shown as refused). */
  function startRound(detail: MoveConflicts): boolean {
    if (attempt === null) return false;
    const counts = { ...none(), ...detail.counts };
    const total = KINDS.reduce((sum, kind) => sum + counts[kind], 0);
    const lead =
      attempt.rounds === 0 ? moveClashLead(total, items) : moveMoreLead(total, mergingInto(detail.conflicts));
    attempt.rounds += 1;
    round = { lead, queue: detail.conflicts, counts, answered: none(), at: 0, rest: null };
    doSame = false;
    if (!settle()) {
      round = null;
      return false;
    }
    void tick().then(() => root?.querySelector<HTMLElement>(".lead")?.focus());
    return true;
  }

  /* The merged folders a later 409's clashes were found in; none when any
   * clash is at the destination itself (a name taken meanwhile). */
  function mergingInto(conflicts: MoveConflict[]): string[] {
    const depth = attempt?.toPath.length ?? 0;
    const names = new Map<string, string>();
    for (const conflict of conflicts) {
      const into = conflict.path[depth];
      if (conflict.path.length <= depth || into === undefined) return [];
      names.set(into.id, into.name);
    }
    return [...names.values()];
  }

  /* Moves to the next question: the next clash no standing choice covers,
   * while answers can still be sent; else a kind still unsettled. False
   * when nothing is left to ask. */
  function settle(): boolean {
    if (round === null || attempt === null) return false;
    const { decisions, standing } = attempt;
    const { queue } = round;
    let at = round.at;
    while (at < queue.length && standing[queue[at].clash] !== undefined) at += 1;
    if (at < queue.length && !(queue[at].id in decisions) && Object.keys(decisions).length >= batchMax) {
      at = queue.length;
    }
    round.at = at;
    round.rest = at < queue.length ? null : (KINDS.find((kind) => remaining(kind) > 0) ?? null);
    return at < queue.length || round.rest !== null;
  }

  async function next(): Promise<void> {
    if (!settle()) void send();
    await tick();
    root?.querySelector<HTMLElement>(".strip .ask, .sending")?.focus();
  }

  /* "Do the same" reaches only this round's clashes, so a name a merge finds
   * later is still asked: the listed ones of the kinds it covers become
   * decisions while the cap allows, and a standing choice takes only what of
   * a kind is left past that (unlisted, or over the cap). */
  function answer(choice: MoveChoice): void {
    if (round === null || attempt === null || current === null) return;
    const shown = current;
    const { decisions, standing } = attempt;
    decisions[shown.id] = choice;
    round.answered[shown.clash] += 1;
    round.at += 1;
    if (doSame) {
      const kinds: readonly MoveConflictKind[] = choice === "merge" ? ["merge"] : KINDS;
      let held = Object.keys(decisions).length;
      const asked: MoveConflict[] = [];
      for (const conflict of round.queue.slice(round.at)) {
        const covered = kinds.includes(conflict.clash) && standing[conflict.clash] === undefined;
        if (covered && (conflict.id in decisions || held < batchMax)) {
          if (!(conflict.id in decisions)) held += 1;
          decisions[conflict.id] = choice;
          round.answered[conflict.clash] += 1;
        } else asked.push(conflict);
      }
      round.queue = [...round.queue.slice(0, round.at), ...asked];
      for (const kind of kinds) if (remaining(kind) > 0) standing[kind] = choice;
    }
    doSame = false;
    void next();
  }

  function answerRest(choice: MoveChoice): void {
    if (round === null || attempt === null || round.rest === null) return;
    attempt.standing[round.rest] = choice;
    round.rest = null;
    void next();
  }

  /* Nothing was sent that moved anything: back to the tree. */
  async function cancelStrip(): Promise<void> {
    if (sending) return;
    round = null;
    attempt = null;
    notice = "Nothing was moved.";
    if (stale) void load();
    await tick();
    heading?.focus();
  }

  const choicesFor = (kind: MoveConflictKind): Array<[MoveChoice, string]> =>
    kind === "merge"
      ? [
          ["merge", "Merge"],
          ["keep_both", "Keep both"],
          ["skip", "Skip"],
        ]
      : [
          ["keep_both", "Keep both"],
          ["skip", "Skip"],
        ];
</script>

{#snippet branch(level: TreeNode[])}
  <ul class="level">
    {#each level as node (node.id)}
      <li>
        <label class="node" class:selected={selected === node.id} class:current={node.id === from.id} class:blocked={node.blocked}>
          <input
            type="radio"
            name="move-destination"
            value={node.id}
            checked={selected === node.id}
            disabled={node.blocked}
            aria-describedby="move-in-{node.id}"
            onchange={() => choose(node.id)}
            onkeyup={onTreeKey}
          />
          <Icon name="folder" />
          <span class="text"
            ><span class="name">{node.name}</span
            >{#if moving.has(node.id)}{" "}<span class="moving">— being moved</span>{/if}{#if node.id === from.id}{" "}<span
                class="tag">current folder</span
              >{/if}</span
          >
        </label>
        <!-- Hidden, so read once as the radio's description, not again as text. -->
        <span hidden id="move-in-{node.id}">in {folderLabel(node.path.slice(0, -1).map((step) => step.name))}</span>
        {#if node.children.length > 0}
          {@render branch(node.children)}
        {/if}
      </li>
    {/each}
  </ul>
{/snippet}

<!-- svelte-ignore a11y_no_static_element_interactions -->
<div class="move-picker" bind:this={root} onkeydown={onKey} style:--actions-h="{actionsHeight}px">
  <h3 class="picker-heading" tabindex="-1" bind:this={heading}>{title}</h3>

  {#if round === null}
    {#if notice !== null}
      <p class="hint notice" role="status">{notice}</p>
    {/if}
    {#if listError !== null}
      <p class="error" role="alert">{listError}</p>
    {/if}
    {#if folders === null}
      {#if listError === null}
        <p class="hint">Loading…</p>
      {/if}
    {:else}
      <fieldset class="tree" style:--levels={Math.max(1, tree.levels)}>
        <legend class="sr-only">Destination</legend>
        <ul class="level">
          <li>
            <label class="node" class:selected={selected === null} class:current={from.id === null}>
              <input
                type="radio"
                name="move-destination"
                value=""
                checked={selected === null}
                onchange={() => choose(null)}
                onkeyup={onTreeKey}
              />
              <Icon name="folder" />
              <span class="text"
                ><span class="name">{ALL_FILES}</span>{#if from.id === null}{" "}<span class="tag">current folder</span
                  >{/if}</span
              >
            </label>
            {#if tree.top.length > 0}
              {@render branch(tree.top)}
            {/if}
          </li>
        </ul>
        {#if tree.top.length === 0}
          <p class="hint empty">No folders yet.</p>
        {/if}
      </fieldset>
    {/if}

    <div class="actions pick-actions" bind:this={pickActions}>
      {#if naming !== null}
        <form class="new-folder" onsubmit={(event) => event.preventDefault()}>
          <Icon name="folder" />
          <input
            type="text"
            aria-label="New folder name"
            aria-invalid={naming.error !== null}
            aria-describedby={naming.error !== null ? "move-new-folder-in move-new-folder-error" : "move-new-folder-in"}
            placeholder="Folder name"
            bind:value={naming.value}
            disabled={naming.busy}
            onkeydown={onNameKey}
          />
          <button type="button" class="primary small" disabled={naming.busy} onclick={() => void createFolder()}
            >Create</button
          >
          <button type="button" class="secondary small" disabled={naming.busy} onclick={stopNaming}>Cancel</button>
          <p class="hint in destination" aria-hidden="true">
            <span class="to">In</span>
            {#if shortDestination.before !== ""}
              <span class="before">{shortDestination.before}</span> <span class="to">›</span>
            {/if}
            <span class="leaf">{shortDestination.leaf}</span>
          </p>
          <span class="sr-only" id="move-new-folder-in">In {destination}</span>
          {#if naming.error !== null}
            <p class="error" id="move-new-folder-error" role="alert">{naming.error}</p>
          {/if}
        </form>
      {/if}

      {#if error !== null}
        <p class="error" role="alert">{error}</p>
      {/if}
      <button
        type="button"
        class="secondary small"
        bind:this={newFolderButton}
        onclick={() => void startNaming()}><Icon name="new-folder" /> New folder</button
      >
      <button
        type="button"
        class="primary small"
        bind:this={moveButton}
        aria-disabled={atFrom || sending ? "true" : undefined}
        aria-describedby="move-destination"
        onclick={() => void moveHere()}><Icon name="move" /> {sending ? "Moving…" : "Move here"}</button
      >
      <button type="button" class="secondary small" onclick={cancel}>Cancel</button>
      <p class="hint destination" aria-hidden="true">
        {#if atFrom}
          Already in this folder.
        {:else}
          <span class="to">To</span>
          {#if shortDestination.before !== ""}
            <span class="before">{shortDestination.before}</span> <span class="to">›</span>
          {/if}
          <span class="leaf">{shortDestination.leaf}</span>
        {/if}
      </p>
      <p class="sr-only" id="move-destination">{atFrom ? "Already in this folder." : `To ${destination}`}</p>
    </div>
  {:else}
    <p class="lead" tabindex="-1">{round.lead}</p>
    {#if current !== null}
      {@const shown = current}
      <div class="strip" role="group" aria-labelledby="move-conflict">
        <p class="ask" id="move-conflict" tabindex="-1"
          >{conflictText(shown.clash, shown.source.name, folderLabel(shown.path.map((step) => step.name)), shown.existing)}</p
        >
        {#if shown.clash === "merge"}
          <p class="hint">{MERGE_HINT}</p>
        {/if}
        <div class="choices">
          {#each choicesFor(shown.clash) as [choice, label] (choice)}
            <button type="button" class="secondary small" onclick={() => answer(choice)}>{label}</button>
          {/each}
        </div>
        {#if others > 0}
          <label class="check">
            <input type="checkbox" bind:checked={doSame} />
            Do the same for the other {num(others)}
          </label>
          {#if shown.clash === "merge"}
            {@const hint = coverageHint("Merge", otherMerges, others)}
            {#if hint !== null}
              <p class="hint coverage">{hint}</p>
            {/if}
          {/if}
        {/if}
      </div>
    {:else if round.rest !== null}
      {@const kind = round.rest}
      <div class="strip" role="group" aria-labelledby="move-rest">
        <p class="ask" id="move-rest" tabindex="-1">{restQuestion(kind, remaining(kind))}</p>
        {#if kind === "merge"}
          <p class="hint">{MERGE_HINT}</p>
        {/if}
        <div class="choices">
          {#each choicesFor(kind) as [choice, label] (choice)}
            <button type="button" class="secondary small" onclick={() => answerRest(choice)}>{label}</button>
          {/each}
        </div>
      </div>
    {:else}
      <p class="hint sending" tabindex="-1" role="status">Moving…</p>
    {/if}
    <div class="actions">
      <button
        type="button"
        class="secondary small"
        aria-disabled={sending ? "true" : undefined}
        onclick={() => void cancelStrip()}>Cancel</button
      >
    </div>
  {/if}
</div>

<style>
  .move-picker {
    display: flex;
    flex-direction: column;
    gap: 0.6rem;
    min-width: 0;
    container: move-picker / inline-size;
  }

  .picker-heading {
    margin: 0;
    font-size: 1rem;
    overflow-wrap: anywhere;
  }

  .picker-heading:focus,
  .lead:focus,
  .strip p:focus,
  .sending:focus {
    outline: none;
  }

  .hint,
  .error,
  .lead {
    margin: 0;
  }

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  /* Its own panel on the page, unlike the file list's rows. A row is
   * 2.5rem with its first line centred at 1.25rem, which the guide lines
   * meet; --pad puts the icon's centre at --pad + 0.5rem. A level's step
   * is 1.5rem until the deepest (--levels) would leave its row less than
   * about 10rem of the picker's width (some 6.5rem of it for the name),
   * then narrower, down to 0.6rem; past that floor (a 16-deep path on a
   * phone) there is less, and the names wrap. */
  .tree {
    --pad: 0.4rem;
    --step: clamp(0.6rem, (100cqi - 10rem) / var(--levels, 1), 1.5rem);
    min-width: 0;
    min-inline-size: 0;
    margin: 0;
    padding: 0.35rem;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--bg);
  }

  .level {
    list-style: none;
    margin: 0;
    padding: 0;
  }

  .level .level {
    padding-inline-start: var(--step);
  }

  .level .level > li {
    position: relative;
  }

  /* Down from under the parent's icon (stopping at the last child), and a
   * tick across to each row. */
  .level .level > li::before,
  .level .level > li::after {
    content: "";
    position: absolute;
    inset-inline-start: calc(var(--pad) + 0.5rem - var(--step));
    pointer-events: none;
  }

  .level .level > li::before {
    top: 0;
    bottom: 0;
    border-inline-start: 1px solid var(--border);
  }

  .level .level > li:first-child::before {
    top: -0.6rem;
  }

  .level .level > li:last-child::before {
    bottom: calc(100% - 1.25rem);
  }

  .level .level > li::after {
    top: 1.25rem;
    width: max(0rem, var(--step) - 0.65rem);
    border-top: 1px solid var(--border);
  }

  .node {
    scroll-margin-bottom: calc(var(--actions-h, 0px) + 0.5rem);
    position: relative;
    display: flex;
    flex-direction: row;
    align-items: flex-start;
    gap: 0.45rem;
    box-sizing: border-box;
    min-height: 2.5rem;
    padding: 0.5rem 0.6rem 0.5rem var(--pad);
    border-radius: 6px;
    color: var(--fg);
    font-size: 0.92rem;
    font-weight: 400;
    line-height: 1.5rem;
    cursor: pointer;
  }

  /* The row is the control: the radio stays for keyboards and readers. */
  .node input {
    position: absolute;
    inset-inline-start: var(--pad);
    top: 0.75rem;
    width: 1rem;
    height: 1rem;
    margin: 0;
    padding: 0;
    border: 0;
    opacity: 0;
    pointer-events: none;
  }

  .node:hover:not(.blocked, .selected) {
    background: var(--bg-hover);
  }

  .node.selected {
    background: var(--accent-tint);
    box-shadow: inset 3px 0 0 var(--accent);
  }

  .node:has(input:focus-visible) {
    outline: 2px solid var(--accent-text);
    outline-offset: -2px;
  }

  .node :global(.icon) {
    width: 1rem;
    height: 1rem;
    margin-top: 0.25rem;
    color: var(--accent-text);
  }

  .node.blocked {
    cursor: default;
    color: var(--fg-dim);
  }

  .node.blocked :global(.icon) {
    color: inherit;
  }

  .text {
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .node.current .name {
    font-weight: 700;
  }

  .tag {
    display: inline-block;
    padding: 0 0.4rem;
    border: 1px solid var(--border);
    border-radius: 999px;
    color: var(--fg-dim);
    font-size: 0.75rem;
    line-height: 1.2rem;
    white-space: nowrap;
  }

  .moving {
    font-size: 0.85rem;
  }

  .empty {
    padding: 0 0.6rem 0.35rem calc(var(--pad) + 1.45rem);
  }

  @media (forced-colors: active) {
    .node.blocked {
      color: GrayText;
    }

    .node.selected {
      outline: 2px solid Highlight;
      outline-offset: -2px;
    }

    .node:has(input:focus-visible) {
      outline: 2px dashed CanvasText;
    }
  }

  /* min-width: 0, or the one-line "In …" sets the form's width. */
  .pick-actions > :is(.new-folder, .error) {
    flex-basis: 100%;
    min-width: 0;
    margin: 0;
  }

  .new-folder {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem;
  }

  .new-folder input {
    flex: 1;
    min-width: 10rem;
  }

  .new-folder :is(.error, .in) {
    flex-basis: 100%;
  }

  .in {
    font-size: 0.82rem;
    overflow-wrap: anywhere;
  }

  .actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem;
  }

  /* A long tree keeps Move here in reach: the row sticks to the bottom of
   * the page's scroller. */
  .pick-actions {
    position: sticky;
    bottom: 0;
    z-index: 1;
    padding: 0.5rem 0;
    border-top: 1px solid var(--border);
    background: var(--bg);
  }

  .actions .primary[aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }

  /* One line, however long the names: the steps before the destination
   * give up their width first, its own name last. */
  .destination {
    flex-basis: 100%;
    display: flex;
    gap: 0.3em;
    min-width: 0;
    margin: 0;
    font-size: 0.82rem;
    white-space: nowrap;
  }

  .destination > span {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .destination .to {
    flex-shrink: 0;
  }

  .destination .before {
    flex: 0 100000 auto;
    min-width: 1.5em;
  }

  .lead {
    overflow-wrap: anywhere;
  }

  .strip {
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    padding: 0.55rem 0.7rem;
    border: 1px solid var(--accent);
    border-radius: 8px;
    background: var(--bg);
  }

  .strip p {
    margin: 0;
    overflow-wrap: anywhere;
  }

  .strip .hint {
    font-size: 0.82rem;
    color: var(--fg-dim);
  }

  .choices {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
  }
</style>
