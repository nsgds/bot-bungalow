/* A connection can die without a word: a phone asleep, a network change, a
 * proxy that forgot it. Both of the server's streams (a reply's, the activity
 * feed) say something every 20 s, a ping if nothing else, and at once when
 * they open; so one silent for longer is closed here, for its caller to open
 * again. And a read whose answer stops coming is given up (`Patience`). */
import type { Heard } from "./sse";

export const SILENT_MS = 45_000;
/* On a return to the tab. */
export const RETURN_SILENT_MS = 25_000;
/* A stream the server answers at once; one that isn't went out on a
 * connection the browser had kept, dead like the last. */
export const ATTACH_SILENT_MS = 9_000;
const CHECK_MS = 5_000;

export interface Silence {
  heard: Heard;
  /* Closes it when nothing came for `ms`. */
  endIfSilent: (ms: number) => void;
  /* It was closed here, for its silence. */
  readonly ended: boolean;
  stop: () => void;
}

/* `answered`: the server says something at once; else it is judged only from
 * its first ping, since a server that sends none proves nothing. */
export function watchSilence(close: () => void, answered: boolean): Silence {
  const opened = Date.now();
  let heardAt = opened;
  let any = false;
  let pinged = false;
  let ended = false;
  let checked = opened;
  const endIfSilent = (ms: number): void => {
    if (ended || Date.now() - heardAt <= ms) return;
    ended = true;
    close();
  };
  const timer = setInterval(() => {
    /* The page itself was asleep: what is queued is read first. */
    const slept = Date.now() - checked > 3 * CHECK_MS;
    checked = Date.now();
    if (slept) return;
    if (pinged) endIfSilent(SILENT_MS);
    else if (answered && !any) endIfSilent(ATTACH_SILENT_MS);
  }, CHECK_MS);
  return {
    heard: (ping) => {
      heardAt = Date.now();
      any = true;
      pinged ||= ping;
    },
    endIfSilent,
    get ended() {
      return ended;
    },
    stop: () => clearInterval(timer),
  };
}

/* A read's limit is on silence, not on its length: so long to the answer,
 * then so long between two pieces of it, however many there are. */
export const ANSWER_MS = 30_000;
/* Where the server has work of its own first: asking model servers, drawing
 * pages, counting files. */
export const SLOW_ANSWER_MS = 120_000;
export const PIECE_MS = 30_000;

export class Patience {
  private readonly controller = new AbortController();
  private timer: ReturnType<typeof setTimeout> | undefined;
  private expired = false;

  constructor(
    answerMs: number,
    private readonly caller: AbortSignal | null | undefined,
  ) {
    if (caller?.aborted) this.controller.abort();
    caller?.addEventListener("abort", this.follow);
    this.wait(answerMs);
  }

  get signal(): AbortSignal {
    return this.controller.signal;
  }

  private readonly follow = (): void => this.controller.abort();

  private wait(ms: number): void {
    clearTimeout(this.timer);
    this.timer = setTimeout(() => {
      this.expired = true;
      this.controller.abort();
    }, ms);
  }

  /* The answer's text, piece by piece. */
  async text(response: Response): Promise<string> {
    this.wait(PIECE_MS);
    if (!response.body) return response.text();
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let text = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return text + decoder.decode();
      this.wait(PIECE_MS);
      text += decoder.decode(value, { stream: true });
    }
  }

  /* What a failure of the read was: given up here, it is the network's. */
  cause(failure: unknown): unknown {
    return this.expired ? new TypeError("the server didn't answer") : failure;
  }

  done(): void {
    clearTimeout(this.timer);
    this.caller?.removeEventListener("abort", this.follow);
  }
}
