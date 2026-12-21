"""services/browser/journey_flow.py — the headless-Chromium half of the journey check
(v2/journey, Squad fix #1 + #3, 2026-11-16).

Two operations on the throwaway local stack (egress: only the stack's host:port):

  controls — open an owner page logged in (token injected the way the app stores it)
             and report, per request-body field, whether a RENDERED control can set it
             (input / select / textarea / combobox / custom form control whose name,
             formcontrolname, id, label, placeholder or aria-label matches the field or
             one of its label hints). #3: a field with no control fails the journey.
  walk     — a logged-out visitor walks from a public start page towards goal markers
             ("checkout", "thank-you", "lead", any word): fill + submit the visible form
             (synthetic visitor data), else click the main call-to-action, page after
             page, until a goal marker shows, the walk leaves the site, or nothing
             happens after an action (stuck).
Never raises; errors come back in the result.
"""
import asyncio
import json
import time
from urllib.parse import urlsplit

CONTROLS_JS = r"""
(arg) => {
  // sq-e2e r13 (#135 f27): {__sqj, fields, fold} — fold: Arabic spellings compare equal (tashkeel / tatweel / RTL marks
  // dropped, أ إ آ ٱ → ا, ى → ي, ة → ه) so «رجوع للأكاديمية» matches however the page spells it; a bare fields map = old call.
  const wrapped = !!(arg && arg.__sqj);
  const fields = (wrapped ? arg.fields : arg) || {};
  const fold = wrapped && !!arg.fold;
  const folded = s => fold ? s.normalize('NFKC').replace(/[\u064b-\u065f\u0670\u0640]/g, '').replace(/[\u0623\u0625\u0622\u0671]/g, '\u0627')
    .replace(/\u0649/g, '\u064a').replace(/\u0629/g, '\u0647') : s;
  const norm = s => folded(String(s || '').toLowerCase()).replace(/[^a-z0-9\u0600-\u06ff]/g, '');
  const vis = el => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
  const sel = 'input:not([type=hidden]):not([type=submit]):not([type=button]), select, textarea, [contenteditable=true], ' +
              '[role=combobox], [role=listbox], [role=radiogroup], [formcontrolname], mat-select, ng-select, p-dropdown, p-calendar';
  const ctl = [...document.querySelectorAll(sel)].filter(el => vis(el) || el.getAttribute('formcontrolname'));
  const labelOf = el => {
    const out = [];
    if (el.id) document.querySelectorAll('label[for="' + CSS.escape(el.id) + '"]').forEach(l => out.push(l.innerText));
    const l = el.closest('label'); if (l) out.push(l.innerText);
    let p = el.parentElement;
    for (let i = 0; i < 3 && p; i++, p = p.parentElement) {
      const lab = p.querySelector('label, .label, mat-label, legend, .form-label, .field-label');
      if (lab && !lab.contains(el)) { out.push(lab.innerText); break; }
    }
    const by = el.getAttribute('aria-labelledby');
    if (by) by.split(' ').forEach(id => { const x = document.getElementById(id); if (x) out.push(x.innerText); });
    return out.join(' ').slice(0, 300);
  };
  const desc = ctl.map(el => ({
    keys: [el.getAttribute('name'), el.getAttribute('formcontrolname'), el.id, el.getAttribute('ng-reflect-name')].map(norm).join(' '),
    text: [labelOf(el), el.getAttribute('placeholder'), el.getAttribute('aria-label'), el.getAttribute('title')]
            .join(' ').toLowerCase(),
    tag: el.tagName.toLowerCase()}));
  // sq-e2e r12 (#135 f26): a ui step also names a button / link the change adds («رجوع للأكاديمية») — no form
  // control matches it; checked against the visible actions by their text, only when no form control matched.
  const act = [...document.querySelectorAll('button, a[href], [role=button], [role=link], input[type=submit], input[type=button]')]
    .filter(vis).map(el => ({keys: [el.getAttribute('name'), el.id, el.getAttribute('data-testid')].map(norm).join(' '),
      text: norm([el.innerText, el.getAttribute('aria-label'), el.getAttribute('title'), el.value].join(' ')),
      tag: el.tagName.toLowerCase()}));
  const out = {};
  for (const [f, hints] of Object.entries(fields)) {
    const core = norm(f.replace(/(Id|Url|At)$/, '')) || norm(f);
    let hit = desc.find(d => core.length >= 3 && d.keys.split(' ').some(k => k && (k === norm(f) || k === core || k.includes(core))));
    let how = hit ? 'name' : '';
    if (!hit) for (const h of (hints || [])) {
      const hh = String(h || '').toLowerCase().trim(); if (hh.length < 2) continue;
      hit = desc.find(d => d.text.includes(hh)); if (hit) { how = 'label «' + h + '»'; break; }
    }
    if (!hit) for (const h of (hints || [])) {
      const hh = norm(h); if (hh.length < 3) continue;
      hit = act.find(d => d.text.includes(hh)); if (hit) { how = 'action «' + h + '»'; break; }
    }
    out[f] = hit ? {ok: true, how: how + ' (' + hit.tag + ')'} : {ok: false, how: 'no rendered control (' + desc.length + ' controls on the page)'};
  }
  return {found: out, controls: desc.length};
}
"""

