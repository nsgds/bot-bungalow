<script lang="ts">
  import { onMount } from "svelte";
  import { api, type AdminEndpoint, type AdminEndpointDetail, type Me, type Prompt } from "./api";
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

  onMount(() => {
    if (!me.is_admin) return;
    void loadEndpoints();
    void loadPresets();
  });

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
