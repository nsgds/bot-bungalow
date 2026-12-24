/* Automatic replies as the client words them: the bubble and its meta,
 * why Send waits, the refusal a send or Compact gets, Stop's question and
 * what a stopped, failed or finished one says (Stop gives up: the asker is
 * told, the question waits for a hand answer, nothing pauses), the third
 * wait line, and the activity bar's figures, banners and confirm. Never
 * "inbox", "chain" or "take the chat". */
import { describe, expect, it } from "vitest";
import type { MailPiece, PausedChain } from "./api";
import {
  elapsedText,
  needsYouText,
  pauseBanner,
  progressText,
  PROJECT_STOPPED_BANNER,
  projectStopQuestion,
  queueText,
} from "./activityWords";
import {
  AUTO_FINISHED_BEFORE_STOP,
  autoBubbleLabel,
  autoMeta,
  automaticFailedText,
  automaticStoppedText,
  automaticStopQuestion,
  autoWaitLine,
  busyRefusal,
  holdHint,
} from "./automatic";
import type { MentionChat } from "./mentions";

function piece(overrides: Partial<MailPiece> = {}): MailPiece {
  return {
    id: "m1",
    number: 7,
    kind: "request",
    state: "delivered",
    hold: null,
    from: { id: "c2", number: 2, title: "Planner" },
    to: { id: "c3", number: 3, title: "Researcher" },
    request_number: null,
    text: "When is the plumber coming?",
    text_chars: 27,
    created_at: "2026-09-30T10:00:00Z",
    ...overrides,
  };
}

function chain(overrides: Partial<PausedChain> = {}): PausedChain {
  return { chain: "k1", reason: "budget", first_words: "Plan the garden", used: 10, budget: 10, ...overrides };
}

const NO_FILES = { changed: 0, created: 0 };
const PLANNER = { id: "c2", number: 2, title: "Planner" };
const answering = { self: "Researcher", askers: ["Planner"], readFrom: [] };
const reading = { self: "Researcher", askers: [], readFrom: ["Critic"] };

/* Every sentence this module makes, for the words that must never show. */
function everything(): string[] {
  return [
    autoBubbleLabel([piece()], null),
    autoBubbleLabel([piece({ kind: "answer" })], null),
    autoMeta([piece()], null),
    holdHint({ ...PLANNER, kind: "answering" }),
    busyRefusal({ ...PLANNER, kind: "answering" }, null, "send"),
    busyRefusal(null, null, "compact"),
    busyRefusal({ ...PLANNER, kind: "answering" }, null, "undo"),
    automaticStopQuestion(answering, { changed: 2, created: 1 }),
    automaticStopQuestion(reading, NO_FILES),
    ...["stop", "preempted", "project_stop", "request_withdrawn", "drain", "mode_off", "key"].map((reason) =>
      automaticStoppedText(answering, reason),
    ),
    ...["gave_up", "requeued", "paused"].flatMap((outcome) => [
      automaticStoppedText(answering, null, outcome),
      automaticStoppedText(reading, null, outcome),
    ]),
    automaticStoppedText(reading, "preempted"),
    automaticFailedText(answering, "step_limit"),
    automaticFailedText(answering, "loop_guard", 3),
    automaticFailedText(reading, "model_unavailable"),
    autoWaitLine("Planner's question", "project"),
    autoWaitLine(null, "server"),
    autoWaitLine("Planner's question", "held"),
    queueText(2, "held", false),
    ...["budget", "changes", "restart", "mode_off", "stopped", "key"].map((reason) => pauseBanner(chain({ reason, more: 10 })).text),
    PROJECT_STOPPED_BANNER,
    projectStopQuestion("Garden", { self: "Researcher", for: { ...PLANNER, kind: "answering" }, forName: "Planner" }),
    AUTO_FINISHED_BEFORE_STOP,
  ];
}

