"use client";
import { useEffect, useState } from "react";
import { Badge, Card, Drawer, StateBlock, Tabs, fmtAge, fmtNum, fmtUsd, secondsSince } from "@/ui";
import { api } from "@/lib/api";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { OpsLink } from "@/v2/links";
import { PageHead, SubNav } from "@/v2/SubNav";
import { rangeDays } from "@/v2/range";

type Call = { id: number; ts: string | null; model: string; stage: string; spec_id: string; tenant_id: string; input_tokens: number; output_tokens: number;
  cache_read_tokens: number; cache_write_tokens: number; cached: boolean; outcome: string; cost_usd: number; real_dollars: number; amount_usd?: number };
type Ledger = { days: number; limit: number; offset: number; count: number; has_more: boolean; calls: Call[] };
type SpecCost = { spec_id: string; tenant_id: string; calls: number; in_tokens: number; out_tokens: number; cache_read?: number; usd: number; real_dollars?: number; last_call: string | null };
type SpecDetail = { by_stage_model: { stage: string; model: string; calls: number; in_tokens: number; out_tokens: number; usd: number; real_dollars?: number; recorded_usd?: number }[]; totals?: { real_dollars?: number } };
type TabK = "calls" | "specs";
const PAGE = 100;

export default function LedgerPage() {
  const { t, range } = useV2();
  const days = rangeDays(range);
  const [tab, setTab] = useState<TabK>("calls");
  const first = useApi<Ledger>(tab === "calls" ? `/api/admin/cost/calls?days=${days}&limit=${PAGE}&offset=0` : null, 60_000);
  const [more, setMore] = useState<Call[]>([]);
  const [hasMore, setHasMore] = useState(false);
  const [moreErr, setMoreErr] = useState<string | null>(null);
  useEffect(() => { setMore([]); setHasMore(Boolean(first.data?.has_more)); }, [first.data]);
  const specs = useApi<SpecCost[]>(tab === "specs" ? `/api/admin/cost/specs?days=${days}&limit=500` : null, 120_000);
  const [open, setOpen] = useState<string | null>(null);
  const detail = useApi<SpecDetail>(open ? `/api/admin/cost/spec/${encodeURIComponent(open)}` : null);
  const loadMore = async () => {
    setMoreErr(null);
    try {
      const off = (first.data?.calls.length || 0) + more.length;
      const r = await api<Ledger>(`/api/admin/cost/calls?days=${days}&limit=${PAGE}&offset=${off}`);
      setMore((m) => [...m, ...r.calls]); setHasMore(r.has_more);
    } catch (e) { setMoreErr(e instanceof Error ? e.message : "failed"); }
  };
  const calls = first.data ? [...first.data.calls, ...more] : null;
  const cur = tab === "calls" ? first : specs;
  return (
    <div>
      <PageHead title={t("costs.title")} meta={<span>every metered LLM call · recorded $ (what the meter booked) · window {days}d</span>}
        actions={<button type="button" className="btn" onClick={cur.reload}>↻ {t("act.refresh")}</button>} />
      <SubNav section="costs" />
      <Tabs<TabK> value={tab} onChange={setTab} items={[{ key: "calls", label: t("ledger.title") }, { key: "specs", label: "By spec" }]} />
      <StaleBanner error={cur.error} hasData={Boolean(cur.data)} onRetry={cur.reload} />
      {tab === "calls" && <Card tight foot={hasMore ? <button type="button" className="btn sm" onClick={loadMore}>{t("act.load_more")}</button> : calls ? <span>{fmtNum(calls.length)} calls</span> : null}>
        <Section<Call[]> value={calls} loading={first.loading} error={first.error} onRetry={first.reload} empty={(x) => x.length === 0}>{(cs) => (
          <table className="table"><thead><tr><th>When</th><th>Model</th><th>Stage</th><th>Spec / tenant</th><th className="r">In</th><th className="r">Out</th><th className="r">Cache</th><th className="r">Cost</th></tr></thead>
            <tbody>{cs.map((c) => <tr key={c.id}><td className="t2">{fmtAge(secondsSince(c.ts))}</td><td className="mono t2">{c.model}</td><td className="mono">{c.stage || "—"}</td>
              <td>{c.spec_id ? <OpsLink className="link mono" href={`/specs/${c.spec_id}`}>{c.spec_id.slice(-10)}</OpsLink> : <span className="faint">—</span>}
                {c.tenant_id && <> · <OpsLink className="link" href={`/tenants/${c.tenant_id}`}>{c.tenant_id.slice(0, 14)}</OpsLink></>}</td>
              <td className="r">{fmtNum(c.input_tokens)}</td><td className="r">{fmtNum(c.output_tokens)}</td>
              <td className="r">{c.cached ? <Badge tone="ok" nodot>hit</Badge> : fmtNum(c.cache_read_tokens)}</td><td className="r b" title={c.amount_usd !== undefined ? `re-priced today: ${fmtUsd(c.real_dollars)}` : undefined}>{c.amount_usd !== undefined ? `$${c.amount_usd.toFixed(4)}` : fmtUsd(c.real_dollars ?? c.cost_usd)}</td></tr>)}</tbody></table>)}</Section>
        {moreErr && <StateBlock state="error" title={t("state.error")} why={moreErr} onRetry={loadMore} />}
      </Card>}
      {tab === "specs" && <Card tight><Section<SpecCost[]> value={specs.data} loading={specs.loading} error={specs.error} onRetry={specs.reload} empty={(x) => x.length === 0}>{(xs) => (
        <table className="table"><thead><tr><th>Spec</th><th>Tenant</th><th className="r">Calls</th><th className="r">In</th><th className="r">Out</th><th className="r">Cost</th><th className="r">Last</th></tr></thead>
          <tbody>{xs.map((s) => <tr key={s.spec_id} style={{ cursor: "pointer" }} onClick={() => setOpen(s.spec_id)}><td className="mono">{s.spec_id.slice(-14)}</td>
            <td className="t2">{s.tenant_id || "—"}</td><td className="r">{fmtNum(s.calls)}</td><td className="r">{fmtNum(s.in_tokens)}</td><td className="r">{fmtNum(s.out_tokens)}</td>
            <td className="r b">{fmtUsd(s.real_dollars ?? s.usd)}</td><td className="r">{fmtAge(secondsSince(s.last_call))}</td></tr>)}</tbody></table>)}</Section></Card>}
      <Drawer open={Boolean(open)} onClose={() => setOpen(null)} title={<>Cost breakdown · <span className="mono">{open?.slice(-12)}</span></>}
        footer={open ? <OpsLink className="btn" href={`/specs/${encodeURIComponent(open)}`}>{t("act.open")} spec</OpsLink> : null}>
        <Section<SpecDetail> value={detail.data} loading={detail.loading} error={detail.error} onRetry={detail.reload}>{(d) => (
          <table className="table"><thead><tr><th>Stage</th><th>Model</th><th className="r">Calls</th><th className="r">Cost</th></tr></thead>
            <tbody>{d.by_stage_model.map((x, i) => <tr key={i}><td className="mono">{x.stage}</td><td className="mono t2">{x.model}</td><td className="r">{x.calls}</td><td className="r">{fmtUsd(x.recorded_usd ?? x.real_dollars ?? x.usd)}</td></tr>)}</tbody></table>)}</Section>
      </Drawer>
    </div>
  );
}
