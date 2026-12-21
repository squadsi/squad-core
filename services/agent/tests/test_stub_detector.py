"""High-confidence stub / no-op detector (spec_3a0569, 2026-09-30).

Proves the Stripe webhook `log + return Task.CompletedTask` case is caught,
that a real persistence/notification impl of the SAME criterion passes (no
false positive), and that the detector is fail-open on garbage / non-effect
criteria.
"""
from __future__ import annotations

from v2.agents.stub_detector import (
    criterion_requires_effect,
    looks_like_stub,
)

# ── criterion_requires_effect ────────────────────────────────────────────────


def test_effect_verbs_recognised():
    assert criterion_requires_effect("record the subscription in the database")
    assert criterion_requires_effect("send an alert email to the admin")
    assert criterion_requires_effect("charge the customer on renewal")
    assert criterion_requires_effect("persist the webhook event")
    assert criterion_requires_effect("publish a SubscriptionCreated message")


def test_non_effect_criteria_are_out_of_scope():
    assert not criterion_requires_effect("the endpoint returns 200")
    assert not criterion_requires_effect("the signature is verified")
    assert not criterion_requires_effect("the UI shows a green badge")
    assert not criterion_requires_effect("")
    assert not criterion_requires_effect(None)  # type: ignore[arg-type]


# ── the reported bug: C# log + return Task.CompletedTask ─────────────────────

_CSHARP_STUB_DIFF = """diff --git a/Webhooks/StripeWebhookHandler.cs b/Webhooks/StripeWebhookHandler.cs
@@ -10,3 +10,6 @@ public class StripeWebhookHandler
+    public Task HandleSubscriptionCreated(Event stripeEvent)
+    {
+        _logger.LogInformation("Received subscription.created {Id}", stripeEvent.Id);
+        return Task.CompletedTask;
+    }
"""


def test_csharp_log_and_return_is_a_stub():
    reason = looks_like_stub(
        "record the subscription in the database", _CSHARP_STUB_DIFF)
    assert reason
    assert "no side effect" in reason or "logs and returns" in reason


def test_real_csharp_persistence_is_not_a_stub():
    real = """diff --git a/Webhooks/StripeWebhookHandler.cs b/Webhooks/StripeWebhookHandler.cs
@@ -10,3 +10,9 @@ public class StripeWebhookHandler
+    public async Task HandleSubscriptionCreated(Event stripeEvent)
+    {
+        _logger.LogInformation("Received subscription.created {Id}", stripeEvent.Id);
+        var sub = new Subscription { StripeId = stripeEvent.Id };
+        _db.Subscriptions.Add(sub);
+        await _db.SaveChangesAsync();
+    }
"""
    assert looks_like_stub(
        "record the subscription in the database", real) == ""


# ── Python equivalents ───────────────────────────────────────────────────────


def test_python_log_and_return_stub():
    diff = """diff --git a/webhooks.py b/webhooks.py
@@ -1,2 +1,4 @@
+def handle_subscription_created(event):
+    logger.info("got subscription.created %s", event.id)
+    return None
"""
    assert looks_like_stub("save the subscription record", diff)


def test_python_real_insert_passes():
    diff = """diff --git a/webhooks.py b/webhooks.py
@@ -1,2 +1,5 @@
+def handle_subscription_created(event):
+    logger.info("got subscription.created %s", event.id)
+    cursor.execute("INSERT INTO subscriptions (stripe_id) VALUES (%s)", (event.id,))
+    db.commit()
"""
    assert looks_like_stub("save the subscription record", diff) == ""


def test_notification_stub_and_real():
    stub = """@@ -1,1 +1,3 @@
+def alert_admin(event):
+    print("would alert admin")
+    return
"""
    assert looks_like_stub("send an alert to the admin", stub)
    real = """@@ -1,1 +1,3 @@
+def alert_admin(event):
+    ses.send_email(Source="x", Destination="y", Message=event)
+    return
"""
    assert looks_like_stub("send an alert to the admin", real) == ""


# ── explicit not-implemented markers ─────────────────────────────────────────


