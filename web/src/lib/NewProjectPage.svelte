<script lang="ts">
  /* New project ('/p/new'): a name, and — offered when allowed — encryption
   * with its password. Loaded as its own chunk. */
  import { onMount, tick } from "svelte";
  import PasswordInput from "./PasswordInput.svelte";
  import { build, plainLeftClick } from "./router";

  let {
    canCreate,
    mayEncrypt = false,
    oncreate,
    oncancel,
  }: {
    canCreate: boolean;
    mayEncrypt?: boolean;
    /* Resolves once the project exists (the shell opens it); a rejection's
     * message is shown under the form. With a password, encrypted. */
    oncreate: (name: string, password?: string) => Promise<void>;
    oncancel: () => void;
  } = $props();

  /* The server's project NAME_MAX_CHARS and password bounds. */
  const NAME_MAX = 80;
  const PASSWORD_MIN = 12;
  const PASSWORD_MAX = 1024;
  let name = $state("");
  let error = $state<string | null>(null);
  let creating = $state(false);
  let encrypt = $state(false);
  let password = $state("");
  let confirmPassword = $state("");
  let input = $state<HTMLInputElement | null>(null);
  const passwordProblem = $derived.by((): string | null => {
    if (!encrypt) return null;
    if (password.length < PASSWORD_MIN) return `The password needs at least ${PASSWORD_MIN} characters.`;
    if (confirmPassword !== password) return "The passwords don't match.";
    return null;
  });

  onMount(() => {
    void tick().then(() => input?.focus());
  });

  async function create(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    const trimmed = name.trim();
    if (trimmed === "" || creating || passwordProblem !== null) return;
    creating = true;
    error = null;
    try {
      await oncreate(trimmed, encrypt ? password : undefined);
    } catch (cause) {
      error = cause instanceof Error ? cause.message : "Could not create the project";
      if (encrypt) {
        password = "";
        confirmPassword = "";
      }
    } finally {
      creating = false;
    }
  }
</script>

<div class="new-project forms">
  <div class="inner">
    <h2>New project</h2>
    {#if !canCreate}
      <p class="hint">Creating projects isn't enabled for you.</p>
      <p>
        <a
          href={build({ kind: "projects" })}
          onclick={(event) => {
            if (!plainLeftClick(event)) return;
            event.preventDefault();
            oncancel();
          }}>Back to projects</a
        >
      </p>
    {:else}
      <p class="hint">A project keeps related chats together.</p>
      <form class="create" onsubmit={(event) => void create(event)}>
        <label class="field">
          Project name
          <input
            bind:this={input}
            bind:value={name}
            maxlength={NAME_MAX}
            disabled={creating}
            autocomplete="off"
            onkeydown={(event) => {
              if (event.key === "Escape") {
                event.preventDefault();
                oncancel();
              }
            }}
          />
        </label>
        {#if mayEncrypt}
          <label class="check"
            ><input type="checkbox" bind:checked={encrypt} disabled={creating} /> Encrypt this project</label
          >
          {#if encrypt}
            <p class="hint">
              The project's name is not encrypted and shows while the project is locked. Its chats and files are
              encrypted.
            </p>
            <div class="password-fields">
              <PasswordInput
                bind:value={password}
                label="Password"
                autocomplete="new-password"
                maxlength={PASSWORD_MAX}
                disabled={creating}
              />
              <PasswordInput
                bind:value={confirmPassword}
                label="Confirm password"
                autocomplete="new-password"
                maxlength={PASSWORD_MAX}
                disabled={creating}
              />
            </div>
            <p class="hint warning">
              If you forget this password, nobody can open this project — not even an admin. There's no way to
              export or decrypt it later.
            </p>
            {#if passwordProblem !== null && password !== ""}
              <p class="hint">{passwordProblem}</p>
            {/if}
          {/if}
        {/if}
        <div class="actions">
          <button
            type="submit"
            class="primary"
            disabled={creating || name.trim() === "" || (encrypt && passwordProblem !== null)}
            >{creating ? "Creating…" : "Create"}</button
          >
          <button type="button" class="secondary" disabled={creating} onclick={oncancel}>Cancel</button>
        </div>
      </form>
      {#if error !== null}
        <p class="error" role="alert">{error}</p>
      {/if}
    {/if}
  </div>
</div>

<style>
  .new-project {
    padding: 1.5rem 1rem 3rem;
  }

  .inner {
    max-width: 36rem;
    margin: 0 auto;
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
  }

  h2 {
    margin: 0;
    font-size: 1.15rem;
  }

  .hint,
  .error,
  p {
    margin: 0;
  }

  .create {
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
  }

  .password-fields {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
  }

  .actions {
    display: flex;
    gap: 0.5rem;
  }
</style>
