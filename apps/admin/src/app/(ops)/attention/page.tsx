"use client";
import { useMemo, useState } from "react";
import { Card, Chips, Freshness, StateBlock } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { StaleBanner } from "@/v2/Section";
import { AttentionRow, type AttnItem } from "@/v2/rows";

type Resp = { items: AttnItem[]; counts: Record<string, number>; total: number; source_errors: Record<string, string>; sources: string[] };
type F = "all" | "danger" | "warn" | "purple" | "customers" | "pipeline" | "platform";
const GROUP: Record<string, F> = { no_reply: "customers", inbox: "customers", approval_wait: "customers", stuck_spec: "pipeline",
  failed_spec: "pipeline", dead_job: "platform", lease_expired: "platform", incident: "platform", stripe: "platform" };
const INTERVAL = 15_000;

export default function AttentionPage() {
  const { t } = useV2();
  const r = useApi<Resp>("/api/admin/v2/attention", INTERVAL);
  const [f, setF] = useState<F>("all");
  const items = useMemo(() => (r.data?.items || []).filter((i) =>
    f === "all" ? true : ["danger", "warn", "purple"].includes(f) ? i.severity === f : GROUP[i.kind] === f), [r.data, f]);
  const c = r.data?.counts || {};
  return (
    <div>
      <div className="page-head">
        <div>
          <h1>{t("attn.title")}</h1>
          <div className="meta"><span>{r.data ? `${r.data.total} open` : ""}</span><Freshness at={r.at} intervalMs={INTERVAL} /></div>
        </div>
        <div className="actions"><button type="button" className="btn" onClick={r.reload}>↻ {t("act.refresh")}</button></div>
      </div>
      <StaleBanner error={r.error} hasData={Boolean(r.data)} onRetry={r.reload} />
      <div className="toolbar">
        <Chips<F> value={f} onChange={setF} options={[
          { key: "all", label: "All", count: r.data?.total }, { key: "danger", label: "Customer affected", count: c.danger || 0 },
          { key: "warn", label: "Will become urgent", count: c.warn || 0 }, { key: "purple", label: "Waiting on others", count: c.purple || 0 },
          { key: "customers", label: "Customers" }, { key: "pipeline", label: "Pipeline" }, { key: "platform", label: "Platform" },
        ]} />
      </div>
      {r.data && Object.keys(r.data.source_errors || {}).length > 0 && (
        <div style={{ marginBottom: 12 }}><StateBlock state="error" title={t("attn.sources_failed")} why={Object.entries(r.data.source_errors).map(([k, v]) => `${k}: ${v}`).join(" · ")} /></div>
      )}
      <Card tight>
        {!r.data && !r.error && <StateBlock state="loading" title={t("state.loading")} />}
        {!r.data && r.error && <StateBlock state="error" title={t("state.error")} why={r.error} onRetry={r.reload} />}
        {r.data && items.length === 0 && (Object.keys(r.data.source_errors || {}).length
          ? <StateBlock state="empty" title={t("state.empty")} why="Some sources failed — not an all-clear." />
          : <StateBlock state="clear" title={t("attn.none")} why={t("attn.none_why")} />)}
        {items.map((it) => <AttentionRow key={it.key} it={it} />)}
      </Card>
      <p className="faint xs" style={{ marginTop: 12 }}>Sources: {(r.data?.sources || []).join(" · ")}. Snooze / assign arrive in Phase 2 (keys are stable).</p>
    </div>
  );
}