def test_not_implemented_markers_are_stubs():
    assert looks_like_stub(
        "persist the event",
        "@@ +1\n+    throw new NotImplementedException();")
    assert looks_like_stub(
        "record the payment",
        "@@ +1\n+    # TODO: actually write to the DB\n+    return None")
    assert looks_like_stub(
        "store the record",
        "@@ +1\n+    raise NotImplementedError()")


# ── fail-open / high-confidence discipline ───────────────────────────────────


def test_non_effect_criterion_never_flags_even_on_stub_body():
    # A logging-only body is fine when the criterion doesn't require an effect.
    assert looks_like_stub(
        "the signature is verified",
        "@@ +1\n+    logger.info('verified')\n+    return Task.CompletedTask") == ""


def test_empty_impl_is_not_a_stub():
    # No diff captured → can't tell → fail-open (not a stub).
    assert looks_like_stub("record the subscription", "") == ""
    assert looks_like_stub("record the subscription", "   ") == ""


def test_real_work_with_incidental_log_passes():
    # A real impl that also logs must NOT be flagged (imperfect ≠ stub).
    diff = """@@ +1
+    _logger.LogInformation("start");
+    await _repo.InsertAsync(sub);
+    _logger.LogInformation("done");
+    return Task.CompletedTask;
"""
    assert looks_like_stub("record the subscription", diff) == ""


def test_detector_never_raises_on_garbage():
    for bad in [None, 123, {"x": 1}, [], b"bytes"]:
        try:
            looks_like_stub("record", bad)  # type: ignore[arg-type]
        except Exception as e:  # pragma: no cover
            raise AssertionError(f"raised on {bad!r}: {e}")


# ── P1-d: the canonical CORRECT webhook / idempotency fix is NOT a stub ──────
# (2026-09-30 fable review — the payment-domain false positive). The standard
# dedup fix's ADDED lines look stubby (log + inert early-return) but the real
# change lives in the DELETED / conditional lines.


def test_guard_clause_dedup_fix_is_not_a_stub():
    # "if already processed: log + return early" — a guard-clause bail-out, not
    # an unconditional body no-op. Must NOT be flagged.
    diff = """diff --git a/webhooks.py b/webhooks.py
@@ -5,2 +5,5 @@ def handle_subscription_created(event):
+    if event.id in self._processed:
+        logger.info("duplicate %s, skipping", event.id)
+        return None
     self._save(event)
"""
    assert looks_like_stub("record the subscription", diff) == ""


def test_csharp_same_line_guard_is_not_a_stub():
    diff = """diff --git a/Webhooks/Handler.cs b/Webhooks/Handler.cs
@@ -10,1 +10,3 @@ public class Handler
+        if (_seen.Contains(evt.Id)) { _logger.LogInformation("dup"); return Task.CompletedTask; }
"""
    assert looks_like_stub("record the subscription", diff) == ""


def test_removal_fix_with_added_log_is_not_a_stub():
    # The correct fix deletes a duplicate charge and adds a log — substantive
    # DELETED lines mean this is a real edit, not a fresh log-and-return no-op.
    diff = """diff --git a/pay.py b/pay.py
@@ -3,4 +3,3 @@ def on_invoice(event):
-    stripe.Charge.create(amount=event.amount, customer=event.cust)
-    stripe.Charge.create(amount=event.amount, customer=event.cust)
+    logger.info("charge already captured for %s; not re-charging", event.id)
+    return None
"""
    assert looks_like_stub("charge the customer", diff) == ""


def test_new_handler_unconditional_log_return_is_still_a_stub():
    # The spec_3a0569 case: a WHOLE NEW handler, UNCONDITIONAL log + return,
    # ZERO deletions. Trips neither spare → still caught.
    diff = """diff --git a/Webhooks/StripeWebhookHandler.cs b/Webhooks/StripeWebhookHandler.cs
@@ -10,3 +10,6 @@ public class StripeWebhookHandler
+    public Task HandleSubscriptionCreated(Event stripeEvent)
+    {
+        _logger.LogInformation("Received subscription.created {Id}", stripeEvent.Id);
+        return Task.CompletedTask;
+    }
"""
    assert looks_like_stub("record the subscription in the database", diff)
