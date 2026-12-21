/** @squadcode/ui formatters (DESIGN-SYSTEM.md "Patterns"). Pure, locale-agnostic
 * (Latin digits in both EN and AR by operator preference). */

/** $1,443 above $100 (no cents), $11.40 below, "—" for null. */
export function fmtUsd(v: number | null | undefined): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  const neg = v < 0;
  const a = Math.abs(v);
  const s = a >= 100 ? Math.round(a).toLocaleString("en-US") : a.toFixed(2);
  return `${neg ? "−" : ""}$${s}`;
}

/** 1 decimal under 10 %, integer above; "—" for null. */
export function fmtPct(v: number | null | undefined): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return Math.abs(v) < 10 ? `${v.toFixed(1)}%` : `${Math.round(v)}%`;
}

export function fmtNum(v: number | null | undefined): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return v.toLocaleString("en-US");
}

/** Seconds → "38s" / "12m" / "3.4h" / "2d". */
export function fmtAge(s: number | null | undefined): string {
  if (s === null || s === undefined || Number.isNaN(s)) return "—";
  const a = Math.max(0, Math.round(s));
  if (a < 60) return `${a}s`;
  if (a < 3600) return `${Math.round(a / 60)}m`;
  if (a < 86400) return `${(a / 3600).toFixed(a < 36000 ? 1 : 0)}h`;
  return `${Math.round(a / 86400)}d`;
}

/** ISO timestamp → seconds ago (null when unparsable). */
export function secondsSince(iso: string | null | undefined, now: number = Date.now()): number | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  return Number.isNaN(t) ? null : Math.max(0, (now - t) / 1000);
}

export type Tone = "ok" | "warn" | "danger" | "info" | "purple" | "neutral" | "brand";

/** Pipeline / object state → badge tone (fixed semantics, DESIGN-SYSTEM.md). */
export function toneFor(state: string | null | undefined): Tone {
  const s = (state || "").toLowerCase();
  if (/(fail|dead|error|blocked|rejected|no_reply|dropped|danger|past_due)/.test(s)) return "danger";
  if (/(stuck|warn|expired|stale|paused|lease)/.test(s)) return "warn";
  if (/(pending|approval|waiting|awaiting|purple|shadow|review)/.test(s)) return "purple";
  if (/(complete|done|merged|ok|active|replied|processed|success)/.test(s)) return "ok";
  if (/(exec|run|plan|kickoff|queued|leased|processing|inventory|analy|generat|live|dispatch)/.test(s)) return "info";
  return "neutral";
}

/** Data older than 2× its refresh interval is stale (greyed out). */
export function isStale(ageMs: number, intervalMs: number): boolean {
  return ageMs > intervalMs * 2;
}
