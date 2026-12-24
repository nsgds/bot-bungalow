<script lang="ts">
  /* What waits for the user across the project's chats, on its page's
   * Chats tab: the questions waiting to be answered (who asked whom, the
   * first words, how long, a tag when one waits again; Open and answer,
   * which opens the chat and answers there, and Dismiss after a native
   * confirm naming the asker and the chat it waits in), the answers
   * waiting to go with a chat's next message (Open), and the questions
   * chats are answering that wait on other chats, or whose answers have
   * arrived (Open where the next click is). Read-only otherwise; the names open their chats. Nothing shows
   * while nothing waits. A dismissed question stays, marked, until the
   * list is read again; its tag takes focus. Buttons in use are
   * aria-disabled and do nothing. */
  import { onMount, tick } from "svelte";
  import { api, ApiError, isProjectModeOff, type MailParty, type MailPiece } from "./api";
  import { answerable, nameText, partyName, possessive, questionTag } from "./mail";
  import { dismissQuestion, firstLine } from "./mailNotices";
  import type { MentionChat } from "./mentions";
  import {
    answerSentence,
    answeringOpens,
    answeringSentence,
    answerWhere,
    numberedPairs,
    waitingCount,
    waitingView,
    type ProjectWaitingView,
  } from "./projectMail";
  import { build, plainLeftClick } from "./router";
  import { relativeTime } from "./time";

  let {
    projectId,
    chats = null,
    navigate,
    onanswer = () => {},
    onchanged = () => {},
    oncount = () => {},
  }: {
    projectId: string;
    /* The project's chats, to tell apart two of one title; null when unknown. */
    chats?: readonly MentionChat[] | null;
    navigate: (path: string, mode?: "push" | "replace") => void;
    /* Open and answer: the shell opens the chat and answers the question there. */
    onanswer?: (chatId: string, mailId: string) => void;
    /* A question was dismissed here: the chats' waiting counts moved. */
    onchanged?: () => void;
    /* The clicks waiting, for the tab's label. */
    oncount?: (count: number) => void;
  } = $props();

  let view = $state<ProjectWaitingView | null>(null);
  let failed = $state(false);
  let announcement = $state("");
  let dismissing = $state<Record<string, true>>({});
  let errors = $state<Record<string, string>>({});
  let tags = $state<Record<string, HTMLElement | undefined>>({});
  let loading = false;
  let destroyed = false;

  onMount(() => {
    void load();
    return () => {
      destroyed = true;
    };
  });

  const numbered = $derived(numberedPairs(view?.questions ?? []));
  const count = $derived(view === null ? 0 : waitingCount(view));
  const shown = $derived(
    view !== null && view.questions.length + view.answers.length + view.answering.length > 0,
  );

  $effect(() => {
    oncount(count);
  });

  /* Asked again by the page (its Chats tab opening); a list already shown
   * stays until the answer lands. */
  let inflight: Promise<void> | null = null;
  /* A load already running answers with that one. */
  export function load(): Promise<void> {
    inflight ??= fetchWaiting().finally(() => (inflight = null));
    return inflight;
  }

  async function fetchWaiting(): Promise<void> {
    loading = true;
    try {
      const found = await api.projects.waiting(projectId);
      if (destroyed) return;
      view = waitingView(found);
      failed = false;
      errors = {};
    } catch (cause) {
      if (destroyed || isProjectModeOff(cause)) return;
      failed = true;
    } finally {
      loading = false;
    }
  }

  function chatPath(party: MailParty | null): string | null {
    return party?.id ? build({ kind: "chat", id: party.id }) : null;
  }

  function go(event: MouseEvent, path: string): void {
    if (!plainLeftClick(event)) return;
    event.preventDefault();
    navigate(path);
  }

  function asker(piece: MailPiece): string {
    return nameText(partyName(piece.from, chats));
  }

  /* What the buttons' names add to what they show, after it: Open and
   * answer names the question and the chat it opens, Dismiss the question
   * whole. */
  function answerLabel(piece: MailPiece): string {
    const from = asker(piece);
    const to = nameText(partyName(piece.to, chats));
    const question = numbered.has(piece.id) ? `question ${piece.number} from ${from}` : `${possessive(from)} question`;
    return `Open and answer ${question}, in ${to}`;
  }

  function dismissLabel(piece: MailPiece): string {
    const from = asker(piece);
    const to = nameText(partyName(piece.to, chats));
    return numbered.has(piece.id)
      ? `Dismiss question ${piece.number} from ${from} to ${to}`
      : `Dismiss the question from ${from} to ${to}`;
  }

  function answer(piece: MailPiece): void {
    if (dismissing[piece.id] !== undefined || !answerable(piece) || piece.to.id === null) return;
    onanswer(piece.to.id, piece.id);
  }

  async function dismiss(piece: MailPiece): Promise<void> {
    if (dismissing[piece.id] !== undefined || !answerable(piece)) return;
    const name = asker(piece);
    const which = { number: numbered.has(piece.id) ? piece.number : null, to: nameText(partyName(piece.to, chats)) };
    if (!confirm(dismissQuestion(name, which))) return;
    dismissing[piece.id] = true;
    delete errors[piece.id];
    try {
      const result = await api.mail.dismiss(piece.id);
      if (destroyed || view === null) return;
      view = {
        ...view,
        questions: view.questions.map((item) =>
          item.id === piece.id ? { ...item, ...result, state: "dismissed" } : item,
        ),
      };
      announcement = `${possessive(name)} question was dismissed; ${name} will be told.`;
      onchanged();
      await tick();
      tags[piece.id]?.focus();
    } catch (cause) {
      if (destroyed || isProjectModeOff(cause)) return;
      if (cause instanceof ApiError && (cause.status === 409 || cause.status === 404)) {
        announcement = `${possessive(name)} question was no longer waiting.`;
        await load();
        onchanged();
      } else {
        errors[piece.id] = `Couldn't dismiss ${possessive(name)} question; try again.`;
      }
    } finally {
      delete dismissing[piece.id];
    }
  }
