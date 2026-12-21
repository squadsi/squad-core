"use client";
// The previous cube view (rolling 24h/7d/30d/mtd). Shown when the API answers {enabled:false}.
import { OpsLink } from "@/v2/links";
import { useState } from "react";
import { BarList, Callout, Card, Kpi, Seg, Spark, StateBlock, fmtNum, fmtPct, fmtUsd } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { SubNav } from "@/v2/SubNav";

type Group = "tenant" | "project" | "spec" | "stage" | "model";
type Row = { key: string; label: string; usd: number; calls: number; share_pct: number; tenant_id?: string; tenant_name?: string;
             revenue_usd?: number; margin_pct?: number | null; plan?: string; not_project?: boolean; platform?: boolean };
type AttrPath = { src: string; entry?: string | null; stage?: string | null; usd: number; calls: number };
type Attr = { window: string; cogs_usd: number; unattributed_usd: number; unattributed_pct: number; unattributed_calls: number;
              platform_usd: number; threshold_pct: number; alert: boolean; top_paths: AttrPath[] } | { error: string };
type Rev = { totals: { cogs_usd: number; revenue_usd: number; net_usd: number; margin_pct: number | null; unattributed_cogs_usd: number } } | { error: string };
type Cube = { group: Group; range: { key: string; from: string; to: string; days: number }; error?: string;
  totals: { cogs_usd: number; calls: number; no_tenant_usd: number; no_tenant_pct: number; no_spec_no_project_usd: number; platform_usd?: number };
  attribution?: Attr;
  rows: Row[]; unattributed: { usd: number; calls: number; share_pct: number }; jev_usd: number | { error: string };
  other?: { usd: number; groups_hidden: boolean };
  daily: { day: string; usd: number }[] | { error: string }; revenue: Rev };

function href(g: Group, r: Row): string | null {
  if (r.not_project || r.platform) return null;
  if (g === "tenant") return `/tenants/${r.key}`;
  if (g === "project") return `/projects/${r.key}`;
  if (g === "spec") return `/specs/${r.key}`;
  return null;
}

