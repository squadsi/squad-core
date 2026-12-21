from __future__ import annotations

import re
from typing import Iterable

from workflow.intake_models import (
    DEFAULT_SCOPE_CONFIDENCE_EXPLICIT,
    DEFAULT_SCOPE_CONFIDENCE_SINGLE_PROJECT,
    MIN_REQUEST_LENGTH,
    IntakeInput,
    IntakeResult,
    ProjectCandidate,
    ScopeResolution,
    WorkspaceCandidate,
    build_intake_blocked_result,
    build_intake_result,
    build_scope_resolution,
)
from workflow.risk import assess_risk
from workflow.states import (
    AdmissionStatus,
    IntakeBlockReason,
    SensitiveArea,
    State,
    TaskType,
)

# ---------------------------------
# Config
# ---------------------------------

_MIN_SCOPE_GAP = 0.25

_EDGE_FILLERS_EN = {
    "please",
    "pls",
    "plz",
    "kindly",
    "help",
    "can",
    "could",
    "would",
}

_EDGE_FILLERS_AR = {
    # Arabic fillers removed - English only
}

_UNSUPPORTED_PATTERNS = [
    re.compile(r"\brefund me\b", re.IGNORECASE),
    re.compile(r"\bcancel my subscription\b", re.IGNORECASE),
]

_UI_TEXT_PATTERNS = [
    re.compile(r"\btext\b", re.IGNORECASE),
    re.compile(r"\blabel\b", re.IGNORECASE),
    re.compile(r"\bcopy\b", re.IGNORECASE),
    re.compile(r"\bheadline\b", re.IGNORECASE),
    re.compile(r"\btitle\b", re.IGNORECASE),
    re.compile(r"\bhero\b", re.IGNORECASE),
    re.compile(r"\btypo\b", re.IGNORECASE),
    re.compile(r"\btranslate\b", re.IGNORECASE),
    re.compile(r"\bstring\b", re.IGNORECASE),
    re.compile(r"\bwording\b", re.IGNORECASE),
]

_STYLE_PATTERNS = [
    re.compile(r"\bcss\b", re.IGNORECASE),
    re.compile(r"\bscss\b", re.IGNORECASE),
    re.compile(r"\bstyle\b", re.IGNORECASE),
    re.compile(r"\bspacing\b", re.IGNORECASE),
    re.compile(r"\bpadding\b", re.IGNORECASE),
    re.compile(r"\bmargin\b", re.IGNORECASE),
    re.compile(r"\bcolor\b", re.IGNORECASE),
    re.compile(r"\bfont\b", re.IGNORECASE),
    re.compile(r"\blayout\b", re.IGNORECASE),
    re.compile(r"\bdesign\b", re.IGNORECASE),
]

_I18N_PATTERNS = [
    re.compile(r"\bi18n\b", re.IGNORECASE),
    re.compile(r"\btranslation\b", re.IGNORECASE),
    re.compile(r"\blocale\b", re.IGNORECASE),
    re.compile(r"\blocalization\b", re.IGNORECASE),
]

_DOC_PATTERNS = [
    re.compile(r"\breadme\b", re.IGNORECASE),
    re.compile(r"\bdocumentation\b", re.IGNORECASE),
    re.compile(r"\bdocs?\b", re.IGNORECASE),
    re.compile(r"\bmd\b", re.IGNORECASE),
]

_CI_PATTERNS = [
    re.compile(r"\bci\b", re.IGNORECASE),
    re.compile(r"\bcd\b", re.IGNORECASE),
    re.compile(r"\bworkflow\b", re.IGNORECASE),
    re.compile(r"\bgithub actions\b", re.IGNORECASE),
    re.compile(r"\bdeploy\w*\b", re.IGNORECASE),
    re.compile(r"\bdocker\b", re.IGNORECASE),
    re.compile(r"\bpipeline\b", re.IGNORECASE),
]

_CONFIG_PATTERNS = [
    re.compile(r"\bconfig\b", re.IGNORECASE),
    re.compile(r"\benv\b", re.IGNORECASE),
    re.compile(r"\bsettings\b", re.IGNORECASE),
    re.compile(r"\bvariable\b", re.IGNORECASE),
    re.compile(r"\b\.env\b", re.IGNORECASE),
]

