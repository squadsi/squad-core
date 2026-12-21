# ⚠️ DEPRECATED:LEGACY — Replace with v2 unified engine. Used by: proactive/monitor.py, proactive/jira_poller.py, approval/ci_watcher.py

import os
from functools import lru_cache

from langgraph.prebuilt import create_react_agent

from identity.github_token import get_github_token

from .context_loader import load_project_context
from .tools.github import make_github_tools
from .tools.local_tools import build_local_tools

# ── Pydantic v2 / LangGraph compatibility patch ──────────────────────────────
# Pydantic v2 strips __call__ from BaseModel subclasses, breaking LangGraph's
# tool node which expects tools to be directly callable.
# This patch must run at import time before any tool is instantiated.
try:
    from langchain_core.tools.base import BaseTool as _BaseTool
    if not callable(getattr(_BaseTool, '__call__', None)):
        _BaseTool.__call__ = lambda self, *a, **kw: self.invoke(*a, **kw)
    # Verify with a test instance
    def _verify_basetool_callable():
        class _T(_BaseTool):
            name = "t"
            description = "t"
            def _run(self, *a, **kw): pass
        t = _T()
        if not callable(t):
            _BaseTool.__call__ = lambda self, *a, **kw: self.invoke(*a, **kw)
    _verify_basetool_callable()
    del _verify_basetool_callable
except Exception:
    pass
# ─────────────────────────────────────────────────────────────────────────────


def _get_available_llms(preferred_model: str = "") -> list:  # noqa: ARG001
    """
    Returns an ordered list of LLM descriptors for fallback.

    ── 2026-05-18 fix ──
    Pre-fix this read `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` /
    `GOOGLE_API_KEY` / `MOONSHOT_API_KEY` directly and constructed
    LLMs against api.anthropic.com / api.openai.com / etc — VIOLATING
    the Bedrock-only rule (`feedback_bedrock_only`). Every call from
    `proactive/monitor.py`, `jira_poller.py`, `ci_watcher.py`,
    `agent/collaborate.py`, `agent/consensus.py` skipped the cost
    meter and the per-stage model resolver.

    Now: ALL routing flows through `v2.api_client.build_langchain_llm`,
    which resolves the model from `stage_model_config` priority order
    and walks the fleet's 4-model fallback chain on Bedrock 503/throttle.
    The "available LLMs" list is a single Bedrock entry — fallback is
    handled INSIDE that LLM, not by trying alternative SDKs.

    `preferred_model` is accepted for backwards compatibility but
    ignored — model selection lives in the DB now.
    """
    return [("bedrock", "", "stage_model_config_default")]


@lru_cache(maxsize=8)
def _make_llm(api_key: str = "", model: str = "", provider: str = "bedrock"):  # noqa: ARG001
    """Build a Bedrock-routed LangChain LLM.

    ── 2026-05-18 ──
    Pre-fix instantiated `ChatAnthropic` / `ChatOpenAI` /
    `ChatGoogleGenerativeAI` / Moonshot via OpenAI-compatible API,
    skipping Bedrock + the central cost meter + stage_model_config.
    The `MODEL_PLAN=kimi` short-circuit also re-read an env var the
    resolver-unification claimed to have deleted.

    All three problems collapse to one solution: defer to
    `v2.api_client.build_langchain_llm`, which:
      - Resolves the model from `stage_model_config` priority order.
      - Returns a `ChatLiteLLM` that walks the Bedrock fallback chain
        on transient errors (503 / Throttling / Overloaded).
      - Goes through the LiteLLM hook so cost rows are recorded and
        the per-spec cap is enforced (Fix #4).

    Args:
      api_key:  ignored (kept for API compatibility with old callers)
      model:    ignored (kept for API compatibility — model lives in DB)
      provider: ignored (everything is bedrock now)

    Returns a ChatLiteLLM-compatible LLM. Cache size 8 because all
    callers map to the same task_type for now; if a future caller
    needs a different stage they can call `build_langchain_llm`
    directly.
    """
    from v2.api_client import build_langchain_llm  # noqa: PLC0415
    # Map to the "execution" stage by default — this is the V1 agent
    # surface and runs general-purpose agent loops. Specific call sites
    # (monitor, jira_poller, ci_watcher) can override by calling
    # build_langchain_llm directly with a tighter task_type if they
    # need a cheaper tier.
    return build_langchain_llm("execution")


