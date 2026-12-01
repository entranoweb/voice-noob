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
  if (response.status === 401) handleUnauthorized();
  return response;
}
