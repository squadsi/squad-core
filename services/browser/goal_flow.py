"""services/browser/goal_flow.py — the headless-Chromium half of the end-of-goal
real run (2026-10-29). Opens the sandboxed front (served by the builder), with the
owner's login token injected the way the app stores it, visits each page, records
EVERY request the UI makes (status / failure — a CORS block shows up as a failed
request + a console "blocked by CORS policy"), takes a screenshot per page, then
probes each endpoint from the front's origin (so CORS applies exactly as for a user).

Egress: this context never uses the public SSRF proxy; instead every request is
filtered by Playwright routing — only the hosts:ports of THIS run are allowed
(the caller validates them against SQ_BROWSER_GOAL_HOSTS + the port range);
anything else is aborted and reported as "blocked".
"""
from __future__ import annotations

import base64
import json
import time
from urllib.parse import urlsplit


# 2026-10-29 phase 4: the design check — what the page REALLY renders (computed styles,
# the stylesheets and design tokens actually loaded, the app shell, visible text)
DESIGN_PROBE = """(cfg) => {
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const root = getComputedStyle(document.documentElement);
  const vars = {}; for (const v of (cfg.vars || [])) vars[v] = root.getPropertyValue(v).trim();
  let dsVars = 0;
  for (const sh of Array.from(document.styleSheets)) { let rules = [];
    try { rules = Array.from(sh.cssRules || []); } catch (e) { continue; }
    for (const r of rules.slice(0, 4000)) { const t = r.cssText || '';
      if (t.indexOf('--ds-') >= 0 || t.indexOf('--color-') >= 0) { dsVars++; } } }
  const st = (el) => { const s = getComputedStyle(el); return {bg: s.backgroundColor,
    border: s.borderTopWidth + ' ' + s.borderTopStyle + ' ' + s.borderTopColor, color: s.color,
    font: s.fontFamily, radius: s.borderTopLeftRadius, padding: s.paddingTop + ' ' + s.paddingLeft}; };
  const buttons = Array.from(document.querySelectorAll('button, a[dsButton], [role=button]'))
    .filter(vis).slice(0, 25).map(b => ({text: (b.innerText || '').trim().slice(0, 60),
      ds: b.hasAttribute('dsbutton') || b.hasAttribute('dsButton') || /ds-button/.test(b.className),
      ...st(b)}));
  const inputs = Array.from(document.querySelectorAll('input, select, textarea')).filter(vis)
    .slice(0, 25).map(i => ({tag: i.tagName.toLowerCase(), inField: !!i.closest('app-form-field'),
      ...st(i)}));
  const shellSel = (cfg.shell || []).join(',');
  const shell = {header: !!Array.from(document.querySelectorAll('header, [role=banner]')).find(vis),
    nav: !!Array.from(document.querySelectorAll('nav, aside, [role=navigation]')).find(vis),
    parent: shellSel ? !!Array.from(document.querySelectorAll(shellSel)).find(vis) : false};
  const latin = []; const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let n; while ((n = w.nextNode()) && latin.length < 40) { const t = (n.nodeValue || '').trim();
    if (t && /[A-Za-z]{3,}/.test(t) && n.parentElement && vis(n.parentElement) &&
        !['SCRIPT', 'STYLE', 'CODE'].includes(n.parentElement.tagName)) latin.push(t.slice(0, 80)); }
  for (const el of Array.from(document.querySelectorAll('[placeholder],[title],[aria-label]')).slice(0, 80)) {
    for (const a of ['placeholder', 'title', 'aria-label']) { const t = el.getAttribute(a) || '';
      if (/[A-Za-z]{3,}/.test(t)) latin.push(t.slice(0, 80)); } }
  return {dir: document.documentElement.getAttribute('dir') || getComputedStyle(document.body).direction,
    lang: document.documentElement.getAttribute('lang') || '', bodyFont: getComputedStyle(document.body).fontFamily,
    bodyColor: getComputedStyle(document.body).color,
    rootAttrs: Array.from(document.documentElement.attributes).map(a => a.name + '=' + a.value),
    sheets: Array.from(document.styleSheets).map(s => s.href || 'inline').slice(0, 30), dsVars,
    vars, buttons, inputs, shell, latin: Array.from(new Set(latin)).slice(0, 30)};
}"""


