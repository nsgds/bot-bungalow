<script module lang="ts">
  let revision = $state(0);

  /* The project's upload revision moving on, as FileBrowser passes it when
   * uploads land. */
  export function bump(): void {
    revision += 1;
  }
</script>

<script lang="ts">
  /* A host for MovePicker.test.ts that can change the `revision` prop. */
  import type { ComponentProps } from "svelte";
  import MovePicker from "./MovePicker.svelte";

  let props: Omit<ComponentProps<typeof MovePicker>, "revision"> = $props();
  revision = 0;
</script>

<MovePicker {...props} {revision} />
