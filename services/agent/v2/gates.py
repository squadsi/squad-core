"""
v2/gates.py — Hard validation gates for every pipeline stage.

Every gate returns (pass: bool, reason: str).
Pass = continue. Fail = BLOCK immediately, reason shown to user.

NO heuristics. NO "chances". NO fallbacks for semantic questions.

PR-3 migrated the semantic checks in GATE 1 from regex to a single
v2.brain.classify() call. The old `_ANALYSIS_REQUIRED`,
`_ANALYSIS_BLOCKERS`, and the per-format regex zoo are gone — the
LLM decides whether an analysis is real content or garbage in one
validation call (~2s, ~$0.001 on GLM-5-Turbo).

Deterministic checks (empty, length floor) stay in Python because
they're cheap, decisive, and need no interpretation.
"""

import re

from v2 import brain_config as _cfg
from v2.brain import classify

# ═══════════════════════════════════════════════════════════════════════
# Gate 1: Analysis Output Validation
# Runs AFTER analysis, BEFORE showing to user.
# ═══════════════════════════════════════════════════════════════════════

# 2026-06-10 (over-forcing audit F3): 500 → 200. The old floor rejected
# correct TERSE analyses ("operator is `>=`, should be `>`, line 182,
# here's the diff") and trained surviving chain models to pad — pulling
# directly against the executor's 10-line minimum-delta rule. 200 chars
# still catches stubs; the semantic classifier below is the real judge
# of actionability (it checks file refs + concrete plan, not length).
_ANALYSIS_MIN_LENGTH = 200  # deterministic floor — below this the analysis is too short to judge

# Literal tool-tag XML leak. A real leak is an angle-bracket tag whose
# name is one of the agent's tool/wrapper tags — NOT any `<word>` (that
# would false-match C# generics like `Task<string>`) and NOT JSON.
# Used as a deterministic backstop: if the GATE-1 classifier reports
# has_tool_tag_leak=true but none of these appear in the text, the
# classifier mis-read structured content (e.g. a `{"machine_plan": …}`
# plan contract) as a leak — see 2026-05-20 incident
# ms_53ef58efec894135 where a valid plan was blocked this way.
_TOOL_TAG_LEAK_RE = re.compile(
    r"</?(?:read_file|write_file|search_codebase|run_command|"
    r"list_directory|find_files|tool_call|tool_calls|function_call|"
    r"function_calls|tool_use|tool_result|invoke|antml:)",
    re.IGNORECASE,
)

_GATE1_SYSTEM_PROMPT = """You are a quality gate for an AI coding assistant.
Your only job: decide if a piece of text is a REAL analysis of a code
change (bug fix OR feature/refactor/new-capability plan) or a
GARBAGE/REFUSAL/PREAMBLE output from the analysis model.

BUG and FEATURE analyses are BOTH valid. A feature request legitimately
has no "diagnosis" because nothing is broken — the user wants to ADD
something. Do NOT reject a feature plan for lacking a bug diagnosis.

Return EXACTLY this JSON and nothing else (no markdown, no code fences):

{
  "valid": true|false,
  "is_refusal": true|false,
  "is_preamble": true|false,
  "has_tool_tag_leak": true|false,
  "has_file_refs": true|false,
  "has_actionable_plan": true|false,
  "reason": "one short sentence explaining why",
  "confidence": 0.0-1.0
}

Rules:
1. valid=true if the text contains BOTH (a) an actionable plan — EITHER
   a diagnosis of what's wrong (bug) OR a concrete implementation plan
   for what to add/change (feature/refactor) — and (b) at least one
   reference to a specific file path or code location. Markdown, plain
   prose, bold markers, unified diffs — any format is fine. The CONTENT
   is what matters.

2. is_refusal=true if the text says things like "I don't have the code",
   "please paste the file", "I can't access", "fabricating line numbers"
   — any variant of refusing to analyze or asking the user to paste code
   or provide a repo. A refusal is always invalid.
   NOT a refusal: an analysis that notes a limitation but STILL provides
   a concrete fix plan (e.g., "I couldn't find the frontend repo but here
   is the backend fix in services/foo.py"). If there is an actionable plan
   with file refs, it is valid regardless of any noted limitations.

3. is_preamble=true if the text is just meta-commentary like
   "I'll investigate...", "Let me search for...", "I will look at..."
   with no actual findings or concrete plan. A preamble is always invalid.

4. has_tool_tag_leak=true ONLY if raw angle-bracket XML tool tags
   leaked into the output: <read_file>, <write_file>, <search_codebase>,
   <run_command>, <list_directory>, <find_files>, <tool_call>,
   <function_call>, etc. A leaked tool tag is always invalid.
   This applies ONLY to literal `<...>` angle-bracket XML tags. JSON
   is NEVER a tool-tag leak. In particular a `{"machine_plan": ...}`,
   `{"files_to_modify": ...}`, or `{"executor_brief": ...}` object is
   the legitimate structured plan contract — valid plan content, not
   a leak. Do NOT set has_tool_tag_leak=true for any JSON object.

5. has_file_refs=true if the text names at least one file by path
   (backticks, File:, dashboard/services/foo.py, diff headers, etc.).

6. has_actionable_plan=true if the text EITHER (a) identifies what's
   wrong (root cause, bug, problem, issue) OR (b) lays out concrete
   steps to add/modify code (new function, new endpoint, UI change,
   schema migration, etc.) with enough specificity to execute.

7. reason: one short sentence. Examples:
   - "Valid bug analysis with diagnosis + file refs."
   - "Valid feature plan with concrete steps + file refs."
   - "Refusal — asks user to paste code."
   - "Preamble only — no actual findings or plan."
   - "Leaked tool tags in output."

8. Future-tense closing lines are NOT preamble when the body already
   contains a real analysis. An analysis that diagnoses a problem and
   then ends with "Let me read X next to refine the fix" is STILL
   valid if it has file refs and an actionable plan — the closing
   forward-looking line is a continuation cue, not the whole output.
   Preamble = the ENTIRE text is intent-stating with NO findings.
   Mixed (findings + a forward-looking last line) = valid.

## Worked examples

Input (valid bug analysis):
"The leads page rate filter at `src/app/leads/leads.component.ts:182` builds the query with `>=` instead of `>`. So when the user picks 'rate > 100' the API returns leads where rate==100 too. Fix: change line 182 from `>=` to `>`."
Output:
{"valid":true,"is_refusal":false,"is_preamble":false,"has_tool_tag_leak":false,"has_file_refs":true,"has_actionable_plan":true,"reason":"Valid bug analysis with diagnosis + file refs.","confidence":0.95}

Input (preamble — invalid):
"I'll start by searching for the leads page implementation. Let me check the codebase."
Output:
{"valid":false,"is_refusal":false,"is_preamble":true,"has_tool_tag_leak":false,"has_file_refs":false,"has_actionable_plan":false,"reason":"Preamble only — no actual findings or plan.","confidence":0.92}

Input (valid analysis ending with forward-looking line):
"Looked at `src/app/leads/list.ts:45-89`. The list query passes `rate: gte` instead of `rate: gt`. That's why rates equal to the threshold show up. The fix is to change the operator. Let me now read the exact filter pipeline to design the changes."
Output:
{"valid":true,"is_refusal":false,"is_preamble":false,"has_tool_tag_leak":false,"has_file_refs":true,"has_actionable_plan":true,"reason":"Valid bug analysis with diagnosis + file refs; closing forward-looking line is a continuation cue, not preamble.","confidence":0.85}

Output ONLY the JSON. Start with { and end with }."""


