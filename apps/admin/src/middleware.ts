import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";
import { buildCsp, makeNonce } from "@/lib/csp";
import { SENSITIVE_URL_PARAMS } from "@/lib/auth-hygiene";
import { needsLogin } from "@/lib/auth-gate";

/**
 * Per-request CSP nonce + URL-token scrubbing (W1 security, 2026-10-20).
 * Authorization is NOT done here — every /api call is gated by the agent.
 * The only auth logic is a presence check: no admin cookie at all → /login
 * (never serve an empty shell that reads as "all clear").
 */
export function middleware(request: NextRequest) {
  const nonce = makeNonce();
  const csp = buildCsp(nonce);

  // Never let a credential ride in the URL: drop ?token= / ?session= / … with
  // a redirect before any page (or log line downstream) can use it.
  const url = request.nextUrl.clone();
  let stripped = false;
  for (const p of SENSITIVE_URL_PARAMS) {
    if (url.searchParams.has(p)) {
      url.searchParams.delete(p);
      stripped = true;
    }
  }
  if (stripped) {
    const res = NextResponse.redirect(url, 303);
    res.headers.set("Content-Security-Policy", csp);
    res.headers.set("Referrer-Policy", "no-referrer");
    return res;
  }

  if (needsLogin(url.pathname, request.cookies.getAll().map((c) => c.name), (n) => request.cookies.get(n)?.value)) {
    // Same-origin → Next emits a relative Location (prod: "location: /ops/login…").
    const login = request.nextUrl.clone();
    login.pathname = "/login";
    login.search = "?reason=signin";
    const res = NextResponse.redirect(login, 307);
    res.headers.set("Content-Security-Policy", csp);
    res.headers.set("Cache-Control", "no-store");
    return res;
  }

  const requestHeaders = new Headers(request.headers);
  requestHeaders.set("x-nonce", nonce);
  requestHeaders.set("x-ops-path", url.pathname);
  requestHeaders.set("Content-Security-Policy", csp);

  const res = NextResponse.next({ request: { headers: requestHeaders } });
  res.headers.set("Content-Security-Policy", csp);
  return res;
}

export const config = {
  // "/" is listed explicitly: under basePath (/ops) the bare root "/ops" is
  // not matched by the catch-all pattern alone.
  matcher: ["/", "/((?!_next/static|_next/image|favicon.ico).*)"],
};
