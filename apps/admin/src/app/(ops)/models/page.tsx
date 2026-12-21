"use client";
import { useMemo, useState } from "react";
import { Badge, Card, StateBlock, fmtAge, secondsSince } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { ActionDrawer, Field } from "@/v2/actions";
import { PageHead, SubNav } from "@/v2/SubNav";

type Row = { id: number; stage: string; priority: number; model_id: string; provider: string; provider_id?: string | null; enabled: boolean; notes: string | null; updated_at: string };
type Preset = { preset_name: string; rows: number; stages: number; updated: string | null };
type Diff = { changed: string[]; added: string[]; removed: string[] };
type Edit = { stage: string; priority: string; model_id: string; provider: string; enabled: boolean; notes: string; isNew: boolean };

export default function ModelsPage() {
  const { t } = useV2();
  const r = useApi<Row[]>("/api/admin/stage-models", 60_000);
  const stages = useApi<{ stages: string[] }>("/api/admin/stage-models/_stages");
  const presets = useApi<Preset[]>("/api/admin/stage-presets", 120_000);
  const [edit, setEdit] = useState<Edit | null>(null);
  const [del, setDel] = useState<Row | null>(null);
  const [toggle, setToggle] = useState<Row | null>(null);
  const [apply, setApply] = useState<string | null>(null);
  const diff = useApi<Diff>(apply ? `/api/admin/stage-presets/${encodeURIComponent(apply || "")}/diff` : null);
  const [save, setSave] = useState(false);
  const [saveName, setSaveName] = useState("");
  const [delPreset, setDelPreset] = useState<string | null>(null);
  const byStage = useMemo(() => {
    const m = new Map<string, Row[]>();
    for (const x of r.data || []) m.set(x.stage, [...(m.get(x.stage) || []), x].sort((a, b) => a.priority - b.priority));
    return [...m.entries()].sort((a, b) => a[0].localeCompare(b[0]));
  }, [r.data]);
  const reloadAll = () => { r.reload(); presets.reload(); };
  return (
    <div>
      <PageHead title={t("models.title")} meta={<span>which model serves each pipeline stage (priority 1 = primary, then fallbacks) · changes apply within 60 s</span>}
        actions={<><button type="button" className="btn primary" onClick={() => setEdit({ stage: stages.data?.stages[0] || "", priority: "1", model_id: "", provider: "", enabled: true, notes: "", isNew: true })}>+ {t("act.add")}</button>
          <button type="button" className="btn" onClick={reloadAll}>↻ {t("act.refresh")}</button></>} />
      <SubNav section="models" />
      <StaleBanner error={r.error} hasData={Boolean(r.data)} onRetry={r.reload} />
      <div className="grid c-2-1">
        <Card tight title={t("sub.routing")}>
          <Section<[string, Row[]][]> value={r.data ? byStage : null} loading={r.loading} error={r.error} onRetry={r.reload} empty={(x) => x.length === 0}>{(groups) => (
            <table className="table"><thead><tr><th>Stage</th><th className="r">#</th><th>Model</th><th>Provider</th><th>On</th><th /></tr></thead>
              <tbody>{groups.flatMap(([stage, rows]) => rows.map((x, i) => (
                <tr key={x.id}><td className="mono">{i === 0 ? stage : ""}</td><td className="r">{x.priority}</td>
                  <td><div className="t1 mono">{x.model_id}</div>{x.notes && <div className="t2">{x.notes}</div>}</td>
                  <td className="t2">{x.provider_id || x.provider}</td>
                  <td><button type="button" className="btn ghost sm" aria-label="toggle" onClick={() => setToggle(x)}><span className={`tog${x.enabled ? " on" : ""}`} /></button></td>
                  <td className="r"><div className="row" style={{ justifyContent: "flex-end" }}>
                    <button type="button" className="btn sm" onClick={() => setEdit({ stage: x.stage, priority: String(x.priority), model_id: x.model_id, provider: x.provider || "", enabled: x.enabled, notes: x.notes || "", isNew: false })}>{t("act.edit")}</button>
                    <button type="button" className="btn sm danger" onClick={() => setDel(x)}>{t("act.delete")}</button></div></td></tr>)))}</tbody></table>)}</Section>
        </Card>
        <Card tight title={t("models.presets")} right={<button type="button" className="btn sm" onClick={() => { setSaveName(""); setSave(true); }}>Snapshot live</button>}>
          <Section<Preset[]> value={presets.data} loading={presets.loading} error={presets.error} onRetry={presets.reload} empty={(x) => x.length === 0}
            emptyWhy="Snapshot live saves the current routing as a named preset.">{(ps) => (
            <table className="table"><tbody>{ps.map((p) => <tr key={p.preset_name}><td><div className="t1 mono">{p.preset_name}</div>
              <div className="t2">{p.rows} rows · {p.stages} stages · {fmtAge(secondsSince(p.updated))}</div></td>
              <td className="r"><div className="row" style={{ justifyContent: "flex-end" }}><button type="button" className="btn sm" onClick={() => setApply(p.preset_name)}>{t("act.apply")}</button>
                {p.preset_name !== "__previous" && <button type="button" className="btn sm danger" onClick={() => setDelPreset(p.preset_name)}>{t("act.delete")}</button>}</div></td></tr>)}</tbody></table>)}</Section>
        </Card>
      </div>
      <ActionDrawer open={Boolean(edit)} onClose={() => { setEdit(null); r.reload(); }} title={edit?.isNew ? <>{t("act.add")} · stage model</> : <>{t("act.edit")} · <span className="mono">{edit?.stage}#{edit?.priority}</span></>}
        describe="Name the provider explicitly (e.g. openai, anthropic, ollama, bedrock) — there is no default. Stage rules are enforced by the server."
        fields={edit && <>
          <Field label="Stage">{edit.isNew ? <select className="input" value={edit.stage} onChange={(e) => setEdit({ ...edit, stage: e.target.value })}>
            {(stages.data?.stages || []).map((s) => <option key={s} value={s}>{s}</option>)}</select> : <span className="mono">{edit.stage}</span>}</Field>
          <Field label="Priority (1 = primary)"><input className="input" inputMode="numeric" disabled={!edit.isNew} value={edit.priority} onChange={(e) => setEdit({ ...edit, priority: e.target.value })} /></Field>
          <Field label="Model id"><input className="input mono" value={edit.model_id} onChange={(e) => setEdit({ ...edit, model_id: e.target.value })} /></Field>
          <Field label="Provider"><input className="input mono" placeholder="openai · anthropic · ollama · bedrock" value={edit.provider} onChange={(e) => setEdit({ ...edit, provider: e.target.value })} /></Field>
          <Field label="Notes"><input className="input" value={edit.notes} onChange={(e) => setEdit({ ...edit, notes: e.target.value })} /></Field>
          <label className="row sm"><input type="checkbox" checked={edit.enabled} onChange={(e) => setEdit({ ...edit, enabled: e.target.checked })} /> enabled</label>
        </>}
        request={() => {
          if (!edit) return "nothing to save";
          const p = Number(edit.priority);
          if (!edit.stage || !(p >= 1 && p <= 10)) return "Stage and a priority 1–10 are required";
          if (!edit.model_id.trim()) return "Model id is required";
          if (!edit.provider.trim()) return "Provider is required (e.g. openai, anthropic, ollama, bedrock) — there is no default";
          return { method: "PUT", path: `/api/admin/stage-models/${encodeURIComponent(edit.stage)}/${p}`, body: { model_id: edit.model_id.trim(), provider: edit.provider.trim().toLowerCase(), enabled: edit.enabled, notes: edit.notes || null } };
        }} />
      <ActionDrawer open={Boolean(toggle)} onClose={() => { setToggle(null); r.reload(); }} title={<>{toggle?.enabled ? t("act.disable") : t("act.enable")} · <span className="mono">{toggle?.stage}#{toggle?.priority}</span></>}
        request={() => toggle ? { method: "PUT", path: `/api/admin/stage-models/${encodeURIComponent(toggle.stage)}/${toggle.priority}`,
          body: { model_id: toggle.model_id, provider: toggle.provider, enabled: !toggle.enabled, notes: toggle.notes } } : "nothing selected"} />
      <ActionDrawer open={Boolean(del)} onClose={() => { setDel(null); r.reload(); }} danger title={<>{t("act.delete")} · <span className="mono">{del?.stage}#{del?.priority}</span></>}
        describe={del?.priority === 1 ? "This is the PRIMARY model for the stage — the next priority becomes primary." : undefined}
        request={() => del ? { method: "DELETE", path: `/api/admin/stage-models/${encodeURIComponent(del.stage)}/${del.priority}` } : "nothing selected"} />
      <ActionDrawer open={save} onClose={() => { setSave(false); presets.reload(); }} title="Snapshot live routing as a preset"
        fields={<Field label="Preset name"><input className="input mono" value={saveName} onChange={(e) => setSaveName(e.target.value.trim())} /></Field>}
        request={() => (/^[a-zA-Z0-9_.-]{2,40}$/.test(saveName) ? { method: "POST", path: `/api/admin/stage-presets/${encodeURIComponent(saveName)}/save` } : "Name: 2–40 letters, digits, . _ -")} />
      <ActionDrawer open={Boolean(apply)} onClose={() => { setApply(null); reloadAll(); }} danger title={<>{t("act.apply")} · <span className="mono">{apply}</span></>}
        describe="Re-points every stage at this preset atomically. The current routing is backed up as '__previous' first."
        fields={<Section<Diff> value={diff.data} loading={diff.loading} error={diff.error} onRetry={diff.reload}
          empty={(x) => !x.changed.length && !x.added.length && !x.removed.length} emptyWhy="Live routing already matches this preset.">{(x) => (
          <div className="stack xs mono">{x.changed.map((c) => <div key={c}><Badge tone="warn" nodot>~</Badge> {c}</div>)}
            {x.added.map((c) => <div key={c}><Badge tone="ok" nodot>+</Badge> {c}</div>)}{x.removed.map((c) => <div key={c}><Badge tone="danger" nodot>−</Badge> {c}</div>)}</div>)}</Section>}
        request={() => (apply ? { method: "POST", path: `/api/admin/stage-presets/${encodeURIComponent(apply)}/apply` } : "no preset")} />
      <ActionDrawer open={Boolean(delPreset)} onClose={() => { setDelPreset(null); presets.reload(); }} danger title={<>{t("act.delete")} · <span className="mono">{delPreset}</span></>}
        request={() => (delPreset ? { method: "DELETE", path: `/api/admin/stage-presets/${encodeURIComponent(delPreset)}` } : "no preset")} />
      {stages.error && <StateBlock state="error" title={t("state.error")} why={stages.error} />}
    </div>
  );
}
