"""services/browser/diag_flow.py — the headless-Chromium half of a runtime
diagnosis (Phase 9, 2026-10-30).

Opens ONE page of the sandboxed front and records what a user would see AND what
the app's framework holds, over time:

  * DOM text timeline (whole page + each routed component's host element)
  * every request (method, url, status, timing, failure; JSON body excerpt for API calls)
  * console messages + uncaught page errors
  * framework probes (dev builds expose them):
      angular  window.ng.getComponent(host) → the instance's own data fields;
               then ng.applyChanges(leaf) → the DOM text AFTER a forced check
               of that one view ("forced refresh")
      react    fiber of the host → hook states (memoizedState chain)
      vue      host.__vueParentComponent → setupState / data
  * screenshots: at the end of the timeline and after the forced refresh

Also captures a Karma test run (capture_url + status_url) for the component
test the diagnoser wrote: the builder has no browser, so this one is it.

Egress: same rule as goal_flow — only the hosts:ports of THIS run are allowed.
"""
from __future__ import annotations

import base64
import json
import time
from urllib.parse import urlsplit

PROBE = """(cfg) => {
  const out = {framework: cfg.framework, available: false, components: [], notes: []};
  const summ = (v, depth) => {
    if (v === null || v === undefined) return v === null ? null : '(undefined)';
    const t = typeof v;
    if (t === 'string') return v.length > 160 ? v.slice(0, 160) + '…' : v;
    if (t === 'number' || t === 'boolean') return v;
    if (t === 'function') return undefined;
    if (Array.isArray(v)) return {_array: v.length, first: depth > 0 && v.length ? summ(v[0], depth - 1) : undefined};
    if (t === 'object') {
      const ctor = (v.constructor && v.constructor.name) || 'Object';
      if (['Subscription', 'SafeSubscriber', 'Subscriber'].includes(ctor)) return {_subscription: true, closed: !!v.closed};
      if (ctor !== 'Object' && depth < 2) return {_instance: ctor};
      if (depth <= 0) return {_keys: Object.keys(v).slice(0, 12)};
      const o = {}; for (const k of Object.keys(v).slice(0, 20)) { const s = summ(v[k], depth - 1); if (s !== undefined) o[k] = s; }
      return o;
    }
    return String(v);
  };
  const skip = new Set(cfg.skip || []);
  const own = (inst) => { const o = {}; for (const k of Object.keys(inst)) {
      if (skip.has(k) || k.startsWith('__')) continue; const s = summ(inst[k], 2); if (s !== undefined) o[k] = s; }
    return o; };
  if (cfg.framework === 'angular') {
    const ng = window.ng;
    out.available = !!(ng && ng.getComponent);
    if (!out.available) { out.notes.push('window.ng not available (production-mode build)'); }
    for (const c of cfg.components || []) {
      const el = c.selector ? document.querySelector(c.selector) : null;
      const rec = {name: c.name, selector: c.selector, found: !!el};
      if (el) { rec.text = (el.innerText || '').trim().slice(0, 600);
        if (out.available) { try { const inst = ng.getComponent(el); rec.state = inst ? own(inst) : null; }
          catch (e) { rec.error = String(e).slice(0, 200); } } }
      out.components.push(rec);
    }
  } else if (cfg.framework === 'react') {
    const all = Array.from(document.querySelectorAll('body *')).slice(0, 4000);
    const fkey = (el) => Object.keys(el).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$'));
    out.available = !!all.find(fkey);
    const seen = new Set();
    for (const el of all) { const k = fkey(el); if (!k) continue; let f = el[k];
      while (f) { const nm = f.type && (f.type.displayName || f.type.name);
        if (nm && (cfg.components || []).some(c => c.name === nm) && !seen.has(nm)) { seen.add(nm);
          const hooks = []; let h = f.memoizedState; let i = 0;
          while (h && i < 20) { if (!(h.queue === null && h.memoizedState && h.memoizedState.current !== undefined)) hooks.push(summ(h.memoizedState, 2)); h = h.next; i++; }
          out.components.push({name: nm, found: true, state: {hooks}, text: (el.innerText || '').trim().slice(0, 600)}); }
        f = f.return; } }
  } else if (cfg.framework === 'vue') {
    const all = Array.from(document.querySelectorAll('body *')).slice(0, 4000);
    out.available = !!all.find(el => el.__vueParentComponent || el.__vue__);
    const seen = new Set();
    for (const el of all) { let c = el.__vueParentComponent; while (c) { const nm = c.type && (c.type.name || c.type.__name);
        if (nm && (cfg.components || []).some(x => x.name === nm) && !seen.has(nm)) { seen.add(nm);
          out.components.push({name: nm, found: true, state: {setup: own(c.setupState || {}), data: own(c.data || {})},
                               text: (el.innerText || '').trim().slice(0, 600)}); }
        c = c.parent; } }
  }
  return out;
}"""

