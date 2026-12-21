"""
# ⚠️ DEPRECATED:LEGACY — Replaced by v2 session orchestrator cross-project pipeline. Should be deleted.

cross_project.py — Multi-project task orchestration

Flow:
  1. Detect task spans multiple projects (route_multi_project)
  2. Planner LLM breaks it into project-specific checklist
  3. User confirms the plan (✅) or edits (✏️)
  4. Execute items sequentially — each item runs normal agent flow
  5. Send progress update after each item
  6. Final summary with all PRs
"""
import json


def _route_llm_call(prompt: str) -> str:
    """One-shot routing LLM call.

    Routes through `stage_model_config` (task_type='routing') via the
    unified resolver in `claude_runner._get_litellm_model`. The
    legacy V1 `_make_llm` builder + `MODEL_PLAN`/`PRIMARY_MODEL` env
    reads were removed 2026-05-05 along with the rest of the legacy
    plan logic — every model decision in the repo now lives in the DB.
    """
    from v2.api_client import call_llm
    return call_llm(
        task_type="routing",
        system="",
        user_message=prompt,
        max_tokens=2048,
    )


async def route_multi_project(text: str, projects: dict, workspace_claude: str = "") -> list[str]:
    """
    Returns list of project IDs that the task touches, in correct order.
    Uses smart routing for proper frontend-first/backend-first ordering.
    """
    if not projects or len(projects) < 2:
        return list(projects.keys())[:1]

    # Try smart routing first
    try:
        from workflow.smart_router import smart_route_message
        result = await smart_route_message(
            phone="system",
            message=text,
            projects=projects,
            workspace_context=workspace_claude,
        )
        if result.project_order:
            print(f"[cross_project] smart routing: {result.project_order} (flow: {result.task_flow.value})")
            return result.project_order
    except Exception as e:
        print(f"[cross_project] smart routing failed, using LLM fallback: {e}")

    # Fallback to direct LLM routing
    proj_names = "\n".join(f"- {pid}: {v.get('name', pid)} (repos: {list(v.get('repos', {}).keys())})"
                           for pid, v in projects.items())

    prompt = f"""Route this task to projects.

Projects:
{proj_names}

Task: {text}

RULES:
- URL/routing/links → frontend FIRST
- API/database/models → backend FIRST
- Return projects in execution order

Return ONLY JSON array: ["project1", "project2"]"""

    try:
        import asyncio as _asyncio
        content = (await _asyncio.to_thread(_route_llm_call, prompt)).strip()
        import re
        match = re.search(r'\[.*?\]', content, re.DOTALL)
        if match:
            ids = json.loads(match.group())
            valid = [i for i in ids if i in projects]
            return valid if valid else list(projects.keys())[:1]
    except Exception as e:
        print(f"[cross_project] route error: {e}")

    return list(projects.keys())[:1]


