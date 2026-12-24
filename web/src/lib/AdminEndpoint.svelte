<script lang="ts">
  import PasswordInput from "./PasswordInput.svelte";
  import { onDestroy, onMount, tick, untrack } from "svelte";
  import {
    api,
    ApiError,
    isOwnAnswer,
    type AdminEndpointDetail,
    type AdminModelEntry,
    type ContextProbeResult,
    type ProbeProgress,
    type Me,
    type ReasoningPreset,
    type ReasoningShape,
    type WizardProgressStep,
    type WizardProposal,
    type WizardReport as WizardRun,
  } from "./api";
  import {
    applyProposal,
    badgeFor,
    canEnable,
    elapsedLabel,
    emptyEndpointForm,
    endpointFormFrom,
    endpointPayload,
    fillReasoning,
    formStruct,
    fragmentText,
    hasErrors,
    matchingPreset,
    modelCounts,
    noRuns,
    modelFormFrom,
    outputCapHint,
    endpointDeleteText,
    modelPayload,
    modelRowId,
    parseLevels,
    pictureCost,
    picturesRefused,
    PROBE_ALREADY_RUNNING,
    RUN_ENDED_WITHOUT_RESULT,
    PROBE_COST_NOTE,
    PROBE_RUNNING_NOTE,
    probeInFlightText,
    probeOutcomeClass,
    probeStepText,
    probeVerdict,
    reasoningSummary,
    REASONING_SHAPES,
    reshapeForm,
    toolsRefused,
    validateEndpointForm,
    validateModelForm,
    verifiedBadge,
    withFragmentTexts,
    withSettings,
    withoutSettings,
    wizardConfirmText,
    WIZARD_POLL_MS,
    type EndpointForm,
    type FieldErrors,
    type ModelForm,
  } from "./adminModels";
  import CapParamChips from "./CapParamChips.svelte";
  import { describeApiError } from "./format";
  import Panel from "./Panel.svelte";
  import { build, samePanel, type AdminPanel } from "./router";
  import { markRunViewed, runViewed } from "./runViews";
  import WizardReport from "./WizardReport.svelte";

  /* '/admin/endpoints/<id>': the endpoint's fields, the discovery-merge
   * table with per-model settings (the reasoning struct, filled by a preset
   * or the wizard's proposal, editable as Custom), the verified badge, row
   * delete, the configuration wizard and the opt-in context-length probe
   * beside the context field. After "Use proposal" + a successful save the
   * page returns to the model's row. */
  let {
    me,
    navigate,
    endpointId,
    panel = null,
    onname = () => {},
  }: {
    me: Me;
    navigate: (path: string, mode?: "push" | "replace") => void;
    endpointId: string;
    /* Which long-running panel the URL says is open (App parses it;
     * the page shows it only while a slot exists for that model). */
    panel?: AdminPanel | null;
    /* The endpoint's name for the shell's header; null when it is not found. */
    onname?: (id: string, name: string | null) => void;
  } = $props();

  let detail = $state<AdminEndpointDetail | null>(null);
  let loadState = $state<"loading" | "ready" | "missing" | "error">("loading");
  let loadError = $state<string | null>(null);
  let refreshing = $state(false);

  let form = $state<EndpointForm>(emptyEndpointForm());
  let formErrors = $state<FieldErrors<EndpointForm>>({});
  let saving = $state(false);
  let saveMessage = $state<string | null>(null);
  let saveError = $state<string | null>(null);
  let deleteError = $state<string | null>(null);

  /* The reasoning-preset catalogue (server-side, so the per-row fill copies
   * the struct the server validates). Loaded once; without it the struct
   * editor still works by hand. */
  let presets = $state<ReasoningPreset[] | null>(null);
  let presetsError = $state<string | null>(null);

  /* One model settings form open at a time, keyed by model id. It renders
   * under the model's table row, or — for a model the endpoint does not
   * list and no row names yet ("configure ahead") — in a section below the
   * table (`div.panel`, unrelated to the M5.4 `dialog.panel`). */
  let editingModel = $state<string | null>(null);
  let modelForm = $state<ModelForm>(modelFormFrom(null));
  let modelErrors = $state<FieldErrors<ModelForm>>({});
  let modelSaving = $state(false);
  let modelError = $state<string | null>(null);
  let rowsError = $state<string | null>(null);
  let addName = $state("");

  interface WizardState {
    running: boolean;
    run: WizardRun | null;
    error: string | null;
    /* The steps the in-flight run has finished, from the progress poll. */
    progress: WizardProgressStep[];
    /* When the run started, owned HERE like the probe's: the poll replaces
     * the slot object every 2 s, and a start time captured inside the
     * report's effect was lost on each replacement — the clock sawtoothed
     * 0:00 / 0:01 for the whole run. null once the run has landed. */
    startedAt: number | null;
    /* The report that was there before this run started — a run
     * that ends in an ERROR hands it back (`run` again, the error above
     * it), so a failed re-run never makes a stored report unreachable. */
    heldRun: WizardRun | null;
    /* Whether the landed result has been shown in the panel. A run
     * that lands while hidden reads "Report ready" on the row until then.
     * Seeded from and written to the per-browser viewed-runs record
     * (runViews.ts), keyed on the report's ran_at, so it survives
     * navigation as the run itself does. */
    seen: boolean;
    /* The ran_at of the report stored BEFORE this run started (null
     * when none). The poll that sees `running` turn false reads the stored
     * report from the same route; a ran_at equal to this one means the run
     * ended without storing anything (cancelled, endpoint gone). */
    previousRanAt: string | null;
  }
  let wizards = $state<Record<string, WizardState>>({});
  /* The POST answers only once all eight steps have run — minutes on a slow
   * model — so the page polls the run's progress route meanwhile (cadence:
   * WIZARD_POLL_MS). Best-effort: a failed poll keeps the last snapshot and
   * never touches the run. */

  /* The context-length probe: one long POST per model, keyed like the
   * wizards so a result outlives the form that started it. `probeArmed` is
   * the two-step button's first click, for the open form only. */
  type ProbeState =
    | {
        phase: "running";
        startedAt: number;
        previousRanAt: string | null;
        /* The result that was there before, handed back on an error. */
        heldResult: ContextProbeResult | null;
        /* The steps landed so far and the size in flight, from the poll. */
        progress: ProbeProgress;
        /* The stop was asked for; the poll lands the run. */
        cancelling: boolean;
      }
    | { phase: "done"; result: ContextProbeResult; seen: boolean }
    | { phase: "error"; message: string; seen: boolean; result: ContextProbeResult | null };
  let probes = $state<Record<string, ProbeState>>({});
  let probeArmed = $state(false);
  /* The result panel's own "Measure again" arm, separate from the
   * form's so the two questions never show at once. */
  let rerunArmed = $state(false);
  let probeNow = $state(Date.now());
  const probeRunning = $derived(Object.values(probes).some((probe) => probe.phase === "running"));
  $effect(() => {
    if (!probeRunning) return;
    probeNow = Date.now();
    const timer = setInterval(() => (probeNow = Date.now()), 1000);
    return () => clearInterval(timer);
  });

  /* The model whose form "Use proposal" filled and no save has landed for
   * yet: that save hides the report and scrolls back to the row. */
  let proposalApplied = $state<string | null>(null);

  const listedCount = $derived(detail === null ? 0 : modelCounts(detail.models).listed);
  const editingUnlisted = $derived(
    editingModel !== null && !(detail?.models.some((row) => row.model === editingModel) ?? false),
  );
  /* De-duplicated for rendering only (a keyed block cannot repeat a key);
   * validation reads the typed text and reports the duplicate. */
  const formLevels = $derived([...new Set(parseLevels(modelForm.reasoning_levels))]);
  /* The picker reads the form: a preset while the struct equals one,
   * "custom" the moment any of it is edited. */
  const pickedPreset = $derived(matchingPreset(presets ?? [], formStruct(modelForm)) ?? "custom");
  const pickedDescription = $derived(
    presets?.find((preset) => preset.id === pickedPreset)?.description ?? null,
  );

  /* Re-runs when the route's id changes without a remount — and ONLY then:
   * the parent replaces its view object for a panel change too,
   * which re-evaluates every prop, and a reload on that wiped the wizard
   * and probe slots the panel had just been opened for. */
  let loadedId: string | null = null;
  $effect(() => {
    const id = endpointId;
    if (!me.is_admin || id === loadedId) return;
    loadedId = id;
    untrack(() => void load(id));
  });

  onMount(() => {
    if (me.is_admin) void loadPresets();
  });

  /* The load, a Re-check and a save that renames all land in `detail`. */
  $effect(() => {
    const id = endpointId;
    const named = loadState === "missing" ? { id, name: null } : detail;
    if (named !== null) untrack(() => onname(named.id, named.name));
  });

  async function load(id: string) {
    loadState = "loading";
    loadError = null;
    try {
      const loaded = await api.admin.endpoints.get(id);
      if (id !== endpointId) return;
      detail = loaded;
      form = endpointFormFrom(loaded);
      formErrors = {};
      editingModel = null;
      wizards = {};
      probes = {};
      probeArmed = false;
      proposalApplied = null;
      loadState = "ready";
      restoreRuns(id, loaded);
    } catch (cause) {
      if (id !== endpointId) return;
      if (cause instanceof ApiError && cause.status === 404) {
        loadState = "missing";
      } else {
        loadState = "error";
        loadError = describeApiError(cause, "Could not load the endpoint");
      }
    }
  }

  async function loadPresets() {
    try {
      presets = await api.admin.reasoningPresets();
    } catch (cause) {
      presetsError = describeApiError(cause, "Reasoning presets could not be loaded");
    }
  }

  /* Re-probe the listing; the endpoint form keeps its unsaved edits. */
  async function refresh() {
    refreshing = true;
    rowsError = null;
    try {
      const id = endpointId;
      detail = await api.admin.endpoints.get(id);
      /* A run started elsewhere since the load (another tab) shows up. */
      if (id === endpointId) restoreRuns(id, detail);
    } catch (cause) {
      rowsError = describeApiError(cause, "Could not re-check the endpoint");
    } finally {
      refreshing = false;
    }
  }

  async function saveEndpoint(event: SubmitEvent) {
    event.preventDefault();
    formErrors = validateEndpointForm(form);
    if (hasErrors(formErrors)) return;
    saving = true;
    saveError = null;
    saveMessage = null;
    try {
      const updated = await api.admin.endpoints.update(endpointId, endpointPayload(form, "update"));
      if (detail !== null) detail = { ...detail, ...updated };
      /* Resets the key field and the clear flag; the new mask shows as the
       * placeholder. */
      form = endpointFormFrom(updated);
      saveMessage = "Saved.";
    } catch (cause) {
      saveError = describeApiError(cause, "Could not save the endpoint");
    } finally {
      saving = false;
    }
  }

  /* The count may have grown since the page loaded; the list is cheap
   * (no upstream call), the detail is not. */
  async function currentChats(id: string, loaded: number): Promise<number> {
    try {
      const row = (await api.admin.endpoints.list()).find((entry) => entry.id === id);
      return row?.chats ?? loaded;
    } catch {
      return loaded;
    }
  }

  async function deleteEndpoint() {
    if (detail === null) return;
    if (!confirm(endpointDeleteText(detail.name, await currentChats(detail.id, detail.chats ?? 0)))) return;
    deleteError = null;
    try {
      await api.admin.endpoints.remove(endpointId);
      navigate(build({ kind: "admin" }));
    } catch (cause) {
      deleteError = describeApiError(cause, "Could not delete the endpoint");
    }
  }

  /* What the open form was seeded with — the Edit toggle closes
   * only a form that still equals it (a typed-then-reverted value counts
   * as pristine); a dirty form keeps its explicit Cancel. */
  let seededForm: ModelForm | null = null;

  /* The row's Edit / Configure: a disclosure toggle on the open row. A
   * dirty open form is never closed or replaced by it: the form says so
   * instead. `configure` itself never toggles (add-by-name and "Use
   * proposal" want the form open, whatever state). */
  let unsavedNotice = $state(false);

  function toggleEdit(row: AdminModelEntry) {
    if (editingModel !== null && !formPristine()) {
      unsavedNotice = true;
      document.querySelector("form.model-form")?.scrollIntoView?.({ block: "nearest" });
      return;
    }
    if (editingModel === row.model) {
      closeModelForm();
      return;
    }
    configure(row);
  }

  function configure(row: AdminModelEntry) {
    if (editingModel === row.model) return;
    if (proposalApplied !== row.model) proposalApplied = null;
    editingModel = row.model;
    modelForm = modelFormFrom(row.settings);
    seededForm = modelFormFrom(row.settings);
    modelErrors = {};
    modelError = null;
    probeArmed = false;
    unsavedNotice = false;
  }

  function formPristine(): boolean {
    return seededForm !== null && JSON.stringify(modelForm) === JSON.stringify(seededForm);
  }

  function closeModelForm() {
    unsavedNotice = false;
    editingModel = null;
    seededForm = null;
    modelError = null;
    probeArmed = false;
    proposalApplied = null;
  }

  /* The PUT accepts any model id — enabling ahead of a model coming up is
   * legitimate; the row shows as "not listed" until the endpoint lists it. */
  function addByName(event: SubmitEvent) {
    event.preventDefault();
    const name = addName.trim();
    if (name === "" || detail === null) return;
    const existing = detail.models.find((row) => row.model === name);
    configure(
        existing ?? { model: name, status: "not_listed", enabled: false, settings: null, runs: noRuns() },
      );
    addName = "";
  }

  function pickPreset(id: string) {
    const preset = presets?.find((candidate) => candidate.id === id);
    if (preset === undefined) return;
    modelForm = fillReasoning(modelForm, preset.values);
    modelErrors = {};
  }

  function pickShape(shape: string) {
    if (!(REASONING_SHAPES as readonly string[]).includes(shape)) return;
    modelForm = reshapeForm(modelForm, shape as ReasoningShape);
  }

  function editLevels(text: string) {
    modelForm.reasoning_levels = text;
    modelForm.reasoning_fragments = withFragmentTexts(modelForm.reasoning_fragments, parseLevels(text));
  }

  async function saveModel(event: SubmitEvent) {
    event.preventDefault();
    if (editingModel === null || detail === null) return;
    modelErrors = validateModelForm(modelForm);
    if (hasErrors(modelErrors)) return;
    const model = editingModel;
    modelSaving = true;
    modelError = null;
    try {
      const saved = await api.admin.endpoints.upsertModel(endpointId, model, modelPayload(modelForm));
      detail = { ...detail, models: withSettings(detail.models, saved) };
      if (editingModel === model) editingModel = null;
      if (proposalApplied === model) {
        proposalApplied = null;
        /* The report stays — it exists server-side and a reload would
         * restore it; only the panel closes, if it was still showing. After
         * it and the form have left the DOM, so the row lands where the
         * layout settles. */
        if (localPanel?.kind === "wizard" && localPanel.model === model) closePanel();
        await tick();
        scrollToModelRow(model);
      }
    } catch (cause) {
      modelError = describeApiError(cause, "Could not save the model settings");
    } finally {
      modelSaving = false;
    }
  }

  async function deleteRow(row: AdminModelEntry) {
    if (detail === null) return;
    if (
      !confirm(
        `Delete settings for ${row.model}? It disappears from the model picker; chats on it become read-only.`,
      )
    ) {
      return;
    }
    rowsError = null;
    try {
      await api.admin.endpoints.removeModel(endpointId, row.model);
      detail = { ...detail, models: withoutSettings(detail.models, row.model) };
      if (editingModel === row.model) editingModel = null;
      if (proposalApplied === row.model) proposalApplied = null;
    } catch (cause) {
      rowsError = describeApiError(cause, `Could not delete the row for ${row.model}`);
    }
  }

  /* One long POST per model; the server bounds each of its ~50 calls, so
   * a dead endpoint still answers. The run lands in wizard_runs server-side
   * whatever happens here; nothing touches the settings row. */
  /* The wizard and the probe render in ONE non-modal panel (Panel),
   * outside the table, named by the URL (`panel`, App's business) — Back
   * closes it. The panel shows only while a slot exists for that model
   * (and, for the probe, while that model's form is open — "Use N" fills
   * the form); a URL naming a panel with no slot behind it (a deep link
   * after a reload) is corrected to the endpoint's own. Hiding keeps a run
   * going: the row shows its state and never re-opens on its own. */
  /* The page's own copy of the URL's panel: set here on open/close (so the
   * panel shows at once, and under any navigate — a test's stub included)
   * and overwritten whenever the URL's panel changes (Back/Forward, a deep
   * link). */
  let localPanel = $state<AdminPanel | null>(null);
  /* Sync from the prop only when its VALUE changes (Back/Forward, a deep
   * link): an effect that copied it unconditionally re-ran on unrelated
   * updates and nulled a panel the page had just opened. */
  let syncedProp: AdminPanel | null = null;
  $effect(() => {
    const incoming = panel;
    if (samePanel(incoming, syncedProp)) return;
    syncedProp = incoming;
    const closed = untrack(() => localPanel);
    localPanel = incoming;
    /* Back closed a panel this page had open: the opener gets focus, as on
     * a Hide. */
    if (incoming === null && closed !== null) {
      focusOpener(closed);
      untrack(() => dropIfError(closed));
    }
    if (incoming === null || !samePanel(incoming, closed)) rerunArmed = false;
  });
  const shownPanel = $derived.by((): AdminPanel | null => {
    const current = localPanel;
    if (current === null) return null;
    if (current.kind === "wizard") return wizards[current.model] ? current : null;
    return probes[current.model] && editingModel === current.model ? current : null;
  });
  /* Whether THIS page pushed the panel's history entry: closing then goes
   * Back (a clean history); a deep-linked or restored panel is replaced. */
  let pushedPanel = $state(false);

  function panelPath(kind: AdminPanel["kind"], model: string): string {
    return build({ kind: "admin-endpoint", id: endpointId, panel: { kind, model } });
  }

  function openPanel(kind: AdminPanel["kind"], model: string) {
    if (localPanel !== null && localPanel.kind === kind && localPanel.model === model) return;
    /* A panel opened over another REPLACES its entry: two pushes would make
     * Hide go Back into the first panel instead of to the page. */
    const stacking = localPanel !== null && pushedPanel;
    localPanel = { kind, model };
    rerunArmed = false;
    pushedPanel = true;
    navigate(panelPath(kind, model), stacking ? "replace" : "push");
  }

  /* Hide: the URL loses its panel segment, the slot stays. Focus returns
   * to the opener on the row (or the form) after the panel has left. */
  function closePanel() {
    const current = localPanel;
    if (current === null) return;
    localPanel = null;
    rerunArmed = false;
    const base = build({ kind: "admin-endpoint", id: endpointId });
    if (pushedPanel && location.pathname === panelPath(current.kind, current.model)) {
      pushedPanel = false;
      history.back();
    } else {
      pushedPanel = false;
      navigate(base, "replace");
    }
    focusOpener(current);
    dropIfError(current);
  }

  /* An in-panel action that swaps the panel's content (Run again,
   * Measure again, its Cancel, Measure now) moves focus to what replaced
   * the control, else a keyboard user's next Tab restarts from the page. */
  function focusInPanel(selector: string) {
    void tick().then(() => {
      const panel = document.querySelector<HTMLElement>("dialog.panel");
      const target = panel?.querySelector<HTMLElement>(selector) ?? panel?.querySelector<HTMLElement>(".close");
      target?.focus({ preventScroll: true });
    });
  }

  /* After the panel has left the DOM, focus goes back to what opened it —
   * on a Hide, an Escape, or the browser's Back (the prop sync above). */
  function focusOpener(closed: AdminPanel) {
    void tick().then(() => {
      const opener =
        closed.kind === "wizard"
          ? document.querySelector<HTMLElement>(`#${modelRowId(closed.model)} .wizard-button`)
          : document.querySelector<HTMLElement>("form.model-form .probe-button");
      opener?.focus({ preventScroll: true });
    });
  }

  /* The URL names a panel nothing stands behind: correct it quietly — once
   * a restore fetch for that very slot (M5.7, a deep link to a stored
   * report) has had its chance. */
  $effect(() => {
    if (
      localPanel !== null &&
      shownPanel === null &&
      loadState === "ready" &&
      restoring[`${localPanel.kind} ${localPanel.model}`] !== true
    ) {
      const current = localPanel;
      localPanel = null;
      rerunArmed = false;
      untrack(() => dropIfError(current));
      /* Like closePanel: Back when this page pushed the entry and the URL
       * still shows it (no dud history stop), else replace. */
      if (pushedPanel && location.pathname === panelPath(current.kind, current.model)) {
        pushedPanel = false;
        history.back();
      } else {
        pushedPanel = false;
        navigate(build({ kind: "admin-endpoint", id: endpointId }), "replace");
      }
    }
  });

  /* A landed result shown in the panel has been seen — and recorded per
   * browser, so it stays seen across navigation. */
  $effect(() => {
    const shown = shownPanel;
    if (shown === null) return;
    if (shown.kind === "wizard") {
      const slot = wizards[shown.model];
      if (slot !== undefined && !slot.running && !slot.seen) {
        slot.seen = true;
        if (slot.run !== null) markRunViewed(me.uid, endpointId, "wizard", shown.model, slot.run.ran_at);
      }
    } else {
      const slot = probes[shown.model];
      if (slot !== undefined && slot.phase !== "running" && !slot.seen) {
        slot.seen = true;
        if (slot.phase === "done") {
          markRunViewed(me.uid, endpointId, "probe", shown.model, slot.result.ran_at);
        }
      }
    }
  });

  /* A run outlives the page. From the detail's per-row `runs`: a run
   * in flight becomes a running slot (its clock from the server's
   * started_at) and its poll resumes; a stored result becomes a landed slot
   * — fetched here, in parallel, best-effort — read as seen or not from the
   * viewed-runs record, so the row says "Report ready" only for a result
   * this browser has not shown. Nothing pops open: the URL owns that. */
  function restoreRuns(id: string, loaded: AdminEndpointDetail) {
    for (const row of loaded.models) {
      const { wizard, probe } = row.runs;
      /* Idempotent — `refresh()` calls this too: a slot already running
       * keeps its poll; a landed slot is replaced only by a run that
       * started since (another tab's); a missing slot is filled. */
      if (wizard.running) {
        if (wizards[row.model]?.running !== true) {
          wizards[row.model] = {
            running: true,
            run: null,
            error: null,
            progress: [],
            startedAt: startedAtMs(wizard.started_at),
            seen: false,
            previousRanAt: wizard.ran_at,
            heldRun: wizards[row.model]?.run ?? null,
          };
          /* The detail already saw it running: a poll reading `running`
           * false is the end of THIS run. */
          void pollProgress(id, row.model, true);
        }
      } else if (wizard.ran_at !== null && wizards[row.model] === undefined) {
        void restoreWizardReport(id, row.model);
      }
      if (probe.running) {
        if (probes[row.model]?.phase !== "running") {
          const held = probes[row.model];
          probes[row.model] = {
            phase: "running",
            startedAt: startedAtMs(probe.started_at),
            previousRanAt: probe.ran_at,
            heldResult: held?.phase === "done" ? held.result : null,
            progress: { steps: [], current: null },
            cancelling: false,
          };
          /* A run from elsewhere replaces the form's own question. */
          if (editingModel === row.model) probeArmed = false;
          void pollProbe(id, row.model, true);
        }
      } else if (probe.ran_at !== null && probes[row.model] === undefined) {
        if (editingModel === row.model) probeArmed = false;
        void restoreProbeResult(id, row.model);
      }
    }
  }

  /* Stored results being fetched (`"<kind> <model>"`): the URL may name a
   * panel for one of them before the fetch lands, and the "nothing stands
   * behind it" correction must wait for these. */
  let restoring = $state<Record<string, true>>({});

  /* The ran_at the detail last reported stored for a row — what a run
   * started NOW must treat as "before me" when its slot carries nothing
   * (the restore fetch still pending, or the slot discarded). */
  function storedRanAt(kind: AdminPanel["kind"], model: string): string | null {
    const entry = detail?.models.find((candidate) => candidate.model === model);
    return entry === undefined ? null : entry.runs[kind].ran_at;
  }

  /* The poll loops stop with the page: the prop they compare against keeps
   * its last value after unmount, so a flag is what ends them. */
  let alive = true;
  onDestroy(() => {
    alive = false;
  });

  /* The server's clock, or now when it did not say (an older server). */
  function startedAtMs(startedAt: string | null): number {
    const parsed = startedAt === null ? Number.NaN : Date.parse(startedAt);
    return Number.isNaN(parsed) ? Date.now() : parsed;
  }

  async function restoreWizardReport(id: string, model: string) {
    restoring[`wizard ${model}`] = true;
    try {
      const progress = await api.admin.wizardProgress(id, model);
      /* Only when nothing changed under the fetch: the page moved on, a run
       * started meanwhile, or the slot was filled another way. */
      if (id !== endpointId || wizards[model] !== undefined || progress.run === null) return;
      wizards[model] = landedWizard(id, model, progress.run);
    } catch {
      /* Best-effort: the row simply offers "Run wizard" again. */
    } finally {
      delete restoring[`wizard ${model}`];
    }
  }

  async function restoreProbeResult(id: string, model: string) {
    restoring[`probe ${model}`] = true;
    try {
      const state = await api.admin.probeState(id, model);
      if (id !== endpointId || probes[model] !== undefined || state.result === null) return;
      probes[model] = landedProbe(id, model, state.result);
    } catch {
      /* Best-effort, as above. */
    } finally {
      delete restoring[`probe ${model}`];
    }
  }

  function landedWizard(id: string, model: string, run: WizardRun): WizardState {
    return {
      running: false,
      run,
      error: null,
      progress: [],
      startedAt: null,
      seen: runViewed(me.uid, id, "wizard", model, run.ran_at),
      previousRanAt: run.ran_at,
      heldRun: null,
    };
  }

  /* A run that ended in an error: the message, over the report that was
   * there before (M5.8 — never a dead end for a stored report). */
  function erroredWizard(state: WizardState, error: string): WizardState {
    return {
      ...state,
      running: false,
      startedAt: null,
      progress: [],
      error,
      run: state.heldRun,
      heldRun: null,
      seen: false,
    };
  }

  function erroredProbe(state: ProbeState | undefined, message: string): ProbeState {
    return {
      phase: "error",
      message,
      seen: false,
      result: state?.phase === "running" ? state.heldResult : null,
    };
  }

  function landedProbe(id: string, model: string, result: ContextProbeResult): ProbeState {
    return { phase: "done", result, seen: runViewed(me.uid, id, "probe", model, result.ran_at) };
  }

  /* Follows a probe until it lands, like pollProgress — the page that
   * started it hears from its POST too; a page that came back has only
   * this. The stored result is read from the same route once `running`
   * turns false (the server releases the slot AFTER storing). */
  async function pollProbe(id: string, model: string, sawRunning: boolean) {
    while (alive && probes[model]?.phase === "running" && id === endpointId) {
      try {
        const state = await api.admin.probeState(id, model);
        const slot = probes[model];
        /* `running` false is the END only once a poll has seen the run
         * (or the detail did): the page's own first poll can reach the
         * server before its POST has claimed the slot, and would otherwise
         * read the previous result — or nothing — as this run's outcome
         * and drop the real one when the POST lands (a review measured
         * that order 14 times in 20 over loopback HTTP). */
        sawRunning ||= state.running;
        if (slot?.phase === "running" && id === endpointId && state.running && state.progress) {
          probes[model] = { ...slot, progress: state.progress };
        }
        if (slot?.phase === "running" && id === endpointId && sawRunning && !state.running) {
          probes[model] =
            state.result !== null && state.result.ran_at !== slot.previousRanAt
              ? landedProbe(id, model, state.result)
              : erroredProbe(slot, RUN_ENDED_WITHOUT_RESULT);
          return;
        }
      } catch (cause) {
        /* A failed poll is not a failed run — except the endpoint being
         * gone, which no later poll can undo. */
        if (cause instanceof ApiError && cause.status === 404) {
          if (probes[model]?.phase === "running" && id === endpointId) {
            probes[model] = erroredProbe(probes[model], RUN_ENDED_WITHOUT_RESULT);
          }
          return;
        }
      }
      await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS));
    }
  }

  async function runWizard(model: string) {
    if (!confirm(wizardConfirmText(model))) return;
    const id = endpointId;
    const before = wizards[model];
    wizards[model] = {
      running: true,
      run: null,
      error: null,
      progress: [],
      startedAt: Date.now(),
      seen: false,
      previousRanAt: before?.run?.ran_at ?? before?.previousRanAt ?? storedRanAt("wizard", model),
      heldRun: before?.run ?? before?.heldRun ?? null,
    };
    openPanel("wizard", model);
    void pollProgress(id, model, false);
    try {
      const run = await api.admin.wizard(id, model);
      /* Landed — unless the poll saw it land first and already filled
       * the slot; the POST's copy is the same report. Whether it is SHOWN is
       * the URL's business (the admin may have hidden it minutes ago): the
       * slot updates, the row reads "Report ready" until the panel shows it,
       * and nothing pops open. */
      if (id !== endpointId || wizards[model]?.running === false) return;
      wizards[model] = landedWizard(id, model, run);
    } catch (cause) {
      /* The request can end long before the run does: a laptop asleep, a
       * proxy's own limit. Only the server knows; the poll follows it. */
      if (!(cause instanceof ApiError) || ([502, 503, 504].includes(cause.status) && !isOwnAnswer(cause))) {
        if (await stillRunning(id, model)) return;
      }
      const state = wizards[model];
      if (id !== endpointId || state === undefined || !state.running) return;
      /* The shared in-flight slot answers 409 to whichever action asks
       * second — a probe here, or a run started from another tab. */
      wizards[model] = erroredWizard(
        state,
        cause instanceof ApiError && cause.status === 409
          ? PROBE_ALREADY_RUNNING
          : describeApiError(cause, "The wizard could not run"),
      );
    }
  }

  /* Asked until the server answers: whether the run goes on, or landed while
   * its request was down. */
  async function stillRunning(id: string, model: string): Promise<boolean> {
    while (alive && id === endpointId && wizards[model]?.running === true) {
      try {
        const progress = await api.admin.wizardProgress(id, model);
        const state = wizards[model];
        if (state?.running !== true || id !== endpointId) return true;
        if (progress.running) return true; // the poll beside it goes on
        if (progress.run !== null && progress.run.ran_at !== state.previousRanAt) {
          wizards[model] = landedWizard(id, model, progress.run);
          return true;
        }
        return false;
      } catch (cause) {
        if (cause instanceof ApiError) return false;
        await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS));
      }
    }
    return true;
  }

  /* Follows one run until it lands: an immediate read (so the first step
   * shows at once), then one every WIZARD_POLL_MS. Stops with the run, or
   * when the page moves to another endpoint. */
  async function pollProgress(id: string, model: string, sawRunning: boolean) {
    while (alive && wizards[model]?.running === true && id === endpointId) {
      try {
        const progress = await api.admin.wizardProgress(id, model);
        const state = wizards[model];
        /* The run may have landed while this poll was in flight; its own
         * steps are the finished truth and must not be overwritten. */
        if (state?.running === true && id === endpointId) {
          sawRunning ||= progress.running;
          if (progress.running) {
            wizards[model] = { ...state, progress: progress.steps };
          } else if (sawRunning) {
            /* Over. The stored report is this run's when its ran_at
             * is new; otherwise the run ended without storing one. Gated on
             * having SEEN it run (see pollProbe): before that, `running`
             * false only means the POST has not claimed the slot yet — or
             * was refused (409), which the POST itself reports. */
            wizards[model] =
              progress.run !== null && progress.run.ran_at !== state.previousRanAt
                ? landedWizard(id, model, progress.run)
                : erroredWizard(state, RUN_ENDED_WITHOUT_RESULT);
            return;
          }
        }
      } catch (cause) {
        /* A failed poll is not a failed run: keep the last snapshot —
         * unless the endpoint is gone, which no later poll can undo. */
        if (cause instanceof ApiError && cause.status === 404) {
          const state = wizards[model];
          if (state?.running === true && id === endpointId) {
            wizards[model] = erroredWizard(state, RUN_ENDED_WITHOUT_RESULT);
          }
          return;
        }
      }
      await new Promise((resolve) => setTimeout(resolve, WIZARD_POLL_MS));
    }
  }

  /* A slot holding only an ERROR is dropped once its panel closes —
   * the button returns to its idle label rather than offering "Report" for
   * a message already read. (A stored report is never dropped: it exists
   * server-side, and a reload would restore it anyway.) */
  function dropIfError(closed: AdminPanel) {
    if (closed.kind === "wizard") {
      const slot = wizards[closed.model];
      if (slot !== undefined && !slot.running && slot.error !== null) {
        if (slot.run === null) delete wizards[closed.model];
        else wizards[closed.model] = { ...slot, error: null, seen: true };
      }
    } else {
      const slot = probes[closed.model];
      if (slot?.phase === "error") {
        if (slot.result === null) delete probes[closed.model];
        else probes[closed.model] = { phase: "done", result: slot.result, seen: true };
      }
    }
  }

  /* "Use proposal": opens (or keeps) the model's form, copies the measured
   * fields in and CLOSES the report (M5.8 — it is the terminal action; the
   * form is where the admin reviews and saves), scrolling to the form. */
  function useProposal(model: string, proposal: WizardProposal) {
    if (editingModel !== model && detail !== null) {
      const row = detail.models.find((candidate) => candidate.model === model);
      configure(
        row ?? { model, status: "not_listed", enabled: false, settings: null, runs: noRuns() },
      );
    }
    modelForm = applyProposal(modelForm, proposal);
    modelErrors = {};
    proposalApplied = model;
    if (localPanel?.kind === "wizard" && localPanel.model === model) closePanel();
    void tick().then(() => {
      document.querySelector<HTMLElement>("form.model-form")?.scrollIntoView?.({ block: "nearest" });
    });
  }

  /* Both optional-chained: jsdom has no scrollIntoView. */
  function scrollToEndpointForm() {
    document.getElementById("endpoint-form")?.scrollIntoView?.({ behavior: "smooth" });
  }

  function scrollToModelRow(model: string) {
    document
      .getElementById(modelRowId(model))
      ?.scrollIntoView?.({ block: "center", behavior: "smooth" });
  }

  /* The opt-in probe: the POST starts a run the server owns (202) and the
   * poll follows it — no time bound, Stop ends it; the result proposes a
   * number the admin fills in and saves — the route never writes the row. A 409 is the shared in-flight registry: a wizard run or
   * another probe on this model. */
  async function measureContext(model: string) {
    probeArmed = false;
    rerunArmed = false;
    const id = endpointId;
    const previous = probes[model];
    probes[model] = {
      phase: "running",
      startedAt: Date.now(),
      previousRanAt:
        previous?.phase === "done"
          ? previous.result.ran_at
          : previous?.phase === "running"
            ? previous.previousRanAt
            : storedRanAt("probe", model),
      heldResult:
        previous?.phase === "done"
          ? previous.result
          : previous?.phase === "running"
            ? previous.heldResult
            : (previous?.result ?? null),
      progress: { steps: [], current: null },
      cancelling: false,
    };
    openPanel("probe", model);
    try {
      /* 202: the server owns the run from here; the poll — started only
       * once the claim is known to exist, so it can never read the
       * previous result as this run's — carries the steps and the landing. */
      await api.admin.measureContext(id, model);
      if (id !== endpointId || probes[model]?.phase !== "running") return;
      void pollProbe(id, model, true);
    } catch (cause) {
      if (id !== endpointId || probes[model]?.phase !== "running") return;
      probes[model] = erroredProbe(
        probes[model],
        cause instanceof ApiError && cause.status === 409
          ? PROBE_ALREADY_RUNNING
          : describeApiError(cause, "The measurement could not run"),
      );
    }
  }

  /* Stop the run in flight. The server closes the request being prefilled
   * and lands the run with what it measured; the poll reads that landing.
   * A 404 means it already landed (or a restart took it) — the poll has
   * it; any other failure re-enables the button for another try. */
  async function cancelProbe(model: string) {
    const id = endpointId;
    const slot = probes[model];
    if (slot?.phase !== "running" || slot.cancelling) return;
    probes[model] = { ...slot, cancelling: true };
    try {
      await api.admin.cancelProbe(id, model);
    } catch (cause) {
      const current = probes[model];
      if (
        current?.phase === "running" &&
        id === endpointId &&
        !(cause instanceof ApiError && cause.status === 404)
      ) {
        probes[model] = { ...current, cancelling: false };
      }
    }
  }

  /* What the form's probe button does now (M5.8: one ladder, the button is
   * the whole status surface): arm the question when nothing is there;
   * otherwise show the panel — of a run in flight, of a result not yet
   * looked at, or of the result ("Result"); a new run starts from the
   * panel's "Measure again". */
  function probeButton(model: string): { label: string; show: boolean } {
    const probe = probes[model];
    if (probe === undefined) return { label: "Measure context length", show: false };
    if (probe.phase === "running") return { label: "Measuring…", show: true };
    if (!probe.seen) return { label: "Result ready", show: true };
    return { label: "Result", show: true };
  }

  function wizardButton(model: string): { label: string; show: boolean } {
    const slot = wizards[model];
    if (slot === undefined) return { label: "Run wizard", show: false };
    if (slot.running) return { label: "Running…", show: true };
    if (!slot.seen) return { label: "Report ready", show: true };
    return { label: "Report", show: true };
  }

  function useMeasured(value: number | null) {
    if (value === null) return;
    modelForm.context_length = String(value);
    delete modelErrors.context_length;
  }

  /* The model's last stored report: the landed one, or while a re-run is in
   * flight the one before it. */
  function lastRun(model: string): WizardRun | null {
    const slot = wizards[model];
    return slot?.run ?? slot?.heldRun ?? null;
  }

