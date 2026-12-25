"""initiatives/inventory_report.py — the two-audience inventory report (R4.5). Pure.

ONE data set (initiative_inventory_runs.report_json), two renderings:

  plain      for everyone (tech_support gets ONLY this): capability components
             (provider x app), health in plain words, conflicts as questions,
             counts. No file paths, no ids, no confidence numbers.
  technical  the appendix for technical roles: file:line, evidence, Jev
             relevance + confidence, health + its signals, conflicts with places.

Also: the diff between two versions (added / removed / changed items).
"""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Optional

HEALTH_WORDS = {
    "en": {"working": "working", "partial": "partly working", "dead": "looks unused",
           "uncertain": "not sure yet"},
    "ar": {"working": "شغّال", "partial": "شغّال جزئياً", "dead": "شكله مش مستعمل",
           "uncertain": "مش متأكدين لسا"},
}
PROVIDER_NAMES = {
    "stripe": "Stripe", "paypal": "PayPal", "tamara": "Tamara", "tabby": "Tabby",
    "paymob": "Paymob", "tap": "Tap", "paytabs": "PayTabs", "hyperpay": "HyperPay",
    "moyasar": "Moyasar", "checkout_com": "Checkout.com", "myfatoorah": "MyFatoorah",
    "geidea": "Geidea", "fawry": "Fawry", "credimax": "CrediMax", "revenuecat": "RevenueCat",
    "apple_pay": "Apple Pay", "google_pay": "Google Pay", "stc_pay": "STC Pay", "mada": "mada",
    "razorpay": "Razorpay", "adyen": "Adyen", "payfort": "PayFort", "urway": "URWAY",
    "": "General (no specific provider)",
}
RULE_TEXT = {
    "multiple_webhook_receivers": (
        "{n} different places receive {p} notifications (webhooks) — {apps}. Are they "
        "for different accounts or purposes, or could a payment be processed twice?",
        "في {n} أماكن مختلفة بتستقبل إشعارات {p} (webhooks) — {apps}. هل هي لحسابات أو أغراض "
        "مختلفة، ولا ممكن الدفعة تنعالج مرتين؟"),
    "duplicate_implementation": (
        "{p} is built separately in {n} backends — {apps}. Keep them separate, or use one?",
        "{p} مبني بشكل منفصل بـ{n} أنظمة خلفية — {apps}. بيضلّوا منفصلين ولا بيتوحّدوا؟"),
    "cloned_code": (
        "The same code ({f} files) is copied in {n} apps — {apps}. Changes must be made "
        "twice; should it be shared?",
        "نفس الكود ({f} ملف) منسوخ بـ{n} تطبيقات — {apps}. أي تعديل لازم ينعمل مرتين؛ "
        "بيصير مشترك؟"),
    "settings_two_backends": (
        "Payment settings are managed in {n} backends — {apps}. Which one is the source "
        "of truth?",
        "إعدادات الدفع بتنزبط من {n} أنظمة خلفية — {apps}. مين المرجع؟"),
    "multiple_versions": (
        "Several versions of the same step exist side by side in {apps}. Are the older "
        "ones still used?",
        "في أكتر من نسخة لنفس الخطوة جنب بعض بـ{apps}. النسخ القديمة لسا مستعملة؟"),
}


