import { describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";

vi.mock("@/lib/embed-frame-policy", () => ({
  frameAncestorsFor: vi.fn(async () => "'self'"),
}));

import { proxy } from "./proxy";

function get(path: string, cookies: Record<string, string> = {}): NextRequest {
  const request = new NextRequest(`http://app.test${path}`);
  for (const [name, value] of Object.entries(cookies)) request.cookies.set(name, value);
  return request;
}

describe("dashboard gate", () => {
  it("sends a visitor with no session cookie to login, remembering the page", async () => {
    const response = await proxy(get("/dashboard/agents?tab=2"));
    expect(response.status).toBe(307);
    const location = new URL(response.headers.get("location") ?? "");
    expect(location.pathname).toBe("/login");
    expect(location.searchParams.get("next")).toBe("/dashboard/agents?tab=2");
  });

  it("gates the dashboard root as well", async () => {
    const response = await proxy(get("/dashboard"));
    expect(response.status).toBe(307);
  });

  it("lets a visitor with the session cookie through", async () => {
    const response = await proxy(get("/dashboard/agents", { synthiq_session: "1" }));
    expect(response.status).toBe(200);
    expect(response.headers.get("location")).toBeNull();
  });

  it("does not take another cookie for a session", async () => {
    const response = await proxy(get("/dashboard", { access_token: "x", other: "1" }));
    expect(response.status).toBe(307);
  });

  it("leaves the widget page public, with its frame policy", async () => {
    const response = await proxy(get("/embed/abc123"));
    expect(response.status).toBe(200);
    expect(response.headers.get("content-security-policy")).toBe("frame-ancestors 'self'");
  });
});

describe("matcher", async () => {
  const { config } = await import("./proxy");
  it("covers the dashboard root and everything under it", () => {
    expect(config.matcher).toEqual(
      expect.arrayContaining(["/dashboard", "/dashboard/:path*", "/embed/:publicId"])
    );
  });
});
