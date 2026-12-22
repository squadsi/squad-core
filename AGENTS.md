# SquadCode — Agents & Roles

## Overview

SquadCode has **8 specialized agents/systems**, each with a distinct purpose.
Additionally, the workflow uses logical **roles** that represent stages of processing.

---

# Part 1: Agent Implementations

## 1. Core Agent (`agent/core.py`)

| Aspect | Description |
|--------|-------------|
| Purpose | Main LLM-powered agent that reads/writes code |
| Tools | Local file ops + GitHub API for PRs |
| Modes | Read-only (analysis) / Write / Execution |
| Providers | Claude, OpenAI, Google (with fallback) |

---

## 2. Collaborate Agent (`agent/collaborate.py`)

| Aspect | Description |
|--------|-------------|
| Purpose | Two-stage interactive mode with user in the loop |
| Stage 1 | Analysis only (read code, report findings) |
| Stage 2 | Execute fixes based on approved analysis |
| Flow | Analyze → User confirms → Execute → PR |

---

## 3. Self-Evolving Agent (`agent/self_evolve.py`)

| Aspect | Description |
|--------|-------------|
| Purpose | Auto-retry with improved prompts on failure |
| Features | Failure diagnosis, prompt improvement, learning store |
| Max Retries | 3 attempts with progressive fixes |
| Learning | Stores successful strategies for future |

---

## 4. Consensus Agent (`agent/consensus.py`)

| Aspect | Description |
|--------|-------------|
| Purpose | Multi-model analysis for high-risk tasks |
| Flow | Parallel analysis → Share insights → Vote → Consensus |
| Providers | Claude + OpenAI + Google (simultaneous) |
| Threshold | 67% agreement required to proceed |

---

## 5. Task Researcher (`agent/task_researcher.py`)

| Aspect | Description |
|--------|-------------|
| Purpose | Pre-analysis for multi-layer tasks (URL routing, etc.) |
| Output | Research questions per layer + execution order + risks |
| Layers | Frontend → API → Backend → Database |

---

## 6. Deterministic Executor (`agent/deterministic_executor.py`)

| Aspect | Description |
|--------|-------------|
| Purpose | Execute changes WITHOUT LLM — pure search/replace |
| Input | Validated `proposed_edits` from analysis |
| Safety | Verify old_value exists → replace → verify new_value |
| Speed | 10x faster than LLM execution |

---

## 7. Superpowers (`agent/superpowers.py`)

| Aspect | Description |
|--------|-------------|
| Purpose | Auto-triggered skills based on development phase |
| Phases | Understanding → Design → Planning → Testing → Implementation → Review |
| Skills | Clarify requirements, TDD enforcement, two-stage review |
| Blockers | Can block execution if tests missing, spec violated |

---

## 8. Smart Router (`workflow/smart_router.py`)

| Aspect | Description |
|--------|-------------|
| Purpose | Semantic understanding + disambiguation |
| Features | LLM intent detection, ambiguity detection, project routing |
| Flow | Understand → Disambiguate → Route → State machine |

---

# Part 2: Workflow Roles

The system uses logical roles (not separate models necessarily).
Each role has a responsibility. Roles must NOT overlap.

## 1. Intake Role

| Aspect | Description |
|--------|-------------|
| Responsibility | Validate input, normalize request, detect task type, assess risk, resolve scope |
| Output | IntakeResult |
| Constraints | No analysis, no assumptions, no execution thinking |

---

## 2. Evidence Role

| Aspect | Description |
|--------|-------------|
| Responsibility | Collect relevant data, search codebase, read files, record evidence |
| Output | EvidenceCollectionResult |
| Constraints | No interpretation, no root cause, no solution |

---

## 3. Analysis Role

| Aspect | Description |
|--------|-------------|
| Responsibility | Interpret evidence, define facts, identify unknowns, generate hypotheses |
| Output | AnalysisResult |
| Constraints | No planning, no edits, no solution execution |

---

## 4. Planning Role

| Aspect | Description |
|--------|-------------|
| Responsibility | Design solution plan, define file targets, define change strategy |
| Output | Plan |
| Constraints | Must rely only on analysis, must not introduce new assumptions |

---

## 5. Execution Role

