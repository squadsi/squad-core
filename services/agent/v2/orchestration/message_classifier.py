"""
v2/orchestration/message_classifier.py — Message Classification

4-layer routing: domain match → code index graph → repo map signatures → heuristic.
Zero LLM calls. Deterministic. Millisecond-fast.
"""

import json
import os
from dataclasses import dataclass, field

from identity.github_token import get_github_token
from observability.log_privacy import text_tag


@dataclass
class ClassificationResult:
    """Result of classifying a user message."""
    project_id: str = ""
    project_name: str = ""
    is_cross_project: bool = False
    all_project_ids: list = field(default_factory=list)
    intent: str = ""  # bug_fix, feature, question, clarification, etc.
    confidence: float = 0.0
    needs_clarification: bool = False
    clarification_question: str = ""
    reasoning: str = ""

    def to_dict(self) -> dict:
        return {
            "project_id": self.project_id,
            "project_name": self.project_name,
            "is_cross_project": self.is_cross_project,
            "all_project_ids": self.all_project_ids,
            "intent": self.intent,
            "confidence": self.confidence,
            "needs_clarification": self.needs_clarification,
            "clarification_question": self.clarification_question,
            "reasoning": self.reasoning,
        }


CLASSIFIER_PROMPT = """You are a message classifier for a software development team.

## Projects in this workspace

{constitution}

## Your job

Given a user message, determine:
1. Which project(s) does this relate to?
2. Is it a cross-project task (affects both frontend and backend)?
3. What is the intent (bug_fix, feature, refactor, question, unclear)?

## Rules

- Use the project context above (tech stack, API endpoints, file structure) to determine routing
- A URL change on a website = affects BOTH frontend routing AND possibly backend API
- If the message mentions a URL from the website = at minimum frontend, check if backend API generates/uses that URL pattern
- If you can determine the project with >70% confidence, route to that single project. Do NOT ask for clarification.
- Payment integrations (Tamara, Tabby, Stripe) or authentication issues that span both frontend and backend = set is_cross_project=true
- The user may be non-technical. NEVER ask technical questions.
- NEVER set needs_clarification=true. The analysis agent has full codebase access and will figure out the details.
- When in doubt between two projects, pick the most likely one. Wrong routing is better than asking.

## Output (JSON only, no markdown)

```json
{
  "project_id": "proj_xxx or empty",
  "project_name": "name or empty",
  "is_cross_project": true/false,
  "all_project_ids": ["proj_xxx", ...],
  "intent": "bug_fix|feature|refactor|question|unclear",
  "confidence": 0.0-1.0,
  "needs_clarification": true/false,
  "clarification_question": "question or empty — ONLY about which project, never technical",
  "reasoning": "brief explanation"
}
```"""


# ── Scope-class heuristic ─────────────────────────────────────────────
# Deterministic keyword-based fallback used when brain routing is
# disabled or returned "unknown". Brain is the authority on scope; this
# helper exists so single-project + brain-off deployments still get
# a best-effort classification.
#
# IMPORTANT (2026-04-18 refactor): the classifier no longer writes
# these values to `ClassificationResult.intent` automatically. The
# classifier's job is PROJECT routing, not scope classification. Two
# categorisation axes, two owners — see v2/brain.py for the full
# contract (routing_class + scope_class).
_BUG_SIGNALS = (
    "bug", "error", "broken", "crash", "fail", "exception", "traceback",
    "stacktrace", "null", "undefined", "404", "500", "issue", "problem",
    "not working", "doesn't work", "wrong", "unorganized", "messy",
    "خطأ", "عطل", "مشكلة", "لا يعمل",
)
_FEATURE_SIGNALS = (
    "add ", "implement", "create ", "build ", "new feature", "support for",
    "enable ", "allow ", "introduce", "unified", "redesign",
    "أضف", "أضيف", "ميزة", "إضافة", "موحد", "مركز موحد",
)
_REFACTOR_SIGNALS = (
    "refactor", "clean up", "rewrite", "restructure", "simplify", "move ",
    "rename", "extract ", "inline ",
)
_QUESTION_SIGNALS = (
    "?", "how do", "how does", "why ", "what is", "what does", "can you explain",
    "كيف", "لماذا", "ما هو",
)


def infer_scope_class_heuristic(message_text: str) -> str:
    """
    Deterministic keyword-match scope guess. Returns one of
    bug | feature | refactor | question | unknown.

    Callers: use brain's `scope_class` FIRST. Only fall back to this
    when brain is disabled/unavailable/returned "unknown". NEVER call
    from inside the message_classifier itself — that broke the single-
    owner rule and was the 2026-04-18 chaos.

    Output enum matches v2.brain._SCOPE_CLASSES (minus "task" and
    "chat" — those require context this function doesn't have).
    """
    if not message_text:
        return "unknown"
    _lower = message_text.lower()
    # Order matters: feature signals win over bug signals when both
    # appear (a "new feature, fixes bug" message is a feature).
    if any(sig in _lower for sig in _FEATURE_SIGNALS):
        return "feature"
    if any(sig in _lower for sig in _BUG_SIGNALS):
        return "bug"
    if any(sig in _lower for sig in _REFACTOR_SIGNALS):
        return "refactor"
    if any(sig in _lower for sig in _QUESTION_SIGNALS):
        return "question"
    return "unknown"


# Back-compat alias so any stale import keeps working. Remove once
# external callers have migrated to the new name.
_infer_intent = infer_scope_class_heuristic


async def classify(
    message_text: str,
    constitution: str,
    projects: dict,
) -> ClassificationResult:
    """
    Classify a message to the right PROJECT. This function does NOT set
    `scope_class`/`intent` on the result — that's brain's job. The
    `intent` field on the returned ClassificationResult is left empty
    on paths that don't produce a deterministic value; the caller is
    responsible for consulting brain (or `infer_scope_class_heuristic`
    as a fallback) to fill it in.

    Strategy (Dijkstra-inspired — shortest path from task → code → project):
      1. Single project → instant, no lookup needed
      2. Domain URL match → instant, $0
      3. Code index search → query ALL projects, rank by ts_rank score, $0
      4. Repo map signatures → match function/class names from task, $0
      5. Heuristic fallback → keyword matching, $0

    No LLM call. Deterministic. Millisecond-fast.
    """
    return await _classify_impl(message_text, constitution, projects)