_REFACTOR_PATTERNS = [
    re.compile(r"\brefactor\b", re.IGNORECASE),
    re.compile(r"\brestructure\b", re.IGNORECASE),
    re.compile(r"\bcleanup\b", re.IGNORECASE),
    re.compile(r"\breorganize\b", re.IGNORECASE),
    re.compile(r"\brename\b", re.IGNORECASE),
]

_FEATURE_PATTERNS = [
    re.compile(r"\badd\b", re.IGNORECASE),
    re.compile(r"\bcreate\b", re.IGNORECASE),
    re.compile(r"\bimplement\b", re.IGNORECASE),
    re.compile(r"\bnew feature\b", re.IGNORECASE),
]

_BUG_PATTERNS = [
    re.compile(r"\bfix\b", re.IGNORECASE),
    re.compile(r"\bbug\b", re.IGNORECASE),
    re.compile(r"\berror\b", re.IGNORECASE),
    re.compile(r"\bissue\b", re.IGNORECASE),
    re.compile(r"\bbroken\b", re.IGNORECASE),
    re.compile(r"\bproblem\b", re.IGNORECASE),
    re.compile(r"\bsolve\b", re.IGNORECASE),
    re.compile(r"\bdebug\b", re.IGNORECASE),
]

_ANALYSIS_ONLY_PATTERNS = [
    re.compile(r"\banaly[sz]e\b", re.IGNORECASE),
    re.compile(r"\binvestigate\b", re.IGNORECASE),
    re.compile(r"\bexplain\b", re.IGNORECASE),
    re.compile(r"\bwhy\b", re.IGNORECASE),
    re.compile(r"\breview\b", re.IGNORECASE),
    re.compile(r"\bcheck\b", re.IGNORECASE),
]

_SENSITIVE_AREA_PATTERNS: dict[SensitiveArea, list[re.Pattern[str]]] = {
    SensitiveArea.PRICING: [
        re.compile(r"\bpric(?:e|ing|ed)\b", re.IGNORECASE),
        re.compile(r"\bsubscription\b", re.IGNORECASE),
        re.compile(r"\bdiscount\b", re.IGNORECASE),
        re.compile(r"\bplan\b", re.IGNORECASE),
    ],
    SensitiveArea.AUTH: [
        re.compile(r"\bauth\w*\b", re.IGNORECASE),
        re.compile(r"\blogin\b", re.IGNORECASE),
        re.compile(r"\bpassword\b", re.IGNORECASE),
        re.compile(r"\btoken\b", re.IGNORECASE),
        re.compile(r"\bjwt\b", re.IGNORECASE),
        re.compile(r"\boauth\b", re.IGNORECASE),
        re.compile(r"\bsso\b", re.IGNORECASE),
        re.compile(r"\bpermission\w*\b", re.IGNORECASE),
        re.compile(r"\brole\b", re.IGNORECASE),
    ],
    SensitiveArea.BILLING: [
        re.compile(r"\bbilling\b", re.IGNORECASE),
        re.compile(r"\bpayment\b", re.IGNORECASE),
        re.compile(r"\binvoice\b", re.IGNORECASE),
        re.compile(r"\brefund\b", re.IGNORECASE),
    ],
    SensitiveArea.PERMISSIONS: [
        re.compile(r"\bpermission\w*\b", re.IGNORECASE),
        re.compile(r"\baccess\b", re.IGNORECASE),
        re.compile(r"\brole\b", re.IGNORECASE),
        re.compile(r"\bauthoriz\w*\b", re.IGNORECASE),
    ],
    SensitiveArea.CONFIG: [
        re.compile(r"\bconfig\b", re.IGNORECASE),
        re.compile(r"\bsettings\b", re.IGNORECASE),
        re.compile(r"\b\.env\b", re.IGNORECASE),
        re.compile(r"\benv\b", re.IGNORECASE),
    ],
    SensitiveArea.CI: [
        re.compile(r"\bci\b", re.IGNORECASE),
        re.compile(r"\bcd\b", re.IGNORECASE),
        re.compile(r"\bworkflow\b", re.IGNORECASE),
        re.compile(r"\bpipeline\b", re.IGNORECASE),
    ],
    SensitiveArea.DEPLOYMENT: [
        re.compile(r"\bdeploy\w*\b", re.IGNORECASE),
        re.compile(r"\bproduction\b", re.IGNORECASE),
        re.compile(r"\bdocker\b", re.IGNORECASE),
        re.compile(r"\brelease\b", re.IGNORECASE),
    ],
    SensitiveArea.SECURITY: [
        re.compile(r"\bsecret\w*\b", re.IGNORECASE),
        re.compile(r"\bencrypt\w*\b", re.IGNORECASE),
        re.compile(r"\bssl\b", re.IGNORECASE),
        re.compile(r"\btls\b", re.IGNORECASE),
        re.compile(r"\bsecurity\b", re.IGNORECASE),
    ],
    SensitiveArea.SHARED_COMPONENT: [
        re.compile(r"\bshared component\b", re.IGNORECASE),
        re.compile(r"\bshared ui\b", re.IGNORECASE),
        re.compile(r"\bcommon component\b", re.IGNORECASE),
        re.compile(r"\bcomponent used everywhere\b", re.IGNORECASE),
    ],
}


