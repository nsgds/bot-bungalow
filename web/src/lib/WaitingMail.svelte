<script lang="ts">
  /* Messages from other chats waiting for this chat's next message: one
   * quiet line ("2 notes from other chats will go with your next message";
   * "Researcher answered; the answer goes with your next message") whose
   * Show lists them, each as the transcript will draw it, with Don't send
   * to keep it out of that message for good, and Send now to pass them on
   * with nothing typed (aria-disabled, doing nothing, while `sendBusy`). A note
   * that went or was withdrawn meanwhile (409) sends the page to refetch.
   * Focus a Don't send held goes to the next one either way, or the page
   * places it. With nothing waiting only the live region stays, so a last
   * Don't send is still voiced. `hint`: the page's sentence that
   * describes Send now (replies once they go propose file changes). */
  import { tick } from "svelte";
  import { api, ApiError, isProjectModeOff, type MailPiece } from "./api";
  import Icon from "./Icon.svelte";
  import MailBlock from "./MailBlock.svelte";
  import { kindLabel, nameText, partyName } from "./mail";
  import { WAITING_HINT, mailNoun, waitingLine } from "./mailNotices";
  import type { MentionChat } from "./mentions";
  import type { Route } from "./router";

  let {
    pieces,
    chats = null,
    onnavigate = undefined,
    ondismissed,
    onchanged,
    onemptied = undefined,
    sendBusy = false,
    onsendnow = undefined,
    hint = null,
  }: {
    /* Oldest first, as they will go. */
    pieces: readonly MailPiece[];
    chats?: readonly MentionChat[] | null;
    onnavigate?: ((route: Route) => void) | undefined;
    /* The server kept it back: the page drops it from what waits. */
    ondismissed: (piece: MailPiece) => void;
    /* It no longer waited (carried, withdrawn, gone): the page refetches,
     * resolving once it has. */
    onchanged: () => Promise<void> | void;
    /* The last one went while focus was here: the page places focus. */
    onemptied?: (() => void) | undefined;
    /* A reply runs (or can't be sent): Send now does nothing. */
    sendBusy?: boolean;
    /* Send now: a send with nothing typed carries what waits. */
    onsendnow?: (() => void) | undefined;
    /* The id of the sentence Send now is described by. */
    hint?: string | null;
  } = $props();

  const listId = `waiting-mail-${++waitingCount}`;
  let open = $state(false);
  let busy = $state<Record<string, true>>({});
  let error = $state<string | null>(null);
  let announcement = $state("");
  let root = $state<HTMLElement | undefined>(undefined);

  const noun = $derived(mailNoun(pieces));

  function fromName(piece: MailPiece): string {
    return piece.from === null ? "the app" : nameText(partyName(piece.from, chats));
  }

  function sendNow(): void {
    if (sendBusy) return;
    onsendnow?.();
  }

  function dontSendLabel(piece: MailPiece): string {
    return `Don't send the ${kindLabel(piece.kind).toLowerCase()} ${fromName(piece)}`;
  }

  /* The Don't send now at `index`, else the last one, else the page's call. */
  function refocus(index: number): void {
    const buttons = [...(root?.querySelectorAll<HTMLButtonElement>(".dont-send") ?? [])];
    const next = buttons[Math.min(index, buttons.length - 1)];
    if (next !== undefined) next.focus();
    else onemptied?.();
  }

  /* Focus is still ours to place: here, or dropped with a removed row. */
  function focusUnclaimed(): boolean {
    const active = document.activeElement;
    return active === null || active === document.body || (root?.contains(active) ?? false);
  }

  async function dismiss(piece: MailPiece, index: number): Promise<void> {
    if (busy[piece.id] !== undefined) return;
    busy[piece.id] = true;
    error = null;
    const hadFocus = root?.contains(document.activeElement) ?? false;
    try {
      await api.mail.dismiss(piece.id);
      announcement = `The ${mailNoun([piece]).one} from ${fromName(piece)} won't be sent.`;
      ondismissed(piece);
      await tick();
      if (hadFocus) refocus(index);
    } catch (cause) {
      if (isProjectModeOff(cause)) return;
      if (cause instanceof ApiError && (cause.status === 409 || cause.status === 404)) {
        announcement = `The ${mailNoun([piece]).one} from ${fromName(piece)} was no longer waiting.`;
        await onchanged();
        await tick();
        if (hadFocus && focusUnclaimed()) refocus(index);
      } else {
        error = `Couldn't keep the ${mailNoun([piece]).one} from ${fromName(piece)} back; try again.`;
      }
    } finally {
      delete busy[piece.id];
    }
  }
