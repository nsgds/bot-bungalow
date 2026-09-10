<script lang="ts">
  /* The attachments of ONE user message, WITH metadata — persisted rows and
   * the pending bubble's uploads. Two other renderers exist deliberately:
   * ChatView's id-only `.stub` chips (a new chat's first send, whose
   * metadata arrives with the refetch on done, and the stubs a rollback
   * carries over) and Composer's editable chips for not-yet-sent uploads.
   * A thumbnail links to the owner-only GET /api/attachments/{id} in a new
   * tab; a text chip opens the read-only viewer (M4 — the download link is
   * inside it, not on the chip). `filename` is the client's display name,
   * sanitized server-side; the stored name is the server id, so nothing
   * here exposes a path. */
  import { attachmentUrl, type Attachment } from "./api";
  import { formatSize } from "./attachments";
  import Icon from "./Icon.svelte";
  import TextAttachmentViewer from "./TextAttachmentViewer.svelte";

  let { attachments }: { attachments: Attachment[] } = $props();

  /* The one text attachment open in the viewer (mounted while set). */
  let viewing = $state<Attachment | null>(null);
</script>

<div class="attachments">
  {#each attachments as attachment (attachment.id)}
    {#if attachment.kind === "image"}
      <a
        class="thumb"
        href={attachmentUrl(attachment.id)}
        target="_blank"
        rel="noopener noreferrer"
        title={attachment.filename}
      >
        <img src={attachmentUrl(attachment.id)} alt={attachment.filename} loading="lazy" />
      </a>
    {:else}
      <button
        type="button"
        class="chip"
        title={attachment.filename}
        onclick={() => (viewing = attachment)}
      >
        <Icon name="file" />
        <span class="name">{attachment.filename}</span>
        <span class="size">· {formatSize(attachment.size)}</span>
      </button>
    {/if}
  {/each}
</div>
{#if viewing !== null}
  <TextAttachmentViewer
    id={viewing.id}
    filename={viewing.filename}
    size={viewing.size}
    onclose={() => (viewing = null)}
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
</style>
