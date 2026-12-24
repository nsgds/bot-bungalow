<script lang="ts">
  /* A text attachment's stored bytes, read-only, in the shared Dialog
   * — a viewer instead of the M2 download. Fetched same-origin through
   * api.attachments.text (the owner gate is the server's) and shown by
   * TextBody: a <pre>, or rendered with a Rendered/Source switch for a
   * .md/.markdown name. The download link lives in the header.
   * `filename` and `size` are null for an id-only stub (a new chat's first
   * send before its refetch, or a carried stub), whose kind is unknown — the
   * fetch refuses an image and that lands as the error state, download
   * still offered; no switch, since the name is unknown.
   * A project attachment is served as the text the model saw (UTF-8), and
   * its version line tops the body; the header keeps the attach-time path. */
  import { onMount } from "svelte";
  import { api, ApiError, attachmentUrl, type AttachmentProject } from "./api";
  import { baseName, formatSize, isMarkdownName } from "./attachments";
  import Dialog from "./Dialog.svelte";
  import Icon from "./Icon.svelte";
  import type { Route } from "./router";
  import TextBody from "./TextBody.svelte";
  import VersionLine from "./VersionLine.svelte";

  let {
    id,
    filename = null,
    size = null,
    project = null,
    onclose,
    onnavigate = undefined,
  }: {
    id: string;
    filename?: string | null;
    size?: number | null;
    project?: AttachmentProject | null;
    onclose: () => void;
    onnavigate?: ((route: Route) => void) | undefined;
  } = $props();

  let text = $state<string | null>(null);
  let error = $state<string | null>(null);

  function describe(cause: unknown): string {
    if (cause instanceof ApiError) {
      if (cause.status === 404) return "This attachment is no longer available.";
      if (cause.status === 415 && typeof cause.detail === "string") return cause.detail;
      return `Could not load this attachment (HTTP ${cause.status}).`;
    }
    return "Could not load this attachment: network error.";
  }

  /* A close before the fetch lands must not write into an unmounted view. */
  onMount(() => {
    let gone = false;
    api.attachments
      .text(id)
      .then((value) => {
        if (!gone) text = value;
      })
      .catch((cause: unknown) => {
        if (!gone) error = describe(cause);
      });
    return () => {
      gone = true;
    };
  });
</script>

<Dialog name="attachment" title={filename ?? "Attachment"} {onclose}>
  {#snippet actions()}
    <!-- The route serves text with Content-Disposition: attachment, so a
         navigation to the same URL the viewer fetched is the download. -->
    <a class="download" href={attachmentUrl(id)} download={filename === null ? undefined : baseName(filename)}>
      <Icon name="download" />
      <span>Download</span>
    </a>
  {/snippet}
  {#if project !== null && filename !== null}
    <VersionLine {project} label={filename} {onclose} {onnavigate} />
  {/if}
  <TextBody
    {text}
    {error}
    markdown={isMarkdownName(filename)}
    meta={size === null ? null : formatSize(size)}
  />
</Dialog>

<style>
  .download {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    flex-shrink: 0;
    color: var(--accent-text);
    font-size: 0.85rem;
    text-decoration: none;
    padding: 0.2rem 0.5rem;
    border: 1px solid var(--border);
    border-radius: 6px;
  }

  .download:hover {
    background: var(--bg-hover);
  }
</style>