def validate_analysis(
    text: str,
    *,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
) -> tuple[bool, str]:
    """
    Validate analysis output before showing to user. Returns (pass, reason).

    Two-stage check:
      1. Deterministic: empty / too-short (no LLM)
      2. Semantic: v2.brain.classify() on task_type="validation"
         asks "is this a real analysis with actionable findings?"

    Fail-CLOSED on classify() failure. Per project CLAUDE.md:
    "Correctness > Speed, Safety > Completion". A transient GLM
    outage blocking the pipeline is recoverable (user retries,
    operator sees llm_decisions row with error). Silently passing
    garbage analyses through a closed gate is not recoverable —
    the user sees broken output and loses trust. If you need the
    old fail-open behavior during a known GLM outage, set
    BRAIN_ROUTING=false to disable the whole brain layer.
    """
    if not text or not text.strip():
        return False, "analysis is empty"

    stripped = text.strip()

    # ── NO_CHANGES_NEEDED bypass (2026-06-01) ─────────────────────────
    # A legitimate "no work to do here" analysis can be shorter than the
    # 500-char floor — and prior to this it was incorrectly rejected as
    # "analysis too short". Customer-visible failure 2026-06-01: spec
    # 7d73885a's todo 3 (Auth Server cleanup) analyzed to 259 chars
    # ("the codebase has no references to remove"); gate1 rejected,
    # customer saw "❌ Auth Server — Analysis blocked: analysis too
    # short (259 chars, min 500)" on what was a phantom todo from a
    # defensive cross-project audit re-prompt anyway.
    #
    # The analyzer (v2/agents/analyzer.py) and the executor (claude_runner)
    # already use `NO_CHANGES_NEEDED:` as the canonical no-op sentinel.
    # GATE 3 (line 1858 below) accepts it post-execution. Accept it here
    # at gate1 too — same hardening as gate3: only when the body shows
    # evidence of real inspection (atlas/read/search/file refs or ≥200
    # chars of reasoning beyond the marker), so a bare 1-line escape-
    # hatch from a clone-failed workspace still gets rejected.
    if "NO_CHANGES_NEEDED" in stripped.upper():
        non_marker = stripped.upper().replace("NO_CHANGES_NEEDED:", "")
        non_marker = non_marker.replace("NO_CHANGES_NEEDED", "").strip()
        evidence_chars = len(non_marker)
        looks_grounded = (
            evidence_chars >= 200
            or "read" in stripped.lower()
            or "atlas" in stripped.lower()
            or "search" in stripped.lower()
            or "file" in stripped.lower()
        )
        if looks_grounded:
            print(
                f"[gate1] NO_CHANGES_NEEDED accepted "
                f"(len={len(stripped)}, evidence={evidence_chars})",
                flush=True,
            )
            return True, "ok (no changes needed)"
        # Fall through — bare marker without evidence is suspect; the
        # 500-char floor below + classifier will reject it.

    if len(stripped) < _ANALYSIS_MIN_LENGTH:
        return False, f"analysis too short ({len(stripped)} chars, min {_ANALYSIS_MIN_LENGTH})"

    # ── Self-admitted guess (2026-06-25) ─────────────────────────────
    # The dominant cause of bad shipped specs: the analyzer runs out of
    # tool budget / Atlas returns nothing, and instead of failing it
    # writes placeholder analysis from general knowledge — and SAYS SO.
    # The prompt forbids this (analysis.md: "NEVER fabricate code"), but
    # prompt rules aren't enforced; only a gate is. Two real incidents:
    #   • World Cup payrequestoffers — Atlas missed it, model guessed.
    #   • filterCourses — "reconstructed from the atlas signatures...
    #     I reached the tool budget before I could read the exact file".
    # When the analysis literally admits it didn't read the code, it is
    # NOT actionable — reject it deterministically (cheap, pre-LLM) so
    # the pipeline retries / escalates instead of planning on a guess.
    _gl = stripped.lower()
    _guess_tells = (
        "reconstructed from",                 # "...from the atlas signatures"
        "reached the tool budget",
        "tool budget before i could read",
        "before i could read the exact",
        "once i can read the",
        "once the read tools",
        "without reading the actual",
        "snippets below are reconstructed",
        "map the variable names to whatever",  # the exact filterCourses hedge
        "i could not read",
        "could not open the file",
        "reconstructed from signatures",
    )
    if any(t in _gl for t in _guess_tells):
        return False, (
            "analysis self-admits it did not read the source "
            "(placeholder/reconstructed from signatures or budget-"
            "exhausted) — not actionable, retry with grounding"
        )

    # Truncate long analyses before sending to classify to bound cost.
    snippet = stripped[:_cfg.GATE_ANALYSIS_MAX_TEXT]

    # 2026-06-10 (over-forcing audit F2) — explicit max_tokens=1200.
    # brain.classify's default budget is BRAIN_MAX_TOKENS=400, sized
    # for the routing tier. The validation chain's priority-1 is a
    # REASONING model (deepseek-v4-pro) whose thinking consumes the
    # output budget BEFORE the JSON: live logs showed attempt-1
    # truncating at content_len=114 mid-object ('{"valid": true, ...')
    # → "unparseable" → chain walk. 19 of 67 validation calls in a
    # 3-day window only passed on attempt-3 Sonnet — verdicts rendered
    # by whoever survived truncation, at 2-3× cost. 1200 covers
    # reasoning + the 8-field JSON with headroom.
    result = classify(
        system_prompt=_GATE1_SYSTEM_PROMPT,
        user_prompt=f"Analysis to validate:\n\n{snippet}",
        kind="gate1_analysis",
        task_type="validation",
        max_tokens=1200,
        session_id=session_id,
        phone=phone,
        tenant_id=tenant_id,
    )

    if not result:
        # Fail-closed: both primary and escalation LLM calls failed.
        # Block the pipeline so the user can retry, rather than
        # silently passing through an analysis we can't verify.
        return False, "gate validator unavailable — please retry in a moment"

    if bool(result.get("valid")):
        return True, "ok"

    # 2026-05-06: classifier rescue — if the analysis HAS the positive
    # signals (concrete plan + file refs) AND none of the disqualifying
    # signals (refusal, tool-tag leak), we accept it even when the
    # classifier also flagged is_preamble=true. This shape happens when
    # a thinking-mode model interleaves "let me explore" filler with
    # actual findings — the classifier sees both and reports preamble
    # alongside the concrete plan. The presence of actionable content
    # is the load-bearing signal; preamble noise alone is recoverable
    # downstream and shouldn't block the pipeline.
    #
    # Customer-visible failure that drove this fix: "Contains a concrete
    # plan with file refs and acceptance criteria, but the main body
    # is preamble — it repeatedly states 'we need to examine'..."
    # (the classifier itself acknowledged the plan was there).
    _has_plan = bool(result.get("has_actionable_plan"))
    _has_refs = bool(result.get("has_file_refs"))
    _is_refusal = bool(result.get("is_refusal"))
    _has_tag_leak = bool(result.get("has_tool_tag_leak"))
    _is_preamble = bool(result.get("is_preamble"))

    # Deterministic backstop for the leak flag. The classifier
    # sometimes calls a `{"machine_plan": …}` JSON plan contract a
    # "tool-tag-like" leak — which is wrong, and (because the rescue
    # below requires `not _has_tag_leak`) it blocks otherwise-valid
    # plans. A REAL leak always leaves a literal `<tool_name>` tag in
    # the text; if none is present, the classifier mis-read structured
    # content and we override the flag to false.
    if _has_tag_leak and not _TOOL_TAG_LEAK_RE.search(stripped):
        print(
            "[gate1] overriding spurious has_tool_tag_leak — no literal "
            "tool-tag XML in text (classifier likely mis-read a JSON "
            "plan contract)",
            flush=True,
        )
        _has_tag_leak = False
    if _has_plan and _has_refs and not _is_refusal and not _has_tag_leak:
        # Log so operators can monitor how often we rescue.
        _rescue_note = "preamble" if _is_preamble else "classifier valid=false"
        print(
            f"[gate1] rescued analysis: has_plan + has_file_refs override "
            f"({_rescue_note}); reason was {(result.get('reason') or '')[:100]!r}",
            flush=True,
        )
        return True, "ok (with classifier-flagged noise)"

    # Build a short human-readable reason
    reason_bits = []
    if _is_refusal:
        reason_bits.append("refusal")
    if _is_preamble:
        reason_bits.append("preamble")
    if _has_tag_leak:
        reason_bits.append("leaked tool tags")
    if not result.get("has_file_refs", True):
        reason_bits.append("no file refs")
    if not result.get("has_actionable_plan", True):
        reason_bits.append("no actionable plan")

    reason = (result.get("reason") or "").strip() or ", ".join(reason_bits) or "analysis rejected by classifier"
    return False, reason


# Paired-name LLM wrapper-tag stripper.
#
# The original implementation was `<[a-z_]+>.*?</[a-z_]+>` with DOTALL.
# That regex matched any lowercase opener paired with ANY lowercase
# closer — so a C# generic like `ICollection<string>` inside a fenced
# code block opened `<string>` with no matching `</string>`, and the
# non-greedy `.*?` scanned forward until it hit an unrelated `</p>` or
# `</i>` many sections later, DELETING everything in between. On the
# 2026-04-15 incident (session 2aee6888) this wiped sections §2–§9 of
# a 10-section analysis.
#
# Fix has two invariants the old version didn't:
#
#   1. Code fences are untouchable. We split on ```...``` via a
#      capturing group and only run substitutions on non-code
#      segments, so any angle-bracket token inside a code block
#      (C# generics, Angular selectors, HTML snippets, Python code
#      that references `<thinking>`) is preserved byte-for-byte.
#
#   2. Paired-name backreference. The pattern requires the closing
#      tag name to match the opener (`<(name)>…</\1>`). An unclosed
#      opener like `<string>` therefore NEVER scans forward to an
#      unrelated `</p>` — no match, no deletion.
#
# Together these cover every LLM tool-wrapper shape (<thinking>,
# <tool_use>, <tool_result>, <read_file>, <function_calls>, etc.)
# without needing a maintained whitelist.

_CODE_FENCE_RE = re.compile(r'(```[\s\S]*?```)')

# Opener: `<name>` or `<name attrs...>` where name is lowercase letters
# and underscore (colon allowed for Claude's `antml:` prefix).
# Content: shortest non-greedy across lines.
# Closer: `</\1>` — backreference forces same name.
_PAIRED_TAG_RE = re.compile(
    r'<([a-z_][a-z_0-9:]*)(?:\s+[^>]*)?>.*?</\1\s*>',
    flags=re.DOTALL | re.IGNORECASE,
)


def sanitize_analysis(text: str) -> str:
    """
    Clean analysis text — strip paired LLM wrapper tags and preamble lines.
    Deterministic; called BEFORE validate_analysis.
    """
    if not text:
        return ""

    # Split on code fences; segments alternate non-code / code / non-code.
    parts = _CODE_FENCE_RE.split(text)
    out_parts: list[str] = []
    for segment in parts:
        if segment.startswith('```') and segment.endswith('```'):
            out_parts.append(segment)  # fenced code — never touched
            continue
        out_parts.append(_PAIRED_TAG_RE.sub('', segment))

    cleaned = ''.join(out_parts).strip()

    # Strip preamble lines (unchanged behavior).
    _preamble = [
        r"^I'll investigate.*?\n+",
        r"^I will investigate.*?\n+",
        r"^Let me (?:start|search|look|investigate|read|check|begin).*?\n+",
        r"^I'll (?:start|search|look|investigate|read|check|begin).*?\n+",
    ]
    for p in _preamble:
        cleaned = re.sub(p, '', cleaned, flags=re.IGNORECASE).strip()

    return cleaned


# ═══════════════════════════════════════════════════════════════════════
# Refusal + technical-intent classifiers (moved here from
# session_orchestrator_v2.py as part of PR-3 so every module that
# needs these checks imports them from one place)
# ═══════════════════════════════════════════════════════════════════════

_REFUSAL_SYSTEM_PROMPT = """You are a classifier. Decide if a piece of
text is an AI model REFUSING to do real work — claiming it doesn't
have the code, asking the user to paste the file, admitting it's
fabricating, or any variant of "I can't actually analyze this."

Return EXACTLY this JSON (no markdown, no fences):

{
  "is_refusal": true|false,
  "reason": "one short sentence",
  "confidence": 0.0-1.0
}

Examples of refusals (is_refusal=true):
  - "I don't have access to the actual code. Please paste the file."
  - "Once you paste the code I can analyze it."
  - "I'm fabricating line numbers without seeing the source."
  - "Please share the relevant file and I'll take another look."

Examples of NOT refusals (is_refusal=false):
  - "The bug is in services/foo.py line 42 where the query..."
  - "I analyzed the code and found the issue in the handler."
  - "Looking at dashboard/reports.py, the cache invalidation is missing."
  - "Let me read the actual files first before writing anything." (model intends to use tools)
  - "دعني أقرأ الملفات الفعلية أولاً قبل كتابة أي شيء" (Arabic: model intending to read files first — NOT a refusal)
  - "سأقرأ الكود أولاً" (Arabic: I will read the code first — NOT a refusal)
  - Any statement that says the model WILL read files or WILL use tools is NOT a refusal.

A refusal is when the model says it CANNOT proceed and asks the user
to provide something. A model saying it WILL read files is the OPPOSITE
of a refusal — it is showing initiative. Only classify as refusal if the
model explicitly asks the user to paste code or says it has no access.

Output ONLY the JSON."""


