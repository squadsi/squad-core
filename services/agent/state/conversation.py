"""
Centralized conversation state management.
Replaces scattered sess.get_meta/set_meta calls.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class ConversationMode(str, Enum):
    IDLE = "idle"
    COLLABORATE_ANALYSIS = "collaborate_analysis"
    COLLABORATE_EXECUTE = "collaborate_execute"
    CROSS_PROJECT_PLAN = "cross_project_plan"
    CROSS_PROJECT_EXECUTE = "cross_project_execute"
    AWAITING_APPROVAL = "awaiting_approval"
    PREFLIGHT = "preflight"


@dataclass
class PendingTask:
    """A task waiting for user action."""
    task_id: str
    task_text: str
    project_id: str
    project_name: str = ""
    analysis: str = ""
    blocked: bool = False


@dataclass
class CrossProjectState:
    """State for cross-project operations."""
    task: str = ""
    workspace_id: str = ""
    workspace_name: str = ""
    items: list[dict] = field(default_factory=list)
    current_phase: str = "plan"  # plan, analyze, execute


@dataclass
class ConversationState:
    """
    Complete state for a user conversation.
    Single source of truth - no more scattered session calls.
    """
    phone: str
    mode: ConversationMode = ConversationMode.IDLE
    lang: str = "en"
    channel: str = "web"
    chat_id: str = ""

    # Current context
    workspace_id: Optional[str] = None
    project_id: Optional[str] = None
    project_name: Optional[str] = None

    # Workflow tracking
    wf_task_id: Optional[str] = None

    # Pending operations
    pending_task: Optional[PendingTask] = None
    cross_project: Optional[CrossProjectState] = None

    # Collaborate mode
    collab_analysis: Optional[str] = None
    collab_text: Optional[str] = None

    # Preflight
    preflight_id: Optional[str] = None
    preflight_text: Optional[str] = None

    def clear_pending(self):
        """Clear all pending state."""
        self.mode = ConversationMode.IDLE
        self.pending_task = None
        self.cross_project = None
        self.collab_analysis = None
        self.collab_text = None
        self.preflight_id = None
        self.preflight_text = None

    def to_dict(self) -> dict:
        """Serialize for storage."""
        return {
            "phone": self.phone,
            "mode": self.mode.value,
            "lang": self.lang,
            "channel": self.channel,
            "chat_id": self.chat_id,
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "project_name": self.project_name,
            "wf_task_id": self.wf_task_id,
            "collab_analysis": self.collab_analysis,
            "collab_text": self.collab_text,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ConversationState":
        """Deserialize from storage."""
        state = cls(phone=data.get("phone", ""))
        state.mode = ConversationMode(data.get("mode", "idle"))
        state.lang = data.get("lang", "en")
        state.channel = data.get("channel", "web")
        state.chat_id = data.get("chat_id", "")
        state.workspace_id = data.get("workspace_id")
        state.project_id = data.get("project_id")
        state.project_name = data.get("project_name")
        state.wf_task_id = data.get("wf_task_id")
        state.collab_analysis = data.get("collab_analysis")
        state.collab_text = data.get("collab_text")
        return state


# In-memory state store (adapter pattern for existing session module)
_states: dict[str, ConversationState] = {}


def get_state(phone: str) -> ConversationState:
    """Get or create conversation state."""
    if phone not in _states:
        _states[phone] = ConversationState(phone=phone)
    return _states[phone]


def save_state(state: ConversationState):
    """Save state (for persistence adapter)."""
    _states[state.phone] = state


def clear_state(phone: str):
    """Clear state for a phone."""
    if phone in _states:
        _states[phone].clear_pending()
