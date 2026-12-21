"use client";
import { useMemo, useState } from "react";
import { Card, Chips, Freshness, StateBlock, fmtAge, fmtNum } from "@/ui";
import { useApi, useV2 } from "./context";
import { Section, StaleBanner } from "./Section";
import { OpsLink } from "./links";
import { StateBadge } from "./rows";
import { ActionDrawer } from "./actions";
import { PageHead } from "./SubNav";
import type { Key } from "./i18n";

export type SpecRow = {
  id: string; tenant_id: string | null; tenant_name: string | null; state: string; created_at: string; updated_at: string;
  user_message: string | null; idle_seconds: number; todo_count: number; milestone_count: number; milestone_complete_count: number;
  zombie_milestone_count: number; max_claimed_ms_stale_seconds: number | null;
};
type Lifecycle = { ok: boolean; status: string; specs: SpecRow[]; total: number; error?: string };
export type HealResult = { ok?: boolean; action_taken?: string; diagnosis?: string; detail?: string };

export const FILTERS = ["active", "awaiting", "stuck", "zombie", "failed", "completed", "all"] as const;
export type Filter = (typeof FILTERS)[number];
const ACTIVE = new Set(["executing", "spec_executing_parallel", "planning", "spec_planning_milestones", "spec_analyzing_todos",
  "spec_generating", "analyzing", "discovery_in_flight"]);
export const isAwaiting = (s: string) => /pending_approval|pending_confirmation/.test(s);
const SERVER: Partial<Record<Filter, string>> = { stuck: "stuck", zombie: "zombie", failed: "failed" };

export function classify(rows: SpecRow[], f: Filter): SpecRow[] {
  if (f === "active") return rows.filter((s) => ACTIVE.has(s.state));
  if (f === "awaiting") return rows.filter((s) => isAwaiting(s.state));
  if (f === "completed") return rows.filter((s) => s.state === "completed");
  return rows;
}

export function healSummary(r: HealResult) {
  return <dl className="kv"><dt>Action</dt><dd className="mono">{r.action_taken || (r.ok === false ? "failed" : "—")}</dd>
    <dt>Diagnosis</dt><dd dir="auto">{r.diagnosis || r.detail || "—"}</dd></dl>;
}

const INTERVAL = 15_000;