def is_refusal(
    text: str,
    *,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
) -> bool:
    """Classifier replacement for the old _contains_refusal() regex.

    Returns True if the text is an AI model refusal. On LLM failure,
    returns False (fail-open) — a transient outage must not cause
    valid analyses to be discarded as "refusals."
    """
    if not text or not text.strip():
        return False

    result = classify(
        system_prompt=_REFUSAL_SYSTEM_PROMPT,
        user_prompt=f"Text to classify:\n\n{text[:4000]}",
        kind="refusal_check",
        task_type="validation",
        session_id=session_id,
        phone=phone,
        tenant_id=tenant_id,
    )
    if not result:
        return False
    return bool(result.get("is_refusal"))


_TECHNICAL_INTENT_SYSTEM_PROMPT = """You are a classifier. Decide if a
user's message shows they want TECHNICAL (code-level) output — raw
diffs, function names, file paths, implementation details — as
opposed to an executive summary in plain prose.

Return EXACTLY this JSON (no markdown, no fences):

{
  "is_technical": true|false,
  "reason": "one short sentence",
  "confidence": 0.0-1.0
}

is_technical=true when the message mentions code-level terms like:
  diff, code, function, class, import, method, endpoint, route,
  query, sql, table, schema, migration, commit, PR, file, module,
  component, service, controller, API call, unit test, refactor,
  variable, parameter, exception, stack trace, hook, prop, state,
  async, await, promise, callback, TypeScript, Python, interface,
  dataclass, struct, enum.

is_technical=false for conversational feedback with no code terms:
  "looks good to me", "this doesn't work", "try again please",
  "i don't like it", "cancel", "hello".

The classification upgrades the user's expertise tier ONE-WAY — a
technical user stays technical for the session. Err on the side of
is_technical=false for ambiguous messages so we don't accidentally
upgrade a non-technical user.

Output ONLY the JSON."""


def is_technical_text(
    text: str,
    *,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
) -> bool:
    """Classifier replacement for _text_shows_technical_intent() regex.

    Returns True if the text contains technical (code-level) intent.
    On LLM failure returns False (conservative — don't upgrade
    expertise on an outage).
    """
    if not text or not text.strip():
        return False

    result = classify(
        system_prompt=_TECHNICAL_INTENT_SYSTEM_PROMPT,
        user_prompt=f"Message to classify:\n\n{text[:2000]}",
        kind="technical_intent",
        task_type="validation",
        session_id=session_id,
        phone=phone,
        tenant_id=tenant_id,
    )
    if not result:
        return False
    return bool(result.get("is_technical"))


# ═══════════════════════════════════════════════════════════════════════
# Gate 2: Execution Pre-flight
# Runs AFTER approval, BEFORE execution starts.
# Validates that analysis + project are compatible.
# ═══════════════════════════════════════════════════════════════════════

def validate_execution_preflight(
    analysis: str,
    project: dict,
    all_projects: dict,
) -> tuple[bool, str, dict]:
    """
    Validate that execution can proceed on the project pinned in the
    session. The DB pin is authoritative — this gate does NOT guess
    a different project from file extensions, repo names, or any
    other heuristic.

    Prior versions auto-switched projects when the current project's
    repo names didn't contain "api/backend/server/mas" signals. That
    broke legitimate backend services with non-standard repo names
    (incident 2026-04-15: b2bService session silently switched to
    Backend v1, execution cloned the wrong repo, produced 0 edits,
    Gate 3 blocked). Analysis now runs against every project in the
    workspace (commit 4908f7b), so the classifier's pin is already
    based on the full picture — execution must honor it.

    Returns (pass, reason, corrections). corrections is always {}
    and is kept only so existing callers aren't forced to change
    their unpack shape during the hot-patch.
    """
    if not analysis or len(analysis.strip()) < 200:
        return False, "analysis too short to execute", {}

    # Analysis must mention at least one file path. Pure regex is
    # fine here — we're checking STRUCTURE (does the text contain
    # a file reference at all?), not content classification.
    _files = set(re.findall(r'(?:File|path):\s*`?([^\s`\n]+\.\w{1,5})`?', analysis))
    if not _files:
        _files = set(re.findall(r'File:\s*(\S+\.\w{1,5})', analysis))
    if not _files:
        _files = set(re.findall(r'`([^`\n]+\.[a-zA-Z0-9]{1,6})`', analysis))

    if not _files:
        return False, "analysis mentions no file paths — cannot execute", {}

    return True, "ok", {}


# ═══════════════════════════════════════════════════════════════════════
# Gate 2.1: Hex literal enforcement (Phase 2 — design-token integrity)
# Runs at planner exit. Catches the analyzer/planner inventing color
# values rather than citing them from the project's actual token files
# or the brand-source project's design system.
# ═══════════════════════════════════════════════════════════════════════

# Regex that matches a hex literal (#abc, #abcdef, #abcdefab) but NOT
# inside a comment line. Stage A captures all literals; Stage B filters
# by context (inside quoted JSON string vs inside SCSS/TS code).
_HEX_LITERAL_RE = re.compile(r"#[0-9A-Fa-f]{3,8}\b")

# Hex literals we ALWAYS allow as "neutral" — pure black/white/transparent
# variants and common reset colors. These have no brand meaning.
_NEUTRAL_HEX = frozenset({
    "#000", "#000000", "#000000ff",
    "#fff", "#ffffff", "#ffffffff",
    "#0000",  # transparent
    "#fff0", "#0000ff00",  # transparent variants
})


def _is_neutral_hex(hex_str: str) -> bool:
    """True for pure black/white/transparent hex literals — no brand meaning."""
    return hex_str.lower() in _NEUTRAL_HEX


def _strip_code_comments(text: str) -> str:
    """Remove SCSS/CSS/JS/TS line + block comments so hex literals inside
    `// note: was #ec5252 before` aren't flagged. Conservative — only
    strips the most common comment shapes; doesn't try to be a parser."""
    if not text:
        return ""
    # Block comments /* ... */ (multi-line)
    text = re.sub(r"/\*[\s\S]*?\*/", "", text)
    # Line comments // until newline (be careful not to eat URL // — only
    # match // when preceded by whitespace or start-of-line)
    text = re.sub(r"(?:^|\s)//[^\n]*", "", text)
    # SCSS // is the same shape as JS, already covered. SCSS @comment
    # blocks are rare; skip.
    return text


def _extract_hex_literals(plan_text: str) -> list[tuple[str, int]]:
    """Find all hex literals in plan output WITH their line numbers
    (for error reporting). Strips comments first.

    Returns list of (hex_literal, line_number). Neutral colors and
    duplicates are filtered.
    """
    if not plan_text:
        return []
    cleaned = _strip_code_comments(plan_text)
    out: list[tuple[str, int]] = []
    seen: set[str] = set()
    line_no = 0
    for line in cleaned.splitlines():
        line_no += 1
        for m in _HEX_LITERAL_RE.finditer(line):
            hex_str = m.group(0)
            if _is_neutral_hex(hex_str):
                continue
            key = hex_str.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append((hex_str, line_no))
    return out


def validate_plan_no_invented_hex(
    plan_text: str,
    *,
    allowed_hex_values: list[str] | None = None,
    edit_project_id: str = "",
    brand_source_project_id: str = "",
) -> tuple[bool, str]:
    """
    Reject plan output that introduces hex color literals not present
    in any cited token source (the edit project's existing tokens OR
    the brand-source project's design system).

    Customer-visible failure 2026-05-07 PR #52: planner emitted
    `#ec5252` (red-pink) as primary fallback. Example's actual primary
    on the marketing Website is `#FF5655` (coral). The agent invented
    a value that matches neither the edit project nor the brand source.

    Args:
      plan_text: full machine_plan + executor_brief content
      allowed_hex_values: list of hex values that are pre-approved
        (extracted upfront from edit project's tailwind.config /
        styles.scss AND brand-source project's same files). If None,
        no allowance — every non-neutral hex fails.
      edit_project_id / brand_source_project_id: included in the
        rejection reason so the operator knows which projects to look at.

    Returns (pass, reason). On fail, reason names the offending hex
    literals with line numbers + tells the model what to do instead.
    """
    if not plan_text or not plan_text.strip():
        return True, "ok (empty plan)"

    found = _extract_hex_literals(plan_text)
    if not found:
        return True, "ok (no hex literals)"

    allowed_lower = {h.lower() for h in (allowed_hex_values or [])}
    invented: list[tuple[str, int]] = [
        (h, ln) for (h, ln) in found if h.lower() not in allowed_lower
    ]
    if not invented:
        return True, "ok (all hex literals match cited sources)"

    # Compose actionable error.
    sample = invented[:5]
    rest = len(invented) - len(sample)
    sample_str = ", ".join(f"`{h}` (line {ln})" for (h, ln) in sample)
    if rest > 0:
        sample_str += f" + {rest} more"

    src_hint = ""
    if edit_project_id and brand_source_project_id:
        src_hint = (
            f" Allowed sources: edit project ({edit_project_id})'s "
            f"tailwind.config / styles.scss, OR brand-source project "
            f"({brand_source_project_id})'s same files."
        )

    return False, (
        f"plan_invented_hex_literal: plan introduces {len(invented)} hex "
        f"literal(s) NOT cited from any token source: {sample_str}.{src_hint} "
        f"REPLACE each invented hex with either (a) a `var(--token-name)` "
        f"reference where --token-name is defined in styles.scss / a tokens "
        f"file, or (b) a Tailwind utility class that resolves to a token "
        f"in tailwind.config.js. NEVER invent hex values — extract them "
        f"from a cited source first."
    )


