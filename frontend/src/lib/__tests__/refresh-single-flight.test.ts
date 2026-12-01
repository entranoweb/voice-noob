/**
 * The access token lasts minutes. A 401 means "ask for another once", never "log out",
 * and a burst of 401s must share one refresh: the server rotates the cookie on use.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { authFetch, refreshAccessToken } from "../auth-session";
import { api } from "../api";

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** A fake API: `/auth/refresh` hands out `fresh` once, other paths want `Bearer fresh`. */
function installApi(refresh: () => Promise<Response>) {
  const calls: Array<{ url: string; auth: string | null }> = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const headers = new Headers(init?.headers);
    calls.push({ url, auth: headers.get("authorization") });
    if (url.endsWith("/api/v1/auth/refresh")) return refresh();
    return headers.get("authorization") === "Bearer fresh"
      ? json(200, { ok: true })
      : json(401, { detail: "expired" });
  });
  vi.stubGlobal("fetch", fetchMock);
  return { calls, fetchMock };
}

const refreshCalls = (calls: Array<{ url: string }>) =>
  calls.filter((c) => c.url.endsWith("/auth/refresh")).length;

beforeEach(() => {
  localStorage.setItem("access_token", "stale");
  window.location.href = "http://localhost:3000/dashboard/calls";
  window.location.pathname = "/dashboard/calls";
  window.location.search = "";
  vi.spyOn(console, "error").mockImplementation(() => undefined);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("refreshAccessToken", () => {
  it("shares one request between concurrent callers", async () => {
    const { calls } = installApi(async () => json(200, { access_token: "fresh" }));

    const results = await Promise.all([
      refreshAccessToken(),
      refreshAccessToken(),
      refreshAccessToken(),
    ]);

    expect(results).toEqual(["ok", "ok", "ok"]);
    expect(refreshCalls(calls)).toBe(1);
    expect(localStorage.getItem("access_token")).toBe("fresh");
  });

  it("sends the cookie along, and can run again once the first has settled", async () => {
    const { fetchMock } = installApi(async () => json(200, { access_token: "fresh" }));
    await refreshAccessToken();
    await refreshAccessToken();
    const init = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect(init.credentials).toBe("include");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("a refresh that lost a race with another tab", () => {
  it("asks again once after a 409 and uses the answer", async () => {
    let n = 0;
    const { calls } = installApi(async () => {
      n += 1;
      return n === 1
        ? json(409, { detail: "Refresh in progress" })
        : json(200, { access_token: "fresh" });
    });

    expect(await refreshAccessToken()).toBe("ok");

    expect(refreshCalls(calls)).toBe(2);
    expect(localStorage.getItem("access_token")).toBe("fresh");
  });

  it("gives up after a second 409 without logging out", async () => {
    const { calls } = installApi(async () => json(409, { detail: "Refresh in progress" }));

    expect(await refreshAccessToken()).toBe("unavailable");

    expect(refreshCalls(calls)).toBe(2);
    expect(localStorage.getItem("access_token")).toBe("stale");
  });
});

describe("a 401 on an ordinary request", () => {
  it("fetch clients: five parallel 401s cause one refresh and each request is repeated once", async () => {
    const { calls } = installApi(async () => json(200, { access_token: "fresh" }));

    const responses = await Promise.all(
      Array.from({ length: 5 }, () =>
        authFetch("http://localhost:8000/api/v1/agents", {
          headers: { Authorization: "Bearer stale" }, // callers pass the old header in
        })
      )
    );

    expect(responses.map((r) => r.status)).toEqual([200, 200, 200, 200, 200]);
    expect(refreshCalls(calls)).toBe(1);
    expect(calls.filter((c) => c.url.endsWith("/agents")).length).toBe(10);
    expect(window.location.href).toBe("http://localhost:3000/dashboard/calls");
  });

  it("axios client: refreshes once and repeats the request with the new token", async () => {
    let refreshes = 0;
    const adapter = vi.fn(async (config: { headers: Record<string, string>; url?: string }) => {
      const auth = String(config.headers.Authorization ?? "");
      const ok = auth === "Bearer fresh";
      const response = {
        data: {},
        status: ok ? 200 : 401,
        statusText: "",
        headers: {},
        config,
      };
      if (ok) return response;
      throw Object.assign(new Error("401"), { response, config, isAxiosError: true });
    });
    installApi(async () => {
      refreshes += 1;
      return json(200, { access_token: "fresh" });
    });

    const response = await api.get("/api/v1/agents", { adapter: adapter as never });

    expect(response.status).toBe(200);
    expect(refreshes).toBe(1);
    expect(adapter).toHaveBeenCalledTimes(2);
  });

  it("goes to login only when the refresh is refused", async () => {
    installApi(async () => json(401, { detail: "Session expired" }));

    const response = await authFetch("http://localhost:8000/api/v1/agents");

    expect(response.status).toBe(401);
    expect(localStorage.getItem("access_token")).toBeNull();
    expect(window.location.href).toBe(`/login?next=${encodeURIComponent("/dashboard/calls")}`);
  });

  it("stays signed in when the refresh could not be asked (API down)", async () => {
    installApi(async () => {
      throw new TypeError("network down");
    });

    const response = await authFetch("http://localhost:8000/api/v1/agents");

    expect(response.status).toBe(401);
    expect(localStorage.getItem("access_token")).toBe("stale");
    expect(window.location.href).toBe("http://localhost:3000/dashboard/calls");
  });

  it("repeats a request at most once", async () => {
    const { calls } = installApi(async () => json(200, { access_token: "still-wrong" }));

    const response = await authFetch("http://localhost:8000/api/v1/agents");

    expect(response.status).toBe(401);
    expect(calls.filter((c) => c.url.endsWith("/agents")).length).toBe(2);
    expect(refreshCalls(calls)).toBe(1);
  });
});
