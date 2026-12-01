import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createFarewellEnder, FAREWELL_CAP_MS, FAREWELL_TAIL_MS } from "./end-call-farewell";

function setup() {
  const onEnd = vi.fn();
  const ender = createFarewellEnder({ onEnd });
  return { onEnd, ender };
}

describe("createFarewellEnder", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("does not end at 3 s while the goodbye is still playing", () => {
    const { onEnd, ender } = setup();
    ender.start();
    ender.handleEvent("response.created");
    ender.handleEvent("output_audio_buffer.started");
    vi.advanceTimersByTime(3500);
    expect(onEnd).not.toHaveBeenCalled();
  });

  it("ends a tail after the goodbye is done and its audio has stopped", () => {
    const { onEnd, ender } = setup();
    ender.start();
    ender.handleEvent("response.created");
    ender.handleEvent("output_audio_buffer.started");
    ender.handleEvent("response.done");
    vi.advanceTimersByTime(5000);
    expect(onEnd).not.toHaveBeenCalled(); // done, but still playing
    ender.handleEvent("output_audio_buffer.stopped");
    vi.advanceTimersByTime(FAREWELL_TAIL_MS - 1);
    expect(onEnd).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(onEnd).toHaveBeenCalledTimes(1);
    expect(onEnd).toHaveBeenCalledWith("farewell_played");
  });

  it("ends after a tail when the audio stopped before the response was done", () => {
    const { onEnd, ender } = setup();
    ender.start();
    ender.handleEvent("response.created");
    ender.handleEvent("output_audio_buffer.started");
    ender.handleEvent("output_audio_buffer.stopped");
    expect(onEnd).not.toHaveBeenCalled();
    ender.handleEvent("response.done");
    vi.advanceTimersByTime(FAREWELL_TAIL_MS);
    expect(onEnd).toHaveBeenCalledWith("farewell_played");
  });

  it("ignores the end of the response that called the tool", () => {
    const { onEnd, ender } = setup();
    ender.start();
    ender.handleEvent("response.done"); // not the goodbye: no response.created since start
    vi.advanceTimersByTime(FAREWELL_TAIL_MS * 2);
    expect(onEnd).not.toHaveBeenCalled();
  });

  it("ends at the cap when the goodbye never comes", () => {
    const { onEnd, ender } = setup();
    ender.start();
    vi.advanceTimersByTime(FAREWELL_CAP_MS + FAREWELL_TAIL_MS - 1);
    expect(onEnd).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(onEnd).toHaveBeenCalledWith("timeout");
  });

  it("ends at the cap when the audio never reports stopping", () => {
    const { onEnd, ender } = setup();
    ender.start();
    ender.handleEvent("response.created");
    ender.handleEvent("output_audio_buffer.started");
    ender.handleEvent("response.done");
    vi.advanceTimersByTime(FAREWELL_CAP_MS + FAREWELL_TAIL_MS);
    expect(onEnd).toHaveBeenCalledWith("timeout");
  });

  it("ends at once when the caller speaks over the goodbye", () => {
    const { onEnd, ender } = setup();
    ender.start();
    ender.handleEvent("response.created");
    ender.handleEvent("output_audio_buffer.started");
    ender.handleEvent("input_audio_buffer.speech_started");
    expect(onEnd).toHaveBeenCalledWith("caller_spoke");
  });

  it("ends only once", () => {
    const { onEnd, ender } = setup();
    ender.start();
    ender.handleEvent("input_audio_buffer.speech_started");
    ender.handleEvent("input_audio_buffer.speech_started");
    vi.advanceTimersByTime(FAREWELL_CAP_MS * 2);
    expect(onEnd).toHaveBeenCalledTimes(1);
  });

  it("does nothing before start, and nothing after cancel (the user hung up)", () => {
    const { onEnd, ender } = setup();
    ender.handleEvent("input_audio_buffer.speech_started");
    ender.start();
    ender.cancel();
    ender.handleEvent("input_audio_buffer.speech_started");
    vi.advanceTimersByTime(FAREWELL_CAP_MS * 2);
    expect(onEnd).not.toHaveBeenCalled();
  });
});