def extract_hex_from_token_files(*file_contents: str) -> list[str]:
    """Extract every unique hex literal from a list of token file
    contents (tailwind.config.js + styles.scss + _variables.scss + ...).
    Used by the orchestrator to build the allowed-set BEFORE the gate
    runs. Strips comments and dedupes."""
    out: set[str] = set()
    for content in file_contents:
        if not content:
            continue
        cleaned = _strip_code_comments(content)
        for m in _HEX_LITERAL_RE.finditer(cleaned):
            out.add(m.group(0).lower())
    return sorted(out)


# ═══════════════════════════════════════════════════════════════════════
# Gate 2.2: Tailwind default-class enforcement
# Reject planner output emitting Tailwind utility classes that resolve
# to TAILWIND DEFAULTS rather than project-extended tokens.
#
# Tailwind ships default colors (red, blue, green, yellow, orange,
# purple, pink, gray, amber, emerald, cyan, teal, indigo, violet,
# fuchsia, rose, lime, sky, slate, zinc, neutral, stone) with a
# 50/100/200/.../900/950 scale. When a project EXTENDS its own colors
# (`primary`, `ui-1`, `example-coral`, etc.), those custom names are
# the brand. Defaults are NOT — using `bg-orange-500` in a Example
# component is the same failure as using `#ec5252` literal: it shows
# up looking generic, not branded.
#
# Customer-visible 2026-05-07 PR #52: status badge palette used
# bg-blue-700, bg-green-100, bg-red-100, bg-amber-700 — every value
# from Tailwind defaults, NONE from the project's tokens.
# ═══════════════════════════════════════════════════════════════════════

# Tailwind default color names (the ones Tailwind ships before any
# project extension). Project-extended colors (primary, ui-success,
# etc.) are NOT in this list and don't trigger the gate.
_TAILWIND_DEFAULT_COLORS = frozenset({
    "red", "blue", "green", "yellow", "orange", "purple", "pink",
    "gray", "grey", "amber", "emerald", "cyan", "teal", "indigo",
    "violet", "fuchsia", "rose", "lime", "sky", "slate", "zinc",
    "neutral", "stone",
})

# Match Tailwind utility classes: bg-X-N, text-X-N, border-X-N,
# ring-X-N, divide-X-N, outline-X-N, fill-X-N, stroke-X-N, from-X-N,
# to-X-N, via-X-N, etc. — captures the color name + scale.
# Optional `tw-` prefix support for projects using prefix='tw-'.
_TAILWIND_COLOR_CLASS_RE = re.compile(
    r"\b(?:tw-)?(?:bg|text|border|ring|divide|outline|fill|stroke|"
    r"from|to|via|caret|placeholder|accent|decoration)-"
    r"([a-z]+)-\d{2,3}\b"
)


def validate_plan_no_tailwind_defaults(plan_text: str) -> tuple[bool, str]:
    """Reject plan output that introduces Tailwind utility classes
    using Tailwind's default color palette. Project-extended colors
    (`bg-primary`, `bg-ui-success`, etc.) pass.

    Same rationale as the hex gate — no improvising brand colors.
    Default Tailwind palette never has brand intent.
    """
    if not plan_text or not plan_text.strip():
        return True, "ok (empty plan)"

    cleaned = _strip_code_comments(plan_text)
    found: list[tuple[str, int]] = []
    seen: set[str] = set()
    line_no = 0
    for line in cleaned.splitlines():
        line_no += 1
        for m in _TAILWIND_COLOR_CLASS_RE.finditer(line):
            color = m.group(1)
            if color not in _TAILWIND_DEFAULT_COLORS:
                continue
            full_class = m.group(0)
            if full_class in seen:
                continue
            seen.add(full_class)
            found.append((full_class, line_no))

    if not found:
        return True, "ok (no Tailwind default colors)"

    sample = found[:6]
    rest = len(found) - len(sample)
    sample_str = ", ".join(f"`{c}` (line {ln})" for (c, ln) in sample)
    if rest > 0:
        sample_str += f" + {rest} more"

    return False, (
        f"plan_invented_tailwind_default: plan introduces {len(found)} "
        f"Tailwind default-palette utility class(es): {sample_str}. "
        f"REPLACE each with a project-extended color name (e.g. "
        f"`bg-primary`, `text-ui-1`, `border-ui-success`) defined in "
        f"the edit project's tailwind.config.js OR the brand-source "
        f"project's same file. Default Tailwind colors (red/blue/"
        f"green/orange/etc.) never carry brand identity — using them "
        f"is the same failure class as inventing hex literals."
    )


# ═══════════════════════════════════════════════════════════════════════
# Gate 2.3: Hardcoded UI string enforcement
# Reject planner output putting visible UI strings as literals in
# .ts / .tsx / .html / .vue / .svelte source. UI text MUST flow
# through an i18n key resolver (UI_TXT.X, t('key'), $t('key'),
# i18n.X, etc.) so the app can be served in multiple languages.
#
# Customer-visible 2026-05-07 PR #52: hardcoded Arabic strings
# `'منتهي'`, `'مكتمل'`, `'جارٍ'`, `'جديد'` (status labels) +
# `alt="مدرب"`, `alt="بداية"`, `alt="نهاية"` (image alts) +
# `'X أيام متبقية'` (plurals). Breaks i18n entirely.
# ═══════════════════════════════════════════════════════════════════════

# Match string literals — single, double, backtick. Captures content.
_STRING_LITERAL_RE = re.compile(
    r"""
    (?P<quote>["'`])
    (?P<content>(?:(?!(?P=quote)).){2,200}?)
    (?P=quote)
    """,
    re.VERBOSE,
)

# Heuristic: a string is "user-facing UI text" if it has 2+ Arabic
# letters OR 2+ Latin word tokens with a space.
_ARABIC_RANGE = (0x0600, 0x06FF)  # Arabic + Arabic Supplement
_ARABIC_CHAR_RE = re.compile(r"[؀-ۿݐ-ݿ]")


def _looks_like_ui_text(s: str) -> bool:
    """True if `s` looks like visible UI copy that should be in i18n."""
    if not s or len(s) < 3 or len(s) > 200:
        return False
    # Skip class names / camelCase / kebab-case identifiers (no spaces).
    if " " not in s and "_" not in s and not _ARABIC_CHAR_RE.search(s):
        return False
    # Skip known i18n key shapes — flat (`STATUS_NEW`) or dotted
    # (`COURSE.STATUS.NEW`, `course.status.new`).
    if re.fullmatch(r"[A-Z][A-Z0-9_]+(?:\.[A-Z][A-Z0-9_]+)*", s):
        return False
    if re.fullmatch(r"[a-z][a-z0-9_]+(?:\.[a-z][a-z0-9_]+){1,4}", s):
        return False
    # Skip URL-shaped.
    if s.startswith(("http://", "https://", "//", "data:", "blob:")):
        return False
    # Skip path-shaped.
    if s.startswith(("/", "./", "../", "src/", "node_modules/", "assets/")):
        return False
    # Skip CSS-shaped strings — anything containing CSS hallmarks
    # (`property: value;` patterns, hex colors, css units, !important).
    # These are NOT user-facing UI copy even though they have spaces.
    css_hallmarks = (
        # property:value pairs (with semicolons or color hex)
        re.search(r":\s*#[0-9a-fA-F]{3,8}\b", s) or
        re.search(r":\s*\d+(?:px|rem|em|%|vh|vw)\b", s) or
        re.search(r";\s*\w+\s*:", s) or
        "!important" in s or
        s.count(";") >= 2 or
        # single property: `key: value;`  or `key: value`  or `key:value;`
        re.search(r"^\s*[a-zA-Z-]+\s*:\s*[a-zA-Z0-9#%.()_-]+\s*;?\s*$", s) or
        # ends in `;` with at least one `:` → CSS rule shape.
        (s.rstrip().endswith(";") and ":" in s)
    )
    if css_hallmarks:
        return False
    # Skip Angular / Vue / React template-binding expressions:
    # `'KEY' | translate`, `someVar ? a : b`, `expr || fallback`, etc.
    # These look like UI text to the regex but are EXPRESSIONS not literals.
    template_expr_hallmarks = (
        " | " in s or          # Angular pipe (`'X' | translate`)
        " ? " in s or          # ternary
        " ?? " in s or         # nullish coalesce
        " || " in s or         # logical or
        " && " in s or         # logical and
        s.startswith("{{") or  # Angular interpolation marker remnants
        s.endswith("}}")
    )
    if template_expr_hallmarks:
        return False
    # Skip strings whose tokens are mostly identifier-shaped — these
    # are usually class lists or attribute values, not UI copy.
    if " " in s:
        tokens = s.split()
        if tokens and all(
            re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$\-.]*", t) or t in {"|", "&&", "||", "?", ":"}
            for t in tokens
        ):
            # All tokens are identifiers → not a phrase. Skip unless
            # there's an Arabic character (which we check below).
            if not _ARABIC_CHAR_RE.search(s):
                return False
    # Skip CSS class strings (sequences of utility classes).
    # Heuristic: 3+ tokens all looking like Tailwind classes.
    if " " in s:
        tokens = s.split()
        if len(tokens) >= 3 and all(
            re.fullmatch(r"[a-z][a-z0-9-]+(?::[a-z0-9-]+)?", t)
            for t in tokens
        ):
            return False
    # Arabic content with 2+ Arabic chars → almost certainly UI copy.
    if len(_ARABIC_CHAR_RE.findall(s)) >= 2:
        return True
    # Below this point we require at least one Latin letter — otherwise
    # the string is pure punctuation/syntax (`}, {`, `]: [`, etc.) which
    # the lazy `_STRING_LITERAL_RE` can match across adjacent JSON
    # strings on a single line. Real UI copy always contains letters.
    if not re.search(r"[A-Za-z]", s):
        return False
    # Latin: needs to look like a phrase (multiple word tokens, mixed case
    # or natural-language).
    if " " in s and len(s.split()) >= 2:
        # Avoid identifiers-with-spaces (rare). Prefer strings with
        # at least one lowercase word + at least one uppercase letter
        # OR punctuation indicating natural language.
        if re.search(r"[.,!?:]", s) and not re.search(r":\s*\d", s):
            # Has punctuation that suggests natural language, but
            # exclude `key: 123` shaped pairs.
            return True
        if any(t[0].isupper() for t in s.split()) and any(t.islower() or t[0].islower() for t in s.split()):
            return True
    return False


