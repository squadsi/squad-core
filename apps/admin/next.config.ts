import type { NextConfig } from "next";
import { LEGACY_ROUTES } from "./src/lib/legacy-routes";

const BASE_PATH = process.env.BASE_PATH || "";

/**
 * Static security headers for every response (incl. static assets). The
 * Content-Security-Policy is per-request (nonce) and set in src/middleware.ts.
 */
const SECURITY_HEADERS = [
  { key: "X-Frame-Options", value: "DENY" },
  { key: "X-Content-Type-Options", value: "nosniff" },
  { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
  {
    key: "Permissions-Policy",
    value: "camera=(), microphone=(), geolocation=(), payment=(), usb=(), browsing-topics=()",
  },
];

const nextConfig: NextConfig = {
  output: "standalone",
  basePath: BASE_PATH,
  poweredByHeader: false,
  // Exposed to the client so hard navigations (401 → login) keep the /ops
  // prefix instead of landing on the customer portal.
  env: { NEXT_PUBLIC_BASE_PATH: BASE_PATH },
  async headers() {
    return [{ source: "/:path*", headers: SECURITY_HEADERS }];
  },
  async rewrites() {
    const apiUrl = process.env.API_URL || "http://localhost:8000";
    const rules: { source: string; destination: string; basePath?: false }[] = [
      { source: "/api/:path*", destination: `${apiUrl}/api/:path*` },
    ];
    if (BASE_PATH) {
      // The UI calls same-origin /api/* and /auth/* (no basePath). Behind a
      // reverse proxy those go to the API directly; when the admin container is
      // reached on its own port (docker compose quickstart) Next forwards them.
      rules.push({ source: "/api/:path*", destination: `${apiUrl}/api/:path*`, basePath: false });
      rules.push({ source: "/auth/:path*", destination: `${apiUrl}/auth/:path*`, basePath: false });
    }
    return rules;
  },
  async redirects() {
    return LEGACY_ROUTES.map((r) => ({ ...r, permanent: true }));
  },
};

export default nextConfig;
