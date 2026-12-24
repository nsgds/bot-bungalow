<script lang="ts">
  /* A host for ProjectPage.test.ts standing in for the shell: the URL
   * decides the `file` prop, navigate pushes or replaces like App's, and
   * its popstate listener is registered before the page's, as App's is. */
  import { onDestroy } from "svelte";
  import type { Conversation, Project } from "./api";
  import ProjectPage from "./ProjectPage.svelte";
  import { fileOf, parse } from "./router";

  let {
    chats = null,
    chatsFailed = false,
    log = [],
    onloaded = () => {},
    ondeleted = () => {},
    onanswer = () => {},
    onmailchanged = () => {},
  }: {
    chats?: Conversation[] | null;
    chatsFailed?: boolean;
    log?: Array<[string, string]>;
    onloaded?: (project: Project) => void;
    ondeleted?: (projectId: string) => void;
    onanswer?: (chatId: string, mailId: string) => void;
    onmailchanged?: () => void;
  } = $props();

  const fromUrl = () => fileOf(parse(location.pathname) ?? { kind: "new" });
  let file = $state<string | null>(fromUrl());

  function navigate(path: string, mode: "push" | "replace" = "push"): void {
    log.push([path, mode]);
    if (mode === "push") history.pushState({ from: location.pathname }, "", path);
    else history.replaceState(null, "", path);
    file = fromUrl();
  }

  const onPop = () => (file = fromUrl());
  window.addEventListener("popstate", onPop);
  onDestroy(() => window.removeEventListener("popstate", onPop));
</script>

<ProjectPage
  projectId="p1"
  {file}
  {chats}
  {chatsFailed}
  {navigate}
  {onloaded}
  {ondeleted}
  {onanswer}
  {onmailchanged}
/>
