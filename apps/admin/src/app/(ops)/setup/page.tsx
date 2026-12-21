"use client";
import { Fragment, useState } from "react";
import { api } from "@/lib/api";
import { Badge, Callout, Card } from "@/ui";
import { useApi } from "@/v2/context";
import { PageHead } from "@/v2/SubNav";
import { OpsLink } from "@/v2/links";

/** squad-core first-run wizard: every step reads / writes the real API
 *  (GET /api/setup/status, /api/admin/llm-providers [+ /test], /api/setup/presets [+ /apply],
 *  POST /api/setup/operator). Nothing here stores a secret: keys stay in env vars. */
type Status = { complete: boolean; steps: Record<string, boolean>; provider_key_env_present: string[]; providers_in_db: number; git_host?: string; github_app_missing?: string[]; github_installations?: number; github_hint?: string;
  models: { missing_stages: string[]; presets: string[]; hint: string }; channels: string[] };
type Provider = { provider_id: string; kind: string; display_name: string; api_base: string | null; api_key_env: string; enabled: boolean; has_credentials: boolean };
type Preset = { name: string; label: string; description: string; tiers: Record<string, { model: string; provider_id: string }>;
  providers: string[]; missing_providers: string[]; missing_keys: string[] };
type TestRes = { ok: boolean; latency_ms?: number; error?: string; response_text?: string };
type Telemetry = { enabled: boolean; source: "env" | "ui" | "default"; endpoint: string | null; endpoint_configured: boolean;
  sends: string; preview: Record<string, unknown> };
type ApplyRes = { preset: string; stages: number; providers: string[]; missing_keys: string[]; complete: boolean; missing_stages: string[] };

function Step({ n, title, done, children }: { n: number; title: string; done: boolean; children: React.ReactNode }) {
  return (
    <Card title={<span className="row" style={{ gap: 8 }}><span className="mono faint">{n}</span> {title}</span>}
      right={done ? <Badge tone="ok">done</Badge> : <Badge tone="warn">to do</Badge>}>
      {children}
    </Card>
  );
}

