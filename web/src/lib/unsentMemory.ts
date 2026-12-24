/* Unsent text of encrypted projects: this tab's memory only, never the
 * browser's storage, and gone when the project locks here. */

import type { FileVersion } from "./api";

const held = new Map<string, { projectId: string; value: string }>();

export function readUnsent(key: string): string | null {
  return held.get(key)?.value ?? null;
}

/* value === null forgets the key. */
export function holdUnsent(key: string, projectId: string, value: string | null): void {
  if (value === null) held.delete(key);
  else held.set(key, { projectId, value });
}

export function forgetUnsent(projectId: string): void {
  for (const [key, entry] of held) if (entry.projectId === projectId) held.delete(key);
}

/* A file's hand edit whose page an unlock running out took away: this tab's
 * memory only, back once the project is unlocked here, and gone when someone
 * presses Lock or the project's page is left. */
export interface HeldEdit {
  fileId: string;
  base: FileVersion;
  value: string;
  seed: string;
}

const edits = new Map<string, HeldEdit>();
const pressed = new Set<string>();

export function holdEdit(projectId: string, edit: HeldEdit): void {
  if (!pressed.has(projectId)) edits.set(projectId, edit);
}

export function takeEdit(projectId: string, fileId: string): HeldEdit | null {
  const edit = edits.get(projectId);
  if (edit === undefined || edit.fileId !== fileId) return null;
  edits.delete(projectId);
  return edit;
}

export function editHeld(projectId: string): boolean {
  return edits.has(projectId);
}

/* Locked on purpose, or its page left: nothing is held until it is opened
 * unlocked again. */
export function lockPressed(projectId: string): void {
  pressed.add(projectId);
  edits.delete(projectId);
}

export function unlockedAgain(projectId: string): void {
  pressed.delete(projectId);
}

const NEW_CHAT = /^bungalow\.newChat(?:Draft|Title)\.project\.([^.]+)\.(.+)$/;

/* What earlier versions stored in the clear: `uid`'s new-chat text for every
 * project not in `plainIds` (encrypted, or deleted since). */
export function purgeNewChats(uid: string, plainIds: readonly string[]): void {
  purge((key) => {
    const match = NEW_CHAT.exec(key);
    return match !== null && match[2] === uid && !plainIds.includes(match[1]);
  });
}

/* The same for the text of an encrypted project's chats. */
export function purgeUnsent(chatIds: readonly string[]): void {
  purge((key) => chatIds.some((id) => key.startsWith(`bungalow.unsent.${id}.`)));
}

function purge(match: (key: string) => boolean): void {
  try {
    const keys = Array.from({ length: localStorage.length }, (_, at) => localStorage.key(at));
    for (const key of keys) {
      if (key !== null && match(key)) localStorage.removeItem(key);
    }
  } catch {
    /* storage unavailable: nothing is there */
  }
}
