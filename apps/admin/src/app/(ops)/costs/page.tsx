"use client";
// Cost explorer: any day or date range in UTC or the browser's time zone; totals = the RECORDED ledger
// amounts (never re-priced); spend by project / stage / model / request, drill-down to rows, CSV.
// squad-core: the user's provider bills them directly — no billable/overhead split, no tenants.
// If the API answers {enabled:false} the previous cube view renders.
import { useEffect, useMemo, useState } from "react";
import { Badge, Callout, Card, Drawer, Kpi, Seg, StateBlock, fmtNum, fmtPct } from "@/ui";
import { api } from "@/lib/api";
import { useApi, useV2 } from "@/v2/context";
import { OpsLink } from "@/v2/links";
import { StaleBanner } from "@/v2/Section";
import { PageHead, SubNav } from "@/v2/SubNav";
import { PRESETS, costQuery, filterKeyFor, presetRange, tzList, type CostFilters, type Preset } from "@/v2/costRange";
import { LegacyCostsPage } from "./LegacyCosts";

type BRow = { key: string; usd: number; micros: number; calls: number; share_pct: number; label?: string | null;
  code?: string | null; title?: string | null; state?: string | null; prs?: string[]; classes?: Record<string, number> };
type Dim = "project" | "stage" | "model" | "spec";
type Avg = { specs: number; spec_usd: number; avg_per_spec_usd: number | null; specs_with_pr: number; prs: number;
  avg_per_spec_with_pr_usd: number | null; avg_per_pr_usd: number | null };
type Explorer = { enabled: boolean; window: { from: string; to: string; tz: string; days: number; partial: boolean; start: string; end: string };
  total_usd: number; total_micros: number; calls: number; by_day: BRow[]; unattributed: { usd: number; calls: number; share_pct: number };
  averages: Avg; basis: string; as_of: string; specs_error?: string; labels_error?: string } & { [k in `by_${Dim}`]: BRow[] };
type Row = { id: number; ts_utc: string; local_day: string; tenant_id: string; spec_id: string; spec_code: string; stage: string;
  feature: string; class: string; model: string; entry: string; input_tokens: number; output_tokens: number;
  cache_read_tokens: number; cache_write_tokens: number; amount_usd: number; outcome: string };
type Rows = { enabled: boolean; count: number; total_usd: number; has_more: boolean; rows: Row[] };

const DIMS: Dim[] = ["project", "stage", "model", "spec"];
const DIM_KEY = { project: "g.project", stage: "g.stage", model: "g.model", spec: "g.request" } as const;
const PRESET_KEY = { today: "costs.p_today", yesterday: "costs.p_yesterday", "7d": "costs.p_7d", "30d": "costs.p_30d",
  day: "costs.p_day", custom: "costs.p_custom" } as const;
const SPECIAL_KEY = { "~unattributed": "costs.sp_unattributed", "~no_spec": "costs.sp_no_spec", "~platform": "costs.sp_background",
  "~standalone_spec": "costs.sp_standalone", "~tenant_level": "costs.no_project", platform: "costs.sp_background",
  "(none)": "costs.sp_no_stage" } as const;
// Ledger kinds that are not models (Squad's own builder minutes, previews …) — never the "top model".
const NON_MODEL = new Set(["tokens", "preview_hours", "build_minutes", "smoke_runs", "misc"]);
let SPECIAL: Record<string, string> = {};
const PAGE = 100;