def process_intake(data: IntakeInput) -> IntakeResult:
    """
    Stateless intake processor.

    Returns IntakeResult only.
    Use get_post_intake_state(result) to determine the next workflow state.
    """
    context_block = _validate_context(data)
    if context_block is not None:
        return context_block

    request_block = _validate_request(data.raw_request)
    if request_block is not None:
        return request_block

    normalized_request = _normalize_request(data.raw_request)

    task_type_candidate, task_type_confidence, intent_reasons = _detect_task_type(normalized_request)
    sensitive_areas = _detect_sensitive_areas(normalized_request)

    risk = assess_risk(
        request_text=normalized_request,
        task_type=task_type_candidate,
        sensitive_areas=sensitive_areas,
    )

    scope = _resolve_scope(
        normalized_request=normalized_request,
        explicit_project_id=data.explicit_project_id,
        workspace_id=data.workspace_id,
        user_project_ids=data.user_project_ids,
        all_projects=data.all_projects,
        all_workspaces=data.all_workspaces,
    )

    metadata = {
        "intent_reasons": intent_reasons,
        "channel": data.channel,
        "parent_task_id": data.parent_task_id,
        "recommended_next_state": get_post_intake_state_from_parts(
            admission_status=_predict_admission_status_for_scope(scope, task_type_candidate),
            scope=scope,
        ).value,
    }

    return build_intake_result(
        normalized_request=normalized_request,
        task_type_candidate=task_type_candidate,
        task_type_confidence=task_type_confidence,
        sensitive_areas=sensitive_areas,
        risk_candidate=risk.level,
        risk_score=risk.score,
        risk_reasons=risk.reasons,
        scope=scope,
        workspace_candidates=_workspace_candidates_for_ui(data),
        project_candidates=_project_candidates_for_ui(data),
        metadata=metadata,
    )


def get_post_intake_state(result: IntakeResult) -> State:
    """
    Decide next workflow state after intake result is produced.

    main.py usage:
        result = process_intake(data)
        next_state = get_post_intake_state(result)
        # → TASK_REGISTERED, AWAITING_SCOPE_CONFIRMATION, or BLOCKED
    """
    return get_post_intake_state_from_parts(
        admission_status=result.admission_status,
        scope=result.scope,
    )


def get_post_intake_state_from_parts(
    *,
    admission_status: AdmissionStatus,
    scope: ScopeResolution,
) -> State:
    if admission_status == AdmissionStatus.ACCEPTED:
        return State.TASK_REGISTERED

    if admission_status in {
        AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY,
        AdmissionStatus.NEEDS_CLARIFICATION,
    }:
        return State.AWAITING_SCOPE_CONFIRMATION

    return State.BLOCKED


