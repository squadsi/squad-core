"""test_projects_inventory_sweep — the whole Phase 2a pipeline on fakes:
tenant filter on EVERY atlas read, Jev via decide() with evidence, dead only
with 2 signals, budget guard, drain, persistence + status, job gating."""
from __future__ import annotations

import asyncio
import datetime as dt

import pytest

from atlas import tenant_reads as tr
from atlas.models import AtlasNode
from initiatives import inventory as inv
from initiatives import inventory_store as istore
from initiatives import store

T = "tenant_aca"
_ID = iter(range(1000, 100000))


def _n(pid, repo, kind, name, fp, line=None, body=None, attrs=None, sig=None):
    return AtlasNode(id=next(_ID), tenant_id=T, workspace_id="ws", project_id=pid,
                     repo_name=repo, kind=kind, name=name, file_path=fp, line_start=line,
                     signature=sig, attrs=attrs or {}, body_snippet=body,
                     indexed_at=dt.datetime(2026, 10, 24, tzinfo=dt.timezone.utc))


TAMARA = _n("p1", "acmev1", "class", "TamaraGateway",
            "ACA.Services/Services/TamaraGatewayService.cs", 17,
            body="public class TamaraGateway : ITamara", sig="class TamaraGateway : ITamara")
HOOK = _n("p1", "acmev1", "endpoint", "POST v1/payments/tamara-webhook",
          "ACA.API/Controllers/PaymentsController.cs", 40,
          attrs={"method": "POST", "path": "v1/payments/tamara-webhook"},
          sig="POST v1/payments/tamara-webhook -> TamaraWebhook")
TABLE = _n("p1", "acmev1", "db_table", "ACA_DEF_Tamara", "ACA.Data/Data/DataContext.cs",
           553, body="public DbSet<ACA_DEF_Tamara> ACA_DEF_Tamara { get; set; }")
STUB = _n("p2", "Website", "file", "src/app/views/stripe/stripe-element/stripe-element.component.html",
          "src/app/views/stripe/stripe-element/stripe-element.component.html", 1,
          body="<p>stripe-element works!</p>")
COUPON = _n("p2", "Website", "function", "applyCoupon", "src/app/coupon/coupon.component.ts", 9,
            body="applyCoupon(code) {}")
VENDOR = _n("p2", "Website", "file", "node_modules/stripe/index.js", "node_modules/stripe/index.js")
ORPHAN = _n("p9", "superagent", "class", "StripeThing", "x/Stripe.cs", 1)
CMD = _n("p1", "acmev1", "class", "DeletePaymobPaymentGatewayAPICommand",
          "ACA.API/Features/PaymentsFeatures/Commands/DeletePaymobPaymentGatewayAPICommand.cs", 6,
          body="public class DeletePaymobPaymentGatewayAPICommand : IRequest<bool>")
ORDERS_EP = _n("p1", "acmev1", "endpoint", "GET v1/orders/list",
               "ACA.API/Controllers/OrdersController.cs", 12,
               attrs={"method": "GET", "path": "v1/orders/list"})

REL = {"DeletePaymobPaymentGatewayAPICommand.cs": 0.97, "TamaraGatewayService.cs": 0.96, "PaymentsController.cs": 0.9, "DataContext.cs": 0.7,
       "stripe-element.component.html": 0.76, "OrdersController.cs": 0.3}
GIT = {"ACA.Services/Services/TamaraGatewayService.cs": "2026-10-13T00:00:00Z",
       "ACA.API/Features/PaymentsFeatures/Commands/DeletePaymobPaymentGatewayAPICommand.cs":
           "2025-04-17T00:00:00Z",
       "ACA.API/Controllers/PaymentsController.cs": "2026-09-01T00:00:00Z",
       "ACA.Data/Data/DataContext.cs": "2026-10-01T00:00:00Z",
       "src/app/views/stripe/stripe-element/stripe-element.component.html": "2023-12-24T00:00:00Z"}


class _R:
    def __init__(self, data):
        self.status_code, self._d = 200, data

    def json(self):
        return self._d


class FakeJev:
    def __init__(self):
        self.calls = []

    def decide(self, dtype, state, evidence, **kw):
        self.calls.append({"dtype": dtype, "state": state, "evidence": evidence, **kw})
        rel = next((v for k, v in REL.items() if k in state), 0.2)
        return {"outcome": "confident", "value": rel, "confidence": max(rel, 1 - rel),
                "verdict": "yes" if rel >= 0.5 else "no", "tokens_in": 900,
                "tokens_out": 200, "latency_ms": 110}


