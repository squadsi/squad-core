"use client";
import { useMemo, useState } from "react";
import { Badge, Card, Chips, Freshness, StateBlock, fmtAge } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { PageHead, SubNav } from "@/v2/SubNav";

type Stream = { name: string; service: string; last_event_timestamp?: number | null; stored_bytes?: number | null };
type Ev = { ts: number; stream: string; message: string };
type Test = { ok: boolean; region: string; default_group: string; checks: { name: string; ok: boolean; error?: string; count?: number }[] };
type Win = "10m" | "1h" | "6h" | "24h";
const WIN_MS: Record<Win, number> = { "10m": 6e5, "1h": 36e5, "6h": 216e5, "24h": 864e5 };

export default function LogsPage() {
  const { t } = useV2();
  const streams = useApi<{ streams: Stream[] }>("/api/admin/logs/streams?limit=50", 120_000);
  const [sel, setSel] = useState<string>("");
  const [win, setWin] = useState<Win>("10m");
  const [q, setQ] = useState("");
  const [applied, setApplied] = useState("");
  const [follow, setFollow] = useState(false);
  const [testOn, setTestOn] = useState(false);
  // since is rounded to the minute so the request URL (and the poll) stays stable.
  const since = useMemo(() => Math.floor((Date.now() - WIN_MS[win]) / 60000) * 60000, [win, applied, sel]); // eslint-disable-line react-hooks/exhaustive-deps
  const qs = new URLSearchParams({ since: String(since), limit: "500" });
  if (applied) qs.set("q", applied);
  if (sel) qs.set("streams", sel);
  const h = useApi<{ events: Ev[] }>("/api/admin/logs/history?" + qs.toString(), follow ? 5_000 : 0);
  const test = useApi<Test>(testOn ? "/api/admin/logs/test" : null);
  const services = useMemo(() => [...new Set((streams.data?.streams || []).map((s) => s.service))].sort(), [streams.data]);
  return (
    <div>
      <PageHead title={t("logs.title")} meta={<span>CloudWatch Logs · newest first · max 500 lines</span>}
        actions={<><button type="button" className={`btn${follow ? " primary" : ""}`} onClick={() => setFollow(!follow)}>{follow ? "● live" : "○ live"}</button>
          <button type="button" className="btn" onClick={() => setTestOn(true)}>{t("act.test")}</button>
          <button type="button" className="btn" onClick={h.reload}>↻ {t("act.refresh")}</button></>} />
      <SubNav section="infra" />
      <div className="toolbar">
        <select className="input" value={sel} onChange={(e) => setSel(e.target.value)} aria-label="stream">
          <option value="">all streams</option>{(streams.data?.streams || []).map((s) => <option key={s.name} value={s.name}>{s.service} · {s.name.slice(-24)}</option>)}</select>
        <form className="row grow" onSubmit={(e) => { e.preventDefault(); setApplied(q.trim()); }}>
          <input className="input grow" placeholder="filter pattern (CloudWatch syntax)" value={q} onChange={(e) => setQ(e.target.value)} />
          <button type="submit" className="btn">{t("act.search")}</button></form>
        <Chips<Win> value={win} onChange={setWin} options={(["10m", "1h", "6h", "24h"] as Win[]).map((w) => ({ key: w, label: w }))} />
      </div>
      {streams.error && <StateBlock state="error" title={t("state.error")} why={streams.error} onRetry={streams.reload} />}
      {services.length > 0 && <div className="xs faint" style={{ marginBottom: 8 }}>services: {services.join(" · ")}</div>}
      {testOn && <Card title="CloudWatch connectivity" className="mb" right={<button type="button" className="btn ghost sm" onClick={() => setTestOn(false)}>✕</button>}>
        <Section<Test> value={test.data} loading={test.loading} error={test.error} onRetry={test.reload}>{(x) => (
          <div className="stack"><div className="sm">region {x.region} · group <span className="mono">{x.default_group}</span></div>
            {x.checks.map((c) => <div key={c.name} className="row sm"><Badge tone={c.ok ? "ok" : "danger"}>{c.ok ? "ok" : "fail"}</Badge><span>{c.name}</span>
              {c.count !== undefined && <span className="faint">{c.count}</span>}{c.error && <span className="danger xs">{c.error}</span>}</div>)}</div>)}</Section></Card>}
      <StaleBanner error={h.error} hasData={Boolean(h.data)} onRetry={h.reload} />
      <Card tight foot={<Freshness at={h.at} intervalMs={follow ? 5000 : 60000} />}>
        <Section<Ev[]> value={h.data?.events} loading={h.loading} error={h.error} onRetry={h.reload} empty={(x) => x.length === 0}
          emptyWhy={applied ? "No line matches this filter in the window." : "No log lines in this window."}>{(evs) => (
          <table className="table"><thead><tr><th>When</th><th>Stream</th><th>Message</th></tr></thead>
            <tbody>{[...evs].sort((a, b) => b.ts - a.ts).map((e, i) => <tr key={i}><td className="t2" style={{ whiteSpace: "nowrap" }}>{new Date(e.ts).toISOString().slice(11, 19)}<div className="xs faint">{fmtAge((Date.now() - e.ts) / 1000)}</div></td>
              <td className="mono xs">{e.stream.slice(-18)}</td>
              <td className={`mono xs${/error|traceback|exception/i.test(e.message) ? " danger" : ""}`} style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }} dir="auto">{e.message.slice(0, 2000)}</td></tr>)}</tbody></table>)}</Section>
      </Card>
    </div>
  );
}
