"use client";
import { useMemo, useState } from "react";
import { Badge, Card, Chips, Drawer, Freshness, Kpi, StateBlock, fmtAge, secondsSince } from "@/ui";
import { api } from "@/lib/api";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { StateBadge } from "@/v2/rows";

type Err = { error: string };
type Job = { id: string; job_type: string; status: string; tenant_id: string; tenant_name: string | null; attempts: number; max_attempts: number; mode: string | null;
  run_after: string | null; lease_owner: string | null; lease_expires_at: string | null; heartbeat_age_s: number | null; created_at: string; completed_at: string | null; error: string; recurring: boolean };
type R = { counts: { queue: string; status: string; n: number }[] | Err;
  types: { job_type: string; ready: number; scheduled: number; running: number; dead: number; done_24h: number; last_done: string | null }[] | Err;
  jobs: Job[] | Err; workers: { lease_owner: string; jobs: number; freshest_hb_s: number; stalest_hb_s: number; expired: number }[] | Err;
  locks: { name: string; holder: string; acquired_at: string; renewed_at: string; age_s: number }[] | Err;
  inbox: { provider: string; kind: string; status: string; n: number; last_at: string }[] | Err };
type F = "" | "queued" | "leased" | "dead" | "completed" | "cancelled";
const INTERVAL = 15_000;

