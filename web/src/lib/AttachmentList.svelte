<script lang="ts">
  /* The attachments of ONE user message, WITH metadata — persisted rows and
   * the pending bubble's uploads. Two other renderers exist deliberately:
   * ChatView's id-only `.stub` chips (a new chat's first send, whose
   * metadata arrives with the refetch on done, and the stubs a rollback
   * carries over) and Composer's editable chips for not-yet-sent uploads.
   * A thumbnail links to the owner-only GET /api/attachments/{id} in a new
   * tab; a text chip opens the read-only viewer (M4 — the download link is
   * inside it, not on the chip). M8.6: a PDF is a card — name, page count,
   * a strip of its first pages — that opens the one-page viewer; its pages
   * are gathered under it by `groupAttachments` and not listed twice.
   * `filename` is the client's display name, sanitized server-side; the
   * stored name is the server id, so nothing here exposes a storage path.
   * A project file's `filename` is its path in the project when attached:
   * the base name is shown, the path is the title. Under one that is out of
   * date, or whose file was deleted, one muted line says so; nothing under
   * a current one. A tool's PDF may hold only some pages: the card then
   * says which ("pages 5–8 of 200") and every page opens at its own
   * number. */
  import { attachmentUrl, type Attachment, type PageRef } from "./api";
  import { baseName, type DocumentGroup, formatSize, groupAttachments, pageSetLabel } from "./attachments";
  import Icon from "./Icon.svelte";
  import PdfViewer from "./PdfViewer.svelte";
  import { build, plainLeftClick, type Route } from "./router";
  import TextAttachmentViewer from "./TextAttachmentViewer.svelte";

  let {
    attachments,
    onnavigate = undefined,
  }: {
    attachments: Array<Attachment & { pages?: PageRef[] }>;
    /* The shell's in-app navigation, for "Open in Files". */
    onnavigate?: ((route: Route) => void) | undefined;
  } = $props();

  const grouped = $derived(groupAttachments(attachments));

  /* The one text attachment open in the viewer (mounted while set). */
  let viewing = $state<Attachment | null>(null);
  /* The one PDF open in the page viewer, and the page it opened at. */
  let reading = $state<{ group: DocumentGroup; page: number } | null>(null);

  const STRIP = 4;

  /* The muted line a project attachment needs: its file deleted (no
   * route), or a newer version (the file's route); null for a current one
   * and for an upload that owns its bytes. */
  function captionOf(attachment: Attachment): { route: Route | null } | null {
    const project = attachment.project;
    if (project === undefined || project === null) return null;
    if (project.file_id === null) return { route: null };
    if (!project.newer) return null;
    return { route: { kind: "project", id: project.project_id, file: project.file_id } };
  }

  function follow(event: MouseEvent, route: Route): void {
    if (onnavigate === undefined || !plainLeftClick(event)) return;
    event.preventDefault();
    onnavigate(route);
  }
</script>