async def _classify_impl(
    message_text: str,
    constitution: str,
    projects: dict,
) -> ClassificationResult:
    """Inner classifier — see classify() for contract. Return paths may leave intent=''."""
    # If user has only one project, skip everything
    if len(projects) == 1:
        pid, pdata = next(iter(projects.items()))
        return ClassificationResult(
            project_id=pid,
            project_name=pdata.get("name", pid),
            is_cross_project=False,
            all_project_ids=[pid],
            intent="unknown",
            confidence=1.0,
            needs_clarification=False,
        )

    # If no projects, can't classify
    if not projects:
        return ClassificationResult(
            needs_clarification=True,
            clarification_question="You don't have any projects set up yet. Use the admin panel to create a project first.",
        )

    # ── Layer -1: Past classification corrections (learned from mistakes) ──
    try:
        import db as _cc_db
        # Extract tenant_id from any project
        _tenant = next((p.get("tenant_id", "") for p in projects.values() if p.get("tenant_id")), "")
        if _tenant:
            _correction = _cc_db.lookup_classification_correction(_tenant, message_text)
            if _correction and _correction.get("score", 0) > 0.1:
                _correct_pid = _correction["correct_project"]
                if _correct_pid in projects:
                    print(f"[classifier] Correction match: {projects[_correct_pid].get('name')} (score={_correction['score']:.2f}) (layer -1)", flush=True)
                    return ClassificationResult(
                        project_id=_correct_pid,
                        project_name=projects[_correct_pid].get("name", _correct_pid),
                        is_cross_project=False,
                        all_project_ids=[_correct_pid],
                        confidence=min(0.95, 0.7 + _correction["score"]),
                        reasoning=f"correction: was {_correction['wrong_project']}, corrected to {_correct_pid}",
                    )
    except Exception as _cc_err:
        print(f"[classifier] Correction lookup failed: {_cc_err}", flush=True)

    # ── Layer 0a: Beneficiary routing (who is this task for?) ──
    _beneficiary = _route_by_beneficiary(message_text, projects, constitution)
    if _beneficiary and _beneficiary.confidence >= 0.7:
        print(f"[classifier] Beneficiary: {_beneficiary.project_name} (confidence: {_beneficiary.confidence}) (layer 0a)", flush=True)
        # Don't short-circuit — use as strong boost for code graph
        # Only short-circuit if very high confidence AND matches "not_for" exclusion
        if _beneficiary.confidence >= 0.9:
            return _beneficiary

    # ── Layer 0: Constitution search (MEMORY.md + SKILLS.md knowledge) ──
    constitution_match = _route_by_constitution(message_text, projects, constitution)
    if constitution_match:
        print(f"[classifier] Constitution: {constitution_match.project_name} (confidence: {constitution_match.confidence}) (layer 0)", flush=True)
        if constitution_match.confidence >= 0.8:
            return constitution_match
        # Lower confidence → use as boost for code graph

    # ── Layer 1: Domain URL matching (hint only — doesn't short-circuit) ──
    domain_match = _match_by_domain(message_text, projects)
    if domain_match:
        print(f"[classifier] Domain hint: {domain_match.project_name} (layer 1)", flush=True)

    # ── Layer 2: Code index graph routing (Dijkstra-style) ──
    # Search the code_index across ALL projects at once.
    # The project with the highest aggregate relevance score wins.
    graph_result = _route_by_code_graph(message_text, projects)
    if graph_result:
        print(
            f"[classifier] Code graph: {graph_result.project_name} "
            f"(confidence: {graph_result.confidence}, cross: {graph_result.is_cross_project}, "
            f"reason: {graph_result.reasoning}) (layer 2)",
            flush=True,
        )
        # If beneficiary routing picked a DIFFERENT project with decent confidence,
        # and the code graph result is cross-project or low confidence,
        # prefer the beneficiary result (it understands WHO the task is for)
        if _beneficiary and _beneficiary.project_id != graph_result.project_id:
            if _beneficiary.confidence >= 0.7 and (
                graph_result.is_cross_project or graph_result.confidence < 0.8
            ):
                print(
                    f"[classifier] Beneficiary override: {_beneficiary.project_name} "
                    f"(beneficiary={_beneficiary.confidence:.2f} vs graph={graph_result.confidence:.2f})",
                    flush=True,
                )
                return _beneficiary
        return graph_result

    # ── Layer 3: Repo map signature matching ──
    sig_result = _route_by_signatures(message_text, projects)
    if sig_result:
        print(f"[classifier] Signature match: {sig_result.project_name} (layer 3)", flush=True)
        return sig_result

    # ── Layer 4: Domain match fallback (if code graph found nothing) ──
    if domain_match:
        print(f"[classifier] Using domain match fallback: {domain_match.project_name} (layer 4)", flush=True)
        return domain_match

    # ── Layer 5: LLM classification (when all deterministic layers failed) ──
    try:
        import json as _cls_json

        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
        # Build compact project list for LLM
        _proj_list = "\n".join(f"- {pid}: {p.get('name',pid)} ({', '.join(p.get('repos',{}).keys())})"
                               for pid, p in projects.items())
        _mc1_model, _ = _get_litellm_model("classification")
        # Tiny JSON output — cap small. Requesting model_out_limit (64000
        # for haiku) trips Bedrock's per-model request ceiling (>10000
        # → 400), same failure class as intent_router. See that fix.
        _raw = quick_llm(
            messages=[{"role": "user", "content": (
                f"Projects:\n{_proj_list}\n\n"
                f"Message: {message_text[:300]}\n\n"
                "Which project handles this? Reply JSON: {\"project_id\": \"...\", \"confidence\": 0.0-1.0}"
            )}],
            task_type="classification", max_tokens=min(model_out_limit(_mc1_model), 2000),
        )
        if not _raw:
            raise ValueError("empty LLM response")
        if _raw.startswith("```"):
            _raw = _raw.split("\n", 1)[1] if "\n" in _raw else _raw[3:]
        if _raw.endswith("```"):
            _raw = _raw[:-3]
        _parsed = _cls_json.loads(_raw.strip())
        _llm_pid = _parsed.get("project_id", "")
        _llm_conf = float(_parsed.get("confidence", 0.5))
        if _llm_pid in projects:
            print(f"[classifier] LLM: {projects[_llm_pid].get('name')} (conf={_llm_conf}) (layer 5)", flush=True)
            return ClassificationResult(
                project_id=_llm_pid,
                project_name=projects[_llm_pid].get("name", _llm_pid),
                is_cross_project=False,
                all_project_ids=[_llm_pid],
                confidence=min(0.85, _llm_conf),
                reasoning="llm_classification",
            )
    except Exception as _llm_err:
        print(f"[classifier] LLM classification failed: {_llm_err}", flush=True)

    # ── Layer 6: Heuristic fallback (keyword matching — last resort) ──
    print("[classifier] Using heuristic fallback (layer 6)", flush=True)
    return _heuristic_fallback(message_text, projects)


# ═══════════════════════════════════════════════════════════════════════════
# Layer 2: Code Index Graph Routing
# ═══════════════════════════════════════════════════════════════════════════

# Cross-project threshold: if the #2 project scores above this fraction
# of #1's score, the task likely spans both projects.
CROSS_PROJECT_RATIO = 0.85  # #2 >= 85% of #1 → cross-project (was 0.6 — too aggressive)
MIN_CONFIDENCE = 0.4        # Below this, fall through to next layer

