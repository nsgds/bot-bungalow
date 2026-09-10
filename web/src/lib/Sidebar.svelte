<script lang="ts">
  import type { Conversation } from "./api";
  import { build, plainLeftClick } from "./router";
  import { DRAWER_QUERY } from "./sidebarState";
  import { parseTimestamp } from "./time";
  import logo from "../../public/favicon.svg?raw";

  /* The mark is INLINED so its var() fills follow the colour scheme —
   * custom properties do not reach an <img>-loaded SVG (the tab icon still
   * paints the file's fallbacks). Same file, so the two cannot drift. The
   * file's <title> is dropped: inline it would be a hover tooltip, and the
   * adjacent text names the app; the comment is dropped as bundle weight. */
  const mark = logo
    .replace(/<title>[\s\S]*?<\/title>/, "")
    .replace(/<!--[\s\S]*?-->/g, "");

  let {
    conversations,
    activeId,
    username,
    open,
    collapsed = false,
    onselect,
    onnew,
    onsettings,
    ondelete,
  }: {
    conversations: Conversation[];
    /* From the route: the open conversation's id, null on any other page. */
    activeId: string | null;
    username: string;
    open: boolean;
    /* The desktop collapse — an icon rail (brand mark, New, Settings)
     * with the list and the labels removed. A SEPARATE flag from `open`:
     * on desktop `open === false` already means "the static sidebar", and
     * below the drawer breakpoint this flag is ignored (see `rail`). */
    collapsed?: boolean;
    onselect: (id: string) => void;
    onnew: () => void;
    onsettings: () => void;
    ondelete: (id: string) => void;
  } = $props();

  /* Rows, brand and gear are real links (deep-linkable, middle-click
   * and modified clicks open a new tab through the server's SPA fallback);
   * a plain left click routes in-app without a reload. */
  function link(event: MouseEvent, go: () => void): void {
    if (!plainLeftClick(event)) return;
    event.preventDefault();
    go();
  }

  /* Below the breakpoint the closed drawer is hidden by a
   * transform, which leaves its controls (Delete among them) tab- and
   * AT-reachable while invisible — so it gets inert + aria-hidden while
   * off-canvas. Off-canvas means drawer layout AND closed: on desktop the
   * same element is the static sidebar and must stay interactive even though
   * `open` is false there. Keep the query in sync with the CSS breakpoint
   * below. */
  let drawerLayout = $state(false);

  $effect(() => {
    const query = window.matchMedia(DRAWER_QUERY);
    drawerLayout = query.matches;
    const onChange = (event: MediaQueryListEvent) => (drawerLayout = event.matches);
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  });

  const offCanvas = $derived(drawerLayout && !open);
  /* The rail: desktop AND collapsed. The list and the labels leave with the
   * `hidden` attribute (display: none — out of the tab order and the
   * accessibility tree by construction), never a transform: the M1.9 D7
   * defect was a transform-hidden drawer whose Delete buttons stayed
   * reachable, and its residual fixes below are keyed to `open`, which the
   * rail does not touch. The rail's own controls stay interactive. */
  const rail = $derived(!drawerLayout && collapsed);

  type Group = { label: string; items: Conversation[] };

  const groups = $derived.by((): Group[] => {
    const now = new Date();
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1).getTime();
    const buckets: Group[] = [
      { label: "Today", items: [] },
      { label: "Yesterday", items: [] },
      { label: "Earlier", items: [] },
    ];
    for (const conversation of conversations) {
      const t = parseTimestamp(conversation.updated_at).getTime();
      const bucket = t >= today ? buckets[0] : t >= yesterday ? buckets[1] : buckets[2];
      bucket.items.push(conversation);
    }
    return buckets.filter((bucket) => bucket.items.length > 0);
  });
</script>

<aside
  class="sidebar"
  class:open
  class:rail
  inert={offCanvas}
  aria-hidden={offCanvas ? "true" : undefined}
