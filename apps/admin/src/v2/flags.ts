/** feature_flags.value is jsonb: show "on", not "\"on\"". */
export function flagText(v: string): string {
  try { const x = JSON.parse(v); return typeof x === "string" ? x : JSON.stringify(x); } catch { return v; }
}
/** What the operator typed → JSON value (true/false/numbers/null keep their type). */
export function flagValue(s: string): unknown {
  const v = s.trim();
  if (/^(true|false|null|-?\d+(\.\d+)?)$/.test(v)) return JSON.parse(v);
  return v;
}