describe("the automatic bubble", () => {
  it("says whose question it answers, or whose answer it reads", () => {
    expect(autoBubbleLabel([piece()], null)).toBe("Automatic · answering Planner's question");
    expect(
      autoBubbleLabel([piece(), piece({ id: "m2", from: { id: "c5", number: 5, title: "Scribe" } })], null),
    ).toBe("Automatic · answering questions from Planner and Scribe");
    expect(autoBubbleLabel([piece({ kind: "answer", from: { id: "c4", number: 4, title: "Critic" } })], null)).toBe(
      "Automatic · reading Critic's answer",
    );
    expect(autoBubbleLabel([piece({ kind: "answer" }), piece({ id: "m2", kind: "answer" })], null)).toBe(
      "Automatic · reading Planner's answers",
    );
    expect(autoBubbleLabel([piece({ kind: "notice", from: null })], null)).toBe(
      "Automatic · reading an update about this chat's questions",
    );
    expect(autoBubbleLabel(undefined, null)).toBe("Automatic");
  });

  it("a question counts first: a turn that carries one is an answer", () => {
    expect(autoBubbleLabel([piece({ kind: "note" }), piece({ id: "m2" })], null)).toBe(
      "Automatic · answering Planner's question",
    );
  });

  it("names a chat by its number only where two share its title", () => {
    const chats: MentionChat[] = [
      { id: "c2", title: "Planner", project_number: 2 },
      { id: "c6", title: "Planner", project_number: 6 },
    ] as MentionChat[];
    expect(autoBubbleLabel([piece()], chats)).toBe("Automatic · answering Planner #2's question");
  });

  it("its meta line: what started it", () => {
    expect(autoMeta([piece()], null)).toBe("automatic · question from Planner");
    expect(autoMeta([piece({ kind: "answer" })], null)).toBe("automatic · answer from Planner");
    expect(autoMeta([], null)).toBe("automatic");
  });
});

describe("while an automatic reply holds the chat", () => {
  it("Send waits, and says why", () => {
    expect(holdHint({ ...PLANNER, kind: "answering" })).toBe("Answering Planner's question — Stop it to send your message.");
    expect(holdHint({ ...PLANNER, kind: "continuing" })).toBe("Reading Planner's answer — Stop it to send your message.");
    expect(holdHint(null)).toBe("Answering a question — Stop it to send your message.");
  });

  it("a send or Compact that lost the race says nothing was sent, and where the message is", () => {
    expect(busyRefusal({ ...PLANNER, kind: "answering" }, null, "send")).toBe(
      "Not sent — this chat is answering Planner's question. Your message is back in the composer: send it once that reply is done, or Stop it first.",
    );
    expect(busyRefusal({ ...PLANNER, kind: "answering" }, null, "send", false)).toBe(
      "Nothing was sent — this chat is answering Planner's question. Try again once that reply is done, or Stop it first.",
    );
    expect(busyRefusal({ ...PLANNER, kind: "continuing" }, null, "compact")).toBe(
      "Not compacted — this chat is reading Planner's answer. Compact once that reply is done, or Stop it first.",
    );
  });

  it("an Undo that lost the race says nothing was undone, and what began", () => {
    expect(busyRefusal({ ...PLANNER, kind: "answering" }, null, "undo")).toBe(
      "Nothing was undone — this chat began answering Planner's question.",
    );
    expect(busyRefusal(null, null, "undo")).toBe("Nothing was undone — this chat began answering a question.");
  });
});