export function LegacyCostsPage() {
  const { t, range } = useV2();
  const [g, setG] = useState<Group>("tenant");
  const r = useApi<Cube>(`/api/admin/v2/costs?group=${g}&range=${range}`, 60_000);
  const d = r.data;
  const rev = d && d.revenue && !("error" in d.revenue) ? d.revenue.totals : null;
  const attr = d && d.attribution && !("error" in d.attribution) ? d.attribution : null;
  return (
    <div>
      <div className="page-head">
        <div>
          <h1>{t("costs.title")}</h1>
          <div className="meta"><span>{d ? `${d.range.from.slice(0, 10)} → ${d.range.to.slice(0, 10)}` : ""}</span>
            <span className="faint">COGS = costs ledger · revenue = charged builds + MRR prorated (plan price)</span></div>
        </div>
      </div>
      <SubNav section="costs" />
      <StaleBanner error={r.error} hasData={Boolean(d)} onRetry={r.reload} />
      {!d && !r.error && <StateBlock state="loading" title={t("state.loading")} />}
      {d?.error && <StateBlock state="error" title={t("state.error")} why={d.error} onRetry={r.reload} />}
      {d && !d.error && (
        <div className="stack gap-4">
          <div className="grid c5">
            <Kpi label={t("costs.cogs")} value={fmtUsd(d.totals.cogs_usd)} foot={<>{fmtNum(d.totals.calls)} metered calls</>} />
            <Kpi label={t("costs.revenue")} value={rev ? fmtUsd(rev.revenue_usd) : null} foot={rev ? "Stripe builds + MRR" : "revenue unavailable"} />
            <Kpi label={t("costs.net")} value={rev ? fmtUsd(rev.net_usd) : null} alert={Boolean(rev && rev.net_usd < 0)} />
            <Kpi label={t("costs.margin")} value={rev ? fmtPct(rev.margin_pct) : null} alert={Boolean(rev && (rev.margin_pct ?? 0) < 0)} />
            <Kpi label={t("costs.unattributed")} value={fmtUsd(d.totals.no_tenant_usd)} alert={d.totals.no_tenant_pct > 20}
                 foot={<>{fmtPct(d.totals.no_tenant_pct)} of COGS has no tenant</>} />
          </div>
          {attr && (
            <Callout tone={attr.alert ? "warn" : "info"}
              title={`Attribution, last 24 h: ${fmtPct(attr.unattributed_pct)} unattributed (${fmtUsd(attr.unattributed_usd)} of ${fmtUsd(attr.cogs_usd)}) · alert above ${fmtPct(attr.threshold_pct)}`}>
              Platform (internal) spend is its own bucket ({fmtUsd(attr.platform_usd)} in 24 h), so unattributed means a code path that lost its tenant.
              {attr.top_paths.length > 0 && <> Top paths: {attr.top_paths.slice(0, 5).map((p) => `${p.src}${p.entry ? ` [${p.entry}]` : ""} ${fmtUsd(p.usd)}`).join(" · ")}</>}
            </Callout>
          )}
          <Callout tone={d.unattributed.share_pct > 20 ? "warn" : "info"} title={`Unattributed for this grouping: ${fmtUsd(d.unattributed.usd)} (${fmtPct(d.unattributed.share_pct)})`}>
            Rows with no {g} are shown here, never folded into a bucket. Planning calls without a spec are attributed to
            projects via costs.initiative_id; Jev decisions (not in the ledger): {typeof d.jev_usd === "number" ? fmtUsd(d.jev_usd) : "unavailable"}.
          </Callout>
          <div className="grid c-2-1">
            <Card title={`By ${t(`g.${g}` as never)}`} tight right={
              <Seg<Group> value={g} onChange={setG} label={t("costs.group")}
                options={(["tenant", "project", "spec", "stage", "model"] as Group[]).map((k) => ({ key: k, label: t(`g.${k}` as never) }))} />}>
              {d.rows.length === 0 ? <StateBlock state="empty" title={t("state.empty")} why="No metered cost in this window." /> : (
                <table className="table">
                  <thead><tr><th>{t(`g.${g}` as never)}</th><th className="r">{t("costs.cogs")}</th><th className="r">Share</th><th className="r">Calls</th>
                    {g === "tenant" && <><th className="r">{t("costs.revenue")}</th><th className="r">{t("costs.margin")}</th></>}</tr></thead>
                  <tbody>
                    {d.rows.map((row) => {
                      const h = href(g, row);
                      const label = <><div className="t1 truncate" style={{ maxWidth: 360 }} dir="auto">{row.label}</div>
                        {row.tenant_name && <div className="t2">{row.tenant_name}</div>}{g === "spec" && <div className="t2 mono">{row.key}</div>}</>;
                      return (
                        <tr key={row.key}>
                          <td>{h ? <OpsLink href={h}>{label}</OpsLink> : label}</td>
                          <td className="r">{fmtUsd(row.usd)}</td>
                          <td className="r">{fmtPct(row.share_pct)}</td>
                          <td className="r">{fmtNum(row.calls)}</td>
                          {g === "tenant" && <><td className="r">{fmtUsd(row.revenue_usd ?? null)}</td>
                            <td className={`r ${(row.margin_pct ?? 0) < 0 ? "danger" : ""}`}>{row.margin_pct === null || row.margin_pct === undefined ? <span className="faint">no revenue</span> : fmtPct(row.margin_pct)}</td></>}
                        </tr>
                      );
                    })}
                  </tbody>
                  <tfoot>{d.other?.groups_hidden && <tr><td>Other (past the top 200)</td><td className="r">{fmtUsd(d.other.usd)}</td><td /><td />{g === "tenant" && <><td /><td /></>}</tr>}<tr><td>Unattributed</td><td className="r">{fmtUsd(d.unattributed.usd)}</td><td className="r">{fmtPct(d.unattributed.share_pct)}</td><td className="r">{fmtNum(d.unattributed.calls)}</td>{g === "tenant" && <><td /><td /></>}</tr></tfoot>
                </table>
              )}
            </Card>
            <div className="stack gap-4">
              <Card title={t("costs.daily")}>
                <Section<{ day: string; usd: number }[]> value={d.daily} empty={(x) => x.length === 0}>{(days) => (
                  <>
                    <Spark values={days.map((x) => x.usd)} />
                    <div className="row between xs faint"><span>{days[0]?.day}</span><span>{days[days.length - 1]?.day}</span></div>
                  </>
                )}</Section>
              </Card>
              <Card title="Top share">
                <BarList rows={d.rows.slice(0, 8).map((row, i) => ({ key: row.key, label: <span dir="auto">{row.label}</span>, value: row.usd,
                  display: fmtUsd(row.usd), color: `var(--viz-${(i % 6) + 1})` }))} />
              </Card>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
