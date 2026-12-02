import { describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";

vi.mock("@/lib/embed-frame-policy", () => ({
  frameAncestorsFor: vi.fn(async () => "'self'"),
}));

import { config, proxy } from "./proxy";

function get(path: string, cookies: Record<string, string> = {}): NextRequest {
  const request = new NextRequest(`http://app.test${path}`);
  for (const [name, value] of Object.entries(cookies)) request.cookies.set(name, value);
  return request;
}

function csp(response: Response): string {
  return (
    response.headers.get("content-security-policy") ??
    response.headers.get("content-security-policy-report-only") ??
    ""
  );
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

  it("does not gate a page that only starts with the same letters", async () => {
    const response = await proxy(get("/dashboards-are-public"));
    expect(response.status).toBe(200);
  });

  it("lets a visitor with the session cookie through, with the page policy", async () => {
    const response = await proxy(get("/dashboard/agents", { synthiq_session: "1" }));
    expect(response.status).toBe(200);
    expect(response.headers.get("location")).toBeNull();
    expect(csp(response)).toContain("frame-ancestors 'none'");
    expect(csp(response)).toMatch(/script-src [^;]*'nonce-/);
  });

  it("does not take another cookie for a session", async () => {
    const response = await proxy(get("/dashboard", { access_token: "x", other: "1" }));
    expect(response.status).toBe(307);
  });

  it("leaves the widget page public, with its per-agent frame policy", async () => {
    const response = await proxy(get("/embed/abc123"));
    expect(response.status).toBe(200);
    expect(response.headers.get("content-security-policy")).toContain("frame-ancestors 'self'");
  });

  it("leaves the login page public, with the page policy", async () => {
    const response = await proxy(get("/login"));
    expect(response.status).toBe(200);
    expect(csp(response)).toContain("frame-ancestors 'none'");
  });
});

describe("matcher", () => {
  const source = new RegExp(`^${config.matcher[0]?.source ?? ""}$`);
  it.each(["/dashboard", "/dashboard/agents", "/embed/abc123", "/login"])("runs on %s", (path) => {
    expect(source.test(path)).toBe(true);
  });
  it.each(["/api/v1/auth/refresh", "/_next/static/chunk.js", "/widget/embed.js"])(
    "does not run on %s",
    (path) => {
      expect(source.test(path)).toBe(false);
    }
  );
});