describe("Stop gives up on the question", () => {
  it("the question: the asker told at once, the question left here for a hand answer", () => {
    expect(automaticStopQuestion(answering, NO_FILES)).toBe(
      "Stop this answer? Planner will be told Researcher couldn't answer, and the question stays here for you to answer.",
    );
    expect(automaticStopQuestion({ ...answering, askers: ["Planner", "Scribe"] }, NO_FILES)).toBe(
      "Stop this answer? Planner and Scribe will be told Researcher couldn't answer, and the questions stay here for you to answer.",
    );
  });

  it("names what it undoes in files", () => {
    expect(automaticStopQuestion(answering, { changed: 1, created: 0 })).toBe(
      "Stop this answer? Planner will be told Researcher couldn't answer, and the question stays here for you to answer. It will be discarded, its change to 1 file undone.",
    );
    expect(automaticStopQuestion(answering, { changed: 2, created: 1 })).toMatch(
      /It will be discarded, its changes to 2 files undone and the 1 file it created deleted\.$/,
    );
  });

  it("a reply reading an answer: the answer waits again; nothing pauses", () => {
    expect(automaticStopQuestion(reading, NO_FILES)).toBe("Stop this reply? Critic's answer waits here again.");
    expect(automaticStopQuestion({ self: "Researcher", askers: [], readFrom: [] }, NO_FILES)).toBe("Stop this automatic reply?");
    for (const text of everything()) expect(text).not.toMatch(/pause until|until you resume them\?/);
  });

  it("what a stopped one says, by why it stopped", () => {
    expect(automaticStoppedText(answering)).toBe(
      "Stopped — Planner was told Researcher couldn't answer, and the question waits here for you to answer.",
    );
    expect(automaticStoppedText(answering, "stop")).toBe(automaticStoppedText(answering));
    expect(automaticStoppedText(reading)).toBe("Stopped — Critic's answer waits here again.");
    expect(automaticStoppedText({ self: "Researcher", askers: [], readFrom: [] })).toBe("Stopped.");
    expect(automaticStoppedText(answering, "project_stop")).toBe(
      "Stopped with this project's automatic replies — Planner was told Researcher couldn't answer, and the question waits here for you to answer.",
    );
    /* The user's own message went ahead: nothing alarming, nothing given up. */
    expect(automaticStoppedText(answering, "preempted")).toBe("Your message went first; the question will be answered after it.");
    expect(automaticStoppedText(reading, "preempted")).toBe("Your message went first; Critic's answer still reaches this chat.");
    expect(automaticStoppedText(answering, "preempted", "requeued")).toBe(automaticStoppedText(answering, "preempted"));
    expect(automaticStoppedText(answering, "request_withdrawn")).toBe("Stopped: Planner took the question back.");
    expect(automaticStoppedText(answering, "withdrawn")).toBe("Stopped: Planner took the question back.");
    expect(automaticStoppedText(answering, "drain")).toBe("Stopped by a restart. Automatic replies wait until you resume them.");
    expect(automaticStoppedText(answering, "mode_off")).toBe("Stopped: Project Mode was turned off.");
    expect(automaticStoppedText(answering, "project_mode_off")).toBe("Stopped: Project Mode was turned off.");
    expect(automaticStoppedText(answering, "key")).toBe(
      "Stopped: the project's key left the server. Automatic replies wait until you resume them.",
    );
    /* The reason wins over the outcome: a Stop reads as one whatever became of the mail. */
    expect(automaticStoppedText(answering, "stop", "requeued")).toBe(automaticStoppedText(answering));
  });

  it("with no reason it knows, by what became of the question", () => {
    expect(automaticStoppedText(answering, null, "gave_up")).toBe(automaticStoppedText(answering));
    expect(automaticStoppedText(answering, "something_new", "gave_up")).toBe(automaticStoppedText(answering));
    expect(automaticStoppedText(answering, null, "requeued")).toBe("Set aside — the question waits here to be answered again.");
    expect(automaticStoppedText({ ...answering, askers: ["Planner", "Scribe"] }, null, "requeued")).toBe(
      "Set aside — the questions wait here to be answered again.",
    );
    expect(automaticStoppedText(reading, null, "requeued")).toBe("Set aside — Critic's answer waits here again.");
    expect(automaticStoppedText(answering, null, "paused")).toBe("Paused — automatic replies here wait until you resume them.");
    /* Nothing was written: nothing to say. */
    expect(automaticStoppedText(answering, null, "aborted")).toBe("");
  });

  it("a failure is named for the question, never as a failed send", () => {
    expect(automaticFailedText(answering, "model_unavailable")).toBe(
      "Researcher couldn't answer Planner's question: its model was unavailable. Planner was told, and the question waits here for you to answer.",
    );
    expect(automaticFailedText(reading, "step_limit")).toBe(
      "Researcher couldn't continue on Critic's answer: it reached its step limit. It waits here and goes with your next message.",
    );
    expect(automaticFailedText(answering, "upstream_error")).toMatch(/: something went wrong\./);
    expect(automaticFailedText({ self: "This chat", askers: [], readFrom: [] }, "internal")).toBe(
      "This chat couldn't reply automatically: something went wrong.",
    );
    for (const text of everything()) expect(text).not.toMatch(/Send failed/);
  });

  it("a step-limit end the server puts down to refused writes names the rule; a loop-guard end never does", () => {
    expect(automaticFailedText(answering, "step_limit", 3)).toBe(
      "Researcher couldn't answer Planner's question: it kept trying to change files, which replies in this chat can only propose. Planner was told, and the question waits here for you to answer.",
    );
    expect(automaticFailedText(answering, "loop_guard", 3)).toBe(
      "Researcher couldn't answer Planner's question: it repeated the same call. Planner was told, and the question waits here for you to answer.",
    );
    expect(automaticFailedText(reading, "step_limit", 1)).toBe(
      "Researcher couldn't continue on Critic's answer: it tried to change a file, which replies in this chat can only propose. It waits here and goes with your next message.",
    );
    /* Controls: none refused, or another end, keeps its own reason. */
    expect(automaticFailedText(answering, "loop_guard", 0)).toMatch(/: it repeated the same call\./);
    expect(automaticFailedText(answering, "out_of_room", 2)).toMatch(/: it ran out of room\./);
  });

  it("finished before Stop: Undo takes it back", () => {
    expect(AUTO_FINISHED_BEFORE_STOP).toBe("The answer finished before you stopped it. Use Undo to take it back.");
  });
});