/** Specs list (Live / Approvals / Triage in one view). `fixed` pins a filter (Approvals page). */
export function SpecsView({ fixed, initial }: { fixed?: Filter; initial?: Filter }) {
  const { t } = useV2();
  const [f, setF] = useState<Filter>(fixed || initial || "active");
  const srv = SERVER[f];
  const all = useApi<Lifecycle>(srv ? null : "/api/admin/specs/lifecycle?status=all&limit=200", INTERVAL);
  const bucket = useApi<Lifecycle>(srv ? `/api/admin/specs/lifecycle?status=${srv}&limit=200` : null, INTERVAL);
  const cStuck = useApi<Lifecycle>(fixed ? null : "/api/admin/specs/lifecycle?status=stuck&limit=1", 30_000);
  const cZombie = useApi<Lifecycle>(fixed ? null : "/api/admin/specs/lifecycle?status=zombie&limit=1", 30_000);
  const cFailed = useApi<Lifecycle>(fixed ? null : "/api/admin/specs/lifecycle?status=failed&limit=1", 30_000);
  const r = srv ? bucket : all;
  const [heal, setHeal] = useState<SpecRow | null>(null);
  const [sweep, setSweep] = useState(false);
  const rows = useMemo(() => (r.data?.ok === false ? null : classify(r.data?.specs || [], f)), [r.data, f]);
  const allRows = all.data?.specs || [];
  const count = (k: Filter): number | undefined => {
    if (k === "stuck") return cStuck.data?.total; if (k === "zombie") return cZombie.data?.total; if (k === "failed") return cFailed.data?.total;
    return all.data ? classify(allRows, k).length : undefined;
  };
  const backendErr = r.data && r.data.ok === false ? (r.data.error || "lifecycle query failed") : null;
  const title = fixed === "awaiting" ? t("approvals.title") : t("specs.title");
  return (
    <div>
      <PageHead title={title}
        meta={<><span>{fixed === "awaiting" ? t("approvals.why") : "spec lifecycle · last 48 h · stuck/zombie from heartbeats"}</span><Freshness at={r.at} intervalMs={INTERVAL} /></>}
        actions={<>
          {!fixed && <button type="button" className="btn danger" onClick={() => setSweep(true)}>{t("act.sweep")}</button>}
          <button type="button" className="btn" onClick={r.reload}>↻ {t("act.refresh")}</button>
        </>} />
      {!fixed && <div className="toolbar"><Chips<Filter> value={f} onChange={setF}
        options={FILTERS.map((k) => ({ key: k, label: t(`f.${k}` as Key), count: count(k) }))} /></div>}
      <StaleBanner error={r.error || backendErr} hasData={Boolean(rows)} onRetry={r.reload} />
      <Card tight>
        <Section<SpecRow[]> value={rows} loading={r.loading} error={r.error || backendErr} onRetry={r.reload}
          empty={(x) => x.length === 0} clear={["stuck", "zombie", "failed", "awaiting"].includes(f)}
          emptyWhy={f === "awaiting" ? "No spec is waiting for a customer approval." : f === "active" ? "Nothing is running right now." : undefined}>
          {(xs) => <SpecTable rows={xs} variant={f} onHeal={setHeal} />}
        </Section>
      </Card>
      <ActionDrawer<HealResult> open={Boolean(heal)} onClose={() => { setHeal(null); r.reload(); }}
        title={<>{t("act.heal")} · <span className="mono">{heal?.id.slice(-12)}</span></>}
        describe="Diagnose-then-act recovery: inspects the spec, its milestones and workspace, then takes the single safest action (or none)."
        request={() => ({ method: "POST", path: `/api/admin/specs/${encodeURIComponent(heal?.id || "")}/heal` })}
        result={healSummary} />
      <ActionDrawer<Record<string, unknown>> open={sweep} onClose={() => { setSweep(false); r.reload(); }} danger
        title={t("act.sweep")} confirmLabel={t("act.run")}
        describe="Marks every non-terminal spec / milestone / todo / lock idle for more than 24 h as failed — the hourly cron, on demand."
        request={() => ({ method: "POST", path: "/api/admin/zombie-sweep/run" })}
        result={(x) => <pre className="mono xs" style={{ whiteSpace: "pre-wrap", margin: 0 }}>{JSON.stringify(x, null, 1).slice(0, 1200)}</pre>} />
    </div>
  );
}

export function SpecTable({ rows, variant, onHeal }: { rows: SpecRow[]; variant: Filter; onHeal?: (s: SpecRow) => void }) {
  const { t } = useV2();
  return (
    <table className="table">
      <thead><tr><th>Spec</th><th>Tenant</th><th>State</th><th className="r">Milestones</th><th className="r">Idle</th>
        {variant === "stuck" && <th className="r">Heartbeat</th>}{variant === "zombie" && <th className="r">Zombie ms</th>}<th /></tr></thead>
      <tbody>{rows.map((s) => {
        const sev = s.idle_seconds > 1800 ? "danger" : s.idle_seconds > 600 ? "warn" : "";
        return (
          <tr key={s.id}>
            <td><OpsLink href={`/specs/${encodeURIComponent(s.id)}`}>
              <div className="t1 truncate" style={{ maxWidth: 360 }} dir="auto">{s.user_message || s.id}</div>
              <div className="t2 mono">{s.id}</div></OpsLink></td>
            <td>{s.tenant_id ? <OpsLink className="link" href={`/tenants/${s.tenant_id}`}>{s.tenant_name || s.tenant_id}</OpsLink> : <span className="faint">—</span>}</td>
            <td><StateBadge s={s.state} /></td>
            <td className="r">{fmtNum(s.milestone_complete_count)}/{fmtNum(s.milestone_count)}</td>
            <td className={`r ${sev}`}>{fmtAge(s.idle_seconds)}</td>
            {variant === "stuck" && <td className="r warn">{fmtAge(s.max_claimed_ms_stale_seconds)}</td>}
            {variant === "zombie" && <td className="r danger">{s.zombie_milestone_count}</td>}
            <td className="r">{onHeal && (["stuck", "zombie"].includes(variant) || sev) &&
              <button type="button" className="btn sm" data-act="heal" onClick={() => onHeal(s)}>{t("act.heal")}</button>}</td>
          </tr>);
      })}</tbody>
    </table>
  );
}

export function NoSpec() {
  const { t } = useV2();
  return <StateBlock state="empty" title={t("state.empty")} />;
}