def _predict_admission_status_for_scope(
    scope: ScopeResolution,
    task_type_candidate: TaskType,
) -> AdmissionStatus:
    """
    Predict admission status prior to build_intake_result, only for metadata hints.
    Final admission status still comes from build_intake_result.
    """
    if task_type_candidate == TaskType.UNSUPPORTED:
        return AdmissionStatus.BLOCKED

    if scope.project_id is None:
        if scope.project_candidates:
            return AdmissionStatus.NEEDS_CLARIFICATION
        return AdmissionStatus.BLOCKED

    if scope.confidence < 0.50:
        return AdmissionStatus.NEEDS_CLARIFICATION

    if scope.confidence < 0.75:
        return AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY

    return AdmissionStatus.ACCEPTED


def _validate_context(data: IntakeInput) -> IntakeResult | None:
    if not data.actor.is_authenticated:
        return build_intake_blocked_result(
            normalized_request=None,
            block_reason=IntakeBlockReason.ACTOR_NOT_AUTHORIZED,
            workspace_candidates=_workspace_candidates_for_ui(data),
            project_candidates=_project_candidates_for_ui(data),
        )

    workspace = _find_workspace(data.workspace_id, data.all_workspaces)
    if workspace is None:
        return build_intake_blocked_result(
            normalized_request=None,
            block_reason=IntakeBlockReason.WORKSPACE_INACTIVE,
            workspace_candidates=_workspace_candidates_for_ui(data),
            project_candidates=_project_candidates_for_ui(data),
        )

    if not workspace.is_active:
        return build_intake_blocked_result(
            normalized_request=None,
            block_reason=IntakeBlockReason.WORKSPACE_INACTIVE,
            workspace_candidates=_workspace_candidates_for_ui(data),
            project_candidates=_project_candidates_for_ui(data),
        )

    accessible_projects = _get_accessible_projects(data)
    if not accessible_projects:
        return build_intake_blocked_result(
            normalized_request=None,
            block_reason=IntakeBlockReason.PROJECT_NOT_FOUND,
            workspace_candidates=_workspace_candidates_for_ui(data),
            project_candidates=_project_candidates_for_ui(data),
        )

    if data.explicit_project_id:
        explicit_project = _find_project(data.explicit_project_id, accessible_projects)
        if explicit_project is None:
            return build_intake_blocked_result(
                normalized_request=None,
                block_reason=IntakeBlockReason.PROJECT_NOT_FOUND,
                workspace_candidates=_workspace_candidates_for_ui(data),
                project_candidates=_project_candidates_for_ui(data),
            )

    return None


def _validate_request(raw_request: str) -> IntakeResult | None:
    text = (raw_request or "").strip()

    if not text:
        return build_intake_blocked_result(
            normalized_request=None,
            block_reason=IntakeBlockReason.MISSING_REQUEST,
        )

    collapsed = " ".join(text.split())
    if len(collapsed) < MIN_REQUEST_LENGTH:
        return build_intake_blocked_result(
            normalized_request=collapsed,
            block_reason=IntakeBlockReason.MISSING_REQUEST,
        )

    if _is_noise_only(collapsed):
        return build_intake_blocked_result(
            normalized_request=collapsed,
            block_reason=IntakeBlockReason.MISSING_REQUEST,
        )

    return None


def _normalize_request(raw_request: str) -> str:
    text = " ".join((raw_request or "").strip().split())
    if not text:
        return text

    tokens = text.split()

    while tokens and tokens[0].lower() in _EDGE_FILLERS_EN:
        tokens.pop(0)

    while tokens and tokens[-1].lower() in _EDGE_FILLERS_EN:
        tokens.pop()

    while tokens and tokens[0] in _EDGE_FILLERS_AR:
        tokens.pop(0)

    while tokens and tokens[-1] in _EDGE_FILLERS_AR:
        tokens.pop()

    return " ".join(tokens).strip() or text


