import { describe, expect, it } from "vitest";

import {
  buildContentSecurityPolicy,
  cspModeFrom,
  cspResponseHeaders,
  isEmbedPage,
  newNonce,
  originOf,
} from "./content-security-policy";

const directive = (policy: string, name: string): string =>
  policy.split("; ").find((d) => d.startsWith(`${name} `)) ?? "";

const build = (over: Partial<Parameters<typeof buildContentSecurityPolicy>[0]> = {}): string =>
  buildContentSecurityPolicy({
    nonce: "abc123",
    production: true,
    apiUrl: "https://api.example.test",
    ...over,
  });

describe("buildContentSecurityPolicy", () => {
  it("puts the nonce and strict-dynamic in script-src, with no unsafe-inline", () => {
    const script = directive(build(), "script-src");
    expect(script).toContain("'nonce-abc123'");
    expect(script).toContain("'strict-dynamic'");
    expect(script).not.toContain("'unsafe-inline'");
    expect(script).not.toContain("'unsafe-eval'");
  });

  it("allows eval only outside production", () => {
    expect(directive(build({ production: false }), "script-src")).toContain("'unsafe-eval'");
  });

  it("derives connect-src from the configured API and websocket URLs", () => {
    const connect = directive(build({ wsUrl: "wss://rt.example.test/ws" }), "connect-src");
    expect(connect).toContain("https://api.example.test");
    expect(connect).toContain("wss://api.example.test");
    expect(connect).toContain("wss://rt.example.test");
    expect(connect).toContain("https://api.openai.com");
    expect(connect).not.toMatch(/ https: | wss: /);
  });

  it("maps an http API to ws and ignores unset or invalid URLs", () => {
    expect(directive(build({ apiUrl: "http://backend:8000" }), "connect-src")).toContain(
      "ws://backend:8000"
    );
    expect(directive(build({ apiUrl: undefined }), "connect-src")).toBe(
      "connect-src 'self' https://api.openai.com"
    );
    expect(originOf("not a url")).toBeNull();
    expect(originOf("javascript:alert(1)")).toBeNull();
  });

  it("forbids framing by default and uses the given frame-ancestors for the embed page", () => {
    expect(directive(build(), "frame-ancestors")).toBe("frame-ancestors 'none'");
    expect(
      directive(build({ frameAncestors: "https://customer.example.test" }), "frame-ancestors")
    ).toBe("frame-ancestors https://customer.example.test");
  });

  it("keeps the other lockdown directives", () => {
    const policy = build();
    expect(policy).toContain("object-src 'none'");
    expect(policy).toContain("base-uri 'self'");
    expect(policy).toContain("form-action 'self'");
  });
});

describe("nonce and routes", () => {
  it("issues a different nonce every time", () => {
    expect(newNonce()).not.toBe(newNonce());
  });

  it("treats only /embed/:publicId as the framable widget page", () => {
    expect(isEmbedPage("/embed/abc123")).toBe(true);
    expect(isEmbedPage("/embed/abc123/preview")).toBe(false);
    expect(isEmbedPage("/dashboard")).toBe(false);
    expect(isEmbedPage("/embedding")).toBe(false);
  });
});

describe("CSP_MODE", () => {
  it("defaults to enforce and only report-only switches it", () => {
    expect(cspModeFrom(undefined)).toBe("enforce");
    expect(cspModeFrom("")).toBe("enforce");
    expect(cspModeFrom("enforce")).toBe("enforce");
    expect(cspModeFrom("bogus")).toBe("enforce");
    expect(cspModeFrom(" Report-Only ")).toBe("report-only");
  });

  it("enforce sends one Content-Security-Policy with the full policy", () => {
    const policy = build();
    expect(cspResponseHeaders("enforce", policy, "'none'")).toEqual([
      ["Content-Security-Policy", policy],
    ]);
  });

  it("report-only sends the same policy under the report-only name, framing still enforced", () => {
    const policy = build({ frameAncestors: "https://customer.example.test" });
    const headers = cspResponseHeaders("report-only", policy, "https://customer.example.test");
    expect(headers[0]).toEqual(["Content-Security-Policy-Report-Only", policy]);
    expect(headers[1]).toEqual([
      "Content-Security-Policy",
      "frame-ancestors https://customer.example.test",
    ]);
  });
});
