<script module lang="ts">
  /* The one label the header button and the dialog title share. A project
   * chat's viewer also shows the tools, whether or not its model has any. */
  export function systemPromptLabel(name: string | null, withTools = false): string {
    const named = name !== null && name !== "";
    if (!withTools) return named ? `System prompt — ${name}` : "System prompt";
    return named ? `System prompt — ${name}, and tools` : "System prompt and tools";
  }
</script>

<script lang="ts">
  /* The conversation's pinned system prompt, read-only, in the shared
   * Dialog — replacing the M3 top-of-transcript strip, whose expansion
   * scrolled the reader to the top of the transcript and lost their place.
   * Plain text in a <pre>, not markdown: what is shown is byte-for-byte
   * what is sent upstream as the system message. A project chat adds the
   * tool definitions its next request carries, as text, under the prompt;
   * one scroll container holds both. Its intro says what those tools let
   * the model do: read the files, change them too, see their pictures. */
  import type { ToolDefinition } from "./api";
  import Dialog from "./Dialog.svelte";
  import { isWriteTool } from "./writeCalls";

  let {
    name,
    body,
    tools = null,
    project = false,
    hadTools = false,
    onclose,
  }: {
    name: string | null;
    /* null: the chat has no prompt of its own (a project chat's viewer
     * opens anyway, for its tools). */
    body: string | null;
    tools?: ToolDefinition[] | null;
    project?: boolean;
    /* The chat holds earlier tool steps. */
    hadTools?: boolean;
    onclose: () => void;
  } = $props();

  const offered = $derived(tools !== null && tools.length > 0);
  /* `view_file` among them: the tools show it pictures too. */
  const pictures = $derived((tools ?? []).some((tool) => tool.function.name === "view_file"));
  /* The write tools among them. Without them a tools model is on a server
   * that doesn't report reply length, which a change needs. */
  const writes = $derived((tools ?? []).some((tool) => isWriteTool(tool.function.name)));
</script>

<Dialog name="system-prompt" title={systemPromptLabel(name, project)} {onclose}>
  <div class="content">
    {#if project}
      <h3>This chat's prompt</h3>
    {/if}
    {#if body !== null}
      <pre class="body">{body}</pre>
    {:else}
      <p class="none">This chat sends no system prompt of its own.</p>
    {/if}
    {#if project}
      <h3>Tools</h3>
      {#if offered}
        <p class="intro">
          {#if writes}
            This chat's model reads and changes the project's files{#if pictures}, and sees pictures of them
              (<code>view_file</code>){/if}.
          {:else}
            This chat's model reads the project's files{#if pictures}{" "}and sees pictures of them
              (<code>view_file</code>){/if}; it can't change them (the server it runs on doesn't report reply
            length; an admin can turn that on).
          {/if}
          What it is told about the file tools, exactly as sent (spaced out here for reading). The model's own
          software may add instructions of its own.
        </p>
        <pre class="tools">{JSON.stringify(tools, null, 2)}</pre>
      {:else}
        <p class="none">
          None. This chat's model isn't set up for tool calls, so it can't read the project's files
          on its own — attach them instead.{hadTools ? " Earlier file reads are sent to it as text." : ""}
        </p>
      {/if}
    {/if}
  </div>
</Dialog>

<style>
  .content {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }

  h3 {
    margin: 0.3rem 0 0;
    font-size: 0.9rem;
    font-weight: 600;
  }

  h3:first-child {
    margin-top: 0;
  }

  .body,
  .tools {
    flex-shrink: 0;
    margin: 0;
    padding: 0.6rem 0.7rem;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg);
    font: inherit;
    font-size: 0.9rem;
    line-height: 1.5;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }

  .tools {
    font-family: var(--font-mono);
    font-size: 0.8rem;
  }

  .intro,
  .none {
    margin: 0;
    font-size: 0.85rem;
    color: var(--fg-dim);
  }
</style>
