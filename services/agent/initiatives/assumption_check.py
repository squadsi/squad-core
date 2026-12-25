"""initiatives/assumption_check.py — a plan assumption is CHECKED or ASKED,
never approved in bulk with the plan.

Owner audit 2026-10-29 (Acme Funnels, forensics §5.5): the 11 assumptions
of plan #199 ("the claim name is unconfirmed", "hosting is undecided", "V1
already has FunnelBlockComposer / AiFunnelGenerator", "the delete-DB step may be
a no-op" …) were approved together with the plan and never became a check or a
question; one of them ("V1 save-page is POST v1/funnels/{id}/save-page") went
into the code as a comment and the generate-page flow 404s in production.

Now (plan_store.approve_plan + execution.prepare):

  (a) SQUAD-VERIFIABLE — the assumption names something in the code (a route,
      an identifier, a file, "X is empty"): an automated pre-check against the
      code index runs BEFORE the first step of every milestone it impacts. Pass
      → recorded with its evidence, the step goes. Fail (or can't tell) → the
      step is held and the owner gets ONE card with the evidence.
  (b) OWNER-NEEDED — anything else (hosting, test data, business choices …):
      a question to the owner, ONE at a time (the project's question queue;
      gate_guard keeps every step waiting while it is open), asked before the
      first step that depends on it.

The plan card no longer says the assumptions are approved: each one is marked
🔎 (we check it) or ❓ (we ask you), and the decision_log row says which and
whether it is still pending. classify() / evaluate() are PURE.
"""
from __future__ import annotations

import asyncio
import re
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

SUBJECT = "assumption"
VERIFY, OWNER = "verify", "owner"
PENDING, VERIFIED, ASKED, ANSWERED = "pending", "verified", "asked", "answered"

_ROUTE_RX = re.compile(r"\b(?:(GET|POST|PUT|PATCH|DELETE)\s+)?(/?(?:[A-Za-z0-9_.{}-]+/)+"
                       r"[A-Za-z0-9_.{}-]+)")
# (?<![A-Za-z0-9_]) instead of \b: an Arabic letter glued to a Latin name ('وAiFunnelGenerator')
# is a word character too, so \b would never fire there
_IDENT_RX = re.compile(r"(?<![A-Za-z0-9_])([A-Z]+[a-z0-9]+(?:[A-Z][A-Za-z0-9]*)+|"
                       r"[a-z]+[A-Z][A-Za-z0-9]+|[A-Z]{2,}_[A-Za-z0-9_]+|[A-Za-z0-9_-]+\.(?:json|"
                       r"cs|ts|py|csproj|sln|config|yml|yaml))(?![A-Za-z0-9_])")
_KEBAB_RX = re.compile(r"(?<![A-Za-z0-9_])([a-z]+(?:-[a-z]+){1,4})(?![A-Za-z0-9_])")
_EMPTY_RX = re.compile(r"(\b(is |are |repo\w* )?(near[- ]?)?empty\b|شبه فارغ|فارغ|فاضي|فارغين)",
                       re.I)
_NEG_RX = re.compile(r"(\b(does(n'?t| not) (exist|have)|do(n'?t| not) (exist|have)|"
                     r"(is|are) (missing|absent|not there)|has no|have no|no longer)\b|"
                     r"غير موجود|مش موجود|لا يوجد|ما في|ما فيه|ليس فيه|ما عنده)", re.I)
_OWNER_RX = re.compile(r"(\b(hosting|deploy\w*|confirm with|decid\w*|decision|business|budget|"
                       r"price|pricing|deadline|customer|users? want|test data|real data)\b|"
                       r"صاحب القرار|قرار|استضافة|العميل|بيانات تجريبية|البيانات الحقيقية)", re.I)
_UNSURE_RX = re.compile(r"(\b(unconfirmed|not confirmed|uncertain|unknown|may|might|unclear|"
                        r"unverified)\b|غير مؤكد|غير محسوم|قد |ممكن|يحتاج تحقق|لم يُتحقق|لم يتحقق)",
                        re.I)
