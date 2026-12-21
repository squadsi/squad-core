"use client";
import { useState } from "react";
import { Badge, Card, Chips, fmtAge, secondsSince } from "@/ui";
import { useApi, useV2 } from "@/v2/context";
import { Section, StaleBanner } from "@/v2/Section";
import { PageHead, SubNav } from "@/v2/SubNav";

type A = { id: string | number; timestamp: string; action: string; actor: string; project: string; status: string; target: string };
type Lim = "50" | "200" | "500";

export default function AuditPage() {
  const { t } = useV2();
  const [lim, setLim] = useState<Lim>("50");
  const [q, setQ] = useState("");
  const r = useApi<A[]>(`/api/audit?limit=${lim}`, 60_000);
  const rows = r.data?.filter((a) => !q || `${a.action} ${a.actor} ${a.target}`.toLowerCase().includes(q.toLowerCase())) ?? null;
  return (
    <div>
      <PageHead title={t("audit.title")} meta={<span>every operator action (Ops actions are prefixed <span className="mono">ops.</span> and carry the reason)</span>}
        actions={<button type="button" className="btn" onClick={r.reload}>↻ {t("act.refresh")}</button>} />
      <SubNav section="admin" />
      <div className="toolbar"><input className="input" placeholder={t("act.search")} value={q} onChange={(e) => setQ(e.target.value)} />
        <Chips<Lim> value={lim} onChange={setLim} options={(["50", "200", "500"] as Lim[]).map((l) => ({ key: l, label: l }))} /></div>
      <StaleBanner error={r.error} hasData={Boolean(r.data)} onRetry={r.reload} />
      <Card tight><Section<A[]> value={rows} loading={r.loading} error={r.error} onRetry={r.reload} empty={(x) => x.length === 0}>{(xs) => (
        <table className="table"><thead><tr><th>When</th><th>Actor</th><th>Action</th><th>Target</th><th>Status</th></tr></thead>
          <tbody>{xs.map((a) => <tr key={String(a.id)}><td className="t2">{fmtAge(secondsSince(a.timestamp))}</td><td className="t2">{a.actor}</td>
            <td className="mono">{a.action}</td><td className="mono t2 truncate" style={{ maxWidth: 360 }}>{a.target}</td>
            <td>{a.status ? <Badge tone={/fail|error/.test(a.status) ? "danger" : "neutral"} nodot>{a.status}</Badge> : "—"}</td></tr>)}</tbody></table>)}</Section></Card>
    </div>
  );
}
