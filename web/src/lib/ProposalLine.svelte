<script lang="ts">
  /* One proposed file change: what it would do and where ("Edit
   * notes/plan.md"), then Show change (its difference, in a dialog) and
   * Apply; once applied, "Applied · v4" with Open; when it can't be, why,
   * and what to do, with no Apply. Drawn on its chip and in the callout at
   * the top of its reply, sharing the chat's board. Apply is aria-disabled
   * and does nothing while anything of the reply is being applied or the
   * reply still runs. What this line's own Apply did is voiced here, and
   * focus moves to what replaces a control that went. Plain text: a path
   * is never markup, and a hidden character in it shows as a marker. */
  import { tick } from "svelte";
  import type { ProposalRef, ToolChange } from "./api";
  import type { ProposalBoard } from "./proposalBoard.svelte";
  import ProposalDialog from "./ProposalDialog.svelte";
  import { COPIED_TEXT, isFinal, proposalVerb, whyNotText } from "./proposals";
  import { build, plainLeftClick, type Route } from "./router";
  import RevealedText from "./RevealedText.svelte";
  import { slashParts } from "./turns";

  let {
    conversationId,
    projectId,
    proposal,
    change = null,
    board,
    running = false,
    onnavigate = undefined,
  }: {
    conversationId: string;
    projectId: string;
    proposal: ProposalRef;
    /* Its row's change: the version applying it made. */
    change?: ToolChange | null;
    board: ProposalBoard;
    /* Its reply is still running: Apply waits. */
    running?: boolean;
    onnavigate?: ((route: Route) => void) | undefined;
  } = $props();

  let root = $state<HTMLElement | undefined>(undefined);
  let showing = $state(false);
  let announcement = $state("");

  const applied = $derived(board.appliedOf(proposal, change));
  const note = $derived(board.notes[proposal.id] ?? null);
  const final = $derived(note?.kind === "why_not" && isFinal(note.why));
  const busy = $derived(board.isBusy(proposal.id));
  const blocked = $derived(busy || board.applyingAll !== null || running);
  const what = $derived(`${proposalVerb(proposal)} ${proposal.path}`);
  const fileRoute = $derived<Route | null>(
    applied !== null && applied.file_id !== null ? { kind: "project", id: projectId, file: applied.file_id } : null,
  );
  /* Said under it: why it can't apply, the reply still running, or a refusal. */
  const said = $derived(
    applied !== null
      ? null
      : proposal.copied === true
        ? COPIED_TEXT
        : (note?.text ?? (running ? whyNotText("turn_running", proposal.path) : null)),
  );

  function focusFirst(): void {
    root?.querySelector<HTMLElement>("a, button")?.focus();
  }

  async function apply(): Promise<void> {
    if (blocked || final) return;
    const hadFocus = root?.contains(document.activeElement) ?? false;
    const outcome = await board.apply(proposal);
    if (outcome === "applied") {
      const now = board.appliedOf(proposal, change);
      announcement = now === null ? "Applied." : `Applied ${proposal.path} as version ${now.number}.`;
    } else if (outcome === "refused") {
      announcement = board.notes[proposal.id]?.text ?? "";
    } else {
      return;
    }
    await tick();
    if (hadFocus && !(root?.contains(document.activeElement) ?? false)) focusFirst();
  }

  async function closed(): Promise<void> {
    showing = false;
    await tick();
    const active = document.activeElement;
    if (active === null || active === document.body) focusFirst();
  }

  function follow(event: MouseEvent, route: Route): void {
    if (onnavigate === undefined || !plainLeftClick(event)) return;
    event.preventDefault();
    onnavigate(route);
  }
</script>

<div class="proposal-line" bind:this={root}>
  <bdi class="proposal-what"
    >{#each slashParts(what) as part, index (index)}{#if index > 0}<wbr />{/if}<RevealedText text={part} />{/each}</bdi
  >{#if applied !== null}{" · "}<span class="proposal-applied"
      >{"Applied · "}<span aria-hidden="true">v{applied.number}</span><span class="sr-only">{`version ${applied.number}`}</span
      ></span
    >{#if fileRoute !== null}{@const route = fileRoute}{" · "}<a
        class="line-link"
        href={build(route)}
        onclick={(event) => follow(event, route)}>Open<span class="sr-only">{` ${proposal.path}`}</span></a
      >{/if}{:else}{" · "}<button type="button" class="line-link" onclick={() => (showing = true)}
      >Show change<span class="sr-only">{` to ${proposal.path}`}</span></button
    >{#if !final && proposal.copied !== true}{" · "}<button
        type="button"
        class="proposal-apply"
        aria-disabled={blocked ? "true" : undefined}
        onclick={() => void apply()}
        >{busy ? "Applying…" : "Apply"}<span class="sr-only">{` the change to ${proposal.path}`}</span></button
      >{/if}{/if}
  {#if said !== null}
    <p class="proposal-said" class:error={note?.kind === "error"}><RevealedText text={said} /></p>
  {/if}
  <span class="sr-only" aria-live="polite">{announcement}</span>
</div>
{#if showing}
  <ProposalDialog {conversationId} {proposal} {change} {board} {running} onclose={() => void closed()} />
{/if}

<style>
  /* Positioned: the hidden words stay inside it. */
  .proposal-line {
    position: relative;
    overflow-wrap: anywhere;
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

  .proposal-apply {
    background: none;
    color: var(--accent-text);
    border: 1px solid var(--accent);
    border-radius: 0.375rem;
    padding: 0 0.5rem;
    font: inherit;
    cursor: pointer;
  }

  .proposal-apply:hover {
    background: var(--bg-hover);
  }

  .proposal-apply[aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }

  .proposal-applied {
    font-variant-numeric: tabular-nums;
  }

  .proposal-said {
    margin: 0.1rem 0 0;
    color: var(--fg-dim);
  }

  .proposal-said.error {
    color: var(--danger);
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
