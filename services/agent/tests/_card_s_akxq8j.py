"""S-AKXQ8J (spec_464cbc589aa74331) card fixture — the shapes finalize had at 04:22:59."""
import re

PR_V1 = "https://github.com/Acme/acmev1/pull/119"
PR_AI = "https://github.com/Acme/acmeAI/pull/40"
PR_APP = "https://github.com/Acme/acmeapp/pull/100"
TODO_IDS = [f"todo_{i}" for i in range(1, 10)]
NAMES = {"p_v1": "Backend V1", "p_ai": "AI Service", "p_app": "Main App"}
CONTRACTS = [
    {"id": "funnel_structure_get", "endpoint": {"method": "GET", "path": "/v1/funnels/{funnel_id}/structure"},
     "producer": {"project_id": "p_v1", "todo_id": "todo_1"},
     "consumers": [{"project_id": "p_app", "todo_id": "todo_7"}, {"project_id": "p_app", "todo_id": "todo_8"}]},
    {"id": "funnel_ai_guide_step", "endpoint": {"method": "POST", "path": "/v1/funnel-ai/guide-step"},
     "producer": {"project_id": "p_ai", "todo_id": "todo_2"},
     "consumers": [{"project_id": "p_app", "todo_id": "todo_9"}]},
]
# the route-treaty residual (step 8, a false positive) + the finalize gate's P2 row (no side!)
RESIDUAL = [{"contract_id": "funnel_structure_get", "reason": "unverifiable", "no_facts": True,
             "consumer_party": "todo_8", "consumer_project": "p_app",
             "treaty_endpoint": ["GET", "/v1/funnels/{funnel_id}/structure"]}]
CATCHES = [{"contract_id": "funnel_ai_guide_step", "reason": "wrong_service",
            "detail": ("wrong_service: client calls POST /v1/funnel-ai/guide-step on base 'environment.API' "
                       "(src/environments/environment.ts) = Backend V1, which does not serve it; it is served "
                       "by AI Service (Controllers/FunnelAiController.cs:345) - call at "
                       "src/app/services/funnel-guide.service.ts:32")}]
SUMMARIES = {"ms_2": "سأضيف شرحاً لكل خطوة في القمع.",
             "ms_3": "سأعيد ترتيب منشئ القمع ليظهر أفقياً."}


def results():
    rows = []
    for n in range(1, 10):
        pid, url = ("p_v1", PR_V1) if n == 1 else ("p_ai", PR_AI) if n == 2 else ("p_app", PR_APP)
        rows.append({"ok": True, "pr_url": url, "project_id": pid, "project_name": NAMES[pid],
                     "milestone_id": f"ms_{n}", "step_no": n, "steps_total": 9,
                     "files_changed": [f"src/f{n}.ts"]})
    return rows


def items():
    from v2.contracts import drift_explain as dx
    return dx.build(residual=RESIDUAL, catches=CATCHES, contracts=CONTRACTS, project_names=NAMES,
                    todo_ids=TODO_IDS, todo_diffs={})


_TOK = re.compile(r"(`§\d+`)")
_KEEP = re.compile(r"(`[^`]+`|https?://\S+)")


def fake_translator(word: str, calls: list):
    """async (text, lang) → every prose run replaced by 'word', §n tokens / code / URLs kept."""
    async def tr(text, lang):
        calls.append((text, lang))
        out = []
        for part in _TOK.split(text):
            if _TOK.fullmatch(part or ""):
                out.append(part)
            elif part.strip():
                keep = _KEEP.findall(part)
                out.append(" " + word + (" " + " ".join(keep) if keep else "") + ".\n")
        return "".join(out)
    return tr
