"use client";
import { use, useState } from "react";
import { Badge, Card, Kpi, StateBlock, Tabs, fmtAge, fmtNum, fmtUsd } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { OpsLink } from "@/v2/links";
import { StateBadge } from "@/v2/rows";
import { ActionDrawer } from "@/v2/actions";
import { healSummary, type HealResult } from "@/v2/specs";

type Stage = { name: string; status: string; started_at: string | null; finished_at: string | null; cost_cents: number; calls: number };
type Milestone = { id: string; status: string; title: string; project_name: string | null; pr_url: string; pr_branch: string;
  commit_sha: string; heartbeat_age_seconds: number | null; last_error: string; updated_at: string | null };
type Todo = { id: string; order_idx: number; state: string; title: string; milestones: Milestone[] };
type Call = { ts: string | null; stage: string; model: string; in_tokens: number; out_tokens: number; cache_read: number; latency_ms: number; amount_cents: number };
type Snap = { ok: boolean; error?: string; spec?: { id: string; state: string; scope_hint: string | null; created_at: string; updated_at: string;
  tenant_id: string | null; tenant_name: string | null; session_id: string | null; user_message: string | null; idle_seconds: number };
  stages?: Stage[]; todos?: Todo[]; recent_calls?: Call[] };
type Ev = { ts: number; kind: string; stage: string; summary: string; todo?: string | number | null; project?: string | null };
type Trace = { count: number; counts: Record<string, number>; events: Ev[]; note?: string };
type TabK = "timeline" | "todos" | "calls" | "trace";

