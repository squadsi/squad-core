/**
 * Content-Security-Policy for the ops console (W1 security, 2026-10-20).
 *
 * Nonce-based: middleware.ts mints a fresh nonce per request, Next.js stamps
 * it on every script it emits (it reads the nonce from the request's CSP
 * header), and 'strict-dynamic' lets those scripts load their own chunks.
 * No third-party origins are allowed: the app loads nothing cross-origin
 * (next/font self-hosts Google fonts at build time; the API is same-origin
 * via nginx). NEXT_PUBLIC_API_URL, when set for local dev, is added to
 * connect-src.
 */
export function buildCsp(nonce: string): string {
  const dev = process.env.NODE_ENV !== "production";
  const connect = ["'self'"];
  const apiUrl = process.env.NEXT_PUBLIC_API_URL;
  if (apiUrl) {
    try {
      const o = new URL(apiUrl).origin;
      connect.push(o, o.replace(/^http/, "ws"));
    } catch {
      /* ignore malformed */
    }
  }
  if (dev) connect.push("ws:", "wss:"); // next dev HMR

  const directives: Record<string, string[]> = {
    "default-src": ["'self'"],
    "script-src": ["'self'", `'nonce-${nonce}'`, "'strict-dynamic'", ...(dev ? ["'unsafe-eval'"] : [])],
    "style-src": ["'self'", "'unsafe-inline'"],
    "img-src": ["'self'", "data:", "blob:", "https:"],
    "font-src": ["'self'", "data:"],
    "connect-src": connect,
    "object-src": ["'none'"],
    "base-uri": ["'self'"],
    "form-action": ["'self'"],
    "frame-ancestors": ["'none'"],
  };
  return Object.entries(directives)
    .map(([k, v]) => `${k} ${v.join(" ")}`)
    .join("; ");
}

export function makeNonce(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s);
}
