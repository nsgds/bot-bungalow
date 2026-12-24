<script lang="ts">
  /* The file changes a reply proposed instead of making them, as a
   * highlighted callout at the top of the reply: a line per proposal (at
   * most three, then "and N more", which opens the fold where every call
   * is), and with two or more still open, Apply all, worded with the
   * count. Apply all first lists them, each with its size or why it can't
   * be applied, and applies the ones the person then applies; its report
   * says how far it got, where it stopped and why. Apply all is
   * aria-disabled and does nothing while anything of the reply is being
   * applied or the reply still runs. A labelled group, not a landmark: a
   * long chat has one per reply. */
  import { tick } from "svelte";
  import type { Message, ProposalRef } from "./api";
  import ApplyAllDialog from "./ApplyAllDialog.svelte";
  import Icon from "./Icon.svelte";
  import type { ProposalBoard } from "./proposalBoard.svelte";
  import ProposalLine from "./ProposalLine.svelte";
  import RevealedText from "./RevealedText.svelte";
  import { applyAllLabel, proposedTitle } from "./proposals";
  import type { Route } from "./router";

  let {
    conversationId,
    projectId,
    turnId,
    items,
    board,
    running = false,
    onmore = () => {},
    onnavigate = undefined,
  }: {
    conversationId: string;
    projectId: string;
    /* The reply's turn, which Apply all names. */
    turnId: string;
    items: ReadonlyArray<{ row: Message; proposal: ProposalRef }>;
    board: ProposalBoard;
    running?: boolean;
    /* "and N more": opens the reply's fold. */
    onmore?: () => void;
    onnavigate?: ((route: Route) => void) | undefined;
  } = $props();

  const SHOWN = 3;
  const titleId = `proposed-changes-${++calloutCount}`;

  let root = $state<HTMLElement | undefined>(undefined);
  let report = $state<HTMLElement | undefined>(undefined);
  let button = $state<HTMLElement | undefined>(undefined);
  /* The open proposals Apply all's list shows, while it is open. */
  let listing = $state<Array<{ row: Message; proposal: ProposalRef }> | null>(null);

  const shown = $derived(items.slice(0, SHOWN));
  const more = $derived(items.length - shown.length);
  const open = $derived(
    items.filter((item) => item.proposal.copied !== true && !board.closed(item.proposal, item.row.change ?? null)),
  );
  const blocked = $derived(
    running || board.applyingAll !== null || items.some((item) => board.isBusy(item.proposal.id)),
  );
  const applied = $derived(items.filter((item) => board.appliedOf(item.proposal, item.row.change ?? null) !== null).length);
  const title = $derived(proposedTitle(items.length, applied, open.length));

  function list(): void {
    if (blocked || open.length < 2) return;
    listing = open.slice();
  }

  async function closed(): Promise<void> {
    listing = null;
    await tick();
    const active = document.activeElement;
    if (active === null || active === document.body) button?.focus();
  }

  async function applyChosen(refs: ProposalRef[]): Promise<void> {
    listing = null;
    await tick();
    button?.focus();
    await board.applyAll(turnId, refs);
    await tick();
    if (!(root?.contains(document.activeElement) ?? false)) report?.focus();
  }
</script>

<script module lang="ts">
  let calloutCount = 0;
</script>

<div class="proposed-changes" role="group" aria-labelledby={titleId} bind:this={root}>
  <div class="callout-head">
    <p class="callout-title" id={titleId}><Icon name="pencil" /><span>{title}</span></p>
    {#if open.length >= 2}
      <button
        type="button"
        class="apply-all"
        aria-disabled={blocked ? "true" : undefined}
        bind:this={button}
        onclick={list}>{board.applyingAll === turnId ? "Applying…" : applyAllLabel(open.length)}</button
      >
    {/if}
  </div>
  <ul class="proposal-list">
    {#each shown as item (item.proposal.id)}
      <li>
        <ProposalLine
          {conversationId}
          {projectId}
          proposal={item.proposal}
          change={item.row.change ?? null}
          {board}
          {running}
          {onnavigate}
        />
      </li>
    {/each}
    {#if more > 0}
      <li><button type="button" class="line-link" onclick={onmore}>and {more} more</button></li>
    {/if}
  </ul>
  <p class="apply-report" role="status" tabindex="-1" bind:this={report}><RevealedText text={board.reports[turnId] ?? ""} /></p>
</div>
{#if listing !== null}
  <ApplyAllDialog
    {conversationId}
    items={listing}
    {board}
    onapply={(refs) => void applyChosen(refs)}
    onclose={() => void closed()}
  />
{/if}

<style>
  .proposed-changes {
    margin: 0;
    padding: 0.5rem 0.7rem;
    border: 1px solid var(--accent);
    border-left-width: 0.25rem;
    border-radius: 0.5rem;
    background: var(--accent-tint);
    color: var(--fg);
    font-size: 0.85rem;
  }

  .callout-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.3rem 0.8rem;
  }

  .callout-title {
    display: flex;
    align-items: center;
    gap: 0.4rem;
    margin: 0;
    font-weight: 600;
  }

  .callout-title :global(.icon) {
    flex-shrink: 0;
  }

  .apply-all {
    background: none;
    color: var(--accent-text);
    border: 1px solid var(--accent);
    border-radius: 0.375rem;
    padding: 0.1rem 0.6rem;
    font: inherit;
    cursor: pointer;
  }

  .apply-all:hover {
    background: var(--bg-hover);
  }

  .apply-all[aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }

  .proposal-list {
    list-style: none;
    margin: 0.35rem 0 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.25rem;
  }

  .line-link {
    background: none;
    border: 0;
    padding: 0;
    color: var(--accent-text);
    font: inherit;
    text-decoration: underline;
    cursor: pointer;
  }

  .apply-report {
    margin: 0.35rem 0 0;
  }

  .apply-report:empty {
    margin: 0;
  }
</style>
