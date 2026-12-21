"use client";
import { Fragment, useState } from "react";
import { Badge, Card, Health, Kpi, StateBlock, fmtAge, fmtNum } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { ActionDrawer } from "@/v2/actions";
import { PageHead, SubNav } from "@/v2/SubNav";

type Infra = { instance: { platform: string; python: string; hostname: string; pid: number; workers: number; uptime_s: number };
  memory: { total_mb: number; available_mb: number; process_mb: number }; disk: { total_gb: number; used_gb: number; free_gb: number; used_pct: number };
  cpu_load: { "1m": number; "5m": number; "15m": number }; environment: Record<string, string>; services: Record<string, string> };
type Agent = { name: string; id: string; category: string; status: string; uptime_seconds: number | null; error_count: number };
type Agents = { overall_status: string; checked_at: string; agents: Agent[] };
const st = (s: string) => (/healthy|ok|up|running/.test(s) ? "ok" : /degraded|warn|slow/.test(s) ? "warn" : "danger");

export default function InfraPage() {
  const { t } = useV2();
  const r = useApi<Infra>("/api/ops/infrastructure", 30_000);
  const ag = useApi<Agents>("/api/agents/status", 60_000);
  const [restart, setRestart] = useState(false);
  const d = r.data;
  return (
    <div>
      <PageHead title={t("infra.title")} meta={<span>this API instance · services · background agents</span>}
        actions={<><button type="button" className="btn danger" onClick={() => setRestart(true)}>{t("act.restart")}</button>
          <button type="button" className="btn" onClick={() => { r.reload(); ag.reload(); }}>↻ {t("act.refresh")}</button></>} />
      <SubNav section="infra" />
      <StaleBanner error={r.error} hasData={Boolean(d)} onRetry={r.reload} />
      {!d && !r.error && <StateBlock state="loading" title={t("state.loading")} />}
      {d && <div className="stack gap-4">
        <Health tiles={Object.entries(d.services || {}).map(([k, v]) => ({ key: k, label: k, value: v, status: st(v) }))} />
        <div className="grid c4">
          <Kpi label="Uptime" value={fmtAge(d.instance.uptime_s)} foot={<>{d.instance.workers} workers · pid {d.instance.pid}</>} />
          <Kpi label="CPU load" value={d.cpu_load["1m"].toFixed(2)} foot={<>5m {d.cpu_load["5m"].toFixed(2)} · 15m {d.cpu_load["15m"].toFixed(2)}</>} />
          <Kpi label="Memory free" value={<>{fmtNum(d.memory.available_mb)} MB</>} foot={<>of {fmtNum(d.memory.total_mb)} · process {fmtNum(d.memory.process_mb)} MB</>} alert={d.memory.available_mb < 300} />
          <Kpi label="Disk used" value={<>{d.disk.used_pct}%</>} foot={<>{d.disk.free_gb} GB free of {d.disk.total_gb}</>} alert={d.disk.used_pct > 85} />
        </div>
        <div className="grid c-2-1">
          <Card tight title={t("infra.agents")} sub={ag.data?.overall_status}>
            <Section<Agent[]> value={ag.data?.agents} loading={ag.loading} error={ag.error} onRetry={ag.reload} empty={(x) => x.length === 0}>{(xs) => (
              <table className="table"><thead><tr><th>Agent</th><th>Category</th><th>Status</th><th className="r">Errors</th><th className="r">Up</th></tr></thead>
                <tbody>{xs.map((a) => <tr key={a.id}><td className="t1">{a.name}</td><td className="t2">{a.category}</td><td><Badge tone={st(a.status)}>{a.status}</Badge></td>
                  <td className={`r ${a.error_count ? "danger" : ""}`}>{a.error_count}</td><td className="r">{fmtAge(a.uptime_seconds)}</td></tr>)}</tbody></table>)}</Section>
          </Card>
          <Card title="Instance">
            <dl className="kv"><dt>Host</dt><dd className="mono">{d.instance.hostname}</dd><dt>Python</dt><dd>{d.instance.python}</dd>
              <dt>Platform</dt><dd className="xs">{d.instance.platform}</dd>
              {Object.entries(d.environment || {}).map(([k, v]) => <Fragment key={k}><dt className="mono xs">{k}</dt><dd className="xs">{v}</dd></Fragment>)}</dl>
          </Card>
        </div>
      </div>}
      <ActionDrawer open={restart} onClose={() => { setRestart(false); r.reload(); }} danger title={t("act.restart")} confirmLabel={t("act.restart")}
        describe="Sends SIGHUP to the API's process manager: workers restart gracefully one by one (in-flight requests finish). Use when a worker is wedged."
        request={() => ({ method: "POST", path: "/api/ops/restart-worker" })} />
    </div>
  );
}
