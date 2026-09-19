<script lang="ts">
  import { onMount } from "svelte";
  import {
    api,
    type AdminEndpoint,
    type AdminEndpointDetail,
    type AdminLimits,
    type LimitKey,
    type Me,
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
  import { localTimeLabel } from "./time";

  /* '/admin': the endpoint list + create form, and the shared presets. The
   * server 403s every admin route for non-admins; the is_admin check here
   * only avoids rendering a page that would fail. */
  let { me, navigate }: { me: Me; navigate: (path: string) => void } = $props();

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

  /* M8.7: the upload caps (see the section's hint for the semantics). */
  let limits = $state<AdminLimits | null>(null);
  let limitsError = $state<string | null>(null);
  /* A number input binds a number (or "" while empty); parsed on Save. */
  let limitDraft = $state<Record<LimitKey, string | number>>({ max_upload_mb: "", pdf_max_pages: "" });
  let limitsSaving = $state(false);
  let limitsSaved = $state(false);

  /* Each field's most is the server's ceiling for this container (the
   * input's `max` comes from the response); the server's 422 is the rule. */
  const LIMIT_FIELDS: ReadonlyArray<{ key: LimitKey; label: string; unit: string; hint: string }> = [
    {
      key: "max_upload_mb",
      label: "Largest upload",
      unit: "MB",
      hint: "Per file, any kind. An upload takes about twice its size in memory while it is checked, several at once; the most allowed follows the container's memory.",
    },
    {
      key: "pdf_max_pages",
      label: "PDF pages",
      unit: "pages",
      hint: "Each page is sent as an image on every later turn of its conversation; the cap bounds how slow a chat can get, not one upload. The most allowed follows the container's memory.",
    },
  ];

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
  let limitsNote = $state<string | null>(null);
  /* The keys the admin typed into since the last save. */
  let limitDirty = $state(new Set<LimitKey>());

  onMount(() => {
    if (!me.is_admin) return;
    void loadEndpoints();
    void loadPresets();
    void loadLimits();
  });

  async function loadLimits() {
    try {
      const fetched = await api.admin.limits.get();
      limits = fetched;
      limitDraft = {
        max_upload_mb: String(fetched.limits.max_upload_mb.value),
        pdf_max_pages: String(fetched.limits.pdf_max_pages.value),
      };
    } catch (cause) {
      limitsError = describeApiError(cause, "Could not load the upload limits");
    }
  }

  async function saveLimits(event: SubmitEvent) {
    event.preventDefault();
    if (limits === null) return;
    limitsError = null;
    limitsNote = null;
    const changes: Partial<Record<LimitKey, number>> = {};
    for (const field of LIMIT_FIELDS) {
      const raw = String(limitDraft[field.key] ?? "").trim();
      const parsed = Number.parseInt(raw, 10);
      if (!Number.isFinite(parsed) || String(parsed) !== raw) {
        limitsError = `${field.label} must be a whole number.`;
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
      limitsSaved = false;
      limitsNote = "Nothing changed.";
      return;
    }
    await pushLimits(changes);
  }

  async function resetLimit(key: LimitKey) {
    await pushLimits({ [key]: null });
  }

  /* Any edit retires the last outcome, so "Saved" never sits beside a
   * dirty field. */
  function onLimitInput(key: LimitKey) {
    limitsSaved = false;
    limitsNote = null;
    limitDirty = new Set([...limitDirty, key]);
  }

  /* Only the keys sent come back into the draft, and only they leave the
   * dirty set: "Use default" on one cap must not discard an unsaved edit to
   * the other, nor make the next Save skip it. */
  async function pushLimits(changes: Partial<Record<LimitKey, number | null>>) {
    limitsSaving = true;
    limitsError = null;
    limitsNote = null;
    limitsSaved = false;
    try {
      const fetched = await api.admin.limits.put(changes);
      limits = fetched;
      for (const key of Object.keys(changes) as LimitKey[]) {
        limitDraft[key] = String(fetched.limits[key].value);
      }
      limitDirty = new Set([...limitDirty].filter((key) => !(key in changes)));
      limitsSaved = true;
    } catch (cause) {
      limitsError = describeApiError(cause, "Save failed");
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

<div class="page forms">
  <div class="inner">
    <nav class="crumbs">
      <a href={build({ kind: "new" })} onclick={(event) => go(event, build({ kind: "new" }))}>
        ← Chat
      </a>
      <a
        href={build({ kind: "settings" })}
        onclick={(event) => go(event, build({ kind: "settings" }))}
      >
        Settings
      </a>
    </nav>
    <h1>Admin</h1>

    {#if !me.is_admin}
      <p class="hint">Admins only.</p>
    {:else}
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
              <input name="api_key" type="password" bind:value={form.api_key} autocomplete="off" />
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
        {#if limitsError !== null && limits === null}
          <p class="error" role="alert">{limitsError}</p>
        {:else if limits === null}
          <p class="hint">Loading…</p>
        {:else}
          <p class="hint memory">Container memory: {memoryLabel(limits)}.</p>
          <p class="hint memory">
            Sends: up to {formatSize(limits.memory.max_image_bytes)} of images per conversation,
            after room for {UPLOAD_READERS} uploads at the file cap in force — a higher cap leaves
            sends less.
          </p>
          <form class="fields limits" onsubmit={saveLimits}>
            {#each LIMIT_FIELDS as field (field.key)}
              {@const limit = limits.limits[field.key]}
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
                    oninput={() => onLimitInput(field.key)}
                    disabled={limitsSaving}
                  />
                  <span class="unit">{field.unit}</span>
                  <span class="source">
                    {#if limit.source === "admin"}
                      set here · default {limit.default}
                      <button
                        type="button"
                        class="link"
                        disabled={limitsSaving}
                        onclick={() => resetLimit(field.key)}>Use default</button
                      >
                    {:else}
                      the default
                    {/if}
                    · up to {limit.ceiling}
                  </span>
                </span>
              </label>
              {#if limit.clamped}
                <p class="field-hint clamped" role="status">
                  {limit.source === "admin" ? "Saved" : "The default is"}
                  {limit.saved ?? limit.default}, in force {limit.value}: the container's memory
                  allows up to {limit.ceiling}.
                </p>
              {/if}
              <p class="field-hint">{field.hint}</p>
            {/each}
            {#if limitsError !== null}<p class="error" role="alert">{limitsError}</p>{/if}
            <div class="actions">
              <button type="submit" class="primary" disabled={limitsSaving}>
                {limitsSaving ? "Saving…" : "Save limits"}
              </button>
              {#if limitsSaved}<span class="status" role="status">Saved</span>{/if}
              {#if limitsNote !== null}<span class="status note" role="status">{limitsNote}</span>{/if}
            </div>
          </form>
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

  .crumbs {
    display: flex;
    gap: 1rem;
    font-size: 0.85rem;
  }

  .crumbs a,
  .endpoint {
    color: var(--accent-text);
    text-decoration: none;
  }

  .crumbs a:hover {
    text-decoration: underline;
  }

  h1 {
    margin: 0.5rem 0 1rem;
    font-size: 1.3rem;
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

  .memory {
    margin-top: -0.3rem;
  }

  .status {
    font-size: 0.85rem;
    color: var(--accent-text);
  }

  .status.note {
    color: var(--fg-dim);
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