def _detect_task_type(text: str) -> tuple[TaskType, float, tuple[str, ...]]:
    for pattern in _UNSUPPORTED_PATTERNS:
        if pattern.search(text):
            return TaskType.UNSUPPORTED, 0.95, ("unsupported_pattern",)

    analysis_match = _matches_any(text, _ANALYSIS_ONLY_PATTERNS)
    bug_match = _matches_any(text, _BUG_PATTERNS)
    feature_match = _matches_any(text, _FEATURE_PATTERNS)

    if analysis_match and not bug_match and not feature_match:
        return TaskType.ANALYSIS_ONLY, 0.90, ("analysis_only_pattern",)

    if _matches_any(text, _CI_PATTERNS):
        return TaskType.CI_CHANGE, 0.92, ("ci_pattern",)

    if _matches_any(text, _CONFIG_PATTERNS):
        return TaskType.CONFIG_CHANGE, 0.88, ("config_pattern",)

    if _matches_any(text, _I18N_PATTERNS):
        return TaskType.I18N_UPDATE, 0.88, ("i18n_pattern",)

    if _matches_any(text, _DOC_PATTERNS):
        return TaskType.DOCUMENTATION, 0.86, ("documentation_pattern",)

    if _matches_any(text, _STYLE_PATTERNS):
        return TaskType.STYLE_CHANGE, 0.84, ("style_pattern",)

    if _matches_any(text, _UI_TEXT_PATTERNS):
        return TaskType.UI_TEXT_EDIT, 0.84, ("ui_text_pattern",)

    if _matches_any(text, _REFACTOR_PATTERNS):
        return TaskType.REFACTOR, 0.80, ("refactor_pattern",)

    if feature_match:
        return TaskType.FEATURE_REQUEST, 0.78, ("feature_pattern",)

    if bug_match:
        return TaskType.BUG_FIX, 0.78, ("bug_pattern",)

    return TaskType.UNKNOWN, 0.40, ("fallback_unknown",)


def _detect_sensitive_areas(text: str) -> tuple[SensitiveArea, ...]:
    areas: list[SensitiveArea] = []

    for area, patterns in _SENSITIVE_AREA_PATTERNS.items():
        if _matches_any(text, patterns):
            areas.append(area)

    if not areas:
        return (SensitiveArea.NONE,)

    seen: set[SensitiveArea] = set()
    result: list[SensitiveArea] = []
    for area in areas:
        if area not in seen:
            seen.add(area)
            result.append(area)

    return tuple(result)


def _resolve_scope(
    *,
    normalized_request: str,
    explicit_project_id: str | None,
    workspace_id: str,
    user_project_ids: Iterable[str],
    all_projects: Iterable[ProjectCandidate],
    all_workspaces: Iterable[WorkspaceCandidate],
) -> ScopeResolution:
    workspace = _find_workspace(workspace_id, all_workspaces)
    if workspace is None or not workspace.is_active:
        return build_scope_resolution(
            project_id=None,
            confidence=0.0,
            reason="workspace_inactive",
        )

    allowed_project_ids = set(user_project_ids)
    accessible_projects = [
        project
        for project in all_projects
        if project.workspace_id == workspace_id and project.project_id in allowed_project_ids
    ]

    if explicit_project_id:
        explicit_project = _find_project(explicit_project_id, accessible_projects)
        if explicit_project is not None:
            return build_scope_resolution(
                project_id=explicit_project.project_id,
                confidence=DEFAULT_SCOPE_CONFIDENCE_EXPLICIT,
                repo_candidates=explicit_project.repo_candidates,
                reason="explicit_project",
                workspace_candidates=(workspace.workspace_id,),
                project_candidates=tuple(p.project_id for p in accessible_projects),
            )

    if len(accessible_projects) == 1:
        project = accessible_projects[0]
        return build_scope_resolution(
            project_id=project.project_id,
            confidence=DEFAULT_SCOPE_CONFIDENCE_SINGLE_PROJECT,
            repo_candidates=project.repo_candidates,
            reason="single_accessible_project",
            workspace_candidates=(workspace.workspace_id,),
            project_candidates=(project.project_id,),
        )

    if not accessible_projects:
        return build_scope_resolution(
            project_id=None,
            confidence=0.0,
            reason="no_accessible_projects",
            workspace_candidates=(workspace.workspace_id,),
            project_candidates=(),
        )

    scored_projects: list[tuple[ProjectCandidate, float]] = []
    for project in accessible_projects:
        score = _score_project_match(normalized_request, project)
        if score > 0:
            scored_projects.append((project, score))

    if not scored_projects:
        return build_scope_resolution(
            project_id=None,
            confidence=0.0,
            reason="no_keyword_match",
            workspace_candidates=(workspace.workspace_id,),
            project_candidates=tuple(p.project_id for p in accessible_projects),
        )

    scored_projects.sort(key=lambda item: item[1], reverse=True)

    best_project, best_score = scored_projects[0]
    second_score = scored_projects[1][1] if len(scored_projects) > 1 else 0.0
    gap = best_score - second_score

    if best_score >= 0.50 and gap >= _MIN_SCOPE_GAP:
        return build_scope_resolution(
            project_id=best_project.project_id,
            confidence=round(best_score, 2),
            repo_candidates=best_project.repo_candidates,
            reason=f"keyword_match_gap:{gap:.2f}",
            workspace_candidates=(workspace.workspace_id,),
            project_candidates=tuple(p.project_id for p in accessible_projects),
        )

    return build_scope_resolution(
        project_id=None,
        confidence=round(best_score, 2),
        repo_candidates=(),
        reason=f"ambiguous_keyword_match_gap:{gap:.2f}",
        workspace_candidates=(workspace.workspace_id,),
        project_candidates=tuple(p.project_id for p in accessible_projects),
    )


