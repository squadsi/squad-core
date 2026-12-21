"""
Squad v2 — Clean Architecture Rebuild

Feature flag controlled migration from legacy to v2.

Usage:
    # Check if v2 is enabled
    from v2 import is_v2_enabled

    if is_v2_enabled():
        from v2.orchestration import TaskOrchestrator
        # use v2 flow
    else:
        # use legacy flow

    # Or use the unified handler
    from v2 import handle_message
    result = await handle_message(phone, text, project, ...)

Environment variables:
    SQUADCODE_V2=1              Enable v2 for all users
    SQUADCODE_V2_USERS=123,456  Enable v2 for specific users only
    SQUADCODE_V2_PERCENT=10     Enable v2 for 10% of users (A/B test)
"""

import os

# Feature flag configuration
# v2 is NOW DEFAULT — set SQUADCODE_LEGACY=1 to use old flow
LEGACY_MODE = os.getenv("SQUADCODE_LEGACY", "0") == "1"
LEGACY_USERS = set(os.getenv("SQUADCODE_LEGACY_USERS", "").split(",")) - {""}

# Runtime opt-in set for `enable_v2_for_user`. Now that v2 is the
# default this rarely matters; the helpers below stayed referencing
# V2_USERS and would NameError on call. Defining at module scope so
# both helpers are safe to invoke.
V2_USERS: set[str] = set()


def is_v2_enabled(user: str = None) -> bool:
    """
    Check if v2 is enabled for a user.

    v2 is DEFAULT. Returns False only if:
    - SQUADCODE_LEGACY=1 (global legacy mode)
    - User is in SQUADCODE_LEGACY_USERS list

    Args:
        user: User identifier (phone number). If None, returns global setting.

    Returns:
        True if v2 should be used (default), False for legacy.
    """
    # Global legacy kill switch
    if LEGACY_MODE:
        return False

    # User-specific legacy mode
    if user and user in LEGACY_USERS:
        return False

    # v2 is default
    return True


def enable_v2_for_user(user: str) -> None:
    """Enable v2 for a specific user (runtime only, not persisted)."""
    V2_USERS.add(user)


def disable_v2_for_user(user: str) -> None:
    """Disable v2 for a specific user."""
    V2_USERS.discard(user)


# Export main components
from .agents import (
    AnalysisResult,
    Analyzer,
    ExecutionResult,
    Executor,
)
from .core.approval import (
    ApprovalManager,
    ApprovalPolicy,
    ApprovalType,
    RiskLevel,
    get_approval_manager,
    init_approval_manager,
)
from .core.state_machine import (
    GuardError,
    State,
    StateMachine,
    Task,
    TransitionError,
    get_state_machine,
    init_state_machine,
)
from .orchestration.cross_project import (
    CrossProjectOrchestrator,
    CrossProjectResult,
    ProjectAnalysis,
    ProjectPlanResult,
    run_cross_project_task,
)
from .orchestration.task_orchestrator import (
    OrchestratorResult,
    TaskOrchestrator,
    TaskResult,
)

__all__ = [
    # Feature flags
    "is_v2_enabled",
    "enable_v2_for_user",
    "disable_v2_for_user",

    # State machine
    "State",
    "Task",
    "StateMachine",
    "TransitionError",
    "GuardError",
    "get_state_machine",
    "init_state_machine",

    # Approval
    "ApprovalManager",
    "ApprovalPolicy",
    "ApprovalType",
    "RiskLevel",
    "get_approval_manager",
    "init_approval_manager",

    # Orchestration
    "TaskOrchestrator",
    "TaskResult",
    "OrchestratorResult",

    # Cross-project
    "CrossProjectOrchestrator",
    "CrossProjectResult",
    "ProjectAnalysis",
    "ProjectPlanResult",
    "run_cross_project_task",

    # Agents
    "Analyzer",
    "AnalysisResult",
    "Executor",
    "ExecutionResult",
]
