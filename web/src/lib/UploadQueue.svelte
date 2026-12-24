<script lang="ts">
  /* A project's uploads, above its page's panels so they show in both
   * layouts and on either tab: one block per batch — progress while it
   * runs, the conflict strip, then a one-line summary with Retry, what was
   * not uploaded and why, and Dismiss. The live region says when a batch
   * starts, when names are taken and when it ends; never progress. After a
   * choice here focus goes to what took the control's place: the strip's
   * next question, the batch's summary, or what follows the queue. */
  import { tick } from "svelte";
  import { formatSize } from "./attachments";
  import ConflictStrip from "./ConflictStrip.svelte";
  import { decisionLine } from "./uploadStatus.svelte";
  import {
    batchBusy,
    batchCounts,
    cancel,
    cancelBatch,
    dismiss,
    itemsOf,
    resolve,
    retry,
    uploads,
    type ConflictChoice,
    type UploadBatch,
    type UploadItem,
  } from "./uploads.svelte";

  let {
    projectId,
    after = () => null,
  }: {
    projectId: string;
    /* What follows the queue: focus goes there when the last batch is dismissed. */
    after?: () => HTMLElement | null;
  } = $props();

  /* Rows shown while a batch runs; the rest are counted. */
  const ROWS_SHOWN = 5;

  const mine = $derived(uploads.batches.filter((batch) => batch.projectId === projectId));
  let doSame = $state<Record<string, boolean>>({});
  let announcement = $state("");
  let queue = $state<HTMLElement | null>(null);

  const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

  function summary(batch: UploadBatch): string {
    const counts = batchCounts(batch);
    const parts = [
      counts.uploaded > 0 ? `${counts.uploaded} uploaded` : "",
      counts.skipped > 0 ? `${counts.skipped} skipped` : "",
      counts.failed > 0 ? `${counts.failed} failed` : "",
      counts.cancelled > 0 ? `${counts.cancelled} cancelled` : "",
      counts.notUploaded > 0 ? `${counts.notUploaded} not uploaded` : "",
    ].filter((part) => part !== "");
    return parts.join(", ");
  }

  function progress(batch: UploadBatch): string {
    const counts = batchCounts(batch);
    /* Nothing is sending: the batch waits on the strip. */
    if (counts.active === 0 && counts.conflicts > 0) return decisionLine(counts.conflicts);
    const at = Math.min(counts.settled + 1, counts.total);
    return (
      `Uploading ${at} of ${counts.total} · ` +
      `${formatSize(counts.bytesSent)} of ${formatSize(counts.bytesTotal)}`
    );
  }

  function headLine(batch: UploadBatch, busy: boolean): string {
    if (batch.planning) return "Checking names…";
    if (busy) return progress(batch);
    return summary(batch) || batch.notice || "Nothing to upload";
  }

  function conflictsOf(batch: UploadBatch): UploadItem[] {
    return itemsOf(batch.id).filter((item) => item.state === "conflict");
  }

  function running(batch: UploadBatch): UploadItem[] {
    const rows = itemsOf(batch.id);
    const moving = rows.filter((item) => ["uploading", "finishing", "waiting"].includes(item.state));
    return [...moving, ...rows.filter((item) => item.state === "queued")];
  }

  function statusOf(item: UploadItem): string {
    switch (item.state) {
      case "queued":
        return "Queued";
      case "uploading":
        return item.kind === "dir" ? "Creating the folder…" : "";
      case "finishing":
        return "Finishing…";
      case "waiting":
        return "Waiting for your other upload…";
      case "failed":
        return item.error ?? "Failed";
      default:
        return "";
    }
  }

  function percent(item: UploadItem): number {
    if (item.size === 0) return item.state === "finishing" ? 100 : 0;
    return Math.min(100, Math.round((item.loaded / item.size) * 100));
  }

  /* A control that unmounts while focused would drop focus to <body>. After
   * `action`, focus goes to `pick`'s element in the batch, else its summary;
   * a batch gone hands it to a neighbour's summary, else to `after`. */
  async function act(
    batch: UploadBatch,
    action: () => void,
    pick: (section: HTMLElement) => HTMLElement | null = () => null,
  ): Promise<void> {
    const order = mine.map((row) => row.id);
    action();
    await tick();
    const section = (id: string) => queue?.querySelector<HTMLElement>(`[data-batch="${id}"]`) ?? null;
    const here = section(batch.id);
    if (here !== null) {
      (pick(here) ?? here.querySelector<HTMLElement>(".summary"))?.focus();
      return;
    }
    const at = order.indexOf(batch.id);
    const neighbour = [...order.slice(at + 1), ...order.slice(0, at).reverse()]
      .map(section)
      .find((element) => element !== null);
    (neighbour?.querySelector<HTMLElement>(".summary") ?? after())?.focus();
  }

  /* The next button of its kind takes a removed row's place, else the one
   * before. Counted among the buttons, not the rows: a finishing row has no
   * ×, and a row that can't be retried no Retry. */
  function rowAt(selector: string, pressed: HTMLElement): (section: HTMLElement) => HTMLElement | null {
    const index = [...(pressed.closest("[data-batch]")?.querySelectorAll(selector) ?? [])].indexOf(pressed);
    return (section) => {
      const buttons = section.querySelectorAll<HTMLElement>(selector);
      return buttons[index] ?? buttons[index - 1] ?? null;
    };
  }

  /* The box counts only while it shows, and a hidden box is unticked, so a
   * later conflict never follows a choice made for a different question. */
  function choose(batch: UploadBatch, item: UploadItem, choice: ConflictChoice): void {
    const applyToAll = conflictsOf(batch).length > 1 && doSame[batch.id] === true;
    void act(
      batch,
      () => {
        resolve(item.key, choice, applyToAll);
        if (conflictsOf(batch).length <= 1) delete doSame[batch.id];
      },
      (section) => section.querySelector<HTMLElement>(".strip p"),
    );
  }

  /* What the live region says: a batch planned, names taken, a batch done. */
  const heard = new Map<string, { busy: boolean; conflicts: number; planning: boolean }>();
  $effect(() => {
    const messages: string[] = [];
    for (const batch of mine) {
      const counts = batchCounts(batch);
      const busy = batchBusy(batch);
      /* A batch already under way when the page opens is not news. */
      const before =
        heard.get(batch.id) ??
        (batch.planning
          ? { busy: true, conflicts: 0, planning: true }
          : { busy, conflicts: counts.conflicts, planning: false });
      if (before.planning && !batch.planning && counts.active > 0) {
        messages.push(`Uploading ${plural(counts.total, "file", "files")} into ${batch.targetLabel}.`);
      }
      if (counts.conflicts > before.conflicts) {
        messages.push(
          counts.conflicts === 1 ? "1 file already exists." : `${counts.conflicts} files already exist.`,
        );
      }
      if (before.busy && !busy) messages.push(batch.notice ?? `Upload finished: ${summary(batch)}.`);
      heard.set(batch.id, { busy, conflicts: counts.conflicts, planning: batch.planning });
    }
    if (messages.length > 0) announcement = messages.join(" ");
  });