def _workspace_candidates_for_ui(data: IntakeInput) -> tuple[WorkspaceCandidate, ...]:
    return tuple(ws for ws in data.all_workspaces if ws.workspace_id == data.workspace_id)


def _project_candidates_for_ui(data: IntakeInput) -> tuple[ProjectCandidate, ...]:
    accessible_ids = set(data.user_project_ids)
    return tuple(
        project
        for project in data.all_projects
        if project.workspace_id == data.workspace_id and project.project_id in accessible_ids
    )


def _find_workspace(
    workspace_id: str,
    workspaces: Iterable[WorkspaceCandidate],
) -> WorkspaceCandidate | None:
    for workspace in workspaces:
        if workspace.workspace_id == workspace_id:
            return workspace
    return None


def _find_project(
    project_id: str,
    projects: Iterable[ProjectCandidate],
) -> ProjectCandidate | None:
    for project in projects:
        if project.project_id == project_id:
            return project
    return None


def _get_accessible_projects(data: IntakeInput) -> tuple[ProjectCandidate, ...]:
    allowed = set(data.user_project_ids)
    return tuple(
        project
        for project in data.all_projects
        if project.workspace_id == data.workspace_id and project.project_id in allowed
    )


def _is_noise_only(text: str) -> bool:
    letters = re.findall(r"[A-Za-z\u0600-\u06FF0-9]", text)
    if len(letters) < MIN_REQUEST_LENGTH:
        return True

    if re.fullmatch(r"[\W_]+", text, flags=re.UNICODE):
        return True

    lowered = text.lower().strip()
    if lowered in {"hi", "hello", "hey", "test"}:
        return True

    return False


def _matches_any(text: str, patterns: Iterable[re.Pattern[str]]) -> bool:
    return any(pattern.search(text) for pattern in patterns)


def _tokenize_for_matching(text: str) -> set[str]:
    tokens = re.findall(r"[A-Za-z0-9_]+|[\u0600-\u06FF]+", text.lower())
    return {token for token in tokens if token}


def _score_project_match(text: str, project: ProjectCandidate) -> float:
    """
    Returns a normalized score in [0.0, 1.0].

    Signals:
    - project name token matches
    - project keyword matches
    - repo candidate token matches
    - aliases from metadata
    """
    haystack = _tokenize_for_matching(text)
    if not haystack:
        return 0.0

    score = 0.0

    project_name_tokens = _tokenize_for_matching(project.name)
    repo_tokens = set()
    for repo in project.repo_candidates:
        repo_tokens.update(_tokenize_for_matching(repo))

    keyword_tokens = set()
    for keyword in project.keywords:
        keyword_tokens.update(_tokenize_for_matching(keyword))

    if haystack & project_name_tokens:
        score += 0.45

    if haystack & repo_tokens:
        score += 0.35

    overlap = haystack & keyword_tokens
    if overlap:
        score += min(0.30, 0.10 * len(overlap))

    aliases = project.metadata.get("aliases", ())
    alias_tokens = set()
    if isinstance(aliases, (list, tuple)):
        for alias in aliases:
            if isinstance(alias, str):
                alias_tokens.update(_tokenize_for_matching(alias))

    if haystack & alias_tokens:
        score += 0.20

    return min(score, 1.0)