def _hostport(url: str) -> str:
    u = urlsplit(url)
    return f"{u.hostname}:{u.port or (443 if u.scheme == 'https' else 80)}"


async def run_flow(browser, req: dict) -> dict:
    allow = set(req.get("allow") or [])
    timeout = int(req.get("timeout_ms") or 25000)
    ctx = await browser.new_context(viewport={"width": 1280, "height": 860},
                                    ignore_https_errors=True, locale="ar")
    blocked: list = []

    async def _guard(route):
        hp = _hostport(route.request.url)
        if hp in allow or route.request.url.startswith(("data:", "blob:")):
            await route.continue_()
        else:
            blocked.append(route.request.url[:200])
            await route.abort("blockedbyclient")
    await ctx.route("**/*", _guard)
    st = req.get("storage") or {}
    if st.get("key") and st.get("value"):
        await ctx.add_init_script(
            "try{window[%s].setItem(%s,%s)}catch(e){}" % (
                json.dumps(st.get("kind") or "sessionStorage"), json.dumps(st["key"]),
                json.dumps(st["value"])))
    front = req["front_url"].rstrip("/")
    api_hp = _hostport(req.get("api_url") or front)
    pages_out = []
    try:
        for path in (req.get("pages") or ["/"])[:10]:
            page = await ctx.new_page()
            reqs: list = []
            console: list = []
            page.on("console", lambda m, c=console: c.append(m.text[:300]) if m.type == "error" else None)

            async def _on_finished(r, out=reqs):
                try:
                    resp = await r.response()
                    status = resp.status if resp else None
                except Exception as e:  # noqa: BLE001
                    status = None
                    console.append("response read failed: %s" % e)
                out.append({"method": r.method, "url": r.url[:300], "status": status,
                            "type": r.resource_type, "failure": None})
            page.on("requestfinished", _on_finished)
            page.on("requestfailed", lambda r, out=reqs: out.append({
                "method": r.method, "url": r.url[:300], "status": None, "type": r.resource_type,
                "failure": (r.failure or "failed")[:200]}))
            t0 = time.time()
            err = None
            try:
                await page.goto(front + path, wait_until="networkidle", timeout=timeout)
            except Exception as e:  # noqa: BLE001
                err = f"{type(e).__name__}: {str(e)[:200]}"
            await page.wait_for_timeout(1200)
            design = None
            if req.get("design"):
                try:
                    design = await page.evaluate(DESIGN_PROBE, req["design"])
                except Exception as e:  # noqa: BLE001
                    design = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
            shot = base64.b64encode(await page.screenshot(full_page=False)).decode()
            try:
                text = (await page.inner_text("body"))[:600]
            except Exception as e:  # noqa: BLE001
                text = f"(no text: {type(e).__name__})"
            api_calls = [r for r in reqs if _hostport(r["url"]) == api_hp
                         and r["type"] in ("xhr", "fetch", "other")]
            pages_out.append({"path": path, "error": err, "title": await page.title(),
                              "text": text, "console_errors": console[:20],
                              "api_calls": api_calls[:40], "requests": len(reqs),
                              "screenshot_b64": shot, "ms": int((time.time() - t0) * 1000),
                              **({"design": design} if req.get("design") else {})})
            await page.close()
        probes_out = []
        if req.get("probes"):
            page = await ctx.new_page()
            try:
                await page.goto(front + "/", wait_until="domcontentloaded", timeout=timeout)
            except Exception as e:  # noqa: BLE001
                probes_out.append({"error": f"origin page failed: {type(e).__name__}"})
            for p in req["probes"][:40]:
                res = await page.evaluate(
                    """async ([m, u, tok]) => {
                        const h = {'Content-Type': 'application/json'};
                        if (tok) h['Authorization'] = 'Bearer ' + tok;
                        try {
                          const r = await fetch(u, {method: m, headers: h,
                                     body: (m === 'GET' || m === 'DELETE') ? undefined : '{}'});
                          return {status: r.status};
                        } catch (e) { return {error: String(e)}; }
                    }""", [p["method"], p["url"], (st or {}).get("value") or ""])
                probes_out.append({**p, **res})
            await page.close()
        return {"ok": True, "pages": pages_out, "probes": probes_out, "blocked": blocked[:50]}
    finally:
        await ctx.close()
