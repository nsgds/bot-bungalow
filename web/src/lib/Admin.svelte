<script lang="ts">
  import PasswordInput from "./PasswordInput.svelte";
  import { onMount, untrack } from "svelte";
  import {
    api,
    type AdminEndpoint,
    type AdminEndpointDetail,
    type AdminLimits,
    type LimitKey,
    type Me,
    type Modes,
    type Prompt,
  } from "./api";
  import {
    emptyEndpointForm,
    endpointPayload,
    endpointSummary,
    hasErrors,
    validateEndpointForm,
    type EndpointForm,
    type FieldErrors,
  } from "./adminModels";
  import CapParamChips from "./CapParamChips.svelte";
  import { formatSize } from "./attachments";
  import { describeApiError, promptExcerpt, sortByName } from "./format";
  import PromptEditor from "./PromptEditor.svelte";
  import { build, plainLeftClick } from "./router";
  import { localTimeLabel, relativeTime } from "./time";

  /* '/admin': the endpoint list + create form, and the shared presets. The
   * server 403s every admin route for non-admins; the is_admin check here
   * only avoids rendering a page that would fail. */
  let {
    me,
    navigate,
    onmodes,
  }: {
    me: Me;
    navigate: (path: string) => void;
    /* The switch saved: the shell follows at once. */
    onmodes?: (modes: Modes) => void;
  } = $props();

  let modes = $state<Modes | null>(null);
  const projectOff = $derived(modes?.project === false);
  let modesLoadError = $state<string | null>(null);
  let modesSaving = $state(false);
  let modesOutcome = $state<string | null>(null);
  let modesError = $state<string | null>(null);

  /* The list arrives first; each row's reachability and counts come from
   * its own GET afterwards — that call probes the endpoint (up to the
   * server's probe timeout each), so the list does not wait on it. */
  let endpoints = $state<AdminEndpoint[] | null>(null);
  let listError = $state<string | null>(null);
  let details = $state<Record<string, AdminEndpointDetail | "loading" | "error">>({});

  let showCreate = $state(false);
  let form = $state<EndpointForm>(emptyEndpointForm());
  let formErrors = $state<FieldErrors<EndpointForm>>({});
  let creating = $state(false);
  let createError = $state<string | null>(null);

  /* Shared presets (owner_uid NULL): every user sees them in the new-chat
   * picker. Editing here touches no conversation — each stored its own
   * snapshot at creation. */
  let presets = $state<Prompt[] | null>(null);
  let presetsError = $state<string | null>(null);
  /* null = editor closed; id null = creating a new preset. */
  let editing = $state<{ id: string | null; prompt: { name: string; body: string } | null } | null>(
    null,
  );
  let presetError = $state<string | null>(null);

  /* M8.7, M9.2a: the runtime limits, in sections with a Save each (see
   * each section's hint for the semantics). */
  type LimitSection = "uploads" | "files" | "chats";
  let limits = $state<AdminLimits | null>(null);
  let limitsLoadError = $state<string | null>(null);
  /* A number input binds a number (or "" while empty); parsed on Save. */
  let limitDraft = $state<Partial<Record<LimitKey, string | number>>>({});
  let limitsSaving = $state(false);
  const noOutcome = () => ({ saved: false, note: null as string | null, error: null as string | null });
  let outcome = $state<Record<LimitSection, ReturnType<typeof noOutcome>>>({
    uploads: noOutcome(),
    files: noOutcome(),
    chats: noOutcome(),
  });

  /* Each field's most is the server's ceiling (the input's `max` comes from
   * the response): the container's memory for the upload caps, the hard cap
   * for the project-file ones. The server's 422 is the rule. */
  const LIMIT_FIELDS: ReadonlyArray<{
    key: LimitKey;
    section: LimitSection;
    label: string;
    unit: string;
    hint: string;
  }> = [
    {
      key: "max_upload_mb",
      section: "uploads",
      label: "Largest upload",
      unit: "MB",
      hint: "Per file, any kind. An upload takes about twice its size in memory while it is checked, several at once; the most allowed follows the container's memory.",
    },
    {
      key: "pdf_max_pages",
      section: "uploads",
      label: "PDF pages",
      unit: "pages",
      hint: "Each page is sent as an image on every later turn of its conversation; the cap bounds how slow a chat can get, not one upload. The most allowed follows the container's memory.",
    },
    {
      key: "project_file_max_mb",
      section: "files",
      label: "Largest file",
      unit: "MB",
      hint: "Per file uploaded to a project. Files are streamed to disk, so a higher cap costs no memory.",
    },
    {
      key: "project_quota_mb",
      section: "files",
      label: "Storage per person",
      unit: "MB",
      hint: "Across all of one person's projects. Identical files count once; old versions count until they are deleted. Lowering it keeps what is stored and refuses new bytes.",
    },
    {
      key: "min_free_disk_mb",
      section: "files",
      label: "Keep free on the data disk",
      unit: "MB",
      hint: "Uploads and new previews stop when the disk would drop below this, counting what uploads in progress still have to write. Chats keep working. The default is 20 GB, or a tenth of a smaller disk.",
    },
    {
      key: "max_tool_steps",
      section: "chats",
      label: "Tool steps per reply",
      unit: "steps",
      hint: "Applies while Project Mode is on. A reply that needs more steps is stopped and removed, and the message goes back to the composer.",
    },
    {
      key: "max_file_changes",
      section: "chats",
      label: "File changes per reply",
      unit: "changes",
      hint: "Past the limit the model is told to finish. If it tries to change more anyway, its reply ends there and the files it changed are kept.",
    },
    {
      key: "max_messages",
      section: "chats",
      label: "Messages per reply",
      unit: "messages",
      hint: "Notes and questions one reply may send to the project's other chats. Past the limit a further one is refused and the reply carries on.",
    },
    {
      key: "hop_budget",
      section: "chats",
      label: "Automatic replies in a row",
      unit: "replies",
      hint: "How many times chats may answer each other automatically after one message of a person's before the replies pause and ask them to continue. Continuing allows this many more.",
    },
    {
      key: "auto_cap",
      section: "chats",
      label: "Automatic replies at once",
      unit: "replies",
      hint: "Across the whole server; each project runs one at a time, and people's own messages always go first. 0 puts every automatic reply on hold: one already running finishes, the rest wait until this is raised, and people can still answer and send as usual. To hold only one project's, use Stop automatic replies on its page.",
    },
  ];

  function fieldsOf(section: LimitSection) {
    return LIMIT_FIELDS.filter((field) => field.section === section && limits?.limits[field.key] !== undefined);
  }

  /* The janitor's last measurement of the preview cache: none before its first sweep. */
  function cacheLine(storage: AdminLimits["storage"]): string {
    return storage.cache_swept_at === null
      ? "not measured yet"
      : `${formatSize(storage.cache_bytes)} (measured ${relativeTime(storage.cache_swept_at)})`;
  }

  /* The project-file keys are MB of disk: shown in GB beside the number. */
  function inGb(key: LimitKey, mb: number): string {
    return fieldsOf("files").some((field) => field.key === key) ? ` (${formatSize(mb * 1024 ** 2)})` : "";
  }

  function draftGb(key: LimitKey): string | null {
    const raw = String(limitDraft[key] ?? "").trim();
    const mb = Number.parseInt(raw, 10);
    if (!Number.isFinite(mb) || String(mb) !== raw || mb < 1024) return null;
    return `= ${formatSize(mb * 1024 ** 2)}`;
  }

  /* "2.0 GB (the container's limit)" — what the ceilings were derived
   * from, and whether that was a real limit or a fallback. */
  /* limits.UPLOAD_CONCURRENCY on the server: how many upload bodies the
   * envelope reserves room for at the cap. */
  const UPLOAD_READERS = 4;

  function memoryLabel(limits: AdminLimits): string {
    const gib = limits.memory.limit_bytes / 1024 ** 3;
    const figure =
      gib < 1
        ? `${Math.round(limits.memory.limit_bytes / 1024 ** 2)} MB`
        : `${gib >= 10 ? gib.toFixed(0) : gib.toFixed(1)} GB`;
    const source =
      limits.memory.source === "cgroup"
        ? "the container's limit"
        : limits.memory.source === "host"
          ? "a quarter of the host, no container limit set"
          : "assumed, no limit readable";
    return `${figure} (${source})`;
  }
  /* The keys the admin typed into since the last save. */
  let limitDirty = $state(new Set<LimitKey>());

  onMount(() => {
    if (!me.is_admin) return;
    void loadModes();
    void loadEndpoints();
    void loadPresets();
    void loadLimits();
  });

  /* The switch follows later changes of the shell's mode (a refusal
   * elsewhere, a re-read on return) when it is not saving; the page's own
   * read wins over what the shell held when it opened. */
  let seenShell = untrack(() => me.modes?.project);
  $effect(() => {
    const shell = me.modes?.project;
    if (shell === undefined || shell === seenShell) return;
    seenShell = shell;
    untrack(() => {
      if (!modesSaving && modes !== null && modes.project !== shell) modes = { ...modes, project: shell };
    });
  });

  async function loadModes() {
    try {
      modes = await api.admin.modes.get();
      /* The shell may have heard otherwise (a refusal, a stale tab). */
      onmodes?.(modes);
    } catch (cause) {
      modesLoadError = describeApiError(cause, "Could not load the modes");
    }
  }

  /* Saved as soon as it changes; turning it off asks first. A change that
   * is cancelled or fails puts the switch back. */
  async function changeProjectMode(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    let saved = modes;
    if (saved === null) return;
    if (modesSaving) {
      input.checked = saved.project;
      return;
    }
    const wanted = input.checked;
    modesOutcome = null;
    modesError = null;
    if (
      !wanted &&
      !confirm(
        "Turn Project Mode off? Nobody will be able to open their projects until it's back on. Nothing is deleted. A reply that is reading project files is stopped and its message returned to the chat. Automatic replies stop, and wait for Resume when it's back on.",
      )
    ) {
      input.checked = saved.project;
      return;
    }
    modesSaving = true;
    try {
      saved = await api.admin.modes.put({ project: wanted });
      modes = saved;
      modesOutcome = saved.project ? "Project Mode is on." : "Project Mode is off.";
      onmodes?.(saved);
    } catch (cause) {
      modesError = describeApiError(cause, "Could not change Project Mode");
    } finally {
      input.checked = saved.project;
      modesSaving = false;
    }
  }

  async function loadLimits() {
    try {
      const fetched = await api.admin.limits.get();
      limits = fetched;
      limitDraft = Object.fromEntries(
        Object.entries(fetched.limits).map(([key, limit]) => [key, String(limit.value)]),
      );
    } catch (cause) {
      limitsLoadError = describeApiError(cause, "Could not load the limits");
    }
  }

  async function saveLimits(event: SubmitEvent, section: LimitSection) {
    event.preventDefault();
    if (limits === null) return;
    outcome[section] = noOutcome();
    const changes: Partial<Record<LimitKey, number>> = {};
    for (const field of fieldsOf(section)) {
      const raw = String(limitDraft[field.key] ?? "").trim();
      const parsed = Number.parseInt(raw, 10);
      if (!Number.isFinite(parsed) || String(parsed) !== raw) {
        outcome[section].error = `${field.label} must be a whole number.`;
        return;
      }
      /* Only a key the admin edited to a new value goes (M8.13): a clamped
       * 100 shown as 64 stays a saved 100 — and comes back when the
       * container grows — unless the admin types 64 themselves. */
      const limit = limits.limits[field.key];
      const edited = limitDirty.has(field.key) && parsed !== (limit.saved ?? limit.default);
      if (edited) changes[field.key] = parsed;
    }
    if (Object.keys(changes).length === 0) {
      outcome[section].note = "Nothing changed.";
      return;
    }
    await pushLimits(changes, section);
  }

  async function resetLimit(key: LimitKey, section: LimitSection) {
    await pushLimits({ [key]: null }, section);
  }

  /* Any edit retires its section's last outcome, so "Saved" never sits
   * beside a dirty field. */
  function onLimitInput(key: LimitKey, section: LimitSection) {
    outcome[section] = noOutcome();
    limitDirty = new Set([...limitDirty, key]);
  }

  /* Only the keys sent come back into the draft, and only they leave the
   * dirty set: "Use default" on one cap must not discard an unsaved edit to
   * another, nor make the next Save skip it. */
  async function pushLimits(changes: Partial<Record<LimitKey, number | null>>, section: LimitSection) {
    limitsSaving = true;
    outcome[section] = noOutcome();
    try {
      const fetched = await api.admin.limits.put(changes);
      limits = fetched;
      for (const key of Object.keys(changes) as LimitKey[]) {
        limitDraft[key] = String(fetched.limits[key].value);
      }
      limitDirty = new Set([...limitDirty].filter((key) => !(key in changes)));
      outcome[section].saved = true;
    } catch (cause) {
      outcome[section].error = describeApiError(cause, "Save failed");
    } finally {
      limitsSaving = false;
    }
  }

  async function loadEndpoints() {
    try {
      endpoints = await api.admin.endpoints.list();
    } catch (cause) {
      listError = describeApiError(cause, "Could not load endpoints");
      return;
    }
    for (const endpoint of endpoints) void loadDetail(endpoint.id);
  }

  async function loadDetail(id: string) {
    details[id] = "loading";
    try {
      details[id] = await api.admin.endpoints.get(id);
    } catch {
      details[id] = "error";
    }
  }

  type DetailState = AdminEndpointDetail | "loading" | "error" | undefined;

  function isPending(detail: DetailState): boolean {
    return detail === undefined || detail === "loading";
  }

  function summary(detail: DetailState): string {
    if (detail === undefined || detail === "loading") return "Checking…";
    if (detail === "error") return "Could not load";
    return endpointSummary(detail);
  }

  function go(event: MouseEvent, path: string) {
    if (!plainLeftClick(event)) return;
    event.preventDefault();
    navigate(path);
  }

  async function create(event: SubmitEvent) {
    event.preventDefault();
    formErrors = validateEndpointForm(form);
    if (hasErrors(formErrors)) return;
    creating = true;
    createError = null;
    try {
      const created = await api.admin.endpoints.create(endpointPayload(form, "create"));
      /* The rest (include_usage, the model list, each model's reasoning
       * config) is on the endpoint's own page, which is where the admin
       * goes next anyway. */
      navigate(build({ kind: "admin-endpoint", id: created.id }));
    } catch (cause) {
      createError = describeApiError(cause, "Could not create the endpoint");
    } finally {
      creating = false;
    }
  }

  async function loadPresets() {
    try {
      presets = sortByName(await api.admin.prompts.list());
    } catch (cause) {
      presetsError = describeApiError(cause, "Could not load presets");
    }
  }

  function openEditor(preset: Prompt | null) {
    presetError = null;
    editing =
      preset === null
        ? { id: null, prompt: null }
        : { id: preset.id, prompt: { name: preset.name, body: preset.body } };
  }

  function closeEditor() {
    editing = null;
    presetError = null;
  }

  async function savePreset(name: string, body: string) {
    if (editing === null) return;
    presetError = null;
    try {
      const current = presets ?? [];
      if (editing.id === null) {
        const created = await api.admin.prompts.create(name, body);
        presets = sortByName([...current, created]);
      } else {
        const updated = await api.admin.prompts.update(editing.id, name, body);
        presets = sortByName(current.map((preset) => (preset.id === updated.id ? updated : preset)));
      }
      editing = null;
    } catch (cause) {
      presetError = describeApiError(cause, "Could not save the preset");
    }
  }

  async function removePreset(preset: Prompt) {
    if (!confirm(`Delete the preset "${preset.name}"? Existing conversations keep their copy.`)) {
      return;
    }
    presetError = null;
    try {
      await api.admin.prompts.remove(preset.id);
      presets = (presets ?? []).filter((item) => item.id !== preset.id);
      if (editing?.id === preset.id) editing = null;
    } catch (cause) {
      presetError = describeApiError(cause, "Could not delete the preset");
    }
  }
