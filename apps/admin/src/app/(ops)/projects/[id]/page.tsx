"use client";
// squad-core project detail: repositories (+ index status), contract, allowed tools, recent requests with
// their pull requests, and the last 30 days of spend by stage and by model.
import { OpsLink } from "@/v2/links";
import { use } from "react";
import { Badge, BarList, Callout, Card, Kpi, StateBlock, Tag, fmtAge, fmtUsd, secondsSince } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { StaleBanner } from "@/v2/Section";
import { StateBadge } from "@/v2/rows";
import { PageHead } from "@/v2/SubNav";
import { Tools, type Project } from "@/v2/projects";

type Err = { error: string };
type B = { key: string; usd: number; calls: number }[];
type D = { project: Project; spend_days: number; by_stage: B | Err; by_model: B | Err; errors: Record<string, string> };

function Bars({ rows }: { rows: B | Err }) {
  const { t } = useV2();
  if (!Array.isArray(rows)) return <StateBlock state="error" title={t("state.error")} why={rows.error} />;
  if (rows.length === 0) return <StateBlock state="empty" title={t("state.empty")} why={t("project.no_spend")} />;
  return <BarList rows={rows.map((x) => ({ key: x.key, label: <span className="mono sm" dir="ltr">{x.key}</span>, value: x.usd,
    display: <bdi>{fmtUsd(x.usd)} · {x.calls}</bdi> }))} />;
}

export default function ProjectDetail({ params }: { params: Promise<{ id: string }> }) {
  const { id } = use(params);
  const { t } = useV2();
  const r = useApi<D>("/api/admin/v2/projects/" + encodeURIComponent(id), 60_000);
  const d = r.data;
  const p = d?.project;
  const errs = Object.entries(d?.errors || {});
  return (
    <div>
      <div className="crumbs"><OpsLink href="/projects">{t("projects.title")}</OpsLink><span>/</span><span dir="auto">{p?.name || id}</span></div>
      <StaleBanner error={r.error} hasData={Boolean(d)} onRetry={r.reload} />
      {!d && !r.error && <StateBlock state="loading" title={t("state.loading")} />}
      {p && (
        <div className="stack gap-4">
          <PageHead title={<span dir="auto">{p.name}</span>} meta={<span className="mono" dir="ltr">{p.id}</span>}
            actions={<button type="button" className="btn" onClick={r.reload}>↻ {t("act.refresh")}</button>} />
          {errs.length > 0 && <Callout tone="warn" title={t("state.partial")}>{errs.map(([k, v]) => <div key={k} className="xs">{k}: {v}</div>)}</Callout>}
          <div className="grid c4">
            <Kpi label={t("project.repos")} value={p.repos.length} foot={p.repos.filter((x) => x.status === "ready").length + " " + t("project.indexed")} />
            <Kpi label={t("project.requests")} value={p.requests} />
            <Kpi label={t("project.api_contracts")} value={p.contract.api_contracts} />
            <Kpi label={t("project.spend30")} value={fmtUsd(p.spend_30d_usd)} foot={p.spend_30d_calls + " " + t("project.calls")} />
          </div>
          <div className="grid c2">
            <Card title={t("project.repos")} tight>
              {p.repos.length === 0 ? <StateBlock state="empty" title={t("state.empty")} /> : (
                <table className="table"><thead><tr><th>{t("project.repo")}</th><th>{t("project.branch")}</th><th>{t("project.index")}</th><th className="r">{t("project.files")}</th></tr></thead>
                  <tbody>{p.repos.map((x) => <tr key={x.name}><td><div className="mono t1" dir="ltr">{x.name}</div><div className="t2 mono xs" dir="ltr">{x.url}</div></td>
                    <td className="mono sm" dir="ltr">{x.branch || p.contract.default_branch}</td>
                    <td><Badge tone={x.status === "ready" ? "ok" : x.status ? "warn" : "neutral"} nodot>{x.status || t("project.not_indexed")}</Badge>
                      {x.indexed_at && <div className="t2 xs">{fmtAge(secondsSince(x.indexed_at))}</div>}</td>
                    <td className="r">{x.files ?? "—"}</td></tr>)}</tbody></table>)}
            </Card>
            <Card title={t("project.contract")}>
              <div className="stack gap-3">
                <div className="row wrap"><span className="faint sm">{t("project.branch")}</span><span className="mono" dir="ltr">{p.contract.default_branch}</span></div>
                <div className="row wrap"><span className="faint sm">{t("project.approval_label")}</span>
                  {p.contract.requires_approval.length ? p.contract.requires_approval.map((x) => <Tag key={x}>{x}</Tag>) : <span className="faint sm">{t("project.none")}</span>}</div>
                <div className="row wrap"><span className="faint sm">{t("project.tools")}</span><Tools p={p} max={12} /></div>
                {p.contract.contracts.length === 0 ? <span className="faint sm">{t("project.no_contracts")}</span> : (
                  <table className="table"><thead><tr><th>{t("project.endpoint")}</th><th>{t("project.status")}</th><th className="r">{t("project.updated")}</th></tr></thead>
                    <tbody>{p.contract.contracts.map((c) => <tr key={c.contract_id}><td className="mono sm" dir="ltr">{c.method} {c.path || c.contract_id}</td>
                      <td><StateBadge s={c.status} /></td><td className="r xs">{fmtAge(secondsSince(c.updated_at))}</td></tr>)}</tbody></table>)}
              </div>
            </Card>
          </div>
          <Card title={t("project.recent")} tight>
            {p.recent_requests.length === 0 ? <StateBlock state="empty" title={t("project.no_requests")} /> : (
              <table className="table"><thead><tr><th>{t("project.request")}</th><th>{t("project.status")}</th><th>PR</th><th className="r">{t("project.created")}</th></tr></thead>
                <tbody>{p.recent_requests.map((q) => <tr key={q.id}>
                  <td><OpsLink href={"/specs/" + q.id}><div className="t1" dir="auto">{q.title || q.id}</div><div className="t2 mono" dir="ltr">{q.ref_code || q.id}</div></OpsLink></td>
                  <td><StateBadge s={q.state} /></td>
                  <td>{(q.prs || []).length ? (q.prs || []).map((u) => <div key={u}><a className="link mono xs" dir="ltr" href={u} target="_blank" rel="noreferrer">{u.replace("https://github.com/", "")}</a></div>) : <span className="faint">—</span>}</td>
                  <td className="r xs">{fmtAge(secondsSince(q.created_at))}</td></tr>)}</tbody></table>)}
          </Card>
          <div className="grid c2">
            <Card title={t("project.by_stage")} sub={d.spend_days + "d"}><Bars rows={d.by_stage} /></Card>
            <Card title={t("project.by_model")} sub={d.spend_days + "d"}><Bars rows={d.by_model} /></Card>
          </div>
        </div>
      )}
    </div>
  );
}
