/**
 * The real AuthProvider (the global setup replaces it with a stub).
 */
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { renderHook, act, waitFor } from "@testing-library/react";

const nav = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));
vi.mock("next/navigation", () => ({
  useRouter: () => nav,
  usePathname: () => "/dashboard",
}));
vi.unmock("@/hooks/use-auth");

import { AuthProvider, useAuth } from "../use-auth";

function wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  localStorage.clear();
  nav.push.mockClear();
  nav.replace.mockClear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("register / login errors", () => {
  it("renders a FastAPI 422 detail list as text, not [object Object]", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        json(422, {
          detail: [
            {
              type: "value_error",
              loc: ["body", "email"],
              msg: "value is not a valid email address",
              input: "a@b.invalid",
            },
          ],
        })
      )
    );
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    let message = "";
    await act(async () => {
      try {
        await result.current.register("a@b.invalid", "name", "password123");
      } catch (e) {
        message = (e as Error).message;
      }
    });

    expect(message).not.toContain("[object Object]");
    expect(message).toContain("email");
    expect(message).toContain("value is not a valid email address");
  });

  it("still shows a plain string detail", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json(401, { detail: "Incorrect email or password" }))
    );
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    let message = "";
    await act(async () => {
      try {
        await result.current.login("a@example.com", "x");
      } catch (e) {
        message = (e as Error).message;
      }
    });
    expect(message).toBe("Incorrect email or password");
  });
});

describe("restoring a session", () => {
  it("keeps the token when the server cannot be reached", async () => {
    localStorage.setItem("access_token", "tok");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("Failed to fetch");
      })
    );
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(localStorage.getItem("access_token")).toBe("tok");
    expect(result.current.token).toBe("tok");
  });

  it("keeps the token on a server error", async () => {
    localStorage.setItem("access_token", "tok");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json(503, { detail: "down" }))
    );
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(localStorage.getItem("access_token")).toBe("tok");
  });

  it("drops the token when the server says it is not valid", async () => {
    localStorage.setItem("access_token", "tok");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json(401, { detail: "Could not validate credentials" }))
    );
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(localStorage.getItem("access_token")).toBeNull();
    expect(result.current.token).toBeNull();
  });
});