REFRESH = """(cfg) => {
  const ng = window.ng; const el = cfg.selector ? document.querySelector(cfg.selector) : null;
  if (!ng || !el) return {applied: false, why: !ng ? 'no window.ng' : 'leaf host not found'};
  try { const inst = ng.getComponent(el); ng.applyChanges(inst); return {applied: true}; }
  catch (e) { return {applied: false, why: String(e).slice(0, 200)}; }
}"""


def _hostport(url: str) -> str:
    u = urlsplit(url)
    return f"{u.hostname}:{u.port or (443 if u.scheme == 'https' else 80)}"


async def _guarded_context(browser, allow: set, req: dict, blocked: list):
    ctx = await browser.new_context(viewport={"width": 1280, "height": 860}, ignore_https_errors=True,
                                    locale=req.get("locale") or "ar")

    async def _guard(route):
        url = route.request.url
        if _hostport(url) in allow or url.startswith(("data:", "blob:")):
            await route.continue_()
        else:
            blocked.append(url[:200])
            await route.abort("blockedbyclient")
    await ctx.route("**/*", _guard)
    items = list(req.get("storage_items") or [])
    st = req.get("storage") or {}
    if st.get("key") and st.get("value"):
        items.append(st)
    for it in items[:20]:
        if it.get("key") and it.get("value") is not None:
            await ctx.add_init_script("try{window[%s].setItem(%s,%s)}catch(e){}" % (
                json.dumps(it.get("kind") or "localStorage"), json.dumps(it["key"]), json.dumps(str(it["value"]))))
    return ctx


