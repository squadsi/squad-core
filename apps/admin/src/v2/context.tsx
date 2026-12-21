"use client";
import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { translate, type Key, type Lang } from "./i18n";

export type Range = "24h" | "7d" | "30d" | "mtd";

type Ctx = { lang: Lang; t: (k: Key) => string; range: Range; setRange: (r: Range) => void };
const V2 = createContext<Ctx>({ lang: "en", t: (k) => translate("en", k), range: "mtd", setRange: () => {} });

export function V2Provider({ lang, children }: { lang: Lang; children: React.ReactNode }) {
  const [range, setRangeState] = useState<Range>("mtd");
  useEffect(() => {
    const r = window.localStorage.getItem("ov2_range") as Range | null;
    if (r && ["24h", "7d", "30d", "mtd"].includes(r)) setRangeState(r);
  }, []);
  const setRange = useCallback((r: Range) => {
    setRangeState(r);
    try { window.localStorage.setItem("ov2_range", r); } catch { /* storage unavailable */ }
  }, []);
  const t = useCallback((k: Key) => translate(lang, k), [lang]);
  return <V2.Provider value={{ lang, t, range, setRange }}>{children}</V2.Provider>;
}

export function useV2() {
  return useContext(V2);
}

export type ApiState<T> = { data: T | null; error: string | null; loading: boolean; at: number | null; reload: () => void };

/** GET with optional polling. Pauses while the tab is hidden; an error keeps the
 * last good data but is ALWAYS surfaced (never rendered as zeros). */
export function useApi<T>(path: string | null, intervalMs = 0): ApiState<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(Boolean(path));
  const [at, setAt] = useState<number | null>(null);
  const seq = useRef(0);
  const load = useCallback(async () => {
    if (!path) return;
    const my = ++seq.current;
    try {
      const d = await api<T>(path);
      if (my !== seq.current) return;
      setData(d);
      setError(null);
      setAt(Date.now());
    } catch (e) {
      if (my !== seq.current) return;
      setError(e instanceof Error ? e.message : "failed");
    } finally {
      if (my === seq.current) setLoading(false);
    }
  }, [path]);
  useEffect(() => {
    setLoading(Boolean(path));
    setData(null);
    setError(null);
    load();
    if (!intervalMs || !path) return;
    const iv = setInterval(() => { if (!document.hidden) load(); }, intervalMs);
    return () => clearInterval(iv);
  }, [path, intervalMs, load]);
  return { data, error, loading, at, reload: load };
}

/** A section of an aggregate payload is either data or {error}. */
export function sectionError(v: unknown): string | null {
  return v && typeof v === "object" && !Array.isArray(v) && "error" in (v as Record<string, unknown>)
    ? String((v as Record<string, unknown>).error) : null;
}
