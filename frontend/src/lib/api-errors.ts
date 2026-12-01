/**
 * Turn the `detail` of a FastAPI error body into text a person can read.
 *
 * `detail` is a string for errors the backend raises itself and a list of
 * `{loc, msg, ...}` objects for request validation (422). `new Error(list)` renders as
 * "[object Object]", so every client formats it here instead.
 */
export function formatApiError(detail: unknown, fallback: string): string {
  if (typeof detail === "string" && detail.trim()) return detail;

  if (Array.isArray(detail)) {
    const lines = detail
      .map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item === "object" && "msg" in item) {
          const { msg, loc } = item as { msg?: unknown; loc?: unknown };
          if (typeof msg !== "string") return null;
          // loc looks like ["body", "email"]; the first part only says where in the request.
          const field = Array.isArray(loc)
            ? loc.filter((p) => p !== "body" && p !== "query" && p !== "path").join(".")
            : "";
          return field ? `${field}: ${msg}` : msg;
        }
        return null;
      })
      .filter((line): line is string => Boolean(line));
    if (lines.length > 0) return lines.join("; ");
  }

  if (detail && typeof detail === "object" && "msg" in detail) {
    const msg = (detail as { msg?: unknown }).msg;
    if (typeof msg === "string" && msg) return msg;
  }

  return fallback;
}

/** Read a failed response's body and format its `detail`. Never throws. */
export async function responseErrorMessage(response: Response, fallback: string): Promise<string> {
  const body: unknown = await response.json().catch(() => null);
  const detail =
    body && typeof body === "object" && "detail" in body
      ? (body as { detail?: unknown }).detail
      : undefined;
  return formatApiError(detail, response.statusText || fallback);
}