@pytest.fixture
def world(monkeypatch):
    seen = {"tenants": [], "persist": None, "status": None, "finish": None, "fail": None}

    def rec(t):
        seen["tenants"].append(t)

    def index_status(t):
        rec(t)
        return [{"workspace_id": "ws", "project_id": "p1", "repo_name": "acmev1",
                 "nodes": 100, "last_indexed": "2026-10-24T00:00:00+00:00"},
                {"workspace_id": "ws", "project_id": "p2", "repo_name": "Website", "nodes": 50,
                 "last_indexed": "2026-10-14T00:00:00+00:00"},
                {"workspace_id": "ws", "project_id": "p1", "repo_name": "<project>", "nodes": 1},
                {"workspace_id": "ws", "project_id": "p9", "repo_name": "superagent", "nodes": 9}]

    def sweep_nodes(t, *, terms, project_ids=None, **k):
        rec(t)
        assert "stripe" in terms and project_ids == ["p1", "p2"]
        return [n for n in (TAMARA, HOOK, TABLE, STUB, COUPON, VENDOR, ORPHAN, CMD)
                if n.project_id in project_ids]

    def eps_for_tables(t, ids, **k):
        rec(t)
        assert TABLE.id in ids
        return [(TABLE.id, "endpoint_reads_table", ORDERS_EP)]

    def file_symbols(t, *, keys, **k):
        rec(t)
        out = []
        for n in (TAMARA, HOOK, TABLE, STUB, ORDERS_EP, CMD):
            if (n.project_id, n.file_path) in set(keys):
                out.append({"id": n.id, "project_id": n.project_id, "repo_name": n.repo_name,
                            "kind": n.kind, "name": n.name, "file_path": n.file_path,
                            "line_start": n.line_start, "method": n.attrs.get("method"),
                            "path": n.attrs.get("path"), "http_calls": None, "lines": None})
        return out

    def link_counts(t, ids, *, direction="in", link_types=tr.LINK_TYPES_STRONG):
        rec(t)
        out = {}
        if "calls" in link_types and TAMARA.id in ids:
            out[TAMARA.id] = {"calls": 3}
        if "endpoint_reads_table" in link_types and TABLE.id in ids:
            out[TABLE.id] = {"endpoint_reads_table": 1}
        return out

    def name_refs(t, names, *, project_ids=None, **k):
        rec(t)
        if "DeletePaymobPaymentGatewayAPICommand" not in names:
            return {}
        return {"DeletePaymobPaymentGatewayAPICommand": {
            ("p1", "ACA.API/Controllers/PaymentsController.cs"),
            ("p1", "ACA.API/Features/PaymentsFeatures/Commands/DeletePaymobPaymentGatewayAPICommand.cs")}}

    def ep_index(t, **k):
        rec(t)
        return [{"project_id": "p1", "repo_name": "acmev1"}]

    for name, fn in (("tenant_index_status", index_status), ("tenant_sweep", sweep_nodes),
                     ("tenant_endpoints_for_tables", eps_for_tables),
                     ("tenant_file_symbols", file_symbols), ("tenant_link_counts", link_counts),
                     ("tenant_endpoint_index", ep_index),
                     ("tenant_name_references", name_refs),
                     ("tenant_route_index", lambda t, **k: (rec(t), [
                         {"project_id": "p2", "repo_name": "Website", "path": "checkout",
                          "file_path": "src/app/app-routing.module.ts"}])[1])):
        monkeypatch.setattr(tr, name, fn)
    ini = {"id": "ini_1", "tenant_id": T, "name": "Payments", "kind": "continuation",
           "status": "inventory", "goal": "online payments with Tamara",
           "charter_json": {"versions": [{"version": 1, "goal": "online payments",
                                          "scope_in": ["checkout"], "scope_out": ["coupons"]}]}}
    monkeypatch.setattr(store, "get", lambda t, i: (rec(t), ini)[1] if i == "ini_1" else None)
    monkeypatch.setattr(istore, "tenant_projects", lambda t: (rec(t), [
        {"id": "p1", "name": "Acme Backend V1", "repos": {"acmev1": "Aca/acmev1"}},
        {"id": "p2", "name": "Website", "repos": {"Website": "EM/Website"}}])[1])
    monkeypatch.setattr(istore, "contract_consumers", lambda t: (rec(t), [])[1])
    monkeypatch.setattr(istore, "start_run", lambda **k: (rec(k["tenant_id"]),
                                                          {"id": 7, "version": 2})[1])
    monkeypatch.setattr(istore, "get_run", lambda t, i, *a, **k: (rec(t), None)[1])
    monkeypatch.setattr(istore, "persist_links",
                        lambda **k: (rec(k["tenant_id"]), seen.__setitem__("persist", k),
                                     {"upserted": len(k["items"])})[2])
    monkeypatch.setattr(istore, "finish_run", lambda **k: (rec(k["tenant_id"]),
                                                           seen.__setitem__("finish", k)))
    monkeypatch.setattr(istore, "fail_run", lambda **k: seen.__setitem__("fail", k))
    monkeypatch.setattr(istore, "set_status", lambda t, i, **k: (rec(t), seen.__setitem__(
        "status", k), 1)[2])
    monkeypatch.setenv("SQ_PROJECTS_INV_GIT_SPACING_S", "0")
    return seen


