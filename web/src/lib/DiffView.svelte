<script lang="ts">
  /* One file's change from one version to another, read-only: a unified
   * view with the earlier and later line numbers, a +/− sign, and each
   * added or removed line an <ins>/<del> with a hidden "added"/"removed",
   * so the meaning never rests on the tint. Unchanged runs away from the
   * changes fold into "N unchanged lines" disclosures. Both sides come from
   * the text route (1 MB each); a side cut short is "too large to compare"
   * with both downloads, and so is a change past the diff's bounds. The
   * earlier version deleted says so, then shows an edit's replaced and new
   * text when the caller has them. Given `texts` instead (a proposed
   * change: the file as it is against it applied), those two are compared,
   * with nothing to load or download; when they can't be (too many
   * changes, or the file as it is only read in part: `beforeCut`), the
   * text applying it would leave is shown whole. Text nodes only: a line is
   * never markup, and a character that would change how it reads without
   * showing itself (a bidi control, a zero-width one) is shown as a
   * marker. Imported only dynamically, so none of this is in the main
   * bundle. */
  import { api, ApiError, fileDownloadUrl } from "./api";
  import { compareTexts, type DiffBlock, type DiffLine, type DiffResult } from "./diff";
  import { isPlainObject } from "./format";
  import { revealHidden } from "./invisible";

  let {
    projectId = "",
    fileId = "",
    fromVersionId = null,
    toVersionId = "",
    fallback = null,
    texts = null,
  }: {
    projectId?: string;
    fileId?: string;
    /* null: the file was new, so all of it is added. */
    fromVersionId?: string | null;
    toVersionId?: string;
    /* An edit's replaced and new text, for when the earlier version is gone. */
    fallback?: { old: string; new: string } | null;
    /* `before` null: no such file yet, so all of `after` is added. */
    texts?: { before: string | null; after: string; beforeCut?: boolean } | null;
  } = $props();

  const created = $derived(texts !== null ? texts.before === null : fromVersionId === null);

  type State =
    | { kind: "loading" }
    | { kind: "failed" }
    | { kind: "not_text" }
    | { kind: "from_gone" }
    | { kind: "to_gone" }
    | { kind: "too_large" }
    | { kind: "done"; result: DiffResult };

  let view = $state<State>({ kind: "loading" });
  let opened = $state<ReadonlySet<number>>(new Set());
  let attempt = $state(0);

  /* An edit's texts are fragments: a line break closes each, so their last
   * lines aren't marked as lacking one. */
  const fallbackResult = $derived(fallback === null ? null : compareTexts(`${fallback.old}\n`, `${fallback.new}\n`));

  $effect(() => {
    const ids = [fromVersionId, toVersionId] as const;
    const given = texts;
    void attempt;
    let stale = false;
    opened = new Set();
    if (given !== null) {
      view = given.beforeCut === true ? { kind: "too_large" } : { kind: "done", result: compareTexts(given.before, given.after) };
      return;
    }
    view = { kind: "loading" };
    void load(ids[0], ids[1], () => stale);
    return () => {
      stale = true;
    };
  });

  function refusal(cause: unknown): "gone" | "not_text" | "failed" {
    if (cause instanceof ApiError && cause.status === 404) return "gone";
    if (cause instanceof ApiError && isPlainObject(cause.detail) && cause.detail.error === "no_preview") return "not_text";
    return "failed";
  }

  async function load(from: string | null, to: string, stale: () => boolean): Promise<void> {
    const [before, after] = await Promise.allSettled([
      from === null ? Promise.resolve(null) : api.files.text(projectId, fileId, from),
      api.files.text(projectId, fileId, to),
    ]);
    if (stale()) return;
    const toWhy = after.status === "rejected" ? refusal(after.reason) : null;
    const fromWhy = before.status === "rejected" ? refusal(before.reason) : null;
    if (toWhy === "gone") view = { kind: "to_gone" };
    else if (fromWhy === "gone") view = { kind: "from_gone" };
    else if (toWhy === "not_text" || fromWhy === "not_text") view = { kind: "not_text" };
    else if (before.status === "rejected" || after.status === "rejected") view = { kind: "failed" };
    else if (after.value.truncated || before.value?.truncated === true) view = { kind: "too_large" };
    else view = { kind: "done", result: compareTexts(before.value?.text ?? null, after.value.text) };
  }

  function toggle(index: number): void {
    const next = new Set(opened);
    if (!next.delete(index)) next.add(index);
    opened = next;
  }

  /* The whole text draws this many hidden characters as boxes; the rest
   * as marker text. */
  const WHOLE_MARKS = 500;

  const lines = (n: number) => `${n.toLocaleString("en-US")} ${n === 1 ? "line" : "lines"}`;

  function summary(result: Extract<DiffResult, { kind: "diff" }>, created: boolean): string {
    if (created) return `New file: ${lines(result.added)}.`;
    if (result.removed === 0) return `${lines(result.added)} added.`;
    if (result.added === 0) return `${lines(result.removed)} removed.`;
    return `${lines(result.added)} added, ${result.removed.toLocaleString("en-US")} removed.`;
  }
