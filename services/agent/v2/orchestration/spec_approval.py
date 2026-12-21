"""
v2/orchestration/spec_approval.py — Spec approval parser and UX formatting.

Handles the approval interaction pattern:
  - "✅" or "approve" → approve all included projects
  - "✅ 1,2" or "approve 1,2" → approve specific projects by number
  - "📝" or free text → revision request
  - "❌" or "cancel" → cancel

Used at both analysis-approval and plan-approval stages.
"""

import re
from dataclasses import dataclass, field


@dataclass
class ApprovalResult:
    """Parsed result of a user's approval reply."""
    action: str                     # "approve_all" | "approve_some" | "revise" | "cancel"
    approved_indices: list[int] = field(default_factory=list)   # 1-indexed project numbers
    revision_text: str = ""         # user's feedback if revising


def parse_approval(text: str, total_projects: int) -> ApprovalResult:
    """
    Parse user's reply to a spec approval prompt.

    Accepts:
      ✅           → approve all
      ✅ 1         → approve project #1 only
      ✅ 1,2       → approve projects #1 and #2
      ✅ 1, 3      → approve projects #1 and #3
      approve      → approve all
      approve 1,2  → approve specific
      📝           → revise (user will send feedback next)
      📝 <text>    → revise with inline feedback
      ❌ / cancel  → cancel
      (any text)   → treated as revision feedback
    """
    stripped = text.strip()
    lower = stripped.lower()

    # Cancel
    if stripped in ("\u274c", "cancel", "stop", "\u0625\u0644\u063a\u0627\u0621"):
        return ApprovalResult(action="cancel")

    # Approve patterns
    _approve_match = re.match(
        r'^(?:\u2705|approve)\s*([\d,\s]*)',
        stripped, re.IGNORECASE,
    )
    if _approve_match:
        nums_str = _approve_match.group(1).strip()
        if not nums_str:
            # ✅ with no numbers → approve all
            return ApprovalResult(
                action="approve_all",
                approved_indices=list(range(1, total_projects + 1)),
            )
        # Parse comma-separated numbers
        indices = []
        for part in re.split(r'[,\s]+', nums_str):
            part = part.strip()
            if part.isdigit():
                n = int(part)
                if 1 <= n <= total_projects:
                    indices.append(n)
        if indices:
            return ApprovalResult(action="approve_some", approved_indices=indices)
        # Numbers out of range — treat as approve all
        return ApprovalResult(
            action="approve_all",
            approved_indices=list(range(1, total_projects + 1)),
        )

    # Numeric-only reply (e.g., "1" or "1,2") — shorthand for approve those
    if re.match(r'^[\d,\s]+$', stripped):
        indices = []
        for part in re.split(r'[,\s]+', stripped):
            if part.isdigit():
                n = int(part)
                if 1 <= n <= total_projects:
                    indices.append(n)
        if indices:
            return ApprovalResult(action="approve_some", approved_indices=indices)

    # Revision request
    if stripped.startswith("\U0001f4dd"):
        feedback = stripped[1:].strip()  # remove 📝 emoji
        return ApprovalResult(action="revise", revision_text=feedback)

    if lower.startswith("revise"):
        feedback = stripped[6:].strip()
        return ApprovalResult(action="revise", revision_text=feedback)

    # Any other text → revision with the text as feedback
    return ApprovalResult(action="revise", revision_text=stripped)


# ── Formatting ───────────────────────────────────────────────────────────

_ROLE_ICONS = {
    "primary": "\U0001f7e2",        # 🟢
    "secondary": "\U0001f7e1",      # 🟡
    "not_affected": "\u26aa",       # ⚪
}


def format_spec_summary(spec: dict, stage: str = "analysis") -> str:
    """
    Format the spec as a customer-facing WhatsApp message.
    The customer never sees "spec", "primary/secondary", or internal labels.
    They see: analysis text + simple approval buttons.
    """
    projects = spec.get("projects") or []
    included = [p for p in projects if p.get("included")]

    if not included:
        return "No changes needed."

    lines = []

    # Single project — just show the analysis/plan directly
    if len(included) == 1:
        p = included[0]
        if stage == "analysis" and p.get("analysis"):
            lines.append(p["analysis"])
        elif stage == "plan" and p.get("plan"):
            lines.append(p["plan"])
        else:
            lines.append("Analysis complete.")
    else:
        # Multiple projects — show each with name as header
        for p in included:
            name = p.get("project_name", p.get("project_id", ""))
            lines.append(f"*{name}*\n")
            if stage == "analysis" and p.get("analysis"):
                lines.append(p["analysis"])
            elif stage == "plan" and p.get("plan"):
                lines.append(p["plan"])
            lines.append("")

    # Inline approval line (v2/slack_formatter turns "✅ X | ❌ Y" into buttons).
    # Legacy English-only summary (no lang; unused by the live flows, whose
    # approval cards follow the user's language — v2/approver_delivery).
    lines.append("")
    lines.append("\u2705 Approve  |  \u274c Cancel")

    return "\n".join(lines)


def _truncate_for_wa(text: str, max_len: int = 300) -> str:
    """Truncate text for WhatsApp display, keeping first meaningful lines."""
    # Strip markdown headers for summary
    clean = re.sub(r'^#+\s+', '', text, flags=re.MULTILINE)
    clean = clean.strip()
    if len(clean) <= max_len:
        return clean
    # Cut at last newline before limit
    cut = clean[:max_len]
    last_nl = cut.rfind("\n")
    if last_nl > max_len // 2:
        cut = cut[:last_nl]
    return cut + "..."
