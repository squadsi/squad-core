"use client";
// Shared types + small views of the squad-core Projects pages.
import { Badge, Tag } from "@/ui";
import { useV2 } from "@/v2/context";

export type Repo = { name: string; url: string; branch: string | null; status: string | null; files: number | null; indexed_at: string | null };
export type ApiContract = { contract_id: string; type: string; method: string; path: string; status: string; updated_at: string | null };
export type Contract = { default_branch: string; requires_approval: string[]; api_contracts: number; contracts: ApiContract[] };
export type Req = { id: string; ref_code: string | null; title: string; state: string; created_at: string | null; prs?: string[] };
export type Project = { id: string; name: string; repos: Repo[]; contract: Contract; allowed_tools: string[]; all_tools: boolean;
  requests: number; recent_requests: Req[]; spend_30d_usd: number; spend_30d_calls: number; created_at: string | null };

export function RepoChip({ r }: { r: Repo }) {
  const { t } = useV2();
  return <span className="row" style={{ gap: 6 }}><span className="mono sm" dir="ltr">{r.name}</span>
    <Badge tone={r.status === "ready" ? "ok" : r.status ? "warn" : "neutral"} nodot>{r.status || t("project.not_indexed")}</Badge></span>;
}

export function Tools({ p, max = 4 }: { p: Project; max?: number }) {
  const { t } = useV2();
  if (p.all_tools) return <Badge tone="neutral" nodot>{t("project.all_tools")}</Badge>;
  const rest = p.allowed_tools.length - max;
  return <span className="row wrap" style={{ gap: 4 }}>{p.allowed_tools.slice(0, max).map((x) => <Tag key={x}>{x}</Tag>)}
    {rest > 0 && <span className="faint xs">+{rest}</span>}</span>;
}

