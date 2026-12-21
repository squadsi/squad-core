"use client";
import { useEffect, useState, type ReactNode } from "react";
import { Drawer, StateBlock } from "@/ui";
import { api } from "@/lib/api";
import { useV2 } from "./context";

export type OpsRequest = { method: "POST" | "PUT" | "PATCH" | "DELETE"; path: string; body?: unknown };

/** Every Ops mutation goes through here: the backend audit dependency
 * (services/agent/api/ops_audit.py) requires X-Ops-Reason from this surface and
 * writes audit_log before acting. The reason is URL-encoded (header-safe, any language). */
export async function opsAction<T = unknown>(req: OpsRequest, reason: string): Promise<T> {
  return api<T>(req.path, {
    method: req.method,
    body: req.body === undefined ? undefined : JSON.stringify(req.body),
    headers: { "X-Ops-Surface": "ops", "X-Ops-Reason": encodeURIComponent(reason.trim()) },
  });
}

/** Confirm drawer for an audited action: optional form fields, a required reason,
 * explicit error state, and (optionally) the result shown before closing. */
export function ActionDrawer<T = unknown>({ open, onClose, title, describe, fields, request, onDone, danger, confirmLabel, result }: {
  open: boolean; onClose: () => void; title: ReactNode; describe?: ReactNode; fields?: ReactNode;
  /** Built at confirm time from the page's current form state; return a string to show a validation error. */
  request: () => OpsRequest | string; onDone?: (res: T) => void; danger?: boolean; confirmLabel?: ReactNode;
  /** Render the response in the drawer instead of closing (e.g. heal diagnosis, provider test). */
  result?: (res: T) => ReactNode;
}) {
  const { t } = useV2();
  const [reason, setReason] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [res, setRes] = useState<T | null>(null);
  useEffect(() => { if (open) { setReason(""); setErr(null); setRes(null); setBusy(false); } }, [open]);
  const go = async () => {
    const req = request();
    if (typeof req === "string") { setErr(req); return; }
    setBusy(true); setErr(null);
    try {
      const out = await opsAction<T>(req, reason);
      onDone?.(out);
      if (result) setRes(out); else onClose();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "failed");
    } finally { setBusy(false); }
  };
  const done = res !== null;
  return (
    <Drawer open={open} onClose={onClose} title={title}
      footer={done
        ? <button type="button" className="btn primary" onClick={onClose}>{t("act.close")}</button>
        : <>
            <button type="button" className="btn" onClick={onClose}>{t("act.cancel")}</button>
            <button type="button" className={`btn ${danger ? "danger" : "primary"}`} data-act="confirm"
                    disabled={busy || reason.trim().length < 4} onClick={go}>{busy ? "…" : (confirmLabel || t("act.confirm"))}</button>
          </>}>
      <div className="stack gap-3">
        {describe && <div className="sm muted">{describe}</div>}
        {!done && fields}
        {!done && <>
          <label className="sm muted" htmlFor="ops-reason">{t("act.reason")}</label>
          <textarea id="ops-reason" className="input" value={reason} onChange={(e) => setReason(e.target.value)} dir="auto" />
          <div className="xs faint">{t("act.audit_note")}</div>
        </>}
        {err && <StateBlock state="error" title={t("state.error")} why={err} />}
        {done && result && <div className="callout ok"><div className="t">{t("act.done")}</div>{result(res as T)}</div>}
      </div>
    </Drawer>
  );
}

/** Labelled form field for drawers. */
export function Field({ label, children, hint }: { label: ReactNode; children: ReactNode; hint?: ReactNode }) {
  return (
    <label className="stack" style={{ gap: 4 }}>
      <span className="sm muted">{label}</span>
      {children}
      {hint && <span className="xs faint">{hint}</span>}
    </label>
  );
}
