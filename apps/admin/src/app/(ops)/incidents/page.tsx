"use client";
import { useState } from "react";
import { Badge, Card, Chips, Freshness, fmtAge, fmtNum, secondsSince } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { OpsLink } from "@/v2/links";
import { StateBadge } from "@/v2/rows";
import { ActionDrawer, Field } from "@/v2/actions";
import { PageHead } from "@/v2/SubNav";

type Inc = { id: number; tenant_id: string; project_id: string; fingerprint: string; source: string; title: string; sample: string;
  level: string; count: number; status: string; spec_id: string; pr_url: string; first_seen: string; last_seen: string };
type R = { ok: boolean; mode: string; count: number; incidents: Inc[] };
const STATUSES = ["new", "fixing", "queued", "fixed", "ignored", "snoozed"] as const;
type St = (typeof STATUSES)[number];
const INTERVAL = 30_000;

export default function IncidentsPage() {
  const { t } = useV2();
  const [st, setSt] = useState<St>("new");
  const r = useApi<R>(`/api/admin/log-incidents?status=${st}&limit=200`, INTERVAL);
  const [act, setAct] = useState<{ kind: "status" | "fix" | "sweep"; inc?: Inc } | null>(null);
  const [to, setTo] = useState<St>("ignored");
  const d = r.data;
  return (
    <div>
      <PageHead title={t("incidents.title")}
        meta={<><span>Errors grouped from the live logs of connected projects (Sentry / CloudWatch)</span>
          {d && <Badge tone={d.mode === "on" ? "ok" : d.mode === "shadow" ? "purple" : "neutral"}>mode: {d.mode}</Badge>}<Freshness at={r.at} intervalMs={INTERVAL} /></>}
        actions={<><button type="button" className="btn" onClick={() => setAct({ kind: "sweep" })}>{t("act.run")} sweep</button>
          <button type="button" className="btn" onClick={r.reload}>↻ {t("act.refresh")}</button></>} />
      <div className="toolbar"><Chips<St> value={st} onChange={setSt} options={STATUSES.map((s) => ({ key: s, label: s, count: s === st ? d?.count : undefined }))} /></div>
      <StaleBanner error={r.error} hasData={Boolean(d)} onRetry={r.reload} />
      <Card tight>
        <Section<Inc[]> value={d?.incidents} loading={r.loading} error={r.error} onRetry={r.reload} empty={(x) => x.length === 0} clear={st === "new"}
          emptyWhy={st === "new" ? "No new error incidents from connected projects." : undefined}>{(xs) => (
          <table className="table"><thead><tr><th>Incident</th><th>Level</th><th className="r">Events</th><th>Status</th><th className="r">Last seen</th><th>Fix</th><th /></tr></thead>
            <tbody>{xs.map((x) => (
              <tr key={x.id}>
                <td><div className="t1 truncate" style={{ maxWidth: 420 }} dir="auto">{x.title}</div>
                  <div className="t2"><span className="mono">#{x.id}</span> · {x.source} · <OpsLink className="link" href={`/tenants/${x.tenant_id}`}>{x.tenant_id}</OpsLink></div></td>
                <td><Badge tone={x.level === "error" || x.level === "fatal" ? "danger" : "warn"} nodot>{x.level}</Badge></td>
                <td className="r">{fmtNum(x.count)}</td><td><StateBadge s={x.status} /></td>
                <td className="r">{fmtAge(secondsSince(x.last_seen))}</td>
                <td>{x.pr_url ? <a className="link" href={x.pr_url} target="_blank" rel="noreferrer">PR ↗</a> : x.spec_id ? <OpsLink className="link mono" href={`/specs/${x.spec_id}`}>spec</OpsLink> : <span className="faint">—</span>}</td>
                <td className="r"><div className="row" style={{ justifyContent: "flex-end" }}>
                  {["new", "snoozed", "ignored"].includes(x.status) && <button type="button" className="btn sm" onClick={() => setAct({ kind: "fix", inc: x })}>{t("act.fix")}</button>}
                  <button type="button" className="btn sm" onClick={() => { setTo(x.status === "new" ? "ignored" : "new"); setAct({ kind: "status", inc: x }); }}>{t("act.edit")}</button>
                </div></td>
              </tr>))}</tbody></table>)}</Section>
      </Card>
      <ActionDrawer open={act?.kind === "status"} onClose={() => { setAct(null); r.reload(); }} title={<>Status · #{act?.inc?.id}</>}
        fields={<Field label="New status"><select className="input" value={to} onChange={(e) => setTo(e.target.value as St)}>
          {["new", "ignored", "snoozed", "fixed"].map((s) => <option key={s} value={s}>{s}</option>)}</select></Field>}
        request={() => ({ method: "POST", path: `/api/admin/log-incidents/${act?.inc?.id}/status`, body: { status: to } })} />
      <ActionDrawer open={act?.kind === "fix"} onClose={() => { setAct(null); r.reload(); }} title={<>{t("act.fix")} · #{act?.inc?.id}</>}
        describe="Squad opens a fix PR for this incident in the background and notifies the tenant's approvers; the PR is recorded on the incident."
        request={() => ({ method: "POST", path: `/api/admin/log-incidents/${act?.inc?.id}/fix` })} />
      <ActionDrawer<{ recorded?: number; scanned?: number; mode?: string }> open={act?.kind === "sweep"} onClose={() => { setAct(null); r.reload(); }}
        title="Run incident sweep" describe="One ingest pass over every connected project (records error signals as incidents)."
        request={() => ({ method: "POST", path: "/api/admin/log-incidents/sweep" })}
        result={(x) => <>scanned {x.scanned ?? "—"} · recorded {x.recorded ?? "—"} · mode {x.mode ?? "—"}</>} />
    </div>
  );
}
