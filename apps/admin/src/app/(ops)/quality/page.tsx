"use client";
import { Badge, BarList, Card, Kpi, Spark, StateBlock, fmtAge, fmtNum, fmtPct, fmtUsd } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { OpsLink } from "@/v2/links";
import { PageHead } from "@/v2/SubNav";
import { rangeDays } from "@/v2/range";

type Err = { error: string };
type W = { specs_completed: number; approval_rate: number | null; cost_per_pr_cents: number | null; p50_lead_seconds: number | null;
  cache_hit_pct: number | null; contract_fire_rate: number | null };
type Bench = { ok: boolean; metrics?: { today: W; yday: W; week: W }; error?: string };
type TS = { window_days: number; total_hours_saved: number; auto_approvals: number; specs_touched: number; tenants_touched: number;
  tenants: { tenant_id: string; tenant_name: string; minutes_saved: number; auto_approvals: number; specs_touched: number }[] };
type Roi = { tasks_completed: number; hours_saved: number; cost_saved: number };
type JRow = { key: string; calls: number; errors: number; usd: number; avg_ms: number | null; avg_confidence: number | null };
type Jev = { range: { key: string }; price_per_1m_usd: [number, number];
  totals: { calls: number; errors: number; tenants: number; usd: number; error_pct: number | null } | Err;
  by_type: JRow[] | Err; by_outcome: JRow[] | Err; by_mode: JRow[] | Err;
  matrix: { decision_type: string; mode: string; outcome: string; n: number }[] | Err; daily: { day: string; calls: number; errors: number }[] | Err };
type MemOp = { n24: number; n14: number; last_age_s: number | null };
type MemSub = { subsystem: string; status: "green" | "red" | "idle"; why: string[]; n24: number; n14: number; err24: number;
  last_age_s: number | null; tenants14: number; ops: Record<string, MemOp> };
type RdN = { n24: number; n14: number };
type RuntimeDiag = { mode: string; last_age_s: number | null; runs: RdN; confirmed: RdN; verified: RdN; asked: RdN; not_reproduced: RdN; oom: RdN; errors: RdN };
type MemHealth = { subsystems: MemSub[]; red: string[]; traffic_24h: number; dead_after_h: number; stores?: Record<string, number | string>;
  runtime_diag?: RuntimeDiag | { error: string } };
const RD_KEYS: [keyof RuntimeDiag, string][] = [["runs", "runs"], ["confirmed", "cause confirmed"], ["verified", "fix verified"],
  ["asked", "asked for evidence"], ["not_reproduced", "not reproduced"], ["oom", "test OOM (fix unverified)"], ["errors", "errors"]];
const MEM_LABEL: Record<string, string> = { repeat: "Repeat step (prior attempts)", lessons: "Lessons", recurrence: "Recurrence → lesson",
  workspace_memory: "Workspace memory", spec_library: "Spec library (+ did-not-work)", continuity: "Conversation continuity", jev: "Jev verdicts" };
type Model = { model: string; calls: number; in_tokens: number; out_tokens: number; usd: number; avg_usd: number; avg_latency_ms: number };

const METRICS: { k: keyof W; label: string; fmt: (v: number | null) => string }[] = [
  { k: "specs_completed", label: "Specs completed", fmt: (v) => fmtNum(v) },
  { k: "approval_rate", label: "Completion rate (terminal specs)", fmt: (v) => fmtPct(v) },
  { k: "cost_per_pr_cents", label: "Cost per PR", fmt: (v) => (v === null ? "—" : fmtUsd(v / 100)) },
  { k: "p50_lead_seconds", label: "Lead time (p50)", fmt: (v) => fmtAge(v) },
  { k: "cache_hit_pct", label: "Prompt cache hit", fmt: (v) => fmtPct(v) },
  { k: "contract_fire_rate", label: "Contract fire rate", fmt: (v) => fmtPct(v) },
];

