"""pr_lifecycle/commits.py — structured commit messages.

Every agent commit ends with a trailer block (RFC 5322-style key: value
lines, parsed by tools like `git interpret-trailers`):

    <subject>

    <body or empty>

    Spec: <spec_id_short>
    Todo: <todo_id_short> (<n> of <total>)
    Revision: <round>
    Approved-by: Squad requester
    Approved-via: <explicit|timer|admin>
    Preview: <preview_url or - >
    Cost-cents: <int>

Why these specifically:
  - Spec / Todo: links commit → orchestration entity for blame
  - Revision: distinguishes 1st-attempt commits from re-runs
  - Approved-by/via: audit trail for who said yes (and how)
  - Preview: the URL the user actually saw before approving
  - Cost-cents: internal-only ledger row link (admin uses; never user)

Subject line format:
    <type>(squad): <short title>

type = the conventional type by intent (branding.commit_type): feat for new functionality, fix for bugs,
docs / test / ci / refactor when that is the change's object. The scope is neutral (squad).
"""
from __future__ import annotations

from typing import Optional

from pr_lifecycle import pii_guard as _pii


def _short(s: Optional[str], n: int = 8) -> str:
    if not s:
        return "-"
    return str(s).replace("-", "")[:n]


def format_trailers(
    *,
    spec_id: Optional[str] = None,
    todo_id: Optional[str] = None,
    todo_index: Optional[int] = None,
    todo_total: Optional[int] = None,
    revision: int = 1,
    approved_by: Optional[str] = None,
    approved_via: Optional[str] = None,
    preview_url: Optional[str] = None,
    cost_cents: Optional[int] = None,
) -> str:
    """Render the trailer block (no leading blank line).

    All values pass through string sanitation: no newlines (would break
    the trailer parser), trim whitespace.
    """

    def _clean(v) -> str:
        if v is None:
            return "-"
        s = str(v).replace("\n", " ").replace("\r", " ").strip()
        return s or "-"

    todo_label = _short(todo_id)
    if todo_index is not None and todo_total:
        todo_label = f"{todo_label} ({todo_index} of {todo_total})"

    lines = [
        f"Spec: {_short(spec_id)}",
        f"Todo: {todo_label}",
        f"Revision: {int(revision)}",
        f"Approved-by: {_clean(_pii.approver(approved_by))}",   # never a phone/email (pii_guard)
        f"Approved-via: {_clean(approved_via)}",
        f"Preview: {_clean(preview_url)}",
        f"Cost-cents: {int(cost_cents) if cost_cents is not None else 0}",
    ]
    return "\n".join(lines)


def build_commit_message(
    *,
    title: str,
    body: str = "",
    commit_type: str = "feat",
    spec_id: Optional[str] = None,
    todo_id: Optional[str] = None,
    todo_index: Optional[int] = None,
    todo_total: Optional[int] = None,
    revision: int = 1,
    approved_by: Optional[str] = None,
    approved_via: Optional[str] = None,
    preview_url: Optional[str] = None,
    cost_cents: Optional[int] = None,
) -> str:
    """Render a full commit message: subject + body + trailers.

    Subject is always single-line, ≤ 72 chars (git convention). Body is
    optional; if given, separated from subject by blank line. Trailers
    are at the very end, also separated by blank line.
    """
    import branding  # noqa: PLC0415
    _ct = (commit_type or "").lower().strip()
    type_clean = branding.commit_type(title, "" if _ct in ("", "feat") else _ct)
    title = branding._PREFIX_RX.sub("", title or "", count=1)   # "docs: x" → type docs, subject "x"

    title_clean = _pii.scrub((title or "").replace("\n", " "), [approved_by]).strip()
    if not title_clean:
        title_clean = "update"
    # ── 2026-05-19 (expert-plan Phase 1 — atomic per-todo commits) ──
    # Embed a stable `todo-NNN` identifier in the subject line when the
    # caller provides todo_index. Per the expert architecture
    # (project_build_strategy_expert.md): "Each todo produces exactly
    # one commit (todo-001, todo-002, ...). git is the safety net."
    # Format: `<type>(squad): [todo-NNN] <title>`. This lets
    # future failure-isolation (Phase 7) match commits to todos by
    # message AND by SHA without depending on per-todo branches.
    # Pad to 3 digits so commits sort lexicographically.
    todo_prefix = ""
    if todo_index is not None:
        try:
            _ti = int(todo_index)
            if _ti >= 1:
                todo_prefix = f"[todo-{_ti:03d}] "
        except (TypeError, ValueError):
            pass
    base_subject_prefix = f"{type_clean}({branding.COMMIT_SCOPE}): {todo_prefix}"
    subject = f"{base_subject_prefix}{title_clean}"
    if len(subject) > 72:
        # Truncate the title portion only; keep the type + scope + todo
        # tag intact so the todo-NNN identifier always survives.
        cut = max(1, 72 - len(base_subject_prefix))
        subject = f"{base_subject_prefix}{title_clean[:cut].rstrip()}"

    trailers = format_trailers(
        spec_id=spec_id, todo_id=todo_id,
        todo_index=todo_index, todo_total=todo_total,
        revision=revision,
        approved_by=approved_by, approved_via=approved_via,
        preview_url=preview_url, cost_cents=cost_cents,
    )

    parts = [subject]
    body_clean = _pii.scrub(body or "", [approved_by]).strip()
    if body_clean:
        parts.append("")  # blank line separator
        parts.append(body_clean)
    parts.append("")  # blank line before trailers
    parts.append(trailers)
    return "\n".join(parts)
