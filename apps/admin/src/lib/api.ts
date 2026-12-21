import { runAuthHygiene } from "@/lib/auth-hygiene";

// Auth is cookie-only. POST /auth/admin-login (break-glass token) or Google
// OAuth (/auth/google?dest=admin) sets an HttpOnly cookie (`admin_token` /
// `session`); the browser attaches it to these same-origin requests and page
// JS never sees it. Tokens are never read from or written to web storage.
//
// Migration: a token left in localStorage by an older build is deleted on
// module load (and by <AuthHygiene/> in the root layout) — never sent.
if (typeof window !== "undefined") {
  runAuthHygiene();
}

/** Next.js basePath (prod: "/ops"). Hard navigations must include it, or they
 * land on the customer portal that owns "/" on the same origin. */
export const BASE_PATH = process.env.NEXT_PUBLIC_BASE_PATH || "";

/** Marker header the agent's CSRF middleware accepts when a browser omits
 * Origin/Referer (security/csrf.py). */
export const CSRF_HEADERS = { "X-Requested-With": "squadcode-admin" } as const;

export { ApiError, isAuthFailure, loginPathFor } from "./api-status";
import { ApiError, isAuthFailure, loginPathFor as _loginPathFor } from "./api-status";

function loginPathFor(status: number): string {
  return _loginPathFor(status, BASE_PATH);
}

export async function api<T>(
  path: string,
  options: RequestInit = {}
): Promise<T> {
  const url = path.startsWith("/") ? path : `/${path}`;

  const response = await fetch(url, {
    ...options,
    credentials: "include", // send the HttpOnly admin_token / session cookie
    headers: {
      "Content-Type": "application/json",
      ...CSRF_HEADERS,
      ...options.headers,
    },
  });

  if (isAuthFailure(response.status)) {
    // No valid (or no super-admin) cookie → send the operator to the login
    // page, which sets an HttpOnly cookie. Never prompt for / persist the
    // token in JS.
    if (typeof window !== "undefined") {
      const loginPath = `${BASE_PATH}/login`;
      if (window.location.pathname !== loginPath) {
        window.location.href = loginPathFor(response.status);
      }
    }
    throw new ApiError(
      response.status,
      response.status === 403 ? "Not authorised (403) — sign in as an operator" : "Authentication required",
    );
  }

  if (!response.ok) {
    throw new ApiError(response.status, `API error: ${response.status} ${response.statusText}`);
  }

  return response.json() as Promise<T>;
}
