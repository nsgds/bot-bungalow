<!-- Inline SVG icons. An emoji glyph renders per platform (the composer's
     paperclip was the one case); these are stroked paths in currentColor, 1em
     square, so an icon takes the control's font size and colour. aria-hidden
     because every consumer names its control itself (aria-label or adjacent
     text); data-icon is for tests. -->
<script module lang="ts">
  export type IconName =
    | "paperclip"
    | "file"
    | "close"
    | "download"
    | "chat"
    | "folder"
    | "upload"
    | "new-folder"
    | "trash"
    | "history"
    | "pencil"
    | "move"
    | "mail";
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
  {:else if name === "chat"}
    <path d="M2.75 3.25h10.5v7.5H7l-3 2.5v-2.5H2.75Z" />
  {:else if name === "folder"}
    <path d="M1.75 4.25v8.5h12.5v-7H8L6.5 4.25Z" />
  {:else if name === "upload"}
    <path d="M8 10.5v-8M4.75 5.75 8 2.5l3.25 3.25M3 13.5h10" />
  {:else if name === "new-folder"}
    <path d="M1.75 4.25v8.5h12.5v-7H8L6.5 4.25Z" />
    <path d="M8 7.25v3.5M6.25 9h3.5" />
  {:else if name === "trash"}
    <path d="M2.75 4.25h10.5M6.25 4.25V2.75h3.5v1.5M4 4.25l.75 9.5h6.5l.75-9.5" />
  {:else if name === "history"}
    <path d="M2.5 8a5.5 5.5 0 1 0 1.6-3.9M2.25 2.5v2.75H5" />
    <path d="M8 5v3.25l2 1.25" />
  {:else if name === "pencil"}
    <path d="M10.5 2.75 13.25 5.5 5.5 13.25H2.75V10.5Z" />
    <path d="M9 4.25 11.75 7" />
  {:else if name === "move"}
    <path d="M1.75 4.25v8.5h12.5v-7H8L6.5 4.25Z" />
    <path d="M5 9.25h5.5M8.75 7.5l1.75 1.75L8.75 11" />
  {:else if name === "mail"}
    <path d="M1.75 3.75h12.5v8.5H1.75Z" />
    <path d="m2 4 6 4.75L14 4" />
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
