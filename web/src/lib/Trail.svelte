<script lang="ts">
  /* The header's breadcrumb: the current page's ancestors, each a link. The
   * page itself is the header's h1, which follows this nav. On a phone only
   * the nearest ancestor shows; the drawer has the rest. */
  import { build, plainLeftClick, type Route } from "./router";
  import { DRAWER_QUERY } from "./sidebarState";

  let {
    crumbs,
    onnavigate,
  }: {
    crumbs: { label: string; route: Route }[];
    onnavigate: (route: Route) => void;
  } = $props();

  let nav = $state<HTMLElement | null>(null);
  /* The width of the steps shown, unshrunk: the stub the trail shrinks to is
   * never wider than the trail itself, which it would otherwise pad. */
  let natural = $state<number | null>(null);

  function measure(): void {
    if (nav === null) return;
    let width = 0;
    for (const li of nav.querySelectorAll("li")) {
      if (getComputedStyle(li).display === "none") continue;
      /* scrollWidth is whole pixels, rounded either way: a pixel more each
       * never cuts a letter off. */
      for (const child of li.children) width += child.scrollWidth + 1;
    }
    natural = width;
  }

  $effect(() => {
    void crumbs;
    measure();
  });

  $effect(() => {
    const element = nav;
    if (element === null) return;
    const query = window.matchMedia(DRAWER_QUERY);
    query.addEventListener("change", measure);
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    observer?.observe(element);
    /* A face or size change leaves a nav held at its stub the same size,
     * so the observer would not see it; nor would it see a face's file
     * arriving later. */
    const faces = new MutationObserver(measure);
    faces.observe(document.documentElement, { attributes: true, attributeFilter: ["data-font", "data-size"] });
    document.fonts?.addEventListener("loadingdone", measure);
    void document.fonts?.ready.then(measure);
    return () => {
      query.removeEventListener("change", measure);
      observer?.disconnect();
      faces.disconnect();
      document.fonts?.removeEventListener("loadingdone", measure);
    };
  });

  /* The phone rule hid the far step holding focus (the browser blurs it
   * before any resize event): the nearest takes focus. */
  function onFocusOut(event: FocusEvent): void {
    const step = (event.target as HTMLElement).closest("li");
    if (event.relatedTarget !== null || step === null || step.matches(":last-child")) return;
    if (getComputedStyle(step).display !== "none") return;
    nav?.querySelector<HTMLElement>("li:last-child a")?.focus();
  }

  function follow(event: MouseEvent, route: Route): void {
    if (!plainLeftClick(event)) return;
    event.preventDefault();
    onnavigate(route);
  }
</script>

<nav
  class="trail"
  aria-label="Breadcrumb"
  bind:this={nav}
  onfocusout={onFocusOut}
  style:--trail-natural={natural === null ? undefined : `${natural}px`}
>
  <ol>
    {#each crumbs as crumb, index (index)}
      <li>
        <a
          class="trail-link"
          href={build(crumb.route)}
          title={crumb.label}
          onclick={(event) => follow(event, crumb.route)}>{crumb.label}</a
        >
        <span class="trail-sep" aria-hidden="true">›</span>
      </li>
    {/each}
  </ol>
</nav>

<style>
  /* The ancestors give up their width before the title does, down to a
   * stub that keeps the way back up; the far ones shrink first, to an
   * ellipsis rather than a sliver. The weight is that large because any
   * share at all, even a fraction of a pixel, would cut the title short. */
  .trail {
    flex: 0 100000 auto;
    min-width: min(7rem, 25%, var(--trail-natural, 0px));
    overflow: hidden;
  }

  ol {
    display: flex;
    align-items: center;
    margin: 0;
    padding: 0;
    list-style: none;
  }

  li {
    display: flex;
    align-items: center;
    min-width: 0;
    overflow: hidden;
  }

  li:not(:last-child) {
    flex-shrink: 100;
    min-width: 2.5rem;
  }

  .trail-link {
    min-width: 0;
    max-width: 12rem;
    padding: 0.1rem 0.4rem;
    border-radius: 6px;
    color: var(--accent-text);
    font-size: 0.85rem;
    text-decoration: none;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .trail-link:hover {
    background: var(--bg-hover);
  }

  /* The nav clips an outer ring. */
  .trail-link:focus-visible {
    outline-offset: -2px;
  }

  .trail-sep {
    flex-shrink: 0;
    color: var(--fg-dim);
  }

  /* DRAWER_QUERY (sidebarState.ts); Trail.test.ts holds them together. */
  @media (max-width: 760px) {
    li:not(:last-child) {
      display: none;
    }
  }
</style>
