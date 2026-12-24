/* The one check in-app navigation makes before it leaves unsaved work (a
 * file's hand edit). Consulted before any route state changes. Accepting
 * remembers what was agreed to (`state`), so the further checks the same
 * navigation makes ask nothing while it is unchanged; the guard itself
 * stays until its owner clears it. A confirm the browser blocks counts as
 * declining. */
export interface LeaveGuard {
  dirty: () => boolean;
  message: () => string;
  state: () => unknown;
}

let current: LeaveGuard | null = null;
let accepted: { state: unknown } | null = null;

export function setLeaveGuard(guard: LeaveGuard): void {
  current = guard;
  accepted = null;
}

export function clearLeaveGuard(guard: LeaveGuard): void {
  if (current !== guard) return;
  current = null;
  accepted = null;
}

/* The changes there are now were given up when asked. */
export function leaveAccepted(): boolean {
  return current !== null && accepted !== null && Object.is(accepted.state, current.state());
}

export function leaveGuarded(): boolean {
  return current !== null;
}

export function mayLeave(): boolean {
  if (current === null || !current.dirty()) return true;
  if (accepted !== null && Object.is(accepted.state, current.state())) return true;
  let leave = false;
  try {
    leave = window.confirm(current.message());
  } catch {
    leave = false;
  }
  accepted = leave ? { state: current.state() } : null;
  return leave;
}