export default function SpecDetail({ params }: { params: Promise<{ id: string }> }) {
  const { id } = use(params);
  const { t } = useV2();
  const r = useApi<Snap>(`/api/admin/specs/${encodeURIComponent(id)}/timeline`, 15_000);
  const [tab, setTab] = useState<TabK>("timeline");
  const tr = useApi<Trace>(tab === "trace" ? `/api/admin/specs/${encodeURIComponent(id)}/events` : null);
  const [heal, setHeal] = useState(false);
  const d = r.data;
  const s = d?.spec;
  const cost = (d?.stages || []).reduce((a, x) => a + (x.cost_cents || 0), 0) / 100;
  const ms = (d?.todos || []).flatMap((x) => x.milestones);
  return (
    <div>
      <div className="crumbs"><OpsLink href="/specs">{t("specs.title")}</OpsLink><span>/</span><span className="mono">{id.slice(-14)}</span></div>
      <StaleBanner error={r.error || (d && d.ok === false ? d.error || "spec not found" : null)} hasData={Boolean(s)} onRetry={r.reload} />
      {!d && !r.error && <StateBlock state="loading" title={t("state.loading")} />}
      {s && (
        <>
          <div className="page-head">
            <div>
              <h1 className="truncate" dir="auto" style={{ maxWidth: "100%" }}>{(s.user_message || s.id).slice(0, 120)}</h1>
              <div className="meta"><StateBadge s={s.state} />
                {s.tenant_id && <OpsLink className="link" href={`/tenants/${s.tenant_id}`}>{s.tenant_name || s.tenant_id}</OpsLink>}
                <span className="mono faint">{s.id}</span>{s.scope_hint && <Badge tone="neutral" nodot>{s.scope_hint}</Badge>}
                <span className="faint">created {s.created_at?.slice(0, 16).replace("T", " ")}</span></div>
            </div>
            <div className="actions">
              <button type="button" className="btn" data-act="heal" onClick={() => setHeal(true)}>{t("act.heal")}</button>
              <button type="button" className="btn" onClick={r.reload}>↻ {t("act.refresh")}</button>
            </div>
          </div>
          <div className="grid c4" style={{ marginBottom: 16 }}>
            <Kpi label="Idle" value={fmtAge(s.idle_seconds)} alert={s.idle_seconds > 1800} />
            <Kpi label="Milestones" value={`${ms.filter((m) => m.status === "complete").length}/${ms.length}`} />
            <Kpi label="LLM cost" value={fmtUsd(cost)} foot={<>{fmtNum((d?.stages || []).reduce((a, x) => a + x.calls, 0))} calls</>} />
            <Kpi label="PRs" value={ms.filter((m) => m.pr_url).length} />
          </div>
          {s.user_message && <Card title="Request" className="mb"><div dir="auto" style={{ whiteSpace: "pre-wrap" }}>{s.user_message}</div></Card>}
          <div style={{ height: 16 }} />
          <Tabs<TabK> value={tab} onChange={setTab} items={[
            { key: "timeline", label: t("spec.stages"), count: d?.stages?.length ?? null },
            { key: "todos", label: t("spec.todos"), count: d?.todos?.length ?? null },
            { key: "calls", label: t("spec.calls"), count: d?.recent_calls?.length ?? null },
            { key: "trace", label: t("spec.trace") }]} />
          {tab === "timeline" && <Card tight><Section<Stage[]> value={d?.stages} loading={false} empty={(x) => x.length === 0}>{(st) => (
            <table className="table"><thead><tr><th>Stage</th><th>Status</th><th>Started</th><th className="r">Took</th><th className="r">Calls</th><th className="r">Cost</th></tr></thead>
              <tbody>{st.map((x) => {
                const took = x.started_at && x.finished_at ? (Date.parse(x.finished_at) - Date.parse(x.started_at)) / 1000 : null;
                return <tr key={x.name}><td className="mono">{x.name}</td><td><StateBadge s={x.status} /></td>
                  <td className="t2">{x.started_at?.slice(11, 19) || "—"}</td><td className="r">{fmtAge(took)}</td>
                  <td className="r">{x.calls}</td><td className="r">{fmtUsd(x.cost_cents / 100)}</td></tr>;
              })}</tbody></table>)}</Section></Card>}
          {tab === "todos" && <Section<Todo[]> value={d?.todos} loading={false} empty={(x) => x.length === 0}>{(todos) => (
            <div className="stack gap-3">{todos.map((td) => (
              <Card key={td.id} title={<span dir="auto">{td.order_idx + 1}. {td.title}</span>} right={<StateBadge s={td.state} />} tight>
                {td.milestones.length === 0 ? <StateBlock state="empty" title="No milestones yet" /> :
                  <table className="table"><tbody>{td.milestones.map((m) => (
                    <tr key={m.id}><td><div className="t1" dir="auto">{m.title}</div><div className="t2">{m.project_name || ""} {m.pr_branch && <span className="mono">· {m.pr_branch}</span>}</div>
                      {m.last_error && <div className="t2 danger truncate" style={{ maxWidth: 420 }}>{m.last_error}</div>}</td>
                      <td><StateBadge s={m.status} /></td>
                      <td className="r t2">{m.heartbeat_age_seconds !== null ? <>hb {fmtAge(m.heartbeat_age_seconds)}</> : ""}</td>
                      <td className="r">{m.pr_url ? <a className="link" href={m.pr_url} target="_blank" rel="noreferrer">PR ↗</a> : <span className="faint">—</span>}</td></tr>))}
                  </tbody></table>}
              </Card>))}</div>)}</Section>}
          {tab === "calls" && <Card tight><Section<Call[]> value={d?.recent_calls} loading={false} empty={(x) => x.length === 0}>{(cs) => (
            <table className="table"><thead><tr><th>When</th><th>Stage</th><th>Model</th><th className="r">In</th><th className="r">Out</th><th className="r">Cache</th><th className="r">Latency</th><th className="r">Cost</th></tr></thead>
              <tbody>{cs.map((x, i) => <tr key={i}><td className="t2">{x.ts?.slice(11, 19) || "—"}</td><td className="mono">{x.stage}</td><td className="mono t2">{x.model}</td>
                <td className="r">{fmtNum(x.in_tokens)}</td><td className="r">{fmtNum(x.out_tokens)}</td><td className="r">{fmtNum(x.cache_read)}</td>
                <td className="r"><bdi>{fmtNum(x.latency_ms)} ms</bdi></td><td className="r">{fmtUsd(x.amount_cents / 100)}</td></tr>)}</tbody></table>)}</Section></Card>}
          {tab === "trace" && <Card tight foot={tr.data?.note}><Section<Ev[]> value={tr.data?.events} loading={tr.loading} error={tr.error} onRetry={tr.reload} empty={(x) => x.length === 0}>{(evs) => (
            <table className="table"><thead><tr><th>When</th><th>Kind</th><th>Stage</th><th>Summary</th></tr></thead>
              <tbody>{evs.map((e, i) => <tr key={i}><td className="t2">{new Date(e.ts * (e.ts < 1e12 ? 1000 : 1)).toISOString().slice(11, 19)}</td>
                <td><Badge tone={/fail|error/.test(e.kind) ? "danger" : "neutral"} nodot>{e.kind}</Badge></td><td className="mono t2">{e.stage}</td>
                <td className="truncate" style={{ maxWidth: 520 }} dir="auto">{e.summary}</td></tr>)}</tbody></table>)}</Section></Card>}
        </>
      )}
      <ActionDrawer<HealResult> open={heal} onClose={() => { setHeal(false); r.reload(); }} title={<>{t("act.heal")} · <span className="mono">{id.slice(-12)}</span></>}
        describe="Diagnose-then-act recovery: inspects the spec, its milestones and workspace, then takes the single safest action (or none)."
        request={() => ({ method: "POST", path: `/api/admin/specs/${encodeURIComponent(id)}/heal` })} result={healSummary} />
    </div>
  );
}
