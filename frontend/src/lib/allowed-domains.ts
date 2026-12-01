/**
 * Allowed-domain entries for an embeddable agent.
 *
 * The backend (`site_allowed`, `frame_ancestors` in `app/core/embed_session.py`)
 * matches the embedding site's host name against each entry: an exact host, or
 * `*.host` for any subdomain (not the bare host itself). Entries are stored
 * without scheme, port or path, and an entry that is not plainly a host name is
 * dropped from the framing header. This mirrors that, so the dialog never saves
 * something the backend would silently ignore.
 */

// Same shape as `_HOST_PATTERN` on the backend.
const HOST = /^(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$/;

export type DomainParse = { ok: true; domain: string } | { ok: false; error: string };

/**
 * Turn what a person typed into a stored entry. A pasted address
 * ("https://shop.example.com/page") is reduced to its host; a port or any other
 * path is refused, because the backend compares hosts only.
 */
export function parseAllowedDomain(input: string): DomainParse {
  let value = input.trim().toLowerCase();
  if (!value) return { ok: false, error: "Enter a domain, for example shop.example.com" };

  const scheme = /^([a-z][a-z0-9+.-]*):\/\//.exec(value);
  if (scheme) {
    if (scheme[1] !== "https" && scheme[1] !== "http") {
      return { ok: false, error: "Use a web address or a plain domain" };
    }
    value = value.slice(scheme[0].length);
  }
  value = value.replace(/\/+$/, "");

  if (value.includes("/") || value.includes("?") || value.includes("#")) {
    return { ok: false, error: "Enter only the domain, without a path" };
  }
  if (value.includes(":")) {
    return { ok: false, error: "Ports are not matched; enter only the domain" };
  }
  if (value.includes("@") || /\s/.test(value)) {
    return { ok: false, error: "That is not a domain name" };
  }
  if (value === "*" || (value.includes("*") && !value.startsWith("*."))) {
    return { ok: false, error: 'A wildcard must lead the name, as in "*.example.com"' };
  }
  if (
    !HOST.test(value) ||
    value === "*." ||
    (value.startsWith("*.") && !value.slice(2).includes("."))
  ) {
    return {
      ok: false,
      error: value.startsWith("*.")
        ? 'A wildcard needs a full domain after it, as in "*.example.com"'
        : "That is not a domain name",
    };
  }
  return { ok: true, domain: value };
}

/** The list with `domain` added, unchanged if it is already there. */
export function addDomain(list: string[], domain: string): string[] {
  return list.includes(domain) ? list : [...list, domain];
}

export const EMPTY_ALLOWED_DOMAINS_COPY =
  "No domains allowed yet: only this app's own preview can show the widget, and every other website is refused. Add each site that will embed it.";
