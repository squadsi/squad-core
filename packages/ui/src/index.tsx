"use client";
/** @squadcode/ui — Ops v2 primitives (DESIGN-SYSTEM.md). Plain class names from
 * ops.css; no app imports, so the customer portal can adopt them unchanged. */
import { useEffect, useState, type ReactNode } from "react";
import { fmtAge, isStale, type Tone } from "./format";

export * from "./format";

export function Badge({ tone = "neutral", children, nodot, live, title }: {
  tone?: Tone; children: ReactNode; nodot?: boolean; live?: boolean; title?: string;
}) {
  return (
    <span title={title} className={`badge ${tone === "neutral" ? "" : tone}${nodot ? " nodot" : ""}${live ? " live" : ""}`}>
      {children}
    </span>
  );
}

export function Tag({ children }: { children: ReactNode }) {
  return <span className="tag">{children}</span>;
}

export function Card({ title, sub, right, children, tight, foot, className = "" }: {
  title?: ReactNode; sub?: ReactNode; right?: ReactNode; children: ReactNode; tight?: boolean;
  foot?: ReactNode; className?: string;
}) {
  return (
    <section className={`card ${className}`}>
      {(title || right) && (
        <div className="card-head">
          <h3>{title}</h3>
          {sub && <span className="sub">{sub}</span>}
          {right && <div className="right">{right}</div>}
        </div>
      )}
      <div className={`card-body${tight ? " tight" : ""}`}>{children}</div>
      {foot && <div className="card-foot">{foot}</div>}
    </section>
  );
}

/** A KPI tile. `value === null` renders "—" (unknown), never 0. */
export function Kpi({ label, value, foot, alert, small }: {
  label: ReactNode; value: ReactNode | null; foot?: ReactNode; alert?: boolean; small?: ReactNode;
}) {
  return (
    <div className={`kpi${alert ? " alert" : ""}`}>
      <div className="label">{label}</div>
      <div className="value"><bdi>{value === null || value === undefined ? "—" : value}</bdi>{small && <small> {small}</small>}</div>
      {foot && <div className="foot">{foot}</div>}
    </div>
  );
}

export type BlockState = "loading" | "error" | "empty" | "clear";

/** Empty ≠ healthy ≠ error (DESIGN-SYSTEM.md): grey "no data" with the reason,
 * green "all clear", red error with retry. */
export function StateBlock({ state, title, why, onRetry, retryLabel = "Retry" }: {
  state: BlockState; title: ReactNode; why?: ReactNode; onRetry?: () => void; retryLabel?: string;
}) {
  const icon = state === "error" ? "⚠" : state === "clear" ? "✓" : state === "loading" ? "…" : "○";
  return (
    <div className={`state ${state}`} role={state === "error" ? "alert" : undefined}>
      <span aria-hidden>{icon}</span>
      <div className="grow">
        <div className="b">{title}</div>
        {why && <div className="why">{why}</div>}
      </div>
      {onRetry && state === "error" && (
        <button type="button" className="btn sm" onClick={onRetry}>{retryLabel}</button>
      )}
    </div>
  );
}

export function Callout({ tone = "info", title, children }: { tone?: "ok" | "warn" | "danger" | "info"; title?: ReactNode; children?: ReactNode }) {
  return (
    <div className={`callout ${tone}`}>
      {title && <div className="t">{title}</div>}
      {children}
    </div>
  );
}

export function Tabs<K extends string>({ items, value, onChange }: {
  items: { key: K; label: ReactNode; count?: number | null }[]; value: K; onChange: (k: K) => void;
}) {
  return (
    <nav className="tabs" role="tablist">
      {items.map((i) => (
        <a key={i.key} role="tab" href={`#${i.key}`} aria-selected={i.key === value}
           className={i.key === value ? "on" : ""}
           onClick={(e) => { e.preventDefault(); onChange(i.key); }}>
          {i.label}
          {typeof i.count === "number" && <span className="count">{i.count}</span>}
        </a>
      ))}
    </nav>
  );
}