export default function JobsPage() {
  const { t } = useV2();
  const [f, setF] = useState<F>(() => (typeof window !== "undefined" ? (new URLSearchParams(window.location.search).get("status") as F) : "") || "");
  const r = useApi<R>(`/api/admin/v2/jobs${f ? `?status=${f}` : ""}`, INTERVAL);
  const [act, setAct] = useState<{ job: Job; action: "retry" | "discard" } | null>(null);
  const [reason, setReason] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const d = r.data;
  const sum = useMemo(() => {
    const out: Record<string, number> = {};
    if (d && Array.isArray(d.counts)) for (const c of d.counts) if (c.queue === "agent") out[c.status] = (out[c.status] || 0) + c.n;
    return out;
  }, [d]);
  const run = async () => {
    if (!act) return;
    setErr(null);
    try { await api(`/api/admin/v2/jobs/${encodeURIComponent(act.job.id)}/${act.action}`, { method: "POST", body: JSON.stringify({ reason }) }); setAct(null); setReason(""); r.reload(); }
    catch (e) { setErr(e instanceof Error ? e.message : "failed"); }
  };
  return (
    <div>
      <div className="page-head"><div><h1>{t("jobs.title")}</h1>
        <div className="meta"><span>Postgres durable queue (<span className="mono">jobs</span>, queue=agent)</span><Freshness at={r.at} intervalMs={INTERVAL} /></div></div>
        <div className="actions"><button type="button" className="btn" onClick={r.reload}>↻ {t("act.refresh")}</button></div></div>
      <StaleBanner error={r.error} hasData={Boolean(d)} onRetry={r.reload} />
      {!d && !r.error && <StateBlock state="loading" title={t("state.loading")} />}
      {d && (
        <div className="stack gap-4">
          <Section<Exclude<R["counts"], Err>> value={d.counts}>{() => (
            <div className="grid c5">
              <Kpi label="Queued" value={sum.queued ?? 0} /><Kpi label="Running (leased)" value={sum.leased ?? 0} />
              <Kpi label="Dead letter" value={sum.dead ?? 0} alert={(sum.dead ?? 0) > 0} />
              <Kpi label="Completed 24h" value={sum.completed ?? 0} /><Kpi label="Cancelled 24h" value={sum.cancelled ?? 0} />
            </div>)}</Section>
          <div className="grid c-2-1">
            <Card title="By job type" tight><Section<Exclude<R["types"], Err>> value={d.types} empty={(x) => x.length === 0}>{(ts) => (
              <table className="table"><thead><tr><th>Type</th><th className="r">Ready</th><th className="r">Scheduled</th><th className="r">Running</th><th className="r">Dead</th><th className="r">Done 24h</th><th className="r">Last done</th></tr></thead>
                <tbody>{ts.map((x) => <tr key={x.job_type}><td className="mono">{x.job_type}</td><td className="r">{x.ready}</td><td className="r faint">{x.scheduled}</td><td className="r">{x.running}</td>
                  <td className={`r ${x.dead ? "danger b" : ""}`}>{x.dead}</td><td className="r">{x.done_24h}</td><td className="r">{fmtAge(secondsSince(x.last_done))}</td></tr>)}</tbody></table>)}</Section></Card>
            <div className="stack gap-4">
              <Card title={t("jobs.workers")} tight><Section<Exclude<R["workers"], Err>> value={d.workers} empty={(x) => x.length === 0} emptyWhy="No job is leased right now.">{(ws) => (
                <table className="table"><tbody>{ws.map((w) => <tr key={w.lease_owner}><td className="mono t2">{w.lease_owner}</td><td className="r">{w.jobs} jobs</td><td className={`r ${w.stalest_hb_s > 120 ? "warn" : ""}`}>hb {fmtAge(w.stalest_hb_s)}</td>{w.expired > 0 && <td><Badge tone="danger">{w.expired} expired</Badge></td>}</tr>)}</tbody></table>)}</Section></Card>
              <Card title={t("jobs.locks")} tight><Section<Exclude<R["locks"], Err>> value={d.locks} empty={(x) => x.length === 0}>{(ls) => (
                <table className="table"><tbody>{ls.map((l) => <tr key={l.name}><td className="mono">{l.name}</td><td className="t2">{l.holder}</td><td className="r">{fmtAge(l.age_s)}</td></tr>)}</tbody></table>)}</Section></Card>
              <Card title={t("jobs.inbox")} tight><Section<Exclude<R["inbox"], Err>> value={d.inbox} empty={(x) => x.length === 0}>{(ib) => (
                <table className="table"><tbody>{ib.map((x) => <tr key={x.provider + x.kind + x.status}><td>{x.provider} · {x.kind}</td><td><StateBadge s={x.status} /></td><td className="r">{x.n}</td></tr>)}</tbody></table>)}</Section></Card>
            </div>
          </div>
          <div className="toolbar"><Chips<F> value={f} onChange={setF} options={[{ key: "", label: "Recent" }, { key: "dead", label: "Dead letter", count: sum.dead }, { key: "leased", label: "Running" }, { key: "queued", label: "Queued" }, { key: "completed", label: "Completed" }, { key: "cancelled", label: "Cancelled" }]} /></div>
          <Card tight><Section<Job[]> value={d.jobs} empty={(x) => x.length === 0}>{(js) => (
            <table className="table"><thead><tr><th>Job</th><th>Status</th><th>Tenant</th><th className="r">Attempts</th><th>Lease / error</th><th className="r">When</th><th /></tr></thead>
              <tbody>{js.map((j) => (
                <tr key={j.id}>
                  <td><div className="t1 mono">{j.job_type}{j.recurring && <span className="faint"> ↻</span>}</div><div className="t2 mono">{j.id}</div></td>
                  <td><StateBadge s={j.status} /></td><td className="t2">{j.tenant_name || j.tenant_id}</td>
                  <td className="r">{j.attempts}/{j.max_attempts}</td>
                  <td className="t2 truncate" style={{ maxWidth: 300 }}>{j.status === "leased" ? <>{j.lease_owner} · hb {fmtAge(j.heartbeat_age_s)}</> : j.error}</td>
                  <td className="r">{fmtAge(secondsSince(j.completed_at || j.run_after || j.created_at))}</td>
                  <td className="r">{j.status === "dead" && <div className="row"><button type="button" className="btn sm" onClick={() => setAct({ job: j, action: "retry" })}>{t("jobs.retry")}</button><button type="button" className="btn sm danger" onClick={() => setAct({ job: j, action: "discard" })}>{t("jobs.discard")}</button></div>}</td>
                </tr>))}</tbody></table>)}</Section></Card>
        </div>
      )}
      <Drawer open={Boolean(act)} onClose={() => { setAct(null); setErr(null); }} title={<>{act?.action === "retry" ? t("jobs.retry") : t("jobs.discard")} · <span className="mono">{act?.job.job_type}</span></>}
        footer={<><button type="button" className="btn" onClick={() => setAct(null)}>{t("act.cancel")}</button><button type="button" className={`btn ${act?.action === "discard" ? "danger" : "primary"}`} disabled={reason.trim().length < 4} onClick={run}>{t("act.confirm")}</button></>}>
        <div className="stack gap-3">
          <p className="sm muted">{act?.action === "retry" ? "Re-queues this dead job now with attempts reset to 0." : "Marks this dead job cancelled; it will not run again."} Written to audit_log with your reason.</p>
          {act?.job.error && <div className="callout danger"><div className="t">Last error</div>{act.job.error}</div>}
          <label className="sm muted">{t("act.reason")}</label>
          <textarea className="input" value={reason} onChange={(e) => setReason(e.target.value)} />
          {err && <StateBlock state="error" title={t("state.error")} why={err} />}
        </div>
      </Drawer>
    </div>
  );
}
