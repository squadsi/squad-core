"""
specs.py — Task and request archiving system
Each task/fix request -> SPEC-XXX-title.md in the project's specs/ folder

Structure:
specs/
├── index.md          <- Index of all specs
├── SPEC-001-fix-login.md
├── SPEC-002-add-payment.md
└── ...
"""

import re
from datetime import datetime, timezone
from pathlib import Path

from workspace.project_init import get_specs_path

# ── Spec Status ────────────────────────────────────────────────────────
STATUS_OPEN        = "open"
STATUS_IN_PROGRESS = "in-progress"
STATUS_DONE        = "done"
STATUS_CANCELLED   = "cancelled"

STATUS_EMOJI = {
    STATUS_OPEN:        "🔵",
    STATUS_IN_PROGRESS: "🟡",
    STATUS_DONE:        "✅",
    STATUS_CANCELLED:   "❌",
}


# ── Helpers ────────────────────────────────────────────────────────────

def _slugify(text: str) -> str:
    """Converts text to a slug suitable for filename."""
    text = text.lower().strip()
    text = re.sub(r'[^\w\s-]', '', text)
    text = re.sub(r'[\s_]+', '-', text)
    text = re.sub(r'-+', '-', text)
    return text[:50].strip('-')


def _next_spec_id(specs_path: Path) -> str:
    """Finds the highest SPEC number and returns the next one."""
    existing = list(specs_path.glob("SPEC-*.md"))
    if not existing:
        return "001"

    nums = []
    for f in existing:
        m = re.match(r"SPEC-(\d+)-", f.name)
        if m:
            nums.append(int(m.group(1)))

    next_num = max(nums, default=0) + 1
    return str(next_num).zfill(3)


def _get_spec_files(specs_path: Path) -> list[dict]:
    """Gets all specs sorted by number."""
    specs = []
    for f in sorted(specs_path.glob("SPEC-*.md")):
        m = re.match(r"SPEC-(\d+)-(.+)\.md", f.name)
        if not m:
            continue

        # Read first lines to get metadata
        content = f.read_text(encoding="utf-8")
        status = STATUS_OPEN
        repo = ""

        for line in content.split("\n"):
            if line.startswith("**Status:**"):
                status_raw = line.replace("**Status:**", "").strip().split()[0]
                status = status_raw.lower()
            elif line.startswith("**Repo:**"):
                repo = line.replace("**Repo:**", "").strip().strip("`")

        specs.append({
            "id": f"SPEC-{m.group(1)}",
            "slug": m.group(2),
            "file": f.name,
            "status": status,
            "repo": repo,
            "path": f,
        })
    return specs


# ── Core Functions ─────────────────────────────────────────────────────

def create_spec(pid: str, title: str, request_text: str,
                repo: str = "", requester: str = "") -> dict:
    """
    Creates a new SPEC for a task/request.
    Returns: {spec_id, file_path, file_name}
    """
    specs_path = get_specs_path(pid)
    specs_path.mkdir(parents=True, exist_ok=True)

    spec_num = _next_spec_id(specs_path)
    slug = _slugify(title)
    file_name = f"SPEC-{spec_num}-{slug}.md"
    file_path = specs_path / file_name

    now = datetime.now(timezone.utc).isoformat()
    spec_id = f"SPEC-{spec_num}"

    content = f"""# {spec_id} — {title}

**Status:** {STATUS_OPEN}
**Repo:** `{repo}`
**Requester:** {requester}
**Created:** {now}
**Updated:** {now}

---

## Request

{request_text}

---

## Analysis

_To be filled by AI agent._

## Plan

_Steps to implement the fix/feature._

## Changes

_Files modified and what changed._

## Result

_Outcome, PR link, or notes._

---

## History

| Time | Event |
|------|-------|
| {now} | Spec created |
"""

    file_path.write_text(content, encoding="utf-8")

    # Update specs index
    _update_specs_index(pid, spec_id, title, STATUS_OPEN, repo, now)

    return {
        "spec_id": spec_id,
        "file_name": file_name,
        "file_path": str(file_path),
    }