_NOT_IDENT = frozenset(("ASP.NET", "JavaScript", "TypeScript", "GitHub", "PostgreSQL", "MySQL",
                        "SqlServer", "NestJS", "NodeJS", "OAuth", "OpenAPI"))


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def classify(text: str, repo_names: Iterable[str] = ()) -> dict:
    """{kind: verify|owner, routes, idents, tokens, empty_repo, negated}. An
    assumption that names a code artifact is verifiable; the rest needs the
    owner. Repo names are never identifiers. PURE."""
    s = text or ""
    names = {n.lower().replace(" ", "") for n in repo_names or []}
    routes = []
    for verb, path in _ROUTE_RX.findall(s):
        if "/" not in path or path.count("/") < 1 or re.match(r"^[\d/.]+$", path):
            continue
        if path.lower().replace(" ", "") in names:
            continue
        routes.append(f"{verb + ' ' if verb else ''}{path}".strip())
    idents = []
    for m in _IDENT_RX.findall(s):
        if m in _NOT_IDENT or m.lower() in names or any(m in r for r in routes):
            continue
        if m not in idents:
            idents.append(m)
    tokens = [k for k in _KEBAB_RX.findall(s)
              if not any(k in r for r in routes) and k not in ("read-only", "end-to-end",
                                                                "two-hop", "built-in")]
    empty = bool(_EMPTY_RX.search(s))
    neg = bool(_NEG_RX.search(s)) and not _UNSURE_RX.search(s)
    artifacts = bool(routes or idents or tokens or empty)
    kind = VERIFY if artifacts else OWNER
    if artifacts and _OWNER_RX.search(s) and not (routes or idents):
        kind = OWNER
    return {"kind": kind, "routes": routes[:4], "idents": idents[:5], "tokens": tokens[:4],
            "empty_repo": empty, "negated": neg,
            "any": bool(re.search(r"[A-Za-z0-9_.}\-]\s+(or|أو|او)\s+[A-Za-z/]", s))}


def _norm_route(r: str) -> list:
    path = r.split(" ", 1)[-1].strip("/").lower()
    return ["{}" if re.match(r"^\{.*\}$|^:", seg) else seg for seg in path.split("/") if seg]


def route_served(route: str, endpoints: Iterable[str]) -> bool:
    """'POST v1/funnels/{funnelId}/save-page' vs the code index endpoints. PURE."""
    want = _norm_route(route)
    verb = route.split(" ", 1)[0].upper() if " " in route else ""
    for e in endpoints or []:
        ev = e.split(" ", 1)[0].upper() if " " in e else ""
        if verb and ev and verb != ev:
            continue
        have = _norm_route(e)
        if len(have) == len(want) and all(a == b or "{}" in (a, b) for a, b in zip(have, want)):
            return True
    return False


def evaluate(cls: dict, found: dict) -> dict:
    """found = {routes: {route: bool}, idents: {name: [hits]}, tokens: {t: [hits]},
    empty: {repo: nodes}} → {status pass|fail|unknown, evidence}. PURE."""
    if cls.get("kind") != VERIFY:
        return {"status": "unknown", "evidence": []}
    ev, ok, bad = [], 0, 0
    neg = bool(cls.get("negated"))
    for r, served in (found.get("routes") or {}).items():
        good = (not served) if neg else served
        ev.append(f"{r}: {'served' if served else 'NOT served'} by the code index")
        ok, bad = ok + good, bad + (not good)
    for name, hits in list((found.get("idents") or {}).items()) + list(
            (found.get("tokens") or {}).items()):
        exists = bool(hits)
        good = (not exists) if neg else exists
        ev.append(f"{name}: " + (f"found ({', '.join(hits[:2])})" if exists else "not found"))
        ok, bad = ok + good, bad + (not good)
    for repo, nodes in (found.get("empty") or {}).items():
        is_empty = int(nodes or 0) <= 3
        ev.append(f"{repo}: {nodes} indexed item(s) — {'empty' if is_empty else 'NOT empty'}")
        ok, bad = ok + is_empty, bad + (not is_empty)
    if not ev:
        return {"status": "unknown", "evidence": []}
    if cls.get("any") and ok:       # "X or Y exists" — one of them is enough
        bad = 0
    return {"status": "fail" if bad else "pass", "evidence": ev[:6]}


def marker(text: str, repo_names: Iterable[str] = ()) -> str:
    return "🔎" if classify(text, repo_names)["kind"] == VERIFY else "❓"


