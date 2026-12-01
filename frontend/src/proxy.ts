import { NextResponse, type NextRequest } from "next/server";

import { buildContentSecurityPolicy, isEmbedPage, newNonce } from "@/lib/content-security-policy";
import { frameAncestorsFor } from "@/lib/embed-frame-policy";

/**
 * The one proxy (Next 16's name for middleware). It sets the enforced
 * Content-Security-Policy with a per-request nonce on every page.
 *
 * MERGE POINT: anything else that must run per request (for example an auth
 * redirect) goes in `proxy()` below, before the CSP is attached: return its
 * redirect/response early, or let it fall through to `withCsp`. Keep it in this
 * file; Next allows only one proxy.
 *
 * Only the widget page `/embed/:publicId` gets a per-agent `frame-ancestors`
 * (customer sites frame it); every other page is `'none'`.
 */
export async function proxy(request: NextRequest): Promise<NextResponse> {
  const { pathname } = request.nextUrl;
  const frameAncestors = isEmbedPage(pathname)
    ? await frameAncestorsFor(pathname.split("/")[2] ?? "")
    : "'none'";
  return withCsp(request, frameAncestors);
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
  response.headers.set("Content-Security-Policy", policy);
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
