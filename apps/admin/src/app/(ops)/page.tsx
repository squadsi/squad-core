"use client";
import { OpsLink } from "@/v2/links";
import { Card, Kpi, Health, Freshness, fmtUsd, fmtPct, fmtAge, fmtNum, Progress, StateBlock } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { AttentionRow, StateBadge, type AttnItem } from "@/v2/rows";

type Tile = { key: string; label: string; value: string; status: string };
type Today = {
  generated_at: string;
  health: Tile[] | { error: string };
  kpis: Record<string, number> | { error: string };
  money: { spend_24h_usd: number; cogs_mtd_usd: number; revenue_mtd_usd: number | null; net_mtd_usd: number | null;
           margin_mtd_pct: number | null; unattributed_mtd_usd: number; unattributed_mtd_pct: number; revenue_error?: string | null } | { error: string };
  attention: { items: AttnItem[]; total: number; counts: Record<string, number>; source_errors: Record<string, string> } | { error: string };
  projects: { initiative_id: string; name: string; status: string; tenant_id: string; tenant_name: string; total_usd: number;
              planning_usd: number; execution_usd: number; last_7d_usd: number; budget_pct: number | null; last_activity: string | null }[] | { error: string };
  live: { id: string; tenant_id: string; tenant_name: string; state: string; title: string; idle_s: number }[] | { error: string };
};

const INTERVAL = 15_000;

