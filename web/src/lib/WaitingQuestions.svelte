<script lang="ts">
  /* The questions this chat has to answer, above the composer: one block
   * per question from another chat waiting here (InboxItem), then a line
   * for each question this chat is answering whose answers from other chats
   * have arrived (AnswersArrived) — or that has nothing left to wait for.
   * One question still waiting on other chats shows nothing here: the line
   * under the reply that asked says so. The list scrolls past a height. The
   * live region voices a Dismiss; when a question that no longer waited
   * goes with the refetch while focus was on it, focus moves to the next
   * question's first choice, or the page places it. `hint` is the page's
   * one sentence that describes the answering buttons. */
  import { tick } from "svelte";
  import type { AnsweringRequest, MailPiece } from "./api";
  import AnswersArrived from "./AnswersArrived.svelte";
  import InboxItem from "./InboxItem.svelte";
  import { answersArrived, nameText, numberedQuestions, partyName } from "./mail";
  import type { NoteTarget } from "./mailNotices";
  import type { MentionChat } from "./mentions";
  import type { Route } from "./router";

  let {
    pieces,
    answering = [],
    chats = null,
    busy = false,
    notingId = null,
    onanswer,
    onsendnow,
    onnote,
    ondismissed,
    onchanged,
    onemptied = undefined,
    onnavigate = undefined,
    hint = null,
  }: {
    /* The questions waiting here, oldest first (dismissed ones marked). */
    pieces: readonly MailPiece[];
    answering?: readonly AnsweringRequest[];
    chats?: readonly MentionChat[] | null;
    busy?: boolean;
    notingId?: string | null;
    onanswer: (piece: MailPiece) => void;
    onsendnow: (entry: AnsweringRequest) => void;
    onnote: (target: NoteTarget) => void;
    ondismissed: (piece: MailPiece) => void;
    onchanged: () => Promise<void> | void;
    onemptied?: (() => void) | undefined;
    onnavigate?: ((route: Route) => void) | undefined;
    /* The id of the sentence the answering buttons are described by. */
    hint?: string | null;
  } = $props();

  let announcement = $state("");
  let root = $state<HTMLElement | undefined>(undefined);

  const numbered = $derived(numberedQuestions(pieces));
  const arrived = $derived(answersArrived(answering));

  function asker(piece: MailPiece): string {
    return nameText(partyName(piece.from, chats));
  }

  /* After a refetch: focus dropped with a removed row goes on, or to the page. */
  async function changed(): Promise<void> {
    const hadFocus = root?.contains(document.activeElement) ?? false;
    await onchanged();
    await tick();
    if (!hadFocus) return;
    const active = document.activeElement;
    if (active !== null && active !== document.body) return;
    const next = root?.querySelector<HTMLButtonElement>(".inbox-answer, .arrived-send");
    if (next !== null && next !== undefined) next.focus();
    else onemptied?.();
  }
</script>

<div class="waiting-questions" bind:this={root}>
  <p class="sr-only" aria-live="polite">{announcement}</p>
  {#if pieces.length > 0 || arrived.length > 0}
    <div class="questions-list">
      {#if pieces.length > 0}
        <ul aria-label="Questions waiting for an answer here">
          {#each pieces as piece (piece.id)}
            <li>
              <InboxItem
                {piece}
                {chats}
                numbered={numbered.has(piece.id)}
                {busy}
                noting={notingId === piece.id}
                {onanswer}
                onnote={(target) => onnote({ id: target.id, asker: asker(target), answers: true })}
                {ondismissed}
                onchanged={changed}
                onannounce={(text) => (announcement = text)}
                {onnavigate}
                {hint}
              />
            </li>
          {/each}
        </ul>
      {/if}
      {#each arrived as entry (entry.request.id)}
        <AnswersArrived
          {entry}
          {chats}
          {busy}
          {onsendnow}
          onnote={(target, answers) => onnote({ id: target.request.id, asker: asker(target.request), answers })}
          {onnavigate}
          {hint}
        />
      {/each}
    </div>
  {/if}
</div>

<style>
  /* Positioned: it scrolls, and the containing block keeps any hidden text in. */
  .questions-list {
    position: relative;
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
    overflow-y: auto;
    margin-bottom: 0.6rem;
  }

  .questions-list ul {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
    margin: 0;
    padding: 0;
    list-style: none;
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
