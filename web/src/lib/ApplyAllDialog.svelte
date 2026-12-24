<script lang="ts">
  /* What Apply all would apply, before it does, in the shared Dialog shell
   * (mounted to open, unmounted on `onclose`): why the reply proposed them,
   * then each of the reply's open proposals, fetched as it opens, with its
   * path and its size in lines against the file as it is now, or why it
   * can't be applied. The button applies the ones that can, in this order
   * (`onapply`); one that can't, couldn't be loaded or can't be shown is
   * left out. The sizes are counted by the diff's chunk, loaded here. */
  import { untrack } from "svelte";
  import { api, ApiError, isProjectModeOff, type Message, type Proposal, type ProposalRef } from "./api";
  import Dialog from "./Dialog.svelte";
  import RevealedText from "./RevealedText.svelte";
  import type { ProposalBoard } from "./proposalBoard.svelte";
  import {
    applyChosenLabel,
    goneSince,
    proposalReasonText,
    proposalVerb,
    statText,
    unshownText,
    whyNotText,
    type ProposalStat,
  } from "./proposals";

  let {
    conversationId,
    items,
    board,
    onapply,
    onclose,
  }: {
    conversationId: string;
    items: ReadonlyArray<{ row: Message; proposal: ProposalRef }>;
    board: ProposalBoard;
    onapply: (refs: ProposalRef[]) => void;
    onclose: () => void;
  } = $props();

  type Entry =
    | { kind: "loading" }
    | { kind: "failed" }
    | { kind: "gone" }
    | { kind: "done"; proposal: Proposal; stat: ProposalStat | null };

  /* Fixed as it opens: a refetch behind it changes nothing listed. */
  const listed = untrack(() => items.map((item) => item.proposal));
  let entries = $state<Record<string, Entry>>(Object.fromEntries(listed.map((ref) => [ref.id, { kind: "loading" }])));

  $effect(() => {
    let stale = false;
    for (const ref of listed) void load(ref, () => stale);
    return () => {
      stale = true;
    };
  });

  /* Whether a fetched proposal is applied by the button: it can apply and
   * there is a change to see. */
  function applicable(proposal: Proposal): boolean {
    return proposal.can_apply === true && proposal.applied == null && proposal.proposed != null;
  }

  async function load(ref: ProposalRef, stale: () => boolean): Promise<void> {
    let found: Proposal;
    try {
      found = await api.proposals.get(conversationId, ref.id);
    } catch (cause) {
      if (stale() || isProjectModeOff(cause)) return;
      entries[ref.id] = cause instanceof ApiError && cause.status === 404 ? { kind: "gone" } : { kind: "failed" };
      return;
    }
    if (stale()) return;
    board.learn(found);
    let stat: ProposalStat | null = null;
    if (applicable(found) && found.proposed != null) {
      if (found.current?.truncated === true) {
        stat = { kind: "too_large" };
      } else {
        try {
          stat = (await import("./diff")).diffStat(found.current?.text ?? null, found.proposed.text);
        } catch {
          stat = null;
        }
      }
    }
    if (stale()) return;
    entries[ref.id] = { kind: "done", proposal: found, stat };
  }

  const settled = $derived(listed.every((ref) => entries[ref.id]?.kind !== "loading"));
  const chosen = $derived(
    listed.filter((ref) => {
      const entry = entries[ref.id];
      return entry?.kind === "done" && applicable(entry.proposal) && entry.stat !== null;
    }),
  );
  const reasons = $derived([
    ...new Set(
      listed
        .map((ref) => {
          const entry = entries[ref.id];
          return proposalReasonText(entry?.kind === "done" ? (entry.proposal.reason ?? ref.reason) : ref.reason);
        })
        .filter((text): text is string => text !== null),
    ),
  ]);
  const blocked = $derived(board.applyingAll !== null || listed.some((ref) => board.isBusy(ref.id)));

  /* Said after a listed change's path, when it isn't applied. */
  function leftOut(ref: ProposalRef, entry: Entry): string | null {
    if (entry.kind === "loading") return "Comparing…";
    if (entry.kind === "failed") return "It couldn't be loaded, so it isn't applied.";
    if (entry.kind === "gone") return "This proposed change is gone: its reply was taken back.";
    const found = entry.proposal;
    if (found.applied != null) return `Applied already, as version ${found.applied.number}.`;
    const why = whyNotText(found.why_not, found.path);
    if (why !== null) return why;
    if (!found.can_apply) return whyNotText("unknown", found.path);
    if (found.proposed == null) return unshownText(found.path);
    if (entry.stat === null) return "Its size couldn't be counted, so it isn't applied. Reload the page.";
    return null;
  }

  function apply(): void {
    if (!settled || blocked || chosen.length === 0) return;
    onapply(chosen);
  }
</script>

<Dialog name="apply-all" title="Apply all proposed changes" {onclose}>
  {#snippet actions()}
    {#if settled && chosen.length > 0}
      <button
        type="button"
        class="proposal-apply"
        aria-disabled={blocked ? "true" : undefined}
        onclick={apply}>{applyChosenLabel(chosen.length)}</button
      >
    {/if}
  {/snippet}
  <div class="apply-all-body">
    {#each reasons as reason (reason)}
      <p class="proposal-note">{reason}</p>
    {/each}
    <ul class="apply-all-list">
      {#each listed as ref (ref.id)}
        {@const entry = entries[ref.id] ?? { kind: "loading" }}
        {@const found = entry.kind === "done" ? entry.proposal : null}
        {@const why = leftOut(ref, entry)}
        <li>
          <bdi class="apply-all-what">{`${proposalVerb(found ?? ref)} `}<RevealedText text={ref.path} /></bdi
          >{#if why === null && entry.kind === "done" && entry.stat !== null}{@const stat = statText(entry.stat)}{" · "}<span
              class="apply-all-stat"
              ><span aria-hidden="true">{stat.shown}</span><span class="sr-only">{stat.said}</span></span
            >{#if found?.changed_since}{goneSince(found)
              ? " · moved or deleted since it was proposed"
              : " · changed since it was proposed"}{/if}{/if}
          {#if why !== null}
            <p class="proposal-note"><RevealedText text={why} /></p>
          {/if}
        </li>
      {/each}
    </ul>
    {#if settled && chosen.length === 0}
      <p class="proposal-note" role="status">None of these can be applied now.</p>
    {:else if settled && chosen.length > 1}
      <p class="proposal-note">They are applied in this order, stopping at the first that can't be.</p>
    {/if}
  </div>
</Dialog>

<style>
  .apply-all-body {
    flex: 1;
    min-height: 0;
    overflow: auto;
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
    /* Contains the hidden words. */
    position: relative;
  }

  .apply-all-list {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    font-size: 0.85rem;
    overflow-wrap: anywhere;
  }

  .apply-all-stat {
    font-variant-numeric: tabular-nums;
  }

  .proposal-note {
    margin: 0;
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  .apply-all-list .proposal-note {
    margin-top: 0.1rem;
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

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }
</style>
