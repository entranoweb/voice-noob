/**
 * Response headers for every page except the embeddable widget.
 *
 * The widget (`/embed/:publicId`) is the one page customer sites frame, and it
 * gets its own per-agent `frame-ancestors` policy from `src/proxy.ts`. This
 * list must not match it: a blanket `X-Frame-Options: DENY` or
 * `frame-ancestors 'none'` there would blank every embedded widget, and two
 * differing frame policies on one response resolve to the stricter.
 */

export type HeaderRule = { source: string; headers: { key: string; value: string }[] };

// Every path except /embed and /embed/... ("embed" must be a whole segment).
export const NON_EMBED_SOURCE = "/((?!embed(?:/|$)).*)";

const HSTS = "max-age=31536000";

/**
 * Resource policy for the dashboard, in REPORT-ONLY mode.
 *
 * This is the "without nonces" policy from the Next.js CSP guide. A nonce
 * policy would let `script-src` drop `'unsafe-inline'`, but it needs every page
 * rendered dynamically and a nonce threaded through `src/proxy.ts`, which is a
 * larger change than this one. What the policy already does: refuse scripts,
 * objects and base-tag rewrites from any other origin, and stop forms posting
 * elsewhere. It is report-only because it has not been run against every
 * dashboard page in a browser, and an enforced policy that blocks a provider
 * script would break a page silently. Watch the browser console for
 * violations, then move it to `Content-Security-Policy`.
 */
export function resourcePolicy(production: boolean): string {
  const dev = !production;
  return [
    "default-src 'self'",
    `script-src 'self' 'unsafe-inline'${dev ? " 'unsafe-eval'" : ""}`,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob: https://cdn.simpleicons.org",
    "font-src 'self' data:",
    // The API and the realtime sockets are configured per deployment.
    `connect-src 'self' https: wss:${dev ? " http: ws:" : ""}`,
    "media-src 'self' blob:",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
  ].join("; ");
}

export function securityHeaders(production: boolean): HeaderRule[] {
  const headers = [
    { key: "X-Frame-Options", value: "DENY" },
    { key: "Content-Security-Policy", value: "frame-ancestors 'none'" },
    { key: "Content-Security-Policy-Report-Only", value: resourcePolicy(production) },
    { key: "X-Content-Type-Options", value: "nosniff" },
    { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
    { key: "Permissions-Policy", value: "geolocation=(), payment=()" },
  ];
  // Browsers ignore HSTS over plain http, so this is harmless on a developer's
  // machine, but it is left out of development builds so a localhost run never
  // pins anything.
  if (production) headers.push({ key: "Strict-Transport-Security", value: HSTS });
  return [{ source: NON_EMBED_SOURCE, headers }];
}
