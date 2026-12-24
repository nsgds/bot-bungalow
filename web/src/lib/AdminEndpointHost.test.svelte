<script lang="ts">
  import AdminEndpoint from "./AdminEndpoint.svelte";
  import type { Me } from "./api";

  let { me, navigate }: { me: Me; navigate: (path: string) => void } = $props();
  let endpointId = $state("e1");

  export function go(next: string): void {
    endpointId = next;
  }
</script>

<AdminEndpoint {me} {navigate} {endpointId} />