export function Seg<K extends string>({ options, value, onChange, label }: {
  options: { key: K; label: ReactNode }[]; value: K; onChange: (k: K) => void; label?: string;
}) {
  return (
    <div className="seg" role="group" aria-label={label}>
      {options.map((o) => (
        <a key={o.key} href={`#${o.key}`} className={o.key === value ? "on" : ""}
           onClick={(e) => { e.preventDefault(); onChange(o.key); }}>{o.label}</a>
      ))}
    </div>
  );
}

export function Chips<K extends string>({ options, value, onChange }: {
  options: { key: K; label: ReactNode; count?: number }[]; value: K; onChange: (k: K) => void;
}) {
  return (
    <div className="chips">
      {options.map((o) => (
        <button type="button" key={o.key} className={`chip${o.key === value ? " on" : ""}`} onClick={() => onChange(o.key)}>
          {o.label}{typeof o.count === "number" && <b>{o.count}</b>}
        </button>
      ))}
    </div>
  );
}

/** "updated 4s ago"; turns amber (stale) after 2× the refresh interval. */
export function Freshness({ at, intervalMs, label = "updated" }: { at: number | null; intervalMs: number; label?: string }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const iv = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(iv);
  }, []);
  if (!at) return <span className="fresh">—</span>;
  const age = now - at;
  return <span className={`fresh${isStale(age, intervalMs) ? " stale" : ""}`}>{label} {fmtAge(age / 1000)}</span>;
}

export function Drawer({ open, title, onClose, children, footer }: {
  open: boolean; title: ReactNode; onClose: () => void; children: ReactNode; footer?: ReactNode;
}) {
  useEffect(() => {
    if (!open) return;
    const h = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", h);
    return () => window.removeEventListener("keydown", h);
  }, [open, onClose]);
  if (!open) return null;
  return (
    <>
      <div className="scrim" onClick={onClose} />
      <aside className="drawer" role="dialog" aria-modal="true">
        <div className="dh">{title}<button type="button" className="btn ghost sm" style={{ marginInlineStart: "auto" }} onClick={onClose}>✕</button></div>
        <div className="db">{children}</div>
        {footer && <div className="df">{footer}</div>}
      </aside>
    </>
  );
}

export function Health({ tiles }: { tiles: { key: string; label: ReactNode; value: ReactNode; status: string }[] }) {
  return (
    <div className="health">
      {tiles.map((t) => (
        <div className="h" key={t.key}>
          <div className="k">{t.label}</div>
          <div className="v"><span className={`dot ${t.status === "ok" ? "" : t.status}`} /><bdi>{t.value}</bdi></div>
        </div>
      ))}
    </div>
  );
}

/** Bar sparkline (inline SVG, token colours). */
export function Spark({ values, width = 320, height = 56, color = "var(--brand)" }: {
  values: number[]; width?: number; height?: number; color?: string;
}) {
  if (!values.length) return null;
  const max = Math.max(...values, 0.0001);
  const w = width / values.length;
  return (
    <svg className="spark" width="100%" viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none" role="img" aria-label="trend">
      {values.map((v, i) => {
        const h = Math.max(1, (v / max) * (height - 4));
        return <rect key={i} x={i * w + 1} y={height - h} width={Math.max(1, w - 2)} height={h} rx={2} fill={color} opacity={0.85} />;
      })}
    </svg>
  );
}

/** Horizontal bars: label · track · value. */
export function BarList({ rows, max }: { rows: { key: string; label: ReactNode; value: number; display: ReactNode; color?: string }[]; max?: number }) {
  const m = max ?? Math.max(...rows.map((r) => r.value), 0.0001);
  return (
    <div>
      {rows.map((r) => (
        <div className="hbar" key={r.key}>
          <span className="truncate">{r.label}</span>
          <span className="track"><i style={{ width: `${Math.max(1, (r.value / m) * 100)}%`, background: r.color }} /></span>
          <span className="num" style={{ textAlign: "end" }}>{r.display}</span>
        </div>
      ))}
    </div>
  );
}

export function Progress({ done, total, tone = "" }: { done: number; total: number; tone?: string }) {
  const pct = total > 0 ? Math.min(100, (done / total) * 100) : 0;
  return <div className="progress" title={`${done}/${total}`}><i className={tone} style={{ width: `${pct}%` }} /></div>;
}
