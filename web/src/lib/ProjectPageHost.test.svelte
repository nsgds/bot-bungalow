<script lang="ts">
  /* A host for ProjectPage.test.ts standing in for the shell: the URL
   * decides the `file` prop, navigate pushes or replaces like App's, and
   * its popstate listener is registered before the page's, as App's is. */
  import { onDestroy } from "svelte";
  import type { Conversation, Project } from "./api";
  import ProjectPage from "./ProjectPage.svelte";
  import { fileOf, parse, type PageRequest } from "./router";

  let {
    chats = null,
    chatsFailed = false,
    log = [],
    onloaded = () => {},
    ondeleted = () => {},
    onanswer = () => {},
    onmailchanged = () => {},
    initialRequest = null,
  }: {
    chats?: Conversation[] | null;
    chatsFailed?: boolean;
    log?: Array<[string, string]>;
    onloaded?: (project: Project) => void;
    ondeleted?: (projectId: string) => void;
    onanswer?: (chatId: string, mailId: string) => void;
    onmailchanged?: () => void;
    initialRequest?: PageRequest | null;
  } = $props();

  const fromUrl = () => fileOf(parse(location.pathname) ?? { kind: "new" });
  let file = $state<string | null>(fromUrl());

  function navigate(path: string, mode: "push" | "replace" = "push"): void {
    log.push([path, mode]);
    if (mode === "push") history.pushState({ from: location.pathname }, "", path);
    else history.replaceState(null, "", path);
    file = fromUrl();
  }

  /* The shell's one-shot request, and the seqs the page reported done. */
  // svelte-ignore state_referenced_locally
  let request = $state<PageRequest | null>(initialRequest);
  export function ask(next: PageRequest | null): void {
    request = next;
  }
  export const done: number[] = [];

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
  {request}
  onrequestdone={(seq: number) => {
    done.push(seq);
    if (request?.seq === seq) request = null;
  }}
/>