</script>

{#snippet settingsForm(model: string)}
  {@const probe = probes[model] ?? null}
  {@const pb = probeButton(model)}
  {@const refused = toolsRefused(lastRun(model))}
  {@const picturesFailed = picturesRefused(lastRun(model))}
  {@const formRow = detail?.models.find((entry) => entry.model === model) ?? null}
  <form class="fields model-form" onsubmit={saveModel}>
    <h3>{model}</h3>
    <div class="context-row">
      <label>
        Context length (tokens)
        <input
          name="context_length"
          inputmode="numeric"
          bind:value={modelForm.context_length}
          autocomplete="off"
        />
      </label>
      <button
        type="button"
        class="secondary small probe-button"
        disabled={!pb.show && (wizards[model]?.running ?? false)}
        title={pb.show
          ? "Show the measurement (measure again from there)"
          : "Find the largest prompt the engine accepts: sizes descend from 1M tokens until one is accepted, then one bisection pass. Proposes a number; writes nothing to the model."}
        aria-haspopup={pb.show ? "dialog" : undefined}
        aria-expanded={pb.show
          ? shownPanel?.kind === "probe" && shownPanel.model === model
          : probeArmed}
        aria-controls={probeArmed && !pb.show ? `${modelRowId(model)}-probe-confirm` : undefined}
        onclick={() => (pb.show ? openPanel("probe", model) : (probeArmed = true))}
      >
        {pb.label}
      </button>
    </div>
    {#if modelErrors.context_length}<p class="field-error">{modelErrors.context_length}</p>{/if}
    <!-- ONE live region for the whole panel, always mounted: a run this UI
         itself calls a minutes-long wait must announce how it ended, while the
         steps list, the "Use N" button and the ticking clock stay outside it.
         The error phase says nothing here — its own paragraph is a live
         region carrying the actual message, and two would announce twice. -->
    <p class="sr" role="status">
      {#if probe?.phase === "running"}
        Measuring context length for {model}.
      {:else if probe?.phase === "done"}
        {@const measured = probeVerdict(probe.result)}
        Context length measurement finished for {model} — {measured.proposed === null
          ? "inconclusive."
          : `engine accepted ${measured.proposed.toLocaleString()} tokens${
              probe.result.stopped_early ? " (stopped early)" : ""
            }.`}
      {/if}
    </p>
    {#if probeArmed && probe === null}
      <div
        class="probe"
        role="group"
        aria-label="Measure context length"
        id={`${modelRowId(model)}-probe-confirm`}
      >
        <p class="probe-question">
          Send one full-window prompt?
          <button type="button" class="primary small" onclick={() => measureContext(model)}>
            Measure now
          </button>
          <button type="button" class="secondary small" onclick={() => (probeArmed = false)}>
            Cancel
          </button>
        </p>
        <p class="hint">{PROBE_COST_NOTE}</p>
      </div>
    {/if}
    <p class="hint">
      Required. Nothing in the standard API reports a model's window, so this is your assertion
      — the wizard reports it as asserted, not tested. Measure context length, below, finds the
      largest prompt the model both accepts and recalls the start of, and proposes that number
      here.
    </p>
    <label class="check">
      <input type="checkbox" name="enabled" bind:checked={modelForm.enabled} disabled={!canEnable(modelForm)} />
      Enabled — visible to users
      {#if !canEnable(modelForm)}<span class="muted">(needs a context length)</span>{/if}
    </label>
    <label class="check">
      <input type="checkbox" name="vision" bind:checked={modelForm.vision} />
      Vision — accepts image attachments
    </label>
    <label class="check">
      <input
        type="checkbox"
        name="tools"
        bind:checked={modelForm.tools}
        aria-describedby={refused ? `${modelRowId(model)}-tools-warning` : undefined}
      />
      Tools — project chats may read the project's files through tool calls
    </label>
    {#if refused}
      <p class="hint tools-warning" id={`${modelRowId(model)}-tools-warning`}>
        The last check found this model doesn't handle tool calls. Project chats on it may fail
        or ignore files.
      </p>
    {/if}
    {#if modelForm.tools}
      <div class="pictures-row">
        <label class="check">
          <input
            type="checkbox"
            name="tool_pictures"
            bind:checked={modelForm.tool_pictures}
            aria-describedby={`${modelRowId(model)}-picture-cost${picturesFailed ? ` ${modelRowId(model)}-pictures-warning` : ""}`}
          />
          Tool pictures — project chats may also see the project's images and PDF pages
          {#if !modelForm.vision}<span class="muted">(needs Vision)</span>{/if}
        </label>
        <span
          class="badge cost"
          class:unmeasured={modelForm.picture_tokens === null}
          id={`${modelRowId(model)}-picture-cost`}
          title="What one picture counts for in this model's window, as the wizard measured it; never less than 1,024 tokens."
        >
          {pictureCost(modelForm.picture_tokens)}
        </span>
      </div>
      {#if picturesFailed}
        <p class="hint pictures-warning" id={`${modelRowId(model)}-pictures-warning`}>
          The last check found this model doesn't see pictures in tool results. Project chats on it
          may misread or ignore the files it views.
        </p>
      {/if}
    {/if}
    <label>
      Display name (optional)
      <input name="display_name" bind:value={modelForm.display_name} autocomplete="off" />
    </label>
    <label>
      Max output tokens
      <input
        name="max_output_tokens"
        inputmode="numeric"
        bind:value={modelForm.max_output_tokens}
        autocomplete="off"
        placeholder="default"
      />
    </label>
    <p class="hint cap-default">{outputCapHint(modelForm.context_length)}</p>
    <p class="hint">
      The most a reply may run to, reasoning included, reserved out of the context on every
      send; at most half of it. Leave it blank to use the default.
    </p>
    {#if modelErrors.max_output_tokens}
      <p class="field-error">Max output tokens: {modelErrors.max_output_tokens}</p>
    {/if}

    <fieldset class="reasoning">
      <legend>Reasoning</legend>
      <p class="hint">
        The composer control follows the shape: a switch shows a Reasoning checkbox, a dial an
        effort select, none shows nothing. A preset fills the fields below; editing any of them
        makes it Custom. The wizard measures the same fields and proposes them.
      </p>
      <label>
        Preset
        <select
          name="reasoning_preset"
          value={pickedPreset}
          disabled={presets === null}
          onchange={(event) => pickPreset(event.currentTarget.value)}
        >
          {#each presets ?? [] as preset (preset.id)}
            <option value={preset.id}>{preset.label}</option>
          {/each}
          <option value="custom">Custom</option>
        </select>
      </label>
      {#if presetsError}
        <p class="field-error">{presetsError}</p>
      {:else if pickedDescription !== null}
        <p class="hint preset-description">{pickedDescription}</p>
      {:else}
        <p class="hint preset-description">Custom — a hand-edited config.</p>
      {/if}
      <div class="two">
        <label>
          Shape
          <select
            name="reasoning_shape"
            value={modelForm.reasoning_shape}
            onchange={(event) => pickShape(event.currentTarget.value)}
          >
            {#each REASONING_SHAPES as shape (shape)}
              <option value={shape}>{shape}</option>
            {/each}
          </select>
        </label>
        <label>
          Default level
          <select
            name="reasoning_default"
            value={modelForm.reasoning_default}
            onchange={(event) => (modelForm.reasoning_default = event.currentTarget.value)}
          >
            {#if !formLevels.includes(modelForm.reasoning_default)}
              <option value={modelForm.reasoning_default}>
                {modelForm.reasoning_default} (not a level)
              </option>
            {/if}
            {#each formLevels as level (level)}
              <option value={level}>{level}</option>
            {/each}
          </select>
        </label>
      </div>
      {#if modelErrors.reasoning_default}
        <p class="field-error">{modelErrors.reasoning_default}</p>
      {/if}
      <label>
        Levels (comma-separated, in order)
        <input
          name="reasoning_levels"
          value={modelForm.reasoning_levels}
          autocomplete="off"
          spellcheck="false"
          oninput={(event) => editLevels(event.currentTarget.value)}
        />
      </label>
      {#if modelErrors.reasoning_levels}
        <p class="field-error">{modelErrors.reasoning_levels}</p>
      {/if}
      {#each formLevels as level (level)}
        <label>
          Fragment for "{level}" — JSON merged into the request at that level
          <textarea
            name={`fragment_${level}`}
            aria-label={`Fragment for ${level}`}
            rows="2"
            spellcheck="false"
            value={fragmentText(modelForm, level)}
            oninput={(event) => (modelForm.reasoning_fragments[level] = event.currentTarget.value)}
          ></textarea>
        </label>
      {/each}
      {#if modelErrors.reasoning_fragments}
        <p class="field-error">{modelErrors.reasoning_fragments}</p>
      {/if}
      <label class="check">
        <input type="checkbox" name="resend_reasoning" bind:checked={modelForm.resend_reasoning} />
        Replay prior reasoning — resend stored traces as reasoning_content
      </label>
      <p class="hint">
        Per model, not per engine: required on some templates (reasoning dies from turn 2
        without it), harmful on others (traces shrink). The wizard measures it.
      </p>
    </fieldset>

    {#if modelError}<p class="error" role="alert">{modelError}</p>{/if}
    {#if unsavedNotice && !formPristine()}
      <p class="error unsaved" role="alert">This form has unsaved changes. Save or Cancel them first.</p>
    {/if}
    <div class="actions">
      <button class="primary" disabled={modelSaving}>
        {modelSaving ? "Saving…" : "Save model"}
      </button>
      <button type="button" class="secondary" onclick={closeModelForm}>Cancel</button>
      {#if formRow?.settings}
        <button type="button" class="danger delete-row" onclick={() => deleteRow(formRow)}>Delete row</button>
      {/if}
    </div>
  </form>
{/snippet}

<div class="page forms">
  <div class="inner">
    {#if !me.is_admin}
      <p class="hint">Admins only.</p>
    {:else if loadState === "loading"}
      <p class="hint">Loading…</p>
    {:else if loadState === "missing"}
      <p class="hint">Endpoint not found — it may have been deleted.</p>
    {:else if loadState === "error"}
      <p class="error" role="alert">{loadError}</p>
    {:else if detail !== null}
      <p class="reach" class:down={!detail.reachable}>
        {#if detail.reachable}
          Reachable — {listedCount} {listedCount === 1 ? "model" : "models"} listed.
        {:else}
          {detail.key_unusable === true
            ? "Its API key holds a character that can't be sent. Enter the key again."
            : "Unreachable — the live listing is unknown; configured models are kept."}
        {/if}
        <button class="link" onclick={refresh} disabled={refreshing}>
          {refreshing ? "Checking…" : "Re-check"}
        </button>
      </p>

      <section id="endpoint-form">
        <h2>Endpoint</h2>
        <form class="fields" onsubmit={saveEndpoint}>
          <label>
            Name
            <input name="name" bind:value={form.name} autocomplete="off" />
          </label>
          {#if formErrors.name}<p class="field-error">{formErrors.name}</p>{/if}
          <label>
            Base URL
            <input name="base_url" bind:value={form.base_url} autocomplete="off" spellcheck="false" />
          </label>
          {#if formErrors.base_url}<p class="field-error">{formErrors.base_url}</p>{/if}
          <label>
            API key
            {#key endpointId}
              <PasswordInput
                name="api_key"
                label="API key"
                autocomplete="off"
                bind:value={form.api_key}
                disabled={form.clear_api_key}
                placeholder={detail.api_key === null
                  ? "none stored"
                  : `${detail.api_key} stored — leave empty to keep it`}
              />
            {/key}
          </label>
          {#if detail.api_key !== null}
            <label class="check">
              <input type="checkbox" name="clear_api_key" bind:checked={form.clear_api_key} />
              Forget the stored key
            </label>
          {/if}
          <label>
            Output cap parameter
            <input
              name="output_cap_param"
              bind:value={form.output_cap_param}
              autocomplete="off"
              spellcheck="false"
            />
          </label>
          <CapParamChips bind:value={form.output_cap_param} />
          {#if formErrors.output_cap_param}
            <p class="field-error">{formErrors.output_cap_param}</p>
          {/if}
          <p class="hint">
            The request field the output cap is sent in: max_tokens for most engines;
            OpenAI's reasoning models reject it and want max_completion_tokens. The wizard
            checks which name the endpoint honours and flags a mismatch here.
          </p>
          <label class="check">
            <input type="checkbox" name="send_include_usage" bind:checked={form.send_include_usage} />
            Send stream_options.include_usage
          </label>
          <p class="hint usage-hint">
            Asks the engine to report token usage on streamed replies. Turn off only for a shim
            that rejects the option. Models on this endpoint can't change project files while it is off.
          </p>

          {#if saveError}<p class="error" role="alert">{saveError}</p>{/if}
          <div class="actions">
            <button class="primary" disabled={saving}>{saving ? "Saving…" : "Save endpoint"}</button>
            {#if saveMessage}<span class="ok" role="status">{saveMessage}</span>{/if}
          </div>
        </form>
      </section>

      <section>
        <h2>Models</h2>
        <details class="hint more-hint">
          <summary>What the endpoint lists, merged with configured rows; users see enabled ones. <span class="more">More</span></summary>
          <p>
            A row is removed by "Delete row" in its form (or with the endpoint), not because the
            model vanished from the listing. "Run wizard" measures a model's reasoning shape, replay
            behaviour, vision and tool calls and proposes its settings; a row whose measured fields
            match the last run is badged verified (the default level is a preference, outside the
            comparison).
          </p>
        </details>
        {#if rowsError}<p class="error" role="alert">{rowsError}</p>{/if}
        {#if detail.models.length === 0}
          <p class="hint">Nothing listed and nothing configured.</p>
        {:else}
          <table class="models">
            <thead>
              <tr>
                <th>Model</th>
                <th>Context</th>
                <th>Reasoning</th>
                <th><span class="sr">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {#each detail.models as row (row.model)}
                {@const verified = verifiedBadge(row.settings?.verified)}
                {@const wb = wizardButton(row.model)}
                <tr class="model" id={modelRowId(row.model)} class:editing={editingModel === row.model}>
                  <td data-label="Model" class="model-cell">
                    {#if row.settings?.display_name && row.settings.display_name !== row.model}
                      <span class="name">{row.settings.display_name}</span>
                      <span class="id">{row.model}</span>
                    {:else}
                      <span class="id">{row.model}</span>
                    {/if}
                    <span class="chips">
                      {#if row.status !== "ok"}
                        <span class="badge {row.status}" title={badgeFor(row.status).title}>
                          {badgeFor(row.status).label}
                        </span>
                      {/if}
                      {#if row.settings !== null && !row.enabled}
                        <span class="badge off" title="Disabled: users don't see it">off</span>
                      {/if}
                      {#if row.settings?.vision}<span class="badge feature">vision</span>{/if}
                      {#if row.settings?.tools}<span class="badge feature">tools</span>{/if}
                    </span>
                  </td>
                  <td data-label="Context">
                    {row.settings === null ? "—" : row.settings.context_length.toLocaleString()}
                  </td>
                  <td data-label="Reasoning">
                    {#if row.settings === null}
                      —
                    {:else}
                      <span class="reasoning-summary">{reasoningSummary(row.settings)}</span>
                      <span class="badge verified {verified.status}" title={verified.title}>
                        {verified.label}
                      </span>
                    {/if}
                  </td>
                  <td class="actions-cell">
                    <div class="actions">
                      <button
                        class="secondary small"
                        aria-expanded={editingModel === row.model}
                        onclick={() => toggleEdit(row)}
                      >
                        {row.settings === null ? "Configure" : "Edit"}
                      </button>
                      <button
                        class="secondary small wizard-button"
                        class:ready={wb.show && !wizards[row.model]?.running}
                        disabled={!wb.show && probes[row.model]?.phase === "running"}
                        title={wb.show
                          ? "Show the wizard"
                          : "Measure this model's reasoning shape, replay behaviour, vision, tool calls and tool pictures, and propose its settings (about 70 requests)"}
                        aria-haspopup={wb.show ? "dialog" : undefined}
                        aria-expanded={wb.show
                          ? shownPanel?.kind === "wizard" && shownPanel.model === row.model
                          : undefined}
                        onclick={() => (wb.show ? openPanel("wizard", row.model) : runWizard(row.model))}
                      >
                        {#if wizards[row.model]?.running}<span class="spinner inline" aria-hidden="true"></span>{/if}
                        {wb.label}
                      </button>
                    </div>
                  </td>
                </tr>
                {#if editingModel === row.model}
                  <tr class="expand">
                    <td colspan="4">{@render settingsForm(row.model)}</td>
                  </tr>
                {/if}
              {/each}
            </tbody>
          </table>
        {/if}

        <form class="add" onsubmit={addByName}>
          <label>
            Configure a model the endpoint does not list yet
            <input name="add_model" bind:value={addName} placeholder="model id" autocomplete="off" />
          </label>
          <button class="secondary" disabled={addName.trim() === ""}>Configure</button>
        </form>
        {#if editingUnlisted && editingModel !== null}
          <div class="panel">{@render settingsForm(editingModel)}</div>
        {/if}
        {#if presetsError && presets === null}<p class="error" role="alert">{presetsError}</p>{/if}
      </section>

      <section class="dangerzone">
        <h2>Delete endpoint</h2>
        <p class="hint">
          Removes the endpoint and its model settings. Chats that use it stay readable but can't
          continue.
        </p>
        {#if deleteError}<p class="error" role="alert">{deleteError}</p>{/if}
        <button class="danger" onclick={deleteEndpoint}>Delete endpoint</button>
      </section>
    {/if}
  </div>
</div>

<!-- M5.4: the one non-modal panel — the wizard's, or the context probe's —
     outside the table, named by the URL. Hiding it (Escape, ×) keeps the
     run going; the row shows the state. -->
{#if shownPanel !== null && shownPanel.kind === "wizard" && wizards[shownPanel.model]}
  {@const model = shownPanel.model}
  <Panel name="wizard-panel" title={model} onclose={closePanel}>
    <WizardReport
      {model}
      running={wizards[model].running}
      run={wizards[model].run}
      error={wizards[model].error}
      progress={wizards[model].progress}
      startedAt={wizards[model].startedAt}
      onuse={(proposal) => useProposal(model, proposal)}
      onendpoint={scrollToEndpointForm}
      onrerun={() => {
        void runWizard(model);
        focusInPanel(".close");
      }}
      rerunDisabled={probes[model]?.phase === "running"}
    />
  </Panel>
{:else if shownPanel !== null && shownPanel.kind === "probe" && probes[shownPanel.model]}
  {@const model = shownPanel.model}
  {@const probe = probes[model]}
  <Panel name="probe-panel" title="Context length — {model}" onclose={closePanel}>
    {#if probe.phase === "running"}
      <!-- Spinner beside a text block (not a wrapping flex row: a long note
           as a flex item drops under the spinner and leaves it alone on a
           line); the clock on its own line, like the wizard's. -->
      <p class="probe running">
        <span class="spinner" aria-hidden="true"></span>
        <span class="running-text">
          {PROBE_RUNNING_NOTE}
          <span class="clock">Elapsed {elapsedLabel((probeNow - probe.startedAt) / 1000)}.</span>
        </span>
      </p>
      <!-- The steps as they land (rejections take seconds; the wait is an
           accepted size's prefill, so the in-flight row carries its own
           clock, from the server's send time), in the same box as a landed
           result so the two states line up. -->
      <div class="probe result">
        <ol class="probe-steps live">
          {#each probe.progress.steps as step, index (index)}
            <li class={probeOutcomeClass(step.outcome)}>{probeStepText(step)}</li>
          {/each}
          {#if probe.progress.current !== null}
            <li class="in-flight">
              {probeInFlightText(probe.progress.current.tokens)}
              <span class="elapsed"
                >{elapsedLabel((probeNow - startedAtMs(probe.progress.current.since)) / 1000)}</span
              >
            </li>
          {/if}
        </ol>
        <p class="again">
          <button
            type="button"
            class="secondary small probe-stop"
            disabled={probe.cancelling}
            onclick={() => void cancelProbe(model)}
          >
            {probe.cancelling ? "Stopping…" : "Stop measuring"}
          </button>
        </p>
        <p class="hint">
          Stopping keeps the sizes accepted so far as the result. Hiding this keeps the
          measurement running; the form's button shows its state.
        </p>
      </div>
    {:else if probe.phase === "error" && probe.result === null}
      <p class="probe error" role="alert">{probe.message}</p>
      <p class="hint">Hide this to try again from the form's button.</p>
    {:else}
      {@const result = probe.result!}
      {@const verdict = probeVerdict(result)}
      {#if probe.phase === "error"}
        <p class="probe error" role="alert">{probe.message}</p>
        <p class="hint">The previous measurement, below, still stands.</p>
      {/if}
      <div class="probe result">
        <ol class="probe-steps">
          {#each result.steps as step, index (index)}
            <li class={probeOutcomeClass(step.outcome)}>{probeStepText(step)}</li>
          {/each}
        </ol>
        <p class="verdict" class:inconclusive={verdict.proposed === null}>
          {verdict.text}
          {#if verdict.proposed !== null}
            — <button
              type="button"
              class="primary small"
              onclick={() => {
                useMeasured(verdict.proposed);
                closePanel();
              }}
            >
              Use {verdict.proposed.toLocaleString()}
            </button>
          {/if}
        </p>
        {#if verdict.stoppedEarly !== null}<p class="hint stopped-early">{verdict.stoppedEarly}</p>{/if}
        {#if verdict.note !== null}<p class="hint">{verdict.note}</p>{/if}
        <p class="hint">Nothing is written until you save the form.</p>
        {#if rerunArmed}
          <p class="probe-question" role="group" aria-label="Measure again">
            Send one full-window prompt again?
            <button
              type="button"
              class="primary small measure-now"
              onclick={() => {
                void measureContext(model);
                focusInPanel(".close");
              }}
            >
              Measure now
            </button>
            <button
              type="button"
              class="secondary small"
              onclick={() => {
                rerunArmed = false;
                focusInPanel(".measure-again");
              }}
            >
              Cancel
            </button>
          </p>
          <p class="hint">{PROBE_COST_NOTE}</p>
        {:else}
          <p class="again">
            <button
              type="button"
              class="secondary small measure-again"
              disabled={wizards[model]?.running ?? false}
              onclick={() => {
                rerunArmed = true;
                focusInPanel(".measure-now");
              }}
            >
              Measure again
            </button>
          </p>
        {/if}
      </div>
    {/if}
  </Panel>
{/if}

<style>
  .page {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    padding: 1rem;
    box-sizing: border-box;
    /* The scroller is the containing block for its absolutely
     * positioned descendants — the `.sr` elements (the live regions, the
     * thead's hidden "Actions"). Without this their boxes are placed
     * against the initial containing block at their static position deep
     * in the scrolled content, and the DOCUMENT gains scroll height below
     * `.app` — a second scrollbar and dead space under the page, seen when
     * a model form opened (reproduced: 912 px of document for an 800 px
     * viewport; 800 with this rule). */
    position: relative;
  }

  .inner {
    max-width: 52rem;
    margin: 0 auto;
  }

  h2 {
    margin: 0 0 0.25rem;
    font-size: 1.05rem;
  }

  h3 {
    margin: 0;
    font-size: 0.95rem;
    overflow-wrap: anywhere;
  }

  section {
    margin-bottom: 2rem;
  }

  /* The last section's margin would count toward .page's scrollHeight (a
   * margin does not collapse out of an overflow container) — dead scroll
   * below the content. .page's own padding is the bottom spacing. */
  .inner > section:last-child {
    margin-bottom: 0;
  }

  .reach {
    margin: 0 0 1.25rem;
    font-size: 0.9rem;
    color: var(--fg-dim);
  }

  .reach.down {
    color: var(--danger);
  }

  .link {
    background: none;
    border: 0;
    padding: 0 0.3rem;
    font: inherit;
    color: var(--accent-text);
    cursor: pointer;
    text-decoration: underline;
  }

  /* Buttons, inputs, labels, .hint/.error colours and the .fields card come
   * from styles/forms.css (the page root carries `forms`); only this page's
   * spacing, its selects and its monospace textareas are here. */
  .hint {
    margin: 0.25rem 0 0.75rem;
  }

  .muted {
    color: var(--fg-dim);
    font-weight: 400;
  }

  /* The last check's finding, right under the box it concerns. */
  .hint.tools-warning {
    margin-top: -0.2rem;
    color: var(--danger);
  }

  /* The Tool pictures box, set in under Tools, with its measured cost
   * beside it, and its own finding under it. */
  .pictures-row {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 0.2rem 0.6rem;
    margin-left: 1.4rem;
  }

  .hint.pictures-warning {
    margin: -0.2rem 0 0.75rem 1.4rem;
    color: var(--danger);
  }

  .badge.cost {
    text-transform: none;
    letter-spacing: normal;
    font-weight: 400;
    white-space: normal;
  }

  .error {
    margin: 0.5rem 0;
    font-size: 0.9rem;
  }

  .ok {
    margin: 0.5rem 0;
    font-size: 0.85rem;
    color: var(--accent-text);
  }

  .model-form {
    background: var(--bg);
  }

  .panel {
    margin-top: 1rem;
  }

  .two {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 0.6rem;
  }

  .model-form input:not([type="checkbox"]),
  .model-form textarea,
  .model-form select {
    background: var(--bg-elev);
  }

  .context-row {
    display: flex;
    align-items: flex-end;
    gap: 0.5rem;
  }

  .context-row label {
    flex: 1;
  }


  /* The context probe's boxes: the confirm question under the field; the
   * running, error and result states render inside the panel dialog. */
  .probe {
    margin: 0;
    padding: 0.5rem 0.7rem;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg);
    font-size: 0.85rem;
  }

  .probe .hint {
    margin: 0.3rem 0 0;
  }

  .probe-question {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.5rem;
    margin: 0;
  }

  .probe.running {
    display: flex;
    align-items: flex-start;
    gap: 0.5rem;
    color: var(--fg-dim);
  }

  .probe.running .spinner {
    margin-top: 0.15rem;
  }

  .probe.running .clock {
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

  /* A row whose run is in flight or has landed unseen — the button
   * shows the state and opens the panel; the spinner rides inside it. */
  .wizard-button {
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
  }

  .wizard-button.ready {
    border-color: var(--accent);
    color: var(--accent-text);
  }

  /* `inline`, not `small` — `.forms .small` is the BUTTON size
   * modifier and set its padding on the spinner too, stretching the
   * 0.65 rem circle into a wide oval that grew the button (the wizard
   * button is the one place a spinner rides inside a button). */
  .spinner.inline {
    width: 0.65rem;
    height: 0.65rem;
    padding: 0;
  }

  .link.small {
    font-size: 0.8rem;
  }

  .probe-steps {
    margin: 0;
    padding-left: 1.2rem;
    font-size: 0.8rem;
    color: var(--fg-dim);
    max-height: 12rem;
    overflow-y: auto;
  }

  .probe-steps .accepted {
    color: var(--accent-text);
  }

  .probe-steps .in-flight {
    font-style: italic;
  }

  .probe-steps .cancelled,
  .probe-steps .truncated,
  .probe-steps .timed-out,
  .probe-steps .error {
    color: var(--danger);
  }

  .verdict {
    margin: 0.5rem 0 0;
    font-weight: 600;
  }

  .verdict.inconclusive {
    color: var(--fg-dim);
    font-weight: 500;
  }

  select {
    background: var(--bg);
    color: var(--fg);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.45rem 0.6rem;
    font: inherit;
    font-weight: 400;
    min-width: 0;
  }

  select:focus {
    outline: none;
    border-color: var(--accent);
  }

  /* Fragments are JSON: monospace. */
  textarea {
    font-family: var(--font-mono);
    font-size: 0.85rem;
    resize: vertical;
  }

  fieldset {
    margin: 0;
    padding: 0.6rem 0.75rem 0.75rem;
    border: 1px solid var(--border);
    border-radius: 8px;
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }

  legend {
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--fg-dim);
    padding: 0 0.3rem;
  }

  .preset-description {
    margin: -0.2rem 0 0.2rem;
  }

  .actions {
    display: flex;
    align-items: center;
    gap: 0.6rem;
  }

  /* Visually hidden, still announced: the table header's label and the
   * probe panel's status line share it. */
  .sr {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip: rect(0 0 0 0);
    margin: -1px;
    padding: 0;
    white-space: nowrap;
  }

  .models {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.9rem;
  }

  th {
    text-align: left;
    font-size: 0.75rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--fg-dim);
    padding: 0.3rem 0.5rem;
    border-bottom: 1px solid var(--border);
  }

  td {
    padding: 0.5rem;
    border-bottom: 1px solid var(--border);
    vertical-align: top;
  }

  tr.editing td {
    background: var(--accent-tint);
  }

  tr.expand td {
    padding: 0.6rem 0.5rem 0.9rem;
  }

  .id {
    font-family: var(--font-mono);
    font-size: 0.85rem;
    overflow-wrap: anywhere;
  }

  .name {
    display: block;
    font-weight: 600;
  }

  .name + .id {
    display: block;
    font-size: 0.78rem;
    color: var(--fg-dim);
  }

  .chips {
    display: flex;
    flex-wrap: wrap;
    gap: 0.25rem;
    margin-top: 0.25rem;
  }

  .chips:empty {
    display: none;
  }

  .badge.off {
    color: var(--danger);
  }

  .more-hint summary {
    cursor: pointer;
    list-style: none;
  }

  .more-hint summary::-webkit-details-marker {
    display: none;
  }

  .more-hint .more {
    color: var(--accent-text);
    text-decoration: underline;
  }

  .more-hint[open] .more {
    display: none;
  }

  .more-hint p {
    margin: 0.35rem 0 0;
  }

  .delete-row {
    margin-left: auto;
  }

  .reasoning-summary {
    display: block;
    font-size: 0.85rem;
    margin-bottom: 0.2rem;
  }

  .badge {
    display: inline-block;
    font-size: 0.72rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    border-radius: 999px;
    padding: 0.1rem 0.5rem;
    border: 1px solid var(--border);
    background: var(--bg-elev);
    color: var(--fg-dim);
    white-space: nowrap;
  }

  .badge.ok,
  .badge.verified.verified {
    color: var(--accent-text);
    border-color: var(--accent);
    background: var(--accent-tint);
  }

  .badge.new,
  .badge.verified.partial {
    color: var(--fg);
  }

  .badge.not_listed {
    color: var(--danger);
    background: var(--danger-tint);
  }

  .badge.verified.partial {
    white-space: normal;
  }

  /* The flex lives on a wrapper, never on the <td>: a flex cell stops being
   * a table-cell box, so it no longer stretches to its row and its bottom
   * border (the row divider) detached from the row whenever another cell
   * was taller — up to 22 px under a three-line Reasoning cell. */
  .actions-cell {
    width: 1%;
  }

  .actions-cell button {
    white-space: nowrap;
  }

  .actions-cell .actions {
    display: flex;
    flex-wrap: nowrap;
    gap: 0.35rem;
    justify-content: flex-end;
  }

  .add {
    display: flex;
    align-items: flex-end;
    gap: 0.5rem;
    margin-top: 1rem;
  }

  .add label {
    flex: 1;
  }

  .dangerzone {
    padding-top: 1rem;
    border-top: 1px solid var(--border);
  }

  @media (max-width: 760px) {
    .page {
      padding: 0.75rem;
    }

    .two {
      grid-template-columns: 1fr;
    }

    /* The table collapses to two-line cards: name and chips, then
     * context · reasoning · actions on one wrapping line. */
    .models,
    .models tbody,
    .models tr,
    .models td {
      display: block;
    }

    .models thead {
      display: none;
    }

    .models tr.model {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 0.25rem 0.75rem;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 0.45rem 0.6rem;
      margin-bottom: 0.5rem;
      background: var(--bg-elev);
    }

    .models tr.editing {
      border-color: var(--accent);
    }

    .models td {
      padding: 0;
      border: 0;
      min-width: 0;
    }

    .models td.model-cell {
      flex-basis: 100%;
    }

    .models td[data-label="Context"]::before {
      content: "Context ";
      color: var(--fg-dim);
      font-size: 0.75rem;
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }

    .reasoning-summary {
      display: inline;
      margin: 0 0.35rem 0 0;
    }

    tr.editing td {
      background: none;
    }

    .actions-cell {
      width: auto;
      margin-left: auto;
    }

    .actions-cell .actions {
      flex-wrap: wrap;
    }

    .models tr.expand {
      margin-bottom: 0.5rem;
    }

    .models tr.expand td {
      display: block;
      padding: 0;
    }

    .add,
    .context-row {
      flex-direction: column;
      align-items: stretch;
    }
  }
</style>
