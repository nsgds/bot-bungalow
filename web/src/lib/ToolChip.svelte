<script lang="ts">
  /* One tool call of a stored tool turn, inside its fold: the result's
   * one-line summary, opening to the call's arguments and the result. Both
   * are plain text, never Markdown or HTML — a result is file content and
   * may hold anything. The detail carries a clipped result; the full text is
   * fetched the first time the chip opens. The pictures a call showed the
   * model are its row's attachments, drawn only while the chip is open.
   *
   * A call that changed a file names the version it wrote, with Show
   * changes (that call's change, from the version it was made from) and
   * Open in Files, and a line when the file, that version, or its being the
   * latest has changed since. Its arguments read as text: the path, then an
   * edit's replaced and new text, or the first part of what was written
   * with Show all (the detail clips a write call's arguments; the whole
   * call is fetched). An edit's texts stand in for its change when the
   * version it was made from is gone, and only whole: Show changes on a
   * clipped edit fetches the call first. A deferred call was not run, so
   * it reads muted, never as a failure.
   *
   * A send_message call that sent reads "Sent to Researcher · waiting" (then
   * read, or why it wasn't delivered) — a question "Asked Researcher ·
   * waiting to be answered" — and opens to whom and the message as
   * plain text, clipped like a write's; list_chats has no arguments to show.
   *
   * A write refused as a proposal (its row's `proposal`; the reply carried,
   * or its chat holds, another chat's message) is not a failure: under its
   * head, always shown, the proposal's line with Show change and Apply; nor
   * is a write the reply had proposed already.
   *
   * Paths and arguments show a bidi control or an invisible character as a
   * marker (RevealedText), never raw. */
  import { api, TOOL_PREVIEW_CHARS, type Message, type ToolCall } from "./api";
  import AttachmentList from "./AttachmentList.svelte";
  import { baseName, formatSize } from "./attachments";
  import ChangesDialog from "./ChangesDialog.svelte";
  import { formatK } from "./contextMeter";
  import { messageArguments, nameText, partyName, sentLabel, wasAsked } from "./mail";
  import { LIST_CHATS, SEND_MESSAGE, type MentionChat } from "./mentions";
  import { build, plainLeftClick, type Route } from "./router";
  import type { ProposalBoard } from "./proposalBoard.svelte";
  import ProposalLine from "./ProposalLine.svelte";
  import RevealedText from "./RevealedText.svelte";
  import { isProposal, isRepeatedProposal } from "./proposals";
  import { slashParts } from "./turns";
  import { changeVerb, isClipped, isWriteTool, writeArguments } from "./writeCalls";

  let {
    conversationId,
    projectId = null,
    stepId = null,
    call,
    result,
    chats = null,
    board = null,
    running = false,
    onnavigate = undefined,
  }: {
    conversationId: string;
    /* The chat's project, for a changed file's links; null in a Simple chat. */
    projectId?: string | null;
    /* The step row the call is on, to fetch a clipped call whole. */
    stepId?: string | null;
    /* The call as stored on its step row; null when the row lacks it. */
    call: ToolCall | null;
    /* Its tool row; null when none was stored. */
    result: Message | null;
    /* The project's chats, to tell apart two of one title; null when unknown. */
    chats?: readonly MentionChat[] | null;
    /* The chat's proposals in flight; null: a proposal is drawn as text. */
    board?: ProposalBoard | null;
    /* Its reply is still running. */
    running?: boolean;
    onnavigate?: ((route: Route) => void) | undefined;
  } = $props();

  let open = $state(false);
  let full = $state<string | null>(null);
  let loading = $state(false);
  let failed = $state(false);
  /* A write call fetched whole, and whether its text is shown whole. */
  let wholeCall = $state<ToolCall | null>(null);
  let expanded = $state(false);
  let callLoading = $state(false);
  let callFailed = $state(false);
  let showingChanges = $state(false);

  const sent = $derived(result?.tool_status === "error" ? null : (result?.sent ?? null));
  const summary = $derived(
    sent !== null ? sentLabel(sent, chats) : (result?.tool_summary ?? result?.tool_name ?? call?.name ?? "Tool call"),
  );
  const proposal = $derived(isProposal(result?.proposal) ? result.proposal : null);
  const isError = $derived(
    result?.tool_status === "error" && proposal === null && !(result !== null && isRepeatedProposal(result)),
  );
  const isDeferred = $derived(result?.tool_status === "deferred");
  const DEFERRED_NOTE = "Not run yet: runs in the next step";
  const ASKED_CHIP_NOTE =
    "It asked for an answer before answers existed, so it went as a note and can't be answered. Ask again to get an answer.";
  /* The server's summary for a deferred call already says so. */
  const deferredNote = $derived(isDeferred && !summary.startsWith("Not run yet"));
  /* Code points, as the server counts; a preview's .length is UTF-16 units. */
  const clipped = $derived(result !== null && (result.content_chars ?? 0) > TOOL_PREVIEW_CHARS);

  const toolName = $derived(call?.name ?? result?.tool_name ?? null);
  const change = $derived(result?.change ?? null);
  const message = $derived(call !== null && toolName === SEND_MESSAGE ? messageArguments(wholeCall ?? call) : null);
  const recipient = $derived(sent === null ? null : partyName(sent.to, chats));
  const recipientRoute = $derived<Route | null>(
    recipient === null || recipient.id === null ? null : { kind: "chat", id: recipient.id },
  );
  const args = $derived.by(() => {
    if (call === null) return null;
    if (message !== null) {
      return { path: null, text: message.text, oldText: null, newText: null, replaceAll: false };
    }
    return isWriteTool(toolName) ? writeArguments({ ...(wholeCall ?? call), name: toolName ?? call.name }) : null;
  });
  const callClipped = $derived(call !== null && wholeCall === null && isClipped(call));
  const written = $derived(args?.text ?? null);
  const writtenChars = $derived(written === null ? 0 : [...written].length);
  const shownText = $derived(
    written === null || expanded || writtenChars <= TOOL_PREVIEW_CHARS
      ? (written ?? "")
      : [...written].slice(0, TOOL_PREVIEW_CHARS).join(""),
  );
  const canExpand = $derived(args !== null && !expanded && (callClipped || writtenChars > TOOL_PREVIEW_CHARS));
  /* Under a call shown in part (the detail's clip, or the preview's). */
  const sizeLine = $derived(
    callClipped
      ? `Shown in part: about ${formatK(call?.arguments_chars ?? 0)} characters in all.`
      : `Shown in part: ${formatSize(new TextEncoder().encode(written ?? "").length)} in all.`,
  );
  const fileId = $derived(change !== null && !change.gone ? change.file_id : null);
  const fileRoute = $derived<Route | null>(
    fileId !== null && projectId !== null ? { kind: "project", id: projectId, file: fileId } : null,
  );
  const canShowChanges = $derived(fileId !== null && projectId !== null && change !== null && !change.version_gone);
  /* An edit's texts, whole, for Show changes when its earlier version is
   * gone; never a clipped call's, which would diff a part as the edit. */
  const fallback = $derived(
    args !== null && !callClipped && args.oldText !== null && args.newText !== null
      ? { old: args.oldText, new: args.newText }
      : null,
  );
  const caption = $derived.by((): string | null => {
    if (change === null) return null;
    if (change.gone) return "The file was deleted";
    if (change.version_gone) return "That version was deleted";
    if (change.latest_number !== null && change.latest_number > change.number) return "A newer version exists";
    return null;
  });

  /* A call with nothing in it (list_chats takes no arguments). */
  function isEmptyCall(item: ToolCall): boolean {
    return typeof item.raw_arguments !== "string" && item.arguments.trim() === "{}";
  }

  /* What the model wrote: pretty-printed when it parses; a malformed call
   * shows the text it actually wrote. */
  function argumentsText(item: ToolCall): string {
    if (typeof item.raw_arguments === "string") return item.raw_arguments;
    try {
      return JSON.stringify(JSON.parse(item.arguments), null, 2);
    } catch {
      return item.arguments;
    }
  }

  async function toggle(): Promise<void> {
    open = !open;
    if (!open || !clipped || full !== null || loading || result === null) return;
    loading = true;
    failed = false;
    try {
      full = (await api.conversations.getToolResult(conversationId, result.id)).content;
    } catch {
      failed = true;
    } finally {
      loading = false;
    }
  }

  async function showAll(): Promise<void> {
    if (callLoading || call === null) return;
    if (!callClipped) {
      expanded = true;
      return;
    }
    if (await fetchWhole()) expanded = true;
  }

  /* The call whole, from its step row: false when it couldn't be had. */
  async function fetchWhole(): Promise<boolean> {
    if (call === null) return false;
    callLoading = true;
    callFailed = false;
    try {
      const found =
        stepId === null
          ? undefined
          : (await api.conversations.getStepCalls(conversationId, stepId)).tool_calls?.find((item) => item.id === call.id);
      if (found === undefined) callFailed = true;
      else wholeCall = found;
      return found !== undefined;
    } catch {
      callFailed = true;
      return false;
    } finally {
      callLoading = false;
    }
  }

  /* A clipped edit's texts come whole while the dialog opens. */
  function showChanges(): void {
    showingChanges = true;
    if (callClipped && toolName === "edit_file" && !callLoading) void fetchWhole();
  }

  function follow(event: MouseEvent, route: Route): void {
    if (onnavigate === undefined || !plainLeftClick(event)) return;
    event.preventDefault();
    onnavigate(route);
  }
