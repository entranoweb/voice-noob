import { describe, expect, it } from "vitest";
import { CompletedToolCalls } from "./completed-tool-calls";

const argsDone = (call_id: string, response_id = "resp_1") => ({
  type: "response.function_call_arguments.done",
  response_id,
  call_id,
  name: "send_sms",
  arguments: "{}",
});

const responseDone = (status: string, id = "resp_1", extra: Record<string, unknown> = {}) => ({
  type: "response.done",
  response: { id, status, output: [], ...extra },
});

describe("CompletedToolCalls", () => {
  it("holds a call until its response completes", () => {
    const calls = new CompletedToolCalls();
    expect(calls.hold(argsDone("c1"))).toBeNull();
    expect(calls.pending).toBe(1);
    const { run, dropped } = calls.settle(responseDone("completed"));
    expect(run.map((c) => c.call_id)).toEqual(["c1"]);
    expect(dropped).toEqual([]);
    expect(calls.pending).toBe(0);
  });

  it.each(["cancelled", "incomplete", "failed"])(
    "drops a call from a %s response with the reason",
    (status) => {
      const calls = new CompletedToolCalls();
      calls.hold(argsDone("c1"));
      const { run, dropped } = calls.settle(
        responseDone(status, "resp_1", { status_details: { reason: "turn_detected" } })
      );
      expect(run).toEqual([]);
      expect(dropped).toHaveLength(1);
      expect(dropped[0]?.call.call_id).toBe("c1");
      expect(dropped[0]?.reason).toBe(`response_${status}:turn_detected`);
    }
  );

  it("only releases the calls of the response that finished", () => {
    const calls = new CompletedToolCalls();
    calls.hold(argsDone("c1", "resp_1"));
    calls.hold(argsDone("c2", "resp_2"));
    const first = calls.settle(responseDone("cancelled", "resp_1"));
    expect(first.dropped.map((d) => d.call.call_id)).toEqual(["c1"]);
    const second = calls.settle(responseDone("completed", "resp_2"));
    expect(second.run.map((c) => c.call_id)).toEqual(["c2"]);
  });

  it("never runs a call twice", () => {
    const calls = new CompletedToolCalls();
    calls.hold(argsDone("c1"));
    calls.hold(argsDone("c1"));
    expect(calls.settle(responseDone("completed")).run).toHaveLength(1);
    calls.hold(argsDone("c1"));
    expect(calls.settle(responseDone("completed")).run).toHaveLength(0);
  });

  it("drops a call whose own output item is incomplete", () => {
    const calls = new CompletedToolCalls();
    calls.hold(argsDone("c1"));
    const { run, dropped } = calls.settle(
      responseDone("completed", "resp_1", {
        output: [{ type: "function_call", call_id: "c1", status: "incomplete" }],
      })
    );
    expect(run).toEqual([]);
    expect(dropped[0]?.reason).toBe("item_incomplete");
  });

  it("hands back a call that carries no response id to be run as before", () => {
    const calls = new CompletedToolCalls();
    const direct = calls.hold({ ...argsDone("c1"), response_id: undefined });
    expect(direct?.call_id).toBe("c1");
    expect(calls.pending).toBe(0);
  });

  it("forgets what is held on teardown, and a later response.done runs nothing", () => {
    const calls = new CompletedToolCalls();
    calls.hold(argsDone("c1"));
    expect(calls.clear().map((c) => c.call_id)).toEqual(["c1"]);
    expect(calls.pending).toBe(0);
    expect(calls.settle(responseDone("completed")).run).toEqual([]);
  });
});
