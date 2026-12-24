<script lang="ts" module>
  import type { ModelOption as RememberedOption } from "./api";

  /* The picker's latest list and per-model shown/hidden memory outlive the
   * component: the page is remounted on every visit, and the shell's boot
   * list is older than any refetch made since. A remount starts from the
   * latest refetched list, so an inconclusive answer keeps what IT said. */
  let remembered: { options: RememberedOption[]; shown: Record<string, boolean> } | null = null;

  /** Forget the remembered list (test isolation). */
  export function resetPickerMemory(): void {
    remembered = null;
  }
</script>

<script lang="ts">
  import { endpointGroups as groupByEndpoint } from "./modelGroups";
  import { onMount, untrack } from "svelte";
  import {
    api,
    type Conversation,
    type ModelOption,
    type Prompt,
    type PromptList,
    type SystemPromptSnapshot,
    type UploadResult,
  } from "./api";
  import {
    baseName,
    isProjectAttachment,
    partitionForModel,
    PICTURE_TOKENS_FLOOR,
    type ProjectAttach,
    type UploadTarget,
  } from "./attachments";
  import Composer from "./Composer.svelte";
  import { describeApiError, sortByName } from "./format";
  import { messagingOfModel, type MentionContext } from "./mentions";
  import { resolveLevel } from "./reasoningControl";
  import { build, plainLeftClick } from "./router";
  import {
    loadStoredToggles,
    loadToggles,
    readScopedItem,
    writeScopedItem,
    type Toggles,
  } from "./toggles";
  import { holdUnsent, readUnsent } from "./unsentMemory";

  let {
    models,
    modelsFailed = false,
    onretrymodels = undefined,
    isAdmin,
    oncreated,
    navigate = undefined,
    projectId = null,
    encrypted = false,
    chats = null,
    chatsFailed = false,
    onrefreshchats = undefined,
  }: {
    models: ModelOption[] | null;
    /* The boot list didn't come; Try again asks the shell for it. */
    modelsFailed?: boolean;
    onretrymodels?: () => void;
    isAdmin: boolean;
    /* The conversation row now exists; the first send itself happens in
     * ChatView, carrying the message, the uploaded attachment ids and
     * the reasoning level this composer showed — explicit, because no
     * composer_prefs exist yet for ChatView's own seed to find. */
    oncreated: (
      conversation: Conversation,
      pendingSend: string,
      pendingAttachmentIds: string[],
      pendingReasoningLevel: string | null,
    ) => void;
    /* In-app routing for the admin empty state's link; without it the link
     * is a plain navigation (the SPA fallback serves it). */
    navigate?: ((path: string) => void) | undefined;
    /* A new chat in this project, with its own last model, draft and title. */
    projectId?: string | null;
    /* That project is encrypted (its own-prompt save warns); null: not known yet. */
    encrypted?: boolean | null;
    /* That project's chats, newest first (the shell's list), for the @
     * picker; null while unknown. */
    chats?: readonly Conversation[] | null;
    /* That list's last load failed. */
    chatsFailed?: boolean;
    /* Asks the shell for that list afresh (the picker opening). */
    onrefreshchats?: (() => void) | undefined;
  } = $props();

  /* Both keys are uid-scoped through toggles.ts's storage helpers — a
   * shared browser must not show one user's unsent draft or
   * last model to the next. */
  const LAST_MODEL_KEY = "bungalow.lastModel";
  /* No conversation row exists yet, so this draft is localStorage-only —
   * server-synced drafts start once the conversation does (ChatView). An
   * encrypted project's stays in this tab's memory (`keep`). */
  const NEW_DRAFT_KEY = "bungalow.newChatDraft";
  /* The typed title rides beside the draft, same scoping and lifetime. */
  const NEW_TITLE_KEY = "bungalow.newChatTitle";
  /* A project's new-chat page keeps its own of each; the model falls back
   * to the user's last one. Fixed for the component's life (the shell
   * keys it on the project). */
  const perProject = (base: string) => (projectId === null ? base : `${base}.project.${projectId}`);
  const modelKey = untrack(() => perProject(LAST_MODEL_KEY));
  const draftKey = untrack(() => perProject(NEW_DRAFT_KEY));
  const titleKey = untrack(() => perProject(NEW_TITLE_KEY));
  /* M3 remembered the last-used system prompt under this key; since M3.5 a
   * new chat starts at None (a pinned prompt changes how the assistant
   * behaves — a heavier inheritance than the model). The key is cleared on
   * restore rather than left behind: a custom was stored as its full text. */
  const LEGACY_LAST_PROMPT_KEY = "bungalow.lastPrompt";
  /* The server's prompt limits (name after strip, body as sent), checked
   * here so the refusal names the field instead of arriving as a bare 422. */
  const PROMPT_NAME_MAX = 80;
  const PROMPT_BODY_MAX = 32000;
  /* The server's TITLE_MAX_CHARS. */
  const TITLE_MAX = 60;

  /* The <select>'s value: None, a library row, or a one-off custom. */
  type Choice = "" | "custom" | `preset:${string}` | `mine:${string}`;

  let draft = $state("");
  /* Optional; blank leaves the title to the first message. */
  let title = $state("");
  /* Uploaded-and-ready attachments. Not persisted with the draft: the
   * ids are validated per model and the server janitor reaps unlinked
   * uploads after 24h, so a restored list could be stale either way. */
  let attachments = $state<UploadResult[]>([]);
  let busy = $state(false);
  let error = $state<string | null>(null);
  let notice = $state<string | null>(null);
  let selected = $state("");
  let toggles = $state<Toggles>(loadToggles());
  /* The reasoning level of the picked model, re-seeded from that
   * option's default on every picker change (below). Per-model state: not
   * remembered anywhere — the model memory covers the model, not its level. */
  let reasoningLevel = $state<string | null>(null);
  let lastModel = $state<string | null>(null);
  /* On a project's page: the user's own last model, tried when the
   * project's remembered one is no longer offered. */
  let fallbackModel = $state<string | null>(null);
  /* Reads wait on the uid (/api/me); nothing is persisted before the initial
   * restore lands, so the boot-time "" cannot clobber a stored draft. */
  let storageLoaded = $state(false);

  /* The list is refetched on mount and whenever the tab becomes visible
   * again, so a model enabled meanwhile shows up without a reload. The prop
   * is the boot list; `listing` is what the
   * picker renders: the latest list plus a per-model shown/hidden memory.
   * A `live: null` (an inconclusive probe — a timeout, a router's 504/502)
   * keeps the model's PREVIOUS state, so a transient timeout cannot make a
   * healthy model vanish; on first sight it counts as shown. The latest
   * refetched list is kept across remounts (`remembered`). */
  let listing = $state<{ options: ModelOption[]; shown: Record<string, boolean> } | null>(null);
  let refetched = false;

  function applyModels(options: ModelOption[]): void {
    const previous = listing?.shown ?? {};
    const shown: Record<string, boolean> = {};
    for (const option of options) {
      const key = keyOf(option);
      shown[key] = option.live === null ? (previous[key] ?? true) : option.live;
    }
    listing = { options, shown };
  }

  /* The boot list from the shell seeds the picker synchronously (the first
   * paint must not wait for an effect), and again if the prop changes —
   * unless an own refetch has already landed, in which case the older list
   * must not win. */
  untrack(() => {
    /* Deliberately one-shot and untracked: the $effect below owns every
     * later prop change (a bare read here warns, and rightly). A list
     * refetched on an earlier visit is newer than the boot list. */
    if (remembered !== null) {
      listing = remembered;
      refetched = true;
    } else if (models !== null) applyModels(models);
  });
  $effect(() => {
    const boot = models;
    if (boot === null) return;
    untrack(() => {
      if (!refetched) applyModels(boot);
    });
  });

  async function refetchModels(): Promise<void> {
    let fresh: ModelOption[];
    try {
      fresh = await api.models();
    } catch {
      return; // the current list stands; the next visibility change retries
    }
    refetched = true;
    applyModels(fresh);
    remembered = listing;
  }

  function onVisibility(): void {
    if (document.visibilityState === "visible") void refetchModels();
  }

  /* M3 system prompt picker. The preview textarea shows the text the
   * conversation will pin (resolvePrompt: whitespace-only custom text pins
   * None). `origin` is the library row the text mirrors (a preset or own
   * custom); editing that text forks it into a one-off custom — this file
   * has no path that edits a library row — with `forkedFrom` keeping the
   * "edited" mark and the default name. The preview renders once a prompt
   * is chosen: under None it read as a prompt in play. */
  let prompts = $state<PromptList>({ presets: [], mine: [] });
  let promptsLoaded = $state(false);
  let choice = $state<Choice>("");
  let origin = $state<Prompt | null>(null);
  let forkedFrom = $state<Prompt | null>(null);
  let promptText = $state("");
  /* The custom draft survives peeking at a library entry and coming back. */
  let customText = "";
  let customName = $state("");
  let saveToMine = $state(false);

  onMount(() => {
    void restore();
    void loadPrompts();
    void refetchModels();
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  });

  /* Seed draft, last-used model and toggle defaults from uid-scoped
   * storage. The composer stays hidden until models load — about when the
   * uid lands — so the late seed is rarely visible. */
  async function restore() {
    const [storedDraft, storedTitle, storedModel, userModel, storedToggles] = await Promise.all([
      readScopedItem(draftKey),
      readScopedItem(titleKey),
      readScopedItem(modelKey),
      modelKey === LAST_MODEL_KEY ? Promise.resolve(null) : readScopedItem(LAST_MODEL_KEY),
      loadStoredToggles(),
    ]);
    const heldDraft = readUnsent(draftKey) ?? storedDraft;
    const heldTitle = readUnsent(titleKey) ?? storedTitle;
    if (heldDraft !== null && draft === "") draft = heldDraft;
    if (heldTitle !== null && title === "") title = heldTitle;
    lastModel = storedModel;
    fallbackModel = userModel;
    toggles = storedToggles;
    storageLoaded = true;
    void writeScopedItem(LEGACY_LAST_PROMPT_KEY, null);
  }

  /* The library is optional to the picker: a failed list still offers None
   * and Write custom. */
  async function loadPrompts() {
    try {
      prompts = await api.prompts.list();
    } catch {
      /* None + custom only */
    }
    promptsLoaded = true;
  }

  /* Unsent text of an encrypted project, or of one not yet known to be
   * plain, never reaches the browser's storage. */
  function keep(key: string, value: string | null): void {
    if (projectId === null || encrypted === false) {
      holdUnsent(key, projectId ?? "", null);
      void writeScopedItem(key, value);
    } else {
      holdUnsent(key, projectId, value);
    }
  }

  $effect(() => {
    const value = draft;
    void encrypted;
    if (!storageLoaded) return;
    const timer = setTimeout(() => keep(draftKey, value === "" ? null : value), 300);
    return () => clearTimeout(timer);
  });

  $effect(() => {
    const value = title;
    void encrypted;
    if (!storageLoaded) return;
    const timer = setTimeout(() => keep(titleKey, value.trim() === "" ? null : value), 300);
    return () => clearTimeout(timer);
  });

  function keyOf(option: ModelOption): string {
    /* Endpoint_id is uuid hex, so "::" cannot appear in it. */
    return `${option.endpoint_id}::${option.model}`;
  }

  /* The picker lists enabled AND live models only — a down
   * model greyed in the list was a choice that could not be made. An open
   * conversation on a down model still renders (ChatView's banner); hiding
   * applies to the picker alone. Since M4 "live" is the per-model memory
   * above, so an inconclusive refetch changes nothing here. */
  const liveModels = $derived.by((): ModelOption[] => {
    const current = listing;
    if (current === null) return [];
    return current.options.filter((option) => current.shown[keyOf(option)] === true);
  });

  /* Preselect last-used (uid-scoped storage) when it is still live, else the
   * first live model. Runs once models AND the stored choice arrive; never
   * overrides a user's choice while that choice is still offered — a refetch
   * that hid the chosen model falls back like a fresh open. */
  $effect(() => {
    if (listing === null || !storageLoaded) return;
    if (selected !== "" && liveModels.some((option) => keyOf(option) === selected)) return;
    const candidate =
      liveModels.find((option) => keyOf(option) === lastModel) ??
      liveModels.find((option) => keyOf(option) === fallbackModel) ??
      liveModels[0];
    if (candidate) selected = keyOf(candidate);
  });

  function rowFor(value: string): Prompt | null {
    if (value.startsWith("preset:")) {
      const id = value.slice("preset:".length);
      return prompts.presets.find((row) => row.id === id) ?? null;
    }
    if (value.startsWith("mine:")) {
      const id = value.slice("mine:".length);
      return prompts.mine.find((row) => row.id === id) ?? null;
    }
    return null;
  }

  function selectChoice(value: string): void {
    forkedFrom = null;
    if (value === "custom") {
      choice = "custom";
      origin = null;
      promptText = customText;
      return;
    }
    const row = rowFor(value);
    if (row === null) {
      choice = "";
      origin = null;
      promptText = "";
      return;
    }
    choice = value as Choice;
    origin = row;
    promptText = row.body;
  }

  /* Typing in the preview: under a library row, the first divergence forks
   * it into a custom (re-selecting the row restores its text). The preview
   * is not rendered under None, so there is no typing there to handle. */
  function onPromptInput(text: string): void {
    promptText = text;
    if (origin !== null) {
      if (text === origin.body) return;
      forkedFrom = origin;
      origin = null;
      choice = "custom";
    }
    if (choice === "custom") customText = text;
  }

  const defaultCustomName = $derived(
    (forkedFrom === null ? "Custom" : `${forkedFrom.name} (edited)`).slice(0, PROMPT_NAME_MAX),
  );

  /* The snapshot this send pins (null = no system prompt), or what blocks
   * it. A custom that is only whitespace is None — unless it was to be
   * saved, which needs text and a name. */
  function resolvePrompt(): { snapshot: SystemPromptSnapshot | null } | { error: string } {
    if (choice === "") return { snapshot: null };
    if (origin !== null) return { snapshot: { name: origin.name, body: origin.body } };
    const body = promptText;
    if (body.trim() === "") {
      return saveToMine ? { error: "Write the prompt before saving it." } : { snapshot: null };
    }
    if (body.length > PROMPT_BODY_MAX) {
      return {
        error: `The system prompt is too long (${body.length.toLocaleString()} of ${PROMPT_BODY_MAX.toLocaleString()} characters).`,
      };
    }
    const typed = customName.trim();
    if (saveToMine && typed === "") return { error: "Name the prompt to save it to My prompts." };
    const name = typed === "" ? defaultCustomName : typed;
    if (name.length > PROMPT_NAME_MAX) {
      return { error: `The prompt name is too long (max ${PROMPT_NAME_MAX} characters).` };
    }
    return { snapshot: { name, body } };
  }

  const selectedModel = $derived(
    liveModels.find((option) => keyOf(option) === selected) ?? null,
  );
  /* M15: with models from two or more endpoints, one group per endpoint in
   * the order the list gives; only shown models count, so an endpoint whose
   * models are all hidden has no group. */
  const endpointGroups = $derived(groupByEndpoint(liveModels));
  const multiEndpoint = $derived(endpointGroups.length > 1);
  const uploadTarget = $derived<UploadTarget | null>(
    selectedModel === null
      ? null
      : { endpoint_id: selectedModel.endpoint_id, model: selectedModel.model },
  );
  const vision = $derived(selectedModel?.vision ?? false);
  const pictureTokens = $derived(selectedModel?.picture_tokens ?? PICTURE_TOKENS_FLOOR);
  /* On a project's page files are saved into the project and attached for
   * the picked model. */
  const projectAttach = $derived<ProjectAttach | null>(
    projectId !== null && uploadTarget !== null ? { projectId, target: uploadTarget } : null,
  );
  /* The picked option's reasoning config drives the composer's control. */
  const reasoning = $derived(selectedModel?.reasoning ?? null);
  /* On a project's page, a first message may mention the project's chats:
   * whether the new chat can message them follows the picked model. */
  const mentions = $derived<MentionContext | null>(
    projectId === null
      ? null
      : {
          chats,
          failed: chatsFailed,
          self: null,
          messaging: messagingOfModel(selectedModel),
          refresh: onrefreshchats,
        },
  );
  /* On a project's page: whether the picked model reads the project's
   * files itself, changes them too (its server reports reply length), and
   * sees their pictures — offered only with vision too (nothing when the
   * list doesn't say). */
  const toolsHint = $derived.by((): string | null => {
    if (projectId === null || typeof selectedModel?.tools !== "boolean") return null;
    if (!selectedModel.tools) return "Can't read files on its own; attach them with the paperclip.";
    const pictures = selectedModel.tool_pictures === true && selectedModel.vision === true;
    if (selectedModel.tool_writes === true) {
      return pictures
        ? "Reads and changes this project's files, and sees pictures."
        : "Reads and changes this project's files on its own.";
    }
    return pictures ? "Reads this project's files and sees pictures." : "Reads this project's files on its own.";
  });

  /* Re-seed the level from the picked option's default on every picker
   * change (the preselect included). Keyed on the pick and the config's
   * content, not the option object's identity, so a models refresh that
   * changes nothing keeps a level the user chose. */
  const reasoningSeedKey = $derived(
    selectedModel === null ? "" : `${keyOf(selectedModel)}\n${JSON.stringify(reasoning)}`,
  );
  $effect(() => {
    void reasoningSeedKey;
    untrack(() => {
      reasoningLevel = reasoning?.default ?? null;
    });
  });

  /* Switching to a model without vision drops the images already uploaded
   * (the server would 422 them at send); text files ride along to any
   * model. Tracks only the vision flag — attachments are read untracked so
   * an upload landing does not re-run this. A project file only leaves the
   * message: it stays in the project. */
  $effect(() => {
    const canSee = vision;
    untrack(() => {
      const { kept, dropped } = partitionForModel(attachments, canSee);
      if (dropped.length === 0) return;
      attachments = kept;
      const one = dropped.length === 1;
      const stays = !dropped.every(isProjectAttachment)
        ? ""
        : one
          ? " It stays in the project's files."
          : " They stay in the project's files.";
      notice = one
        ? `Removed ${baseName(dropped[0].filename)} — this model can't see images.${stays}`
        : `Removed ${dropped.length} images — this model can't see images.${stays}`;
    });
  });


  function adminLink(event: MouseEvent) {
    if (navigate === undefined || !plainLeftClick(event)) return;
    event.preventDefault();
    navigate(build({ kind: "admin" }));
  }

  /* "Save to my prompts" is its own request, made BEFORE the conversation:
   * a refused save (422, network) leaves nothing created, so the user fixes
   * the prompt and sends again rather than ending up with a conversation
   * that pinned a prompt the library never got. The reverse failure — the
   * prompt saved, the conversation refused (a model disabled meanwhile, a
   * network blip) — moves the picker onto the saved row at once, so the
   * retry pins that row instead of POSTing a second copy. */
  async function send() {
    if (!selectedModel || busy || (draft.trim() === "" && attachments.length === 0)) return;
    const resolved = resolvePrompt();
    if ("error" in resolved) {
      error = resolved.error;
      return;
    }
    const snapshot = resolved.snapshot;
    const content = draft;
    const attachmentIds = attachments.map((attachment) => attachment.id);
    /* Resolved against the picked row, so a `none` row's single level rides
     * too and the first send never carries a level the row lacks. */
    const level = resolveLevel(selectedModel.reasoning, reasoningLevel);
    busy = true;
    error = null;
    notice = null;
    /* Saved now, not after the debounce: a refusal (a lock) may route away first. */
    keep(draftKey, content === "" ? null : content);
    keep(titleKey, title.trim() === "" ? null : title);
    try {
      if (snapshot !== null && choice === "custom" && saveToMine) {
        let created: Prompt;
        try {
          created = await api.prompts.create(snapshot.name, snapshot.body);
        } catch (cause) {
          throw new Error(describeApiError(cause, "Could not save the prompt"));
        }
        prompts = { ...prompts, mine: sortByName([...prompts.mine, created]) };
        origin = created;
        forkedFrom = null;
        choice = `mine:${created.id}`;
        saveToMine = false;
      }
      let conversation: Conversation;
      try {
        conversation = await api.conversations.create(
          selectedModel.endpoint_id,
          selectedModel.model,
          snapshot,
          title.trim() === "" ? null : title.trim(),
          projectId,
          content.trim(),
        );
      } catch (cause) {
        throw new Error(describeApiError(cause, "Could not start the conversation"));
      }
      void writeScopedItem(modelKey, keyOf(selectedModel));
      keep(draftKey, null);
      keep(titleKey, null);
      title = ""; // a debounced write still pending would put it back
      oncreated(conversation, content, attachmentIds, level);
    } catch (cause) {
      error = cause instanceof Error ? cause.message : String(cause);
      busy = false;
    }
  }
