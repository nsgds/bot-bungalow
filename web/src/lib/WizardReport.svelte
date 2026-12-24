<script lang="ts">
  import type {
    WizardProgressStep,
    WizardProposal,
    WizardReport,
    WizardStepStatus,
  } from "./api";
  import {
    cellText,
    flagText,
    matrixHeading,
    pictureCost,
    pictureRows,
    runningSteps,
    type RunningStep,
    stepExtras,
    stepMatrix,
    stepNote,
    stepSeries,
    unmeasuredNote,
    wizardStepLabel,
    wizardSummary,
  } from "./adminModels";
  import { localTimeLabel } from "./time";

  /* The configuration wizard's report, hosted in the endpoint page's
   * non-modal Panel (which owns the title and the Hide): the running state
   * (one long POST, so the page polls the run's progress route — each step
   * shows done / running / queued, with an elapsed clock beside it), the
   * report (steps with their evidence: the form matrix, the C/R series,
   * endpoint flags) and the proposal with "Use proposal", which fills the
   * settings form and writes nothing. */
  let {
    model,
    running,
    run,
    error,
    progress = [],
    startedAt = null,
    onuse,
    onendpoint,
    onrerun,
    rerunDisabled = false,
  }: {
    model: string;
    running: boolean;
    run: WizardReport | null;
    error: string | null;
    /* The steps that have FINISHED in the run currently in flight, in run
     * order, polled from the server; empty until the first poll answers. */
    progress?: WizardProgressStep[];
    /* The run's start, owned by the parent (see its WizardState): this
     * component only ticks. */
    startedAt?: number | null;
    onuse?: (proposal: WizardProposal) => void;
    /* Jump to the endpoint form (a flagged endpoint field lives there). */
    onendpoint?: () => void;
    /* A new run from the report itself — the row's button opens the
     * report rather than starting a run once one exists. The parent asks
     * its cost question and runs; the panel then shows the run in place. */
    onrerun?: () => void;
    rerunDisabled?: boolean;
  } = $props();

  const MARKS: Record<WizardStepStatus, string> = {
    pass: "✓",
    fail: "✗",
    info: "i",
    skipped: "–",
    inconclusive: "?",
  };

  const liveSteps = $derived(runningSteps(progress));
  const currentStep = $derived(liveSteps.find((step) => step.state === "running") ?? null);

  /* `state-` prefixed so a step's in-flight class cannot collide with the
   * running NOTE's `.running` (same stylesheet, different element). */
  function liveClass(step: RunningStep): string {
    return step.state === "done" ? (step.status ?? "info") : `state-${step.state}`;
  }

  function liveMark(step: RunningStep): string {
    if (step.state === "done") return step.status === null ? "?" : (MARKS[step.status] ?? "?");
    return step.state === "running" ? "▸" : "…";
  }

  /* The clock derives from a start the parent owns; the effect only
   * advances `now`, so a re-run (the parent replaces its slot on every
   * progress poll) restarts the ticker, never the clock. */
  let now = $state(Date.now());
  $effect(() => {
    if (!running) return;
    now = Date.now();
    const timer = setInterval(() => (now = Date.now()), 1000);
    return () => clearInterval(timer);
  });
  const elapsedSeconds = $derived(
    startedAt === null ? 0 : Math.max(0, Math.floor((now - startedAt) / 1000)),
  );

  const elapsed = $derived(
    `${Math.floor(elapsedSeconds / 60)}:${String(elapsedSeconds % 60).padStart(2, "0")}`,
  );

  function fragmentLines(proposal: WizardProposal): Array<[string, string]> {
    return proposal.reasoning_levels.map((level) => [
      level,
      JSON.stringify(proposal.reasoning_fragments[level] ?? {}),
    ]);
  }
</script>