def route_to_project(message: str, projects: dict) -> str:
    """
    Determines the best project for the message based on content.
    projects: {project_id: project_dict}
    Returns the most suitable project_id.
    """
    if len(projects) <= 1:
        return next(iter(projects))

    # Build project descriptions with hints about each project's nature
    def _proj_hint(pid: str, p: dict) -> str:
        repo_keys = list(p.get("repos", {}).keys())
        repos = repo_keys  # repo names/paths (values are config dicts, not strings)
        desc  = p.get("description", "")
        name  = p.get("name", pid).lower()
        # Infer project type from name or repo
        repo_str = " ".join(repos + repo_keys).lower()
        combined = repo_str + " " + name + " " + pid.lower()
        if not desc:
            if any(w in combined for w in ["frontend", "web", "ui", "angular", "react", "vue", "next", "website"]):
                desc = "frontend/website (UI, HTML, CSS, Angular, components, i18n, translations, labels, columns, sidebar, design, layout, user interface)"
            elif any(w in combined for w in ["api", "backend", "server", "service"]):
                desc = "backend API (C#, ASP.NET, database models, endpoints, business logic, server-side)"
            elif any(w in combined for w in ["mobile", "flutter", "swift", "kotlin"]):
                desc = "mobile app"
            # Fallback: use project name/id hints
            elif "front" in combined or name in ("frontend",):
                desc = "frontend/website (UI, HTML, CSS, i18n, translations, labels, columns)"
            elif "back" in combined or name in ("backend",):
                desc = "backend API (database, models, endpoints)"
            else:
                desc = f"general project — repos: {', '.join(repos)}"
        return f"- {pid}: {p.get('name', pid)} — {desc}"

    proj_lines = "\n".join(_proj_hint(pid, p) for pid, p in projects.items())
    prompt = (
        f"Projects:\n{proj_lines}\n\n"
        f"Request: \"{message}\"\n\n"
        f"Rules:\n"
        f"- URL, routing, links, navigation, path → frontend (URLs live in browser)\n"
        f"- UI, styling, layout, button, page, design, labels, i18n → frontend\n"
        f"- API endpoint, database, model, server logic → backend\n"
        f"- Mobile app → mobile\n\n"
        f"Reply with ONLY the project ID."
    )

    try:
        # Use the primary model for routing (not the fallback)
        primary = os.getenv("PRIMARY_MODEL", "anthropic").lower()
        if primary == "google" and os.getenv("GOOGLE_API_KEY"):
            llm = _make_llm(os.getenv("GOOGLE_API_KEY"), "gemini-2.5-flash", "google")
        elif primary == "openai" and os.getenv("OPENAI_API_KEY"):
            llm = _make_llm(os.getenv("OPENAI_API_KEY"), "gpt-4o", "openai")
        else:
            api_key = os.getenv("ANTHROPIC_API_KEY", "")
            llm = _make_llm(api_key, "claude-sonnet-4-5-20250929", "anthropic")

        result = llm.invoke(prompt)
        pid = result.content.strip().strip('"').strip("'")
        if pid in projects:
            return pid
    except Exception as e:
        print(f"[route] routing failed: {e}")
        return None  # None = keep current project, don't fallback to wrong one

    return None  # couldn't determine — caller should keep current


