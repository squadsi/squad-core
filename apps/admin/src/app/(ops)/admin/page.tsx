"use client";
import { useState } from "react";
import { Card, StateBlock, fmtAge, fmtNum, secondsSince } from "@/ui";
import { api } from "@/lib/api";
import { useApi, useV2 } from "@/v2/context";
import { Section } from "@/v2/Section";
import { PageHead, SubNav } from "@/v2/SubNav";

type Table = { name: string; approx_rows: number; bytes: number };
type Result = { columns: string[]; rows: Record<string, unknown>[]; row_count?: number; duration_ms?: number; truncated?: boolean; ok?: boolean; error?: string };
type Hist = { id: number; query_text?: string; duration_ms: number; row_count: number; created_at?: string };
const cell = (v: unknown) => (v === null || v === undefined ? "∅" : typeof v === "object" ? JSON.stringify(v) : String(v));

export default function DbConsolePage() {
  const { t } = useV2();
  const tables = useApi<{ tables: Table[] }>("/api/admin/db/tables", 300_000);
  const hist = useApi<{ entries: Hist[] }>("/api/admin/db/history", 0);
  const [sql, setSql] = useState("SELECT 1");
  const [filter, setFilter] = useState("");
  const [res, setRes] = useState<Result | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true); setErr(null);
    try {
      const r = await api<Result>("/api/admin/db/query", { method: "POST", body: JSON.stringify({ sql }) });
      if (r.ok === false || r.error) { setErr(r.error || "query failed"); setRes(null); } else setRes(r);
      hist.reload();
    } catch (e) { setErr(e instanceof Error ? e.message : "failed"); setRes(null); } finally { setBusy(false); }
  };
  const ts = tables.data?.tables.filter((x) => !filter || x.name.includes(filter.toLowerCase())) ?? null;
  return (
    <div>
      <PageHead title={t("admin.title")} meta={<span>read-only: SELECT / WITH / EXPLAIN only · READ ONLY transaction · 1000-row cap · 30 s timeout · every query logged</span>} />
      <SubNav section="admin" />
      <div className="grid c-1-2">
        <Card tight title="Tables" sub={ts ? String(ts.length) : undefined}>
          <div style={{ padding: 8 }}><input className="input" style={{ width: "100%" }} placeholder={t("act.search")} value={filter} onChange={(e) => setFilter(e.target.value)} /></div>
          <Section<Table[]> value={ts} loading={tables.loading} error={tables.error} onRetry={tables.reload} empty={(x) => x.length === 0}>{(xs) => (
            <div style={{ maxHeight: 520, overflow: "auto" }}><table className="table"><tbody>{xs.map((x) => (
              <tr key={x.name} style={{ cursor: "pointer" }} onClick={() => setSql(`SELECT * FROM ${x.name} ORDER BY 1 DESC LIMIT 50`)}>
                <td className="mono">{x.name}</td><td className="r t2">{fmtNum(x.approx_rows)}</td><td className="r t2"><bdi>{(x.bytes / 1048576).toFixed(1)} MB</bdi></td></tr>))}</tbody></table></div>)}</Section>
        </Card>
        <div className="stack gap-4">
          <Card title="Query" right={<button type="button" className="btn primary" disabled={busy || !sql.trim()} onClick={run}>{busy ? "…" : t("act.run")}</button>}>
            <textarea className="input mono" style={{ minHeight: 120 }} value={sql} onChange={(e) => setSql(e.target.value)}
              onKeyDown={(e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); run(); } }} spellCheck={false} dir="ltr" />
            <div className="xs faint" style={{ marginTop: 6 }}>⌘/Ctrl + Enter to run</div>
          </Card>
          {err && <StateBlock state="error" title={t("state.error")} why={err} />}
          {res && <Card tight title={<>{fmtNum(res.row_count ?? res.rows.length)} rows{res.truncated ? " (truncated)" : ""}</>} sub={res.duration_ms !== undefined ? `${res.duration_ms} ms` : undefined}>
            {res.rows.length === 0 ? <StateBlock state="empty" title={t("state.empty")} /> :
              <table className="table"><thead><tr>{res.columns.map((c) => <th key={c}>{c}</th>)}</tr></thead>
                <tbody>{res.rows.map((row, i) => <tr key={i}>{res.columns.map((c) => <td key={c} className="mono xs truncate" style={{ maxWidth: 280 }} title={cell(row[c])}>{cell(row[c])}</td>)}</tr>)}</tbody></table>}
          </Card>}
          <Card tight title="Recent queries">
            <Section<Hist[]> value={hist.data?.entries} loading={hist.loading} error={hist.error} onRetry={hist.reload} empty={(x) => x.length === 0}>{(xs) => (
              <table className="table"><tbody>{xs.slice(0, 20).map((h) => <tr key={h.id} style={{ cursor: "pointer" }} onClick={() => h.query_text && setSql(h.query_text)}>
                <td className="mono xs truncate" style={{ maxWidth: 420 }}>{h.query_text || "—"}</td><td className="r t2"><bdi>{fmtNum(h.row_count)} rows</bdi></td>
                <td className="r t2"><bdi>{h.duration_ms} ms</bdi></td><td className="r t2">{fmtAge(secondsSince(h.created_at))}</td></tr>)}</tbody></table>)}</Section>
          </Card>
        </div>
      </div>
    </div>
  );
}