def plan_card_lines(plan: dict, ar: bool, word: str, repo_names: Iterable[str] = ()) -> list:
    """The plan card's assumption block: never 'approved with the plan'. PURE."""
    if not plan.get("assumptions"):
        return []
    head = ("افتراضات — ما بتنعتمد مع الخطة: 🔎 بنفحصها تلقائياً قبل الخطوات اللي بتعتمد عليها، "
            "❓ بنسألك عنها وحدة وحدة قبلها:" if ar else
            "Assumptions — NOT approved with the plan: 🔎 Squad checks it automatically before the "
            "steps that depend on it, ❓ Squad asks you, one at a time, before them:")
    out = ["\n" + head]
    for a in plan["assumptions"]:
        imp = (f" → {word} {', '.join(str(x) for x in a['impacts'])}" if a.get("impacts") else "")
        out.append(f" {marker(a.get('text') or '', repo_names)} {a['text']}{imp}")
    return out


def question_texts(a_text: str, step: str, res: Optional[dict], lang: str, *,
                   full: bool = False) -> tuple:
    """(en, ar) of the owner card for one assumption; full = never cut the plan text
    (owner_clarity). PURE."""
    a_text = a_text if full else a_text[:400]
    if res and res.get("status") == "fail":
        ev = "; ".join(res.get("evidence") or [])[:500]
        en = (f"The plan assumed something the code says is NOT so (before «{step}»):\n"
              f"«{a_text}»\nWhat the code index shows: {ev}\nWhat should happen next?")
        ar = (f"الخطة افترضت شي الكود بيقول إنو مش هيك (قبل «{step}»):\n«{a_text}»\n"
              f"شو بيبيّن الكود: {ev}\nشو نعمل؟")
    elif res and res.get("status") == "unknown" and res.get("evidence") is not None \
            and res.get("checked"):
        en = (f"I couldn't verify this plan assumption from the code (before «{step}»):\n"
              f"«{a_text}»\nIs it right? If not, what is?")
        ar = (f"ما قدرت أتأكد من هالافتراض من الكود (قبل «{step}»):\n«{a_text}»\n"
              f"صح؟ إذا لا، شو الصح؟")
    else:
        en = (f"One assumption of the plan needs your answer before «{step}»:\n"
              f"«{a_text}»\nIs it right? If not, what is?")
        ar = (f"في افتراض بالخطة بدّه جوابك قبل «{step}»:\n«{a_text}»\nصح؟ إذا لا، شو الصح؟")
    return en, ar


def raw_question(a_text: str, res: Optional[dict]) -> str:
    """What the owner must settle, for the plain-language pass. PURE."""
    st = (res or {}).get("status")
    head = ("The plan expected the following, and Squad's code check says it is NOT so"
            if st == "fail" else "The plan expected the following and Squad could not confirm "
            "it on its own")
    return f"{head}:\n«{a_text[:1200]}»\nSquad needs the owner to confirm or correct it."


# ── approve_plan: one row per assumption, pending (no bulk approval) ─────

def rows_for_plan(plan: dict, phase_ids: list, repo_names: Iterable[str] = ()) -> list:
    """[(title, body, snapshot_extra, outcome)] for approve_plan. PURE."""
    out = []
    for a in plan.get("assumptions") or []:
        cls = classify(a.get("text") or "", repo_names)
        mids = [phase_ids[i - 1] for i in a.get("impacts") or [] if 0 < i <= len(phase_ids)]
        if not mids and phase_ids:
            mids = [phase_ids[0]]
        first = min((phase_ids.index(m) + 1 for m in mids), default=1)
        outcome = (f"pending — checked automatically before goal {first}" if cls["kind"] == VERIFY
                   else f"pending — the decision-maker is asked before goal {first}")
        out.append((a["text"][:300], {"impacts": a.get("impacts") or [], "milestone_ids": mids,
                                      "check": cls},
                    {"acheck": {"kind": cls["kind"], "state": PENDING, "milestone_ids": mids,
                                "check": cls}}, outcome))
    return out


# ── dispatch: the pre-check (DB, never raises) ───────────────────────────

def _db():
    from initiatives import store  # noqa: PLC0415
    return store._db()


def pending_rows(tenant_id: str, iid: str, phase_id: int) -> list:
    from initiatives import store  # noqa: PLC0415
    try:
        rows = _db().fetch_all(
            "SELECT id, title, body, raci_snapshot, outcome FROM decision_log WHERE tenant_id = %s "
            "AND initiative_id = %s AND decision_type = 'plan_assumption' AND status = 'active' "
            "AND raci_snapshot ? 'acheck' ORDER BY id", (tenant_id, iid)) or []
    except Exception as e:
        log.warning("assumption_rows_failed", initiative_id=iid, error=str(e)[:200])
        return []
    out = []
    for r in rows:
        r["raci_snapshot"] = store._load(r.get("raci_snapshot")) or {}
        ac = r["raci_snapshot"].get("acheck") or {}
        if ac.get("state") in (VERIFIED, ANSWERED, "decided", "dropped"):
            continue
        if int(phase_id or 0) not in [int(x) for x in ac.get("milestone_ids") or []]:
            continue
        out.append(r)
    return out


