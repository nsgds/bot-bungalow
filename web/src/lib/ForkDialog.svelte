<script lang="ts">
  import { endpointGroups } from "./modelGroups";
  /* Fork from here (M18), in the shared Dialog shell: a title, the model
   * the new chat runs on (any live one; this is the only way to change a
   * chat's model), and what the server's dry run says about it — whether
   * it fits, where the conversation goes, what a model that builds on its
   * own reasoning will miss. Too long for the model, Fork waits until
   * "Leave out the oldest part" is ticked (unticked by default) or the
   * dialog is closed to fork from an earlier message. */
  import { untrack } from "svelte";
  import { api, type Conversation, type ForkCheck, type ModelOption } from "./api";
  import Dialog from "./Dialog.svelte";
  import { describeApiError } from "./format";
  import { forkTitle, forkCopyText, forkFitText, forkLeaveOutText } from "./fork";

  let {
    conversationId,
    atMessageId,
    sourceTitle,
    endpointId,
    model,
    fromUser,
    onforked,
    onclose,
  }: {
    conversationId: string;
    atMessageId: string;
    sourceTitle: string;
    endpointId: string;
    model: string;
    /* Forked at a person's message: it becomes the draft. */
    fromUser: boolean;
    onforked: (conversation: Conversation) => void;
    onclose: () => void;
  } = $props();

  let title = $state(untrack(() => forkTitle(sourceTitle)));
  let models = $state<ModelOption[] | null>(null);
  let chosen = $state("");
  let check = $state<ForkCheck | null>(null);
  let checking = $state(false);
  let leaveOut = $state(false);
  let busy = $state(false);
  let error = $state<string | null>(null);
  let sequence = 0;

  const key = (endpoint: string, name: string): string => `${endpoint}\u0000${name}`;
  const option = $derived(models?.find((m) => key(m.endpoint_id, m.model) === chosen) ?? null);
  const groups = $derived(endpointGroups(models ?? []));
  const ready = $derived(
    option !== null && check !== null && !checking && !busy && (check.fits || (check.leave_out !== null && leaveOut)),
  );

  $effect(() => {
    void (async () => {
      let found: ModelOption[];
      try {
        found = await api.models();
      } catch (cause) {
        error = describeApiError(cause, "load the models");
        return;
      }
      /* As the new-chat picker: live models only, in the listing's order. */
      models = found.filter((m) => m.live !== false);
      const current = models.find((m) => m.endpoint_id === untrack(() => endpointId) && m.model === untrack(() => model));
      const first = current ?? models[0];
      if (first !== undefined) chosen = key(first.endpoint_id, first.model);
    })();
  });

  $effect(() => {
    const picked = option;
    if (picked === null) return;
    untrack(() => void reckon(picked));
  });

  function body(picked: ModelOption, leave = false) {
    return {
      at_message_id: atMessageId,
      endpoint_id: picked.endpoint_id,
      model: picked.model,
      title: title.trim() || null,
      leave_out_oldest: leave,
    };
  }

  async function reckon(picked: ModelOption): Promise<void> {
    const mine = ++sequence;
    checking = true;
    error = null;
    leaveOut = false;
    try {
      const found = await api.conversations.forkCheck(conversationId, body(picked));
      if (mine === sequence) check = found;
    } catch (cause) {
      if (mine === sequence) {
        check = null;
        error = describeApiError(cause, "check the fork");
      }
    } finally {
      if (mine === sequence) checking = false;
    }
  }

  async function submit(): Promise<void> {
    if (!ready || option === null) return;
    busy = true;
    error = null;
    try {
      onforked(await api.conversations.fork(conversationId, body(option, leaveOut)));
    } catch (cause) {
      error = describeApiError(cause, "fork this chat");
      busy = false;
    }
  }
</script>

<Dialog name="fork" title="Fork from here" {onclose}>
  <form
    class="fork-body"
    onsubmit={(event) => {
      event.preventDefault();
      void submit();
    }}
  >
    <label class="field">
      <span>Title</span>
      <input type="text" bind:value={title} maxlength="60" />
    </label>
    <label class="field">
      <span>Model</span>
      {#if models === null}
        <span class="note">Loading…</span>
      {:else}
        <select bind:value={chosen} disabled={models.length === 0}>
          {#if groups.length > 1}
            {#each groups as group (group.id)}
              <optgroup label={group.name}>
                {#each group.options as m (key(m.endpoint_id, m.model))}
                  <option value={key(m.endpoint_id, m.model)}>{m.display_name}</option>
                {/each}
              </optgroup>
            {/each}
          {:else}
            {#each models as m (key(m.endpoint_id, m.model))}
              <option value={key(m.endpoint_id, m.model)}>{m.display_name}</option>
            {/each}
          {/if}
        </select>
        {#if models.length === 0}
          <span class="note">All models are currently unavailable.</span>
        {/if}
      {/if}
    </label>
    {#if check !== null}
      <p class="note">{forkCopyText(check.copied_turns, fromUser, check.draft_attachments)}</p>
      {#if check.other_endpoint !== null}
        <p class="note warn">The whole conversation so far will be sent to {check.other_endpoint.name}.</p>
      {/if}
      {#if check.replays_reasoning && option !== null}
        <p class="note">
          Earlier replies come from another model and carry no reasoning for {option.display_name} to build on; it may
          work best from a summary (Compact this chat first).
        </p>
      {/if}
      {#if !check.fits && option !== null}
        <p class="note warn" role="status">{forkFitText(check, option.display_name)}</p>
        {#if check.leave_out !== null}
          <label class="leave-out">
            <input type="checkbox" bind:checked={leaveOut} />
            <span>Leave out the oldest part — {forkLeaveOutText(check.leave_out)}</span>
          </label>
        {/if}
      {/if}
    {:else if checking}
      <p class="note">Checking…</p>
    {/if}
    {#if error !== null}
      <p class="note error" role="alert">{error}</p>
    {/if}
    <div class="buttons">
      <button type="button" class="secondary" onclick={onclose}>Cancel</button>
      <button type="submit" class="primary" aria-disabled={ready ? undefined : "true"}>
        {busy ? "Forking…" : "Fork"}
      </button>
    </div>
  </form>
</Dialog>

<style>
  .fork-body {
    display: flex;
    flex-direction: column;
    gap: 0.6rem;
    overflow: auto;
    min-height: 0;
  }

  .field {
    display: flex;
    flex-direction: column;
    gap: 0.25rem;
    font-size: 0.85rem;
  }

  .field input,
  .field select {
    font: inherit;
    padding: 0.35rem 0.5rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--bg);
    color: var(--fg);
    min-width: 0;
  }

  .note {
    margin: 0;
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  .note.warn {
    color: var(--fg);
  }

  .note.error {
    color: var(--danger, #c33);
  }

  .leave-out {
    display: flex;
    gap: 0.5rem;
    align-items: flex-start;
    font-size: 0.85rem;
  }

  .buttons {
    display: flex;
    justify-content: flex-end;
    gap: 0.5rem;
  }

  .buttons button {
    font: inherit;
    font-size: 0.85rem;
    padding: 0.3rem 0.9rem;
    border-radius: 0.375rem;
    cursor: pointer;
    min-height: 2.25rem;
  }

  .primary {
    background: none;
    color: var(--accent-text);
    border: 1px solid var(--accent);
  }

  .secondary {
    background: none;
    color: var(--fg);
    border: 1px solid var(--border);
  }

  .primary[aria-disabled="true"] {
    opacity: 0.6;
    cursor: default;
  }
</style>
