/**
 * No recording is made of a call, so no agent form may offer a switch that says
 * it records. The transcript switch stays: transcripts are saved.
 */
import { Suspense } from "react";
import { describe, it, expect, vi } from "vitest";
import { http, HttpResponse } from "msw";
import userEvent from "@testing-library/user-event";
import { render, screen, server } from "@/test/test-utils";
import EditAgentPage from "../[id]/page";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));
vi.mock("sonner", () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
}));

const params = Object.assign(Promise.resolve({ id: "agent-1" }), {
  status: "fulfilled",
  value: { id: "agent-1" },
});

const API = "http://localhost:8000";

describe("agent form", () => {
  it("offers transcripts but no call-recording switch", async () => {
    server.use(
      http.get(`${API}/api/v1/agents/agent-1`, () =>
        HttpResponse.json({
          id: "agent-1",
          name: "Front Desk",
          description: null,
          pricing_tier: "premium",
          system_prompt: "Answer the phone politely.",
          language: "en-US",
          voice: "marin",
          enabled_tools: [],
          enabled_tool_ids: {},
          phone_number_id: null,
          enable_recording: false,
          enable_transcript: true,
          is_active: true,
          total_calls: 0,
          total_duration_seconds: 0,
          temperature: 0.7,
          max_tokens: 2000,
          initial_greeting: null,
          created_at: "2026-11-01T10:00:00Z",
          updated_at: "2026-11-01T10:00:00Z",
        })
      ),
      http.get(`${API}/api/v1/workspaces`, () => HttpResponse.json([])),
      http.get(`${API}/api/v1/workspaces/agent/agent-1`, () => HttpResponse.json([])),
      http.get(`${API}/api/v1/agents/agent-1/embed`, () => HttpResponse.json({}))
    );
    render(
      <Suspense fallback={null}>
        <EditAgentPage params={params} />
      </Suspense>
    );

    await userEvent.click(await screen.findByRole("tab", { name: "Advanced" }));

    expect(await screen.findByText("Enable Transcripts")).toBeInTheDocument();
    expect(screen.queryByText(/call recording/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/record all calls/i)).not.toBeInTheDocument();
  });
});
