<script lang="ts">
  /* What came back for a question this chat is answering, having asked
   * other chats first: one line saying so and whether the reply sent with
   * it goes back as the answer ("The answers this chat asked for have
   * arrived. The reply you send with them goes to Scribe as its answer"),
   * with Send now (a reply with nothing typed), Answer with a note… (the
   * chat's own next message, whose strip the page shows) and a Show
   * disclosure listing what arrived as the transcript will draw it. These
   * go only with a message sent for this question, so nothing else carries
   * them. Buttons are aria-disabled and do nothing while `busy`. `hint`:
   * the page's sentence that describes them (replies once they go propose
   * file changes). */
  import type { AnsweringRequest } from "./api";
  import Icon from "./Icon.svelte";
  import MailBlock from "./MailBlock.svelte";
  import { nameText, partyName } from "./mail";
  import { arrivedLine } from "./mailNotices";
  import type { MentionChat } from "./mentions";
  import type { Route } from "./router";

  let {
    entry,
    chats = null,
    busy = false,
    onsendnow,
    onnote,
    onnavigate = undefined,
    hint = null,
  }: {
    entry: AnsweringRequest;
    chats?: readonly MentionChat[] | null;
    busy?: boolean;
    onsendnow: (entry: AnsweringRequest) => void;
    onnote: (entry: AnsweringRequest, answers: boolean) => void;
    onnavigate?: ((route: Route) => void) | undefined;
    /* The id of the sentence the answering buttons are described by. */
    hint?: string | null;
  } = $props();

  const listId = `arrived-${++arrivedCount}`;
  let open = $state(false);

  const line = $derived(arrivedLine(entry, chats));
  const asker = $derived(nameText(partyName(entry.request.from, chats)));
  const arrived = $derived(entry.closing ?? []);

  function sendNow(): void {
    if (busy) return;
    onsendnow(entry);
  }

  function note(): void {
    if (busy) return;
    onnote(entry, line.answers);
  }
</script>

<script module lang="ts">
  let arrivedCount = 0;
</script>

<div class="arrived" data-mail-id={entry.request.id}>
  <p class="arrived-line">
    <Icon name="mail" />
    <span>{line.text}</span>
  </p>
  <div class="arrived-actions">
    <button
      type="button"
      class="arrived-send"
      aria-label={`Send now, for the question from ${asker}`}
      aria-describedby={hint ?? undefined}
      aria-disabled={busy ? "true" : undefined}
      onclick={sendNow}>Send now</button
    >
    <button
      type="button"
      class="arrived-note"
      aria-label={`${line.answers ? "Answer" : "Send"} with a note: the question from ${asker}`}
      aria-describedby={hint ?? undefined}
      aria-disabled={busy ? "true" : undefined}
      onclick={note}>{line.answers ? "Answer with a note…" : "Send with a note…"}</button
    >
    {#if arrived.length > 0}
      <button
        type="button"
        class="arrived-toggle"
        aria-expanded={open}
        aria-controls={listId}
        aria-label={`${open ? "Hide" : "Show"} what arrived for the question from ${asker}`}
        onclick={() => (open = !open)}>{open ? "Hide" : "Show"}</button
      >
    {/if}
  </div>
  {#if arrived.length > 0}
    <div class="arrived-list" id={listId} hidden={!open}>
      <ul aria-label={`What arrived for the question from ${asker}`}>
        {#each arrived as piece (piece.id)}
          <li><MailBlock {piece} {chats} {onnavigate} /></li>
        {/each}
      </ul>
    </div>
  {/if}
</div>

<style>
  .arrived {
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    min-width: 0;
    padding: 0.5rem 0.6rem;
    border: 1px solid var(--accent);
    border-radius: 8px;
    background: var(--bg);
  }

  .arrived-line {
    display: flex;
    align-items: flex-start;
    gap: 0.4rem;
    margin: 0;
    overflow-wrap: anywhere;
  }

  .arrived-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
  }

  .arrived-actions button {
    background: none;
    color: var(--fg);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 0.2rem 0.6rem;
    font: inherit;
    font-size: 0.85rem;
    cursor: pointer;
  }

  .arrived-actions button:hover {
    background: var(--bg-hover);
  }

  .arrived-actions .arrived-send {
    border-color: var(--accent);
    color: var(--accent-text);
  }

  .arrived-actions .arrived-toggle {
    border: 0;
    color: var(--accent-text);
    text-decoration: underline;
    padding: 0.2rem 0;
  }

  .arrived-actions .arrived-toggle:hover {
    background: none;
  }

  .arrived-actions button[aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }

  .arrived-list ul {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
    margin: 0;
    padding: 0 0 0 0.6rem;
    list-style: none;
    border-left: 2px solid var(--border);
  }
</style>
