/** Ops cost explorer: date presets + query strings (pure; tests/cost-range.test.mjs). */

export type Preset = "today" | "yesterday" | "7d" | "30d" | "day" | "custom";
export const PRESETS: Preset[] = ["today", "yesterday", "7d", "30d", "day", "custom"];
export type Tz = { key: string; label: string; offsetMin: number };
export const TZS: Tz[] = [{ key: "UTC", label: "UTC", offsetMin: 0 }];

/** UTC + the browser's own offset (when it differs), e.g. "+05:30" → "UTC+05:30". */
export function tzList(localOffsetMin: number): Tz[] {
  const off = Math.round(localOffsetMin);
  if (!off || Math.abs(off) > 14 * 60) return TZS;
  const hh = String(Math.floor(Math.abs(off) / 60)).padStart(2, "0"), mm = String(Math.abs(off) % 60).padStart(2, "0");
  const key = (off > 0 ? "+" : "-") + hh + ":" + mm;
  return [...TZS, { key, label: "UTC" + key, offsetMin: off }];
}

/** The local calendar date (YYYY-MM-DD) of an instant at a fixed UTC offset. */
export function localDate(nowMs: number, offsetMin: number): string {
  return new Date(nowMs + offsetMin * 60_000).toISOString().slice(0, 10);
}

export function addDays(day: string, n: number): string {
  const d = new Date(day + "T00:00:00Z");
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
}

/** Preset → inclusive local [from, to]. "day"/"custom" keep the given dates. */
export function presetRange(p: Preset, offsetMin: number, nowMs: number, day?: string, from?: string, to?: string): { from: string; to: string } {
  const today = localDate(nowMs, offsetMin);
  if (p === "today") return { from: today, to: today };
  if (p === "yesterday") { const y = addDays(today, -1); return { from: y, to: y }; }
  if (p === "7d") return { from: addDays(today, -6), to: today };
  if (p === "30d") return { from: addDays(today, -29), to: today };
  if (p === "day") { const d = day || today; return { from: d, to: d }; }
  const f = from || today; const t = to || f;
  return f <= t ? { from: f, to: t } : { from: t, to: f };
}

export type CostFilters = Partial<Record<"tenant_id" | "project" | "spec_id" | "stage" | "model" | "unattributed", string>>;

/** Explorer / rows / CSV query string (empty filters dropped, stable order). */
export function costQuery(r: { from: string; to: string }, tz: string, f: CostFilters = {}, extra: Record<string, string | number> = {}): string {
  const q = new URLSearchParams();
  q.set("from", r.from); q.set("to", r.to); q.set("tz", tz);
  for (const k of Object.keys(f).sort()) { const v = f[k as keyof CostFilters]; if (v) q.set(k, v); }
  for (const [k, v] of Object.entries(extra)) q.set(k, String(v));
  return q.toString();
}

/** Breakdown dimension → the filter key a click on one of its rows sets (null = not filterable). */
export function filterKeyFor(dim: string): keyof CostFilters | null {
  return ({ tenant: "tenant_id", project: "project", spec: "spec_id", stage: "stage", model: "model" } as Record<string, keyof CostFilters>)[dim] ?? null;
}