/** Exact dollars to the cent (no rounding to whole dollars like fmtUsd above $100). */
function usd(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return (v < 0 ? "−$" : "$") + Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

function label(dim: Dim, r: BRow): string {
  if (SPECIAL[r.key]) return SPECIAL[r.key];
  if (dim === "spec") return r.code ? `${r.code} · ${r.title || ""}` : r.title || r.key;
  return r.label || r.key;
}

function hrefFor(dim: Dim, r: BRow): string | null {
  if (r.key.startsWith("~") || r.key === "platform") return null;
  if (dim === "project") return `/projects/${r.key}`;
  if (dim === "spec") return `/specs/${r.key}`;
  return null;
}

function useStored<T extends string>(key: string, init: T): [T, (v: T) => void] {
  const [v, setV] = useState<T>(init);
  useEffect(() => { try { const s = window.localStorage.getItem(key); if (s) setV(s as T); } catch { /* storage unavailable */ } }, [key]);
  return [v, (n: T) => { setV(n); try { window.localStorage.setItem(key, n); } catch { /* storage unavailable */ } }];
}

export default function CostsPage() {
  const { t } = useV2();
  SPECIAL = Object.fromEntries(Object.entries(SPECIAL_KEY).map(([k, v]) => [k, t(v)]));
  const [tz, setTz] = useStored<string>("ov2_cost_tz_v2", "UTC");
  const [tzs, setTzs] = useState(tzList(0));
  useEffect(() => { setTzs(tzList(-new Date().getTimezoneOffset())); }, []);
  const [preset, setPreset] = useStored<Preset>("ov2_cost_preset", "today");
  const [day, setDay] = useState<string>("");
  const [from, setFrom] = useState<string>("");
  const [to, setTo] = useState<string>("");
  const [filters, setFilters] = useState<CostFilters>({});
  const [dim, setDim] = useState<Dim>("project");
  const [drill, setDrill] = useState<{ from: string; to: string; title: string } | null>(null);
  const zone = tzs.find((z) => z.key === tz) || tzs[0];
  const off = zone.offsetMin;
  const range = useMemo(() => presetRange(preset, off, Date.now(), day, from, to), [preset, off, day, from, to]);
  const qs = costQuery(range, tz, filters);
  const r = useApi<Explorer>(`/api/admin/v2/costs/explorer?${qs}`, 60_000);
  const d = r.data;
  if (d && d.enabled === false) return <LegacyCostsPage />;
  const setFilter = (k: keyof CostFilters, v: string) => setFilters((f) => ({ ...f, [k]: v }));
  const clearFilter = (k: keyof CostFilters) => setFilters((f) => { const n = { ...f }; delete n[k]; return n; });
  const csv = (kind: "summary" | "rows") => `/api/admin/v2/costs/export.csv?${costQuery(range, tz, filters, { kind })}`;
  const noProject = (d?.by_project || []).filter((x) => x.key.startsWith("~"));
  const noProjectUsd = noProject.reduce((a, x) => a + x.micros, 0) / 1e6;
  const noProjectPct = noProject.reduce((a, x) => a + x.share_pct, 0);
  const topModel = (d?.by_model || []).find((x) => !NON_MODEL.has(x.key));
  return (
    <div>
      <PageHead title={t("costs.title")}
        meta={<><span><bdi>{range.from === range.to ? range.from : `${range.from} → ${range.to}`}</bdi> · {zone.label}</span>
          <span className="faint">{t("costs.basis")}</span></>}
        actions={<><a className="btn" href={csv("summary")}>⤓ {t("costs.csv_summary")}</a><a className="btn" href={csv("rows")}>⤓ {t("costs.csv_rows")}</a>
          <button type="button" className="btn" onClick={r.reload}>↻ {t("act.refresh")}</button></>} />
      <SubNav section="costs" />
      <Card tight>
        <div className="row gap-3 wrap" style={{ alignItems: "center" }}>
          <Seg<Preset> value={preset} onChange={setPreset} label="Range" options={PRESETS.map((p) => ({ key: p, label: t(PRESET_KEY[p]) }))} />
          {preset === "day" && <label className="row gap-2">Day <input type="date" value={day || range.from} onChange={(e) => setDay(e.target.value)} /></label>}
          {preset === "custom" && <>
            <label className="row gap-2">From <input type="date" value={from || range.from} onChange={(e) => setFrom(e.target.value)} /></label>
            <label className="row gap-2">To <input type="date" value={to || range.to} onChange={(e) => setTo(e.target.value)} /></label></>}
          <Seg<string> value={zone.key} onChange={setTz} label="Timezone" options={tzs.map((z) => ({ key: z.key, label: z.label }))} />
          {Object.entries(filters).map(([k, v]) => v ? <button key={k} type="button" className="btn sm" title="Remove filter"
            onClick={() => clearFilter(k as keyof CostFilters)}>{k}: {SPECIAL[v] || v} ✕</button> : null)}
        </div>
      </Card>
      <StaleBanner error={r.error} hasData={Boolean(d)} onRetry={r.reload} />
      {!d && !r.error && <StateBlock state="loading" title={t("state.loading")} />}
      {d && d.enabled && (
        <div className="stack gap-4">
          <div className="grid c4">
            <Kpi label={t("costs.total_spend")} value={usd(d.total_usd)} foot={<>{fmtNum(d.calls)} {t("costs.calls")}{d.window.partial ? " · " + t("costs.in_progress") : ""}</>} />
            <Kpi label={t("costs.per_request")} value={<>{usd(d.averages.avg_per_spec_usd)} / {usd(d.averages.avg_per_pr_usd)}</>}
              foot={<>{d.averages.specs} {t("costs.requests")} · {d.averages.prs} PRs</>} />
            <Kpi label={t("costs.top_model")} value={topModel ? <span className="mono" dir="ltr">{topModel.key.split("/").pop()}</span> : null}
              foot={topModel ? <>{usd(topModel.usd)} · {fmtPct(topModel.share_pct)}</> : undefined} />
            <Kpi label={t("costs.no_project")} value={usd(noProjectUsd)} foot={<>{fmtPct(noProjectPct)} · {t("costs.no_project_foot")}</>} />
          </div>
          {(d.specs_error || d.labels_error) && <Callout tone="warn" title={t("costs.labels_failed")}>{d.specs_error || d.labels_error}</Callout>}
          <Card title={t("costs.by_day")} sub={t("costs.by_day_sub")} tight>
            {d.by_day.length === 0 ? <StateBlock state="empty" title={t("state.empty")} why={t("costs.empty_why")} /> : (
              <table className="table"><thead><tr><th>{t("costs.day")} ({zone.label})</th><th className="r">{t("costs.total")}</th><th className="r">{t("costs.calls_h")}</th><th /></tr></thead>
                <tbody>{d.by_day.map((x) => <tr key={x.key} style={{ cursor: "pointer" }} onClick={() => setDrill({ from: x.key, to: x.key, title: x.key })}>
                  <td className="mono">{x.key}</td><td className="r b">{usd(x.usd)}</td>
                  <td className="r">{fmtNum(x.calls)}</td><td className="r"><span className="link">{t("costs.rows")}</span></td></tr>)}</tbody>
                <tfoot><tr><td>{t("costs.total")}</td><td className="r b">{usd(d.total_usd)}</td><td className="r">{fmtNum(d.calls)}</td><td /></tr></tfoot></table>)}
          </Card>
          <Card title={t("costs.spend_by") + " " + t(DIM_KEY[dim])} tight right={
            <Seg<Dim> value={dim} onChange={setDim} label="Breakdown" options={DIMS.map((k) => ({ key: k, label: t(DIM_KEY[k]) }))} />}>
            <Breakdown dim={dim} rows={d[`by_${dim}`] || []} onFilter={(k, v) => setFilter(k, v)}
              onRows={(key) => { const fk = filterKeyFor(dim); if (!fk) return; setFilter(fk, key); setDrill({ from: range.from, to: range.to, title: `${t(DIM_KEY[dim])} ${SPECIAL[key] || key}` }); }} />
          </Card>
          <div className="faint xs"><bdi>{d.as_of.slice(0, 19).replace("T", " ")} UTC</bdi> · {t("costs.basis_foot")}</div>
        </div>
      )}
      <DayRows open={drill} tz={tz} filters={filters} onClose={() => setDrill(null)} />
    </div>
  );
}

function Breakdown({ dim, rows, onFilter, onRows }: { dim: Dim; rows: BRow[]; onFilter: (k: keyof CostFilters, v: string) => void; onRows: (key: string) => void }) {
  const { t } = useV2();
  const fk = filterKeyFor(dim);
  if (rows.length === 0) return <StateBlock state="empty" title={t("costs.empty_why")} />;
  return (
    <table className="table"><thead><tr><th>{t(DIM_KEY[dim])}</th>{dim === "spec" && <><th>{t("project.status")}</th><th>PRs</th></>}
      <th className="r">{t("costs.spend")}</th><th className="r">{t("costs.share")}</th><th className="r">{t("costs.calls_h")}</th>{fk && <th />}</tr></thead>
      <tbody>{rows.map((x) => { const h = hrefFor(dim, x); const l = <span className="t1 truncate" dir="auto" style={{ maxWidth: 420, display: "inline-block" }}>{label(dim, x)}</span>;
        return <tr key={x.key}><td>{h ? <OpsLink href={h}>{l}</OpsLink> : l}{(dim === "spec" || dim === "project") && !x.key.startsWith("~") && <div className="t2 mono" dir="ltr">{x.key}</div>}</td>
          {dim === "spec" && <><td>{x.state ? <Badge tone="neutral" nodot>{x.state}</Badge> : null}</td>
            <td>{(x.prs || []).map((u) => <div key={u}><a className="link mono xs" href={u} target="_blank" rel="noreferrer">{u.replace("https://github.com/", "")}</a></div>)}</td></>}
          <td className="r b">{usd(x.usd)}</td><td className="r">{fmtPct(x.share_pct)}</td><td className="r">{fmtNum(x.calls)}</td>
          {fk && <td className="r"><button type="button" className="btn sm" onClick={() => onFilter(fk, x.key === "~unattributed" || x.key === "~no_spec" || x.key === "(none)" ? "~none" : x.key)}>{t("costs.filter")}</button>{" "}
            <button type="button" className="btn sm" onClick={() => onRows(x.key === "~unattributed" || x.key === "~no_spec" || x.key === "(none)" ? "~none" : x.key)}>{t("costs.rows_btn")}</button></td>}</tr>; })}</tbody>
      <tfoot><tr><td>{t("costs.total")}</td>{dim === "spec" && <><td /><td /></>}<td className="r b">{usd(rows.reduce((a, x) => a + x.micros, 0) / 1e6)}</td><td className="r">100%</td>
        <td className="r">{fmtNum(rows.reduce((a, x) => a + x.calls, 0))}</td>{fk && <td />}</tr></tfoot></table>
  );
}

function DayRows({ open, tz, filters, onClose }: { open: { from: string; to: string; title: string } | null; tz: string; filters: CostFilters; onClose: () => void }) {
  const [rows, setRows] = useState<Row[]>([]);
  const [meta, setMeta] = useState<Rows | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const load = async (offset: number) => {
    if (!open) return;
    setErr(null);
    try {
      const res = await api<Rows>(`/api/admin/v2/costs/rows?${costQuery(open, tz, filters, { limit: PAGE, offset })}`);
      setMeta(res); setRows((p) => (offset === 0 ? res.rows : [...p, ...res.rows]));
    } catch (e) { setErr(e instanceof Error ? e.message : "failed"); }
  };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { setRows([]); setMeta(null); if (open) load(0); }, [open?.from, open?.to, tz, JSON.stringify(filters)]);
  const csvHref = open ? `/api/admin/v2/costs/export.csv?${costQuery(open, tz, filters, { kind: "rows" })}` : "#";
  return (
    <Drawer open={Boolean(open)} onClose={onClose} title={<>Rows · {open?.title}</>}
      footer={<a className="btn" href={csvHref}>⤓ CSV rows</a>}>
      {err && <StateBlock state="error" title="Rows failed" why={err} onRetry={() => load(0)} />}
      {meta && <div className="faint xs">{fmtNum(meta.count)} rows · {usd(meta.total_usd)} recorded · most expensive first</div>}
      <table className="table"><thead><tr><th>Time (UTC)</th><th>Request</th><th>Stage</th><th>Model</th><th className="r">In / out</th><th className="r">Amount</th></tr></thead>
        <tbody>{rows.map((x) => <tr key={x.id}><td className="mono xs">{x.ts_utc.slice(5, 19).replace("T", " ")}</td>          <td className="mono xs">{x.spec_id ? <OpsLink href={`/specs/${x.spec_id}`}>{x.spec_code || x.spec_id.slice(-8)}</OpsLink> : "—"}</td>
          <td className="mono xs">{x.stage || "—"}<div className="t2">{x.feature}</div></td><td className="mono xs">{x.model.split("/").pop()}</td>
          <td className="r xs">{fmtNum(x.input_tokens)} / {fmtNum(x.output_tokens)}</td><td className="r b">{usd(x.amount_usd, 4)}</td></tr>)}</tbody></table>
      {meta?.has_more && <button type="button" className="btn sm" onClick={() => load(rows.length)}>Load more</button>}
    </Drawer>
  );
}
