<script lang="ts">
  /* A proposed file change, in the shared Dialog shell (mounted to open,
   * unmounted on `onclose`): why it was proposed, then, fetched as it opens
   * (and again once its reply lands), the file as it is now against it
   * applied (a new file all added), with Apply in the header while it can
   * apply and there is a change to show. Why it can't is said instead, and
   * so is a file changed since it was proposed. Applying here is the
   * board's, so the reply's other places show it too; focus on an Apply
   * that goes moves to what is said instead. The comparison is DiffView's
   * chunk, loaded on first open. */
  import { tick, untrack } from "svelte";
  import { api, ApiError, isProjectModeOff, type Proposal, type ProposalRef, type ToolChange } from "./api";
  import { baseName } from "./attachments";
  import Dialog from "./Dialog.svelte";
  import { revealedString } from "./invisible";
  import RevealedText from "./RevealedText.svelte";
  import type { ProposalBoard } from "./proposalBoard.svelte";
  import { changedSinceNote, goneSince, isFinal, proposalReasonText, proposalVerb, unshownText, whyNotText } from "./proposals";

  let {
    conversationId,
    proposal,
    change = null,
    board,
    running = false,
    onclose,
  }: {
    conversationId: string;
    proposal: ProposalRef;
    /* Its row's change, once applied. */
    change?: ToolChange | null;
    board: ProposalBoard;
    /* Its reply is still running. */
    running?: boolean;
    onclose: () => void;
  } = $props();

  type View = { kind: "loading" } | { kind: "failed" } | { kind: "gone" } | { kind: "done"; proposal: Proposal };

  let view = $state<View>({ kind: "loading" });
  let attempt = $state(0);
  let said = $state<HTMLElement | undefined>(undefined);

  const loadDiff = () => import("./DiffView.svelte");

  const proposalId = $derived(proposal.id);

  /* Fetched again when the reply lands (a refetched row alone doesn't);
   * what was shown stays meanwhile. */
  $effect(() => {
    const id = proposalId;
    void attempt;
    void running;
    let stale = false;
    untrack(() => {
      if (view.kind !== "done") view = { kind: "loading" };
      void load(id, () => stale);
    });
    return () => {
      stale = true;
    };
  });

  async function load(id: string, stale: () => boolean): Promise<void> {
    try {
      const found = await api.proposals.get(conversationId, id);
      if (stale()) return;
      board.learn(found);
      view = { kind: "done", proposal: found };
    } catch (cause) {
      if (stale() || isProjectModeOff(cause)) return;
      view = cause instanceof ApiError && cause.status === 404 ? { kind: "gone" } : { kind: "failed" };
    }
  }

  const applied = $derived(board.appliedOf(proposal, change));
  const note = $derived(board.notes[proposal.id] ?? null);
  const busy = $derived(board.isBusy(proposal.id) || board.applyingAll !== null);
  const fetched = $derived(view.kind === "done" ? view.proposal : null);
  const reason = $derived(proposalReasonText(fetched?.reason ?? proposal.reason));
  const shownChange = $derived(fetched?.proposed ?? null);
  /* Why it can't apply, as fetched, unless something since says more; the
   * reply still running is said once, above. */
  const whyNot = $derived.by((): string | null => {
    if (fetched === null || note !== null || applied !== null) return null;
    if (fetched.why_not === "turn_running" && running) return null;
    const why = whyNotText(fetched.why_not, fetched.path);
    if (why !== null || !fetched.can_apply || shownChange !== null) return why;
    return unshownText(fetched.path);
  });
  const canApply = $derived(
    fetched !== null &&
      fetched.can_apply === true &&
      shownChange !== null &&
      applied === null &&
      !(note?.kind === "why_not" && isFinal(note.why)),
  );

  async function apply(event: MouseEvent): Promise<void> {
    if (busy || running || !canApply) return;
    const button = event.currentTarget as HTMLElement;
    const hadFocus = document.activeElement === button;
    const close = button.closest("dialog")?.querySelector<HTMLElement>("button.close") ?? null;
    await board.apply(proposal);
    await tick();
    if (hadFocus && !button.isConnected) (said ?? close)?.focus();
  }
</script>

<Dialog name="proposal" title={`Proposed change to ${revealedString(baseName(proposal.path))}`} {onclose}>
  {#snippet actions()}
    {#if canApply}
      <button
        type="button"
        class="proposal-apply"
        aria-disabled={busy || running ? "true" : undefined}
        onclick={(event) => void apply(event)}>{busy ? "Applying…" : "Apply"}</button
      >
    {/if}
  {/snippet}
  <div class="proposal-body">
    <p class="proposal-what"><bdi>{`${proposalVerb(proposal)} `}<RevealedText text={proposal.path} /></bdi></p>
    {#if reason !== null}
      <p class="proposal-note proposal-reason">{reason}</p>
    {/if}
    {#if applied !== null}
      <p class="proposal-note" role="status" tabindex="-1" bind:this={said}>{`Applied as version ${applied.number}.`}</p>
    {:else if note !== null}
      <p class="proposal-note" role="status" tabindex="-1" bind:this={said}><RevealedText text={note.text} /></p>
    {:else if running && fetched !== null}
      <p class="proposal-note">{whyNotText("turn_running", proposal.path)}</p>
    {/if}
    {#if view.kind === "loading"}
      <p class="proposal-note" role="status">Comparing…</p>
    {:else if view.kind === "failed"}
      <p class="proposal-note error" role="alert">The proposed change couldn't be loaded.</p>
      <button type="button" class="secondary small retry" onclick={() => (attempt += 1)}>Try again</button>
    {:else if view.kind === "gone"}
      <p class="proposal-note">This proposed change is gone: its reply was taken back.</p>
    {:else if applied === null}
      {@const shown = view.proposal}
      {#if whyNot !== null}
        <p class="proposal-note"><RevealedText text={whyNot} /></p>
      {/if}
      {#if shown.proposed !== null && shown.proposed !== undefined}
        {#if shown.changed_since}
          <p class="proposal-note"><RevealedText text={changedSinceNote(shown.path, goneSince(shown))} /></p>
        {/if}
        {@const texts = {
          before: shown.current?.text ?? null,
          after: shown.proposed.text,
          beforeCut: shown.current?.truncated === true,
        }}
        {#await loadDiff()}
          <p class="proposal-note" role="status">Comparing…</p>
        {:then diff}
          <diff.default {texts} />
        {:catch}
          <p class="proposal-note error" role="alert">This part of the app couldn't load. Reload the page.</p>
        {/await}
      {/if}
    {/if}
  </div>
</Dialog>

<style>
  .proposal-body {
    flex: 1;
    min-height: 0;
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }

  .proposal-what {
    margin: 0;
    font-size: 0.85rem;
    overflow-wrap: anywhere;
  }

  .proposal-note {
    margin: 0;
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  .proposal-note.error {
    color: var(--danger);
  }

  .retry {
    align-self: flex-start;
  }

  .proposal-apply {
    background: none;
    color: var(--accent-text);
    border: 1px solid var(--accent);
    border-radius: 0.375rem;
    padding: 0.2rem 0.8rem;
    font: inherit;
    font-size: 0.85rem;
    cursor: pointer;
  }

  .proposal-apply:hover {
    background: var(--bg-hover);
  }

  .proposal-apply[aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }
</style>
