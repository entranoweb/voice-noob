/**
 * The delete-all-data panel says what happened: a failure is reported, and what the
 * erasure could not reach is listed (the backend's `complete` / `not_erased_here`).
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { http, HttpResponse } from "msw";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, server } from "@/test/test-utils";
import { CompliancePanel } from "../compliance-panel";

const toasts = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  warning: vi.fn(),
  info: vi.fn(),
}));
vi.mock("sonner", () => ({ toast: toasts }));

const API = "http://localhost:8000";

const section = { completed: 1, total: 1, percentage: 100, checks: [] };

function serve(deleteHandler: () => Response) {
  server.use(
    http.get(`${API}/api/v1/compliance/status`, () =>
      HttpResponse.json({ gdpr: section, ccpa: section })
    ),
    http.get(`${API}/api/v1/compliance/privacy-settings`, () =>
      HttpResponse.json({
        privacy_policy_url: null,
        privacy_policy_accepted_at: null,
        data_retention_days: 30,
        openai_dpa_signed: false,
        openai_dpa_signed_at: null,
        telnyx_dpa_signed: false,
        telnyx_dpa_signed_at: null,
        deepgram_dpa_signed: false,
        deepgram_dpa_signed_at: null,
        elevenlabs_dpa_signed: false,
        elevenlabs_dpa_signed_at: null,
        ccpa_opt_out: false,
        ccpa_opt_out_at: null,
        last_data_export_at: null,
      })
    ),
    http.delete(`${API}/api/v1/compliance/data`, deleteHandler)
  );
}

async function deleteEverything() {
  render(<CompliancePanel open onOpenChange={vi.fn()} />);
  await userEvent.type(await screen.findByPlaceholderText("Type DELETE to confirm"), "DELETE");
  await userEvent.click(screen.getByRole("button", { name: "Delete All Data" }));
}

beforeEach(() => {
  Object.values(toasts).forEach((fn) => fn.mockClear());
});

describe("delete all data", () => {
  it("reports a failure instead of swallowing it", async () => {
    serve(() => HttpResponse.json({ detail: "database busy" }, { status: 500 }));

    await deleteEverything();

    await waitFor(() => expect(toasts.error).toHaveBeenCalled());
    expect(String(toasts.error.mock.calls[0]?.[0])).toContain("Could not delete your data");
    expect(toasts.success).not.toHaveBeenCalled();
  });

  it("lists what was not erased when the deletion is incomplete", async () => {
    serve(() =>
      HttpResponse.json({
        deleted_counts: { agents: 2 },
        deleted_at: "2026-12-01T10:00:00Z",
        complete: false,
        not_erased_here: [{ provider: "telnyx", provider_call_id: "call-abc" }],
      })
    );

    await deleteEverything();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("telnyx");
    expect(alert).toHaveTextContent("call-abc");
    expect(toasts.warning).toHaveBeenCalled();
    expect(toasts.success).not.toHaveBeenCalled();
  });

  it("says so when everything was erased", async () => {
    serve(() =>
      HttpResponse.json({
        deleted_counts: { agents: 2 },
        deleted_at: "2026-12-01T10:00:00Z",
        complete: true,
        not_erased_here: [],
      })
    );

    await deleteEverything();

    expect(await screen.findByRole("status")).toHaveTextContent("Nothing is held elsewhere");
    expect(toasts.success).toHaveBeenCalled();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
