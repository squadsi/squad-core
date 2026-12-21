"""test_projects_inventory_conflicts — the 5 conflict rules (pilot findings)."""
from __future__ import annotations

from initiatives import inventory_conflicts as c


def _it(repo, file, role="integration", providers=(), symbols=(), key=None, rel=0.95):
    return {"key": key or f"{repo}:{file}", "level": "file", "repo": repo, "file": file,
            "role": role, "providers": list(providers), "symbols": list(symbols),
            "relevance": rel}


def _ep(name, line, providers=()):
    return {"kind": "endpoint", "name": name, "line": line, "providers": list(providers)}


def test_three_stripe_webhook_receivers_acme():
    items = [
        _it("acmev1", "ACA.API/Controllers/FunnelPaymentsController.cs", "webhook",
            ["stripe"], [_ep("POST v1/funnel-payments/stripe-webhook", 402, ["stripe"])]),
        _it("sso", "Controllers/StripeWebhookController.cs", "webhook", ["stripe"],
            [_ep("POST v1/payments/stripe-webhook", 28, ["stripe"])]),
        _it("v2", "acme/urls.py", "integration", ["stripe"],
            [_ep("POST /v1/email/billing/webhook/stripe/", 433, ["stripe"])]),
        _it("acmeapp", "src/app/x/stripe.component.ts", "checkout_ui", ["stripe"]),
    ]
    out, _ = c.find(items, {"acmev1", "sso", "v2"})
    hook = [x for x in out if x["rule"] == "multiple_webhook_receivers"]
    assert len(hook) == 1 and hook[0]["provider"] == "stripe"
    assert hook[0]["repos"] == ["acmev1", "sso", "v2"] and len(hook[0]["places"]) == 3
    assert any("FunnelPaymentsController.cs:402" in p for p in hook[0]["places"])
    dup = [x for x in out if x["rule"] == "duplicate_implementation"]
    assert dup and dup[0]["repos"] == ["acmev1", "sso", "v2"]  # front-end not counted


def test_single_receiver_is_not_a_conflict():
    items = [_it("v1API", "API.cs", "integration", ["tamara"],
                 [_ep("POST v1/tamara-callback", 3657, ["tamara"])])]
    out, _ = c.find(items, {"v1API"})
    assert not [x for x in out if x["rule"] in ("multiple_webhook_receivers",
                                                 "duplicate_implementation")]


def test_cloned_payment_services_across_repos():
    syms = [{"kind": "class", "name": "PaymentService", "line": 5},
            {"kind": "function", "name": "createIntent", "line": 20}]
    items = [_it("Studyportal", "src/app/core/services/payment/payment.service.ts",
                 symbols=syms),
             _it("b2bmanagementpanel", "src/app/core/services/payment/payment.service.ts",
                 symbols=syms)]
    syms2 = [{"kind": "class", "name": "CartService", "line": 5},
             {"kind": "function", "name": "addItem", "line": 9}]
    items += [_it("Studyportal", "src/app/core/services/cart/cart.service.ts", symbols=syms2),
              _it("b2bmanagementpanel", "src/app/core/services/cart/cart.service.ts",
                  symbols=syms2)]
    out, _ = c.find(items, set())
    cl = [x for x in out if x["rule"] == "cloned_code"]
    assert len(cl) == 1 and cl[0]["repos"] == ["Studyportal", "b2bmanagementpanel"]
    assert cl[0]["files"] == 2 and len(cl[0]["places"]) == 4      # grouped per repo pair


def test_settings_in_two_backends():
    items = [_it("acmev1", "Controllers/PaymentsController.cs", "integration", ["tap"],
                 [_ep("POST v1/payments/tap-payment-gateway-api", 700)]),
             _it("v2", "acme/Views/gateway_view.py", "admin_config", ["paymob"]),
             _it("acmeapp", "src/app/views/admin/linktree/link-form.component.ts",
                 "admin_config")]
    out, _ = c.find(items, {"acmev1", "v2"})
    assert [x["repos"] for x in out if x["rule"] == "settings_two_backends"] == [
        ["acmev1", "v2"]]


def test_versions_coexist_and_older_are_superseded():
    v1 = _it("acmev1", "Cmd/RequestTamaraCommand.cs", key="k1",
             symbols=[{"kind": "class", "name": "RequestTamaraCommand", "line": 8}])
    v3 = _it("acmev1", "Cmd/RequestTamaraV3Command.cs", key="k3",
             symbols=[{"kind": "class", "name": "RequestTamaraV3Command", "line": 8}])
    other = _it("acmev1", "Cmd/ApproveCommand.cs", key="k9",
                symbols=[{"kind": "class", "name": "ApproveCommand", "line": 3}])
    out, sup = c.find([v1, v3, other], {"acmev1"})
    mv = [x for x in out if x["rule"] == "multiple_versions"]
    assert mv and mv[0]["versions"] == [1, 3] and sup == {"k1"}


def test_second_pass_endpoints_count_for_webhooks_only():
    big = dict(_it("v2", "acme/urls.py", "integration", ["stripe"],
                   [_ep("POST /v1/email/billing/webhook/stripe/", 433, ["stripe"])]),
               level="symbol", item_kind="endpoint", line=433)
    sso = _it("sso", "Controllers/StripeWebhookController.cs", "webhook", ["stripe"],
              [_ep("POST v1/payments/stripe-webhook", 28, ["stripe"])])
    out, _ = c.find([big, sso], {"v2", "sso"})
    assert [x["rule"] for x in out] == ["multiple_webhook_receivers"]
    assert any("urls.py:433" in p for p in out[0]["places"])


def test_duplicate_needs_confident_server_side_code_in_backends():
    weak = _it("acmeAI", "Services/FunnelBlockTools.cs", providers=["stripe"], rel=0.6)
    front = _it("acmeapp", "src/app/views/x/stripe.service.ts", providers=["stripe"])
    v1 = _it("acmev1", "Services/StripeService.cs", providers=["stripe"])
    out, _ = c.find([weak, front, v1], {"acmeAI", "acmeapp", "acmev1"})
    assert not [x for x in out if x["rule"] == "duplicate_implementation"]
    assert c.is_server_file("acmeapp/server.ts") and not c.is_server_file(
        "src/app/views/x/stripe.service.ts")


def test_webhook_of_another_kind_in_a_big_route_file_is_not_a_provider_receiver():
    sns = dict(_it("v2", "email_service/urls.py", "integration", ["stripe"],
                   [{"kind": "endpoint", "name": "POST /v1/email/webhook/sns", "line": 22,
                     "providers": []}]),
               level="symbol", item_kind="endpoint", line=22)
    sso = _it("sso", "Controllers/StripeWebhookController.cs", "webhook", ["stripe"],
              [_ep("POST v1/payments/stripe-webhook", 28, [])])   # dedicated controller
    out, _ = c.find([sns, sso], {"v2", "sso"})
    assert not [x for x in out if x["rule"] == "multiple_webhook_receivers"]
