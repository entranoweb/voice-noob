/**
 * The enforced Content-Security-Policy, built per request.
 *
 * Followed: the Next.js "Content Security Policy" guide (nextjs.org/docs/app/
 * guides/content-security-policy, page lastUpdated 2026-03-20, the Next 16
 * docs where `middleware` is called `proxy`), "Nonces" variant.
 *
 * `script-src` carries a fresh `'nonce-...'` and `'strict-dynamic'` and never
 * `'unsafe-inline'`. Next reads the nonce back out of this same header on the
 * request and stamps it onto its own scripts, which is why `src/proxy.ts` sets
 * the header on the request as well as the response.
 *
 * Styles keep `'unsafe-inline'`: React `style={{...}}` attributes and the
 * component library's injected styles cannot carry a nonce, and the policy's
 * point is script injection.
 */

/** The page the widget script frames: exactly `/embed/:publicId`. */
const EMBED_PAGE = /^\/embed\/[^/]+\/?$/;

export function isEmbedPage(pathname: string): boolean {
  return EMBED_PAGE.test(pathname);
}

export function newNonce(): string {
  return btoa(crypto.randomUUID());
}

/** Origin of a configured URL, or null when it is unset or not a URL. */
export function originOf(value: string | undefined): string | null {
  if (!value) return null;
  try {
    const url = new URL(value);
    return url.protocol === "http:" ||
      url.protocol === "https:" ||
      url.protocol === "ws:" ||
      url.protocol === "wss:"
      ? url.origin
      : null;
  } catch {
    return null;
  }
}

/** The websocket origin that pairs with an http(s) origin. */
function websocketOrigin(origin: string): string {
  return origin.replace(/^http/, "ws");
}

export type CspInput = {
  nonce: string;
  production: boolean;
  /** `NEXT_PUBLIC_API_URL`: the backend the browser calls directly. */
  apiUrl?: string;
  /** `NEXT_PUBLIC_WS_URL`: the realtime websocket origin, when set. */
  wsUrl?: string;
  /** Value for `frame-ancestors`. Defaults to `'none'`. */
  frameAncestors?: string;
};

// The voice pages (dashboard test call and the widget) post their WebRTC offer
// straight to OpenAI with a short-lived key. The media itself is WebRTC, which
// connect-src does not govern.
const REALTIME_PROVIDER = "https://api.openai.com";

export function buildContentSecurityPolicy(input: CspInput): string {
  const { nonce, production, frameAncestors = "'none'" } = input;
  const api = originOf(input.apiUrl);
  const ws = originOf(input.wsUrl);

  const connect = new Set<string>(["'self'", REALTIME_PROVIDER]);
  if (api) {
    connect.add(api);
    connect.add(websocketOrigin(api));
  }
  if (ws) {
    connect.add(ws.startsWith("http") ? websocketOrigin(ws) : ws);
  }
  // The dev server talks to a local backend and hot-reloads over a websocket.
  if (!production) {
    connect.add("ws://localhost:*");
    connect.add("http://localhost:*");
  }

  return [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${production ? "" : " 'unsafe-eval'"}`,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob: https://cdn.simpleicons.org",
    "font-src 'self' data:",
    `connect-src ${[...connect].join(" ")}`,
    "media-src 'self' blob: mediastream:",
    "worker-src 'self' blob:",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    `frame-ancestors ${frameAncestors}`,
  ].join("; ");
}

export type CspMode = "enforce" | "report-only";

/**
 * `CSP_MODE` (server-side, read per request, so no rebuild): `report-only`
 * sends the same policy as `Content-Security-Policy-Report-Only`. Anything
 * else, including unset, enforces.
 */
export function cspModeFrom(value: string | undefined): CspMode {
  return value?.trim().toLowerCase() === "report-only" ? "report-only" : "enforce";
}

/**
 * Response headers for a built policy. In report-only mode the browser ignores
 * `frame-ancestors` inside a report-only policy, so that one directive is also
 * sent enforced; framing rules never relax when the owner drops to report-only.
 */
export function cspResponseHeaders(
  mode: CspMode,
  policy: string,
  frameAncestors: string
): [string, string][] {
  if (mode === "enforce") return [["Content-Security-Policy", policy]];
  return [
    ["Content-Security-Policy-Report-Only", policy],
    ["Content-Security-Policy", `frame-ancestors ${frameAncestors}`],
  ];
}