GOAL_JS = r"""
(goals) => {
  const vis = el => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
  const url = location.href.toLowerCase();
  for (const g of goals) {
    const w = String(g || '').toLowerCase().replace(/[^a-z]/g, '');
    if (!w || w === 'lead') continue;
    if (url.includes(w)) return g;
    const all = document.querySelectorAll('[class], [id], [data-funnel-slot], [data-slot]');
    for (const el of all) {
      const t = (el.tagName + ' ' + (el.id || '') + ' ' + (typeof el.className === 'string' ? el.className : '') + ' ' +
                 (el.getAttribute('data-funnel-slot') || '') + ' ' + (el.getAttribute('data-slot') || '')).toLowerCase().replace(/[^a-z ]/g, '');
      if (t.replace(/ /g, '').includes(w) && vis(el)) return g;
    }
    if (w === 'checkout' && [...document.querySelectorAll('input[autocomplete="cc-number"], iframe[src*="stripe"], iframe[name*="stripe"]')].some(vis)) return g;
  }
  return null;
}
"""

ACT_JS = r"""
(tried) => {
  const vis = el => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none' && !el.disabled; };
  const chrome = el => !!el.closest('header, nav, footer, [role=navigation], [role=banner], [role=contentinfo]');
  const key = el => (el.tagName + '|' + (el.innerText || '').trim().slice(0, 40) + '|' + (el.getAttribute('href') || ''));
  // 1. a visible form (email first): fill synthetic visitor data, then submit
  const email = [...document.querySelectorAll('input[type=email], input[name*=mail i], input[autocomplete=email]')].find(vis);
  if (email) {
    // the submit button may sit outside the <form> element (step wrappers): climb until one shows up
    const okBtn = el => vis(el) && !chrome(el) &&
      !/a11y|close|lang|menu|share/i.test((el.className || '') + ' ' + (el.getAttribute('aria-label') || ''));
    let box = email.closest('form') || email.parentElement, submit = null;
    for (let k = 0; k < 6 && box && !submit; k++, box = box.parentElement)
      submit = [...box.querySelectorAll('button[type=submit], input[type=submit], button, [role=button]')].find(okBtn);
    if (submit && !tried.includes('form:' + key(submit))) {
      submit.setAttribute('data-sqj-target', '1');
      return {kind: 'form', key: 'form:' + key(submit), text: (submit.innerText || submit.value || '').trim().slice(0, 40)};
    }
  }
  // 2. the main call-to-action
  const cands = [...document.querySelectorAll('a[href], button, [role=button], input[type=submit]')].filter(el => vis(el) && !chrome(el));
  const score = el => {
    const attrs = [...el.attributes].map(a => a.name + '=' + a.value).join(' ').toLowerCase();
    let s = 0;
    if (/cta/.test([...el.attributes].map(a => a.name).join(' '))) s += 6;
    if (/cta|primary|btn-main|buy|order|checkout|continue|next|submit/.test(attrs)) s += 3;
    if (el.tagName === 'BUTTON') s += 1;
    const h = (el.getAttribute('href') || '');
    if (/^(mailto|tel|javascript:void)/i.test(h)) s -= 10;
    if (/lang|close|cancel|menu|share|login|sign-?in/i.test(attrs)) s -= 5;
    return s;
  };
  const best = cands.filter(el => !tried.includes('cta:' + key(el))).map(el => [score(el), el]).sort((a, b) => b[0] - a[0])[0];
  if (best && best[0] > -5) {
    best[1].setAttribute('data-sqj-target', '1');
    return {kind: 'cta', key: 'cta:' + key(best[1]), text: (best[1].innerText || best[1].value || '').trim().slice(0, 40)};
  }
  return null;
}
"""