def find(tenant_id: str, cls: dict, repo_hint: list) -> dict:
    """The code-index lookups for one assumption (read-only, bounded)."""
    found: dict = {"routes": {}, "idents": {}, "tokens": {}, "empty": {}}
    try:
        from atlas.db import tenant_cursor  # noqa: PLC0415
        from initiatives import store  # noqa: PLC0415
        repos = store.tenant_repos(tenant_id)
        pids = [r["project_id"] for r in repos if r["name"] in repo_hint] or \
            [r["project_id"] for r in repos]
        with tenant_cursor(tenant_id) as cur:
            cur.execute("SET LOCAL statement_timeout = '4s'")
            if cls.get("routes"):
                cur.execute("SELECT name FROM project_atlas WHERE tenant_id = %s AND kind = "
                            "'endpoint' AND project_id = ANY(%s) LIMIT 20000", (tenant_id, pids))
                eps = [r["name"] for r in cur.fetchall() or []]
                for rt in cls["routes"]:
                    found["routes"][rt] = route_served(rt, eps)
            for key, vals in (("idents", cls.get("idents") or []),
                              ("tokens", cls.get("tokens") or [])):
                for v in vals:
                    cur.execute("SELECT DISTINCT file_path FROM project_atlas WHERE tenant_id = %s "
                                "AND project_id = ANY(%s) AND (name ILIKE %s OR file_path ILIKE "
                                "%s) LIMIT 5", (tenant_id, pids, f"%{v}%", f"%{v}%"))
                    found[key][v] = [r["file_path"] for r in cur.fetchall() or []]
            if cls.get("empty_repo"):
                for r in repos:
                    if r["name"] in repo_hint:
                        cur.execute("SELECT COUNT(*) AS n FROM project_atlas WHERE tenant_id = %s "
                                    "AND project_id = %s AND kind = 'file'",
                                    (tenant_id, r["project_id"]))
                        found["empty"][r["name"]] = int((cur.fetchone() or {}).get("n") or 0)
    except Exception as e:
        log.warning("assumption_find_failed", error=str(e)[:200])
        return {}
    return found


def _mentioned(tenant_id: str, text: str) -> list:
    try:
        from initiatives import store  # noqa: PLC0415
        from initiatives.kickoff_context import detect  # noqa: PLC0415
        return [r["name"] for r in detect(text, store.tenant_repos(tenant_id))]
    except Exception as e:
        log.debug("assumption_repos_failed", error=str(e)[:160])
        return []


def _set(tenant_id: str, did: int, ac: dict, outcome: str) -> None:
    from initiatives import store  # noqa: PLC0415
    from security.secret_redactor import redact_text  # noqa: PLC0415
    store.update_snapshot(tenant_id, int(did), {"acheck": ac})
    _db().execute("UPDATE decision_log SET outcome = %s, updated_at = now() WHERE id = %s AND "
                  "tenant_id = %s", (redact_text(outcome)[:2000], int(did), tenant_id))


async def precheck(tenant_id: str, ini: dict, milestone: dict, es: dict, *,
                   ask: bool = True) -> dict:
    """Before a step starts: every pending assumption of its milestone is checked
    (🔎) or asked (❓, one at a time). {hold, assumption} when the step must
    wait; {} = go. Never raises."""
    settled: list = []
    try:
        from initiatives import owner_clarity as oc  # noqa: PLC0415
        clarity = oc.enabled(tenant_id)
        rows = await asyncio.to_thread(pending_rows, tenant_id, ini["id"],
                                       int(milestone.get("id") or es.get("phase_id") or 0))
        out = await _precheck_rows(tenant_id, ini, es, rows, ask=ask, clarity=clarity,
                                   settled=settled)
        return out
    except Exception as e:
        log.warning("assumption_precheck_failed", epic_spec=es.get("id"), error=str(e)[:300])
        return {}
    finally:
        if settled:
            from initiatives import owner_clarity as oc  # noqa: PLC0415
            await oc.tell(tenant_id, ini, settled)