{#snippet caption(attachment: Attachment, note: { route: Route | null })}
  {#if note.route === null}
    <p class="caption">Deleted from the project</p>
  {:else}
    {@const route = note.route}
    <p class="caption">
      A newer version exists ·
      <a href={build(route)} onclick={(event) => follow(event, route)}
        >Open in Files<span class="sr-only">: {baseName(attachment.filename)}</span></a
      >
    </p>
  {/if}
{/snippet}

{#snippet item(attachment: Attachment)}
  {#if attachment.kind === "image"}
    <a
      class="thumb"
      href={attachmentUrl(attachment.id)}
      target="_blank"
      rel="noopener noreferrer"
      title={attachment.filename}
    >
      <img src={attachmentUrl(attachment.id)} alt={baseName(attachment.filename)} loading="lazy" />
    </a>
  {:else}
    <button
      type="button"
      class="chip"
      title={attachment.filename}
      onclick={() => (viewing = attachment)}
    >
      <Icon name="file" />
      <span class="name">{baseName(attachment.filename)}</span>
      <span class="size">· {formatSize(attachment.size)}</span>
    </button>
  {/if}
{/snippet}

<div class="attachments">
  {#each grouped.documents as group (group.document.id)}
    {@const note = captionOf(group.document)}
    <div class="document">
      <button
        type="button"
        class="chip"
        title={group.document.filename}
        onclick={() => (reading = { group, page: 1 })}
      >
        <Icon name="file" />
        <span class="name">{baseName(group.document.filename)}</span>
        <span class="size">· {pageSetLabel(group)}</span>
      </button>
      {#if group.pages.length > 0}
        <div class="strip" role="group" aria-label={`Pages of ${baseName(group.document.filename)}`}>
          {#each group.pages.slice(0, STRIP) as page (page.id)}
            <button
              type="button"
              class="page"
              title={`Page ${page.page}`}
              onclick={() => (reading = { group, page: page.page ?? 1 })}
            >
              <img src={attachmentUrl(page.id)} alt={`Page ${page.page}`} loading="lazy" />
            </button>
          {/each}
          {#if group.pages.length > STRIP}
            <button
              type="button"
              class="more"
              onclick={() => (reading = { group, page: group.pages[STRIP].page ?? STRIP + 1 })}
            >
              +{group.pages.length - STRIP} more
            </button>
          {/if}
        </div>
      {/if}
      {#if note !== null}
        {@render caption(group.document, note)}
      {/if}
    </div>
  {/each}
  {#each grouped.others as attachment (attachment.id)}
    {@const note = captionOf(attachment)}
    {#if note === null}
      {@render item(attachment)}
    {:else}
      <div class="captioned">
        {@render item(attachment)}
        {@render caption(attachment, note)}
      </div>
    {/if}
  {/each}
</div>
{#if viewing !== null}
  <TextAttachmentViewer
    id={viewing.id}
    filename={viewing.filename}
    size={viewing.size}
    project={viewing.project ?? null}
    onclose={() => (viewing = null)}
    {onnavigate}
  />
{/if}
{#if reading !== null}
  <PdfViewer
    document={reading.group.document}
    pages={reading.group.pages}
    start={reading.page}
    onclose={() => (reading = null)}
    {onnavigate}
  />
{/if}

<style>
  /* flex-start: a text chip beside a thumbnail must not stretch to the
   * thumbnail's height (the row's default is stretch). */
  .attachments {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-start;
    gap: 0.4rem;
    max-width: 100%;
  }

  /* Bounded: a phone photo must not take over the transcript; the full
   * image is one click away. */
  .thumb {
    display: block;
    max-width: 16rem;
    min-width: 0;
    line-height: 0;
  }

  .thumb img {
    display: block;
    max-width: 100%;
    max-height: 12rem;
    width: auto;
    height: auto;
    border: 1px solid var(--border);
    border-radius: 8px;
  }

  .chip {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    max-width: 100%;
    padding: 0.25rem 0.6rem;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--bg-elev);
    color: var(--fg);
    font: inherit;
    font-size: 0.8rem;
    text-align: left;
    cursor: pointer;
  }

  .chip:hover {
    background: var(--bg-hover);
  }

  .name {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .size {
    color: var(--fg-dim);
    white-space: nowrap;
  }

  /* A PDF: the chip above a strip of small pages, the whole card one
   * width so a long strip wraps under the chip. */
  .document {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 0.35rem;
    max-width: 100%;
  }

  .strip {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.3rem;
  }

  .page {
    padding: 0;
    border: 1px solid var(--border);
    border-radius: 6px;
    background: var(--bg-elev);
    line-height: 0;
    cursor: pointer;
    overflow: hidden;
  }

  .page img {
    display: block;
    height: 5.5rem;
    width: auto;
    max-width: 5.5rem;
    object-fit: cover;
    object-position: top;
  }

  .page:hover,
  .more:hover {
    background: var(--bg-hover);
  }

  .more {
    padding: 0.25rem 0.6rem;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--bg-elev);
    color: var(--fg-dim);
    font: inherit;
    font-size: 0.75rem;
    cursor: pointer;
  }

  /* An attachment with its caption under it, the pair one flex item. */
  .captioned {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 0.2rem;
    min-width: 0;
    max-width: 100%;
  }

  .caption {
    margin: 0;
    font-size: 0.75rem;
    color: var(--fg-dim);
  }

  .caption a {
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
