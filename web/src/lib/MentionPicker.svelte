<script lang="ts">
  /* The @-mention picker, above a project composer's message box: a line
   * saying what a mention does, then the project's chats matching what was
   * typed. Focus stays in the message box, which owns the keys (arrows move,
   * Tab and Enter pick, Escape closes) and points at the active row with
   * aria-activedescendant; here a row is picked by pointer. In a chat that
   * can't message, the picker says so instead of listing. Loaded on the
   * first @, so a composer that never mentions never fetches it. */
  import {
    cantMessageText,
    CHATS_FAILED,
    CHATS_LOADING,
    chatTitle,
    PICKER_HEADER,
    type MentionChat,
    type Messaging,
  } from "./mentions";

  let {
    listId,
    optionId,
    items,
    total,
    active,
    messaging,
    loading = false,
    failed = false,
    hasOthers = true,
    onpick,
    onactive,
  }: {
    listId: string;
    optionId: (index: number) => string;
    /* The rows listed, each with whether its title is shared (then its
     * number shows beside it). */
    items: ReadonlyArray<{ chat: MentionChat; clash: boolean }>;
    /* Every match, listed or not. */
    total: number;
    active: number;
    messaging: Messaging;
    /* The chat list hasn't come yet. */
    loading?: boolean;
    /* Nor will it for now: its load failed. */
    failed?: boolean;
    /* The project has chats other than this one. */
    hasOthers?: boolean;
    onpick: (chat: MentionChat) => void;
    onactive: (index: number) => void;
  } = $props();

  const headId = $derived(`${listId}-head`);

  function onkey(event: KeyboardEvent, chat: MentionChat): void {
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    onpick(chat);
  }
</script>

<div class="mention-picker">
  {#if messaging !== "on"}
    <p class="mention-head">{cantMessageText(messaging)}</p>
  {:else}
    <p class="mention-head" id={headId}>{PICKER_HEADER}</p>
    {#if items.length > 0}
      <!-- Pointer down keeps focus in the message box. -->
      <ul class="mention-list" role="listbox" id={listId} aria-label="Chats to mention" aria-describedby={headId}>
        {#each items as item, index (item.chat.id)}
          <li
            role="option"
            id={optionId(index)}
            class="mention-option"
            class:active={index === active}
            aria-selected={index === active}
            tabindex="-1"
            onpointerdown={(event) => event.preventDefault()}
            onpointermove={() => {
              if (index !== active) onactive(index);
            }}
            onclick={() => onpick(item.chat)}
            onkeydown={(event) => onkey(event, item.chat)}
          >
            <bdi class="mention-name">{chatTitle(item.chat)}</bdi>{#if item.clash}{" "}<span class="mention-number"
                >#{item.chat.project_number}</span
              >{/if}
          </li>
        {/each}
      </ul>
      {#if total > items.length}
        <p class="mention-more">Showing {items.length} of {total} — keep typing to narrow them.</p>
      {/if}
    {:else}
      <p class="mention-more">
        {failed
          ? CHATS_FAILED
          : loading
            ? CHATS_LOADING
            : hasOthers
              ? "No chat matches."
              : "There are no other chats in this project yet."}
      </p>
    {/if}
  {/if}
</div>

<style>
  .mention-picker {
    position: absolute;
    bottom: calc(100% + 0.35rem);
    left: 0;
    right: 0;
    z-index: 5;
    max-width: 28rem;
    padding: 0.3rem;
    background: var(--bg-elev);
    color: var(--fg);
    border: 1px solid var(--border);
    border-radius: 10px;
    box-shadow: 0 0.25rem 1rem rgb(0 0 0 / 0.18);
  }

  .mention-head,
  .mention-more {
    margin: 0.2rem 0.5rem 0.3rem;
    font-size: 0.78rem;
    color: var(--fg-dim);
  }

  .mention-list {
    max-height: min(16rem, 40vh);
    overflow-y: auto;
    margin: 0;
    padding: 0;
    list-style: none;
  }

  .mention-option {
    display: flex;
    align-items: baseline;
    gap: 0.4rem;
    padding: 0.4rem 0.6rem;
    border-radius: 6px;
    font-size: 0.9rem;
    cursor: pointer;
  }

  .mention-option.active {
    background: var(--bg-hover);
    box-shadow: inset 0.2rem 0 0 var(--accent);
  }

  .mention-name {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .mention-number {
    flex-shrink: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }
</style>
