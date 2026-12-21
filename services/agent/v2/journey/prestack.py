"""sq-draft r5 2026-11-20 — what the seed WILL do, told to the journey writer before the stack exists; the member's
screens that live in an app the local copy does not build.

1. journey-prestack-facts (default on): on CodeBuild the journeys are written BEFORE the stack starts from a
   fixed seed summary (run._derive). spec_22aec792's writer therefore never heard that the seeded owner passes the
   access gates (its company is put in Advisor:AllowedCompanyIds, it holds the module permissions — sq-draft r4)
   and kept expecting the owner to be refused. summary(plan) reads the plan's seed_gates (the same dict the seed
   reads on the build box) and names those facts — owner_access, linked priced records, the member's records —
   in the pre-stack summary.
2. journey-member-records (default on): mainapp#7 read GET /v1/usr_courses/12 → 204: the seeded member had no
   enrollment. seed._member_records writes the member's enrollment rows (one product EXPIRED, one active) and its
   department / unit; plan_gates() switches it on in the plan.
3. journey-unbuilt-front (default on): the PR changed screens of an app the stack does not build (mainapp =
   Flutter); the writer sent the member to Panel /extensions (the admin front) → «redirected to /home». The writer
   is told which apps are not built; a member's screen step is reported «front not built», never failed.

Stdlib only at import time (shipped to the CodeBuild box with the rest of v2/journey).
"""
import os
import sys
from typing import Optional

NOT_BUILT = "front not built"

_APP_KINDS = (((".dart",), ("pubspec.yaml",), "Flutter app"),
              ((".swift",), ("Podfile",), "iOS app"),
              ((".kt",), ("build.gradle", "build.gradle.kts"), "Android app"),
              ((".tsx", ".jsx", ".vue", ".svelte", ".component.ts", ".component.html"), ("angular.json",), "web front"))


def debug(msg: str) -> None:
    sys.stderr.write("prestack: %s\n" % msg)


def flag_on(flag: str, tenant_id: str = "") -> bool:
    """env > feature_flags row > on. The flag store is absent on the CodeBuild box → env / on."""
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        v = env_or_flag(flag, "on", tenant_id=tenant_id or None)
    except Exception:  # noqa: BLE001 — flag store absent → the environment / default
        debug("flag store unavailable (%s)" % sys.exc_info()[0].__name__)
        v = os.getenv(flag, "on")
    return str(v or "on").strip().lower() not in ("0", "off", "false", "no")


# ── 1. the pre-stack seed summary ─────────────────────────────────────────────
def summary(seed_gates: Optional[dict], member: Optional[dict], *, tenant_id: int = 7) -> dict:
    """PURE. The facts the seed will make true, for the summary the journey writer reads BEFORE the stack starts
    (same keys as run.ctx_for's after-stack summary). {} when the plan has no seed_gates (gates off)."""
    g = seed_gates if isinstance(seed_gates, dict) else {}
    if not g:
        return {}
    out: dict = {}
    bits = []
    if g.get("allow_lists"):
        bits.append("the owner's tenant / company (id %s) IS in the allow-list(s) %s"
                    % (tenant_id, ", ".join(str(k) for k in list(g["allow_lists"])[:6])))
    if (g.get("grants") or {}).get("names"):
        bits.append("the owner holds every module permission the code checks; the member holds none")
    if bits:
        out["owner_access"] = "; ".join(bits)
    if g.get("linked_prices", True):
        out["linked"] = ("when the schema links priced records to a product (e.g. the extension packages of a course), "
                         "each seeded product has one linked priced record (price 49) — read them for THAT product id")
    if g.get("member_records") and member is not None:
        out["member_records"] = (
            "the member is enrolled in one seeded product whose access has EXPIRED (its end / until date 30 days ago) "
            "= {seed.member_expired_product_id}, and in one still active = {seed.member_active_product_id} (rows of "
            "the schema's enrollment table); the member belongs to a seeded department / unit of the tenant")
    return out


def base_summary(member: Optional[dict], seed_gates: Optional[dict]) -> Optional[dict]:
    """PURE. The pre-stack (CodeBuild) seed summary: the fixed seed ids, the member, + summary() facts (sq-draft r5).
    None when there is neither a member nor a fact (spec.derive then uses its own default — as before)."""
    facts = summary(seed_gates, member)
    if not member and not facts:
        return None
    out = {"tenant_id": 7, "user_id": 11, "product_ids": [501, 502], "products": "two products with paid prices (49, 199)"}
    if member:
        out.update(member_user_id=member.get("user_id"), member_role=member.get("role"))
    return {**out, **facts}


def extend_reach(reach: dict, changes: Optional[list], recipe: Optional[dict], plan: dict) -> dict:
    """reach + unbuilt_fronts + the plan's seed_gates."""
    reach["unbuilt_fronts"] = unbuilt_fronts(changes, recipe)
    reach["seed_gates"] = (plan or {}).get("seed_gates") or {}
    return reach


def records_line(sd: dict) -> str:
    """PURE. After-stack line for the member's seeded enrollments."""
    recs = [x for x in (sd or {}).get("member_records") or [] if isinstance(x, dict)]
    if not recs:
        return ""
    parts = ["product %s %s (%s)" % (x.get("product"), "EXPIRED" if x.get("state") == "expired" else "active",
                                     x.get("table")) for x in recs[:6]]
    unit = ((sd.get("member") or {}).get("unit") or {})
    return ("the member is enrolled: " + "; ".join(parts)
            + " — {seed.member_expired_product_id} / {seed.member_active_product_id}"
            + (f"; the member belongs to {unit.get('table')} {unit.get('id')}" if unit else ""))