</script>

{#snippet limitForm(section: LimitSection, limits: AdminLimits)}
  {@const result = outcome[section]}
  <form class="fields limits {section}" onsubmit={(event) => saveLimits(event, section)}>
    {#each fieldsOf(section) as field (field.key)}
      {@const limit = limits.limits[field.key]}
      {@const gb = draftGb(field.key)}
      <label>
        {field.label}
        <span class="limit-row">
          <input
            name={field.key}
            type="number"
            inputmode="numeric"
            min={limit.floor}
            max={limit.ceiling}
            step="1"
            bind:value={limitDraft[field.key]}
            oninput={() => onLimitInput(field.key, section)}
            disabled={limitsSaving}
          />
          <span class="unit">{field.unit}</span>
          {#if section === "files"}
            <span class="gb">{gb ?? ""}</span>
          {/if}
          <span class="source">
            {#if limit.source === "admin"}
              set here · default {limit.default}{inGb(field.key, limit.default)}
              <button
                type="button"
                class="link"
                aria-label="Use default: {field.label}"
                disabled={limitsSaving}
                onclick={() => resetLimit(field.key, section)}>Use default</button
              >
            {:else}
              the default
            {/if}
            · up to {limit.ceiling}{inGb(field.key, limit.ceiling)}
          </span>
        </span>
      </label>
      {#if limit.clamped}
        <!-- Only the upload caps follow the memory; a disk key's ceiling is its hard cap. -->
        <p class="field-hint clamped" role="status">
          {limit.source === "admin" ? "Saved" : "The default is"}
          {limit.saved ?? limit.default}, in force {limit.value}: {limit.value > (limit.saved ?? limit.default)
            ? `the least allowed is ${limit.floor}`
            : section === "files"
              ? `the most allowed is ${limit.ceiling}`
              : `the container's memory allows up to ${limit.ceiling}`}.
        </p>
      {/if}
      <p class="field-hint">{field.hint}</p>
    {/each}
    {#if result.error !== null}<p class="error" role="alert">{result.error}</p>{/if}
    <div class="actions">
      <button type="submit" class="primary" disabled={limitsSaving}>
        {limitsSaving ? "Saving…" : "Save limits"}
      </button>
      {#if result.saved}<span class="status" role="status">Saved</span>{/if}
      {#if result.note !== null}<span class="status note" role="status">{result.note}</span>{/if}
    </div>
  </form>
{/snippet}

<div class="page forms">
  <div class="inner">
    {#if !me.is_admin}
      <p class="hint">Admins only.</p>
    {:else}
      {#if limits?.integrity?.ok === false}
        {@const integrity = limits.integrity}
        <div class="integrity" role="alert">
          <p>
            <strong>The database failed its integrity check</strong> when Bungalow started ({localTimeLabel(
              integrity.checked_at,
            )}; {integrity.problems === 1 ? "1 problem" : `${integrity.problems} problems`} found). Bungalow is
            running, but some data may be damaged.
          </p>
          <p>
            Restore the latest good snapshot: stop the app, remove <code>bungalow.db-wal</code> and
            <code>bungalow.db-shm</code>, restore the snapshot with its file copies, then start the app. The
            server log has the details. See "Backup and restore" in the README.
          </p>
        </div>
      {/if}
      {#if limits?.disk_full === true}
        <div class="integrity" role="alert">
          <p>
            <strong>The server's disk is full.</strong> Chats can be read, but nothing can be saved. Free some space:
            the app goes on by itself.
          </p>
        </div>
      {/if}
      {#if limits?.outside_volume === true}
        <div class="integrity" role="alert">
          <p>
            <strong>Your data isn't on a volume.</strong> Everything in Bungalow is deleted when its container
            is recreated, which an upgrade does. Copy the data out before upgrading: see "Upgrading from 0.2.2" in
            the README.
          </p>
        </div>
      {/if}
      <section class="modes">
        <div class="section-head">
          <h2>Modes</h2>
        </div>
        <p class="hint">Simple Mode — Always on.</p>
        {#if modesLoadError !== null}
          <p class="error" role="alert">{modesLoadError}</p>
        {:else if modes === null}
          <p class="hint">Loading…</p>
        {:else}
          <label class="check">
            <input
              type="checkbox"
              role="switch"
              name="project_mode"
              aria-describedby="project-mode-hint"
              checked={modes.project}
              onchange={changeProjectMode}
              onclick={(event) => {
                /* aria-disabled, not disabled: a disabled control drops focus. */
                if (modesSaving) event.preventDefault();
              }}
              aria-disabled={modesSaving ? "true" : undefined}
            />
            Project Mode
          </label>
          <p class="field-hint" id="project-mode-hint">
            Projects with their own files and chats. Turned off, it disappears for everyone and its
            pages won't open; nothing is deleted, and turning it back on brings everything back.
          </p>
          {#if modesError !== null}<p class="error" role="alert">{modesError}</p>{/if}
          {#if modesOutcome !== null}<p class="status" role="status">{modesOutcome}</p>{/if}
        {/if}
      </section>

      <section>
        <div class="section-head">
          <h2>Endpoints</h2>
          <button class="secondary" onclick={() => (showCreate = !showCreate)}>
            {showCreate ? "Cancel" : "+ Add endpoint"}
          </button>
        </div>
        <p class="hint">
          Any OpenAI-compatible API. Models are discovered from its /v1/models and stay invisible
          to users until configured and enabled on the endpoint's page.
        </p>

        {#if showCreate}
          <form class="fields create" onsubmit={create}>
            <label>
              Name
              <input name="name" bind:value={form.name} autocomplete="off" />
            </label>
            {#if formErrors.name}<p class="field-error">{formErrors.name}</p>{/if}
            <label>
              Base URL
              <input
                name="base_url"
                bind:value={form.base_url}
                placeholder="http://host:8000 — without /v1"
                autocomplete="off"
                spellcheck="false"
              />
            </label>
            {#if formErrors.base_url}<p class="field-error">{formErrors.base_url}</p>{/if}
            <label>
              API key (optional)
              <PasswordInput
                name="api_key"
                label="API key"
                placeholder=""
                bind:value={form.api_key}
                autocomplete="off"
              />
            </label>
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
              Usage reporting, the model list and each model's reasoning config are on the
              endpoint's page once it exists.
            </p>
            {#if createError}<p class="error" role="alert">{createError}</p>{/if}
            <div class="actions">
              <button class="primary" disabled={creating}>{creating ? "Creating…" : "Create"}</button>
            </div>
          </form>
        {/if}

        {#if listError !== null}
          <p class="error" role="alert">{listError}</p>
        {:else if endpoints === null}
          <p class="hint">Loading…</p>
        {:else if endpoints.length === 0}
          <p class="hint">No endpoints yet. Add one to discover its models.</p>
        {:else}
          <ul class="endpoints">
            {#each endpoints as endpoint (endpoint.id)}
              <li>
                <a
                  class="endpoint"
                  href={build({ kind: "admin-endpoint", id: endpoint.id })}
                  onclick={(event) => go(event, build({ kind: "admin-endpoint", id: endpoint.id }))}
                >
                  <span class="name">{endpoint.name}</span>
                  <span class="url">{endpoint.base_url}</span>
                  <span class="status" class:pending={isPending(details[endpoint.id])}>
                    {summary(details[endpoint.id])}
                  </span>
                </a>
              </li>
            {/each}
          </ul>
        {/if}
      </section>

      <section>
        <div class="section-head">
          <h2>Uploads</h2>
        </div>
        <p class="hint">
          Limits on what users may attach. The environment sets the defaults; a value saved here
          overrides it for the next upload, no restart needed.
        </p>
        {#if limitsLoadError !== null}
          <p class="error" role="alert">{limitsLoadError}</p>
        {:else if limits === null}
          <p class="hint">Loading…</p>
        {:else}
          <p class="hint memory">Container memory: {memoryLabel(limits)}.</p>
          <p class="hint memory">
            Sends: up to {formatSize(limits.memory.max_image_bytes)} of images per conversation,
            after room for {UPLOAD_READERS} uploads at the file cap in force — a higher cap leaves
            sends less.
          </p>
          {@render limitForm("uploads", limits)}
        {/if}
      </section>

      <section class="project-files">
        <div class="section-head">
          <h2>Project files</h2>
          <a
            class="disk-link"
            href={build({ kind: "admin-disk" })}
            onclick={(event) => go(event, build({ kind: "admin-disk" }))}
            >Disk and cleanup <span aria-hidden="true">›</span></a
          >
        </div>
        <p class="hint">
          Files people keep in their projects, on the data disk. The environment sets the defaults;
          a value saved here applies to the next upload, no restart needed.
        </p>
        {#if limitsLoadError !== null}
          <p class="error" role="alert">{limitsLoadError}</p>
        {:else if limits === null}
          <p class="hint">Loading…</p>
        {:else}
          {@const storage = limits.storage}
          {@const floor = limits.limits.min_free_disk_mb}
          <p class="hint storage">
            Stored across all users: {formatSize(storage.store_bytes)} · Preview cache: {cacheLine(storage)}
          </p>
          <p class="hint storage">
            Free on the data disk: {formatSize(storage.data_free_bytes)}{floor === undefined
              ? ""
              : ` · uploads stop below ${formatSize(floor.value * 1024 ** 2)}`}
          </p>
          {#if storage.low_disk}
            <p class="notice">
              Low disk: uploads and new previews are refused until space is freed or the floor is
              lowered.
            </p>
          {/if}
          {#if storage.janitor_brake}
            <p class="notice">
              Janitor paused: stored files without a database row. Review them on the <a
                href={build({ kind: "admin-disk" })}
                onclick={(event) => go(event, build({ kind: "admin-disk" }))}>Disk page</a
              >.
            </p>
          {/if}
          {#if projectOff}
            <p class="hint mode-off">Project Mode is off; these limits apply when it is on.</p>
          {:else}
            {@render limitForm("files", limits)}
          {/if}
        {/if}
      </section>

      <section class="project-chats">
        <div class="section-head">
          <h2>Project chats</h2>
        </div>
        {#if projectOff}
          <p class="hint mode-off">Project Mode is off; these limits apply when it is on.</p>
        {:else}
        <p class="hint">
          A step is one model request that reads or changes the project's files or messages its other
          chats; a reply takes the steps it needs, then answers. The environment sets the defaults; a value saved here applies
          from the next reply, no restart needed.
        </p>
        {#if limitsLoadError !== null}
          <p class="error" role="alert">{limitsLoadError}</p>
        {:else if limits === null}
          <p class="hint">Loading…</p>
        {:else if fieldsOf("chats").length > 0}
          {@render limitForm("chats", limits)}
        {/if}
        {/if}
      </section>

      <section>
        <div class="section-head">
          <h2>Shared prompt presets</h2>
          {#if editing === null}
            <button class="secondary" onclick={() => openEditor(null)}>+ New preset</button>
          {/if}
        </div>
        <p class="hint">
          Offered to every user in the new-chat picker. A conversation keeps a copy of the text
          it was created with, so editing or deleting a preset does not reach it.
        </p>

        {#if editing !== null}
          <div class="editor">
            <!-- Keyed on the row: PromptEditor seeds its fields once at
                 mount, so Edit on another preset while this one is open must
                 remount it — unkeyed, the form kept the first preset's text
                 and Save wrote it over the second. -->
            {#key editing.id}
              <PromptEditor prompt={editing.prompt} onsave={savePreset} oncancel={closeEditor} />
            {/key}
            {#if presetError}<p class="error" role="alert">{presetError}</p>{/if}
          </div>
        {:else if presetError}
          <p class="error" role="alert">{presetError}</p>
        {/if}

        {#if presetsError !== null}
          <p class="error" role="alert">{presetsError}</p>
        {:else if presets === null}
          <p class="hint">Loading…</p>
        {:else if presets.length === 0}
          <p class="hint">No presets yet.</p>
        {:else}
          <ul class="presets">
            {#each presets as preset (preset.id)}
              <li class="preset">
                <div class="text">
                  <span class="name">{preset.name}</span>
                  <span class="excerpt">{promptExcerpt(preset.body)}</span>
                  <span class="meta">Updated {localTimeLabel(preset.updated_at)}</span>
                </div>
                <div class="row-actions">
                  <button
                    type="button"
                    class="secondary small"
                    aria-label={`Edit ${preset.name}`}
                    onclick={() => openEditor(preset)}>Edit</button
                  >
                  <button
                    type="button"
                    class="danger small"
                    aria-label={`Delete ${preset.name}`}
                    onclick={() => removePreset(preset)}>Delete</button
                  >
                </div>
              </li>
            {/each}
          </ul>
        {/if}
      </section>
    {/if}
  </div>
</div>

<style>
  .page {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    padding: 1rem;
    box-sizing: border-box;
  }

  .inner {
    max-width: 52rem;
    margin: 0 auto;
  }

  h2 {
    margin: 0;
    font-size: 1.05rem;
  }

  section {
    margin-bottom: 2rem;
  }

  .limits input[type="number"] {
    width: 6rem;
  }

  .limit-row {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.5rem;
  }

  .unit,
  .source {
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .link {
    background: none;
    border: 0;
    padding: 0;
    color: var(--accent-text);
    font: inherit;
    font-size: 0.8rem;
    text-decoration: underline;
    cursor: pointer;
  }

  .field-hint {
    margin: -0.2rem 0 0.6rem;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .field-hint.clamped {
    color: var(--accent-text);
  }

  .modes .field-hint {
    margin-top: 0.3rem;
  }

  .modes .status {
    margin: 0;
  }

  .memory,
  .storage {
    margin-top: -0.3rem;
  }

  .gb {
    min-width: 4.5rem;
    font-size: 0.8rem;
    color: var(--accent-text);
  }

  /* Not dismissible: it stands until a start finds the database whole. */
  .integrity {
    margin: 0 0 1rem;
    padding: 0.6rem 0.8rem;
    border: 1px solid var(--danger);
    border-left-width: 0.25rem;
    border-radius: 0.5rem;
    background: var(--danger-tint);
    color: var(--fg);
    font-size: 0.9rem;
  }

  .integrity p {
    margin: 0;
  }

  .integrity p + p {
    margin-top: 0.4rem;
  }

  .notice {
    margin: 0 0 0.75rem;
    padding: 0.5rem 0.75rem;
    border-radius: 8px;
    background: var(--danger-tint);
    color: var(--fg);
    font-size: 0.9rem;
  }

  .status {
    font-size: 0.85rem;
    color: var(--accent-text);
  }

  .status.note {
    color: var(--fg-dim);
  }

  .disk-link,
  .notice a {
    color: var(--accent-text);
  }

  .disk-link {
    font-size: 0.9rem;
    text-decoration: none;
  }

  .disk-link:hover {
    text-decoration: underline;
  }

  .section-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    margin-bottom: 0.25rem;
  }

  /* Buttons, inputs, labels, .hint/.error colours and the .fields card come
   * from styles/forms.css (the page root carries `forms`); only this page's
   * spacing is here. */
  .hint {
    margin: 0.25rem 0 0.75rem;
  }

  .error {
    margin: 0.5rem 0;
    font-size: 0.9rem;
  }

  .fields {
    margin-bottom: 1rem;
  }

  .actions {
    display: flex;
    align-items: center;
    gap: 0.6rem;
  }

  .endpoints,
  .presets {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }

  .endpoint {
    display: grid;
    grid-template-columns: minmax(8rem, 1fr) minmax(8rem, 2fr) auto;
    gap: 0.75rem;
    align-items: baseline;
    padding: 0.65rem 0.85rem;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--bg-elev);
    color: var(--accent-text);
    text-decoration: none;
  }

  .endpoint:hover {
    background: var(--bg-hover);
  }

  .endpoint .name {
    font-weight: 600;
  }

  .endpoint .url,
  .endpoint .status {
    font-size: 0.85rem;
    color: var(--fg-dim);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .status.pending {
    font-style: italic;
  }

  .preset {
    display: flex;
    align-items: center;
    gap: 0.75rem;
    padding: 0.65rem 0.85rem;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--bg-elev);
  }

  .preset .text {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 0.15rem;
  }

  .preset .name {
    font-weight: 600;
  }

  .preset .excerpt,
  .preset .meta {
    font-size: 0.85rem;
    color: var(--fg-dim);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .preset .meta {
    font-size: 0.75rem;
  }

  .row-actions {
    display: flex;
    gap: 0.4rem;
    flex-shrink: 0;
  }

  .editor {
    margin-bottom: 1rem;
  }

  @media (max-width: 760px) {
    .page {
      padding: 0.75rem;
    }

    /* Cards: one field per line. */
    .endpoint {
      grid-template-columns: 1fr;
      gap: 0.2rem;
    }

    .endpoint .url,
    .endpoint .status {
      white-space: normal;
      overflow-wrap: anywhere;
    }

    .preset {
      flex-direction: column;
      align-items: stretch;
    }

    .row-actions {
      justify-content: flex-end;
    }
  }
</style>
