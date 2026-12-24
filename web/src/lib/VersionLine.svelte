<script lang="ts">
  /* A project attachment's line at the top of its viewer: where the version
   * the chat was sent stands now, "Open it in Files" when a newer one
   * exists (the viewer closes, then the shell navigates; a modified click
   * is the browser's), and, from one GET of the file while it exists, where
   * it lives now when it moved or was renamed since. A failed GET adds
   * nothing. */
  import { onMount } from "svelte";
  import { api, type AttachmentProject } from "./api";
  import { pathChanged, sentVersionLine } from "./fileWords";
  import { build, plainLeftClick, type Route } from "./router";

  let {
    project,
    label,
    onclose,
    onnavigate = undefined,
  }: {
    project: AttachmentProject;
    /* The file's path when it was attached (the attachment's filename). */
    label: string;
    onclose: () => void;
    onnavigate?: ((route: Route) => void) | undefined;
  } = $props();

  let now = $state<string | null>(null);

  const route = $derived<Route | null>(
    project.file_id === null ? null : { kind: "project", id: project.project_id, file: project.file_id },
  );

  onMount(() => {
    const { project_id: projectId, file_id: fileId } = project;
    if (fileId === null) return;
    let gone = false;
    api.files
      .get(projectId, fileId)
      .then(({ entry, path }) => {
        const current = [...path.map((step) => step.name), entry.name].join("/");
        if (!gone && pathChanged(label, current)) now = current;
      })
      .catch(() => {});
    return () => {
      gone = true;
    };
  });

  function open(event: MouseEvent, to: Route): void {
    if (onnavigate === undefined || !plainLeftClick(event)) return;
    event.preventDefault();
    onclose();
    onnavigate(to);
  }
</script>

<div class="version-line" class:newer={project.newer && route !== null}>
  <p>
    {sentVersionLine(project)}
    {#if project.newer && route !== null}
      {@const to = route}
      <a href={build(to)} onclick={(event) => open(event, to)}>Open it in Files</a>
    {/if}
  </p>
  {#if now !== null}
    <p class="now">Now “{now}”.</p>
  {/if}
</div>

<style>
  .version-line {
    flex-shrink: 0;
    display: flex;
    flex-direction: column;
    gap: 0.15rem;
    padding: 0.4rem 0.6rem;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg);
    font-size: 0.85rem;
  }

  .version-line.newer {
    border-color: var(--accent);
  }

  p {
    margin: 0;
    overflow-wrap: anywhere;
  }

  a {
    color: var(--accent-text);
    white-space: nowrap;
  }

  .now {
    color: var(--fg-dim);
  }
</style>