</script>

<!-- Outside the queue, so it is in the page before the first batch speaks. -->
<p class="sr-only" aria-live="polite">{announcement}</p>
{#if mine.length > 0}
<div class="upload-queue" bind:this={queue}>
  {#each mine as batch (batch.id)}
    {@const busy = batchBusy(batch)}
    {@const counts = batchCounts(batch)}
    {@const conflicts = conflictsOf(batch)}
    <section class="batch" aria-label="Upload into {batch.targetLabel}" data-batch={batch.id}>
      <div class="head">
        <p class="summary" tabindex="-1">{headLine(batch, busy)}</p>
        {#if busy}
          <button
            type="button"
            class="secondary small"
            aria-label="Cancel all uploads into {batch.targetLabel}"
            onclick={() =>
              void act(
                batch,
                () => cancelBatch(batch.id),
                /* A finishing upload keeps it busy, and Cancel all goes when that answers. */
                (section) => (batchBusy(batch) ? null : section.querySelector<HTMLElement>(".head button")),
              )}>Cancel all</button
          >
        {:else}
          <button
            type="button"
            class="secondary small"
            aria-label="Dismiss the upload into {batch.targetLabel}"
            onclick={() => void act(batch, () => dismiss(batch.id))}>Dismiss</button
          >
        {/if}
      </div>
      {#if batch.notice !== null && (busy || summary(batch) !== "")}
        <p class="notice">{batch.notice}</p>
      {/if}
      {#if batch.warning !== null && busy}
        <p class="notice warning">{batch.warning}</p>
      {/if}

      {#if conflicts.length > 0}
        <ConflictStrip
          {conflicts}
          bind:doSame={doSame[batch.id]}
          onchoose={(item, choice) => choose(batch, item, choice)}
        />
      {/if}

      {#if busy && !batch.planning}
        {@const rows = running(batch)}
        <ul class="rows running">
          {#each rows.slice(0, ROWS_SHOWN) as item (item.key)}
            <li class="row">
              <span class="name">{item.name}</span>
              {#if item.kind === "file" && (item.state === "uploading" || item.state === "finishing")}
                <div
                  class="bar"
                  role="progressbar"
                  aria-label="Uploading {item.name}"
                  aria-valuemin="0"
                  aria-valuemax="100"
                  aria-valuenow={percent(item)}
                >
                  <div class="fill" style:width="{percent(item)}%"></div>
                </div>
              {/if}
              <span class="status">{statusOf(item)}</span>
              {#if item.state !== "finishing"}
                <button
                  type="button"
                  class="cancel"
                  aria-label="Cancel {item.name}"
                  onclick={(event) =>
                    void act(batch, () => cancel(item.key), rowAt(".rows.running .cancel", event.currentTarget))}
                  >×</button
                >
              {/if}
            </li>
          {/each}
        </ul>
        {#if rows.length > ROWS_SHOWN}
          <p class="hint more">…and {rows.length - ROWS_SHOWN} more</p>
        {/if}
      {/if}

      {#if counts.failed > 0}
        <ul class="rows failed">
          {#each itemsOf(batch.id).filter((row) => row.state === "failed") as item (item.key)}
            <li class="row">
              <span class="name">{item.name}</span>
              <span class="status error">{statusOf(item)}</span>
              {#if item.retryable !== false && item.kind === "file"}
                <button
                  type="button"
                  class="secondary small"
                  aria-label="Retry {item.name}"
                  onclick={(event) =>
                    void act(batch, () => retry(item.key), rowAt(".rows.failed button", event.currentTarget))}
                  >Retry</button
                >
              {/if}
            </li>
          {/each}
        </ul>
      {/if}

      {#if batch.refused.length > 0}
        <details class="refused">
          <summary>{batch.refused.length} not uploaded</summary>
          <ul>
            {#each batch.refused as refusal, index (index)}
              <li><span class="path">{refusal.path}</span> — {refusal.reason}</li>
            {/each}
          </ul>
        </details>
      {/if}
    </section>
  {/each}
</div>
{/if}

<style>
  .upload-queue {
    display: flex;
    flex-direction: column;
    gap: 0.6rem;
  }

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  .batch {
    display: flex;
    flex-direction: column;
    gap: 0.45rem;
    padding: 0.6rem 0.8rem;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--bg-elev);
  }

  .head {
    display: flex;
    align-items: center;
    gap: 0.8rem;
  }

  .summary {
    flex: 1;
    min-width: 0;
    margin: 0;
    font-size: 0.9rem;
  }

  /* A programmatic focus target only (see act). */
  .summary:focus {
    outline: none;
  }

  .notice,
  .hint {
    margin: 0;
    font-size: 0.82rem;
    color: var(--fg-dim);
  }

  .rows {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.3rem;
  }

  .row {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    font-size: 0.85rem;
  }

  .name {
    flex: 1;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .status {
    flex-shrink: 0;
    color: var(--fg-dim);
  }

  .status.error {
    flex-shrink: 1;
    color: var(--danger);
  }

  .bar {
    flex: 0 0 6rem;
    height: 0.4rem;
    border-radius: 999px;
    background: var(--bg-hover);
    overflow: hidden;
  }

  .fill {
    height: 100%;
    background: var(--accent);
  }

  .cancel {
    flex-shrink: 0;
    border: 0;
    background: none;
    color: var(--fg-dim);
    font-size: 1rem;
    line-height: 1;
    padding: 0.1rem 0.3rem;
    border-radius: 6px;
    cursor: pointer;
  }

  .cancel:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }

  .refused {
    font-size: 0.82rem;
  }

  .refused ul {
    margin: 0.3rem 0 0;
    padding-left: 1.1rem;
  }

  .path {
    overflow-wrap: anywhere;
  }
</style>
