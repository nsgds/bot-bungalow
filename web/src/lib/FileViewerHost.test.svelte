<script module lang="ts">
  let revision = $state(0);

  /* A project's upload revision moving on, as FileBrowser passes it when
   * uploads land. */
  export function bump(): void {
    revision += 1;
  }
</script>

<script lang="ts">
  /* A host for FileViewer.test.ts that can change the `revision` prop. */
  import FileViewer from "./FileViewer.svelte";

  revision = 0;
</script>

<FileViewer projectId="p1" fileId="f1" {revision} onclose={() => {}} />
