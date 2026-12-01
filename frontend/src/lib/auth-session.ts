/**
 * One place that knows how the session token is stored and what a 401 means, shared by
 * the axios client (`lib/api.ts`), every fetch-based client in `lib/api/`, and the
 * auth provider. The token is a 30-minute JWT in localStorage; there is no refresh
 * endpoint, so an expired token means logging in again.
 */

const TOKEN_KEY = "access_token";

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

/** A same-origin path, or null. Rejects `//host` and `https://host` return targets. */
export function safeNextPath(next: string | null | undefined): string | null {
  if (!next || !next.startsWith("/") || next.startsWith("//") || next.startsWith("/\\")) {
    return null;
  }
  const path = next.split(/[?#]/)[0] ?? "";
  if (AUTH_PAGES.includes(path)) return null;
  return next;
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
  if (response.status === 401) handleUnauthorized();
  return response;
}
