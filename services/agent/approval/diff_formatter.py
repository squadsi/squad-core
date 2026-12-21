"""
diff_formatter.py — Generates concise, readable diff for WhatsApp messages

Output: Plain text (no markdown) suitable for WhatsApp
"""
import json


def _short_path(path: str) -> str:
    """Shortens a long path — shows only the last two parts"""
    parts = path.replace("\\", "/").split("/")
    if len(parts) <= 2:
        return path
    return ".../  " + "/".join(parts[-2:])


def _extract_changed_lines(old: str, new: str, max_lines: int = 5) -> list[str]:
    """
    Extracts only the changed lines in a simple and fast way.
    Returns list of strings in format (removed/added) line
    """
    old_lines = old.strip().split("\n")
    new_lines = new.strip().split("\n")

    # If everything changed (new creation or deletion) — show first max_lines
    if not old_lines or not new_lines:
        return [f"➕ {l.strip()}" for l in new_lines[:max_lines]]

    # Extract the different lines
    old_set = set(l.strip() for l in old_lines)
    new_set = set(l.strip() for l in new_lines)

    removed = [l.strip() for l in old_lines if l.strip() and l.strip() not in new_set]
    added   = [l.strip() for l in new_lines if l.strip() and l.strip() not in old_set]

    lines = []

    # If the change is small — show everything
    for l in removed[:max_lines]:
        if l:
            lines.append(f"➖ {l[:80]}")
    for l in added[:max_lines]:
        if l:
            lines.append(f"➕ {l[:80]}")

    # If no clear difference in lines, show first/last line
    if not lines:
        for l in old_lines[:2]:
            if l.strip():
                lines.append(f"➖ {l.strip()[:80]}")
        for l in new_lines[:2]:
            if l.strip():
                lines.append(f"➕ {l.strip()[:80]}")

    return lines[:max_lines * 2]  # Don't exceed max_lines*2 lines


def format_changes_for_wa(changes_raw, max_files: int = 4, max_lines_per_file: int = 4) -> str:
    """
    Converts changes_json to readable text on WhatsApp.

    changes_raw: str (JSON) or dict
    Returns: string ready to send
    """
    if not changes_raw:
        return ""

    # parse
    if isinstance(changes_raw, str):
        try:
            changes = json.loads(changes_raw)
        except Exception:
            return ""
    else:
        changes = changes_raw

    # handle both formats: direct list or wrapped in {files: [...]}
    if isinstance(changes, list):
        files = changes
    elif isinstance(changes, dict):
        files = changes.get("files", [])
    else:
        return ""

    if not files:
        return ""

    lines = [f"📝 *Changes ({len(files)} file{'s' if len(files) > 1 else ''}):*"]
    lines.append("─" * 28)

    shown = 0
    for f in files[:max_files]:
        path = f.get("path", "")
        op   = f.get("operation", "edit")

        if not path:
            continue

        short = _short_path(path)

        if op == "delete":
            lines.append(f"🗑️ {short}")
        elif op == "create":
            content = f.get("content", "")
            c_lines = content.strip().split("\n")
            lines.append(f"➕ {short}  ({len(c_lines)} new lines)")
        else:
            # edit
            old_c = f.get("old_content", "")
            new_c = f.get("content") or f.get("new_content", "")
            lines.append(f"✏️ {short}")

            diff_lines = _extract_changed_lines(old_c, new_c, max_lines_per_file)
            if diff_lines:
                lines.extend(["  " + dl for dl in diff_lines])
            else:
                lines.append("  (copied changes)")

        shown += 1
        if shown < min(len(files), max_files):
            lines.append("")  # Space between files

    if len(files) > max_files:
        lines.append(f"\n... and {len(files) - max_files} more file(s)")

    lines.append("─" * 28)
    return "\n".join(lines)


def format_approval_message(request: dict) -> str:
    """
    Builds the complete approval message with the diff.
    """
    rid   = request.get("id", "")
    proj  = request.get("project_id", "")
    desc  = request.get("description", "")
    req   = request.get("requester", "")

    payload     = request.get("payload", {})
    changes_raw = payload.get("changes_json") or payload.get("changes", "")

    # Build the diff
    diff_text = format_changes_for_wa(changes_raw)

    parts = [
        "🔔 *New approval request*",
        f"ID: `{rid}`",
        f"Project: {proj}",
        f"Requester: {req}",
        "",
        "📋 *Description:*",
        desc[:200] + ("..." if len(desc) > 200 else ""),
    ]

    if diff_text:
        parts += ["", diff_text]

    parts += [
        "",
        "To approve and execute the changes:",
        f"✅ {rid}",
        "",
        "To reject:",
        f"❌ {rid}",
    ]

    return "\n".join(parts)
