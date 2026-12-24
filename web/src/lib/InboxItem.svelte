<script lang="ts">
  /* One question from another chat waiting here for the user: the
   * question as the transcript would draw it ("Question from Planner", the
   * asker a link, the body as plain text with Show all), a tag when it waits
   * again or can no longer be answered, and three choices. Answer sends a
   * reply with nothing typed, which goes back as the answer; Answer with a
   * note… makes the chat's own next message the answer (the page shows its
   * strip over the composer, never a second composer); Dismiss, after a
   * native confirm naming the asker (and the question's number where two
   * from that chat wait), closes it unanswered and the asker is told. A dismissed question stays, marked, with nothing to choose.
   * Buttons in use are aria-disabled and do nothing: the answering two
   * while `busy` (a reply runs, or the model is down), all three while a
   * Dismiss is out. A question that no longer waited (409) sends the page
   * to refetch. `hint`: the page's sentence that describes Answer and
   * Answer with a note (replies once it goes propose file changes). */
  import { tick } from "svelte";
  import { api, ApiError, isProjectModeOff, type MailPiece } from "./api";
  import MailBlock from "./MailBlock.svelte";
  import { answerable, nameText, partyName, possessive, questionTag } from "./mail";
  import { dismissQuestion } from "./mailNotices";
  import type { MentionChat } from "./mentions";
  import type { Route } from "./router";

  let {
    piece,
    chats = null,
    numbered = false,
    busy = false,
    noting = false,
    onanswer,
    onnote,
    ondismissed,
    onchanged,
    onannounce,
    onnavigate = undefined,
    hint = null,
  }: {
    piece: MailPiece;
    chats?: readonly MentionChat[] | null;
    /* Two questions from this chat wait: the label carries the number. */
    numbered?: boolean;
    busy?: boolean;
    /* The composer's next message answers this one (its strip is up). */
    noting?: boolean;
    onanswer: (piece: MailPiece) => void;
    onnote: (piece: MailPiece) => void;
    /* The server dismissed it: the page keeps it, marked. */
    ondismissed: (piece: MailPiece) => void;
    /* It no longer waited: the page refetches, resolving once it has. */
    onchanged: () => Promise<void> | void;
    /* A sentence for the page's live region. */
    onannounce: (text: string) => void;
    onnavigate?: ((route: Route) => void) | undefined;
    /* The id of the sentence the answering buttons are described by. */
    hint?: string | null;
  } = $props();

  let dismissing = $state(false);
  let error = $state<string | null>(null);
  let tagLine = $state<HTMLElement | undefined>(undefined);

  const asker = $derived(nameText(partyName(piece.from, chats)));
  /* What the buttons' names add to what they show. */
  const what = $derived(numbered ? `question ${piece.number} from ${asker}` : `the question from ${asker}`);
  const open = $derived(answerable(piece));
  const tag = $derived(questionTag(piece, chats));
  const answering = $derived(busy || dismissing);

  function answer(): void {
    if (answering || !open) return;
    onanswer(piece);
  }

  function note(): void {
    if (answering || !open) return;
    onnote(piece);
  }

  async function dismiss(): Promise<void> {
    if (dismissing || !open) return;
    if (!confirm(dismissQuestion(asker, { number: numbered ? piece.number : null }))) return;
    dismissing = true;
    error = null;
    try {
      const result = await api.mail.dismiss(piece.id);
      ondismissed({ ...piece, ...result, state: "dismissed" });
      onannounce(`${possessive(asker)} question was dismissed; ${asker} will be told.`);
      await tick();
      tagLine?.focus();
    } catch (cause) {
      if (isProjectModeOff(cause)) return;
      if (cause instanceof ApiError && (cause.status === 409 || cause.status === 404)) {
        onannounce(`${possessive(asker)} question was no longer waiting.`);
        await onchanged();
      } else {
        error = `Couldn't dismiss ${possessive(asker)} question; try again.`;
      }
    } finally {
      dismissing = false;
    }
  }
</script>

<div class="inbox-item" class:closed={!open} class:noting data-mail-id={piece.id}>
  <MailBlock {piece} {chats} {numbered} {onnavigate} />
  {#if tag !== null}
    <p class="inbox-tag" tabindex="-1" bind:this={tagLine}>{tag}</p>
  {/if}
  {#if error !== null}
    <p class="inbox-error" role="alert">{error}</p>
  {/if}
  {#if open}
    <div class="inbox-actions">
      <button
        type="button"
        class="inbox-answer"
        aria-label={`Answer ${what}`}
        aria-describedby={hint ?? undefined}
        aria-disabled={answering ? "true" : undefined}
        onclick={answer}>Answer</button
      >
      <button
        type="button"
        class="inbox-note"
        aria-label={`Answer with a note: ${what}`}
        aria-describedby={hint ?? undefined}
        aria-disabled={answering ? "true" : undefined}
        onclick={note}>Answer with a note…</button
      >
      <button
        type="button"
        class="inbox-dismiss"
        aria-label={`Dismiss ${what}`}
        aria-disabled={dismissing ? "true" : undefined}
        onclick={() => void dismiss()}>Dismiss</button
      >
    </div>
  {/if}
</div>

<style>
  .inbox-item {
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    min-width: 0;
    padding: 0.5rem 0.6rem;
    border: 1px solid var(--accent);
    border-radius: 8px;
    background: var(--bg);
  }

  .inbox-item.closed {
    border-color: var(--border);
  }

  .inbox-tag {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
    overflow-wrap: anywhere;
  }

  /* A programmatic focus target only. */
  .inbox-tag:focus {
    outline: none;
  }

  .inbox-error {
    margin: 0;
    font-size: 0.85rem;
    color: var(--danger);
  }

  .inbox-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
  }

  .inbox-actions button {
    background: none;
    color: var(--fg);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 0.2rem 0.6rem;
    font: inherit;
    font-size: 0.85rem;
    cursor: pointer;
  }

  .inbox-actions button:hover {
    background: var(--bg-hover);
  }

  .inbox-actions .inbox-answer {
    border-color: var(--accent);
    color: var(--accent-text);
  }

  .inbox-item.noting {
    border-width: 2px;
  }

  .inbox-actions button[aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }
</style>