export default function TodayPage() {
  const { t } = useV2();
  const r = useApi<Today>("/api/admin/v2/today", INTERVAL);
  const d = r.data;
  return (
    <div className={r.error && d ? "is-stale-wrap" : ""}>
      <div className="page-head">
        <div>
          <h1>{t("today.title")}</h1>
          <div className="meta">
            <span>{new Date().toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "long" })}</span>
            <Freshness at={r.at} intervalMs={INTERVAL} />
          </div>
        </div>
        <div className="actions"><button type="button" className="btn" onClick={r.reload}>↻ {t("act.refresh")}</button></div>
      </div>
      <StaleBanner error={r.error} hasData={Boolean(d)} onRetry={r.reload} />
      {!d && !r.error && <StateBlock state="loading" title={t("state.loading")} />}
      {d && (
        <div className="stack gap-4">
          <Section<Tile[]> value={d.health} onRetry={r.reload}>{(tiles) => <Health tiles={tiles} />}</Section>

          <Section<Record<string, number>> value={d.kpis} onRetry={r.reload}>{(k) => (
            <div className="grid c5">
              <Kpi label={t("kpi.live")} value={fmtNum(k.live)} />
              <Kpi label={t("kpi.awaiting")} value={fmtNum(k.awaiting_approval)} />
              <Kpi label={t("kpi.stuck")} value={fmtNum(k.stuck)} alert={k.stuck > 0} />
              <Kpi label={t("kpi.failed_24h")} value={fmtNum(k.failed_24h)} alert={k.failed_24h > 0} />
              <Kpi label={t("kpi.completed_today")} value={fmtNum(k.completed_today)} />
            </div>
          )}</Section>

          <div className="grid c-3-2">
            <Card title={t("today.needs_you")} tight
                  right={<OpsLink className="link sm" href="/attention">{t("today.see_all")} →</OpsLink>}
                  sub={!("error" in d.attention) ? `${d.attention.total}` : undefined}>
              <Section<NonNullable<Exclude<Today["attention"], { error: string }>>> value={d.attention} onRetry={r.reload}
                       empty={(a) => a.items.length === 0 && Object.keys(a.source_errors || {}).length === 0} clear emptyWhy={t("attn.none_why")}>
                {(a) => (
                  <>
                    {Object.keys(a.source_errors || {}).length > 0 && (
                      <StateBlock state="error" title={t("attn.sources_failed")} why={Object.keys(a.source_errors).join(", ")} />
                    )}
                    {a.items.map((it) => <AttentionRow key={it.key} it={it} />)}
                  </>
                )}
              </Section>
            </Card>
            <Card title={t("today.kpis")} sub="MTD">
              <Section<Exclude<Today["money"], { error: string }>> value={d.money} onRetry={r.reload}>{(m) => (
                <div className="grid c2">
                  <Kpi label={t("kpi.cogs_mtd")} value={fmtUsd(m.cogs_mtd_usd)} foot={<>24h {fmtUsd(m.spend_24h_usd)}</>} />
                  {/* Revenue / margin only exist when a billing add-on reports revenue; self-hosted installs show spend only. */}
                  {!m.revenue_error && m.revenue_mtd_usd != null ? <>
                    <Kpi label={t("kpi.revenue_mtd")} value={fmtUsd(m.revenue_mtd_usd)} foot="builds + MRR (prorated)" />
                    <Kpi label={t("kpi.margin_mtd")} value={fmtPct(m.margin_mtd_pct)} alert={(m.margin_mtd_pct ?? 0) < 0}
                         foot={<>net {fmtUsd(m.net_mtd_usd)}</>} />
                  </> : <Kpi label={t("kpi.spend_24h")} value={fmtUsd(m.spend_24h_usd)} foot={t("kpi.spend_foot")} />}
                  <Kpi label={t("kpi.unattributed")} value={fmtUsd(m.unattributed_mtd_usd)} foot={<>{fmtPct(m.unattributed_mtd_pct)} {t("kpi.unattributed_foot")}</>} />
                </div>
              )}</Section>
            </Card>
          </div>

          <div className="grid c2">
            <Card title={t("today.projects")} tight right={<OpsLink className="link sm" href="/projects">{t("today.see_all")} →</OpsLink>}>
              <Section<Exclude<Today["projects"], { error: string }>> value={d.projects} onRetry={r.reload} empty={(p) => p.length === 0}>{(ps) => (
                <table className="table">
                  <thead><tr><th>Project</th><th>Status</th><th className="r">Cost</th><th className="r">7d</th><th>Budget</th></tr></thead>
                  <tbody>{ps.map((p) => (
                    <tr key={p.initiative_id}>
                      <td><OpsLink href={`/projects/${p.initiative_id}`}><div className="t1" dir="auto">{p.name}</div><div className="t2">{p.tenant_name}</div></OpsLink></td>
                      <td><StateBadge s={p.status} /></td>
                      <td className="r">{fmtUsd(p.total_usd)}</td>
                      <td className="r">{fmtUsd(p.last_7d_usd)}</td>
                      <td style={{ minWidth: 90 }}>{p.budget_pct === null ? <span className="faint">no cap</span> : <Progress done={p.budget_pct} total={100} tone={p.budget_pct > 90 ? "d" : p.budget_pct > 70 ? "w" : "br"} />}</td>
                    </tr>))}
                  </tbody>
                </table>
              )}</Section>
            </Card>
            <Card title={t("today.live")} tight right={<OpsLink className="link sm" href="/specs">{t("today.see_all")} →</OpsLink>}>
              <Section<Exclude<Today["live"], { error: string }>> value={d.live} onRetry={r.reload} empty={(l) => l.length === 0}
                       emptyWhy="No spec changed state in the last 2 hours.">{(ls) => (
                <table className="table">
                  <thead><tr><th>Spec</th><th>State</th><th className="r">Idle</th></tr></thead>
                  <tbody>{ls.map((s) => (
                    <tr key={s.id}>
                      <td><OpsLink href={`/specs/${s.id}`}><div className="t1 truncate" style={{ maxWidth: 340 }} dir="auto">{s.title || s.id}</div><div className="t2">{s.tenant_name} · <span className="mono">{s.id.slice(-8)}</span></div></OpsLink></td>
                      <td><StateBadge s={s.state} /></td>
                      <td className="r">{fmtAge(s.idle_s)}</td>
                    </tr>))}
                  </tbody>
                </table>
              )}</Section>
            </Card>
          </div>
        </div>
      )}
    </div>
  );
}