async def run_diag_flow(browser, req: dict) -> dict:
    allow = set(req.get("allow") or [])
    blocked: list = []
    ctx = await _guarded_context(browser, allow, req, blocked)
    api_hp = _hostport(req.get("api_url") or req["front_url"])
    out: dict = {"ok": True, "url": req["front_url"].rstrip("/") + req.get("path", "/")}
    try:
        if req.get("capture_url"):
            return await _capture(ctx, req, out)
        page = await ctx.new_page()
        t0 = time.time()
        reqs: list = []
        console: list = []
        errors: list = []
        page.on("console", lambda m: console.append({"t": int((time.time() - t0) * 1000), "type": m.type,
                                                     "text": m.text[:400]}))
        page.on("pageerror", lambda e: errors.append({"t": int((time.time() - t0) * 1000), "error": str(e)[:600]}))
        starts: dict = {}
        page.on("request", lambda r: starts.__setitem__(id(r), time.time()))

        async def _done(r, failure=None):
            rec = {"method": r.method, "url": r.url[:300], "type": r.resource_type,
                   "t_start": int((starts.get(id(r), t0) - t0) * 1000), "t_end": int((time.time() - t0) * 1000),
                   "status": None, "failure": failure}
            if failure is None:
                try:
                    resp = await r.response()
                    rec["status"] = resp.status if resp else None
                    if resp and _hostport(r.url) == api_hp and r.resource_type in ("xhr", "fetch"):
                        body = await resp.body()
                        rec["bytes"] = len(body)
                        rec["body_excerpt"] = body[:1500].decode("utf-8", "replace")
                except Exception as e:  # noqa: BLE001
                    rec["read_error"] = type(e).__name__
            reqs.append(rec)
        page.on("requestfinished", lambda r: _done(r))
        page.on("requestfailed", lambda r: _done(r, (r.failure or "failed")[:200]))
        nav_err = None
        try:
            await page.goto(out["url"], wait_until="domcontentloaded", timeout=int(req.get("timeout_ms") or 30000))
        except Exception as e:  # noqa: BLE001
            nav_err = f"{type(e).__name__}: {str(e)[:200]}"
        timeline = []
        probe_cfg = req.get("probe") or {}
        last = 0
        for at in req.get("samples_ms") or [500, 1500, 3000, 5000, 8000]:
            await page.wait_for_timeout(max(0, at - last))
            last = at
            try:
                text = (await page.inner_text("body"))[:1500]
            except Exception as e:  # noqa: BLE001
                text = f"(no text: {type(e).__name__})"
            snap = {"t": at, "url": page.url, "text": text}
            if probe_cfg:
                try:
                    snap["probe"] = await page.evaluate(PROBE, probe_cfg)
                except Exception as e:  # noqa: BLE001
                    snap["probe"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
            timeline.append(snap)
        out["screenshot_end_b64"] = base64.b64encode(await page.screenshot(full_page=False)).decode()
        if req.get("forced_refresh") and probe_cfg.get("framework") == "angular":
            leaf = (probe_cfg.get("components") or [{}])[-1]
            try:
                out["refresh"] = await page.evaluate(REFRESH, {"selector": leaf.get("selector")})
                await page.wait_for_timeout(400)
                out["refresh"]["probe_after"] = await page.evaluate(PROBE, probe_cfg)
                out["refresh"]["text_after"] = (await page.inner_text("body"))[:1500]
                out["screenshot_refresh_b64"] = base64.b64encode(await page.screenshot(full_page=False)).decode()
            except Exception as e:  # noqa: BLE001
                out["refresh"] = {"applied": False, "why": f"{type(e).__name__}: {str(e)[:200]}"}
        await page.wait_for_timeout(200)
        out.update(nav_error=nav_err, final_url=page.url, timeline=timeline, requests=reqs[:200],
                   console=console[:80], page_errors=errors[:20], blocked=blocked[:40],
                   ms=int((time.time() - t0) * 1000))
        await page.close()
        return out
    finally:
        await ctx.close()


async def _capture(ctx, req: dict, out: dict) -> dict:
    """Keep a Karma capture page open until the sandbox says the run is done."""
    page = await ctx.new_page()
    t0 = time.time()
    console: list = []
    page.on("console", lambda m: console.append(m.text[:300]))
    status = {}
    end = t0 + int(req.get("hold_s") or 600)
    # the test bundle compiles first; Karma listens only after that
    while time.time() < end:
        try:
            r = await page.request.get(req["status_url"], timeout=10000)
            status = await r.json()
        except Exception as e:  # noqa: BLE001
            status = {"state": "unreachable", "error": type(e).__name__}
        if status.get("state") in ("capture", "done"):
            break
        await page.wait_for_timeout(3000)
    if status.get("state") == "done":
        out.update(capture_status=status, ms=int((time.time() - t0) * 1000))
        await page.close()
        return out
    try:
        await page.goto(req["capture_url"], wait_until="domcontentloaded", timeout=20000)
    except Exception as e:  # noqa: BLE001
        console.append(f"capture page: {type(e).__name__}")   # the loop below reconnects
    last_load = time.time()
    reloads = 0
    while time.time() < end:
        await page.wait_for_timeout(2000)
        try:
            r = await page.request.get(req["status_url"], timeout=10000)
            status = await r.json()
        except Exception as e:  # noqa: BLE001
            status = {"state": "unreachable", "error": type(e).__name__}
            if time.time() - t0 > 30:
                break
        if status.get("state") == "done":
            break
        if status.get("state") == "capture" and time.time() - last_load > 20 and reloads < 6:
            # still waiting for a browser → this client never registered; connect again
            reloads += 1
            last_load = time.time()
            try:
                await page.goto(req["capture_url"], wait_until="domcontentloaded", timeout=20000)
            except Exception as e:  # noqa: BLE001
                console.append(f"reload failed: {type(e).__name__}")
    out["reloads"] = reloads
    out.update(capture_status=status, console=console[-60:], ms=int((time.time() - t0) * 1000))
    await page.close()
    return out


if __name__ == "__main__":      # local proofs: one flow per clean process (python diag_flow.py in.json out.json)
    import asyncio
    import sys

    async def _main():
        from playwright.async_api import async_playwright  # noqa: PLC0415
        req = json.load(open(sys.argv[1]))
        async with async_playwright() as pw:
            b = await pw.chromium.launch(headless=True, args=["--no-sandbox"],
                                         executable_path=req.pop("_chromium", None) or None)
            try:
                out = await run_diag_flow(b, req)
            finally:
                await b.close()
        with open(sys.argv[2], "w") as fh:
            json.dump(out, fh)
    asyncio.run(_main())