# Gap 2.1 floor: cross-project must have real evidence, not just a
# ratio tie on tiny hit counts. Two projects with 1 hit each match by
# pure chance on common keywords — demote to single project instead.
MIN_CROSS_PROJECT_HITS = 8


def _cross_project_verification_enabled() -> bool:
    """Gate LLM verification of cross-project decisions. Off by default
    so we don't spend LLM on every multi-project tenant until we've
    measured false-positive rate. Toggle via CROSS_PROJECT_LLM_VERIFY=1."""
    import os as _cp_os
    return (_cp_os.getenv("CROSS_PROJECT_LLM_VERIFY", "0") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _verify_cross_project_with_llm(
    message: str, candidate_pids: list[str], projects: dict,
) -> bool:
    """Ask a fast model: does this task REQUIRE changes in all of the
    candidate projects, or is one primary and the others are mentions
    for context? Returns True if LLM agrees it's cross-project, False
    otherwise. On any error, defaults to True (fail-open — the legacy
    cross-project behavior) so a verification outage doesn't regress
    routing."""
    try:
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
    except Exception:
        return True  # can't verify — trust the classifier
    _mc2_model, _ = _get_litellm_model("metadata")

    _plines = []
    for pid in candidate_pids:
        p = projects.get(pid, {})
        _role = ""
        try:
            _claude = (p.get("context") or "")[:500]
            if _claude:
                _role = f" — {_claude.splitlines()[0][:120].strip()}"
        except Exception:
            pass
        _plines.append(f"- {p.get('name', pid)}{_role}")
    _plist = "\n".join(_plines)

    try:
        raw = quick_llm(
            messages=[{
                "role": "user",
                "content": (
                    "You are deciding whether a task REQUIRES code changes in "
                    "multiple projects, or only one.\n\n"
                    f"Candidate projects:\n{_plist}\n\n"
                    f"Task: {message[:800]}\n\n"
                    "A task is cross-project ONLY when real code must change "
                    "in each listed project to deliver it — e.g. a feature "
                    "that adds a backend endpoint AND a frontend page. "
                    "A task is NOT cross-project if the user merely mentions "
                    "another project for context, comparison, or 'also has '.\n\n"
                    "Answer with exactly one word: CROSS or SINGLE."
                ),
            }],
            task_type="metadata",
            max_tokens=model_out_limit(_mc2_model),
        )
        ans = (raw or "").strip().upper()
        # Accept CROSS, YES, BOTH, MULTI as cross-project signals;
        # treat anything else (including empty) as single-project.
        return ans.startswith(("CROSS", "YES", "BOTH", "MULTI"))
    except Exception as _e:
        print(f"[classifier] cross-project LLM verify failed: {_e}", flush=True)
        return True  # fail-open to legacy behavior


def _translate_to_search_terms(message: str) -> list[str]:
    """
    When the user's message is entirely non-ASCII (Arabic, Turkish, etc.),
    use a fast LLM call to extract English code-search keywords.
    """
    try:
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
        _mc3_model, _ = _get_litellm_model("metadata")
        resp = quick_llm(
            messages=[{
                "role": "user",
                "content": (
                    "Extract 3-6 English technical keywords from this message for searching code. "
                    "Return ONLY the keywords separated by spaces. No explanation.\n\n"
                    f"{message[:500]}"
                ),
            }],
            task_type="metadata",
            max_tokens=model_out_limit(_mc3_model),
        )
        if resp:
            terms = [w.strip().lower() for w in resp.split() if w.strip().isascii() and len(w.strip()) >= 2]
            if terms:
                print(f"[classifier] Translated non-ASCII terms: {terms[:6]}", flush=True)
                return terms[:6]
    except Exception as e:
        print(f"[classifier] Translation failed: {e}", flush=True)
    return []


def _extract_search_terms(message: str) -> list[str]:
    """
    Extract meaningful search terms from a user message.
    Strips common words, keeps technical terms, file names, error keywords.
    """
    import re

    # Strip ALL URL-like patterns aggressively
    clean = re.sub(r'https?://\S+', '', message)
    clean = re.sub(r'//\S+', '', clean)
    clean = re.sub(r'\S+\.\S+\.\S+\S*', '', clean)
    clean = re.sub(r'\S+\.com\S*', '', clean)
    clean = re.sub(r'\S+\.net\S*', '', clean)
    clean = re.sub(r'\S+\.org\S*', '', clean)
    # Strip emojis, punctuation noise
    clean = re.sub(r'[^\w\s./\-@#]', ' ', clean)

    # Split on whitespace
    words = clean.lower().split()

    # Stop words — common in both English and Arabic task descriptions
    _STOP = frozenset({
        "the", "a", "an", "is", "are", "was", "were", "be", "been",
        "have", "has", "had", "do", "does", "did", "will", "would",
        "can", "could", "should", "may", "might", "shall",
        "i", "me", "my", "we", "our", "you", "your", "he", "she", "it",
        "they", "them", "this", "that", "these", "those",
        "in", "on", "at", "to", "for", "of", "with", "from", "by",
        "not", "no", "but", "and", "or", "if", "when", "while",
        "what", "how", "why", "where", "which", "who",
        "just", "also", "very", "too", "so", "up", "out",
        # Arabic stop words
        "في", "من", "على", "إلى", "هذا", "هذه", "الـ", "مش", "كل",
        "اللي", "يا", "مو", "بس", "كان", "عن", "هل", "لا", "نعم",
    })

    # Arabic → English tech term mapping for code search
    _AR_TECH = {
        "الايميل": "email", "ايميل": "email", "بريد": "email",
        "تسجيل": "login auth", "دخول": "login", "خروج": "logout",
        "صفحة": "page", "زر": "button", "رابط": "url link",
        "خطأ": "error", "مشكلة": "error bug", "بطيء": "slow performance",
        "قاعدة": "database", "بيانات": "data", "سيرفر": "server",
        "دفع": "payment", "فاتورة": "invoice", "سعر": "price",
    }

    # Two buckets: technical terms first (high signal), then generic words
    tech_terms = []
    generic_terms = []

    # Extra English stop words — common in translated text, zero search value
    _EN_GENERIC = frozenset({
        "previously", "currently", "now", "all", "everything", "stored",
        "moved", "way", "correct", "problem", "issue", "there", "being",
        "sent", "sending", "working", "here", "want", "need", "get",
        "make", "still", "already", "always", "never", "every", "some",
    })

    for w in words:
        if len(w) < 2:
            continue
        if w in _STOP or w in _EN_GENERIC:
            continue
        # Split double-underscore env var patterns: SES__AccessKey → SES, AccessKey
        if "__" in w:
            parts = w.split("__")
            tech_terms.extend(p.lower() for p in parts if len(p) >= 2)
            continue
        # Translate Arabic tech terms
        if w in _AR_TECH:
            tech_terms.extend(_AR_TECH[w].split())
            continue
        # CamelCase or UPPER_CASE → technical
        if any(c.isupper() for c in w[1:]) or w.isupper():
            tech_terms.append(w.lower())
        else:
            generic_terms.append(w)

    # File paths and extensions → technical (use cleaned text, not original)
    paths = re.findall(r'[\w/]+\.[\w]+', clean)
    tech_terms.extend(p.lower() for p in paths)

    # Technical terms first, then generic — deduplicated
    all_terms = tech_terms + generic_terms
    seen = set()
    unique = []
    for t in all_terms:
        if t not in seen:
            seen.add(t)
            unique.append(t)

    return unique[:10]


def _ensure_repos_fresh(projects: dict):
    """
    Ensure all project repos are synced before routing.
    The graph router is only as good as the data it searches.
    Uses the staleness check — only pulls if >5min since last pull.

    Each project carries its own tenant_id so the GitHub App
    installation token is resolved per-tenant (not the global PAT,
    which caused the Example 2026-05-14 anonymous-clone failure when
    /workspaces was wiped by an instance replacement).
    """
    try:
        from workspace.local_repo import get_manager
        for pid, pdata in projects.items():
            repos = pdata.get("repos", {})
            if not repos:
                continue
            _tid = pdata.get("tenant_id", "") or ""
            _tok = get_github_token(_tid) if _tid else (get_github_token() or "")  # noqa: empty-tenant-token
            mgr = get_manager(pid, repos, _tok, tenant_id=_tid)
            for alias in repos:
                try:
                    # ensure_repo checks staleness internally — no-op if fresh
                    mgr.ensure_repo(alias)
                except Exception:
                    pass  # Clone/pull failure shouldn't block routing
    except Exception as e:
        print(f"[classifier] Repo sync failed (non-blocking): {e}", flush=True)


def _route_by_live_grep(terms: list[str], projects: dict) -> ClassificationResult | None:
    """
    Fallback: when code_index is empty, grep the live local clones directly.
    Slower than code_index (~200ms vs ~5ms) but always fresh.
    """
    from workspace.local_repo import get_manager
    from workspace.safe_subprocess import safe_run

    search_pattern = "|".join(terms[:4])  # grep OR pattern
    if not search_pattern:
        return None

    project_scores: dict[str, int] = {}

    for pid, pdata in projects.items():
        repos = pdata.get("repos", {})
        if not repos:
            continue
        try:
            # Per-tenant token so each project resolves its own
            # GitHub App installation (private-repo safe).
            _tid = pdata.get("tenant_id", "") or ""
            _tok = get_github_token(_tid) if _tid else (get_github_token() or "")  # noqa: empty-tenant-token
            mgr = get_manager(pid, repos, _tok, tenant_id=_tid)
        except Exception:
            continue

        score = 0
        for alias in repos:
            try:
                repo_path = mgr.ensure_repo(alias)
                result = safe_run(
                    ["grep", "-rl", "-E", search_pattern, "--include=*.py",
                     "--include=*.ts", "--include=*.tsx", "--include=*.js",
                     "--include=*.cs", "--include=*.go", "--include=*.java",
                     "--include=*.conf", "--include=*.yaml", "--include=*.yml"],
                    cwd=str(repo_path),
                    deadline_seconds=60,
                )
                hits = len(result.stdout.strip().splitlines()) if result.stdout.strip() else 0
                score += hits
            except Exception:
                continue

        if score > 0:
            project_scores[pid] = score

    if not project_scores:
        return None

    ranked = sorted(project_scores.items(), key=lambda x: -x[1])
    top_pid, top_score = ranked[0]

    if len(ranked) >= 2:
        second_pid, second_score = ranked[1]
        ratio = second_score / top_score if top_score > 0 else 0
        if ratio >= CROSS_PROJECT_RATIO:
            cross_pids = [pid for pid, s in ranked if s >= top_score * 0.3]
            total_hits = top_score + second_score  # grep scores ARE hit counts here
            # Gap 2.1: same floor + LLM verify as the code-graph path.
            if total_hits < MIN_CROSS_PROJECT_HITS:
                print(
                    f"[classifier] live_grep cross rejected: only {total_hits} "
                    f"total hits — demoting to single project",
                    flush=True,
                )
            elif (_cross_project_verification_enabled()
                  and not _verify_cross_project_with_llm("", cross_pids, projects)):
                # Note: we don't have `message` in scope here, so LLM
                # verification with empty message effectively defaults
                # to True (fail-open). Keeping the call for symmetry;
                # the floor above is the real guard on this path.
                pass
            else:
                return ClassificationResult(
                    project_id=top_pid,
                    project_name=projects.get(top_pid, {}).get("name", top_pid),
                    is_cross_project=True,
                    all_project_ids=cross_pids,
                    confidence=0.7,
                    reasoning=f"live_grep cross: scores={dict(ranked[:3])}",
                )

    return ClassificationResult(
        project_id=top_pid,
        project_name=projects.get(top_pid, {}).get("name", top_pid),
        is_cross_project=False,
        all_project_ids=[top_pid],
        confidence=min(0.85, 0.5 + 0.05 * top_score),
        reasoning=f"live_grep: {top_score} file hits",
    )


def _route_by_code_graph(message: str, projects: dict) -> ClassificationResult | None:
    """
    Dijkstra-style routing: search code_index across ALL projects at once.
    Returns the project whose files best match the task keywords.

    Algorithm:
      1. Ensure repos are synced (pull if stale)
      2. Extract search terms from user message
      3. Query code_index with ts_rank across all project_ids
      4. Aggregate score per project (SUM of ts_rank + COUNT of matching files)
      5. If top project score >> #2 → single project
      6. If top two are close → cross-project
      7. If code_index is empty → fall back to live grep on local clones
    """
    terms = _extract_search_terms(message)
    if not terms:
        return None

    # Ensure repos are fresh before routing
    _ensure_repos_fresh(projects)

    # ── Pre-check: if message contains an API endpoint, scan ALL projects (cross-project) ──
    # An endpoint touches backend (implements route) AND frontend (calls it) — analyze ALL.
    import re as _ep_re
    _endpoint_matches = _ep_re.findall(r'/(?:v\d+|api)/[\w\-/]+', message)
    if _endpoint_matches:
        _ep_path = _endpoint_matches[0]  # e.g., "/v2/assigned-training"

        import os as _ep_os

        from workspace.safe_subprocess import safe_run as _ep_safe_run
        _ws_base = _ep_os.path.join(_ep_os.environ.get("SQUADCODE_BASE", "/app/.squadcode"), "data", "workspaces")
        _ep_search = _ep_path.lstrip("/")  # "v2/assigned-training"
        _ep_results = {}  # pid → {be_hits, fe_hits}
        project_ids = list(projects.keys())
        for _pid in project_ids:
            for _rname in (projects[_pid].get("repos") or {}).keys():
                _rpath = _ep_os.path.join(_ws_base, _pid, _rname)
                if not _ep_os.path.isdir(_rpath):
                    continue
                try:
                    _gr_be = _ep_safe_run(
                        ["grep", "-rl", _ep_search, _rpath,
                         "--include=*.cs", "--include=*.py", "--include=*.java",
                         "--include=*.go", "--include=*.rb", "--include=*.php"],
                        deadline_seconds=60,
                    )
                    _be_hits = len([l for l in _gr_be.stdout.strip().split("\n") if l.strip()])
                    _gr_fe = _ep_safe_run(
                        ["grep", "-rl", _ep_search, _rpath,
                         "--include=*.ts", "--include=*.tsx", "--include=*.js",
                         "--include=*.jsx", "--include=*.vue"],
                        deadline_seconds=60,
                    )
                    _fe_hits = len([l for l in _gr_fe.stdout.strip().split("\n") if l.strip()])
                    if _be_hits + _fe_hits > 0:
                        _ep_results[_pid] = {"be_hits": _be_hits, "fe_hits": _fe_hits}
                except Exception:
                    pass

        if _ep_results:
            # All projects that reference this endpoint get analyzed
            _all_ep_pids = list(_ep_results.keys())
            # Primary = backend (implements the route), but ALL get analyzed
            _backend_pids = [p for p, d in _ep_results.items() if d["be_hits"] > 0]
            _primary = _backend_pids[0] if _backend_pids else _all_ep_pids[0]
            _primary_name = projects.get(_primary, {}).get("name", _primary)
            _is_cross = len(_all_ep_pids) > 1

            _log_parts = [f"{projects.get(p,{}).get('name',p)}(be:{d['be_hits']} fe:{d['fe_hits']})" for p, d in _ep_results.items()]
            print(f"[classifier] Endpoint scan: {_ep_path} → {', '.join(_log_parts)}, cross={_is_cross} (layer endpoint)", flush=True)

            return ClassificationResult(
                project_id=_primary,
                project_name=_primary_name,
                is_cross_project=_is_cross,
                all_project_ids=_all_ep_pids,
                confidence=0.95,
                reasoning=f"endpoint_scan: {_ep_path} found in {len(_all_ep_pids)} projects, primary={_primary_name}",
            )

    # Build search query — only ASCII terms (code is in English, Arabic won't match)
    ascii_terms = [t for t in terms if t.isascii()]
    if not ascii_terms:
        # All terms are non-ASCII (Arabic/Turkish/etc.) — ask LLM for English keywords
        ascii_terms = _translate_to_search_terms(message)
    if not ascii_terms:
        return None
    search_query = " ".join(ascii_terms[:6])
    project_ids = list(projects.keys())
    if not project_ids:
        return None

    try:
        import db as _db
        with _db.get_cursor() as cur:
            # Single query across ALL projects — the graph traversal
            placeholders = ",".join(["%s"] * len(project_ids))
            cur.execute(f"""
                SELECT project_id,
                       SUM(ts_rank(search_vector, plainto_tsquery('english', %s))) as total_score,
                       COUNT(*) as hit_count,
                       array_agg(DISTINCT file_path ORDER BY file_path) as files
                FROM code_index
                WHERE project_id IN ({placeholders})
                  AND search_vector @@ plainto_tsquery('english', %s)
                GROUP BY project_id
                ORDER BY total_score DESC
            """, (search_query, *project_ids, search_query))

            rows = cur.fetchall()

        if not rows:
            # tsvector found nothing — try content ILIKE as fallback (catches hyphenated terms, paths)
            print("[classifier] tsvector returned no results — trying content ILIKE", flush=True)
            try:
                _like_conditions = " OR ".join(["content ILIKE %s"] * min(len(ascii_terms), 4))
                _like_params = [f"%{t}%" for t in ascii_terms[:4]]
                cur.execute(f"""
                    SELECT project_id, COUNT(*) as hit_count
                    FROM code_index
                    WHERE project_id IN ({placeholders})
                      AND ({_like_conditions})
                    GROUP BY project_id
                    ORDER BY hit_count DESC
                """, (*project_ids, *_like_params))
                _like_rows = cur.fetchall()
                if _like_rows:
                    rows = [{"project_id": r["project_id"], "total_score": float(r["hit_count"]), "hit_count": r["hit_count"], "files": []} for r in _like_rows]
                    print(f"[classifier] Content ILIKE found {len(rows)} projects", flush=True)
            except Exception as _like_err:
                print(f"[classifier] Content ILIKE failed: {_like_err}", flush=True)

        if not rows:
            print("[classifier] Code index returned no results — falling back to live grep", flush=True)
            return _route_by_live_grep(terms, projects)

        # Build scored results: [(project_id, score, hit_count, files)]
        scored = []
        for row in rows:
            pid = row["project_id"]
            total_score = float(row["total_score"] or 0)
            hit_count = row["hit_count"] or 0
            files = row["files"] or []
            # Combined score: relevance × breadth (more matching files = more relevant)
            combined = total_score * (1 + 0.1 * min(hit_count, 20))
            scored.append((pid, combined, hit_count, files))

        if not scored:
            return None

        top_pid, top_score, top_hits, top_files = scored[0]

        # Determine confidence and cross-project status
        if len(scored) == 1:
            # Only one project matched — high confidence single project
            confidence = min(0.95, 0.6 + 0.05 * top_hits)
            return ClassificationResult(
                project_id=top_pid,
                project_name=projects.get(top_pid, {}).get("name", top_pid),
                is_cross_project=False,
                all_project_ids=[top_pid],
                intent="unknown",
                confidence=confidence,
                reasoning=f"code_graph: {top_hits} file hits, score={top_score:.3f}",
            )

        # Multiple projects matched — check if cross-project
        second_pid, second_score, second_hits, _ = scored[1]
        ratio = second_score / top_score if top_score > 0 else 0

        if ratio >= CROSS_PROJECT_RATIO:
            # Close scores — candidate cross-project. Gap 2.1: the
            # code-graph signal can tie projects that only share
            # incidental keywords ("user", "login") with the primary
            # target. Before committing to a cross-project run (which
            # fans out parallel sub-agents and can auto-escalate to a
            # feature sprint) we demand real evidence:
            #
            #   1. Hit-count floor. If the combined hits are below
            #      MIN_CROSS_PROJECT_HITS, a second project tying the
            #      top one is almost certainly keyword coincidence, not
            #      a genuine multi-project task. Fall through to
            #      single-project.
            #   2. LLM verification (opt-in via CROSS_PROJECT_LLM_VERIFY=1
            #      env var). Ask a fast model to decide whether the
            #      task *requires* work in both projects, or mentions
            #      one for context only. Cost: one metadata-tier call
            #      per cross-project candidate (~$0.0005).
            cross_pids = [s[0] for s in scored if s[1] >= top_score * 0.3]
            total_hits = top_hits + second_hits

            if total_hits < MIN_CROSS_PROJECT_HITS:
                print(
                    f"[classifier] cross-project rejected: only {total_hits} total "
                    f"hits (floor={MIN_CROSS_PROJECT_HITS}) — demoting to single project",
                    flush=True,
                )
                confidence = min(0.9, 0.55 + 0.05 * top_hits)
                return ClassificationResult(
                    project_id=top_pid,
                    project_name=projects.get(top_pid, {}).get("name", top_pid),
                    is_cross_project=False,
                    all_project_ids=[top_pid],
                    intent="unknown",
                    confidence=confidence,
                    reasoning=(
                        f"code_graph: {top_hits} hits (demoted from cross: "
                        f"ratio={ratio:.2f} but total={total_hits} < floor)"
                    ),
                )

            if _cross_project_verification_enabled():
                if not _verify_cross_project_with_llm(message, cross_pids, projects):
                    print(
                        "[classifier] cross-project rejected by LLM verification — "
                        "demoting to single project",
                        flush=True,
                    )
                    confidence = min(0.9, 0.55 + 0.03 * top_hits)
                    return ClassificationResult(
                        project_id=top_pid,
                        project_name=projects.get(top_pid, {}).get("name", top_pid),
                        is_cross_project=False,
                        all_project_ids=[top_pid],
                        intent="unknown",
                        confidence=confidence,
                        reasoning=(
                            f"code_graph: primary project (LLM rejected cross; "
                            f"ratio={ratio:.2f})"
                        ),
                    )

            return ClassificationResult(
                project_id=top_pid,  # Primary project
                project_name=projects.get(top_pid, {}).get("name", top_pid),
                is_cross_project=True,
                all_project_ids=cross_pids,
                intent="unknown",
                confidence=min(0.9, 0.5 + 0.03 * total_hits),
                reasoning=f"code_graph cross: #{1}={top_score:.3f}({top_hits}hits) #{2}={second_score:.3f}({second_hits}hits) ratio={ratio:.2f}",
            )
        else:
            # Top project dominates
            confidence = min(0.95, 0.6 + 0.05 * top_hits - 0.1 * ratio)
            if confidence < MIN_CONFIDENCE:
                return None  # Not confident enough, fall through
            return ClassificationResult(
                project_id=top_pid,
                project_name=projects.get(top_pid, {}).get("name", top_pid),
                is_cross_project=False,
                all_project_ids=[top_pid],
                intent="unknown",
                confidence=confidence,
                reasoning=f"code_graph: {top_hits} hits, score={top_score:.3f}, ratio={ratio:.2f}",
            )

    except Exception as e:
        print(f"[classifier] Code graph routing failed: {e}", flush=True)
        return None


# ═══════════════════════════════════════════════════════════════════════════
# Layer 3: Repo Map Signature Routing
# ═══════════════════════════════════════════════════════════════════════════

def _route_by_signatures(message: str, projects: dict) -> ClassificationResult | None:
    """
    Match function names, class names, and route patterns from repo_map
    against the user's message. If the user says "getUserById is broken",
    find which project contains that symbol.
    """
    try:
        from indexer.repo_map import load_all_maps
    except ImportError:
        return None

    msg_lower = message.lower()
    project_scores: dict[str, int] = {}  # {pid: match_count}

    for pid in projects:
        maps = load_all_maps(pid)
        if not maps:
            continue

        score = 0
        for repo_name, rmap in maps.items():
            sigs = rmap.get("key_signatures", {})
            for file_path, func_names in sigs.items():
                for name in func_names:
                    if name.lower() in msg_lower:
                        score += 2  # Direct function name match = strong signal
                    # Also check camelCase → space-separated match
                    # e.g., "getUserById" matches "get user by id"
                    import re
                    parts = re.sub(r'([A-Z])', r' \1', name).lower().split()
                    if len(parts) >= 2 and all(p in msg_lower for p in parts):
                        score += 1

            # Check tech stack match
            tech = rmap.get("tech_stack", [])
            for t in tech:
                if t.lower() in msg_lower:
                    score += 1

        if score > 0:
            project_scores[pid] = score

    if not project_scores:
        return None

    # Rank by score
    ranked = sorted(project_scores.items(), key=lambda x: -x[1])
    top_pid, top_score = ranked[0]

    if len(ranked) >= 2:
        second_pid, second_score = ranked[1]
        ratio = second_score / top_score if top_score > 0 else 0
        if ratio >= CROSS_PROJECT_RATIO:
            cross_pids = [pid for pid, s in ranked if s >= top_score * 0.3]
            return ClassificationResult(
                project_id=top_pid,
                project_name=projects.get(top_pid, {}).get("name", top_pid),
                is_cross_project=True,
                all_project_ids=cross_pids,
                confidence=0.7,
                reasoning=f"signature match cross: scores={dict(ranked[:3])}",
            )

    return ClassificationResult(
        project_id=top_pid,
        project_name=projects.get(top_pid, {}).get("name", top_pid),
        is_cross_project=False,
        all_project_ids=[top_pid],
        confidence=min(0.85, 0.5 + 0.1 * top_score),
        reasoning=f"signature match: {top_score} hits",
    )


# ═══════════════════════════════════════════════════════════════════════════
# LLM classifier (kept as dead code — no longer called, zero cost)
# ═══════════════════════════════════════════════════════════════════════════

async def _call_llm(system_prompt: str, user_message: str) -> str:
    """Call LLM for classification. Uses 3-tier fallback."""
    import asyncio

    from claude_runner import model_out_limit
    from v2.api_client import get_anthropic_client
    client, model, client_type = get_anthropic_client("classification")
    if not client:
        raise RuntimeError("No working API client available")

    # Anthropic client is synchronous — run in thread pool to avoid blocking event loop.
    # asyncio.to_thread propagates contextvars (tenant_id/spec_id) for
    # cost attribution; run_in_executor + lambda does NOT.
    response = await asyncio.to_thread(
        client.messages.create,
        model=model,
        max_tokens=model_out_limit(model),
        temperature=0,
        system=system_prompt,
        messages=[{"role": "user", "content": user_message}],
    )

    return response.content[0].text


def _parse_result(text: str, projects: dict) -> ClassificationResult:
    """Parse LLM JSON output into ClassificationResult."""
    # Extract JSON from response (handle markdown code blocks)
    clean = text.strip()
    if "```json" in clean:
        clean = clean.split("```json")[1].split("```")[0].strip()
    elif "```" in clean:
        clean = clean.split("```")[1].split("```")[0].strip()

    try:
        data = json.loads(clean)
    except json.JSONDecodeError:
        print(f"[classifier] Failed to parse JSON ({text_tag(clean)})")
        return _heuristic_fallback("", projects)

    # Validate project_id exists
    pid = data.get("project_id", "")
    if pid and pid not in projects:
        # Try to match by name
        for real_pid, pdata in projects.items():
            if pdata.get("name", "").lower() == data.get("project_name", "").lower():
                pid = real_pid
                break
        else:
            pid = ""

    all_pids = data.get("all_project_ids", [])
    if not all_pids and pid:
        all_pids = [pid]

    return ClassificationResult(
        project_id=pid,
        project_name=data.get("project_name", projects.get(pid, {}).get("name", "")),
        is_cross_project=data.get("is_cross_project", False),
        all_project_ids=all_pids,
        intent=data.get("intent", "unknown"),
        confidence=data.get("confidence", 0.5),
        needs_clarification=data.get("needs_clarification", False),
        clarification_question=data.get("clarification_question", ""),
        reasoning=data.get("reasoning", ""),
    )


def _build_routing_summary(projects: dict, constitution: str) -> str:
    """
    Build a compact routing summary for the classifier.

    Each project gets: name, ID, repos, tech stack, and type (frontend/backend).
    This gives the classifier enough signal to route correctly.
    """
    lines = []

    for pid, pdata in projects.items():
        name = pdata.get("name", pid)
        repos = pdata.get("repos", {})
        repo_names = ", ".join(repos.keys()) or "—"
        repo_urls = ", ".join(repos.values())

        # Pull a relevant excerpt from the constitution for this project.
        excerpt = ""
        marker = f"Project: `{pid}`"
        alt_marker = f"## {name}"
        for m in (marker, alt_marker):
            idx = constitution.find(m)
            if idx != -1:
                chunk = constitution[idx: idx + 500].strip()
                end = chunk.find("\n---")
                if end > 0:
                    chunk = chunk[:end]
                excerpt = chunk
                break

        # Detect project type from repo names, URLs, and context
        _all_text = (name + " " + repo_names + " " + repo_urls + " " + excerpt).lower()
        _fe_signals = ["angular", "react", "vue", "next", "frontend", "website", "web", ".tsx", ".jsx", "component", "scss", "tailwind"]
        _be_signals = ["api", "backend", "server", ".net", "asp.net", "django", "flask", "rails", "spring", "controller", "service", "repository", ".cs", ".java"]
        _fe_score = sum(1 for s in _fe_signals if s in _all_text)
        _be_score = sum(1 for s in _be_signals if s in _all_text)

        if _fe_score > _be_score:
            _type = "FRONTEND (UI, pages, buttons, components, routing, styles)"
        elif _be_score > _fe_score:
            _type = "BACKEND (API, database, controllers, services, authentication)"
        else:
            _type = "UNKNOWN"

        # Include domain URLs so LLM can also match by domain
        _domains = pdata.get("domain_urls") or []
        _domain_str = ", ".join(_domains) if _domains else ""

        card = f"Project: {name} (id: {pid})\nRepos: {repo_names}\nType: {_type}"
        if _domain_str:
            card += f"\nDomains: {_domain_str}"
        if excerpt:
            card += f"\n{excerpt[:300]}"

        lines.append(card[:500])

    return "\n\n---\n\n".join(lines)


def _route_by_beneficiary(message_text: str, projects: dict, constitution: str) -> ClassificationResult | None:
    """
    Layer 0a: Route by who the task is for (beneficiary).
    Parses Business Role sections from constitution to match beneficiary signals
    against the task text. Fast, deterministic, no LLM.
    """
    import re as _ben_re

    msg_lower = message_text.lower()

    # Extract Business Role sections from constitution per project
    # Format in CLAUDE.md: ## Business Role\n**Purpose:**...\n**Beneficiary signals:**...
    _project_scores: dict[str, float] = {}
    _project_not_for: dict[str, list[str]] = {}

    for pid, pdata in projects.items():
        pname = pdata.get("name", pid).lower()

        # Find this project's section in the constitution
        # Look for "## Project: `{pid}`" or project name followed by Business Role
        _section_pattern = rf'(?:Project:\s*`?{_ben_re.escape(pid)}`?|{_ben_re.escape(pdata.get("name", pid))})'
        _section_match = _ben_re.search(_section_pattern, constitution, _ben_re.IGNORECASE)
        if not _section_match:
            continue

        # Extract text from this project's section until next project
        _start = _section_match.start()
        _next_project = _ben_re.search(r'\n## Project:', constitution[_start + 10:])
        _end = _start + 10 + _next_project.start() if _next_project else len(constitution)
        _section = constitution[_start:_end]

        # Extract beneficiary signals
        _signals_match = _ben_re.search(
            r'\*\*Beneficiary signals:\*\*\s*(.+?)(?:\n\n|\n\*\*|\Z)',
            _section, _ben_re.DOTALL,
        )
        if _signals_match:
            _signals = [s.strip().lower() for s in _signals_match.group(1).split(",") if s.strip()]
            score = 0
            for sig in _signals:
                if sig and sig in msg_lower:
                    score += 3
            _project_scores[pid] = score

        # Extract NOT for
        _notfor_match = _ben_re.search(
            r'\*\*NOT for:\*\*\s*(.+?)(?:\n\n|\n\*\*|\Z)',
            _section, _ben_re.DOTALL,
        )
        if _notfor_match:
            _project_not_for[pid] = [
                s.strip().lower() for s in _notfor_match.group(1).split(",") if s.strip()
            ]

    if not _project_scores:
        return None

    # Find best match
    _best_pid = max(_project_scores, key=_project_scores.get)
    _best_score = _project_scores[_best_pid]

    if _best_score < 3:
        return None

    # Check if any project explicitly excludes the beneficiary
    # e.g., task says "admin report" but Student Portal says "NOT for: Admins"
    _excluded_pids = set()
    for pid, not_for_list in _project_not_for.items():
        for exclusion in not_for_list:
            if exclusion in msg_lower:
                _excluded_pids.add(pid)

    # If best match is excluded, skip it
    if _best_pid in _excluded_pids:
        # Try next best
        _sorted = sorted(
            ((pid, s) for pid, s in _project_scores.items() if pid not in _excluded_pids and s > 0),
            key=lambda x: -x[1],
        )
        if _sorted:
            _best_pid, _best_score = _sorted[0]
        else:
            return None

    _confidence = min(0.95, 0.5 + (_best_score * 0.05))

    return ClassificationResult(
        project_id=_best_pid,
        project_name=projects[_best_pid].get("name", _best_pid),
        is_cross_project=False,
        all_project_ids=[_best_pid],
        confidence=_confidence,
        reasoning=f"beneficiary_signals (score={_best_score})",
    )


def _route_by_constitution(message_text: str, projects: dict, constitution: str) -> ClassificationResult | None:
    """
    Layer 0: Search MEMORY.md task headers and SKILLS.md project mappings
    in the constitution text. Structured parse, not fuzzy matching.

    MEMORY.md headers: '## Task description (date) [project_name]'
    SKILLS.md: '- **project_name** → Backend/Frontend (stack)'
    """
    import re
    if not constitution:
        return None

    msg_lower = message_text.lower()

    # Strip URLs from message for keyword extraction
    msg_clean = re.sub(r'https?://\S+', '', msg_lower)
    msg_words = set(re.findall(r'\b\w{3,}\b', msg_clean))
    if not msg_words:
        return None

    # Build project name → id mapping
    name_to_pid = {}
    for pid, pdata in projects.items():
        name_to_pid[pdata.get("name", "").lower()] = pid

    # 1. Parse MEMORY.md task headers: ## Task description (date) [project_name]
    #    Score each project by how many message keywords appear in its task headers
    project_scores: dict[str, float] = {}
    memory_headers = re.findall(r'^## (.+?) \(\d{4}-\d{2}-\d{2}\) \[(\w+)\]', constitution, re.MULTILINE)

    for header_text, project_name in memory_headers:
        pid = name_to_pid.get(project_name.lower())
        if not pid:
            continue
        header_words = set(re.findall(r'\b\w{3,}\b', header_text.lower()))
        overlap = msg_words & header_words
        if overlap:
            # Weight by number of matching words — more overlap = stronger signal
            score = len(overlap) / max(len(msg_words), 1)
            project_scores[pid] = max(project_scores.get(pid, 0), score)

    # 2. Parse SKILLS.md project mappings: '- **name** → Backend (stack)'
    skills_mappings = re.findall(r'\*\*(\w+)\*\* *→ *(\w+)', constitution)
    for proj_name, proj_type in skills_mappings:
        pid = name_to_pid.get(proj_name.lower())
        if not pid:
            continue
        # Backend keywords in message → boost backend project
        _be_keywords = {"api", "server", "database", "controller", "endpoint", "backend",
                       "login", "auth", "token", "email", "upload", "config", "migration"}
        _fe_keywords = {"page", "button", "component", "style", "layout", "frontend",
                       "display", "render", "ui", "css", "menu", "navigation"}
        if proj_type.lower() == "backend" and (msg_words & _be_keywords):
            project_scores[pid] = project_scores.get(pid, 0) + 0.3
        elif proj_type.lower() == "frontend" and (msg_words & _fe_keywords):
            project_scores[pid] = project_scores.get(pid, 0) + 0.3

    if not project_scores:
        return None

    # Pick the top project
    ranked = sorted(project_scores.items(), key=lambda x: -x[1])
    top_pid, top_score = ranked[0]

    # Need meaningful confidence — at least 2 keyword matches or strong skills signal
    if top_score < 0.15:
        return None

    # Check if second project is close (potential cross-project)
    is_cross = False
    if len(ranked) >= 2:
        second_score = ranked[1][1]
        if second_score >= top_score * 0.85:
            is_cross = True

    confidence = min(0.95, 0.5 + top_score)

    return ClassificationResult(
        project_id=top_pid,
        project_name=projects.get(top_pid, {}).get("name", top_pid),
        is_cross_project=is_cross,
        all_project_ids=[pid for pid, _ in ranked[:3]] if is_cross else [top_pid],
        intent="bug_fix",
        confidence=confidence,
        reasoning=f"constitution: score={top_score:.2f}, headers={len(memory_headers)} tasks",
    )


def _match_by_domain(message_text: str, projects: dict) -> ClassificationResult | None:
    """
    Instant routing: if message contains a URL matching a project's domain_urls, skip LLM.
    Returns ClassificationResult or None if no match.
    """
    import re
    # Extract all URLs/domains from the message
    urls = re.findall(r'https?://([^\s/]+)', message_text)
    if not urls:
        return None

    for pid, pdata in projects.items():
        domains = pdata.get("domain_urls") or []
        if isinstance(domains, str):
            domains = [domains]
        for domain in domains:
            if not domain:
                continue
            # Normalize: strip protocol and trailing slash
            domain_clean = domain.lower().strip().rstrip("/")
            if domain_clean.startswith("http"):
                domain_clean = domain_clean.split("://", 1)[1] if "://" in domain_clean else domain_clean
            # Match against extracted URLs
            for url_host in urls:
                if domain_clean == url_host.lower() or url_host.lower().endswith("." + domain_clean):
                    return ClassificationResult(
                        project_id=pid,
                        project_name=pdata.get("name", pid),
                        is_cross_project=False,
                        all_project_ids=[pid],
                        intent="bug_fix",  # URL + error = likely a bug
                        confidence=0.95,
                        reasoning=f"Domain match: {domain_clean}",
                    )
    return None


def _heuristic_fallback(message_text: str, projects: dict) -> ClassificationResult:
    """Fallback when LLM classification fails. Uses name matching + type signals."""
    msg_lower = message_text.lower()

    # 1. Direct name match
    for pid, pdata in projects.items():
        name = pdata.get("name", "").lower()
        if name and name in msg_lower:
            return ClassificationResult(
                project_id=pid,
                project_name=pdata.get("name", pid),
                all_project_ids=[pid],
                confidence=0.6,
            )

    # 2. Frontend/backend signal matching
    _fe_keywords = ["button", "page", "ui", "css", "style", "component", "link", "click",
                    "text", "display", "show", "hide", "form", "input", "layout", "image",
                    "responsive", "mobile", "landing", "زر", "صفحة", "رابط", "نص"]
    _be_keywords = ["api", "endpoint", "database", "query", "migration", "auth", "token",
                    "controller", "service", "model", "schema"]
    _fe_score = sum(1 for k in _fe_keywords if k in msg_lower)
    _be_score = sum(1 for k in _be_keywords if k in msg_lower)

    if _fe_score > _be_score or _be_score > _fe_score:
        _want_fe = _fe_score > _be_score
        for pid, pdata in projects.items():
            _pname = (pdata.get("name", "") + " " + " ".join(pdata.get("repos", {}).values())).lower()
            _is_fe = any(s in _pname for s in ["website", "frontend", "web", "angular", "react", "vue"])
            if _want_fe and _is_fe:
                return ClassificationResult(
                    project_id=pid, project_name=pdata.get("name", pid),
                    all_project_ids=[pid], confidence=0.5,
                )
            if not _want_fe and not _is_fe:
                return ClassificationResult(
                    project_id=pid, project_name=pdata.get("name", pid),
                    all_project_ids=[pid], confidence=0.5,
                )

    # 3. Screenshot messages — always a single UI project, never cross-project
    if "[screenshot analysis]" in msg_lower:
        # Screenshots show a specific UI — find the frontend project
        for pid, pdata in projects.items():
            _pname = (pdata.get("name", "") + " " + " ".join(pdata.get("repos", {}).values())).lower()
            if any(s in _pname for s in ["website", "frontend", "web", "angular", "react", "vue",
                                          "portal", "student", "admin", "panel", "dashboard"]):
                return ClassificationResult(
                    project_id=pid, project_name=pdata.get("name", pid),
                    all_project_ids=[pid], confidence=0.5,
                    reasoning="screenshot fallback: matched frontend project",
                )

    # 4. No signal — default to cross-project so nothing gets missed
    all_pids = list(projects.keys())
    first_pid = all_pids[0]
    return ClassificationResult(
        project_id=first_pid,
        project_name=projects[first_pid].get("name", first_pid),
        is_cross_project=True,
        all_project_ids=all_pids,
        confidence=0.3,
    )
