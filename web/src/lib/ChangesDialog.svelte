<script lang="ts">
  /* A file's change from one version to another, read-only, in the shared
   * Dialog shell (mounted to open, unmounted on `onclose`). Opened from a
   * write call's chip (that call's version against the one it was made
   * from), from the files line under a reply (the reply's net change) and
   * from the file viewer's newer-version banner (the version on screen
   * against the newer one). `fromVersionId` null: the file was new, so all
   * of it is added. `fallback`: an edit's replaced and new text, for when
   * the earlier version is gone. The comparison is its own chunk, loaded on
   * first open. */
  import Dialog from "./Dialog.svelte";

  let {
    projectId,
    fileId,
    fromVersionId,
    toVersionId,
    title,
    fallback = null,
    onclose,
  }: {
    projectId: string;
    fileId: string;
    fromVersionId: string | null;
    toVersionId: string;
    title: string;
    fallback?: { old: string; new: string } | null;
    onclose: () => void;
  } = $props();

  const loadDiff = () => import("./DiffView.svelte");
</script>

<Dialog name="changes" {title} {onclose}>
  <div
    class="changes-body"
    data-project={projectId}
    data-file={fileId}
    data-from={fromVersionId ?? ""}
    data-to={toVersionId}
    data-fallback={fallback === null ? undefined : "edit"}
  >
    {#await loadDiff()}
      <p class="changes-note" role="status">Comparing…</p>
    {:then diff}
      <diff.default {projectId} {fileId} {fromVersionId} {toVersionId} {fallback} />
    {:catch}
      <p class="changes-note error" role="alert">This part of the app couldn't load. Reload the page.</p>
    {/await}
  </div>
</Dialog>

<style>
  .changes-body {
    flex: 1;
    min-height: 0;
    display: flex;
    flex-direction: column;
  }

  .changes-note {
    margin: 0;
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  .changes-note.error {
    color: var(--danger);
  }
</style>