export default function SetupPage() {
  const st = useApi<Status>("/api/setup/status", 15_000);
  const prov = useApi<Provider[]>("/api/admin/llm-providers", 0);
  const pre = useApi<{ presets: Preset[] }>("/api/setup/presets", 0);
  const [model, setModel] = useState<Record<string, string>>({});
  const [tests, setTests] = useState<Record<string, TestRes | "run">>({});
  const [applied, setApplied] = useState<ApplyRes | string | null>(null);
  const [email, setEmail] = useState("");
  const [opMsg, setOpMsg] = useState("");
  const tel = useApi<Telemetry>("/api/setup/telemetry", 0);
  const [telMsg, setTelMsg] = useState("");
  const s = st.data;
  const steps = s?.steps || {};

  async function test(p: Provider) {
    const m = (model[p.provider_id] || "").trim();
    if (!m) { setTests({ ...tests, [p.provider_id]: { ok: false, error: "type a model id first" } }); return; }
    setTests({ ...tests, [p.provider_id]: "run" });
    try {
      const r = await api<TestRes>(`/api/admin/llm-providers/${encodeURIComponent(p.provider_id)}/test`,
        { method: "POST", body: JSON.stringify({ model: m, prompt: "Reply with the single word: pong." }) });
      setTests((t) => ({ ...t, [p.provider_id]: r }));
    } catch (e) {
      setTests((t) => ({ ...t, [p.provider_id]: { ok: false, error: String((e as Error).message || e) } }));
    }
  }
  async function apply(name: string) {
    setApplied(null);
    try {
      setApplied(await api<ApplyRes>(`/api/setup/presets/${encodeURIComponent(name)}/apply`, { method: "POST" }));
      st.reload(); pre.reload();
    } catch (e) { setApplied(String((e as Error).message || e)); }
  }
  async function operator() {
    setOpMsg("");
    try {
      const r = await api<{ created: boolean; email: string; role: string }>("/api/setup/operator",
        { method: "POST", body: JSON.stringify({ email, name: "" }) });
      setOpMsg(`${r.created ? "created" : "already there"}: ${r.email} (${r.role})`);
      st.reload();
    } catch (e) { setOpMsg(String((e as Error).message || e)); }
  }

  async function toggleTelemetry(on: boolean) {
    setTelMsg("");
    try {
      await api<Telemetry>("/api/setup/telemetry", { method: "PUT", body: JSON.stringify({ enabled: on }) });
      tel.reload();
    } catch (e) { setTelMsg(String((e as Error).message || e)); }
  }

  return (
    <div>
      <PageHead title="Setup" meta={<span>first run · keys stay in your env vars — Squad stores only their names</span>}
        actions={<button type="button" className="btn" onClick={() => { st.reload(); prov.reload(); pre.reload(); }}>↻ Refresh</button>} />
      {!s && <Callout tone={st.error ? "danger" : "info"} title={st.error ? "Cannot reach the API" : "Checking the install…"}>{st.error || "reading /api/setup/status"}</Callout>}
      {s && (s.complete
        ? <Callout tone="ok" title="Setup complete">Send a task from <OpsLink className="link" href="/outbox">Chat</OpsLink> or the terminal: <span className="mono">bin/squad run &quot;…&quot; --repos &lt;repo&gt;</span></Callout>
        : <Callout tone="warn" title="Setup is not finished">{Object.entries(steps).filter(([, v]) => !v).map(([k]) => k.replace("_", " ")).join(" · ")}</Callout>)}
      <div className="grid" style={{ gap: 14, marginTop: 14 }}>
        <Step n={1} title="Database & admin access" done={Boolean(steps.database && steps.admin_access)}>
          {s && <div className="row" style={{ gap: 8 }}>
            <Badge tone={steps.database ? "ok" : "danger"}>database {steps.database ? "ok" : "down"}</Badge>
            <Badge tone={steps.admin_access ? "ok" : "danger"}>admin token {steps.admin_access ? "set" : "missing"}</Badge>
            <span className="sm muted">channels: {s.channels.join(", ")}</span>
          </div>}
        </Step>
        <Step n={2} title="Model provider — test it" done={(prov.data || []).some((p) => p.enabled && p.has_credentials)}>
          <p className="sm muted">Add providers in <OpsLink className="link" href="/models/providers">Models → Providers</OpsLink> (kind, base URL, the NAME of the key env var). Test sends one tiny prompt.</p>
          <table className="table"><thead><tr><th>Provider</th><th>Key</th><th>Model id</th><th /></tr></thead>
            <tbody>{(prov.data || []).filter((p) => p.enabled).map((p) => {
              const t = tests[p.provider_id];
              return <tr key={p.provider_id}>
                <td><div className="t1">{p.display_name || p.provider_id}</div><div className="t2 mono">{p.kind}{p.api_base ? " · " + p.api_base : ""}</div></td>
                <td>{p.has_credentials ? <Badge tone="ok">{p.api_key_env === "NONE" ? "keyless" : "present"}</Badge> : <Badge tone="danger">missing {p.api_key_env}</Badge>}</td>
                <td><input className="input mono" aria-label={"model id for " + p.provider_id} placeholder="e.g. deepseek-chat" value={model[p.provider_id] || ""}
                  onChange={(e) => setModel({ ...model, [p.provider_id]: e.target.value })} /></td>
                <td className="r"><button type="button" className="btn sm" disabled={t === "run"} onClick={() => test(p)}>{t === "run" ? "Testing…" : "Test"}</button>
                  {t && t !== "run" && <div className={"sm " + (t.ok ? "ok" : "danger")}>{t.ok ? `OK · ${t.latency_ms} ms` : t.error}</div>}</td>
              </tr>;
            })}</tbody></table>
        </Step>
        <Step n={3} title="Pick a preset (models per stage)" done={Boolean(steps.model_provider)}>
          {s && !steps.model_provider && <p className="sm muted">{s.models.missing_stages.length} stage(s) have no usable model yet.</p>}
          <div className="grid c2" style={{ gap: 10 }}>{(pre.data?.presets || []).map((p) => (
            <div key={p.name} className="card tight" style={{ padding: 12 }}>
              <div className="row" style={{ justifyContent: "space-between" }}><b>{p.label}</b><span className="mono faint">{p.name}</span></div>
              {p.description && <div className="sm muted">{p.description}</div>}
              <dl className="kv sm">{Object.entries(p.tiers).map(([tier, m]) => <Fragment key={tier}><dt>{tier}</dt><dd className="mono">{m.model} <span className="faint">@{m.provider_id}</span></dd></Fragment>)}</dl>
              {p.missing_providers.length > 0 && <div className="sm danger">add provider(s) first: {p.missing_providers.join(", ")}</div>}
              {p.missing_keys.length > 0 && <div className="sm warn">set in .env: <span className="mono">{p.missing_keys.join(", ")}</span></div>}
              <button type="button" className="btn sm primary" style={{ marginTop: 8 }} disabled={p.missing_providers.length > 0} onClick={() => apply(p.name)}>Apply</button>
            </div>))}</div>
          {applied && (typeof applied === "string"
            ? <Callout tone="danger" title="Not applied">{applied}</Callout>
            : <Callout tone={applied.complete ? "ok" : "warn"} title={`Applied ${applied.preset}: ${applied.stages} stages`}>
                {applied.complete ? "every required stage now has a usable model" : `still missing: ${applied.missing_stages.join(", ")}`}
                {applied.missing_keys.length > 0 && <> · set <span className="mono">{applied.missing_keys.join(", ")}</span> in .env and restart</>}
              </Callout>)}
        </Step>
        <Step n={4} title="First operator" done={Boolean(steps.operator)}>
          <div className="row" style={{ gap: 8 }}>
            <input className="input" aria-label="operator e-mail" placeholder="you@example.com" value={email} onChange={(e) => setEmail(e.target.value)} />
            <button type="button" className="btn primary" disabled={!email.includes("@")} onClick={operator}>Create operator</button>
          </div>
          {opMsg && <div className="sm" style={{ marginTop: 6 }}>{opMsg}</div>}
        </Step>
        <Step n={5} title={s?.git_host === "local" ? "Git host: local (bare repos, local pull requests)" : "GitHub App (pull requests)"} done={Boolean(steps.github_app)}>
          <p className="sm muted">Create your own GitHub App from <span className="mono">github-app-manifest.json</span>, then set <span className="mono">GITHUB_APP_ID</span>, <span className="mono">GITHUB_APP_NAME</span> (your App&apos;s slug, no default) and <span className="mono">GITHUB_APP_PRIVATE_KEY_FILE</span> in .env and restart. For offline / CI runs use the local git host: <span className="mono">SQ_GIT_HOST=local</span>.</p>
          {s?.git_host !== "local" && (s?.github_app_missing?.length ?? 0) > 0 && (
            <Callout tone="warn" title="Not set yet">set <span className="mono">{s!.github_app_missing!.join(", ")}</span> in .env and restart</Callout>)}
          {s?.git_host !== "local" && s?.github_hint && (
            <Callout tone="warn" title="No installation bound">install the App on your repositories, then run <span className="mono">docker compose exec agent {s.github_hint}</span> (without the flag it lists your App&apos;s installations)</Callout>)}
        </Step>
        <Card title="Anonymous usage counts (optional)" right={tel.data?.enabled ? <Badge tone="warn">on</Badge> : <Badge tone="ok">off</Badge>}>
          <p className="sm muted">Off by default. When on, once a day Squad sends a random install id, its version and a few counts
            (projects, operators, specs created / completed, PRs opened) to <span className="mono">SQ_TELEMETRY_ENDPOINT</span> — never code,
            names, prompts or keys. Details: <span className="mono">docs/telemetry.md</span>.</p>
          {tel.data && <>
            <div className="row" style={{ gap: 8 }}>
              <button type="button" className="btn sm" disabled={tel.data.source === "env"} onClick={() => toggleTelemetry(!tel.data!.enabled)}>
                {tel.data.enabled ? "Turn off" : "Turn on"}</button>
              {tel.data.source === "env" && <span className="sm warn">set by SQ_TELEMETRY in .env (the env wins)</span>}
              {!tel.data.endpoint_configured && <span className="sm muted">no endpoint set — nothing would be sent</span>}
            </div>
            <div className="sm muted" style={{ marginTop: 6 }}>Exactly what would be sent now:</div>
            <pre className="mono sm" aria-label="telemetry payload preview">{JSON.stringify(tel.data.preview, null, 2)}</pre>
          </>}
          {telMsg && <div className="sm danger">{telMsg}</div>}
        </Card>
      </div>
    </div>
  );
}
