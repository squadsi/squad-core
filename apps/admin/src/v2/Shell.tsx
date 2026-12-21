"use client";
import { usePathname, useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { Seg, StateBlock, Badge, toneFor } from "@/ui";
import { BASE_PATH } from "@/lib/api";
import { useApi, useV2, type Range } from "./context";
import type { Key } from "./i18n";
import { OpsLink, goTo } from "./links";
import { BrandMark } from "./BrandMark";

type NavItem = { href: string; key: Key; count?: "attention" | "noreply" | "dead" };
/** The ONE Ops navigation. Every entry is a native Ops page (no v1, no "soon"). */
/** squad-core: single install — no tenants, billing or chat-platform triage
 *  (those pages belong to the hosted product and are not shipped; their old
 *  URLs redirect to Today, see lib/legacy-routes.ts CLOUD_ONLY). */
export const NAV: { group: Key; items: NavItem[] }[] = [
  { group: "nav.start", items: [
    { href: "/setup", key: "nav.setup" },
    { href: "/outbox", key: "nav.outbox" },
  ] },
  { group: "nav.operate", items: [
    { href: "/", key: "nav.today" },
    { href: "/attention", key: "nav.attention", count: "attention" },
    { href: "/jobs", key: "nav.jobs", count: "dead" },
    { href: "/incidents", key: "nav.incidents" },
  ] },
  { group: "nav.work", items: [
    { href: "/projects", key: "nav.projects" },
    { href: "/specs", key: "nav.specs" },
    { href: "/costs", key: "nav.costs" },
  ] },
  { group: "nav.quality", items: [
    { href: "/approvals", key: "nav.approvals" },
    { href: "/quality", key: "nav.quality_jev" },
    { href: "/models", key: "nav.models" },
  ] },
  { group: "nav.platform", items: [
    { href: "/flags", key: "nav.flags" },
    { href: "/deploys", key: "nav.deploys" },
    { href: "/infra", key: "nav.infra" },
    { href: "/admin", key: "nav.admin" },
  ] },
];

type AttnLite = { total: number; counts: Record<string, number>; items: { kind: string; severity: string }[] };
type TodayLite = { health?: { status: string }[] | { error: string } };

function worst(tiles: { status: string }[] | undefined): "ok" | "warn" | "danger" | "unknown" {
  if (!tiles || !Array.isArray(tiles)) return "unknown";
  if (tiles.some((t) => t.status === "danger")) return "danger";
  if (tiles.some((t) => t.status === "warn")) return "warn";
  return "ok";
}

export function Shell({ children }: { children: ReactNode }) {
  const { t, lang, range, setRange } = useV2();
  const path = usePathname() || "/";
  const [open, setOpen] = useState(false);
  const [nav, setNav] = useState(false); // mobile/tablet navigation drawer
  const attn = useApi<AttnLite>("/api/admin/v2/attention", 30_000);
  const today = useApi<TodayLite>("/api/admin/v2/today", 60_000);
  const st = attn.error && today.error ? "unknown" : worst(Array.isArray(today.data?.health) ? today.data?.health as { status: string }[] : undefined);

  useEffect(() => {
    const h = (e: KeyboardEvent) => {
      const typing = (e.target as HTMLElement)?.closest?.("input,textarea,select");
      if ((e.key === "k" && (e.metaKey || e.ctrlKey)) || (e.key === "/" && !typing)) {
        e.preventDefault();
        setOpen(true);
      }
      if (e.key === "Escape") setNav(false);
    };
    window.addEventListener("keydown", h);
    return () => window.removeEventListener("keydown", h);
  }, []);
  // Close the drawer on navigation; lock page scroll while drawer/palette is open.
  useEffect(() => { setNav(false); }, [path]);
  useEffect(() => {
    const lock = nav || open;
    document.documentElement.classList.toggle("ov2-lock", lock);
    return () => document.documentElement.classList.remove("ov2-lock");
  }, [nav, open]);

  const count = (k?: NavItem["count"]) => {
    if (!k || !attn.data) return null;
    const items = attn.data.items || [];
    if (k === "attention") return { n: attn.data.total, tone: (attn.data.counts?.danger ? "danger" : "warn") };
    if (k === "noreply") return { n: items.filter((i) => i.kind === "no_reply").length, tone: "danger" };
    return { n: items.filter((i) => i.kind === "dead_job").length, tone: "danger" };
  };

  const setLang = (l: string) => {
    document.cookie = `ops_lang=${l}; path=${BASE_PATH || "/"}; max-age=31536000; SameSite=Lax`;
    window.location.reload();
  };

  const rangeSeg = <Seg<Range> label="time range" value={range} onChange={setRange}
    options={(["24h", "7d", "30d", "mtd"] as Range[]).map((r) => ({ key: r, label: t(`range.${r}` as Key) }))} />;
  const langSeg = <Seg label="language" value={lang} onChange={setLang}
    options={[{ key: "en", label: "EN" }, { key: "ar", label: "عربي" }]} />;

  return (
    <div className={`app${nav ? " nav-open" : ""}`}>
      {nav && <div className="side-scrim" onClick={() => setNav(false)} aria-hidden />}
      <aside id="ov2-nav" className="side" aria-label="Ops navigation">
        <div className="brand">
          <div className="logo"><BrandMark /></div>
          <div className="name">squad-core</div>
          <button type="button" className="icon-btn only-narrow" onClick={() => setNav(false)} aria-label={t("top.close")}>✕</button>
        </div>
        {NAV.map((g) => (
          <div className="nav-group" key={g.group}>
            <div className="nav-label">{t(g.group)}</div>
            {g.items.map((it) => {
              const active = it.href === "/" ? path === "/" : path === it.href || path.startsWith(it.href + "/");
              const c = count(it.count);
              return (
                <OpsLink key={it.key} href={it.href} className={`nav-item${active ? " active" : ""}`}>
                  <span className="lbl">{t(it.key)}</span>
                  {c && c.n > 0 && <span className={`count ${c.tone}`}>{c.n}</span>}
                </OpsLink>
              );
            })}
          </div>
        ))}
        <div className="nav-group only-narrow side-prefs">
          <div className="nav-label">{t("top.prefs")}</div>
          <div className="stack">{rangeSeg}{langSeg}</div>
        </div>
      </aside>
      <div className="main">
        <header className="top">
          <button type="button" className="icon-btn only-narrow" onClick={() => setNav(true)}
                  aria-label={t("top.menu")} aria-expanded={nav} aria-controls="ov2-nav">☰</button>
          <OpsLink href="/" className="top-brand only-narrow"><span className="logo"><BrandMark /></span></OpsLink>
          <button type="button" className="search" onClick={() => setOpen(true)} aria-label={t("top.search")}>
            <span aria-hidden>⌕</span>
            <span className="grow truncate hide-phone" style={{ textAlign: "start" }}>{t("top.search")}</span>
            <span className="kbd hide-phone">⌘K</span>
          </button>
          <div className="spacer" />
          <span className="hide-narrow">{rangeSeg}</span>
          <span className="hide-narrow">{langSeg}</span>
          <OpsLink href="/" title={t(`top.status_${st}` as Key)} className="top-status">
            <Badge tone={st === "ok" ? "ok" : st === "unknown" ? "neutral" : st}><span className="hide-phone">{t(`top.status_${st}` as Key)}</span></Badge>
          </OpsLink>
          <span className="avatar sm hide-phone" title="super_admin">N</span>
        </header>
        <main className="content">{children}</main>
      </div>
      {open && <Palette onClose={() => setOpen(false)} />}
    </div>
  );
}

type SearchResp = { q: string; groups: { group: string; items: { type: string; id: string; label: string; sub?: string; badge?: string | null; href: string }[]; error?: string }[] };

const JUMPS: { label: Key; href: string }[] = NAV.flatMap((g) => g.items.map((i) => ({ label: i.key, href: i.href })));

export function Palette({ onClose }: { onClose: () => void }) {
  const { t } = useV2();
  const router = useRouter();
  const [q, setQ] = useState("");
  const [dq, setDq] = useState("");
  const [sel, setSel] = useState(0);
  const inp = useRef<HTMLInputElement>(null);
  useEffect(() => { inp.current?.focus(); }, []);
  useEffect(() => { const h = setTimeout(() => setDq(q.trim()), 200); return () => clearTimeout(h); }, [q]);
  const res = useApi<SearchResp>(dq.length >= 2 ? `/api/admin/v2/search?q=${encodeURIComponent(dq)}` : null);
  const flat = dq.length >= 2
    ? (res.data?.groups || []).flatMap((g) => g.items)
    : JUMPS.map((j) => ({ type: "go", id: j.href, label: t(j.label), href: j.href, sub: "", badge: null }));
  const go = useCallback((href: string) => { onClose(); goTo(href, router.push); }, [onClose, router]);
  const onKey = (e: React.KeyboardEvent) => {
    if (e.key === "Escape") onClose();
    else if (e.key === "ArrowDown") { e.preventDefault(); setSel((s) => Math.min(s + 1, flat.length - 1)); }
    else if (e.key === "ArrowUp") { e.preventDefault(); setSel((s) => Math.max(s - 1, 0)); }
    else if (e.key === "Enter" && flat[sel]) go(flat[sel].href);
  };
  let idx = -1;
  const row = (it: (typeof flat)[number]) => {
    idx += 1;
    const i = idx;
    return (
      <div key={it.type + it.id} className={`it${i === sel ? " on" : ""}`} onMouseEnter={() => setSel(i)} onClick={() => go(it.href)}>
        <span className="tag">{it.type}</span>
        <span className="grow truncate" dir="auto">{it.label}</span>
        {it.sub && <span className="faint sm truncate" dir="auto">{it.sub}</span>}
        {it.badge && <Badge tone={toneFor(it.badge)}>{it.badge}</Badge>}
      </div>
    );
  };
  return (
    <div className="scrim" onClick={onClose}>
      <div className="palette" role="dialog" aria-modal="true" aria-label="search" onClick={(e) => e.stopPropagation()}>
        <div className="pal-head">
          <input ref={inp} value={q} onChange={(e) => { setQ(e.target.value); setSel(0); }} onKeyDown={onKey}
                 placeholder={t("top.search")} dir="auto" enterKeyHint="search" />
          <button type="button" className="icon-btn only-phone" onClick={onClose} aria-label={t("top.close")}>✕</button>
        </div>
        {dq.length < 2 && <div className="grp"><div className="gl">Go to</div>{flat.map(row)}</div>}
        {dq.length >= 2 && res.loading && <StateBlock state="loading" title={t("state.loading")} />}
        {dq.length >= 2 && res.error && <StateBlock state="error" title={t("state.error")} why={res.error} />}
        {dq.length >= 2 && res.data && res.data.groups.length === 0 && <StateBlock state="empty" title={`No match for "${dq}"`} />}
        {dq.length >= 2 && res.data?.groups.map((g) => (
          <div className="grp" key={g.group}>
            <div className="gl">{g.group}</div>
            {g.error ? <StateBlock state="error" title={t("state.error")} why={g.error} /> : g.items.map(row)}
          </div>
        ))}
      </div>
    </div>
  );
}