export default function QualityPage() {
  const { t, range } = useV2();
  const days = rangeDays(range);
  const bench = useApi<Bench>("/api/admin/benchmark", 120_000);
  const jev = useApi<Jev>(`/api/admin/v2/jev?range=${range}`, 120_000);
  const ts = useApi<TS>(`/api/admin/time-saved?days=${days}`, 300_000);
  const roi = useApi<Roi>(`/api/stats/roi?period=${days <= 7 ? "week" : "month"}`, 300_000);
  const models = useApi<Model[]>(`/api/admin/cost/models?days=${days}`, 300_000);
  const mem = useApi<MemHealth>("/api/admin/v2/memory_health", 60_000);
  const j = jev.data;
  const benchErr = bench.data && bench.data.ok === false ? bench.data.error || "benchmark failed" : null;
  return (
    <div>
      <PageHead title={t("quality.title")} meta={<span>pipeline outcomes, value delivered, the Jev judge and model performance · window {range}</span>}
        actions={<button type="button" className="btn" onClick={() => { bench.reload(); jev.reload(); ts.reload(); roi.reload(); models.reload(); }}>↻ {t("act.refresh")}</button>} />
      <div className="stack gap-4">
        <Card title={t("quality.pipeline")} sub="today · yesterday · last 7 days" tight>
          <Section<NonNullable<Bench["metrics"]>> value={bench.data?.metrics} loading={bench.loading} error={bench.error || benchErr} onRetry={bench.reload}>{(m) => (
            <table className="table"><thead><tr><th>Metric</th><th className="r">Today</th><th className="r">Yesterday</th><th className="r">7 days</th></tr></thead>
              <tbody>{METRICS.map((x) => <tr key={x.k}><td>{x.label}</td>
                <td className="r b">{x.fmt(m.today?.[x.k] ?? null)}</td><td className="r">{x.fmt(m.yday?.[x.k] ?? null)}</td><td className="r">{x.fmt(m.week?.[x.k] ?? null)}</td></tr>)}</tbody></table>)}</Section>
        </Card>

        <div id="memory">
        <Card title="Memory & Jev health" sub={mem.data ? `${mem.data.traffic_24h} fresh specs in 24 h · dead after ${mem.data.dead_after_h} h with traffic` : undefined} tight>
          <Section<MemHealth> value={mem.data} loading={mem.loading} error={mem.error} onRetry={mem.reload}>{(m) => (
            <table className="table"><thead><tr><th>Subsystem</th><th>Status</th><th className="r">Events 24 h</th><th className="r">14 d</th>
              <th className="r">Errors 24 h</th><th className="r">Last seen</th><th>By op (24 h / 14 d)</th></tr></thead>
              <tbody>{m.subsystems.map((s) => <tr key={s.subsystem}>
                <td>{MEM_LABEL[s.subsystem] || s.subsystem}</td>
                <td><Badge tone={s.status === "red" ? "danger" : s.status === "green" ? "ok" : "neutral"} title={s.why.join("; ")}>
                  {s.status}</Badge>
                  {s.why.length > 0 && <div className="t2" style={{ fontSize: 12 }}>{s.why.join("; ")}</div>}</td>
                <td className="r b">{fmtNum(s.n24)}</td><td className="r">{fmtNum(s.n14)}</td>
                <td className="r">{fmtNum(s.err24)}</td><td className="r">{s.last_age_s === null ? "—" : fmtAge(s.last_age_s)}</td>
                <td className="mono t2" style={{ fontSize: 12 }}>{Object.entries(s.ops).map(([op, o]) => `${op} ${o.n24}/${o.n14}`).join(" · ") || "—"}</td>
              </tr>)}
              {m.runtime_diag && "runs" in m.runtime_diag && (() => { const rd = m.runtime_diag as RuntimeDiag; return (
                <tr key="runtime_diag">
                  <td>Runtime diagnoser (Phase 9){rd.mode ? ` · ${rd.mode}` : ""}</td>
                  <td><Badge tone={rd.errors.n24 >= 3 ? "danger" : rd.runs.n14 ? "ok" : "neutral"}>{rd.errors.n24 >= 3 ? "red" : rd.runs.n14 ? "green" : "idle"}</Badge></td>
                  <td className="r b">{fmtNum(rd.runs.n24)}</td><td className="r">{fmtNum(rd.runs.n14)}</td>
                  <td className="r">{fmtNum(rd.errors.n24)}</td><td className="r">{rd.last_age_s === null ? "—" : fmtAge(rd.last_age_s)}</td>
                  <td className="mono t2" style={{ fontSize: 12 }}>{RD_KEYS.filter(([k]) => k !== "runs" && k !== "errors").map(([k, l]) => `${l} ${(rd[k] as RdN).n24}/${(rd[k] as RdN).n14}`).join(" · ")}</td>
                </tr>); })()}
              </tbody></table>)}</Section>
        </Card>
        </div>

        <Card title={t("quality.jev")} sub={j ? `priced at $${j.price_per_1m_usd[0]}/1M in · $${j.price_per_1m_usd[1]}/1M out` : undefined}>
          <StaleBanner error={jev.error} hasData={Boolean(j)} onRetry={jev.reload} />
          {!j && !jev.error && <StateBlock state="loading" title={t("state.loading")} />}
          {j && <div className="stack gap-4">
            <Section<Exclude<Jev["totals"], Err>> value={j.totals}>{(x) => (
              <div className="grid c4">
                <Kpi label="Decisions" value={fmtNum(x.calls)} foot={<>{x.tenants} tenants</>} />
                <Kpi label="Errors" value={fmtNum(x.errors)} alert={(x.error_pct ?? 0) > 5} foot={fmtPct(x.error_pct)} />
                <Kpi label="Cost" value={fmtUsd(x.usd)} />
                <Kpi label="Cost / decision" value={x.calls ? fmtUsd(x.usd / x.calls) : null} />
              </div>)}</Section>
            <div className="grid c2">
              <Section<JRow[]> value={j.by_type} empty={(x) => x.length === 0} emptyWhy="Jev made no decisions in this window.">{(rows) => (
                <div><div className="section-title" style={{ marginTop: 0 }}>By decision type</div>
                  <BarList rows={rows.map((r) => ({ key: r.key, label: <span className="mono">{r.key}</span>, value: r.calls, display: fmtNum(r.calls) }))} /></div>)}</Section>
              <Section<JRow[]> value={j.by_outcome} empty={(x) => x.length === 0}>{(rows) => (
                <div><div className="section-title" style={{ marginTop: 0 }}>By outcome</div>
                  <BarList rows={rows.map((r) => ({ key: r.key, label: r.key, value: r.calls, display: fmtNum(r.calls) }))} /></div>)}</Section>
            </div>
            <Section<{ day: string; calls: number }[]> value={j.daily} empty={(x) => x.length === 0}>{(d) => (
              <div style={{ maxWidth: 420 }}><div className="section-title" style={{ marginTop: 0 }}>Daily decisions</div><Spark values={d.map((x) => x.calls)} /></div>)}</Section>
            <Section<{ decision_type: string; mode: string; outcome: string; n: number }[]> value={j.matrix} empty={(x) => x.length === 0}>{(mx) => (
              <div className="card-body tight" style={{ padding: 0 }}><table className="table"><thead><tr><th>Decision type</th><th>Mode</th><th>Outcome</th><th className="r">Count</th></tr></thead>
                <tbody>{mx.slice(0, 40).map((x, i) => <tr key={i}><td className="mono">{x.decision_type}</td><td><span className={`mode ${x.mode === "enforce" ? "enforce" : x.mode === "shadow" ? "shadow" : "off"}`}>{x.mode}</span></td>
                  <td>{x.outcome}</td><td className="r">{fmtNum(x.n)}</td></tr>)}</tbody></table></div>)}</Section>
          </div>}
        </Card>

        <div className="grid c2">
          <Card title={t("quality.value")} sub={`${days}d`}>
            <Section<TS> value={ts.data} loading={ts.loading} error={ts.error} onRetry={ts.reload}>{(x) => (
              <div className="stack gap-3">
                <div className="grid c2">
                  <Kpi label="Hours saved" value={fmtNum(Math.round(x.total_hours_saved))} foot={<>{x.tenants_touched} tenants</>} />
                  <Kpi label="Auto-approvals" value={fmtNum(x.auto_approvals)} foot={<>{x.specs_touched} specs</>} />
                  {roi.data && <><Kpi label="Tasks completed (ROI)" value={fmtNum(roi.data.tasks_completed)} />
                    <Kpi label="Cost saved (ROI)" value={fmtUsd(roi.data.cost_saved)} /></>}
                </div>
                {x.tenants.length > 0 && <BarList rows={x.tenants.slice(0, 8).map((r) => ({ key: r.tenant_id,
                  label: <OpsLink href={`/tenants/${r.tenant_id}`} dir="auto">{r.tenant_name || r.tenant_id}</OpsLink>, value: r.minutes_saved, display: `${Math.round(r.minutes_saved / 60)}h` }))} />}
              </div>)}</Section>
          </Card>
          <Card title={t("quality.models")} sub={`${days}d`} tight>
            <Section<Model[]> value={models.data} loading={models.loading} error={models.error} onRetry={models.reload} empty={(x) => x.length === 0}>{(ms) => (
              <table className="table"><thead><tr><th>Model</th><th className="r">Calls</th><th className="r">Avg cost</th><th className="r">Avg latency</th><th className="r">Total</th></tr></thead>
                <tbody>{ms.map((m) => <tr key={m.model}><td className="mono t2">{m.model}</td><td className="r">{fmtNum(m.calls)}</td><td className="r">{fmtUsd(m.avg_usd)}</td>
                  <td className="r"><bdi>{fmtNum(Math.round(m.avg_latency_ms))} ms</bdi></td><td className="r b">{fmtUsd(m.usd)}</td></tr>)}</tbody></table>)}</Section>
          </Card>
        </div>
      </div>
    </div>
  );
}