def _t(lang: str, en: str, ar: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def _health_rank(h: str) -> int:
    return {"working": 0, "partial": 1, "uncertain": 2, "dead": 3}.get(h or "", 4)


def components(items: list[dict], threshold: float) -> list[dict]:
    """Relevant file-level items -> provider x app components (plain summary)."""
    comp: dict = defaultdict(lambda: {"count": 0, "health": Counter(), "roles": Counter()})
    for it in items:
        if it.get("level") != "file" or not _is_relevant(it, threshold):
            continue
        provs = it.get("providers") or [""]
        for p in provs[:3]:
            c = comp[(p, it.get("repo_label") or it.get("repo"))]
            c["count"] += 1
            c["health"][it.get("health") or "uncertain"] += 1
            c["roles"][it.get("role") or "other"] += 1
    out = []
    for (p, app), c in comp.items():
        h = c["health"]
        if h.get("working", 0) and h.get("working", 0) >= h.get("dead", 0):
            overall = "working" if not h.get("partial") else "partial"
        elif h.get("dead", 0) and h.get("dead", 0) == sum(h.values()):
            overall = "dead"
        elif h.get("partial", 0) or (h.get("working", 0) and h.get("dead", 0)):
            overall = "partial"
        else:
            overall = "uncertain"
        out.append({"provider": p, "app": app, "count": c["count"], "health": overall,
                    "health_counts": dict(h), "roles": dict(c["roles"])})
    out.sort(key=lambda c: (c["provider"] == "", c["provider"], -c["count"], c["app"]))
    return out


def _is_relevant(it: dict, threshold: float) -> bool:
    r = it.get("relevance")
    return r is not None and float(r) >= threshold


def summarize(items: list[dict], conflicts: list[dict], threshold: float,
              repos: list[dict]) -> dict:
    rel = [i for i in items if i.get("level") == "file" and _is_relevant(i, threshold)]
    syms = [i for i in items if i.get("level") == "symbol" and _is_relevant(i, threshold)]
    judged = [i for i in items if i.get("relevance") is not None]
    return {
        "threshold": threshold,
        "candidates": len([i for i in items if i.get("level") == "file"]),
        "symbol_candidates": len([i for i in items if i.get("level") == "symbol"]),
        "judged": len(judged),
        "unjudged": len(items) - len(judged),
        "relevant_files": len(rel),
        "relevant_symbols": len(syms),
        "confirmed_by_squad": len([i for i in rel if float(i["relevance"]) >= 0.85]),
        "health": dict(Counter(i.get("health") or "uncertain" for i in rel)),
        "providers": sorted({p for i in rel for p in (i.get("providers") or [])}),
        "conflicts": len(conflicts),
        "repos_scanned": len(repos),
        "stale_repos": [r.get("repo_name") for r in repos if r.get("stale_index")],
        "components": components(items, threshold),
    }


def diff(prev_items: Optional[list[dict]], items: list[dict], threshold: float) -> dict:
    if prev_items is None:
        return {"first_run": True}

    def rel_map(its):
        return {i["key"]: i for i in its if _is_relevant(i, threshold)}
    a, b = rel_map(prev_items), rel_map(items)
    added = sorted(set(b) - set(a))
    removed = sorted(set(a) - set(b))
    changed = []
    for k in sorted(set(a) & set(b)):
        if (a[k].get("health") or "") != (b[k].get("health") or ""):
            changed.append({"key": k, "file": b[k].get("file"), "repo": b[k].get("repo"),
                            "from": a[k].get("health"), "to": b[k].get("health")})
    lab = {k: f"{b[k].get('repo')}/{b[k].get('file')}" for k in added}
    lab.update({k: f"{a[k].get('repo')}/{a[k].get('file')}" for k in removed})
    return {"first_run": False, "added": len(added), "removed": len(removed),
            "health_changed": len(changed),
            "added_items": [lab[k] for k in added[:50]],
            "removed_items": [lab[k] for k in removed[:50]],
            "changed_items": changed[:50]}


def _apps(c: dict, labels: dict) -> str:
    return ", ".join(labels.get(r, r) for r in c.get("repos") or [])


def render_plain(report: dict, lang: str = "en", *, max_components: int = 25) -> str:
    """Business summary — NO file paths, ids or numbers beyond counts."""
    s = report.get("summary") or {}
    labels = {r.get("repo_name"): r.get("label") or r.get("repo_name")
              for r in report.get("repos") or []}
    hw = HEALTH_WORDS["ar" if lang.startswith("ar") else "en"]
    cap = report.get("capability_label") or report.get("capability") or ""
    lines = [_t(lang, f"📦 What already exists for {cap} (inventory v{report.get('version')})",
                f"📦 الموجود حالياً لـ{cap} (الجرد النسخة {report.get('version')})")]
    lines.append(_t(lang, f"I looked through {s.get('repos_scanned', 0)} apps and found "
                          f"{s.get('relevant_files', 0)} relevant parts.",
                    f"دوّرت بـ{s.get('repos_scanned', 0)} تطبيقات ولقيت "
                    f"{s.get('relevant_files', 0)} جزء إله علاقة."))
    by_p: dict = defaultdict(list)
    for c in s.get("components") or []:
        by_p[c["provider"]].append(c)
    if by_p:
        lines.append("")
        lines.append(_t(lang, "What I found:", "شو لقيت:"))
    n = 0
    for p, comps in by_p.items():
        if n >= max_components:
            break
        n += 1
        best = sorted(comps, key=lambda c: _health_rank(c["health"]))[0]["health"]
        apps = ", ".join(labels.get(c["app"], c["app"]) for c in comps[:6])
        lines.append(f"• {PROVIDER_NAMES.get(p, p.title())} — {hw.get(best, best)} — "
                     + _t(lang, f"in {apps}", f"بـ{apps}"))
    cf = report.get("conflicts") or []
    if cf:
        lines.append("")
        lines.append(_t(lang, "Needs your decision:", "بدها قرار منك:"))
        seen_lines: list[str] = []
        for c in cf:
            en, ar = RULE_TEXT.get(c["rule"], ("{apps}", "{apps}"))
            fmt = {"n": len(c.get("repos") or c.get("places") or []),
                   "p": PROVIDER_NAMES.get(c.get("provider") or "", c.get("provider") or ""),
                   "apps": _apps(c, labels), "f": c.get("files") or 1}
            if c["rule"] == "multiple_webhook_receivers":
                fmt["n"] = len(c.get("places") or [])
            line = "• " + _t(lang, en, ar).format(**fmt)
            if line not in seen_lines:          # e.g. 4 version families in one app → 1 line
                seen_lines.append(line)
        lines.extend(seen_lines[:10])
    rv = report.get("review") or {}
    if any(rv.values()):
        lines.append("")
        lines.append(_t(lang, f"Your corrections so far: {rv.get('excluded', 0)} removed, "
                              f"{rv.get('confirmed', 0)} confirmed, "
                              f"{rv.get('resolved_conflicts', 0)} decision(s) taken.",
                        f"تصحيحاتك لهلّق: {rv.get('excluded', 0)} انشال، "
                        f"{rv.get('confirmed', 0)} تأكّد، {rv.get('resolved_conflicts', 0)} قرار انأخذ."))
    dead = (s.get("health") or {}).get("dead", 0)
    unsure = (s.get("health") or {}).get("uncertain", 0)
    if dead or unsure:
        lines.append("")
        lines.append(_t(lang, f"{dead} part(s) look unused and {unsure} I'm not sure about — "
                              "I'll go through them with you; nothing gets deleted automatically.",
                        f"{dead} جزء شكله مش مستعمل و{unsure} مش متأكد منهم — رح يتراجعوا معك "
                        "واحد واحد؛ ما في شي بينحذف تلقائياً."))
    stale = s.get("stale_repos") or []
    if stale:
        lines.append(_t(lang, f"Note: my copy of {', '.join(labels.get(r, r) for r in stale)} "
                              "is older than the latest changes.",
                        f"ملاحظة: نسختي من {', '.join(labels.get(r, r) for r in stale)} "
                        "أقدم من آخر التعديلات."))
    d = report.get("diff") or {}
    if d and not d.get("first_run"):
        lines.append(_t(lang, f"Since last time: {d.get('added', 0)} new, "
                              f"{d.get('removed', 0)} gone, {d.get('health_changed', 0)} changed.",
                        f"من آخر مرة: {d.get('added', 0)} جديد، {d.get('removed', 0)} راح، "
                        f"{d.get('health_changed', 0)} تغيّر."))
    lines.append("")
    lines.append(_t(lang, "Next: this gets reviewed with you, and you correct anything I got wrong.",
                    "الخطوة الجاية: منراجع هالجرد سوا وبتصحّحلي أي شي غلط."))
    return "\n".join(lines)


def _signals_short(it: dict) -> str:
    return "; ".join(f"{s['signal']}" + (f"({s['detail']})" if s.get("detail") and
                                          s["signal"] in ("git_fresh", "git_stale") else "")
                     for s in (it.get("signals") or [])[:5])


def _tech_items(report: dict) -> list[dict]:
    thr = (report.get("summary") or {}).get("threshold", 0.5)
    items = [i for i in report.get("items") or [] if i.get("level") == "file"
             and not i.get("excluded") and (i.get("confirmed") or _is_relevant(i, thr))]
    dead = [i for i in items if i.get("health") == "dead"]
    top = sorted(items, key=lambda i: -float(i.get("relevance") or 0))
    return dead + [x for x in top if x not in dead]


def _tech_line(i: dict) -> list[str]:
    loc = f"{i.get('repo')}/{i.get('file')}" + (f":{i['line']}" if i.get("line") else "")
    hum = " ✔owner" if i.get("human") else ""
    out = [f"• {loc} — {'/'.join(i.get('providers') or ['-'])}/{i.get('role')} — "
           f"rel {float(i.get('relevance') or 0):.2f} — {i.get('health')} "
           f"({i.get('health_confidence')}) [{_signals_short(i)}]{hum}"]
    ev = (i.get("evidence") or [])[:1]
    if ev:
        out.append(f"    ↳ {str(ev[0])[:160]}")
    return out


def render_tech_page(report: dict, page: int = 1, *, per_page: int = 10) -> str:
    """One page of the technical appendix (WhatsApp-sized)."""
    items = _tech_items(report)
    pages = max(1, (len(items) + per_page - 1) // per_page)
    page = max(1, min(int(page or 1), pages))
    lines = [f"— Technical appendix, page {page}/{pages} —"]
    if page == 1:
        for c in report.get("conflicts") or []:
            lines.append(f"⚠ {c['rule']} {c.get('provider') or ''}: "
                         + "; ".join(c.get("places") or [])[:300])
    for i in items[(page - 1) * per_page: page * per_page]:
        lines.extend(_tech_line(i))
    if page < pages:
        lines.append(f"Next: /project show {report.get('initiative_id')} inventory tech {page + 1}")
    return "\n".join(lines)


def render_short(report: dict, *, technical: bool, lang: str = "en",
                    max_chars: int = 1500) -> str:
    """Short report for WhatsApp: the plain summary trimmed to max_chars (whole
    lines), then how to get the rest — technical pages on demand."""
    body = render_plain(report, lang, max_components=8)
    if len(body) > max_chars:
        kept, n = [], 0
        for ln in body.splitlines():
            if n + len(ln) + 1 > max_chars - 40:
                kept.append("…")
                break
            kept.append(ln)
            n += len(ln) + 1
        body = "\n".join(kept)
    iid = report.get("initiative_id")
    more = [_t(lang, f"Go through it with me: /project review {iid}",
               f"راجعه معي: /project review {iid}")]
    if technical:
        more.append(_t(lang, f"Technical details (10 per page): /project show {iid} inventory tech 1",
                       f"التفاصيل التقنية (10 بكل صفحة): /project show {iid} inventory tech 1"))
    return body + "\n\n" + "\n".join(more)


def render_technical(report: dict, *, max_items: int = 30) -> str:
    """Appendix for technical roles (chat-sized; the API returns everything)."""
    s = report.get("summary") or {}
    st = report.get("stats") or {}
    thr = s.get("threshold", 0.5)
    lines = ["— Technical appendix —",
             f"run v{report.get('version')} · candidates {s.get('candidates')} files + "
             f"{s.get('symbol_candidates')} symbols · relevant {s.get('relevant_files')} files "
             f"(≥{thr}; {s.get('confirmed_by_squad')} ≥0.85) + {s.get('relevant_symbols')} "
             f"symbols · health {s.get('health')}",
             f"Jev calls {st.get('jev_calls')} · tokens in/out {st.get('tokens_in')}/"
             f"{st.get('tokens_out')} · git calls {st.get('git_calls')} · "
             f"{round((st.get('duration_ms') or 0) / 1000, 1)} s"
             + (f" · BUDGET HIT: {st.get('budget_hit')}" if st.get("budget_hit") else "")]
    for r in report.get("repos") or []:
        lines.append(f"repo {r.get('repo_name')}: {r.get('nodes')} nodes, indexed "
                     f"{str(r.get('last_indexed') or '')[:10]}"
                     + (f", head {str(r.get('head_commit_at') or '')[:10]} STALE INDEX"
                        if r.get("stale_index") else ""))
    for c in report.get("conflicts") or []:
        lines.append(f"⚠ {c['rule']} {c.get('provider') or ''} {c.get('repos')}: "
                     + "; ".join(c.get("places") or [])[:400])
    _ = thr
    allv = _tech_items(report)
    dead = [i for i in allv if i.get("health") == "dead"]
    shown = dead + [x for x in allv if x not in dead][:max_items]
    for i in shown:
        lines.extend(_tech_line(i))
    items = allv
    rest = len(items) - len(shown)
    if rest > 0:
        lines.append(f"… {rest} more relevant item(s): GET /api/initiatives/"
                     f"{report.get('initiative_id')}/inventory")
    return "\n".join(lines)


def render(report: dict, *, technical: bool, lang: str = "en") -> str:
    body = render_plain(report, lang)
    if technical:
        body += "\n\n" + render_technical(report)
    return body


def public_view(report: dict, *, technical: bool) -> dict:
    """API payload: plain audiences never get file paths, items or signals."""
    base = {k: report.get(k) for k in ("initiative_id", "version", "status", "capability",
                                         "capability_label", "finished_at", "diff")}
    s = dict(report.get("summary") or {})
    base["summary"] = s
    base["repos"] = [{"app": r.get("label") or r.get("repo_name"),
                      "last_indexed": r.get("last_indexed"),
                      "stale_index": r.get("stale_index")} for r in report.get("repos") or []]
    base["conflicts"] = [{"rule": c["rule"], "provider": c.get("provider"),
                          "apps": c.get("repos")} for c in report.get("conflicts") or []]
    if technical:
        base["repos"] = report.get("repos") or []
        base["conflicts"] = report.get("conflicts") or []
        base["items"] = report.get("items") or []
        base["stats"] = report.get("stats") or {}
        base["plan"] = report.get("plan") or {}
    return base
