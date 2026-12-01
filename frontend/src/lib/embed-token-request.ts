/**
 * Headers for the widget's `POST /embed/{id}/token` call.
 *
 * A widget that still holds a live session token sends it back as
 * `X-Embed-Session`; the server refuses a second key for that session (409). A
 * client that leaves the header off is not stopped by this: it is limited only by
 * the key's short expiry and the per-agent and per-IP hourly caps. The widget
 * forgets its token when a session ends, so a restart is a new session.
 */
export function embedTokenHeaders(
  sessionToken: string,
  origin: string,
  parentHeaders: Record<string, string>
): Record<string, string> {
  return {
    "Content-Type": "application/json",
    Origin: origin,
    ...(sessionToken ? { "X-Embed-Session": sessionToken } : {}),
    ...parentHeaders,
  };
}

/**
 * Tell the server this widget session has ended, so it can free the concurrency
 * lease taken when the key was minted (`POST /embed/{id}/end`).
 *
 * `navigator.sendBeacon` is used because it survives the page being closed; a
 * beacon cannot set headers, so the session token and the embedding site travel
 * in the body. Best effort: a lease that is never ended lapses on its own, and
 * this does not stop anything at the voice provider.
 */
export function endEmbedLease(
  publicId: string,
  sessionToken: string,
  parentHeaders: Record<string, string>
): void {
  if (!sessionToken || typeof navigator === "undefined") return;
  const body = JSON.stringify({
    session_token: sessionToken,
    parent_origin: parentHeaders["X-Embed-Parent-Origin"] ?? null,
  });
  const url = `/api/public/embed/${publicId}/end`;
  try {
    if (navigator.sendBeacon?.(url, new Blob([body], { type: "application/json" }))) return;
  } catch {
    // fall through to fetch
  }
  void fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body,
    keepalive: true,
  }).catch(() => undefined);
}
