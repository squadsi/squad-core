"use client";
import { useState } from "react";
import { Card, fmtAge, secondsSince } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { ActionDrawer, Field } from "@/v2/actions";
import { PageHead, SubNav } from "@/v2/SubNav";

type P = { model_id: string; provider: string; input_per_1m_usd: number; output_per_1m_usd: number; cache_read_per_1m_usd: number; notes: string; updated_at: string | null };
const EMPTY = { model_id: "", provider: "", input: "", output: "", cache: "0", notes: "" };
const usd = (v: number) => "$" + v;

export default function PricingPage() {
  const { t } = useV2();
  const r = useApi<P[]>("/api/admin/cost/pricing", 120_000);
  const [edit, setEdit] = useState<null | { isNew: boolean }>(null);
  const [del, setDel] = useState<P | null>(null);
  const [q, setQ] = useState("");
  const [f, setF] = useState(EMPTY);
  const open = (p?: P) => {
    setF(p ? { model_id: p.model_id, provider: p.provider, input: String(p.input_per_1m_usd), output: String(p.output_per_1m_usd), cache: String(p.cache_read_per_1m_usd), notes: p.notes || "" } : EMPTY);
    setEdit({ isNew: !p });
  };
  const rows = r.data?.filter((p) => !q || p.model_id.toLowerCase().includes(q.toLowerCase()) || p.provider.includes(q.toLowerCase())) ?? null;
  return (
    <div>
      <PageHead title={t("costs.title")} meta={<span>USD per 1M tokens · the cost ledger prices every call from this table (changes apply immediately)</span>}
        actions={<><button type="button" className="btn primary" onClick={() => open()}>+ {t("act.add")}</button><button type="button" className="btn" onClick={r.reload}>↻ {t("act.refresh")}</button></>} />
      <SubNav section="costs" />
      <div className="toolbar"><input className="input" placeholder={t("act.search")} value={q} onChange={(e) => setQ(e.target.value)} /></div>
      <StaleBanner error={r.error} hasData={Boolean(r.data)} onRetry={r.reload} />
      <Card tight><Section<P[]> value={rows} loading={r.loading} error={r.error} onRetry={r.reload} empty={(x) => x.length === 0}>{(xs) => (
        <table className="table"><thead><tr><th>Model</th><th>Provider</th><th className="r">Input</th><th className="r">Output</th><th className="r">Cache read</th><th className="r">Updated</th><th /></tr></thead>
          <tbody>{xs.map((p) => <tr key={p.model_id + p.provider}><td><div className="t1 mono">{p.model_id}</div>{p.notes && <div className="t2">{p.notes}</div>}</td><td>{p.provider}</td>
            <td className="r">{usd(p.input_per_1m_usd)}</td><td className="r">{usd(p.output_per_1m_usd)}</td><td className="r">{usd(p.cache_read_per_1m_usd)}</td>
            <td className="r">{fmtAge(secondsSince(p.updated_at))}</td>
            <td className="r"><div className="row" style={{ justifyContent: "flex-end" }}><button type="button" className="btn sm" onClick={() => open(p)}>{t("act.edit")}</button>
              <button type="button" className="btn sm danger" onClick={() => setDel(p)}>{t("act.delete")}</button></div></td></tr>)}</tbody></table>)}</Section></Card>
      <ActionDrawer open={Boolean(edit)} onClose={() => { setEdit(null); r.reload(); }} title={edit?.isNew ? <>{t("act.add")} · {t("pricing.title")}</> : <>{t("act.edit")} · <span className="mono">{f.model_id}</span></>}
        fields={<>
          <Field label="Model id"><input className="input mono" value={f.model_id} disabled={!edit?.isNew} onChange={(e) => setF({ ...f, model_id: e.target.value.trim() })} /></Field>
          <Field label="Provider"><input className="input" value={f.provider} onChange={(e) => setF({ ...f, provider: e.target.value.trim() })} /></Field>
          <Field label="Input USD/1M"><input className="input" inputMode="decimal" value={f.input} onChange={(e) => setF({ ...f, input: e.target.value })} /></Field>
          <Field label="Output USD/1M"><input className="input" inputMode="decimal" value={f.output} onChange={(e) => setF({ ...f, output: e.target.value })} /></Field>
          <Field label="Cache read USD/1M"><input className="input" inputMode="decimal" value={f.cache} onChange={(e) => setF({ ...f, cache: e.target.value })} /></Field>
          <Field label="Notes"><input className="input" value={f.notes} onChange={(e) => setF({ ...f, notes: e.target.value })} /></Field>
        </>}
        request={() => {
          const n = [f.input, f.output, f.cache].map(Number);
          if (!f.model_id) return "Model id is required";
          if (!f.provider.trim()) return "Provider is required (e.g. openai, anthropic, ollama, bedrock) — there is no default";
          if (n.some((x) => !(x >= 0)) || f.input === "" || f.output === "") return "Prices must be numbers ≥ 0";
          return { method: "PUT", path: "/api/admin/cost/pricing/" + encodeURIComponent(f.model_id),
            body: { model_id: f.model_id, provider: f.provider.trim().toLowerCase(), input_per_1m_usd: n[0], output_per_1m_usd: n[1], cache_read_per_1m_usd: n[2], notes: f.notes } };
        }} />
      <ActionDrawer open={Boolean(del)} onClose={() => { setDel(null); r.reload(); }} danger title={<>{t("act.delete")} · <span className="mono">{del?.model_id}</span></>}
        describe="Calls on this model will be priced at zero until a row is added back."
        request={() => ({ method: "DELETE", path: "/api/admin/cost/pricing/" + encodeURIComponent(del?.model_id || "") })} />
    </div>
  );
}