def _git(url, token, params):
    if "path" not in params:
        return _R([{"sha": "h", "commit": {"committer": {"date": "2026-10-24T00:00:00Z"}}}])
    d = GIT.get(params["path"])
    return _R([{"sha": "s", "commit": {"committer": {"date": d}}}] if d else [])


def _run(jev=None, **kw):
    return inv.sweep(tenant_id=T, initiative_id="ini_1", trigger="eval",
                     git_token=lambda t, r: "tok", git_getter=_git, jev=jev or FakeJev(), **kw)


def _items(seen):
    return {i["file"].rsplit("/", 1)[-1]: i for i in seen["finish"]["report"]["items"]
            if i["level"] == "file"}


def test_full_sweep(world):
    jev = FakeJev()
    res = _run(jev)
    assert res["status"] == "done" and res["moved_to_review"] is True
    # tenant filter: every read/write got THIS tenant
    assert world["tenants"] and set(world["tenants"]) == {T}
    items = _items(world)
    # vendor excluded, orphan repo excluded, weak-only coupon dropped
    assert "index.js" not in items and "Stripe.cs" not in items and "coupon.component.ts" not in items
    assert world["finish"]["report"]["stats"]["orphan_index_repos"] == ["p9:superagent"]
    # endpoint→table link pulled in the orders endpoint as a candidate (judged not relevant)
    assert items["OrdersController.cs"]["relevance"] == 0.3
    assert "endpoint reads/writes: ACA_DEF_Tamara" in items["OrdersController.cs"]["evidence"]
    # Jev: one decide() per item, evidence never empty, typed seams, 0.5 threshold
    rel_calls = [c for c in jev.calls if c["dtype"] == "inventory_relevance"]
    assert len(rel_calls) == len(world["finish"]["report"]["items"])
    # Phase 2b: the role second opinion runs ONLY for the 0.5-0.85 band
    band = [i for i in world["finish"]["report"]["items"] if "relevance_first" in i]
    role_calls = [c for c in jev.calls if c["dtype"] == "inventory_role"]
    assert len(role_calls) == len(band) and all(c["seam"] == "inventory.role" for c in role_calls)
    assert all(0.5 <= i["relevance_first"] < 0.85 for i in band)
    for c in rel_calls:
        assert c["dtype"] == "inventory_relevance" and c["evidence"]
        assert c["seam"] in ("inventory.file", "inventory.symbol") and c["threshold"] == 0.5
        assert c["tenant_id"] == T and c["initiative_id"] == "ini_1"
    # health: never from Jev; dead has 2 independent sources
    assert items["TamaraGatewayService.cs"]["health"] == "working"     # fresh + callers
    assert items["PaymentsController.cs"]["health"] == "working"      # fresh + entry point
    assert items["DataContext.cs"]["health"] == "working"             # fresh + table used
    # a C# command with no usage edge but referenced by a controller is NOT dead
    cmd = items["DeletePaymobPaymentGatewayAPICommand.cs"]
    assert cmd["health"] == "partial" and cmd["reach"]["name_refs"] == 1
    assert "referenced_by_name" in {s["signal"] for s in cmd["signals"]}
    stub = items["stripe-element.component.html"]
    assert stub["health"] == "dead" and stub["dead_sources"] == 2
    assert {s["signal"] for s in stub["signals"]} >= {"git_stale", "unreachable", "name_marker"}
    # persisted = relevant items only; status inventory → inventory_review
    persisted = {i["file"].rsplit("/", 1)[-1] for i in world["persist"]["items"]}
    assert "OrdersController.cs" not in persisted and "TamaraGatewayService.cs" in persisted
    assert world["status"] == {"to": "inventory_review", "only_from": ("inventory",)}
    st = res["stats"]
    assert st["jev_calls"] == len(jev.calls) and st["tokens_in"] == 900 * len(jev.calls)
    assert st["git_calls"] >= 4 and st["duration_ms"] >= 0 and st["est_cost_usd_high"] > 0
    repos = world["finish"]["report"]["repos"]
    assert {r["repo_name"]: r["stale_index"] for r in repos} == {"acmev1": False,
                                                                 "Website": True}


