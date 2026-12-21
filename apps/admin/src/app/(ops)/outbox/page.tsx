"use client";
import { useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { Badge, Callout, Card } from "@/ui";
import { useApi } from "@/v2/context";
import { PageHead } from "@/v2/SubNav";

/** Chat + Outbox: the operator's conversation with Squad over the built-in web
 *  channel (POST /api/chat/send, cards answered with POST /api/chat/click) and the
 *  raw outbox feed every enabled channel adapter sees (GET /api/channels/outbox). */
type Opt = { key: string; label?: string; needs_text?: boolean; style?: string };
type Msg = { id: string; to: string; text: string; channel: string; created_at: number; card?: { action_id?: string; options?: Opt[]; kind?: string } | null; meta?: Record<string, unknown> };
type Who = { user_id: string; email: string; role: string; conversation: string };

function when(ts: number) {
  try { return new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }); } catch { return ""; }
}

export default function OutboxPage() {
  const who = useApi<Who>("/api/chat/whoami", 0);
  const chat = useApi<{ conversation: string; messages: Msg[] }>(who.data ? "/api/chat/messages?limit=200" : null, 3_000);
  const out = useApi<{ adapters: string[]; messages: Msg[] }>("/api/channels/outbox?limit=100", 5_000);
  const [text, setText] = useState("");
  const [repos, setRepos] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [answered, setAnswered] = useState<Record<string, string>>({});
  const end = useRef<HTMLDivElement | null>(null);
  const msgs = chat.data?.messages || [];
  useEffect(() => { end.current?.scrollIntoView({ block: "end" }); }, [msgs.length]);

  async function send() {
    if (!text.trim()) return;
    setBusy(true); setErr("");
    try {
      await api("/api/chat/send", { method: "POST", body: JSON.stringify({ text, repos: repos.split(",").map((r) => r.trim()).filter(Boolean) }) });
      setText(""); chat.reload();
    } catch (e) { setErr(String((e as Error).message || e)); } finally { setBusy(false); }
  }
  async function click(m: Msg, o: Opt) {
    if (!m.card?.action_id) return;
    let extra = "";
    if (o.needs_text) { extra = window.prompt(o.label || "Your answer") || ""; if (!extra) return; }
    try {
      const r = await api<{ ok: boolean; reply: string }>("/api/chat/click", { method: "POST", body: JSON.stringify({ action_id: m.card.action_id, key: o.key, text: extra }) });
      setAnswered({ ...answered, [m.id]: (o.label || o.key) + (r.reply ? " — " + r.reply : "") });
      chat.reload();
    } catch (e) { setErr(String((e as Error).message || e)); }
  }

  return (
    <div>
      <PageHead title="Chat & Outbox" meta={<span>built-in web channel · {who.data ? <>operator <span className="mono">{who.data.email}</span></> : "no operator yet"}</span>}
        actions={<button type="button" className="btn" onClick={() => { chat.reload(); out.reload(); }}>↻ Refresh</button>} />
      {who.error && <Callout tone="warn" title="No operator">Create the first operator in Setup (or <span className="mono">bin/squad admin create --email …</span>).</Callout>}
      <div className="grid c2" style={{ gap: 14, alignItems: "start" }}>
        <Card title="Chat with Squad" sub="the same conversation as bin/squad chat">
          <div className="chatlog" role="log" aria-live="polite" style={{ maxHeight: 460, overflowY: "auto", display: "grid", gap: 8 }}>
            {msgs.length === 0 && <div className="sm faint">No messages yet — ask Squad for a change below.</div>}
            {msgs.map((m) => (
              <div key={m.id} className="card tight" style={{ padding: "8px 10px" }}>
                <div className="row sm faint" style={{ justifyContent: "space-between" }}><span>squad</span><span>{when(m.created_at)}</span></div>
                <div style={{ whiteSpace: "pre-wrap" }} dir="auto">{m.text}</div>
                {m.card?.options && m.card.options.length > 0 && (
                  answered[m.id] ? <div className="sm ok" style={{ marginTop: 6 }}>✓ {answered[m.id]}</div> :
                  <div className="row" style={{ gap: 6, marginTop: 6, flexWrap: "wrap" }}>
                    {m.card.options.map((o, i) => <button key={o.key} type="button" className={"btn sm" + (i === 0 ? " primary" : "")} onClick={() => click(m, o)}>{o.label || o.key}</button>)}
                  </div>)}
              </div>))}
            <div ref={end} />
          </div>
          <div className="grid" style={{ gap: 6, marginTop: 10 }}>
            <textarea className="input" rows={3} aria-label="message" placeholder="Add a GET /health endpoint that returns {&quot;ok&quot;: true}" value={text}
              onChange={(e) => setText(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) send(); }} />
            <div className="row" style={{ gap: 6 }}>
              <input className="input mono" aria-label="repos" placeholder="repos (optional): api,web" value={repos} onChange={(e) => setRepos(e.target.value)} />
              <button type="button" className="btn primary" disabled={busy || !text.trim() || !who.data} onClick={send}>{busy ? "Sending…" : "Send"}</button>
            </div>
            {err && <div className="sm danger">{err}</div>}
          </div>
        </Card>
        <Card title="Outbox" sub={<span>what the channel adapters deliver · enabled: {(out.data?.adapters || []).map((a) => <Badge key={a} tone="neutral">{a}</Badge>)}</span>} tight>
          <table className="table"><thead><tr><th>When</th><th>To</th><th>Message</th></tr></thead>
            <tbody>{(out.data?.messages || []).slice().reverse().map((m) => <tr key={m.id}>
              <td className="mono t2" style={{ whiteSpace: "nowrap" }}>{when(m.created_at)}</td>
              <td className="mono t2">{(m.to || "").startsWith(m.channel + ":") ? m.to.slice(0, 26) : `${m.channel}:${(m.to || "").slice(0, 22)}`}</td>
              <td><div className="truncate" style={{ maxWidth: 420 }} dir="auto">{m.text}</div>{m.card?.action_id && <Badge tone="info">card</Badge>}</td>
            </tr>)}</tbody></table>
        </Card>
      </div>
    </div>
  );
}