def _hostport(url: str) -> str:
    u = urlsplit(url)
    return f"{u.hostname}:{u.port or (443 if u.scheme == 'https' else 80)}"


async def _context(browser, req: dict, *, logged_in: bool, viewport: dict | None = None):
    allow = set(req.get("allow") or [_hostport(req["front_url"])])
    vp = viewport or {}
    mobile = int(vp.get("width") or 1280) < 600
    ctx = await browser.new_context(viewport={"width": int(vp.get("width") or 1280), "height": int(vp.get("height") or 900)},
                                    ignore_https_errors=True, locale="ar", device_scale_factor=1,
                                    is_mobile=mobile, has_touch=mobile)
    blocked: list = []
    posts: list = []

    async def _guard(route):
        u = route.request.url
        if u.startswith(("data:", "blob:")) or _hostport(u) in allow:
            await route.continue_()
        else:
            blocked.append(u[:160])
            await route.abort("blockedbyclient")
    await ctx.route("**/*", _guard)
    st = req.get("storage") or []
    for it in (st if isinstance(st, list) else [st]):      # the token item + the session items the guards read
        if logged_in and isinstance(it, dict) and it.get("key") and it.get("value"):
            await ctx.add_init_script("try{window[%s].setItem(%s,%s)}catch(e){}" % (
                json.dumps(it.get("kind") or "localStorage"), json.dumps(it["key"]), json.dumps(it["value"])))
    ctx.on("requestfinished", lambda r: posts.append(r) if r.method in ("POST", "PUT", "PATCH") else None)
    # sq-draft r3: the app's own API calls refused (401 / 403) — a redirect to /login after one is the back
    # refusing this user, not a login that was never injected
    denied: list = []
    ctx.on("response", lambda r: denied.append("%s %s" % (r.status, urlsplit(r.url).path[:80]))
           if r.status in (401, 403) and len(denied) < 6 else None)
    ctx.sqj_denied = denied
    # sq-pr159-behaviour: the page's own API calls nothing in the local copy answers —
    # the front's static server sends its index.html back (an SPA fallback, 200 text/html) for an XHR / fetch, the
    # proxy has no upstream (502-504), or the call failed outright
    unserved: list = []

    def _unserved_resp(r):
        try:
            if r.request.resource_type in ("xhr", "fetch") and len(unserved) < 10:
                ct = str((r.headers or {}).get("content-type") or "").lower()
                if r.status in (502, 503, 504) or "text/html" in ct:
                    unserved.append(r.url[:160])
        except Exception:  # noqa: BLE001,S110
            pass

    def _unserved_fail(r):
        try:
            if r.resource_type in ("xhr", "fetch") and len(unserved) < 10:
                unserved.append(r.url[:160])
        except Exception:  # noqa: BLE001,S110
            pass
    ctx.on("response", _unserved_resp)
    ctx.on("requestfailed", _unserved_fail)
    ctx.sqj_unserved = unserved
    return ctx, blocked, posts