>
  <a class="brand" href="/" aria-label={rail ? "Bot Bungalow — new chat" : undefined} onclick={(event) => link(event, onnew)}>
    <span class="mark" aria-hidden="true">{@html mark}</span>
    <span class="brand-name" hidden={rail}>Bot Bungalow</span>
  </a>
  <button class="new" aria-label="New conversation" title={rail ? "New conversation" : undefined} onclick={onnew}>
    <span aria-hidden="true">+</span><span class="new-label" hidden={rail}>&nbsp;New</span>
  </button>
  <nav class="list" hidden={rail}>
    {#each groups as group (group.label)}
      <h2>{group.label}</h2>
      {#each group.items as conversation (conversation.id)}
        <div class="row" class:active={conversation.id === activeId}>
          <a
            class="title"
            href={build({ kind: "chat", id: conversation.id })}
            title={conversation.title}
            aria-current={conversation.id === activeId ? "page" : undefined}
            onclick={(event) => link(event, () => onselect(conversation.id))}
          >
            {conversation.title}
          </a>
          <button
            class="delete"
            aria-label="Delete conversation"
            onclick={(event) => {
              event.stopPropagation();
              ondelete(conversation.id);
            }}
          >
            <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
              <path
                d="M6.5 2h3M3 4.5h10M4.7 4.5l.6 8.6a1 1 0 0 0 1 .9h3.4a1 1 0 0 0 1-.9l.6-8.6"
                fill="none"
                stroke="currentColor"
                stroke-width="1.3"
                stroke-linecap="round"
              />
            </svg>
          </button>
        </div>
      {/each}
    {/each}
    {#if conversations.length === 0}
      <p class="empty">No conversations yet</p>
    {/if}
  </nav>
  <footer>
    <span class="user" hidden={rail}>{username}</span>
    <a class="gear" href="/settings" aria-label="Settings" onclick={(event) => link(event, onsettings)}>
      <!-- Hole then body, both centred on (8, 8): the body's subpath starts
           at m4.35 (M3.5; the M3 5.6 sat it 1.25 units right of the hole). -->
      <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
        <path
          d="M8 5.2a2.8 2.8 0 1 0 0 5.6 2.8 2.8 0 0 0 0-5.6Zm4.35 2.8-.1-1.2 1.3-1-1.3-2.3-1.6.5-1-.7-.3-1.6h-2.7l-.3 1.6-1 .7-1.6-.5-1.3 2.3 1.3 1-.1 1.2.1 1.2-1.3 1 1.3 2.3 1.6-.5 1 .7.3 1.6h2.7l.3-1.6 1-.7 1.6.5 1.3-2.3-1.3-1z"
          fill="none"
          stroke="currentColor"
          stroke-width="1.2"
          stroke-linejoin="round"
        />
      </svg>
    </a>
  </footer>
</aside>

<style>
  .sidebar {
    display: flex;
    flex-direction: column;
    width: 17rem;
    flex-shrink: 0;
    background: var(--bg-elev);
    border-right: 1px solid var(--border);
    transition: width 0.2s ease;
  }

  /* The icon rail. Width keyed on the class (the state) — the initial
   * state is read from prepaint's data-sidebar attribute, so the first
   * paint and the hydrated one agree and nothing snaps. */
  .sidebar.rail {
    width: 3.25rem;
  }

  @media (prefers-reduced-motion: reduce) {
    .sidebar {
      transition: none;
    }
  }

  .sidebar.rail .brand {
    justify-content: center;
    padding-left: 0;
    padding-right: 0;
  }

  .sidebar.rail .new {
    margin: 0.6rem 0.45rem;
    padding: 0.4rem 0;
    font-size: 1.1rem;
    line-height: 1;
  }

  .sidebar.rail footer {
    justify-content: center;
    padding-left: 0;
    padding-right: 0;
    margin-top: auto; /* the hidden list no longer pushes it down */
  }

  /* `hidden` on an element with its own `display` rule needs the reminder. */
  .sidebar [hidden] {
    display: none;
  }

  /* Decorative here — the adjacent text already names the app, so the mark
   * is aria-hidden rather than duplicating it for screen readers. */
  .brand {
    display: flex;
    align-items: center;
    gap: 0.65rem;
    padding: 0.85rem 0.75rem 0.75rem;
    border-bottom: 1px solid var(--border);
    text-decoration: none;
  }

  /* The svg arrives through {@html}, outside the scoping hash: :global. */
  .mark {
    display: inline-flex;
    flex-shrink: 0;
  }

  .mark :global(svg) {
    width: 30px;
    height: 30px;
    display: block;
  }

  .brand span {
    font-size: 1.03rem;
    font-weight: 640;
    letter-spacing: -0.015em;
    color: var(--accent-text);
  }

  .new {
    margin: 0.75rem;
    padding: 0.5rem;
    background: var(--accent);
    color: var(--on-accent);
    border: 0;
    border-radius: 8px;
    font: inherit;
    font-weight: 600;
    cursor: pointer;
  }

  .list {
    flex: 1;
    overflow-y: auto;
    padding: 0 0.5rem 0.5rem;
  }

  h2 {
    margin: 0.7rem 0.4rem 0.25rem;
    font-size: 0.7rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--fg-dim);
  }

  .row {
    display: flex;
    align-items: center;
    border-radius: 8px;
  }

  .row:hover {
    background: var(--bg-hover);
  }

  .row.active {
    background: var(--accent-tint);
  }

  .title {
    flex: 1;
    min-width: 0;
    display: block;
    text-align: left;
    text-decoration: none;
    background: none;
    border: 0;
    color: var(--fg);
    font: inherit;
    font-size: 0.9rem;
    padding: 0.45rem 0.5rem;
    border-radius: 8px;
    cursor: pointer;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .row.active .title {
    color: var(--accent-text);
    font-weight: 600;
  }

  .delete {
    background: none;
    border: 0;
    color: var(--fg-dim);
    padding: 0.35rem;
    margin-right: 0.25rem;
    border-radius: 6px;
    cursor: pointer;
    visibility: hidden;
  }

  .row:hover .delete,
  .row:focus-within .delete,
  .row.active .delete {
    visibility: visible;
  }

  .delete:hover {
    color: var(--danger);
    background: var(--danger-tint);
  }

  .empty {
    margin: 0.7rem 0.4rem;
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  footer {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    padding: 0.45rem 0.5rem 0.45rem 0.9rem;
    border-top: 1px solid var(--border);
    font-size: 0.85rem;
    color: var(--fg-dim);
  }

  .user {
    flex: 1;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .gear {
    flex-shrink: 0;
    display: inline-flex;
    padding: 0.35rem;
    border-radius: 6px;
    color: var(--fg-dim);
  }

  .gear:hover {
    color: var(--fg);
    background: var(--bg-hover);
  }

  @media (max-width: 760px) {
    .sidebar {
      position: fixed;
      inset: 0 auto 0 0;
      z-index: 30;
      transform: translateX(-100%);
      transition: transform 0.2s ease;
    }

    /* Focusability fallback under the inert/aria-hidden pair: the build
     * target (Vite's 'modules' floor) predates
     * `inert` support, and on such browsers the transform-hidden drawer's
     * controls stayed tab-reachable. visibility:hidden removes the subtree
     * from the tab order wherever a descendant doesn't re-declare
     * visibility — which is why the .delete touch rule below is scoped to
     * the OPEN drawer. The delayed visibility transition sits on the closed
     * state only: closing hides after the 0.2s slide-out; opening picks up
     * the base rule's transition, so the flip to visible is immediate. */
    .sidebar:not(.open) {
      visibility: hidden;
      transition: transform 0.2s ease, visibility 0s 0.2s;
    }

    /* A descendant that re-declares visibility rejoins the tab order despite
     * the hidden ancestor — and the desktop hover/focus-within/active rules
     * above do exactly that (the ACTIVE row's delete is visible with no
     * hover). Equal specificity, later in the cascade: this wins while
     * closed. */
    .sidebar:not(.open) .delete {
      visibility: hidden;
    }

    .sidebar.open {
      transform: translateX(0);
    }

    /* Touch has no hover; keep the affordance reachable — while open only,
     * or its re-declared visibility would rejoin the closed drawer's Delete
     * buttons to the tab order. */
    .sidebar.open .delete {
      visibility: visible;
    }
  }
</style>