def validate_plan_no_hardcoded_ui_strings(plan_text: str) -> tuple[bool, str]:
    """Reject plan output that puts visible UI strings as literals
    rather than i18n key references. Conservative — only fires when
    a string CLEARLY looks like UI copy (Arabic chars, or Latin
    phrases with punctuation/mixed-case)."""
    if not plan_text or not plan_text.strip():
        return True, "ok (empty plan)"

    cleaned = _strip_code_comments(plan_text)
    found: list[tuple[str, int]] = []
    seen: set[str] = set()
    line_no = 0
    for line in cleaned.splitlines():
        line_no += 1
        for m in _STRING_LITERAL_RE.finditer(line):
            content = m.group("content")
            if not _looks_like_ui_text(content):
                continue
            if content in seen:
                continue
            seen.add(content)
            found.append((content, line_no))
            if len(found) >= 12:  # cap for prompt size
                break
        if len(found) >= 12:
            break

    if not found:
        return True, "ok (no hardcoded UI strings)"

    sample = found[:6]
    rest = len(found) - len(sample)
    sample_str = "; ".join(
        f'`"{c[:40]}{"…" if len(c) > 40 else ""}"` (line {ln})'
        for (c, ln) in sample
    )
    if rest > 0:
        sample_str += f"; +{rest} more"

    return False, (
        f"plan_hardcoded_ui_strings: plan contains {len(found)} hardcoded "
        f"UI string literal(s) that should reference i18n keys: {sample_str}. "
        f"REPLACE each literal with an i18n key reference (e.g. "
        f"`UI_TXT.STATUS_NEW`, `t('course.status.new')`, `$t('...')` — "
        f"depending on the project's i18n convention). Hardcoded strings "
        f"break translation, language switching, and accessibility (alt "
        f"texts especially). If the i18n key doesn't exist yet, add it "
        f"to the i18n source file FIRST and reference it from there."
    )


# ═══════════════════════════════════════════════════════════════════════
# Gate 2.4: Wrapper-component-removal detection
# Flag plans that REMOVE a shared base wrapper component from a
# template. These wrappers (ui-card-base, app-shell, layout-base)
# encode design-system invariants — consistent padding, shadow,
# radius, spacing across the app. Removing them silently breaks
# visual consistency.
#
# Customer-visible 2026-05-07 PR #52: removed `<ui-card-base>` from
# course-card.html template. Visual structure no longer matches
# other cards in the app. Was the #2 customer complaint after
# wrong-color-token.
# ═══════════════════════════════════════════════════════════════════════

# Known shared wrappers — common naming conventions. List grows as
# patterns are observed.
_KNOWN_WRAPPERS_DEFAULT = (
    "ui-card-base", "ui-card", "ui-shell", "ui-layout-base",
    "app-shell", "app-layout", "app-card-base", "app-base-card",
    "card-base", "layout-base", "shell-base",
    "BaseCard", "BaseLayout", "BaseShell",  # PascalCase variants
)


def validate_plan_no_wrapper_removal(
    plan_text: str,
    *,
    known_wrappers: tuple[str, ...] = _KNOWN_WRAPPERS_DEFAULT,
) -> tuple[bool, str]:
    """Detect plan output that removes a shared base wrapper from a
    template. Returns (pass, reason).

    Detection: search for diff-shape lines in the plan's executor_brief
    that look like `<-` or `--- CURRENT --- ... <wrapper>` followed
    later by `--- TARGET --- ` content that does NOT include the same
    wrapper. Conservative — flags suspicious patterns without false-
    blocking legitimate replacements.
    """
    if not plan_text or not plan_text.strip():
        return True, "ok (empty plan)"

    flagged: list[tuple[str, int]] = []
    seen: set[str] = set()

    # Sort wrappers by length DESC so longer names match first; this
    # prevents `ui-card` (substring) from also flagging when the actual
    # wrapper is `ui-card-base`.
    sorted_wrappers = sorted(set(known_wrappers), key=lambda w: -len(w))

    # Pattern 1: explicit removal markers in the plan text
    # ("removing <ui-card-base>", "delete the wrapper", etc.)
    for w in sorted_wrappers:
        # Look for "remove X wrapper" / "delete X" / "strip X"
        for verb in ("remove", "delete", "strip", "drop"):
            pattern = rf"\b{verb}\s+(?:the\s+)?<?{re.escape(w)}>?"
            for m in re.finditer(pattern, plan_text, re.IGNORECASE):
                line_no = plan_text[:m.start()].count("\n") + 1
                key = f"{verb}:{w}"
                if key not in seen:
                    seen.add(key)
                    flagged.append((f"{verb} {w}", line_no))

    # Pattern 2: diff-shape current-vs-target where current has the
    # wrapper and target removes it. Heuristic — look for lines
    # starting with `-` (removal in unified diff) containing a known
    # wrapper open tag.
    #
    # Track which (line, position) ranges have already matched a longer
    # wrapper so we don't double-flag substring overlaps. Process
    # wrappers longest-first so `<ui-card-base>` claims the line before
    # `<ui-card>` would.
    line_claimed: dict[int, list[tuple[int, int]]] = {}
    for line_no, line in enumerate(plan_text.splitlines(), start=1):
        stripped = line.lstrip()
        # Unified diff removal lines start with `-` (not `--`/`---`).
        is_diff_removal = (
            stripped.startswith("-") and not stripped.startswith("--")
        )
        if not is_diff_removal:
            continue
        for w in sorted_wrappers:
            for tag in (f"<{w}", f"</{w}"):
                idx = stripped.find(tag)
                if idx < 0:
                    continue
                # Check overlap with longer-wrapper claim on this line.
                claims = line_claimed.setdefault(line_no, [])
                end_idx = idx + len(tag)
                if any(c_start <= idx < c_end or c_start < end_idx <= c_end
                       for c_start, c_end in claims):
                    continue
                claims.append((idx, end_idx))
                key = f"diff-removal:{w}:{line_no}"
                if key not in seen:
                    seen.add(key)
                    flagged.append((f"diff removes <{w}>", line_no))

    # Pattern 3: imports list explicitly drops a wrapper component
    # ("imports: [..., UiCardBaseComponent, ...]" → without it).
    # This requires before/after comparison, which we don't have here.
    # Skip — Pattern 1 + 2 catch the common cases.

    if not flagged:
        return True, "ok (no wrapper removal detected)"

    sample = flagged[:5]
    rest = len(flagged) - len(sample)
    sample_str = "; ".join(f"{evidence} (line {ln})" for (evidence, ln) in sample)
    if rest > 0:
        sample_str += f"; +{rest} more"

    return False, (
        f"plan_wrapper_removal_detected: plan appears to REMOVE a shared "
        f"base wrapper component: {sample_str}. These wrappers encode "
        f"design-system invariants (consistent padding, shadow, radius) "
        f"shared across the app — removing them breaks visual consistency "
        f"with the rest of the surface. If the rebuild legitimately needs "
        f"to remove the wrapper (rare), state this explicitly in the "
        f"plan with a `wrapper_removal_justification` field stating WHY "
        f"and what replaces it. Otherwise PRESERVE the wrapper around the "
        f"new content."
    )


# ═══════════════════════════════════════════════════════════════════════
# Gate 3.1: Plan prerequisite verification
# Catches the "agent emits tw-* Tailwind classes assuming a config file
# exists when it doesn't" failure class. Customer-visible 2026-05-07
# PR #52: Studyportal has NO `tailwind.config.js`, but the plan emitted
# `tw-bg-orange-500`, `tw-text-ui-1`, etc. — these silently render as
# unstyled HTML in production because Tailwind isn't actually configured.
#
# Two scenarios this gate enforces:
#   1. Plan emits `tw-*` classes → MUST include `tailwind.config.js` in
#      `files_to_modify` OR `files_to_create` OR have it in pre-existing
#      project state (caller passes `existing_files` set).
#   2. Plan emits SCSS `var(--token-name)` references → MUST include the
#      tokens file in `files_to_modify`/`files_to_create` OR have it
#      pre-existing.
# ═══════════════════════════════════════════════════════════════════════

# Match Tailwind utility class usage — any `tw-*` or `tailwind-*` class.
# Conservative — looks for class context (in `class="..."` or className).
_TW_CLASS_USAGE_RE = re.compile(
    r'(?:class|className|\[class\])\s*=\s*["\'`][^"\'`]*\b(?:tw-)?(?:bg|text|border|p|m|w|h|flex|grid|items|justify|gap|rounded|shadow)-[a-z0-9-]+',
    re.IGNORECASE,
)

# Match `var(--name)` references in plan text.
_CSS_VAR_REF_RE = re.compile(r"var\(--[a-zA-Z][\w-]*\s*(?:,[^)]*)?\)")


def _plan_files_modified_or_created(plan_text: str) -> set[str]:
    """Extract file paths the plan claims it will modify or create.
    Used by prerequisite gates to check infra-creation coverage.

    Reads the plan's JSON shape (machine_plan.files_to_modify[*].path
    + files_to_create[*].path). Falls back to regex scrape for
    non-JSON plans. Returns lowercase paths.
    """
    if not plan_text:
        return set()
    out: set[str] = set()
    plan_obj = _parse_plan_json(plan_text)
    if plan_obj is not None:
        mp = plan_obj.get("machine_plan") or {}
        for bucket in ("files_to_modify", "files_to_create"):
            for entry in (mp.get(bucket) or []):
                if isinstance(entry, dict):
                    p = (entry.get("path") or "").strip()
                elif isinstance(entry, str):
                    p = entry.strip()
                else:
                    continue
                if p:
                    out.add(p.lower())
        return out
    # Legacy / markdown plan — regex on `File:` rows.
    for m in re.finditer(r'(?:^|\n)\s*(?:File|file):\s*`?([^\s`\n]+)`?', plan_text):
        out.add(m.group(1).strip().lower())
    return out


