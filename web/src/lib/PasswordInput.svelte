<script lang="ts">
  /* A password field with a Show/Hide toggle. Shown, it is a text field, so
   * spell checking, capitalisation and correction stay off in both states
   * (an enhanced spell checker sends what it checks away). It hides again
   * when its form submits — before the form's own handler, which sends it —
   * and when it is emptied; a fresh mount starts hidden. */
  import Icon from "./Icon.svelte";

  let {
    value = $bindable(""),
    input = $bindable(null),
    label,
    placeholder = label,
    autocomplete,
    name = undefined,
    maxlength = undefined,
    disabled = false,
  }: {
    value?: string;
    input?: HTMLInputElement | null;
    label: string;
    placeholder?: string;
    autocomplete: "current-password" | "new-password" | "off";
    name?: string;
    maxlength?: number;
    disabled?: boolean;
  } = $props();

  let shown = $state(false);

  function hide(): void {
    shown = false;
    if (input !== null) input.type = "password";
  }

  $effect(() => {
    if (value === "") hide();
  });

  $effect(() => {
    const onSubmit = (event: Event) => {
      if (input !== null && event.target instanceof HTMLFormElement && event.target.contains(input)) hide();
    };
    document.addEventListener("submit", onSubmit, true);
    return () => document.removeEventListener("submit", onSubmit, true);
  });

  function toggle(): void {
    if (input === null) return;
    const start = input.selectionStart;
    const end = input.selectionEnd;
    shown = !shown;
    input.type = shown ? "text" : "password";
    input.focus();
    if (start !== null && end !== null) input.setSelectionRange(start, end);
  }
</script>

<span class="password-input">
  <input
    bind:this={input}
    bind:value
    type="password"
    aria-label={label}
    {placeholder}
    {autocomplete}
    {name}
    {maxlength}
    {disabled}
    spellcheck="false"
    autocapitalize="off"
    autocorrect="off"
  />
  <button
    type="button"
    class="toggle"
    aria-label={shown ? `Hide ${label.toLowerCase()}` : `Show ${label.toLowerCase()}`}
    aria-pressed={shown}
    {disabled}
    onmousedown={(event) => event.preventDefault()}
    onclick={toggle}><Icon name={shown ? "eye-off" : "eye"} /></button
  >
</span>

<style>
  .password-input {
    position: relative;
    display: flex;
    flex: 1 1 auto;
    min-width: 12rem;
  }

  .password-input input {
    flex: 1;
    width: 100%;
    padding-right: 2.6rem;
  }

  .toggle {
    position: absolute;
    top: 50%;
    right: 0.2rem;
    transform: translateY(-50%);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 2.2rem;
    height: 2.2rem;
    padding: 0;
    border: none;
    border-radius: 6px;
    background: transparent;
    color: var(--fg-dim);
    cursor: pointer;
  }

  .toggle:hover:not(:disabled) {
    color: var(--fg);
  }

  @media (pointer: coarse) {
    .toggle {
      width: 2.75rem;
      height: 2.75rem;
    }

    .password-input input {
      padding-right: 3rem;
    }
  }
</style>
