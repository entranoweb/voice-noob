/**
 * One place that knows how the session token is stored and what a 401 means, shared by
 * the axios client (`lib/api.ts`), every fetch-based client in `lib/api/`, and the
 * auth provider. The access token is a 15-minute JWT in localStorage. The way to get
 * the next one is the httpOnly refresh cookie, which only `POST /auth/refresh` ever
 * receives; `refreshAccessToken` is the one place that calls it, so a burst of 401s
 * costs one refresh, not one each (the server rotates the cookie on every use, and a
 * second use of the old one would revoke the session).
 */

const TOKEN_KEY = "access_token";
const API_BASE = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";
/** Set by the API next to the refresh cookie. Holds no secret: it says "a session exists". */
export const SESSION_MARKER_COOKIE = "synthiq_session";

export function setAccessToken(token: string): void {
  try {
    localStorage.setItem(TOKEN_KEY, token);
  } catch {
    // Storage is unavailable; the session lasts until the page is closed.
  }
}

/** Whether the browser holds a session cookie (the refresh cookie itself is unreadable). */
export function hasSessionMarker(): boolean {
  if (typeof document === "undefined") return false;
  return document.cookie.split(";").some((c) => c.trim().startsWith(`${SESSION_MARKER_COOKIE}=`));
}

export type RefreshResult = "ok" | "denied" | "unavailable";

let inflightRefresh: Promise<RefreshResult> | null = null;

async function requestRefresh(attempt = 1): Promise<RefreshResult> {
  try {
    const response = await fetch(`${API_BASE}/api/v1/auth/refresh`, {
      method: "POST",
      credentials: "include",
    });
    // 409: another tab of this browser spent the cookie a moment ago. Its response has
    // set the new cookie by now, so asking again (once) sends that one.
    if (response.status === 409) {
      return attempt === 1 ? await requestRefresh(2) : "unavailable";
    }
    if (response.status === 401 || response.status === 403) return "denied";
    if (!response.ok) return "unavailable";
    const data = (await response.json()) as { access_token?: unknown };
    if (typeof data.access_token !== "string") return "unavailable";
    setAccessToken(data.access_token);
    return "ok";
  } catch {
    // Offline or the API is down: that says nothing about the session.
    return "unavailable";
  }
}

/**
 * Trade the refresh cookie for a new access token. Concurrent callers share one
 * request. "denied" means the session is over; "unavailable" means we could not tell.
 */
export function refreshAccessToken(): Promise<RefreshResult> {
  inflightRefresh ??= requestRefresh().finally(() => {
    inflightRefresh = null;
  });
  return inflightRefresh;
}

/** End the session on the server (revokes the refresh token). Fire and forget. */
export function revokeServerSession(): void {
  try {
    void fetch(`${API_BASE}/api/v1/auth/logout`, {
      method: "POST",
      credentials: "include",
      keepalive: true, // outlives the page navigation that usually follows
    }).catch(() => undefined);
  } catch {
    // Nothing to do: the refresh cookie expires on its own.
  }
}

export function getAccessToken(): string | null {
  if (typeof window === "undefined") return null;
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function clearAccessToken(): void {
  try {
    localStorage.removeItem(TOKEN_KEY);
  } catch {
    // Storage is unavailable; there is nothing to clear.
  }
}

export function getAuthHeaders(): HeadersInit {
  const token = getAccessToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

const AUTH_PAGES = ["/login", "/register"];

// Whitespace and control characters: URL parsers strip tab, CR and LF anywhere, so
// "/\t/evil.example" is read as "//evil.example".
const UNSAFE_CHARS = /[\u0000-\u0020\u007f-\u009f\\]/;
// A percent-encoded space is an ordinary query value; other decoded controls are not.
const UNSAFE_DECODED = /[\u0000-\u001f\u007f-\u009f\\]/;

/**
 * A same-origin path (path + query + hash), or null. The value is resolved the way the
 * browser will resolve it and must stay on this origin; anything with whitespace, control
 * characters (raw or percent-encoded) or a backslash is refused outright.
 */
export function safeNextPath(next: string | null | undefined): string | null {
  if (!next || !next.startsWith("/") || next.startsWith("//")) return null;
  let decoded = next;
  try {
    decoded = decodeURIComponent(next);
  } catch {
    return null;
  }
  if (UNSAFE_CHARS.test(next) || UNSAFE_DECODED.test(decoded)) return null;
  let url: URL;
  try {
    url = new URL(next, window.location.origin);
  } catch {
    return null;
  }
  if (url.origin !== window.location.origin) return null;
  if (AUTH_PAGES.includes(url.pathname)) return null;
  return `${url.pathname}${url.search}${url.hash}`;
}

/** The login URL that brings the user back to where they were. */
export function loginUrlWithReturn(): string {
  const { pathname, search } = window.location;
  if (AUTH_PAGES.includes(pathname) || pathname.startsWith("/embed")) return "/login";
  const here = safeNextPath(`${pathname}${search}`);
  return here ? `/login?next=${encodeURIComponent(here)}` : "/login";
}

/** Where to go once signed in: the `next` the login page was given, else the dashboard. */
export function postLoginPath(): string {
  try {
    const next = new URLSearchParams(window.location.search).get("next");
    return safeNextPath(next) ?? "/dashboard";
  } catch {
    return "/dashboard";
  }
}

/** The token was refused: forget it and send the user to log in, then back here. */
export function handleUnauthorized(): void {
  if (typeof window === "undefined") return;
  const { pathname } = window.location;
  clearAccessToken();
  // Already on a page that needs no session: nothing to redirect away from.
  if (AUTH_PAGES.includes(pathname) || pathname.startsWith("/embed")) return;
  try {
    window.location.href = loginUrlWithReturn();
  } catch (navError) {
    console.error("Failed to redirect to login:", navError);
  }
}

/**
 * `fetch` that adds the bearer token and treats a 401 the way the axios client does.
 * The response is returned as is, so callers keep their own error handling.
 */
export async function authFetch(
  input: RequestInfo | URL,
  init: RequestInit = {}
): Promise<Response> {
  const response = await fetch(input, {
    ...init,
    headers: { ...getAuthHeaders(), ...(init.headers ?? {}) },
  });
  if (response.status !== 401) return response;

  // The access token is short-lived: try once to get a new one, then repeat the request.
  const refreshed = await refreshAccessToken();
  if (refreshed === "unavailable") return response;
  if (refreshed === "denied") {
    handleUnauthorized();
    return response;
  }
  const retry = await fetch(input, {
    ...init,
    // Fresh token last: callers often pass the old Authorization header in `init`.
    headers: { ...(init.headers ?? {}), ...getAuthHeaders() },
  });
  if (retry.status === 401) handleUnauthorized();
  return retry;
}