async def _precheck_rows(tenant_id: str, ini: dict, es: dict, rows: list, *, ask: bool,
                         clarity: bool, settled: list) -> dict:
    from initiatives import owner_clarity as oc  # noqa: PLC0415
    for r in rows:
        ac = dict(r["raci_snapshot"].get("acheck") or {})
        if ac.get("state") == ASKED:
            return {"hold": True, "assumption": int(r["id"]), "asked": ac.get("question_id")}
        cls = ac.get("check") or classify(r.get("title") or "")
        res: dict = {"status": "unknown", "evidence": []}
        if cls.get("kind") == VERIFY:
            hint = _mentioned(tenant_id, r.get("title") or "")
            found = await asyncio.to_thread(find, tenant_id, cls, hint)
            res = {**evaluate(cls, found), "checked": True}
            if res["status"] == "pass":
                ac.update(state=VERIFIED, evidence=res["evidence"])
                await asyncio.to_thread(_set, tenant_id, int(r["id"]), ac,
                                        "verified automatically: " + "; ".join(
                                            res["evidence"])[:1500])
                log.info("assumption_verified", initiative_id=ini["id"], decision_id=r["id"])
                continue
        # 2026-11-03 (owner_clarity): a code-level plan point (field / format / class /
        # endpoint / table / where code lives / who runs tests) is NEVER an owner question —
        # Squad keeps the plan's approach, records it and tells the owner in one line
        if clarity and oc.topic_kind(r.get("title") or "", cls) == oc.CODE:
            st = await oc.settle(tenant_id, ini, r, how=oc.CODE, words=[],
                                 evidence=res.get("evidence") or [], notify=False)
            if st:
                settled.append(st)
                continue
        if not ask:
            return {"hold": True, "assumption": int(r["id"])}
        from initiatives import approvals  # noqa: PLC0415
        from initiatives.architecture import project_lang  # noqa: PLC0415
        lang = project_lang(ini)
        en, ar = question_texts(r.get("title") or "", es.get("title") or "", res, lang,
                                full=clarity)
        extra = {"assumption": {"decision_id": int(r["id"]), "result": res.get("status"),
                                "evidence": res.get("evidence") or []}}
        # 2026-11-03 (owner, card #442): the card is rewritten in plain words with
        # concrete option buttons (initiatives/plain_question.py); {} = today's text
        from initiatives import plain_question  # noqa: PLC0415
        raw = raw_question(r.get("title") or "", res)
        if clarity and ac.get("reask"):
            raw = oc.reask_raw(raw, str((ac.get("reask") or {}).get("answer") or ""))
        pq = await plain_question.rewrite(tenant_id, ini, es, raw=raw,
                                          evidence=res.get("evidence") or [],
                                          source="assumption", topic=r.get("title") or "")
        if clarity and plain_question.is_decide(pq):
            st = await oc.settle(tenant_id, ini, r, how=oc.CODE, words=[],
                                 evidence=res.get("evidence") or [], notify=False)
            if st:
                settled.append(st)
                continue
        # one reader for every rewrite() shape (plain_question.card): never a KeyError
        c = plain_question.card(pq, en, ar)
        en, ar = c["en"], c["ar"]
        extra.update(c["snap"])
        head = None
        if clarity:
            head = c["headline"] or {"en": oc.headline(en, "en"),
                                     "ar": oc.headline(ar, "ar")}
        qid = await approvals.ask_open_question(
            tenant_id=tenant_id, initiative=ini, question=en, question_ar=ar,
            asked_by="squad", lang=lang, subject_kind=SUBJECT, subject_key=str(r["id"]),
            snapshot_extra=extra, headline=head)
        ac.update(state=ASKED, question_id=qid, result=res.get("status"),
                  evidence=res.get("evidence") or [], asks=int(ac.get("asks") or 0) + 1)
        ac.pop("reask", None)
        await asyncio.to_thread(_set, tenant_id, int(r["id"]), ac,
                                ("check failed — asked the decision-maker" if res.get(
                                    "status") == "fail" else "asked the decision-maker")
                                + f" (question #{qid})")
        log.info("assumption_asked", initiative_id=ini["id"], decision_id=r["id"],
                 question_id=qid, result=res.get("status"), epic_spec=es.get("id"))
        return {"hold": True, "assumption": int(r["id"]), "asked": qid}
    return {}