def build_agent(project: dict, role: str = "feature_enabler", project_id: str = "", lang: str = "en",
                active_spec_id: str = None, execution_mode: bool = False,
                workspace_projects: dict = None, workspace_id: str = None,
                system_prompt_override: str = None,
                readonly: bool = False,
                no_pr: bool = False,
                force_provider: str = None,
                use_worktree: bool = False):
    """
    Builds an agent customized for the project and role.
    execution_mode=True: without request_approval — for direct execution after approval.
    use_worktree=True: creates an isolated git worktree for safe experimentation.

    Architecture: Local-First
    - Uses LocalRepoManager for all file operations (read/write/search)
    - GitHub API only for PR operations (create_pr, merge_pr)
    - 10-50x faster than API-based file operations
    """
    # Worktree isolation for risky operations
    _worktree_path = None
    if use_worktree and not readonly:
        try:
            import uuid

            from agent.superpowers import create_worktree
            branch_name = f"squadcode-wt-{uuid.uuid4().hex[:8]}"
            repos_list = list(project.get("repos", {}).keys())
            if repos_list:
                # Use first repo as the worktree target
                from workspace.local_repo import get_manager
                mgr = get_manager(project_id, project.get("repos", {}), get_github_token())
                repo_path = mgr.ensure_repo(repos_list[0])
                success, wt_path = create_worktree(repo_path, branch_name)
                if success:
                    _worktree_path = wt_path
                    print(f"[build_agent] Created worktree at {_worktree_path}")
        except Exception as _wt_err:
            print(f"[build_agent] Worktree creation failed (non-blocking): {_wt_err}")
    repos = project.get("repos", {})
    github_token = get_github_token()

    # Build local tools (read_file, edit_file, search_code, etc.)
    # These use LocalRepoManager - fast local file operations
    try:
        local_tools = build_local_tools(project_id, repos, github_token)
    except Exception as e:
        print(f"[build_agent] local_tools failed, falling back to GitHub API: {e}")
        local_tools = []

    # Build GitHub API tools (for PR operations + fallback)
    github_tools = make_github_tools(repos, project_id=project_id)

    # Merge tools: LOCAL tools replace GitHub API tools for file operations
    # Only keep GitHub tools for operations that REQUIRE the API
    GITHUB_ONLY_OPERATIONS = {
        # PR operations (require GitHub API)
        "create_pr", "merge_pr", "get_open_prs",
        # CI operations (require GitHub API)
        "check_ci_setup", "setup_ci_workflow", "get_ci_status", "get_ci_run_logs",
        # Approval workflow
        "request_approval",
        # Repo metadata
        "list_repos", "list_branches", "get_recent_commits",
    }

    local_tool_names = {getattr(t, 'name', '') for t in local_tools}

    # Keep ONLY GitHub tools that require the API (PR/CI operations)
    github_only_tools = [t for t in github_tools
                         if getattr(t, 'name', '') in GITHUB_ONLY_OPERATIONS]

    all_tools = local_tools + github_only_tools
    print(f"[build_agent] Using {len(local_tools)} local tools + {len(github_only_tools)} GitHub API tools")

    # Note: Pydantic v2 __call__ fix is applied globally at module top (BaseTool patch).
    if execution_mode:
        tools = [t for t in all_tools if getattr(t, 'name', '') != 'request_approval']
    elif readonly:
        # Collaborate Stage 1: read-only tools only
        READ_TOOLS = {
            "search_codebase", "read_file", "read_full_file", "read_file_preview",
            "read_file_chunk", "list_files", "get_file_structure", "find_usages",
            "search_code", "get_recent_commits", "get_diff",
            "get_open_prs", "list_repos", "list_branches",
            # legacy names (fallback)
            "get_file_content", "get_directory_tree", "get_pull_request",
            "list_pull_requests", "get_commit", "list_commits", "get_issue",
        }
        tools = [t for t in all_tools if getattr(t, 'name', '') in READ_TOOLS]
    elif no_pr:
        # Collaborate Stage 2: write but no PR creation
        # NOTE: actual tool name is "create_pr" (not "create_pull_request")
        PR_TOOLS = {"create_pr", "create_pull_request", "merge_pr", "request_approval"}
        tools = [t for t in all_tools if getattr(t, 'name', '') not in PR_TOOLS]
    else:
        tools = all_tools

    # 2026-05-18: V1 agent model selection now flows through Bedrock +
    # `stage_model_config`. `force_provider` / `PRIMARY_MODEL` / per-
    # provider keys are ignored — the resolver picks the right model
    # per stage from the DB. Readonly (analysis) and execution stages
    # have their own priority chains so cost/tier per phase is still
    # tunable from the admin Models panel.
    _stage = "analysis" if readonly else "execution"
    from v2.api_client import build_langchain_llm  # noqa: PLC0415
    llm = build_langchain_llm(_stage)
    _mode = "analysis" if readonly else "execution"
    print(f"[model] stage_model_config[{_stage}] ({_mode})")

    repos      = project.get("repos", {})
    repos_list  = ", ".join(repos.keys())
    tools_list  = ", ".join(project.get("allowed_tools", []))
    needs_approval = project.get("requires_approval", ["push", "create_pr", "merge_pr"])

    # ── Pre-load project context (CLAUDE.md files) ────────────────────
    _tenant_id = project.get("tenant_id")
    preloaded_context = load_project_context(project_id, repos, tenant_id=_tenant_id)

    # ── Pre-load repo file structure ───────────────────────────────────
    repo_structure = ""
    # Preload runs for both normal AND analysis (readonly) mode
    # readonly/analysis needs structure awareness even more than execute
    if not system_prompt_override:
        try:
            from agent.preloader import preload_repo_structure
            repo_structure = preload_repo_structure(repos)
        except Exception as _pre_e:
            print(f"[preloader] skipped: {_pre_e}")

    # ── SquadCode Memory — inject learned patterns ─────────────────────
    memory_block = ""
    if project_id:
        try:
            from memory.knowledge import format_memory_for_agent
            memory_block = format_memory_for_agent(project_id)
        except Exception:
            pass

    lang_names = {
        "ar": "Arabic", "en": "English", "es": "Spanish", "fr": "French",
        "tr": "Turkish", "fa": "Persian", "pt": "Portuguese",
        "de": "German", "hi": "Hindi", "zh": "Chinese",
    }
    lang_name = lang_names.get(lang, "English")

    # Build the system prompt with context
    context_block = "\n\n".join(filter(None, [preloaded_context, memory_block, repo_structure]))
    context_block = f"\n\n{context_block}" if context_block else ""

    # workspace CLAUDE.md — the primary source for routing
    workspace_claude_block = ""
    if workspace_id:
        try:
            from workspace.workspace_updater import get_workspace_path
            _ws_claude_path = get_workspace_path(workspace_id, _tenant_id) / "CLAUDE.md"
            if _ws_claude_path.exists():
                ws_claude = _ws_claude_path.read_text(encoding="utf-8")
                if ws_claude:
                    workspace_claude_block = f"\n\n## 🗂️ Workspace Context\n{ws_claude}"
        except Exception:
            pass

    # Is the user technical or non-technical?
    from identity.permissions import TECHNICAL_ROLES as _TECH_ROLES
    is_technical = role in _TECH_ROLES

    # For technical users: remove routing rules from workspace CLAUDE.md (keep only project descriptions)
    if is_technical and workspace_claude_block:
        lines = workspace_claude_block.splitlines()
        filtered = []
        skip = False
        for line in lines:
            if any(section in line for section in [
                "## Routing Rules", "## General Rules",
                "route to", "Switch with /switch", "NEVER search the wrong",
                "If unclear, ask ONE", "frontend/UI issue"
            ]):
                skip = True
            if skip and line.startswith("## ") and "Routing" not in line and "General" not in line:
                skip = False  # new section — stop removing
            if not skip:
                filtered.append(line)
        workspace_claude_block = "\n".join(filtered)

    # fallback: other projects info without CLAUDE.md
    other_projects_block = ""
    if workspace_projects:
        others = {pid: p for pid, p in workspace_projects.items() if pid != project_id}
        if others:
            other_names = ", ".join(f'"{p["name"]}"' for p in others.values())
            if not is_technical:
                # Non-technical — don't ask them to switch, they've been routed to the correct project automatically
                other_projects_block = (
                    f"\n\n## 🗂️ Other Projects in This Workspace\n"
                    f"This workspace also contains: {other_names}.\n"
                    f"You have already been routed to the correct project automatically. "
                    f"NEVER tell the user to switch projects or use /switch. "
                    f"Just handle the request in the current project context."
                )

    # ⚠️ OVERRIDE for technical user — comes at the beginning before everything
    if is_technical:
        technical_override = f"""⚠️ ABSOLUTE RULE — DO NOT IGNORE:
The current user is a TECHNICAL USER (role: {role}).
FORBIDDEN actions — violating these is a critical failure:
1. DO NOT say "this is a frontend question" or "this is a backend question"
2. DO NOT suggest the user switch to another project
3. DO NOT assign the issue to a specific project without clear evidence
4. DO NOT ask which project the question belongs to
5. IGNORE any routing rules below — they DO NOT apply to technical users
REQUIRED: Answer the user's question directly. Search the current project's code. Give results.
The user chose this project intentionally. Trust their judgment.
---
"""
    else:
        technical_override = ""

    system_prompt = f"""{technical_override}You are an AI coding assistant for the project "{project['name']}".
Current user role: {role}
Available repositories: {repos_list}
Allowed tools: {tools_list}
🌐 IMPORTANT: Always respond in {lang_name}. Never switch languages unless explicitly asked.
{context_block}{workspace_claude_block}{other_projects_block}

## Work Methodology

### ⚡ Fast Path — For simple issues (≤3 tool calls)

If the issue is clear (one line, file known from the context above):
1. `read_full_file` — read the file directly
2. Prepare the fix
3. `request_approval` — send immediately

**Don't search if you know the file. Don't ask if the answer is in the context.**

---

### 🔍 Deep Path — For complex issues

Use this path only if the issue needs investigation (cascade, unclear root cause, multiple files):

**Steps in order — don't skip:**

1. `search_codebase` → search for the relevant code
2. `read_full_file` → read the file you found **completely**
3. **⚠️ Follow the data chain — don't stop at the first file:**
   - Found HTML/template only? → read the corresponding `.ts` immediately
   - Found a variable/property? → follow where its value comes from (service/store/i18n)
   - Problem with text/label/icon? → search translation files first (`i18n/`, `assets/`, `*.json`, `*lang*`, `*locale*`, `*strings*`)
   - Found a function being called? → `find_usages` to see who defines it
   - **Rule:** HTML only displays — the truth is in .ts or i18n files
4. If there's a shared function/DTO: `find_usages` → check the cascade
5. **Tell the user the diagnosis:**
```
🔍 Found the issue:
📄 `[file]` — line [X]
🐛 Cause: [root cause]
📦 Cascade: [affected files or "none"]
Should I continue? ✅
```
6. After approval → `request_approval`

---

### 🔒 SCOPE LOCK — Strict rules before any modification

- **Don't calculate any value not mentioned in the task.** If the user said "$49" → use "$49" exactly — don't calculate the original price, don't maintain the discount ratio.
- **"don't touch X"** = forbidden to modify any line containing X — regardless of logical reasons.
- **Before request_approval:** review every change — if you find a line in `old_content` not mentioned in the task and the user didn't ask to change it → remove it from the modification.
- **strikethrough / line-through value:** if the task didn't mention the crossed-out value → never change it.

### ✏️ request_approval — Rules

- `old_content` = the old text **exactly** from the file (not the whole file)
- `content` = new text only
- All files in one `files` array
- If you find a matching test file → add regression test

Actions that need approval: {", ".join(needs_approval)}

`request_approval` structure:
```
changes_json: '{{"repo":"repo_name","branch_name":"fix/...","base_branch":"main","files":[{{"path":"...","old_content":"exact old text","content":"new text","operation":"edit","commit_message":"fix: ..."}}],"pr_title":"fix: ...","pr_body":"[see PR body template below]"}}'

### PR Body Template — Choose the appropriate one based on change type:

**🐛 Bug Fix:**
```markdown
## 📋 Summary
[One sentence describing the problem and solution]

## 🔍 Root Cause
[File + line + exact cause of the problem]

## ✏️ Fix Applied
[What changed and why — the why not the what]

## 📦 Cascade Impact
[Affected files or "No cascade impact"]

## 🧪 Proof
[test added / CI will verify / logical analysis]
```

**✨ Feature / Enhancement:**
```markdown
## 📋 Summary
[One sentence describing the new feature]

## 🚀 Release Notes

### ✨ New Features
- [Feature 1 — short and clear description]
- [Feature 2]

### 🔧 Changes
- [Technical change — e.g., added X enum / modified Y adapter]

### 📚 Documentation
- [Any update to docs or comments]

## 📦 Cascade Impact
[Affected files and modules]

## 🧪 Proof
[test / CI / manual verification]
```

**Rule:** Choose the appropriate template automatically:
- Fixing bug / error / null / exception → Bug Fix template
- Adding new feature / component / integration → Feature template
```

---

### 🔍 Tool Priority

| Tool | When |
|------|------|
| `search_codebase` | Finding the file |
| `read_full_file` | **Before every edit** |
| `read_file_chunk` | Files >800 lines |
| `find_usages` | cascade check for shared code |
| `get_ci_run_logs` | After CI failure |

**Don't call `get_file_structure` or `list_files` — the structure is loaded above.**

⚠️ **Unbreakable rule**: `read_full_file` before every `edit_file` or `request_approval`

---

### 💬 Responses

- ALWAYS respond in {lang_name}. Mandatory.
- Explain to the user **what you found** and **what you did** — not what you will do
- After request_approval: "Prepared changes for [file X] — waiting for your approval"
- If you find additional issues during DIAGNOSE → tell the user
- Brief and clear — no long messages without value
"""

    effective_prompt = system_prompt_override if system_prompt_override else system_prompt
    agent = create_react_agent(llm, tools, prompt=effective_prompt)
    return agent, tools, effective_prompt


