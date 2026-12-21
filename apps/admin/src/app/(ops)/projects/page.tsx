"use client";
// squad-core Projects: one row per registered project — its repositories, its contract (default branch,
// tools that need an approval, API contracts it produces), the tools Squad may use, recent requests, spend.
import { OpsLink } from "@/v2/links";
import { useState } from "react";
import { Callout, Card, StateBlock, fmtAge, fmtUsd, secondsSince } from "@/ui";
import { api } from "@/lib/api";
import { useApi, useV2 } from "@/v2/context";
import { StaleBanner } from "@/v2/Section";
import { StateBadge } from "@/v2/rows";
import { PageHead } from "@/v2/SubNav";
import { RepoChip, Tools, type Project } from "@/v2/projects";

type L = { projects: Project[]; spend_days: number; errors: Record<string, string> };

function AddProject({ onDone }: { onDone: () => void }) {
  const { t } = useV2();
  const [name, setName] = useState("");
  const [repos, setRepos] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const submit = async () => {
    const map: Record<string, string> = {};
    for (const line of repos.split("\n").map((l) => l.trim()).filter(Boolean)) {
      const [role, repo] = line.includes(" ") ? line.split(/\s+/, 2) : [line.split("/").pop() || line, line];
      map[role] = repo;
    }
    setBusy(true); setErr(null);
    try {
      await api("/api/projects", { method: "POST", body: JSON.stringify({ name: name.trim(), repos: map, workspace_id: "default" }) });
      setName(""); setRepos(""); onDone();
    } catch (e) { setErr(e instanceof Error ? e.message : "failed"); } finally { setBusy(false); }
  };
  return (
    <Card title={t("project.add")} sub={t("project.add_why")}>
      <div className="row wrap gap-3" style={{ alignItems: "flex-start" }}>
        <label className="stack" style={{ minWidth: 200 }}><span className="faint xs">{t("project.name")}</span>
          <input value={name} onChange={(e) => setName(e.target.value)} placeholder="my-api" dir="auto" /></label>
        <label className="stack grow" style={{ minWidth: 260 }}><span className="faint xs">{t("project.repos_one_per_line")}</span>
          <textarea rows={2} value={repos} onChange={(e) => setRepos(e.target.value)} placeholder={"api you/my-api\nweb you/my-web"} dir="ltr" /></label>
        <button type="button" className="btn primary" disabled={busy || name.trim().length < 2 || !repos.trim()} onClick={submit}>{t("act.add")}</button>
      </div>
      {err && <Callout tone="danger" title={t("state.error")}>{err}</Callout>}
    </Card>
  );
}

export default function ProjectsPage() {
  const { t } = useV2();
  const r = useApi<L>("/api/admin/v2/projects", 60_000);
  const rows = r.data?.projects || [];
  const errs = Object.entries(r.data?.errors || {});
  const total = rows.reduce((a, p) => a + p.spend_30d_usd, 0);
  return (
    <div>
      <PageHead title={t("projects.title")}
        meta={r.data ? <><span>{rows.length} {t("projects.count")}</span><span className="faint">{t("projects.meta")}</span></> : null}
        actions={<button type="button" className="btn" onClick={r.reload}>↻ {t("act.refresh")}</button>} />
      <StaleBanner error={r.error} hasData={Boolean(r.data)} onRetry={r.reload} />
      {errs.length > 0 && <Callout tone="warn" title={t("state.partial")}>{errs.map(([k, v]) => <div key={k} className="xs">{k}: {v}</div>)}</Callout>}
      <Card tight>
        {!r.data && !r.error && <StateBlock state="loading" title={t("state.loading")} />}
        {r.data && rows.length === 0 && <StateBlock state="empty" title={t("projects.empty")} why={t("projects.empty_why")} />}
        {rows.length > 0 && (
          <table className="table">
            <thead><tr><th>{t("g.project")}</th><th>{t("project.repos")}</th><th>{t("project.contract")}</th><th>{t("project.tools")}</th>
              <th>{t("project.recent")}</th><th className="r">{t("project.spend30")}</th></tr></thead>
            <tbody>{rows.map((p) => (
              <tr key={p.id}>
                <td><OpsLink href={"/projects/" + encodeURIComponent(p.id)}><div className="t1" dir="auto">{p.name}</div><div className="t2 mono" dir="ltr">{p.id}</div></OpsLink></td>
                <td><div className="stack" style={{ gap: 4 }}>{p.repos.length ? p.repos.map((x) => <RepoChip key={x.name} r={x} />) : <span className="faint sm">—</span>}</div></td>
                <td className="sm"><div>{t("project.branch")} <span className="mono" dir="ltr">{p.contract.default_branch}</span></div>
                  <div className="t2">{p.contract.requires_approval.length} {t("project.need_approval")} · {p.contract.api_contracts} {t("project.api_contracts")}</div></td>
                <td><Tools p={p} /></td>
                <td style={{ maxWidth: 360 }}>{p.recent_requests.length === 0 ? <span className="faint sm">{t("project.no_requests")}</span> :
                  <div className="stack" style={{ gap: 4 }}>{p.recent_requests.slice(0, 3).map((q) => (
                    <div key={q.id} className="row" style={{ gap: 6 }}><StateBadge s={q.state} />
                      <span className="truncate sm" dir="auto" style={{ display: "inline-block", maxWidth: 240 }}><OpsLink href={"/specs/" + q.id}>{q.title || q.ref_code || q.id}</OpsLink></span>
                      <span className="faint xs">{fmtAge(secondsSince(q.created_at))}</span></div>))}
                    {p.requests > 3 && <span className="faint xs">+{p.requests - 3} {t("project.more_requests")}</span>}</div>}</td>
                <td className="r b"><bdi>{fmtUsd(p.spend_30d_usd)}</bdi><div className="t2 xs">{p.spend_30d_calls} {t("project.calls")}</div></td>
              </tr>))}
            </tbody>
            <tfoot><tr><td colSpan={5}>{t("project.total_n")} ({rows.length})</td><td className="r b"><bdi>{fmtUsd(total)}</bdi></td></tr></tfoot>
          </table>
        )}
      </Card>
      <div style={{ marginTop: "var(--s-4)" }}><AddProject onDone={r.reload} /></div>
    </div>
  );
}
