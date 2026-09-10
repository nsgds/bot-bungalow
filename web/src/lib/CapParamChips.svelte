<script lang="ts">
  /* The known cap-parameter names as chips under the free-text field,
   * on both admin pages. Chips, not a <datalist>: browsers filter a datalist
   * against the current value, so its arrow opened on nothing. The field
   * stays free text — an engine may want a name this list does not know. */
  import { CAP_PARAM_NAMES } from "./adminModels";

  let { value = $bindable() }: { value: string } = $props();
</script>

<div class="chips" role="group" aria-label="Known cap parameter names">
  {#each CAP_PARAM_NAMES as name (name)}
    <button
      type="button"
      class="chip"
      aria-pressed={value.trim() === name}
      onclick={() => (value = name)}
    >
      {name}
    </button>
  {/each}
</div>

<style>
  .chips {
    display: flex;
    flex-wrap: wrap;
    gap: 0.35rem;
    margin: -0.2rem 0 0.2rem;
  }

  .chip {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 0.75rem;
    padding: 0.1rem 0.55rem;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--bg-elev);
    color: var(--fg-dim);
  }

  .chip:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .chip[aria-pressed="true"] {
    color: var(--accent-text);
    border-color: var(--accent);
    background: var(--accent-tint);
  }
</style>
