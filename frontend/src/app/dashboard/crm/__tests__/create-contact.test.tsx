import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@/test/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import CRMPage from "../page";
import { api } from "@/lib/api";

vi.mock("@/lib/api", () => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <CRMPage />
    </QueryClientProvider>
  );
}

async function fillRequiredAndSubmit() {
  fireEvent.click(screen.getByRole("button", { name: /Add Contact/i }));
  fireEvent.change(await screen.findByLabelText(/First Name/i), { target: { value: "Test" } });
  fireEvent.change(screen.getByLabelText(/Phone/i), { target: { value: "+447700900123" } });
  fireEvent.click(screen.getByRole("button", { name: /^(Create|Add|Save)/i }));
}

describe("CRM contact create", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.get).mockResolvedValue({ data: [] });
  });

  it("sends null, not an empty string, for blank optional fields", async () => {
    vi.mocked(api.post).mockResolvedValue({ data: { id: 1 } });
    renderPage();
    await fillRequiredAndSubmit();

    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const body = vi.mocked(api.post).mock.calls[0]?.[1] as Record<string, unknown>;
    expect(body.email).toBeNull();
    expect(body.last_name).toBeNull();
    expect(body.company_name).toBeNull();
    expect(body.tags).toBeNull();
    expect(body.notes).toBeNull();
    expect(body.workspace_id).toBeNull();
    expect(body.first_name).toBe("Test");
    expect(body.phone_number).toBe("+447700900123");
  });

  it("shows a backend validation error next to the field", async () => {
    vi.mocked(api.post).mockRejectedValue({
      response: {
        data: {
          detail: [{ loc: ["body", "phone_number"], msg: "Value error, bad number", type: "x" }],
        },
      },
    });
    renderPage();
    await fillRequiredAndSubmit();

    expect(await screen.findByText("Bad number")).toBeInTheDocument();
  });
});
