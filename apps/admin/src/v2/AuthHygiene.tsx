"use client";

import { useEffect } from "react";
import { runAuthHygiene } from "@/lib/auth-hygiene";

/** Mounted once in the root layout: purge legacy web-storage tokens and strip
 * token-like params from the URL on every page load. Renders nothing. */
export function AuthHygiene() {
  useEffect(() => {
    runAuthHygiene();
  }, []);
  return null;
}