<div class="wizard">
  <!-- The live region is this ONE short line: the report's tables and the
       per-second clock must not be announced, and a nested role="alert"
       inside a live region is announced twice. -->
  <p class="sr-status" role="status">
    {#if running}
      Configuration wizard running for {model}{currentStep
        ? ` — step ${currentStep.number} of ${liveSteps.length}: ${currentStep.label}`
        : ""}.
    {:else if error !== null}
      Configuration wizard failed for {model}.
    {:else if run !== null}
      Configuration wizard finished for {model} — {wizardSummary(run)}
    {/if}
  </p>
  <div class="head">
    <span class="title">Configuration wizard</span>
    {#if run !== null && !running}
      <span class="ran">
        {#if run.ran_at}ran {localTimeLabel(run.ran_at)} · {/if}{wizardSummary(run)}
      </span>
    {/if}
  </div>

  {#if running}
    <p class="running">
      <span class="spinner" aria-hidden="true"></span>
      <span class="running-text">
        Running — each step below lands as it finishes, the report and the proposal with the
        run; expect 4–8 minutes on a slow local model.
        <span class="clock">Elapsed <span aria-hidden="true">{elapsed}</span>.</span>
      </span>
    </p>
    <ol class="steps">
      {#each liveSteps as step (step.id)}
        <li class="step {liveClass(step)}">
          <span class="mark" aria-hidden="true">{liveMark(step)}</span>
          <span class="label">{step.label}</span>
          <span class="status">{step.state === "done" ? step.status : step.state}</span>
          {#if step.detail}<span class="detail">{step.detail}</span>{/if}
        </li>
      {/each}
    </ol>
  {:else if error !== null && run === null}
    <p class="error" role="alert">{error}</p>
    {#if onrerun}
      <p class="again">
        <button type="button" class="secondary small" disabled={rerunDisabled} onclick={onrerun}>
          Run again
        </button>
      </p>
    {/if}
  {:else if run !== null}
    {#if error !== null}
      <p class="error" role="alert">{error}</p>
      <p class="hint">The previous report, below, still stands.</p>
    {/if}
    {#if onrerun}
      <p class="again">
        <button type="button" class="secondary small" disabled={rerunDisabled} onclick={onrerun}>
          Run again
        </button>
        <span class="hint">Up to about 70 requests, like the first run.</span>
      </p>
    {/if}
    {#if run.report.endpoint_flags.length > 0}
      <div class="flags" role="alert">
        <strong>Endpoint settings disagree with what was measured:</strong>
        <ul>
          {#each run.report.endpoint_flags as flag, index (index)}
            <li>{flagText(flag)}</li>
          {/each}
        </ul>
        {#if onendpoint}
          <button type="button" class="link" onclick={onendpoint}>Open the endpoint form</button>
        {/if}
      </div>
    {/if}

    <ol class="steps">
      {#each run.report.steps as step (step.id)}
        {@const pictures = step.id === "tool_pictures" ? pictureRows(step.data) : null}
        {@const matrix = step.id === "tool_pictures" ? null : stepMatrix(step.data)}
        {@const series = stepSeries(step.data)}
        {@const extras = stepExtras(step.data, step.id)}
        {@const note = stepNote(step.data, step.id)}
        <li class="step {step.status}">
          <span class="mark" aria-hidden="true">{MARKS[step.status] ?? "?"}</span>
          <span class="label">{wizardStepLabel(step.id)}</span>
          <span class="status">{step.status}</span>
          <span class="detail">{step.detail}</span>
          {#if note !== null}<span class="detail note">{note}</span>{/if}
          {#if matrix !== null}
            <table class="evidence matrix">
              <thead>
                <tr><th>{matrixHeading(step.id)}</th><th>Cold</th><th>Warm</th><th>Outcome</th></tr>
              </thead>
              <tbody>
                {#each matrix as row (row.form)}
                  <tr>
                    <td class="mono">{row.form}</td>
                    <td>{row.cold}</td>
                    <td>{row.warm}</td>
                    <td>{row.outcome}</td>
                  </tr>
                {/each}
              </tbody>
            </table>
          {/if}
          {#if pictures !== null}
            <table class="evidence matrix">
              <thead>
                <tr><th>Level</th><th>Seen</th><th>Outcome</th></tr>
              </thead>
              <tbody>
                {#each pictures as row (row.level)}
                  <tr>
                    <td class="mono">{row.level}</td>
                    <td>{row.seen}</td>
                    <td>{row.outcome}</td>
                  </tr>
                {/each}
              </tbody>
            </table>
          {/if}
          {#if series !== null}
            <table class="evidence series">
              <thead>
                <tr>
                  <th>Series</th>
                  {#each series[0].values as _, turn (turn)}
                    <th>Turn {turn + 1}</th>
                  {/each}
                </tr>
              </thead>
              <tbody>
                {#each series as row (row.label)}
                  <tr>
                    <td class="mono">{row.label}</td>
                    {#each row.values as value, turn (turn)}
                      <td>{value}</td>
                    {/each}
                  </tr>
                {/each}
              </tbody>
            </table>
          {/if}
          {#if extras.length > 0}
            <dl class="extras">
              {#each extras as [key, value] (key)}
                <dt>{key}</dt>
                <dd>{value}</dd>
              {/each}
            </dl>
          {/if}
        </li>
      {/each}
    </ol>

    <div class="proposal">
      {#if run.proposed === null}
        <p class="none">
          No proposal from this run — pick a preset or fill the settings form by hand. A previous
          proposal, if any, still stands server-side.
        </p>
      {:else}
        {@const proposal = run.proposed}
        <h4>Proposal</h4>
        <dl>
          <dt>Shape</dt>
          <dd>{proposal.reasoning_shape}</dd>
          <dt>Levels</dt>
          <dd>{proposal.reasoning_levels.join(", ")}</dd>
          <dt>Default</dt>
          <dd>{proposal.reasoning_default}</dd>
          {#each fragmentLines(proposal) as [level, fragment] (level)}
            <dt>Fragment · {level}</dt>
            <dd class="mono">{fragment}</dd>
          {/each}
          <dt>Replay prior reasoning</dt>
          <dd>{cellText(proposal.resend_reasoning)}</dd>
          <dt>Vision</dt>
          <dd>{cellText(proposal.vision)}</dd>
          <dt>Tools</dt>
          <dd>{cellText(proposal.tools)}</dd>
          <dt>Tool pictures</dt>
          <dd>{cellText(proposal.tool_pictures)}</dd>
          <dt>Cost per picture</dt>
          <dd>{proposal.picture_tokens === undefined ? "—" : pictureCost(proposal.picture_tokens)}</dd>
        </dl>
        {#if run.unmeasured.length > 0}
          <p class="unmeasured">{unmeasuredNote(run.unmeasured)}</p>
        {/if}
        <div class="use">
          <button type="button" class="primary small" onclick={() => onuse?.(proposal)}>
            Use proposal
          </button>
          <span class="hint">
            Fills the settings form; nothing is written until you save it. Context length and
            the caps stay as asserted.
          </span>
        </div>
      {/if}
    </div>
  {/if}
</div>

<style>
  .again {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    margin: 0.4rem 0;
  }

  .wizard {
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg-elev);
    padding: 0.5rem 0.7rem;
    font-size: 0.85rem;
  }

  .head {
    display: flex;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 0.4rem 0.8rem;
  }

  .title {
    font-weight: 600;
  }

  .ran {
    color: var(--fg-dim);
    flex: 1;
  }

  /* Rendered inside AdminEndpoint's `.forms` root: .error's colour, .hint
   * and the button base come from styles/forms.css. */
  .running,
  .error {
    margin: 0.5rem 0 0;
  }

  .running {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    color: var(--fg-dim);
  }

  /* Its own line at every width: the clock is what the eye returns to.
   * Not `.elapsed` — bw.css de-emphasises that class for the chat's timer. */
  .clock {
    display: block;
  }

  .spinner {
    width: 0.8rem;
    height: 0.8rem;
    flex-shrink: 0;
    border: 2px solid var(--border);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: spin 0.9s linear infinite;
  }

  @keyframes spin {
    to {
      transform: rotate(360deg);
    }
  }

  .flags {
    margin: 0.5rem 0 0;
    padding: 0.5rem 0.7rem;
    border: 1px solid var(--danger);
    border-radius: 8px;
    background: var(--danger-tint);
  }

  .flags ul {
    margin: 0.3rem 0;
    padding-left: 1.2rem;
  }

  .link {
    background: none;
    border: 0;
    padding: 0;
    font: inherit;
    color: var(--accent-text);
    cursor: pointer;
    text-decoration: underline;
  }

  .steps {
    list-style: none;
    margin: 0.5rem 0 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.3rem;
  }

  .step {
    display: grid;
    grid-template-columns: 1.2rem 10rem 5.5rem 1fr;
    gap: 0.2rem 0.5rem;
    align-items: baseline;
  }

  .mark {
    text-align: center;
    font-weight: 700;
  }

  .step.pass .mark {
    color: var(--accent-text);
  }

  .step.fail .mark,
  .step.fail .status {
    color: var(--danger);
  }

  .step.info .mark,
  .step.skipped .mark,
  .step.state-queued .mark,
  .step.state-running .mark,
  .step.inconclusive .mark,
  .status {
    color: var(--fg-dim);
  }

  .step.state-queued .label,
  .step.state-queued .status {
    opacity: 0.6;
  }

  /* Announced, never shown: the live region carries one short phrase, so a
   * screen reader is not read the report's tables or the ticking clock. */
  .sr-status {
    position: absolute;
    width: 1px;
    height: 1px;
    margin: -1px;
    padding: 0;
    overflow: hidden;
    clip: rect(0 0 0 0);
    white-space: nowrap;
    border: 0;
  }

  .status {
    font-size: 0.75rem;
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }

  .detail {
    overflow-wrap: anywhere;
  }

  .detail.note {
    grid-column: 2 / -1;
  }

  .evidence,
  .extras {
    grid-column: 2 / -1;
    margin: 0.2rem 0 0.3rem;
  }

  .evidence {
    border-collapse: collapse;
    font-size: 0.8rem;
  }

  .evidence th,
  .evidence td {
    text-align: left;
    padding: 0.15rem 0.6rem 0.15rem 0;
    border-bottom: 1px solid var(--border);
    white-space: nowrap;
  }

  .evidence th {
    font-weight: 600;
    color: var(--fg-dim);
  }

  .mono {
    font-family: var(--font-mono);
    overflow-wrap: anywhere;
    white-space: normal;
  }

  .extras {
    display: grid;
    grid-template-columns: max-content 1fr;
    gap: 0.1rem 0.6rem;
    font-size: 0.8rem;
  }

  .extras dt {
    color: var(--fg-dim);
  }

  .extras dd,
  .proposal dd {
    margin: 0;
    overflow-wrap: anywhere;
  }

  .proposal {
    margin-top: 0.6rem;
    padding-top: 0.5rem;
    border-top: 1px solid var(--border);
  }

  .proposal h4 {
    margin: 0 0 0.3rem;
    font-size: 0.85rem;
  }

  .proposal dl {
    display: grid;
    grid-template-columns: max-content 1fr;
    gap: 0.15rem 0.8rem;
    margin: 0;
  }

  .proposal dt {
    color: var(--fg-dim);
  }

  .none,
  .unmeasured {
    margin: 0.3rem 0;
    color: var(--fg-dim);
  }

  .use {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.6rem;
    margin-top: 0.5rem;
  }

  @media (max-width: 760px) {
    .step {
      grid-template-columns: 1.2rem 1fr;
    }

    .status,
    .detail,
    .evidence,
    .extras {
      grid-column: 2;
    }

    .evidence {
      display: block;
      overflow-x: auto;
    }
  }
</style>
