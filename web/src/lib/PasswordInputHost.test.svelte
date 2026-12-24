<script lang="ts">
  import PasswordInput from "./PasswordInput.svelte";

  let {
    onsubmit,
    value = $bindable(""),
  }: { onsubmit: (typeAtSubmit: string) => void; value?: string } = $props();
  let input = $state<HTMLInputElement | null>(null);
</script>

<form
  onsubmit={(event) => {
    event.preventDefault();
    onsubmit(input?.type ?? "");
  }}
>
  <PasswordInput bind:value bind:input label="Password" autocomplete="new-password" />
  <button type="submit">Go</button>
</form>