</script>

<div class="tool-chip" class:error={isError} class:deferred={isDeferred} class:proposal={proposal !== null}>
  <button type="button" class="chip-head" aria-expanded={open} onclick={() => void toggle()}>
    <span class="arrow" aria-hidden="true">{open ? "▾" : "▸"}</span>
    <bdi class="chip-summary"
      >{#each slashParts(summary) as part, index (index)}{#if index > 0}<wbr />{/if}<RevealedText
          text={part}
        />{/each}</bdi
    >
    {#if deferredNote}<span class="chip-note">{DEFERRED_NOTE}</span>{/if}
  </button>
  {#if proposal !== null && projectId !== null && board !== null}
    <div class="chip-proposal">
      <ProposalLine
        {conversationId}
        {projectId}
        {proposal}
        change={result?.change ?? null}
        {board}
        {running}
        {onnavigate}
      />
    </div>
  {/if}
  {#if open}
    <div class="chip-body">
      {#if change !== null}
        <p class="chip-change">
          <bdi
            >{`${changeVerb(change.action)} `}{#each slashParts(change.path) as part, index (index)}{#if index > 0}<wbr
                />{/if}<RevealedText text={part} />{/each}{` (version ${change.number})`}</bdi
          >{#if canShowChanges}{" · "}<button type="button" class="chip-link" onclick={showChanges}
              >Show changes</button
            >{/if}{#if fileRoute !== null}{@const route = fileRoute}{" · "}<a
              class="chip-link"
              href={build(route)}
              onclick={(event) => follow(event, route)}>Open in Files</a
            >{/if}
        </p>
        {#if caption !== null}
          <p class="chip-note">{caption}</p>
        {/if}
      {/if}
      {#if message !== null || sent !== null}
        {@const to = recipient === null ? (message?.to ?? null) : nameText(recipient)}
        {#if to !== null}
          <p class="chip-path">
            {"To "}<bdi><RevealedText text={to} /></bdi>{#if recipient?.deleted}{" (deleted)"}{/if}{#if recipientRoute !== null}{@const route =
                recipientRoute}{" · "}<a
                class="chip-link"
                href={build(route)}
                aria-label={`Open ${to}`}
                onclick={(event) => follow(event, route)}>Open</a
              >{/if}
          </p>
        {/if}
        {#if sent !== null && (wasAsked(sent) || (message?.wantsReply === true && sent.kind === "note"))}
          <p class="chip-note">{ASKED_CHIP_NOTE}</p>
        {/if}
      {/if}
      {#if call !== null && !(toolName === LIST_CHATS && isEmptyCall(call))}
        <div class="chip-label">{message !== null ? "Message" : "Arguments"}</div>
        {#if args !== null}
          {@const path = args.path ?? change?.path ?? null}
          {#if path !== null}
            <p class="chip-path"><bdi><RevealedText text={path} /></bdi></p>
          {/if}
          {#if toolName === "edit_file"}
            <div class="chip-label">{args.replaceAll ? "Replaced (every occurrence)" : "Replaced"}</div>
            <pre class="chip-text"><RevealedText text={args.oldText ?? ""} /></pre>
            <div class="chip-label">With</div>
            <pre class="chip-text"><RevealedText text={args.newText ?? ""} /></pre>
          {:else}
            <pre class="chip-text"><RevealedText text={shownText} /></pre>
          {/if}
          {#if canExpand}
            <p class="chip-note">
              {sizeLine}
              <button
                type="button"
                class="chip-link"
                aria-disabled={callLoading ? "true" : undefined}
                onclick={() => void showAll()}>Show all</button
              >
            </p>
          {/if}
          {#if callLoading}
            <p class="chip-note">Loading the whole call…</p>
          {:else if callFailed}
            <p class="chip-note">Couldn't load the whole call.</p>
          {/if}
        {:else}
          <pre class="chip-text"><RevealedText text={argumentsText(call)} /></pre>
        {/if}
      {/if}
      {#if result !== null}
        <div class="chip-label">Result</div>
        <pre class="chip-text">{full ?? result.content}</pre>
        {#if loading}
          <p class="chip-note">Loading the full result…</p>
        {:else if failed}
          <p class="chip-note">Couldn't load the full result.</p>
        {/if}
        {#if (result.attachments ?? []).length > 0}
          <div class="chip-label">Pictures</div>
          <div class="chip-pictures">
            <AttachmentList attachments={result.attachments} {onnavigate} />
          </div>
        {/if}
      {/if}
    </div>
  {/if}
</div>
{#if showingChanges && change !== null && projectId !== null && fileId !== null}
  <ChangesDialog
    {projectId}
    {fileId}
    fromVersionId={change.parent_version_id}
    toVersionId={change.version_id}
    title={`Changes in ${baseName(change.path)}, version ${change.number}`}
    {fallback}
    onclose={() => (showingChanges = false)}
  />
{/if}

<style>
  .tool-chip {
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg-elev);
    min-width: 0;
  }

  /* A failed call reads quieter, and dashed where colour can't say it. */
  .tool-chip.error {
    border-style: dashed;
  }

  .tool-chip.error .chip-head {
    color: var(--fg-dim);
  }

  /* Not run yet (a call after a write in its step): muted, but solid —
   * it didn't fail. */
  .tool-chip.deferred .chip-head {
    color: var(--fg-dim);
  }

  .chip-head .chip-note {
    flex-shrink: 0;
  }

  /* A proposal's line, under the head whether the chip is open or not. */
  .chip-proposal {
    padding: 0 0.6rem 0.35rem 1.5rem;
    font-size: 0.85rem;
  }

  .chip-head {
    display: flex;
    align-items: baseline;
    gap: 0.4rem;
    width: 100%;
    min-height: 1.75rem;
    background: none;
    border: 0;
    color: var(--fg);
    font: inherit;
    font-size: 0.85rem;
    padding: 0.3rem 0.6rem;
    cursor: pointer;
    text-align: left;
  }

  .arrow {
    font-size: 0.75rem;
    color: var(--fg-dim);
  }

  .chip-summary {
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .chip-body {
    border-top: 1px solid var(--border);
    padding: 0.45rem 0.6rem 0.55rem;
  }

  .chip-label {
    font-size: 0.75rem;
    color: var(--fg-dim);
    margin: 0.2rem 0;
  }

  .chip-text {
    margin: 0 0 0.35rem;
    max-height: 20rem;
    overflow: auto;
    padding: 0.4rem 0.5rem;
    border: 1px solid var(--border);
    border-radius: 6px;
    background: var(--bg);
    font-size: 0.8rem;
    line-height: 1.45;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }

  .chip-note {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .chip-change,
  .chip-path {
    margin: 0 0 0.35rem;
    font-size: 0.85rem;
    overflow-wrap: anywhere;
  }

  .chip-link {
    background: none;
    border: 0;
    padding: 0;
    color: var(--accent-text);
    font: inherit;
    text-decoration: underline;
    cursor: pointer;
  }

  .chip-link[aria-disabled="true"] {
    cursor: default;
  }

  /* Thumbnails, not the transcript's bounded images: an image is held to
   * the height of a PDF's page strip. */
  .chip-pictures :global(.thumb img) {
    max-height: 5.5rem;
  }
</style>
