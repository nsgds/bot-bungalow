<script lang="ts">
  /* The project's recent notes, on its page's Chats tab: the notes its
   * chats sent each other, newest first (the server's last 50), each as who
   * sent it to whom, its first line, when, and where it stands (waiting,
   * read, or why it wasn't delivered). Read-only; the names open their
   * chats. Nothing shows until a note has been sent. */
  import { onMount } from "svelte";
  import { api, isProjectModeOff, type MailParty, type MailPiece } from "./api";
  import { ASKED_NOTE, nameText, partyName, sentState, wasAsked } from "./mail";
  import { firstLine } from "./mailNotices";
  import type { MentionChat } from "./mentions";
  import { build, plainLeftClick } from "./router";
  import { relativeTime } from "./time";

  let {
    projectId,
    chats = null,
    navigate,
  }: {
    projectId: string;
    /* The project's chats, to tell apart two of one title; null when unknown. */
    chats?: readonly MentionChat[] | null;
    navigate: (path: string, mode?: "push" | "replace") => void;
  } = $props();

  let notes = $state<MailPiece[] | null>(null);
  let failed = $state(false);
  let loading = false;
  let destroyed = false;

  onMount(() => {
    void load();
    return () => {
      destroyed = true;
    };
  });

  /* Asked again by the page (its Chats tab opening); a list already shown
   * stays until the answer lands. */
  export async function load(): Promise<void> {
    if (loading) return;
    loading = true;
    try {
      const found = await api.projects.mail(projectId, "recent");
      if (destroyed) return;
      notes = Array.isArray(found.mail) ? found.mail : [];
      failed = false;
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

  function stateText(piece: MailPiece): string {
    const state = sentState(piece) ?? "";
    return wasAsked(piece) ? `${state}${state === "" ? "" : " "}(${ASKED_NOTE})` : state;
  }
</script>

{#snippet party(side: MailParty | null)}
  {@const name = partyName(side, chats)}
  {@const path = chatPath(side)}
  {#if path !== null}<a class="note-chat" href={path} onclick={(event) => go(event, path)}><bdi>{nameText(name)}</bdi></a
    >{:else}<bdi>{nameText(name)}</bdi>{name.deleted ? " (deleted)" : ""}{/if}
{/snippet}

{#if failed && notes === null}
  <p class="notes-error">Recent notes couldn't be loaded.</p>
{:else if notes !== null && notes.length > 0}
  <section class="recent-notes" aria-labelledby="recent-notes-title">
    <h3 id="recent-notes-title">Recent notes</h3>
    <ul class="note-list">
      {#each notes as piece (piece.id)}
        <li class="note-row">
          <p class="note-route">
            {@render party(piece.from)}<span aria-hidden="true">{" → "}</span><span class="sr-only">{" to "}</span
            >{@render party(piece.to)}<span class="note-when">{` · ${relativeTime(piece.queued_at ?? piece.created_at)}`}</span>
          </p>
          <p class="note-first">{firstLine(piece.text)}</p>
          <p class="note-standing">{stateText(piece)}</p>
        </li>
      {/each}
    </ul>
  </section>
{/if}

<style>
  .recent-notes {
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
  .note-list {
    position: relative;
    max-height: min(22rem, 50vh);
    overflow-y: auto;
    list-style: none;
    margin: 0;
    padding: 0;
    border: 1px solid var(--border);
    border-radius: 10px;
  }

  .note-row {
    display: flex;
    flex-direction: column;
    gap: 0.15rem;
    padding: 0.55rem 0.8rem;
    min-width: 0;
  }

  .note-row + .note-row {
    border-top: 1px solid var(--border);
  }

  .note-route {
    margin: 0;
    color: var(--fg);
    overflow-wrap: anywhere;
  }

  .note-chat {
    color: var(--accent-text);
    font-weight: 600;
    text-decoration: underline;
    text-decoration-thickness: 1px;
    text-underline-offset: 0.15em;
  }

  .note-when {
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .note-first {
    margin: 0;
    color: var(--fg);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .note-standing {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .notes-error {
    margin: 0;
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
