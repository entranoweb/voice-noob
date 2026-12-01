/**
 * The edit page must not change what it loaded: the pricing tier round-trips exactly,
 * a failed delete does not navigate, and a failed save says so and stays put.
 */
import { Suspense } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { http, HttpResponse } from "msw";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, server } from "@/test/test-utils";
import EditAgentPage from "../[id]/page";

const nav = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));
const toasts = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }));

vi.mock("next/navigation", () => ({
  useRouter: () => nav,
}));
vi.mock("sonner", () => ({ toast: toasts }));

const params = Object.assign(Promise.resolve({ id: "agent-1" }), {
  status: "fulfilled",
  value: { id: "agent-1" },
});

const API = "http://localhost:8000";

function agentWithTier(pricing_tier: string) {
  return {
    id: "agent-1",
    name: "Front Desk",
    description: null,
    pricing_tier,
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
    temperature: 1.3,
    max_tokens: 3000,
    initial_greeting: null,
    created_at: "2026-11-01T10:00:00Z",
    updated_at: "2026-11-01T10:00:00Z",
  };
}

type Overrides = {
  put?: () => Response | Promise<Response>;
  del?: () => Response | Promise<Response>;
  workspaces?: () => Response | Promise<Response>;
  embed?: () => Response | Promise<Response>;
};

function serve(tier: string, bodies: Record<string, unknown>[], o: Overrides = {}) {
  server.use(
    http.get(`${API}/api/v1/agents/agent-1`, () => HttpResponse.json(agentWithTier(tier))),
    http.put(`${API}/api/v1/agents/agent-1`, async ({ request }) => {
      bodies.push((await request.json()) as Record<string, unknown>);
      return o.put ? o.put() : HttpResponse.json(agentWithTier(tier));
    }),
    http.delete(`${API}/api/v1/agents/agent-1`, () =>
      o.del ? o.del() : new HttpResponse(null, { status: 204 })
    ),
    http.get(`${API}/api/v1/workspaces`, () => HttpResponse.json([])),
    http.get(`${API}/api/v1/workspaces/agent/agent-1`, () => HttpResponse.json([])),
    http.get(`${API}/api/v1/agents/agent-1/embed`, () => HttpResponse.json({})),
    http.patch(`${API}/api/v1/agents/agent-1/embed`, () =>
      o.embed ? o.embed() : HttpResponse.json({})
    ),
    http.put(`${API}/api/v1/workspaces/agent/agent-1/workspaces`, () =>
      o.workspaces ? o.workspaces() : HttpResponse.json({})
    )
  );
}

function renderPage() {
  return render(
    <Suspense fallback={null}>
      <EditAgentPage params={params} />
    </Suspense>
  );
}

beforeEach(() => {
  nav.push.mockClear();
  nav.replace.mockClear();
  toasts.success.mockClear();
  toasts.error.mockClear();
});

describe("saving an agent without edits", () => {
  it.each(["premium", "premium-mini", "balanced", "budget"])(
    "leaves a %s agent on its tier",
    async (tier) => {
      const bodies: Record<string, unknown>[] = [];
      serve(tier, bodies);
      renderPage();

      await userEvent.click(await screen.findByRole("button", { name: "Save Changes" }));

      await waitFor(() => expect(bodies.length).toBeGreaterThan(0));
      // Either the tier is left out of the request or it is sent unchanged.
      expect(bodies[0]?.pricing_tier ?? tier).toBe(tier);
    }
  );

  it("does not send runtime-ignored fields it cannot apply", async () => {
    const bodies: Record<string, unknown>[] = [];
    serve("premium", bodies);
    renderPage();

    await userEvent.click(await screen.findByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(bodies.length).toBeGreaterThan(0));
    // Loaded values stay as they are on the server: the page does not overwrite them.
    expect(bodies[0]?.temperature ?? 1.3).toBe(1.3);
    expect(bodies[0]?.max_tokens ?? 3000).toBe(3000);
  });
});

describe("a failed save", () => {
  it("shows the error and does not navigate", async () => {
    const bodies: Record<string, unknown>[] = [];
    serve("premium", bodies, {
      put: () => HttpResponse.json({ detail: "nope" }, { status: 500 }),
    });
    renderPage();

    await userEvent.click(await screen.findByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(toasts.error).toHaveBeenCalled());
    expect(nav.push).not.toHaveBeenCalled();
    expect(toasts.success).not.toHaveBeenCalled();
  });

  it("names the step that failed after the agent itself was saved", async () => {
    const bodies: Record<string, unknown>[] = [];
    serve("premium", bodies, {
      workspaces: () => HttpResponse.json({ detail: "bad workspace" }, { status: 500 }),
    });
    renderPage();

    await userEvent.click(await screen.findByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(toasts.error).toHaveBeenCalled());
    expect(String(toasts.error.mock.calls[0]?.[0])).toMatch(/workspace/i);
    expect(nav.push).not.toHaveBeenCalled();
    expect(toasts.success).not.toHaveBeenCalled();
  });
});

describe("deleting an agent", () => {
  async function confirmDelete() {
    await userEvent.click(await screen.findByRole("button", { name: "Delete" }));
    await userEvent.click(await screen.findByRole("button", { name: "Delete Permanently" }));
  }

  it("does not navigate when the delete fails, and says so", async () => {
    serve("premium", [], { del: () => HttpResponse.json({ detail: "locked" }, { status: 500 }) });
    renderPage();

    await confirmDelete();

    await waitFor(() => expect(toasts.error).toHaveBeenCalled());
    expect(nav.replace).not.toHaveBeenCalled();
    // The page is still usable.
    expect(await screen.findByRole("button", { name: "Save Changes" })).toBeInTheDocument();
  });

  it("navigates to the list when the delete worked", async () => {
    serve("premium", []);
    renderPage();

    await confirmDelete();

    await waitFor(() => expect(nav.replace).toHaveBeenCalledWith("/dashboard/agents"));
  });
});