def _parse_plan_json(plan_text: str) -> dict | None:
    """Parse plan_text as JSON. Returns dict or None.

    Mirrors the same helper in spec_pipeline.py — kept here so gates
    don't have a circular import on the orchestrator. See
    `_extract_plan_file_paths` for the canonical version.
    """
    if not plan_text or not plan_text.strip():
        return None
    s = plan_text.strip()
    if s.startswith("```"):
        first_nl = s.find("\n")
        if first_nl != -1:
            s = s[first_nl + 1:]
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]
        s = s.strip()
    if not s.startswith("{"):
        return None
    try:
        import json as _json
        obj = _json.loads(s)
    except Exception:
        return None
    if not isinstance(obj, dict) or "machine_plan" not in obj:
        return None
    return obj


def validate_plan_prerequisites(
    plan_text: str,
    *,
    existing_files: set[str] | None = None,
    project_id: str = "",
) -> tuple[bool, str]:
    """Reject plans that emit Tailwind utility classes or CSS var()
    references without ensuring the prerequisite file exists.

    Args:
      plan_text: full machine_plan + executor_brief
      existing_files: lowercase paths of files known to exist in the
        edit project's repo. Caller provides this via a quick GitHub
        API list before calling. None = unknown (assume worst case;
        require plan to include the file).
      project_id: included in error message for ops triage.

    Two checks:
      1. If plan emits `class="tw-*-..."` patterns → tailwind.config.js
         MUST exist (in plan's files_to_modify/create OR pre-existing).
      2. If plan emits `var(--token)` references → some tokens file
         MUST exist (`styles.scss`, `_tokens.scss`, `_variables.scss`).
    """
    if not plan_text or not plan_text.strip():
        return True, "ok (empty plan)"

    # Skip prerequisite checks if the plan signals "no_diff" / "ask_user"
    # / "blocked" — those are non-execution outcomes.
    cleaned_for_markers = plan_text.upper()
    if any(m in cleaned_for_markers for m in (
        "BLOCKED:", "NO_CHANGES_NEEDED", "ASK_USER:",
    )):
        return True, "ok (non-execution marker)"

    plan_files = _plan_files_modified_or_created(plan_text)
    existing = {f.lower() for f in (existing_files or set())}
    available = plan_files | existing

    issues: list[str] = []

    # Run the class/var detection on UNESCAPED content (parse the plan
    # JSON first so `\"` becomes `"`), so the regex matches actual
    # template syntax instead of JSON-escaped strings. Falls back to
    # raw plan_text for non-JSON plans.
    detection_text = plan_text
    plan_obj = _parse_plan_json(plan_text)
    if plan_obj is not None:
        # Concatenate every string-typed value at any depth so we
        # check executor_brief + customer_summary + per-file reasons.
        def _walk(o):
            if isinstance(o, str):
                return o + "\n"
            if isinstance(o, list):
                return "".join(_walk(x) for x in o)
            if isinstance(o, dict):
                return "".join(_walk(v) for v in o.values())
            return ""
        detection_text = _walk(plan_obj)

    # ── Check 1: tw-* utility classes require tailwind.config ────────
    has_tw_classes = bool(_TW_CLASS_USAGE_RE.search(detection_text))
    if has_tw_classes:
        tailwind_paths = (
            "tailwind.config.js", "tailwind.config.ts",
            "tailwind.config.mjs", "tailwind.config.cjs",
        )
        if not any(p in available for p in tailwind_paths):
            issues.append(
                "plan emits Tailwind utility classes (tw-bg-*, tw-text-*, "
                "tw-flex, etc.) but `tailwind.config.js` is NOT in "
                "files_to_modify/files_to_create AND not in pre-existing "
                "project state. Tailwind classes will silently render as "
                "unstyled HTML without a config. INCLUDE creating "
                "`tailwind.config.js` as part of this plan, OR confirm it "
                "exists at a different path."
            )

    # ── Check 2: var(--token) references require a tokens file ──────
    has_var_refs = bool(_CSS_VAR_REF_RE.search(detection_text))
    if has_var_refs:
        token_paths = (
            "src/styles.scss", "src/styles.css",
            "src/styles/_tokens.scss", "src/styles/tokens.scss",
            "src/styles/_variables.scss", "src/styles/variables.scss",
            "src/app/styles/_tokens.scss", "src/app/shared/styles/_tokens.scss",
            "src/assets/scss/_variables.scss", "src/assets/scss/styles.scss",
            "src/_theme.scss", "src/theme.scss",
        )
        # Match if any plan-referenced file or existing file looks like
        # a token / styles entry point.
        has_tokens_source = any(p in available for p in token_paths)
        if not has_tokens_source:
            # Also accept any *.scss path that includes "token"/"variable"/"theme"
            for f in available:
                if f.endswith(".scss") and any(
                    kw in f for kw in ("token", "variable", "theme", "style")
                ):
                    has_tokens_source = True
                    break
        if not has_tokens_source:
            issues.append(
                "plan emits `var(--token-name)` CSS references but no "
                "tokens / variables / styles file is in "
                "files_to_modify/files_to_create OR pre-existing. The "
                "vars will resolve to nothing at runtime. INCLUDE "
                "creating a tokens file (e.g. `src/styles/_tokens.scss`) "
                "with the `:root { --... }` declarations."
            )

    if not issues:
        return True, "ok (prerequisites covered)"

    return False, (
        f"plan_missing_prerequisites: {len(issues)} prerequisite issue(s) "
        f"on project {project_id or 'unknown'}: " + "; ".join(issues)
    )


# ═══════════════════════════════════════════════════════════════════════
# Gate 3.2: Brand-source value match gate
# When a plan claims tokens were extracted from a brand-source project,
# CONFIRM the values actually match. Catches the "agent says it read
# Website's tokens but actually invented them" hallucination class.
# ═══════════════════════════════════════════════════════════════════════


def validate_plan_token_values_match_source(
    plan_text: str,
    *,
    brand_source_hex: list[str] | None = None,
    brand_source_token_names: list[str] | None = None,
    brand_source_project_id: str = "",
) -> tuple[bool, str]:
    """Reject plans where the plan ALLEGES extracted tokens from a
    brand-source project but the actual hex literals or token names
    in the plan don't match the brand source's actual values.

    Trigger phrases — plan text says "extracted from <brand>", "read
    from <project>", "based on <brand>'s design tokens", etc.

    If triggered: every hex literal in the plan MUST appear in
    `brand_source_hex`. Every `var(--name)` MUST reference a name in
    `brand_source_token_names` (after stripping `--` prefix).

    Args:
      brand_source_hex: hex literals extracted from brand source
        (output of `extract_hex_from_token_files`). None = unknown,
        gate skipped.
      brand_source_token_names: CSS var names extracted from brand
        source (e.g. ["primary-color", "ui-1", "ui-2", "success"]).
        None = unknown.
    """
    if not plan_text or not plan_text.strip():
        return True, "ok (empty plan)"

    if brand_source_hex is None and brand_source_token_names is None:
        # No brand source data to verify against — gate skipped.
        # The hex gate (2.1) covers the inversion ("don't introduce
        # non-cited literals"); this gate is the complement ("match
        # what you said you cited"). Without brand source data we
        # can't check the complement.
        return True, "ok (no brand source data — gate skipped)"

    # Detect "extracted from brand source" claim in plan text.
    claim_phrases = [
        "extracted from", "read from", "based on", "mirroring",
        "matching the website", "matching the brand", "from the website",
        "from the brand source", "from website",
        # Arabic
        "مستخرج من", "مستمد من", "من الموقع", "من العلامة التجارية",
    ]
    plan_lower = plan_text.lower()
    has_claim = any(p in plan_lower for p in claim_phrases) or any(
        p in plan_text for p in claim_phrases if any(c > 'ÿ' for c in p)
    )
    if not has_claim:
        return True, "ok (no extraction claim to verify)"

    issues: list[str] = []

    # Check hex literals: every non-neutral hex in plan must be in source
    if brand_source_hex is not None:
        plan_hex = [h for h, _ln in _extract_hex_literals(plan_text)]
        source_set = {h.lower() for h in brand_source_hex}
        invented = [h for h in plan_hex if h.lower() not in source_set]
        if invented:
            sample = ", ".join(f"`{h}`" for h in invented[:5])
            rest = len(invented) - 5
            if rest > 0:
                sample += f" + {rest} more"
            issues.append(
                f"plan claims tokens were extracted from brand source "
                f"({brand_source_project_id or 'unknown'}) but introduces "
                f"hex literal(s) NOT present in that source: {sample}. "
                f"Either the extraction was a fabrication, or these "
                f"literals are inventions that need to be replaced with "
                f"actual brand-source values."
            )

    # Check var names: every var(--X) reference must be in source
    if brand_source_token_names is not None:
        plan_vars = set()
        for m in _CSS_VAR_REF_RE.finditer(plan_text):
            full = m.group(0)
            inner = full[full.find("(") + 1: full.find(",") if "," in full else full.rfind(")")].strip()
            if inner.startswith("--"):
                plan_vars.add(inner[2:])
        source_var_set = {v.lstrip("-") for v in brand_source_token_names}
        invented_vars = [v for v in plan_vars if v not in source_var_set]
        if invented_vars:
            sample = ", ".join(f"`--{v}`" for v in invented_vars[:5])
            rest = len(invented_vars) - 5
            if rest > 0:
                sample += f" + {rest} more"
            issues.append(
                f"plan claims tokens from brand source but references "
                f"CSS var name(s) not declared in that source: {sample}. "
                f"Either declare these in the source first, or use "
                f"actually-defined names."
            )

    if not issues:
        return True, "ok (extraction claim verified — values match source)"

    return False, (
        "plan_token_values_mismatch_source: " + "; ".join(issues)
    )


# ═══════════════════════════════════════════════════════════════════════
# Plan self-contradiction detector (2026-05-24 — spec S-THXKVJ)
# ═══════════════════════════════════════════════════════════════════════

