"use client";
import { useEffect, useState } from "react";
import { Badge, Card, Drawer, Progress, StateBlock, fmtAge, fmtNum, secondsSince } from "@/ui";
import { api } from "@/lib/api";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { StateBadge } from "@/v2/rows";
import { ActionDrawer } from "@/v2/actions";
import { PageHead, SubNav } from "@/v2/SubNav";

type Repo = { repo_name: string; status: string; files_indexed: number; progress: number; error?: string };
type Status = { status: string; repos: Repo[] | { total: number; indexed: number; details: Repo[] }; total_files: number; files?: number;
  last_indexed?: string; last_indexed_at?: string; last_error?: string; error?: string };
type Proj = { id: string; name: string; workspace_id: string };
type Ev = { id: number; repo_name: string | null; phase: string; level: string; message: string | null; error: string | null; ts: string };
type Sub = { status: "red" | "amber" | "green"; reasons: string[]; [k: string]: unknown };
type Brain = { subsystems: { atlas: Sub; graph: Sub; vibe: Sub; design?: Sub }; counters_warm?: boolean;
  repos: { project: string; repo: string; branch: string; indexed_sha: string; head_sha: string; behind: boolean; behind_min: number;
    coverage: { indexable?: number; indexed?: number; missing?: number } | null; failures_6h: string[]; graph: { exists: boolean; fresh: boolean }; status: string }[] };
const TONE = { red: "danger", amber: "warn", green: "ok" } as const;
const BRAIN_KEYS: Record<string, [string, string][]> = {
  atlas: [["writes_24h", "index passes 24h"], ["reads_24h", "reads 24h"], ["reads_14d", "reads 14d"], ["behind", "repos behind"], ["coverage_missing", "files missing"]],
  graph: [["fresh", "graphs fresh"], ["missing", "missing"], ["builds_24h", "builds 24h"], ["reads_24h", "reads 24h"]],
  vibe: [["fresh", "projects fresh"], ["stale", "stale"], ["unknown", "no stamp"], ["injections_24h", "injections 24h"], ["injections_14d", "14d"]],
  design: [["front", "front repos"], ["backend", "backend (none)"], ["pending", "pending"], ["stale", "stale"], ["injections_24h", "UI-step injections 24h"], ["skips_24h", "skipped 24h"], ["injections_14d", "14d"]],
};
const BRAIN_LABEL: Record<string, string> = { atlas: "Atlas (code index)", graph: "Code graph", vibe: "Vibe files", design: "DESIGN.md (front repos)" };

function BrainCard() {
  const b = useApi<Brain>("/api/admin/v2/brain", 60_000);
  const [open, setOpen] = useState(false);
  return (
    <Card tight><Section<Brain> value={b.data} loading={b.loading} error={b.error} onRetry={b.reload}>{(d) => (
      <div className="stack" style={{ gap: 8 }}>
        <div className="row" style={{ gap: 16, flexWrap: "wrap" }}>
          {(["atlas", "graph", "vibe", "design"] as const).filter((k) => d.subsystems[k]).map((k) => { const s = d.subsystems[k] as Sub; return (
            <div key={k} className="stack" style={{ gap: 2, minWidth: 220 }}>
              <div className="row" style={{ gap: 6 }}><span className="t1">{BRAIN_LABEL[k]}{k === "design" && s.mode && s.mode !== "on" ? ` (${String(s.mode)})` : ""}</span>
                <Badge tone={TONE[s.status] || "neutral"}>{s.status}</Badge></div>
              <div className="xs faint">{BRAIN_KEYS[k].map(([f, l]) => `${l} ${fmtNum(Number(s[f] ?? 0))}`).join(" · ")}</div>
              {s.reasons.map((r) => <div key={r} className={`xs ${s.status === "red" ? "danger" : "warn"}`}>{r}</div>)}
            </div>); })}
        </div>
        {!d.counters_warm && <div className="xs faint">read/injection counters still warming up — DEAD alerts start after a full window</div>}
        <button type="button" className="btn sm" style={{ alignSelf: "flex-start" }} onClick={() => setOpen(!open)}>{open ? "hide repos" : `per repo (${d.repos.length})`}</button>
        {open && <table className="table"><thead><tr><th>Repo</th><th>Branch</th><th>Indexed / head</th><th className="r">Coverage</th><th>Graph</th><th>State</th></tr></thead>
          <tbody>{d.repos.map((r) => <tr key={r.project + r.repo}><td><div className="t1" dir="auto">{r.project}</div><div className="t2 mono">{r.repo}</div></td>
            <td className="mono xs">{r.branch}</td>
            <td className="mono xs">{r.indexed_sha}{r.behind ? ` → ${r.head_sha} (${r.behind_min} min)` : ""}</td>
            <td className="r xs">{r.coverage ? `${fmtNum(r.coverage.indexed ?? 0)}/${fmtNum(r.coverage.indexable ?? 0)}` : "—"}</td>
            <td className="xs">{r.graph.exists ? (r.graph.fresh ? "fresh" : "older commit") : "none"}</td>
            <td><Badge tone={TONE[r.status as "red" | "amber" | "green"] || "neutral"}>{r.status}</Badge>{r.failures_6h.length > 0 && <div className="xs danger">{r.failures_6h.join(", ")}</div>}</td></tr>)}</tbody></table>}
      </div>)}</Section></Card>
  );
}