describe("the third wait line", () => {
  it("in this project, or elsewhere on this server", () => {
    expect(autoWaitLine("Planner's question", "project")).toBe(
      "Planner's question: waiting for another automatic reply in this project.",
    );
    expect(autoWaitLine("Critic's answer", "server")).toBe(
      "Critic's answer: waiting for another automatic reply elsewhere on this server.",
    );
    expect(autoWaitLine(null, "server")).toMatch(/^An automatic reply here: /);
  });

  it("while the server holds every automatic reply", () => {
    expect(autoWaitLine("Planner's question", "held")).toBe(
      "Planner's question: waiting, as automatic replies are on hold on this server.",
    );
    expect(autoWaitLine("Critic's answer", "held")).toBe(
      "Critic's answer: waiting, as automatic replies are on hold on this server.",
    );
    expect(autoWaitLine(null, "held")).toBe(
      "An automatic reply here: waiting, as automatic replies are on hold on this server.",
    );
  });
});

describe("the activity bar", () => {
  it("progress and time so far", () => {
    expect(progressText(3, 10)).toBe("reply 3 of 10");
    expect(progressText(0, 10)).toBeNull();
    expect(progressText(3, 0)).toBeNull();
    const start = Date.parse("2026-09-30T10:00:00Z");
    expect(elapsedText(start, start + 20_000)).toBe("under a minute so far");
    expect(elapsedText(start, start + 4 * 60_000 + 59_000)).toBe("4 min so far");
    expect(elapsedText(start, start + 60 * 60_000)).toBe("1 h so far");
    expect(elapsedText(start, start + 65 * 60_000)).toBe("1 h 5 min so far");
    expect(elapsedText(start, start - 5_000)).toBe("under a minute so far");
  });

  it("what waits, and why", () => {
    expect(queueText(2, "project", true)).toBe("2 queued");
    expect(queueText(2, "server", false)).toBe("2 waiting for another automatic reply elsewhere on this server");
    expect(queueText(1, "project", false)).toBe("1 waiting for another automatic reply in this project");
    expect(queueText(3, null, false)).toBe("3 waiting");
    expect(queueText(2, "held", false)).toBe("2 waiting: automatic replies are on hold on this server");
    expect(queueText(1, "held", false)).toBe("1 waiting: automatic replies are on hold on this server");
    /* The reply running when the hold began finishes; the rest are only queued. */
    expect(queueText(2, "held", true)).toBe("2 queued");
    expect(needsYouText(1)).toBe("1 needs you");
    expect(needsYouText(2)).toBe("2 need you");
  });

  it("a run that used its replies: how many times since the user's words, what it took, Allow N more", () => {
    const banner = pauseBanner(chain({ more: 10, seconds: 725, changes: 14 }));
    expect(banner).toEqual({
      text: "Automatic replies paused — the replies that followed “Plan the garden” have run 10 times (about 12 minutes of model time, 14 file changes).",
      go: "Allow 10 more",
      action: "allow",
    });
    expect(pauseBanner(chain({ used: 1, seconds: 30 })).text).toBe(
      "Automatic replies paused — the replies that followed “Plan the garden” have run 1 time (under a minute of model time).",
    );
    /* A server that doesn't say what Allow adds: no number. */
    expect(pauseBanner(chain()).go).toBe("Allow more");
    expect(pauseBanner(chain({ more: null })).go).toBe("Allow more");
    expect(pauseBanner(chain({ first_words: "  " })).text).toMatch(/the replies that followed your message have run/);
  });

  it("a run that used its file changes: Let them continue with N more", () => {
    const banner = pauseBanner(chain({ reason: "changes", more: 32, changes: 32, changes_allowed: 32, seconds: 120 }));
    expect(banner).toEqual({
      text: "Automatic replies paused — the replies that followed “Plan the garden” have used their 32 file changes (about 2 minutes of model time).",
      go: "Let them continue with 32 more",
      action: "allow",
    });
    expect(pauseBanner(chain({ reason: "changes" })).go).toBe("Let them continue");
    expect(pauseBanner(chain({ reason: "changes" })).text).toMatch(/have used their file changes\.$/);
  });

  it("a restart, Project Mode off, anything else: Resume", () => {
    expect(pauseBanner(chain({ reason: "restart" }))).toEqual({ text: "Automatic replies paused by a restart.", go: "Resume", action: "resume" });
    expect(pauseBanner(chain({ reason: "mode_off" })).text).toBe("Automatic replies paused while Project Mode was off.");
    expect(pauseBanner(chain({ reason: "key", first_words: "" }))).toEqual({
      text: "Automatic replies paused — the project's key is no longer on the server. Resume to continue (for up to 30 minutes).",
      go: "Resume",
      action: "resume",
    });
    expect(pauseBanner(chain({ reason: "stopped" }))).toEqual({
      text: "Automatic replies paused — the replies that followed “Plan the garden” wait until you resume them.",
      go: "Resume",
      action: "resume",
    });
  });

  it("the project-wide Stop's confirm names what happens to the reply running and to the rest", () => {
    expect(
      projectStopQuestion("Garden", { self: "Researcher", for: { ...PLANNER, kind: "answering" }, forName: "Planner" }),
    ).toBe(
      "Stop automatic replies in “Garden”? Researcher's answer in progress is discarded; Planner is told Researcher couldn't answer, and the question stays in Researcher for you to answer. Nothing else starts here until you Resume. Your own messages aren't affected.",
    );
    expect(projectStopQuestion("Garden", { self: "Researcher", for: { ...PLANNER, kind: "continuing" }, forName: "Planner" })).toBe(
      "Stop automatic replies in “Garden”? Researcher's reply in progress is discarded. Nothing else starts here until you Resume. Your own messages aren't affected.",
    );
    expect(projectStopQuestion("Garden", null)).toBe(
      "Stop automatic replies in “Garden”? Nothing else starts here until you Resume. Your own messages aren't affected.",
    );
  });

  it("never says inbox, chain or take the chat", () => {
    for (const text of everything()) expect(text).not.toMatch(/\binbox\b|\bchain\b|take the chat/i);
  });
});
