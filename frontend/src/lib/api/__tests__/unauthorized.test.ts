/**
 * Every API client treats a 401 the same way: forget the token and go to the login
 * page, remembering where the user was.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { fetchAgents } from "../agents";
import { fetchSettings } from "../settings";
import { listCalls } from "../calls";
import { listPhoneNumbers } from "../phone-numbers";
import { getQAStatus } from "../qa";
import { listPhoneNumbers as listTelephonyNumbers } from "../telephony";

function unauthorized(): Response {
  return new Response(JSON.stringify({ detail: "Could not validate credentials" }), {
    status: 401,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  localStorage.setItem("access_token", "expired");
  window.location.href = "http://localhost:3000/dashboard/calls";
  window.location.pathname = "/dashboard/calls";
  window.location.search = "?page=2";
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => unauthorized())
  );
  vi.spyOn(console, "error").mockImplementation(() => undefined);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  window.location.pathname = "/";
  window.location.search = "";
});

const clients: Array<[string, () => Promise<unknown>]> = [
  ["agents", () => fetchAgents()],
  ["settings", () => fetchSettings()],
  ["calls", () => listCalls()],
  ["phone-numbers", () => listPhoneNumbers()],
  ["qa", () => getQAStatus()],
  ["telephony", () => listTelephonyNumbers("telnyx", "ws-1")],
];

describe("a 401 from a fetch-based client", () => {
  it.each(clients)(
    "%s: clears the token and redirects to login with the return path",
    async (_n, call) => {
      await call().catch(() => undefined);

      expect(localStorage.getItem("access_token")).toBeNull();
      expect(window.location.href).toBe(
        `/login?next=${encodeURIComponent("/dashboard/calls?page=2")}`
      );
    }
  );
});