| Aspect | Description |
|--------|-------------|
| Responsibility | Apply plan, generate edits, prepare changes |
| Output | Changeset |
| Constraints | Must not modify plan, must not reinterpret logic |

---

## 6. Validation Role

| Aspect | Description |
|--------|-------------|
| Responsibility | Verify changes, ensure correctness, ensure no violations |
| Output | Validation result |

---

# Part 3: Agent Interaction Flow

```
User Message
     ↓
Smart Router (understand intent, detect ambiguity)
     ↓
Task Researcher (if multi-layer task)
     ↓
┌─────────────────────────────────────────┐
│  Mode: Collaborate          Autopilot   │
│         ↓                      ↓        │
│  Collaborate Agent      Core Agent      │
│  (2-stage with user)   (direct exec)    │
└─────────────────────────────────────────┘
     ↓
[High Risk?] → Consensus Agent (multi-model vote)
     ↓
Deterministic Executor (if clean proposed_edits)
     OR
Self-Evolving Agent (with auto-retry)
     ↓
State Machine (EVIDENCE → ANALYSIS → PLAN → EXECUTE → PR)
```

---

# Part 4: Modes

| Mode | States | Use Case |
|------|--------|----------|
| **Autopilot** | No blocking states | Developers who trust the agent |
| **Collaborative** | Full state machine | Non-devs, high-risk tasks, need verification |

---

# Part 5: State Machine (Collaborative Mode)

```
INTAKE
  ↓
AWAITING_SCOPE_CONFIRMATION (if ambiguous)
  ↓
TASK_REGISTERED
  ↓
EVIDENCE_COLLECTION
  ↓
ANALYSIS
  ↓
PLAN_BUILT
  ↓
PLAN_VALIDATED
  ↓
AWAITING_APPROVAL (if high risk)
  ↓
EXECUTION
  ↓
POST_VERIFICATION
  ↓
PR_PREPARED
  ↓
FEEDBACK
  ↓
CLOSED
```

---

# Part 6: Risk Levels

| Level | Task Types | Sensitive Areas |
|-------|------------|-----------------|
| **LOW** | UI text, style, docs | None |
| **MEDIUM** | Bug fix, i18n, feature, refactor | - |
| **HIGH** | Config changes | Pricing, auth, billing, permissions |
| **CRITICAL** | CI changes | CI, deployment, security |

---

# Part 7: Key Files

| File | Purpose |
|------|---------|
| `agent/core.py` | Main agent builder and LLM integration |
| `agent/collaborate.py` | Two-stage collaborate mode |
| `agent/self_evolve.py` | Auto-retry with learning |
| `agent/consensus.py` | Multi-model consensus |
| `agent/task_researcher.py` | Pre-analysis for complex tasks |
| `agent/deterministic_executor.py` | LLM-free execution |
| `agent/superpowers.py` | Auto-triggered skills |
| `workflow/smart_router.py` | Semantic routing + disambiguation |
| `workflow/smart_intake.py` | LLM-powered intent detection |
| `workflow/disambiguator.py` | Catch dangerous ambiguities |
| `workflow/states.py` | State machine definitions |
| `workflow/intake_processor.py` | Intake validation and routing |

---

# Core Principles

1. **Separation of Concerns**: Each agent/role has ONE responsibility
2. **No Overlap**: Roles must NOT overlap
3. **Pipeline Flow**: Each stage consumes previous output, does NOT override
4. **No Re-interpretation**: Downstream stages must not re-interpret upstream logic

If one stage leaks into another:
→ system becomes unreliable
→ hallucination risk increases

---

# For maintainers and coding agents working on this repository

- Development happens directly on `squadsi/squad-core` `main` (this public repository). There is no
  separate private copy; do not create parallel branches or copies of the same work.
- Internal development notes (the former `STATUS.md` and `docs/status/`) live in the maintainers'
  private plan tracker (`squad-oss-plan/internal/squad-core/`), never in this repository; both paths
  are in `.gitignore`.
- Before every push, run the public-release scan and gitleaks, and push only when both are clean:

  ```bash
  python3 scripts/ci/denylist_check.py --launch   # exceptions only via scripts/ci/denylist.allow
  gitleaks git --config .gitleaks.toml .          # and: gitleaks dir --config .gitleaks.toml .
  ```