</script>

<div class="newchat">
  <div class="body">
    {#if listing === null && modelsFailed}
      <p class="error" role="alert">
        Could not load the models.
        <button type="button" class="secondary" onclick={onretrymodels}>Try again</button>
      </p>
    {:else if listing === null}
      <p class="hint">Loading models…</p>
    {:else if listing.options.length === 0}
      <p class="hint">
        {#if isAdmin}
          No endpoints yet — <a href={build({ kind: "admin" })} onclick={adminLink}
            >open the admin panel</a
          > to add one.
        {:else}
          No models available yet — ask your admin.
        {/if}
      </p>
    {:else}
      <div class="picker">
        <label for="model-select">Model</label>
        <select
          id="model-select"
          bind:value={selected}
          aria-describedby={toolsHint === null ? undefined : "model-tools-hint"}
        >
          {#if multiEndpoint}
            {#each endpointGroups as group (group.id)}
              <optgroup label={group.name}>
                {#each group.options as option (keyOf(option))}
                  <option value={keyOf(option)}>{option.display_name}</option>
                {/each}
              </optgroup>
            {/each}
          {:else}
            {#each liveModels as option (keyOf(option))}
              <option value={keyOf(option)}>{option.display_name}</option>
            {/each}
          {/if}
        </select>
        {#if liveModels.length === 0}
          <p class="hint">All models are currently unavailable.</p>
        {/if}
        {#if toolsHint !== null}
          <p class="hint tools-hint" id="model-tools-hint">{toolsHint}</p>
        {/if}

        <label for="prompt-select">System prompt</label>
        <!-- value + onchange rather than bind: selectChoice needs to run with
             the new value in one step (it also resets the preview). -->
        <select
          id="prompt-select"
          value={choice}
          onchange={(event) => selectChoice(event.currentTarget.value)}
        >
          <option value="">None</option>
          {#if prompts.presets.length > 0}
            <optgroup label="Presets">
              {#each prompts.presets as preset (preset.id)}
                <option value={`preset:${preset.id}`}>{preset.name}</option>
              {/each}
            </optgroup>
          {/if}
          {#if prompts.mine.length > 0}
            <optgroup label="My prompts">
              {#each prompts.mine as own (own.id)}
                <option value={`mine:${own.id}`}>{own.name}</option>
              {/each}
            </optgroup>
          {/if}
          <option value="custom">Write custom…</option>
        </select>
        <!-- M3.5: the preview block exists once a prompt is chosen; under
             None an empty "Prompt text" box implied one was in play. -->
        {#if choice !== ""}
          <div class="preview-head">
            <label for="prompt-text">Prompt text</label>
            {#if forkedFrom !== null}
              <span class="badge">edited — from {forkedFrom.name}</span>
            {:else if choice === "custom"}
              <span class="badge">custom</span>
            {/if}
          </div>
          <!-- The exact text the conversation pins. Editable: touching a
               library entry's text forks it into a one-off custom here and
               leaves the library entry alone. -->
          <textarea
            id="prompt-text"
            class="preview"
            rows="5"
            value={promptText}
            oninput={(event) => onPromptInput(event.currentTarget.value)}
          ></textarea>
          {#if choice === "custom"}
            <div class="save-row">
              <label class="save">
                <input type="checkbox" bind:checked={saveToMine} />
                Save to my prompts
              </label>
              <input
                class="name"
                type="text"
                aria-label="Prompt name"
                placeholder={defaultCustomName}
                maxlength={PROMPT_NAME_MAX}
                bind:value={customName}
              />
            </div>
            {#if encrypted && saveToMine}
              <p class="hint save-warning">
                My prompts aren't encrypted: the prompt is saved there readable, outside this
                project.
              </p>
            {/if}
          {/if}
        {/if}

        <label for="title-input">Title</label>
        <input
          id="title-input"
          class="title-field"
          type="text"
          placeholder="Optional — defaults to your first message"
          maxlength={TITLE_MAX}
          bind:value={title}
        />
      </div>
    {/if}
  </div>
  <!-- There while the list is on its way: the message can be written, and
       sent once a model is chosen. -->
  {#if listing === null || listing.options.length > 0}
    <div class="bottom">
      {#if error}
        <div class="notice" role="alert">
          <span>{error}</span>
          <button class="dismiss" aria-label="Dismiss" onclick={() => (error = null)}>×</button>
        </div>
      {/if}
      {#if notice}
        <div class="notice info" role="status">
          <span>{notice}</span>
          <button class="dismiss" aria-label="Dismiss" onclick={() => (notice = null)}>×</button>
        </div>
      {/if}
      <!-- toggles bound so the uid-scoped defaults (restored async) show;
           unbound, Composer would freeze its own synchronous seed. -->
      <Composer
        bind:value={draft}
        bind:toggles
        bind:attachments
        {reasoning}
        bind:reasoningLevel
        {uploadTarget}
        project={projectAttach}
        {vision}
        {pictureTokens}
        {mentions}
        disabled={listing !== null && selectedModel === null}
        waiting={selectedModel === null}
        {busy}
        placeholder="Send a message to start"
        onsend={send}
      />
    </div>
  {/if}
</div>

<style>
  .newchat {
    flex: 1;
    display: flex;
    flex-direction: column;
    min-height: 0;
  }

  /* Children centre via auto margins rather than align/justify-center: a
   * centred flex item taller than the pane gets its top clipped, auto
   * margins collapse to zero and let it scroll instead. */
  .body {
    flex: 1;
    display: flex;
    flex-direction: column;
    padding: 1rem;
    overflow-y: auto;
  }

  .picker {
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    width: min(40rem, 100%);
    margin: auto;
  }

  .picker > label,
  .preview-head label {
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--fg-dim);
  }

  .picker > label:not(:first-child),
  .preview-head {
    margin-top: 0.6rem;
  }

  .preview-head {
    display: flex;
    align-items: baseline;
    gap: 0.6rem;
  }

  .badge {
    font-size: 0.7rem;
    color: var(--accent-text);
    background: var(--accent-tint);
    border: 1px solid var(--border);
    border-radius: 999px;
    padding: 0.05rem 0.5rem;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    min-width: 0;
  }

  select,
  .preview,
  .name,
  .title-field {
    background: var(--bg-elev);
    color: var(--fg);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.5rem 0.6rem;
    font: inherit;
  }

  select:focus,
  .preview:focus,
  .name:focus,
  .title-field:focus {
    outline: none;
    border-color: var(--accent);
  }

  .preview {
    resize: vertical;
    min-height: 5.5rem;
    max-height: 40vh;
    line-height: 1.4;
    font-size: 0.9rem;
  }

  .save-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem 1rem;
  }

  .save {
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
    font-size: 0.85rem;
    color: var(--fg-dim);
    cursor: pointer;
    user-select: none;
  }

  .save input {
    accent-color: var(--accent);
    margin: 0;
  }

  .name {
    flex: 1;
    min-width: 10rem;
    padding: 0.35rem 0.6rem;
    font-size: 0.9rem;
  }

  .hint {
    margin: auto;
    color: var(--fg-dim);
    text-align: center;
    max-width: 28rem;
  }

  .hint a {
    color: var(--accent-text);
  }

  .picker .hint {
    margin: 0;
  }

  .picker .tools-hint {
    max-width: none;
    text-align: left;
    font-size: 0.85rem;
  }

  .bottom {
    max-width: 45rem;
    width: 100%;
    margin: 0 auto;
    padding: 0 1rem 1rem;
    box-sizing: border-box;
  }

  .notice {
    display: flex;
    align-items: baseline;
    gap: 0.5rem;
    background: var(--danger-tint);
    color: var(--danger);
    border: 1px solid var(--danger);
    border-radius: 8px;
    padding: 0.5rem 0.75rem;
    margin-bottom: 0.6rem;
    font-size: 0.9rem;
  }

  .notice.info {
    background: var(--accent-tint);
    color: var(--fg);
    border-color: var(--border);
  }

  .notice span {
    flex: 1;
  }

  .dismiss {
    background: none;
    border: 0;
    color: inherit;
    font: inherit;
    font-size: 1rem;
    cursor: pointer;
    padding: 0 0.2rem;
  }

  @media (max-width: 760px) {
    .body {
      padding: 0.75rem;
    }

    .bottom {
      padding: 0 0.75rem 0.75rem;
    }
  }
</style>