</script>

{#snippet cells(line: DiffLine, numbered: boolean, sign: string, label: string | null)}
  {#if numbered}<span class="no" aria-hidden="true">{line.old ?? ""}</span><span class="no" aria-hidden="true"
      >{line.new ?? ""}</span
    >{/if}<span class="sign" aria-hidden="true">{sign}</span><span class="code"
    >{#if label !== null}<span class="sr-only">{`${label}: `}</span>{/if}{@render shown(line.text)}{#if line.noEol}<span
        class="no-eol">{" (no line break at the end)"}</span
      >{/if}</span
  >
{/snippet}

{#snippet shown(text: string, maxMarks = Infinity)}{#each revealHidden(text, maxMarks) as part, index (index)}{#if part.mark}<span class="hidden-mark"
        >{part.text}</span
      >{:else}{part.text}{/if}{/each}{/snippet}

{#snippet row(line: DiffLine, numbered: boolean)}
  {#if line.kind === "add"}
    <ins class="diff-line add">{@render cells(line, numbered, "+", "added")}</ins>
  {:else if line.kind === "del"}
    <del class="diff-line del">{@render cells(line, numbered, "−", "removed")}</del>
  {:else}
    <div class="diff-line same">{@render cells(line, numbered, "", null)}</div>
  {/if}
{/snippet}

{#snippet diff(blocks: DiffBlock[], numbered: boolean)}
  <div class="diff" class:plain={!numbered} role="group" aria-label="Changes, line by line">
    {#each blocks as block, index (index)}
      {#if block.kind === "gap"}
        {@const open = opened.has(index)}
        <button type="button" class="diff-gap" aria-expanded={open} onclick={() => toggle(index)}
          ><span aria-hidden="true">{open ? "▾" : "▸"}</span>
          {block.lines.length.toLocaleString("en-US")} unchanged lines</button
        >
        {#if open}
          {#each block.lines as line, at (at)}{@render row(line, numbered)}{/each}
        {/if}
      {:else}
        {#each block.lines as line, at (at)}{@render row(line, numbered)}{/each}
      {/if}
    {/each}
  </div>
{/snippet}

<!-- Past what can be compared: both versions to download, or a proposal's
     text whole. -->
{#snippet uncompared()}
  {#if texts !== null}
    <p class="diff-summary">What the file would hold once this is applied:</p>
    <pre class="whole">{@render shown(texts.after, WHOLE_MARKS)}</pre>
  {:else}<p class="downloads">
    {#if fromVersionId !== null}
      <a href={fileDownloadUrl(projectId, fileId, fromVersionId)} download>Download the earlier version</a>
      <span aria-hidden="true">·</span>
    {/if}
    <a href={fileDownloadUrl(projectId, fileId, toVersionId)} download>Download the later version</a>
  </p>{/if}
{/snippet}

<div class="diff-view">
  {#if view.kind === "loading"}
    <p class="state" role="status">Comparing…</p>
  {:else if view.kind === "failed"}
    <p class="state error" role="alert">The versions couldn't be loaded to compare them.</p>
    <button type="button" class="secondary small retry" onclick={() => (attempt += 1)}>Try again</button>
  {:else if view.kind === "to_gone"}
    <p class="state">This version was deleted.</p>
  {:else if view.kind === "from_gone"}
    <p class="state">The earlier version was deleted.</p>
    {#if fallbackResult?.kind === "diff"}
      <p class="diff-summary">What this edit replaced, and with what:</p>
      {@render diff(fallbackResult.blocks, false)}
    {/if}
  {:else if view.kind === "not_text"}
    <p class="state">Changes can be shown for text files only.</p>
  {:else if view.kind === "too_large"}
    <p class="state">Too large to compare here.</p>
    {@render uncompared()}
  {:else if view.result.kind === "same"}
    <p class="state">
      {texts !== null ? "No change: applying it would leave the file as it is." : "No changes: both versions hold the same text."}
    </p>
  {:else if view.result.kind === "line_endings"}
    <p class="state">{texts !== null ? "Only line endings would change." : "Only line endings changed."}</p>
  {:else if view.result.kind === "too_many"}
    <p class="state">Too many changes to show line by line.</p>
    {@render uncompared()}
  {:else}
    <p class="diff-summary">{summary(view.result, created)}</p>
    {@render diff(view.result.blocks, true)}
  {/if}
</div>

<style>
  .diff-view {
    flex: 1;
    min-height: 0;
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }

  .state,
  .diff-summary,
  .downloads {
    margin: 0;
    font-size: 0.85rem;
  }

  .state {
    color: var(--fg-dim);
  }

  .state.error {
    color: var(--danger);
  }

  .diff-summary {
    color: var(--fg-dim);
  }

  .downloads a {
    color: var(--accent-text);
  }

  .retry {
    align-self: flex-start;
  }

  .diff {
    flex: 1;
    min-height: 0;
    overflow: auto;
    /* Contains the line labels read to screen readers. */
    position: relative;
    border: 1px solid var(--border);
    border-radius: 0.5rem;
    background: var(--bg);
    color: var(--fg);
    font-family: var(--font-mono);
    font-size: 0.8rem;
    line-height: 1.45;
  }

  .diff-line {
    display: grid;
    grid-template-columns: 2.6rem 2.6rem 1.1rem minmax(0, 1fr);
    border-left: 0.2rem solid transparent;
    text-decoration: none;
  }

  .diff.plain .diff-line {
    grid-template-columns: 1.1rem minmax(0, 1fr);
  }

  .diff-line.add {
    background: var(--accent-tint);
    color: var(--fg);
  }

  .diff-line.del {
    background: var(--danger-tint);
    color: var(--fg);
  }

  .no {
    padding: 0 0.4rem;
    text-align: right;
    color: var(--fg-dim);
    user-select: none;
  }

  /* On a tint the numbers are the line's own colour: --fg clears AA there. */
  .diff-line:is(.add, .del) .no {
    color: inherit;
  }

  .sign {
    text-align: center;
    user-select: none;
  }

  .code {
    padding-right: 0.5rem;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    unicode-bidi: isolate;
  }

  .whole {
    flex: 1;
    min-height: 0;
    overflow: auto;
    margin: 0;
    padding: 0.4rem 0.5rem;
    border: 1px solid var(--border);
    border-radius: 0.5rem;
    background: var(--bg);
    color: var(--fg);
    font-family: var(--font-mono);
    font-size: 0.8rem;
    line-height: 1.45;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    unicode-bidi: isolate;
  }

  /* A hidden character's marker: boxed, so it never reads as the text. */
  .hidden-mark {
    border: 1px solid var(--border);
    border-radius: 0.2rem;
    padding: 0 0.1rem;
    color: var(--fg);
    font-family: var(--font-body);
    font-size: 0.75em;
  }

  .no-eol {
    font-family: var(--font-body);
    font-style: italic;
  }

  .diff-gap {
    display: block;
    width: 100%;
    padding: 0.15rem 0.6rem;
    border: 0;
    border-block: 1px solid var(--border);
    background: var(--bg-elev);
    color: var(--fg-dim);
    font: inherit;
    font-family: var(--font-body);
    text-align: left;
    cursor: pointer;
  }

  .diff-gap:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }
</style>
