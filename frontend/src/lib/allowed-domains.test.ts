import { describe, it, expect } from "vitest";

import { addDomain, parseAllowedDomain } from "./allowed-domains";

describe("parseAllowedDomain", () => {
  it.each([
    ["shop.example.com", "shop.example.com"],
    ["  Shop.Example.COM ", "shop.example.com"],
    ["https://shop.example.com/", "shop.example.com"],
    ["http://localhost", "localhost"],
    ["*.example.com", "*.example.com"],
  ])("accepts %s", (input, expected) => {
    expect(parseAllowedDomain(input)).toEqual({ ok: true, domain: expected });
  });

  it.each([
    "",
    "*",
    "*.com",
    "shop.*.example.com",
    "example.com:8443",
    "https://example.com/path",
    "ftp://example.com",
    "a b.com",
    "user@example.com",
    "exa_mple.com",
    "-bad.example.com",
  ])("rejects %j", (input) => {
    expect(parseAllowedDomain(input).ok).toBe(false);
  });
});

describe("addDomain", () => {
  it("does not duplicate", () => {
    expect(addDomain(["a.com"], "a.com")).toEqual(["a.com"]);
    expect(addDomain(["a.com"], "b.com")).toEqual(["a.com", "b.com"]);
  });
});
