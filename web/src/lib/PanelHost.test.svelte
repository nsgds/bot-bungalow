<script lang="ts">
  /* A host for Panel.test.ts: children snippets cannot be passed from a
   * .ts test, so this component provides them. */
  import Panel from "./Panel.svelte";
  let { onclose }: { onclose: () => void } = $props();
</script>

<Panel name="test-panel" title="A title" {onclose}>
  <p>hello</p>
</Panel>
