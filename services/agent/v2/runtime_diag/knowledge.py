"""v2/runtime_diag/knowledge.py — framework-pitfall checklist the runtime
diagnoser retrieves (Phase 9, 2026-10-30).

GENERIC by construction: every entry describes a CLASS of front-end runtime bug
for a framework (Angular / React / Vue) — the observable signature, how to
CONFIRM it with a probe or a bisection, the usual minimal fix and how to write a
failing test for it. Nothing here names a customer, a repository, a route or a
component (tests/test_runtime_diag_knowledge.py pins that).

Retrieval: entries_for(framework, classes) → the entries to show the fixer, in
checklist order. Each class id matches hypotheses.CLASSES.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Pitfall:
    cls: str                 # hypothesis class id (hypotheses.CLASSES)
    framework: str           # angular | react | vue | any
    title: str
    signature: str           # what the runtime evidence looks like
    confirm: str             # the probe / bisection that CONFIRMS it
    fix: str                 # the usual minimal fix (generic)
    test: str                # how the failing test reproduces it
    not_this: str = ""       # evidence that rules it OUT
    tags: tuple = field(default_factory=tuple)


CHECKLIST: tuple = (
    # ── template compiled without its directives ───────────────────────────
    Pitfall(
        cls="template_scope_missing", framework="angular",
        title="Angular: the component's template is compiled without its directives (NgModule scope)",
        signature=("The page shows only the component's static text: no *ngIf / *ngFor branch ever "
                   "renders (neither loading nor data), even though the request succeeded. In a dev build "
                   "the framework warns that a structural directive or element is not a known property / "
                   "element in that component's template; production builds stay silent."),
        confirm=("Find every NgModule that declares the component and check that at least one of them is "
                 "actually loaded by the running app (the bootstrap module or a lazily loaded route "
                 "module, through its imports). A component declared only in a module that nothing "
                 "imports — or not declared at all — is compiled with an empty scope (JIT) / without the "
                 "directives (AOT warning). Standalone components need the directives in their own imports."),
        fix=("Make the component part of a module the app loads for that route: declare it in the "
             "(lazy) module whose routes render it — removing the declaration from the orphan module, a "
             "component may be declared in one module only — or import the declaring module there. For a "
             "standalone component, add the missing directive/module to its imports."),
        test=("Configure the test bed with the REAL route module that renders the component (not a "
              "hand-written test module that would hide the gap), navigate to the route and assert that a "
              "conditional block of the template renders. Red before, green after."),
        not_this="The framework renders the component's conditional blocks (e.g. a loading block appears).",
        tags=("ngmodule", "scope", "jit"),
    ),
    # ── view not refreshed although state changed ──────────────────────────
    Pitfall(
        cls="view_not_refreshed", framework="angular",
        title="Angular: the view is not re-checked after an async state change",
        signature=("The request succeeded and the component instance already holds the new state "
                   "(flags/data updated), but the DOM still shows the old state (e.g. a loading "
                   "text) and nothing is logged."),
        confirm=("1) Probe: read the component instance in a dev build and compare its fields with "
                 "the DOM. 2) Force a check of that one view from the outside — if the DOM then "
                 "renders the data, the state is right and only the refresh is missing. "
                 "3) Bisection: the framework skips a view during a global check when the view or "
                 "ANY ancestor on its render path (including components that host the router outlet "
                 "it is rendered in) uses a non-default change-detection strategy and was not marked "
                 "for check. Switch the strategies of the ancestors on the route chain to the "
                 "framework default in a diagnostic build: if the symptom disappears, the skip is "
                 "the mechanism."),
        fix=("Fix it in the component whose async callback mutates the state — not in the "
             "ancestors (their strategy is a deliberate performance choice other views rely on): "
             "after the mutation, tell the framework this view needs checking through the API of "
             "the injected change-detector reference (the call that flags the view and its "
             "ancestors for the next check, not a synchronous local check), or bind the state "
             "through an observable + async pipe / a signal so the framework tracks it."),
        test=("Component test that reproduces the PARENT conditions: host components with the same "
              "change-detection strategies as the real ancestors (root shell + parent that holds the "
              "router outlet), the real routes for the path, the real service with an HTTP testing "
              "backend; navigate, flush the response, run ONE application-level check (what a zone "
              "tick does) and assert the DOM shows the data / not the loading text. Red before the "
              "fix, green after."),
        not_this=("The component state itself still shows loading/empty after the response, or the "
                  "forced check does not change the DOM."),
        tags=("change-detection", "zone", "router-outlet"),
    ),
    Pitfall(
        cls="view_not_refreshed", framework="angular",
        title="Angular: state changed outside the framework's zone",
        signature=("The update happens in a callback the zone does not patch (third-party SDK, "
                   "websocket, a callback registered before bootstrap, runOutsideAngular); the DOM "
                   "catches up only after an unrelated click."),
        confirm=("Probe: the instance holds the new state; a forced check renders it; "
                 "NgZone.isInAngularZone() is false inside the callback."),
        fix="Re-enter the zone for the state update (NgZone.run) or flag the view for checking.",
        test="Trigger the callback outside the zone in a test and assert the DOM updates after one tick.",
        tags=("zone",),
    ),
    Pitfall(
        cls="view_not_refreshed", framework="react",
        title="React: state mutated in place / stale closure",
        signature=("The data arrived (network ok) but the component re-renders with the old value: "
                   "an object/array was mutated in place and passed to the setter (same reference), or "
                   "an effect/callback captured an old state value (stale closure, missing dependency)."),
        confirm=("Probe: read the hook state through the fiber and compare it with the DOM; check the "
                 "effect dependency array and whether the setter receives a new reference."),
        fix=("Pass a NEW object/array to the setter (spread/copy) or use the functional updater "
             "form; add the missing dependency instead of silencing the lint rule."),
        test="React Testing Library: render, resolve the mocked fetch, await the text with findBy*.",
        tags=("hooks", "closure"),
    ),
    Pitfall(
        cls="view_not_refreshed", framework="vue",
        title="Vue: reactivity lost",
        signature=("Data arrived but the template does not update: a property added to a reactive "
                   "object after creation (Vue 2), a destructured reactive value, or a ref replaced "
                   "by a plain value."),
        confirm="Probe: the component proxy holds the data but the binding is not reactive (no dep tracked).",
        fix="Assign through the reactive container (ref.value / reactive object / toRefs) instead of a copy.",
        test="@vue/test-utils: mount, resolve the request, await nextTick(), assert the DOM.",
        tags=("reactivity",),
    ),
    # ── async never settles ───────────────────────────────────────────────
    Pitfall(
        cls="async_never_settles", framework="angular",
        title="Angular/RxJS: the stream never completes, so completion-based state never changes",
        signature=("The request succeeded (the data may even be assigned), but a flag that is only "
                   "reset on completion (finalize / complete callback / toPromise/lastValueFrom) "
                   "never flips: the source is a Subject/BehaviorSubject/ReplaySubject, a store "
                   "selector, an interval or a merged long-lived stream that never completes."),
        confirm=("Probe: the component instance STILL holds the loading state after the response; a "
                 "forced check does not change the DOM (the state, not the refresh, is wrong). Read "
                 "the observable chain: which operator resets the flag and does the source ever "
                 "complete?"),
        fix=("Reset the flag where the value arrives (next) or bound the stream (take(1)/first()) "
             "when only one value is needed; keep teardown (unsubscribe/takeUntil) for long-lived "
             "streams."),
        test=("Unit/component test with the same long-lived source (a Subject that emits once and "
              "never completes); assert the DOM leaves the loading state after the emission."),
        not_this="The flag in the component instance is already reset (→ refresh problem instead).",
        tags=("rxjs", "observable"),
    ),
    Pitfall(
        cls="async_never_settles", framework="react",
        title="React: effect never resolves / request aborted on re-render",
        signature=("Loading state stays true: the effect's promise is never awaited, the cleanup "
                   "aborts the request on every re-render, or an error is swallowed without "
                   "resetting loading."),
        confirm="Probe: hook state loading=true after the response; network shows the call cancelled or done.",
        fix="Reset loading in finally; keep the request out of a re-render loop (stable deps).",
        test="Mock fetch, render, await the loading text to disappear.",
        tags=("hooks",),
    ),
    # ── data genuinely empty ──────────────────────────────────────────────
    Pitfall(
        cls="data_empty", framework="any",
        title="The API returned no data — the page shows exactly that",
        signature=("Network ok, the response body is empty (empty list, zero counts, null fields) and "
                   "the DOM is consistent with the component state."),
        confirm=("Probe: state == response == DOM. A forced check changes nothing. The front is "
                 "rendering correctly; the question moves to the data/back end (query, filters, "
                 "permissions, the record id used)."),
        fix=("Do NOT change front rendering code. Ask for / check the data source (the record id, "
             "a sample of the real response) or localize the back-end query."),
        test="None on the front; a back-end test only once the expected data is known.",
        tags=("data",),
    ),
    # ── wrong mapping / binding ───────────────────────────────────────────
    Pitfall(
        cls="binding_mismatch", framework="any",
        title="Template/renderer reads a different property than the data has",
        signature=("Response and component state hold the data under one name/shape; the template "
                   "binds another (case, nesting, array vs object), so the DOM shows blanks/zeros."),
        confirm=("Probe: the state holds the values; the identifiers the template reads are absent "
                 "in that state; a forced check changes nothing."),
        fix="Map the response to the shape the view reads (or bind the right property) in ONE place.",
        test="Render with the real response shape and assert the values appear in the DOM.",
        tags=("mapping",),
    ),
    # ── request problems ──────────────────────────────────────────────────
    Pitfall(
        cls="route_param_mismatch", framework="any",
        title="The request uses the wrong id (route param read from the wrong level / not yet set)",
        signature=("The expected request is sent with an empty/NaN/undefined id or a different id "
                   "than the URL, or is never sent."),
        confirm="Network log: compare the request URL with the page URL params.",
        fix=("Read the param from the route level that declares it (parent vs child) and react to "
             "param changes."),
        test="Navigate to a URL with the id and expect exactly one request with that id.",
        tags=("router",),
    ),
    Pitfall(
        cls="request_failed", framework="any",
        title="The request failed (4xx/5xx/CORS/timeout) and the error path does not render",
        signature="Network shows a failed request; the DOM never leaves loading or shows nothing.",
        confirm="Network log status + console; the error branch of the subscription/promise.",
        fix="Fix the request (URL/auth/CORS) and render an error state in the error branch.",
        test="Flush an error response and assert the error text.",
        tags=("http",),
    ),
    Pitfall(
        cls="request_never_sent", framework="any",
        title="The data request is never sent",
        signature="No request to the expected endpoint after navigation; the DOM stays in its initial state.",
        confirm=("Network log; check the lifecycle hook that should start it, guards/resolvers, and "
                 "conditions that skip it."),
        fix="Start the request in the right lifecycle hook / when its input becomes available.",
        test="Expect exactly one request after rendering the page.",
        tags=("lifecycle",),
    ),
    Pitfall(
        cls="js_error", framework="any",
        title="An exception breaks rendering",
        signature="Console shows an uncaught error during render or in the callback.",
        confirm="Console log with stack; reproduce the same payload in a test.",
        fix="Guard the failing expression / fix the data assumption that throws.",
        test="Render with the payload that throws and assert no error + the expected DOM.",
        tags=("exception",),
    ),
)


def entries_for(framework: str, classes) -> list:
    """Checklist entries for these classes on this framework (framework-specific
    first, then the 'any' entries), in checklist order. Unknown class → []."""
    fw = (framework or "").lower()
    want = [c for c in (classes or []) if c]
    out = []
    for c in want:
        out += [p for p in CHECKLIST if p.cls == c and p.framework == fw]
        out += [p for p in CHECKLIST if p.cls == c and p.framework == "any"]
    seen, uniq = set(), []
    for p in out:
        if id(p) not in seen:
            seen.add(id(p))
            uniq.append(p)
    return uniq


def render(entries: list, *, max_chars: int = 5000) -> str:
    """The checklist block shown to the fixer."""
    lines = []
    for p in entries:
        lines += [f"### {p.title}  [{p.cls}]",
                  f"- signature: {p.signature}",
                  f"- confirm: {p.confirm}",
                  f"- usual minimal fix: {p.fix}",
                  f"- failing test: {p.test}"]
        if p.not_this:
            lines.append(f"- rules it out: {p.not_this}")
        lines.append("")
    return "\n".join(lines)[:max_chars]


def overview(framework: str) -> str:
    """One line per class for this framework (used when no class is confirmed yet)."""
    fw = (framework or "").lower()
    rows = [p for p in CHECKLIST if p.framework in (fw, "any")]
    return "\n".join(f"- [{p.cls}] {p.title}: {p.signature}" for p in rows)


__all__ = ["Pitfall", "CHECKLIST", "entries_for", "render", "overview"]