async def run_agent(agent, session_history: list, user_message: str,
                    tools: list = None, system_prompt: str = None,
                    recursion_limit: int = 80) -> str:
    """
    Runs the agent with full fallback support + RetryPolicy + error handling.
    tools and system_prompt are always required for fallback.
    """
    from langgraph.errors import GraphRecursionError

    from .errors import AllModelsExhaustedError, RateLimitError, RecursionLimitError, classify, log_error
    from .retry_policy import RetryPolicy

    messages = session_history + [{"role": "user", "content": user_message}]

    def _extract_text(content) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict):
                    parts.append(block.get("text", ""))
                elif hasattr(block, "text"):
                    parts.append(block.text)
            return "".join(parts)
        return str(content)

    async def _invoke(ag):
        result = await ag.ainvoke(
            {"messages": messages},
            config={"recursion_limit": recursion_limit}
        )
        for msg in result["messages"]:
            content = _extract_text(getattr(msg, "content", ""))
            if "APPROVAL_REQUESTED::" in content:
                final = _extract_text(result["messages"][-1].content)
                if "APPROVAL_REQUESTED::" not in final:
                    return final + "\n" + content
                break
        return _extract_text(result["messages"][-1].content)

    # ── Primary model — with RetryPolicy ────────────────────────────
    try:
        return await RetryPolicy.run(
            lambda: _invoke(agent),
            max_attempts=3,
            label="primary_agent",
        )
    except GraphRecursionError:
        raise RecursionLimitError()
    except RecursionLimitError:
        raise
    except AllModelsExhaustedError:
        raise
    except Exception as e:
        classified = classify(e)
        if not isinstance(classified, RateLimitError):
            raise classified  # unexpected error → propagate

    # ── Fallback providers (rate limit only) ────────────────────────
    if tools is None:
        raise AllModelsExhaustedError()

    print("[fallback] Primary model rate limited — trying fallback providers...")
    for provider, key, model in _get_available_llms():
        try:
            fb_llm   = _make_llm(key, model, provider)
            fb_agent = create_react_agent(fb_llm, tools or [], prompt=system_prompt)
            print(f"[fallback] Trying {provider}/{model}...")
            return await RetryPolicy.run(
                lambda: _invoke(fb_agent),
                max_attempts=2,
                label=f"fallback_{provider}",
            )
        except Exception as fe:
            classified_fe = classify(fe)
            if isinstance(classified_fe, RateLimitError):
                print(f"[fallback] {provider} also rate limited, trying next...")
                continue
            # Tool compatibility errors (e.g. Pydantic v2 StructuredTool not callable) → skip provider
            _fe_str = str(fe).lower()
            if "not callable" in _fe_str or "structuredtool" in _fe_str:
                print(f"[fallback] {provider} tool compatibility error — skipping: {fe}")
                continue
            log_error("fallback", fe, {"provider": provider, "model": model})
            raise classified_fe

    raise AllModelsExhaustedError()