def update_spec_status(pid: str, spec_id: str, status: str,
                        notes: str = "") -> bool:
    """Updates the SPEC status."""
    specs_path = get_specs_path(pid)

    # Find the file
    files = list(specs_path.glob(f"{spec_id}-*.md"))
    if not files:
        return False

    file_path = files[0]
    content = file_path.read_text(encoding="utf-8")
    now = datetime.now(timezone.utc).isoformat()

    # Update Status line
    content = re.sub(
        r'\*\*Status:\*\* \S+',
        f'**Status:** {status}',
        content
    )
    # Update timestamp
    content = re.sub(
        r'\*\*Updated:\*\* .+',
        f'**Updated:** {now}',
        content
    )

    # Add event to History
    history_entry = f"| {now} | Status → `{status}`{': ' + notes if notes else ''} |"
    if "## History" in content:
        lines = content.split("\n")
        for i, line in enumerate(lines):
            if line.startswith("| ") and i > 0 and lines[i-1].startswith("|"):
                # Add after History table
                pass
        content += f"\n{history_entry}"

    # Add notes to Result if present
    if notes and "## Result" in content:
        content = content.replace(
            "_Outcome, PR link, or notes._",
            notes
        )

    file_path.write_text(content, encoding="utf-8")
    _update_specs_index(pid)  # Rebuild index
    return True


def update_spec_section(pid: str, spec_id: str, section: str, content_to_add: str) -> bool:
    """Adds content to a specific section in the SPEC (Analysis / Plan / Changes / Result)."""
    specs_path = get_specs_path(pid)
    files = list(specs_path.glob(f"{spec_id}-*.md"))
    if not files:
        return False

    file_path = files[0]
    content = file_path.read_text(encoding="utf-8")

    placeholder_map = {
        "Analysis": "_To be filled by AI agent._",
        "Plan": "_Steps to implement the fix/feature._",
        "Changes": "_Files modified and what changed._",
        "Result": "_Outcome, PR link, or notes._",
    }

    placeholder = placeholder_map.get(section)
    if placeholder and placeholder in content:
        content = content.replace(placeholder, content_to_add)
    elif f"## {section}" in content:
        # Add after the heading
        content = content.replace(f"## {section}\n", f"## {section}\n\n{content_to_add}\n")

    file_path.write_text(content, encoding="utf-8")
    return True


def list_specs(pid: str, status_filter: str = None) -> list[dict]:
    """Gets all specs for a specific project."""
    specs_path = get_specs_path(pid)
    if not specs_path.exists():
        return []

    specs = _get_spec_files(specs_path)
    if status_filter:
        specs = [s for s in specs if s["status"] == status_filter]

    return specs


def get_spec(pid: str, spec_id: str) -> str | None:
    """Gets the content of a specific SPEC."""
    specs_path = get_specs_path(pid)
    files = list(specs_path.glob(f"{spec_id}-*.md"))
    if not files:
        return None
    return files[0].read_text(encoding="utf-8")


def format_specs_summary(pid: str) -> str:
    """Returns a text summary of specs (for WhatsApp)."""
    specs = list_specs(pid)
    if not specs:
        return "📋 No tasks recorded yet."

    lines = ["📋 *Tasks and Specs:*\n"]
    for s in specs[-10:]:  # Last 10
        emoji = STATUS_EMOJI.get(s["status"], "◯")
        lines.append(f"{emoji} *{s['id']}* — {s['slug'].replace('-', ' ')}")
        if s["repo"]:
            lines.append(f"   📁 {s['repo']}")

    open_count = sum(1 for s in specs if s["status"] == STATUS_OPEN)
    if open_count:
        lines.append(f"\n🔵 Open: {open_count} | Total: {len(specs)}")

    return "\n".join(lines)


# ── Index ──────────────────────────────────────────────────────────────

def _update_specs_index(pid: str, spec_id: str = None, title: str = None,
                         status: str = None, repo: str = None, date: str = None):
    """Updates the specs index.md file."""
    specs_path = get_specs_path(pid)
    index_path = specs_path / "index.md"

    specs = _get_spec_files(specs_path)

    lines = ["# Specs Index\n"]
    lines.append("| ID | Title | Status | Repo | Date |")
    lines.append("|----|-------|--------|------|------|")

    for s in specs:
        emoji = STATUS_EMOJI.get(s["status"], "◯")
        title_text = s["slug"].replace("-", " ").title()
        repo_text = f"`{s['repo']}`" if s["repo"] else "—"
        # Read date from file
        content = s["path"].read_text(encoding="utf-8")
        date_match = re.search(r'\*\*Created:\*\* (.+)', content)
        date_str = date_match.group(1)[:10] if date_match else "—"

        lines.append(f"| {s['id']} | {title_text} | {emoji} {s['status']} | {repo_text} | {date_str} |")

    index_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
