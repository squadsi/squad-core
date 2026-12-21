import type { Range } from "./context";

/** Shell range → whole days for the older admin endpoints that take ?days=. */
export function rangeDays(r: Range, now: Date = new Date()): number {
  if (r === "24h") return 1;
  if (r === "7d") return 7;
  if (r === "30d") return 30;
  return Math.max(1, now.getUTCDate());
}
