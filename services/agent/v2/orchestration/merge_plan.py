"""v2/orchestration/merge_plan.py — every request with more than one PR states its
merge + deploy order (merge-deploy-order, default on; Alex's Squad fix plan #7,
2026-11-16).

The incident (Acme funnels, out/forensic-squad-vs-manual-templates-2026-11-15.md
"Merge safety"): Squad shipped cross-repo PR pairs (acmev1#123 + acmeapp#108)
with no word on which to merge first or that the backend must be deployed before the
app PR goes live. The only order Squad ever stated came from the contract engine
(v2/contracts/merge_order.py), and only when a locked contract's producer diff
registers the route. Stacked PRs (a PR whose base is another open PR's branch:
acmev1#135 on #134, acmeapp#122 on #121) were never explained at all.

The rule (PURE build): one ordered list of steps «merge X» / «deploy service S»,
derived from the request's own dependencies:
  * stacking  — a PR whose base branch is another PR's head branch (same repo) comes
                after it (Squad retargets it automatically once the lower one is merged —
                v2/orchestration/stacked_prs.py);
  * contract  — a consumer PR that calls an endpoint the producer PR adds
                (contract-engine pairs, box["merge_order"]);
  * migration — a PR that carries a database migration comes before the rest;
  * plan deps — a step that depends on another step (spec_gen depends_on_todos);
  * fallback  — server side before client side when nothing else links the two.
A cross-repo dependency adds «deploy <service>» between the producer's merge and the
consumer's merge. PRs with no dependency at all are stated as «any order».

Rendered in the ONE result card (English source; slots for a non-English reader,
rendered once by the language layer) and as a replaceable section in every PR body
(markers).
before. Never raises.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.merge_plan")

_OFF = ("0", "off", "false", "no")
SECTION_START = "<!-- sq:merge-plan:start -->"
SECTION_END = "<!-- sq:merge-plan:end -->"
_SECTION_RX = re.compile(re.escape(SECTION_START) + r"[\s\S]*?" + re.escape(SECTION_END) + r"\n?")
_PR_RE = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")

STACK, CONTRACT, MIGRATION, PLAN, SIDE = "stack", "contract", "migration", "plan", "side"
SCHEMA = "schema"
_PRIORITY = (STACK, CONTRACT, SCHEMA, MIGRATION, PLAN, SIDE)

_MIG_RX = re.compile(
    r"(^|/)(migrations?|alembic/versions|db/migrate|prisma/migrations|flyway|liquibase)/"
    r"|\.sql$|ModelSnapshot\.cs$", re.I)
_CLIENT_RX = re.compile(r"\.(tsx|jsx|vue|svelte|html|scss|css|less)$|\.component\.ts$|(^|/)src/app/|"
                        r"(^|/)(pages|components|public)/", re.I)
_SERVER_RX = re.compile(r"\.(cs|py|go|java|kt|rb|php|rs)$|(^|/)(controllers?|routes?|api|services?|"
                        r"handlers?|server)/", re.I)


def enabled(tenant_id: str = "") -> bool:
    """env > feature_flags row (tenant > global) > on."""
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store down → the default (on)
        _log.debug("merge_plan.flag_read_failed", error=type(e).__name__)
        return True


# merge-order-caller-server (owner 2026-11-19, Advisor superagent#57 · v1API#452 · Studyportal#256):
# the card said «merge v1API#452 first, then superagent#57 (v1API#452 has a database migration), then
# Studyportal#256 after deploying Super Agent». Truth: v1API#452 CALLS superagent's POST /api/advisor/chat
# (the server must be merged + deployed first) and Studyportal#256 calls v1API. Roots: (1) a migration in
# one repo was made a reason to order every OTHER repo («v1API#452 carries a database migration, so it
# ships first» on superagent#57's line); (2) the server/client fallback ran even when the known call
# graph already linked the two PRs (Super Agent → Backend v1 → Student Portal ⇒ «deploy Super Agent before
# Studyportal#256»); (3) the declared contracts (producer → consumers) were only used when the producer's
# diff proved it adds the route; (4) every merge line's reason described ANOTHER PR. With the flag on:
# a migration orders only PRs of its own repo; the fallback runs only for two PRs no known edge connects;
# the spec's declared caller → server edges count; each line's reason names that PR's own dependency; and
# the finished order is checked against every known caller → server edge — a violation drops the block.
DECLARED = "declared"


def caller_server_on(tenant_id: str = "") -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("merge_plan.order_flag_read_failed", error=type(e).__name__)
        return True


def schema_on(tenant_id: str = "") -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("merge_plan.schema_flag_read_failed", error=type(e).__name__)
        return True


_ADDS_RX = (   # (regex over the ADDED lines of a migration / SQL script, group names table / col)
    re.compile(r"AddColumn<[^>]*>\(\s*name:\s*\"(?P<col>\w+)\",\s*table:\s*\"(?P<table>\w+)\""),
    re.compile(r"AddColumn<[^>]*>\(\s*table:\s*\"(?P<table>\w+)\",\s*name:\s*\"(?P<col>\w+)\""),
    re.compile(r"(?i)ALTER\s+TABLE\s+(?:\[?\w+\]?\.)?[\[\"`]?(?P<table>\w+)[\]\"`]?\s+ADD\s+(?:COLUMN\s+)?"
               r"(?:IF\s+NOT\s+EXISTS\s+)?[\[\"`]?(?P<col>\w+)"),
    re.compile(r"AddField\(\s*model_name=['\"](?P<table>\w+)['\"],\s*name=['\"](?P<col>\w+)['\"]"),
    re.compile(r"add_column\(\s*['\"](?P<table>\w+)['\"],\s*sa\.Column\(\s*['\"](?P<col>\w+)['\"]"),
    re.compile(r"add_column\s+:(?P<table>\w+),\s*:(?P<col>\w+)"),
)
_SQL_FENCE_RX = re.compile(r"```sql\n([\s\S]*?)```")


def _added(patch: str) -> str:
    return "\n".join(ln[1:] for ln in str(patch or "").split("\n") if ln.startswith("+") and not ln.startswith("+++"))


def schema_adds(p: dict) -> list:
    """PURE. [(table, column)] the PR's migration files (and its body's SQL script) add, in order, unique."""
    src = [_added(pt) for f, pt in (p.get("patches") or {}).items() if is_migration(f) and
           not re.search(r"(Designer|ModelSnapshot)\.cs$", f)]
    m = re.search(r"<!-- sq:db-deploy:start -->([\s\S]*?)<!-- sq:db-deploy:end -->", str(p.get("body") or ""))
    if m:
        src += _SQL_FENCE_RX.findall(m.group(1))
    out: list = []
    for s in src:
        for rx in _ADDS_RX:
            for x in rx.finditer(re.sub(r"\s+", " ", s)):
                tc = (x.group("table"), x.group("col"))
                if tc[1].lower() not in ("id",) and tc not in out:
                    out.append(tc)
    return out


def has_db_script(p: dict) -> bool:
    """PURE. The PR body carries the database script (migration_deploy's sq:db-deploy section with SQL)."""
    m = re.search(r"<!-- sq:db-deploy:start -->([\s\S]*?)<!-- sq:db-deploy:end -->", str(p.get("body") or ""))
    return bool(m and _SQL_FENCE_RX.search(m.group(1)))


def schema_uses(q: dict, adds: list) -> list:
    """PURE. The (table, column) pairs of adds that q's own server-side diff uses — the column name as a whole word
    (4+ characters). App files never count (an app reads the API's JSON, not the database). When the diff names some
    of the tables, only the columns of those tables count."""
    txt = "\n".join(pt for f, pt in (q.get("patches") or {}).items()
                    if not is_migration(f) and not _CLIENT_RX.search(f)
                    and (_SERVER_RX.search(f) or re.search(r"\.sql$", f, re.I)))
    if not txt or side(q.get("files")) == "client":
        return []

    def has(w: str) -> bool:
        return bool(re.search(rf"(?<![A-Za-z0-9_]){re.escape(w)}(?![A-Za-z0-9_])", txt))

    hit = [(t, c) for t, c in dict.fromkeys(adds) if len(c) >= 4 and has(c)]
    named = [(t, c) for t, c in hit if has(t)]
    return named or hit


def norm(url: Any) -> str:
    return str(url or "").strip().rstrip("/").lower()


def label(url: Any) -> str:
    m = _PR_RE.search(str(url or ""))
    return f"{m.group(1).split('/')[-1]}#{m.group(2)}" if m else str(url or "")


def is_migration(path: str) -> bool:
    return bool(_MIG_RX.search(str(path or "")))


def side(files: Optional[list]) -> str:
    """'server' | 'client' | '' (mixed / unknown) from the PR's file paths. PURE."""
    fs = [str(f) for f in files or [] if f]
    if not fs:
        return ""
    c = sum(1 for f in fs if _CLIENT_RX.search(f))
    s = sum(1 for f in fs if _SERVER_RX.search(f) and not _CLIENT_RX.search(f))
    if s and not c:
        return "server"
    if c and not s:
        return "client"
    return ""


def _same_repo(p: dict, q: dict) -> bool:
    return str(p.get("repo") or "").lower() == str(q.get("repo") or "").lower()


# ── PURE: the dependency graph and the ordered steps ─────────────────────
def _connected(out: list, a: str, b: str) -> bool:
    """A path a → … → b or b → … → a over the edges found so far."""
    nxt: dict = {}
    for e in out:
        nxt.setdefault(e["a"], set()).add(e["b"])

    def reach(x: str, y: str) -> bool:
        stack, seen = [x], {x}
        while stack:
            u = stack.pop()
            for v in nxt.get(u, ()):
                if v == y:
                    return True
                if v not in seen:
                    seen.add(v)
                    stack.append(v)
        return False

    return reach(a, b) or reach(b, a)


def edges(prs: list, *, contract_rows: Optional[list] = None, todo_deps: Optional[dict] = None,
          strict: Optional[bool] = None, schema: Optional[bool] = None) -> list:
    """[{a, b, kind, why, endpoint?}] — PR a must be merged (and, cross-repo, deployed) before PR b.
    prs: [{url, repo, head, base, files, todo_ids, service}]. The first reason found
    for a pair wins (priority: stack, contract, migration, plan, side). The CALLER depends on the
    SERVER: a contract row's producer (server) comes before its consumer (caller). why = the
    dependency of PR b (the one merged second), in its own words. PURE."""
    strict = caller_server_on() if strict is None else strict
    by = {norm(p["url"]): p for p in prs if p.get("url")}
    out: list = []
    seen: set = set()

    def add(a: str, b: str, kind: str, why: str, **extra: Any) -> None:
        a, b = norm(a), norm(b)
        if a == b or a not in by or b not in by or (a, b) in seen or (b, a) in seen:
            return
        seen.add((a, b))
        out.append({"a": a, "b": b, "kind": kind, "why": why, **extra})

    for p in prs:
        for q in prs:
            if p is not q and p.get("head") and q.get("base") == p.get("head") and _same_repo(p, q):
                add(p["url"], q["url"], STACK, f"{label(q['url'])} is built on top of {label(p['url'])}'s branch")
    for r in contract_rows or []:
        ep = r.get("endpoint") or "an endpoint"
        verb = "serves" if r.get("kind") == DECLARED else "adds"
        why = (f"it calls {ep}, which {label(r.get('producer_pr'))} {verb}" if strict else
               f"{label(r.get('consumer_pr'))} calls {ep}, which {label(r.get('producer_pr'))} adds")
        add(r.get("producer_pr") or "", r.get("consumer_pr") or "", CONTRACT, why, **({"endpoint": ep} if strict else {}))
    mig = [p for p in prs if any(is_migration(f) for f in p.get("files") or [])]
    if strict and (schema_on() if schema is None else schema):
        for p in mig:
            adds = schema_adds(p)
            for q in prs:
                if q is p or q in mig or _same_repo(p, q) or not adds:
                    continue
                used = schema_uses(q, adds)
                if used:
                    cols = ", ".join(f"\x60{t}.{c}\x60" for t, c in used[:4])
                    add(p["url"], q["url"], SCHEMA,
                        f"it uses the database columns {cols}, which come from the database "
                        f"{'script' if has_db_script(p) else 'change'} in {label(p['url'])}",
                        columns=[f"{t}.{c}" for t, c in used], script=has_db_script(p))
    for p in mig:
        for q in prs:
            # a database change file orders the PRs of its OWN repo only — it is never a reason
            # for another service's order (that comes from who calls whom)
            if q is not p and q not in mig and (not strict or _same_repo(p, q)):
                add(p["url"], q["url"], MIGRATION,
                    (f"{label(p['url'])} has the database change file, so it goes first" if strict else
                     f"{label(p['url'])} carries a database migration, so it ships first"))
    owner: dict = {}
    for p in prs:
        for t in p.get("todo_ids") or []:
            owner.setdefault(str(t), norm(p["url"]))
    for t, deps in (todo_deps or {}).items():
        for d in deps or []:
            a, b = owner.get(str(d)), owner.get(str(t))
            if a and b:
                add(a, b, PLAN, (f"its step builds on the step in {label(by[a]['url'])}" if strict else
                                 f"the step in {label(by[b]['url'])} builds on the step in {label(by[a]['url'])}"))
    for p in prs:
        for q in prs:
            if p is not q and not _same_repo(p, q) and side(p.get("files")) == "server" \
                    and side(q.get("files")) == "client":
                if strict and _connected(out, norm(p["url"]), norm(q["url"])):
                    continue          # the known call graph already orders them — no guess on top
                add(p["url"], q["url"], SIDE, ("it is the app side, so it goes after the server side" if strict else
                                               f"{label(p['url'])} is the server side that "
                                               f"{label(q['url'])} (the app) may call"))
    return out


def check_order(plan: dict, known: list) -> list:
    """PURE. The known caller → server edges the plan breaks: the server's merge must come before
    the caller's merge and, cross-repo, the server's deploy before the caller's merge."""
    steps = plan.get("steps") or []
    pos = {norm(s["url"]): i for i, s in enumerate(steps) if s.get("kind") == "merge"}
    bad = []
    for e in known or []:
        a, b = norm(e.get("a")), norm(e.get("b"))
        if a not in pos or b not in pos:
            continue
        if pos[a] > pos[b]:
            bad.append({**e, "broken": "merge"})
            continue
        if e.get("cross") and not any(s.get("kind") == "deploy"
                                      and (norm(s.get("after")) == a or s.get("service") == e.get("service"))
                                      for s in steps[:pos[b]]):
            bad.append({**e, "broken": "deploy"})
    return bad


def _toposort(idx: dict, es: list) -> tuple:
    indeg = {u: 0 for u in idx}
    for e in es:
        indeg[e["b"]] += 1
    order: list = []
    ready = sorted([u for u, d in indeg.items() if d == 0], key=idx.get)
    while ready:
        u = ready.pop(0)
        order.append(u)
        for e in es:
            if e["a"] == u:
                indeg[e["b"]] -= 1
                if indeg[e["b"]] == 0:
                    ready.append(e["b"])
                    ready.sort(key=idx.get)
    cycle = len(order) < len(idx)
    return order + sorted([u for u in idx if u not in order], key=idx.get), cycle


def build(prs: list, *, contract_rows: Optional[list] = None, todo_deps: Optional[dict] = None,
          strict: Optional[bool] = None, schema: Optional[bool] = None) -> dict:
    """PURE. {steps: [{kind: merge|deploy, ...}], edges, independent, stacked, cycle, n, broken}."""
    strict = caller_server_on() if strict is None else strict
    uniq: dict = {}
    for p in prs or []:
        if p.get("url"):
            uniq.setdefault(norm(p["url"]), p)
    prs = list(uniq.values())
    es = edges(prs, contract_rows=contract_rows, todo_deps=todo_deps, strict=strict, schema=schema)
    order, cycle = _toposort({norm(p["url"]): i for i, p in enumerate(prs)}, es)
    steps: list = []
    deployed: set = set()
    for u in order:
        p = uniq[u]
        incoming = [e for e in es if e["b"] == u]
        for e in incoming:   # a cross-repo dependency: the producer must be live first
            a = uniq[e["a"]]
            svc = str(a.get("service") or a.get("repo") or "").split("/")[-1]
            if strict and e["kind"] == SIDE:
                continue      # a server/client guess is no reason to name a service to deploy first
            if e["kind"] == SCHEMA and e.get("script"):
                # the database script of the migration PR is run by hand: before this PR is deployed
                steps.append({"kind": "deploy", "schema": True, "service": svc, "after": a["url"], "for": p["url"]})
                continue
            if e["kind"] != STACK and not _same_repo(a, p) and svc and svc not in deployed:
                deployed.add(svc)
                steps.append({"kind": "deploy", "service": svc, "after": a["url"], "for": p["url"]})
        why = sorted(incoming, key=lambda e: _PRIORITY.index(e["kind"]))
        txt, kind = (why[0]["why"], why[0]["kind"]) if why else ("", "")
        if strict and not why:   # a server first: who calls it (its own role, not another PR's facts)
            out_c = next((e for e in es if e["a"] == u and e["kind"] == CONTRACT), None)
            if out_c:
                txt, kind = f"it serves {out_c.get('endpoint')}, which {label(uniq[out_c['b']]['url'])} calls", "serves"
        steps.append({"kind": "merge", "url": p["url"], "base": p.get("base") or "", "why": txt, "why_kind": kind})
    stacked = [{"child_url": uniq[e["b"]]["url"], "parent_url": uniq[e["a"]]["url"],
                "real_base": uniq[e["a"]].get("base") or ""} for e in es if e["kind"] == STACK]
    for s in steps:   # a stacked child is merged into the real base once Squad retargets it
        st = next((x for x in stacked if s.get("url") == x["child_url"]), None)
        if st:
            s["base"] = st["real_base"]
    plan = {"steps": steps, "edges": es, "independent": not es and len(prs) > 1,
            "stacked": stacked, "cycle": cycle, "n": len(prs), "strict": strict, "broken": []}
    if strict:   # every known caller → server edge (the contract rows given), proven or declared
        known = []
        for r in contract_rows or []:
            a, b = norm(r.get("producer_pr")), norm(r.get("consumer_pr"))
            if a in uniq and b in uniq and a != b:
                pa = uniq[a]
                known.append({"a": a, "b": b, "endpoint": r.get("endpoint"), "cross": not _same_repo(pa, uniq[b]),
                              "service": str(pa.get("service") or pa.get("repo") or "").split("/")[-1]})
        plan["broken"] = check_order(plan, known)
        if plan["broken"]:
            _log.warning("merge_plan.order_inconsistent", broken=len(plan["broken"]),
                         first=f"{label(plan['broken'][0]['a'])}->{label(plan['broken'][0]['b'])}:"
                               f"{plan['broken'][0]['broken']}")
    return plan


# ── PURE: the sentences (English source) ─────────────────────────────────
def lines(plan: dict) -> list:
    """Numbered English sentences of the plan (card + PR body share them). PURE."""
    if not plan or plan.get("n", 0) < 2 or plan.get("broken"):
        return []      # an order that contradicts a known caller → server edge is never stated
    if plan.get("independent"):
        return ["These pull requests do not depend on each other, so merge them in any order: "
                + ", ".join(label(s["url"]) for s in plan["steps"] if s["kind"] == "merge") + "."]
    out: list = []
    strict = bool(plan.get("strict"))
    for i, s in enumerate(plan["steps"], 1):
        if s["kind"] == "deploy" and s.get("schema"):
            out.append(f"{i}. Run the database script in {label(s['after'])} on the database before you deploy "
                       f"{label(s['for'])}.")
        elif s["kind"] == "deploy":
            out.append(f"{i}. After merging {label(s['after'])}, deploy {s['service']} before you merge "
                       f"{label(s['for'])}." if strict else
                       f"{i}. Deploy {s['service']} (with {label(s['after'])} merged) before merging "
                       f"{label(s['for'])}, so that what it needs is live first.")
        else:
            br = s.get("base") or ""
            into = (f" into \x60{br}\x60" if strict else f" into {br}") if br else ""
            first = " first" if strict and s.get("why_kind") == "serves" else ""
            out.append(f"{i}. Merge {label(s['url'])}{into}{first}" + (f": {s['why']}." if s.get("why") else "."))
    for st in plan.get("stacked") or []:
        c, p = label(st["child_url"]), label(st["parent_url"])
        out.append(f"{c} is stacked on {p}: merge {p} first. Squad then moves {c} onto "
                   f"{st['real_base'] or 'the main branch'} by itself and tells you. Do not merge {c} "
                   f"into {p}'s branch.")
    if plan.get("cycle"):
        out.append("Some of these pull requests depend on each other both ways, so merge and deploy them together.")
    return out


def _bullet(x: str) -> str:
    return x if x[:1].isdigit() or x.startswith("• ") else f"• {x}"


def card_block(plan: dict, *, lang: str = "en", held: bool = False) -> str:
    ls = lines(plan)
    if not ls:
        return ""
    try:
        from v2 import card_sentences as _cs  # noqa: PLC0415
        if _cs.wants(lang) and plan.get("strict"):
            # the step number stays outside the translated sentence (a model wrote «٢.» next to «3.»)
            ls = [(lambda m: f"• {m.group(1)}{_cs.slot(m.group(2))}" if m else _cs.slot(x))(
                re.match(r"^(\d+\.\s)(.+)$", x, re.S)) for x in ls]
        elif _cs.wants(lang):
            ls = [_cs.slot(x) for x in ls]
    except Exception as e:  # noqa: BLE001 — English source
        _log.debug("merge_plan.slot_skipped", error=type(e).__name__)
    if plan.get("strict") and str(lang or "").lower().startswith("ar"):
        # a fixed Arabic header (the model rendered it «ترتيب الـ Merge والـ Deploy» on one run)
        head = "*🔀 ترتيب الدمج والنشر*" + (" (بعد ما تنحل المشاكل اللي فوق)" if held else "")
    else:
        head = "*🔀 Merge and deploy order*" + (" (once the problems above are fixed)" if held else "")
    return "\n".join([head] + [_bullet(x) for x in ls])


def msa_on(tenant_id: str = "") -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("merge_plan.msa_flag_read_failed", error=type(e).__name__)
        return True


def _msa_count(n: int) -> str:
    return "طلب دمج واحد" if n == 1 else "طلبَي دمج" if n == 2 else f"{n} طلبات دمج" if 3 <= n <= 10 else f"{n} طلب دمج"


def msa_heading(n: int) -> str:
    return f"### 🔀 ترتيب الدمج والنشر (يضمّ هذا الطلب {_msa_count(int(n or 0))})"


def _msa_step(s: dict) -> str:
    """The fixed MSA line of one plan step when its English sentence has no template (never English)."""
    if s.get("kind") == "deploy" and s.get("schema"):
        return f"شغّل سكربت قاعدة البيانات الموجود في {label(s.get('after'))} على قاعدة البيانات قبل نشر {label(s.get('for'))}."
    if s.get("kind") == "deploy":
        return f"بعد دمج {label(s.get('after'))}، انشر {s.get('service')} قبل دمج {label(s.get('for'))}."
    br = str(s.get("base") or "")
    on = f" في \x60{br}\x60" if br and br.lower() not in ("main", "master") else ""
    return f"ادمج {label(s.get('url'))}{on}."


def lines_msa(plan: dict) -> list:
    """PURE. lines(plan) in fixed Modern Standard Arabic (a PR body is MSA): every sentence from its template, a
    numbered step with no template as its plain «ادمج X» / «انشر S» line, any other unknown sentence left out."""
    from v2 import fixed_sentences as _fx  # noqa: PLC0415
    out: list = []
    for x in lines(plan):
        m = re.match(r"^(\d+)\.\s(.+)$", x, re.S)
        if m:
            i = int(m.group(1))
            txt = _fx.render(m.group(2), "ar", "msa")
            if not txt:
                steps = plan.get("steps") or []
                txt = _msa_step(steps[i - 1]) if 0 < i <= len(steps) else ""
            if txt:
                out.append(f"{i}. {txt}")
            continue
        txt = _fx.render(x, "ar", "msa")
        if txt:
            out.append(txt)
        else:
            _log.info("merge_plan.msa_sentence_dropped", chars=len(x))
    return out


def body_section(plan: dict, me: str, lang: str = "", tenant_id: str = "") -> str:
    ls = lines(plan)
    if not ls:
        return ""
    mine = next((i for i, s in enumerate(plan["steps"], 1)
                 if s["kind"] == "merge" and norm(s["url"]) == norm(me)), 0)
    if str(lang or "").lower().startswith("ar") and msa_on(tenant_id):
        try:
            ar = lines_msa(plan)
            if ar:
                out = [SECTION_START, msa_heading(plan["n"]), ""]
                out += [x if x[:1].isdigit() else f"- {x}" for x in ar]
                if mine and not plan.get("independent"):
                    out += ["", f"_طلب الدمج هذا هو الخطوة {mine}._"]
                out.append(SECTION_END)
                return "\n".join(out) + "\n"
        except Exception as e:  # noqa: BLE001 — the English source below (localized by pr_chrome_lang)
            _log.warning("merge_plan.msa_section_failed", error=type(e).__name__)
    out = [SECTION_START, f"### 🔀 Merge and deploy order (this request has {plan['n']} pull requests)", ""]
    out += [x if x[:1].isdigit() else f"- {x}" for x in ls]
    if mine and not plan.get("independent"):
        out += ["", f"_This pull request is step {mine}._"]
    out.append(SECTION_END)
    return "\n".join(out) + "\n"


def with_section(body: str, section: str) -> str:
    """PURE. Replace (or append / remove) the merge-plan section of a PR body."""
    b = _SECTION_RX.sub("", body or "")
    if not section:
        return b
    return b.rstrip("\n") + "\n\n" + section


# ── I/O ──────────────────────────────────────────────────────────────────
def _hdr(repo: str) -> Optional[dict]:
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    return _prg._gh(repo)


def pr_facts(url: str, *, http: Any = None, hdr: Optional[dict] = None) -> dict:
    """{url, repo, number, head, base, body, state, merged, files} from GitHub (2 GETs); {} on error."""
    try:
        m = _PR_RE.search(url or "")
        if not m:
            return {}
        repo, num = m.group(1), int(m.group(2))
        if http is None:
            import httpx as http  # noqa: PLC0415
        hdr = hdr or _hdr(repo)
        if not hdr:
            return {}
        api = f"https://api.github.com/repos/{repo}/pulls/{num}"
        pr = http.get(api, headers=hdr, timeout=15).json() or {}
        fl = http.get(api + "/files", headers=hdr, params={"per_page": 100}, timeout=15).json() or []
        return {"url": url, "repo": repo, "number": num, "head": (pr.get("head") or {}).get("ref") or "",
                "base": (pr.get("base") or {}).get("ref") or "", "body": pr.get("body") or "",
                "state": pr.get("state") or "", "merged": bool(pr.get("merged")),
                "files": [f.get("filename") for f in fl if isinstance(f, dict) and f.get("filename")],
                **({"patches": {f["filename"]: str(f.get("patch") or "")[:60_000] for f in fl
                                if isinstance(f, dict) and f.get("filename")}} if schema_on() else {})}
    except Exception as e:  # noqa: BLE001
        _log.warning("merge_plan.pr_facts_failed", pr=label(url), error=type(e).__name__)
        return {}


def declared_rows(contracts: Optional[list], pr_by_project: dict) -> list:
    """PURE. The spec's declared caller → server edges: [{producer_pr, consumer_pr, endpoint, kind}] for
    every contract whose producer project and consumer project both have a PR (different PRs)."""
    out: list = []
    seen: set = set()
    for c in contracts or []:
        if not isinstance(c, dict) or not isinstance(c.get("endpoint"), dict):
            continue
        prod = c.get("producer") if isinstance(c.get("producer"), dict) else {}
        pu = (pr_by_project or {}).get(str(prod.get("project_id") or ""))
        ep = f"{str(c['endpoint'].get('method') or '').upper()} {c['endpoint'].get('path') or ''}".strip()
        for cons in c.get("consumers") or []:
            cu = (pr_by_project or {}).get(str((cons or {}).get("project_id") or "")) if isinstance(cons, dict) else None
            if pu and cu and norm(pu) != norm(cu) and (norm(pu), norm(cu)) not in seen:
                seen.add((norm(pu), norm(cu)))
                out.append({"producer_pr": pu, "consumer_pr": cu, "endpoint": ep, "kind": DECLARED})
    return out


def known_rows(box: Optional[dict], prs: list, *, contracts: Optional[list] = None, spec_id: str = "",
               tenant_id: str = "") -> list:
    """The caller → server rows the order must respect: the contract engine's proven pairs
    (box["merge_order"]) first, then — the spec's declared contracts."""
    from v2.contracts import merge_order as _mo  # noqa: PLC0415
    pbp = {p["project_id"]: p["url"] for p in prs if p.get("project_id")}
    rows = list(_mo.resolved(box["merge_order"], pbp)) if isinstance(box, dict) and box.get("merge_order") else []
    if not caller_server_on(tenant_id):
        return rows
    try:
        if contracts is None and spec_id:
            import json as _json  # noqa: PLC0415

            from v2.spec import get_spec  # noqa: PLC0415
            sp = get_spec(spec_id) or {}
            contracts = sp.get("contracts")
            contracts = _json.loads(contracts) if isinstance(contracts, str) else contracts
            if not contracts:
                an = sp.get("analysis")
                an = _json.loads(an) if isinstance(an, str) else (an or {})
                contracts = an.get("contracts") if isinstance(an, dict) else None
        have = {(norm(r["producer_pr"]), norm(r["consumer_pr"])) for r in rows}
        rows += [r for r in declared_rows(contracts, pbp)
                 if (norm(r["producer_pr"]), norm(r["consumer_pr"])) not in have]
    except Exception as e:  # noqa: BLE001
        _log.debug("merge_plan.declared_rows_failed", error=type(e).__name__)
    return rows


def todo_deps_of(spec_id: str, list_todos: Optional[Callable] = None) -> dict:
    """{todo_id: [todo ids it depends on]} from spec_gen's depends_on_todos (titles)."""
    try:
        if not spec_id:
            return {}
        if list_todos is None:
            from v2.spec import list_todos_for_spec as list_todos  # noqa: PLC0415
        todos = list_todos(spec_id) or []

        def _d(t: dict) -> dict:
            return t.get("data") if isinstance(t.get("data"), dict) else {}

        by_title = {str(_d(t).get("title") or t.get("title") or "").strip(): str(t.get("id") or "")
                    for t in todos}
        out = {}
        for t in todos:
            deps = [by_title.get(str(x).strip()) for x in (_d(t).get("depends_on_todos") or [])]
            if any(deps):
                out[str(t.get("id") or "")] = [x for x in deps if x]
        return out
    except Exception as e:  # noqa: BLE001
        _log.debug("merge_plan.todo_deps_failed", error=type(e).__name__)
        return {}


def gather(ms_results: list, *, facts: Optional[Callable] = None) -> list:
    """The request's OPEN PRs (one row per PR url) with GitHub facts + todo ids + service."""
    rows: dict = {}
    for r in ms_results or []:
        if not isinstance(r, dict) or not str(r.get("pr_url") or "").strip():
            continue
        row = rows.setdefault(norm(r["pr_url"]), {"url": r["pr_url"].strip(), "todo_ids": [], "project_id": "",
                                                  "service": r.get("project_name") or ""})
        if r.get("todo_id"):
            row["todo_ids"].append(str(r["todo_id"]))
        row["project_id"] = row["project_id"] or str(r.get("project_id") or "")
    out = []
    for row in rows.values():
        f = (facts or pr_facts)(row["url"]) or {}
        if f.get("merged") or f.get("state") == "closed":
            continue
        out.append({**row, **{k: v for k, v in f.items() if k != "url"},
                    "service": row["service"] or str(f.get("repo") or "").split("/")[-1]})
    return out


def write_bodies(plan: dict, prs: list, *, http: Any = None, lang: str = "", tenant_id: str = "") -> int:
    """Put the section into each open PR body (replaced in place). → PRs patched."""
    n = 0
    for p in prs:
        try:
            from v2 import pr_chrome_lang as _pcl0  # noqa: PLC0415 — the request's language, else the body's own
            sec = body_section(plan, p["url"], lang=lang or _pcl0.lang_of(p.get("body") or ""), tenant_id=tenant_id)
            new = with_section(p.get("body") or "", sec)
            from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415 — the PR's own language
            new = _pcl.for_write(new, pr_url=str(p.get("url") or ""))   # + pr-body-v2
            if not sec or new == (p.get("body") or "") or not p.get("number"):
                continue
            if http is None:
                import httpx as http  # noqa: PLC0415
            hdr = _hdr(p["repo"])
            if hdr:
                http.patch(f"https://api.github.com/repos/{p['repo']}/pulls/{p['number']}",
                           headers=hdr, json={"body": new}, timeout=20)
                n += 1
        except Exception as e:  # noqa: BLE001
            _log.warning("merge_plan.body_failed", pr=label(p.get("url")), error=type(e).__name__)
    return n


async def finalize(session: Optional[dict], box: dict, ms_results: list, resolve_repo_token: Any,
                   all_projects: Optional[dict] = None, *, gate: Optional[dict] = None, spec_id: str = "",
                   lang: str = "en", facts: Optional[Callable] = None, http: Any = None) -> str:
    """The card's 🔀 block at finalize. The contract-engine block runs exactly as before
    (PR comments + merge-time alert rows, never while the card says «don't merge»); with
    merge-deploy-order on and >1 PR its pairs feed the ONE merge + deploy order, which
    is also written to every PR body. Never raises."""
    from v2.contracts import merge_order as _mo  # noqa: PLC0415
    from v2.orchestration import result_card as _rc  # noqa: PLC0415
    held = bool(_rc.no_merge_offer(gate))
    legacy = ""
    try:
        if not held:
            legacy = await _mo.finalize(session, box, ms_results, resolve_repo_token, all_projects)
    except Exception as e:  # noqa: BLE001
        _log.warning("merge_plan.contract_block_failed", error=type(e).__name__)
    try:
        tid = str((session or {}).get("tenant_id") or "") if isinstance(session, dict) else ""
        if not enabled(tid) or len({norm(r.get("pr_url")) for r in ms_results or []
                                    if isinstance(r, dict) and r.get("pr_url")}) < 2:
            return legacy
        import asyncio  # noqa: PLC0415
        prs = await asyncio.to_thread(gather, ms_results, facts=facts)
        if len(prs) < 2:
            return legacy
        rows = await asyncio.to_thread(known_rows, box, prs, spec_id=spec_id, tenant_id=tid)
        plan = build(prs, contract_rows=rows, todo_deps=await asyncio.to_thread(todo_deps_of, spec_id),
                     strict=caller_server_on(tid))
        patched = await asyncio.to_thread(write_bodies, plan, prs, http=http, lang=lang, tenant_id=tid)
        _log.info("merge_plan.finalize", prs=len(prs), steps=len(plan["steps"]), patched=patched,
                  kinds=",".join(sorted({e["kind"] for e in plan["edges"]})), stacked=len(plan["stacked"]))
        return card_block(plan, lang=lang, held=held) or legacy
    except Exception as e:  # noqa: BLE001
        _log.warning("merge_plan.finalize_failed", error=type(e).__name__)
        return legacy


__all__ = ["caller_server_on", "check_order", "declared_rows", "known_rows",
           "enabled", "edges", "build", "lines", "card_block", "body_section", "with_section",
           "pr_facts", "todo_deps_of", "gather", "write_bodies", "finalize", "is_migration", "side", "label"]