def test_budget_guard_finishes_partial_with_unjudged(world, monkeypatch):
    monkeypatch.setenv("SQ_PROJECTS_INV_MAX_JEV_CALLS", "2")
    monkeypatch.setenv("SQ_PROJECTS_INV_JEV_THREADS", "1")
    jev = FakeJev()
    res = _run(jev)
    assert res["status"] == "partial" and len(jev.calls) == 2
    assert res["stats"]["budget_hit"] == "max_jev_calls"
    assert res["summary"]["unjudged"] >= 1


def test_jev_unavailable_means_unjudged_not_relevant(world):
    class Down(FakeJev):
        def decide(self, *a, **k):
            super().decide(*a, **k)
            return {"outcome": "unavailable", "value": None}
    res = _run(Down())
    assert res["summary"]["relevant_files"] == 0 and res["summary"]["judged"] == 0
    assert world["persist"]["items"] == []


def test_drain_interrupts_and_fails_the_run(world):
    with pytest.raises(inv.Interrupted):
        _run(stop=lambda: True)
    assert world["fail"]["run_id"] == 7


def test_blank_tenant_and_missing_project(world):
    with pytest.raises(ValueError):
        inv.sweep(tenant_id=" ", initiative_id="ini_1")
    with pytest.raises(ValueError):
        inv.sweep(tenant_id=T, initiative_id="nope")


def test_split_large_files_second_pass():
    from initiatives.inventory_terms import build_plan
    plan = build_plan(name="Payments", goal="online payments")
    syms = [{"id": i, "kind": "endpoint", "name": f"POST v1/tamara{i}", "line": i,
             "providers": ["tamara"], "signature": "", "snippet": ""} for i in range(50)]
    syms += [{"id": 99, "kind": "endpoint", "name": "GET v1/users", "line": 999,
              "providers": [], "signature": "", "snippet": ""},
             {"id": 98, "kind": "endpoint", "name": "POST v1/stripe-webhook", "line": 2000,
              "providers": ["stripe"], "signature": "", "snippet": ""}]
    item = {"key": "k", "project_id": "p", "repo": "v1API", "repo_label": "v1API",
            "file": "MAS.APII/Controllers/API.cs", "symbols": syms, "providers": ["tamara"],
            "role": "integration"}
    out = inv.split_large([item], {("p", "MAS.APII/Controllers/API.cs"): {"symbols": 91}}, plan)
    assert len(out) == 30 and all(o["level"] == "symbol" and o["parent_key"] == "k" for o in out)
    assert all("users" not in o["item_name"] for o in out)
    assert out[0]["item_name"] == "POST v1/stripe-webhook"   # webhook + provider first
    assert inv.split_large([item], {("p", "MAS.APII/Controllers/API.cs"): {"symbols": 3}},
                           plan) == []


def test_schedule_is_gated_and_idempotent(monkeypatch):
    from initiatives import flag
    from job_queue import durable as dq
    calls = []
    monkeypatch.setattr(dq, "generation_key", lambda p: p + "#0")
    monkeypatch.setattr(dq, "enqueue", lambda *a, **k: calls.append((a, k)) or {"id": "aj_1"})
    monkeypatch.setattr(flag, "is_active", lambda t: False)
    assert inv.schedule(tenant_id=T, initiative_id="ini_1") is None and calls == []
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    assert inv.schedule(tenant_id=T, initiative_id="ini_1", trigger="bogus")["id"] == "aj_1"
    (a, k), = calls
    assert a[0] == "initiative.inventory" and a[1]["trigger"] == "manual"
    assert k["idempotency_key"] == "initiative.inventory:ini_1#0" and k["tenant_id"] == T

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(dq, "enqueue", boom)
    assert inv.schedule(tenant_id=T, initiative_id="ini_1") is None  # never raises


class _Ctx:
    def __init__(self, payload):
        self.payload = payload
        self.stopping = asyncio.Event()