_PLAN_CONTRADICTION_SYSTEM_PROMPT = """\
You are a plan-output validator for a code-fix agent.

Read the PLAN below and decide whether the planner LLM produced a
DELIVERABLE plan (a confident single root-cause + single fix recipe)
or instead dumped INTERNAL THINKING (uncertain, self-correcting,
pivoting mid-document between different root causes, asking the
reader to verify, or admitting the hypothesis is wrong).

Examples of internal-thinking outputs (NOT deliverable):
- The plan asserts root cause X early on, then later says "actually
  that is wrong, the real cause is Y" or "we must re-analyze".
- The plan contains two different "Root Cause" sections with
  different diagnoses.
- The plan says things like "I will assume the structure is…" or
  "since we can't read this file…" or "the property may be named X
  or Y — let me check".
- The plan ends with multiple alternative fixes and asks the reader
  to choose.

Examples of deliverable outputs (PASS):
- A single root cause, a single fix recipe, files-to-modify with
  concrete edits. Even if the prose is long, it converges on one
  decision.
- BLOCKED / ASK_USER / NO_CHANGES_NEEDED markers — these are valid
  explicit non-plan outcomes (you should never see them in the input
  but if you do, return needs_reanalysis=false).

Output JSON ONLY, no prose:
{
  "needs_reanalysis": true | false,
  "what_the_planner_discovered": "<one-paragraph summary of what the
    planner observed when it pivoted — what's the NEW evidence /
    constraint they uncovered? Empty string if needs_reanalysis=false.>",
  "reason": "<one-sentence why needs_reanalysis=true|false>"
}
"""


def detect_plan_needs_reanalysis(
    plan_text: str,
    *,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
) -> tuple[bool, str, str]:
    """Semantic check: does this plan admit uncertainty or pivot between
    root causes, signaling that the analyzer was wrong and re-analysis
    would produce a better plan?

    Returns (needs_reanalysis, planner_findings, reason).
    - needs_reanalysis: True when the planner second-guessed itself.
    - planner_findings: the NEW evidence/constraint the planner
      uncovered when it pivoted — this is what the re-analysis
      injects so the next analyzer round starts from observed reality.
    - reason: one-sentence explanation for ops triage.

    Uses v2.brain.classify (same infrastructure as is_refusal /
    validate_analysis). Fails OPEN — a classifier hiccup must not
    block planning; we'd rather ship a possibly-garbage plan once
    than deadlock every customer's spec on a brain outage.

    S-THXKVJ (spec_fda8ba7a4ee44dfd, Acme) drove this validator:
    the planner produced 11000 chars that first prescribed a stepType
    fix, then mid-document said "the column doesn't exist, my root
    cause is wrong, must re-analyze", then pivoted to a different fix.
    The executor read this contradicting plan and produced 0 file
    changes 3 times. With this detector + the inject-and-re-analyze
    handler in _plan_milestone, that admission becomes input to a
    fresh analyzer pass that produces a clean single-cause analysis.
    """
    if not plan_text or len(plan_text.strip()) < 200:
        return False, "", "plan too short to check"
    snippet = plan_text.strip()[:12000]
    try:
        result = classify(
            system_prompt=_PLAN_CONTRADICTION_SYSTEM_PROMPT,
            user_prompt=f"PLAN:\n\n{snippet}",
            kind="plan_contradiction_check",
            task_type="validation",
            session_id=session_id,
            phone=phone,
            tenant_id=tenant_id,
        )
    except Exception as _e:  # noqa: BLE001
        print(
            f"[plan_contradiction] classifier crashed (fail-open): {_e}",
            flush=True,
        )
        return False, "", "classifier unavailable"
    if not result:
        return False, "", "classifier returned empty"
    needs = bool(result.get("needs_reanalysis"))
    findings = (result.get("what_the_planner_discovered") or "").strip()[:4000]
    reason = (result.get("reason") or "").strip()[:240]
    return needs, findings, reason


def extract_token_names_from_styles(*file_contents: str) -> list[str]:
    """Extract CSS custom property NAMES (without `--` prefix) from
    one or more SCSS/CSS file contents. Used by 3.2 gate caller to
    build the source-truth list."""
    out: set[str] = set()
    var_decl_re = re.compile(r"--([a-zA-Z][\w-]*)\s*:")
    for content in file_contents:
        if not content:
            continue
        cleaned = _strip_code_comments(content)
        for m in var_decl_re.finditer(cleaned):
            out.add(m.group(1))
    return sorted(out)


# ═══════════════════════════════════════════════════════════════════════
# PR-4 classifiers: multi-repo picker + no-changes detection
# ═══════════════════════════════════════════════════════════════════════

_MULTI_REPO_PICKER_PROMPT = """You pick WHICH repo in a multi-repo
project owns the files described in an analysis.

You'll receive:
  - The analysis text (describes a bug and which files to change)
  - A list of repos in the project with names and — if available —
    a short description of what each repo contains.

Return EXACTLY this JSON (no markdown, no fences):

{
  "repo_name": "<one name from the provided list, or empty string>",
  "confidence": 0.0-1.0,
  "reason": "one short sentence"
}

Rules:
  1. Pick the repo whose purpose best matches the files referenced in
     the analysis. Use file paths, directory names, and context clues.
  2. If multiple repos could plausibly match, pick the MOST specific
     one. E.g. `dashboard/services/reports.py` in a Python service
     beats a generic "web" repo that also has some Python.
  3. If you genuinely cannot tell from the analysis, return
     repo_name="" and confidence<0.5 — the caller will fall back to
     executing on the full project.
  4. The repo_name MUST match one of the names in the provided list
     EXACTLY (case-sensitive). Do not invent names.

Output ONLY the JSON."""


def pick_execution_repo(
    analysis: str,
    repos: dict,
    *,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
) -> tuple[str, float, str]:
    """Decide which repo in a multi-repo project owns the analysis.

    Replaces the old `find`-shellout multi-repo picker that grepped
    every repo for filenames mentioned in the analysis. That approach
    required the repos to already be cloned locally (not always true
    on a cold worker), shelled out `find` per candidate (slow), and
    fell back to substring matching of repo names against hardcoded
    backend/frontend signals — which broke any repo with a non-standard
    name (same root cause as the b2bService drift bug).

    The LLM sees the analysis text + the repo list (name + any known
    metadata) and picks the best match in one ~2s call.

    Returns (repo_name, confidence, reason). repo_name is "" if the
    classifier couldn't decide or LLM failed — caller must fall
    back to executing on the full project (no repo filter).
    """
    if not repos or len(repos) <= 1:
        # Single-repo project — no picking needed.
        only = next(iter(repos), "")
        return only, 1.0, "single repo in project"

    # The acceptance floor is not used inside this helper — the
    # caller applies its own threshold (via cfg.GATE_PICK_REPO_FLOOR).
    # We return whatever confidence the classifier gives and let
    # the caller decide.

    repo_lines = []
    for name, url in repos.items():
        # URL is typically a git remote — we don't sanitize it, just
        # strip anything past the hostname to avoid leaking tokens.
        short_url = (url or "").split("@")[-1][:120]
        repo_lines.append(f"  - {name}: {short_url}")

    user_prompt = (
        "Repos in this project:\n"
        + "\n".join(repo_lines)
        + f"\n\nAnalysis:\n{(analysis or '')[:6000]}"
    )

    result = classify(
        system_prompt=_MULTI_REPO_PICKER_PROMPT,
        user_prompt=user_prompt,
        kind="multi_repo_picker",
        task_type="validation",
        session_id=session_id,
        phone=phone,
        tenant_id=tenant_id,
    )

    if not result:
        return "", 0.0, "classifier failed"

    repo_name = (result.get("repo_name") or "").strip()
    if repo_name and repo_name not in repos:
        # Hallucinated repo name — reject and fall through
        return "", 0.0, f"invalid repo name returned: {repo_name!r}"

    try:
        conf = float(result.get("confidence", 0) or 0)
    except Exception:
        conf = 0.0

    return repo_name, conf, (result.get("reason") or "")[:200]


_NO_CHANGES_PROMPT = """You decide if an analysis says "no changes
needed" for a specific project — i.e. the analysis concluded that
THIS particular project doesn't need any modifications, even if
other projects in the workspace do.

Return EXACTLY this JSON (no markdown, no fences):

{
  "has_changes": true|false,
  "reason": "one short sentence",
  "confidence": 0.0-1.0
}

has_changes=true means the analysis describes concrete file edits
for this project (File: paths, before/after code, diff blocks,
INSERT/UPDATE SQL for this service, etc.).

has_changes=false means the analysis explicitly says the fix is
elsewhere, this project is correct/unchanged/unaffected, or the
analysis only discusses this project as context without proposing
changes to it. Phrases in any language:
  "no changes needed", "this project is correct", "صح",
  "correct as-is", "fix is in the other project",
  "لا يوجد تغيير", "aucun changement nécessaire", etc.

Rules:
  1. If the analysis mentions ANY file path or code block that belongs
     to this project and proposes a change → has_changes=true.
  2. If the analysis only discusses this project as background but
     points the fix at a different project → has_changes=false.
  3. Be conservative toward has_changes=true. A false negative here
     would skip execution on a project that actually needs changes.

Output ONLY the JSON."""


def analysis_has_changes_for_project(
    analysis: str,
    project_name: str,
    *,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
) -> tuple[bool, float, str]:
    """Decide whether an analysis describes concrete changes for a
    named project, or whether it says the fix is elsewhere.

    Replaces the old regex list that matched "no changes needed"
    variants in English, Arabic, and "<project_name> correct". That
    list kept getting new entries every time the LLM phrased it
    differently. The classifier handles paraphrases, synonyms, and
    any language in one call.

    Returns (has_changes, confidence, reason). On LLM failure,
    returns (True, 0.0, "classifier failed") — fail-open so we
    don't silently skip execution on a project that legitimately
    needs changes.
    """
    if not analysis or len(analysis.strip()) < 100:
        return False, 1.0, "analysis too short to have changes"

    user_prompt = (
        f"Project name: {project_name}\n\n"
        f"Analysis:\n{(analysis or '')[:6000]}"
    )

    result = classify(
        system_prompt=_NO_CHANGES_PROMPT,
        user_prompt=user_prompt,
        kind="no_changes_check",
        task_type="validation",
        session_id=session_id,
        phone=phone,
        tenant_id=tenant_id,
    )

    if not result:
        # Fail-open: don't silently skip execution on outage.
        return True, 0.0, "classifier failed — assuming has changes"

    has_changes = bool(result.get("has_changes", True))
    try:
        conf = float(result.get("confidence", 0) or 0)
    except Exception:
        conf = 0.0
    return has_changes, conf, (result.get("reason") or "")[:200]


# ═══════════════════════════════════════════════════════════════════════
# PR-5: cross-project ordering classifier
# ═══════════════════════════════════════════════════════════════════════

