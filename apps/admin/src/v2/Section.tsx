"use client";
import type { ReactNode } from "react";
import { StateBlock } from "@/ui";
import { sectionError, useV2 } from "./context";

/** Renders loading / error (never zeros) / empty for a data section, else children(data). */
export function Section<T>({ value, loading, error, onRetry, empty, emptyWhy, clear, children }: {
  value: T | { error: string } | null | undefined; loading?: boolean; error?: string | null; onRetry?: () => void;
  empty?: (v: T) => boolean; emptyWhy?: ReactNode; clear?: boolean; children: (v: T) => ReactNode;
}) {
  const { t } = useV2();
  const secErr = sectionError(value);
  if (error && (value === null || value === undefined)) return <StateBlock state="error" title={t("state.error")} why={error} onRetry={onRetry} retryLabel={t("state.retry")} />;
  if (secErr) return <StateBlock state="error" title={t("state.error")} why={secErr} onRetry={onRetry} retryLabel={t("state.retry")} />;
  if (value === null || value === undefined) return loading === false ? <StateBlock state="empty" title={t("state.empty")} /> : <StateBlock state="loading" title={t("state.loading")} />;
  const v = value as T;
  if (empty && empty(v)) return <StateBlock state={clear ? "clear" : "empty"} title={clear ? t("state.clear") : t("state.empty")} why={emptyWhy} />;
  return <>{children(v)}</>;
}

/** Banner shown above a page whose last refresh failed but which still shows old data. */
export function StaleBanner({ error, hasData, onRetry }: { error: string | null; hasData: boolean; onRetry: () => void }) {
  const { t } = useV2();
  if (!error) return null;
  return (
    <div style={{ marginBottom: 16 }}>
      <StateBlock state="error" title={t("state.error")} retryLabel={t("state.retry")}
        why={hasData ? `${error} — showing the last successful refresh.` : error} onRetry={onRetry} />
    </div>
  );
}
