"use client";
import { useMemo, useState } from "react";
import { Card, StateBlock, fmtAge, secondsSince } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { OpsLink } from "@/v2/links";
import { ActionDrawer, Field } from "@/v2/actions";
import { PageHead } from "@/v2/SubNav";
import { flagText, flagValue } from "@/v2/flags";

type Err = { error: string };
type Reg = { key: string; type: string | null; default: string | number | boolean | null; owner: string | null; expiry: string | null };
type Ov = { key: string; value: string; scope: string; scope_id: string; expires_at: string | null; updated_at: string | null; expired: boolean };
type R = { registry: Reg[] | Err; overrides: Ov[] | Err; tenants: Record<string, string> | Err };
type Form = { key: string; scope: "global" | "tenant" | "user"; scope_id: string; value: string; ttl: string; isNew: boolean; remove?: boolean };

const modeOf = (v: string) => { const x = flagText(v); return ["on", "true", "enforce", "1"].includes(x) ? "enforce" : x === "shadow" ? "shadow" : "off"; };

export default function FlagsPage() {
  const { t } = useV2();
  const r = useApi<R>("/api/admin/v2/flags", 60_000);
  const [q, setQ] = useState("");
  const [f, setF] = useState<Form | null>(null);
  const d = r.data;
  const tenants = d && !("error" in d.tenants) ? d.tenants : {};
  const ov = d && Array.isArray(d.overrides) ? d.overrides : null;
  const reg = d && Array.isArray(d.registry) ? d.registry : null;
  const keys = useMemo(() => [...new Set([...(reg || []).map((x) => x.key), ...(ov || []).map((x) => x.key)])].sort(), [reg, ov]);
  const match = (k: string) => !q || k.toLowerCase().includes(q.toLowerCase());
  return (
    <div>
      <PageHead title={t("flags.title")} meta={<span>database overrides win over code defaults · scope: global → tenant → user · changes apply within the flag cache TTL (~60 s)</span>}
        actions={<><button type="button" className="btn primary" onClick={() => setF({ key: "", scope: "global", scope_id: "", value: "", ttl: "", isNew: true })}>+ {t("act.add")}</button>
          <button type="button" className="btn" onClick={r.reload}>↻ {t("act.refresh")}</button></>} />
      <div className="toolbar"><input className="input" placeholder={t("act.search")} value={q} onChange={(e) => setQ(e.target.value)} /></div>
      <StaleBanner error={r.error} hasData={Boolean(d)} onRetry={r.reload} />
      {!d && !r.error && <StateBlock state="loading" title={t("state.loading")} />}
      {d && <div className="stack gap-4">
        <Card tight title={t("flags.overrides")} sub={ov ? String(ov.length) : undefined}>
          <Section<Ov[]> value={d.overrides} empty={(x) => x.filter((o) => match(o.key)).length === 0} emptyWhy="No database overrides; code defaults apply.">{(xs) => (
            <table className="table"><thead><tr><th>Flag</th><th>Scope</th><th>Value</th><th>Expires</th><th className="r">Updated</th><th /></tr></thead>
              <tbody>{xs.filter((o) => match(o.key)).map((o) => (
                <tr key={o.key + o.scope + o.scope_id} className={o.expired ? "is-stale" : ""}><td className="mono">{o.key}</td>
                  <td>{o.scope}{o.scope_id && <> · {o.scope === "tenant" ? <OpsLink className="link" href={`/tenants/${o.scope_id}`}>{tenants[o.scope_id] || o.scope_id}</OpsLink> : <span className="mono">{o.scope_id}</span>}</>}</td>
                  <td><span className={`mode ${modeOf(o.value)}`}>{flagText(o.value)}</span></td>
                  <td>{o.expires_at ? (o.expired ? "expired" : o.expires_at.slice(0, 16).replace("T", " ")) : "—"}</td>
                  <td className="r">{fmtAge(secondsSince(o.updated_at))}</td>
                  <td className="r"><div className="row" style={{ justifyContent: "flex-end" }}>
                    <button type="button" className="btn sm" onClick={() => setF({ key: o.key, scope: o.scope as Form["scope"], scope_id: o.scope_id, value: flagText(o.value), ttl: "", isNew: false })}>{t("act.edit")}</button>
                    <button type="button" className="btn sm danger" onClick={() => setF({ key: o.key, scope: o.scope as Form["scope"], scope_id: o.scope_id, value: "", ttl: "", isNew: false, remove: true })}>{t("act.delete")}</button></div></td></tr>))}</tbody></table>)}</Section>
        </Card>
        <Card tight title={t("flags.registry")} sub={reg ? String(reg.length) : undefined}>
          <Section<Reg[]> value={d.registry} empty={(x) => x.filter((g) => match(g.key)).length === 0}>{(xs) => (
            <table className="table"><thead><tr><th>Flag</th><th>Type</th><th>Default</th><th>Owner</th><th>Expiry</th></tr></thead>
              <tbody>{xs.filter((g) => match(g.key)).map((g) => <tr key={g.key}><td className="mono">{g.key}</td><td className="t2">{g.type || "—"}</td>
                <td className="mono t2">{g.default === null ? "—" : String(g.default)}</td><td className="t2">{g.owner || "—"}</td><td className="t2">{g.expiry || "—"}</td></tr>)}</tbody></table>)}</Section>
        </Card>
      </div>}
      <datalist id="flag-keys">{keys.map((k) => <option key={k} value={k} />)}</datalist>
      <ActionDrawer open={Boolean(f)} onClose={() => { setF(null); r.reload(); }} danger={Boolean(f?.remove)}
        title={f?.remove ? <>{t("act.delete")} · <span className="mono">{f.key}</span></> : f?.isNew ? <>{t("act.add")} · flag</> : <>{t("act.edit")} · <span className="mono">{f?.key}</span></>}
        describe={f?.remove ? "Removes the override at this scope; the next scope up (or the code default) applies." : "Writes feature_flags via the flag service (upsert)."}
        fields={f && !f.remove && <>
          <Field label="Flag"><input className="input mono" list="flag-keys" disabled={!f.isNew} value={f.key} onChange={(e) => setF({ ...f, key: e.target.value.trim() })} /></Field>
          <Field label="Scope"><select className="input" disabled={!f.isNew} value={f.scope} onChange={(e) => setF({ ...f, scope: e.target.value as Form["scope"], scope_id: "" })}>
            <option value="global">global</option><option value="tenant">tenant</option><option value="user">user</option></select></Field>
          {f.scope === "tenant" && <Field label="Tenant"><select className="input" disabled={!f.isNew} value={f.scope_id} onChange={(e) => setF({ ...f, scope_id: e.target.value })}>
            <option value="">—</option>{Object.entries(tenants).map(([id, n]) => <option key={id} value={id}>{n} ({id})</option>)}</select></Field>}
          {f.scope === "user" && <Field label="User id"><input className="input mono" disabled={!f.isNew} value={f.scope_id} onChange={(e) => setF({ ...f, scope_id: e.target.value.trim() })} /></Field>}
          <Field label="Value" hint="on / off / shadow / enforce / true / false / a number"><input className="input mono" value={f.value} onChange={(e) => setF({ ...f, value: e.target.value })} /></Field>
          <Field label="Expires after (seconds, optional)"><input className="input" inputMode="numeric" value={f.ttl} onChange={(e) => setF({ ...f, ttl: e.target.value })} /></Field>
        </>}
        request={() => {
          if (!f || !f.key) return "Flag key is required";
          if (f.scope !== "global" && !f.scope_id) return "Pick the tenant / user for this scope";
          if (!f.remove && !f.value.trim()) return "Value is required";
          return { method: "POST", path: "/api/ops/flags/set", body: { key: f.key, scope: f.scope, scope_id: f.scope_id, value: f.remove ? null : flagValue(f.value),
            ttl_seconds: f.ttl ? Number(f.ttl) : undefined } };
        }} />
    </div>
  );
}