def plan_gates(seed_gates: dict, tenant_id: str = "") -> dict:
    """seed_gates + member_records when journey-member-records is on (the seed on the build box reads it)."""
    seed_gates["member_records"] = True
    seed_gates["tenant_parents"] = True
    return seed_gates


# ── 3. apps the stack does not build ─────────────────────────────────────────
def unbuilt_fronts(changes: Optional[list], recipe: Optional[dict]) -> list:
    """PURE. [{"repo", "kind"}] — repos THIS change touches whose screens the local stack does not build (not the
    recipe's front / back / a started service) and that hold app code (Flutter / iOS / Android / web front)."""
    recipe = recipe or {}
    built = {str((recipe.get("front") or {}).get("repo") or ""), str((recipe.get("back") or {}).get("repo") or "")}
    built |= {n for n, i in (recipe.get("repos") or {}).items() if (i or {}).get("kind") == "back"}
    out: list = []
    for c in changes or []:
        short = str((c or {}).get("repo") or "").split("/")[-1]
        if not short or short in built or any(x["repo"] == short for x in out):
            continue
        paths = [str(f.get("path") or "") for f in (c.get("files") or []) if f.get("status") != "removed"]
        for exts, markers, kind in _APP_KINDS:
            if any(p.endswith(exts) or os.path.basename(p) in markers for p in paths):
                out.append({"repo": short, "kind": kind, "labels": _labels(c)})
                break
    return out


def _labels(change: dict) -> list:
    """The visible texts THIS repo's diff adds (rule_ui.added_labels) — a ui step that looks for one of them looks
    for a screen of this (not built) app, whoever the actor is (spec_22aec792: «+ محادثة جديدة» of Studyportal)."""
    try:
        from v2.journey import rule_ui  # noqa: PLC0415
        return [str(x.get("text") or "").strip() for x in rule_ui.added_labels([change]) if str(x.get("text") or "").strip()][:60]
    except Exception:  # noqa: BLE001 — labels are a hint; none = member-only marking
        debug("added labels unavailable (%s)" % sys.exc_info()[0].__name__)
        return []


def _looks_for(step: dict, labels: list) -> bool:
    """PURE. The ui step's fields (keys or hints) name a label the unbuilt app's diff adds."""
    want = {str(x).strip() for x in labels or [] if len(str(x).strip()) >= 3}
    if not want:
        return False
    names = []
    for k, hs in (step.get("fields") or {}).items():
        names.append(str(k))
        names += [str(h) for h in (hs if isinstance(hs, list) else [hs]) if h]
    return any(n.strip() in want or any(w in n for w in want) for n in names)


def mark_unbuilt(spec_doc: dict, unbuilt: Optional[list]) -> dict:
    """PURE. With an app the stack does not build: a MEMBER's screen step (ui step) — or any ui step whose "front"
    names that app — is marked front_not_built (the walk reports it, never fails it); a member's API call keeps its
    call but drops the ui page (that page is the built ADMIN front's, not the member's app)."""
    if not unbuilt or not isinstance(spec_doc, dict) or not isinstance(spec_doc.get("journeys"), list):
        return spec_doc
    names = {u["repo"]: u for u in unbuilt}
    first = unbuilt[0]
    js = []
    for j in spec_doc["journeys"]:
        if not isinstance(j, dict):
            js.append(j)
            continue
        member = j.get("actor") == "member"
        steps = []
        for s in j.get("steps") or []:
            if not isinstance(s, dict):
                steps.append(s)
                continue
            fr = names.get(str(s.get("front") or "")) or next(
                (u for u in unbuilt if s.get("kind") == "ui" and _looks_for(s, u.get("labels") or [])), None)
            if s.get("kind") == "ui" and (fr or member):
                u = fr or first
                s = {**s, "front_not_built": f"{u['repo']} ({u['kind']})"}
            elif s.get("kind") == "api" and member and isinstance(s.get("ui"), dict):
                s = {k: v for k, v in s.items() if k != "ui"}
            steps.append(s)
        js.append({**j, "steps": steps})
    return {**spec_doc, "journeys": js}


def not_built_detail(step: dict, page: str) -> str:
    return (f"{NOT_BUILT}: page {page or '(screen)'} lives in {step.get('front_not_built')}, which the local copy "
            "does not build — this part is proved by the API calls that screen makes")


RULE = ("- \"unbuilt_fronts\" lists apps whose screens THIS change touches but the local copy does NOT build (e.g. a "
        "Flutter mobile app). Those screens are the MEMBER's: never open a page of the built front (\"front_pages\" — "
        "the owner's admin front) for them; prove them with the API calls those screens make (changed_routes), with the "
        "member actor. A \"ui\" step for such a screen carries \"front\": \"<that app>\" — the runner reports it \"front "
        "not built\". An owner step on the built front stays as it is.\n"
        "- A route whose path takes another user's id (e.g. /…/{seed.member_user_id}) is an admin / manager read: the "
        "member reads its OWN records through routes without a user id; when no such route is listed, read the member's "
        "records with the owner. The member's seeded records are what \"seed\".\"member_records\" lists.\n")


__all__ = ["summary", "base_summary", "extend_reach", "records_line", "plan_gates", "unbuilt_fronts", "mark_unbuilt", "not_built_detail", "flag_on", "NOT_BUILT", "RULE"]
