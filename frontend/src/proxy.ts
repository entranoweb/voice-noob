import { NextResponse, type NextRequest } from "next/server";

import { frameAncestorsFor } from "@/lib/embed-frame-policy";

/** Set by the API next to the refresh cookie (see `lib/auth-session.ts`). */
const SESSION_MARKER_COOKIE = "synthiq_session";

/**
 * Two jobs, by path.
 *
 * `/dashboard/*`: a visitor with no session cookie is sent to the login page before any
 * dashboard HTML is served. This is a presence check only; the cookie proves nothing
 * and the API stays the authority on every request. It keeps the dashboard shell out of
 * the hands of people who were never signed in.
 *
 * `/embed/:publicId`: the widget page is sent with a per-agent `frame-ancestors` policy.
 * The preview page next to it is this deployment's own dashboard page and frames the
 * widget from the same origin, which `'self'` always allows.
 */
export async function proxy(request: NextRequest): Promise<NextResponse> {
  const { pathname, search } = request.nextUrl;

  if (pathname === "/dashboard" || pathname.startsWith("/dashboard/")) {
    if (request.cookies.has(SESSION_MARKER_COOKIE)) return NextResponse.next();
    const login = new URL("/login", request.url);
    login.searchParams.set("next", `${pathname}${search}`);
    return NextResponse.redirect(login);
  }

  const publicId = pathname.split("/")[2] ?? "";
  const response = NextResponse.next();
  response.headers.set(
    "Content-Security-Policy",
    `frame-ancestors ${await frameAncestorsFor(publicId)}`
  );
  return response;
}

export const config = {
  matcher: ["/dashboard", "/dashboard/:path*", "/embed/:publicId"],
};
