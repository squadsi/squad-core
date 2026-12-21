"""api/live_stream.py — the Live Activity page + SSE feed (Live Studio M0).

The customer-facing live surface for a spec: a self-contained HTML page at
`GET /api/live/{spec_ref}` and its Server-Sent-Events feed at
`GET /api/live/{spec_ref}/events` (the /api prefix is what EB nginx
routes to the agent — bare /live/* falls through to the portal). Reads the DURABLE curated log written by
v2/streaming (customer_events + atomic per-spec seq) — it renders ONLY
already-curated CustomerEvents, so nothing on this surface can leak
internal jargon (the curation chokepoint upstream guarantees that).

Access model: tokenized links. The link we hand the customer carries
`?t=<hmac>` where the token is HMAC-SHA256(secret, spec_ref). Unguessable,
per-spec, no login needed on a phone, revocable by rotating the secret.
Secret = SQ_STREAM_SECRET (compose), falling back to INTERNAL_WA_SECRET so
the feature works without new env plumbing in the first test round.

SSE transport is replay + poll over the durable store (events_since):
survives worker restarts and multiple uvicorn workers (the store's seq is
the ordering authority, not process memory). EventSource's built-in
Last-Event-ID reconnect gives clients gap-free resume for free because we
set `id:` to the event seq.

M0 scope: read-only surface (no reply box yet — that is M2's Link Card
work). Shadow-safe: the page just shows whatever the log has; whether the
log fills is governed by SQ_STREAM_CURATE (off/shadow/apply) upstream.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse

from observability.logging import get_logger

log = get_logger("live_stream")

router = APIRouter()

# SSE tuning. Poll cadence is the latency floor for "live" feel; 1.5s is
# indistinguishable from push at chat scale and costs one indexed SELECT
# per connection per tick. Connections are capped so a forgotten tab
# cannot hold a worker slot forever.
_POLL_SECONDS = 1.5
_HEARTBEAT_EVERY_TICKS = 10          # ~15s — keeps proxies from idling out
_MAX_CONNECTION_SECONDS = 30 * 60   # EventSource auto-reconnects after


def _secret() -> str:
    return (os.getenv("SQ_STREAM_SECRET", "")
            or os.getenv("INTERNAL_WA_SECRET", "")).strip()


def stream_token(spec_ref: str) -> str:
    """The per-spec link token. Empty when no secret is configured
    (endpoints then refuse — fail closed)."""
    sec = _secret()
    if not sec or not spec_ref:
        return ""
    return hmac.new(
        sec.encode(), f"live:{spec_ref}".encode(), hashlib.sha256,
    ).hexdigest()[:32]


def _check_token(spec_ref: str, t: str) -> None:
    expected = stream_token(spec_ref)
    if not expected or not t or not hmac.compare_digest(expected, t):
        raise HTTPException(status_code=403, detail="invalid link")


def _spec_tenant(spec_ref: str) -> str:
    """tenant_id for a spec ref_code, '' when unknown. The stream store is
    tenant-scoped, so the feed needs the owning tenant."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT tenant_id FROM specs WHERE ref_code = %s LIMIT 1",
                (spec_ref,),
            )
            row = cur.fetchone()
        if not row:
            return ""
        return str(row.get("tenant_id") if isinstance(row, dict) else row[0])
    except Exception as e:
        log.warning("live_stream.spec_lookup_failed error=%s", str(e)[:120])
        return ""


def _sse_line(ev) -> str:
    """One SSE frame per event; `id:` = seq powers Last-Event-ID resume."""
    return f"id: {ev.seq}\ndata: {json.dumps(ev.as_dict(), ensure_ascii=False)}\n\n"


@router.get("/api/live/{spec_ref}/events")
async def live_events(spec_ref: str, t: str = "", after: int = 0):
    """SSE feed: replay everything past `after` (or Last-Event-ID via the
    EventSource protocol — the client sends it as a header on reconnect,
    but our page passes it as ?after= for simplicity), then poll for new."""
    _check_token(spec_ref, t)
    tenant_id = _spec_tenant(spec_ref)
    if not tenant_id:
        raise HTTPException(status_code=404, detail="unknown spec")

    from v2.streaming import store

    async def gen():
        last_seq = max(0, int(after))
        ticks = 0
        max_ticks = int(_MAX_CONNECTION_SECONDS / _POLL_SECONDS)
        while ticks < max_ticks:
            try:
                events = await asyncio.to_thread(
                    store.events_since, tenant_id, spec_ref, last_seq,
                )
                for ev in events:
                    last_seq = max(last_seq, ev.seq)
                    yield _sse_line(ev)
                if not events and ticks % _HEARTBEAT_EVERY_TICKS == 0:
                    yield ": ping\n\n"
            except Exception as e:
                # Never kill the stream on a transient store error — the
                # page keeps its connection and we retry next tick.
                log.warning("live_stream.tick_failed error=%s", str(e)[:120])
            ticks += 1
            await asyncio.sleep(_POLL_SECONDS)
        # Graceful end — EventSource reconnects with Last-Event-ID.

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