</script>

{#snippet party(side: MailParty | null)}
  {@const named = partyName(side, chats)}
  {@const path = chatPath(side)}
  {#if path !== null}<a class="waits-chat" href={path} onclick={(event) => go(event, path)}><bdi>{nameText(named)}</bdi></a
    >{:else}<bdi>{nameText(named)}</bdi>{named.deleted ? " (deleted)" : ""}{/if}
{/snippet}

{#snippet opener(target: { id: string; name: string })}
  {@const path = build({ kind: "chat", id: target.id })}
  <a class="waits-open" href={path} onclick={(event) => go(event, path)}>Open <bdi>{target.name}</bdi></a>
{/snippet}

<div class="project-waiting">
  <p class="sr-only" aria-live="polite">{announcement}</p>
  {#if failed && view === null}
    <p class="waits-error">What's waiting in this project couldn't be loaded.</p>
  {:else if view !== null && shown}
    {#if view.questions.length > 0}
      <section class="waits-group" aria-labelledby="questions-waiting-title">
        <h3 id="questions-waiting-title">Questions waiting</h3>
        <ul class="waits-list">
          {#each view.questions as piece (piece.id)}
            {@const open = answerable(piece)}
            {@const tag = questionTag(piece, chats)}
            <li class="waits-row" data-mail-id={piece.id}>
              <p class="waits-route">
                {@render party(piece.from)}<span aria-hidden="true">{" → "}</span><span class="sr-only"
                  >{" to "}</span
                >{@render party(piece.to)}{numbered.has(piece.id) ? ` · question ${piece.number}` : ""}<span
                  class="waits-when">{` · ${relativeTime(piece.queued_at ?? piece.created_at)}`}</span
                >
              </p>
              <p class="waits-first">{firstLine(piece.text)}</p>
              {#if tag !== null}
                <p class="waits-tag" tabindex="-1" bind:this={tags[piece.id]}>{tag}</p>
              {/if}
              {#if errors[piece.id] !== undefined}
                <p class="waits-row-error" role="alert">{errors[piece.id]}</p>
              {/if}
              {#if open && piece.to.id !== null}
                <div class="waits-actions">
                  <button
                    type="button"
                    class="waits-answer"
                    aria-label={answerLabel(piece)}
                    aria-disabled={dismissing[piece.id] !== undefined ? "true" : undefined}
                    onclick={() => answer(piece)}>Open and answer</button
                  >
                  <button
                    type="button"
                    class="waits-dismiss"
                    aria-label={dismissLabel(piece)}
                    aria-disabled={dismissing[piece.id] !== undefined ? "true" : undefined}
                    onclick={() => void dismiss(piece)}>Dismiss</button
                  >
                </div>
              {/if}
            </li>
          {/each}
        </ul>
      </section>
    {/if}
    {#if view.answers.length > 0}
      <section class="waits-group" aria-labelledby="answers-waiting-title">
        <h3 id="answers-waiting-title">Answers waiting</h3>
        <ul class="waits-list">
          {#each view.answers as piece (piece.id)}
            <li class="waits-row" data-mail-id={piece.id}>
              <p class="waits-route">
                {answerSentence(piece, chats)}<span class="waits-when"
                  >{` · ${relativeTime(piece.queued_at ?? piece.created_at)}`}</span
                >
              </p>
              {#if piece.kind === "answer" && firstLine(piece.text) !== ""}
                <p class="waits-first">{firstLine(piece.text)}</p>
              {/if}
              <p class="waits-tag">{answerWhere(piece, chats)}</p>
              {#if piece.to.id !== null}
                <div class="waits-actions">
                  {@render opener({ id: piece.to.id, name: nameText(partyName(piece.to, chats)) })}
                </div>
              {/if}
            </li>
          {/each}
        </ul>
      </section>
    {/if}
    {#if view.answering.length > 0}
      <section class="waits-group" aria-labelledby="answering-waiting-title">
        <h3 id="answering-waiting-title">Waiting on other chats</h3>
        <ul class="waits-list">
          {#each view.answering as entry (entry.request.id)}
            {@const opens = answeringOpens(entry, chats)}
            <li class="waits-row" data-mail-id={entry.request.id}>
              <p class="waits-route">{answeringSentence(entry, chats)}</p>
              {#if firstLine(entry.request.text) !== ""}
                <p class="waits-first">{firstLine(entry.request.text)}</p>
              {/if}
              {#if opens.length > 0}
                <div class="waits-actions">
                  {#each opens as target (target.id)}
                    {@render opener(target)}
                  {/each}
                </div>
              {/if}
            </li>
          {/each}
        </ul>
      </section>
    {/if}
  {/if}
</div>

<style>
  /* Its sections are the Chats panel's own items; the live region is out of flow. */
  .project-waiting {
    display: contents;
  }

  .waits-group {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
    min-width: 0;
  }

  h3 {
    margin: 0;
    font-size: 0.9rem;
    font-weight: 600;
  }

  /* Positioned: it scrolls, and each row's hidden " to " must stay inside. */
  .waits-list {
    position: relative;
    max-height: min(26rem, 55vh);
    overflow-y: auto;
    list-style: none;
    margin: 0;
    padding: 0;
    border: 1px solid var(--accent);
    border-radius: 10px;
  }

  .waits-row {
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
    padding: 0.55rem 0.8rem;
    min-width: 0;
  }

  .waits-row + .waits-row {
    border-top: 1px solid var(--border);
  }

  .waits-route {
    margin: 0;
    color: var(--fg);
    overflow-wrap: anywhere;
  }

  .waits-chat,
  .waits-open {
    color: var(--accent-text);
    font-weight: 600;
    text-decoration: underline;
    text-decoration-thickness: 1px;
    text-underline-offset: 0.15em;
  }

  .waits-open {
    font-size: 0.85rem;
  }

  .waits-when {
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .waits-first {
    margin: 0;
    color: var(--fg);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .waits-tag {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
    overflow-wrap: anywhere;
  }

  /* A programmatic focus target only. */
  .waits-tag:focus {
    outline: none;
  }

  .waits-row-error,
  .waits-error {
    margin: 0;
    font-size: 0.85rem;
    color: var(--danger);
  }

  .waits-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem 0.8rem;
    margin-top: 0.15rem;
  }

  .waits-actions button {
    background: none;
    color: var(--fg);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 0.2rem 0.6rem;
    font: inherit;
    font-size: 0.85rem;
    cursor: pointer;
  }

  .waits-actions button:hover {
    background: var(--bg-hover);
  }

  .waits-actions .waits-answer {
    border-color: var(--accent);
    color: var(--accent-text);
  }

  .waits-actions button[aria-disabled="true"] {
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
