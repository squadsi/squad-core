"use client";
import { useState } from "react";
import { Badge, Card, StateBlock } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { ActionDrawer, Field } from "@/v2/actions";
import { PageHead, SubNav } from "@/v2/SubNav";

type Round = { stage: string; default: number; effective: number; overridden: boolean; flag_key: string; min: number; max: number; note?: string };
type Mig = { file: string; revision: string };
type Db = { current_revision: string | null; total_tables: number; migrations: Mig[]; pending_migrations: Mig[] };

export default function EnginePage() {
  const { t } = useV2();
  const r = useApi<{ ok: boolean; stages: Round[]; error?: string }>("/api/ops/stage-rounds", 60_000);
  const db = useApi<Db>("/api/ops/db-state", 300_000);
  const [set, setSet] = useState<Round | null>(null);
  const [val, setVal] = useState("");
  const [reset, setReset] = useState<Round | null>(null);
  const bad = r.data && r.data.ok === false ? r.data.error || "failed" : null;
  return (
    <div>
      <PageHead title={t("engine.title")} meta={<span>live pipeline tuning (flag store) and schema state</span>}
        actions={<button type="button" className="btn" onClick={() => { r.reload(); db.reload(); }}>↻ {t("act.refresh")}</button>} />
      <SubNav section="admin" />
      <StaleBanner error={r.error || bad} hasData={Boolean(r.data?.stages)} onRetry={r.reload} />
      <div className="grid c-2-1">
        <Card tight title={t("engine.rounds")} sub="max agentic rounds per stage · applies within ~60 s">
          <Section<Round[]> value={r.data?.stages} loading={r.loading} error={r.error || bad} onRetry={r.reload} empty={(x) => x.length === 0}>{(xs) => (
            <table className="table"><thead><tr><th>Stage</th><th className="r">Default</th><th className="r">Effective</th><th className="r">Range</th><th /></tr></thead>
              <tbody>{xs.map((x) => <tr key={x.stage}><td><div className="mono t1">{x.stage}</div>{x.note && <div className="t2">{x.note}</div>}</td>
                <td className="r">{x.default}</td><td className="r b">{x.effective} {x.overridden && <Badge tone="brand" nodot>override</Badge>}</td>
                <td className="r t2">{x.min}–{x.max}</td>
                <td className="r"><div className="row" style={{ justifyContent: "flex-end" }}>
                  <button type="button" className="btn sm" onClick={() => { setVal(String(x.effective)); setSet(x); }}>{t("act.edit")}</button>
                  {x.overridden && <button type="button" className="btn sm" onClick={() => setReset(x)}>{t("act.reset")}</button>}</div></td></tr>)}</tbody></table>)}</Section>
        </Card>
        <Card tight title={t("engine.migrations")} sub={db.data ? `current ${db.data.current_revision || "—"}` : undefined}>
          <Section<Db> value={db.data} loading={db.loading} error={db.error} onRetry={db.reload}>{(d) => (
            d.pending_migrations.length === 0 ? <StateBlock state="clear" title="Schema is at head" why={`${d.migrations.length} migrations · ${d.total_tables} tables`} /> :
              <table className="table"><tbody>{d.pending_migrations.map((m) => <tr key={m.revision}><td className="mono warn">{m.revision}</td><td className="t2 mono">{m.file}</td></tr>)}</tbody></table>)}</Section>
        </Card>
      </div>
      <ActionDrawer open={Boolean(set)} onClose={() => { setSet(null); r.reload(); }} title={<>{t("act.edit")} · <span className="mono">{set?.stage}</span></>}
        describe={set ? `Default ${set.default}; allowed ${set.min}–${set.max}. Writes flag ${set.flag_key} (global).` : undefined}
        fields={<Field label="Max rounds"><input className="input" inputMode="numeric" value={val} onChange={(e) => setVal(e.target.value)} /></Field>}
        request={() => {
          const n = Number(val);
          if (!set || !Number.isInteger(n) || n < set.min || n > set.max) return set ? `Enter a whole number ${set.min}–${set.max}` : "no stage";
          return { method: "PUT", path: `/api/ops/stage-rounds/${encodeURIComponent(set.stage)}`, body: { value: n, scope: "global" } };
        }} />
      <ActionDrawer open={Boolean(reset)} onClose={() => { setReset(null); r.reload(); }} title={<>{t("act.reset")} · <span className="mono">{reset?.stage}</span></>}
        describe={reset ? `Back to the code default (${reset.default}).` : undefined}
        request={() => (reset ? { method: "DELETE", path: `/api/ops/stage-rounds/${encodeURIComponent(reset.stage)}?scope=global` } : "no stage")} />
    </div>
  );
}
