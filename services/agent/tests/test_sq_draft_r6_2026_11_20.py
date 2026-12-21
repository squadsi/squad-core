"""sq-draft r6 2026-11-20 — the rows the owner's tenant column points at are seeded; expect values read the
journey's saved variables; a refusal only an outside (payment) service could give is not checkable on the local copy.

1. spec_22aec792: POST /api/advisor/messages → 500 — MAS_B2B_ADV_Sessions.companyId has an FK to
   MAS_B2B_Subscription.Id and the owner's company 7 had no subscription row.
2. mainapp#7: "$[0].price": ["{extendPrice}"] was compared as the literal text, not the price saved one step
   earlier.
3. mainapp#7 BR-8: POST /v1/request-update with an invalid client secret expected a refusal; the refusal is the
   payment provider's, which the local copy does not have.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2.journey import gates, outbound, prestack, seed, walk  # noqa: E402


def _c(t, c, ty="int", n="YES", i=False):
    return {"t": t, "c": c, "ty": ty, "n": n, "d": None, "i": i}


def _schema(sub_fk=True):
    cols = [
        _c("AspNetUsers", "Id", "nvarchar", "NO"), _c("AspNetUsers", "userId", "int", "NO", True),
        _c("AspNetUsers", "Email", "nvarchar"), _c("AspNetUsers", "companyId"), _c("AspNetUsers", "groupId"),
        _c("MAS_B2B_Subscription", "Id", "int", "NO", True), _c("MAS_B2B_Subscription", "companyName", "nvarchar"),
        _c("MAS_B2B_Subscription", "startDate", "datetime2", "NO"),
        _c("MAS_B2B_ADV_Sessions", "Id", "int", "NO", True), _c("MAS_B2B_ADV_Sessions", "companyId", "int", "NO"),
        _c("MAS_B2B_ADV_Sessions", "userId", "int", "NO"),
        _c("MAS_DEF_Course", "Id", "int", "NO", True), _c("MAS_DEF_Course", "name", "nvarchar"),
        _c("MAS_DEF_Course", "price", "decimal"),
    ]
    pks = {"AspNetUsers": ["Id"], "MAS_B2B_Subscription": ["Id"], "MAS_B2B_ADV_Sessions": ["Id"], "MAS_DEF_Course": ["Id"]}
    fks = [{"t": "MAS_B2B_ADV_Sessions", "c": "userId", "rt": "AspNetUsers"}]
    if sub_fk:
        fks.append({"t": "MAS_B2B_ADV_Sessions", "c": "companyId", "rt": "MAS_B2B_Subscription"})
    return cols, pks, fks


ACTORS = {"owner": {"name": "admin"}, "member": {"name": "trainee"}}


def _plan(gates_, sub_fk=True):
    cols, pks, fks = _schema(sub_fk)
    return seed.plan("sqlserver", cols, pks, fks, actors=ACTORS, single_tenant=True, gates=gates_)


# ── 1. tenant parents ────────────────────────────────────────────────────────
def test_the_table_the_tenant_column_points_at_gets_the_owner_company_row():
    p = _plan({"tenant_cols": True, "tenant_parents": True})
    assert p["seed"]["tenant_parents"] == ["MAS_B2B_Subscription.Id=%d" % seed.TENANT_ID]
    ins = [s for s in p["statements"] if "INSERT INTO [MAS_B2B_Subscription]" in s]
    assert len(ins) == 1
    assert "SET IDENTITY_INSERT [MAS_B2B_Subscription] ON" in ins[0] and "VALUES (%d," % seed.TENANT_ID in ins[0]
    assert "[startDate]" in ins[0]          # a required column gets a value


def test_no_tenant_parent_without_the_fk_or_flag():
    assert "tenant_parents" not in _plan({"tenant_cols": True, "tenant_parents": True}, sub_fk=False)["seed"]
    p = _plan({"tenant_cols": True})
    assert "tenant_parents" not in p["seed"]
    assert not any("INSERT INTO [MAS_B2B_Subscription]" in s for s in p["statements"])


def test_user_table_is_never_a_tenant_parent():
    cols, pks, fks = _schema()
    fks.insert(0, {"t": "MAS_B2B_ADV_Sessions", "c": "companyId", "rt": "AspNetUsers"})
    fks.append({"t": "MAS_X", "c": "companyId", "rt": "MAS_B2B_Subscription"})       # same parent twice → once
    out = seed.tenant_parents(seed.tables_of(cols), pks, fks, {"owner_tenant_col": "companyId",
                                                                "owner_tenant_core": "company"}, skip=("AspNetUsers",))
    assert out == [{"table": "MAS_B2B_Subscription", "col": "Id"}]


# ── 2. expect values read saved variables ────────────────────────────────────
class _Ctx:
    seed: dict = {}
    used_vars = None
    back_log = ""

    def __init__(self, answers):
        self.answers = list(answers)

    def request(self, m, p, b=None, auth=True, *, app="", actor="owner"):
        return self.answers.pop(0)


def _row():
    return {"actor": "member", "ui_missing": [], "steps": []}


def test_expect_value_is_the_saved_variable(monkeypatch):
    env = {"seed": {}}
    ctx = _Ctx([(200, [{"id": 3, "price": 49.0}]), (200, [{"id": 3, "price": 49.0}])])
    a = walk.run_step({"kind": "api", "id": "a", "method": "GET", "path": "/v1/extend-prices",
                       "save": {"extendPrice": "$[0].price"}}, env, ctx, _row())
    assert a["ok"] and env["extendPrice"] == 49.0
    b = walk.run_step({"kind": "api", "id": "b", "method": "GET", "path": "/v1/extend-prices",
                       "expect": {"status": [200], "$[0].price": ["{extendPrice}"]}}, env, ctx, _row())
    assert b["ok"], b


def test_expect_numbers_compare_as_numbers_and_a_different_price_fails(monkeypatch):
    env = {"seed": {}, "p": 49}
    ok = walk.run_step({"kind": "api", "id": "b", "path": "/x", "expect": {"$.price": ["{p}"]}},
                       env, _Ctx([(200, {"price": "49.00"})]), _row())
    assert ok["ok"]
    bad = walk.run_step({"kind": "api", "id": "b", "path": "/x", "expect": {"$.price": ["{p}"]}},
                        env, _Ctx([(200, {"price": 199})]), _row())
    assert not bad["ok"] and "199" in bad["detail"]


# ── 3. a refusal only the payment provider could give ────────────────────────
STEP = {"kind": "api", "id": "BR-8", "method": "POST", "path": "/v1/request-update",
        "body": {"clientSecret": "invalid_secret"}, "expect": {"status": [400, 401, 404, 500]},
        "outbound": "updateExtendRequestAfterPayment → updateExtendRequest → StripeConfiguration"}


def test_expected_refusal_from_the_payment_provider_is_not_checkable(monkeypatch):
    r = walk.run_step(dict(STEP), {"seed": {}}, _Ctx([(200, {"success": True})]), _row())
    assert r["ok"] is True and r["unreachable"] and "outside service" in r["detail"]


def test_refusal_rules():
    assert outbound.refusal_reason(STEP, 200)
    assert not outbound.refusal_reason({**STEP, "outbound": ""}, 200)                     # no outside service
    assert not outbound.refusal_reason({**STEP, "expect": {"status": [200, 400]}}, 201)    # 2xx was acceptable
    assert not outbound.refusal_reason(STEP, 404)                                         # not a 2xx
    assert not outbound.refusal_reason({**STEP, "expect": {}}, 200)
