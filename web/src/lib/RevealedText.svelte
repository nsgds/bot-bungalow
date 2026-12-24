<script lang="ts">
  /* Model-written text as text nodes, each character that would change how
   * it reads without showing itself drawn as a marker (invisible.ts), as
   * the diff draws them. */
  import { revealHidden } from "./invisible";

  let { text }: { text: string } = $props();
</script>

{#each revealHidden(text) as part, index (index)}{#if part.mark}<span class="hidden-mark">{part.text}</span
    >{:else}{part.text}{/if}{/each}

<style>
  .hidden-mark {
    border: 1px solid var(--border);
    border-radius: 0.2rem;
    padding: 0 0.1rem;
    color: var(--fg);
    font-family: var(--font-body);
    font-size: 0.75em;
    white-space: nowrap;
  }
</style>
