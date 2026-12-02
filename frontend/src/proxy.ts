import { NextResponse, type NextRequest } from "next/server";

import {
  buildContentSecurityPolicy,
  cspModeFrom,
  cspResponseHeaders,
  isEmbedPage,
  newNonce,
} from "@/lib/content-security-policy";
import { frameAncestorsFor } from "@/lib/embed-frame-policy";

/** Set by the API next to the refresh cookie (see `lib/auth-session.ts`). */
const SESSION_MARKER_COOKIE = "synthiq_session";

/**
 * The one proxy (Next 16's name for middleware). Two jobs, in this order:
 *
 * 1. `/dashboard` and everything under it: a visitor with no session marker
 *    cookie is sent to the login page before any dashboard HTML is served. This
 *    is a presence check only; the cookie proves nothing and the API stays the
 *    authority on every request. It keeps the dashboard shell away from people
 *    who were never signed in.
 * 2. Every page that is served gets the enforced Content-Security-Policy with a
 *    per-request nonce. Only the widget page `/embed/:publicId` gets a per-agent
 *    `frame-ancestors` (customer sites frame it); every other page is `'none'`.
 *
 * Anything else that must run per request goes in `proxy()` below, before the
 * CSP is attached: return its redirect/response early, or fall through to
 * `withCsp`. Keep it in this file; Next allows only one proxy.
 */
export async function proxy(request: NextRequest): Promise<NextResponse> {
  const { pathname, search } = request.nextUrl;

  if (isDashboardPage(pathname) && !request.cookies.has(SESSION_MARKER_COOKIE)) {
    const login = new URL("/login", request.url);
    login.searchParams.set("next", `${pathname}${search}`);
    return NextResponse.redirect(login);
  }

  const frameAncestors = isEmbedPage(pathname)
    ? await frameAncestorsFor(pathname.split("/")[2] ?? "")
    : "'none'";
  return withCsp(request, frameAncestors);
}

function isDashboardPage(pathname: string): boolean {
  return pathname === "/dashboard" || pathname.startsWith("/dashboard/");
}

function withCsp(request: NextRequest, frameAncestors: string): NextResponse {
  const nonce = newNonce();
  const policy = buildContentSecurityPolicy({
    nonce,
    production: process.env.NODE_ENV === "production",
    apiUrl: process.env.NEXT_PUBLIC_API_URL,
    wsUrl: process.env.NEXT_PUBLIC_WS_URL,
    frameAncestors,
  });

  const requestHeaders = new Headers(request.headers);
  requestHeaders.set("x-nonce", nonce);
  requestHeaders.set("Content-Security-Policy", policy);

  const response = NextResponse.next({ request: { headers: requestHeaders } });
  // CSP_MODE is read here, per request, so the owner can switch to report-only
  // with an env change and a restart, no rebuild. The request header above
  // always carries the policy: that is where Next finds the nonce.
  const mode = cspModeFrom(process.env.CSP_MODE);
  for (const [name, value] of cspResponseHeaders(mode, policy, frameAncestors)) {
    response.headers.set(name, value);
  }
  return response;
}

export const config = {
  matcher: [
    {
      // Pages only: not the API proxy, build assets, or the widget script
      // (customer sites load it; it is a static file with no document policy).
      source: "/((?!api|_next/static|_next/image|favicon|widget/).*)",
      missing: [
        { type: "header", key: "next-router-prefetch" },
        { type: "header", key: "purpose", value: "prefetch" },
      ],
    },
  ],
};
