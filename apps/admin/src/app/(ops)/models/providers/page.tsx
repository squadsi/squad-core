"use client";
import { useState } from "react";
import { Badge, Card, fmtNum } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { ActionDrawer, Field } from "@/v2/actions";
import { PageHead, SubNav } from "@/v2/SubNav";

type P = { provider_id: string; kind: string; display_name: string; api_base: string | null; api_key_env: string; enabled: boolean; notes: string; has_credentials: boolean; updated_at: string };
type Test = { ok: boolean; model?: string; response_text?: string; input_tokens?: number; output_tokens?: number; latency_ms?: number; error?: string };
const KINDS = ["bedrock", "bedrock_mantle", "openai_compatible", "anthropic_direct"];
type F = { provider_id: string; kind: string; display_name: string; api_base: string; api_key_env: string; enabled: boolean; notes: string; isNew: boolean };

export default function ProvidersPage() {
  const { t } = useV2();
  const r = useApi<P[]>("/api/admin/llm-providers", 60_000);
  const [f, setF] = useState<F | null>(null);
  const [del, setDel] = useState<P | null>(null);
  const [test, setTest] = useState<P | null>(null);
  const [model, setModel] = useState("");
  const body = (x: F | P, enabled: boolean) => ({ kind: x.kind, display_name: x.display_name, api_base: x.api_base || null, api_key_env: x.api_key_env, enabled, notes: x.notes || "" });
  return (
    <div>
      <PageHead title={t("providers.title")} meta={<span>where model calls are sent · keys live in env vars (only the variable name is stored)</span>}
        actions={<><button type="button" className="btn primary" onClick={() => setF({ provider_id: "", kind: "openai_compatible", display_name: "", api_base: "", api_key_env: "", enabled: true, notes: "", isNew: true })}>+ {t("act.add")}</button>
          <button type="button" className="btn" onClick={r.reload}>↻ {t("act.refresh")}</button></>} />
      <SubNav section="models" />
      <StaleBanner error={r.error} hasData={Boolean(r.data)} onRetry={r.reload} />
      <Card tight><Section<P[]> value={r.data} loading={r.loading} error={r.error} onRetry={r.reload} empty={(x) => x.length === 0}>{(xs) => (
        <table className="table"><thead><tr><th>Provider</th><th>Kind</th><th>Key env</th><th>Credentials</th><th>Status</th><th /></tr></thead>
          <tbody>{xs.map((p) => <tr key={p.provider_id}><td><div className="t1">{p.display_name || p.provider_id}</div><div className="t2 mono">{p.provider_id}{p.api_base ? " · " + p.api_base : ""}</div></td>
            <td className="mono t2">{p.kind}</td><td className="mono t2">{p.api_key_env}</td>
            <td>{p.has_credentials ? <Badge tone="ok">present</Badge> : <Badge tone="danger">missing</Badge>}</td>
            <td><Badge tone={p.enabled ? "ok" : "neutral"}>{p.enabled ? "enabled" : "disabled"}</Badge></td>
            <td className="r"><div className="row" style={{ justifyContent: "flex-end" }}>
              <button type="button" className="btn sm" onClick={() => { setModel(""); setTest(p); }}>{t("act.test")}</button>
              <button type="button" className="btn sm" onClick={() => setF({ ...p, api_base: p.api_base || "", isNew: false })}>{t("act.edit")}</button>
              <button type="button" className="btn sm danger" onClick={() => setDel(p)}>{t("act.delete")}</button></div></td></tr>)}</tbody></table>)}</Section></Card>
      <ActionDrawer open={Boolean(f)} onClose={() => { setF(null); r.reload(); }} title={f?.isNew ? <>{t("act.add")} · provider</> : <>{t("act.edit")} · <span className="mono">{f?.provider_id}</span></>}
        fields={f && <>
          <Field label="Provider id"><input className="input mono" disabled={!f.isNew} value={f.provider_id} onChange={(e) => setF({ ...f, provider_id: e.target.value.trim() })} /></Field>
          <Field label="Kind"><select className="input" value={f.kind} onChange={(e) => setF({ ...f, kind: e.target.value })}>{KINDS.map((k) => <option key={k} value={k}>{k}</option>)}</select></Field>
          <Field label="Display name"><input className="input" value={f.display_name} onChange={(e) => setF({ ...f, display_name: e.target.value })} /></Field>
          <Field label="API base (optional)"><input className="input mono" value={f.api_base} onChange={(e) => setF({ ...f, api_base: e.target.value.trim() })} /></Field>
          <Field label="API key env var" hint="UPPER_CASE name of the env var on the server — never the key itself"><input className="input mono" value={f.api_key_env} onChange={(e) => setF({ ...f, api_key_env: e.target.value.trim() })} /></Field>
          <Field label="Notes"><input className="input" value={f.notes} onChange={(e) => setF({ ...f, notes: e.target.value })} /></Field>
          <label className="row sm"><input type="checkbox" checked={f.enabled} onChange={(e) => setF({ ...f, enabled: e.target.checked })} /> enabled</label>
        </>}
        request={() => {
          if (!f) return "nothing to save";
          if (!/^[A-Za-z0-9_-]+$/.test(f.provider_id)) return "Provider id: letters, digits, _ or -";
          if (!/^[A-Z0-9_]+$/.test(f.api_key_env)) return "Key env var must be UPPER_CASE_WITH_UNDERSCORES";
          return { method: "PUT", path: "/api/admin/llm-providers/" + encodeURIComponent(f.provider_id), body: body(f, f.enabled) };
        }} />
      <ActionDrawer open={Boolean(del)} onClose={() => { setDel(null); r.reload(); }} danger title={<>{t("act.delete")} · <span className="mono">{del?.provider_id}</span></>}
        describe="Stage-model rows that reference it keep working on their default provider (provider_id set to null)."
        request={() => (del ? { method: "DELETE", path: "/api/admin/llm-providers/" + encodeURIComponent(del.provider_id) } : "nothing selected")} />
      <ActionDrawer<Test> open={Boolean(test)} onClose={() => setTest(null)} title={<>{t("act.test")} · <span className="mono">{test?.provider_id}</span></>}
        describe="Sends one tiny prompt (“reply pong”) through this provider and reports latency and tokens. Costs a fraction of a cent."
        fields={<Field label="Model id"><input className="input mono" value={model} onChange={(e) => setModel(e.target.value.trim())} /></Field>}
        request={() => (test && model ? { method: "POST", path: "/api/admin/llm-providers/" + encodeURIComponent(test.provider_id) + "/test", body: { model, prompt: "Reply with the single word: pong." } } : "Model id is required")}
        result={(x) => x.ok ? <dl className="kv"><dt>Model</dt><dd className="mono">{x.model}</dd><dt>Latency</dt><dd><bdi>{fmtNum(x.latency_ms)} ms</bdi></dd>
          <dt>Tokens</dt><dd>{fmtNum(x.input_tokens)} in · {fmtNum(x.output_tokens)} out</dd></dl> : <span className="danger">{x.error || "failed"}</span>} />
    </div>
  );
}
