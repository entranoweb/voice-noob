import { afterEach, describe, expect, it, vi } from "vitest";

import { embedTokenHeaders, endEmbedLease } from "./embed-token-request";

describe("embedTokenHeaders", () => {
  it("sends the session token when the widget holds one", () => {
    const headers = embedTokenHeaders("abc.def", "https://shop.example.com", {});
    expect(headers["X-Embed-Session"]).toBe("abc.def");
    expect(headers.Origin).toBe("https://shop.example.com");
  });

  it("sends no session header for a first session", () => {
    const headers = embedTokenHeaders("", "https://shop.example.com", {});
    expect("X-Embed-Session" in headers).toBe(false);
  });

  it("keeps the parent origin header", () => {
    const headers = embedTokenHeaders("t", "https://a.example", {
      "X-Embed-Parent-Origin": "https://b.example",
    });
    expect(headers["X-Embed-Parent-Origin"]).toBe("https://b.example");
  });
});

describe("endEmbedLease", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("beacons the session token and parent site to the end route", () => {
    const sendBeacon = vi.fn().mockReturnValue(true);
    vi.stubGlobal("navigator", { sendBeacon });
    endEmbedLease("ag_1", "tok", { "X-Embed-Parent-Origin": "https://b.example" });
    expect(sendBeacon).toHaveBeenCalledTimes(1);
    expect(sendBeacon.mock.calls[0]?.[0]).toBe("/api/public/embed/ag_1/end");
  });

  it("does nothing without a session token", () => {
    const sendBeacon = vi.fn();
    vi.stubGlobal("navigator", { sendBeacon });
    endEmbedLease("ag_1", "", {});
    expect(sendBeacon).not.toHaveBeenCalled();
  });
});
