/* History-API routes: a pure path <-> Route mapping. App.svelte owns
 * the history wiring (pushState on navigation, popstate, reload restore);
 * the server's SPA fallback serves index.html for every non-API path, so a
 * deep link parses here on a cold load.
 *
 *   /                        new chat
 *   /c/<id>                  conversation (Simple or in a project)
 *   /p                       Project Mode's home: the projects
 *   /p/new                   new project (no project id is "new": ids are hex)
 *   /p/<id>                  project page: its files and chats
 *   /p/<id>/files/<fid>      … with that file open in the viewer
 *   /p/<id>/new              new chat in the project
 *   /settings                settings page
 *   /admin                   admin: endpoints + shared presets
 *   /admin/disk              admin: space by person, the cleanups, the janitor
 *   /admin/endpoints/<id>    one endpoint (discovery merge, model settings)
 *   /admin/endpoints/<id>/wizard/<model>   … with the wizard's panel open
 *   /admin/endpoints/<id>/probe/<model>    … with the context probe's panel open
 *
 * The panel suffix is part of the admin-endpoint route, not a route
 * of its own: sameRoute ignores it, so opening or closing a panel never
 * rebuilds the page — only the URL and the page's `panel` prop change, and
 * Back closes the panel instead of leaving the page. A project page's file
 * suffix works the same way, so the page (its upload queue, its scroll)
 * survives opening and closing a file.
 *
 * Ids are opaque: build() percent-encodes them and parse() decodes, so any
 * id round-trips. Which routes render is App's business (admin routes need
 * me.is_admin client-side; the server enforces regardless). */

export type Route =
  | { kind: "new" }
  | { kind: "chat"; id: string }
  | { kind: "projects" }
  | { kind: "projects-new" }
  | { kind: "project"; id: string; file?: string }
  | { kind: "project-new"; id: string }
  | { kind: "settings" }
  | { kind: "admin" }
  | { kind: "admin-disk" }
  | { kind: "admin-endpoint"; id: string; panel?: AdminPanel };

/* A one-shot ask of a project page, with no URL of its own: show this tab
 * (and, for `waiting`, its Waiting list). `seq` tells one from the next. */
export interface PageRequest {
  projectId: string;
  tab: "files" | "chats";
  waiting: boolean;
  seq: number;
}

/* Which long-running panel the endpoint page shows. */
export interface AdminPanel {
  kind: "wizard" | "probe";
  model: string;
}

/* null = not a path of ours (the caller falls back to "/"). Query and hash
 * are ignored; one trailing slash is tolerated; empty segments ("/c//x") and
 * malformed percent-encoding are not. */
export function parse(path: string): Route | null {
  const clean = path.replace(/[?#].*$/, "");
  if (!clean.startsWith("/")) return null;
  const trimmed = clean.length > 1 && clean.endsWith("/") ? clean.slice(0, -1) : clean;
  const segments = trimmed === "/" ? [] : trimmed.slice(1).split("/");
  if (segments.some((segment) => segment === "")) return null;
  let decoded: string[];
  try {
    decoded = segments.map(decodeURIComponent);
  } catch {
    return null;
  }
  switch (decoded.length) {
    case 0:
      return { kind: "new" };
    case 1:
      if (decoded[0] === "settings") return { kind: "settings" };
      if (decoded[0] === "admin") return { kind: "admin" };
      if (decoded[0] === "p") return { kind: "projects" };
      return null;
    case 2:
      if (decoded[0] === "admin" && decoded[1] === "disk") return { kind: "admin-disk" };
      if (decoded[0] === "c") return { kind: "chat", id: decoded[1] };
      if (decoded[0] === "p" && decoded[1] === "new") return { kind: "projects-new" };
      if (decoded[0] === "p") return { kind: "project", id: decoded[1] };
      return null;
    case 3:
      if (decoded[0] === "admin" && decoded[1] === "endpoints") {
        return { kind: "admin-endpoint", id: decoded[2] };
      }
      if (decoded[0] === "p" && decoded[2] === "new") {
        return { kind: "project-new", id: decoded[1] };
      }
      return null;
    case 4:
      if (decoded[0] === "p" && decoded[2] === "files") {
        return { kind: "project", id: decoded[1], file: decoded[3] };
      }
      return null;
    case 5:
      if (
        decoded[0] === "admin" &&
        decoded[1] === "endpoints" &&
        (decoded[3] === "wizard" || decoded[3] === "probe")
      ) {
        return {
          kind: "admin-endpoint",
          id: decoded[2],
          panel: { kind: decoded[3], model: decoded[4] },
        };
      }
      return null;
    default:
      return null;
  }
}

export function build(route: Route): string {
  switch (route.kind) {
    case "new":
      return "/";
    case "chat":
      return `/c/${encodeURIComponent(route.id)}`;
    case "projects":
      return "/p";
    case "projects-new":
      return "/p/new";
    case "project": {
      const base = `/p/${encodeURIComponent(route.id)}`;
      return route.file === undefined ? base : `${base}/files/${encodeURIComponent(route.file)}`;
    }
    case "project-new":
      return `/p/${encodeURIComponent(route.id)}/new`;
    case "settings":
      return "/settings";
    case "admin":
      return "/admin";
    case "admin-disk":
      return "/admin/disk";
    case "admin-endpoint": {
      const base = `/admin/endpoints/${encodeURIComponent(route.id)}`;
      if (route.panel === undefined) return base;
      return `${base}/${route.panel.kind}/${encodeURIComponent(route.panel.model)}`;
    }
  }
}

/* The endpoint route's panel, null for every other route or none. */
export function panelOf(route: Route): AdminPanel | null {
  return route.kind === "admin-endpoint" ? (route.panel ?? null) : null;
}

/* The project page's open file, null for every other route or none. */
export function fileOf(route: Route): string | null {
  return route.kind === "project" ? (route.file ?? null) : null;
}

export function samePanel(a: AdminPanel | null, b: AdminPanel | null): boolean {
  if (a === null || b === null) return a === b;
  return a.kind === b.kind && a.model === b.model;
}

export function isAdminRoute(route: Route): boolean {
  return route.kind === "admin" || route.kind === "admin-disk" || route.kind === "admin-endpoint";
}

/* Same destination — kind and id. Used so that navigating to where the app
 * already is neither rebuilds the view (the active conversation keeps its
 * pending first message) nor pushes a duplicate history entry. */
export function sameRoute(a: Route, b: Route): boolean {
  if (a.kind !== b.kind) return false;
  const idA = "id" in a ? a.id : null;
  const idB = "id" in b ? b.id : null;
  return idA === idB;
}

/* The one rule for every in-app <a href>: a plain left click routes in-app
 * (preventDefault + navigate); middle and modified clicks are left to the
 * browser, which opens the href in a new tab through the server's SPA
 * fallback. Sidebar, Settings and the admin pages all apply it. */
export function plainLeftClick(event: MouseEvent): boolean {
  return (
    event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey
  );
}
