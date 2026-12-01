import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@/test/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { EmbedAgentDialog } from "./embed-agent-dialog";
import { api } from "@/lib/api";
import { updateEmbedSettings } from "@/lib/api/agents";
import type { Agent } from "@/lib/api/agents";

vi.mock("@/lib/api", () => ({ api: { get: vi.fn() } }));
vi.mock("@/lib/api/agents", () => ({ updateEmbedSettings: vi.fn() }));

const agent = { id: "a1", name: "Test Agent" } as Agent;

function settings(allowed: string[]) {
  return {
    data: {
      public_id: "ag_test123",
      embed_enabled: true,
      allowed_domains: allowed,
      embed_settings: {},
      script_tag: "",
      iframe_code: "",
    },
  };
}

async function openDialog(allowed: string[]) {
  vi.mocked(api.get).mockResolvedValue(settings(allowed));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <EmbedAgentDialog open onOpenChange={() => {}} agent={agent} />
    </QueryClientProvider>
  );
  // Settings are in a collapsible section.
  fireEvent.click(await screen.findByText("Deployment Settings"));
}

describe("EmbedAgentDialog allowed domains", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("says an empty list allows no other website, as the backend does", async () => {
    await openDialog([]);

    expect(await screen.findByText(/every other website is refused/i)).toBeInTheDocument();
    expect(screen.queryByText(/all domains allowed/i)).toBeNull();
    expect(screen.queryByText(/empty list allows all/i)).toBeNull();
  });

  it("saves a normalised domain through the embed settings API", async () => {
    vi.mocked(updateEmbedSettings).mockResolvedValue({} as never);
    await openDialog(["a.example.com"]);

    fireEvent.change(await screen.findByLabelText(/Allowed Domains/i), {
      target: { value: "https://Shop.Example.com/" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));

    await waitFor(() =>
      expect(updateEmbedSettings).toHaveBeenCalledWith("a1", {
        allowed_domains: ["a.example.com", "shop.example.com"],
      })
    );
  });

  it("refuses an invalid entry without calling the API", async () => {
    await openDialog([]);

    fireEvent.change(await screen.findByLabelText(/Allowed Domains/i), { target: { value: "*" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/wildcard/i);
    expect(updateEmbedSettings).not.toHaveBeenCalled();
  });

  it("removes a domain", async () => {
    vi.mocked(updateEmbedSettings).mockResolvedValue({} as never);
    await openDialog(["a.example.com", "b.example.com"]);

    fireEvent.click(await screen.findByRole("button", { name: "Remove a.example.com" }));

    await waitFor(() =>
      expect(updateEmbedSettings).toHaveBeenCalledWith("a1", { allowed_domains: ["b.example.com"] })
    );
  });
});

describe("EmbedAgentDialog legacy invalid domains", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("marks stored invalid entries and sends the rest back when one is removed", async () => {
    vi.mocked(updateEmbedSettings).mockResolvedValue({} as never);
    await openDialog(["https://old-a.example/x", "old-b.example:8443", "ok.example.com"]);

    await screen.findByRole("button", { name: "Remove https://old-a.example/x" });
    expect(screen.getAllByText(/invalid, remove it/)).toHaveLength(2);

    fireEvent.click(screen.getByRole("button", { name: "Remove https://old-a.example/x" }));

    await waitFor(() =>
      expect(updateEmbedSettings).toHaveBeenCalledWith("a1", {
        allowed_domains: ["old-b.example:8443", "ok.example.com"],
      })
    );
  });
});

describe("EmbedAgentDialog script tag", () => {
  it("leaves out position and theme unless the user overrides them", async () => {
    await openDialog([]);

    const tag = await screen.findByText(/<voice-agent/);
    expect(tag.textContent).toContain('agent-id="ag_test123"');
    expect(tag.textContent).not.toContain("position=");
    expect(tag.textContent).not.toContain("theme=");
  });
});
