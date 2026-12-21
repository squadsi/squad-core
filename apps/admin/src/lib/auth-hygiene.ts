/**
 * Browser-side auth hygiene (W1 security, 2026-10-20).
 *
 * Auth is cookie-only: POST /auth/admin-login (break-glass token) or Google
 * OAuth sets an HttpOnly cookie that page JS can never read. Nothing in this
 * app may store, read or forward a token from web storage or the URL.
 *
 *  - purgeLegacyTokens(): one-time migration — deletes tokens an older build
 *    left in localStorage/sessionStorage, plus the JS-written (non-HttpOnly)
 *    `admin_token` / `session` cookies it mirrored them into. Anything JS can
 *    see is by definition not the server's HttpOnly cookie, which JS can
 *    neither read nor overwrite. They are deleted, never sent.
 *  - stripTokensFromUrl(): removes token-like query params (?token=,
 *    ?session=, …) from the address bar via history.replaceState so they
 *    don't linger in history or leak via Referer. The values are discarded.
 */

const LEGACY_TOKEN_KEYS = ["squadcode_admin_token", "admin_token", "session_token"];
const LEGACY_JS_COOKIES = ["admin_token", "session"];

/** Query params that must never carry credentials into this app. */
export const SENSITIVE_URL_PARAMS = ["token", "session", "admin_token", "access_token", "session_token"];

export function purgeLegacyTokens(): void {
  if (typeof window === "undefined") return;
  for (const key of LEGACY_TOKEN_KEYS) {
    try {
      window.localStorage.removeItem(key);
    } catch {
      /* storage unavailable */
    }
    try {
      window.sessionStorage.removeItem(key);
    } catch {
      /* storage unavailable */
    }
  }
  try {
    const visible = document.cookie.split(";").map((c) => c.trim().split("=")[0]);
    for (const name of LEGACY_JS_COOKIES) {
      if (visible.includes(name)) {
        document.cookie = `${name}=; path=/; max-age=0; SameSite=Lax`;
      }
    }
  } catch {
    /* cookies unavailable */
  }
}

export function stripTokensFromUrl(): void {
  if (typeof window === "undefined") return;
  const url = new URL(window.location.href);
  let changed = false;
  for (const p of SENSITIVE_URL_PARAMS) {
    if (url.searchParams.has(p)) {
      url.searchParams.delete(p);
      changed = true;
    }
  }
  if (changed) {
    window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
  }
}

export function runAuthHygiene(): void {
  purgeLegacyTokens();
  stripTokensFromUrl();
}