_SIG_JS = "() => [document.body ? document.body.innerText.length : 0, document.querySelectorAll('input, select, textarea, button, a[href]').length].join(':')"


async def _settle(page, max_ms: int = 15000) -> None:
    """Wait until the page stops changing (lazy chunks, data loads): network idle, then the
    same text length + control count twice in a row — a busy host renders late."""
    try:
        await page.wait_for_load_state("networkidle", timeout=max_ms)
    except Exception:  # noqa: BLE001,S110 — a long-polling page never goes idle; the DOM check below decides
        pass
    end = time.time() + max_ms / 1000
    last, same = None, 0
    while time.time() < end:
        try:
            sig = await page.evaluate(_SIG_JS)
        except Exception:  # noqa: BLE001 — navigating; try again
            sig = None
        if sig is not None and sig == last and not sig.startswith("0:"):
            same += 1
            if same >= 2:
                return
        else:
            same = 0
        last = sig
        await page.wait_for_timeout(700)


async def controls(browser, req: dict) -> dict:
    ctx, blocked, _posts = await _context(browser, req, logged_in=True)
    try:
        page = await ctx.new_page()
        url = req["front_url"].rstrip("/") + "/" + str(req.get("page") or "/").lstrip("/")
        err = None
        try:
            await page.goto(url, wait_until="networkidle", timeout=int(req.get("timeout_ms") or 30000))
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:160]}"
        await _settle(page)
        res = await page.evaluate(CONTROLS_JS, {"__sqj": 1, "fields": req.get("fields") or {}, "fold": bool(req.get("fold"))})
        res.update(url=page.url, blocked=blocked[:10], unserved=list(getattr(ctx, "sqj_unserved", None) or [])[:10])
        if err and not res.get("controls"):
            res["error"] = err
        if urlsplit(page.url).path.rstrip("/") != urlsplit(url).path.rstrip("/"):
            res["redirected"] = page.url[:200]
            res["error"] = f"the owner page redirected to {urlsplit(page.url).path[:120]} (local login not accepted)"
            denied = list(getattr(ctx, "sqj_denied", None) or [])
            if denied and req.get("explain_denied"):      # sq-draft r3: which API call refused the user before the redirect
                res["denied"] = denied
                res["error"] = (f"the page redirected to {urlsplit(page.url).path[:120]} after the app's API refused "
                                f"this login ({', '.join(denied[:3])}) — the login was sent, the back did not accept "
                                f"this user here")
        return res
    except Exception as e:  # noqa: BLE001
        return {"found": {}, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    finally:
        await ctx.close()


async def walk(browser, req: dict) -> dict:
    goals = [str(g) for g in (req.get("goal") or [])] or ["checkout"]
    ctx, blocked, posts = await _context(browser, req, logged_in=False)
    log: list = []
    popups: list = []
    res = {"reached": False, "goal_hit": None, "result": "stuck"}
    front = req["front_url"].rstrip("/")
    try:
        page = await ctx.new_page()
        ctx.on("page", lambda p: popups.append(p.url))
        try:
            await page.goto(front + "/" + str(req.get("start") or "/").lstrip("/"), wait_until="networkidle",
                            timeout=int(req.get("timeout_ms") or 30000))
        except Exception as e:  # noqa: BLE001
            log.append(f"open failed {type(e).__name__}")
        tried: list = []
        seen_url = ""
        scope = "/" + str(req.get("start") or "/").lstrip("/").split("/")[0]   # e.g. /f — the journey's pages
        for i in range(int(req.get("max_pages") or 12) + 2):
            await _settle(page)
            if _hostport(page.url) != _hostport(front):
                log.append("left the site → " + page.url[:120])
                res["result"] = "left_site"
                break
            if scope != "/" and not urlsplit(page.url).path.startswith(scope):
                log.append("left the journey's pages → " + urlsplit(page.url).path[:120])
                res["result"] = "left_site"
                break
            hit = await page.evaluate(GOAL_JS, goals)
            if "lead" in goals and not hit:
                for r in posts:
                    try:
                        resp = await r.response()
                        if resp and 200 <= resp.status < 300 and any(w in r.url.lower() for w in ("lead", "opt-in", "optin", "subscribe", "signup")):
                            hit = "lead"
                            break
                    except Exception:  # noqa: BLE001,S112
                        continue
            if hit:
                log.append(f"#{i} {hit} reached")
                res.update(reached=True, goal_hit=hit, result="goal")
                break
            if page.url != seen_url:      # a new page: the same «Next» label is a new button
                seen_url, tried = page.url, []
            act = await page.evaluate(ACT_JS, tried)
            if not act:
                log.append(f"#{i} nothing to click")
                break
            tried.append(act["key"])
            before_url = page.url
            before_txt = (await page.inner_text("body"))[:4000]
            tgt = page.locator("[data-sqj-target]").first
            if act["kind"] == "form":
                n = 0
                for sel, val in (("input[type=email], input[name*=mail i]", f"visitor{int(time.time())}@example.com"),
                                 ("input[name*=name i]:not([type=email]), input[autocomplete=name], input[placeholder*='الاسم']", "زائر تجريبي"),
                                 ("input[type=tel], input[name*=phone i]", "0790000000")):
                    loc = page.locator(sel)
                    for k in range(min(await loc.count(), 3)):
                        el = loc.nth(k)
                        if await el.is_visible():
                            await el.fill(val)
                            n += 1
                log.append(f"#{i} form ({n} fields) → «{act['text']}»")
            else:
                log.append(f"#{i} click «{act['text']}»")
            try:
                await tgt.click(timeout=8000)
            except Exception as e:  # noqa: BLE001
                log.append(f"click failed {type(e).__name__}")
            try:
                await page.evaluate("document.querySelectorAll('[data-sqj-target]').forEach(e => e.removeAttribute('data-sqj-target'))")
            except Exception:  # noqa: BLE001,S110 — the click navigated; the marker went with the old page
                pass
            await page.wait_for_timeout(1000)
            await _settle(page)
            if page.url == before_url and (await page.inner_text("body"))[:4000] == before_txt:
                log.append(f"#{i} nothing happened after the action")
                if act["kind"] == "cta" and len(tried) < 3:
                    continue   # try the next call-to-action candidate once
                break
        if popups:
            log.append("opened: " + ", ".join(p[:80] for p in popups[:3]))
        res.update(log=log, url=page.url[:200], blocked=blocked[:10])
        return res
    except Exception as e:  # noqa: BLE001
        return {**res, "log": log, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    finally:
        await ctx.close()


# ── visual check ─────────
# Deterministic layout facts measured in the page, handed to the vision review next to
# the screenshot (the model gets numbers, not only pixels).
VISUAL_JS = r"""
(focusSel) => {
  const W = window.innerWidth, out = {};
  const de = document.documentElement;
  out.dir = (de.getAttribute('dir') || document.body.getAttribute('dir') || getComputedStyle(document.body).direction || '').toLowerCase();
  out.lang = (de.getAttribute('lang') || '').toLowerCase();
  out.scroll_width = Math.max(de.scrollWidth, document.body ? document.body.scrollWidth : 0);
  out.viewport_width = W;
  out.page_height = Math.max(de.scrollHeight, document.body ? document.body.scrollHeight : 0);
  out.h_overflow_px = Math.max(0, out.scroll_width - W);
  const vis = el => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none' && +cs.opacity !== 0; };
  const clipped = el => { for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) {
      const o = getComputedStyle(p).overflowX; if (o === 'auto' || o === 'scroll' || o === 'hidden') return true; } return false; };
  const label = el => ((el.innerText || el.value || el.getAttribute('aria-label') || el.getAttribute('alt') || '').trim().replace(/\s+/g, ' ').slice(0, 60))
                      || (el.tagName.toLowerCase() + (el.className && typeof el.className === 'string' ? '.' + el.className.trim().split(/\s+/)[0] : ''));
  const off = [];
  for (const el of document.querySelectorAll('body *')) {
    if (off.length >= 8) break;
    if (!vis(el) || el.children.length > 6) continue;
    const r = el.getBoundingClientRect();
    if ((r.right > W + 2 || r.left < -2) && !clipped(el)) off.push({el: label(el), left: Math.round(r.left), right: Math.round(r.right)});
  }
  out.offscreen = off;
  out.broken_images = [...document.images].filter(i => vis(i) && i.complete && i.naturalWidth === 0)
                                           .slice(0, 6).map(i => (i.getAttribute('src') || '').slice(0, 120));
  const chrome = el => el.closest('nav, aside, header, [role=navigation], [class*=sidebar], [class*=side-nav]');
  const ctas = [...document.querySelectorAll('button, a.btn, a[class*=button], [role=button], input[type=submit]')]
                 .filter(el => vis(el) && !chrome(el)).slice(0, 40);
  const covered = [];
  for (const el of ctas) {
    const r = el.getBoundingClientRect();
    if (r.bottom < 0 || r.top > window.innerHeight) continue;
    const x = Math.min(W - 1, Math.max(0, r.left + r.width / 2)), y = r.top + r.height / 2;
    const top = document.elementFromPoint(x, y);
    if (top && top !== el && !el.contains(top) && !top.contains(el)) covered.push({el: label(el), by: label(top)});
    if (covered.length >= 6) break;
  }
  out.covered_ctas = covered;
  if (out.dir === 'rtl' || out.lang.startsWith('ar')) {     // Latin-only visible strings on an Arabic page
    const lat = [], seen = new Set();
    const tw = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    while (tw.nextNode() && lat.length < 12) {
      const t = tw.currentNode.nodeValue.trim();
      if (t.length < 4 || seen.has(t) || !/^[\x20-\x7E]+$/.test(t) || !/[A-Za-z]{3}/.test(t)) continue;
      const pe = tw.currentNode.parentElement; if (!pe || !vis(pe) || /^(SCRIPT|STYLE|CODE|PRE)$/.test(pe.tagName)) continue;
      seen.add(t); lat.push(t.slice(0, 60));
    }
    out.latin_strings = lat;
  }
  const fe = focusSel ? document.querySelector(focusSel) : null;
  if (focusSel) { out.focus = focusSel; out.focus_found = !!fe; }
  if (fe) {        // the changed part of the page: children sticking out of it (e.g. buttons outside the card)
    let frame = fe;           // an Angular/Vue host element is often inline: measure its first block child
    if (getComputedStyle(fe).display === 'inline' || fe.getBoundingClientRect().width === 0)
      frame = [...fe.children].find(c => c.getBoundingClientRect().width > 0) || fe;
    const fr = frame.getBoundingClientRect(), fo = [];
    const inScroll = el => { for (let p = el.parentElement; p && p !== fe; p = p.parentElement) {
        const o = getComputedStyle(p).overflowX; if (o === 'auto' || o === 'scroll' || o === 'hidden') return true; } return false; };
    for (const el of fe.querySelectorAll('*')) {
      if (fo.length >= 8) break;
      if (!vis(el) || el.children.length > 6) continue;
      const r = el.getBoundingClientRect();
      if ((r.right > Math.min(fr.right, W) + 2 || r.left < Math.max(fr.left, 0) - 2) && !inScroll(el))
        fo.push({el: label(el), left: Math.round(r.left), right: Math.round(r.right)});
    }
    out.focus_overflow = fo;
    out.focus_top = Math.round(fr.top + window.scrollY);
  }
  out.text_len = document.body ? document.body.innerText.length : 0;
  return out;
}
"""


FOCUS_SCROLL_JS = r"""
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return false;
  el.scrollIntoView({block: 'start'});
  for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) {
    const o = getComputedStyle(p).overflowY;
    if ((o === 'auto' || o === 'scroll') && p.scrollHeight > p.clientHeight) { p.scrollTop = Math.max(0, p.scrollTop - 120); break; }
  }
  window.scrollBy(0, -120);
  return true;
}
"""


async def shots(browser, req: dict) -> dict:
    """Screenshot every requested page at every requested viewport (PNG, height-capped) with
    the layout facts above. pages = [{"path": "/x", "auth": bool}], viewports = [{"name", "width", "height"}]."""
    import base64  # noqa: PLC0415
    front = req["front_url"].rstrip("/")
    out: list = []
    vps = req.get("viewports") or [{"name": "desktop", "width": 1280, "height": 900},
                                   {"name": "mobile", "width": 390, "height": 844}]
    max_h = max(600, min(int(req.get("max_height") or 1600), 4000))
    deadline = time.time() + float(req.get("budget_s") or 330)    # partial results beat a timeout that loses all
    for vp in vps[:3]:
        for auth in (True, False):
            pgs = [p for p in (req.get("pages") or [])[:12] if bool(p.get("auth", True)) == auth
                   and (not p.get("only") or vp.get("name") in p["only"])]
            if not pgs:
                continue
            ctx, blocked, _posts = await _context(browser, req, logged_in=auth, viewport=vp)
            try:
                for pg in pgs:
                    item = {"path": pg.get("path") or "/", "viewport": vp.get("name"), "auth": auth}
                    if time.time() > deadline:
                        item["error"] = "time budget of the screenshot run used up"
                        out.append(item)
                        continue
                    page = await ctx.new_page()
                    try:
                        url = front + "/" + str(pg.get("path") or "/").lstrip("/")
                        try:       # "load", not "networkidle": a live-visitors poll never goes idle
                            await page.goto(url, wait_until="load", timeout=min(int(req.get("timeout_ms") or 30000), 25000))
                        except Exception as e:  # noqa: BLE001
                            item["error"] = f"{type(e).__name__}: {str(e)[:120]}"
                        await _settle(page, 8000)
                        await page.wait_for_timeout(600)
                        if urlsplit(page.url).path.rstrip("/") != urlsplit(url).path.rstrip("/"):
                            item["redirected"] = urlsplit(page.url).path[:160]
                        focus = str(pg.get("focus") or "")
                        if focus:
                            try:   # the changed part at the top, below a sticky header (window or inner scroller)
                                await page.locator(focus).first.wait_for(state="attached", timeout=5000)
                                await page.evaluate(FOCUS_SCROLL_JS, focus)
                                await page.wait_for_timeout(800)       # lazy data of the changed part
                            except Exception as e:  # noqa: BLE001
                                item["focus_error"] = type(e).__name__
                        item["facts"] = await page.evaluate(VISUAL_JS, focus or None)
                        ph = int(item["facts"].get("page_height") or vp.get("height") or 900)
                        y0 = max(0, int(item["facts"].get("focus_top") or 0) - 60)     # start at the changed part
                        y0 = min(y0, max(0, ph - 200))
                        h = max(200, min(ph - y0, max_h))
                        png = await page.screenshot(type="png", full_page=True,
                                                    clip={"x": 0, "y": y0, "width": int(vp.get("width") or 1280), "height": h})
                        item["png_b64"] = base64.b64encode(png).decode()
                    except Exception as e:  # noqa: BLE001
                        item["error"] = f"{type(e).__name__}: {str(e)[:160]}"
                    finally:
                        await page.close()
                    out.append(item)
            finally:
                await ctx.close()
    return {"shots": out}


async def run_journey_flow(browser, req: dict) -> dict:
    op = req.get("op")
    if op == "shots":
        return await asyncio.wait_for(shots(browser, req), 400)
    if op == "controls":
        return await asyncio.wait_for(controls(browser, req), 120)
    if op == "walk":
        return await asyncio.wait_for(walk(browser, req), 300)
    return {"error": f"unknown op {op!r}"}