def on_answer(*, tenant_id: str, initiative_id: str, question: dict, answer: str,
              user_id: str) -> dict:
    """store.answer_question for an assumption card: the row records the
    owner's answer, the dependent planned steps carry it in their brief, the
    project ticks. Never raises."""
    try:
        from initiatives import store  # noqa: PLC0415
        did = int(question.get("subject_key") or 0)
        row = store.get_decision(tenant_id, did) or {}
        if not row:
            return {}
        snap = row.get("raci_snapshot") or {}
        ac = dict(snap.get("acheck") or {})
        ac.update(state=ANSWERED, answer=answer[:600], by=user_id)
        _set(tenant_id, did, ac, f"decision-maker (question #{question.get('id')}): "
                                 f"{answer[:600]}")
        mids = [int(x) for x in ac.get("milestone_ids") or []]
        # 2026-11-03 (owner_clarity): "I don't know — you decide" → Squad decides; "it does not
        # exist" → the point is dropped; "I didn't understand" → decided (code-level) or asked
        # ONCE more in simpler words — never a re-plan-as-contradiction, never a chain
        from initiatives import owner_clarity as oc  # noqa: PLC0415
        if oc.enabled(tenant_id):
            plan = oc.plan_for_answer(str(row.get("title") or ""), ac.get("check"), answer,
                                      asks=int(ac.get("asks") or 1))
            if plan in (oc.NONE, oc.DELEGATE, oc.CODE):
                res = oc.settle_row(tenant_id, initiative_id, {**row, "id": did},
                                    how=plan, words=[answer])
                if res:
                    _spawn_tell(tenant_id, initiative_id, res)
                    from initiatives import execution  # noqa: PLC0415
                    execution.schedule_tick(tenant_id, initiative_id,
                                            key=f"assumption:{question.get('id')}")
                    return {"assumption": did, "clarity": plan}
            elif plan == "reask":
                ac.update(state=PENDING, reask={"answer": answer[:600],
                                                "question_id": question.get("id")})
                _set(tenant_id, did, ac, f"decision-maker (question #{question.get('id')}) "
                                         "did not understand — asked again in simpler words")
                from initiatives import execution  # noqa: PLC0415
                execution.schedule_tick(tenant_id, initiative_id,
                                        key=f"assumption:{question.get('id')}")
                return {"assumption": did, "clarity": "reask"}
        # 2026-11-03 (owner, card #442 «موجود في V1»): an answer that is not a plain
        # confirmation is interpreted + the affected steps are re-planned with the code index
        # (initiatives/replan_answer.py) — never "→ answer" glued to an unchanged brief
        from initiatives import replan_answer  # noqa: PLC0415
        rp = replan_answer.start(tenant_id=tenant_id, initiative_id=initiative_id,
                                 assumption_id=did, question=question, answer=answer,
                                 user_id=user_id)
        if rp:
            mids = []
        if mids:
            line = (f"\n\nPlan assumption checked with the decision-maker (decision "
                    f"#{question.get('id')}): «{str(row.get('title') or '')[:300]}» → "
                    f"{answer[:600]}")
            _db().execute("UPDATE epic_specs s SET brief = COALESCE(s.brief, '') || %s, "
                          "updated_at = now() FROM epics e WHERE e.id = s.epic_id AND "
                          "e.tenant_id = %s AND e.initiative_id = %s AND s.phase_id = ANY(%s) "
                          "AND s.status = 'planned'", (line, tenant_id, initiative_id, mids))
        from initiatives import execution  # noqa: PLC0415
        execution.schedule_tick(tenant_id, initiative_id, key=f"assumption:{question.get('id')}")
        return {"assumption": did, **({"replan": rp.get("replan")} if rp else {})}
    except Exception as e:
        log.warning("assumption_answer_failed", error=str(e)[:200])
        return {}


def _spawn_tell(tenant_id: str, iid: str, res: dict) -> None:
    """store.answer_question is sync: the one-line notice goes out in the background."""
    async def _go():
        from initiatives import owner_clarity as oc  # noqa: PLC0415
        from initiatives import store  # noqa: PLC0415
        ini = await asyncio.to_thread(store.get, tenant_id, iid)
        await oc.tell(tenant_id, ini or {}, [res])
    try:
        asyncio.get_running_loop().create_task(_go())
    except RuntimeError:   # no loop (sync caller / tests) — run it now
        try:
            asyncio.run(_go())
        except Exception as e:  # noqa: BLE001
            log.warning("assumption_clarity_tell_failed", error=str(e)[:200])


__all__ = ["classify", "evaluate", "marker", "on_answer", "plan_card_lines", "precheck",
           "question_texts", "route_served", "rows_for_plan"]
