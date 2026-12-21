/**
 * Edge auth gate (Phase 0, 2026-10-26). The middleware sends a browser with
 * NO admin cookie straight to /login instead of serving the Ops shell, so an
 * anonymous or expired visit can never render an empty dashboard that reads
 * as "all clear" (AUDIT §2.1).
 *
 * This is a UX gate only: it checks cookie PRESENCE, never validity. Every
 * /api call is still authorised by the agent (super-admin); a present but
 * stale/non-operator cookie is caught client-side (api.ts: 401/403 → login).
 */

/** Cookies set by /auth/admin-login (admin_token) and Google OAuth (session). */
export const AUTH_COOKIES = ["admin_token", "session"] as const;

/** Paths (relative to basePath) that must render without a cookie. */
const PUBLIC_PREFIXES = ["/login", "/_next/", "/favicon", "/icon.svg", "/apple-icon.png", "/api/"];

export function isPublicPath(pathname: string): boolean {
  return PUBLIC_PREFIXES.some((p) => pathname === p.replace(/\/$/, "") || pathname.startsWith(p));
}

export function hasAuthCookie(cookieNames: Iterable<string>, getValue?: (n: string) => string | undefined): boolean {
  const names = new Set(cookieNames);
  return AUTH_COOKIES.some((c) => names.has(c) && (getValue ? Boolean(getValue(c)) : true));
}

export function needsLogin(pathname: string, cookieNames: Iterable<string>, getValue?: (n: string) => string | undefined): boolean {
  if (isPublicPath(pathname)) return false;
  return !hasAuthCookie(cookieNames, getValue);
}