_PAGE = """<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Squad — البث الحي</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; margin: 0; }
  body { background:#0d1117; color:#e6edf3; font-family:-apple-system,"Segoe UI",Roboto,"Noto Sans Arabic",sans-serif; }
  header { position:sticky; top:0; background:#161b22; padding:14px 18px; border-bottom:1px solid #21262d;
           display:flex; align-items:center; gap:10px; }
  header .dot { width:10px; height:10px; border-radius:50%; background:#3fb950; animation:pulse 2s infinite; }
  @keyframes pulse { 50% { opacity:.35 } }
  header h1 { font-size:15px; font-weight:600; } header span { color:#8b949e; font-size:12px; margin-inline-start:auto; }
  #feed { padding:16px 18px 80px; max-width:640px; margin:0 auto; }
  .ev { display:flex; gap:10px; padding:10px 0; border-bottom:1px solid #161b22; align-items:baseline;
        animation:fadein .4s ease; }
  @keyframes fadein { from { opacity:0; transform:translateY(4px) } }
  .ev .emoji { font-size:16px; }
  .ev .label { font-size:14px; line-height:1.6; }
  .ev .meta { color:#8b949e; font-size:11px; margin-inline-start:auto; white-space:nowrap; }
  .ev.milestone .label { font-weight:600; }
  .ev.error .label { color:#f85149; }
  .ev.attention .label { color:#d29922; }
  #empty { color:#8b949e; text-align:center; padding:48px 12px; font-size:14px; line-height:2; }
</style>
</head>
<body>
<header><div class="dot"></div><h1>Squad عم يشتغل — __REF__</h1><span id="st">متصل</span></header>
<div id="feed"><div id="empty">بستنى أول إشارة… خلّي الصفحة مفتوحة 👀</div></div>
<script>
  const EMOJI = { understanding:"🔍", planning:"📝", paused:"⏸️", building:"🔨",
                  reviewing:"🔎", finalizing:"📦", done:"🎉", hiccup:"⏳", stopped:"⚠️" };
  const feed = document.getElementById("feed");
  const st = document.getElementById("st");
  let lastSeq = 0;
  function connect() {
    const es = new EventSource(`/api/live/__REF__/events?t=__TOKEN__&after=${lastSeq}`);
    es.onopen = () => { st.textContent = "متصل"; };
    es.onerror = () => { st.textContent = "عم يعيد الاتصال…"; };
    es.onmessage = (m) => {
      const e = JSON.parse(m.data);
      lastSeq = Math.max(lastSeq, e.seq);
      const empty = document.getElementById("empty");
      if (empty) empty.remove();
      const row = document.createElement("div");
      row.className = "ev " + (e.level || "info");
      const stepTxt = (e.step && e.step.n) ? ` (${e.step.i}/${e.step.n})` : "";
      const when = e.at ? new Date(e.at).toLocaleTimeString("ar", {hour:"2-digit", minute:"2-digit"}) : "";
      row.innerHTML = `<div class="emoji">${EMOJI[e.phase] || "•"}</div>`
        + `<div class="label"></div><div class="meta">${when}</div>`;
      row.querySelector(".label").textContent = (e.label || "") + stepTxt;
      feed.appendChild(row);
      window.scrollTo({ top: document.body.scrollHeight, behavior: "smooth" });
    };
  }
  connect();
</script>
</body>
</html>"""


@router.get("/api/live/{spec_ref}", response_class=HTMLResponse)
async def live_page(spec_ref: str, t: str = ""):
    """The customer's live activity page. Token-gated; self-contained (no
    portal build dependency for M0 — the URL can move to apps/customer
    later without changing the feed contract)."""
    _check_token(spec_ref, t)
    if not _spec_tenant(spec_ref):
        raise HTTPException(status_code=404, detail="unknown spec")
    safe_ref = "".join(c for c in spec_ref if c.isalnum() or c in "-_.")
    return HTMLResponse(
        _PAGE.replace("__REF__", safe_ref).replace("__TOKEN__", t),
    )


__all__ = ["router", "stream_token"]
