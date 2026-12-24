/* The activity bar's words: a project's automatic replies, their progress
 * and queue, the banners of paused ones with their way on, and the
 * project-wide Stop's confirm. Kept apart from automatic.ts so they load
 * with the bar, only where a project has something automatic to show.
 * Never "inbox", "chain" or "take the chat". */

import type { AutoFor, PausedChain, WaitCause } from "./api";
import { possessive } from "./mail";

/* "reply 3 of 10": the running reply among those allowed; null unknown. */
export function progressText(used: number, budget: number): string | null {
  return used > 0 && budget > 0 ? `reply ${used} of ${budget}` : null;
}

/* "4 min so far", from the reply's start. */
export function elapsedText(sinceMs: number, nowMs: number): string {
  const minutes = Math.max(0, Math.floor((nowMs - sinceMs) / 60_000));
  if (minutes < 1) return "under a minute so far";
  if (minutes < 60) return `${minutes} min so far`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest === 0 ? `${hours} h so far` : `${hours} h ${rest} min so far`;
}

/* How many automatic replies wait in the project, and why. */
export function queueText(queued: number, cause: WaitCause | null, running: boolean): string {
  if (running) return `${queued} queued`;
  if (cause === "held") return `${queued} waiting: automatic replies are on hold on this server`;
  if (cause === "server") return `${queued} waiting for another automatic reply elsewhere on this server`;
  if (cause === "project") return `${queued} waiting for another automatic reply in this project`;
  return `${queued} waiting`;
}

export function needsYouText(n: number): string {
  return n === 1 ? "1 needs you" : `${n} need you`;
}

/* " (about 12 minutes of model time, 14 file changes)", from what a paused
 * run took; empty when nothing is known. */
function costText(seconds: number | undefined, changes: number | undefined): string {
  const parts: string[] = [];
  if (typeof seconds === "number" && seconds > 0) {
    const minutes = Math.round(seconds / 60);
    parts.push(
      seconds < 60
        ? "under a minute of model time"
        : minutes === 1
          ? "about 1 minute of model time"
          : `about ${minutes} minutes of model time`,
    );
  }
  if (typeof changes === "number" && changes > 0) parts.push(changes === 1 ? "1 file change" : `${changes} file changes`);
  return parts.length === 0 ? "" : ` (${parts.join(", ")})`;
}

/* A paused run's banner: its words, and its way on — `allow` for a budget
 * or changes pause (Allow N more / Let them continue with N more, N being
 * what Allow adds, `more`), `resume` for the rest. */
export interface PauseBanner {
  text: string;
  go: string;
  action: "allow" | "resume";
}

export function pauseBanner(chain: PausedChain): PauseBanner {
  const first = chain.first_words.trim();
  const since = first === "" ? "the replies that followed your message" : `the replies that followed “${first}”`;
  const more = typeof chain.more === "number" && chain.more > 0 ? chain.more : null;
  switch (chain.reason) {
    case "budget":
      return {
        text: `Automatic replies paused — ${since} have run ${chain.used} ${chain.used === 1 ? "time" : "times"}${costText(
          chain.seconds,
          chain.changes,
        )}.`,
        go: more === null ? "Allow more" : `Allow ${more} more`,
        action: "allow",
      };
    case "changes": {
      const allowed = chain.changes_allowed;
      const used =
        typeof allowed === "number" && allowed > 0
          ? `their ${allowed} file ${allowed === 1 ? "change" : "changes"}`
          : "their file changes";
      return {
        text: `Automatic replies paused — ${since} have used ${used}${costText(chain.seconds, undefined)}.`,
        go: more === null ? "Let them continue" : `Let them continue with ${more} more`,
        action: "allow",
      };
    }
    case "restart":
      return { text: "Automatic replies paused by a restart.", go: "Resume", action: "resume" };
    case "mode_off":
      return { text: "Automatic replies paused while Project Mode was off.", go: "Resume", action: "resume" };
    case "key":
      return {
        text: "Automatic replies paused — the project's key is no longer on the server. Resume to continue (for up to 30 minutes).",
        go: "Resume",
        action: "resume",
      };
    default:
      return { text: `Automatic replies paused — ${since} wait until you resume them.`, go: "Resume", action: "resume" };
  }
}

export const PROJECT_STOPPED_BANNER = "Automatic replies are stopped in this project. Your own messages aren't affected.";

/* The project-wide Stop's confirm: what happens to the reply running (its
 * question given up: the asker told, the question left for a hand answer),
 * that nothing else starts until Resume, and that the user's own messages
 * go on. */
export function projectStopQuestion(
  project: string,
  running: { self: string; for: AutoFor | null; forName: string | null } | null,
): string {
  const parts = [`Stop automatic replies in “${project}”?`];
  if (running !== null) {
    const what = running.for?.kind === "continuing" ? "reply" : "answer";
    const discarded = `${possessive(running.self)} ${what} in progress is discarded`;
    if (running.for?.kind !== "continuing" && running.forName !== null) {
      const told = `${running.forName} is told ${running.self} couldn't answer`;
      parts.push(`${discarded}; ${told}, and the question stays in ${running.self} for you to answer.`);
    } else {
      parts.push(`${discarded}.`);
    }
  }
  parts.push("Nothing else starts here until you Resume.", "Your own messages aren't affected.");
  return parts.join(" ");
}
