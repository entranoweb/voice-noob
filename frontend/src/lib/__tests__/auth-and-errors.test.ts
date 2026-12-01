import { describe, it, expect } from "vitest";
import { formatApiError } from "../api-errors";
import { safeNextPath } from "../auth-session";
import { tierToSend } from "../agent-tiers";

describe("formatApiError", () => {
  it("passes a string through", () => {
    expect(formatApiError("Nope", "fallback")).toBe("Nope");
  });
  it("joins validation entries with their field", () => {
    expect(
      formatApiError(
        [
          { loc: ["body", "email"], msg: "bad email", type: "value_error" },
          { loc: ["body", "password"], msg: "too short", type: "string_too_short" },
        ],
        "fallback"
      )
    ).toBe("email: bad email; password: too short");
  });
  it("falls back for anything else", () => {
    expect(formatApiError(undefined, "fallback")).toBe("fallback");
    expect(formatApiError({ foo: 1 }, "fallback")).toBe("fallback");
    expect(formatApiError([], "fallback")).toBe("fallback");
  });
});

describe("safeNextPath", () => {
  it("accepts same-origin paths and returns path, query and hash", () => {
    expect(safeNextPath("/dashboard/calls?page=2")).toBe("/dashboard/calls?page=2");
    expect(safeNextPath("/dashboard/calls?page=2#top")).toBe("/dashboard/calls?page=2#top");
  });
  it.each([
    "/\t/evil.example",
    "/\n/evil.example",
    "/\r/evil.example",
    "/%09/evil.example",
    "/%0a/evil.example",
    "/%0d/evil.example",
    "\t//evil.example",
    "/\t\\evil.example",
    "//evil.example",
    "https://evil.example",
    "/\\evil.example",
    "/login",
    "/login?x=1",
    "",
    null,
  ])("rejects %j", (value) => {
    expect(safeNextPath(value)).toBeNull();
  });
});

describe("tierToSend", () => {
  it("sends nothing when the tier did not change", () => {
    expect(tierToSend("premium-mini", "premium-mini")).toBeUndefined();
    expect(tierToSend("balanced", "balanced")).toBeUndefined();
  });
  it("sends a changed engine tier", () => {
    expect(tierToSend("balanced", "premium")).toBe("premium");
    expect(tierToSend("premium", "premium-mini")).toBe("premium-mini");
  });
  it("never sends a tier without an engine", () => {
    expect(tierToSend("premium", "balanced")).toBeUndefined();
  });
});

describe("formatApiError with a phone-number validation error", () => {
  it("shows the message of a 422 detail list, not [object Object]", () => {
    const detail = [
      {
        type: "phone_number_no_plus",
        loc: ["body", "to_number"],
        msg: "Use international format with a leading + and country code, e.g. +447700900123",
        input: "15551234567",
      },
    ];
    const text = formatApiError(detail, "Failed to initiate call");
    expect(text).toBe(
      "to_number: Use international format with a leading + and country code, e.g. +447700900123"
    );
    expect(text).not.toContain("[object Object]");
  });
});
