"use client";
import { OpsLink } from "@/v2/links";
import { Badge, fmtAge, toneFor } from "@/ui";
import { useV2 } from "./context";

export type AttnItem = {
  key: string; kind: string; severity: "danger" | "warn" | "purple" | "info"; title: string; detail?: string;
  age_s?: number; href: string; tenant_id?: string | null; tenant_name?: string | null; count?: number; ref?: string;
};

const KIND_LABEL: Record<string, string> = {
  stuck_spec: "stuck spec", failed_spec: "failed spec", approval_wait: "waiting approval", dead_job: "dead job",
  lease_expired: "lease expired", no_reply: "no reply", inbox: "inbox", incident: "incident", stripe: "billing",
};

export function AttentionRow({ it }: { it: AttnItem }) {
  const { t } = useV2();
  const sev = it.severity === "purple" ? "info" : it.severity;
  return (
    <div className={`attn ${sev}`}>
      <div className="what">
        <div className="t row" style={{ gap: 8 }}>
          <Badge tone={it.severity === "purple" ? "purple" : it.severity} nodot>{KIND_LABEL[it.kind] || it.kind}</Badge>
          <span className="truncate" dir="auto">{it.title}</span>
        </div>
        <div className="d row wrap" style={{ gap: 8 }}>
          {it.tenant_name && it.tenant_id && <OpsLink className="link" href={`/tenants/${it.tenant_id}`}>{it.tenant_name}</OpsLink>}
          {it.detail && <span className="truncate" dir="auto">{it.detail}</span>}
        </div>
      </div>
      <span className="age">{fmtAge(it.age_s)}</span>
      <OpsLink className="btn sm" href={it.href}>{t("act.open")}</OpsLink>
    </div>
  );
}

export function StateBadge({ s }: { s: string | null | undefined }) {
  return <Badge tone={toneFor(s)}>{s || "—"}</Badge>;
}
