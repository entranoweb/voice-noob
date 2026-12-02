/**
 * Hold a Realtime function call until its response is known to have completed.
 *
 * `response.function_call_arguments.done` is also emitted when a response is
 * interrupted, incomplete or cancelled (OpenAI server-events reference), so a
 * caller talking over the model can produce one for a call the model never
 * finished deciding on. Running a tool on it can send an SMS or book an
 * appointment nobody asked for.
 *
 * The call is therefore held on that event and released by `response.done`:
 * only a response whose `status` is `completed` releases its calls. Any other
 * status drops them, and nothing is sent back for a dropped call: it never
 * completed, and a function_call_output claiming a result would be a claim
 * about something that did not happen. The model re-plans on the next turn.
 */

export interface HeldCall {
  call_id: string;
  name: string;
  arguments: string;
  response_id?: string;
}

export interface DroppedCall {
  call: HeldCall;
  reason: string;
}

interface RealtimeEvent {
  type?: string;
  response_id?: string;
  call_id?: string;
  name?: string;
  arguments?: string;
  response?: {
    id?: string;
    status?: string;
    status_details?: { reason?: string; type?: string };
    output?: { type?: string; call_id?: string; status?: string }[];
  };
}

export class CompletedToolCalls {
  private held = new Map<string, HeldCall>();
  private seen = new Set<string>();

  /**
   * Hold a call from a `response.function_call_arguments.done` event.
   * Returns the call if it cannot be tied to a response (no `response_id`; the
   * SDK types it as required, so the provider is not expected to omit it) and
   * so cannot be held: the caller runs it as before. Otherwise returns null.
   */
  hold(event: RealtimeEvent): HeldCall | null {
    const callId = event.call_id;
    if (!callId || this.seen.has(callId) || this.held.has(callId)) return null;
    if (!event.response_id) {
      this.seen.add(callId);
      return {
        call_id: callId,
        name: event.name ?? "",
        arguments: event.arguments ?? "",
      };
    }
    this.held.set(callId, {
      call_id: callId,
      name: event.name ?? "",
      arguments: event.arguments ?? "",
      response_id: event.response_id,
    });
    return null;
  }

  /**
   * Take a `response.done`: the held calls of that response that completed come
   * back to be run once; the rest are returned as dropped, with the reason.
   */
  settle(event: RealtimeEvent): { run: HeldCall[]; dropped: DroppedCall[] } {
    const response = event.response;
    const run: HeldCall[] = [];
    const dropped: DroppedCall[] = [];
    if (!response) return { run, dropped };
    const itemStatus = new Map<string, string | undefined>();
    for (const item of response.output ?? []) {
      if (item.call_id) itemStatus.set(item.call_id, item.status);
    }
    for (const [callId, call] of [...this.held]) {
      const belongs = response.id ? call.response_id === response.id : itemStatus.has(callId);
      if (!belongs) continue;
      this.held.delete(callId);
      const status = response.status;
      const item = itemStatus.get(callId);
      if (status === "completed" && (item === undefined || item === "completed")) {
        this.seen.add(callId);
        run.push(call);
      } else {
        const reason =
          status !== "completed"
            ? `response_${status ?? "unknown"}${
                response.status_details?.reason ? `:${response.status_details.reason}` : ""
              }`
            : `item_${item}`;
        dropped.push({ call, reason });
      }
    }
    return { run, dropped };
  }

  /** Calls still waiting for their response to finish. */
  get pending(): number {
    return this.held.size;
  }

  /** Teardown: forget everything held. Returns what was dropped. */
  clear(): HeldCall[] {
    const left = [...this.held.values()];
    this.held.clear();
    return left;
  }
}
