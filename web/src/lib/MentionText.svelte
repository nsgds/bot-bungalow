<script lang="ts">
  /* A sent message's text with its mentions drawn as links: `@[#3 …]` reads
   * "@Researcher" (the chat's current title, its number beside a title two
   * chats share) and opens that chat; a mention of a chat deleted since
   * reads "@Researcher (deleted)", from the text. Everything else is the
   * text as typed. Inline, so the parent's pre-wrap keeps its lines. */
  import { mentionLabel, mentionParts, type MentionChat } from "./mentions";
  import { build, plainLeftClick, type Route } from "./router";

  let {
    text,
    chats = null,
    onnavigate = undefined,
  }: {
    text: string;
    /* The project's chats; null when unknown (a mention then reads its own title, unlinked). */
    chats?: readonly MentionChat[] | null;
    onnavigate?: ((route: Route) => void) | undefined;
  } = $props();

  const parts = $derived(mentionParts(text, chats));

  function chatRoute(id: string): Route {
    return { kind: "chat", id };
  }

  function follow(event: MouseEvent, route: Route): void {
    if (onnavigate === undefined || !plainLeftClick(event)) return;
    event.preventDefault();
    onnavigate(route);
  }
</script>

{#each parts as part, index (index)}{#if part.kind === "text"}{part.text}{:else if part.id !== null}{@const route =
      chatRoute(part.id)}<a class="mention" href={build(route)} onclick={(event) => follow(event, route)}
      ><bdi>{mentionLabel(part)}</bdi></a
    >{:else}<bdi>{mentionLabel(part)}</bdi>{/if}{/each}

<style>
  .mention {
    color: var(--accent-text);
    font-weight: 600;
    text-decoration: underline;
    text-decoration-thickness: 1px;
    text-underline-offset: 0.15em;
  }
</style>