async def plan_cross_project(
    task: str,
    project_ids: list[str],
    projects: dict,
    workspace_claude: str = "",
) -> list[dict]:
    """
    Returns checklist of sub-tasks.
    Each item: {id, project_id, project_name, description, type: "fix"|"feature"}
    """
    proj_context = []
    for pid in project_ids:
        p = projects.get(pid, {})
        proj_context.append(
            f"- {pid} ({p.get('name', pid)}): repos {list(p.get('repos', {}).keys())}"
        )
    proj_str = "\n".join(proj_context)
    project_ids_str = ", ".join(project_ids)

    extra = f"\n\nWorkspace context:\n{workspace_claude[:800]}" if workspace_claude else ""

    prompt = f"""You are a senior software architect planning a cross-project task.

Projects involved:
{proj_str}
{extra}

Task: {task}

Break this into sub-tasks. CRITICAL ORDERING RULES:

URL/ROUTING CHANGES (links, paths, navigation, URL structure):
  → Frontend FIRST (URLs start in browser/frontend)
  → Backend SECOND (API adapts to match)

API/DATA CHANGES (new endpoint, database, models):
  → Backend FIRST (create the API/data)
  → Frontend SECOND (consume the API)

Rules:
- Each sub-task = ONE project
- **ONLY include projects that ACTUALLY need changes** — not all projects need work for every task
- URL/routing cosmetic changes (removing ?id= from URL) = FRONTEND ONLY, backend unchanged
- If a project needs NO changes, DO NOT include it in the array
- Be specific: file names, paths, components
- ONE item per project max
- Do NOT add requirements user didn't ask for (no "backward compatibility" unless requested)
- Do NOT invent backend work for frontend tasks (or vice versa)

Return ONLY JSON array:
[
  {{"id": 1, "project_id": "frontend", "description": "Update routing..."}},
  {{"id": 2, "project_id": "backend", "description": "Update endpoint..."}}
]"""

    import asyncio as _asyncio
    for _attempt in range(2):
        try:
            content = (await _asyncio.to_thread(_route_llm_call, prompt)).strip()
            import re
            match = re.search(r'\[.*?\]', content, re.DOTALL)
            if match:
                items = json.loads(match.group())
                for item in items:
                    pid = item.get("project_id", "")
                    item["project_name"] = projects.get(pid, {}).get("name", pid)
                    item["status"] = "pending"
                # Ensure every requested project has at least 1 item
                covered = {item.get("project_id") for item in items}
                missing = [pid for pid in project_ids if pid not in covered]
                for mid in missing:
                    pname = projects.get(mid, {}).get("name", mid)
                    items.append({
                        "id": len(items) + 1,
                        "project_id": mid,
                        "project_name": pname,
                        "description": task[:300],
                        "status": "pending",
                    })
                    print(f"[cross_project] added missing item for {mid}")
                return items
        except Exception as e:
            print(f"[cross_project] plan error (attempt {_attempt+1}): {e}")
            if _attempt == 0:
                await _asyncio.sleep(2)

    # Fallback: build simple items without LLM
    print("[cross_project] using fallback plan")
    fallback = []
    for i, pid in enumerate(project_ids, 1):
        pname = projects.get(pid, {}).get("name", pid)
        fallback.append({
            "id": i,
            "project_id": pid,
            "project_name": pname,
            "description": task[:300],
            "status": "pending",
        })
    return fallback


def format_checklist_msg(items: list[dict], task: str, workspace_name: str = "") -> str:
    """Generates plan message for user."""
    icons = {"pending": "☐", "running": "⏳", "done": "✅", "failed": "❌"}
    lines = ["📋 *Cross-project task*"]
    if workspace_name:
        lines.append(f"🗂 Workspace: {workspace_name}")
    lines.append("")

    proj_seen = []
    for item in items:
        proj = item.get("project_name", item.get("project_id", ""))
        icon = icons.get(item.get("status", "pending"), "☐")
        num  = item.get("id", "")
        desc = item.get("description", "")
        pr   = item.get("pr_url", "")

        if proj not in proj_seen:
            proj_seen.append(proj)
            lines.append(f"*[{proj}]*")

        line = f"  {icon} {num}. {desc}"
        if pr:
            line += f"\n     🔗 {pr}"
        lines.append(line)

    lines.append("")
    lines.append("Execute? ✅ or edit the plan ✏️ [number. change]")
    return "\n".join(lines)


def format_progress_msg(items: list[dict], current_id: int) -> str:
    """Progress message during execution."""
    icons = {"pending": "☐", "running": "⏳", "done": "✅", "failed": "❌"}
    lines = ["⚙️ *Executing...*", ""]
    for item in items:
        icon = icons.get(item.get("status", "pending"), "☐")
        num  = item.get("id", "")
        desc = item.get("description", "")[:50]
        proj = item.get("project_name", item.get("project_id", ""))
        pr   = item.get("pr_url", "")
        line = f"{icon} {num}. [{proj}] {desc}"
        if pr:
            line += " 🔗"
        if item.get("id") == current_id:
            line += " <- running"
        lines.append(line)
    return "\n".join(lines)


def format_summary_msg(items: list[dict], task: str) -> str:
    """Final message after all tasks complete."""
    done  = [i for i in items if i.get("status") == "done"]
    failed = [i for i in items if i.get("status") == "failed"]

    lines = ["🎉 *Cross-project task done!*", ""]
    lines.append(f"✅ {len(done)}/{len(items)} tasks completed")
    lines.append("")

    for item in items:
        icon = "✅" if item.get("status") == "done" else "❌"
        desc = item.get("description", "")[:50]
        proj = item.get("project_name", item.get("project_id", ""))
        pr   = item.get("pr_url", "")
        line = f"{icon} [{proj}] {desc}"
        if pr:
            line += f"\n   🔗 {pr}"
        lines.append(line)

    if failed:
        lines.append(f"\n⚠️ {len(failed)} task(s) failed — review manually")

    return "\n".join(lines)
