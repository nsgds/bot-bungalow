<script lang="ts">
  /* Under a reply that answered a question from another chat: where the
   * answer went ("Sent to Planner as its answer · Open Planner"), or why
   * none went — the question still waits for the answers this reply asked
   * other chats for, or the chat that asked took it back or was deleted.
   * One line per question; nothing for a reply that answered none. */
  import type { MailPiece } from "./api";
  import Icon from "./Icon.svelte";
  import { answeredLines } from "./mail";
  import type { MentionChat } from "./mentions";
  import { build, plainLeftClick, type Route } from "./router";

  let {
    answers = [],
    carried = [],
    leftWaiting = null,
    chats = null,
    onnavigate = undefined,
  }: {
    /* The answers the turn sent (its starting row's `answers`). */
    answers?: readonly MailPiece[];
    /* What the turn carried (its starting row's `mail`). */
    carried?: readonly MailPiece[];
    /* Its starting row's `left_waiting`; null from a server without it. */
    leftWaiting?: readonly MailPiece[] | null;
    chats?: readonly MentionChat[] | null;
    onnavigate?: ((route: Route) => void) | undefined;
  } = $props();

  const lines = $derived(answeredLines(answers, carried, chats, leftWaiting));

  function chatRoute(id: string): Route {
    return { kind: "chat", id };
  }

  function follow(event: MouseEvent, to: Route): void {
    if (onnavigate === undefined || !plainLeftClick(event)) return;
    event.preventDefault();
    onnavigate(to);
  }
</script>

{#if lines.length > 0}
  <ul class="answered-lines">
    {#each lines as line (line.key)}
      {@const open = line.open}
      <li class="answered-line">
        <Icon name="mail" />
        <span
          >{line.text}{#if open !== null}{@const route = chatRoute(open.id)}{" · "}<a
              class="answered-open"
              href={build(route)}
              onclick={(event) => follow(event, route)}>Open <bdi>{open.name}</bdi></a
            >{/if}</span
        >
      </li>
    {/each}
  </ul>
{/if}

<style>
  .answered-lines {
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
    margin: 0.4rem 0 0;
    padding: 0;
    list-style: none;
  }

  .answered-line {
    display: flex;
    align-items: flex-start;
    gap: 0.4rem;
    font-size: 0.85rem;
    color: var(--fg-dim);
    overflow-wrap: anywhere;
  }

  .answered-open {
    color: var(--accent-text);
    text-decoration: underline;
  }
</style>
