<script lang="ts">
  /* Project Mode's home ('/p'): the projects as cards, and New project.
   * Loaded as its own chunk; the list is the shell's. */
  import { tick } from "svelte";
  import type { Project } from "./api";
  import { changedFilesLine } from "./fileWords";
  import Icon from "./Icon.svelte";
  import { build, plainLeftClick } from "./router";
  import { relativeTime } from "./time";

  let {
    projects,
    failed = false,
    canCreate,
    oncreate,
    onopen,
  }: {
    /* Null until the list (and who the user is) is known. */
    projects: Project[] | null;
    /* The list could not be loaded. */
    failed?: boolean;
    canCreate: boolean;
    /* Resolves once the project exists (the shell opens it); a rejection's
     * message is shown beside the field. */
    oncreate: (name: string) => Promise<void>;
    onopen: (id: string) => void;
  } = $props();

  /* The server's project NAME_MAX_CHARS. */
  const NAME_MAX = 80;
  let naming = $state(false);
  let name = $state("");
  let error = $state<string | null>(null);
  let creating = $state(false);
  let input = $state<HTMLInputElement | null>(null);
  let newButton = $state<HTMLButtonElement | null>(null);

  async function start(): Promise<void> {
    naming = true;
    name = "";
    error = null;
    await tick();
    input?.focus();
  }

  async function cancel(): Promise<void> {
    naming = false;
    error = null;
    await tick();
    newButton?.focus();
  }

  async function create(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    const trimmed = name.trim();
    if (trimmed === "" || creating) return;
    creating = true;
    error = null;
    try {
      await oncreate(trimmed);
      naming = false;
    } catch (cause) {
      error = cause instanceof Error ? cause.message : "Could not create the project";
    } finally {
      creating = false;
    }
  }

  function open(event: MouseEvent, id: string): void {
    if (!plainLeftClick(event)) return;
    event.preventDefault();
    onopen(id);
  }
</script>

<div class="home forms">
  {#if projects === null && !failed}
    <p class="hint loading">Loading…</p>
  {:else}
    <div class="inner">
      <p class="hint intro">A project keeps related chats together.</p>
      {#if canCreate}
        {#if naming}
          <form class="create" onsubmit={create}>
            <input
              bind:this={input}
              bind:value={name}
              aria-label="Project name"
              placeholder="Project name"
              maxlength={NAME_MAX}
              disabled={creating}
              onkeydown={(event) => {
                if (event.key === "Escape") {
                  event.preventDefault();
                  void cancel();
                }
              }}
            />
            <button type="submit" class="primary" disabled={creating || name.trim() === ""}
              >Create</button
            >
            <button type="button" class="secondary" disabled={creating} onclick={() => void cancel()}
              >Cancel</button
            >
          </form>
          {#if error !== null}
            <p class="error" role="alert">{error}</p>
          {/if}
        {:else}
          <div>
            <button type="button" class="primary" bind:this={newButton} onclick={() => void start()}
              >New project</button
            >
          </div>
        {/if}
      {/if}
      {#if failed}
        <p class="error">Your projects couldn't be loaded.</p>
      {/if}
      {#if projects === null || projects.length === 0}
        {#if !failed}
          <p class="hint empty">
            {canCreate
              ? "No projects yet."
              : "No projects yet — creating them isn't enabled for you."}
          </p>
        {/if}
      {:else}
        <ul class="cards">
          {#each projects as project (project.id)}
            <li>
              <a
                class="card"
                href={build({ kind: "project", id: project.id })}
                onclick={(event) => open(event, project.id)}
              >
                <span class="card-name"><Icon name="folder" /><span class="name-text">{project.name}</span></span>
                <span class="card-meta"
                  >{project.chat_count === 1 ? "1 chat" : `${project.chat_count} chats`} · {relativeTime(
                    project.last_active,
                  )}</span
                >
                {#if changedFilesLine(project) !== null}
                  <span class="card-files"
                    >{changedFilesLine(project)}<span class="sr-only">{" by a chat since you last looked"}</span></span
                  >
                {/if}
              </a>
            </li>
          {/each}
        </ul>
      {/if}
    </div>
  {/if}
</div>

<style>
  .home {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
  }

  .inner {
    max-width: 45rem;
    margin: 0 auto;
    padding: 1rem 1rem 2rem;
    box-sizing: border-box;
    display: flex;
    flex-direction: column;
    gap: 1rem;
  }

  .hint,
  .error {
    margin: 0;
  }

  .loading {
    margin: 3rem auto;
    text-align: center;
  }

  .create {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
  }

  .create input {
    flex: 1;
    min-width: 12rem;
  }

  .cards {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(14rem, 1fr));
    gap: 0.7rem;
  }

  /* Positioned: a card's hidden words stay inside it. */
  .card {
    position: relative;
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
    padding: 0.8rem 0.9rem;
    border: 1px solid var(--border);
    border-radius: 12px;
    background: var(--bg-elev);
    color: var(--fg);
    text-decoration: none;
  }

  .card:hover {
    border-color: var(--accent);
  }

  .card-name {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    min-width: 0;
    font-weight: 600;
  }

  .card-name :global(.icon) {
    color: var(--accent-text);
  }

  .name-text {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .card-meta {
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .card-files {
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--accent-text);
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