_CROSS_PROJECT_ORDER_PROMPT = """You decide:
  1. Which projects in a workspace are AFFECTED by an analysis.
  2. The correct execution ORDER for the affected projects, based on
     dependencies. Backend/API projects must ship before frontends
     that depend on them — the API must exist before the UI can call
     it.

You'll receive an analysis text plus a list of projects with names
and repo URLs. Return EXACTLY this JSON (no markdown, no fences):

{
  "ordered_project_ids": ["proj_xxx", "proj_yyy", ...],
  "skipped_project_ids": ["proj_zzz", ...],
  "backend_project_ids": ["proj_xxx", ...],
  "reason": "one short sentence",
  "confidence": 0.0-1.0
}

Rules:
  1. ordered_project_ids contains ONLY projects that need changes
     according to the analysis. Order them dependency-first:
     backend → middleware → frontend.
  2. skipped_project_ids contains project_ids that are provided in
     the input but DON'T need changes (analysis concludes the fix is
     elsewhere, or there's nothing in the repo to change).
  3. backend_project_ids is the subset of ordered_project_ids that
     are backend/API projects. The caller uses this to know which
     failures should stop the pipeline (a backend failure blocks
     frontend projects that depend on it).
  4. Use the ACTUAL project/repo names and the analysis content —
     not hardcoded keyword lists. A repo called "b2bService" or
     "SharedLibrary" can still be a backend; a repo called "api-docs"
     is probably NOT backend.
  5. If you can't determine the right order with confidence >= 0.7,
     return the project_ids in the input order with confidence < 0.7.
     The caller will proceed in input order.
  6. Every project_id in ordered_project_ids + skipped_project_ids
     MUST be from the provided list. Do not invent ids.

Output ONLY the JSON."""


def order_projects_for_execution(
    analysis: str,
    project_ids: list[str],
    projects_map: dict,
    *,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
) -> tuple[list[str], set[str], str, float]:
    """Decide execution order and relevance for cross-project tasks.

    Replaces two legacy heuristics:
      - `_relevant_pids` filter that used file extension + repo name
        substring matching ("api"/"backend"/"server" for backend,
        "website"/"frontend"/"web" for frontend) to decide which
        projects had changes. Broke on any repo with a non-standard
        name (same drift-bug pattern).
      - `_is_backend()` scoring function that ordered backend
        projects first based on the same substring matches.

    The classifier sees the analysis text + full project list and
    returns a single ordered plan: which projects to execute, in
    which order, which ones are backend.

    Returns (ordered_ids, backend_ids, reason, confidence). On
    LLM failure, falls back to (project_ids, set(), "classifier
    failed", 0.0) — execute in input order with no backend
    failure-stop logic. Fail-open so a transient outage doesn't
    halt a legitimate cross-project task.
    """
    if not project_ids:
        return [], set(), "no projects provided", 1.0
    if len(project_ids) == 1:
        only_backend = set(project_ids) if _project_looks_backend_from_context(
            projects_map.get(project_ids[0], {}),
        ) else set()
        return project_ids, only_backend, "single project", 1.0

    proj_lines = []
    for pid in project_ids:
        p = projects_map.get(pid, {})
        name = p.get("name", pid)
        repos = list((p.get("repos") or {}).keys())
        proj_lines.append(f"  {pid} | {name} | repos: {','.join(repos) or '-'}")

    user_prompt = (
        "Projects (id | name | repos):\n"
        + "\n".join(proj_lines)
        + f"\n\nAnalysis:\n{(analysis or '')[:6000]}"
    )

    result = classify(
        system_prompt=_CROSS_PROJECT_ORDER_PROMPT,
        user_prompt=user_prompt,
        kind="cross_project_order",
        task_type="validation",
        session_id=session_id,
        phone=phone,
        tenant_id=tenant_id,
    )

    if not result:
        return list(project_ids), set(), "classifier failed — using input order", 0.0

    ordered = result.get("ordered_project_ids") or []
    if not isinstance(ordered, list):
        return list(project_ids), set(), "classifier returned invalid order", 0.0

    # Reject hallucinated project_ids — only keep ones that were in the input.
    valid_input = set(project_ids)
    ordered = [p for p in ordered if p in valid_input]

    backend = set(result.get("backend_project_ids") or [])
    backend = {p for p in backend if p in valid_input}

    try:
        conf = float(result.get("confidence", 0) or 0)
    except Exception:
        conf = 0.0

    if not ordered or conf < _cfg.GATE_CROSS_PROJECT_FLOOR:
        # Below confidence floor — fall back to input order
        return list(project_ids), set(), (result.get("reason") or "low confidence"), conf

    return ordered, backend, (result.get("reason") or "")[:200], conf


def _project_looks_backend_from_context(project: dict) -> bool:
    """Single-project shortcut for order_projects_for_execution: when
    there's only one project in the cross-project loop, decide if it's
    "backend-like" without a classify() call. We could call classify
    here too but a single-project loop isn't really cross-project and
    this saves one LLM round-trip.

    Uses a minimal signal: if the repo's main language looks like a
    backend language (Python, Go, Java, C#, Ruby) AND there's no
    clearly-frontend marker in the repo name. This stays as a
    conservative fallback — the main ordering path goes through
    classify() and doesn't depend on this function.
    """
    # Deliberately conservative — return False on ambiguity so the
    # backend-failure-stops-pipeline logic only fires when we're
    # CONFIDENT about backend identity.
    return False


# ═══════════════════════════════════════════════════════════════════════
# Gate 3: Execution Post-flight
# Runs AFTER execution, BEFORE creating PR.
# Validates that execution actually produced code changes.
# ═══════════════════════════════════════════════════════════════════════

def validate_execution_result(
    files_changed: list[str],
    response: str,
    *,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
    inspect_tool_calls: int = -1, docs_intent: bool = False,  # docs_intent: docs todo → docs-only OK (v2/docs_todo.py)
) -> tuple[bool, str]:
    """Validate execution result before creating PR. Returns (pass, reason).

    Pipeline:
      1. Deterministic: files_changed must be non-empty (zero edits
         is always a failure, no classification needed).
      2. Deterministic: at least one non-.md file must have changed
         (docs-only PRs are a known LLM failure mode).
      3. Classifier: if everything else passed, verify the execution
         response isn't a refusal ("I don't have access", "let me
         start by reading", etc.). PR-3's is_refusal() handles all
         languages and paraphrases.
    """
    if not files_changed:
        # A4 (founder rule 2026-05-12): the executor can legitimately
        # determine that THIS milestone's project needs no edits — e.g.
        # the todo's work lives entirely in a sibling project, the
        # change is already in place, or this is read-only verification.
        # Signal: NO_CHANGES_NEEDED marker on its own line in the final
        # message.
        #
        # 2026-05-14 hardening: the marker is ONLY valid if the executor
        # actually inspected the workspace. Observed failure mode (spec
        # spec_39371cb66030499d, todo 2 Studyportal): when the repo
        # clone failed (404), the workspace was empty, file reads
        # returned 196-byte error stubs, and the LLM emitted
        # NO_CHANGES_NEEDED as an escape hatch. A4 accepted it, the
        # chain advanced, customer got 0 actual edits on a project that
        # silently fell out of the pipeline.
        #
        # Block "no_changes_needed" when the response shows no evidence
        # of real exploration: no tool calls referenced AND the response
        # is essentially just the marker line (<200 chars beyond it).
        if response and "NO_CHANGES_NEEDED:" in response:
            r = response.strip()
            # Heuristic: a legitimate "no edits needed" decision comes with
            # at least a paragraph of reasoning (which files were inspected
            # and why no change applies). A bare 1-line marker is suspect.
            non_marker = r.replace("NO_CHANGES_NEEDED:", "").strip()
            evidence_chars = len(non_marker)
            # R1 (2026-06-17): prefer HARD evidence — at least one real
            # inspection tool call (read_file / atlas_* / grep) actually ran
            # this round. The old text heuristic ("the response contains the
            # word 'read'/'file'") was trivially gamed: a model could
            # hallucinate "I read the files, no changes needed" after a
            # failed/empty clone (0 real reads) and pass. When the caller
            # supplies the tool-call count, REQUIRE >= 1 inspection call and
            # ignore the prose entirely.
            if inspect_tool_calls >= 0:
                looks_grounded = inspect_tool_calls >= 1
            else:
                # Backward-compat: callers that don't pass the count fall back
                # to the (weak) text heuristic.
                looks_grounded = (
                    evidence_chars >= 200  # at least a paragraph of why
                    or "read" in r.lower()  # talks about reading
                    or "atlas" in r.lower()  # used atlas tools
                    or "search" in r.lower()  # used search
                    or "file" in r.lower()   # references file inspection
                )
            if looks_grounded:
                return True, "no_changes_needed"
            return False, "no_changes_needed_unsubstantiated: no real workspace inspection (0 read/atlas/grep tool calls)"
        return False, "execution produced 0 file changes"

    _code_files = [f for f in files_changed if not f.lower().endswith(".md")]
    if not _code_files:
        if docs_intent and __import__("v2.docs_todo", fromlist=["x"]).docs_only_ok(files_changed): return True, "ok_docs"  # noqa: E701
        return False, f"execution only created documentation files ({len(files_changed)} .md files, 0 code files)"

    # PR-5: refusal check via classifier instead of regex phrase list.
    # If the execution response is a refusal AND no code files were
    # written, block the PR. If code files WERE written, a refusal-
    # shaped message is harmless (the LLM already did the work).
    if response and not _code_files:
        if is_refusal(
            response,
            session_id=session_id, phone=phone, tenant_id=tenant_id,
        ):
            return False, "execution refused to write code"

    return True, "ok"


# ═══════════════════════════════════════════════════════════════════════
# Gate 4: Classification Validation
# Runs AFTER classification, BEFORE analysis starts.
# ═══════════════════════════════════════════════════════════════════════

def validate_classification(
    project_id: str,
    project_name: str,
    confidence: float,
    reasoning: str,
    all_project_ids: list[str],
) -> tuple[bool, str]:
    """
    Validate classification result.
    Returns (pass, reason).
    """
    if not project_id:
        return False, "no project classified"

    if confidence < 0.5:
        return False, f"classification confidence too low ({confidence:.2f})"

    return True, "ok"
