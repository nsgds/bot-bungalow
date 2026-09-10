<!-- Inline SVG icons. An emoji glyph renders per platform (the composer's
     paperclip was the one case); these are stroked paths in currentColor, 1em
     square, so an icon takes the control's font size and colour. aria-hidden
     because every consumer names its control itself (aria-label or adjacent
     text); data-icon is for tests. -->
<script module lang="ts">
  export type IconName = "paperclip" | "file" | "close" | "download";
</script>

<script lang="ts">
  let { name }: { name: IconName } = $props();
</script>

<svg
  class="icon"
  viewBox="0 0 16 16"
  fill="none"
  stroke="currentColor"
  stroke-width="1.5"
  stroke-linecap="round"
  stroke-linejoin="round"
  aria-hidden="true"
  data-icon={name}
>
  {#if name === "paperclip"}
    <path
      d="M10.6 5.4 6.3 9.7a1.4 1.4 0 0 0 2 2l4.5-4.5a3 3 0 0 0-4.2-4.2L3.8 7.8a4.2 4.2 0 0 0 6 6l3.4-3.4"
    />
  {:else if name === "file"}
    <path d="M4 1.75h5.25L13 5.5v8.75H4Z" />
    <path d="M9.25 1.75V5.5H13" />
  {:else if name === "close"}
    <path d="M4 4l8 8M12 4l-8 8" />
  {:else}
    <path d="M8 2.5v8M4.75 7.25 8 10.5l3.25-3.25M3 13.5h10" />
  {/if}
</svg>

<style>
  .icon {
    width: 1em;
    height: 1em;
    display: inline-block;
    vertical-align: -0.125em;
    flex-shrink: 0;
  }
</style>
