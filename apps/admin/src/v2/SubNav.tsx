"use client";
import { usePathname } from "next/navigation";
import { OpsLink } from "./links";
import { useV2 } from "./context";
import type { Key } from "./i18n";

/** Section sub-navigation (real routes, so each view has its own URL). */
export const SECTIONS: Record<string, { href: string; key: Key }[]> = {
  costs: [{ href: "/costs", key: "sub.overview" }, { href: "/costs/ledger", key: "sub.ledger" }, { href: "/costs/pricing", key: "sub.pricing" }],
  models: [{ href: "/models", key: "sub.routing" }, { href: "/models/providers", key: "sub.providers" }],
  infra: [{ href: "/infra", key: "sub.fleet" }, { href: "/infra/logs", key: "sub.logs" }, { href: "/infra/indexing", key: "sub.indexing" }],
  admin: [{ href: "/admin", key: "sub.db" }, { href: "/admin/audit", key: "sub.audit" }, { href: "/admin/engine", key: "sub.engine" }],
};

export function SubNav({ section }: { section: keyof typeof SECTIONS }) {
  const { t } = useV2();
  const path = usePathname() || "/";
  return (
    <nav className="tabs" aria-label="section">
      {SECTIONS[section].map((i) => (
        <OpsLink key={i.href} href={i.href} className={path === i.href ? "on" : ""}>{t(i.key)}</OpsLink>
      ))}
    </nav>
  );
}

/** Standard page header: title, meta line, actions. */
export function PageHead({ title, meta, actions }: { title: React.ReactNode; meta?: React.ReactNode; actions?: React.ReactNode }) {
  return (
    <div className="page-head">
      <div><h1>{title}</h1>{meta && <div className="meta">{meta}</div>}</div>
      {actions && <div className="actions">{actions}</div>}
    </div>
  );
}
