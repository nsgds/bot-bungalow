/* The pure rules behind the composer's reasoning control (no DOM, no
 * fetch). The control follows the pinned model's `reasoning {shape, levels,
 * default}`: `switch` → a checkbox over the two levels off/on, `dial` → a
 * select over the ordered levels, `none` (and a gone row, `null`) → no
 * control at all. Shared by Composer, NewChat and ChatView so the three
 * cannot disagree on what a level means. */

import type { Message, ReasoningConfig } from "./api";

export type ReasoningControl = "switch" | "dial" | null;

/* A switch's two level ids are fixed by the server-side validator. */
export const SWITCH_OFF = "off";
export const SWITCH_ON = "on";

export function controlFor(config: ReasoningConfig | null | undefined): ReasoningControl {
  if (!config) return null;
  if (config.shape === "switch") return "switch";
  if (config.shape === "dial") return "dial";
  return null;
}

/* The level the control shows and a send carries: the given one when it is
 * one of the row's CURRENT levels, else the row's default — the same rule
 * the server applies to a stored composer_prefs.reasoning_level (a pre-M3.5
 * row, or one the wizard reclassified). null without a config. */
export function resolveLevel(
  config: ReasoningConfig | null | undefined,
  level: string | null | undefined,
): string | null {
  if (!config) return null;
  if (typeof level === "string" && config.levels.includes(level)) return level;
  return config.default;
}

export function switchChecked(level: string | null): boolean {
  return level === SWITCH_ON;
}

export function switchLevel(checked: boolean): string {
  return checked ? SWITCH_ON : SWITCH_OFF;
}

/* The one-time notice when a stored level no longer exists on the row. */
export function staleLevelNotice(level: string): string {
  return `Reasoning was reset to "${level}" — the level saved for this conversation no longer exists on this model.`;
}

/* The same event, discovered by a send instead of by opening: an admin
 * reclassified the model under an open conversation, so the server refused
 * the level the composer was showing and the control has just changed shape. */
export function reclassifiedNotice(level: string | null): string {
  const reset = level === null ? "" : ` Reasoning is now "${level}".`;
  return `This model's reasoning settings changed while you were here, so the control below has been updated.${reset} Send again.`;
}

/* The meta-line fragment for an assistant message. The row's level id for
 * switch/dial rows (`reasoning: high`); nothing for a `none` row, where no
 * control existed and the trace speaks for itself; and the M1 boolean for a
 * pre-M3.5 row (NULL level). With the row gone the shape is unknown, so a
 * stored level is shown rather than hidden. */
export function reasoningMetaLabel(
  message: Pick<Message, "reasoning_level" | "reasoning_enabled">,
  config: ReasoningConfig | null,
): string | null {
  const level = message.reasoning_level;
  if (level === null || level === undefined) {
    return message.reasoning_enabled ? "reasoning on" : null;
  }
  if (config !== null && config.shape === "none") return null;
  return `reasoning: ${level}`;
}
