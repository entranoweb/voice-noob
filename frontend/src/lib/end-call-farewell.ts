/**
 * Ending a WebRTC voice session after the agent's `end_call` tool.
 *
 * The page used to end the session a fixed 3 s after the tool result, whether the
 * goodbye had finished or not (cut off when long, a dead wait when short, and
 * deaf to the caller speaking). This waits for what actually happens, on the data
 * channel the provider sends events over:
 *
 *   1. the goodbye response (the first `response.created` after `start()`)
 *      reaches `response.done`;
 *   2. the remote audio finishes playing: `output_audio_buffer.stopped` (also
 *      `.cleared`, when it is cut off). These are the Realtime WebRTC server
 *      events `output_audio_buffer.started | stopped | cleared`, listed in the
 *      installed openai Python SDK's `types/realtime/realtime_server_event.py`;
 *   3. a short tail, then `onEnd` runs.
 *
 * Bounds, as on the phone path (backend `CALL_FAREWELL_TIMEOUT_S`, default 8 s):
 * the whole wait is capped at `capMs` + `tailMs`, and the caller speaking over
 * the goodbye (`input_audio_buffer.speech_started`) ends it at once, as does the
 * user pressing hang up (`cancel()` stops the wait; the page ends the session).
 */

export const FAREWELL_CAP_MS = 8000;
export const FAREWELL_TAIL_MS = 800;

export interface FarewellEnder {
  /** The end_call result is in and the goodbye is about to be asked for. */
  start: () => void;
  /** Feed every data-channel event type through here. */
  handleEvent: (type: string) => void;
  /** Stop waiting without calling `onEnd` (the user hung up). */
  cancel: () => void;
}

export interface FarewellOptions {
  onEnd: (why: FarewellEndReason) => void;
  capMs?: number;
  tailMs?: number;
}

export type FarewellEndReason = "farewell_played" | "caller_spoke" | "timeout";

export function createFarewellEnder(options: FarewellOptions): FarewellEnder {
  const capMs = options.capMs ?? FAREWELL_CAP_MS;
  const tailMs = options.tailMs ?? FAREWELL_TAIL_MS;

  let waiting = false;
  let finished = false;
  let goodbyeActive = false;
  let goodbyeDone = false;
  let playing = false;
  let capTimer: ReturnType<typeof setTimeout> | null = null;
  let tailTimer: ReturnType<typeof setTimeout> | null = null;

  const stopTimers = () => {
    if (capTimer) clearTimeout(capTimer);
    if (tailTimer) clearTimeout(tailTimer);
    capTimer = null;
    tailTimer = null;
  };

  const end = (why: FarewellEndReason) => {
    if (finished) return;
    finished = true;
    waiting = false;
    stopTimers();
    options.onEnd(why);
  };

  const maybeFinish = () => {
    if (!waiting || !goodbyeDone || playing || tailTimer) return;
    tailTimer = setTimeout(() => end("farewell_played"), tailMs);
  };

  return {
    start() {
      if (waiting || finished) return;
      waiting = true;
      capTimer = setTimeout(() => end("timeout"), capMs + tailMs);
    },
    handleEvent(type) {
      if (!waiting) return;
      switch (type) {
        case "response.created":
          if (!goodbyeActive && !goodbyeDone) goodbyeActive = true;
          break;
        case "response.done":
          if (goodbyeActive) {
            goodbyeActive = false;
            goodbyeDone = true;
            maybeFinish();
          }
          break;
        case "output_audio_buffer.started":
          playing = true;
          break;
        case "output_audio_buffer.stopped":
        case "output_audio_buffer.cleared":
          playing = false;
          maybeFinish();
          break;
        case "input_audio_buffer.speech_started":
          end("caller_spoke");
          break;
      }
    },
    cancel() {
      waiting = false;
      finished = true;
      stopTimers();
    },
  };
}
