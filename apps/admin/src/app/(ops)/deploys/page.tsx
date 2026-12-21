"use client";
import { Badge, Card, Kpi, StateBlock, fmtAge, secondsSince } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { PageHead } from "@/v2/SubNav";

type Err = { error: string };
type Ev = { id: number; at: string; event: string; sha: string; actor: string; title: string; env: string; run_url: string; duration_s: number | null; reason: string };
type R = { process: { started_at: string; uptime_s: number; instance: string }; events: Ev[] | Err; alembic: { current: string | null } | Err };
type Mig = { file: string; revision: string };
type DbState = { current_revision: string | null; total_tables: number; migrations: Mig[]; pending_migrations: Mig[] };
const tone = (e: string) => (/fail|severe|rollback/.test(e) ? "danger" : /success/.test(e) ? "ok" : "info");

export default function DeploysPage() {
  const { t } = useV2();
  const r = useApi<R>("/api/admin/v2/deploys", 60_000);
  const db = useApi<DbState>("/api/ops/db-state", 300_000);
  const d = r.data;
  const al = d && !("error" in d.alembic) ? d.alembic : null;
  return (
    <div>
      <PageHead title={t("deploys.title")} meta={<span>GitHub Actions → Elastic Beanstalk · events from the deploy webhook</span>}
        actions={<button type="button" className="btn" onClick={() => { r.reload(); db.reload(); }}>↻ {t("act.refresh")}</button>} />
      <StaleBanner error={r.error} hasData={Boolean(d)} onRetry={r.reload} />
      {!d && !r.error && <StateBlock state="loading" title={t("state.loading")} />}
      {d && <div className="stack gap-4">
        <div className="grid c4">
          <Kpi label={t("deploys.running")} value={fmtAge(d.process.uptime_s)} foot={<>since {d.process.started_at.slice(0, 16).replace("T", " ")} UTC</>} />
          <Kpi label="Alembic" value={al?.current ?? null} foot={db.data ? <>{db.data.migrations.length} migrations · {db.data.total_tables} tables</> : undefined} />
          <Kpi label="Pending migrations" value={db.data ? db.data.pending_migrations.length : null} alert={(db.data?.pending_migrations.length ?? 0) > 0}
               foot={db.error ? "couldn't load" : "applied on deploy"} />
          <Kpi label="Instance" value={<span className="mono sm">{d.process.instance || "—"}</span>} />
        </div>
        <Card tight title={t("deploys.events")}>
          <Section<Ev[]> value={d.events} empty={(x) => x.length === 0}
            emptyWhy="No deploy webhook events received. The GitHub deploy workflow only posts them when its OPS_WEBHOOK_URL / OPS_WEBHOOK_TOKEN secrets are set (POST /api/ops/deploy_event); uptime and schema above are live.">{(xs) => (
            <table className="table"><thead><tr><th>When</th><th>Event</th><th>Commit</th><th>By</th><th className="r">Took</th><th>Run</th></tr></thead>
              <tbody>{xs.map((e) => <tr key={e.id}><td>{fmtAge(secondsSince(e.at))}</td><td><Badge tone={tone(e.event)}>{e.event}</Badge>{e.reason && <div className="t2">{e.reason}</div>}</td>
                <td><div className="mono">{e.sha.slice(0, 8)}</div>{e.title && <div className="t2 truncate" style={{ maxWidth: 360 }}>{e.title}</div>}</td>
                <td className="t2">{e.actor}{e.env ? " · " + e.env : ""}</td><td className="r">{fmtAge(e.duration_s)}</td>
                <td>{e.run_url ? <a className="link" href={e.run_url} target="_blank" rel="noreferrer">run ↗</a> : "—"}</td></tr>)}</tbody></table>)}</Section>
        </Card>
        {db.data && db.data.pending_migrations.length > 0 && <Card title="Pending migrations" tight>
          <table className="table"><tbody>{db.data.pending_migrations.map((m) => <tr key={m.revision}><td className="mono">{m.revision}</td><td className="t2 mono">{m.file}</td></tr>)}</tbody></table></Card>}
      </div>}
    </div>
  );
}
