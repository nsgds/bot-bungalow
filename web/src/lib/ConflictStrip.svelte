<script lang="ts">
  /* One name clash of an upload batch at a time: the question, Replace (a
   * file over a file only), Keep both and Skip, and "Do the same for the
   * other N" while more wait. Shared by the Files page's upload queue and
   * the message composer; the host moves focus after a choice (the next
   * question's sentence is focusable). */
  import { conflictText, coverageHint } from "./fileWords";
  import type { ConflictChoice, UploadItem } from "./uploads.svelte";

  let {
    conflicts,
    doSame = $bindable(),
    hint = null,
    class: extra = "",
    onchoose,
  }: {
    /* The batch's items waiting on a choice; the first is asked. */
    conflicts: UploadItem[];
    doSame?: boolean | undefined;
    /* A host's line under the choices. */
    hint?: string | null;
    class?: string;
    onchoose: (item: UploadItem, choice: ConflictChoice) => void;
  } = $props();

  const item = $derived(conflicts[0]);
  const others = $derived(conflicts.length - 1);
  const files = $derived(conflicts.filter((row) => row.key !== item.key && row.conflictKind === "file").length);
</script>

<div class="strip forms {extra}" role="group" aria-labelledby="conflict-{item.key}">
  <p id="conflict-{item.key}" tabindex="-1"
    >{conflictText(item.conflictKind ?? "file", item.name, item.folderLabel, item.existing)}</p
  >
  <div class="choices">
    {#if item.conflictKind === "file"}
      <button type="button" class="secondary small" onclick={() => onchoose(item, "replace")}>Replace</button>
    {/if}
    <button type="button" class="secondary small" onclick={() => onchoose(item, "keep_both")}>Keep both</button>
    <button type="button" class="secondary small" onclick={() => onchoose(item, "skip")}>Skip</button>
  </div>
  {#if others > 0}
    <label class="check">
      <input type="checkbox" bind:checked={doSame} />
      Do the same for the other {others}
    </label>
    {#if item.conflictKind === "file" && files < others}
      <p class="hint">{coverageHint("Replace", files, others)}</p>
    {/if}
  {/if}
  {#if hint !== null}
    <p class="hint host">{hint}</p>
  {/if}
</div>

<style>
  .strip {
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    padding: 0.55rem 0.7rem;
    border: 1px solid var(--accent);
    border-radius: 8px;
    background: var(--bg);
  }

  .strip p {
    margin: 0;
    overflow-wrap: anywhere;
  }

  /* A programmatic focus target only. */
  .strip p:focus {
    outline: none;
  }

  .choices {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
  }

  .hint {
    font-size: 0.82rem;
    color: var(--fg-dim);
  }
</style>