const repos = (s?: Status): Repo[] => (!s ? [] : Array.isArray(s.repos) ? s.repos : s.repos?.details || []);

export default function IndexingPage() {
  const { t } = useV2();
  const pr = useApi<Record<string, Proj>>("/api/projects", 120_000);
  const [st, setSt] = useState<Record<string, Status | { error: string }>>({});
  const [tick, setTick] = useState(0);
  const [re, setRe] = useState<Proj | null>(null);
  const [ev, setEv] = useState<Proj | null>(null);
  const events = useApi<{ events: Ev[] }>(ev ? `/api/index/${encodeURIComponent(ev.id)}/events?limit=200` : null, ev ? 5_000 : 0);
  const list = pr.data ? Object.entries(pr.data).map(([id, p]) => ({ ...p, id })).sort((a, b) => (a.name || "").localeCompare(b.name || "")) : null;
  useEffect(() => {
    if (!list) return;
    let dead = false;
    Promise.all(list.map(async (p) => {
      try { return [p.id, await api<Status>(`/api/index/${encodeURIComponent(p.id)}/status`)] as const; }
      catch (e) { return [p.id, { error: e instanceof Error ? e.message : "failed" }] as const; }
    })).then((rows) => { if (!dead) setSt(Object.fromEntries(rows)); });
    const iv = setInterval(() => { if (!document.hidden) setTick((x) => x + 1); }, 30_000);
    return () => { dead = true; clearInterval(iv); };
  }, [pr.data, tick]); // eslint-disable-line react-hooks/exhaustive-deps
  return (
    <div>
      <PageHead title={t("indexing.title")} meta={<span>code index per project (repos → files → context files) · status refreshes every 30 s</span>}
        actions={<button type="button" className="btn" onClick={() => { pr.reload(); setTick((x) => x + 1); }}>↻ {t("act.refresh")}</button>} />
      <SubNav section="infra" />
      <StaleBanner error={pr.error} hasData={Boolean(pr.data)} onRetry={pr.reload} />
      <BrainCard />
      <Card tight><Section<Proj[]> value={list} loading={pr.loading} error={pr.error} onRetry={pr.reload} empty={(x) => x.length === 0}>{(ps) => (
        <table className="table"><thead><tr><th>Project</th><th>Status</th><th>Repos</th><th className="r">Files</th><th className="r">Last indexed</th><th /></tr></thead>
          <tbody>{ps.map((p) => {
            const s = st[p.id];
            const err = s && "error" in s && !("status" in s) ? (s as { error: string }).error : null;
            const ok = s && "status" in s ? (s as Status) : undefined;
            const rs = repos(ok);
            return (
              <tr key={p.id}>
                <td><div className="t1" dir="auto">{p.name || p.id}</div><div className="t2 mono">{p.id}</div></td>
                <td>{err ? <Badge tone="danger">error</Badge> : ok ? <StateBadge s={ok.status} /> : <span className="faint">…</span>}
                  {ok?.last_error && <div className="t2 danger truncate" style={{ maxWidth: 260 }}>{ok.last_error}</div>}</td>
                <td style={{ minWidth: 160 }}>{rs.length === 0 ? <span className="faint">—</span> : rs.map((x) => (
                  <div key={x.repo_name} className="stack" style={{ gap: 2, marginBottom: 4 }}><span className="xs mono">{x.repo_name}</span>
                    {x.status === "indexing" ? <Progress done={x.progress} total={100} tone="b" /> : <span className="xs faint">{x.status} · {fmtNum(x.files_indexed)} files</span>}</div>))}</td>
                <td className="r">{fmtNum(ok?.total_files ?? ok?.files ?? null)}</td>
                <td className="r">{fmtAge(secondsSince(ok?.last_indexed_at || ok?.last_indexed))}</td>
                <td className="r"><div className="row" style={{ justifyContent: "flex-end" }}>
                  <button type="button" className="btn sm" onClick={() => setEv(p)}>{t("spec.timeline")}</button>
                  <button type="button" className="btn sm" onClick={() => setRe(p)}>{t("act.reindex")}</button></div></td>
              </tr>);
          })}</tbody></table>)}</Section></Card>
      <ActionDrawer open={Boolean(re)} onClose={() => { setRe(null); setTick((x) => x + 1); }} title={<>{t("act.reindex")} · {re?.name}</>}
        describe="Re-indexes every repo of this project in the background (delta by default); admins are notified when done."
        request={() => (re ? { method: "POST", path: `/api/index/${encodeURIComponent(re.id)}` } : "no project")} />
      <Drawer open={Boolean(ev)} onClose={() => setEv(null)} title={<>{t("spec.timeline")} · {ev?.name}</>}>
        <Section<Ev[]> value={events.data?.events} loading={events.loading} error={events.error} onRetry={events.reload} empty={(x) => x.length === 0}>{(xs) => (
          <ul className="feed">{[...xs].reverse().map((e) => <li key={e.id}><span className="ts">{e.ts.slice(11, 19)}</span>
            <span className={`mk ${e.level === "error" ? "danger" : e.level === "warn" ? "warn" : "ok"}`} />
            <span><span className="mono xs">{e.phase}{e.repo_name ? " · " + e.repo_name : ""}</span><div className="sm">{e.error || e.message}</div></span></li>)}</ul>)}</Section>
        {!events.data && !events.error && <StateBlock state="loading" title={t("state.loading")} />}
      </Drawer>
    </div>
  );
}
