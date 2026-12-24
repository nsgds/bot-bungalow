<script lang="ts">
  /* A host for FileBrowser.test.ts standing in for the shell: the URL
   * decides the `file` prop, navigate pushes or replaces like App's, and
   * its popstate listener is registered before the page's, as App's is.
   * The `.project` box is the scroll container the page saves. */
  import { onDestroy } from "svelte";
  import FileBrowser from "./FileBrowser.svelte";
  import { fileOf, parse } from "./router";

  let {
    projectId = "p1",
    log = [],
    shown = true,
  }: { projectId?: string; log?: Array<[string, string]>; shown?: boolean } = $props();

  const fromUrl = () => fileOf(parse(location.pathname) ?? { kind: "new" });
  let file = $state<string | null>(fromUrl());
  let heading = $state<HTMLElement | null>(null);

  function navigate(path: string, mode: "push" | "replace" = "push"): void {
    log.push([path, mode]);
    if (mode === "push") history.pushState({ from: location.pathname }, "", path);
    else history.replaceState(null, "", path);
    file = fromUrl();
  }

  const onPop = () => (file = fromUrl());
  window.addEventListener("popstate", onPop);
  onDestroy(() => window.removeEventListener("popstate", onPop));
</script>

<div class="project">
  <h2 tabindex="-1" bind:this={heading}>Files</h2>
  <FileBrowser {projectId} {file} {navigate} {heading} {shown} />
</div>
