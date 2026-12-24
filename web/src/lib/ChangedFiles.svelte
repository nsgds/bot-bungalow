<script lang="ts">
  /* The files a reply changed, as a highlighted callout at the top of the
   * reply, so what it did to the project is on screen before anything is
   * opened: a line per file, "Changed notes/plan.md v4 · Show changes ·
   * Open" or "Created notes/ideas.md v1 · Open", at most three, then "and N
   * more", which opens the fold. Show changes is the reply's net change to
   * that file (the version before the reply first wrote it to the reply's
   * last version), however many times it wrote it; a created file has none
   * — Open shows it. A file deleted since is named and says so, with
   * nothing to open. With `onundo`, the reply is the one Undo takes back,
   * and the callout carries it too. A labelled group, not a landmark: a
   * long chat has one per reply.
   *
   * While the reply runs, `live` holds each file's latest write as the
   * server's chip line ("Rewrote notes/plan.md → version 2"), plain: the
   * events carry no versions to compare. Plain text: a path is never
   * markup. */
  import { baseName } from "./attachments";
  import ChangesDialog from "./ChangesDialog.svelte";
  import Icon from "./Icon.svelte";
  import { revealedString } from "./invisible";
  import RevealedText from "./RevealedText.svelte";
  import { build, plainLeftClick, type Route } from "./router";
  import { slashParts, type TurnFile } from "./turns";
  import type { LiveFileLine } from "./writeCalls";

  let {
    projectId,
    files = [],
    live = null,
    onmore = () => {},
    onnavigate = undefined,
    onundo = null,
    undoBusy = false,
  }: {
    projectId: string;
    files?: TurnFile[];
    live?: LiveFileLine[] | null;
    /* "and N more": opens the reply's fold, where every call is. */
    onmore?: () => void;
    onnavigate?: ((route: Route) => void) | undefined;
    onundo?: (() => void) | null;
    /* Undo is asking: its button does nothing. */
    undoBusy?: boolean;
  } = $props();

  const SHOWN = 3;
  const titleId = `changed-files-${++calloutCount}`;

  const shown = $derived(files.slice(0, SHOWN));
  const more = $derived(files.length - shown.length);
  const liveShown = $derived((live ?? []).slice(0, SHOWN));
  const liveMore = $derived((live ?? []).length - liveShown.length);
  let comparing = $state<(TurnFile & { fileId: string }) | null>(null);

  function routeOf(fileId: string): Route {
    return { kind: "project", id: projectId, file: fileId };
  }

  function follow(event: MouseEvent, route: Route): void {
    if (onnavigate === undefined || !plainLeftClick(event)) return;
    event.preventDefault();
    onnavigate(route);
  }

  function undo(): void {
    if (undoBusy) return;
    onundo?.();
  }
</script>

<script module lang="ts">
  let calloutCount = 0;
</script>

<div class="changed-files" class:live={live !== null} role="group" aria-labelledby={titleId}>
  <div class="callout-head">
    <p class="callout-title" id={titleId}>
      <Icon name="pencil" /><span
        >{live !== null ? "Files this reply has changed so far" : "Files this reply changed"}</span
      >
    </p>
    {#if onundo !== null && live === null}
      <button
        type="button"
        class="callout-undo"
        aria-disabled={undoBusy ? "true" : undefined}
        onclick={undo}>Undo<span class="sr-only">{" this reply"}</span></button
      >
    {/if}
  </div>
  <ul class="callout-files">
    {#if live !== null}
      {#each liveShown as line (line.key)}
        <li>
          <bdi
            >{#each slashParts(line.text) as part, index (index)}{#if index > 0}<wbr />{/if}<RevealedText text={part} />{/each}</bdi
          >
        </li>
      {/each}
      {#if liveMore > 0}
        <li>and {liveMore} more</li>
      {/if}
    {:else}
      {#each shown as file (file.key)}
        <li>
          <bdi
            >{file.created ? "Created " : "Changed "}{#each slashParts(file.path) as part, index (index)}{#if index > 0}<wbr
                />{/if}<RevealedText text={part} />{/each}</bdi
          >{" "}<span class="version" aria-hidden="true">v{file.number}</span><span class="sr-only"
            >{`, version ${file.number}`}</span
          >{#if file.gone || file.fileId === null}{" (deleted since)"}{:else}{@const fileId = file.fileId}{@const route =
              routeOf(fileId)}{#if !file.created}{" · "}<button
                type="button"
                class="line-link"
                onclick={() => (comparing = { ...file, fileId })}
                >Show changes<span class="sr-only">{` to ${file.path}`}</span></button
              >{/if}{" · "}<a class="line-link" href={build(route)} onclick={(event) => follow(event, route)}
              >Open<span class="sr-only">{` ${file.path}`}</span></a
            >{/if}
        </li>
      {/each}
      {#if more > 0}
        <li><button type="button" class="line-link" onclick={onmore}>and {more} more</button></li>
      {/if}
    {/if}
  </ul>
</div>
{#if comparing !== null}
  <ChangesDialog
    {projectId}
    fileId={comparing.fileId}
    fromVersionId={comparing.baseVersionId}
    toVersionId={comparing.versionId}
    title={`What the reply changed in ${revealedString(baseName(comparing.path))}`}
    onclose={() => (comparing = null)}
  />
{/if}

<style>
  /* Positioned: the hidden words stay inside it. */
  .changed-files {
    position: relative;
    margin: 0;
    padding: 0.5rem 0.7rem;
    border: 1px solid var(--accent);
    border-left-width: 0.25rem;
    border-radius: 0.5rem;
    background: var(--accent-tint);
    color: var(--fg);
    font-size: 0.85rem;
  }

  .callout-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.3rem 0.8rem;
  }

  .callout-title {
    display: flex;
    align-items: center;
    gap: 0.4rem;
    margin: 0;
    font-weight: 600;
  }

  .callout-title :global(.icon) {
    flex-shrink: 0;
  }

  .callout-undo {
    background: none;
    color: var(--accent-text);
    border: 1px solid var(--accent);
    border-radius: 0.375rem;
    padding: 0.1rem 0.6rem;
    font: inherit;
    cursor: pointer;
  }

  .callout-undo:hover {
    background: var(--bg-hover);
  }

  .callout-undo[aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }

  .callout-files {
    list-style: none;
    margin: 0.35rem 0 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.15rem;
  }

  .callout-files li {
    overflow-wrap: anywhere;
  }

  .version {
    font-variant-numeric: tabular-nums;
    color: var(--fg-dim);
  }

  .line-link {
    background: none;
    border: 0;
    padding: 0;
    color: var(--accent-text);
    font: inherit;
    text-decoration: underline;
    cursor: pointer;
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
