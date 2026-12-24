<script lang="ts">
  /* A message from another chat that a turn carried, drawn in its user
   * bubble before the user's own text, as the model saw them: a label
   * ("Note from Planner", the sender a link to that chat) and the body.
   * The body is another model's text, shown as plain text — never Markdown
   * or HTML, and never the fence the model saw. A body the detail clipped
   * shows its first part, with Show all fetching it whole; the button goes
   * with the clip, so focus it held moves to the body. The app's notice
   * names the chat it is about and says what happened, over its text if it
   * has any. */
  import { tick } from "svelte";
  import { api, type MailPiece } from "./api";
  import { formatK } from "./contextMeter";
  import { labelParts, mailClipped, nameText, noticeSentence, partyName } from "./mail";
  import type { MentionChat } from "./mentions";
  import { build, plainLeftClick, type Route } from "./router";

  let {
    piece,
    chats = null,
    onnavigate = undefined,
    numbered = false,
  }: {
    piece: MailPiece;
    /* The project's chats, to tell apart two of one title; null when unknown. */
    chats?: readonly MentionChat[] | null;
    onnavigate?: ((route: Route) => void) | undefined;
    /* A question's label carries its number (two from one chat wait). */
    numbered?: boolean;
  } = $props();

  let whole = $state<string | null>(null);
  let loading = $state(false);
  let failed = $state(false);
  let body = $state<HTMLElement | undefined>(undefined);
  let more = $state<HTMLButtonElement | undefined>(undefined);

  const label = $derived(labelParts(piece, numbered));
  const sender = $derived(partyName(label.party, chats));
  const sentence = $derived(piece.kind === "notice" ? noticeSentence(piece, chats) : null);
  const shown = $derived(whole ?? piece.text);
  const route = $derived<Route | null>(sender.id === null ? null : { kind: "chat", id: sender.id });
  const clipped = $derived(whole === null && mailClipped(piece));
  const labelId = $derived(`mail-${piece.id}`);

  async function showAll(): Promise<void> {
    if (loading) return;
    loading = true;
    failed = false;
    try {
      const text = (await api.mail.get(piece.id)).text;
      const focused = more !== undefined && document.activeElement === more;
      whole = text;
      if (focused) {
        await tick();
        body?.focus();
      }
    } catch {
      failed = true;
    } finally {
      loading = false;
    }
  }

  function follow(event: MouseEvent, to: Route): void {
    if (onnavigate === undefined || !plainLeftClick(event)) return;
    event.preventDefault();
    onnavigate(to);
  }
</script>

<div class="mail-block" role="group" aria-labelledby={labelId}>
  <p class="mail-label" id={labelId}>
    {label.before}{#if label.party !== null}{#if route !== null}<a
          class="mail-from"
          href={build(route)}
          onclick={(event) => follow(event, route)}><bdi>{nameText(sender)}</bdi></a
        >{:else}<bdi>{nameText(sender)}</bdi>{sender.deleted ? " (deleted)" : ""}{/if}{label.after}{/if}
  </p>
  {#if sentence !== null}
    <p class="mail-note">{sentence}</p>
  {/if}
  {#if shown !== "" || (sentence === null && piece.reason !== "reminder")}
    <div class="mail-body" tabindex="-1" bind:this={body}>{shown}</div>
  {/if}
  {#if clipped}
    <p class="mail-more">
      {`Shown in part: about ${formatK(piece.text_chars)} characters in all. `}<button
        type="button"
        class="mail-link"
        bind:this={more}
        aria-disabled={loading ? "true" : undefined}
        onclick={() => void showAll()}>Show all</button
      >
    </p>
  {/if}
  {#if loading}
    <p class="mail-more">Loading the whole message…</p>
  {:else if failed}
    <p class="mail-more">Couldn't load the whole message.</p>
  {/if}
</div>

<style>
  .mail-block {
    display: flex;
    flex-direction: column;
    gap: 0.25rem;
    min-width: 0;
    padding: 0.45rem 0.6rem;
    background: var(--bg-elev);
    color: var(--fg);
    border: 1px solid var(--border);
    border-left-width: 0.2rem;
    border-radius: 8px;
  }

  .mail-label {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
    overflow-wrap: anywhere;
  }

  .mail-from,
  .mail-link {
    color: var(--accent-text);
    text-decoration: underline;
  }

  .mail-link {
    background: none;
    border: 0;
    padding: 0;
    font: inherit;
    cursor: pointer;
  }

  .mail-link[aria-disabled="true"] {
    cursor: default;
  }

  .mail-body {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }

  .mail-more {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .mail-note {
    margin: 0;
    overflow-wrap: anywhere;
  }
</style>