def test_job_handler_gating(monkeypatch):
    from initiatives import flag
    from job_queue.durable_runner import PermanentJobError
    ran = []
    monkeypatch.setattr(inv, "sweep", lambda **k: ran.append(k) or {"summary": {}})
    monkeypatch.setattr(flag, "is_active", lambda t: False)
    asyncio.run(inv.run({"id": "j"}, _Ctx({"tenant_id": T, "initiative_id": "ini_1"})))
    assert ran == []
    with pytest.raises(PermanentJobError):
        asyncio.run(inv.run({"id": "j"}, _Ctx({"tenant_id": ""})))
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    sent = []

    async def fake_notify(t, i, r):
        sent.append((t, i))
    monkeypatch.setattr(inv, "notify_ready", fake_notify)
    asyncio.run(inv.run({"id": "j"}, _Ctx({"tenant_id": T, "initiative_id": "ini_1",
                                            "trigger": "eval"})))
    assert ran and ran[0]["tenant_id"] == T and sent == []          # eval: no message
    asyncio.run(inv.run({"id": "j"}, _Ctx({"tenant_id": T, "initiative_id": "ini_1",
                                            "trigger": "auto"})))
    assert sent == [(T, "ini_1")]


def test_job_handler_drain(monkeypatch):
    from initiatives import flag
    from job_queue.durable_runner import JobInterrupted
    monkeypatch.setattr(flag, "is_active", lambda t: True)

    def slow(**k):
        import time
        while not k["stop"]():
            time.sleep(0.01)
        raise inv.Interrupted("drain")
    monkeypatch.setattr(inv, "sweep", slow)
    ctx = _Ctx({"tenant_id": T, "initiative_id": "ini_1"})

    async def go():
        async def later():
            await asyncio.sleep(0.05)
            ctx.stopping.set()
        asyncio.ensure_future(later())
        await inv.run({"id": "j"}, ctx)
    with pytest.raises(JobInterrupted):
        asyncio.run(go())


def test_budget_class():
    b = inv.Budget(max_jev_calls=10, max_tokens=1000, max_seconds=60)
    assert b.take_jev()
    b.record({"tokens_in": 800, "tokens_out": 300, "latency_ms": 100, "outcome": "confident"})
    assert not b.take_jev() and b.hit == "max_tokens"
    s = b.stats()
    assert s["jev_calls"] == 1 and s["jev_latency_p50_ms"] == 100 and s["budget_hit"] == "max_tokens"


def test_template_reachability_comes_from_its_component_class():
    assert inv.sibling_code_file("src/app/x/pay.component.html") == "src/app/x/pay.component.ts"
    assert inv.sibling_code_file("src/app/x/pay.service.ts") == ""
    fi = {("p", "src/app/x/pay.component.html"): {"ids": [1]},
          ("p", "src/app/x/pay.component.ts"): {"ids": [2, 3]}}
    it = {"level": "file", "project_id": "p", "file": "src/app/x/pay.component.html"}
    assert inv.reach_ids(it, fi) == [1, 2, 3]
    assert inv.reach_ids({"level": "symbol", "atlas_ids": [7]}, fi) == [7]


def test_ref_names_classes_and_module_stems():
    assert inv.ref_names({"file": "Cmd/DeleteTapCommand.cs",
                          "symbols": [{"kind": "class", "name": "DeleteTapCommand"},
                                      {"kind": "function", "name": "Handle"}]}) == ["DeleteTapCommand"]
    assert inv.ref_names({"file": "acme/Views/gateway_view.py", "symbols": []}) == ["gateway_view"]
    assert inv.ref_names({"file": "src/app/pay/paymob/paymob.component.html", "symbols": []}) == [
        "app/pay", "pay/paymob", "paymob.component"]
    assert "ui-kits/payment" in inv.ref_names(
        {"file": "src/app/shared/components/ui-kits/payment/x/x.component.ts", "symbols": []})
    assert inv.ref_names({"file": "src/app/urls.py", "symbols": []}) == []   # generic stem


def test_route_match_for_lazy_loaded_pages():
    routes = [{"project_id": "p2", "path": "checkout", "file_path": "src/app/app-routing.module.ts"},
              {"project_id": "p9", "path": "stripe", "file_path": "x"}]
    it = {"project_id": "p2", "file": "src/app/views/checkout/checkout.component.html"}
    assert "checkout" in inv.route_hit(it, routes)
    assert inv.route_hit({"project_id": "p2", "file": "src/app/views/stripe/stripe.module.ts"},
                         routes) == ""                      # other repo's route
    assert inv.route_hit({"project_id": "p2", "file": "src/app/shared/x.ts"}, routes) == ""


def test_newer_commit():
    a, b = {"date": "2025-01-01T00:00:00Z"}, {"date": "2026-10-01T00:00:00Z"}
    assert inv.newer_commit(a, b) is b and inv.newer_commit(b, a) is b
    assert inv.newer_commit({"missing": True}, b) is b and inv.newer_commit(None, None) is None
