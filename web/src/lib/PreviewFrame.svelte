<script lang="ts">
  /* A project web page or drawing shown as it would look, never run: a
   * page in an <iframe> sandboxed with no tokens at all (never scripts,
   * never the app's origin), a drawing as an <img> (image mode runs and
   * fetches nothing). The route's own headers keep either from loading
   * anything, even opened on its own. Both sit on a light surface: the app
   * may be dark, and a page with no background would otherwise take the
   * browser's guess. A drawing that fails to load (a browser that sends no
   * fetch metadata is refused) says so; a refused page says so inside its
   * frame. One line says what the preview leaves out, and a second when the
   * source relies on it. */
  import { leavesOut, type PreviewKind } from "./preview";

  let {
    kind,
    url,
    name,
    source = null,
  }: {
    kind: PreviewKind;
    url: string;
    name: string;
    /* The file's text, when loaded: checked for scripts and linked styles. */
    source?: string | null;
  } = $props();

  let failed = $state(false);
  const plainer = $derived(kind === "html" && source !== null && leavesOut(source));
</script>

{#if kind === "html"}
  <iframe class="preview-frame" sandbox="" src={url} title="Preview of {name}" referrerpolicy="no-referrer"></iframe>
{:else if failed}
  <p class="state error" role="alert">Preview needs an https:// address and a current browser. Use Source.</p>
{:else}
  <div class="preview-drawing">
    <img src={url} alt={name} referrerpolicy="no-referrer" onerror={() => (failed = true)} />
  </div>
{/if}
<p class="hint preview-hint">Preview: the file alone — no scripts, and nothing from other files or the web.</p>
{#if plainer}
  <p class="hint preview-note">
    This page uses scripts or web styles, which the preview leaves out, so it may look plainer here than in a
    browser.
  </p>
{/if}

<style>
  /* Fixed height: the frame's opaque origin hides its content's height. */
  .preview-frame {
    display: block;
    width: 100%;
    height: min(70vh, 40rem);
    border: 1px solid var(--border);
    border-radius: 0.5rem;
    color-scheme: light;
    background: Canvas;
  }

  .preview-drawing {
    align-self: flex-start;
    max-width: 100%;
    padding: 0.5rem;
    border: 1px solid var(--border);
    border-radius: 0.5rem;
    color-scheme: light;
    background: Canvas;
  }

  .preview-drawing img {
    display: block;
    max-width: 100%;
    height: auto;
  }

  .hint {
    margin: 0;
    font-size: 0.8rem;
    color: var(--fg-dim);
  }

  .state {
    margin: 0;
    font-size: 0.9rem;
  }

  .state.error {
    color: var(--danger);
  }
</style>