</script>

<script module lang="ts">
  let waitingCount = 0;
</script>

<div class="waiting-mail" bind:this={root}>
  <p class="sr-only" aria-live="polite">{announcement}</p>
  {#if pieces.length > 0}
    <div class="waiting-body">
      <p class="waiting-line">
        <Icon name="mail" />
        <span>{waitingLine(pieces, chats)}</span>
        <button
          type="button"
          class="waiting-toggle"
          aria-expanded={open}
          aria-controls={listId}
          aria-label={`${open ? "Hide" : "Show"} the ${noun.many}`}
          onclick={() => (open = !open)}>{open ? "Hide" : "Show"}</button
        >
        {#if onsendnow !== undefined}
          <button
            type="button"
            class="waiting-send"
            aria-label={`Send now, the ${noun.many} with nothing typed`}
            aria-describedby={hint ?? undefined}
            aria-disabled={sendBusy ? "true" : undefined}
            onclick={sendNow}>Send now</button
          >
        {/if}
      </p>
      {#if error !== null}
        <p class="waiting-error" role="alert">{error}</p>
      {/if}
      <div class="waiting-list" id={listId} hidden={!open}>
        <ul aria-label={`${noun.many[0].toUpperCase()}${noun.many.slice(1)} waiting for your next message`}>
          {#each pieces as piece, index (piece.id)}
            <li class="waiting-item">
              <MailBlock {piece} {chats} {onnavigate} />
              <button
                type="button"
                class="dont-send"
                aria-label={dontSendLabel(piece)}
                aria-disabled={busy[piece.id] !== undefined ? "true" : undefined}
                onclick={() => void dismiss(piece, index)}>Don't send</button
              >
            </li>
          {/each}
        </ul>
        <p class="waiting-hint">{WAITING_HINT}</p>
      </div>
    </div>
  {/if}
</div>

<style>
  .waiting-body {
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    margin-bottom: 0.6rem;
  }

  .waiting-line {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem;
    margin: 0;
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  .waiting-toggle {
    background: none;
    border: 0;
    padding: 0;
    font: inherit;
    color: var(--accent-text);
    text-decoration: underline;
    cursor: pointer;
  }

  .waiting-send {
    background: none;
    color: var(--accent-text);
    border: 1px solid var(--accent);
    border-radius: 6px;
    padding: 0.1rem 0.5rem;
    font: inherit;
    cursor: pointer;
  }

  .waiting-send:hover {
    background: var(--bg-hover);
  }

  .waiting-send[aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }

  .waiting-error {
    margin: 0;
    font-size: 0.85rem;
    color: var(--danger);
  }

  /* Positioned: it scrolls, and the containing block keeps any hidden text in. */
  .waiting-list {
    position: relative;
    overflow-y: auto;
    padding-left: 0.6rem;
    border-left: 2px solid var(--border);
  }

  .waiting-list ul {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
    margin: 0;
    padding: 0;
    list-style: none;
  }

  .waiting-item {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 0.3rem;
    min-width: 0;
  }

  .waiting-item > :global(.mail-block) {
    align-self: stretch;
  }

  .dont-send {
    background: none;
    color: var(--fg-dim);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 0.15rem 0.5rem;
    font: inherit;
    font-size: 0.8rem;
    cursor: pointer;
  }

  .dont-send:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .dont-send[aria-disabled="true"] {
    cursor: default;
  }

  .waiting-hint {
    margin: 0.5rem 0 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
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
